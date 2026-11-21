"""Regression for #49225 — codex app-server turns must reach the session DB
exactly once.

The codex app-server runtime (``run_codex_app_server_turn``) is an early-return
path that bypasses ``conversation_loop`` and therefore never runs the loop's
per-step ``_persist_session()`` flushes. Before the fix, the projected
assistant/tool messages were persisted *nowhere* (state.db got only
session_meta rows), leaving ``session_search`` (FTS) and conversation-distill
blind to real gateway conversations.

The fix has the codex runtime flush its own projected messages via
``_flush_messages_to_session_db()`` (idempotent through the intrinsic
``_DB_PERSISTED_MARKER``) and return ``agent_persisted=True`` so the gateway
skips its own ``append_to_transcript`` DB write. This is critical: the inbound
user turn is already flushed at turn start (``turn_context._persist_session``),
and ``append_message`` is a raw INSERT with no dedup — a gateway re-write would
duplicate the user turn (#860 / #42039). This test locks in:

1. ``run_codex_app_server_turn`` flushes projected messages and returns
   ``agent_persisted=True``.
2. Exactly-once persistence: the already-flushed user turn is NOT re-written,
   and the new projected assistant message lands once.
3. The gateway resolution expression preserves standard-runtime behaviour.
"""

import tempfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

from agent.codex_runtime import run_codex_app_server_turn
from persistence.conversation.messages import TranscriptRead, TranscriptView
from persistence_assembly import open_persistence, profile_scope
from run_agent import AIAgent
from tests.fixtures.storage_read import transcript_rows
from tests.fixtures.storage_seed import seed_session

def _make_turn():
    return SimpleNamespace(
        interrupted=False,
        error=None,
        thread_id="thread-1",
        turn_id="turn-1",
        projected_messages=[{"role": "assistant", "content": "CODEX_ASSISTANT"}],
        tool_iterations=0,
        final_text="CODEX_ASSISTANT",
        should_retire=False,
    )

def _make_agent(session_db=None, session_id="sess-codex"):
    agent = MagicMock()
    # Pre-seed the session so run_codex_app_server_turn skips the spawn block.
    agent._codex_session = MagicMock()
    agent._codex_session.run_turn.return_value = _make_turn()
    agent._codex_session_prompt = None  # seeded session: no recorded composition to compare
    agent.tool_progress_callback = None
    agent._iters_since_skill = 0
    agent._skill_nudge_interval = 0
    agent.valid_tool_names = set()
    agent._session_db = session_db
    agent._session_db_created = True
    agent.session_id = session_id
    return agent

def test_codex_success_flushes_and_reports_persisted():
    """Codex success turn must self-persist and return agent_persisted=True."""
    agent = _make_agent(session_db=None)  # no DB -> flush is a no-op, still True
    result = run_codex_app_server_turn(
        agent,
        user_message="hello",
        original_user_message="hello",
        messages=[{"role": "user", "content": "hello"}],
        effective_task_id="task-1",
    )
    assert result["completed"] is True
    assert isinstance(result["messages"][-1]["timestamp"], float)
    # With the agent as sole persister, the gateway must SKIP its DB write.
    assert result["agent_persisted"] is True

def test_codex_user_interrupt_is_reported_and_cleared():
    agent = _make_agent(session_db=None)
    turn = _make_turn()
    turn.interrupted = True
    turn.final_text = ""
    agent._codex_session.run_turn.return_value = turn
    agent._interrupt_requested = True
    agent._interrupt_message = "new correction"

    def clear_interrupt():
        agent._interrupt_requested = False
        agent._interrupt_message = None

    agent.clear_interrupt.side_effect = clear_interrupt
    result = run_codex_app_server_turn(
        agent,
        user_message="hello",
        original_user_message="hello",
        messages=[{"role": "user", "content": "hello"}],
        effective_task_id="task-1",
    )

    assert result["interrupted"] is True
    assert result["interrupt_message"] == "new correction"
    agent.clear_interrupt.assert_called_once_with()
    assert agent._interrupt_requested is False

def test_codex_turn_persists_each_message_exactly_once():
    """The user turn (flushed at turn start) must not be duplicated; the
    projected assistant message must land once.  Uses a real store and the
    real AIAgent._flush_messages_to_session_db to prove no #860/#42039
    duplicate-write regression on the codex path."""
    tmp = tempfile.mkdtemp(prefix="codex_persist_")
    db = None
    try:
        db = open_persistence(profile_scope(home=Path(tmp)))
        sid = "sess-codex-once"
        seed_session(db, sid, "telegram", model="codex")

        # Real agent bound to this DB/session, minimal construction.
        agent = AIAgent(
            api_key="test-key",
            base_url="https://openrouter.ai/api/v1",
            quiet_mode=True,
            skip_context_files=True,
            skip_memory=True,
            persistence=db,
            session_id=sid,
        )
        agent._session_db_created = True
        agent._codex_session = MagicMock()
        agent._codex_session.run_turn.return_value = _make_turn()
        agent.tool_progress_callback = None

        # Model the real flow: the inbound user turn is flushed at turn start
        # (turn_context._persist_session) on the SAME `messages` list the codex
        # path later reuses. That flush stamps _DB_PERSISTED_MARKER on the user
        # dict, so the codex-path flush skips it — no duplicate.
        user_msg = {"role": "user", "content": "USER_TURN"}
        messages = [user_msg]
        agent._flush_messages_to_session_db(messages)  # turn-start flush

        result = run_codex_app_server_turn(
            agent,
            user_message="USER_TURN",
            original_user_message="USER_TURN",
            messages=messages,
            effective_task_id="task-1",
        )
        assert result["agent_persisted"] is True

        rows = transcript_rows(db, sid, TranscriptRead(view=TranscriptView.ALL))
        contents = [r["content"] for r in rows]
        # Exactly one user turn, exactly one assistant turn — no duplicates.
        assert contents.count("USER_TURN") == 1, contents
        assert contents.count("CODEX_ASSISTANT") == 1, contents
        assistant_row = next(
            row for row in rows if row["content"] == "CODEX_ASSISTANT"
        )
        assert isinstance(assistant_row["timestamp"], float)
        # session_search can now see the codex conversation.
        hits = {hit.session_id for hit in db.search.search_messages("CODEX_ASSISTANT")}
        assert sid in hits
    finally:
        import shutil

        if db is not None:
            db.close()
        shutil.rmtree(tmp, ignore_errors=True)


