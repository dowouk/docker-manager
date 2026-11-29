import docker
import pytest
import requests

from app import hostexec
from app.hostexec import HostExecError, host_argv, own_image, run_on_host, start_helper


class FakeHelper:
    def __init__(self, wait=None, logs=b"", wait_exc=None):
        self._wait = wait if wait is not None else {"StatusCode": 0}
        self._logs = logs
        self._wait_exc = wait_exc
        self.wait_timeout = None
        self.removed_with: dict | None = None

    def wait(self, timeout=None):
        self.wait_timeout = timeout
        if self._wait_exc:
            raise self._wait_exc
        return self._wait

    def logs(self, **kw):
        return self._logs

    def remove(self, **kw):
        self.removed_with = kw


class FakeContainers:
    def __init__(self, helper=None, run_exc=None):
        self.helper = helper or FakeHelper()
        self.run_exc = run_exc
        self.run_args = None
        self.run_kwargs: dict = {}
        self.got = None

    def run(self, *args, **kwargs):
        if self.run_exc:
            raise self.run_exc
        self.run_args, self.run_kwargs = args, kwargs
        return self.helper

    def get(self, name):
        self.got = name
        return self.obj


class FakeClient:
    def __init__(self, **kw):
        self.containers = FakeContainers(**kw)


def test_host_argv_enters_pid1_with_clean_env():
    argv = host_argv("echo hi", {"DEBIAN_FRONTEND": "noninteractive"})
    assert argv[:10] == ["nsenter", "-t", "1", "-m", "-u", "-i", "-n", "-p", "--", "env"]
    assert argv[10] == "-i"
    assert "DEBIAN_FRONTEND=noninteractive" in argv
    assert argv[-3:] == ["bash", "-c", "echo hi"]


def test_run_on_host_returns_exit_code_and_output():
    client = FakeClient(helper=FakeHelper(wait={"StatusCode": 100}, logs=b"pkg 1.0\n"))
    assert run_on_host(client, "img", "apt list") == (100, "pkg 1.0\n")
    kw = client.containers.run_kwargs
    assert kw["privileged"] is True
    assert kw["pid_mode"] == "host"
    assert kw["labels"] == {"docker-manager.helper": "host-exec"}
    assert kw["healthcheck"] == {"test": ["NONE"]}
    assert kw["detach"] is True
    assert kw["entrypoint"] == host_argv("apt list")
    assert client.containers.helper.removed_with == {"force": True}


def test_run_on_host_removes_helper_even_on_timeout():
    helper = FakeHelper(wait_exc=requests.exceptions.ReadTimeout("slow"), logs=b"partial\n")
    rc, out = run_on_host(FakeClient(helper=helper), "img", "sleep 99", timeout=5)
    assert rc == -1
    assert out.endswith("Timed out after 5 s")
    assert out.startswith("partial\n")
    assert helper.removed_with == {"force": True}


def test_start_helper_wraps_docker_errors():
    client = FakeClient(run_exc=docker.errors.APIError("nope"))
    with pytest.raises(HostExecError):
        start_helper(client, "img", "true")


def test_own_image_uses_hostname(monkeypatch):
    monkeypatch.setenv("HOSTNAME", "abc")
    client = FakeClient()

    class Obj:
        class image:
            id = "sha256:x"

    client.containers.obj = Obj
    assert own_image(client) == "sha256:x"
    assert client.containers.got == "abc"


def test_own_image_failure_is_a_host_exec_error(monkeypatch):
    monkeypatch.delenv("HOSTNAME", raising=False)
    with pytest.raises(HostExecError, match="couldn't find its own container"):
        own_image(FakeClient())


# --- running a change as a systemd unit -------------------------------------------

import asyncio  # noqa: E402
import threading  # noqa: E402

from app.hostexec import (  # noqa: E402
    NO_RESULT,
    NO_SYSTEMD,
    follow_unit,
    log_path,
    start_unit,
    unit_name,
)
from app.updaters import UpdateFailed  # noqa: E402


class LogCtx:
    def __init__(self, job_id=42):
        self.job_id = job_id
        self.text = ""

    def log(self, text):
        self.text += text


