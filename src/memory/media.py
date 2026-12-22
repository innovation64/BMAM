"""Media attached to memories (images, for now).

A memory may carry pictures. The picture's bytes live in a per-scope, content-addressed store
(``$BMAM_DATA_ROOT/<scope>/media/<sha256>.<ext>``); the memory keeps only a small record in its
metadata (``details["media"]``), so every text path (keywords, knowledge graph, StoryArc) works
on the caption while the vector for that memory is computed from the caption and the picture
together (the embedding model puts text and images in one space). A text query can then find a
memory by what the picture shows, and a picture can be used as the query.

The write path is several layers deep and takes only text, so what belongs to the write in
progress travels in a context variable: the API adapter sets it, the hippocampus storage step
reads it. ``take_media`` hands the pictures out once, so a long text that is stored as several
chunks attaches them to the first chunk only.
"""

from __future__ import annotations

import base64
import binascii
import contextlib
import hashlib
import io
import json
import os
import re
import sqlite3
import time
from contextvars import ContextVar
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional

MAX_IMAGE_BYTES = 8_000_000
MAX_ITEMS = 4
MAX_CAPTION = 1000
MAX_CLIENT_META = 4000          # characters of JSON kept from the request's own metadata
EMBED_SIDE = 896                # the picture is shrunk to this before it is sent to the embedding model
_EXT = {"JPEG": "jpg", "PNG": "png", "WEBP": "webp", "GIF": "gif", "BMP": "bmp"}
_SHA = re.compile(r"[0-9a-f]{64}")

_pending: ContextVar[Optional[Dict[str, Any]]] = ContextVar("bmam_write_extras", default=None)


class MediaError(ValueError):
    """The attachment cannot be stored (not a picture, too large, bad encoding)."""


def media_dir(scope: str) -> Path:
    d = Path(os.getenv("BMAM_DATA_ROOT", "data")) / scope / "media"
    d.mkdir(parents=True, exist_ok=True)
    return d


def decode(data_b64: str) -> bytes:
    if data_b64.startswith("data:"):
        data_b64 = data_b64.split(",", 1)[-1]
    try:
        data = base64.b64decode(data_b64, validate=True)
    except (binascii.Error, ValueError) as exc:
        raise MediaError("media data is not valid base64") from exc
    if not data or len(data) > MAX_IMAGE_BYTES:
        raise MediaError(f"image must be between 1 byte and {MAX_IMAGE_BYTES} bytes")
    return data


def save_image(scope: str, data: bytes, caption: str = "", source: str = "") -> Dict[str, Any]:
    """Store one picture for this scope and return its record (no bytes). Identical bytes are stored once."""
    from PIL import Image, UnidentifiedImageError

    try:
        with Image.open(io.BytesIO(data)) as im:
            fmt, size = im.format, im.size
            im.verify()
    except (UnidentifiedImageError, OSError, SyntaxError, ValueError) as exc:
        raise MediaError("attachment is not a readable image") from exc
    if fmt not in _EXT:
        raise MediaError(f"unsupported image format: {fmt}")
    sha = hashlib.sha256(data).hexdigest()
    path = media_dir(scope) / f"{sha}.{_EXT[fmt]}"
    if not path.exists():
        tmp = path.with_suffix(path.suffix + ".part")
        tmp.write_bytes(data)
        tmp.replace(path)
    return {"kind": "image", "sha256": sha, "file": path.name, "mime": f"image/{'jpeg' if fmt == 'JPEG' else fmt.lower()}",
            "width": size[0], "height": size[1], "bytes": len(data),
            "caption": " ".join((caption or "").split())[:MAX_CAPTION], "source": (source or "")[:500]}


def find(scope: str, sha256: str) -> Optional[Path]:
    """The stored file for this hash in this scope, or None. The hash is checked, so no path can be smuggled in."""
    if not _SHA.fullmatch(sha256 or ""):
        return None
    return next(iter(sorted(media_dir(scope).glob(f"{sha256}.*"))), None)


def data_url(data: bytes, side: int = EMBED_SIDE) -> str:
    """The picture as a small JPEG data URL, for the embedding model."""
    from PIL import Image

    im = Image.open(io.BytesIO(data)).convert("RGB")
    im.thumbnail((side, side))
    buf = io.BytesIO()
    im.save(buf, "JPEG", quality=88)
    return "data:image/jpeg;base64," + base64.b64encode(buf.getvalue()).decode()


