"""Tests for the LINE platform adapter plugin.

Covers LINE adapter behavior from the PR review:

1. webhook signature verification (HMAC-SHA256, base64) + tampering rejection
2. inbound chat-id resolution for user / group / room sources
3. three-allowlist gating (users / groups / rooms / allow_all)
4. inbound dedup via webhookEventId
5. RequestCache state machine (PENDING → READY → DELIVERED, ERROR)
6. Markdown stripping with URL preservation + LINE-sized chunking
7. inbound media normalization to gateway message types and MIME metadata
8. send routing: reply token preferred → push fallback → batched at 5/call
9. register() metadata + standalone_send shape
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import base64
import json
import time
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from tests.gateway._plugin_adapter_loader import load_plugin_adapter

# Load plugins/platforms/line/adapter.py under plugin_adapter_line so it
# cannot collide with sibling platform-plugin tests in the same process.
_line = load_plugin_adapter("line")

verify_line_signature = _line.verify_line_signature
strip_markdown_preserving_urls = _line.strip_markdown_preserving_urls
split_for_line = _line.split_for_line
build_postback_button_message = _line.build_postback_button_message
_resolve_chat = _line._resolve_chat
_allowed_for_source = _line._allowed_for_source
_MessageDeduplicator = _line._MessageDeduplicator
RequestCache = _line.RequestCache
_LINE_DM_SAFE_INTERNAL_ERROR = _line._LINE_DM_SAFE_INTERNAL_ERROR
_filter_line_dm_outbound = _line._filter_line_dm_outbound
State = _line.State
LineAdapter = _line.LineAdapter
register = _line.register
check_requirements = _line.check_requirements
validate_config = _line.validate_config
_standalone_send = _line._standalone_send
_env_enablement = _line._env_enablement


# ---------------------------------------------------------------------------
# 1. Signature verification
# ---------------------------------------------------------------------------

class TestSignature:

    def _sign(self, body: bytes, secret: str) -> str:
        digest = hmac.new(secret.encode(), body, hashlib.sha256).digest()
        return base64.b64encode(digest).decode()


    def test_wrong_secret_rejected(self):
        body = b'{"events": []}'
        sig = self._sign(body, "secret")
        assert not verify_line_signature(body, sig, "different")


    def test_empty_secret_rejected(self):
        assert not verify_line_signature(b"x", "AAAA", "")


# ---------------------------------------------------------------------------
# 2. Chat-id / source resolution
# ---------------------------------------------------------------------------

class TestSourceResolution:

    def test_user_source(self):
        chat_id, ctype = _resolve_chat({"type": "user", "userId": "U123"})
        assert chat_id == "U123"
        assert ctype == "dm"

    def test_group_source(self):
        chat_id, ctype = _resolve_chat({"type": "group", "groupId": "C456", "userId": "U123"})
        assert chat_id == "C456"
        assert ctype == "group"


# ---------------------------------------------------------------------------
# 3. Three-allowlist gating
# ---------------------------------------------------------------------------

class TestAllowlist:

    def test_allow_all_short_circuits(self):
        for src in [
            {"type": "user", "userId": "Ufoo"},
            {"type": "group", "groupId": "Cfoo"},
            {"type": "room", "roomId": "Rfoo"},
        ]:
            assert _allowed_for_source(src, allow_all=True, user_ids=set(), group_ids=set(), room_ids=set())

    def test_user_in_allowlist_passes(self):
        src = {"type": "user", "userId": "Uok"}
        assert _allowed_for_source(src, allow_all=False, user_ids={"Uok"}, group_ids=set(), room_ids=set())


# ---------------------------------------------------------------------------
# 4. Inbound dedup
# ---------------------------------------------------------------------------



# ---------------------------------------------------------------------------
# 5. RequestCache state machine
# ---------------------------------------------------------------------------

class TestRequestCache:

    def test_event_id_survives_gateway_restart(self, tmp_path):
        ledger = tmp_path / "line_webhook_dedup.json"
        first_process = _MessageDeduplicator(path=ledger)
        assert not first_process.is_duplicate("evt-restart")

        restarted_process = _MessageDeduplicator(path=ledger)
        assert restarted_process.is_duplicate("evt-restart")


    def test_mark_delivered_from_ready(self):
        c = RequestCache()
        rid = c.register_pending("Uchat")
        c.set_ready(rid, "x")
        c.mark_delivered(rid)
        assert c.get(rid).state is State.DELIVERED


    def test_set_ready_on_delivered_is_noop(self):
        c = RequestCache()
        rid = c.register_pending("Uchat")
        c.set_ready(rid, "first")
        c.mark_delivered(rid)
        c.set_ready(rid, "second")
        # DELIVERED is terminal — no further mutation
        assert c.get(rid).payload == "first"
        assert c.get(rid).state is State.DELIVERED


# ---------------------------------------------------------------------------
# 6. Markdown stripping + chunking
# ---------------------------------------------------------------------------

class TestMarkdownAndChunking:

    def test_bold_stripped(self):
        assert strip_markdown_preserving_urls("**hello**") == "hello"

    def test_italic_stripped(self):
        assert strip_markdown_preserving_urls("*hello*") == "hello"


    def test_split_long_chunks_at_paragraph_boundary(self):
        text = "para1\n\npara2\n\npara3"
        chunks = split_for_line(text, max_chars=8)
        assert all(len(c) <= 8 for c in chunks), chunks
        assert len(chunks) >= 2

    def test_split_caps_at_five_chunks(self):
        # 1000 paragraphs of 100 chars each — must cap at 5 LINE bubbles.
        text = "\n\n".join(["x" * 100 for _ in range(1000)])
        chunks = split_for_line(text)
        assert len(chunks) <= 5


# ---------------------------------------------------------------------------
# 7. Inbound media normalization
# ---------------------------------------------------------------------------

class TestInboundMedia:

    @pytest.fixture
    def adapter(self, monkeypatch):
        monkeypatch.delenv("LINE_CHANNEL_ACCESS_TOKEN", raising=False)
        monkeypatch.delenv("LINE_CHANNEL_SECRET", raising=False)
        from gateway.config import PlatformConfig

        cfg = PlatformConfig(enabled=True, extra={
            "channel_access_token": "tok",
            "channel_secret": "sec",
        })
        ad = LineAdapter(cfg)
        ad._client = MagicMock()
        ad._client.fetch_content = AsyncMock(return_value=b"line-bytes")
        ad.handle_message = AsyncMock()
        return ad

    def _event(self, msg_type, **message):
        payload = {"type": msg_type, "id": f"{msg_type}-1"}
        payload.update(message)
        return {
            "type": "message",
            "replyToken": "reply-token",
            "source": {"type": "group", "groupId": "Cline", "userId": "Uline"},
            "message": payload,
        }

    def _captured_event(self, adapter):
        adapter.handle_message.assert_awaited_once()
        return adapter.handle_message.await_args.args[0]

    def test_image_message_uses_photo_type_and_image_mime(self, adapter):
        with patch.object(
            _line,
            "cache_image_from_bytes_async",
            new=AsyncMock(return_value="/cache/image.jpg"),
        ) as cache:
            asyncio.run(adapter._handle_message_event(self._event("image")))

        cache.assert_awaited_once_with(b"line-bytes", ext=".jpg")
        event = self._captured_event(adapter)
        assert event.message_type is _line.MessageType.PHOTO
        assert event.media_urls == ["/cache/image.jpg"]
        assert event.media_types == ["image/jpeg"]

    def test_dxf_file_stays_document_and_does_not_route_as_image(self, adapter):
        with patch.object(
            _line,
            "cache_document_from_bytes",
            return_value="/cache/part.dxf",
        ) as cache:
            asyncio.run(
                adapter._handle_message_event(
                    self._event("file", fileName="part.dxf")
                )
            )

        cache.assert_called_once_with(b"line-bytes", "part.dxf")
        event = self._captured_event(adapter)
        assert event.message_type is _line.MessageType.DOCUMENT
        assert event.media_urls == ["/cache/part.dxf"]
        assert event.media_types == ["application/octet-stream"]

    def test_group_inbound_is_still_processed_without_stashing_reply_token(self, adapter):
        adapter.block_group_outbound = True

        asyncio.run(adapter._handle_message_event(self._event("text", text="log this")))

        adapter.handle_message.assert_awaited_once()
        assert "Cline" not in adapter._reply_tokens


# ---------------------------------------------------------------------------
# 8. Send routing (reply -> push fallback, batching, system-bypass)
# ---------------------------------------------------------------------------

class TestSendRouting:

    @pytest.fixture
    def adapter(self, monkeypatch):
        monkeypatch.delenv("LINE_CHANNEL_ACCESS_TOKEN", raising=False)
        monkeypatch.delenv("LINE_CHANNEL_SECRET", raising=False)
        from gateway.config import PlatformConfig
        cfg = PlatformConfig(enabled=True, extra={
            "channel_access_token": "tok",
            "channel_secret": "sec",
        })
        ad = LineAdapter(cfg)
        ad._client = MagicMock()
        ad._client.reply = AsyncMock()
        ad._client.push = AsyncMock()
        return ad



    def test_send_caps_messages_per_call_at_five(self, adapter):
        # Build a payload that would naturally split into more than 5 LINE
        # bubbles; the chunker should cap at 5 + truncate.
        big = "\n\n".join(["x" * 4500 for _ in range(20)])
        result = asyncio.run(adapter.send("Uchat", big))
        assert result.success
        call_kwargs = adapter._client.push.call_args
        # call_args is (args, kwargs); for our send the messages are the 2nd positional
        sent_messages = call_kwargs.args[1] if call_kwargs.args else call_kwargs.kwargs.get("messages")
        # Without args, fall back to inspecting the call shape
        if sent_messages is None:
            # We invoked client.push(chat_id, messages) — check first batch
            sent_messages = adapter._client.push.call_args.args[1]
        assert len(sent_messages) <= 5

    def test_format_message_strips_markdown(self, adapter):
        out = adapter.format_message("**bold** [link](https://x.com)")
        assert "**" not in out
        assert "https://x.com" in out

    def test_group_text_is_policy_dropped_before_reply_or_push(self, adapter):
        adapter.block_group_outbound = True
        adapter._reply_tokens["Cgroup"] = {
            "group-message": ("reply-token", time.time() + 30)
        }

        result = asyncio.run(adapter.send("Cgroup", "do not send"))

        assert result.success
        assert result.message_id == "line-policy:group-outbound-blocked"
        assert "Cgroup" not in adapter._reply_tokens
        adapter._client.reply.assert_not_awaited()
        adapter._client.push.assert_not_awaited()

    def test_group_busy_ack_is_also_policy_dropped(self, adapter):
        adapter.block_group_outbound = True

        result = asyncio.run(adapter.send("Cgroup", "⏳ Queued for the next turn"))

        assert result.success
        adapter._client.reply.assert_not_awaited()
        adapter._client.push.assert_not_awaited()

    @pytest.mark.parametrize(
        "content",
        [
            "_(listen-only: group — empty final text)_",
            "(No reply — silent observer mode)",
            "Listen and record only",
        ],
    )
    def test_group_silence_meta_is_dropped_even_if_group_block_is_disabled(
        self, adapter, content
    ):
        adapter.block_group_outbound = False

        result = asyncio.run(adapter.send("Cgroup", content))

        assert result.success
        assert result.message_id == "line-policy:group-outbound-blocked"
        adapter._client.reply.assert_not_awaited()
        adapter._client.push.assert_not_awaited()

    def test_room_text_is_also_policy_dropped(self, adapter):
        adapter.block_group_outbound = True

        result = asyncio.run(adapter.send("Rroom", "do not send"))

        assert result.success
        assert result.message_id == "line-policy:group-outbound-blocked"
        adapter._client.reply.assert_not_awaited()
        adapter._client.push.assert_not_awaited()

    def test_group_media_batch_is_policy_dropped(self, adapter):
        adapter.block_group_outbound = True

        result = asyncio.run(
            adapter._send_messages("Cgroup", [{"type": "text", "text": "blocked"}])
        )

        assert result.success
        adapter._client.reply.assert_not_awaited()
        adapter._client.push.assert_not_awaited()

    def test_direct_message_still_sends_when_group_block_enabled(self, adapter):
        adapter.block_group_outbound = True

        result = asyncio.run(adapter.send("Uuser", "allowed DM"))

        assert result.success
        adapter._client.push.assert_awaited_once()

    @pytest.mark.parametrize(
        "raw_error",
        [
            "Traceback (most recent call last):\n  File '/srv/hermes/run.py', line 8\nRuntimeError: boom",
            "ConnectionError: upstream reset by peer request_id=req-123",
            "Tool call failed: filesystem adapter raised ValueError",
            '{"error":"provider exploded","traceback":"secret details"}',
            "500 Internal Server Error: raw reverse-proxy body",
        ],
    )
    def test_direct_message_replaces_raw_internal_error(self, adapter, raw_error):
        result = asyncio.run(adapter.send("Uuser", raw_error))

        assert result.success
        sent = adapter._client.push.call_args.args[1]
        assert sent == [{"type": "text", "text": _LINE_DM_SAFE_INTERNAL_ERROR}]

    def test_direct_message_suppresses_operational_retry_noise(self, adapter):
        result = asyncio.run(adapter.send("Uuser", "Retrying provider request 2/3"))

        assert result.success
        assert result.message_id == "line-policy:dm-noise-filtered"
        adapter._client.reply.assert_not_awaited()
        adapter._client.push.assert_not_awaited()

    def test_non_owner_dm_strips_reasoning_and_keeps_final_answer(self, adapter):
        payload = (
            "💭 **Reasoning:**\n```\nprivate scratchpad about the user\n```\n\n"
            "Here is the safe answer."
        )

        result = asyncio.run(adapter.send("Uother", payload))

        assert result.success
        sent = adapter._client.push.call_args.args[1]
        assert sent == [{"type": "text", "text": "Here is the safe answer."}]

    def test_reasoning_only_non_owner_dm_is_dropped(self, adapter):
        result = asyncio.run(
            adapter.send("Uother", "💭 Reasoning:\nprivate scratchpad only")
        )

        assert result.success
        assert result.message_id == "line-policy:dm-noise-filtered"
        adapter._client.reply.assert_not_awaited()
        adapter._client.push.assert_not_awaited()

    def test_explicit_owner_allowlist_preserves_reasoning(self, adapter):
        adapter.reasoning_allowed_users = {"Uowner"}
        payload = "💭 **Reasoning:**\n```\nowner-visible scratchpad\n```\n\nAnswer"

        result = asyncio.run(adapter.send("Uowner", payload))

        assert result.success
        sent = adapter._client.push.call_args.args[1]
        assert "owner-visible scratchpad" in sent[0]["text"]

    def test_plain_conversational_reasoning_word_is_not_filtered(self, adapter):
        result = asyncio.run(
            adapter.send("Uother", "My reasoning is based on the measurement data.")
        )

        assert result.success
        sent = adapter._client.push.call_args.args[1]
        assert sent == [
            {"type": "text", "text": "My reasoning is based on the measurement data."}
        ]

    @pytest.mark.parametrize(
        "status",
        [
            "Compacting context before the next model call.",
            "⏳ Compressing context — your message is queued.",
            "⏳ Queued for the next turn. I'll respond later.",
            "⚡ Interrupting current task. I'll respond shortly.",
            "⏩ Steered into current run.",
            "⏳ Subagent working — your message is queued.",
        ],
    )
    def test_direct_message_suppresses_internal_lifecycle_status(self, adapter, status):
        result = asyncio.run(adapter.send("Uuser", status, reply_to="message-1"))

        assert result.success
        assert result.message_id == "line-policy:dm-noise-filtered"
        adapter._client.reply.assert_not_awaited()
        adapter._client.push.assert_not_awaited()

    def test_rapid_followups_keep_event_scoped_reply_tokens(self, adapter):
        async def scenario():
            adapter.slow_response_threshold = 0
            adapter._store_reply_token("Uuser", "message-1", "token-1")
            adapter._store_reply_token("Uuser", "message-2", "token-2")
            adapter._store_reply_token("Uuser", "message-3", "token-3")

            # Complete out of arrival order to prove correlation is by the
            # inbound message id rather than by a single mutable chat slot.
            await adapter.send("Uuser", "answer two", reply_to="message-2")
            await adapter.send("Uuser", "answer one", reply_to="message-1")
            await adapter.send("Uuser", "answer three", reply_to="message-3")

        asyncio.run(scenario())

        used_tokens = [call.args[0] for call in adapter._client.reply.await_args_list]
        assert used_tokens == ["token-2", "token-1", "token-3"]
        adapter._client.push.assert_not_awaited()
        assert "Uuser" not in adapter._reply_tokens

    def test_filtered_busy_ack_does_not_consume_final_reply_token(self, adapter):
        async def scenario():
            adapter.slow_response_threshold = 0
            adapter._store_reply_token("Uuser", "message-2", "token-2")
            filtered = await adapter.send(
                "Uuser",
                "⏳ Queued for the next turn.",
                reply_to="message-2",
            )
            final = await adapter.send(
                "Uuser",
                "Here is the answer.",
                reply_to="message-2",
            )
            return filtered, final

        filtered, final = asyncio.run(scenario())

        assert filtered.message_id == "line-policy:dm-noise-filtered"
        assert final.success
        adapter._client.reply.assert_awaited_once()
        assert adapter._client.reply.call_args.args[0] == "token-2"
        adapter._client.push.assert_not_awaited()

    def test_queued_dm_burst_uses_one_button_and_collects_every_answer(self, adapter):
        async def scenario():
            adapter.slow_response_threshold = 0
            adapter._store_reply_token("Uuser", "message-1", "token-1")
            adapter._store_reply_token("Uuser", "message-2", "token-2")
            adapter._store_reply_token("Uuser", "message-3", "token-3")
            await adapter._arm_slow_postback("Uuser", "message-1")

            # One slow-response card represents the whole queued DM burst.
            assert adapter._client.reply.await_count == 1
            assert set(adapter._pending_buttons) == {
                ("Uuser", "message-1"),
                ("Uuser", "message-2"),
                ("Uuser", "message-3"),
            }
            request_ids = set(adapter._pending_buttons.values())
            assert len(request_ids) == 1
            request_id = request_ids.pop()

            # Completions may arrive out of order, but the fetched answer must
            # remain pending until all messages have finished and preserve the
            # user's original message order.
            await adapter.send("Uuser", "answer two", reply_to="message-2")
            assert adapter._cache.get(request_id).state is State.PENDING
            await adapter.send("Uuser", "answer one", reply_to="message-1")
            assert adapter._cache.get(request_id).state is State.PENDING
            await adapter.send("Uuser", "answer three", reply_to="message-3")
            entry = adapter._cache.get(request_id)
            assert entry.state is State.READY
            assert entry.payload == "answer one\n\nanswer two\n\nanswer three"

            event = {
                "type": "postback",
                "replyToken": "tap-token",
                "source": {"type": "user", "userId": "Uuser"},
                "postback": {
                    "data": json.dumps({
                        "action": "show_response",
                        "request_id": request_id,
                    })
                },
            }
            await adapter._handle_postback_event(event)
            return request_id

        request_id = asyncio.run(scenario())

        used_tokens = [call.args[0] for call in adapter._client.reply.await_args_list]
        assert used_tokens == ["token-1", "tap-token"]
        fetched = adapter._client.reply.await_args_list[-1].args[1]
        assert fetched == [{
            "type": "text",
            "text": "answer one\n\nanswer two\n\nanswer three",
        }]
        assert adapter._cache.get(request_id).state is State.DELIVERED
        assert not adapter._pending_buttons
        adapter._client.push.assert_not_awaited()

    def test_followup_before_tap_joins_ready_burst_without_second_button(self, adapter):
        async def scenario():
            adapter.slow_response_threshold = 0
            adapter._store_reply_token("Uuser", "message-1", "token-1")
            await adapter._arm_slow_postback("Uuser", "message-1")
            request_id = adapter._pending_buttons[("Uuser", "message-1")]

            await adapter.send("Uuser", "answer one", reply_to="message-1")
            assert adapter._cache.get(request_id).state is State.READY

            # A later message received before the user taps reopens the same
            # burst. It must not create another Get answer card.
            adapter._store_reply_token("Uuser", "message-2", "token-2")
            assert adapter._pending_buttons[("Uuser", "message-2")] == request_id
            assert adapter._cache.get(request_id).state is State.PENDING
            assert adapter._client.reply.await_count == 1

            await adapter.send("Uuser", "answer two", reply_to="message-2")
            entry = adapter._cache.get(request_id)
            assert entry.state is State.READY
            assert entry.payload == "answer one\n\nanswer two"

        asyncio.run(scenario())

    def test_merged_followups_are_satisfied_by_latest_message_answer(self, adapter):
        async def scenario():
            adapter.slow_response_threshold = 0
            adapter._store_reply_token("Uuser", "message-1", "token-1")
            adapter._store_reply_token("Uuser", "message-2", "token-2")
            adapter._store_reply_token("Uuser", "message-3", "token-3")
            await adapter._arm_slow_postback("Uuser", "message-1")
            request_id = adapter._pending_buttons[("Uuser", "message-1")]

            await adapter.send("Uuser", "answer one", reply_to="message-1")
            assert adapter._cache.get(request_id).state is State.PENDING

            # The base adapter debounces rapid busy text by merging messages
            # 2+3 into one queued turn and retaining message-3 as its reply
            # anchor. That single answer must satisfy both queued inputs.
            await adapter.send(
                "Uuser",
                "combined answer for messages two and three",
                reply_to="message-3",
            )
            entry = adapter._cache.get(request_id)
            assert entry.state is State.READY
            assert entry.payload == (
                "answer one\n\ncombined answer for messages two and three"
            )

        asyncio.run(scenario())

    def test_direct_message_keeps_normal_error_explanation(self, adapter):
        answer = "The error in the PLC logic is a stale interlock. Reset it only after inspection."

        result = asyncio.run(adapter.send("Uuser", answer))

        assert result.success
        sent = adapter._client.push.call_args.args[1]
        assert sent == [{"type": "text", "text": answer}]

    def test_direct_message_batch_filters_text_but_keeps_media(self, adapter):
        messages = [
            {"type": "text", "text": "RuntimeError: private stack detail"},
            {"type": "image", "originalContentUrl": "https://example.invalid/a.png", "previewImageUrl": "https://example.invalid/a.png"},
        ]

        result = asyncio.run(adapter._send_messages("Uuser", messages))

        assert result.success
        sent = adapter._client.push.call_args.args[1]
        assert sent[0] == {"type": "text", "text": _LINE_DM_SAFE_INTERNAL_ERROR}
        assert sent[1]["type"] == "image"


# ---------------------------------------------------------------------------
# 9. Register() metadata + plugin entry points
# ---------------------------------------------------------------------------

class TestRegister:

    class _FakeCtx:
        def __init__(self):
            self.kwargs = None

        def register_platform(self, **kw):
            self.kwargs = kw





    def test_max_message_length_below_line_per_bubble_limit(self):
        ctx = self._FakeCtx()
        register(ctx)
        # LINE per-bubble limit is 5000; we register 4500 to leave headroom.
        assert ctx.kwargs["max_message_length"] <= 5000


class TestSlowLLMPostbackRegression:
    """#106446 — the two reporter reproductions, driven through the real ``send()`` /
    ``_handle_postback_event()`` paths with only the HTTP client mocked."""

    @pytest.fixture
    def adapter(self, monkeypatch):
        monkeypatch.delenv("LINE_CHANNEL_ACCESS_TOKEN", raising=False)
        monkeypatch.delenv("LINE_CHANNEL_SECRET", raising=False)
        from gateway.config import PlatformConfig
        cfg = PlatformConfig(enabled=True, extra={"channel_access_token": "tok", "channel_secret": "sec"})
        ad = LineAdapter(cfg)
        ad._client = MagicMock()
        ad._client.reply = AsyncMock()
        ad._client.push = AsyncMock()
        return ad

    def test_repro_a_heartbeat_does_not_become_the_cached_answer(self, adapter):
        # The gateway's periodic heartbeat (stamped ``_interim_send`` by ``_interim_metadata``)
        # arrives while the postback button is PENDING; the real answer follows.
        rid = adapter._cache.register_pending("Uchat")
        adapter._pending_buttons[("Uchat", "")] = rid
        asyncio.run(adapter.send("Uchat", "⏳ Working — 3 min — iteration 1/60, research_market",
                                 metadata={"_interim_send": True}))
        assert adapter._cache.get(rid).state is State.PENDING, "heartbeat must not fill the cache"
        assert adapter._client.push.await_count == 0, "interim status stays out of LINE"
        asyncio.run(adapter.send("Uchat", "Final answer: task completed"))
        assert adapter._cache.get(rid).payload == "Final answer: task completed"

    def test_repro_b_stale_mapping_does_not_swallow_the_next_answer(self, adapter):
        # A READY entry still mapped to the chat, then a tap on a button whose entry is gone:
        # neither may absorb a later send or leave the chat stuck.
        rid = adapter._cache.register_pending("Uchat")
        adapter._cache.set_ready(rid, "Previous answer")
        adapter._cache.mark_delivered(rid)
        adapter._pending_buttons[("Uchat", "")] = rid
        result = asyncio.run(adapter.send("Uchat", "Answer to the NEXT user message"))
        assert result.success and adapter._client.push.await_count == 1, "next answer reaches the wire"
        assert adapter._cache.get(rid).payload == "Previous answer"
        assert ("Uchat", "") not in adapter._pending_buttons
        # Expired button tap: user gets a notice and the dead mapping is dropped.
        adapter._pending_buttons[("Uchat", "")] = "00000000-0000-4000-8000-000000000001"
        asyncio.run(adapter._handle_postback_event({
            "replyToken": "reply-token", "source": {"type": "user", "userId": "Uchat"},
            "postback": {"data": json.dumps({"action": "show_response", "request_id": "00000000-0000-4000-8000-000000000001"})}}))
        adapter._client.reply.assert_awaited_once()
        assert "ปุ่มนี้หมดอายุ" in adapter._client.reply.await_args.args[1][0]["text"]
        assert ("Uchat", "") not in adapter._pending_buttons

    def test_group_delivery_is_policy_dropped_without_client_call(self, monkeypatch):
        monkeypatch.delenv("LINE_CHANNEL_ACCESS_TOKEN", raising=False)
        monkeypatch.delenv("LINE_BLOCK_GROUP_OUTBOUND", raising=False)
        from gateway.config import PlatformConfig
        cfg = PlatformConfig(enabled=True, extra={"block_group_outbound": True})

        with patch.object(_line, "_LineClient") as client:
            result = asyncio.run(_standalone_send(cfg, "Cgroup", "do not send"))

        assert result == {
            "success": True,
            "message_id": "line-policy:group-outbound-blocked",
            "blocked": True,
        }
        client.assert_not_called()

    def test_group_silence_meta_is_dropped_when_standalone_block_is_disabled(
        self, monkeypatch
    ):
        monkeypatch.delenv("LINE_CHANNEL_ACCESS_TOKEN", raising=False)
        monkeypatch.setenv("LINE_BLOCK_GROUP_OUTBOUND", "false")
        from gateway.config import PlatformConfig
        cfg = PlatformConfig(enabled=True, extra={"channel_access_token": "tok"})

        with patch.object(_line, "_LineClient") as client:
            result = asyncio.run(
                _standalone_send(
                    cfg,
                    "Cgroup",
                    "_(listen-only: group — empty final text)_",
                )
            )

        assert result["success"] is True
        assert result["blocked"] is True
        client.assert_not_called()

    def test_dm_cron_delivery_filters_internal_error_before_push(self, monkeypatch):
        monkeypatch.delenv("LINE_CHANNEL_ACCESS_TOKEN", raising=False)
        monkeypatch.delenv("LINE_FILTER_DM_ERRORS", raising=False)
        from gateway.config import PlatformConfig
        cfg = PlatformConfig(
            enabled=True,
            extra={"channel_access_token": "tok", "filter_dm_errors": True},
        )

        client = MagicMock()
        client.push = AsyncMock()
        with patch.object(_line, "_LineClient", return_value=client):
            result = asyncio.run(
                _standalone_send(cfg, "Uuser", "Gateway error: raw cron exception")
            )

        assert result["success"] is True
        sent = client.push.call_args.args[1]
        assert sent == [{"type": "text", "text": _LINE_DM_SAFE_INTERNAL_ERROR}]

    @staticmethod
    def _tap(adapter, chat_id, rid):
        asyncio.run(adapter._handle_postback_event({
            "replyToken": f"reply-{chat_id}", "source": {"type": "user", "userId": chat_id},
            "postback": {"data": json.dumps({"action": "show_response", "request_id": rid})}}))

    @staticmethod
    def _entry_in(adapter, state):
        rid = adapter._cache.register_pending("Uchat-a")
        if state is State.ERROR:
            adapter._cache.set_error(rid, "private error for A")
        elif state is not State.PENDING:
            adapter._cache.set_ready(rid, "private answer for A")
            if state is State.DELIVERED:
                adapter._cache.mark_delivered(rid)
        return rid

    @pytest.mark.parametrize("state", list(State))
    def test_request_id_from_another_chat_is_treated_as_unknown(self, adapter, state):
        # #38628: a request id is a routing handle — chat B replaying chat A's id
        # must not receive A's cached output nor settle A's entry.
        rid = self._entry_in(adapter, state)
        adapter._pending_buttons["Uchat-a"] = rid
        self._tap(adapter, "Uchat-b", rid)
        adapter._client.push.assert_not_awaited()
        adapter._client.reply.assert_awaited_once()
        assert adapter._client.reply.await_args.args == ("reply-Uchat-b", [{"type": "text", "text": adapter.expired_text}])
        assert adapter._cache.get(rid).state is state
        assert adapter._pending_buttons == {"Uchat-a": rid}

    def test_originating_chat_still_receives_its_cached_answer(self, adapter):
        rid = self._entry_in(adapter, State.READY)
        adapter._pending_buttons["Uchat-a"] = rid
        self._tap(adapter, "Uchat-a", rid)
        assert adapter._client.reply.await_args.args[0] == "reply-Uchat-a"
        assert adapter._client.reply.await_args.args[1][0]["text"] == "private answer for A"
        assert adapter._cache.get(rid).state is State.DELIVERED
        assert "Uchat-a" not in adapter._pending_buttons


class TestEnvEnablement:

    def test_returns_none_without_credentials(self, monkeypatch):
        monkeypatch.delenv("LINE_CHANNEL_ACCESS_TOKEN", raising=False)
        monkeypatch.delenv("LINE_CHANNEL_SECRET", raising=False)
        assert _env_enablement() is None


class TestStandaloneSend:

    def test_missing_token_returns_error(self, monkeypatch):
        monkeypatch.delenv("LINE_CHANNEL_ACCESS_TOKEN", raising=False)
        from gateway.config import PlatformConfig
        for extra in ({}, {"channel_access_token": "   "}):  # a blank token never reaches the push API
            result = asyncio.run(_standalone_send(PlatformConfig(enabled=True, extra=extra), "Uchat", "hi"))
            assert "missing token" in result["error"]


class TestPostbackButtonShape:

    def test_template_buttons_structure(self):
        msg = build_postback_button_message("hi", "Tap me", "rid-1")
        assert msg["type"] == "template"
        assert msg["template"]["type"] == "buttons"
        assert msg["template"]["text"] == "hi"
        actions = msg["template"]["actions"]
        assert len(actions) == 1
        assert actions[0]["type"] == "postback"
        data = json.loads(actions[0]["data"])
        assert data == {"action": "show_response", "request_id": "rid-1"}

    def test_empty_label_uses_thai_get_answer_fallback(self):
        msg = build_postback_button_message("กำลังเตรียมคำตอบ", "", "rid-1")
        action = msg["template"]["actions"][0]
        assert action["label"] == "กดรับคำตอบ"
        assert action["displayText"] == "กดรับคำตอบ"


class TestPostbackSecurity:

    @pytest.fixture
    def adapter(self, monkeypatch):
        monkeypatch.delenv("LINE_CHANNEL_ACCESS_TOKEN", raising=False)
        monkeypatch.delenv("LINE_CHANNEL_SECRET", raising=False)
        from gateway.config import PlatformConfig

        cfg = PlatformConfig(enabled=True, extra={
            "channel_access_token": "tok",
            "channel_secret": "sec",
            "block_group_outbound": True,
        })
        ad = LineAdapter(cfg)
        ad._client = MagicMock()
        ad._client.reply = AsyncMock()
        ad._client.push = AsyncMock()
        return ad

    @staticmethod
    def _event(user_id, request_id, reply_token="fresh-reply-token"):
        return {
            "type": "postback",
            "replyToken": reply_token,
            "source": {"type": "user", "userId": user_id},
            "postback": {
                "data": json.dumps({
                    "action": "show_response",
                    "request_id": request_id,
                })
            },
        }

    def test_matching_dm_can_fetch_ready_answer(self, adapter):
        request_id = adapter._cache.register_pending("Uowner")
        adapter._cache.set_ready(request_id, "คำตอบพร้อมแล้ว")

        asyncio.run(adapter._handle_postback_event(self._event("Uowner", request_id)))

        adapter._client.reply.assert_awaited_once()
        assert adapter._cache.get(request_id).state is State.DELIVERED

    def test_postback_refilters_cached_reasoning_for_non_owner(self, adapter):
        request_id = adapter._cache.register_pending("Uother")
        adapter._cache.set_ready(
            request_id,
            "💭 **Reasoning:**\n```\nprivate cached scratchpad\n```\n\nSafe answer",
        )

        asyncio.run(adapter._handle_postback_event(self._event("Uother", request_id)))

        sent = adapter._client.reply.call_args.args[1]
        assert sent == [{"type": "text", "text": "Safe answer"}]
        assert adapter._cache.get(request_id).state is State.DELIVERED

    def test_postback_drops_reasoning_only_cached_payload(self, adapter):
        request_id = adapter._cache.register_pending("Uother")
        adapter._cache.set_ready(request_id, "💭 Reasoning:\nprivate scratchpad")

        asyncio.run(adapter._handle_postback_event(self._event("Uother", request_id)))

        adapter._client.reply.assert_not_awaited()
        adapter._client.push.assert_not_awaited()
        assert adapter._cache.get(request_id).state is State.DELIVERED

    def test_cross_chat_request_id_cannot_fetch_answer(self, adapter):
        request_id = adapter._cache.register_pending("Uowner")
        adapter._cache.set_ready(request_id, "private answer")

        asyncio.run(adapter._handle_postback_event(self._event("Uattacker", request_id)))

        adapter._client.reply.assert_not_awaited()
        adapter._client.push.assert_not_awaited()
        assert adapter._cache.get(request_id).state is State.READY

    def test_malformed_request_id_is_ignored(self, adapter):
        asyncio.run(adapter._handle_postback_event(self._event("Uowner", "rid-1")))

        adapter._client.reply.assert_not_awaited()
        adapter._client.push.assert_not_awaited()

    def test_concurrent_duplicate_taps_deliver_only_once(self, adapter):
        request_id = adapter._cache.register_pending("Uowner")
        adapter._cache.set_ready(request_id, "one answer")

        async def scenario():
            entered = asyncio.Event()
            release = asyncio.Event()

            async def delayed_reply(*_args, **_kwargs):
                entered.set()
                await release.wait()

            adapter._client.reply.side_effect = delayed_reply
            first = asyncio.create_task(
                adapter._handle_postback_event(
                    self._event("Uowner", request_id, "reply-1")
                )
            )
            await entered.wait()
            second = asyncio.create_task(
                adapter._handle_postback_event(
                    self._event("Uowner", request_id, "reply-2")
                )
            )
            await asyncio.sleep(0)
            release.set()
            await asyncio.gather(first, second)

        asyncio.run(scenario())

        assert adapter._client.reply.await_count == 1
        assert adapter._cache.get(request_id).state is State.DELIVERED


class TestCheckRequirements:


    def test_rejects_without_secret(self, monkeypatch):
        monkeypatch.setenv("LINE_CHANNEL_ACCESS_TOKEN", "t")
        monkeypatch.delenv("LINE_CHANNEL_SECRET", raising=False)
        assert not check_requirements()
        monkeypatch.setenv("LINE_CHANNEL_SECRET", "   ")
        assert not check_requirements()


class TestValidateConfig:

    def test_validates_from_extra(self):
        from gateway.config import PlatformConfig
        cfg = PlatformConfig(
            enabled=True,
            extra={"channel_access_token": "t", "channel_secret": "s"},
        )
        assert validate_config(cfg)


class TestAdapterInit:

    @pytest.mark.asyncio
    async def test_connect_fails_when_channel_lock_held(self, monkeypatch):
        """``acquire_scoped_lock`` returns ``(acquired, existing)``; a live foreign holder must stop
        connect() before the LINE client is built (the tuple is truthy, so a bare ``if not`` never fired)."""
        import gateway.status as gateway_status
        from gateway.config import PlatformConfig

        monkeypatch.setattr(
            gateway_status, "acquire_scoped_lock",
            lambda scope, identity, metadata=None: (False, {"pid": 4242, "profile": "other"}))
        ad = LineAdapter(PlatformConfig(enabled=True, extra={"channel_access_token": "tok", "channel_secret": "sec"}))
        assert await ad.connect() is False
        assert ad._fatal_error_code == "line_lock"
        assert "other" in ad._fatal_error_message
        assert ad._client is None

    def test_init_from_config_extra(self, monkeypatch):
        for k in ("LINE_CHANNEL_ACCESS_TOKEN", "LINE_CHANNEL_SECRET", "LINE_PORT"):
            monkeypatch.delenv(k, raising=False)
        from gateway.config import PlatformConfig
        cfg = PlatformConfig(
            enabled=True,
            extra={
                "channel_access_token": "tok",
                "channel_secret": "sec",
                "port": 7777,
                "public_url": "https://x.example.com",
                "allowed_users": ["U1", "U2"],
            },
        )
        ad = LineAdapter(cfg)
        assert ad.channel_access_token == "tok"
        assert ad.channel_secret == "sec"
        # A whitespace-only secret reads as unset, so connect fails closed instead of keying HMAC with blanks.
        # So do null and other non-strings, which must not become guessable keys like "None" or "True".
        for blank in ("   ", None, True, 0):
            assert LineAdapter(PlatformConfig(enabled=True, extra={"channel_access_token": "tok",
                                                                   "channel_secret": blank})).channel_secret == ""
            assert LineAdapter(PlatformConfig(enabled=True, extra={"channel_access_token": blank,
                                                                   "channel_secret": "sec"})).channel_access_token == ""
        assert ad.webhook_port == 7777
        assert ad.public_base_url == "https://x.example.com"
        assert ad.allowed_users == {"U1", "U2"}


# ---------------------------------------------------------------------------
# 9. Inbound message-type classification
# ---------------------------------------------------------------------------



# ---------------------------------------------------------------------------
# 10. Dual-stack bind default (NS-603)
# ---------------------------------------------------------------------------

class TestDualStackBind:
    """The LINE webhook server's default bind must serve BOTH IPv4 and IPv6.

    Regression guard for the hosted LINE 502 (NS-603): Fly.io 6PN — the
    private network the edge router reverse-proxies LINE ingest over — is
    IPv6-only (``<app>.internal`` resolves to an ``fdaa:…`` address). The
    adapter used to default to ``host="0.0.0.0"`` (IPv4 only), so the
    router's dial to ``<app>.internal:8646`` hit an address nothing was
    listening on → connection refused → 502 on webhook verification.

    Mirrors gateway/platforms/webhook.py's fix (commit d542894ad):
    ``DEFAULT_HOST = None`` → asyncio binds one socket per address family.
    ``"::"`` is NOT a valid substitute (bindv6only=1 on Fly machines makes
    it IPv6-only, breaking IPv4 loopback health probes).
    """

    def _cfg(self, **extra):
        from gateway.config import PlatformConfig
        base = {"channel_access_token": "tok", "channel_secret": "sec"}
        base.update(extra)
        return PlatformConfig(enabled=True, extra=base)


    def test_empty_host_normalises_to_none(self, monkeypatch):
        monkeypatch.delenv("LINE_HOST", raising=False)
        ad = LineAdapter(self._cfg(host=""))
        assert ad.webhook_host is None


    @pytest.mark.asyncio
    async def test_default_bind_serves_both_families(self, monkeypatch):
        """Behavioural proof: host=None opens v4 AND v6 listening sockets."""
        # Guard: on IPv4-only hosts (CI runners with IPv6 disabled) the
        # dual-stack bind legitimately yields no v6 socket — that's the
        # environment, not a regression. Probe an actual ::1 bind rather
        # than trusting socket.has_ipv6 (compile-time constant).
        import socket as _socket
        if not _socket.has_ipv6:
            pytest.skip("IPv6 not supported by this Python build")
        try:
            _probe = _socket.socket(_socket.AF_INET6, _socket.SOCK_STREAM)
            try:
                _probe.bind(("::1", 0))
            finally:
                _probe.close()
        except OSError:
            pytest.skip("IPv6 stack unavailable on this host (cannot bind ::1)")
        monkeypatch.delenv("LINE_HOST", raising=False)
        ad = LineAdapter(self._cfg(port=0))
        ad._client = MagicMock()
        ad._client.get_bot_user_id = AsyncMock(return_value="Ubot")

        # Skip credential/network preamble — drive the aiohttp bind directly
        # the same way connect() does.
        from aiohttp import web
        ad._app = web.Application()
        ad._runner = web.AppRunner(ad._app)
        await ad._runner.setup()
        site = web.TCPSite(ad._runner, ad.webhook_host, 0)
        try:
            await site.start()
            addrs = list(ad._runner.addresses)
            has_v6 = any(len(a) == 4 for a in addrs)
            has_v4 = any(len(a) == 2 for a in addrs)
            assert has_v4, f"IPv4 bind missing — got {addrs}"
            assert has_v6, (
                f"IPv6 bind missing (the 6PN reachability bug, NS-603) — got {addrs}"
            )
        finally:
            await ad._runner.cleanup()


class TestMediaPublicUrlGuard:
    """Outbound media requires LINE_PUBLIC_URL whenever the bind host is not
    a publicly fetchable address — including the new dual-stack ``None``
    default and the legacy wildcard strings."""

    def _adapter(self, monkeypatch, **extra):
        from gateway.config import PlatformConfig
        monkeypatch.delenv("LINE_HOST", raising=False)
        monkeypatch.delenv("LINE_PUBLIC_URL", raising=False)
        base = {"channel_access_token": "tok", "channel_secret": "sec"}
        base.update(extra)
        return LineAdapter(PlatformConfig(enabled=True, extra=base))




    def test_send_image_blocked_without_public_url(self, monkeypatch, tmp_path):
        ad = self._adapter(monkeypatch)
        ad._client = MagicMock()
        img = tmp_path / "x.png"
        img.write_bytes(b"\x89PNG\r\n\x1a\n123")
        result = asyncio.run(ad.send_image_file("Uchat", str(img)))
        assert not result.success
        assert "LINE_PUBLIC_URL" in (result.error or "")
