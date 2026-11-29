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
