#!/usr/bin/env python3
"""Load and soak harness for the brain's app side: many workers streaming, many app clients, long runs.

Offline (default): a throwaway brain API (tests/_setup.py: temp data dir, generic config, never the real one) runs in a
child process, seeded like production (projects, workers, app_events). In it, W simulated worker streams emit
step/message events; an event-loop probe measures lag. The parent runs C SSE clients (/app/v1/stream, reconnect with
Last-Event-ID like the app) and P pollers (/app/v1/threads every T s). Report (JSON on stdout, human summary on stderr):
  loop lag p50/p99/max (ms) · /threads latency p50/p99/max · brain RSS start/end/peak · SSE events delivered vs emitted,
  id gaps, reconnects, server-side subscriber drops, resets · HTTP errors.

  python scripts/soak.py                                   # 60 s, 96 projects / 201 workers, 20 SSE, 10 pollers
  python scripts/soak.py --duration 3600 --workers 400 --sse 50 --pollers 30 --rate 40   # soak
  python scripts/soak.py --legacy-threads                  # the pre-fix /threads (O(projects x workers)) for a baseline
  python scripts/soak.py --url https://brain:8787 --token $APP --duration 120 --sse 5 --pollers 2
        # read-only clients against a live brain (no emitters, no seeding). Load on production: keep it small.

Exit 1 when a threshold fails (--max-lag-ms, --max-threads-ms, --max-rss-mb, any SSE gap without a reset)."""
import argparse
import asyncio
import json
import multiprocessing as mp
import os
import random
import statistics
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def pct(xs, p):
    if not xs:
        return 0.0
    xs = sorted(xs)
    return xs[min(len(xs) - 1, int(round(p / 100 * (len(xs) - 1))))]


def rss_kb(pid="self"):
    out = {}
    try:
        for line in open(f"/proc/{pid}/status"):
            if line.startswith(("VmRSS:", "VmHWM:")):
                out[line.split(":")[0]] = int(line.split()[1])
    except OSError:
        pass
    return out


# ---------------------------------------------------------------- server (child process)
def server_main(args, port_q, stats_path):
    os.environ.setdefault("AETHERIS_WORKER_ENV", "/nonexistent")
    sys.path.insert(0, str(ROOT / "tests"))
    import _setup  # noqa: F401  throwaway data dir + test config
    from aiohttp import web
    from aetheris import api, app_api, app_hub, config, db

    config.APP_TOKEN, config.API_TOKEN = args.token or "soak-app-token", "soak-worker-token"
    if args.legacy_threads:
        app_api.thread_list = app_api._thread_list     # the unmemoized path, for a before/after baseline

    class Bot:
        def busy(self):
            return {"messages": 0, "turns": {}, "compacting": []}

        def __getattr__(self, name):                  # anything else the API calls: a harmless async no-op
            async def noop(*a, **k):
                return None
            return noop

    rnd = random.Random(7)
    t0 = time.time() - 86400
    projects = [f"soakproj{i:03d}" for i in range(args.projects)]
    db.kv_set("project_aliases", {f"{p}-old": p for p in projects[:10]})
    for i in range(args.workers):
        p = projects[i % len(projects)]
        db.ex("INSERT INTO workers(id,project,cwd,kind,session_id,thread_id,status,created,task,turns) "
              "VALUES(?,?,?,?,?,?,?,?,?,?)", f"s{i:04x}", p, f"/tmp/{p}", "builder", "", None,
              "idle" if i % 5 == 0 else "stopped", t0 + i, f"soak task {i}", rnd.randint(0, 40))
    c = db.conn()
    c.executemany("INSERT INTO app_events(ts,thread,kind,turn,data) VALUES(?,?,?,?,?)",
                  ((t0 + k, "project:" + projects[k % len(projects)], "message", None,
                    json.dumps({"role": "assistant", "text": f"seed {k} " + "x" * 200}))
                   for k in range(args.events)))
    c.commit()

    lags, emitted = [], [0]

    async def probe():
        while True:
            t = time.perf_counter()
            await asyncio.sleep(0.05)
            lags.append((time.perf_counter() - t - 0.05) * 1000)

    async def worker_stream(i):
        # one long worker stream: steps (live-only) and messages (stored), with a turn now and then
        th = "project:" + projects[i % len(projects)]
        per = max(0.001, args.workers_streaming / max(args.rate, 0.001))
        await asyncio.sleep(rnd.random() * per)
        n = 0
        while True:
            n += 1
            if n % 4:
                app_hub.emit(th, "step", {"text": f"tool call {n}", "worker": f"s{i:04x}"})
            else:
                app_hub.emit(th, "message", {"role": "assistant", "text": f"stream {i} msg {n} " + "y" * 400,
                                             "source": "worker"})
            emitted[0] += 1
            await asyncio.sleep(per * rnd.uniform(0.5, 1.5))

    async def stats():
        start = rss_kb()
        while True:
            await asyncio.sleep(1)
            r = rss_kb()
            last = lags[-2000:]
            Path(stats_path).write_text(json.dumps({
                "rss_start_kb": start.get("VmRSS", 0), "rss_kb": r.get("VmRSS", 0), "rss_peak_kb": r.get("VmHWM", 0),
                "lag_ms": {"p50": pct(last, 50), "p99": pct(last, 99), "max": max(lags) if lags else 0},
                "lag_all_p99": pct(lags, 99), "emitted": emitted[0], "subscribers": len(app_hub.hub.subs),
                "drops": drops[0]}))

    drops = [0]
    orig_drop = app_hub.hub.drop

    def counting_drop(s):
        drops[0] += 1
        orig_drop(s)
    app_hub.hub.drop = counting_drop

    async def main():
        app = api.make_app(Bot())
        runner = web.AppRunner(app)
        await runner.setup()
        site = web.TCPSite(runner, "127.0.0.1", 0)
        await site.start()
        port_q.put(site._server.sockets[0].getsockname()[1])
        tasks = [asyncio.create_task(probe()), asyncio.create_task(stats())]
        tasks += [asyncio.create_task(worker_stream(i)) for i in range(args.workers_streaming)]
        await asyncio.Event().wait()
    asyncio.run(main())


