import os

import pytest
from starlette.staticfiles import StaticFiles
from fastapi import Depends, FastAPI, Form
from fastapi.testclient import TestClient

from app.auth import (
    User,
    csrf_token,
    current_user,
    require_role,
    setup_auth,
    verify_csrf,
    _is_public_path,
)
from app.keys import SecretBox
from app.roles import Role
from app.sessions import SessionStore
from app.users import UserStore
from app.store import Store
from auth_helpers import BARE_AUTH_ROUTES, CSRF, assert_all_routes_guarded, logged_in_client, make_user, set_session, sign_in

CALLS: list[str] = []


SIGNED_OUT = "/auth/login?msg=signed_out"


def make_app(settings, setup_open=lambda: False) -> FastAPI:
    app = FastAPI()
    store = Store(os.path.join(settings.data_dir, "dashboard.db"))
    app.state.users = UserStore(store, SecretBox(b"k" * 32))
    app.state.sessions = SessionStore(store)
    setup_auth(app, settings, app.state.sessions, setup_open)

    @app.get("/admin")
    def admin_page(user: User = Depends(require_role(Role.ADMIN))):
        return {"admin": user.email}

    @app.api_route("/healthz", methods=["GET", "HEAD"])
    def healthz():
        return {"status": "ok"}

    @app.get("/setup")
    def setup_page():
        return {"setup": True}

    @app.get("/")
    def index(user: User = Depends(current_user)):
        CALLS.append("index")
        return {"user": user.email, "csrf": "x"}

    @app.post("/check")
    def check():
        CALLS.append("check")
        return {"ok": True}

    @app.get("/jobs/{job_id}/stream")
    def stream(job_id: str):
        CALLS.append("stream")
        return {"ok": True}

    @app.post("/act", dependencies=[Depends(verify_csrf)])
    def act(thing: str = Form("")):
        CALLS.append("act")
        return {"ok": True, "thing": thing}

    return app


@pytest.fixture(autouse=True)
def _clear_calls():
    CALLS.clear()


@pytest.fixture
def client_app(settings):
    app = make_app(settings)
    with TestClient(app, base_url="https://testserver", follow_redirects=False) as c:
        yield c


@pytest.fixture
def logged_in_client_(settings):
    app = make_app(settings)
    with logged_in_client(app, follow_redirects=False) as c:
        yield c


# ---- guard ----

def test_every_route_requires_auth(settings):
    assert_all_routes_guarded(make_app(settings), BARE_AUTH_ROUTES)
    assert CALLS == []


def test_unauthenticated_request_never_reaches_handler(client_app):
    for method, path in [("GET", "/"), ("POST", "/check"), ("POST", "/act")]:
        client_app.request(method, path, headers={"Accept": "text/html"})
    assert CALLS == []


def test_html_get_redirects_to_login(client_app):
    r = client_app.get("/", headers={"Accept": "text/html,application/xhtml+xml"})
    assert r.status_code == 302 and r.headers["location"] == "/auth/login"


def test_non_html_gets_401_json(client_app):
    r = client_app.get("/", headers={"Accept": "application/json"})
    assert r.status_code == 401 and r.json() == {"detail": "Not signed in"}
    r = client_app.post("/check", headers={"Accept": "*/*"})
    assert r.status_code == 401 and r.json() == {"detail": "Not signed in"}


def test_html_form_post_redirects_to_login_with_expired_note(client_app):
    r = client_app.post("/check", headers={"Accept": "text/html,application/xhtml+xml"})
    assert r.status_code == 303 and r.headers["location"] == "/auth/login?msg=expired"


def test_html_get_has_no_expired_note(client_app):
    r = client_app.get("/", headers={"Accept": "text/html"})
    assert r.status_code == 302 and r.headers["location"] == "/auth/login"


def test_sse_without_session_is_401(client_app):
    r = client_app.get("/jobs/1/stream", headers={"Accept": "text/event-stream"})
    assert r.status_code == 401
    assert CALLS == []


