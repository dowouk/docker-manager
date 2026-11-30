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
from test_routes import FakeRunner, StubDocker, compose_file, make_app, seeded  # noqa: F401 – fixtures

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


def test_startup_reattach_lists_again_after_the_job(settings, tmp_path, follow, monkeypatch):
    refreshed = []

    async def fake_refresh(client, image, store, now):
        refreshed.append((image, app.state.os_lock.locked()))
        return None

    monkeypatch.setattr(osupdates, "refresh", fake_refresh)
    app, store, (job_id,) = build(settings, tmp_path, "os_upgrade")
    with TestClient(app):
        job = wait_finished(store, job_id)
        for _ in range(200):
            if refreshed:
                break
            time.sleep(0.02)
    assert job.status == "succeeded"
    assert refreshed == [("sha256:x", True)]
    assert "Checking the server for updates again" in store.get_job(job_id).log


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
# A change form posts the checked_at of the list it showed.
CHANGE = {"csrf_token": CSRF, "checked_at": "2026-11-29T09:30:00+00:00"}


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
    assert '<h1 id="verdict-heading"><span class="visually-hidden">Server – </span>2 updates waiting</h1>' in html
    assert 'id="os-updates"' in html and '<span class="pill pill-update">2 waiting</span>' in html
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
    assert ('data-confirm="Install 2 updates on the server?" data-confirm-detail="openssl-libs, '
            'docker-ce. Docker may restart if it is one of them – the dashboard will pick the job up again."') in html
    assert ">Remove old kernels <" in html and ">Autoremove <" in html
    assert html.count('<span class="pill pill-warn">1 package</span>') == 2
    assert 'action="/server/check"' in html and 'id="confirm-dialog"' in html


def test_server_page_apt_has_no_old_kernels_button(settings, tmp_path):
    app = server_app(settings, tmp_path, os_status("apt", os_name="Debian GNU/Linux 12"))
    with logged_in_client(app, Role.ADMIN) as c:
        html = c.get("/server").text
    assert 'action="/server/os_upgrade"' in html
    assert "Remove old kernels" not in html and "/server/os_oldkernels" not in html


def test_server_page_empty_lists(settings, tmp_path):
    app = server_app(settings, tmp_path, os_status(updates=[], autoremove=[], old_kernels=[]))
    with logged_in_client(app, Role.ADMIN) as c:
        html = c.get("/server").text
    assert "Server is up to date</h1>" in html
    assert "Nothing waiting" in html and html.count("Nothing to remove") == 2
    assert "/server/os_upgrade" not in html and "/server/os_autoremove" not in html
    assert "<details" not in html.split('id="os-updates"')[1].split("</section>")[0]


def test_server_page_tags_packages(settings, tmp_path):
    apt = os_status("apt", updates=[
        Package("openssl", "3.0.13-1", "3.0.13-2", "noble-security"),
        Package("containerd.io", "1.7.1", "1.7.2", "download.docker.com"),
        Package("moby-engine", "1", "2", "noble-updates")])
    app = server_app(settings, tmp_path, apt)
    with logged_in_client(app, Role.VIEWER) as c:
        html = c.get("/server").text
    assert html.count('<span class="pill pill-error">security</span>') == 1
    assert html.count('<span class="pill pill-update">restarts Docker</span>') == 2
    assert "Includes Docker" in html
    assert 'data-label="Version"><span class="mono">3.0.13-1 <span class="faint" aria-hidden="true">→</span>' in html


def test_server_page_dnf_gets_no_security_tag(settings, tmp_path):
    status = os_status(updates=[Package("openssl", "1", "2", "baseos-security")])
    app = server_app(settings, tmp_path, status)
    with logged_in_client(app, Role.VIEWER) as c:
        html = c.get("/server").text
    assert "pill-error\">security" not in html
    assert "Includes Docker" not in html


@pytest.mark.parametrize("n, opened", [(1, True), (20, True), (21, False)])
def test_server_page_package_list_opens_for_short_lists(settings, tmp_path, n, opened):
    updates = [Package(f"pkg{i}", "1", "2", "baseos") for i in range(n)]
    app = server_app(settings, tmp_path, os_status(updates=updates))
    with logged_in_client(app, Role.VIEWER) as c:
        html = c.get("/server").text
    assert f"<summary>Packages ({n})</summary>" in html
    assert ('<details class="maint-packages" open>' in html) is opened