class StreamHelper:
    """A follower whose log stream yields scripted chunks (optionally then blocks)."""

    def __init__(self, chunks, block=None):
        self.chunks = list(chunks)
        self.block = block
        self.removed = False

    def logs(self, stream=False, follow=False):
        assert stream and follow
        yield from self.chunks
        if self.block is not None:
            self.block.wait(5)

    def wait(self):
        return {"StatusCode": 0}

    def remove(self, force=False):
        self.removed = True


def fake_follower(monkeypatch, helper):
    seen = {}

    def start(client, image, script, env=None):
        seen["script"] = script
        return helper

    monkeypatch.setattr("app.hostexec.start_helper", start)
    return seen


def test_unit_and_log_names():
    assert unit_name(42) == "docker-manager-os-42"
    assert log_path(42) == "/var/log/docker-manager/os-42.log"


async def test_follow_unit_streams_log_and_returns_marker_rc(monkeypatch):
    helper = StreamHelper(["Reading…\n".encode(), b"Done\n@@docker-manager-exit 0@@\n"])
    seen = fake_follower(monkeypatch, helper)
    ctx = LogCtx()
    assert await follow_unit(ctx, object(), "img", 42, timeout=5) == 0
    assert ctx.text == "Reading…\nDone\n"
    assert "@@docker-manager-exit" not in ctx.text
    assert helper.removed
    assert "tail -n +1 -F /var/log/docker-manager/os-42.log" in seen["script"]
    assert "systemctl is-active --quiet docker-manager-os-42" in seen["script"]


async def test_follow_unit_marker_split_across_chunks(monkeypatch):
    fake_follower(monkeypatch, StreamHelper([b"Done\n@@docker-mana", b"ger-exit 10", b"0@@\n"]))
    ctx = LogCtx()
    assert await follow_unit(ctx, object(), "img", 42, timeout=5) == 100
    assert ctx.text == "Done\n"


async def test_follow_unit_marker_after_output_without_newline(monkeypatch):
    fake_follower(monkeypatch, StreamHelper([b"last words@@docker-manager-exit 3@@\n"]))
    ctx = LogCtx()
    assert await follow_unit(ctx, object(), "img", 42, timeout=5) == 3
    assert ctx.text == "last words"


class BrokenStream(StreamHelper):
    """A follower whose log stream breaks: Docker restarted and killed it."""

    def logs(self, stream=False, follow=False):
        yield from self.chunks
        raise requests.exceptions.ConnectionError("Connection aborted")


def fake_followers(monkeypatch, *items):
    """Each follower start takes the next item: a helper to return, or an exception to raise."""
    items = list(items)
    started = []

    def start(client, image, script, env=None):
        item = items.pop(0)
        if isinstance(item, BaseException):
            raise item
        started.append(item)
        return item

    monkeypatch.setattr("app.hostexec.start_helper", start)
    monkeypatch.setattr("app.hostexec.RETRY_FIRST", 0)
    monkeypatch.setattr("app.hostexec.RETRY_MAX", 0)
    return started


def fake_probes(monkeypatch, *results):
    """Each probe of the unit (run_on_host) takes the next result, or raises it."""
    results = list(results)
    scripts = []

    def run(client, image, script, timeout=300, env=None):
        scripts.append(script)
        item = results.pop(0)
        if isinstance(item, BaseException):
            raise item
        return item

    monkeypatch.setattr("app.hostexec.run_on_host", run)
    return scripts


ACTIVE = (0, "@@active@@\n")
INACTIVE = (0, "@@inactive@@\n")


async def test_follow_unit_no_marker_and_unit_gone_fails(monkeypatch):
    helper = StreamHelper([b"Unpacking linux-image...\n"])
    fake_followers(monkeypatch, helper)
    scripts = fake_probes(monkeypatch, (0, "@@inactive@@\nUnpacking linux-image...\n"))
    ctx = LogCtx()
    with pytest.raises(UpdateFailed) as e:
        await follow_unit(ctx, object(), "img", 42, timeout=5)
    assert str(e.value) == NO_RESULT
    assert "Unpacking" in ctx.text
    assert helper.removed
    assert "systemctl is-active --quiet docker-manager-os-42" in scripts[0]