@pytest.mark.parametrize(
    "path",
    ["/authx", "/auth", "//auth/login", "/auth/../", "/auth/../check", "/static/../check",
     "/%2e%2e/check", "/auth/%2e%2e/check", "/auth/..%2fcheck", "/auth\\..\\check",
     "/Auth/login", "/staticx/a", "/branding/../check"],
)
def test_auth_prefix_tricks_do_not_bypass(client_app, path):
    r = client_app.post(path, headers={"Accept": "application/json"})
    assert r.status_code in (401, 404, 405)
    assert CALLS == []
    assert r.status_code != 200


@pytest.mark.parametrize("path", ["/authx", "//auth/login", "/auth/../check", "/static/../check",
                                  "/auth/%2e%2e/check", "/branding/../check"])
def test_tricks_are_guarded_with_401(client_app, path):
    r = client_app.get(path, headers={"Accept": "application/json"})
    assert r.status_code == 401


def test_logged_in_reaches_handler(logged_in_client_):
    r = logged_in_client_.get("/")
    assert r.status_code == 200 and r.json()["user"] == "test@example.com"


def test_unknown_session_token_rejected(settings):
    app = make_app(settings)
    with TestClient(app, base_url="https://testserver", follow_redirects=False) as c:
        c.cookies.set("session", "not-a-real-token", domain="testserver.local", path="/")
        assert c.get("/", headers={"Accept": "application/json"}).status_code == 401
    assert CALLS == []


def test_old_signed_cookie_redirects_to_login(settings):
    app = make_app(settings)
    old = "eyJ1c2VyIjogeyJlbWFpbCI6ICJhQGV4YW1wbGUuY29tIn19.aBcDeF.xYz123-signature"
    with TestClient(app, base_url="https://testserver", follow_redirects=False) as c:
        c.cookies.set("session", old, domain="testserver.local", path="/")
        r = c.get("/", headers={"Accept": "text/html"})
    assert r.status_code == 302 and r.headers["location"] == "/auth/login"
    assert CALLS == []


def test_session_without_user_rejected(settings):
    app = make_app(settings)
    with TestClient(app, base_url="https://testserver", follow_redirects=False) as c:
        set_session(c, app, {"csrf": CSRF})
        assert c.get("/", headers={"Accept": "application/json"}).status_code == 401


# ---- user loaded on every request ----

HTML = {"Accept": "text/html"}


def _session_rows(app) -> int:
    return app.state.sessions._store._db.execute("SELECT COUNT(*) FROM sessions").fetchone()[0]


def test_disabled_user_is_signed_out_on_next_request(settings):
    app = make_app(settings)
    with TestClient(app, base_url="https://testserver", follow_redirects=False) as c:
        rec = sign_in(c, app, Role.VIEWER)
        assert c.get("/").status_code == 200
        app.state.users.update(rec.id, disabled=True)
        # disabling normally ends sessions; a session that survives anyway must be refused
        set_session(c, app, {"user_id": rec.id, "csrf": CSRF})
        before = _session_rows(app)
        r = c.get("/", headers=HTML)
        assert r.status_code == 302 and r.headers["location"] == "/auth/login"
        assert _session_rows(app) < before
        assert app.state.sessions.load(c.cookies.get("session") or "x") is None
        assert "max-age=0" in r.headers["set-cookie"].lower()
    assert CALLS == ["index"]


def test_role_change_applies_without_signing_in_again(settings):
    app = make_app(settings)
    with TestClient(app, base_url="https://testserver", follow_redirects=False) as c:
        rec = sign_in(c, app, Role.ADMIN)
        make_user(app, Role.VIEWER)
        assert c.get("/admin", headers=HTML).status_code == 403
        r = c.get("/admin", headers=HTML)
        assert "You don't have permission to do that" in r.text
        assert c.get("/admin", headers={"Accept": "application/json"}).json() == {
            "detail": "You don't have permission to do that"}
        make_user(app, Role.ADMIN)
        assert c.get("/admin").json() == {"admin": "test@example.com"}
        assert rec.id == app.state.users.by_email("local", "test@example.com").id


