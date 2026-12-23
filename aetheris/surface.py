"""Where the owner is writing from: the client surface of an app message (docs/protocol.md in the app repo,
"Surfaces"). Clients send `surface` with each message; old clients don't, so it is inferred from the device kind
and the browser's User-Agent and marked as inferred. The brain sees it in <context> 'where:', with a reply style
for surfaces that render replies in a small space."""
from __future__ import annotations

import re

SURFACES = {
    "desktop-web": "a browser on a desktop",
    "mobile-web": "a browser on a phone",
    "mobile-app": "the Android app",
    "desktop-sidebar": "the eDEX-DE sidebar",
    "desktop-app": "the full desktop app",
    "launcher-search": "the eDEX Launcher search bar ('Ask Aetheris')",
    "launcher-chat": "the eDEX Launcher chat sheet",
    "voice-assistant": "the Android voice assistant (the owner is talking; the reply is spoken aloud)",
}
STYLE = {
    "launcher-search": "reply in 1-3 short sentences of plain text, no markdown: it renders inside a search result",
    "desktop-sidebar": "keep the reply compact: it renders in a narrow sidebar",
    "voice-assistant": ("spoken aloud by TTS: 1-3 short sentences, plain words, no markdown, lists, tables, code, "
                        "URLs or emoji; numbers and times written the way you'd say them; ask at most one question; "
                        "for anything long or visual, say you'll open the app and call the device tool's voice "
                        "action open_thread; for phone actions (timers, alarms, calls, texts, apps, media, "
                        "navigation) use the device tool's phone action on this phone: it confirms calls and texts "
                        "with the owner itself; end a finished conversation with voice action end"),
}
MOBILE_UA = re.compile(r"Mobi|Android|iPhone|iPad|iPod|Windows Phone|Opera Mini", re.I)


class Invalid(ValueError):
    pass


def resolve(value, headers) -> tuple[str, bool]:
    """(surface, inferred). value: the message's `surface` field (or None); headers: the request's, which the web
    server may fill with X-Aetheris-Surface, X-Aetheris-Device-Kind and X-Aetheris-Client-User-Agent (the
    original browser UA). Raises Invalid for a surface that isn't one of SURFACES."""
    v = value if value not in (None, "") else (headers.get("X-Aetheris-Surface") or None)
    if v is not None:
        if not isinstance(v, str) or v.strip().lower() not in SURFACES:
            raise Invalid("surface must be one of " + ", ".join(SURFACES))
        return v.strip().lower(), False
    kind = (headers.get("X-Aetheris-Device-Kind") or "").strip().lower()
    if kind in ("android", "wear"):
        return "mobile-app", True
    if kind == "desktop":
        return "desktop-app", True
    ua = headers.get("X-Aetheris-Client-User-Agent") or headers.get("User-Agent") or ""
    return ("mobile-web" if MOBILE_UA.search(ua) else "desktop-web"), True


def where(surface: str, inferred: bool, locked: bool | None = None, device: str = "") -> str:
    """'desktop-sidebar (the eDEX-DE sidebar; keep the reply compact: ...)' for the 'where:' line. locked: the phone
    is locked (voice assistant); device: the sending device ('Pixel 11 Pro XL (id 1)'), for the device tool."""
    bits = [SURFACES.get(surface, surface)]
    if inferred:
        bits.append("inferred, the client didn't say")
    if surface in STYLE:
        bits.append(STYLE[surface])
    if device:
        bits.append(f"from device {device}")
    if locked is True:
        bits.append("phone LOCKED: don't read private content aloud (messages, notifications, private threads, "
                    "money, accounts); say 'unlock to hear that' and call voice action ask_unlock")
    elif locked is False:
        bits.append("phone unlocked")
    return f"{surface} ({'; '.join(bits)})"
