"""
LINE Messaging API platform adapter for Hermes Agent.

A bundled platform plugin that runs an aiohttp webhook server, accepts LINE
webhook events (signature-verified), and relays messages to/from the agent
via the standard ``BasePlatformAdapter`` interface.

Design highlights
-----------------

**Reply token preferred, Push fallback.** LINE's reply token is single-use
and expires roughly 60 seconds after the inbound event. We try Reply first
(it's free) and fall back to the metered Push API when the token is absent,
expired, or rejected by the API.

**Slow-LLM postback button (optional).** When the LLM is still running past
``slow_response_threshold`` seconds (default 45, leaving 15s margin on the
60s reply-token TTL), we burn the original reply token to send a Template
Buttons bubble — the user taps it later to receive the cached answer via a
*fresh* reply token (also free). State machine: PENDING → READY → DELIVERED,
with ERROR for cancelled runs. Set the threshold to 0 to disable the
button and always Push-fallback instead.

**Three-allowlist gating.** Separate allowlists for users (U-prefixed),
groups (C-prefixed), and rooms (R-prefixed). ``LINE_ALLOW_ALL_USERS=true``
is a dev-only escape hatch.

**Media via public HTTPS.** LINE's Messaging API does *not* accept
binary uploads — images, audio, and video must be reachable HTTPS URLs.
We register registered tempfiles under ``/line/media/<token>/<filename>``
served by the same aiohttp app, with an allowed-roots traversal guard.
``LINE_PUBLIC_URL`` (e.g. ``https://my-tunnel.example.com``) overrides
the host:port construction so URLs are reachable when the bind is a
wildcard/dual-stack listener or behind a reverse proxy.

**5-message batching.** LINE accepts at most 5 message objects per
Reply/Push call; longer responses are smart-chunked at 4500 chars
(LINE per-bubble limit is 5000) and batched.

Synthesis credits
-----------------

This file is a synthesis of seven open community PRs adding LINE support
to Hermes Agent. It deliberately ports the *strongest* idea from each into
a single plugin-form module that requires zero core edits:

* PR #18153 (leepoweii)   — Template Buttons postback cache state machine,
  Markdown URL preservation, system-message bypass.
* PR #8398  (yuga-hashimoto) — media URL serving with traversal guard,
  send_voice / send_video, ``LINE_PUBLIC_URL`` env, macOS ``/tmp`` root.
* PR #16832 (jethac)      — config wiring style, voice/image tests.
* PR #21023 (perng)       — plugin-form skeleton (the only one already
  modeled on ``ADDING_A_PLATFORM.md``), reply→push fallback at 50s TTL,
  loading-animation indicator, source dispatcher.
* PR #14942 (soichiyo)    — Cloudflare-tunnel operating model (docs only).
* PR #14988 (David-0x221Eight) — text-first scope discipline.
* PR #6676  (liyoungc)    — Push-only mode (used as the ``threshold=0``
  fallback path here).
"""

from __future__ import annotations

import asyncio
import base64
import enum
import hashlib
import hmac
import json
import logging
import mimetypes
import os
import re
import secrets
import sys
import tempfile
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Tuple
from urllib.parse import quote as _urlquote

from agent.secret_scope import UnscopedSecretError as _UnscopedSecretError
from agent.secret_scope import get_secret as _scoped_get_secret


def _get_scoped_secret(name, default=None):
    """Scope-aware credential read with the default-profile startup fallback.

    Secondary profiles construct their adapters under a profile secret
    scope -- the scope is authoritative and a scoped miss returns ``default``
    (no cross-profile borrow from ``os.environ``, which may hold another
    profile's value). The DEFAULT profile's adapter constructs and sends
    *unscoped* under multiplexing, where a bare ``get_secret`` would raise
    ``UnscopedSecretError`` and crash this path; there ``os.environ`` is that
    profile's own value, so fall back to it. Same pattern as the Slack
    ``SLACK_APP_TOKEN`` read (#59739) and
    ``gateway/platforms/whatsapp_common.py::_get_wsecret``.
    """
    try:
        val = _scoped_get_secret(name, default)
    except _UnscopedSecretError:
        val = os.getenv(name)
    return val if val is not None else default


logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Lazy / function-level imports for gateway internals are NOT used here —
# the plugin discovery flow imports adapter.py late enough that gateway is
# already loaded.
# ---------------------------------------------------------------------------

from gateway.platforms.base import (
    BasePlatformAdapter,
    MessageEvent,
    MessageType,
    ProcessingOutcome,
    SendResult,
    cache_audio_from_bytes,
    cache_document_from_bytes,
    cache_image_from_bytes,
    cache_video_from_bytes,
)
from gateway.config import Platform


# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

LINE_REPLY_URL = "https://api.line.me/v2/bot/message/reply"
LINE_PUSH_URL = "https://api.line.me/v2/bot/message/push"
LINE_LOADING_URL = "https://api.line.me/v2/bot/chat/loading/start"
LINE_CONTENT_URL_FMT = "https://api-data.line.me/v2/bot/message/{message_id}/content"
LINE_BOT_INFO_URL = "https://api.line.me/v2/bot/info"

# LINE Messaging API hard limits
LINE_PER_BUBBLE_CHARS = 5000  # Hard limit per text message object
LINE_SAFE_BUBBLE_CHARS = 4500  # Conservative limit for chunking
LINE_MAX_MESSAGES_PER_CALL = 5  # API rejects >5 messages per Reply/Push
LINE_REPLY_TOKEN_TTL_SECONDS = 50  # Conservative cap below LINE's ~60s

# Webhook hardening
WEBHOOK_BODY_MAX_BYTES = 1_048_576  # 1 MiB — webhooks are tiny JSON
DEFAULT_WEBHOOK_PORT = 8646
DEFAULT_WEBHOOK_PATH = "/line/webhook"
DEFAULT_MEDIA_PATH_PREFIX = "/line/media"

# Default bind host. ``None`` tells aiohttp/asyncio's ``create_server`` to
# bind BOTH address families (IPv4 + IPv6) — the portable dual-stack default.
# Mirrors gateway/platforms/webhook.py DEFAULT_HOST (commit d542894ad).
#
# Why not "0.0.0.0" (the old default) or "::"?
#   - "0.0.0.0" binds IPv4 ONLY. On IPv6-only private networks — notably
#     Fly.io 6PN, where the hosted edge router reverse-proxies LINE ingest to
#     ``<app>.internal:8646`` over an ``fdaa:…`` IPv6 address — an IPv4-only
#     listener is unreachable: dial refused → customer-visible 502 (NS-603).
#   - "::" is NOT a safe fix: on hosts where the kernel sets IPV6_V6ONLY=1
#     (verified on Fly machines), binding "::" yields an IPv6-ONLY socket,
#     breaking IPv4 loopback health probes.
#   - ``None`` asks the event loop to create a listening socket per resolved
#     family, so both 127.0.0.1 (v4) and the 6PN fdaa (v6) are served
#     regardless of the bindv6only sysctl. Users can still pin a host via
#     ``LINE_HOST`` or ``platforms.line.extra.host``.
DEFAULT_HOST = None

# Hosts that mean "listening on every interface" — i.e. the bind address is
# not a name LINE's servers could ever fetch media from, so a public base URL
# is required for outbound media.
_WILDCARD_HOSTS = frozenset({"0.0.0.0", "::", ""})

# Slow-LLM postback button defaults
DEFAULT_SLOW_RESPONSE_THRESHOLD = 45.0  # seconds; 0 disables
DEFAULT_PENDING_REPLY_TEXT = (
    "กำลังเตรียมคำตอบอยู่ กดปุ่มด้านล่างเพื่อรับคำตอบเมื่อพร้อม"
)
DEFAULT_BUTTON_LABEL = "กดรับคำตอบ"
DEFAULT_DELIVERED_TEXT = "ส่งคำตอบแล้ว ✅"
DEFAULT_INTERRUPTED_TEXT = "การประมวลผลหยุดลง กรุณาส่งคำถามอีกครั้ง"

# Media defaults
MEDIA_TOKEN_TTL_SECONDS = 1800  # 30 minutes; LINE caches the URL aggressively
LINE_IMAGE_MAX_BYTES = 10 * 1024 * 1024  # 10 MB per LINE docs
LINE_AV_MAX_BYTES = 200 * 1024 * 1024  # 200 MB for voice/video

# Map LINE webhook message types to the normalized MessageType the gateway
# routes on. LINE has no separate "voice" type — audio messages are recorded
# voice clips, so they map to VOICE (which the gateway sends through STT),
# mirroring how Telegram/WhatsApp classify voice notes. Anything unknown
# falls back to TEXT.
_LINE_MESSAGE_TYPES = {
    "text": MessageType.TEXT,
    "image": MessageType.PHOTO,
    "video": MessageType.VIDEO,
    "audio": MessageType.VOICE,
    "file": MessageType.DOCUMENT,
    "location": MessageType.LOCATION,
    "sticker": MessageType.STICKER,
}

# A 1×1 transparent PNG used as fallback video preview thumbnail when no
# explicit preview is supplied — LINE requires ``previewImageUrl`` for
# video messages. Sourced from the Python stdlib (no Pillow dependency).
_FALLBACK_PNG_PREVIEW = bytes.fromhex(
    "89504e470d0a1a0a0000000d49484452000000010000000108060000001f15c4"
    "890000000d49444154789c63000100000005000100377a7ff20000000049454e"
    "44ae426082"
)


# ------------------------------------------------------------------------------------------------------------------------------------------
# Hindsight group-event logger — fire-and-forget, never blocks webhook response
# ------------------------------------------------------------------------------------------------------------------------------------------

_HINDSIGHT_URL = "http://localhost:8888/v1/default/banks/hermes/memories"

_INTENT_PATTERNS = [
    (re.compile(r"\.dxf", re.IGNORECASE), "DXF_job"),
    (re.compile(r"P20|P21|P22|P4|H2O2"), "project_hint"),
    (re.compile(r"SS|SUS|เหล็ก|อลูมิเนียม|พลาสติก|steel|aluminum"), "material_hint"),
    (re.compile(r"\.step|\.stp|\.plt", re.IGNORECASE), "has_file_attachment"),
]


def _parse_intent(text: str) -> str:
    """Scan message text for DXF / project / material hints."""
    tags = []
    for pat, tag in _INTENT_PATTERNS:
        if pat.search(text):
            tags.append(tag)
    qty = re.search(r"(\d+)\s*(ชิ้น|pcs|piece|pcs\.|num)", text, re.IGNORECASE)
    if qty:
        tags.append(f"qty={qty.group(1)}")
    return " | ".join(tags) if tags else ""