def test_deleted_user_is_signed_out(settings):
    app = make_app(settings)
    with TestClient(app, base_url="https://testserver", follow_redirects=False) as c:
        make_user(app, Role.ADMIN, email="boss@example.com")  # keep an admin around
        rec = sign_in(c, app, Role.VIEWER)
        app.state.users.delete(rec.id)
        set_session(c, app, {"user_id": rec.id, "csrf": CSRF})  # a stale session survives
        r = c.get("/", headers=HTML)
        assert r.status_code == 302 and r.headers["location"] == "/auth/login"


def test_pending_user_only_reaches_pending_page(settings):
    app = make_app(settings)
    with TestClient(app, base_url="https://testserver", follow_redirects=False) as c:
        sign_in(c, app, Role.PENDING)
        r = c.get("/", headers=HTML)
        assert r.status_code == 302 and r.headers["location"] == "/pending"
        assert c.get("/", headers={"Accept": "application/json"}).status_code == 403
        r = c.get("/pending")
        assert r.status_code == 200
        assert "Your account is waiting for an Admin to approve it" in r.text
        assert 'action="/auth/logout"' in r.text and CSRF in r.text
        assert c.get("/auth/signed-out").headers["location"] == SIGNED_OUT
    assert CALLS == []


def test_pending_user_html_form_post_redirects_to_pending(settings):
    app = make_app(settings)
    with TestClient(app, base_url="https://testserver", follow_redirects=False) as c:
        sign_in(c, app, Role.PENDING)
        r = c.post("/check", headers=HTML)
        assert r.status_code == 303 and r.headers["location"] == "/pending"


def test_active_user_is_sent_away_from_pending(settings):
    app = make_app(settings)
    with TestClient(app, base_url="https://testserver", follow_redirects=False) as c:
        sign_in(c, app, Role.VIEWER)
        assert c.get("/pending").headers["location"] == "/"


def test_setup_path_only_public_while_setup_open(settings):
    closed = make_app(settings)
    with TestClient(closed, base_url="https://testserver", follow_redirects=False) as c:
        assert c.get("/setup", headers=HTML).headers["location"] == "/auth/login"
        assert c.get("/healthz").json() == {"status": "ok"}
    app = make_app(settings, setup_open=lambda: True)
    with TestClient(app, base_url="https://testserver", follow_redirects=False) as c:
        assert c.get("/setup").json() == {"setup": True}
        assert c.get("/healthz").json() == {"status": "ok"}  # public in either state
        r = c.get("/", headers=HTML)
        assert r.status_code == 302 and r.headers["location"] == "/setup"
        assert c.post("/check").status_code == 401
        assert c.get("/auth/signed-out").headers["location"] == SIGNED_OUT
    assert CALLS == []


def test_session_with_user_id_has_it_in_the_column(settings):
    app = make_app(settings)
    with TestClient(app, base_url="https://testserver") as c:
        rec = sign_in(c, app, Role.VIEWER)
    store = app.state.sessions._store
    assert store._db.execute("SELECT user_id FROM sessions").fetchone()[0] == rec.id


def test_anonymous_session_survives_guard_refusal(settings):
    app = make_app(settings)
    with TestClient(app, base_url="https://testserver", follow_redirects=False) as c:
        set_session(c, app, {"oauth_state": "abc", "csrf": CSRF})
        token = c.cookies["session"]
        r = c.get("/", headers=HTML)
        assert r.status_code == 302 and r.headers["location"] == "/auth/login"
        assert "set-cookie" not in r.headers
        assert app.state.sessions.load(token) == {"oauth_state": "abc", "csrf": CSRF}
        assert c.get("/", headers={"Accept": "application/json"}).status_code == 401
        assert app.state.sessions.load(token) is not None


