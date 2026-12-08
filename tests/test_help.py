"""The Help page: the README, rendered inside the dashboard."""
import re
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app import help as help_mod
from app.roles import Role
from auth_helpers import logged_in_client
from test_routes import make_app

README = Path(__file__).resolve().parents[1] / "README.md"


@pytest.fixture
def app(settings, tmp_path):
    app = make_app(settings, tmp_path)
    yield app
    app.state.store.close()


def test_slugs_match_github():
    assert help_mod.slug("How it decides there's an update") == "how-it-decides-theres-an-update"
    assert help_mod.slug("Lost access: `reset-admin`") == "lost-access-reset-admin"
    assert help_mod.slug("1. Register the app") == "1-register-the-app"
    assert help_mod.slug("Server updates – OS") == "server-updates--os"


def test_render_drops_the_logo_and_title_and_keeps_anchors():
    text = ('<picture>\n  <img src="app/static/logo.svg" alt="x">\n</picture>\n\n# Docker Manager\n\n'
            "Intro.\n\n- [Watch rules](#watch-rules)\n\n## Watch rules\n\n"
            "| A | B |\n|---|---|\n| 1 | 2 |\n\n```yaml\nkey: <v>\n```\n\n"
            "See [the example](examples/caddy/Caddyfile) and [GitHub](https://github.com/x).\n")
    out = help_mod.render(text)
    assert "<picture>" not in out and "logo.svg" not in out
    assert "<h1" not in out and "Intro." in out
    assert '<h2 id="watch-rules">Watch rules</h2>' in out
    assert '<a href="#watch-rules">Watch rules</a>' in out
    assert "<table>" in out and "<td>1</td>" in out
    assert "key: &lt;v&gt;" in out
    assert ('href="https://github.com/dowouk/docker-manager/blob/main/examples/caddy/Caddyfile"'
            in out)
    assert 'href="https://github.com/x"' in out


def test_the_real_readme_renders_and_every_contents_link_has_its_heading():
    out = help_mod.render(README.read_text(encoding="utf-8"))
    ids = set(re.findall(r'<h[1-6] id="([^"]+)"', out))
    links = set(re.findall(r'href="#([^"]+)"', out))
    assert links and links <= ids, links - ids


@pytest.mark.parametrize("role", [Role.VIEWER, Role.OPERATOR, Role.ADMIN])
def test_everyone_signed_in_can_read_help(app, role):
    with logged_in_client(app, role, follow_redirects=False) as c:
        page = c.get("/help")
        assert page.status_code == 200
        assert "<h1>Help</h1>" in page.text
        assert 'id="watch-rules"' in page.text
        nav = re.search(r'<nav class="site-nav".*?</nav>', page.text, re.S).group(0)
        assert '<a href="/help" aria-current="page">' in nav
        assert re.findall(r'<a href="(/[a-z]*)"', nav)[-1] == "/help"  # last in the menu


def test_help_needs_sign_in(app):
    with TestClient(app, base_url="https://testserver", follow_redirects=False) as c:
        r = c.get("/help", headers={"Accept": "text/html"})
        assert r.status_code in (302, 303, 307) and "/auth/login" in r.headers["location"]


def test_missing_guide_says_so(app, monkeypatch):
    monkeypatch.setattr(help_mod, "guide_html", lambda: None)
    with logged_in_client(app, follow_redirects=False) as c:
        page = c.get("/help").text
        assert "The guide isn't included in this install" in page
        assert "https://github.com/dowouk/docker-manager#readme" in page
