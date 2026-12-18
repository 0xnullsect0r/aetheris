"""Offline tests for the long-term memory index (aetheris/recall.py). Run: .venv/bin/python tests/test_recall.py"""
import asyncio
import io
import json
import os
import subprocess
import sys
import tempfile
import time
import zlib
from pathlib import Path
from datetime import datetime

_SECRETS = Path(tempfile.mkdtemp()) / "aetheris.env"
_SECRETS.write_text("DISCORD_TOKEN=plainlookingvalue123\nAETHERIS_API_HOST=192.0.2.40\nPVE_PASSWORD=correct horse battery\n")
os.environ["AETHERIS_RECALL_SECRET_FILES"] = str(_SECRETS)
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import _setup  # noqa: E402,F401

import numpy as np  # noqa: E402

from aetheris import brain as brain_mod, config, db, recall, threads, transcripts  # noqa: E402

PASTE = "BEGINPASTE " + " ".join(f"word{i} lorem ipsum dolor" for i in range(700)) + " ENDPASTE"  # ~20 KB


class FakeEmbedder:
    """Deterministic bag-of-words vectors, so the semantic path runs without the ONNX model."""

    def encode(self, texts, query=False):
        out = np.zeros((len(texts), recall.DIM), np.float32)
        for i, t in enumerate(texts):
            for w in t.lower().split():
                out[i, zlib.crc32(w.strip(".,:;!?").encode()) % recall.DIM] += 1  # stable across runs
            out[i] /= max(1e-6, np.linalg.norm(out[i]))
        return out


recall._emb = FakeEmbedder()


def run(coro):
    return asyncio.run(coro)


def _put_history(key, msgs):
    db.ex("INSERT OR REPLACE INTO history(key,messages,updated) VALUES(?,?,?)", key, json.dumps(msgs), time.time())


def test_scrub_secrets():
    s = recall.scrub
    secret_inputs = [
        "ANTHROPIC_API_KEY=sk-ant-api03-abcdefghijklmnopqrstuvwxyz0123",
        "export GH=ghp_abcdefghijklmnopqrstuvwxyz0123456789",
        "DB_PASSWORD=hunter2hunter2",
        '{"password": "Tr0ub4dor&3xyz"}',
        "apiToken: Zx81kQp02LmN",
        "curl -H 'Authorization: Bearer abcDEF123456ghiJKL789' https://x",
        "postgres://user:s3cretpass@db:5432/x",
        "blob Kx9fQ2mZpL7vR4tY8wN3bH6cJ1dS5gA0eU",
        "DISCORD_TOKEN=MTIzNDU2Nzg5MDEyMzQ1Njc4.GabcDE.abcdefghijklmnopqrstuvwxyz0123456789ab",
        "-----BEGIN OPENSSH PRIVATE KEY-----\nb3BlbnNzaC1rZXktdjEAAAA\n-----END OPENSSH PRIVATE KEY-----",
        "the env says plainlookingvalue123 here",      # exact value of a secret key in aetheris.env
        "pw is correct horse battery ok",              # exact value with spaces
    ]
    for t in secret_inputs:
        out = s(t)
        assert recall.REDACTED in out, (t, out)
    for leak in ("sk-ant-api03", "ghp_abc", "hunter2", "Tr0ub4dor", "Zx81kQp", "abcDEF123456", "s3cretpass",
                 "Kx9fQ2mZ", "MTIzNDU2Nzg5", "b3BlbnNzaC1", "plainlookingvalue123", "correct horse battery"):
        assert all(leak not in s(t) for t in secret_inputs), leak
    keep = ["Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>",
            "upstream/neoforge-26.1.2/src/main/java/net/neoforged/RegionTickScheduler.java",
            "git commit 8f2ecc7a1b2c3d4e5f60718293a4b5c6d7e8f901", "max_tokens: 4096",
            "env PVE_PASS ref pass://Personal/My Proxmox/password", "https://github.com/example/project",
            "AETHERIS_API_HOST=192.0.2.40", "bypassPermissions: enabled"]
    for t in keep:
        assert s(t) == t, (t, s(t))
    assert recall.skip_path("/home/alex/proj/.env") and recall.skip_path("x/.env.local") \
        and recall.skip_path("id_ed25519") and recall.skip_path("a/credentials.json") and not recall.skip_path("a/HANDOFF.md")