async def test_follow_unit_refollows_when_the_stream_ends_with_the_unit_active(monkeypatch):
    first = BrokenStream([b"Setting up containerd.io\n"])
    second = StreamHelper([b"Setting up containerd.io\n", b"Setting up docker-ce\n@@docker-manager-exit 0@@\n"])
    started = fake_followers(monkeypatch, first, second)
    fake_probes(monkeypatch, ACTIVE)
    ctx = LogCtx()
    assert await follow_unit(ctx, object(), "img", 42, timeout=5) == 0
    assert started == [first, second]
    assert first.removed and second.removed
    assert "Lost the server's log – following it again\n" in ctx.text
    assert ctx.text.endswith("Setting up docker-ce\n")


async def test_follow_unit_keeps_trying_while_docker_is_unreachable(monkeypatch):
    down = HostExecError("Couldn't start the helper container: Connection refused")
    first = BrokenStream([b"Unpacking docker-ce\n"])
    last = StreamHelper([b"@@docker-manager-exit 0@@\n"])
    started = fake_followers(monkeypatch, first, down, down, last)
    fake_probes(monkeypatch, down, requests.exceptions.ConnectionError("refused"), down, ACTIVE)
    ctx = LogCtx()
    assert await follow_unit(ctx, object(), "img", 42, timeout=5) == 0
    assert started == [first, last]
    assert first.removed and last.removed


async def test_follow_unit_unit_gone_with_marker_in_log_uses_its_code(monkeypatch):
    fake_followers(monkeypatch, BrokenStream([b"Setting up docker-ce\n"]))
    fake_probes(monkeypatch, (0, "@@inactive@@\nSetting up docker-ce\nNo old installonly packages\n"
                                 "@@docker-manager-exit 1@@\n"))
    ctx = LogCtx()
    assert await follow_unit(ctx, object(), "img", 42, timeout=5) == 1
    # The re-read log reaches the job, so its text can still be judged (nothing to remove).
    assert "No old installonly packages" in ctx.text
    assert "@@docker-manager-exit" not in ctx.text


async def test_follow_unit_odd_probe_answer_is_not_taken_as_gone(monkeypatch):
    # A helper killed mid-probe exits 137 with no answer: not proof the unit stopped.
    fake_followers(monkeypatch, BrokenStream([]), StreamHelper([b"@@docker-manager-exit 0@@\n"]))
    fake_probes(monkeypatch, (137, ""), (-1, "Timed out after 30 s"), ACTIVE)
    assert await follow_unit(LogCtx(), object(), "img", 42, timeout=5) == 0


async def test_follow_unit_gives_up_at_the_overall_timeout(monkeypatch):
    removed = []

    class Broken(BrokenStream):
        def remove(self, force=False):
            removed.append(self)

    monkeypatch.setattr("app.hostexec.start_helper", lambda *a, **k: Broken([]))
    monkeypatch.setattr("app.hostexec.run_on_host", lambda *a, **k: ACTIVE)
    monkeypatch.setattr("app.hostexec.RETRY_FIRST", 0.02)
    monkeypatch.setattr("app.hostexec.RETRY_MAX", 0.02)
    ctx = LogCtx()
    with pytest.raises(UpdateFailed) as e:
        await follow_unit(ctx, object(), "img", 42, timeout=0.3)
    assert str(e.value).startswith("Still running on the server after")
    assert len(removed) >= 2
    assert "Lost the server's log – following it again" in ctx.text


