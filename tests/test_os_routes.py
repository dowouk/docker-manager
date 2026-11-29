"""OS update jobs across a dashboard restart, and the Server page."""
import asyncio
import time
from datetime import datetime, timezone

import httpx
import pytest
from fastapi.testclient import TestClient

from app import hostexec, osupdates
from app.jobs import BUSY_MESSAGE, JobRunner
from app.main import JOB_KIND_LABELS, create_app
from app.osupdates import NOT_SUPPORTED, OsStatus, Package
from app.roles import Role
from app.store import Store
from auth_helpers import CSRF, assert_all_routes_guarded, logged_in_client
from test_routes import FakeRunner, StubDocker, make_app

REATTACH_FAILED = (
    "The dashboard restarted and couldn't follow the job on the server again – check the server"
)


class SweepingContainers:
    """Containers stub that also records the start-up sweep of exited helpers."""

    def __init__(self, exited=()):
        self.exited = list(exited)
        self.sweeps = []

    def list(self, all=False, filters=None):
        if filters is not None:
            self.sweeps.append(filters)
            return self.exited
        return []


class Exited:
    def __init__(self):
        self.removed = False

    def remove(self, **kw):
        self.removed = True


def build(settings, tmp_path, *kinds, docker_client=None):
    store = Store(str(tmp_path / "data" / "dashboard.db"))
    ids = [store.create_job(kind, "server", "admin@example.com") for kind in kinds]
    store.append_log(ids[0], "Get:1 http://deb.debian.org bookworm InRelease\n")
    app = create_app(
        settings,
        docker_client=docker_client or StubDocker(),
        http=httpx.AsyncClient(transport=httpx.MockTransport(lambda r: httpx.Response(404))),
        store=store,
        runner=JobRunner(store),
        start_scheduler=False,
    )
    return app, store, ids


def wait_finished(store, job_id):
    for _ in range(200):
        job = store.get_job(job_id)
        if job.status != "running":
            return job
        time.sleep(0.02)
    raise AssertionError("job still running")


@pytest.fixture
def follow(monkeypatch):
    calls = []

    async def fake_follow_unit(ctx, client, image, job_id, timeout=3600):
        calls.append((image, job_id))
        ctx.log("Setting up docker-ce (5:27.4.0)\n")
        return 0

    monkeypatch.setattr(hostexec, "follow_unit", fake_follow_unit)
    monkeypatch.setattr(hostexec, "own_image", lambda client: "sha256:x")
    return calls


def test_startup_reattaches_running_os_job(settings, tmp_path, follow):
    app, store, (job_id,) = build(settings, tmp_path, "os_upgrade")
    assert store.get_job(job_id).status == "running"  # not marked interrupted
    with TestClient(app):
        job = wait_finished(store, job_id)
    assert job.status == "succeeded"
    assert "following the job on the server again" in job.log
    assert "Setting up docker-ce" in job.log
    assert "Interrupted" not in job.log
    assert follow == [("sha256:x", job_id)]
    assert len(store.list_jobs()) == 1


def test_startup_reattach_reports_the_units_failure(settings, tmp_path, monkeypatch):
    async def fake_follow_unit(ctx, client, image, job_id, timeout=3600):
        return 100

    monkeypatch.setattr(hostexec, "follow_unit", fake_follow_unit)
    monkeypatch.setattr(hostexec, "own_image", lambda client: "sha256:x")
    app, store, (job_id,) = build(settings, tmp_path, "os_upgrade")
    with TestClient(app):
        job = wait_finished(store, job_id)
    assert job.status == "failed"
    assert "exit code 100" in job.log


def test_startup_reattach_tells_the_channels(settings, tmp_path, follow):
    app, store, (job_id,) = build(settings, tmp_path, "os_upgrade")
    seen = []
    app.state.notifier.job_finished = lambda *a: seen.append(a)
    with TestClient(app):
        wait_finished(store, job_id)
        for _ in range(200):
            if seen:
                break
            time.sleep(0.02)
    assert seen == [("os_upgrade", "server", "succeeded", "admin@example.com", job_id)]


