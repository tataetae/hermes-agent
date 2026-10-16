"""Delivery recovery contracts; synthetic data and no live LINE requests."""
import json
import os
import uuid
from unittest.mock import AsyncMock, MagicMock

import pytest
from gateway.config import PlatformConfig
from tests.gateway._plugin_adapter_loader import load_plugin_adapter

line = load_plugin_adapter("line")
CHAT = "U" + "a" * 32


def make_adapter(**extra):
    ad = line.LineAdapter(PlatformConfig(enabled=True, extra={
        "channel_access_token": "offline", "channel_secret": "offline",
        "automatic_push": False, "coalesce_followups": False,
        "slow_response_threshold": 0, **extra,
    }))
    ad._client = MagicMock()
    ad._client.reply = AsyncMock()
    ad._client.loading = AsyncMock()
    ad._client.push = AsyncMock()
    return ad


def event(rid):
    return {"source": {"type": "user", "userId": CHAT}, "replyToken": "fresh",
            "postback": {"data": json.dumps({"action": "show_response", "request_id": rid})}}


def test_cache_ready_survives_recreation_and_delivered_is_saved(tmp_path):
    path = tmp_path / "answers.json"
    cache = line.RequestCache(path=path)
    rid = cache.register_pending(CHAT)
    cache.link_message(rid, "m1")
    cache.set_ready(rid, "saved answer", "m1")
    restored = line.RequestCache(path=path)
    assert restored.get(rid).payload == "saved answer"
    assert restored.get(rid).chat_id == CHAT
    assert restored.get(rid).state is line.State.READY
    restored.mark_delivered(rid)
    assert line.RequestCache(path=path).get(rid).state is line.State.DELIVERED
    if os.name == "posix":
        assert path.stat().st_mode & 0o077 == 0


def test_interrupted_cache_is_not_silently_replayed(tmp_path):
    path = tmp_path / "answers.json"
    cache = line.RequestCache(path=path)
    rid = cache.register_pending(CHAT)
    restored = line.RequestCache(path=path)
    assert restored.get(rid).state is line.State.ERROR
    assert restored.get(rid).payload == line.DEFAULT_INTERRUPTED_TEXT


def test_corrupt_cache_fails_closed_without_overwrite(tmp_path):
    path = tmp_path / "answers.json"
    path.write_text("broken")
    with pytest.raises(ValueError):
        line.RequestCache(path=path)
    assert path.read_text() == "broken"


@pytest.mark.asyncio
async def test_unknown_button_gets_reply_not_silence():
    ad = make_adapter()
    await ad._handle_postback_event(event(str(uuid.uuid4())))
    ad._client.reply.assert_awaited_once()
    ad._client.push.assert_not_awaited()


@pytest.mark.asyncio
async def test_failed_button_reply_stays_ready_and_does_not_push():
    ad = make_adapter()
    rid = ad._cache.register_pending(CHAT)
    ad._cache.set_ready(rid, "answer")
    ad._client.reply.side_effect = TimeoutError("offline")
    await ad._handle_postback_event(event(rid))
    assert ad._cache.get(rid).state is line.State.READY
    ad._client.push.assert_not_awaited()


@pytest.mark.asyncio
async def test_no_token_answer_is_retrievable_by_command_without_model():
    ad = make_adapter()
    ad.handle_message = AsyncMock()
    result = await ad._send_text_chunks(CHAT, "answer", force_push=False)
    assert result.raw_response == {"delivery": "cached", "delivered": False}
    await ad._handle_message_event({"source": {"type": "user", "userId": CHAT},
        "replyToken": "new-token", "message": {"id": "m2", "type": "text", "text": "กดรับคำตอบ"}})
    assert ad._client.reply.await_args.args[1][0]["text"] == "answer"
    ad.handle_message.assert_not_awaited()
    ad._client.push.assert_not_awaited()


@pytest.mark.asyncio
async def test_later_followup_does_not_hide_ready_answer():
    ad = make_adapter()
    rid = ad._cache.register_pending(CHAT)
    ad._cache.set_ready(rid, "first answer")
    ad._store_reply_token(CHAT, "followup", "fresh-token")
    assert ad._cache.get(rid).state is line.State.READY
    assert ad._cache.get(rid).payload == "first answer"
    assert "followup" in ad._reply_tokens[CHAT]


@pytest.mark.asyncio
async def test_transport_blocks_push_before_network():
    client = line._LineClient("offline", allow_push=False)
    with pytest.raises(RuntimeError, match="disabled by policy"):
        await client.push(CHAT, [{"type": "text", "text": "never sent"}])


@pytest.mark.asyncio
async def test_durable_adapter_can_deliver_after_recreation():
    ad = make_adapter(durable_answers=True)
    rid = ad._cache.register_pending(CHAT)
    ad._cache.set_ready(rid, "survived restart")
    restored = make_adapter(durable_answers=True)
    await restored._handle_postback_event(event(rid))
    assert restored._client.reply.await_args.args[1][0]["text"] == "survived restart"
    assert make_adapter(durable_answers=True)._cache.get(rid).state is line.State.DELIVERED


@pytest.mark.asyncio
async def test_standalone_automated_push_is_blocked(monkeypatch):
    monkeypatch.delenv("LINE_CHANNEL_ACCESS_TOKEN", raising=False)
    config = PlatformConfig(enabled=True, extra={"automatic_push": False, "channel_access_token": "offline"})
    result = await line._standalone_send(config, CHAT, "scheduled message")
    assert result["blocked"] is True
    assert result["success"] is False


@pytest.mark.asyncio
async def test_signed_webhook_fetches_restored_answer_over_real_http(monkeypatch):
    import aiohttp
    from aiohttp import web
    import base64
    import hashlib
    import hmac
    monkeypatch.delenv("LINE_CHANNEL_SECRET", raising=False)
    old = make_adapter(durable_answers=True, allowed_users=[CHAT])
    rid = old._cache.register_pending(CHAT)
    old._cache.set_ready(rid, "durable HTTP answer")
    ad = make_adapter(durable_answers=True, allowed_users=[CHAT])
    application = web.Application()
    application.router.add_post('/webhook', ad._handle_webhook)
    runner = web.AppRunner(application)
    await runner.setup()
    site = web.TCPSite(runner, '127.0.0.1', 0)
    await site.start()
    port = runner.addresses[0][1]
    body = json.dumps({'events': [{**event(rid), 'type':'postback', 'webhookEventId':str(uuid.uuid4())}]}).encode()
    signature = base64.b64encode(hmac.new(b'offline', body, hashlib.sha256).digest()).decode()
    try:
        async with aiohttp.ClientSession() as client:
            async with client.post(f'http://127.0.0.1:{port}/webhook', data=body,
                                   headers={'X-Line-Signature':signature}) as response:
                assert response.status == 200
            assert ad._client.reply.await_args.args[1][0]['text'] == 'durable HTTP answer'
            ad._client.push.assert_not_awaited()
            async with client.post(f'http://127.0.0.1:{port}/webhook', data=body,
                                   headers={'X-Line-Signature':'tampered'}) as response:
                assert response.status == 401
    finally:
        await runner.cleanup()
