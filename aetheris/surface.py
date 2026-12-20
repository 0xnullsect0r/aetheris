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
}
STYLE = {
    "launcher-search": "reply in 1-3 short sentences of plain text, no markdown: it renders inside a search result",
    "desktop-sidebar": "keep the reply compact: it renders in a narrow sidebar",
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


def where(surface: str, inferred: bool) -> str:
    """'desktop-sidebar (the eDEX-DE sidebar; keep the reply compact: ...)' for the 'where:' line."""
    bits = [SURFACES.get(surface, surface)]
    if inferred:
        bits.append("inferred, the client didn't say")
    if surface in STYLE:
        bits.append(STYLE[surface])
    return f"{surface} ({'; '.join(bits)})"
