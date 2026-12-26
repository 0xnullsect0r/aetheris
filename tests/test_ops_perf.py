"""Offline: the two hot spots profiled on the brain VM (HANDOFF-ops.md) stay fixed.
1. /app/v1/threads does a bounded number of SQLite reads (it was O(projects x workers): ~80k queries per call with 96
   projects / 201 workers, 97% of the event loop) and returns the same list as the unmemoized path.
2. recall._matrix builds the vector matrix streamed into one array (no fetchall + join copies) and matches the old
   result row for row, skips malformed vectors, and rebuilds on a new generation."""
import os
import sys
import tempfile
import time
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import _setup  # noqa: E402,F401

import numpy as np  # noqa: E402

from aetheris import app_api, db, recall, threads  # noqa: E402


def _seed(n_projects=30, per=6):
    t = time.time()
    db.kv_set("project_aliases", {"alias-x": "proj00"})
    for p in range(n_projects):
        for k in range(per):
            db.ex("INSERT OR REPLACE INTO workers(id,project,cwd,kind,session_id,thread_id,status,created,task,turns) "
                  "VALUES(?,?,?,?,?,?,?,?,?,?)", f"w{p:02d}{k}", f"Proj{p:02d}", "/tmp/p", "builder", "",
                  None, "stopped" if k else "idle", t + p * per + k, f"task {p} {k}", k)
    db.ex("INSERT OR REPLACE INTO workers(id,project,cwd,kind,session_id,thread_id,status,created,task,turns) "
          "VALUES('walias','alias-x','/tmp/p','builder','',NULL,'idle',?,'aliased',0)", t + 9999)


class _Counter:
    def __init__(self):
        self.n = 0

    def __call__(self, *_a):
        self.n += 1


def test_thread_list_is_bounded_and_identical():
    _seed()
    c = db.conn()
    cnt = _Counter()
    c.set_trace_callback(cnt)
    try:
        fast = app_api.thread_list()
        fast_n = cnt.n
        cnt.n = 0
        # the unmemoized path (what every call did before): same answer, many more reads
        slow = app_api._thread_list()
        slow_n = cnt.n
    finally:
        c.set_trace_callback(None)
    strip = lambda ts: [{k: v for k, v in t.items() if k != "usage"} for t in ts]  # noqa: E731
    assert strip(fast) == strip(slow)
    assert {t["id"] for t in fast} >= {"main", "project:proj00", "project:proj29"}
    # walias folds into proj00 through the alias
    assert not any(t["id"] == "project:alias-x" for t in fast)
    print(f"thread_list reads: memoized {fast_n}, unmemoized {slow_n}")
    assert fast_n * 5 < slow_n, (fast_n, slow_n)
    assert fast_n < 31 * 12, fast_n   # linear: ~8 reads per project, not per project x worker


def test_canonical_memo_scoped():
    db.kv_set("project_aliases", {"foo": "bar"})
    with threads.canonical_memo():
        assert threads.canonical("foo") == "bar"
        db.kv_set("project_aliases", {})
        assert threads.canonical("foo") == "bar"       # one snapshot inside the block
    assert threads.canonical("foo") == "foo"           # fresh outside


def _old_matrix(c):
    rows = c.execute("SELECT c.id, v.emb FROM chunks c JOIN vecs v ON v.hash=c.hash").fetchall()
    ids = np.array([r[0] for r in rows], np.int64)
    mat = np.frombuffer(b"".join(r[1] for r in rows), np.float32).reshape(-1, recall.DIM)
    return ids, mat


def test_matrix_streamed_matches_old():
    path = Path(tempfile.mkdtemp()) / "r.db"
    c = recall.connect(path)
    rng = np.random.default_rng(1)
    for i in range(5000):
        h = f"h{i % 3000}"                       # chunks share vectors by hash, like the real index
        c.execute("INSERT INTO chunks(id,doc_id,ord,hash,text) VALUES(?,?,?,?,?)", (i + 1, f"d{i // 10}", i, h, "x"))
    for j in range(3000):
        c.execute("INSERT INTO vecs(hash,emb) VALUES(?,?)",
                  (f"h{j}", rng.standard_normal(recall.DIM).astype(np.float32).tobytes()))
    c.execute("INSERT INTO meta(k,v) VALUES('gen','1')")
    c.commit()
    recall._cache.update(gen=None, ids=None, mat=None)
    ids, mat = recall._matrix(c)
    oids, omat = _old_matrix(c)
    assert mat.shape == (5000, recall.DIM) and mat.dtype == np.float32
    order, oorder = np.argsort(ids), np.argsort(oids)
    assert (ids[order] == oids[oorder]).all() and np.array_equal(mat[order], omat[oorder])
    # same generation: cached object; new generation + a malformed vector: rebuilt, bad row skipped
    assert recall._matrix(c)[1] is mat
    c.execute("INSERT INTO chunks(id,doc_id,ord,hash,text) VALUES(99999,'dx',0,'bad','x')")
    c.execute("INSERT INTO vecs(hash,emb) VALUES('bad',?)", (b"\0" * 10,))
    c.execute("UPDATE meta SET v='2' WHERE k='gen'")
    c.commit()
    ids2, mat2 = recall._matrix(c)
    assert mat2 is not mat and len(ids2) == 5000 and 99999 not in set(ids2.tolist())
    recall._cache.update(gen=None, ids=None, mat=None)
