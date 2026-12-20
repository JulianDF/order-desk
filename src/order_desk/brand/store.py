"""Brand kit storage and validation. Uploaded values overlay the default kit."""

import json
import os
import re
import secrets
import struct
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from order_desk.brand.svg import SvgRejected, sanitize_svg

DEFAULT_DIR = Path(__file__).resolve().parent.parent / "web" / "brand_default"

MAX_LOGO_BYTES = 1024 * 1024
MAX_PIXELS_PER_SIDE = 4096
MAX_NAME_LENGTH = 60
MAX_TAGLINE_LENGTH = 80
COLOR_KEYS = (
    "primary", "primary_contrast", "accent", "action", "background", "surface",
    "surface_alt", "text", "muted", "border", "success", "warning", "danger",
)  # fmt: skip
_HEX = re.compile(r"^#(?:[0-9a-fA-F]{3}|[0-9a-fA-F]{6})$")
_LOGO_FILE = re.compile(r"^logo-[0-9a-f]{16}\.(png|jpg|webp|svg)$")

MEDIA_TYPES = {
    "png": "image/png",
    "jpg": "image/jpeg",
    "webp": "image/webp",
    "svg": "image/svg+xml",
}


class BrandError(ValueError):
    """Invalid input. `status` is the HTTP status to answer with."""

    def __init__(self, message: str, status: int = 422) -> None:
        super().__init__(message)
        self.status = status


def validate_text(value: Any, field: str, limit: int, *, required: bool) -> str:
    if not isinstance(value, str):
        raise BrandError(f"{field} must be text")
    value = value.strip()
    if required and not value:
        raise BrandError(f"{field} must not be empty")
    if len(value) > limit:
        raise BrandError(f"{field} must be at most {limit} characters")
    if any(ord(c) < 32 for c in value):
        raise BrandError(f"{field} must not contain control characters")
    return value


def validate_colors(colors: Any) -> dict[str, str]:
    if not isinstance(colors, dict):
        raise BrandError("colors must be an object")
    unknown = sorted(set(colors) - set(COLOR_KEYS))
    if unknown:
        raise BrandError(f"Unknown colour keys: {', '.join(map(str, unknown))}")
    out: dict[str, str] = {}
    for key, value in colors.items():
        if not isinstance(value, str) or not _HEX.match(value):
            raise BrandError(f"Colour {key} must be #RGB or #RRGGBB")
        out[key] = value.lower()
    return out


def detect_kind(data: bytes) -> str | None:
    """File type from the content only."""
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "png"
    if data.startswith(b"\xff\xd8\xff"):
        return "jpg"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "webp"
    head = data[:4096].lstrip(b"\xef\xbb\xbf \t\r\n")
    if head.startswith((b"<?xml", b"<svg", b"<!--", b"<!DOCTYPE", b"<!doctype")):
        return "svg"
    return None


def _png_size(data: bytes) -> tuple[int, int] | None:
    if len(data) < 24 or data[12:16] != b"IHDR":
        return None
    return struct.unpack(">II", data[16:24])


def _jpeg_size(data: bytes) -> tuple[int, int] | None:
    i = 2
    while i + 9 < len(data):
        if data[i] != 0xFF:
            return None
        marker = data[i + 1]
        if marker == 0xFF:  # fill byte
            i += 1
            continue
        if marker in (0x01, *range(0xD0, 0xD9)):  # markers without a length
            i += 2
            continue
        length = struct.unpack(">H", data[i + 2 : i + 4])[0]
        if 0xC0 <= marker <= 0xCF and marker not in (0xC4, 0xC8, 0xCC):
            height, width = struct.unpack(">HH", data[i + 5 : i + 9])
            return width, height
        if length < 2:
            return None
        i += 2 + length
    return None


def _webp_size(data: bytes) -> tuple[int, int] | None:
    chunk = data[12:16]
    if chunk == b"VP8X" and len(data) >= 30:
        return (
            int.from_bytes(data[24:27], "little") + 1,
            int.from_bytes(data[27:30], "little") + 1,
        )
    if chunk == b"VP8L" and len(data) >= 25 and data[20] == 0x2F:
        bits = int.from_bytes(data[21:25], "little")
        return (bits & 0x3FFF) + 1, ((bits >> 14) & 0x3FFF) + 1
    if chunk == b"VP8 " and len(data) >= 30 and data[23:26] == b"\x9d\x01\x2a":
        width, height = struct.unpack("<HH", data[26:30])
        return width & 0x3FFF, height & 0x3FFF
    return None


def raster_size(kind: str, data: bytes) -> tuple[int, int] | None:
    """Pixel size read from the file header, or None when the header is unreadable."""
    try:
        return {"png": _png_size, "jpg": _jpeg_size, "webp": _webp_size}[kind](data)
    except (struct.error, IndexError):
        return None


