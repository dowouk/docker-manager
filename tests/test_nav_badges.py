"""Menu badges: OS updates on Server, unused images on Images, on every signed-in page."""
import re

import pytest
from fastapi.testclient import TestClient

from app import osupdates, view
from app.checker import CheckResult
from app.images import UnusedSummary
from app.osupdates import NOT_SUPPORTED, OsStatus
from app.roles import Role
from auth_helpers import logged_in_client
from test_os_routes import os_status, server_app
from test_routes import CHECKED_AT, compose_file, make_app, seeded  # noqa: F401 – fixtures


def nav(html: str) -> str:
    return re.search(r'<nav class="site-nav".*?</nav>', html, re.S).group(0)


def link(html: str, href: str) -> str:
    return re.search(rf'<a href="{href}".*?</a>', nav(html), re.S).group(0)


def test_server_badge_shows_count_with_hidden_label(settings, tmp_path):
    app = server_app(settings, tmp_path, os_status())  # two updates
    with logged_in_client(app, Role.VIEWER) as c:
        html = c.get("/history").text
    assert 'class="nav-badge nav-badge-update">2<span class="visually-hidden"> OS updates waiting</span>' in link(html, "/server")
    assert "nav-badge" not in link(html, "/images")


def test_server_badge_singular_label(settings, tmp_path):
    status = os_status(updates=os_status().updates[:1])
    app = server_app(settings, tmp_path, status)
    with logged_in_client(app, Role.VIEWER) as c:
        html = c.get("/history").text
    assert ">1<span class=\"visually-hidden\"> OS update waiting</span>" in link(html, "/server")


def test_hidden_at_zero_updates(settings, tmp_path):
    app = server_app(settings, tmp_path, os_status(updates=[]))
    with logged_in_client(app, Role.VIEWER) as c:
        assert "nav-badge" not in c.get("/history").text


def test_hidden_with_no_status(settings, tmp_path):
    app = server_app(settings, tmp_path)
    with logged_in_client(app, Role.VIEWER) as c:
        assert "nav-badge" not in c.get("/history").text


def test_hidden_when_unsupported(settings, tmp_path):
    status = OsStatus(CHECKED_AT, None, "Alpine", [], [], [], None, error=NOT_SUPPORTED)
    app = server_app(settings, tmp_path, status)
    with logged_in_client(app, Role.VIEWER) as c:
        assert "nav-badge" not in c.get("/history").text


@pytest.mark.parametrize("target", ["load_status", "nav_counts"])
def test_hidden_when_reading_raises(settings, tmp_path, monkeypatch, target):
    app = server_app(settings, tmp_path, os_status())

    def boom(*a, **k):
        raise RuntimeError("broken")

    monkeypatch.setattr(osupdates if target == "load_status" else view, target, boom)
    with logged_in_client(app, Role.VIEWER) as c:
        r = c.get("/history")
    assert r.status_code == 200
    assert "nav-badge" not in r.text


def test_images_badge_from_stored_check(settings, tmp_path):
    result = CheckResult(CHECKED_AT, [], unused_images=UnusedSummary(count=3, size=1000))
    app = make_app(settings, tmp_path, result=result)
    with logged_in_client(app, Role.VIEWER) as c:
        html = c.get("/history").text
    assert 'class="nav-badge">3<span class="visually-hidden"> unused images</span>' in link(html, "/images")
    assert "nav-badge" not in link(html, "/server")


def test_images_badge_singular_label(settings, tmp_path):
    result = CheckResult(CHECKED_AT, [], unused_images=UnusedSummary(count=1, size=1000))
    app = make_app(settings, tmp_path, result=result)
    with logged_in_client(app, Role.VIEWER) as c:
        html = c.get("/history").text
    assert '>1<span class="visually-hidden"> unused image</span>' in link(html, "/images")


def test_no_badges_when_signed_out(settings, tmp_path):
    app = server_app(settings, tmp_path, os_status())
    with TestClient(app, base_url="https://testserver") as c:
        r = c.get("/auth/login")
    assert r.status_code == 200
    assert "nav-badge" not in r.text


def test_containers_badge_counts_updates_waiting(settings, tmp_path, seeded):
    from app import skips as skips_mod
    from app.digest import update_count

    app = make_app(settings, tmp_path, result=seeded)
    expected = update_count(skips_mod.visible_result(seeded, app.state.skips)[0])
    assert expected > 0
    s = "" if expected == 1 else "s"
    with logged_in_client(app, Role.VIEWER) as c:
        html = c.get("/history").text
    assert (f'class="nav-badge nav-badge-update">{expected}<span class="visually-hidden">'
            f' container update{s} waiting</span>') in link(html, "/")
    assert f'{expected}<span class="visually-hidden"> container</span> update{s}' in html  # phone menu
    assert "nav-menu-dot" in html


def test_containers_badge_hidden_without_updates(settings, tmp_path):
    app = make_app(settings, tmp_path, result=CheckResult(CHECKED_AT, []))
    with logged_in_client(app, Role.VIEWER) as c:
        assert "nav-badge" not in link(c.get("/history").text, "/")