@pytest.mark.parametrize("systemctl_rc, log_text, expected", [
    (0, "anything\n", "@@active@@\n"),
    (3, "Setting up docker-ce\n@@docker-manager-exit 0@@\n",
     "@@inactive@@\nSetting up docker-ce\n@@docker-manager-exit 0@@\n"),
    (3, None, "@@inactive@@\n"),  # no log at all (lost on reboot): still a clean answer
])
def test_probe_script_answers_cleanly(tmp_path, monkeypatch, systemctl_rc, log_text, expected):
    import shutil
    import subprocess

    bin_dir, log_dir = tmp_path / "bin", tmp_path / "logs"
    bin_dir.mkdir()
    log_dir.mkdir()
    stub = bin_dir / "systemctl"
    stub.write_text(f"#!/bin/sh\nexit {systemctl_rc}\n")
    stub.chmod(0o755)
    monkeypatch.setattr("app.hostexec.LOG_DIR", str(log_dir))
    if log_text is not None:
        (log_dir / "os-42.log").write_text(log_text)
    out = subprocess.run(
        [shutil.which("bash"), "-c", hostexec._probe_script(42)], capture_output=True, text=True,
        env={"PATH": f"{bin_dir}:/usr/bin:/bin"},
    )
    assert (out.returncode, out.stdout) == (0, expected)


async def test_follow_unit_cancelled_removes_follower_and_propagates(monkeypatch):
    release = threading.Event()
    helper = StreamHelper([b"still going\n"], block=release)
    fake_followers(monkeypatch, helper)
    fake_probes(monkeypatch)
    task = asyncio.ensure_future(follow_unit(LogCtx(), object(), "img", 42, timeout=5))
    try:
        await asyncio.sleep(0.05)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    finally:
        release.set()
    assert helper.removed


async def test_follow_unit_cancelled_while_waiting_to_retry(monkeypatch):
    first = BrokenStream([])
    fake_followers(monkeypatch, first)
    monkeypatch.setattr("app.hostexec.RETRY_FIRST", 60)
    monkeypatch.setattr("app.hostexec.RETRY_MAX", 60)
    fake_probes(monkeypatch, ACTIVE)
    task = asyncio.ensure_future(follow_unit(LogCtx(), object(), "img", 42, timeout=600))
    await asyncio.sleep(0.1)
    assert not task.done()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert first.removed


async def test_follow_unit_timeout_removes_follower(monkeypatch):
    release = threading.Event()
    helper = StreamHelper([b"still going\n"], block=release)
    fake_follower(monkeypatch, helper)
    ctx = LogCtx()
    try:
        with pytest.raises(UpdateFailed) as e:
            await follow_unit(ctx, object(), "img", 42, timeout=0.1)
    finally:
        release.set()
    assert str(e.value) == (
        "Still running on the server after 0.00166667 minutes – see unit docker-manager-os-42 there"
    )
    assert helper.removed


def fake_run(monkeypatch, rc, output=""):
    seen = {}

    def run(client, image, script, timeout=300, env=None):
        seen["script"], seen["env"] = script, env
        return rc, output

    monkeypatch.setattr("app.hostexec.run_on_host", run)
    return seen


def test_start_unit_without_systemd_run(monkeypatch):
    fake_run(monkeypatch, 127)
    with pytest.raises(UpdateFailed) as e:
        start_unit(object(), "img", 42, "dnf -y upgrade", {})
    assert str(e.value) == NO_SYSTEMD


def test_start_unit_other_failure_reports_last_lines(monkeypatch):
    fake_run(monkeypatch, 1, "Failed to start transient service unit: Unit exists\n")
    with pytest.raises(UpdateFailed, match="^Couldn't start the job on the server: Failed to start"):
        start_unit(object(), "img", 42, "dnf -y upgrade", {})


def test_start_unit_script_names_unit_and_log(monkeypatch):
    seen = fake_run(monkeypatch, 0)
    start_unit(object(), "img", 42, "apt-get update && apt-get -y upgrade",
               {"DEBIAN_FRONTEND": "noninteractive", "NEEDRESTART_MODE": "a"})
    script = seen["script"]
    assert script.startswith("command -v systemd-run >/dev/null || exit 127; ")
    assert "--unit=docker-manager-os-42" in script
    assert "/var/log/docker-manager/os-42.log" in script
    assert "--setenv=DEBIAN_FRONTEND=noninteractive" in script
    assert "--setenv=NEEDRESTART_MODE=a" in script
    assert "--collect --property=Type=exec" in script
    # Old logs are pruned before the unit starts, so the new log can't be one of them.
    assert script.index("xargs -r rm -f") < script.index("systemd-run --unit")
    assert seen["env"] is None  # the env goes into the unit, not the helper


