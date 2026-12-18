# ruff: noqa: E501
import base64
import struct
import zlib
from pathlib import Path

import pytest
from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.testclient import TestClient

from order_desk.brand import COLOR_KEYS, MAX_LOGO_BYTES, brand_router


def _png() -> bytes:
    def chunk(kind: bytes, body: bytes) -> bytes:
        crc = zlib.crc32(kind + body) & 0xFFFFFFFF
        return struct.pack(">I", len(body)) + kind + body + struct.pack(">I", crc)

    raw = zlib.compress(b"\x00\xff\x00\x00")
    ihdr = struct.pack(">IIBBBBB", 1, 1, 8, 2, 0, 0, 0)
    return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", ihdr) + chunk(b"IDAT", raw) + chunk(b"IEND", b"")


PNG = _png()
SVG_NS = 'xmlns="http://www.w3.org/2000/svg"'


def _login(request: Request) -> str:
    if request.headers.get("x-test-login") != "yes":
        raise HTTPException(status_code=401, detail="Not authenticated")
    return "tester"


@pytest.fixture
def data_dir(tmp_path: Path) -> Path:
    return tmp_path / "data"


@pytest.fixture
def client(data_dir: Path) -> TestClient:
    app = FastAPI()
    app.include_router(brand_router(data_dir, Depends(_login).dependency))
    c = TestClient(app)
    c.headers["x-test-login"] = "yes"
    return c


def upload(client: TestClient, content: bytes, filename: str = "logo.png", ctype: str = "image/png"):
    return client.post("/api/brand/logo", files={"file": (filename, content, ctype)})


def stored_logo_bytes(data_dir: Path) -> bytes:
    files = list((data_dir / "brand").glob("logo-*"))
    assert len(files) == 1
    return files[0].read_bytes()


def test_defaults_served(client: TestClient):
    body = client.get("/brand.json").json()
    assert body["is_default"] is True
    assert set(body["colors"]) == set(COLOR_KEYS)
    css = client.get("/brand.css")
    assert css.headers["content-type"].startswith("text/css")
    assert "--brand-primary:#142e32;" in css.text
    assert "--brand-surface-alt:" in css.text
    logo = client.get("/brand/logo")
    assert logo.headers["content-type"] == "image/svg+xml"
    assert logo.headers["x-content-type-options"] == "nosniff"
    assert "default-src 'none'" in logo.headers["content-security-policy"]


def test_public_reads_need_no_login(client: TestClient):
    client.headers.pop("x-test-login")
    for path in ("/brand.json", "/brand.css", "/brand/logo"):
        assert client.get(path).status_code == 200


def test_update_and_reset(client: TestClient, data_dir: Path):
    r = client.post("/api/brand", json={"name": "Acme", "colors": {"primary": "#abc", "accent": "#112233"}})
    assert r.status_code == 200
    assert r.json()["name"] == "Acme"
    kit = client.get("/brand.json").json()
    assert kit["colors"]["primary"] == "#abc"
    assert kit["colors"]["text"] == "#193237"  # untouched keys keep the default
    assert kit["is_default"] is False
    assert upload(client, PNG).status_code == 200
    logo = client.get("/brand/logo")
    assert logo.content == PNG and logo.headers["content-type"] == "image/png"
    reset = client.delete("/api/brand").json()
    assert reset["is_default"] is True and reset["name"] != "Acme"
    assert not list((data_dir / "brand").glob("logo-*"))
    assert client.get("/brand/logo").headers["content-type"] == "image/svg+xml"


@pytest.mark.parametrize(
    "colors",
    [
        {"primary": "red"},
        {"primary": "#12"},
        {"primary": "#12345"},
        {"primary": "#gggggg"},
        {"primary": "url(javascript:1)"},
        {"primary": 5},
        {"sparkle": "#fff"},
    ],
)
def test_bad_colors_rejected(client: TestClient, colors):
    assert client.post("/api/brand", json={"colors": colors}).status_code == 422
    assert client.get("/brand.json").json()["is_default"] is True


