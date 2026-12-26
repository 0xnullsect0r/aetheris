"""Offline: a worker's stream-json output (recorded lines, fed through Worker._read_loop) becomes app events in its
project thread: live deltas, thinking with seconds, messages, tool calls (bash / mcp / agent, sub-agent parent),
flattened tool results, turn_end with duration and cost. The Discord sink still gets exactly what it got before.
--include-partial-messages is added only while the app is on."""
import asyncio
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import _setup  # noqa: E402,F401

from aetheris import app_hub, app_stream, config, db  # noqa: E402
from aetheris.app_hub import hub  # noqa: E402
from aetheris.workers import Sink, manager  # noqa: E402

BIG = "y" * (70 * 1024)


def se(event, parent=None):
    return {"type": "stream_event", "event": event, "parent_tool_use_id": parent, "session_id": "s1"}


def block(i, typ, **extra):
    return se({"type": "content_block_start", "index": i, "content_block": {"type": typ, **extra}})


def delta(i, typ, key, text):
    return se({"type": "content_block_delta", "index": i, "delta": {"type": typ, key: text}})


def stop(i):
    return se({"type": "content_block_stop", "index": i})


def assistant(*blocks, parent=None):
    return {"type": "assistant", "message": {"id": "msg", "role": "assistant", "content": list(blocks)},
            "parent_tool_use_id": parent, "session_id": "s1"}


def result_of(tid, content, is_error=False, parent=None):
    return {"type": "user", "message": {"role": "user", "content": [
        {"type": "tool_result", "tool_use_id": tid, "content": content, "is_error": is_error}]},
        "parent_tool_use_id": parent}


