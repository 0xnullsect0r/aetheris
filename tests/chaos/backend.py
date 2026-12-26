"""A standalone local backend for the process-level chaos tests: the real app API + brain with harness.FakeModel,
on 127.0.0.1:<port>, sharing the parent test's throwaway data dir (env). Never the live brain.
Usage: python tests/chaos/backend.py PORT MODE [DELAY]"""
import asyncio
import os
import signal
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import harness as h  # noqa: E402


class _MP:
    def setattr(self, o, n, v):
        setattr(o, n, v)

    def setitem(self, d, k, v):
        d[k] = v


async def main(port: int, mode: str, delay: float):
    import logging
    logging.basicConfig(level=logging.WARNING, stream=sys.stderr)
    from aiohttp import web
    from aetheris import api
    h.config.APP_TOKEN, h.config.API_TOKEN = h.TOKEN, "chaos-worker-token"
    h.config.VOICE_ENABLED = False   # no speech-model download/load in a chaos backend
    m = h.FakeModel.__new__(h.FakeModel)
    m.__init__()
    # install without wiping the data dir (a restart must find what the previous process left)
    from aetheris import brain as brain_mod
    mp = _MP()
    mp.setattr(brain_mod.Brain, "schedule_precompact", lambda self, key, idle_s=20.0: None)
    mp.setattr(brain_mod.Brain, "schedule_compact", lambda self, key: None)
    mp.setattr(brain_mod.av, "owner_back", lambda text: [])

    async def fake_dispatch(self, key, text, where, on_progress, auto_ack, images):
        return await m.dispatch(self, key, text, where, on_progress, auto_ack, images)
    mp.setattr(brain_mod.Brain, "_dispatch_turn", fake_dispatch)
    m.mode, m.delay = mode, delay
    runner = web.AppRunner(api.make_app(h.FakeBot()), shutdown_timeout=0.5)
    await runner.setup()
    await web.TCPSite(runner, "127.0.0.1", port).start()
    print("READY", flush=True)
    stop = asyncio.Event()
    asyncio.get_running_loop().add_signal_handler(signal.SIGTERM, stop.set)
    await stop.wait()
    await runner.cleanup()


if __name__ == "__main__":
    asyncio.run(main(int(sys.argv[1]), sys.argv[2], float(sys.argv[3]) if len(sys.argv) > 3 else 0.0))