def test_startup_without_own_image_fails_the_row(settings, tmp_path, monkeypatch):
    def no_image(client):
        raise hostexec.HostExecError("The dashboard couldn't find its own container")

    monkeypatch.setattr(hostexec, "own_image", no_image)
    app, store, (job_id,) = build(settings, tmp_path, "os_autoremove")
    with TestClient(app):
        job = wait_finished(store, job_id)
    assert job.status == "failed"
    assert REATTACH_FAILED in job.log
    assert not app.state.runner.busy


def test_startup_resumes_only_the_first_running_os_job(settings, tmp_path, follow):
    app, store, (first, second) = build(settings, tmp_path, "os_upgrade", "os_autoremove")
    with TestClient(app):
        assert wait_finished(store, first).status == "succeeded"
        other = store.get_job(second)
    assert other.status == "failed"
    assert REATTACH_FAILED in other.log
    assert [job_id for _, job_id in follow] == [first]


def test_startup_leaves_other_kinds_interrupted(settings, tmp_path, follow):
    app, store, (job_id,) = build(settings, tmp_path, "build")
    with TestClient(app):
        pass
    job = store.get_job(job_id)
    assert job.status == "failed" and "Interrupted" in job.log
    assert follow == []


def test_startup_removes_exited_host_exec_helpers(settings, tmp_path, follow):
    leftover = Exited()
    client = StubDocker()
    client.containers = SweepingContainers([leftover])
    app, store, (job_id,) = build(settings, tmp_path, "os_upgrade", docker_client=client)
    with TestClient(app):
        wait_finished(store, job_id)
    assert client.containers.sweeps[0] == {
        "label": ["docker-manager.helper=host-exec"], "status": "exited"}
    assert leftover.removed


def test_startup_survives_a_failing_reattach(settings, tmp_path, monkeypatch):
    app, store, (job_id,) = build(settings, tmp_path, "os_upgrade")

    def broken(kinds):
        raise RuntimeError("database is locked")

    monkeypatch.setattr(store, "running_jobs", broken)
    with TestClient(app) as c:
        assert c.get("/healthz").status_code == 200


# --- The Server page ------------------------------------------------------------------

CHECKED = datetime(2026, 11, 29, 9, 30, tzinfo=timezone.utc)


def os_status(manager="dnf", **kw):
    fields = dict(
        checked_at=CHECKED, manager=manager, os_name="Rocky Linux 9.5",
        updates=[Package("openssl-libs", "3.0.7-27.el9", "3.0.7-29.el9", "baseos"),
                 Package("docker-ce", "27.3.1", "27.4.0", "docker-ce-stable")],
        autoremove=[Package("libfoo-old", "1.2", None, None)],
        old_kernels=[Package("kernel-core", "5.14.0-427.el9", None, None)] if manager == "dnf" else [],
        reboot_needed=False,
    )
    fields.update(kw)
    return OsStatus(**fields)


def server_app(settings, tmp_path, status=None, runner=None):
    app = make_app(settings, tmp_path, runner=runner)
    if status is not None:
        app.state.store.set_meta("os_status", status.to_json())
    return app


@pytest.fixture
def own(monkeypatch):
    monkeypatch.setattr(hostexec, "own_image", lambda client: "sha256:own")


def test_server_page_lists_updates_for_viewer(settings, tmp_path):
    app = server_app(settings, tmp_path, os_status())
    with logged_in_client(app, Role.VIEWER) as c:
        r = c.get("/server")
    assert r.status_code == 200
    html = r.text
    assert "Rocky Linux 9.5" in html and "dnf" in html
    assert "openssl-libs" in html and "3.0.7-29.el9" in html and "docker-ce-stable" in html
    assert "Updates waiting (2)" in html
    assert "libfoo-old" in html and "kernel-core" in html
    assert "Install updates" not in html and "/server/os_upgrade" not in html
    assert "/server/check" not in html  # Check now is for Operators
    assert 'href="/server" aria-current="page"' in html