def test_bad_name_and_fields(client: TestClient):
    assert client.post("/api/brand", json={"name": "x" * 500}).status_code == 422
    assert client.post("/api/brand", json={"name": "   "}).status_code == 422
    assert client.post("/api/brand", json={"other": 1}).status_code == 422
    json_type = {"content-type": "application/json"}
    assert client.post("/api/brand", content=b"not json", headers=json_type).status_code == 422


def test_oversize_upload_413(client: TestClient, data_dir: Path):
    big = PNG + b"\0" * (MAX_LOGO_BYTES + 1)
    assert upload(client, big).status_code == 413
    # Also without an honest Content-Length (chunked body)
    def gen():
        yield b"x" * (MAX_LOGO_BYTES + 100_000)

    r = client.post("/api/brand/logo", content=gen(), headers={"content-type": "multipart/form-data; boundary=b"})
    assert r.status_code == 413
    assert not (data_dir / "brand").exists() or not list((data_dir / "brand").glob("logo-*"))


def test_wrong_types(client: TestClient, data_dir: Path):
    assert upload(client, b"<html><script>alert(1)</script></html>", "logo.png").status_code == 415
    assert upload(client, b"GIF89a....", "logo.png", "image/png").status_code == 415
    assert upload(client, b"MZ\x90\x00", "logo.png").status_code == 415
    # A PNG named .svg is typed by content, and stored under a server-chosen name
    assert upload(client, PNG, "logo.svg", "image/svg+xml").status_code == 200
    assert client.get("/brand/logo").headers["content-type"] == "image/png"
    assert stored_logo_bytes(data_dir) == PNG
    assert stored_logo_bytes(data_dir)[:4] == b"\x89PNG"


def test_missing_file_field(client: TestClient):
    r = client.post("/api/brand/logo", files={"other": ("a.png", PNG, "image/png")})
    assert r.status_code == 422
    assert client.post("/api/brand/logo", json={}).status_code == 422


def test_path_traversal_filename(client: TestClient, data_dir: Path, tmp_path: Path):
    r = upload(client, PNG, "../../../evil.png")
    assert r.status_code == 200
    names = [p.name for p in (data_dir / "brand").iterdir()]
    assert all("evil" not in n and ".." not in n for n in names)
    assert not (tmp_path / "evil.png").exists()
    assert not (data_dir.parent / "evil.png").exists()


def test_writes_need_login(client: TestClient, data_dir: Path):
    client.headers.pop("x-test-login")
    assert client.post("/api/brand", json={"name": "X"}).status_code == 401
    assert upload(client, PNG).status_code == 401
    assert client.delete("/api/brand").status_code == 401
    assert not (data_dir / "brand").exists()


def test_clean_svg_roundtrip(client: TestClient, data_dir: Path):
    svg = f'<svg {SVG_NS} viewBox="0 0 10 10"><rect width="10" height="10" fill="#fff"/><text x="1" y="8">k</text></svg>'
    assert upload(client, svg.encode(), "a.svg", "image/svg+xml").status_code == 200
    stored = stored_logo_bytes(data_dir)
    assert b"<rect" in stored and b">k<" in stored
    served = client.get("/brand/logo")
    assert served.headers["content-type"] == "image/svg+xml"


def _bad(body: str) -> bytes:
    return f'<svg {SVG_NS} xmlns:xlink="http://www.w3.org/1999/xlink" viewBox="0 0 10 10">{body}</svg>'.encode()