LINES = [
    {"type": "system", "subtype": "init", "session_id": "s1", "tools": ["Bash"]},
    se({"type": "message_start", "message": {"id": "m1"}}),
    block(0, "thinking", thinking=""), delta(0, "thinking_delta", "thinking", "Let me look"), stop(0),
    assistant({"type": "thinking", "thinking": "Let me look at the tests.", "signature": "sig"}),
    block(1, "text", text=""), delta(1, "text_delta", "text", "Running "), delta(1, "text_delta", "text", "tests"),
    stop(1),
    assistant({"type": "text", "text": "Running tests"}),
    block(2, "tool_use", id="toolu_1", name="Bash", input={}), stop(2),
    assistant({"type": "tool_use", "id": "toolu_1", "name": "Bash",
               "input": {"command": "pytest -q", "description": "Run the tests"}}),
    result_of("toolu_1", "3 passed"),
    se({"type": "message_start", "message": {"id": "m2"}}),
    block(0, "text", text=""), delta(0, "text_delta", "text", "Delegating"), stop(0),
    assistant({"type": "text", "text": "Delegating the review."}),
    assistant({"type": "tool_use", "id": "toolu_2", "name": "Task", "input": {"prompt": "review a.py"}}),
    se({"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": "sub"}}, parent="toolu_2"),
    assistant({"type": "text", "text": "sub-agent chatter"}, parent="toolu_2"),
    assistant({"type": "tool_use", "id": "toolu_3", "name": "Read", "input": {"file_path": "/tmp/tp/a.py"}},
              parent="toolu_2"),
    result_of("toolu_3", BIG, parent="toolu_2"),
    result_of("toolu_2", [{"type": "text", "text": "looks fine"},
                          {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": "AAA"}}]),
    assistant({"type": "tool_use", "id": "toolu_4", "name": "mcp__aetheris__tell_owner", "input": {"text": "done"}}),
    result_of("toolu_4", [{"type": "text", "text": "ok"}], is_error=True),
    {"type": "result", "subtype": "success", "is_error": False, "duration_ms": 12345, "total_cost_usd": 0.42,
     "result": "All done"},
]


class RecSink(Sink):
    def __init__(self):
        self.calls = []

    async def worker_text(self, w, text):
        self.calls.append(("text", text))

    async def worker_tools(self, w, lines):
        self.calls.append(("tools", lines))

    async def worker_result(self, w, result, cost):
        self.calls.append(("result", result, cost))

    async def worker_exit(self, w, rc, err):
        self.calls.append(("exit", rc))


class FakeProc:
    def __init__(self, lines, rc=0):
        self.stdout = asyncio.StreamReader(limit=64 * 1024 * 1024)   # as workers.ensure_running
        for ln in lines:
            self.stdout.feed_data((json.dumps(ln) + "\n").encode())
        self.stdout.feed_eof()
        self.stderr = None
        self.returncode = None
        self._rc = rc
        self.pid = 4242

    async def wait(self):
        self.returncode = self._rc
        return self._rc


def run_worker(lines, app_on=True, rc=0):
    config.APP_TOKEN = "tok" if app_on else ""
    db.ex("DELETE FROM app_events")
    sink = RecSink()
    manager.sink = sink

    async def go():
        w = manager.create("TestProject", "/tmp/tp", "builder", None, "build it")
        s = app_stream.worker_stream(w)
        if s:
            with app_hub.origin("discord"):
                s.on_send("please run the tests")
        w.busy = True
        w.proc = FakeProc(lines, rc)
        await w._read_loop()
        return w
    w = asyncio.run(go())
    return w, sink, [hub.row(r) for r in db.q("SELECT * FROM app_events ORDER BY id")]


def test_stream_json_to_events():
    w, sink, evs = run_worker(LINES)
    th = {e["thread"] for e in evs}
    assert th == {"project:testproject"}
    kinds = [e["kind"] for e in evs]
    body = [k for k in kinds if k != "worker_state"]
    assert body == ["message", "turn_start", "thinking", "message", "tool_call", "tool_result", "message",
                    "tool_call", "tool_call", "tool_result", "tool_result", "tool_call", "tool_result", "turn_end"]
    by = lambda k: [e for e in evs if e["kind"] == k]  # noqa: E731
    user = by("message")[0]["data"]
    assert user == {"role": "user", "text": "please run the tests", "source": "discord"}
    turn = by("turn_start")[0]["turn"]
    assert by("turn_start")[0]["data"] == {"actor": w.id, "label": f"builder {w.id}"}
    assert all(e.get("turn") == turn for e in evs if e["kind"] != "worker_state" and e["data"].get("role") != "user")
    assert "turn" not in by("message")[0]                # input messages belong to no turn
    th0 = by("thinking")[0]["data"]
    assert th0["text"] == "Let me look at the tests." and th0["block"] == 0 and th0["seconds"] >= 0
    texts = [e["data"] for e in by("message")[1:]]
    assert [t["text"] for t in texts] == ["Running tests", "Delegating the review."]   # no sub-agent chatter
    assert all(t["role"] == "assistant" and t["source"] == "worker" for t in texts)
    calls = {e["data"]["call_id"]: e["data"] for e in by("tool_call")}
    assert calls["toolu_1"]["kind"] == "bash" and calls["toolu_1"]["input"]["command"] == "pytest -q"
    assert calls["toolu_1"]["summary"] == "Bash Run the tests" and calls["toolu_1"]["parent"] is None
    assert calls["toolu_2"]["kind"] == "agent"
    assert calls["toolu_3"]["kind"] == "tool" and calls["toolu_3"]["parent"] == "toolu_2"
    assert calls["toolu_4"]["kind"] == "mcp"
    res = {e["data"]["call_id"]: e["data"] for e in by("tool_result")}
    assert res["toolu_1"] == {"call_id": "toolu_1", "output": "3 passed", "is_error": False, "truncated": False}
    assert res["toolu_3"]["truncated"] and len(res["toolu_3"]["output"]) < len(BIG)
    assert res["toolu_2"]["output"] == "looks fine\n[image: image/png]"
    assert res["toolu_4"]["is_error"] and res["toolu_4"]["output"] == "ok"
    end = by("turn_end")[0]["data"]
    assert end == {"seconds": 12.35, "thinking_seconds": end["thinking_seconds"], "tool_calls": 3, "bash_calls": 1,
                   "status": "done", "cost_usd": 0.42}
    states = [e["data"]["state"] for e in by("worker_state")]
    assert states[0] == "new" and states[-2:] == ["running", "suspended"]   # turn just done (recent activity), then the process ended


def test_live_deltas_reach_subscribers_with_running_block_numbers():
    async def go():
        config.APP_TOKEN = "tok"
        sub = hub.subscribe()
        await asyncio.to_thread(lambda: None)
        return sub
    sub = asyncio.run(go())
    run_worker(LINES)
    got = []
    while not sub.q.empty():
        got.append(sub.q.get_nowait())
    hub.unsubscribe(sub)
    deltas = [(e["kind"], e["data"]["block"], e["data"]["text"]) for e in got if e["kind"].endswith("_delta")]
    # blocks 0-2 in the first model call, the second call continues at 3; sub-agent deltas are not streamed
    assert deltas == [("thinking_delta", 0, "Let me look"), ("text_delta", 1, "Running "), ("text_delta", 1, "tests"),
                      ("text_delta", 3, "Delegating")]
    assert all("id" not in e for e in got if e["kind"].endswith("_delta"))


def test_discord_sink_unchanged_with_or_without_the_app():
    _, on, evs_on = run_worker(LINES, app_on=True)
    _, off, evs_off = run_worker(LINES, app_on=False)
    assert on.calls == off.calls and evs_off == []
    assert ("text", "Running tests") in on.calls and ("result", "All done", 0.42) in on.calls


def test_exit_mid_turn_ends_the_turn_with_a_notice():
    lines = LINES[:12]   # cut off before the result
    w, sink, evs = run_worker(lines, rc=1)
    end = [e for e in evs if e["kind"] == "turn_end"][0]["data"]
    assert end["status"] == "error"
    notice = [e for e in evs if e["kind"] == "notice"][0]["data"]
    assert notice["level"] == "warn" and w.id in notice["text"]
    assert ("exit", 1) in sink.calls


def test_partial_messages_flag_only_with_the_app(monkeypatch):
    config.APP_TOKEN = "tok"
    w = manager.create("TestProject", "/tmp/tp", "builder", None, "x")
    assert _started_spec(w, monkeypatch)["partial"] is True        # the Agent SDK's include_partial_messages
    config.APP_TOKEN = ""
    assert _started_spec(w, monkeypatch)["partial"] is False


def _started_spec(w, monkeypatch):
    """The session spec the real detached Agent SDK start passes to the runner (nothing spawned)."""
    import _sdkstart
    spawned = []
    _sdkstart.patch(monkeypatch, type(w), spawned)

    async def go():
        await w._start_sdk_detached(w._env())
        w._reader.cancel()
    asyncio.run(go())
    w.proc = None
    return _sdkstart.sdk_spec(spawned[0])[0]


def test_flatten():
    assert app_stream.flatten(None) == "" and app_stream.flatten("plain") == "plain"
    assert app_stream.flatten([{"type": "text", "text": "a"}, {"type": "document"}]) == "a\n[document]"


def test_turn_starts_only_once_the_agent_runs_and_a_failed_start_closes_it(monkeypatch):
    """The input reaches the app at once, but turn_start waits for begin() (after ensure_running); a failed or
    stopped start closes the turn: the app never shows 'working' with nothing running."""
    from aetheris import app_stream as S
    events = []
    monkeypatch.setattr(S, "emit", lambda thread, kind, data=None, turn=None, *a, **k: events.append(kind))

    class W:
        id, kind, project = "wt1", "builder", "turnproj"
    st = S.WorkerStream(W()) if hasattr(S, "WorkerStream") else None
    if st is None:
        import pytest
        pytest.skip("no WorkerStream class")
    st.on_send("hello", begin=False)
    assert "turn_start" not in events and st.turn is None
    st.begin()
    assert events.count("turn_start") == 1 and st.turn is not None
    st.fail_start("boom")
    assert "turn_end" in events and st.turn is None
    st.fail_start("again")                 # nothing open: no second turn_end
    assert events.count("turn_end") == 1
