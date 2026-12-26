"""Offline: the brain on the owner's Claude subscription (brain.backend: subscription) via a fake Agent SDK client.
Tools go through Brain._checked_tool, the guards nudge in the same session, a usage limit falls back to the API
path, the session is resumed per conversation, and every exchange is mirrored into Aetheris's history."""
import asyncio
import os
import sys
import types

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import _setup  # noqa: E402,F401

from aetheris import brain as B, config, db, llm, sub_brain  # noqa: E402

_get = config.get


def backend(mode, fallback=True):
    config.get = lambda k, d=None: (mode if k == "brain.backend" else fallback if k == "brain.fallback_to_api"
                                    else _get(k, d))


def teardown_function(_f):
    config.get = _get


# fake SDK message types (sub_brain dispatches on the class name)
class TextBlock:
    def __init__(self, text):
        self.text = text


class ToolUseBlock:
    def __init__(self, name, input, id="tu1"):
        self.name, self.input, self.id = name, input, id


class AssistantMessage:
    def __init__(self, *content, error=None):
        self.content, self.error = list(content), error


class ResultMessage:
    def __init__(self, result="", is_error=False, session_id="sess-1", subtype="success", status=None):
        self.result, self.is_error, self.session_id, self.subtype = result, is_error, session_id, subtype
        self.errors, self.api_error_status = [], status


class FakeClient:
    """Plays a script: each query() pops the next list of messages; tool_use blocks call the real MCP handler."""
    def __init__(self, options, script, log):
        self.options, self.script, self.log = options, script, log
        server = options.mcp_servers["aetheris"]
        self.tools = {t.name: t for t in server["instance"]._tools} if False else None

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False

    async def query(self, text):
        self.log.append(("query", text, self.options.resume))
        self.current = self.script.pop(0)

    async def receive_response(self):
        for m in self.current:
            if callable(m):
                m = await m(self.options)
            yield m


def run_turn(script, text="how many jobs are there?", key="t1", mode="subscription"):
    backend(mode)
    api_was = llm.create
    if not getattr(llm.create, "_fake", False):
        async def no_network(**kw):
            raise RuntimeError("test tried the real API")
        llm.create = no_network
    log = []
    orig = sub_brain._client_factory
    sub_brain._client_factory = lambda options: FakeClient(options, script, log)
    b = B.Brain.__new__(B.Brain)
    B.Brain.__init__(b)
    b.context_block = lambda where, *a, **k: "<context/>"
    try:
        out = asyncio.run(b._dispatch_turn(key, text, "test", None, False, None))
    finally:
        sub_brain._client_factory, llm.create = orig, api_was
    return out, log, b


def test_turn_resumes_its_session_and_mirrors_history():
    db.kv_set("sub_sessions", {})
    out, log, b = run_turn([[AssistantMessage(TextBlock("There are no jobs right now.")),
                             ResultMessage("There are no jobs right now.", session_id="s-42")]], key="k1")
    assert out == "There are no jobs right now." and db.kv_get("sub_sessions")["k1"] == "s-42"
    assert log[0][2] is None                                            # first turn: a new session
    h = b._load("k1")
    assert h[-1]["content"][0]["text"] == "There are no jobs right now."
    out, log, b = run_turn([[ResultMessage("Still none.", session_id="s-42")]], key="k1")
    assert log[0][2] == "s-42"                                         # the session is resumed


def test_answer_guard_nudges_inside_the_same_session():
    db.kv_set("sub_sessions", {})
    script = [[AssistantMessage(TextBlock("On it, checking now.")), ResultMessage("On it, checking now.")],
              [AssistantMessage(TextBlock("There are 2 jobs: a backup and a build.")),
               ResultMessage("There are 2 jobs: a backup and a build.")]]
    out, log, _ = run_turn(script, text="how many jobs are there?")
    assert len(log) == 2 and "does not answer it yet" in log[1][1] and out.startswith("There are 2 jobs")


