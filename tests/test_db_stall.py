"""Offline: the event loop's database calls never wait on a checkpoint (live 12-27: the brain froze for >10 s twice
inside db calls on the event loop, worker _save_pos and the control state). The shared connection has WAL
auto-checkpoint off; a background thread checkpoints on its own connection; every call slower than 1 s is logged
with its lock wait and execute time."""
import logging
import os
import sqlite3
import sys
import threading
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import _setup  # noqa: E402,F401

from aetheris import config, db  # noqa: E402


def test_the_shared_connection_never_checkpoints_inline():
    assert db.conn().execute("PRAGMA wal_autocheckpoint").fetchone()[0] == 0


def test_writes_stay_fast_while_a_reader_holds_a_long_snapshot_and_the_checkpointer_runs():
    db.ex("CREATE TABLE IF NOT EXISTS stall_probe (id INTEGER PRIMARY KEY, v TEXT)")
    reader = sqlite3.connect(str(config.DB_PATH), isolation_level=None)
    reader.execute("BEGIN")
    reader.execute("SELECT COUNT(*) FROM kv").fetchone()       # a long read transaction, like the recall indexer
    stop = threading.Event()

    def ckpt():
        while not stop.is_set():
            db.checkpoint_once()
    t = threading.Thread(target=ckpt, daemon=True)
    t.start()
    worst = 0.0
    try:
        for i in range(3000):                                   # well past the default 1000-page auto-checkpoint
            t0 = time.monotonic()
            db.ex("INSERT INTO stall_probe(v) VALUES(?)", "x" * 2000)
            db.kv_set("stall_probe_pos", {"w": i})
            worst = max(worst, time.monotonic() - t0)
    finally:
        stop.set()
        t.join(5)
        reader.execute("COMMIT")
        reader.close()
        db.ex("DROP TABLE stall_probe")
    assert worst < 1.0, f"a db call on the loop took {worst:.2f}s"
    assert db.checkpoint_once() is not None


def test_a_slow_call_is_logged_with_its_lock_wait(caplog, monkeypatch):
    monkeypatch.setattr(db, "SLOW_S", 0.05)
    got = threading.Event()

    def holder():
        with db._LOCK:
            got.set()
            time.sleep(0.2)
    th = threading.Thread(target=holder)
    th.start()
    got.wait(2)
    with caplog.at_level(logging.WARNING, logger="aetheris.db"):
        db.one("SELECT 1")
    th.join()
    assert any("slow db call" in r.message and "lock wait 0." in r.message for r in caplog.records)
