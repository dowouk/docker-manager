"""GET /api/v1/summary: the update counts for the DOWO staff dashboard, behind DASHBOARD_TOKEN."""
import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError

from app import skips as skips_mod
from app.checker import CheckResult
from app.config import Settings
from app.digest import update_count
from app.osupdates import NOT_SUPPORTED, OsStatus
from app.sessions import COOKIE
from auth_helpers import assert_all_routes_guarded
from test_os_routes import os_status
from test_routes import CHECKED_AT, compose_file, make_app, seeded  # noqa: F401 – fixtures

URL = "/api/v1/summary"
TOKEN = "made-up-dashboard-token-of-32-chars-or-more"


@pytest.fixture
def ask(settings, tmp_path):
    def send(result=None, status=None, token=TOKEN, header=f"Bearer {TOKEN}", method="GET", path=URL):
        app = make_app(settings.model_copy(update={"dashboard_token": token}), tmp_path, result=result)
        if status is not None:
            app.state.store.set_meta("os_status", status.to_json())
        send.app = app
        with TestClient(app, base_url="https://testserver", follow_redirects=False) as c:
            return c.request(method, path, headers={"Authorization": header} if header else {})
    return send


def test_counts_what_the_menu_counts(ask, seeded):  # noqa: F811
    r = ask(seeded, os_status())
    expected = update_count(skips_mod.visible_result(seeded, ask.app.state.skips)[0])
    assert expected > 0
    assert r.status_code == 200
    assert r.json() == {"container_updates": expected, "os_updates": 2}
    assert r.headers["cache-control"] == "no-store"
    assert COOKIE not in r.cookies


def test_skipped_updates_are_left_out(ask, seeded, monkeypatch):  # noqa: F811
    monkeypatch.setattr(skips_mod, "visible_result", lambda result, skips: (CheckResult(CHECKED_AT, []), []))
    assert ask(seeded).json()["container_updates"] == 0


def test_a_failed_os_check_keeps_its_last_list(ask):
    r = ask(CheckResult(CHECKED_AT, []), os_status(error="dnf failed"))
    assert r.json() == {"container_updates": 0, "os_updates": 2}


@pytest.mark.parametrize("status", [
    None, OsStatus(CHECKED_AT, None, "Alpine", [], [], [], None, error=NOT_SUPPORTED)])
def test_os_updates_are_null_when_not_known(ask, status):
    assert ask(CheckResult(CHECKED_AT, []), status).json() == {"container_updates": 0, "os_updates": None}


def test_no_check_yet_is_an_error_not_a_zero(ask):
    assert ask(None, os_status()).status_code == 503


@pytest.mark.parametrize("header", [None, "", "Bearer", "Bearer wrong", TOKEN, f"Basic {TOKEN}", "Bearer caf\xe9".encode("latin-1")])
def test_refused_without_the_token(ask, seeded, header):  # noqa: F811
    r = ask(seeded, header=header)
    assert r.status_code == 401
    assert "container_updates" not in r.text


@pytest.mark.parametrize("header", [None, "Bearer ", "Bearer None", f"Bearer {TOKEN}"])
def test_switched_off_without_a_token(ask, seeded, header):  # noqa: F811
    assert ask(seeded, token=None, header=header).status_code == 404


@pytest.mark.parametrize("path", ["/api/v1/summary/", "/api/v1/summary/x", "/api/v1/other", "/api/"])
def test_the_token_opens_nothing_else(ask, seeded, path):  # noqa: F811
    assert ask(seeded, path=path).status_code == 401


def test_every_other_route_is_still_guarded(settings, tmp_path):
    assert_all_routes_guarded(make_app(settings.model_copy(update={"dashboard_token": TOKEN}), tmp_path))


def test_the_token_setting(monkeypatch):
    monkeypatch.setenv("DASHBOARD_TOKEN", "")
    assert Settings(_env_file=None).dashboard_token is None
    monkeypatch.setenv("DASHBOARD_TOKEN", f" {TOKEN} ")
    settings = Settings(_env_file=None)
    assert settings.dashboard_token == TOKEN
    assert TOKEN not in repr(settings)
    monkeypatch.setenv("DASHBOARD_TOKEN", "too-short")
    with pytest.raises(ValidationError, match="at least 32") as error:
        Settings(_env_file=None)
    assert "too-short" not in str(error.value)


def test_saving_settings_neither_drops_nor_sets_the_token(settings, tmp_path):
    app = make_app(settings.model_copy(update={"dashboard_token": TOKEN}), tmp_path)
    service = app.state.settings_service
    app.state.store.save_settings({"server_name": "renamed", "dashboard_token": "y" * 40})
    assert service.effective().dashboard_token == TOKEN
