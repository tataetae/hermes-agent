"""The local engine's live state, as a chat can show it.

Strata publishes its queue, its slots, its cache and its measured rates on ``/metrics``,
behind the same bearer key the provider already uses.  The provider's base URL points at
the clamp proxy that fronts the engine, and the proxy relays ``/metrics`` verbatim, so a
turn can read the engine's own numbers without a second endpoint and without a restart.

Fail-open throughout: an engine that is down, a key that is missing or a slow answer all
yield ``None``, and the caller then omits the estimate rather than showing a wrong one.
"""

from __future__ import annotations

import json
import os
import threading
import time
import urllib.error
import urllib.request
from typing import Any, Optional

# The wait notice polls about once a second; the engine's own numbers move on the scale of
# seconds, so a short cache keeps the notice cheap without making it stale.
_TTL_S = 10.0
_QUEUE_TTL_S = 5.0

_lock = threading.Lock()
_cache: dict[str, tuple[float, Optional[dict[str, Any]]]] = {}
_queue_cache: dict[str, tuple[float, Optional[dict[str, Any]]]] = {}


def _local_engine_key() -> str:
    """The engine's bearer key, for the case where the caller has none.

    The chat path is a *local* provider, so the key lives on this box: ``STRATA_API_KEY`` in
    the environment, else the first entry of ``~/.config/opencode/strata.key`` (the engine
    accepts a comma-separated list; a bearer token is ONE value).  Without this the /metrics
    probe answered 401 and the wait notice fell back to the generic "waiting on provider"
    even though the engine was right there.
    """
    key = (os.environ.get("STRATA_API_KEY") or "").strip()
    if key:
        return key.split(",")[0].strip()
    try:
        with open(os.path.expanduser("~/.config/opencode/strata.key"), encoding="utf-8") as fh:
            return fh.read().strip().split(",")[0].strip()
    except OSError:
        return ""


def _metrics_url(base_url: str) -> str:
    """The ``/metrics`` URL of the engine behind a provider base URL."""
    base = (base_url or "").strip().rstrip("/")
    return base.removesuffix("/v1") + "/metrics"


def _summarise(payload: dict[str, Any]) -> dict[str, Any]:
    """The engine's own numbers, reduced to what a chat has use for."""
    live = payload.get("live") or {}
    engine = payload.get("engine") or {}
    totals = payload.get("totals") or {}
    cache = payload.get("conversation_cache") or {}
    requests = int(totals.get("requests") or 0)
    mean_service = None
    if requests > 0:
        spent = float(totals.get("prompt_ms") or 0) + float(totals.get("decode_ms") or 0)
        mean_service = spent / 1000.0 / requests
    slots = live.get("slots") or []
    busy = sum(1 for s in slots if (s.get("state") or "idle") != "idle")
    running = int(live.get("running") or 0)
    return {
        "state": live.get("state"),
        "running": running,
        "waiting": int(live.get("waiting") or 0),
        "admitting": int(live.get("admitting") or 0),
        "queued": int(live.get("queued") or 0),
        "busy_slots": busy,
        "total_slots": int(live.get("parallel") or engine.get("batch_slots") or 1),
        # The requests in flight that do NOT hold a slot: the ones a new arrival waits behind.
        # The engine's own ``waiting`` / ``admitting`` counters each name one phase of that
        # queue (a request in the control-line queue, a request that gave the lines back), so
        # neither is the depth on its own; this is.
        "depth": max(0, running - busy),
        "prefill_tok_s": live.get("prefill_tok_s_mean"),
        "prompt_total": live.get("prompt_total"),
        "prompt_read": live.get("prompt_read"),
        "mean_service_s": mean_service,
        "model": engine.get("model"),
        "expert_slots": engine.get("expert_slots"),
        "context": engine.get("max_context"),
        "cache": {
            "parked": cache.get("parked"),
            "bytes": cache.get("bytes"),
            "evictions": cache.get("evictions"),
            "requests_reused": cache.get("requests_reused"),
            "reused_tokens": cache.get("reused_tokens"),
        },
    }


