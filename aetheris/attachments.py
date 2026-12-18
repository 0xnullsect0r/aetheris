"""Attachments (docs: the aetheris-app repo's docs/protocol.md, "Attachments"): images, and documents (PDF, text
such as a clipboard snippet).

An attachment is a file stored under DATA/attachments: `<id>` (the bytes as received) and `<id>.json` (name, mime,
size, width, height, created). Ids are `att_` + the first 16 hex of the bytes' sha256, so the same image (a worker
reading one file over and over) is stored once. The type is decided by the bytes, never by a header: magic bytes for
images and PDF; text is UTF-8 without NUL bytes (the file name only picks which text type). What goes to a model is
`model_block()`: an image downscaled to MODEL_SIDE px on the long side and under MODEL_BYTES (cached as `<id>.model`);
text as a text block (cut at MODEL_TEXT_CHARS); a PDF as its extracted text (pdftotext) when available, else as a
document block. The stored original stays untouched for the owner.
"""
from __future__ import annotations

import base64
import hashlib
import io
import json
import logging
import os
import re
import time
from pathlib import Path

from . import config

log = logging.getLogger("aetheris.attachments")

MAX_BYTES = 10 * 1024 * 1024        # per image or PDF, as stored
MAX_TEXT_BYTES = 1024 * 1024        # per text file (a clipboard snippet, notes, a log)
MODEL_TEXT_CHARS = 100_000          # text (or a PDF's text) sent to a model
MODEL_SIDE = 1568                   # long side sent to a model (larger images are scaled down by the API anyway)
MODEL_BYTES = 3_500_000             # raw bytes sent to a model (base64 stays under the API's 5 MB per image)
MAX_PER_MESSAGE = 8
IMAGE_MIMES = ("image/png", "image/jpeg", "image/webp", "image/gif")
TEXT_MIMES = ("text/plain", "text/markdown", "text/csv", "application/json")
MIMES = IMAGE_MIMES + ("application/pdf",) + TEXT_MIMES
EXT = {"image/png": "png", "image/jpeg": "jpg", "image/webp": "webp", "image/gif": "gif", "application/pdf": "pdf",
       "text/plain": "txt", "text/markdown": "md", "text/csv": "csv", "application/json": "json"}
_TEXT_EXT = {"md": "text/markdown", "markdown": "text/markdown", "csv": "text/csv", "json": "application/json"}


def is_image(mime: str | None) -> bool:
    return mime in IMAGE_MIMES
ID_RX = re.compile(r"^att_[0-9a-f]{16}$")


class AttachmentError(ValueError):
    """Not storable: status 413 (too large) or 415 (not a supported image, PDF or text)."""

    def __init__(self, status: int, text: str):
        super().__init__(text)
        self.status = status


def root() -> Path:
    d = config.DATA / "attachments"
    d.mkdir(parents=True, exist_ok=True)
    return d


def sniff(data: bytes, name: str | None = None) -> str | None:
    """The type from the bytes: an image or PDF by its magic bytes, else text (UTF-8, no NUL; the name's extension
    picks markdown, csv or json), else None."""
    img = _sniff_image(data)
    if img:
        return img
    if data[:5] == b"%PDF-":
        return "application/pdf"
    if b"\x00" in data[:65536]:
        return None
    try:
        data.decode("utf-8")
    except UnicodeDecodeError:
        return None
    ext = os.path.splitext((name or "").lower())[1].lstrip(".")
    return _TEXT_EXT.get(ext, "text/plain")


def _sniff_image(data: bytes) -> str | None:
    """The image type from the magic bytes, or None."""
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        return "image/png"
    if data[:3] == b"\xff\xd8\xff":
        return "image/jpeg"
    if data[:6] in (b"GIF87a", b"GIF89a"):
        return "image/gif"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    return None


def dims(data: bytes) -> tuple[int | None, int | None]:
    try:
        from PIL import Image
        with Image.open(io.BytesIO(data)) as im:   # reads the header only
            return int(im.width), int(im.height)
    except Exception:
        return None, None


