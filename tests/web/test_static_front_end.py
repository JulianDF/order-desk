"""The static front end: served behind the login, white label, no banned strings."""

import json
import re
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from order_desk.app import STATIC_DIR, create_app
from order_desk.brand import COLOR_KEYS
from order_desk.brand.store import render_css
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


@pytest.mark.parametrize("path", FILES, ids=lambda p: p.name)
def test_no_browser_storage(path):
    text = _text(path)
    for api in ("localStorage", "sessionStorage", "indexedDB", "document.cookie"):
        assert api not in text, f"{path.name} uses {api}"


@pytest.mark.parametrize("path", FILES, ids=lambda p: p.name)
def test_no_inline_scripts_or_inline_styles(path):
    text = _text(path)
    if path.suffix == ".html":
        for match in re.finditer(r"<script\b([^>]*)>", text):
            assert "src=" in match.group(1), "inline script"
        assert "<style" not in text
    assert not re.search(r"""\sstyle\s*=""", text), "inline style attribute"
    assert "cssText" not in text
    assert 'setAttribute("style"' not in text
    assert "javascript:" not in text


@pytest.mark.parametrize("path", FILES, ids=lambda p: p.name)
def test_no_third_party_urls(path):
    text = _text(path)
    # The SVG namespace identifier in icon markup is not a request.
    text = text.replace("http://www.w3.org/2000/svg", "")
    assert not re.search(r"https?://", text), f"{path.name} refers to an external URL"


def test_theme_colour_default_is_neutral():
    html = _text(Path(STATIC_DIR) / "index.html")
    assert 'name="theme-color" content="#ffffff"' in html
    assert json.loads(BRAND_DEFAULT.read_text())["colors"]["primary"] not in html


def test_every_brand_colour_variable_is_used_by_the_stylesheet():
    css = _text(Path(STATIC_DIR) / "styles.css")
    kit = json.loads(BRAND_DEFAULT.read_text())
    emitted = re.findall(r"(--brand-[a-z-]+):", render_css(kit))
    assert len(emitted) == len(kit["colors"]) == len(COLOR_KEYS)
    for name in emitted:
        assert re.search(re.escape(name) + r"(?![\w-])", css), f"{name} is never used in styles.css"


def test_stylesheet_has_no_hard_coded_colours_outside_the_shadow_black():
    css = _text(Path(STATIC_DIR) / "styles.css")
    found = set(re.findall(r"#[0-9a-fA-F]{3,8}\b", css))
    assert found <= {"#000"}, sorted(found)


def test_sidebar_follows_the_primary_colour():
    css = _text(Path(STATIC_DIR) / "styles.css")
    rules: dict[str, str] = {}
    for sel, body in re.findall(r"([^{}]+)\{([^{}]*)\}", css):
        rules[sel] = rules.get(sel, "") + body
    for selector in (".nav-item", ".nav-item:hover", ".brand-sub", ".workspace-label"):
        assert "--brand-primary" in rules[selector], selector
    assert "var(--brand-accent)" in rules[".nav-item.active"]


def test_removed_classes_are_gone_from_the_stylesheet():
    css = _text(Path(STATIC_DIR) / "styles.css")
    for name in (
        "about-brand",
        "brand-mark",
        "demo-strip",
        "note-line",
        "queue-foot",
        "reply-draft",
        "sidebar-note",
        "simulation-caption",
    ):
        assert f".{name}" not in css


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


def test_every_request_action_the_front_end_posts_exists():
    """Paths built as `${base()}/...` in app.js are POST routes under /api/requests/{id}."""
    from order_desk.api.requests import router

    js = _text(Path(STATIC_DIR) / "app.js")
    used = set(re.findall(r"\$\{base\(\)\}(/[a-z/-]+(?:\$\{el\.dataset\.line\}[a-z/-]*)?)", js))
    used = {u.replace("${el.dataset.line}", "{line_id}") for u in used}
    routes = {
        r.path.removeprefix("/requests/{request_id}")
        for r in router.routes
        if r.path.startswith("/requests/{request_id}/")
    }
    assert {"/resolve-reconciliation", "/answered"} <= used
    assert used <= routes, sorted(used - routes)


def test_demo_mode_says_drafts_are_samples(client):
    script = client.get("/static/app.js").text
    assert 'demo() ? "sample draft" : "AI draft"' in script
    assert "Demo mode: drafts are pre-written samples. No AI model is called." in script