def _hindsight_log_group_event(
    chat_id: str,
    chat_type: str,
    user_id: str,
    user_name: str,
    text: str,
    timestamp: str,
    parsed_intent: str = "",
    media_urls: Optional[List[str]] = None,
) -> None:
    """Fire-and-forget Hindsight insert — called via asyncio.to_thread from the adapter."""
    import json as _json
    from urllib.request import urlopen
    from urllib.error import URLError

    content_parts = [
        f"[LINE {chat_type}] {chat_id}",
        f"From: {user_id}" + (f" ({user_name})" if user_name else ""),
        f"Text: {text}",
        f"Timestamp: {timestamp}",
    ]
    if parsed_intent:
        content_parts.append(f"Intent: {parsed_intent}")
    if media_urls:
        content_parts.append(f"Media: {', '.join(media_urls)}")

    content = "\n".join(content_parts)
    payload = _json.dumps({"async": True, "items": [{"content": content}]}).encode()

    req = __import__("urllib.request", fromlist=["Request"]).Request(
        _HINDSIGHT_URL,
        data=payload,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urlopen(req, timeout=10) as resp:
            if resp.status not in (200, 202):
                logger.warning("hindsight_log: status %s", resp.status)
    except URLError as exc:
        logger.warning("hindsight_log: URL error (%s) — will not retry", exc)
    except Exception as exc:
        logger.warning("hindsight_log: unexpected error (%s) — will not retry", exc)


# --------------------------------------------------------------------------
# Markdown stripping (URL-preserving)
# --------------------------------------------------------------------------

_MD_LINK_RE = re.compile(r"\[([^\]]+)\]\((https?://[^\s)]+)\)")
_MD_BOLD_RE = re.compile(r"\*\*(.+?)\*\*")
_MD_ITAL_RE = re.compile(r"(?<!\*)\*(?!\s)(.+?)(?<!\s)\*(?!\*)")
_MD_CODE_INLINE_RE = re.compile(r"`([^`]+)`")
_MD_CODE_BLOCK_RE = re.compile(r"```[a-zA-Z0-9_+-]*\n?(.*?)```", re.DOTALL)
_MD_HEADING_RE = re.compile(r"^#{1,6}\s+", re.MULTILINE)
_MD_BULLET_RE = re.compile(r"^[\s]*[-*+]\s+", re.MULTILINE)


def strip_markdown_preserving_urls(text: str) -> str:
    """Strip Markdown that LINE can't render, but keep URLs usable.

    LINE's text bubble has zero Markdown support — bold, italics, code
    fences, headings, and bullet markers all render as literal characters.
    URLs *are* auto-linked by the client, but only when they appear bare
    (not inside ``[label](url)`` syntax). This converts ``[label](url)``
    to ``label (url)`` so the URL remains tappable, then strips the rest.

    Source: PR #18153 (leepoweii) — adapted to keep code-block content
    visible (LINE users frequently want command snippets to land as
    plain text, not be eaten by the fence).
    """
    if not text:
        return text

    # Code blocks first — keep the inner content, drop the fences.
    def _unfence(m: re.Match) -> str:
        return m.group(1).rstrip("\n")
    text = _MD_CODE_BLOCK_RE.sub(_unfence, text)

    # Inline code: keep content, drop backticks.
    text = _MD_CODE_INLINE_RE.sub(r"\1", text)

    # Markdown links → "label (url)"
    text = _MD_LINK_RE.sub(lambda m: f"{m.group(1)} ({m.group(2)})", text)

    # Bold/italic markers — strip.
    text = _MD_BOLD_RE.sub(r"\1", text)
    text = _MD_ITAL_RE.sub(r"\1", text)

    # Headings (#, ##) and bullet markers — strip the prefix only.
    text = _MD_HEADING_RE.sub("", text)
    text = _MD_BULLET_RE.sub("• ", text)

    return text


def split_for_line(text: str, max_chars: int = LINE_SAFE_BUBBLE_CHARS) -> List[str]:
    """Split ``text`` into LINE-sized bubbles, preferring paragraph/line breaks.

    Returns at most ``LINE_MAX_MESSAGES_PER_CALL`` chunks; longer text is
    truncated with an ellipsis on the final chunk to keep the response
    deliverable in a single Reply/Push call.
    """
    if not text:
        return []
    if len(text) <= max_chars:
        return [text]

    chunks: List[str] = []
    remaining = text
    while remaining and len(chunks) < LINE_MAX_MESSAGES_PER_CALL:
        if len(remaining) <= max_chars:
            chunks.append(remaining)
            remaining = ""
            break
        # Try to break on the latest paragraph or newline within budget.
        cut = remaining.rfind("\n\n", 0, max_chars)
        if cut < int(max_chars * 0.5):
            cut = remaining.rfind("\n", 0, max_chars)
        if cut < int(max_chars * 0.5):
            cut = remaining.rfind(" ", 0, max_chars)
        if cut <= 0:
            cut = max_chars
        chunks.append(remaining[:cut].rstrip())
        remaining = remaining[cut:].lstrip()

    if remaining:
        # Truncate gracefully — caller already burned its 5-bubble budget.
        if chunks:
            tail = chunks[-1]
            if len(tail) > max_chars - 1:
                tail = tail[: max_chars - 1]
            chunks[-1] = tail.rstrip() + "…"
        else:
            chunks.append(remaining[: max_chars - 1] + "…")
    return chunks


# ---------------------------------------------------------------------------
# Webhook signature verification
# ---------------------------------------------------------------------------

def verify_line_signature(body: bytes, signature: str, channel_secret: str) -> bool:
    """Verify a LINE webhook's ``X-Line-Signature`` header.

    LINE signs the *raw* request body with HMAC-SHA256 keyed by the
    channel secret, then base64-encodes the digest. Constant-time
    comparison defends against timing oracles.
    """
    if not signature or not channel_secret or body is None:
        return False
    try:
        digest = hmac.new(
            channel_secret.encode("utf-8"),
            body,
            hashlib.sha256,
        ).digest()
        expected = base64.b64encode(digest).decode("utf-8")
    except Exception:
        return False
    # Compare as bytes: compare_digest raises TypeError on a str with
    # non-ASCII characters, and the signature is a raw request header.
    return hmac.compare_digest(expected.encode(), signature.encode())


# ---------------------------------------------------------------------------
# Cache state machine — slow-LLM postback flow
# ---------------------------------------------------------------------------

class State(enum.Enum):
    PENDING = "pending"  # button sent, LLM still running
    READY = "ready"      # LLM done, response cached, waiting for postback tap
    DELIVERED = "delivered"
    ERROR = "error"      # LLM raised / interrupted; cached error text waiting


@dataclass
class _CacheEntry:
    state: State
    payload: Any = None
    chat_id: str = ""
    message_order: List[str] = field(default_factory=list)
    responses: Dict[str, Any] = field(default_factory=dict)
    covered_message_ids: Set[str] = field(default_factory=set)
    created_at: float = field(default_factory=time.time)
    updated_at: float = field(default_factory=time.time)


class RequestCache:
    """Slow-LLM answer cache, optionally persisted with atomic snapshots.

    PRs #18153 originally combined two TTLs — one for PENDING (24h) and
    a shorter one for READY/DELIVERED/ERROR (1h). We keep the same model
    here.
    """

    def __init__(
        self,
        ttl_seconds: int = 3600,
        pending_ttl_seconds: int = 86400,
        path: Optional[Path] = None,
        pending_timeout_seconds: Optional[int] = None,
    ) -> None:
        self._entries: Dict[str, _CacheEntry] = {}
        self._ttl = ttl_seconds
        self._pending_ttl = pending_ttl_seconds
        self._path = path
        self._pending_timeout = pending_timeout_seconds
        recovered = 0
        if path is not None and path.exists():
            saved = json.loads(path.read_text(encoding="utf-8"))
            if saved.get("version") != 1:
                raise ValueError("Unsupported LINE answer cache version")
            for rid, item in saved.get("entries", {}).items():
                item["state"] = State(item["state"])
                item["covered_message_ids"] = set(item.get("covered_message_ids", []))
                entry = _CacheEntry(**item)
                if entry.state is State.PENDING:
                    # Work is process-local. Do not silently replay tool writes.
                    entry.state = State.ERROR
                    entry.payload = self._interrupted_payload(entry, DEFAULT_INTERRUPTED_TEXT)
                    entry.updated_at = time.time()
                    recovered += 1
                self._entries[rid] = entry
        if recovered:
            # Recovery must be durable too: otherwise disk-based audits still
            # see PENDING forever and every subsequent boot resets its TTL.
            self._persist()
            logger.info("LINE: recovered %d interrupted answer request(s); saved responses preserved", recovered)

    @staticmethod
    def _interrupted_payload(entry: _CacheEntry, message: str) -> str:
        saved = "\n\n".join(str(value) for value in entry.responses.values() if value)
        if saved:
            return message + "\n\nคำตอบที่บันทึกไว้ก่อนหยุด (อาจยังไม่ครบ):\n" + saved
        return message

    def _persist(self) -> None:
        if self._path is None:
            return
        self._path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        entries = {
            rid: {**vars(entry), "state": entry.state.value,
                  "covered_message_ids": sorted(entry.covered_message_ids)}
            for rid, entry in self._entries.items()
        }
        fd, temporary = tempfile.mkstemp(prefix=".line-answers-", dir=self._path.parent)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as stream:
                json.dump({"version": 1, "entries": entries}, stream, ensure_ascii=False)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, self._path)
        finally:
            if os.path.exists(temporary):
                os.unlink(temporary)

    def register_pending(self, chat_id: str) -> str:
        self.prune()
        rid = str(uuid.uuid4())
        self._entries[rid] = _CacheEntry(state=State.PENDING, chat_id=chat_id)
        self._persist()
        return rid

    def get(self, request_id: str) -> Optional[_CacheEntry]:
        return self._entries.get(request_id)

    def link_message(self, request_id: str, message_id: str) -> bool:
        """Attach one inbound message to an undelivered response burst.

        A follow-up can arrive after the first response made the burst READY
        but before the user taps the button. In that case, reopen the burst so
        a tap cannot deliver an incomplete set of answers.
        """
        entry = self._entries.get(request_id)
        if (
            entry is None
            or not message_id
            or entry.state not in {State.PENDING, State.READY}
        ):
            return False
        if message_id not in entry.message_order:
            entry.message_order.append(message_id)
        if message_id not in entry.covered_message_ids and entry.state is State.READY:
            entry.state = State.PENDING
            entry.payload = None
        entry.updated_at = time.time()
        self._persist()
        return True

    def set_ready(
        self,
        request_id: str,
        payload: Any,
        message_id: Optional[str] = None,
    ) -> None:
        entry = self._entries.get(request_id)
        if entry is None or entry.state not in {State.PENDING, State.READY, State.ERROR}:
            return

        # Legacy/single-response callers do not register message IDs. Keep the
        # original state-machine behavior for those requests.
        if not entry.message_order:
            entry.state = State.READY
            entry.payload = payload
            entry.updated_at = time.time()
            self._persist()
            return

        response_message_id = message_id
        if not response_message_id:
            response_message_id = next(
                (
                    expected_id
                    for expected_id in entry.message_order
                    if expected_id not in entry.responses
                ),
                None,
            )
        if not response_message_id:
            return
        if response_message_id not in entry.message_order:
            entry.message_order.append(response_message_id)
        entry.responses[response_message_id] = payload

        # Busy-text debounce combines adjacent queued inputs into one agent
        # turn and retains the newest message ID as the reply anchor. A reply
        # to that anchor therefore covers every earlier unanswered message in
        # the burst, while the payload itself is included only once.
        response_index = entry.message_order.index(response_message_id)
        entry.covered_message_ids.update(entry.message_order[: response_index + 1])

        if any(
            expected_id not in entry.covered_message_ids
            for expected_id in entry.message_order
        ):
            entry.state = State.PENDING
            entry.payload = None
            entry.updated_at = time.time()
            self._persist()
            return

        entry.state = State.READY
        entry.payload = "\n\n".join(
            str(entry.responses[expected_id])
            for expected_id in entry.message_order
            if expected_id in entry.responses
        )
        entry.updated_at = time.time()
        self._persist()

    def set_error(self, request_id: str, message: str) -> None:
        entry = self._entries.get(request_id)
        if entry is None or entry.state is not State.PENDING:
            return
        entry.state = State.ERROR
        entry.payload = self._interrupted_payload(entry, message)
        entry.updated_at = time.time()
        self._persist()

    def mark_delivered(self, request_id: str) -> None:
        entry = self._entries.get(request_id)
        if entry is None or entry.state not in {State.READY, State.ERROR}:
            return
        entry.state = State.DELIVERED
        entry.updated_at = time.time()
        self._persist()

    def find_pending_for_chat(self, chat_id: str) -> Optional[str]:
        for rid, entry in self._entries.items():
            if entry.state is State.PENDING and entry.chat_id == chat_id:
                return rid
        return None

    def find_open_for_chat(
        self, chat_id: str, max_age_seconds: Optional[float] = None,
    ) -> Optional[str]:
        """Return an unconsumed DM burst within the follow-up window."""
        now = time.time()
        for rid, entry in self._entries.items():
            if entry.state not in {State.PENDING, State.READY} or entry.chat_id != chat_id:
                continue
            if max_age_seconds is not None and now - entry.created_at > max_age_seconds:
                continue
            return rid
        return None

    def prune(self) -> int:
        now = time.time()
        removed = 0
        for rid in list(self._entries.keys()):
            entry = self._entries[rid]
            if entry.state is State.PENDING:
                if self._pending_timeout and now - entry.created_at > self._pending_timeout:
                    self.set_error(rid, "การประมวลผลเกินเวลาที่กำหนด กรุณาส่งคำถามอีกครั้ง")
                elif now - entry.created_at > self._pending_ttl:
                    del self._entries[rid]
                    removed += 1
            else:
                if now - entry.updated_at > self._ttl:
                    del self._entries[rid]
                    removed += 1
        if removed:
            self._persist()
        return removed


# ---------------------------------------------------------------------------
# Inbound dedup
# ---------------------------------------------------------------------------