@dataclass
class Logo:
    data: bytes
    media_type: str
    version: str


class BrandStore:
    def __init__(self, data_dir: str | Path) -> None:
        self.dir = Path(data_dir) / "brand"
        self.meta_path = self.dir / "brand.json"
        self._lock = threading.RLock()

    def default(self) -> dict[str, Any]:
        return json.loads((DEFAULT_DIR / "brand.json").read_text(encoding="utf-8"))

    def _uploaded(self) -> dict[str, Any]:
        try:
            data = json.loads(self.meta_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}
        return data if isinstance(data, dict) else {}

    def _write_meta(self, meta: dict[str, Any]) -> None:
        self.dir.mkdir(parents=True, exist_ok=True)
        tmp = self.dir / f".brand-{secrets.token_hex(4)}.tmp"
        try:
            with open(tmp, "w", encoding="utf-8") as fh:
                fh.write(json.dumps(meta))
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp, self.meta_path)
        finally:
            tmp.unlink(missing_ok=True)

    def _logo_name(self, meta: dict[str, Any]) -> str | None:
        name = meta.get("logo")
        if isinstance(name, str) and _LOGO_FILE.match(name) and (self.dir / name).is_file():
            return name
        return None

    def current(self) -> dict[str, Any]:
        base = self.default()
        meta = self._uploaded()
        colors = dict(base["colors"])
        for key, value in (meta.get("colors") or {}).items():
            if key in COLOR_KEYS and isinstance(value, str) and _HEX.match(value):
                colors[key] = value
        name = meta.get("name") if isinstance(meta.get("name"), str) else base["name"]
        tagline = meta.get("tagline")
        if not isinstance(tagline, str):
            tagline = base.get("tagline", "")
        logo = self._logo_name(meta)
        return {
            "name": name,
            "tagline": tagline,
            "colors": colors,
            "logo_url": "/brand/logo" + (f"?v={logo[5:21]}" if logo else ""),
            "is_default": not meta,
        }

    def update(self, name: Any = None, tagline: Any = None, colors: Any = None) -> dict[str, Any]:
        with self._lock:
            return self._update(name, tagline, colors)

    def _update(self, name: Any, tagline: Any, colors: Any) -> dict[str, Any]:
        meta = self._uploaded()
        if name is not None:
            meta["name"] = validate_text(name, "name", MAX_NAME_LENGTH, required=True)
        if tagline is not None:
            meta["tagline"] = validate_text(tagline, "tagline", MAX_TAGLINE_LENGTH, required=False)
        if colors is not None:
            meta["colors"] = {**(meta.get("colors") or {}), **validate_colors(colors)}
        self._write_meta(meta)
        return self.current()

    def set_logo(self, data: bytes) -> dict[str, Any]:
        if len(data) > MAX_LOGO_BYTES:
            raise BrandError("Logo file is too large", 413)
        kind = detect_kind(data)
        if kind is None:
            raise BrandError("Logo must be a PNG, JPEG, WebP or SVG file", 415)
        if kind == "svg":
            try:
                data = sanitize_svg(data)
            except (SvgRejected, RecursionError) as exc:
                raise BrandError(str(exc) or "SVG is nested too deeply", 422) from exc
        else:
            size = raster_size(kind, data)
            if size is None or min(size) < 1:
                raise BrandError("Logo image header could not be read", 422)
            if max(size) > MAX_PIXELS_PER_SIDE:
                limit = MAX_PIXELS_PER_SIDE
                raise BrandError(f"Logo image must be at most {limit} by {limit} pixels", 422)
        filename = f"logo-{secrets.token_hex(8)}.{kind}"
        self.dir.mkdir(parents=True, exist_ok=True)
        with self._lock:
            (self.dir / filename).write_bytes(data)
            meta = self._uploaded()
            old = self._logo_name(meta)
            meta["logo"] = filename
            self._write_meta(meta)
            if old:
                (self.dir / old).unlink(missing_ok=True)
        return self.current()

    def reset(self) -> dict[str, Any]:
        with self._lock:
            self._reset_files()
        return self.current()

    def _reset_files(self) -> None:
        if self.dir.is_dir():
            for path in self.dir.iterdir():
                if path.is_file() and (path == self.meta_path or _LOGO_FILE.match(path.name)):
                    path.unlink(missing_ok=True)

    def logo(self) -> Logo:
        name = self._logo_name(self._uploaded())
        if name:
            ext = name.rsplit(".", 1)[1]
            return Logo((self.dir / name).read_bytes(), MEDIA_TYPES[ext], name[5:21])
        return Logo((DEFAULT_DIR / "logo.svg").read_bytes(), MEDIA_TYPES["svg"], "default")


def render_css(kit: dict[str, Any]) -> str:
    lines = [f"--brand-{k.replace('_', '-')}:{v};" for k, v in kit["colors"].items()]
    return ":root{" + "".join(lines) + "}\n"
