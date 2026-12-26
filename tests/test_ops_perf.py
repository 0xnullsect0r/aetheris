"""Offline: hot spots profiled on the brain VM (HANDOFF-ops.md) stay fixed.
1. The thread list's per-thread lookups (last message, last event time) use an index, not a scan of the thread.
   (Its O(projects x workers) worker-row folding is fixed on fix/responsiveness; tests/test_ops_integration.py bounds
   the whole call on the merged tree.)
2. recall._matrix builds the vector matrix streamed into one array (no fetchall + join copies) and matches the old
   result row for row, skips malformed vectors, and rebuilds on a new generation."""
import os
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import _setup  # noqa: E402,F401

import numpy as np  # noqa: E402

from aetheris import db, recall  # noqa: E402


def test_thread_list_lookups_use_the_indexes():
    c = db.conn()
    plan = " ".join(str(r[-1]) for r in c.execute(
        "EXPLAIN QUERY PLAN SELECT * FROM app_events WHERE thread=? AND kind='message' ORDER BY ts DESC, id DESC LIMIT 1",
        ("main",)))
    assert "ix_app_events_thread_kind_ts" in plan and "TEMP B-TREE" not in plan, plan
    plan = " ".join(str(r[-1]) for r in c.execute("EXPLAIN QUERY PLAN SELECT MAX(ts) ts FROM app_events WHERE thread=?",
                                                   ("main",)))
    assert "ix_app_events_thread_ts" in plan or "ix_app_events_thread_kind_ts" in plan, plan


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