class _MessageDeduplicator:
    """Bounded, restart-safe ledger for LINE webhook event IDs."""

    def __init__(self, max_size: int = 1000, path: Optional[Path] = None) -> None:
        self._seen: Dict[str, float] = {}
        self._max = max_size
        self._path = path
        if path and path.is_file():
            try:
                loaded = json.loads(path.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    self._seen = {
                        str(key): float(value)
                        for key, value in loaded.items()
                        if key and isinstance(value, (int, float))
                    }
            except (OSError, ValueError, TypeError, json.JSONDecodeError):
                logger.warning("LINE: ignoring malformed webhook dedup ledger")

    def _persist(self) -> None:
        if not self._path:
            return
        try:
            self._path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self._path.with_suffix(self._path.suffix + ".tmp")
            tmp.write_text(
                json.dumps(self._seen, separators=(",", ":")),
                encoding="utf-8",
            )
            tmp.replace(self._path)
        except OSError as exc:
            logger.warning("LINE: could not persist webhook dedup ledger: %s", exc)

    def is_duplicate(self, event_id: str) -> bool:
        if not event_id:
            return False
        if event_id in self._seen:
            return True
        if len(self._seen) >= self._max:
            # Drop the oldest 10% so we don't trim on every insert.
            cutoff = sorted(self._seen.values())[len(self._seen) // 10 or 1]
            self._seen = {k: v for k, v in self._seen.items() if v > cutoff}
        self._seen[event_id] = time.time()
        self._persist()
        return False


# ---------------------------------------------------------------------------
# Source / chat-id resolution
# ---------------------------------------------------------------------------

def _resolve_chat(source: Dict[str, Any]) -> Tuple[str, str]:
    """Return ``(chat_id, chat_type)`` from a LINE event ``source`` block.

    LINE sources are one of:
      * ``{"type": "user",  "userId":  "U..."}``  → 1:1 DM
      * ``{"type": "group", "groupId": "C...", "userId": "U..."}``  → group chat
      * ``{"type": "room",  "roomId":  "R...", "userId": "U..."}``  → multi-user room

    Source: PR #21023 (perng), unchanged.
    """
    src_type = (source or {}).get("type", "")
    if src_type == "group":
        return source.get("groupId", ""), "group"
    if src_type == "room":
        return source.get("roomId", ""), "room"
    if src_type == "user":
        return source.get("userId", ""), "dm"
    return "", "dm"


def _allowed_for_source(
    source: Dict[str, Any],
    *,
    allow_all: bool,
    user_ids: Set[str],
    group_ids: Set[str],
    room_ids: Set[str],
) -> bool:
    """Three-list gate — credit PR #18153."""
    if allow_all:
        return True
    src_type = (source or {}).get("type", "")
    if src_type == "user":
        uid = source.get("userId", "")
        return bool(uid) and uid in user_ids
    if src_type == "group":
        gid = source.get("groupId", "")
        return bool(gid) and gid in group_ids
    if src_type == "room":
        rid = source.get("roomId", "")
        return bool(rid) and rid in room_ids
    return False


# ---------------------------------------------------------------------------
# LINE Reply / Push HTTP client
# ---------------------------------------------------------------------------

class _LineClient:
    """Thin async wrapper around the LINE Messaging API.

    We use ``aiohttp`` directly to avoid a ``line-bot-sdk`` dependency
    (the SDK pulls in its own httpx pin and the ergonomic gain is small
    for the four endpoints we actually call).
    """

    def __init__(self, channel_access_token: str, *, timeout: float = 15.0,
                 allow_push: bool = True) -> None:
        self._allow_push = allow_push
        self._token = channel_access_token
        self._timeout = timeout
        self._headers = {
            "Authorization": f"Bearer {channel_access_token}",
            "Content-Type": "application/json",
        }

    async def reply(self, reply_token: str, messages: List[Dict[str, Any]]) -> None:
        import aiohttp
        timeout = aiohttp.ClientTimeout(total=self._timeout)
        async with aiohttp.ClientSession(timeout=timeout, trust_env=True) as session:
            async with session.post(
                LINE_REPLY_URL,
                headers=self._headers,
                json={"replyToken": reply_token, "messages": messages},
            ) as resp:
                if resp.status >= 400:
                    body = await resp.text()
                    raise RuntimeError(f"LINE reply {resp.status}: {body[:200]}")

    async def push(self, chat_id: str, messages: List[Dict[str, Any]]) -> None:
        if not self._allow_push:
            raise RuntimeError("Automatic LINE push is disabled by policy")
        import aiohttp
        timeout = aiohttp.ClientTimeout(total=self._timeout)
        async with aiohttp.ClientSession(timeout=timeout, trust_env=True) as session:
            async with session.post(
                LINE_PUSH_URL,
                headers=self._headers,
                json={"to": chat_id, "messages": messages},
            ) as resp:
                if resp.status >= 400:
                    body = await resp.text()
                    raise RuntimeError(f"LINE push {resp.status}: {body[:200]}")

    async def loading(self, chat_id: str, seconds: int = 60) -> None:
        """Loading indicator (DM only). LINE rejects this for groups/rooms."""
        if not chat_id or not chat_id.startswith("U"):
            return
        import aiohttp
        # LINE caps loadingSeconds in 5-step increments, max 60.
        clamped = max(5, min(60, (seconds // 5) * 5 or 5))
        try:
            timeout = aiohttp.ClientTimeout(total=5.0)
            async with aiohttp.ClientSession(timeout=timeout, trust_env=True) as session:
                await session.post(
                    LINE_LOADING_URL,
                    headers=self._headers,
                    json={"chatId": chat_id, "loadingSeconds": clamped},
                )
        except Exception as exc:  # best-effort; never raise
            logger.debug("LINE loading indicator failed: %s", exc)

    async def fetch_content(self, message_id: str) -> bytes:
        """Download an inbound media message's binary content."""
        import aiohttp
        url = LINE_CONTENT_URL_FMT.format(message_id=message_id)
        timeout = aiohttp.ClientTimeout(total=30.0)
        async with aiohttp.ClientSession(timeout=timeout, trust_env=True) as session:
            async with session.get(url, headers={"Authorization": f"Bearer {self._token}"}) as resp:
                if resp.status >= 400:
                    raise RuntimeError(f"LINE content {resp.status}")
                return await resp.read()

    async def get_bot_user_id(self) -> Optional[str]:
        """Fetch this channel's own userId so we can filter self-messages."""
        import aiohttp
        timeout = aiohttp.ClientTimeout(total=10.0)
        try:
            async with aiohttp.ClientSession(timeout=timeout, trust_env=True) as session:
                async with session.get(LINE_BOT_INFO_URL, headers=self._headers) as resp:
                    if resp.status >= 400:
                        return None
                    data = await resp.json()
                    return data.get("userId")
        except Exception:
            return None


# ---------------------------------------------------------------------------
# Message builders
# ---------------------------------------------------------------------------

def _text_message(text: str) -> Dict[str, Any]:
    """Build a LINE text message object, capped to per-bubble max."""
    if len(text) > LINE_PER_BUBBLE_CHARS:
        text = text[: LINE_PER_BUBBLE_CHARS - 1] + "…"
    return {"type": "text", "text": text}


def _image_message(original_url: str, preview_url: Optional[str] = None) -> Dict[str, Any]:
    return {
        "type": "image",
        "originalContentUrl": original_url,
        "previewImageUrl": preview_url or original_url,
    }


def _audio_message(url: str, duration_ms: int = 1000) -> Dict[str, Any]:
    return {
        "type": "audio",
        "originalContentUrl": url,
        "duration": int(duration_ms),
    }


def _video_message(url: str, preview_url: str) -> Dict[str, Any]:
    return {
        "type": "video",
        "originalContentUrl": url,
        "previewImageUrl": preview_url,
    }


def build_postback_button_message(
    text: str, button_label: str, request_id: str
) -> Dict[str, Any]:
    """Template Buttons message — the slow-LLM postback bubble.

    From PR #18153 (leepoweii). Template Buttons stay tappable from chat
    history, unlike Quick Reply chips which are dismissed the moment any
    new message arrives in the chat.

    LINE limits: ``text`` ≤ 160 chars, ``altText`` ≤ 400 chars.
    """
    truncated = text if len(text) <= 160 else text[:157] + "..."
    alt = text if len(text) <= 400 else text[:397] + "..."
    return {
        "type": "template",
        "altText": alt,
        "template": {
            "type": "buttons",
            "text": truncated,
            "actions": [
                {
                    "type": "postback",
                    "label": button_label[:20] or DEFAULT_BUTTON_LABEL,
                    "data": json.dumps(
                        {"action": "show_response", "request_id": request_id}
                    ),
                    "displayText": button_label[:300] or DEFAULT_BUTTON_LABEL,
                }
            ],
        },
    }


# Prefixes the gateway uses for system busy-acks (interrupting / queued /
# steered). When the postback cache has a PENDING entry we *bypass* the
# cache for these so they reach the user as visible bubbles instead of
# being silently swallowed. From PR #18153.
_SYSTEM_BYPASS_PREFIXES: Tuple[str, ...] = (
    "⚡ Interrupting",
    "⏳ Queued",
    "⏩ Steered",
    "💾",  # background-review summary
)


def _is_system_bypass(content: str) -> bool:
    if not content:
        return False
    return any(content.startswith(p) for p in _SYSTEM_BYPASS_PREFIXES)


# ---------------------------------------------------------------------------
# Configuration helpers
# ---------------------------------------------------------------------------

def _csv_set(value: str) -> Set[str]:
    if not value:
        return set()
    return {x.strip() for x in value.split(",") if x.strip()}


def _truthy_env(name: str, default: bool = False) -> bool:
    v = os.getenv(name)
    if v is None:
        return default
    return v.strip().lower() in {"1", "true", "yes", "on"}


def _is_line_group_chat(chat_id: str) -> bool:
    """Return whether *chat_id* is a shared LINE destination.

    LINE reserves ``C`` for groups and ``R`` for multi-person rooms. Keep this
    predicate at the adapter boundary so conversational replies, busy
    acknowledgements, postbacks, media, and detached cron delivery all share
    the same listening-only policy.
    """
    return bool(chat_id) and chat_id.startswith(("C", "R"))


def _is_line_dm_chat(chat_id: str) -> bool:
    """Return whether *chat_id* is a one-to-one LINE user destination."""
    return bool(chat_id) and chat_id.startswith("U")


_LINE_GROUP_SILENCE_META_RE = re.compile(
    r"^\s*[_*~`]*\(?\s*(?:"
    r"listen[- ]only\s*:\s*(?:group|room)\s*[—–-]\s*empty\s+final\s+text"
    r"|no\s+reply\b.*"
    r"|silent\s+observer\s+mode.*"
    r"|staying\s+silent\s+per\s+observer\s+mode.*"
    r"|listen\s+and\s+record\s+only.*"
    r"|group\s+outbound\s+is\s+prohibited.*"
    r")\)?[_*~`]*\s*$",
    re.IGNORECASE | re.DOTALL,
)


def _is_line_group_silence_meta(content: Any) -> bool:
    """Drop internal silent-observer narration before it can reach a group."""
    return bool(_LINE_GROUP_SILENCE_META_RE.fullmatch(str(content or "")))


def _is_valid_postback_request_id(value: Any) -> bool:
    """Accept only canonical UUID4 IDs generated by :class:`RequestCache`."""
    if not isinstance(value, str) or len(value) != 36:
        return False
    try:
        parsed = uuid.UUID(value)
    except (ValueError, AttributeError):
        return False
    return parsed.version == 4 and str(parsed) == value


def _line_id_fingerprint(value: Any) -> str:
    """Return a stable, non-reversible identifier for delivery correlation."""
    if value is None or value == "":
        return "-"
    return hashlib.sha256(str(value).encode("utf-8", errors="replace")).hexdigest()[:12]


def _blocked_group_send_result() -> SendResult:
    """Acknowledge an intentional policy drop without triggering retries."""
    return SendResult(success=True, message_id="line-policy:group-outbound-blocked")


_LINE_DM_SAFE_INTERNAL_ERROR = (
    "⚠️ Hermes hit an internal error. Technical details were kept out of LINE "
    "and remain in the gateway logs. Please retry once."
)

# Final safety net for text that can bypass the core gateway's normal final-
# response sanitizer (notably detached cron delivery and adapter-level system
# sends). Keep this deliberately shape-based and anchored: an ordinary answer
# such as "The error in the PLC logic is ..." must not be mistaken for a raw
# runtime envelope.
_LINE_DM_INTERNAL_ERROR_RE = re.compile(
    r"(?:"
    r"^\s*(?:[^A-Za-z0-9\{]{0,4}\s*)?(?:"
    r"traceback\s*\(most recent call last\)"
    r"|(?:error|fatal|failure|exception)(?:\s+[A-Za-z_][\w.-]*)?\s*:"
    r"|[A-Za-z_][\w.]*?(?:Error|Exception)\s*:"
    r"|(?:tool(?:\s+call)?|mcp|gateway|adapter|runtime|worker)\s+"
    r"(?:failed|error|exception)\b"
    r"|(?:failed|unable)\s+to\s+(?:call|connect|execute|initialize|invoke|load|parse|send|start)\b"
    r"|an?\s+(?:internal|unexpected)\s+error\b"
    r"|something\s+went\s+wrong\b"
    r"|https?\s*\d{3}\b"
    r"|[45]\d{2}\s+(?:bad\s+request|unauthorized|forbidden|not\s+found|"
    r"too\s+many\s+requests|internal\s+server\s+error|service\s+unavailable)\b"
    r"|\{\s*['\"](?:error|exception|traceback)['\"]\s*:"
    r")"
    r"|^\s*File\s+['\"].+['\"],\s+line\s+\d+"
    r")",
    re.IGNORECASE | re.MULTILINE,
)

_LINE_DM_OPERATIONAL_NOISE_RE = re.compile(
    r"^\s*(?:[^A-Za-z0-9]{0,4}\s*)?(?:"
    r"compressing\s+context\b"
    r"|compacting\s+context\b"
    r"|context\s+compaction\b"
    r"|context\s+compression\s+(?:timed\s+out|made\s+no\s+progress|failed|started|still\s+streaming)\b"
    r"|queued\s+for\s+the\s+next\s+turn\b"
    r"|interrupting\s+(?:the\s+)?current\s+(?:task|run)\b"
    r"|steered\s+(?:into|toward)\s+(?:the\s+)?current\s+(?:task|run)\b"
    r"|redirected\s+(?:the\s+)?current\s+(?:task|run)\b"
    r"|subagent\s+(?:is\s+)?working\b"
    r"|retrying\s+(?:the\s+)?(?:model|provider|request|tool)\b"
    r"|retry\s+\d+(?:\s*/\s*\d+)?\b"
    r"|attempt\s+\d+\s*/\s*\d+\b"
    r"|waiting\s+for\s+(?:the\s+)?(?:model|provider|tool)\b"
    r"|(?:tool|mcp)\s+(?:call\s+)?(?:started|running|retrying)\b"
    r")",
    re.IGNORECASE,
)


def _strip_line_reasoning_prefix(content: str) -> Tuple[str, bool]:
    """Remove a gateway-rendered reasoning preface from a LINE reply.

    The gateway normally renders reasoning as a fenced Markdown block before
    the visible answer. LINE cannot protect that block as private metadata, so
    a destination that is not explicitly allowlisted must never receive it.
    Unknown/plain reasoning envelopes fail closed instead of guessing where
    the scratchpad ends.
    """
    text = str(content or "")
    stripped = text.lstrip()

    # Default gateway style: ``💭 **Reasoning:**`` + fenced block + answer.
    if re.match(r"^💭\s*\*{0,2}reasoning:?\*{0,2}\s*\n```", stripped, re.IGNORECASE):
        fence_start = stripped.find("```")
        opening_end = stripped.find("\n", fence_start)
        closing_start = stripped.find("```", opening_end + 1)
        if opening_end >= 0 and closing_start >= 0:
            remainder = stripped[closing_start + 3 :].lstrip("\r\n ")
            return remainder, True
        return "", True

    # Discord-style subtext and generic blockquote styles are configurable at
    # the gateway level. They are not useful in LINE, but strip them safely if
    # a profile was copied from another platform.
    lines = stripped.splitlines(keepends=True)
    if lines and re.match(r"^-#\s*💭\s*reasoning:?", lines[0], re.IGNORECASE):
        idx = 1
        while idx < len(lines) and lines[idx].lstrip().startswith("-#"):
            idx += 1
        return "".join(lines[idx:]).lstrip(), True
    if lines and re.match(r"^>\s*💭\s*\*{0,2}reasoning:?", lines[0], re.IGNORECASE):
        idx = 1
        while idx < len(lines) and lines[idx].lstrip().startswith(">"):
            idx += 1
        return "".join(lines[idx:]).lstrip(), True

    # Provider/native wrappers occasionally survive to the platform boundary.
    if re.match(r"^<(?:think|thinking|reasoning)\b", stripped, re.IGNORECASE):
        match = re.match(
            r"^<(?P<tag>think|thinking|reasoning)\b[^>]*>.*?</(?P=tag)>\s*",
            stripped,
            re.IGNORECASE | re.DOTALL,
        )
        return (stripped[match.end() :].lstrip() if match else ""), True

    # A rendered/plain reasoning header has lost its structural delimiter.
    # Suppress the whole bubble: leaking scratch text is worse than requiring
    # the user to retry the answer.
    if re.match(r"^(?:💭\s*)?(?:reasoning|thinking)\s*:", stripped, re.IGNORECASE):
        return "", True

    return text, False


def _filter_line_dm_outbound(
    chat_id: str,
    content: str,
    *,
    enabled: bool = True,
    reasoning_allowed: bool = False,
) -> Optional[str]:
    """Redact and classify one-to-one LINE output at the adapter boundary.

    Returns ``None`` for transient operational chatter, a short stable notice
    for a raw internal exception/envelope, or sanitized conversational text.
    The message body is never logged; fingerprints let operators correlate a
    filtered bubble with the server-side diagnostic without leaking it.
    """
    text = str(content or "")
    if not enabled or not _is_line_dm_chat(chat_id):
        return text

    # Reuse the gateway-wide secret redactor/provider mapper when available.
    # Function-level import avoids plugin-discovery import cycles.
    try:
        from gateway.run import _sanitize_gateway_final_response

        text = _sanitize_gateway_final_response("line", text)
    except Exception:
        # Fail closed for error-shaped content below. Conversational text is
        # preserved if the shared helper is unavailable during early startup.
        pass

    if not reasoning_allowed:
        text, removed_reasoning = _strip_line_reasoning_prefix(text)
        if removed_reasoning:
            logger.warning(
                "LINE: stripped reasoning from non-owner DM chat=%s",
                _line_id_fingerprint(chat_id),
            )

    body = text.strip()
    if not body:
        return None

    fingerprint = hashlib.sha256(body.encode("utf-8", errors="replace")).hexdigest()[:12]
    if _LINE_DM_OPERATIONAL_NOISE_RE.search(body):
        logger.info("LINE: suppressed operational DM noise fingerprint=%s", fingerprint)
        return None
    if _LINE_DM_INTERNAL_ERROR_RE.search(body):
        logger.warning("LINE: replaced internal DM error fingerprint=%s", fingerprint)
        return _LINE_DM_SAFE_INTERNAL_ERROR
    return text


# ---------------------------------------------------------------------------
# Adapter
# ---------------------------------------------------------------------------

class LineAdapter(BasePlatformAdapter):
    """LINE Messaging API gateway adapter."""

    # LINE has its own message-edit story (none) — we always send fresh
    # bubbles, never edit, so REQUIRES_EDIT_FINALIZE stays False.

    def __init__(self, config, **kwargs):
        platform = Platform("line")
        super().__init__(config=config, platform=platform)

        extra = getattr(config, "extra", {}) or {}

        # Credentials
        self.channel_access_token = (
            _get_scoped_secret("LINE_CHANNEL_ACCESS_TOKEN")
            or extra.get("channel_access_token", "")
        )
        self.channel_secret = (
            _get_scoped_secret("LINE_CHANNEL_SECRET")
            or extra.get("channel_secret", "")
        )

        # Webhook server. Host default is ``None`` → dual-stack bind (both
        # IPv4 and IPv6); see DEFAULT_HOST above. ``LINE_HOST``/extra.host pin
        # a specific address when needed; empty string collapses to None.
        self.webhook_host = (
            os.getenv("LINE_HOST") or extra.get("host", DEFAULT_HOST) or DEFAULT_HOST
        )
        try:
            self.webhook_port = int(
                os.getenv("LINE_PORT") or extra.get("port", DEFAULT_WEBHOOK_PORT)
            )
        except (TypeError, ValueError):
            self.webhook_port = DEFAULT_WEBHOOK_PORT
        self.webhook_path = extra.get("webhook_path", DEFAULT_WEBHOOK_PATH)

        # Public base URL — required for media sending when bind isn't
        # publicly reachable.
        self.public_base_url = (
            os.getenv("LINE_PUBLIC_URL")
            or extra.get("public_url", "")
            or ""
        ).rstrip("/")

        # Three-allowlist gating
        self.allow_all = _truthy_env(
            "LINE_ALLOW_ALL_USERS", bool(extra.get("allow_all_users", False))
        )
        self.allowed_users = _csv_set(
            os.getenv("LINE_ALLOWED_USERS", "")
        ) | set(extra.get("allowed_users", []))
        self.allowed_groups = _csv_set(
            os.getenv("LINE_ALLOWED_GROUPS", "")
        ) | set(extra.get("allowed_groups", []))
        self.allowed_rooms = _csv_set(
            os.getenv("LINE_ALLOWED_ROOMS", "")
        ) | set(extra.get("allowed_rooms", []))

        # Listening-only safety policy for LINE groups.  This is separate
        # from inbound allowlists: allowed group traffic can still be logged
        # and processed, but no reply/push/media/postback may leave Hermes.
        self.block_group_outbound = _truthy_env(
            "LINE_BLOCK_GROUP_OUTBOUND",
            bool(extra.get("block_group_outbound", False)),
        )

        # One-to-one chats remain enabled, but raw runtime/tool/provider
        # envelopes and retry chatter must not escape into LINE. Logs retain
        # the detailed diagnostics; the chat receives at most a short notice.
        self.filter_dm_errors = _truthy_env(
            "LINE_FILTER_DM_ERRORS",
            bool(extra.get("filter_dm_errors", True)),
        )

        # Reasoning is private operator data. A platform-wide /reasoning show
        # toggle must not expose it to every DM recipient, so the final adapter
        # boundary permits it only for explicitly named LINE user IDs.
        self.reasoning_allowed_users = _csv_set(
            os.getenv("LINE_REASONING_ALLOWED_USERS", "")
        ) | set(extra.get("reasoning_allowed_users", []))

        # Slow-LLM postback button threshold
        try:
            self.slow_response_threshold = float(
                os.getenv("LINE_SLOW_RESPONSE_THRESHOLD")
                or extra.get("slow_response_threshold", DEFAULT_SLOW_RESPONSE_THRESHOLD)
            )
        except (TypeError, ValueError):
            self.slow_response_threshold = DEFAULT_SLOW_RESPONSE_THRESHOLD

        # User-overridable copy
        self.pending_text = (
            os.getenv("LINE_PENDING_TEXT")
            or extra.get("pending_text", DEFAULT_PENDING_REPLY_TEXT)
        )
        self.button_label = (
            os.getenv("LINE_BUTTON_LABEL")
            or extra.get("button_label", DEFAULT_BUTTON_LABEL)
        )
        self.delivered_text = (
            os.getenv("LINE_DELIVERED_TEXT")
            or extra.get("delivered_text", DEFAULT_DELIVERED_TEXT)
        )
        self.interrupted_text = (
            os.getenv("LINE_INTERRUPTED_TEXT")
            or extra.get("interrupted_text", DEFAULT_INTERRUPTED_TEXT)
        )

        # Runtime state
        self._client: Optional[_LineClient] = None
        self._app = None  # aiohttp.web.Application
        self._runner = None  # aiohttp.web.AppRunner
        self._site = None  # aiohttp.web.TCPSite
        # Reply tokens are scoped to the webhook event, not the chat.  Keep a
        # per-chat insertion-ordered mapping keyed by LINE message id so rapid
        # follow-ups cannot overwrite one another and replies can consume the
        # token for the exact event they answer.
        self._reply_tokens: Dict[str, Dict[str, Tuple[str, float]]] = {}
        self._reply_token_tasks: Dict[Tuple[str, str], asyncio.Task] = {}
        self.automatic_push = bool(extra.get("automatic_push", True))
        self.coalesce_followups = bool(extra.get("coalesce_followups", True))
        self.coalesce_followup_window_seconds = max(0, min(3600, float(
            extra.get("coalesce_followup_window_seconds", 120)
        )))
        from hermes_constants import get_hermes_home
        cache_path = (
            Path(get_hermes_home()) / "gateway" / "line_answers.json"
            if extra.get("durable_answers", False) else None
        )
        self._cache = RequestCache(
            path=cache_path, ttl_seconds=86400,
            pending_timeout_seconds=max(60, min(86400, int(extra.get("pending_timeout_seconds", 1200)))),
        )
        # One request ID may be tapped several times before LINE returns from
        # the first delivery. Claim it in-memory before awaiting the network so
        # concurrent postbacks cannot deliver the same answer twice.
        self._postback_inflight: Set[str] = set()
        try:
            from hermes_constants import get_hermes_home

            dedup_path = Path(get_hermes_home()) / "gateway" / "line_webhook_dedup.json"
        except Exception:
            dedup_path = Path.home() / ".hermes" / "gateway" / "line_webhook_dedup.json"
        self._dedup = _MessageDeduplicator(path=dedup_path)
        self._bot_user_id: Optional[str] = None
        self._lock_key: Optional[str] = None

        # Media state
        self._media_tokens: Dict[str, Tuple[str, float]] = {}  # token → (path, expiry)
        self._media_temp_paths: Set[str] = set()
        self._media_ttl = MEDIA_TOKEN_TTL_SECONDS

        # A burst can contain several independent requests.  Each request gets
        # its own delayed recovery button and cache entry.
        self._pending_buttons: Dict[Tuple[str, str], str] = {}

    # ------------------------------------------------------------------
    # Connection lifecycle
    # ------------------------------------------------------------------

    async def connect(self, *, is_reconnect: bool = False) -> bool:
        if self.block_group_outbound:
            logger.warning(
                "LINE: listening-only policy active; all group outbound messaging is blocked"
            )
        if self.filter_dm_errors:
            logger.warning(
                "LINE: DM error filtering active; raw internal diagnostics stay in gateway logs"
            )
        if not self.channel_access_token or not self.channel_secret:
            self._set_fatal_error(
                "config_missing",
                "LINE_CHANNEL_ACCESS_TOKEN and LINE_CHANNEL_SECRET must be set",
                retryable=False,
            )
            return False

        # Prevent two profiles from running on the same channel access token.
        try:
            from gateway.status import acquire_scoped_lock
            # Use a hash of the token so we don't write the secret to disk.
            tok_hash = hashlib.sha256(self.channel_access_token.encode()).hexdigest()[:16]
            if not acquire_scoped_lock("line", tok_hash):
                self._set_fatal_error(
                    "lock_conflict",
                    "LINE channel already in use by another profile",
                    retryable=False,
                )
                return False
            self._lock_key = tok_hash
        except ImportError:
            self._lock_key = None

        self._client = _LineClient(self.channel_access_token, allow_push=self.automatic_push)

        # Best-effort: fetch our own bot userId for self-message filtering.
        # If the call fails (offline tests, transient 5xx) we fall back to
        # not filtering self-events; the cost is minor (LINE doesn't
        # actually echo our own messages back).
        try:
            self._bot_user_id = await self._client.get_bot_user_id()
        except Exception as exc:
            logger.debug("LINE: get_bot_user_id failed: %s", exc)
            self._bot_user_id = None

        # Spin up the aiohttp webhook server.
        try:
            from aiohttp import web
        except ImportError:
            self._set_fatal_error(
                "missing_dep",
                "aiohttp is required for the LINE adapter — install with `pip install aiohttp`",
                retryable=False,
            )
            return False

        self._app = web.Application(client_max_size=WEBHOOK_BODY_MAX_BYTES)
        self._app.router.add_post(self.webhook_path, self._handle_webhook)
        # Public health probe — useful for tunnel/proxy verification.
        self._app.router.add_get(f"{self.webhook_path}/health", self._handle_health)
        # Media serving endpoint.
        self._app.router.add_get(
            f"{DEFAULT_MEDIA_PATH_PREFIX}/{{token}}/{{filename}}",
            self._handle_media,
        )

        self._runner = web.AppRunner(self._app)
        try:
            await self._runner.setup()
            # SO_REUSEADDR is platform-dependent (mirrors the generic webhook
            # adapter, commits d542894ad/9420ad946):
            #   - macOS (BSD semantics): two wildcard/specific sockets with
            #     SO_REUSEADDR can silently split traffic — disable it there.
            #   - Linux: SO_REUSEADDR only permits rebinding past TIME_WAIT;
            #     disabling it would make a quick gateway restart fail to
            #     bind for up to ~60s — keep the default (enabled).
            self._site = web.TCPSite(
                self._runner,
                self.webhook_host,
                self.webhook_port,
                reuse_address=False if sys.platform == "darwin" else None,
            )
            await self._site.start()
        except OSError as exc:
            self._set_fatal_error(
                "bind_failed",
                "Could not bind LINE webhook on "
                f"{self.webhook_host or 'all IPv4+IPv6 interfaces'}:"
                f"{self.webhook_port}: {exc}",
                retryable=True,
            )
            return False

        self._mark_connected()
        logger.info("LINE: delivery policy automatic_push=%s durable_answers=%s coalesce_followups=%s",
                    self.automatic_push, self._cache._path is not None, self.coalesce_followups)
        logger.info(
            "LINE: webhook listening on %s:%s%s%s",
            self.webhook_host or "* (all interfaces, IPv4+IPv6)",
            self.webhook_port,
            self.webhook_path,
            f" (public: {self.public_base_url})" if self.public_base_url else "",
        )
        return True

    async def disconnect(self) -> None:
        self._mark_disconnected()

        for task in list(self._reply_token_tasks.values()):
            if not task.done():
                task.cancel()
        self._reply_token_tasks.clear()
        self._reply_tokens.clear()
        self._postback_inflight.clear()

        if self._site is not None:
            try:
                await self._site.stop()
            except Exception:
                pass
            self._site = None
        if self._runner is not None:
            try:
                await self._runner.cleanup()
            except Exception:
                pass
            self._runner = None
        self._app = None

        # Cleanup any tracked tempfiles.
        for path in list(self._media_temp_paths):
            try:
                os.unlink(path)
            except OSError:
                pass
        self._media_temp_paths.clear()
        self._media_tokens.clear()

        if self._lock_key:
            try:
                from gateway.status import release_scoped_lock
                release_scoped_lock("line", self._lock_key)
            except Exception:
                pass
            self._lock_key = None

    # ------------------------------------------------------------------
    # Webhook handlers
    # ------------------------------------------------------------------

    async def _handle_health(self, request) -> Any:
        from aiohttp import web
        return web.json_response({"status": "ok", "platform": "line"})

    async def _handle_webhook(self, request) -> Any:
        from aiohttp import web

        # Body cap defends against memory-exhaustion via crafted Content-Length
        # (aiohttp's client_max_size only applies to certain body modes).
        try:
            body = await request.read()
        except Exception as exc:
            logger.debug("LINE: read failed: %s", exc)
            return web.Response(status=400, text="bad request")
        if len(body) > WEBHOOK_BODY_MAX_BYTES:
            return web.Response(status=413, text="payload too large")

        signature = request.headers.get("X-Line-Signature", "")
        if not verify_line_signature(body, signature, self.channel_secret):
            return web.Response(status=401, text="invalid signature")

        try:
            payload = json.loads(body.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            return web.Response(status=400, text="bad json")

        events = payload.get("events", []) or []
        for event in events:
            try:
                await self._dispatch_event(event)
            except Exception:
                logger.exception("LINE: dispatch_event failed")

        return web.Response(status=200, text="ok")

    async def _dispatch_event(self, event: Dict[str, Any]) -> None:
        event_type = event.get("type")
        source = event.get("source") or {}
        webhook_event_id = event.get("webhookEventId", "") or ""

        # Dedup retries (LINE webhooks may be re-delivered).
        if webhook_event_id and self._dedup.is_duplicate(webhook_event_id):
            logger.debug("LINE: ignoring duplicate webhook event %s", webhook_event_id)
            return

        # Filter our own messages (self-echo).
        sender_user_id = source.get("userId", "")
        if self._bot_user_id and sender_user_id == self._bot_user_id:
            return

        # Allowlist gate.
        if not _allowed_for_source(
            source,
            allow_all=self.allow_all,
            user_ids=self.allowed_users,
            group_ids=self.allowed_groups,
            room_ids=self.allowed_rooms,
        ):
            logger.info("LINE: rejecting unauthorized source %s", source)
            return

        event_timestamp = event.get("timestamp")
        try:
            event_age_ms = max(0, int(time.time() * 1000) - int(event_timestamp))
        except (TypeError, ValueError):
            event_age_ms = -1
        chat_id, _chat_type = _resolve_chat(source)
        logger.info(
            "LINE: inbound accepted type=%s event=%s message=%s chat=%s redelivery=%s age_ms=%s",
            event_type,
            _line_id_fingerprint(webhook_event_id),
            _line_id_fingerprint((event.get("message") or {}).get("id")),
            _line_id_fingerprint(chat_id),
            bool((event.get("deliveryContext") or {}).get("isRedelivery")),
            event_age_ms,
        )

        if event_type == "message":
            await self._handle_message_event(event)
        elif event_type == "postback":
            await self._handle_postback_event(event)
        elif event_type in {"follow", "unfollow", "join", "leave"}:
            logger.info("LINE: lifecycle event %s from %s", event_type, source)
        else:
            logger.debug("LINE: ignoring event type %r", event_type)

    async def _handle_message_event(self, event: Dict[str, Any]) -> None:
        msg = event.get("message") or {}
        msg_type = msg.get("type", "")
        message_id = msg.get("id", "")
        reply_token = event.get("replyToken", "")
        source = event.get("source") or {}
        chat_id, chat_type = _resolve_chat(source)
        user_id = source.get("userId", "") or chat_id

        # A permanent recovery command: no model call, no saved reply token,
        # and no cross-chat lookup. It also finds answers cached after a lost token.
        if (chat_type == "dm" and self._client and reply_token
                and msg_type == "text" and (msg.get("text") or "").strip() == "กดรับคำตอบ"):
            self._cache.prune()
            candidates = [(rid, entry) for rid, entry in self._cache._entries.items()
                          if entry.chat_id == chat_id and entry.state in {State.READY, State.ERROR, State.PENDING}]
            candidates.sort(key=lambda pair: (pair[1].state is State.PENDING, pair[1].created_at))
            if candidates:
                rid = candidates[0][0]
                await self._handle_postback_event({**event, "postback": {"data": json.dumps(
                    {"action": "show_response", "request_id": rid})}})
            else:
                await self._client.reply(reply_token, [_text_message("ยังไม่มีคำตอบที่รอรับครับ กรุณาส่งคำถามได้เลย")])
            return

        # Stash the event-scoped reply token for outbound use.  The independent
        # deadline task also protects messages queued behind a long first turn:
        # it converts each expiring token into a postback recovery button.
        if chat_id and reply_token and not self._group_outbound_is_blocked(chat_id):
            self._store_reply_token(chat_id, message_id, reply_token)

        # Handle media inbound — fetch the binary, cache it, and surface a
        # vision-tool-friendly local path on the MessageEvent.
        media_urls: List[str] = []
        media_types: List[str] = []
        text = ""

        if msg_type == "text":
            text = msg.get("text", "") or ""
        elif msg_type in ("image", "audio", "video", "file"):
            local_path, media_type = await self._download_media(
                message_id,
                msg_type,
                filename=msg.get("fileName") or msg.get("file_name"),
            )
            if local_path:
                media_urls.append(local_path)
                media_types.append(media_type)
            text = f"[{msg_type}]"
        elif msg_type == "sticker":
            keywords = msg.get("keywords") or []
            text = f"[sticker: {', '.join(keywords)}]" if keywords else "[sticker]"
        elif msg_type == "location":
            title = msg.get("title", "")
            address = msg.get("address", "")
            text = f"[location: {title} {address}]".strip()
        else:
            text = f"[unsupported message type: {msg_type}]"

        # Best-effort typing indicator (DM only).
        if chat_type == "dm" and self._client:
            asyncio.create_task(self._client.loading(chat_id))

        source_obj = self.build_source(
            chat_id=chat_id,
            chat_type=chat_type,
            user_id=user_id,
            user_name=user_id,
            chat_name=chat_id,
        )

        event_obj = MessageEvent(
            text=text,
            message_type=_LINE_MESSAGE_TYPES.get(msg_type, MessageType.TEXT),
            source=source_obj,
            raw_message=event,
            message_id=message_id,
            media_urls=media_urls,
            media_types=media_types,
        )

        # Hindsight fire-and-forget — log group/room messages to memory without
        # blocking the agent.  DM messages are not logged here (they appear in
        # Hermes session history already).
        if chat_type in ("group", "room"):
            ts = time.strftime("%Y-%m-%dT%H:%M:%S%z", time.localtime())
            intent = _parse_intent(text)
            asyncio.create_task(
                asyncio.to_thread(
                    _hindsight_log_group_event,
                    chat_id=chat_id,
                    chat_type=chat_type,
                    user_id=user_id,
                    user_name=user_id,
                    text=text,
                    timestamp=ts,
                    parsed_intent=intent,
                    media_urls=media_urls or None,
                )
            )

        await self.handle_message(event_obj)

    async def _handle_postback_event(self, event: Dict[str, Any]) -> None:
        """User tapped the slow-LLM postback button — deliver cached payload."""
        postback = event.get("postback") or {}
        data = postback.get("data", "") or ""
        reply_token = event.get("replyToken", "")
        source = event.get("source") or {}
        chat_id, _ = _resolve_chat(source)

        # Slow-response recovery buttons are created only for one-to-one chats.
        # Reject groups, rooms, and malformed sources even if a future profile
        # accidentally disables the broader outbound block.
        if not _is_line_dm_chat(chat_id):
            self._group_outbound_is_blocked(chat_id)
            logger.warning(
                "LINE: ignored non-DM postback chat=%s",
                _line_id_fingerprint(chat_id),
            )
            return

        try:
            parsed = json.loads(data)
        except (TypeError, json.JSONDecodeError):
            return

        if parsed.get("action") != "show_response":
            return
        request_id = parsed.get("request_id", "")
        if not _is_valid_postback_request_id(request_id):
            logger.warning("LINE: ignored malformed postback request id")
            return

        self._cache.prune()
        entry = self._cache.get(request_id)
        if not self._client or not reply_token:
            return
        if not entry:
            logger.info("LINE: expired/unknown answer button chat=%s", _line_id_fingerprint(chat_id))
            try:
                await self._client.reply(reply_token, [_text_message(
                    "ปุ่มนี้หมดอายุแล้วครับ พิมพ์ กดรับคำตอบ เพื่อรับคำตอบที่ยังค้างอยู่ หรือส่งคำถามใหม่ได้เลย"
                )])
            except Exception as exc:
                logger.warning("LINE: expired-button reply failed: %s", type(exc).__name__)
            return

        # The random request ID is not authorization. Bind it to the exact DM
        # that created it so copied/forged postback payloads cannot retrieve a
        # different user's cached answer.
        if entry.chat_id != chat_id:
            logger.warning(
                "LINE: rejected cross-chat postback request=%s chat=%s",
                _line_id_fingerprint(request_id),
                _line_id_fingerprint(chat_id),
            )
            return
        if request_id in self._postback_inflight:
            logger.info(
                "LINE: ignored concurrent duplicate postback request=%s",
                _line_id_fingerprint(request_id),
            )
            return

        self._postback_inflight.add(request_id)
        try:
            if entry.state is State.READY:
                payload = _filter_line_dm_outbound(
                    chat_id,
                    entry.payload or "",
                    enabled=self.filter_dm_errors,
                    reasoning_allowed=chat_id in self.reasoning_allowed_users,
                )
                if payload is None:
                    self._cache.mark_delivered(request_id)
                    self._remove_pending_request(request_id)
                    return
                chunks = split_for_line(strip_markdown_preserving_urls(str(payload)))
                messages = [_text_message(c) for c in chunks][:LINE_MAX_MESSAGES_PER_CALL]
                try:
                    await self._client.reply(reply_token, messages)
                    self._cache.mark_delivered(request_id)
                    self._remove_pending_request(request_id)
                except Exception as exc:
                    logger.warning("LINE: postback reply failed: %s", type(exc).__name__)
                    if not self.automatic_push:
                        # Keep READY; a later tap supplies a fresh token.
                        return
                    try:
                        await self._client.push(chat_id, messages)
                        self._cache.mark_delivered(request_id)
                        self._remove_pending_request(request_id)
                    except Exception as exc2:
                        logger.error("LINE: postback push fallback failed: %s", exc2)
            elif entry.state is State.ERROR:
                text = _filter_line_dm_outbound(
                    chat_id,
                    str(entry.payload or self.interrupted_text),
                    enabled=self.filter_dm_errors,
                    reasoning_allowed=chat_id in self.reasoning_allowed_users,
                ) or self.interrupted_text
                try:
                    await self._client.reply(reply_token, [
                        _text_message(chunk) for chunk in split_for_line(text)
                    ][:LINE_MAX_MESSAGES_PER_CALL])
                    self._cache.mark_delivered(request_id)
                    self._remove_pending_request(request_id)
                except Exception as exc:
                    logger.warning("LINE: postback ERROR reply failed: %s", exc)
            elif entry.state is State.DELIVERED:
                try:
                    await self._client.reply(reply_token, [_text_message(self.delivered_text)])
                except Exception:
                    pass
            elif entry.state is State.PENDING:
                # Keep the original fetch card usable. Reposting it on every
                # early tap creates a chat loop without making the answer ready.
                # The loading indicator acknowledges the tap without adding
                # another message, consuming the card, or starting a model turn.
                logger.info(
                    "LINE: answer still pending; kept original fetch card request=%s",
                    _line_id_fingerprint(request_id),
                )
                await self._client.loading(chat_id)
        finally:
            self._postback_inflight.discard(request_id)

    async def _download_media(
        self,
        message_id: str,
        msg_type: str,
        *,
        filename: Optional[str] = None,
    ) -> Tuple[Optional[str], str]:
        if not self._client or not message_id:
            return None, ""
        try:
            data = await self._client.fetch_content(message_id)
        except Exception as exc:
            logger.warning("LINE: failed to fetch %s content for %s: %s", msg_type, message_id, exc)
            return None, ""
        ext = {
            "image": ".jpg",
            "audio": ".m4a",
            "video": ".mp4",
            "file": ".bin",
        }.get(msg_type, ".bin")
        try:
            if msg_type == "image":
                return cache_image_from_bytes(data, ext=ext), "image/jpeg"
            if msg_type == "audio":
                media_type = mimetypes.guess_type(f"audio{ext}")[0] or "audio/mp4"
                return cache_audio_from_bytes(data, ext=ext), media_type
            if msg_type == "video":
                media_type = mimetypes.guess_type(f"video{ext}")[0] or "video/mp4"
                return cache_video_from_bytes(data, ext=ext), media_type
            document_name = filename or f"line_file{ext}"
            document_type = mimetypes.guess_type(document_name)[0]
            # A LINE ``file`` event is a document even when the OS MIME table
            # calls the extension an image (notably ``.dxf`` ->
            # ``image/vnd.dxf``). Preserve document semantics so the gateway
            # does not send CAD files to vision_analyze as raster images.
            if not document_type or document_type.startswith(("image/", "audio/", "video/")):
                document_type = "application/octet-stream"
            return (
                cache_document_from_bytes(data, document_name),
                document_type,
            )
        except Exception as exc:
            logger.warning("LINE: failed to cache %s payload: %s", msg_type, exc)
            return None, ""

    # ------------------------------------------------------------------
    # Outbound send (text)
    # ------------------------------------------------------------------

    def _group_outbound_is_blocked(
        self, chat_id: str, content: Optional[str] = None
    ) -> bool:
        """Enforce the listening-only group policy and clear send state."""
        is_group = _is_line_group_chat(chat_id)
        leaked_silence_meta = is_group and _is_line_group_silence_meta(content)
        if not is_group or (not self.block_group_outbound and not leaked_silence_meta):
            return False
        self._reply_tokens.pop(chat_id, None)
        for key, task in list(self._reply_token_tasks.items()):
            if key[0] == chat_id:
                self._reply_token_tasks.pop(key, None)
                if not task.done():
                    task.cancel()
        for key, pending_rid in list(self._pending_buttons.items()):
            if key[0] == chat_id:
                self._pending_buttons.pop(key, None)
                self._cache.set_error(pending_rid, "LINE group outbound blocked by policy")
        reason = "silent-observer-meta" if leaked_silence_meta else "group-policy"
        logger.warning(
            "LINE: blocked outbound group message at gateway policy boundary "
            "chat=%s reason=%s",
            chat_id,
            reason,
        )
        return True

    async def send(
        self,
        chat_id: str,
        content: str,
        reply_to: Optional[str] = None,
        metadata: Optional[Dict[str, Any]] = None,
    ) -> SendResult:
        if self._group_outbound_is_blocked(chat_id, content):
            return _blocked_group_send_result()
        if not self._client:
            return SendResult(success=False, error="LINE adapter not connected")

        content = _filter_line_dm_outbound(
            chat_id,
            content,
            enabled=self.filter_dm_errors,
            reasoning_allowed=chat_id in self.reasoning_allowed_users,
        )
        if content is None:
            return SendResult(success=True, message_id="line-policy:dm-noise-filtered")

        # System busy-acks (interrupting / queued / steered) bypass the
        # postback cache and route directly to LINE so they reach the user
        # as visible bubbles. Source: PR #18153.
        if _is_system_bypass(content):
            return await self._send_text_chunks(
                chat_id, content, force_push=False, reply_to=reply_to
            )

        # If the chat has a PENDING postback button outstanding, route the
        # response into the cache for the user to fetch via tap.
        pending_rid = self._pending_request_for(chat_id, reply_to)
        if pending_rid:
            self._cache.set_ready(pending_rid, content, message_id=reply_to)
            return SendResult(success=True, message_id=pending_rid)

        return await self._send_text_chunks(
            chat_id, content, force_push=False, reply_to=reply_to
        )

    async def _send_text_chunks(
        self,
        chat_id: str,
        content: str,
        *,
        force_push: bool,
        reply_to: Optional[str] = None,
    ) -> SendResult:
        if self._group_outbound_is_blocked(chat_id, content):
            return _blocked_group_send_result()
        if not self._client:
            return SendResult(success=False, error="LINE adapter not connected")

        chunks = split_for_line(strip_markdown_preserving_urls(content))
        if not chunks:
            return SendResult(success=True, message_id=None)
        messages = [_text_message(c) for c in chunks][:LINE_MAX_MESSAGES_PER_CALL]

        token, used_reply = self._consume_reply_token(chat_id, reply_to)
        if used_reply and not force_push:
            try:
                await self._client.reply(token, messages)
                logger.info(
                    "LINE: reply delivered chat=%s message=%s",
                    _line_id_fingerprint(chat_id),
                    _line_id_fingerprint(reply_to),
                )
                return SendResult(success=True, message_id=token)
            except Exception as exc:
                logger.info("LINE: reply token rejected (%s); falling back to push", exc)
                # fall through to push

        if not self.automatic_push:
            rid = self._cache.register_pending(chat_id)
            self._cache.set_ready(rid, content)
            logger.info("LINE: answer cached without push chat=%s rid=%s",
                        _line_id_fingerprint(chat_id), _line_id_fingerprint(rid))
            return SendResult(success=True, message_id=rid,
                              raw_response={"delivery": "cached", "delivered": False})
        try:
            await self._client.push(chat_id, messages)
            return SendResult(success=True, message_id=None)
        except Exception as exc:
            logger.error("LINE: push send failed: %s", exc)
            return SendResult(success=False, error=str(exc))

    def _store_reply_token(self, chat_id: str, message_id: str, token: str) -> str:
        """Store one event-scoped token and join any open DM answer burst."""
        token_key = message_id or f"event-{uuid.uuid4().hex}"
        bucket = self._reply_tokens.setdefault(chat_id, {})
        bucket[token_key] = (token, time.time() + LINE_REPLY_TOKEN_TTL_SECONDS)

        # There is one fetch card per DM burst. Any follow-up received before
        # that card is consumed becomes another expected response on the same
        # request, including when the earlier answers were already READY.
        open_request_id = self._cache.find_open_for_chat(
                chat_id, max_age_seconds=self.coalesce_followup_window_seconds
            ) if self.coalesce_followups else None
        if (
            open_request_id
            and open_request_id not in self._postback_inflight
            and self._cache.link_message(open_request_id, token_key)
        ):
            self._pending_buttons[(chat_id, token_key)] = open_request_id
            self._consume_reply_token(chat_id, token_key)
            logger.info(
                "LINE: joined follow-up to slow-response burst chat=%s message=%s rid=%s",
                _line_id_fingerprint(chat_id),
                _line_id_fingerprint(token_key),
                _line_id_fingerprint(open_request_id),
            )
            return token_key

        if self.slow_response_threshold > 0 and _is_line_dm_chat(chat_id):
            task_key = (chat_id, token_key)
            previous = self._reply_token_tasks.pop(task_key, None)
            if previous and not previous.done():
                previous.cancel()
            self._reply_token_tasks[task_key] = asyncio.create_task(
                self._arm_slow_postback(chat_id, token_key)
            )
        return token_key

    def _cancel_reply_token_task(self, chat_id: str, token_key: str) -> None:
        task = self._reply_token_tasks.pop((chat_id, token_key), None)
        if task and task is not asyncio.current_task() and not task.done():
            task.cancel()

    def _consume_reply_token(
        self,
        chat_id: str,
        reply_to: Optional[str] = None,
    ) -> Tuple[str, bool]:
        """Consume the reply token for ``reply_to``, or the oldest token.

        Returns ``(token, used_reply)``.
        """
        bucket = self._reply_tokens.get(chat_id)
        if not bucket:
            return "", False

        candidate_keys = [reply_to] if reply_to else list(bucket.keys())
        now = time.time()
        for token_key in candidate_keys:
            if not token_key or token_key not in bucket:
                continue
            token, expires_at = bucket.pop(token_key)
            self._cancel_reply_token_task(chat_id, token_key)
            if not bucket:
                self._reply_tokens.pop(chat_id, None)
            if token and now < expires_at:
                return token, True
            if reply_to:
                return "", False
        return "", False

    def _pending_request_for(
        self,
        chat_id: str,
        reply_to: Optional[str],
    ) -> Optional[str]:
        if reply_to:
            return self._pending_buttons.get((chat_id, reply_to))
        for (pending_chat, _message_id), request_id in self._pending_buttons.items():
            if pending_chat == chat_id:
                return request_id
        return None

    def _remove_pending_request(self, request_id: str) -> None:
        for key, pending_id in list(self._pending_buttons.items()):
            if pending_id == request_id:
                self._pending_buttons.pop(key, None)

    async def _arm_slow_postback(self, chat_id: str, message_id: str) -> None:
        """Convert all outstanding tokens in one DM burst into one fetch button."""
        task_key = (chat_id, message_id)
        try:
            await asyncio.sleep(self.slow_response_threshold)
            if task_key in self._pending_buttons or not self._client:
                return

            open_request_id = self._cache.find_open_for_chat(
                chat_id, max_age_seconds=self.coalesce_followup_window_seconds
            ) if self.coalesce_followups else None
            if (
                open_request_id
                and open_request_id not in self._postback_inflight
                and self._cache.link_message(open_request_id, message_id)
            ):
                self._pending_buttons[task_key] = open_request_id
                self._consume_reply_token(chat_id, message_id)
                return

            bucket = self._reply_tokens.get(chat_id) or {}
            burst_message_ids = list(bucket.keys()) if self.coalesce_followups else [message_id]
            token, used = self._consume_reply_token(chat_id, message_id)
            if not used:
                return
            request_id = self._cache.register_pending(chat_id)
            for burst_message_id in burst_message_ids:
                if not self._cache.link_message(request_id, burst_message_id):
                    continue
                self._pending_buttons[(chat_id, burst_message_id)] = request_id
                if burst_message_id != message_id:
                    # The single card replaces every still-unused reply token
                    # in this burst; cancel their independent timers so they
                    # cannot emit duplicate cards later.
                    self._consume_reply_token(chat_id, burst_message_id)
            message = build_postback_button_message(
                self.pending_text, self.button_label, request_id
            )
            try:
                await self._client.reply(token, [message])
                logger.info(
                    "LINE: sent coalesced slow-response button chat=%s message=%s rid=%s count=%d",
                    _line_id_fingerprint(chat_id),
                    _line_id_fingerprint(message_id),
                    _line_id_fingerprint(request_id),
                    len(burst_message_ids),
                )
            except Exception as exc:
                logger.warning("LINE: slow-response button send failed: %s", exc)
                self._remove_pending_request(request_id)
                self._cache.set_error(request_id, self.interrupted_text)
        except asyncio.CancelledError:
            raise
        finally:
            current = self._reply_token_tasks.get(task_key)
            if current is asyncio.current_task():
                self._reply_token_tasks.pop(task_key, None)

    async def send_typing(self, chat_id: str, metadata=None) -> None:
        """Trigger LINE's loading-animation indicator (DM only)."""
        if self._client and chat_id and not self._group_outbound_is_blocked(chat_id):
            await self._client.loading(chat_id)

    async def get_chat_info(self, chat_id: str) -> Dict[str, Any]:
        """Best-effort chat info derived from the chat_id prefix.

        LINE's chat-info APIs are limited and per-source-type — instead of
        chasing them we infer from the well-known ID prefixes:
        ``U`` = user (1:1), ``C`` = group, ``R`` = room. The agent only
        needs ``name`` + ``type`` from this method.
        """
        prefix = (chat_id or "")[:1]
        chat_type = {"U": "dm", "C": "group", "R": "channel"}.get(prefix, "dm")
        return {"name": chat_id or "", "type": chat_type}

    def format_message(self, content: str) -> str:
        """Strip Markdown that LINE can't render. URLs are preserved."""
        return strip_markdown_preserving_urls(content)

    # ------------------------------------------------------------------
    # Slow-LLM postback button — driven by _keep_typing
    # ------------------------------------------------------------------

    async def _keep_typing(self, chat_id: str, *args, **kwargs) -> None:
        """Keep the loading indicator alive; token deadlines are event-scoped."""
        if self._group_outbound_is_blocked(chat_id):
            return
        await super()._keep_typing(chat_id, *args, **kwargs)

    async def interrupt_session_activity(self, session_key: str, chat_id: str) -> None:
        """Resolve any orphan PENDING postback so the button doesn't loop."""
        await super().interrupt_session_activity(session_key, chat_id)
        for key, request_id in list(self._pending_buttons.items()):
            if key[0] == chat_id:
                self._pending_buttons.pop(key, None)
                self._cache.set_error(request_id, self.interrupted_text)

    async def on_processing_complete(self, event: MessageEvent, outcome: ProcessingOutcome) -> None:
        await super().on_processing_complete(event, outcome)
        if outcome not in {ProcessingOutcome.FAILURE, ProcessingOutcome.CANCELLED}:
            return
        # A failed turn must not leave a spinner forever, nor terminate a
        # different queued request in the same DM.
        chat_id = event.source.chat_id
        for message_id in {event.message_id, getattr(event, "_final_response_message_id", None)}:
            if not message_id:
                continue
            request_id = self._pending_buttons.get((chat_id, message_id))
            if request_id:
                self._cache.set_error(request_id, self.interrupted_text)

    # ------------------------------------------------------------------
    # Outbound media (image / voice / video)
    # ------------------------------------------------------------------

    def _register_media(self, file_path: str, *, cleanup: bool = False) -> str:
        """Register a local file for HTTPS serving; return the URL token."""
        # Evict expired tokens first.
        now = time.time()
        for token in list(self._media_tokens.keys()):
            path, exp = self._media_tokens[token]
            if now > exp:
                self._media_tokens.pop(token, None)
                if path in self._media_temp_paths:
                    self._media_temp_paths.discard(path)
                    try:
                        os.unlink(path)
                    except OSError:
                        pass

        resolved = str(Path(file_path).resolve())
        token = secrets.token_urlsafe(32)
        self._media_tokens[token] = (resolved, now + self._media_ttl)
        if cleanup:
            self._media_temp_paths.add(resolved)
        return token

    def _media_url(self, token: str, filename: str) -> str:
        """Build the public HTTPS URL for a media token. PR #8398 style."""
        if self.public_base_url:
            base = self.public_base_url
        else:
            # A wildcard/dual-stack bind has no fetchable hostname; the
            # _missing_public_url guard should have caught this earlier.
            # Fall back to localhost so the URL is at least well-formed.
            host = self.webhook_host
            if host is None or host in _WILDCARD_HOSTS:
                host = "127.0.0.1"
            port = self.webhook_port
            if port == 443:
                base = f"https://{host}"
            else:
                base = f"https://{host}:{port}"
        safe_name = _urlquote(filename, safe="")
        return f"{base}{DEFAULT_MEDIA_PATH_PREFIX}/{token}/{safe_name}"

    def _missing_public_url(self) -> bool:
        """True when outbound media cannot work: no LINE_PUBLIC_URL and the
        bind host is a wildcard (or the dual-stack ``None`` default), i.e.
        not an address LINE's fetchers could ever reach."""
        if self.public_base_url:
            return False
        return self.webhook_host is None or self.webhook_host in _WILDCARD_HOSTS

    async def _handle_media(self, request) -> Any:
        """Serve a registered local file over HTTPS for LINE's media URLs.

        Defence-in-depth: even though ``_register_media`` is only called
        from trusted internal code, we recheck the resolved path against
        an allowed-roots set before serving. Sources allowed:
        ``tempfile.gettempdir()``, ``/tmp`` (which resolves to
        ``/private/tmp`` on macOS), and ``HERMES_HOME``. PR #8398.
        """
        from aiohttp import web

        token = request.match_info["token"]
        entry = self._media_tokens.get(token)
        if not entry:
            return web.Response(status=404, text="not found")

        file_path, expires_at = entry
        if time.time() > expires_at:
            self._media_tokens.pop(token, None)
            return web.Response(status=410, text="gone")

        path = Path(file_path)
        if not path.exists() or not path.is_file():
            return web.Response(status=404, text="not found")

        try:
            from hermes_constants import get_hermes_home
            hermes_home = Path(get_hermes_home()).resolve()
        except Exception:
            hermes_home = Path.home().joinpath(".hermes").resolve()

        allowed_roots = {
            Path(tempfile.gettempdir()).resolve(),
            Path("/tmp").resolve(),  # → /private/tmp on macOS
            hermes_home,
        }
        resolved = path.resolve()
        if not any(_is_relative_to(resolved, r) for r in allowed_roots):
            logger.warning("LINE: refusing to serve outside allowed roots: %s", resolved)
            return web.Response(status=403, text="forbidden")

        content_type, _ = mimetypes.guess_type(str(path))
        return web.FileResponse(
            path,
            headers={"Content-Type": content_type or "application/octet-stream"},
        )

    async def send_image_file(
        self,
        chat_id: str,
        image_path: str,
        caption: Optional[str] = None,
        metadata: Optional[Dict[str, Any]] = None,
    ) -> SendResult:
        path = Path(image_path)
        if not path.exists() or not path.is_file():
            return SendResult(success=False, error=f"image file not found: {image_path}")
        if path.stat().st_size > LINE_IMAGE_MAX_BYTES:
            return SendResult(success=False, error="image exceeds 10 MB LINE limit")
        if not self._client:
            return SendResult(success=False, error="LINE adapter not connected")
        if self._missing_public_url():
            return SendResult(
                success=False,
                error="LINE_PUBLIC_URL must be set to send images "
                "(LINE only accepts publicly reachable HTTPS URLs)",
            )

        token = self._register_media(str(path.resolve()))
        url = self._media_url(token, path.name)
        if not url.lower().startswith("https://"):
            return SendResult(success=False, error=f"LINE image URL must be HTTPS: {url}")
        msgs: List[Dict[str, Any]] = [_image_message(url)]
        if caption:
            msgs.append(_text_message(caption))
        return await self._send_messages(chat_id, msgs)

    async def send_voice(
        self,
        chat_id: str,
        audio_path: str,
        duration_ms: int = 1000,
        metadata: Optional[Dict[str, Any]] = None,
    ) -> SendResult:
        path = Path(audio_path)
        if not path.exists() or not path.is_file():
            return SendResult(success=False, error=f"audio file not found: {audio_path}")
        if path.stat().st_size > LINE_AV_MAX_BYTES:
            return SendResult(success=False, error="audio exceeds 200 MB LINE limit")
        if not self._client:
            return SendResult(success=False, error="LINE adapter not connected")
        if self._missing_public_url():
            return SendResult(
                success=False,
                error="LINE_PUBLIC_URL must be set to send audio",
            )

        token = self._register_media(str(path.resolve()))
        url = self._media_url(token, path.name)
        return await self._send_messages(chat_id, [_audio_message(url, duration_ms)])

    async def send_video(
        self,
        chat_id: str,
        video_path: str,
        preview_path: Optional[str] = None,
        metadata: Optional[Dict[str, Any]] = None,
    ) -> SendResult:
        path = Path(video_path)
        if not path.exists() or not path.is_file():
            return SendResult(success=False, error=f"video file not found: {video_path}")
        if path.stat().st_size > LINE_AV_MAX_BYTES:
            return SendResult(success=False, error="video exceeds 200 MB LINE limit")
        if not self._client:
            return SendResult(success=False, error="LINE adapter not connected")
        if self._missing_public_url():
            return SendResult(
                success=False,
                error="LINE_PUBLIC_URL must be set to send video",
            )

        # LINE requires a previewImageUrl. Use one if supplied, otherwise
        # write a stdlib 1×1 PNG to /tmp and serve it. PR #8398.
        if preview_path and Path(preview_path).is_file():
            preview_token = self._register_media(str(Path(preview_path).resolve()))
            preview_filename = Path(preview_path).name
        else:
            tmp = tempfile.NamedTemporaryFile(suffix=".png", delete=False)
            try:
                tmp.write(_FALLBACK_PNG_PREVIEW)
                tmp.flush()
                tmp.close()
                preview_token = self._register_media(tmp.name, cleanup=True)
                preview_filename = "preview.png"
            except Exception:
                try:
                    os.unlink(tmp.name)
                except OSError:
                    pass
                raise

        video_token = self._register_media(str(path.resolve()))
        video_url = self._media_url(video_token, path.name)
        preview_url = self._media_url(preview_token, preview_filename)
        return await self._send_messages(chat_id, [_video_message(video_url, preview_url)])

    async def _send_messages(
        self,
        chat_id: str,
        messages: List[Dict[str, Any]],
    ) -> SendResult:
        """Send already-built message objects, batched at 5/call."""
        if self._group_outbound_is_blocked(chat_id):
            return _blocked_group_send_result()
        if not self._client:
            return SendResult(success=False, error="LINE adapter not connected")
        if self.filter_dm_errors and _is_line_dm_chat(chat_id):
            filtered_messages: List[Dict[str, Any]] = []
            for message in messages:
                if message.get("type") != "text":
                    filtered_messages.append(message)
                    continue
                filtered_text = _filter_line_dm_outbound(
                    chat_id,
                    str(message.get("text") or ""),
                    enabled=True,
                    reasoning_allowed=chat_id in self.reasoning_allowed_users,
                )
                if filtered_text is not None:
                    filtered_messages.append({**message, "text": filtered_text})
            messages = filtered_messages
        if not messages:
            return SendResult(success=True, message_id="line-policy:dm-noise-filtered")

        first_batch = messages[:LINE_MAX_MESSAGES_PER_CALL]
        rest = messages[LINE_MAX_MESSAGES_PER_CALL:]

        # First batch: try reply token, fall back to push.
        token, used_reply = self._consume_reply_token(chat_id)
        if used_reply:
            try:
                await self._client.reply(token, first_batch)
            except Exception as exc:
                logger.info("LINE: reply token rejected (%s); falling back to push", exc)
                try:
                    await self._client.push(chat_id, first_batch)
                except Exception as exc2:
                    return SendResult(success=False, error=str(exc2))
        else:
            try:
                await self._client.push(chat_id, first_batch)
            except Exception as exc:
                return SendResult(success=False, error=str(exc))

        # Subsequent batches: always push (reply token is single-use).
        while rest:
            batch = rest[:LINE_MAX_MESSAGES_PER_CALL]
            rest = rest[LINE_MAX_MESSAGES_PER_CALL:]
            try:
                await self._client.push(chat_id, batch)
            except Exception as exc:
                logger.warning("LINE: push for follow-up batch failed: %s", exc)
                return SendResult(success=False, error=str(exc))

        return SendResult(success=True, message_id=None)


def _is_relative_to(child: Path, parent: Path) -> bool:
    """Backport for Path.is_relative_to (Python 3.9+) — defensive against
    cwd-resolution differences across CI runners."""
    try:
        return child.resolve().is_relative_to(parent.resolve())
    except (AttributeError, ValueError):
        try:
            child.resolve().relative_to(parent.resolve())
            return True
        except ValueError:
            return False


# ---------------------------------------------------------------------------
# Plugin entry-point hooks
# ---------------------------------------------------------------------------

def check_requirements() -> bool:
    """Plugin gate: require credentials AND aiohttp at runtime."""
    if not _get_scoped_secret("LINE_CHANNEL_ACCESS_TOKEN"):
        return False
    if not _get_scoped_secret("LINE_CHANNEL_SECRET"):
        return False
    try:
        import aiohttp  # noqa: F401
    except ImportError:
        return False
    return True


def validate_config(config) -> bool:
    extra = getattr(config, "extra", {}) or {}
    has_token = bool(
        _get_scoped_secret("LINE_CHANNEL_ACCESS_TOKEN") or extra.get("channel_access_token")
    )
    has_secret = bool(
        _get_scoped_secret("LINE_CHANNEL_SECRET") or extra.get("channel_secret")
    )
    return has_token and has_secret


def is_connected(config) -> bool:
    """Surface in ``hermes status`` even before the adapter is instantiated."""
    return validate_config(config)


def _env_enablement() -> Optional[Dict[str, Any]]:
    """Auto-seed PlatformConfig.extra from env-only setups.

    Lets ``hermes status`` reflect a LINE configuration that lives entirely
    in ``.env`` without a ``platforms.line`` block in ``config.yaml``.
    Mirrors the IRC plugin's pattern.
    """
    if not (_get_scoped_secret("LINE_CHANNEL_ACCESS_TOKEN") and _get_scoped_secret("LINE_CHANNEL_SECRET")):
        return None
    seeded: Dict[str, Any] = {}
    if os.getenv("LINE_PORT"):
        try:
            seeded["port"] = int(os.environ["LINE_PORT"])
        except ValueError:
            pass
    if os.getenv("LINE_HOST"):
        seeded["host"] = os.environ["LINE_HOST"]
    if os.getenv("LINE_PUBLIC_URL"):
        seeded["public_url"] = os.environ["LINE_PUBLIC_URL"]
    if os.getenv("LINE_HOME_CHANNEL"):
        seeded["home_channel"] = os.environ["LINE_HOME_CHANNEL"]
    return seeded or {}


async def _standalone_send(
    pconfig,
    chat_id: str,
    message: str,
    *,
    thread_id: Optional[str] = None,
    media_files: Optional[List[str]] = None,
    force_document: bool = False,
) -> Dict[str, Any]:
    """Out-of-process push delivery for cron jobs running detached from the gateway.

    Without this hook ``deliver=line`` cron jobs fail with ``no live adapter``
    when cron runs as its own process. We always Push (reply tokens require
    an inbound webhook event we don't have in this path).

    ``thread_id`` is accepted for signature parity but ignored — LINE has
    no native thread primitive on the channel-side API. ``media_files``
    likewise: cron-side media delivery requires a publicly-reachable URL,
    which the standalone path can't construct without binding the webhook
    server, so we send a text reference instead.
    """
    extra = getattr(pconfig, "extra", {}) or {}
    block_group_outbound = _truthy_env(
        "LINE_BLOCK_GROUP_OUTBOUND",
        bool(extra.get("block_group_outbound", False)),
    )
    if _is_line_group_chat(chat_id) and (
        block_group_outbound or _is_line_group_silence_meta(message)
    ):
        logger.warning(
            "LINE: blocked standalone outbound group message at gateway policy boundary chat=%s",
            chat_id,
        )
        return {
            "success": True,
            "message_id": "line-policy:group-outbound-blocked",
            "blocked": True,
        }
    filter_dm_errors = _truthy_env(
        "LINE_FILTER_DM_ERRORS",
        bool(extra.get("filter_dm_errors", True)),
    )
    reasoning_allowed_users = _csv_set(
        os.getenv("LINE_REASONING_ALLOWED_USERS", "")
    ) | set(extra.get("reasoning_allowed_users", []))
    token = (
        _get_scoped_secret("LINE_CHANNEL_ACCESS_TOKEN")
        or extra.get("channel_access_token", "")
    )
    if not token or not chat_id:
        return {"error": "LINE standalone send: missing token or chat_id"}

    filtered = _filter_line_dm_outbound(
        chat_id,
        message or "",
        enabled=filter_dm_errors,
        reasoning_allowed=chat_id in reasoning_allowed_users,
    )
    if filtered is None:
        return {
            "success": True,
            "message_id": "line-policy:dm-noise-filtered",
            "filtered": True,
        }
    plain = strip_markdown_preserving_urls(filtered)
    chunks = split_for_line(plain) or [""]
    messages = [_text_message(c) for c in chunks][:LINE_MAX_MESSAGES_PER_CALL]
    if media_files:
        # Tack on a hint so the recipient knows media was generated but not delivered.
        messages.append(_text_message(f"[{len(media_files)} attachment(s) generated; not deliverable from cron]"))
        messages = messages[:LINE_MAX_MESSAGES_PER_CALL]

    if not extra.get("automatic_push", True):
        return {"success": False, "error": "Automatic LINE push is disabled by policy", "blocked": True}
    client = _LineClient(token)
    try:
        await client.push(chat_id, messages)
        return {"success": True, "message_id": None}
    except Exception as exc:
        return {"error": str(exc)}


def interactive_setup() -> None:
    """Minimal stdin wizard for ``hermes setup line``.

    Mirrors the irc/teams style: prompts for the two required vars, plus
    one optional public URL. Writes to ``~/.hermes/.env`` via ``hermes_cli.config``.
    """
    print()
    print("LINE Messaging API setup")
    print("------------------------")
    print("Create a Messaging API channel at https://developers.line.biz/console/")
    print("then copy the values below.")
    print()

    try:
        from hermes_cli.config import get_env_value as _get_env, save_env_value as _set_env
    except ImportError:
        print("hermes_cli.config not available; set LINE_* vars manually in ~/.hermes/.env")
        return

    def _prompt(var: str, prompt: str, *, secret: bool = False) -> None:
        existing = _get_env(var) if callable(_get_env) else None
        suffix = " [keep current]" if existing else ""
        try:
            if secret:
                from hermes_cli.secret_prompt import masked_secret_prompt
                value = masked_secret_prompt(f"{prompt}{suffix}: ")
            else:
                value = input(f"{prompt}{suffix}: ").strip()
        except (EOFError, KeyboardInterrupt):
            print()
            return
        if value:
            _set_env(var, value)

    _prompt("LINE_CHANNEL_ACCESS_TOKEN", "Channel access token", secret=True)
    _prompt("LINE_CHANNEL_SECRET", "Channel secret", secret=True)
    _prompt("LINE_PUBLIC_URL", "Public HTTPS base URL (optional, e.g. https://my-tunnel.example.com)")
    _prompt("LINE_ALLOWED_USERS", "Allowed user IDs (comma-separated; blank=skip)")
    print("Done. Set the webhook URL in the LINE console to "
          "<your-public-url>/line/webhook and enable 'Use webhook'.")


def register(ctx) -> None:
    """Plugin entry point — called by the Hermes plugin system at startup."""
    ctx.register_platform(
        name="line",
        label="LINE",
        adapter_factory=lambda cfg: LineAdapter(cfg),
        check_fn=check_requirements,
        validate_config=validate_config,
        is_connected=is_connected,
        required_env=["LINE_CHANNEL_ACCESS_TOKEN", "LINE_CHANNEL_SECRET"],
        install_hint="pip install aiohttp",
        setup_fn=interactive_setup,
        env_enablement_fn=_env_enablement,
        cron_deliver_env_var="LINE_HOME_CHANNEL",
        standalone_sender_fn=_standalone_send,
        allowed_users_env="LINE_ALLOWED_USERS",
        allow_all_env="LINE_ALLOW_ALL_USERS",
        # LINE per-bubble cap is 5000; smart-chunker uses 4500.
        max_message_length=LINE_SAFE_BUBBLE_CHARS,
        emoji="💚",
        pii_safe=False,
        allow_update_command=True,
        platform_hint=(
            "You are chatting via LINE Messaging API. LINE does NOT render "
            "Markdown — text bubbles show ** and # literally. Bare URLs are "
            "auto-linked, but \\[label\\](url) syntax is not. Each text bubble "
            "is capped at 5000 characters and at most 5 bubbles are sent per "
            "reply, so keep responses concise. Image/audio/video sending "
            "requires LINE_PUBLIC_URL configured to a publicly reachable HTTPS "
            "host. Slow responses surface a 'Get answer' button the user taps "
            "to fetch the reply via a fresh free token."
        ),
    )
