"""Run a command on the server itself, through a short-lived helper container.

The helper is the dashboard's own image, started privileged in the host's PID
namespace. It `nsenter`s PID 1 and runs a bash script there, so the script sees
the real server (its package manager, systemd and filesystem).

A change (an upgrade) must outlive Docker restarting under it, so it runs as a
transient systemd unit writing to a log file on the server; the dashboard only
follows that file (`start_unit`, `follow_unit`).
"""
import asyncio
import contextlib
import os
import re
import shlex

import docker.errors
import requests

from app.updaters import UpdateFailed, watch_helper

HELPER_LABEL = "docker-manager.helper"
_HELPER_VALUE = "host-exec"
_HOST_PATH = "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"


class HostExecError(Exception):
    """Docker refused to start the helper; the message is shown to the user."""


def own_image(client) -> str:
    """Image ID of the dashboard's own container (the helper reuses it)."""
    try:
        return client.containers.get(os.environ["HOSTNAME"]).image.id
    except Exception as e:  # noqa: BLE001 - any failure means we can't find ourselves
        raise HostExecError("The dashboard couldn't find its own container") from e


def host_argv(script: str, env: dict[str, str] | None = None) -> list[str]:
    return [
        "nsenter", "-t", "1", "-m", "-u", "-i", "-n", "-p", "--",
        # A clean environment, like a root login's, plus whatever the caller needs.
        "env", "-i", f"PATH={_HOST_PATH}", "HOME=/root", "LANG=C.UTF-8",
        *[f"{k}={v}" for k, v in (env or {}).items()],
        "bash", "-c", script,
    ]


def start_helper(client, image: str, script: str, env: dict[str, str] | None = None):
    try:
        return client.containers.run(
            image,
            entrypoint=host_argv(script, env),
            command=[],
            detach=True,
            privileged=True,
            pid_mode="host",
            labels={HELPER_LABEL: _HELPER_VALUE},
            healthcheck={"test": ["NONE"]},
        )
    except docker.errors.DockerException as e:
        raise HostExecError(f"Couldn't start the helper container: {e}") from e


def remove_exited_helpers(client) -> None:
    """Remove helpers left behind when Docker restarted under them. Blocking, best effort.

    A Docker restart kills a running helper (such as a job's log follower) and leaves it
    as an exited container; nothing else would ever remove it.
    """
    try:
        exited = client.containers.list(
            all=True, filters={"label": [f"{HELPER_LABEL}={_HELPER_VALUE}"], "status": "exited"})
    except Exception:  # noqa: BLE001 - tidying up must never stop start-up
        return
    for c in exited:
        with contextlib.suppress(Exception):
            c.remove(force=True)


def _is_timeout(e: Exception) -> bool:
    return isinstance(e, requests.exceptions.ReadTimeout) or "timed out" in str(e).lower()


def run_on_host(client, image: str, script: str, timeout: float = 300,
                env: dict[str, str] | None = None) -> tuple[int, str]:
    """Run `script` on the host; return (exit code, stdout+stderr). Blocking.

    A timeout returns (-1, output so far + a note). The helper is always removed.
    """
    helper = start_helper(client, image, script, env)
    try:
        try:
            rc = int(helper.wait(timeout=timeout).get("StatusCode", -1))
            note = ""
        except (requests.exceptions.RequestException, OSError) as e:
            if not _is_timeout(e):
                raise
            rc, note = -1, f"Timed out after {timeout:g} s"
        output = helper.logs(stdout=True, stderr=True).decode("utf-8", errors="replace")
        return rc, output + note
    finally:
        try:
            helper.remove(force=True)
        except Exception:  # noqa: BLE001 - tidying up must not hide the result
            pass


def last_lines(output: str, n: int = 5) -> str:
    lines = [ln.strip() for ln in output.splitlines() if ln.strip()]
    return " | ".join(lines[-n:])


LOG_DIR = "/var/log/docker-manager"
EXIT_MARKER = "@@docker-manager-exit "
_EXIT_RE = re.compile(re.escape(EXIT_MARKER) + r"(-?\d+)@@")
_KEEP_LOGS = 20
# Waits between attempts to follow the job again after losing it (seconds, doubling).
RETRY_FIRST = 2
RETRY_MAX = 30
NO_SYSTEMD = "This server has no systemd-run, so the dashboard can't run updates on it safely"
NO_RESULT = (
    "The server stopped the job without reporting a result – check the server, it may have rebooted"
)


def unit_name(job_id: int) -> str:
    return f"docker-manager-os-{job_id}"


def log_path(job_id: int) -> str:
    return f"{LOG_DIR}/os-{job_id}.log"


def start_unit(client, image: str, job_id: int, script: str, env: dict[str, str]) -> None:
    """Start `script` on the server as a transient systemd unit. Blocking.

    Its output goes to `log_path(job_id)`, ending with an `EXIT_MARKER` line carrying
    its exit code. The script runs in a subshell so the whole of it is logged (not
    just the last command of an `a && b` chain) and an `exit` in it can't skip the marker.
    """
    log = shlex.quote(log_path(job_id))
    inner = f'(\n{script}\n) > {log} 2>&1; echo "{EXIT_MARKER}$?@@" >> {log}'
    setenv = "".join(f" {shlex.quote(f'--setenv={k}={v}')}" for k, v in env.items())
    host_script = (
        "command -v systemd-run >/dev/null || exit 127; "
        f"mkdir -p {LOG_DIR}; "
        # Keep the newest logs. Pruned before the unit starts, so never this job's own.
        f"ls -1t {LOG_DIR}/os-*.log 2>/dev/null | tail -n +{_KEEP_LOGS + 1} | xargs -r rm -f; "
        f"systemd-run --unit={unit_name(job_id)} --collect --property=Type=exec{setenv} "
        f"/bin/bash -c {shlex.quote(inner)}"
    )
    rc, output = run_on_host(client, image, host_script)
    if rc == 127:
        raise UpdateFailed(NO_SYSTEMD)
    if rc != 0:
        raise UpdateFailed("Couldn't start the job on the server: " + last_lines(output))