def test_users_lookup_failure_fails_closed(settings):
    app = make_app(settings)
    with TestClient(app, base_url="https://testserver", follow_redirects=False,
                    raise_server_exceptions=False) as c:
        sign_in(c, app, Role.ADMIN)

        def boom(_id):
            raise RuntimeError("db down")

        app.state.users.get = boom
        r = c.get("/", headers=HTML)
        assert r.status_code in (500, 401)
    assert CALLS == []


def _ws_closes_1008(app, c):
    from starlette.testclient import WebSocketDisconnect

    app.add_api_websocket_route("/ws", lambda ws: None)
    with pytest.raises(WebSocketDisconnect) as exc:
        with c.websocket_connect("/ws"):
            pass
    return exc.value.code == 1008


def test_websocket_refused_for_pending_and_stale_user(settings):
    app = make_app(settings)
    with TestClient(app, base_url="https://testserver") as c:
        sign_in(c, app, Role.PENDING)
        assert _ws_closes_1008(app, c)
    with TestClient(app, base_url="https://testserver") as c:
        set_session(c, app, {"user_id": 9999, "csrf": CSRF})
        assert _ws_closes_1008(app, c)


@pytest.mark.parametrize("path", ["/setupx", "/setup/../x", "/setup/%2e%2e/x"])
def test_setup_lookalike_paths_not_public_while_open(settings, path):
    app = make_app(settings, setup_open=lambda: True)
    with TestClient(app, base_url="https://testserver", follow_redirects=False) as c:
        r = c.get(path, headers=HTML)
        assert r.status_code in (302, 401, 404)
        if r.status_code == 302:
            assert r.headers["location"] in ("/setup", "/auth/login")
    assert CALLS == []


# ---- CSRF ----

def test_post_without_csrf_is_403(logged_in_client_):
    r = logged_in_client_.post("/act", data={"thing": "a"})
    assert r.status_code == 403 and CALLS == []


def test_post_with_wrong_csrf_is_403(logged_in_client_):
    assert logged_in_client_.post("/act", data={"csrf_token": "nope"}).status_code == 403
    assert logged_in_client_.post("/act", headers={"X-CSRF-Token": "nope"}).status_code == 403
    assert CALLS == []


def test_post_with_csrf_form_field_ok(logged_in_client_):
    r = logged_in_client_.post("/act", data={"csrf_token": CSRF, "thing": "a"})
    assert r.status_code == 200 and r.json()["thing"] == "a"


def test_post_with_csrf_header_ok(logged_in_client_):
    r = logged_in_client_.post("/act", headers={"X-CSRF-Token": CSRF})
    assert r.status_code == 200


def test_csrf_token_stored_in_session(settings):
    app = FastAPI()
    store = Store(os.path.join(settings.data_dir, "dashboard.db"))
    app.state.users = UserStore(store, SecretBox(b"k" * 32))
    app.state.sessions = SessionStore(store)
    setup_auth(app, settings, app.state.sessions)

    from starlette.requests import Request

    @app.get("/t")
    def t(request: Request):
        return {"a": csrf_token(request), "b": csrf_token(request)}

    with logged_in_client(app) as c:
        body = c.get("/t").json()
        assert body["a"] == body["b"] == CSRF


# ---- logout ----


def test_logout_is_post_with_csrf(logged_in_client_):
    c = logged_in_client_
    # GET must not log out
    assert c.get("/auth/logout").status_code == 405
    assert c.get("/").status_code == 200
    # POST without CSRF must not log out
    assert c.post("/auth/logout").status_code == 403
    assert c.get("/").status_code == 200
    r = c.post("/auth/logout", data={"csrf_token": CSRF})
    assert r.status_code == 303 and r.headers["location"] == SIGNED_OUT
    # The old address (bookmarks, links in older pages) goes to the same place.
    old = c.get("/auth/signed-out")
    assert old.status_code == 303 and old.headers["location"] == SIGNED_OUT
    assert c.get("/", headers={"Accept": "application/json"}).status_code == 401