def test_usage_limit_falls_back_to_the_api():
    db.kv_set("sub_sessions", {})

    async def create(**kw):
        return types.SimpleNamespace(content=[types.SimpleNamespace(
            type="text", text="API reply.", model_dump=lambda **k: {"type": "text", "text": "API reply."})],
            stop_reason="end_turn")
    create._fake = True
    orig = llm.create
    llm.create = create
    try:
        out, log, b = run_turn([[ResultMessage("Claude AI usage limit reached|resets 7pm", is_error=True,
                                               subtype="error_during_execution")]], text="Say hi.")
    finally:
        llm.create = orig
    assert out == "API reply." and db.one("SELECT 1 FROM audit WHERE action='sub_fallback'")


def test_no_fallback_when_disabled():
    db.kv_set("sub_sessions", {})
    backend("subscription", fallback=False)
    log = []
    orig = sub_brain._client_factory
    sub_brain._client_factory = lambda o: FakeClient(o, [[ResultMessage("usage limit reached", is_error=True)]], log)
    b = B.Brain.__new__(B.Brain)
    B.Brain.__init__(b)
    b.context_block = lambda where, *a, **k: "<context/>"
    try:
        out = asyncio.run(b._dispatch_turn("k3", "hi", "test", None, False, None))
    finally:
        sub_brain._client_factory = orig
    assert "subscription is unavailable" in out and b.failed["k3"]


def test_api_backend_never_touches_the_sdk():
    called = []
    orig = sub_brain.turn

    async def boom(*a, **k):
        called.append(1)
    sub_brain.turn = boom

    async def create(**kw):
        return types.SimpleNamespace(content=[types.SimpleNamespace(
            type="text", text="ok", model_dump=lambda **k: {"type": "text", "text": "ok"})], stop_reason="end_turn")
    o = llm.create
    llm.create = create
    try:
        backend("api")
        b = B.Brain.__new__(B.Brain)
        B.Brain.__init__(b)
        b.context_block = lambda where, *a, **k: "<context/>"
        b._load, b._save = (lambda key: []), (lambda key, m: None)
        asyncio.run(b._dispatch_turn("k4", "hi", "test", None, False, None))
    finally:
        sub_brain.turn, llm.create = orig, o
    assert called == []


def test_the_brains_tools_run_through_checked_tool():
    """The in-process MCP tools call Brain._checked_tool (guards included) with the model's arguments."""
    db.kv_set("sub_sessions", {})
    seen = []

    async def call_tool(options):
        server = options.mcp_servers["aetheris"]
        checks.append(server["type"] == "sdk" and server["name"] == "aetheris")
        checks.append("mcp__aetheris__job_status" in options.allowed_tools and options.tools == [] and "WebFetch" in options.disallowed_tools)
        checks.append(options.setting_sources == [] and options.permission_mode == "bypassPermissions")
        res = await sub_brain._last_tools["job_status"].handler({"action": "list", "job_id": None})   # the model's call
        checks.append(res["content"][0]["text"] == "no jobs")
        return AssistantMessage(TextBlock("Checking jobs."), ToolUseBlock("mcp__aetheris__job_status", {"action": "list"}))
    checks = []

    orig = B.Brain._checked_tool

    async def checked(self, u, key, evidence, chk):
        seen.append((u.name, u.input))
        return "no jobs"
    B.Brain._checked_tool = checked
    o = llm.create

    async def no_api(**kw):  # noqa: E306
        raise AssertionError("must not fall back to the API: " + str(db.q("SELECT detail FROM audit WHERE "
                                                                          "action='sub_fallback'")[-1:]))
    no_api._fake = True
    llm.create = no_api
    try:
        out, log, b = run_turn([[call_tool, ResultMessage("No jobs are running.")]], text="Check the jobs.")
    finally:
        B.Brain._checked_tool, llm.create = orig, o
    assert checks == [True, True, True, True], checks
    assert seen == [("job_status", {"action": "list", "job_id": None})] and out == "No jobs are running."