def test_start_unit_inner_script_runs_in_bash_with_whole_output_logged(monkeypatch, tmp_path):
    """The unit's command line, run for real (systemd-run swapped for a stub that execs it)."""
    import subprocess

    seen = fake_run(monkeypatch, 0)
    start_unit(object(), "img", 7, "echo first && echo second; exit 4 # comment", {"A": "b c"})
    script = seen["script"]
    unit_cmd = script[script.index("systemd-run --unit"):]
    log = tmp_path / "os-7.log"
    unit_cmd = unit_cmd.replace("/var/log/docker-manager/os-7.log", str(log))
    stub = (
        'systemd-run() { while [ "${1#--}" != "$1" ]; do '
        'case $1 in --setenv=*) export "${1#--setenv=}";; esac; shift; done; "$@"; }; '
    )
    subprocess.run(["bash", "-c", stub + unit_cmd], check=True)
    assert log.read_text() == "first\nsecond\n@@docker-manager-exit 4@@\n"


class SweepContainers:
    def __init__(self, items, fail=False):
        self.items = items
        self.fail = fail
        self.filters = None

    def list(self, all=False, filters=None):
        if self.fail:
            raise docker.errors.APIError("socket gone")
        self.all, self.filters = all, filters
        return self.items


class SweepClient:
    def __init__(self, containers):
        self.containers = containers


def test_remove_exited_helpers_removes_only_exited_host_exec_helpers():
    a, b = FakeHelper(), FakeHelper()
    containers = SweepContainers([a, b])
    hostexec.remove_exited_helpers(SweepClient(containers))
    assert containers.all is True
    assert containers.filters == {
        "label": ["docker-manager.helper=host-exec"], "status": "exited"}
    assert a.removed_with is not None and b.removed_with is not None


def test_remove_exited_helpers_never_raises():
    class Stubborn(FakeHelper):
        def remove(self, **kw):
            raise docker.errors.APIError("in use")

    kept = FakeHelper()
    hostexec.remove_exited_helpers(SweepClient(SweepContainers([Stubborn(), kept])))
    assert kept.removed_with is not None  # one failure doesn't stop the rest
    hostexec.remove_exited_helpers(SweepClient(SweepContainers([], fail=True)))


async def test_upgrade_job_row_stays_running_while_docker_is_gone_until_shutdown(monkeypatch, tmp_path):
    """The Critical flow at job level: Docker restarting kills the follower and the dashboard
    is then stopped. The job must not fail meanwhile, and the row must be left running for
    start-up to pick up (tested in test_os_routes)."""
    import contextlib

    from app import osupdates
    from app.jobs import JobRunner
    from app.store import Store

    store = Store(str(tmp_path / "t.db"))
    runner = JobRunner(store)
    first = BrokenStream([b"Unpacking docker-ce (5:27.4.0)\n"])
    down = HostExecError("Couldn't start the helper container: Connection refused")
    followers = [first]

    def start(client, image, script, env=None):
        if followers:
            return followers.pop(0)
        raise down

    def run(*a, **k):
        raise down

    monkeypatch.setattr("app.hostexec.start_unit", lambda *a, **k: None)
    monkeypatch.setattr("app.hostexec.start_helper", start)
    monkeypatch.setattr("app.hostexec.run_on_host", run)
    monkeypatch.setattr("app.hostexec.RETRY_FIRST", 0.01)
    monkeypatch.setattr("app.hostexec.RETRY_MAX", 0.01)
    job_id = runner.submit("os_upgrade", "server", "admin@example.com",
                           osupdates.os_job(object(), "img", "apt", "os_upgrade"))
    await asyncio.sleep(0.3)
    assert store.get_job(job_id).status == "running"
    assert first.removed
    task = runner._task
    task.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await task
    job = store.get_job(job_id)
    assert job.status == "running"
    assert "Unpacking docker-ce" in job.log
    assert "Lost the server's log – following it again" in job.log