def clean_name(name: str | None, mime: str) -> str:
    n = os.path.basename((name or "").replace("\\", "/"))
    n = "".join(c for c in n if c.isprintable() and c not in '"<>|').strip()[:200]
    return n or ("image" if is_image(mime) else "clipboard" if mime == "text/plain" else "document") + f".{EXT[mime]}"


def valid_id(aid) -> bool:
    return isinstance(aid, str) and bool(ID_RX.match(aid))


def _meta_path(aid: str) -> Path:
    return root() / f"{aid}.json"


def public(meta: dict) -> dict:
    """The protocol's Attachment object."""
    return {k: meta.get(k) for k in ("id", "name", "mime", "size", "width", "height")}


def save(data: bytes, name: str | None = None, images_only: bool = False) -> dict:
    """Store an image or a document (images_only: an image or nothing, e.g. a worker's send_image). -> its public
    Attachment. Raises AttachmentError (413/415)."""
    if len(data) > MAX_BYTES:
        raise AttachmentError(413, f"too large ({len(data)} bytes; at most {MAX_BYTES})")
    if not data:
        raise AttachmentError(415, "empty file")
    mime = sniff(data, name)
    if images_only and not is_image(mime):
        raise AttachmentError(415, "not an image (png, jpeg, webp or gif)")
    if mime is None:
        raise AttachmentError(415, "not an image (png, jpeg, webp, gif), a PDF or UTF-8 text")
    if mime in TEXT_MIMES and len(data) > MAX_TEXT_BYTES:
        raise AttachmentError(413, f"text too large ({len(data)} bytes; at most {MAX_TEXT_BYTES})")
    aid = "att_" + hashlib.sha256(data).hexdigest()[:16]
    meta = get(aid)
    if meta is None:
        w, h = dims(data) if is_image(mime) else (None, None)
        meta = {"id": aid, "name": clean_name(name, mime), "mime": mime, "size": len(data), "width": w,
                "height": h}
        tmp = root() / f".{aid}.tmp"
        tmp.write_bytes(data)
        os.replace(tmp, root() / aid)
    elif name:   # the same bytes again under a new name: events keep the objects they were sent with
        meta["name"] = clean_name(name, mime)
    meta["created"] = time.time()   # refreshed on a re-save: pruning never takes an image that was just sent again
    _meta_path(aid).write_text(json.dumps(meta))
    return public(meta)


def get(aid: str) -> dict | None:
    """The sidecar (public fields + created), or None for an unknown / malformed id."""
    if not valid_id(aid):
        return None
    try:
        meta = json.loads(_meta_path(aid).read_text())
    except (OSError, ValueError):
        return None
    return meta if (root() / aid).exists() else None


def read(aid: str) -> bytes:
    return (root() / aid).read_bytes()


def note(metas: list[dict], where: str = "") -> str:
    """A text stand-in for attachments a path can't carry."""
    names = ", ".join(m.get("name") or m.get("id") or "file" for m in metas)
    what = "image(s)" if all(is_image(m.get("mime")) for m in metas) else "file(s)"
    return f"({config.OWNER} attached {len(metas)} {what}: {names}{where})"


def _for_model(data: bytes, mime: str) -> tuple[bytes, str]:
    """Downscaled to MODEL_SIDE and under MODEL_BYTES (re-encoded as JPEG when it has to shrink in bytes)."""
    w, h = dims(data)
    if len(data) <= MODEL_BYTES and w and h and max(w, h) <= MODEL_SIDE:
        return data, mime
    from PIL import Image
    with Image.open(io.BytesIO(data)) as im:
        im.seek(0)   # an animated GIF: its first frame
        im = im.copy()
    im.thumbnail((MODEL_SIDE, MODEL_SIDE))
    if mime == "image/png" or im.mode in ("RGBA", "LA", "P"):
        buf = io.BytesIO()
        im.save(buf, "PNG", optimize=True)
        if buf.tell() <= MODEL_BYTES:
            return buf.getvalue(), "image/png"
    if im.mode not in ("RGB", "L"):
        im = im.convert("RGBA")
        rgb = Image.new("RGB", im.size, (255, 255, 255))
        rgb.paste(im, mask=im.getchannel("A"))
        im = rgb
    for q in (88, 80, 70, 60, 50):
        buf = io.BytesIO()
        im.save(buf, "JPEG", quality=q, optimize=True)
        if buf.tell() <= MODEL_BYTES:
            break
    return buf.getvalue(), "image/jpeg"