def test_cli_wrapper_strips_the_api_key():
    w = sub_brain._cli_wrapper()
    body = open(w).read()
    assert "env -u ANTHROPIC_API_KEY" in body and os.access(w, os.X_OK)


class FakeEm:
    def __init__(self):
        self.ended, self.messages = [], []

    def end(self, status, final=None):
        self.ended.append((status, final))

    def message(self, text):
        self.messages.append(text)

    def on_response(self, *a):
        pass

    def results(self, *a):
        pass


def test_app_owner_turn_gets_its_reply_and_turn_end():
    """Live 16:19-16:57: every app message from the owner got turn_start (and tool calls) but no reply and no
    turn_end: the subscription path never closed the app turn (the API path does, in _turn)."""
    db.kv_set("sub_sessions", {})
    em = FakeEm()
    backend("subscription")
    log = []
    orig = sub_brain._client_factory
    sub_brain._client_factory = lambda o: FakeClient(o, [[ResultMessage("Three agents have open tasks.")]], log)
    b = B.Brain.__new__(B.Brain)
    B.Brain.__init__(b)
    b.context_block = lambda where, *a, **k: "<context/>"
    b.__dict__.setdefault("app_turns", {})["main"] = em
    try:
        out = asyncio.run(b._dispatch_turn("main", "Status?", "Aetheris app", None, False, None))
    finally:
        sub_brain._client_factory = orig
    assert out == "Three agents have open tasks." and em.ended == [("done", "Three agents have open tasks.")]


def test_placeholder_final_is_no_reply_in_the_app():
    db.kv_set("sub_sessions", {})
    em = FakeEm()
    backend("subscription")
    log = []
    orig = sub_brain._client_factory
    sub_brain._client_factory = lambda o: FakeClient(o, [[AssistantMessage(TextBlock("No response requested.")),
                                                           ResultMessage("No response requested.")]], log)
    b = B.Brain.__new__(B.Brain)
    B.Brain.__init__(b)
    b.context_block = lambda where, *a, **k: "<context/>"
    b.__dict__.setdefault("app_turns", {})["k9"] = em
    try:
        asyncio.run(b._dispatch_turn("k9", "ok thanks", "Aetheris app", None, False, None))
    finally:
        sub_brain._client_factory = orig
    assert em.ended == [("done", "")] and em.messages == []


def test_images_ride_on_the_subscription_as_content_blocks():
    from aetheris import attachments
    db.kv_set("sub_sessions", {})
    png = bytes.fromhex("89504e470d0a1a0a0000000d4948445200000001000000010806000000"
                        "1f15c4890000000d49444154789c6360000002000154a24f5d0000000049454e44ae426082")
    meta = attachments.save(png, "shot.png")
    backend("subscription")
    log = []
    orig, api_was = sub_brain._client_factory, llm.create

    async def no_network(**kw):
        raise RuntimeError("test tried the real API")
    llm.create = no_network

    class ImgClient(FakeClient):
        async def query(self, prompt):
            if isinstance(prompt, str):
                return await super().query(prompt)
            msgs = [m async for m in prompt]
            self.log.append(("query", msgs, self.options.resume))
            self.current = self.script.pop(0)
    script = [[ResultMessage("A one-pixel image.")]]
    sub_brain._client_factory = lambda options: ImgClient(options, script, log)
    b = B.Brain.__new__(B.Brain)
    B.Brain.__init__(b)
    b.context_block = lambda where, *a, **k: "<context/>"
    try:
        out = asyncio.run(b._dispatch_turn("k-img", "what is this?", "test", None, False, [meta["id"]]))
    finally:
        sub_brain._client_factory, llm.create = orig, api_was
    assert out == "A one-pixel image."
    content = log[0][1][0]["message"]["content"]
    assert any(c["type"] == "image" for c in content) and "what is this?" in content[0]["text"]