def stored_data_url(scope: str, record: Dict[str, Any]) -> Optional[str]:
    path = find(scope, str(record.get("sha256", "")))
    return data_url(path.read_bytes()) if path else None


def with_captions(content: str, records: List[Dict[str, Any]]) -> str:
    """The memory's text with each picture's caption in it, so text retrieval knows what was seen."""
    lines = [f"[图像：{r['caption']}]" for r in records if r.get("caption") and r["caption"] not in content]
    return "\n".join([content, *lines]) if lines else content


def clean_client_meta(meta: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    """The caller's own metadata, kept only if it is small JSON."""
    if not meta:
        return None
    try:
        text = json.dumps(meta, ensure_ascii=False, default=str)
    except (TypeError, ValueError):
        return None
    return json.loads(text) if len(text) <= MAX_CLIENT_META else None


@contextlib.contextmanager
def writing(scope: str, records: List[Dict[str, Any]], client_meta: Optional[Dict[str, Any]] = None) -> Iterator[None]:
    """For the duration of one memory write: what the storage step should attach to it."""
    token = _pending.set({"scope": scope, "media": list(records), "client": clean_client_meta(client_meta)})
    try:
        yield
    finally:
        _pending.reset(token)


def take_media() -> tuple[str, List[Dict[str, Any]]]:
    """(scope, pictures of the write in progress), handed out once."""
    cur = _pending.get()
    if not cur or not cur["media"]:
        return "", []
    records, cur["media"] = cur["media"], []
    return cur["scope"], records


def client_meta() -> Optional[Dict[str, Any]]:
    cur = _pending.get()
    return cur["client"] if cur else None


def kv_store_path(scope: str) -> Optional[Path]:
    """The scope's key-value store, where memories (and their media records) live. The coordinator keeps
    its stores under BMAMPaths.DATA_DIR (BMAM_DATA_DIR), which a deployment may set differently from
    BMAM_DATA_ROOT where pictures are kept, so both are tried. None when neither has it."""
    candidates = []
    try:
        from src.coordination.scope_paths import ScopePathResolver
        from src.utils.paths import BMAMPaths
        candidates.append(ScopePathResolver(root=BMAMPaths.DATA_DIR, scope=scope).path_for("kv", "kv_value_store.db"))
    except Exception:  # an invalid scope id, or paths not importable in a stripped-down install
        pass
    candidates.append(Path(os.getenv("BMAM_DATA_ROOT", "data")) / scope / "kv" / "kv_value_store.db")
    return next((p for p in candidates if p.exists()), None)


def sweep(scope: str, min_age_s: float = 3600.0) -> Dict[str, Any]:
    """Remove pictures no memory of this scope refers to any more (run after a hard delete, or nightly).

    A picture is referenced when its hash appears in the ``details`` of a row in the scope's
    key-value store. Files younger than ``min_age_s`` are left alone: a picture is written
    before the memory that will carry it. If the store cannot be read, nothing is removed."""
    folder = Path(os.getenv("BMAM_DATA_ROOT", "data")) / scope / "media"
    out: Dict[str, Any] = {"kept": 0, "removed": []}
    if not folder.is_dir():
        return out
    files = [f for f in folder.iterdir() if _SHA.fullmatch(f.stem)]
    if not files:
        return out
    db = kv_store_path(scope)
    if db is None:      # no store to check against (the two data roots may differ): never guess, remove nothing
        return {**out, "kept": len(files), "error": "memory store not found; nothing removed"}
    referenced: set[str] = set()
    try:
        con = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=5)
        try:
            for (details,) in con.execute("SELECT details FROM memory_values WHERE details LIKE '%\"media\"%'"):
                referenced.update(_SHA.findall(details or ""))
        finally:
            con.close()
    except sqlite3.Error:
        return {**out, "kept": len(files), "error": "store unreadable; nothing removed"}
    now = time.time()
    for f in files:
        if f.stem in referenced or now - f.stat().st_mtime < min_age_s:
            out["kept"] += 1
        else:
            f.unlink()
            out["removed"].append(f.name)
    return out
