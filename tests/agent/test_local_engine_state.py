"""The local engine's live state, as a chat can show it.

Strata publishes its queue and its measured rates on ``/metrics``; the clamp proxy in front
of it answers ``/queue`` with the same view per chat. These tests pin the three things a
chat gets from that: the queue DEPTH (the engine's own ``waiting`` counter names only one
phase of it), this chat's PLACE in the queue, and the estimate that follows from them.
"""

import json
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest

from agent.local_engine_state import (engine_state, human_seconds, queue_position, queue_view,
                                      wait_estimate)

_METRICS = {
    "live": {
        "state": "reading",
        "running": 18,
        "waiting": 16,
        "admitting": 11,
        "queued": 0,
        "parallel": 2,
        "prefill_tok_s_mean": 500.0,
        "slots": [{"slot": 0, "state": "decoding"}, {"slot": 1, "state": "reading"}],
    },
    "engine": {"batch_slots": 2, "model": "qwen3.8-flash-next-iq4_xs", "expert_slots": 11172},
    "totals": {"requests": 10, "prompt_ms": 300000.0, "decode_ms": 400000.0},
    "conversation_cache": {"parked": 27, "evictions": 0, "requests": 100, "requests_reused": 84},
}

_QUEUE = {"reading": [
    {"session_id": "a", "title": "first"},
    {"session_id": "b", "title": "second"},
    {"session_id": "c", "title": "third"},
]}


class _Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        payload = _METRICS if self.path == "/metrics" else (_QUEUE if self.path == "/queue" else {})
        body = json.dumps(payload).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


@pytest.fixture
def engine_server():
    server = HTTPServer(("127.0.0.1", 0), _Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_address[1]}/v1"
    finally:
        server.shutdown()
        server.server_close()


class TestEngineState:
    def test_the_summary_of_a_metrics_payload(self, engine_server):
        state = engine_state(engine_server, "k")
        assert state["running"] == 18
        assert state["busy_slots"] == 2
        assert state["total_slots"] == 2
        # 18 in flight, 2 of them in a slot: 16 are waiting for one.
        assert state["depth"] == 16
        assert state["prefill_tok_s"] == 500.0
        assert state["mean_service_s"] == 70.0
        assert state["cache"]["parked"] == 27
        assert state["cache"]["evictions"] == 0

    def test_an_unreachable_engine_yields_no_state(self):
        assert engine_state("http://127.0.0.1:1/v1", "k") is None
        assert engine_state("", "k") is None
        assert engine_state(None, "k") is None


class TestQueuePosition:
    def test_position_of_this_chat(self):
        assert queue_position(_QUEUE, "b") == (2, 3)
        assert queue_position(_QUEUE, "zz") == (None, 3)
        assert queue_position(None, "b") == (None, 0)

    def test_the_view_is_read_from_the_proxy(self, engine_server):
        view = queue_view(engine_server)
        assert view is not None
        assert len(view["reading"]) == 3

    def test_the_view_needs_a_url(self):
        assert queue_view("") is None
        assert queue_view(None) is None


class TestWaitEstimate:
    def test_estimate_combines_the_read_and_the_queue(self):
        state = {"prefill_tok_s": 500.0, "mean_service_s": 70.0, "total_slots": 2}
        # 10 000 tokens left to read at 500 tok/s = 20 s; 4 requests ahead over 2 slots
        # at 70 s each = 140 s.  160 s in all.
        assert wait_estimate(state, ahead=4, remaining_tokens=10000) == "3 min"

    def test_no_state_no_estimate(self):
        assert wait_estimate(None, ahead=4) is None

    def test_a_read_alone_is_an_estimate(self):
        state = {"prefill_tok_s": 500.0, "mean_service_s": None, "total_slots": 2}
        assert wait_estimate(state, ahead=0, remaining_tokens=5000) == "10s"

    def test_human_seconds(self):
        assert human_seconds(9) == "9s"
        assert human_seconds(95) == "2 min"
        assert human_seconds(7200) == "2h 00 min"