@pytest.mark.parametrize("needed, counter, line", [
    (True, "Needed", "Needed – reboot the server by hand when it suits you"),
    (False, "Not needed", "Not needed right now – reboots are always done by hand"),
    (None, "Unknown", "Unknown"),
])
def test_server_page_reboot(settings, tmp_path, needed, counter, line):
    app = server_app(settings, tmp_path, os_status(reboot_needed=needed))
    with logged_in_client(app, Role.VIEWER) as c:
        html = c.get("/server").text
    assert f'<span class="counter-label">Reboot</span><span class="counter-value">{counter}</span>' in html
    assert '<h3 class="maint-title">Reboot</h3>' in html
    assert f'<p class="maint-line">{line}</p>' in html
    assert "2 updates waiting</h1>" in html  # updates win over a pending reboot


def test_server_page_reboot_needed_with_nothing_waiting(settings, tmp_path):
    app = server_app(settings, tmp_path, os_status(updates=[], reboot_needed=True))
    with logged_in_client(app, Role.VIEWER) as c:
        html = c.get("/server").text
    assert "Reboot needed</h1>" in html


def test_server_page_shows_error_and_raw_output(settings, tmp_path):
    app = server_app(settings, tmp_path, os_status(error=osupdates.BUSY, raw="E: Could not get lock"))
    with logged_in_client(app, Role.VIEWER) as c:
        html = c.get("/server").text
    assert "The package manager is busy" in html
    assert "Couldn&#39;t check the server</h1>" in html
    # The error sits above the banner, with the flashes.
    assert html.index('role="alert"') < html.index('class="verdict')
    assert "Show the package manager's output" in html and "E: Could not get lock" in html
    assert "Lists are from the last successful check." in html


def test_server_page_does_not_call_a_good_check_old(settings, tmp_path):
    app = server_app(settings, tmp_path, os_status())
    with logged_in_client(app, Role.VIEWER) as c:
        html = c.get("/server").text
    assert "Lists are from the last successful check." not in html


def test_server_page_offers_raw_output_without_an_error(settings, tmp_path):
    app = server_app(settings, tmp_path, os_status(raw="Inst odd-line-nobody-parsed"))
    with logged_in_client(app, Role.VIEWER) as c:
        html = c.get("/server").text
    assert 'role="alert"' not in html
    assert "Show the package manager's output" in html and "odd-line-nobody-parsed" in html


def test_server_page_unsupported(settings, tmp_path):
    status = os_status(manager=None, updates=[], autoremove=[], old_kernels=[],
                       reboot_needed=None, error=NOT_SUPPORTED)
    runner = FakeRunner()
    app = server_app(settings, tmp_path, status, runner=runner)
    with logged_in_client(app, Role.ADMIN, follow_redirects=False) as c:
        html = c.get("/server").text
        assert "Not supported on this server</h1>" in html
        assert 'class="counter-label">OS updates<' not in html
        assert 'class="counter-label">Reboot<' not in html
        assert 'class="counter-label">Container updates<' in html
        assert 'id="os-updates"' not in html
        for action in osupdates.OS_KINDS:
            assert f"/server/{action}" not in html
        r = c.post("/server/os_upgrade", data=CHANGE)
    assert r.status_code == 400
    assert runner.submitted == []


def test_server_page_not_checked_yet(settings, tmp_path):
    app = server_app(settings, tmp_path)
    with logged_in_client(app, Role.OPERATOR) as c:
        html = c.get("/server").text
    assert "Not checked yet</h1>" in html and "Press Check now to look for updates." in html
    assert 'action="/server/check"' in html
    assert "The next scheduled check will list them." not in html
    assert 'class="counter-label">OS updates<' not in html
    assert 'class="counter-label">Reboot<' not in html
    assert '<span class="counter-label">Container updates</span><span class="counter-value">–</span>' in html


def test_change_needs_admin(settings, tmp_path, own):
    runner = FakeRunner()
    app = server_app(settings, tmp_path, os_status(), runner=runner)
    with logged_in_client(app, Role.OPERATOR, follow_redirects=False) as c:
        r = c.post("/server/os_upgrade", data=CHANGE)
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
        r = c.post("/server/os_upgrade", data=CHANGE)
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
        c.post("/server/os_oldkernels", data=CHANGE)
        work = runner.submitted[0][3]
        ctx = type("Ctx", (), {"job_id": 7, "log": staticmethod(lambda t: None)})()
        c.portal.call(work, ctx)
    assert calls == [("job", "sha256:own", "dnf", "os_oldkernels"), ("refresh", "sha256:own")]