HOSTILE = {
    "script": _bad("<script>alert(1)</script><rect/>"),
    "onload": f'<svg {SVG_NS} onload="alert(1)"><rect onclick="alert(2)" width="1" height="1"/></svg>'.encode(),
    "js_href": _bad('<use href="javascript:alert(1)"/><use xlink:href="javascript:alert(1)"/>'),
    "external_href": _bad('<use href="https://evil.example/x.svg#a"/><use xlink:href="//evil.example/x"/>'),
    "foreign": _bad("<foreignObject><div xmlns='http://www.w3.org/1999/xhtml'>hi</div></foreignObject>"),
    "style_url": _bad('<rect style="fill:url(https://evil.example/x)" fill="url(http://evil.example/y)"/>'),
    "style_css_escape": _bad('<rect style="fill:u\\72l(https://evil.example/x)" fill="red"/>'),
    "style_elem": _bad("<style>@import url(https://evil.example/a.css);</style><rect/>"),
    "style_expr": _bad('<rect style="width:expression(alert(1))"/>'),
    "animate": _bad('<a><animate attributeName="href" values="javascript:alert(1)"/></a>'
                    '<rect><set attributeName="href" to="javascript:alert(1)"/>'
                    '<animate attributeName="xlink:href" to="https://evil.example"/></rect>'),
    "iframe": _bad("<iframe src='https://evil.example'/><object data='x'/><embed src='x'/><audio src='x'/>"),
    "pi_comment": _bad("<?xml-stylesheet href='https://evil.example/x.css'?><!-- <script>x</script> --><rect/>"),
}
FORBIDDEN = [
    b"script", b"onload", b"onclick", b"javascript", b"evil.example", b"foreignObject",
    b"url(http", b"@import", b"expression", b"<style", b"<animate", b"<set", b"iframe",
    b"<object", b"<embed", b"<audio", b"stylesheet", b"<!--", b"<?xml-", b"style=",
]  # fmt: skip


@pytest.mark.parametrize("name", sorted(HOSTILE))
def test_hostile_svg_is_harmless(client: TestClient, data_dir: Path, name: str):
    r = upload(client, HOSTILE[name], "logo.svg", "image/svg+xml")
    assert r.status_code in (200, 422)
    if r.status_code == 200:
        stored = stored_logo_bytes(data_dir)
        for needle in FORBIDDEN:
            assert needle not in stored, (name, needle, stored)
        assert stored != HOSTILE[name]


def test_same_document_fragment_kept(client: TestClient, data_dir: Path):
    body = '<defs><linearGradient id="g"><stop offset="0" stop-color="#fff"/></linearGradient><path id="p" d="M0 0h5"/></defs><use href="#p"/><rect fill="url(#g)" width="3" height="3"/>'
    assert upload(client, _bad(body), "a.svg").status_code == 200
    stored = stored_logo_bytes(data_dir)
    assert b'href="#p"' in stored and b"url(#g)" in stored


@pytest.mark.parametrize(
    "payload",
    [
        b'<?xml version="1.0"?><!DOCTYPE svg [<!ENTITY a "aaaa"><!ENTITY b "&a;&a;&a;&a;">]>'
        + f'<svg {SVG_NS}><text>&b;</text></svg>'.encode(),
        b'<?xml version="1.0"?><!DOCTYPE svg SYSTEM "http://evil.example/x.dtd"><svg ' + SVG_NS.encode() + b"/>",
        b'<?xml version="1.0"?><!DOCTYPE svg [<!ENTITY x SYSTEM "file:///etc/passwd">]><svg '
        + SVG_NS.encode() + b"><text>&x;</text></svg>",
    ],
)
def test_entities_and_doctype_rejected(client: TestClient, data_dir: Path, payload: bytes):
    assert upload(client, payload, "logo.svg").status_code == 422
    assert not (data_dir / "brand").exists() or not list((data_dir / "brand").glob("logo-*"))


def test_malformed_and_non_svg_root_rejected(client: TestClient):
    assert upload(client, b"<svg xmlns='http://www.w3.org/2000/svg'><rect></svg>").status_code == 422
    assert upload(client, b"<html xmlns='http://www.w3.org/1999/xhtml'/>").status_code == 415
    assert upload(client, b"<?xml version='1.0'?><note/>").status_code == 422
    assert upload(client, b"<svg><rect/></svg>").status_code == 422  # no SVG namespace


def test_replacing_logo_removes_old_file(client: TestClient, data_dir: Path):
    upload(client, PNG)
    upload(client, base64.b64decode("UklGRhoAAABXRUJQVlA4TA0AAAAvAAAAEAcQERGIiP4HAA=="), "x.webp")
    assert len(list((data_dir / "brand").glob("logo-*"))) == 1
    assert client.get("/brand/logo").headers["content-type"] == "image/webp"


def test_brand_update_requires_json_content_type(client: TestClient):
    body = b'{"name": "Acme"}'
    for ctype in ("text/plain", "application/x-www-form-urlencoded"):
        r = client.post("/api/brand", content=body, headers={"content-type": ctype})
        assert r.status_code == 415
    assert client.get("/brand.json").json()["is_default"] is True