def test_index_search_read_large_paste():
    _put_history("main", [
        {"role": "user", "content": "Aetheris, remember the gazebo paint colour is cobalt teal."},
        {"role": "assistant", "content": [{"type": "text", "text": "Noted."}]},
        {"role": "user", "content": [{"type": "text", "text": "here is the log " + PASTE}]},
        {"role": "user", "content": "my pass token is: DB_PASSWORD=hunter2hunter2 and key sk-ant-api03-zzzzzzzzzzzzzzzzzzzzzz"},
    ])
    db.ex("INSERT INTO audit(ts,actor,action,detail) VALUES(?,?,?,?)", time.time(), "aetheris", "ssh", "restarted nginx on proxy")
    db.ex("INSERT INTO workers(id,project,cwd,kind,session_id,status,created,task,last_result) VALUES(?,?,?,?,?,?,?,?,?)",
          "w1234", "widget", "~/Projects/widget", "builder", "sess-1", "stopped", time.time(),
          "add sector timing", "Done: sector timing shipped in commit abc123")
    db.ex("INSERT INTO memories(kind,text,created) VALUES(?,?,?)", "pref", "Alex prefers Earl Grey tea", time.time())
    s = recall.index(remote=False)
    assert s["changed"] >= 4 and not s["errors"], s
    hits = recall.search_hits("what colour is the gazebo paint")
    assert hits and hits[0]["doc_id"] == "conv:main" and "cobalt teal" in hits[0]["text"], hits[:1]
    assert recall.search_hits("ENDPASTE"), "end of a 20 KB paste must be indexed"
    # nothing truncated: the doc holds the whole paste, chunks cover every char of it, read pages through it
    doc = recall.read("conv:main", 0, 10 ** 7)
    assert PASTE in doc
    c = recall.connect()
    chunks = c.execute("SELECT start, text FROM chunks WHERE doc_id='conv:main' ORDER BY ord").fetchall()
    full = c.execute("SELECT text FROM docs WHERE id='conv:main'").fetchone()[0]
    covered = set()
    for st, tx in chunks:
        assert full[st:st + len(tx)] == tx
        covered.update(range(st, st + len(tx)))
    assert covered == set(range(len(full.rstrip()))) or len(covered) >= len(full.rstrip())
    assert max(len(t) for _, t in chunks) <= recall.MAX_CHUNK
    paged, off = "", 0
    while True:
        page = recall.read("conv:main", off, 5000)
        hdr, body = page.split("\n", 1)
        paged += body
        if "(end)" in hdr:
            break
        off = int(hdr.split("offset=")[1].split()[0])
    assert paged == full
    # secrets never stored
    allt = "\n".join(r[0] for r in c.execute("SELECT text FROM chunks")) + full
    assert "hunter2" not in allt and "sk-ant-api03" not in allt
    # formatted output cites doc, offset, source, date
    out = recall.search("gazebo paint colour")
    assert "doc=conv:main offset=" in out and "conversation" in out and "ms" in out
    # threads.read falls through to memory docs
    assert "cobalt teal" in threads.read("conv:main")
    assert "sector timing shipped" in recall.search("sector timing widget", source="worker")


def test_incremental_dedupe_filters():
    recall.index(remote=False)
    s = recall.index(remote=False)
    assert s["changed"] == 0, s  # nothing changed -> nothing re-chunked
    # dedupe: identical text in a compaction transcript and the live history shows once
    same = [{"role": "user", "content": "the quokka migration plan is phase three"}]
    tp = transcripts.save("main", same)
    _put_history("chan:42", same)
    s = recall.index(remote=False)
    assert s["changed"] == 2, s
    hits = recall.search_hits("quokka migration")
    assert len([h for h in hits if "quokka" in h["text"]]) == 1, [(h["doc_id"]) for h in hits]
    # source filter
    assert all(h["source"] == "transcript" for h in recall.search_hits("quokka migration", source="transcript"))
    assert recall.search_hits("quokka migration", source="transcript")
    assert not recall.search_hits("quokka migration", source="audit")
    # date filters
    assert recall.search_hits("quokka", since=datetime.now(config.TZ).strftime("%Y-%m-%d"))  # dates are in config.TZ
    assert not recall.search_hits("quokka", until="2001-01-01")
    assert "ERROR" in recall.search("quokka", since="last tuesday")
    # deletion propagates
    tp.unlink()
    tp.with_suffix(".jsonl").unlink()
    s = recall.index(remote=False)
    assert s["deleted"] >= 1 and not recall.search_hits("quokka", source="transcript")
    # agent tagging: Claude Code session docs get the Aetheris worker id
    c = recall.connect()
    recall.upsert(c, recall._doc("cc:-home-alex-Projects-widget/sess-1", "agent", "widget-builder", [
        (time.time(), "assistant", "Implemented sector timing overlay")], "sig1", agent="widget-builder", thread="widget"))
    c.commit()
    recall._tag_workers(c)
    c.commit()
    assert c.execute("SELECT agent FROM docs WHERE id LIKE 'cc:%sess-1'").fetchone()[0] == "w1234 (builder)"


