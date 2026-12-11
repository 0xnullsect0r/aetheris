import logging
import sys

from . import config


def main():
    logging.basicConfig(level=logging.INFO, stream=sys.stdout,
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    logging.getLogger("discord").setLevel(logging.WARNING)
    for noisy in ("httpx", "httpx2", "aiohttp.access", "huggingface_hub", "faster_whisper"):
        logging.getLogger(noisy).setLevel(logging.WARNING)
    if not (config.DISCORD_TOKEN and config.ANTHROPIC_API_KEY and config.DISCORD_GUILD_ID and config.DISCORD_OWNER_ID):
        sys.exit(f"missing settings in {config.ENV_FILE}; run `python -m aetheris.config check`")
    _single_instance()
    from .bot import run
    run()


_LOCK = None


def _single_instance() -> None:
    """Refuse to start a second Aetheris on this host: two would both answer every Discord message."""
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