def test_change_while_runner_busy(settings, tmp_path, own):
    app = server_app(settings, tmp_path, os_status(), runner=FakeRunner(busy=True))
    with logged_in_client(app, Role.ADMIN, follow_redirects=False) as c:
        r = c.post("/server/os_upgrade", data=CHANGE)
        assert r.status_code == 303 and r.headers["location"] == "/server?msg=busy"
        assert BUSY_MESSAGE in c.get("/server?msg=busy").text


def test_change_refused_while_an_os_job_row_is_running(settings, tmp_path, own):
    runner = FakeRunner()
    app = server_app(settings, tmp_path, os_status(), runner=runner)
    app.state.store.create_job("os_autoremove", "server", "admin@example.com")
    with logged_in_client(app, Role.ADMIN, follow_redirects=False) as c:
        r = c.post("/server/os_upgrade", data=CHANGE)
    assert r.status_code == 303 and r.headers["location"] == "/server?msg=busy"
    assert runner.submitted == []


def test_change_refused_while_a_listing_is_running(settings, tmp_path, own):
    runner = FakeRunner()
    app = server_app(settings, tmp_path, os_status(), runner=runner)
    with logged_in_client(app, Role.ADMIN, follow_redirects=False) as c:
        c.portal.call(app.state.os_lock.acquire)
        try:
            r = c.post("/server/os_upgrade", data=CHANGE)
        finally:
            c.portal.call(app.state.os_lock.release)
    assert r.status_code == 303 and r.headers["location"] == "/server?msg=busy"
    assert runner.submitted == []


@pytest.mark.parametrize("form", [
    {"csrf_token": CSRF, "checked_at": "2026-11-29T08:00:00+00:00"},  # an older list
    {"csrf_token": CSRF},  # no list at all
])
def test_change_refused_when_the_list_changed(settings, tmp_path, own, form):
    runner = FakeRunner()
    app = server_app(settings, tmp_path, os_status(), runner=runner)
    with logged_in_client(app, Role.ADMIN, follow_redirects=False) as c:
        r = c.post("/server/os_autoremove", data=form)
        assert r.status_code == 303 and r.headers["location"] == "/server?msg=os_list_changed"
        assert "The list changed since you opened the page – look again" in c.get(r.headers["location"]).text
    assert runner.submitted == []


def test_change_refused_when_the_last_listing_failed(settings, tmp_path, own):
    runner = FakeRunner()
    app = server_app(settings, tmp_path, os_status(error=osupdates.BUSY), runner=runner)
    with logged_in_client(app, Role.ADMIN, follow_redirects=False) as c:
        r = c.post("/server/os_upgrade", data=CHANGE)
    assert r.status_code == 303 and r.headers["location"] == "/server?msg=os_list_changed"
    assert runner.submitted == []


def test_server_page_change_forms_carry_the_list_they_show(settings, tmp_path):
    app = server_app(settings, tmp_path, os_status())
    with logged_in_client(app, Role.ADMIN) as c:
        html = c.get("/server").text
    assert html.count('name="checked_at" value="2026-11-29T09:30:00+00:00"') == 3
    # The install confirm names the packages, as the removals do.
    assert 'data-confirm-detail="openssl-libs, docker-ce' in html


def test_server_page_failed_detection_has_no_list_to_link(settings, tmp_path):
    status = os_status(manager=None, updates=[], autoremove=[], old_kernels=[],
                       reboot_needed=None, error="Couldn't tell which package manager this is")
    app = server_app(settings, tmp_path, status)
    with logged_in_client(app, Role.VIEWER) as c:
        html = c.get("/server").text
    assert "Couldn&#39;t check the server</h1>" in html
    assert 'id="os-updates"' not in html and 'href="#os-updates"' not in html
    assert '<span class="counter-label">OS updates</span><span class="counter-value">–</span>' in html


def test_server_page_offers_no_change_after_a_failed_listing(settings, tmp_path):
    app = server_app(settings, tmp_path, os_status(error=osupdates.BUSY))
    with logged_in_client(app, Role.ADMIN) as c:
        html = c.get("/server").text
    assert "openssl-libs" in html  # the last list still shows
    assert 'action="/server/os_' not in html


def test_change_without_own_image_is_readable(settings, tmp_path, monkeypatch):
    def no_image(client):
        raise hostexec.HostExecError("The dashboard couldn't find its own container")

    monkeypatch.setattr(hostexec, "own_image", no_image)
    runner = FakeRunner()
    app = server_app(settings, tmp_path, os_status(), runner=runner)
    with logged_in_client(app, Role.ADMIN, follow_redirects=False) as c:
        r = c.post("/server/os_upgrade", data=CHANGE)
        assert r.status_code == 303
        assert "couldn&#39;t find its own container" in c.get(r.headers["location"]).text
    assert runner.submitted == []