def test_quick_calls_use_the_subscription_and_fall_back_to_the_api():
    backend("subscription")
    seen = []

    class QuickClient:
        def __init__(self, options):
            self.options = options

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def query(self, prompt):
            seen.append((prompt, self.options.tools, self.options.max_turns))

        async def receive_response(self):
            yield ResultMessage(self.result)
    orig, api_was = sub_brain._client_factory, llm.create
    api_calls = []

    async def create(**kw):
        api_calls.append(kw)
        return types.SimpleNamespace(content=[types.SimpleNamespace(type="text", text="from the api")])
    llm.create = create
    try:
        QuickClient.result = "a summary"
        sub_brain._client_factory = QuickClient
        assert asyncio.run(llm.quick("summarize this")) == "a summary"
        assert seen == [("summarize this", [], 1)] and api_calls == []
        QuickClient.result = "You've hit your usage limit · resets 5pm"
        assert asyncio.run(llm.quick("summarize this")) == "from the api"
        assert len(api_calls) == 1
        assert asyncio.run(llm.quick("dictation", subscription=False)) == "from the api" and len(seen) == 2
    finally:
        sub_brain._client_factory, llm.create = orig, api_was


def test_no_safe_mode_text_while_the_subscription_works_and_honest_when_it_fails():
    from aetheris import bot as BOT
    db.kv_set("sub_sessions", {})
    out, _, _ = run_turn([[ResultMessage("All fine.")]], key="k-sm")
    assert "budget" not in out.lower() and "safe mode" not in out.lower()
    # subscription down + API capped: the reply names both, and is still treated as the budget notice
    backend("subscription")

    class Down:
        def __init__(self, options):
            pass

        async def __aenter__(self):
            raise RuntimeError("cli gone")

        async def __aexit__(self, *a):
            return False

    async def capped(**kw):
        raise llm.BudgetExceeded("monthly cap $70 reached")
    orig, api_was = sub_brain._client_factory, llm.create
    sub_brain._client_factory, llm.create = Down, capped
    b = B.Brain.__new__(B.Brain)
    B.Brain.__init__(b)
    b.context_block = lambda where, *a, **k: "<context/>"
    b._load, b._save = (lambda key: []), (lambda key, m: None)
    try:
        out = asyncio.run(b._dispatch_turn("k-sm2", "hi", "test", None, False, None))
    finally:
        sub_brain._client_factory, llm.create = orig, api_was
    assert "subscription couldn't take this turn" in out and "cli gone" in out and "safe mode" not in out
    assert BOT.BUDGET_NOTICE_RX.search(out)


def test_a_lost_session_reruns_fresh_instead_of_failing_the_turn():
    """After the brain's Claude Code moved hosts, resuming the stored session failed with 'No conversation
    found' and the owner got an error. The turn must rerun at once in a fresh, seeded session."""
    db.kv_set("sub_sessions", {"k-lost": "29a15c3a-gone"})
    backend("subscription")
    log = []

    class Client(FakeClient):
        async def __aenter__(self):
            if self.options.resume:
                raise RuntimeError("Claude Code returned an error result: No conversation found with session ID: "
                                   "29a15c3a-gone (exit code: 1)")
            return self
    script = [[ResultMessage("Fresh session, all good.", session_id="s-new")]]
    orig, api_was = sub_brain._client_factory, llm.create

    async def no_network(**kw):
        raise RuntimeError("test tried the real API")
    llm.create = no_network
    sub_brain._client_factory = lambda options: Client(options, script, log)
    b = B.Brain.__new__(B.Brain)
    B.Brain.__init__(b)
    b.context_block = lambda where, *a, **k: "<context/>"
    try:
        out = asyncio.run(b._dispatch_turn("k-lost", "go ahead and restart", "test", None, False, None))
    finally:
        sub_brain._client_factory, llm.create = orig, api_was
    assert out == "Fresh session, all good."
    assert db.kv_get("sub_sessions")["k-lost"] == "s-new" and log[0][2] is None