def test_server_page_admin_sees_buttons_dnf(settings, tmp_path):
    app = server_app(settings, tmp_path, os_status())
    with logged_in_client(app, Role.ADMIN) as c:
        html = c.get("/server").text
    for action, button in (("os_upgrade", "Install updates"), ("os_autoremove", "Autoremove"),
                           ("os_oldkernels", "Remove old kernels")):
        assert f'action="/server/{action}"' in html and button in html
    assert ('data-confirm="Install 2 updates on the server?" data-confirm-detail="Docker may '
            'restart if it is one of them – the dashboard will pick the job up again."') in html
    assert "Old kernels (1)" in html and "Autoremove (1)" in html
    assert 'action="/server/check"' in html and 'id="confirm-dialog"' in html


def test_server_page_apt_has_no_old_kernels_button(settings, tmp_path):
    app = server_app(settings, tmp_path, os_status("apt", os_name="Debian GNU/Linux 12"))
    with logged_in_client(app, Role.ADMIN) as c:
        html = c.get("/server").text
    assert 'action="/server/os_upgrade"' in html
    assert "Old kernels" not in html and "/server/os_oldkernels" not in html


def test_server_page_empty_lists(settings, tmp_path):
    app = server_app(settings, tmp_path, os_status(updates=[], autoremove=[], old_kernels=[]))
    with logged_in_client(app, Role.ADMIN) as c:
        html = c.get("/server").text
    assert "Everything is up to date." in html and "Nothing to remove." in html
    assert "/server/os_upgrade" not in html


def test_server_page_reboot_notice(settings, tmp_path):
    app = server_app(settings, tmp_path, os_status(reboot_needed=True))
    with logged_in_client(app, Role.VIEWER) as c:
        html = c.get("/server").text
    assert ("The server needs a reboot to finish installing updates – reboot it by hand "
            "when it suits you.") in html


def test_server_page_shows_error_and_raw_output(settings, tmp_path):
    app = server_app(settings, tmp_path, os_status(error=osupdates.BUSY, raw="E: Could not get lock"))
    with logged_in_client(app, Role.VIEWER) as c:
        html = c.get("/server").text
    assert "The package manager is busy" in html
    assert "Show the package manager's output" in html and "E: Could not get lock" in html


def test_server_page_unsupported(settings, tmp_path):
    status = os_status(manager=None, updates=[], autoremove=[], old_kernels=[],
                       reboot_needed=None, error=NOT_SUPPORTED)
    runner = FakeRunner()
    app = server_app(settings, tmp_path, status, runner=runner)
    with logged_in_client(app, Role.ADMIN, follow_redirects=False) as c:
        html = c.get("/server").text
        assert "Not supported on this server" in html
        for action in osupdates.OS_KINDS:
            assert f"/server/{action}" not in html
        r = c.post("/server/os_upgrade", data={"csrf_token": CSRF})
    assert r.status_code == 400
    assert runner.submitted == []


def test_server_page_not_checked_yet(settings, tmp_path):
    app = server_app(settings, tmp_path)
    with logged_in_client(app, Role.OPERATOR) as c:
        html = c.get("/server").text
    assert "Not checked yet – press Check now." in html
    assert 'action="/server/check"' in html


def test_change_needs_admin(settings, tmp_path, own):
    runner = FakeRunner()
    app = server_app(settings, tmp_path, os_status(), runner=runner)
    with logged_in_client(app, Role.OPERATOR, follow_redirects=False) as c:
        r = c.post("/server/os_upgrade", data={"csrf_token": CSRF})
    assert r.status_code == 403
    assert runner.submitted == []


def test_change_needs_csrf(settings, tmp_path, own):
    runner = FakeRunner()
    app = server_app(settings, tmp_path, os_status(), runner=runner)
    with logged_in_client(app, Role.ADMIN, follow_redirects=False) as c:
        r = c.post("/server/os_upgrade", data={"csrf_token": "wrong"})
    assert r.status_code == 403
    assert runner.submitted == []


