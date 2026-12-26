"""Offline: a brain turn with the app on runs the model call streamed (mocked AsyncAnthropic client) and emits
turn_start / thinking & text deltas / thinking / tool_call / tool_result / message / turn_end, with summarized
thinking requested and the budget gate + spend record as before. With the app off the call is the plain create()
it always was and nothing is emitted. Background turns show their input as a system message and no reply."""
import asyncio
import os
import sys
import types

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import _setup  # noqa: E402,F401

from aetheris import app_hub, config, db, llm  # noqa: E402
from aetheris.app_hub import hub  # noqa: E402
from aetheris.brain import brain  # noqa: E402

NS = types.SimpleNamespace


class Blk:
    def __init__(self, **kw):
        self.__dict__.update(kw)

    def model_dump(self, exclude_none=True):
        return {k: v for k, v in self.__dict__.items() if v is not None}


def resp(*blocks, stop="end_turn"):
    return NS(content=list(blocks), stop_reason=stop,
              usage=NS(input_tokens=1000, output_tokens=100, cache_read_input_tokens=0,
                       cache_creation_input_tokens=0, server_tool_use=None))


class Stream:
    def __init__(self, r):
        self.r = r

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False

    def __aiter__(self):
        return self._gen()

    async def _gen(self):
        yield NS(type="message_start")
        for i, b in enumerate(self.r.content):
            yield NS(type="content_block_start", index=i, content_block=NS(type=b.type))
            if b.type == "thinking":
                for part in (b.thinking[:5], b.thinking[5:]):
                    yield NS(type="content_block_delta", index=i, delta=NS(type="thinking_delta", thinking=part))
            elif b.type == "text":
                yield NS(type="content_block_delta", index=i, delta=NS(type="text_delta", text=b.text))
            yield NS(type="text", text="synthesized events are ignored")
            yield NS(type="content_block_stop", index=i)
        yield NS(type="message_stop")

    async def get_final_message(self):
        return self.r


class FakeMessages:
    def __init__(self, script, log):
        self.script, self.log = script, log

    def stream(self, **kw):
        self.log.append(("stream", kw))
        return Stream(self.script.pop(0))

    async def create(self, **kw):
        self.log.append(("create", kw))
        return self.script.pop(0)


def script():
    return [
        resp(Blk(type="thinking", thinking="Check the disk first.", signature="s1"),
             Blk(type="text", text="Checking the disk."),
             Blk(type="tool_use", id="tu1", name="run_shell",
                 input={"command": "echo 41%", "timeout_seconds": 10, "background": False}),
             Blk(type="tool_use", id="tu2", name="memory",
                 input={"action": "list", "kind": None, "text": None, "expires": None, "id": None, "mode": None,
                        "start": None, "end": None, "rrule": None, "duration_minutes": None,
                        "break_through": None}), stop="tool_use"),
        resp(Blk(type="thinking", thinking="Report it.", signature="s2"), Blk(type="text", text="Here you go: 41%.")),
    ]


def run(key, text, where, app_on=True, s=None):
    config.APP_TOKEN = "tok" if app_on else ""
    db.ex("DELETE FROM app_events")
    db.ex("DELETE FROM spend")
    db.ex("DELETE FROM history")
    log = []
    m = FakeMessages(s or script(), log)
    llm.client = NS(beta=NS(messages=m), messages=m)
    live = []

    async def go():
        sub = hub.subscribe()
        with app_hub.origin("discord"):
            out = await brain.handle(key, text, where)
        while not sub.q.empty():
            live.append(sub.q.get_nowait())
        hub.unsubscribe(sub)
        return out
    out = asyncio.run(go())
    return out, log, [hub.row(r) for r in db.q("SELECT * FROM app_events ORDER BY id")], live


