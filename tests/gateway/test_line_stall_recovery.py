"""Regression coverage for photo/follow-up answer stalls; no live LINE sends."""
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from gateway.platforms.base import MessageEvent, ProcessingOutcome, _reply_anchor_for_event
from gateway.run import GatewayRunner, _preserve_queued_followup_history_offset
from tests.gateway.test_line_durable_delivery import CHAT, event, line, make_adapter


@pytest.mark.asyncio
async def test_initial_burst_respects_independent_requests():
    ad = make_adapter(durable_answers=False)
    ad._store_reply_token(CHAT, 'photo', 't1')
    ad._store_reply_token(CHAT, 'followup', 't2')
    await ad._arm_slow_postback(CHAT, 'photo')
    rid = ad._pending_buttons[(CHAT, 'photo')]
    assert ad._cache.get(rid).message_order == ['photo']
    assert 'followup' in ad._reply_tokens[CHAT]
    await ad.send(CHAT, 'photo answer', reply_to='photo')
    await ad._handle_postback_event(event(rid))
    assert ad._client.reply.await_args.args[1][0]['text'] == 'photo answer'
    ad._client.push.assert_not_awaited()


@pytest.mark.asyncio
async def test_direct_queued_response_keeps_exact_anchor():
    runner = object.__new__(GatewayRunner)
    runner._deliver_media_from_response = AsyncMock()
    ad = make_adapter(durable_answers=False)
    ad._store_reply_token(CHAT, 'photo', 't1')
    ad._store_reply_token(CHAT, 'followup', 't2')
    await runner._deliver_queued_first_response('first answer',
        source=SimpleNamespace(chat_id=CHAT), adapter=ad, event_message_id='followup',
        deliver_media=False)
    assert ad._client.reply.await_args.args[0] == 't2'
    assert 'photo' in ad._reply_tokens[CHAT]


def test_recursive_followup_preserves_final_anchor_without_rewriting_input():
    result = _preserve_queued_followup_history_offset(
        {'history_offset': 2}, {'history_offset': 4, 'final_response': 'answer'},
        response_message_id='followup')
    assert result['history_offset'] == 2
    assert result['_final_response_message_id'] == 'followup'
    nested = _preserve_queued_followup_history_offset(
        {'history_offset': 0}, result, response_message_id='older-followup')
    assert nested['_final_response_message_id'] == 'followup'
    e = MessageEvent(text='photo', message_id='photo', source=SimpleNamespace(platform='line'))
    e._final_response_message_id = nested['_final_response_message_id']
    assert _reply_anchor_for_event(e) == 'followup'
    assert e.message_id == 'photo'


@pytest.mark.asyncio
async def test_stale_pending_becomes_terminal_and_keeps_partial_answer(monkeypatch):
    ad = make_adapter(durable_answers=False, pending_timeout_seconds=600)
    rid = ad._cache.register_pending(CHAT)
    ad._cache.link_message(rid, 'photo')
    ad._cache.link_message(rid, 'followup')
    ad._cache.set_ready(rid, 'saved answer', 'photo')
    monkeypatch.setattr(line.time, 'time', lambda: ad._cache.get(rid).created_at + 601)
    await ad._handle_postback_event(event(rid))
    sent = ad._client.reply.await_args.args[1][0]
    assert sent['type'] == 'text'
    assert 'saved answer' in sent['text']
    assert ad._cache.get(rid).state is line.State.DELIVERED
    ad._client.push.assert_not_awaited()


def test_process_recovery_retains_saved_partial(tmp_path):
    p = tmp_path/'answers.json'
    cache = line.RequestCache(path=p)
    rid = cache.register_pending(CHAT)
    cache.link_message(rid, 'photo'); cache.link_message(rid, 'followup')
    cache.set_ready(rid, 'saved answer', 'photo')
    restored = line.RequestCache(path=p)
    assert restored.get(rid).state is line.State.ERROR
    assert 'saved answer' in restored.get(rid).payload
    import json
    durable = json.loads(p.read_text())['entries'][rid]
    assert durable['state'] == 'error'
    assert 'saved answer' in durable['payload']
    updated = durable['updated_at']
    again = line.RequestCache(path=p)
    assert again.get(rid).updated_at == updated


@pytest.mark.asyncio
async def test_fresh_pending_remains_pending(monkeypatch):
    ad = make_adapter(durable_answers=False, pending_timeout_seconds=600)
    rid = ad._cache.register_pending(CHAT)
    now = ad._cache.get(rid).created_at + 50
    monkeypatch.setattr(line.time, 'time', lambda: now)
    await ad._handle_postback_event(event(rid))
    assert ad._cache.get(rid).state is line.State.PENDING
    ad._client.reply.assert_not_awaited()
    ad._client.loading.assert_awaited_once_with(CHAT)


@pytest.mark.asyncio
@pytest.mark.parametrize('outcome', [ProcessingOutcome.FAILURE, ProcessingOutcome.CANCELLED])
async def test_processing_failure_terminates_only_its_own_request(outcome):
    ad = make_adapter(durable_answers=False)
    for mid in ['photo', 'unrelated']:
        ad._store_reply_token(CHAT, mid, 'token-'+mid)
        await ad._arm_slow_postback(CHAT, mid)
    rid = ad._pending_buttons[(CHAT, 'photo')]
    other = ad._pending_buttons[(CHAT, 'unrelated')]
    e = MessageEvent(text='photo', message_id='photo', source=SimpleNamespace(chat_id=CHAT))
    await ad.on_processing_complete(e, outcome)
    assert ad._cache.get(rid).state is line.State.ERROR
    assert ad._cache.get(other).state is line.State.PENDING
    ad._client.push.assert_not_awaited()


@pytest.mark.asyncio
async def test_deadline_is_not_extended_by_user_taps(monkeypatch):
    ad = make_adapter(durable_answers=False, pending_timeout_seconds=600)
    rid = ad._cache.register_pending(CHAT)
    created = ad._cache.get(rid).created_at
    monkeypatch.setattr(line.time, 'time', lambda: created+599)
    await ad._handle_postback_event(event(rid))
    assert ad._cache.get(rid).state is line.State.PENDING
    monkeypatch.setattr(line.time, 'time', lambda: created+601)
    await ad._handle_postback_event(event(rid))
    assert ad._cache.get(rid).state is line.State.DELIVERED


@pytest.mark.asyncio
async def test_late_answer_can_replace_timeout_before_retrieval(monkeypatch):
    ad = make_adapter(durable_answers=False, pending_timeout_seconds=600)
    rid = ad._cache.register_pending(CHAT)
    ad._cache.link_message(rid, 'photo')
    ad._pending_buttons[(CHAT, 'photo')] = rid
    created = ad._cache.get(rid).created_at
    monkeypatch.setattr(line.time, 'time', lambda: created+601)
    ad._cache.prune()
    assert ad._cache.get(rid).state is line.State.ERROR
    await ad.send(CHAT, 'late completed answer', reply_to='photo')
    await ad._handle_postback_event(event(rid))
    assert ad._client.reply.await_args.args[1][0]['text'] == 'late completed answer'