def test_change_submits_job(settings, tmp_path, own, monkeypatch):
    runner = FakeRunner()
    app = server_app(settings, tmp_path, os_status(), runner=runner)
    with logged_in_client(app, Role.ADMIN, follow_redirects=False) as c:
        r = c.post("/server/os_upgrade", data={"csrf_token": CSRF})
    assert r.status_code == 303 and r.headers["location"] == "/jobs/7"
    kind, target, user, _ = runner.submitted[0]
    assert kind == "os_upgrade" and target == settings.server_name


def test_change_job_runs_the_action_then_lists_again(settings, tmp_path, own, monkeypatch):
    calls = []

    def fake_os_job(client, image, manager, action):
        async def run(ctx):
            calls.append(("job", image, manager, action))
        return run

    async def fake_refresh(client, image, store, now):
        assert app.state.os_lock.locked()
        calls.append(("refresh", image))
        return os_status()

    monkeypatch.setattr(osupdates, "os_job", fake_os_job)
    monkeypatch.setattr(osupdates, "refresh", fake_refresh)
    monkeypatch.setattr("app.main.run_check", lambda app: asyncio.sleep(0))
    runner = FakeRunner()
    app = server_app(settings, tmp_path, os_status(), runner=runner)
    with logged_in_client(app, Role.ADMIN, follow_redirects=False) as c:
        c.post("/server/os_oldkernels", data={"csrf_token": CSRF})
        work = runner.submitted[0][3]
        ctx = type("Ctx", (), {"job_id": 7, "log": staticmethod(lambda t: None)})()
        c.portal.call(work, ctx)
    assert calls == [("job", "sha256:own", "dnf", "os_oldkernels"), ("refresh", "sha256:own")]


def test_change_while_runner_busy(settings, tmp_path, own):
    app = server_app(settings, tmp_path, os_status(), runner=FakeRunner(busy=True))
    with logged_in_client(app, Role.ADMIN, follow_redirects=False) as c:
        r = c.post("/server/os_upgrade", data={"csrf_token": CSRF})
        assert r.status_code == 303 and r.headers["location"] == "/server?msg=busy"
        assert BUSY_MESSAGE in c.get("/server?msg=busy").text


def test_change_refused_while_an_os_job_row_is_running(settings, tmp_path, own):
    runner = FakeRunner()
    app = server_app(settings, tmp_path, os_status(), runner=runner)
    app.state.store.create_job("os_autoremove", "server", "admin@example.com")
    with logged_in_client(app, Role.ADMIN, follow_redirects=False) as c:
        r = c.post("/server/os_upgrade", data={"csrf_token": CSRF})
    assert r.status_code == 303 and r.headers["location"] == "/server?msg=busy"
    assert runner.submitted == []


def test_change_without_own_image_is_readable(settings, tmp_path, monkeypatch):
    def no_image(client):
        raise hostexec.HostExecError("The dashboard couldn't find its own container")

    monkeypatch.setattr(hostexec, "own_image", no_image)
    runner = FakeRunner()
    app = server_app(settings, tmp_path, os_status(), runner=runner)
    with logged_in_client(app, Role.ADMIN, follow_redirects=False) as c:
        r = c.post("/server/os_upgrade", data={"csrf_token": CSRF})
        assert r.status_code == 303
        assert "couldn&#39;t find its own container" in c.get(r.headers["location"]).text
    assert runner.submitted == []


def test_change_without_status_is_refused(settings, tmp_path, own):
    runner = FakeRunner()
    app = server_app(settings, tmp_path, runner=runner)
    with logged_in_client(app, Role.ADMIN, follow_redirects=False) as c:
        r = c.post("/server/os_upgrade", data={"csrf_token": CSRF})
    assert r.status_code == 400
    assert runner.submitted == []


def test_apt_oldkernels_refused(settings, tmp_path, own):
    runner = FakeRunner()
    app = server_app(settings, tmp_path, os_status("apt"), runner=runner)
    with logged_in_client(app, Role.ADMIN, follow_redirects=False) as c:
        r = c.post("/server/os_oldkernels", data={"csrf_token": CSRF})
    assert r.status_code == 400
    assert runner.submitted == []