def engine_state(base_url: str, api_key: str = "", timeout: float = 3.0) -> Optional[dict[str, Any]]:
    """The engine's live state, or None when it cannot be read.

    Cached for a few seconds per base URL: the wait notice asks on every poll and the
    engine's numbers do not move faster than that.
    """
    if not isinstance(base_url, str) or not base_url:
        return None
    url = _metrics_url(base_url)
    if not url:
        return None
    now = time.monotonic()
    with _lock:
        cached = _cache.get(url)
        if cached is not None and now - cached[0] < _TTL_S:
            return cached[1]
    state: Optional[dict[str, Any]] = None
    try:
        headers = {"Accept": "application/json"}
        key = api_key if isinstance(api_key, str) and api_key else _local_engine_key()
        if key:
            headers["Authorization"] = "Bearer " + key
        request = urllib.request.Request(url, headers=headers)
        try:
            with urllib.request.urlopen(request, timeout=timeout) as response:
                payload = json.loads(response.read().decode())
        except urllib.error.HTTPError as exc:
            # A 401 means the key the caller passed is not the engine's (the chat provider's key is
            # the gateway's, not `strata`'s).  The engine key is on this box: retry once with it.
            local = _local_engine_key()
            if exc.code in (401, 403) and local and local != key:
                headers["Authorization"] = "Bearer " + local
                with urllib.request.urlopen(urllib.request.Request(url, headers=headers), timeout=timeout) as response:
                    payload = json.loads(response.read().decode())
            else:
                raise
        if isinstance(payload, dict):
            state = _summarise(payload)
    except Exception:
        state = None
    with _lock:
        _cache[url] = (time.monotonic(), state)
    return state


def human_seconds(seconds: float) -> str:
    """A duration as a short phrase: ``45s``, ``2 min``, ``1 h 05 min``."""
    value = max(0.0, float(seconds))
    if value < 60:
        return f"{round(value)}s"
    minutes = value / 60.0
    if minutes < 90:
        return f"{round(minutes)} min"
    return f"{int(minutes // 60)}h {round(minutes % 60):02d} min"


def queue_view(base_url: str, timeout: float = 3.0) -> Optional[dict[str, Any]]:
    """The clamp proxy's per-chat queue view, or None when it cannot be read.

    The proxy answers ``/queue`` without a key and names the chats: the rows are the requests
    the engine is holding, oldest first, so a row's position is the number of requests ahead
    of that chat.
    """
    if not isinstance(base_url, str) or not base_url:
        return None
    base = base_url.strip().rstrip("/")
    url = base.removesuffix("/v1") + "/queue"
    now = time.monotonic()
    with _lock:
        cached = _queue_cache.get(url)
        if cached is not None and now - cached[0] < _QUEUE_TTL_S:
            return cached[1]
    view: Optional[dict[str, Any]] = None
    try:
        with urllib.request.urlopen(urllib.request.Request(url), timeout=timeout) as response:
            payload = json.loads(response.read().decode())
        if isinstance(payload, dict):
            view = payload
    except Exception:
        view = None
    with _lock:
        _queue_cache[url] = (time.monotonic(), view)
    return view


def queue_position(view: Optional[dict[str, Any]], session_id: str) -> tuple[Optional[int], int]:
    """(position, depth) of this chat among the engine's waiting requests.

    Position is 1-based; the rows are oldest-first, so the position is also the number of
    requests ahead of this chat plus one.  ``None`` when this chat is not in the list.
    """
    rows = (view or {}).get("reading") or []
    for index, row in enumerate(rows):
        if session_id and row.get("session_id") == session_id:
            return index + 1, len(rows)
    return None, len(rows)


def wait_estimate(state: Optional[dict[str, Any]], ahead: int = 0,
                  remaining_tokens: Optional[int] = None) -> Optional[str]:
    """How long this chat is likely to wait, as a short phrase, or None.

    Two terms, both from the engine's own numbers: the read that is still to happen (at
    the engine's measured read rate) and the requests ahead of this one (at the engine's
    measured mean service time, shared over its slots).  Both are averages over the
    engine's own history, so the result is an estimate and is shown as one.
    """
    if not state:
        return None
    seconds = 0.0
    rate = state.get("prefill_tok_s")
    if remaining_tokens and rate:
        try:
            seconds += max(0.0, float(remaining_tokens)) / float(rate)
        except (TypeError, ValueError):
            pass
    mean_service = state.get("mean_service_s")
    slots = max(1, int(state.get("total_slots") or 1))
    if mean_service and ahead > 0:
        seconds += (float(ahead) / slots) * float(mean_service)
    if seconds <= 0:
        return None
    return human_seconds(seconds)