def test_change_without_status_is_refused(settings, tmp_path, own):
    runner = FakeRunner()
    app = server_app(settings, tmp_path, runner=runner)
    with logged_in_client(app, Role.ADMIN, follow_redirects=False) as c:
        r = c.post("/server/os_upgrade", data=CHANGE)
    assert r.status_code == 400
    assert runner.submitted == []


def test_apt_oldkernels_refused(settings, tmp_path, own):
    runner = FakeRunner()
    app = server_app(settings, tmp_path, os_status("apt"), runner=runner)
    with logged_in_client(app, Role.ADMIN, follow_redirects=False) as c:
        r = c.post("/server/os_oldkernels", data=CHANGE)
    assert r.status_code == 400
    assert runner.submitted == []


def test_unknown_action_is_404(settings, tmp_path, own):
    runner = FakeRunner()
    app = server_app(settings, tmp_path, os_status(), runner=runner)
    with logged_in_client(app, Role.ADMIN, follow_redirects=False) as c:
        r = c.post("/server/reboot", data=CHANGE)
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


# ---- Live server stats ----------------------------------------------------------

MEMORY = {"total": 8_000_000_000, "used": 6_000_000_000, "percent": 75.0,
          "swap_total": 0, "swap_used": 0}
DISKS = [{"mount": "/", "size": 100_000_000_000, "used": 85_000_000_000, "percent": 85.0}]


@pytest.fixture
def stats(monkeypatch):
    """Fixed /proc readings and disks, so the tests don't depend on the machine."""
    from app import serverstats

    async def no_sleep(seconds):
        return None

    samples = iter([serverstats.CpuSample(0, 0)] + [serverstats.CpuSample(30, 100)] * 50)
    monkeypatch.setattr(serverstats, "_sleep", no_sleep)
    monkeypatch.setattr(serverstats, "read_cpu", lambda proc="/proc": next(samples))
    monkeypatch.setattr(serverstats, "read_memory", lambda proc="/proc": dict(MEMORY))
    monkeypatch.setattr(serverstats, "read_load", lambda proc="/proc": (0.5, 0.25, 0.125))
    monkeypatch.setattr(serverstats, "read_uptime", lambda proc="/proc": 3 * 86400 + 4 * 3600)
    monkeypatch.setattr(serverstats, "cpu_count", lambda: 4)
    monkeypatch.setattr(hostexec, "own_image", lambda client: "sha256:own")
    monkeypatch.setattr(hostexec, "run_on_host", lambda *a, **k: (0, ""))

    def with_disks(app):
        app.state.disk_cache.disks = list(DISKS)
        app.state.disk_cache.fetched = datetime.now(timezone.utc)
    return with_disks


def test_stats_json_for_viewer(settings, tmp_path, stats):
    app = server_app(settings, tmp_path, os_status(reboot_needed=True))
    stats(app)
    with logged_in_client(app, Role.VIEWER) as c:
        r = c.get("/server/stats")
    assert r.status_code == 200
    assert r.headers["cache-control"] == "no-store"
    data = r.json()
    assert set(data) >= {"cpu", "memory", "disks", "uptime", "os", "containers"}
    assert data["cpu"] == {"percent": 30.0, "load": [0.5, 0.25, 0.125], "cores": 4}
    assert data["memory"] == MEMORY
    assert data["disks"] == DISKS
    assert data["uptime"] == 3 * 86400 + 4 * 3600
    assert data["os"] == {"updates": 2, "reboot_needed": True}
    assert data["containers"] == {"updates": None}  # no check yet – and none is started


def test_stats_need_signing_in(settings, tmp_path, stats):
    app = server_app(settings, tmp_path)
    with TestClient(app, base_url="https://testserver") as c:
        r = c.get("/server/stats", follow_redirects=False)
    assert r.status_code == 401


def test_stats_survive_missing_proc(settings, tmp_path, stats, monkeypatch):
    from app import serverstats

    def missing(*a, **k):
        raise FileNotFoundError("/proc")

    for name in ("read_cpu", "read_memory", "read_load", "read_uptime"):
        monkeypatch.setattr(serverstats, name, missing)
    app = server_app(settings, tmp_path)
    with logged_in_client(app, Role.VIEWER) as c:
        page = c.get("/server")  # first, so the disk read it starts hasn't finished
        r = c.get("/server/stats")
    assert r.status_code == 200
    data = r.json()
    assert data["cpu"] is None and data["memory"] is None and data["uptime"] is None
    assert data["disks"] is None
    assert data["os"] == {"updates": None, "reboot_needed": None}
    assert page.status_code == 200 and "Reading disks…" in page.text


