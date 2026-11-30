"""Stylesheet and script links carry a hash of the file, so a browser fetches the new copy after an update."""
import hashlib
import os
import re

import httpx
import pytest
from fastapi.testclient import TestClient

from app.main import create_app, static_url
from app.store import Store
from auth_helpers import logged_in_client

STATIC = os.path.join(os.path.dirname(os.path.dirname(__file__)), "app", "static")


def _hash(name: str) -> str:
    with open(os.path.join(STATIC, name), "rb") as f:
        return hashlib.sha256(f.read()).hexdigest()[:12]


@pytest.fixture
def app(settings, tmp_path):
    app = create_app(
        settings, docker_client=object(), http=httpx.AsyncClient(),
        store=Store(str(tmp_path / "data" / "dashboard.db")), start_scheduler=False,
    )
    yield app
    app.state.store.close()


@pytest.fixture
def client(app):
    with TestClient(app, base_url="https://testserver", follow_redirects=False) as c:
        yield c


def test_static_url_adds_the_files_content_hash():
    assert static_url("app.css") == f"/static/app.css?v={_hash('app.css')}"
    assert static_url("app.js") == f"/static/app.js?v={_hash('app.js')}"


def test_static_url_changes_when_the_file_changes(tmp_path):
    (tmp_path / "a.css").write_text("one")
    first = static_url("a.css", directory=str(tmp_path))
    (tmp_path / "a.css").write_text("two")
    os.utime(tmp_path / "a.css", ns=(1, 1))  # a different modified time even on coarse clocks
    assert static_url("a.css", directory=str(tmp_path)) != first


def test_sign_in_page_links_the_hashed_stylesheet(client):
    r = client.get("/auth/login")
    assert f'href="/static/app.css?v={_hash("app.css")}"' in r.text


def test_signed_in_pages_link_hashed_stylesheet_and_script(app):
    with logged_in_client(app) as c:
        r = c.get("/server")
    assert r.status_code == 200
    assert f'href="/static/app.css?v={_hash("app.css")}"' in r.text
    assert f'src="/static/app.js?v={_hash("app.js")}"' in r.text
    assert not re.search(r'"/static/app\.(css|js)"', r.text)


def test_hashed_url_is_served(client):
    r = client.get(static_url("app.css"))
    assert r.status_code == 200 and "text/css" in r.headers["content-type"]
