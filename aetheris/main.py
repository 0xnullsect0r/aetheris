import faulthandler
import logging
import sys

from . import config


def main():
    logging.basicConfig(level=logging.INFO, stream=sys.stdout,
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    logging.getLogger("discord").setLevel(logging.WARNING)
    for noisy in ("httpx", "httpx2", "aiohttp.access", "huggingface_hub", "faster_whisper"):
        logging.getLogger(noisy).setLevel(logging.WARNING)
    missing = missing_settings()
    if missing:
        sys.exit(f"missing settings in {config.ENV_FILE}: {', '.join(missing)}; run `python -m aetheris.config check`")
    _single_instance()
    # systemd's watchdog (deploy/aetheris.service) sends SIGABRT to a starved event loop: print every thread's stack
    # to the journal first, so the cause is visible (the unit sets LimitCORE=0: no core dump of a big process)
    faulthandler.enable(sys.stderr, all_threads=True)
    if config.DISCORD_ENABLED:
        from .bot import run
    else:   # headless: the app is the only surface
        from .headless import run
    run()


def missing_settings() -> list[str]:
    """Settings this mode cannot start without: Discord's ids and token, or (headless) the app token."""
    need = {"ANTHROPIC_API_KEY": config.ANTHROPIC_API_KEY}
    if config.DISCORD_ENABLED:
        need.update(DISCORD_TOKEN=config.DISCORD_TOKEN, DISCORD_GUILD_ID=config.DISCORD_GUILD_ID,
                    DISCORD_OWNER_ID=config.DISCORD_OWNER_ID)
    else:
        need["AETHERIS_APP_TOKEN"] = config.APP_TOKEN
    return [k for k, v in need.items() if not v]


_LOCK = None


def _single_instance() -> None:
    """Refuse to start a second Aetheris on this host: two would both answer every message."""
    global _LOCK
    import fcntl
    config.WORK.mkdir(parents=True, exist_ok=True)
    _LOCK = open(config.WORK / "aetheris.lock", "w")
    try:
        fcntl.flock(_LOCK, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        sys.exit("another Aetheris instance is already running on this host (lock held: aetheris.lock)")
    _LOCK.write(str(__import__("os").getpid()))
    _LOCK.flush()


if __name__ == "__main__":
    main()
