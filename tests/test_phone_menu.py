"""The phone menu: on narrow screens the links, theme and account sit behind one button."""
import re

from fastapi.testclient import TestClient

from app.checker import CheckResult
from app.images import UnusedSummary
from app.roles import Role
from auth_helpers import CSRF, logged_in_client, make_user
from test_os_routes import os_status, server_app
from test_routes import CHECKED_AT, make_app


def menu(html: str) -> str:
    found = re.search(r'<details class="nav-menu".*?</details>', html, re.S)
    assert found, "no phone menu on the page"
    return found.group(0)


def summary(html: str) -> str:
    return re.search(r"<summary.*?</summary>", menu(html), re.S).group(0)


def hrefs(block: str) -> list[str]:
    return re.findall(r'<a href="([^"]+)"', block)


def desktop_nav(html: str) -> str:
    return re.search(r'<nav class="site-nav".*?</nav>', html, re.S).group(0)


def phone_nav(html: str) -> str:
    return re.search(r"<nav .*?</nav>", menu(html), re.S).group(0)


def phone_link(html: str, href: str) -> str:
    return re.search(rf'<a href="{href}".*?</a>', phone_nav(html), re.S).group(0)


def test_viewer_menu_has_the_desktop_links_without_admin_ones(settings, tmp_path):
    app = server_app(settings, tmp_path)
    with logged_in_client(app, Role.VIEWER) as c:
        html = c.get("/history").text
    assert hrefs(phone_nav(html)) == hrefs(desktop_nav(html))
    assert hrefs(phone_nav(html)) == ["/", "/history", "/images", "/server", "/help"]  # Layout is off by default


def test_admin_menu_includes_users_and_settings(settings, tmp_path):
    app = server_app(settings, tmp_path)
    with logged_in_client(app, Role.ADMIN) as c:
        html = c.get("/users").text
    assert hrefs(phone_nav(html)) == hrefs(desktop_nav(html))
    assert "/users" in hrefs(phone_nav(html)) and "/settings" in hrefs(phone_nav(html))
    assert 'aria-current="page"' in phone_link(html, "/users")


def test_current_page_marked(settings, tmp_path):
    app = server_app(settings, tmp_path)
    with logged_in_client(app, Role.VIEWER) as c:
        html = c.get("/history").text
    assert 'aria-current="page"' in phone_link(html, "/history")
    assert 'aria-current' not in phone_link(html, "/")
    assert phone_nav(html).count('aria-current="page"') == 1


def test_theme_choice_has_three_buttons_with_current_pressed(settings, tmp_path):
    app = server_app(settings, tmp_path)
    with logged_in_client(app, Role.VIEWER) as c:
        html = c.get("/history").text
    form = re.search(r'<form method="post" action="/account/theme".*?</form>', menu(html), re.S).group(0)
    assert f'name="csrf_token" value="{CSRF}"' in form
    assert 'name="next" value="/history"' in form
    buttons = re.findall(r'<button[^>]*name="theme" value="(\w+)"[^>]*aria-pressed="(\w+)"', form)
    assert buttons == [("system", "true"), ("light", "false"), ("dark", "false")]


def test_theme_choice_marks_a_saved_theme(settings, tmp_path):
    app = server_app(settings, tmp_path)
    rec = make_user(app, Role.VIEWER)
    app.state.users.update(rec.id, theme="dark")
    with logged_in_client(app, Role.VIEWER) as c:
        html = c.get("/history").text
    pressed = re.findall(r'value="(\w+)"[^>]*aria-pressed="true"', menu(html))
    assert pressed == ["dark"]


def test_account_and_sign_out(settings, tmp_path):
    app = server_app(settings, tmp_path)
    with logged_in_client(app, Role.VIEWER) as c:
        html = c.get("/history").text
    panel = menu(html)
    assert "Test User" in panel and "test@example.com" in panel
    assert '<a href="/account"' in panel
    sign_out = re.search(r'<form method="post" action="/auth/logout".*?</form>', panel, re.S).group(0)
    assert f'name="csrf_token" value="{CSRF}"' in sign_out
    assert "Sign out" in sign_out


def test_dot_and_label_when_os_updates_wait(settings, tmp_path):
    app = server_app(settings, tmp_path, os_status())  # two updates
    with logged_in_client(app, Role.VIEWER) as c:
        html = c.get("/history").text
    assert 'aria-label="Menu – updates waiting"' in summary(html)
    assert 'class="nav-menu-dot"' in summary(html)
    assert '2<span class="visually-hidden"> OS</span> updates<span class="visually-hidden"> waiting</span>' \
        in phone_link(html, "/server")


def test_dot_and_words_when_images_unused(settings, tmp_path):
    result = CheckResult(CHECKED_AT, [], unused_images=UnusedSummary(count=1, size=1000))
    app = make_app(settings, tmp_path, result=result)
    with logged_in_client(app, Role.VIEWER) as c:
        html = c.get("/history").text
    assert 'aria-label="Menu – updates waiting"' in summary(html)
    assert '1 unused<span class="visually-hidden"> image</span>' in phone_link(html, "/images")


def test_singular_update_in_words(settings, tmp_path):
    app = server_app(settings, tmp_path, os_status(updates=os_status().updates[:1]))
    with logged_in_client(app, Role.VIEWER) as c:
        html = c.get("/history").text
    assert '1<span class="visually-hidden"> OS</span> update<span class="visually-hidden"> waiting</span>' \
        in phone_link(html, "/server")


def test_plain_label_and_no_dot_when_nothing_waits(settings, tmp_path):
    app = server_app(settings, tmp_path, os_status(updates=[]))
    with logged_in_client(app, Role.VIEWER) as c:
        html = c.get("/history").text
    assert 'aria-label="Menu"' in summary(html)
    assert "nav-menu-dot" not in summary(html)
    assert "menu-count" not in phone_nav(html)


def test_check_now_label_wrapped_on_home_and_server(settings, tmp_path):
    app = server_app(settings, tmp_path, os_status())
    with logged_in_client(app, Role.OPERATOR) as c:
        home = c.get("/").text
        server = c.get("/server").text
    for html in (home, server):
        assert '<span class="button-label">Check now</span>' in html


def test_no_menu_when_signed_out(settings, tmp_path):
    app = server_app(settings, tmp_path, os_status())
    with TestClient(app, base_url="https://testserver") as c:
        r = c.get("/auth/login")
    assert r.status_code == 200
    assert "nav-menu" not in r.text