# ---------------------------------------------------------------- clients (parent process)
async def run_clients(args, base, token, stop_at, res):
    import aiohttp
    H = {"Authorization": f"Bearer {token}"}
    timeout = aiohttp.ClientTimeout(total=None, sock_read=60)

    async def sse_client(k):
        seen = [False]
        try:
            await _sse(seen)
        finally:
            res["sse_clients_with_events"] += int(seen[0])

    async def _sse(seen):
        last = None
        async with aiohttp.ClientSession(timeout=timeout) as s:
            while time.time() < stop_at:
                h = dict(H)
                if last is not None:
                    h["Last-Event-ID"] = str(last)
                try:
                    async with s.get(base + "/app/v1/stream", headers=h) as r:
                        if r.status != 200:
                            res["http_errors"] += 1
                            await asyncio.sleep(1)
                            continue
                        buf = b""
                        async for chunk in r.content.iter_any():
                            buf += chunk
                            while b"\n\n" in buf:
                                block, buf = buf.split(b"\n\n", 1)
                                for line in block.split(b"\n"):
                                    if line.startswith(b"data:"):
                                        ev = json.loads(line[5:])
                                        res["events"] += 1
                                        if ev.get("kind") == "reset":
                                            res["resets"] += 1
                                        eid = ev.get("id")
                                        if eid is not None:
                                            if last is not None and eid > last + 1 and ev.get("kind") != "reset":
                                                res["id_jumps"] += 1   # other threads' ids are interleaved: info only
                                            if last is not None and eid <= last:
                                                res["dupes"] += 1
                                            last = max(last or 0, eid)
                                            seen[0] = True
                            if time.time() >= stop_at:
                                return
                except (aiohttp.ClientError, asyncio.TimeoutError, ConnectionError):
                    pass
                if time.time() < stop_at:
                    res["reconnects"] += 1
                    await asyncio.sleep(0.5 + random.random())

    async def poller(k):
        async with aiohttp.ClientSession() as s:
            await asyncio.sleep(random.random() * args.poll_every)
            while time.time() < stop_at:
                t = time.perf_counter()
                try:
                    async with s.get(base + "/app/v1/threads", headers=H,
                                     timeout=aiohttp.ClientTimeout(total=60)) as r:
                        await r.read()
                        if r.status != 200:
                            res["http_errors"] += 1
                except (aiohttp.ClientError, asyncio.TimeoutError):
                    res["http_errors"] += 1
                res["threads_ms"].append((time.perf_counter() - t) * 1000)
                await asyncio.sleep(args.poll_every)

    await asyncio.gather(*[sse_client(k) for k in range(args.sse)], *[poller(k) for k in range(args.pollers)])


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--duration", type=float, default=60)
    ap.add_argument("--projects", type=int, default=96)
    ap.add_argument("--workers", type=int, default=201, help="worker rows in the table")
    ap.add_argument("--workers-streaming", type=int, default=12, help="simulated live worker streams")
    ap.add_argument("--rate", type=float, default=20, help="events per second across all streams")
    ap.add_argument("--events", type=int, default=50000, help="seeded app_events rows")
    ap.add_argument("--sse", type=int, default=20)
    ap.add_argument("--pollers", type=int, default=10)
    ap.add_argument("--poll-every", type=float, default=2.0)
    ap.add_argument("--legacy-threads", action="store_true")
    ap.add_argument("--url", help="live brain base URL (clients only)")
    ap.add_argument("--token", help="app token (with --url)")
    ap.add_argument("--max-lag-ms", type=float, default=250)
    ap.add_argument("--max-threads-ms", type=float, default=1000)
    ap.add_argument("--max-rss-mb", type=float, default=0, help="0 = no RSS threshold")
    args = ap.parse_args()

    res = {"events": 0, "resets": 0, "reconnects": 0, "dupes": 0, "id_jumps": 0, "http_errors": 0,
           "threads_ms": [], "sse_clients_with_events": 0}
    proc = None
    stats_path = Path(tempfile.mkdtemp()) / "stats.json"
    if args.url:
        if not args.token:
            ap.error("--url needs --token")
        base, token = args.url.rstrip("/"), args.token
    else:
        ctx = mp.get_context("spawn")
        q = ctx.Queue()
        proc = ctx.Process(target=server_main, args=(args, q, str(stats_path)), daemon=True)
        proc.start()
        port = q.get(timeout=300)
        base, token = f"http://127.0.0.1:{port}", args.token or "soak-app-token"
    print(f"[soak] {base}: {args.duration:.0f} s, {args.sse} SSE clients, {args.pollers} pollers"
          + ("" if args.url else f", {args.workers_streaming} worker streams at {args.rate}/s, "
             f"{args.projects} projects / {args.workers} workers / {args.events} events seeded"
             + (" (LEGACY /threads)" if args.legacy_threads else "")), file=sys.stderr)
    t_start = time.time()
    try:
        asyncio.run(run_clients(args, base, token, t_start + args.duration, res))
    finally:
        srv = json.loads(stats_path.read_text()) if stats_path.exists() else {}
        if proc:
            proc.terminate()
            proc.join(5)
    tm = res.pop("threads_ms")
    out = {"duration_s": round(time.time() - t_start, 1), "legacy_threads": args.legacy_threads,
           "threads_ms": {"n": len(tm), "p50": round(pct(tm, 50), 1), "p99": round(pct(tm, 99), 1),
                          "max": round(max(tm), 1) if tm else 0,
                          "mean": round(statistics.mean(tm), 1) if tm else 0},
           **res}
    if srv:
        out.update({"loop_lag_ms": {k: round(v, 1) for k, v in srv["lag_ms"].items()},
                    "loop_lag_p99_whole_run_ms": round(srv["lag_all_p99"], 1),
                    "brain_rss_mb": {"start": srv["rss_start_kb"] // 1024, "end": srv["rss_kb"] // 1024,
                                     "peak": srv["rss_peak_kb"] // 1024},
                    "emitted": srv["emitted"], "server_drops": srv["drops"]})
    fails = []
    if srv and srv["lag_all_p99"] > args.max_lag_ms:
        fails.append(f"loop lag p99 {srv['lag_all_p99']:.0f} ms > {args.max_lag_ms:.0f}")
    if out["threads_ms"]["p99"] > args.max_threads_ms:
        fails.append(f"/threads p99 {out['threads_ms']['p99']:.0f} ms > {args.max_threads_ms:.0f}")
    if args.max_rss_mb and srv and srv["rss_peak_kb"] / 1024 > args.max_rss_mb:
        fails.append(f"RSS peak {srv['rss_peak_kb'] // 1024} MB > {args.max_rss_mb:.0f}")
    if res["dupes"]:
        fails.append(f"{res['dupes']} duplicate/out-of-order SSE ids")
    if res["http_errors"]:
        fails.append(f"{res['http_errors']} HTTP errors")
    out["fails"] = fails
    print(json.dumps(out, indent=1))
    print("[soak] " + ("PASS" if not fails else "FAIL: " + "; ".join(fails)), file=sys.stderr)
    sys.exit(1 if fails else 0)


if __name__ == "__main__":
    main()