def test_export_remote_home():
    home = Path(tempfile.mkdtemp())
    proj = home / ".claude/projects/-home-alex-Projects-mobile-app-ops"
    proj.mkdir(parents=True)
    lines = [{"type": "custom-title", "customTitle": "mobile-app-builder", "sessionId": "s1"},
             {"type": "user", "sessionId": "s1", "cwd": "/home/alex/Projects/mobile-app-ops", "timestamp": "2026-12-09T10:00:00Z",
              "message": {"role": "user", "content": "deploy the hardening patch " + PASTE}},
             {"type": "assistant", "sessionId": "s1", "timestamp": "2026-12-09T10:01:00Z",
              "message": {"role": "assistant", "content": [{"type": "text", "text": "Deployed; token ghp_abcdefghijklmnopqrstuvwxyz0123456789 rotated"}]}}]
    (proj / "s1.jsonl").write_text("\n".join(json.dumps(x) for x in lines) + "\n")
    repo = home / "Projects/relay"
    repo.mkdir(parents=True)
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    (repo / "HANDOFF.md").write_text("# Handoff\nRelay runs on 192.0.2.40\n")
    (repo / ".env").write_text("SECRET=dontindexme\n")
    subprocess.run(["git", "-C", str(repo), "-c", "user.email=a@b", "-c", "user.name=t", "add", "HANDOFF.md"], check=True)
    subprocess.run(["git", "-C", str(repo), "-c", "user.email=a@b", "-c", "user.name=t", "commit", "-qm", "Add relay handoff"], check=True)
    buf = io.StringIO()
    recall.export({}, home=home, out=buf)
    rows = [json.loads(x) for x in buf.getvalue().splitlines()]
    docs = {r["id"]: r for r in rows if "id" in r}
    assert "cc:-home-alex-Projects-mobile-app-ops/s1" in docs and "repo:relay/HANDOFF.md" in docs and "git:relay" in docs
    assert not any(".env" in k for k in docs) and "dontindexme" not in buf.getvalue()
    assert "ghp_abc" not in buf.getvalue()
    cc = docs["cc:-home-alex-Projects-mobile-app-ops/s1"]
    assert cc["thread"] == "mobile-app-ops" and cc["agent"] == "mobile-app-builder" and cc["source"] == "agent"
    assert any(PASTE in seg[2] for seg in cc["segs"])  # big paste survives export untruncated
    assert "Add relay handoff" in json.dumps(docs["git:relay"]["segs"])
    present = rows[-1]["present"]
    # second export with the known signatures sends nothing but the present list
    buf2 = io.StringIO()
    recall.export({r["id"]: r["sig"] for r in docs.values()}, home=home, out=buf2)
    rows2 = [json.loads(x) for x in buf2.getvalue().splitlines()]
    assert len(rows2) == 1 and set(rows2[0]["present"]) == set(present)
    # ingest like the indexer does
    c = recall.connect()
    for d in docs.values():
        recall.upsert(c, d)
    c.commit()
    recall.embed_missing(c, recall._emb)
    recall._bump(c)
    c.commit()
    assert recall.search_hits("relay address", source="repo-doc")
    assert recall.search_hits("hardening patch deploy", thread="mobile-app")


