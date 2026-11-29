"""Run a command on the server itself, through a short-lived helper container.

The helper is the dashboard's own image, started privileged in the host's PID
namespace. It `nsenter`s PID 1 and runs a bash script there, so the script sees
the real server (its package manager, systemd and filesystem).
"""
import os

import docker.errors
import requests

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
