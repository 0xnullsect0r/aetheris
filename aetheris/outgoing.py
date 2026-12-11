"""Who is talking. Every outgoing Discord message carries a source (audited by guard.py as 'discord_out') and only
the MAIN conversation (the one the owner talks to in the DM) may write to the owner DM. Main-context send sites
wrap the send itself in `with source("main:<what>")`; anything else is tagged from the call stack ("auto:...") and
refused at the HTTP layer when it targets the DM. Keep the `with` blocks tight (around the send only) so tasks
spawned elsewhere never inherit a main tag."""
import contextlib
import contextvars
import sys

MAIN = "main"
SOURCE: contextvars.ContextVar[str] = contextvars.ContextVar("aetheris_send_source", default="")
_SKIP = ("aetheris.guard", "aetheris.outgoing")
_LIBS = ("discord", "asyncio", "aiohttp", "contextlib")


@contextlib.contextmanager
def source(name: str):
    tok = SOURCE.set(name)
    try:
        yield
    finally:
        SOURCE.reset(tok)


def is_main(src: str) -> bool:
    return src == MAIN or src.startswith(MAIN + ":")


def caller() -> str:
    """The innermost aetheris function on the stack (outside this module and the guard), e.g. 'bot.worker_text'."""
    f, other = sys._getframe(1), ""
    while f is not None:
        mod = f.f_globals.get("__name__", "")
        if mod.startswith("aetheris") and mod not in _SKIP:
            return f"{mod.split('.', 1)[-1]}.{f.f_code.co_name}"
        if not other and mod and mod not in _SKIP and not mod.startswith(_LIBS):
            other = f"{mod}.{f.f_code.co_name}"
        f = f.f_back
    return other or "unknown"


def current() -> str:
    return SOURCE.get() or "auto:" + caller()