def test_codex_kanban_turn_timeout_is_twenty_minutes(monkeypatch):
    monkeypatch.setenv("HERMES_KANBAN_TASK", "t_gui")
    monkeypatch.delenv("HERMES_CODEX_TURN_TIMEOUT_SECONDS", raising=False)
    assert _codex_turn_timeout_seconds() == 1200.0


def test_codex_non_kanban_timeout_stays_ten_minutes(monkeypatch):
    monkeypatch.delenv("HERMES_KANBAN_TASK", raising=False)
    monkeypatch.delenv("HERMES_CODEX_TURN_TIMEOUT_SECONDS", raising=False)
    assert _codex_turn_timeout_seconds() == 600.0


def test_codex_kanban_plain_text_exit_gets_bounded_finalize_nudge(monkeypatch):
    agent = _make_agent(session_db=None)
    first = _make_turn()
    continuation = _make_turn()
    continuation.final_text = "READY FOR REVIEW"
    continuation.projected_messages = [
        {"role": "assistant", "content": "READY FOR REVIEW"}
    ]
    agent._codex_session.run_turn.return_value = continuation
    ownership = iter([True, False])
    monkeypatch.setenv("HERMES_KANBAN_TASK", "t_gui")
    monkeypatch.setattr(
        "agent.codex_runtime._kanban_task_still_owned_by_this_run",
        lambda: next(ownership),
    )

    result = _finalize_codex_kanban_turn(agent, first)

    assert result.final_text == "READY FOR REVIEW"
    assert len(result.projected_messages) == 2
    _, kwargs = agent._codex_session.run_turn.call_args
    assert kwargs["turn_timeout"] == 300.0
    assert "kanban_request_review" in kwargs["user_input"]


def test_codex_kanban_repeated_plain_text_exit_blocks_card(monkeypatch):
    agent = _make_agent(session_db=None)
    first = _make_turn()
    agent._codex_session.run_turn.side_effect = [_make_turn(), _make_turn()]
    monkeypatch.setenv("HERMES_KANBAN_TASK", "t_gui")
    monkeypatch.setattr(
        "agent.codex_runtime._kanban_task_still_owned_by_this_run",
        lambda: True,
    )
    blocked = []
    monkeypatch.setattr(
        "agent.codex_runtime._block_kanban_after_codex_failure",
        lambda reason: blocked.append(str(reason)) or True,
    )

    result = _finalize_codex_kanban_turn(agent, first)

    assert agent._codex_session.run_turn.call_count == 2
    assert blocked and "two terminal-callback nudges" in blocked[0]
    assert result.error == blocked[0]


def test_codex_transport_interruption_still_gets_finalize_nudge(monkeypatch):
    agent = _make_agent(session_db=None)
    first = _make_turn()
    first.interrupted = True
    agent._interrupt_requested = False
    continuation = _make_turn()
    agent._codex_session.run_turn.return_value = continuation
    ownership = iter([True, False])
    monkeypatch.setenv("HERMES_KANBAN_TASK", "t_gui")
    monkeypatch.setattr(
        "agent.codex_runtime._kanban_task_still_owned_by_this_run",
        lambda: next(ownership),
    )

    result = _finalize_codex_kanban_turn(agent, first)

    assert agent._codex_session.run_turn.call_count == 1
    assert result.interrupted is False


def test_codex_final_board_guard_blocks_any_still_running_card(monkeypatch):
    turn = _make_turn()
    monkeypatch.setattr(
        "agent.codex_runtime._kanban_task_still_owned_by_this_run",
        lambda: True,
    )
    blocked = []
    monkeypatch.setattr(
        "agent.codex_runtime._block_kanban_after_codex_failure",
        lambda reason: blocked.append(str(reason)) or True,
    )

    _fail_closed_if_codex_kanban_is_still_running(turn)

    assert blocked
    assert "bounded continuation guard" in blocked[0]
    assert turn.error == blocked[0]


def test_codex_runtime_exception_emits_terminal_kanban_callback(monkeypatch):
    agent = _make_agent(session_db=None)
    agent._codex_session.run_turn.side_effect = RuntimeError("transport broke")
    blocked = []
    monkeypatch.setattr(
        "agent.codex_runtime._block_kanban_after_codex_failure",
        lambda error: blocked.append(str(error)) or True,
    )

    result = run_codex_app_server_turn(
        agent,
        user_message="hello",
        original_user_message="hello",
        messages=[{"role": "user", "content": "hello"}],
        effective_task_id="task-1",
    )

    assert blocked == ["transport broke"]
    assert result["completed"] is False
    assert result["error"] == "transport broke"

