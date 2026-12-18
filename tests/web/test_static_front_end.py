"""The static front end: served behind the login, white label, no banned strings."""

import hashlib
import json
import re
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from order_desk.app import STATIC_DIR, create_app
from order_desk.config import Settings
from order_desk.service.demo import find_demo_dir
from order_desk.service.deps import run_now

BRAND_DEFAULT = Path(STATIC_DIR).parent / "brand_default" / "brand.json"
FILES = sorted(p for p in Path(STATIC_DIR).iterdir() if p.is_file())


@pytest.fixture
def app(tmp_path):
    return create_app(Settings(_env_file=None, data_dir=str(tmp_path)), runner=run_now)


@pytest.fixture
def anon(app):
    with TestClient(app) as c:
        yield c


@pytest.fixture
def client(anon):
    anon.post("/login", json={"username": "admin", "password": "admin"})
    return anon


def test_index_requires_login(anon):
    res = anon.get("/", follow_redirects=False)
    assert res.status_code == 303
    assert res.headers["location"] == "/login"


def test_index_is_served_after_login(client):
    res = client.get("/")
    assert res.status_code == 200
    assert 'id="app"' in res.text
    assert res.headers["cache-control"] == "no-cache"


def test_index_uses_the_brand_stylesheet(client):
    html = client.get("/").text
    assert '<link rel="stylesheet" href="/brand.css">' in html
    assert "/static/styles.css" in html


def test_login_page_is_branded_and_keeps_the_demo_hint(anon):
    res = anon.get("/login")
    assert res.status_code == 200
    assert '<link rel="stylesheet" href="/brand.css">' in res.text
    assert "Demo mode. Username:" in res.text
    assert "<!--DEMO_HINT-->" not in res.text


@pytest.mark.parametrize("name", [p.name for p in FILES])
def test_static_files_are_served(anon, name):
    res = anon.get(f"/static/{name}")
    assert res.status_code == 200
    assert res.headers["cache-control"] == "no-cache"
    assert res.content == (Path(STATIC_DIR) / name).read_bytes()


def test_static_files_need_no_login_but_api_does(anon):
    assert anon.get("/static/app.js").status_code == 200
    assert anon.get("/api/app").status_code == 401


def test_no_path_escape_from_static(anon):
    assert anon.get("/static/../app.py").status_code == 404


def _text(path: Path) -> str:
    return path.read_text(encoding="utf-8")


# SHA-256 digests of strings that must never appear in the front end (demo labelling, fixed
# global names, browser-storage keys and similar). They are stored as digests so the repository
# itself does not contain them; the test hashes every window of the same length in each static
# file.
_BANNED_STRINGS = [  # (length, sha256 of the string)
    (23, "0f02aac611d2ec3b13e21b7fb6a9b589734227675726b298e6ed41aa9905ca83"),
    (6, "33e00df2aac325324fabf87b73ad74dba6e566d33a88445f0f7b221cdd49b94c"),
    (12, "5ccee5ef26d411cb0f5d4f468d3edfe1feac9bd69411bad25095b25e3ef72734"),
    (7, "ad5211aab03a7f95fbc0cbe92b09f59e0a7fa62efab263cddd99198bb14f1de5"),
    (8, "48d75ea281bb3fe24b50ca3b04198fb2bf3e52c2c5e1a0b7881fc45c0abdd7f1"),
    (17, "dc5de91e68135909c9e6ef57f9fd76e0355db71b0c6a713a8e3528baa24b331d"),
    (12, "ebdcfb0ef813f6ca1ee0ba9df9d55dbe9d2093aadf2a936206c95e1e2536bc95"),
]


def banned_string_windows(text: str) -> list[str]:
    """Return the windows of `text` whose digest matches a banned string."""
    found = []
    for length, digest in _BANNED_STRINGS:
        for start in range(len(text) - length + 1):
            window = text[start : start + length]
            if hashlib.sha256(window.encode()).hexdigest() == digest:
                found.append(window)
    return found


@pytest.mark.parametrize("path", FILES, ids=lambda p: p.name)
def test_no_banned_strings(path):
    assert banned_string_windows(_text(path)) == [], f"{path.name} contains a banned string"


def test_the_banned_string_check_detects_a_planted_string():
    # Built from pieces so the phrase is not written out in this file.
    planted = "x " + "Mo" + "ck app" + ", modeled" + " after the original" + " y"
    assert banned_string_windows(planted) == ["Mo" + "ck app" + ", modeled" + " after"]
    assert banned_string_windows("a " + "local" + "Storage" + " b") == ["local" + "Storage"]
    assert banned_string_windows("plain text") == []


@pytest.mark.parametrize("path", FILES, ids=lambda p: p.name)
def test_no_company_or_demo_names(path):
    text = _text(path).lower()
    names = [c["name"] for c in json.loads((find_demo_dir() / "customers.json").read_text())]
    names.append(json.loads(BRAND_DEFAULT.read_text())["name"])
    for name in names:
        assert name.lower() not in text, f"{path.name} contains {name!r}"


@pytest.mark.parametrize("path", FILES, ids=lambda p: p.name)
def test_no_inline_handlers_or_external_resources(path):
    text = _text(path)
    assert not re.search(r"\son[a-z]+\s*=", text), "inline event handler attribute"
    assert not re.search(r"""(?:src|href)\s*=\s*["']https?://""", text)
    assert "@import" not in text
    assert "url(http" not in text


def test_markup_is_only_built_through_the_escape_helper():
    # innerHTML is assigned only from text produced by `h` (toText) in app.js.
    for path in FILES:
        if path.suffix != ".js":
            continue
        for line in _text(path).splitlines():
            if "innerHTML" in line and "=" in line:
                assert "toText(" in line or '= ""' in line or "= '';" in line, (path.name, line)
