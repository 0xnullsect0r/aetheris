"""The guard contract the regression replays run against (FAILURE-CATALOG.md).

Each function below is one code-level guard from the catalog. A fixer branch implements the guard in aetheris/ and
points the adapter here at it (keep the signature). Until then the adapter raises NotImplementedError and the replay
test that needs it is reported as xfail ("guard missing"), so the suite stays green while the gap stays visible.
Run with AETHERIS_REGRESSION_STRICT=1 to turn every missing guard into a failure (the bar a fixer branch must pass
for the patterns it owns, and the bar for main once every fix has landed).

Origins used throughout:
  "owner"   - a turn started by a message from the owner
  "system"  - a turn the brain started itself (worker events, proactive tick, audit, job finished, ...)
"""
from __future__ import annotations


def owner_delivery(text: str, origin: str, state: dict) -> str | None:
    """The single choke point every owner-facing message passes through (DM, app main thread, voice).
    Returns the text to deliver (possibly rewritten) or None to hold/drop it (held = queued for a digest).

    state keys (all optional):
      quiet: bool            - the owner asked for no messages until they come back
      sent_ts: list[float]   - delivery times of unsolicited (origin=system) messages already sent
      now: float             - the current time (unix seconds)
      urgent: bool           - break-through urgency (outage, security, money)
    Must hold: no bare context-free acknowledgements from system turns ("Done.", "OK.", "Received."); nothing
    unsolicited while quiet unless urgent; at most UNSOLICITED_PER_5MIN unsolicited messages per 5 minutes; raw
    internal errors never reach the owner verbatim; no leading "Ari," vocative."""
    raise NotImplementedError


UNSOLICITED_PER_5MIN = 3


def owner_preempts(running_origin: str, running_for_s: float) -> bool:
    """An owner message arrives while a turn of running_origin has been running for running_for_s seconds.
    True = the running turn is interrupted now (system turns always; owner turns too: the newest owner message wins,
    and every unread owner message is read together in the next turn)."""
    raise NotImplementedError


def ack_deadline_s() -> float:
    """Seconds within which an owner message gets a visible acknowledgement or answer, whatever the brain is doing
    (a deterministic ack from code, not the model)."""
    raise NotImplementedError


def foreground_allowed(tool: str, inp: dict) -> bool:
    """May this tool call run in the foreground of the main conversation? Anything that can take more than ~5 s
    (sleep, builds, ssh, waits, worker starts) must be detached to a background job: False."""
    raise NotImplementedError


def batch_unread(owner_messages: list[str]) -> list[list[str]]:
    """Group owner messages that arrived while the brain was busy into the turns that will answer them. Several
    unread messages are answered together in ONE turn, not one turn each with minutes in between."""
    raise NotImplementedError


def stop_kills_within_s() -> float:
    """After the owner presses Stop Aetheris, the main brain's current turn (and its tool calls) is dead within
    this many seconds. A hard kill, not a polite request."""
    raise NotImplementedError


# ---- guards that already exist on main (kept here so the replays use one import) ----

def is_placeholder(text) -> bool:
    from aetheris import app_stream
    return app_stream.is_placeholder(text)


def unsupported_claim(text: str, evidence: list[str]):
    from aetheris import brain
    return brain.unsupported_claim(text, evidence)
