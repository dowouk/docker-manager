"""Logo and favicon uploads: the Settings forms, the public files and the favicon links."""
import html
import os

import pytest
from fastapi.testclient import TestClient

from app.roles import Role
from auth_helpers import CSRF, logged_in_client
from test_branding import ICO, SVG, png
from test_routes import make_app

SECURITY_HEADERS = {
    "x-content-type-options": "nosniff",
    "content-security-policy": "default-src 'none'; style-src 'unsafe-inline'; sandbox",
}


@pytest.fixture
def app(settings, tmp_path):
    app = make_app(settings, tmp_path)
    yield app
    app.state.store.close()


@pytest.fixture
def admin(app):
    with logged_in_client(app, follow_redirects=False) as c:
        yield c


@pytest.fixture
def anon(app):
    with TestClient(app, base_url="https://testserver", follow_redirects=False) as c:
        yield c


def upload(client, which, data, filename="x.png", csrf=CSRF):
    form = {"csrf_token": csrf} if csrf else {}
    return client.post(f"/settings/branding/{which}", data=form,
                       files={"file": (filename, data, "application/octet-stream")})


def test_admin_uploads_logo_and_anyone_can_fetch_it(admin, anon, app):
    r = upload(admin, "logo", png(200, 50))
    assert r.status_code == 303
    assert r.headers["location"] == "/settings?msg=logo_saved#branding"
    r = anon.get("/branding/logo")
    assert r.status_code == 200
    assert r.headers["content-type"] == "image/png"
    assert r.content == png(200, 50)
    for name, value in SECURITY_HEADERS.items():
        assert r.headers[name] == value
    assert r.headers["cache-control"] == "no-cache"
    etag = r.headers["etag"]
    assert etag
    again = anon.get("/branding/logo", headers={"If-None-Match": etag})
    assert again.status_code == 304 and again.content == b""
    for name, value in SECURITY_HEADERS.items():
        assert again.headers[name] == value
    assert again.headers["etag"] == etag
    assert any(row.summary == "Branding: logo replaced" for row in app.state.store.list_audit())


def test_svg_is_served_as_svg_with_the_sandbox(admin, anon):
    assert upload(admin, "logo", SVG, "x.svg").status_code == 303
    r = anon.get("/branding/logo")
    assert r.headers["content-type"].startswith("image/svg+xml")
    assert r.headers["content-security-policy"] == SECURITY_HEADERS["content-security-policy"]


def test_nothing_uploaded_is_404(anon):
    r = anon.get("/branding/logo")
    assert r.status_code == 404
    assert r.headers["x-content-type-options"] == "nosniff"
    assert r.headers["content-security-policy"] == SECURITY_HEADERS["content-security-policy"]
    assert anon.get("/branding/favicon").status_code == 404


def test_file_deleted_by_hand_is_404_not_500(admin, anon, settings):
    upload(admin, "logo", png())
    os.remove(os.path.join(settings.data_dir, "branding", "logo.png"))
    assert anon.get("/branding/logo").status_code == 404
    assert admin.get("/settings").status_code == 200


@pytest.mark.parametrize("role", [Role.VIEWER, Role.OPERATOR])
def test_only_admins_upload(app, role):
    with logged_in_client(app, role, follow_redirects=False) as c:
        assert upload(c, "logo", png()).status_code == 403
        assert upload(c, "favicon", png()).status_code == 403
        assert c.post("/settings/branding/logo/reset", data={"csrf_token": CSRF}).status_code == 403
        assert c.post("/settings/branding/favicon/reset", data={"csrf_token": CSRF}).status_code == 403


def test_upload_needs_csrf(admin, anon):
    assert upload(admin, "logo", png(), csrf=None).status_code == 403
    assert upload(admin, "logo", png(), csrf="wrong").status_code == 403
    assert admin.post("/settings/branding/logo/reset").status_code == 403
    assert anon.get("/branding/logo").status_code == 404


def test_rejected_upload_shows_message_in_branding_card(admin, anon):
    upload(admin, "logo", png())
    r = upload(admin, "logo", b'<svg xmlns="http://www.w3.org/2000/svg"><script/></svg>', "x.svg")
    assert r.status_code == 400
    text = html.unescape(r.text)
    card = text[text.index('id="branding"'):]
    card = card[:card.index("</section>")]
    assert "That SVG can't be used" in card
    assert anon.get("/branding/logo").content == png()  # the old one is still there