def test_archive_tool_actions():
    G = brain_mod.GROUPED["archive"]
    n, i = G({"action": "ask", "query": "gazebo", "source": "conversation", "since": None, "until": None,
              "agent": None, "thread": None, "limit": None})
    assert n == "recall_search" and i["k"] == 8 and i["source"] == "conversation"
    out = run(brain_mod.brain._tool("archive", {"action": "ask", "query": "gazebo paint", "limit": 3}, "test"))
    assert "cobalt teal" in out
    out = run(brain_mod.brain._tool("archive", {"action": "read", "file": "conv:main", "offset": 0}, "test"))
    assert "cobalt teal" in out
    assert "action=ask" in brain_mod.SYSTEM and "don't know" in brain_mod.SYSTEM
    # still within the API's tool limits, and archive is not a new top-level tool
    n_strict, n_union = brain_mod.tool_limits()
    assert n_strict <= brain_mod.STRICT_TOOL_MAX and n_union <= brain_mod.STRICT_UNION_MAX
    assert not any(t["name"] in ("recall", "memory_search", "ask") for t in brain_mod.TOOLS)



def test_batch_jobs_are_capped_and_niced():
    """Rule: embedding/indexing uses <= 4 threads at nice 19 / idle IO and never starves the worker host."""
    assert recall.MAX_THREADS == 4
    assert recall.clamp_threads(24) == 4 and recall.clamp_threads(1) == 1 and recall.clamp_threads("x") == 2
    import inspect
    src = inspect.getsource(recall)
    assert "nice -n 19 ionice -c3" in src  # remote export on the worker host
    assert "batch_priority()" in inspect.getsource(recall.embed_missing)
    unit = open(os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                             "deploy/aetheris-recall.service")).read()
    assert "Nice=19" in unit and "IOSchedulingClass=idle" in unit
    pid = os.fork()
    if pid == 0:  # child: lower itself and report
        recall.batch_priority()
        os._exit(0 if os.getpriority(os.PRIO_PROCESS, 0) == 19 else 1)
    assert os.waitpid(pid, 0)[1] == 0


if __name__ == "__main__":
    for k, v in list(globals().items()):
        if k.startswith("test_"):
            v()
            print("ok", k)


def test_growing_doc_rewrites_only_new_chunks_and_wal_is_truncated():
    """Incremental runs re-inserted EVERY chunk of a changed doc (agent sessions and the daily audit only grow),
    which bloated the WAL (47-62 MB, never truncated) and the CPU time. Unchanged leading chunks are kept now."""
    c = recall.connect()
    segs = [(time.time(), "assistant", f"step {i}: the heron lattice calibration {'x' * 900} done") for i in range(12)]
    n1 = recall.upsert(c, recall._doc("cc:grow/s1", "agent", "grow", segs, "sig1"))
    c.commit()
    ids1 = [r[0] for r in c.execute("SELECT id FROM chunks WHERE doc_id='cc:grow/s1' ORDER BY ord")]
    segs2 = segs + [(time.time(), "assistant", "step 12: appended zebra finale")]
    n2 = recall.upsert(c, recall._doc("cc:grow/s1", "agent", "grow", segs2, "sig2"))
    c.commit()
    ids2 = [r[0] for r in c.execute("SELECT id FROM chunks WHERE doc_id='cc:grow/s1' ORDER BY ord")]
    assert n1 == len(ids1) and n2 < n1 / 2, (n1, n2)                  # only the tail was rewritten
    assert ids2[:len(ids1) - 1] == ids1[:-1]                           # leading chunk rows untouched
    assert [r[0] for r in c.execute("SELECT ord FROM chunks WHERE doc_id='cc:grow/s1' ORDER BY ord")] == \
        list(range(len(ids2)))
    fts = c.execute("SELECT count(*) FROM chunks_fts WHERE chunks_fts MATCH 'zebra'").fetchone()[0]
    assert fts == 1 and c.execute("SELECT count(*) FROM chunks_fts WHERE chunks_fts MATCH 'heron'").fetchone()[0] \
        == c.execute("SELECT count(*) FROM chunks WHERE doc_id='cc:grow/s1' AND text LIKE '%heron%'").fetchone()[0]
    # a changed title rewrites everything (titles are part of every FTS row)
    n3 = recall.upsert(c, recall._doc("cc:grow/s1", "agent", "renamed", segs2, "sig3"))
    assert n3 == len(ids2)
    c.commit()
    recall.index(remote=False)
    wal = recall.DB.with_name(recall.DB.name + "-wal")
    assert not wal.exists() or wal.stat().st_size == 0, wal.stat().st_size