def test_streamed_turn_emits_the_whole_turn():
    out, log, evs, live = run("main", "how full is the disk", "Discord DM")
    assert out == "Here you go: 41%."
    assert [c for c, _ in log] == ["stream", "stream"]
    kw = log[0][1]
    assert kw["thinking"]["display"] == "summarized" and kw["thinking"]["block_binding"]   # binding kept
    assert kw["betas"] and "on_event" not in kw
    assert db.one("SELECT calls FROM spend")["calls"] == 2                                  # spend recorded as before
    kinds = [e["kind"] for e in evs]
    assert kinds == ["message", "turn_start", "thinking", "tool_call", "tool_call", "message", "tool_result",
                     "tool_result", "thinking", "message", "turn_end"]
    assert evs[0]["data"] == {"role": "user", "text": "how full is the disk", "source": "discord"}
    turn = evs[1]["turn"]
    assert all(e["turn"] == turn for e in evs[1:]) and evs[1]["data"]["actor"] == "aetheris"
    th = [e["data"] for e in evs if e["kind"] == "thinking"]
    assert th[0]["text"] == "Check the disk first." and th[0]["block"] == 0 and th[1]["block"] == 4
    calls = [e["data"] for e in evs if e["kind"] == "tool_call"]
    assert calls[0]["kind"] == "bash" and calls[0]["summary"].startswith("run_shell: echo 41%")
    assert calls[1]["kind"] == "tool" and calls[1]["name"] == "memory" and calls[0]["parent"] is None
    res = {e["data"]["call_id"]: e["data"] for e in evs if e["kind"] == "tool_result"}
    assert "41%" in res["tu1"]["output"] and not res["tu1"]["is_error"]
    msgs = [e["data"]["text"] for e in evs if e["kind"] == "message"][1:]
    assert msgs == ["Checking the disk.", "Here you go: 41%."]
    end = evs[-1]["data"]
    assert end["status"] == "done" and end["tool_calls"] == 1 and end["bash_calls"] == 1 and end["cost_usd"] > 0
    deltas = [(e["kind"], e["data"]["block"], e["data"]["text"]) for e in live if e["kind"].endswith("_delta")]
    assert deltas == [("thinking_delta", 0, "Check"), ("thinking_delta", 0, " the disk first."),
                      ("text_delta", 1, "Checking the disk."), ("thinking_delta", 4, "Repor"),
                      ("thinking_delta", 4, "t it."), ("text_delta", 5, "Here you go: 41%.")]


def test_app_off_is_the_plain_call():
    out, log, evs, live = run("main", "how full is the disk", "Discord DM", app_on=False)
    assert out == "Here you go: 41%."
    assert [c for c, _ in log] == ["create", "create"]
    assert "display" not in log[0][1]["thinking"] and evs == [] and live == []


def test_background_turn_input_is_an_activity_notice_and_no_reply():
    s = [resp(Blk(type="text", text="NOTHING"))]
    out, log, evs, _ = run("main", "events: the x worker finished", "background: worker events", s=s)
    assert out == "NOTHING"
    assert [e for e in evs if e["kind"] == "message"] == []    # nothing in the chat (aetheris.hygiene)
    notes = [e["data"] for e in evs if e["kind"] == "notice"]
    assert notes == [{"text": "events: the x worker finished", "level": "info", "source": "activity",
                      "kind": "background_turn"}]
    assert evs[-1]["kind"] == "turn_end"


def test_channel_keys_have_no_app_thread():
    s = [resp(Blk(type="text", text="hi"))]
    out, log, evs, _ = run("chan:55", "hello", "#general", s=s)
    assert out == "hi" and evs == [] and [c for c, _ in log] == ["create"]


def test_failed_turn_ends_with_error():
    class Boom(FakeMessages):
        def stream(self, **kw):
            raise RuntimeError("overloaded")
    config.APP_TOKEN = "tok"
    db.ex("DELETE FROM app_events")
    m = Boom([], [])
    llm.client = NS(beta=NS(messages=m), messages=m)
    out = asyncio.run(brain.handle("main", "hello", "Discord DM"))
    assert out.startswith("Something went wrong")
    evs = [hub.row(r) for r in db.q("SELECT * FROM app_events ORDER BY id")]
    assert evs[-1]["kind"] == "turn_end" and evs[-1]["data"]["status"] == "error"
    assert evs[-2]["kind"] == "message" and evs[-2]["data"]["text"].startswith("Something went wrong")