def test_missing_or_empty_file_part_says_choose_a_file(admin):
    r = admin.post("/settings/branding/favicon", data={"csrf_token": CSRF})
    assert r.status_code == 400 and "Choose a file" in r.text
    r = upload(admin, "favicon", b"", "")
    assert r.status_code == 400 and "Choose a file" in r.text


def test_oversize_upload_message(admin):
    r = upload(admin, "favicon", png(pad=300 * 1024))
    assert r.status_code == 400
    assert "That file is too big - the limit is 256 KB" in r.text


def test_reset_removes_logo(admin, anon, app):
    upload(admin, "logo", png())
    r = admin.post("/settings/branding/logo/reset", data={"csrf_token": CSRF})
    assert r.status_code == 303 and r.headers["location"] == "/settings?msg=logo_reset#branding"
    assert anon.get("/branding/logo").status_code == 404
    assert any(row.summary == "Branding: logo reset" for row in app.state.store.list_audit())


def test_settings_card_shows_upload_forms_and_preview(admin):
    html_ = admin.get("/settings").text
    assert 'action="/settings/branding/logo"' in html_
    assert 'action="/settings/branding/favicon"' in html_
    assert html_.count('enctype="multipart/form-data"') == 2
    assert 'action="/settings/branding/logo/reset"' not in html_
    assert 'action="/settings/branding/favicon/reset"' not in html_
    upload(admin, "logo", png())
    upload(admin, "favicon", png())
    html_ = admin.get("/settings").text
    assert 'action="/settings/branding/logo/reset"' in html_
    assert 'action="/settings/branding/favicon/reset"' in html_
    assert 'src="/branding/logo?v=' in html_


def test_favicon_links_follow_the_upload(admin, anon, app):
    def pages():
        return admin.get("/").text, anon.get("/auth/login").text

    for page in pages():
        assert 'href="/static/favicon.ico"' in page
        assert 'sizes="16x16 32x32 48x48"' in page
        assert 'href="/static/icon-180.png"' in page
        assert "/branding/favicon" not in page
    r = upload(admin, "favicon", png())
    assert r.headers["location"] == "/settings?msg=favicon_saved#branding"
    for page in pages():
        assert 'href="/branding/favicon?v=' in page
        assert "/static/favicon.ico" not in page
        assert 'rel="apple-touch-icon" href="/branding/favicon?v=' in page
    assert anon.get("/branding/favicon").headers["content-type"] == "image/png"
    r = admin.post("/settings/branding/favicon/reset", data={"csrf_token": CSRF})
    assert r.headers["location"] == "/settings?msg=favicon_reset#branding"
    for page in pages():
        assert "/static/favicon.ico" in page
        assert "/branding/favicon" not in page
    summaries = [row.summary for row in app.state.store.list_audit()]
    assert "Branding: favicon replaced" in summaries and "Branding: favicon reset" in summaries


def test_ico_favicon_has_no_apple_touch_icon(admin, anon):
    upload(admin, "favicon", ICO, "x.ico")
    page = anon.get("/auth/login").text
    assert 'type="image/x-icon"' in page
    assert "apple-touch-icon" not in page


def test_upload_controls_are_styled_buttons(admin):
    page = admin.get("/settings").text
    logo = page[page.index('action="/settings/branding/logo"'):page.index('id="favicon-title"')]
    # the native file box is hidden behind a project-styled "Choose file" button
    assert '<label class="button button-quiet upload-choose" for="f-logo-file">Choose file</label>' in logo
    assert 'class="visually-hidden upload-input"' in logo
    assert 'class="upload-name" data-upload-name="f-logo-file">No file chosen</span>' in logo
    # the default logo is previewed when nothing is uploaded
    assert '<img src="/static/logo.svg"' in page


def test_reset_sits_beside_upload_once_something_is_uploaded(admin):
    upload(admin, "logo", png(200, 50))
    page = admin.get("/settings").text
    logo = page[page.index('action="/settings/branding/logo"'):page.index('id="favicon-title"')]
    actions = logo[logo.index('class="card-actions"'):]
    assert 'formaction="/settings/branding/logo/reset"' in actions
    assert actions.index("Upload logo") < actions.index("Use the default logo")
    r = admin.post("/settings/branding/logo/reset", data={"csrf_token": CSRF},
                   files={"file": ("", b"", "application/octet-stream")})
    assert r.status_code == 303 and r.headers["location"] == "/settings?msg=logo_reset#branding"


def test_signed_in_pages_carry_the_button_colours(admin):
    html_ = admin.get("/history").text
    assert "<style>body{--accent:#b04ad8;" in html_
