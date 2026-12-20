# ruff: noqa: E501
import json
import struct
import threading
from pathlib import Path

import pytest
from fastapi import Depends, FastAPI
from fastapi.testclient import TestClient

from order_desk.brand import brand_router
from order_desk.brand.store import BrandError, BrandStore, raster_size
from order_desk.brand.svg import MAX_DEPTH, MAX_ELEMENTS, SvgRejected, sanitize_svg

NS = 'xmlns="http://www.w3.org/2000/svg"'


def _png(width: int, height: int) -> bytes:
    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    return b"\x89PNG\r\n\x1a\n" + struct.pack(">I", 13) + b"IHDR" + ihdr + b"\0\0\0\0"


def _gif_like_jpeg(width: int, height: int) -> bytes:
    sof = b"\xff\xc0" + struct.pack(">HBHHB", 11, 8, height, width, 1) + b"\x01\x11\x00"
    return b"\xff\xd8\xff\xe0" + struct.pack(">H", 4) + b"\0\0" + sof + b"\xff\xd9"


def _webp_vp8x(width: int, height: int) -> bytes:
    body = b"VP8X" + struct.pack("<I", 10) + b"\0\0\0\0" + (width - 1).to_bytes(3, "little") + (height - 1).to_bytes(3, "little")
    return b"RIFF" + struct.pack("<I", 4 + len(body)) + b"WEBP" + body


def test_deeply_nested_svg_is_rejected_not_a_server_error():
    depth = MAX_DEPTH + 5
    svg = f"<svg {NS}>" + "<g>" * depth + "</g>" * depth + "</svg>"
    with pytest.raises(SvgRejected, match="nested too deeply"):
        sanitize_svg(svg.encode())


def test_very_deep_svg_returns_422_over_http(tmp_path: Path):
    app = FastAPI()
    app.include_router(brand_router(tmp_path, Depends(lambda: "u").dependency))
    client = TestClient(app)
    svg = f"<svg {NS}>" + "<g>" * 5000 + "</g>" * 5000 + "</svg>"
    res = client.post("/api/brand/logo", files={"file": ("a.svg", svg.encode(), "image/svg+xml")})
    assert res.status_code == 422


def test_svg_with_too_many_elements_is_rejected():
    svg = f"<svg {NS}>" + "<rect/>" * (MAX_ELEMENTS + 1) + "</svg>"
    with pytest.raises(SvgRejected, match="too many"):
        sanitize_svg(svg.encode())


def test_svg_within_limits_is_kept():
    svg = f"<svg {NS}>" + "<g>" * 10 + "<rect/>" + "</g>" * 10 + "</svg>"
    assert b"<rect" in sanitize_svg(svg.encode())


def test_attribute_values_with_backslashes_are_dropped():
    svg = f'<svg {NS}><rect fill="u\\72l(//evil.example)" stroke="#000" width="1" height="1"/></svg>'
    out = sanitize_svg(svg.encode())
    assert b"evil" not in out and b"\\" not in out
    assert b'stroke="#000"' in out


def test_logo_response_policy_has_no_style_allowance(tmp_path: Path):
    app = FastAPI()
    app.include_router(brand_router(tmp_path, Depends(lambda: "u").dependency))
    policy = TestClient(app).get("/brand/logo").headers["content-security-policy"]
    assert policy == "default-src 'none'; sandbox"


@pytest.mark.parametrize(
    ("kind", "data", "size"),
    [
        ("png", _png(40, 30), (40, 30)),
        ("jpg", _gif_like_jpeg(64, 48), (64, 48)),
        ("webp", _webp_vp8x(100, 50), (100, 50)),
    ],
)
def test_raster_size_is_read_from_headers(kind, data, size):
    assert raster_size(kind, data) == size


@pytest.mark.parametrize(
    ("kind", "data"),
    [("png", _png(5000, 10)), ("jpg", _gif_like_jpeg(10, 5000)), ("webp", _webp_vp8x(4097, 4097))],
)
def test_oversized_images_are_rejected(tmp_path: Path, kind, data):
    store = BrandStore(tmp_path)
    with pytest.raises(BrandError, match="at most 4096"):
        store.set_logo(data)
    assert not list((tmp_path / "brand").glob("logo-*")) if (tmp_path / "brand").exists() else True


@pytest.mark.parametrize(
    "data",
    [b"\x89PNG\r\n\x1a\n" + b"junk", b"\xff\xd8\xff\xe0\x00", b"RIFF\0\0\0\0WEBPzzzz", _png(0, 10)],
)
def test_unreadable_headers_are_rejected(tmp_path: Path, data):
    with pytest.raises(BrandError) as info:
        BrandStore(tmp_path).set_logo(data)
    assert info.value.status == 422


def test_image_at_the_cap_is_accepted(tmp_path: Path):
    kit = BrandStore(tmp_path).set_logo(_png(4096, 4096))
    assert "?v=" in kit["logo_url"]


def test_concurrent_updates_do_not_lose_writes(tmp_path: Path):
    store = BrandStore(tmp_path)
    keys = ["primary", "accent", "action", "background", "surface", "text"]
    errors: list[Exception] = []

    def work(key: str) -> None:
        try:
            for _ in range(15):
                store.update(colors={key: "#123456"})
        except Exception as exc:  # pragma: no cover
            errors.append(exc)

    threads = [threading.Thread(target=work, args=(k,)) for k in keys]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert not errors
    colors = json.loads((tmp_path / "brand" / "brand.json").read_text())["colors"]
    assert set(colors) == set(keys)


def test_meta_write_is_atomic_and_leaves_no_temp_files(tmp_path: Path):
    store = BrandStore(tmp_path)
    store.update(name="Acme")
    assert [p.name for p in (tmp_path / "brand").iterdir()] == ["brand.json"]