def _text_block(meta: dict, text: str, how: str = "") -> dict:
    cut = len(text) > MODEL_TEXT_CHARS
    head = f"[Attachment {meta.get('name')} ({meta.get('mime')}, {meta.get('size')} bytes{how}"
    head += f"; first {MODEL_TEXT_CHARS} characters" if cut else ""
    return {"type": "text", "text": head + "]\n" + text[:MODEL_TEXT_CHARS]}


def _pdf_text(data: bytes) -> str | None:
    """The PDF's text with pdftotext (poppler-utils), or None when it isn't installed or finds no text."""
    import shutil
    import subprocess
    if not shutil.which("pdftotext"):
        return None
    try:
        r = subprocess.run(["pdftotext", "-layout", "-q", "-", "-"], input=data, capture_output=True, timeout=60)
    except (OSError, subprocess.TimeoutExpired):
        return None
    text = r.stdout.decode("utf-8", "replace").strip() if r.returncode == 0 else ""
    return text or None


def model_block(aid: str) -> dict | None:
    """The attachment as an API/stream-json content block: an image (downscaled, cached), text, or a PDF (its text,
    else a document block). None if unknown."""
    meta = get(aid)
    if meta is None:
        return None
    mime = meta.get("mime")
    if mime in TEXT_MIMES:
        return _text_block(meta, read(aid).decode("utf-8", "replace"))
    if mime == "application/pdf":
        cache = root() / f"{aid}.model"
        if cache.exists():
            return _text_block(meta, cache.read_text(), ", text extracted")
        data = read(aid)
        text = _pdf_text(data)
        if text:
            cache.write_text(text)
            return _text_block(meta, text, ", text extracted")
        return {"type": "document", "source": {"type": "base64", "media_type": "application/pdf",
                                               "data": base64.b64encode(data).decode()},
                "title": str(meta.get("name") or "document.pdf")[:200]}
    cache = root() / f"{aid}.model"
    data, mime = None, meta.get("model_mime")
    if mime and cache.exists():
        data = cache.read_bytes()
    else:
        data, mime = _for_model(read(aid), meta["mime"])
        cache.write_bytes(data)
        meta["model_mime"] = mime
        _meta_path(aid).write_text(json.dumps(meta))
    return {"type": "image", "source": {"type": "base64", "media_type": mime,
                                        "data": base64.b64encode(data).decode()}}


def model_blocks(ids: list[str]) -> list[dict]:
    out = []
    for aid in ids or []:
        try:
            b = model_block(aid)
        except Exception:
            log.exception("attachment %s: no model image", aid)
            b = None
        if b:
            out.append(b)
    return out


def from_block(block: dict, name: str = "") -> dict | None:
    """Store a base64 image content block (a tool result's). -> Attachment or None."""
    src = block.get("source") if isinstance(block, dict) else None
    if not isinstance(src, dict) or src.get("type") != "base64" or not isinstance(src.get("data"), str):
        return None
    try:
        data = base64.b64decode(src["data"], validate=False)
        return save(data, name or None)
    except (AttachmentError, ValueError) as e:
        log.info("tool-result image not stored: %s", e)
        return None


def delete(aid: str) -> None:
    for p in (root() / aid, _meta_path(aid), root() / f"{aid}.model"):
        try:
            p.unlink()
        except FileNotFoundError:
            pass


def prune(cutoff: float, referenced: set[str]) -> int:
    """Delete attachments created before cutoff that no remaining event refers to. -> how many."""
    n = 0
    for p in root().glob("att_*.json"):
        aid = p.name[:-5]
        if aid in referenced:
            continue
        try:
            created = float(json.loads(p.read_text()).get("created") or 0)
        except (OSError, ValueError):
            created = 0
        if created < cutoff:
            delete(aid)
            n += 1
    return n