class _ExitMarkerLog:
    """Passes log text on to the job, keeping back the exit marker and noting its code.

    It is fed whole lines (`watch_helper` holds back partial ones), so a marker split
    across chunks arrives in one piece. The marker may follow output that had no
    trailing newline, so it is looked for anywhere in a line.
    """

    def __init__(self, log) -> None:
        self._log = log
        self.rc: int | None = None
        self.closed = False

    def __call__(self, text: str) -> None:
        if self.closed:  # the job has finished; a late tail must not reach it
            return
        if EXIT_MARKER in text:
            kept = []
            for line in text.splitlines(keepends=True):
                m = _EXIT_RE.search(line)
                if m:
                    self.rc = int(m.group(1))
                    line = line[:m.start()]
                kept.append(line)
            text = "".join(kept)
        if text:
            self._log(text)


_PROBE_TIMEOUT = 60
LOST_LOG = "Lost the server's log – following it again"
REREAD_LOG = "Lost the server's log – reading the whole of it again"


def _probe_script(job_id: int) -> str:
    """Is the unit still active? If not, the whole log, to look for its exit marker."""
    unit, log = unit_name(job_id), shlex.quote(log_path(job_id))
    return (f"if systemctl is-active --quiet {unit}; then echo @@active@@; "
            # No log (lost on reboot, or the unit never started) is still a clean answer.
            f"else echo @@inactive@@; cat {log} 2>/dev/null || true; fi")


async def _probe(client, image: str, job_id: int) -> str | None:
    """-> "active", the log text when the unit has stopped, or None when unsure.

    Only a clean answer counts: a probe that couldn't start, timed out or was killed
    (Docker restarting) is no proof the unit stopped.
    """
    try:
        rc, output = await asyncio.to_thread(
            run_on_host, client, image, _probe_script(job_id), _PROBE_TIMEOUT)
    except Exception:  # noqa: BLE001 - Docker unreachable: try again later
        return None
    if rc != 0:
        return None
    first, _, rest = output.partition("\n")
    if first.strip() == "@@active@@":
        return "active"
    if first.strip() == "@@inactive@@":
        return rest
    return None


async def _follow_once(ctx, client, image: str, job_id: int, wait: float) -> tuple[bool, int | None]:
    """One follower, from the start of the log -> (it started, the exit code if it saw one).

    Gives up after `wait` seconds (the caller judges what that means). The follower is
    always removed.
    """
    unit, log = unit_name(job_id), shlex.quote(log_path(job_id))
    script = (
        f"tail -n +1 -F {log} 2>/dev/null & T=$!; "
        f"while systemctl is-active --quiet {unit}; do sleep 2; done; sleep 2; kill $T"
    )
    try:
        follower = await asyncio.to_thread(start_helper, client, image, script)
    except Exception:  # noqa: BLE001 - Docker unreachable (it may be restarting)
        return False, None
    sink = _ExitMarkerLog(ctx.log)
    try:
        done = watch_helper(follower, sink, f"os-job-{job_id}-log")
        with contextlib.suppress(Exception):  # the stream broke: judged below
            await asyncio.wait_for(asyncio.shield(done), wait)
    finally:
        sink.closed = True
        with contextlib.suppress(Exception):
            await asyncio.to_thread(follower.remove, force=True)
    return True, sink.rc


async def follow_unit(ctx, client, image: str, job_id: int, timeout: float = 3600) -> int:
    """Stream the unit's log (from the start) into the job; return the unit's exit code.

    A follower ends a couple of seconds after the unit stops being active. It also ends
    early when Docker restarts under it (an upgrade of docker-ce or containerd): then,
    while the unit is still active or the server can't be asked, follow it again from
    the start (after a growing wait). Fail without a result only once the unit has
    stopped and its log has no exit marker. Cancelling (the dashboard stopping) removes
    the follower and leaves the job to be picked up on the next start.
    """
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    delay = RETRY_FIRST
    try:
        while True:
            started, rc = await _follow_once(ctx, client, image, job_id,
                                             max(deadline - loop.time(), 0))
            if rc is not None:
                return rc
            state = await _probe(client, image, job_id)
            if state is not None and state != "active":
                sink = _ExitMarkerLog(lambda _text: None)
                sink(state)
                if sink.rc is None:
                    raise UpdateFailed(NO_RESULT)
                # The end of the log was missed: put it in the job (its text can matter).
                ctx.log(f"{REREAD_LOG}\n")
                _ExitMarkerLog(ctx.log)(state)
                return sink.rc
            if loop.time() + delay >= deadline:
                raise asyncio.TimeoutError
            if started:
                ctx.log(f"{LOST_LOG}\n")
            await asyncio.sleep(delay)
            delay = min(max(delay * 2, RETRY_FIRST), RETRY_MAX)
    except asyncio.TimeoutError:
        raise UpdateFailed(
            f"Still running on the server after {timeout / 60:g} minutes – see unit {unit_name(job_id)} there"
        ) from None