def test_stats_counts_updates(settings, tmp_path, stats, seeded):  # noqa: F811
    three = [Package(f"pkg{i}", "1", "2", "main") for i in range(3)]
    app = server_app(settings, tmp_path, os_status("apt", updates=three))
    result = seeded
    app.state.store.save_check(result.to_dict(), result.checked_at)
    with logged_in_client(app, Role.VIEWER) as c:
        data = c.get("/server/stats").json()
    assert data["os"] == {"updates": 3, "reboot_needed": False}
    from app.digest import update_count
    from app import skips as skips_mod
    assert data["containers"]["updates"] == update_count(
        skips_mod.visible_result(result, app.state.skips)[0])
    assert data["containers"]["updates"] > 0


def test_stats_start_one_disk_read_when_stale(settings, tmp_path, stats, monkeypatch):
    calls = []

    def fake_run(client, image, script, timeout=300, env=None):
        calls.append(script)
        return 0, "Filesystem 1-blocks Used Available Capacity Mounted on\n/dev/sda1 1000 500 500 50% /\n"

    monkeypatch.setattr(hostexec, "run_on_host", fake_run)
    app = server_app(settings, tmp_path)
    with logged_in_client(app, Role.VIEWER) as c:
        first = c.get("/server/stats").json()
        for _ in range(50):
            if app.state.disk_cache.disks is not None:
                break
            time.sleep(0.02)
        second = c.get("/server/stats").json()
    assert first["disks"] is None
    assert second["disks"] == [{"mount": "/", "size": 1000, "used": 500, "percent": 50.0}]
    assert len(calls) == 1


def test_server_page_shows_stats(settings, tmp_path, stats):
    app = server_app(settings, tmp_path, os_status(reboot_needed=True))
    stats(app)
    with logged_in_client(app, Role.VIEWER) as c:
        html = c.get("/server").text
    assert 'data-server-stats' in html
    assert "75%" in html and "6.0 GB" in html and "8.0 GB" in html
    assert "85.0 GB" in html and "100.0 GB" in html
    assert 'data-level="amber"' in html
    assert "3 days, 4 h" in html
    assert 'href="#os-updates"' in html and 'id="os-updates"' in html
    assert '<span class="counter-label">OS updates</span><span class="counter-value">2</span>' in html
    assert '<span class="counter-value">Needed</span>' in html
    # The banner counters are drawn with the page, not updated live.
    for hook in ("os-updates", "container-updates", "reboot"):
        assert f'data-stat="{hook}"' not in html
    for hook in ("cpu-percent", "cpu-detail", "mem-percent", "mem-detail", "disks", "uptime"):
        assert f'data-stat="{hook}"' in html
    assert 'data-stat-bar="cpu"' in html and 'data-stat-bar="mem"' in html
    assert "—" not in html


def test_server_page_shows_stats_when_unsupported(settings, tmp_path, stats):
    status = os_status(manager=None, updates=[], autoremove=[], old_kernels=[],
                       reboot_needed=None, error=NOT_SUPPORTED)
    app = server_app(settings, tmp_path, status)
    stats(app)
    with logged_in_client(app, Role.VIEWER) as c:
        html = c.get("/server").text
    assert "Not supported on this server" in html
    assert "data-server-stats" in html and "75%" in html and "3 days, 4 h" in html
    assert 'href="#os-updates"' not in html


def test_server_page_links_container_updates(settings, tmp_path, stats, seeded):  # noqa: F811
    app = server_app(settings, tmp_path)
    result = seeded
    app.state.store.save_check(result.to_dict(), result.checked_at)
    with logged_in_client(app, Role.VIEWER) as c:
        html = c.get("/server").text
    from app import skips as skips_mod
    from app.digest import update_count
    n = update_count(skips_mod.visible_result(result, app.state.skips)[0])
    assert n > 0
    assert ('<a class="verdict-counter counter-update" href="/"><span class="counter-label">'
            f'Container updates</span><span class="counter-value">{n}</span></a>') in html


def test_server_page_not_checked_yet_tells_a_viewer_about_the_schedule(settings, tmp_path):
    app = server_app(settings, tmp_path)
    with logged_in_client(app, Role.VIEWER) as c:
        html = c.get("/server").text
    assert "Not checked yet</h1>" in html
    assert "Press Check now" not in html
    assert "The next scheduled check will list them." in html
