"""OS update jobs across a dashboard restart."""
import time

import httpx
import pytest
from fastapi.testclient import TestClient

from app import hostexec
from app.jobs import JobRunner
from app.main import create_app
from app.store import Store
from test_routes import StubDocker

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
