"""Offline tests for pre-compaction transcripts. Run: .venv/bin/python tests/test_transcripts.py"""
import asyncio
import json
import os
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import _setup  # noqa: E402,F401

from aetheris import brain as brain_mod, llm, threads, transcripts  # noqa: E402

PASTE = "BEGINPASTE " + ("lorem ipsum dolor sit amet " * 800) + " ENDPASTE"  # ~21 KB, one line


def history(n=200):
    msgs = []
    for i in range(n // 2):
        msgs.append({"role": "user", "content": [{"type": "text", "text": f"<context>x</context>"},
                                                 {"type": "text", "text": f"msg {i} " + (PASTE if i == 3 else "")}]})
        msgs.append({"role": "assistant", "content": [
            {"type": "thinking", "thinking": "hmm", "signature": "sig"},
            {"type": "tool_use", "id": f"tu{i}", "name": "run_shell", "input": {"command": f"echo zebra{i}"}}]})
    msgs.append({"role": "user", "content": [{"type": "tool_result", "tool_use_id": "tu0",
                                              "content": "TOOLOUT " + "y" * 15000 + " TOOLEND"}]})
    msgs.append({"role": "assistant", "content": [{"type": "text", "text": "done"}]})
    return msgs


def test_save_is_verbatim_and_untruncated():
    msgs = history()
    p = transcripts.save("main", msgs)
    assert p.parent == transcripts.TRANSCRIPTS and "_compaction_main" in p.name
    lines = p.with_suffix(".jsonl").read_text().splitlines()
    assert [json.loads(ln) for ln in lines] == msgs  # exact round-trip, nothing dropped
    md = p.read_text()
    assert PASTE in md and "TOOLOUT " + "y" * 15000 + " TOOLEND" in md
    assert "[tool_use run_shell id=tu5]" in md and "echo zebra5" in md and "[thinking]" in md
    p2 = transcripts.save("main", msgs)  # same second: no clobber
    assert p2 != p and p.exists()


def test_fallback_dir():
    orig = transcripts.TRANSCRIPTS
    transcripts.TRANSCRIPTS = __import__("pathlib").Path("/proc/nope/transcripts")
    try:
        p = transcripts.save("thread:5", history(4))
        assert p.parent == transcripts.FALLBACK and p.exists()
    finally:
        transcripts.TRANSCRIPTS = orig


def test_compaction_saves_first_and_references_file():
    seen = {}

    async def fake_quick(prompt, **kw):
        seen["files_before_summary"] = len(list(transcripts.TRANSCRIPTS.glob("*thread-77*.md")))
        return "SUMMARY TEXT"
    orig, llm.quick = llm.quick, fake_quick
    try:
        out = asyncio.run(brain_mod.brain._maybe_compact("thread:77", history()))
    finally:
        llm.quick = orig
    assert seen["files_before_summary"] == 1  # written BEFORE the summary/compaction
    body = out[0]["content"][0]["text"]       # the summary leads the first kept (verbatim) user turn
    assert "SUMMARY TEXT" in body and transcripts.MARK in body
    path = body.split(transcripts.MARK)[1].split()[0]
    assert os.path.exists(path) and PASTE in open(path).read()
    # a second compaction carries the earlier transcript path forward
    llm.quick = fake_quick
    try:
        out2 = asyncio.run(brain_mod.brain._maybe_compact("thread:77", out + history()))
    finally:
        llm.quick = orig
    assert path in out2[0]["content"][0]["text"].split("earlier transcripts (newest): ")[1]


def test_compaction_aborts_if_save_fails():
    called = []

    async def fake_quick(prompt, **kw):
        called.append(1)
        return "S"

    def boom(*a):
        raise OSError("disk full")
    oq, os_ = llm.quick, transcripts.save
    llm.quick, transcripts.save = fake_quick, boom
    try:
        msgs = history()
        out = asyncio.run(brain_mod.brain._maybe_compact("main", msgs))
    finally:
        llm.quick, transcripts.save = oq, os_
    assert out is msgs and not called  # history kept intact, nothing compacted


def test_small_history_not_compacted():
    msgs = history(4)
    assert asyncio.run(brain_mod.brain._maybe_compact("main", msgs)) is msgs


def test_archive_search_and_paged_read():
    p = transcripts.save("dm", history())
    out = threads.search("zebra7")
    assert p.name in out and "offset" in out
    assert p.name in threads.search("")  # index lists transcripts
    full, off = "", 0
    for _ in range(100):
        page = threads.read(p.name, off)
        hdr, _, body = page.partition("\n")
        full += body
        if "(end)" in hdr:
            break
        off = int(hdr.split("offset=")[1].split()[0])
    assert full == p.read_text()  # paging loses nothing
    assert "ERROR" in threads.read("nope.md")
    # tool plumbing: brain's grouped archive tool passes offset through
    n, i = brain_mod.GROUPED["archive"]({"action": "read", "file": p.name, "offset": 500, "query": None,
                                         "thread_id": None})
    assert n == "archive_search" and i["offset"] == 500
    assert sum(1 for t in brain_mod.TOOLS if t.get("strict")) <= 20


def test_carriage_returns_survive_verify():
    # tool output often has \r (progress bars); text-mode newline translation used to fail the read-back verify
    msgs = [{"role": "user", "content": [{"type": "tool_result", "tool_use_id": "t", "content": "50%\r100%\r\ndone"}]}]
    p = transcripts.save("crtest", msgs)
    with open(p.with_suffix(".jsonl"), encoding="utf-8", newline="") as f:
        assert json.loads(f.readline()) == msgs[0]
    with open(p, encoding="utf-8", newline="") as f:
        assert "50%\r100%\r\ndone" in f.read()


if __name__ == "__main__":
    for k, v in list(globals().items()):
        if k.startswith("test_"):
            v()
            print("ok", k)