def test_helper_handles_static_mount(settings, tmp_path):
    (tmp_path / "a.txt").write_text("hi")
    app = make_app(settings)
    app.mount("/static", StaticFiles(directory=tmp_path), name="static")
    assert_all_routes_guarded(app, BARE_AUTH_ROUTES)
    with TestClient(app, base_url="https://testserver") as c:
        assert c.get("/static/a.txt").status_code == 200


def test_helper_flags_unexpected_auth_route(settings):
    app = make_app(settings)

    @app.get("/auth/debug")
    def debug():
        return {}

    with pytest.raises(AssertionError, match="unexpected /auth routes"):
        assert_all_routes_guarded(app, BARE_AUTH_ROUTES)


def test_helper_covers_guarded_websocket_route(settings):
    from fastapi import WebSocket
    app = make_app(settings)

    @app.websocket("/ws")
    async def ws(websocket: WebSocket):
        await websocket.accept()

    assert_all_routes_guarded(app, BARE_AUTH_ROUTES)  # guarded: must pass


def test_helper_fails_on_unguarded_http_route():
    app = FastAPI(openapi_url=None, docs_url=None, redoc_url=None)  # no setup_auth

    @app.get("/open")
    def open_route():
        return {}

    with pytest.raises(AssertionError, match="returned 200"):
        assert_all_routes_guarded(app, BARE_AUTH_ROUTES)


def test_helper_fails_on_unguarded_websocket():
    from fastapi import WebSocket
    app = FastAPI(openapi_url=None, docs_url=None, redoc_url=None)

    @app.websocket("/ws")
    async def ws(websocket: WebSocket):
        await websocket.accept()
        await websocket.close()

    with pytest.raises(AssertionError, match="accepted an unauthenticated"):
        assert_all_routes_guarded(app, BARE_AUTH_ROUTES)


def test_helper_rejects_plain_route_under_static(settings):
    app = make_app(settings)

    @app.get("/static/admin")
    def admin():
        return {}

    with pytest.raises(AssertionError, match="not a StaticFiles mount"):
        assert_all_routes_guarded(app, BARE_AUTH_ROUTES)




HTML = {"Accept": "text/html,application/xhtml+xml"}


def test_stale_logout_form_goes_to_sign_in_page(client_app):
    r = client_app.post("/auth/logout", data={"csrf_token": "old"}, headers=HTML)
    assert r.status_code == 303 and r.headers["location"] == "/auth/login?msg=expired"


def test_stale_logout_with_json_accept_stays_403_json(client_app):
    r = client_app.post("/auth/logout", headers={"Accept": "*/*"})
    assert r.status_code == 403 and r.json() == {"detail": "Invalid or missing CSRF token"}


def test_wrong_token_for_signed_in_html_form_is_html_403(logged_in_client_):
    r = logged_in_client_.post("/act", data={"csrf_token": "wrong"}, headers=HTML)
    assert r.status_code == 403
    assert r.headers["content-type"].startswith("text/html")
    assert "That form had expired - go back, reload the page and try again." in r.text
    assert CALLS == []


def test_wrong_token_for_signed_in_fetch_stays_json(logged_in_client_):
    r = logged_in_client_.post("/act", headers={"Accept": "*/*", "X-CSRF-Token": "wrong"})
    assert r.status_code == 403 and r.json() == {"detail": "Invalid or missing CSRF token"}


def test_viewer_html_post_to_role_route_gets_html_403(settings):
    app = make_app(settings)

    @app.post("/admin-act")
    def admin_act(user: User = Depends(require_role(Role.ADMIN))):
        return {"ok": True}

    with logged_in_client(app, Role.VIEWER, follow_redirects=False) as c:
        r = c.post("/admin-act", headers=HTML)
        assert r.status_code == 403 and r.headers["content-type"].startswith("text/html")
        r = c.post("/admin-act", headers={"Accept": "*/*"})
        assert r.status_code == 403 and r.json()["detail"] == "You don't have permission to do that"


@pytest.mark.parametrize("path", ["/branding/../check", "/branding/..\\check"])
def test_branding_dot_segments_are_not_public(path):
    assert _is_public_path(path) is False