def test_unknown_action_is_404(settings, tmp_path, own):
    runner = FakeRunner()
    app = server_app(settings, tmp_path, os_status(), runner=runner)
    with logged_in_client(app, Role.ADMIN, follow_redirects=False) as c:
        r = c.post("/server/reboot", data={"csrf_token": CSRF})
    assert r.status_code == 404
    assert runner.submitted == []


def test_check_now_operator(settings, tmp_path, own, monkeypatch):
    calls = []

    async def fake_refresh(client, image, store, now):
        calls.append(image)
        return os_status()

    monkeypatch.setattr(osupdates, "refresh", fake_refresh)
    app = server_app(settings, tmp_path)
    with logged_in_client(app, Role.OPERATOR, follow_redirects=False) as c:
        r = c.post("/server/check", data={"csrf_token": CSRF})
        assert r.status_code == 303 and r.headers["location"] == "/server?msg=os_checked"
        assert "Checked the server for updates" in c.get("/server?msg=os_checked").text
    assert calls == ["sha256:own"]


def test_check_now_needs_operator(settings, tmp_path, own, monkeypatch):
    monkeypatch.setattr(osupdates, "refresh", lambda *a: pytest.fail("must not run"))
    app = server_app(settings, tmp_path)
    with logged_in_client(app, Role.VIEWER, follow_redirects=False) as c:
        r = c.post("/server/check", data={"csrf_token": CSRF})
    assert r.status_code == 403


def test_check_now_while_busy(settings, tmp_path, own, monkeypatch):
    monkeypatch.setattr(osupdates, "refresh", lambda *a: pytest.fail("must not run"))
    app = server_app(settings, tmp_path, runner=FakeRunner(busy=True))
    with logged_in_client(app, Role.OPERATOR, follow_redirects=False) as c:
        r = c.post("/server/check", data={"csrf_token": CSRF})
    assert r.headers["location"] == "/server?msg=busy"


def test_check_now_without_own_image_is_readable(settings, tmp_path, monkeypatch):
    def no_image(client):
        raise hostexec.HostExecError("The dashboard couldn't find its own container")

    monkeypatch.setattr(hostexec, "own_image", no_image)
    app = server_app(settings, tmp_path)
    with logged_in_client(app, Role.OPERATOR, follow_redirects=False) as c:
        r = c.post("/server/check", data={"csrf_token": CSRF})
        assert r.status_code == 303
        page = c.get(r.headers["location"])
    assert page.status_code == 200
    assert "couldn&#39;t check the server" in page.text.lower()


async def test_refresh_os_skips_when_runner_busy(settings, tmp_path, monkeypatch):
    from app.main import refresh_os

    monkeypatch.setattr(osupdates, "refresh", lambda *a: pytest.fail("must not run"))
    app = server_app(settings, tmp_path, runner=FakeRunner(busy=True))
    assert await refresh_os(app) is None


def test_os_job_labels():
    assert JOB_KIND_LABELS["os_upgrade"] == "OS update"
    assert JOB_KIND_LABELS["os_autoremove"] == "Autoremove"
    assert JOB_KIND_LABELS["os_oldkernels"] == "Remove old kernels"


def test_server_routes_guarded(settings, tmp_path):
    assert_all_routes_guarded(server_app(settings, tmp_path))


def test_job_page_names_os_removals(settings, tmp_path):
    app = server_app(settings, tmp_path)
    store = app.state.store
    ids = {kind: store.create_job(kind, "server", "a@example.com") for kind in osupdates.OS_KINDS}
    for job_id in ids.values():
        store.finish_job(job_id, "succeeded")
    with logged_in_client(app, Role.OPERATOR) as c:
        assert "Autoremove succeeded" in c.get(f"/jobs/{ids['os_autoremove']}").text
        assert "Remove old kernels succeeded" in c.get(f"/jobs/{ids['os_oldkernels']}").text
        assert "Update succeeded" in c.get(f"/jobs/{ids['os_upgrade']}").text
