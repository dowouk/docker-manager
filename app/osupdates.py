"""Server OS updates: read what apt and dnf say is waiting.

The parsers are deliberately tolerant: a line they don't recognise is ignored,
never an error, so odd output can't break the page. `refresh` runs the listing on
the server and remembers the result; `os_job` makes a change there.
"""
import asyncio
import json
import re
from collections.abc import Awaitable, Callable
from dataclasses import asdict, dataclass
from datetime import datetime
from typing import Literal

import requests

from app import hostexec
from app.jobs import JobContext
from app.store import Store, _from_iso, _to_iso
from app.updaters import UpdateFailed

Manager = Literal["apt", "dnf"]


@dataclass(frozen=True)
class Package:
    name: str
    current: str | None
    new: str | None
    repo: str | None


# Version stops at a space or ")"; the repo is the next word, unless it is the "[arch]".
_APT_INST = re.compile(r"^Inst (\S+)(?: \[([^\]]+)\])? \(([^\s)]+)(?: ([^\s,()\[\]]+))?")
_APT_REMV = re.compile(r"^Remv (\S+) \[([^\]]+)\]")


def parse_apt_simulate(output: str) -> tuple[list[Package], list[Package]]:
    """`apt-get -s ...` output -> (installs or upgrades, removals)."""
    upgrades: list[Package] = []
    removals: list[Package] = []
    for line in output.splitlines():
        m = _APT_INST.match(line)
        if m:
            name, old, new, repo = m.groups()
            upgrades.append(Package(name, old, new, repo))
            continue
        m = _APT_REMV.match(line)
        if m:
            removals.append(Package(m.group(1), m.group(2), None, None))
    return upgrades, removals


# Any arch (riscv64, x86_64_v2, …): rows are anchored by their column position or ".arch".
_ARCH = r"[A-Za-z0-9_]+"
_DNF4_ROW = re.compile(rf"^(\S+)\.({_ARCH})\s+(\S+)\s+(\S+)\s*$")
_DNF4_NAME_ONLY = re.compile(rf"^\S+\.{_ARCH}\s*$")
_DNF4_TAIL = re.compile(r"^\s+(\S+)\s+(\S+)\s*$")
_DNF5_ROW = re.compile(rf"^\s+(\S+)\s+({_ARCH})\s+(\S+)\s+(\S+)\s*$")


def parse_dnf_check_update(output: str) -> list[Package]:
    """`dnf check-update` output (dnf4 or dnf5) -> the packages waiting."""
    packages: list[Package] = []
    lines = output.splitlines()
    i = 0
    while i < len(lines):
        line = lines[i]
        i += 1
        if line.lower().startswith("obsoleting packages"):
            break
        m = _DNF4_ROW.match(line)
        if m:
            packages.append(Package(m.group(1), None, m.group(3), m.group(4)))
            continue
        if _DNF4_NAME_ONLY.match(line) and i < len(lines):
            tail = _DNF4_TAIL.match(lines[i])
            if tail:
                name = line.strip().rsplit(".", 1)[0]
                packages.append(Package(name, None, tail.group(1), tail.group(2)))
                i += 1
            continue
        m = _DNF5_ROW.match(line)
        if m:
            packages.append(Package(m.group(1), None, m.group(3), m.group(4)))
    return packages


def parse_dnf_transaction(output: str) -> list[Package]:
    """The "Removing:" tables of `dnf ... --assumeno` output (dnf4 or dnf5)."""
    packages: list[Package] = []
    removing = False
    pending: str | None = None  # a long name dnf4 wrapped onto its own line
    for line in output.splitlines():
        if line.startswith("Transaction Summary"):
            break
        if line and not line[0].isspace():
            removing = line.startswith("Removing")
            pending = None
            continue
        if not removing:
            continue
        parts = line.split()
        if pending and len(parts) >= 3 and re.fullmatch(_ARCH, parts[0]):
            packages.append(Package(pending, parts[1], None, parts[2]))
        elif len(parts) >= 4 and re.fullmatch(_ARCH, parts[1]):
            packages.append(Package(parts[0], parts[2], None, parts[3]))
        pending = parts[0] if len(parts) == 1 else None
    return packages


def parse_os_release(text: str) -> str | None:
    """The PRETTY_NAME from /etc/os-release, unquoted."""
    for line in text.splitlines():
        if line.startswith("PRETTY_NAME="):
            value = line.split("=", 1)[1].strip()
            if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
                value = value[1:-1]
            return value or None
    return None


NOT_SUPPORTED = "Not supported on this server – it has neither apt nor dnf"
UNREADABLE = "The package manager reported updates the dashboard couldn't read – see its output"
RAW_LIMIT = 64 * 1024
BUSY = "The package manager is busy (another update may be running) – try again in a few minutes"
META_KEY = "os_status"
LIST_TIMEOUT = 600

DETECT_SCRIPT = (
    "if command -v apt-get >/dev/null 2>&1; then echo apt; "
    "elif command -v dnf >/dev/null 2>&1; then echo dnf; "
    "else echo none; fi; cat /etc/os-release 2>/dev/null"
)

# `dnf needs-restarting -r` exits 1 when a reboot is needed, so only fall back to the
# standalone tool (older dnf-utils) when dnf itself couldn't answer (exit > 1).
DNF_REBOOT_PROBE = (
    "dnf needs-restarting -r >/dev/null 2>&1; r=$?; "
    "if [ $r -gt 1 ] && command -v needs-restarting >/dev/null 2>&1; then "
    "needs-restarting -r >/dev/null 2>&1; r=$?; fi; "
    "case $r in 0) echo no;; 1) echo yes;; *) echo unknown;; esac"
)

LIST_SCRIPTS: dict[Manager, str] = {
    "apt": (
        "apt-get -q -o DPkg::Lock::Timeout=60 update >/dev/null && "
        "apt-get -s upgrade --with-new-pkgs && echo @@autoremove@@ && "
        "apt-get -s autoremove && echo @@reboot@@ && "
        "{ [ -f /var/run/reboot-required ] && echo yes || echo no; }"
    ),
    "dnf": (
        "dnf -q check-update; echo @@rc=$?@@; "
        "echo @@autoremove@@; dnf -q autoremove --assumeno 2>&1; "
        "echo @@oldkernels@@; dnf -q remove --oldinstallonly --assumeno 2>&1; "
        "echo @@reboot@@; " + DNF_REBOOT_PROBE
    ),
}


@dataclass
class OsStatus:
    checked_at: datetime
    manager: Manager | None
    os_name: str | None
    updates: list[Package]
    autoremove: list[Package]
    old_kernels: list[Package]
    reboot_needed: bool | None
    error: str | None = None
    raw: str | None = None

    def to_json(self) -> str:
        data = asdict(self)
        data["checked_at"] = _to_iso(self.checked_at)
        return json.dumps(data)

    @classmethod
    def from_json(cls, text: str) -> "OsStatus":
        data = json.loads(text)
        data["checked_at"] = _from_iso(data["checked_at"])
        for key in ("updates", "autoremove", "old_kernels"):
            data[key] = [Package(**p) for p in data[key]]
        return cls(**data)


def list_stamp(status: OsStatus) -> str:
    """Names one listing: a change form posts it back, so it acts only on what was shown."""
    return _to_iso(status.checked_at)


def load_status(store: Store) -> OsStatus | None:
    text = store.get_meta(META_KEY)
    if not text:
        return None
    try:
        return OsStatus.from_json(text)
    except (ValueError, TypeError, KeyError):
        return None


_MARKER = re.compile(r"^@@(\w+)(?:=(-?\d+))?@@\s*$")


def _sections(output: str) -> tuple[dict[str, str], dict[str, str]]:
    """Split on the @@name@@ marker lines -> (text per section, value per marker)."""
    texts: dict[str, list[str]] = {"": []}
    values: dict[str, str] = {}
    current = ""
    for line in output.splitlines():
        m = _MARKER.match(line)
        if m:
            current = m.group(1)
            texts.setdefault(current, [])
            if m.group(2) is not None:
                values[current] = m.group(2)
            continue
        texts[current].append(line)
    return {k: "\n".join(v) for k, v in texts.items()}, values


_APT_SUMMARY = re.compile(r"^(\d+) upgraded, (\d+) newly installed", re.MULTILINE)
_SECTION_ERROR = re.compile(r"^Error:|Waiting for process|Failed to|\block\b", re.MULTILINE | re.IGNORECASE)
_NOTHING_TO_DO = ("No old installonly packages", "Nothing to do")


def _section_error(text: str, parsed: list[Package]) -> str | None:
    """The error in a dnf preview section that read as an empty list, or None."""
    if parsed or any(ok in text for ok in _NOTHING_TO_DO) or not _SECTION_ERROR.search(text):
        return None
    return hostexec.last_lines(text)


@dataclass
class _Listing:
    """What a listing said. A list of None means "couldn't read it – keep the last one"."""
    updates: list[Package]
    autoremove: list[Package] | None
    old_kernels: list[Package] | None
    reboot_needed: bool | None
    error: str | None = None  # with every list None: the whole listing failed


def _whole_failure(error: str) -> _Listing:
    return _Listing([], None, None, None, error)


def _parse_listing(manager: Manager, rc: int, output: str) -> _Listing:
    sections, values = _sections(output)
    if manager == "apt":
        if rc != 0:
            busy = "Could not get lock" in output or "is held by process" in output
            return _whole_failure(BUSY if busy else hostexec.last_lines(output))
        updates, _ = parse_apt_simulate(sections[""])
        summary = _APT_SUMMARY.search(sections[""])
        if summary and int(summary.group(1)) + int(summary.group(2)) != len(updates):
            return _whole_failure(UNREADABLE)
        _, autoremove = parse_apt_simulate(sections.get("autoremove", ""))
        return _Listing(updates, autoremove, [], sections.get("reboot", "").strip() == "yes")
    check_rc = int(values["rc"]) if "rc" in values else rc
    if check_rc not in (0, 100):
        return _whole_failure(hostexec.last_lines(sections[""] or output))
    updates = parse_dnf_check_update(sections[""]) if check_rc == 100 else []
    if check_rc == 100 and not updates:
        return _whole_failure(UNREADABLE)
    listing = _Listing(updates, None, None,
                       {"yes": True, "no": False}.get(sections.get("reboot", "").strip()))
    errors = []
    for key, attr in (("autoremove", "autoremove"), ("oldkernels", "old_kernels")):
        text = sections.get(key, "")
        packages = parse_dnf_transaction(text)
        error = _section_error(text, packages)
        if error:
            errors.append(error)
        else:
            setattr(listing, attr, packages)
    listing.error = " | ".join(errors) or None
    return listing


def _keep_tail(output: str) -> str:
    """The raw output, cut to its last RAW_LIMIT characters (the end says most)."""
    if len(output) <= RAW_LIMIT:
        return output
    return "… (earlier output cut)\n" + output[-RAW_LIMIT:]


async def _run(client, image: str, script: str, timeout: float = 300) -> tuple[int, str]:
    return await asyncio.to_thread(hostexec.run_on_host, client, image, script, timeout)


def _failed(previous: OsStatus | None, now: datetime, manager: Manager | None,
            os_name: str | None, error: str, raw: str | None) -> OsStatus:
    """An error status that keeps whatever lists we last knew."""
    return OsStatus(
        checked_at=now,
        manager=manager or (previous.manager if previous else None),
        os_name=os_name or (previous.os_name if previous else None),
        updates=previous.updates if previous else [],
        autoremove=previous.autoremove if previous else [],
        old_kernels=previous.old_kernels if previous else [],
        reboot_needed=previous.reboot_needed if previous else None,
        error=error,
        raw=_keep_tail(raw) if raw is not None else None,
    )


def _or_previous(packages: list[Package] | None, previous: OsStatus | None,
                 attr: str) -> list[Package]:
    if packages is not None:
        return packages
    return getattr(previous, attr) if previous else []


async def refresh(client, image: str, store: Store, now: datetime) -> OsStatus:
    """Ask the server what is waiting, remember it and return it. Never raises."""
    previous = load_status(store)
    manager: Manager | None = None
    os_name: str | None = None
    try:
        rc, output = await _run(client, image, DETECT_SCRIPT)
        first, _, rest = output.partition("\n")
        os_name = parse_os_release(rest)
        answer = first.strip()
        if answer in ("apt", "dnf"):
            manager = answer  # type: ignore[assignment]
        if answer not in ("apt", "dnf", "none") and rc != 0:
            # The script itself failed: that says nothing about the package manager.
            status = _failed(previous, now, None, None,
                             hostexec.last_lines(output) or f"exit code {rc}", output)
        elif manager is None:
            status = OsStatus(now, None, os_name, [], [], [], None, error=NOT_SUPPORTED)
        else:
            rc, output = await _run(client, image, LIST_SCRIPTS[manager], LIST_TIMEOUT)
            listing = _parse_listing(manager, rc, output)
            if listing.autoremove is None and listing.old_kernels is None and listing.error:
                status = _failed(previous, now, manager, os_name, listing.error, output)
            else:
                status = OsStatus(
                    now, manager, os_name, listing.updates,
                    _or_previous(listing.autoremove, previous, "autoremove"),
                    _or_previous(listing.old_kernels, previous, "old_kernels"),
                    listing.reboot_needed, error=listing.error, raw=_keep_tail(output))
    except (hostexec.HostExecError, requests.exceptions.RequestException, OSError) as e:
        status = _failed(previous, now, manager, os_name, str(e), None)
    store.set_meta(META_KEY, status.to_json())
    return status


Action = Literal["os_upgrade", "os_autoremove", "os_oldkernels"]
OS_KINDS: tuple[Action, ...] = ("os_upgrade", "os_autoremove", "os_oldkernels")
REATTACH_FAILED = (
    "The dashboard restarted and couldn't follow the job on the server again – check the server"
)

_APT_OPTS = (
    "-o Dpkg::Options::=--force-confdef -o Dpkg::Options::=--force-confold "
    "-o DPkg::Lock::Timeout=300"
)
ACTION_SCRIPTS: dict[tuple[Manager, Action], str] = {
    ("apt", "os_upgrade"): f"apt-get {_APT_OPTS} update && apt-get -y {_APT_OPTS} upgrade --with-new-pkgs",
    ("apt", "os_autoremove"): f"apt-get -y {_APT_OPTS} autoremove",
    ("dnf", "os_upgrade"): "dnf -y upgrade",
    ("dnf", "os_autoremove"): "dnf -y autoremove",
    ("dnf", "os_oldkernels"): "dnf -y remove --oldinstallonly",
}
APT_ENV = {"DEBIAN_FRONTEND": "noninteractive", "NEEDRESTART_MODE": "a"}
JOB_TIMEOUT = 3600
_NO_OLD_KERNELS = "No old installonly packages"


async def _follow(ctx: JobContext, client, image: str, nothing_to_do: str | None) -> None:
    """Follow the job's unit to the end; fail unless it exited 0.

    `nothing_to_do` is output that makes a non-zero exit a success (dnf exits 1 when
    there are no old kernels to remove).
    """
    seen: list[str] = []

    def log(text: str) -> None:
        seen.append(text)
        ctx.log(text)

    rc = await hostexec.follow_unit(JobContext(ctx.job_id, log), client, image, ctx.job_id,
                                    timeout=JOB_TIMEOUT)
    if rc == 0:
        return
    if nothing_to_do and nothing_to_do in "".join(seen):
        ctx.log("Nothing to remove\n")
        return
    raise UpdateFailed(f"The package manager stopped with exit code {rc} – see the log above")


def os_job(client, image: str, manager: Manager, action: Action) -> Callable[[JobContext], Awaitable[None]]:
    script = ACTION_SCRIPTS[(manager, action)]
    env = APT_ENV if manager == "apt" else {}
    nothing_to_do = _NO_OLD_KERNELS if action == "os_oldkernels" else None

    async def run(ctx: JobContext) -> None:
        ctx.log(f"Running on the server: {script}\n")
        await asyncio.to_thread(hostexec.start_unit, client, image, ctx.job_id, script, env)
        await _follow(ctx, client, image, nothing_to_do)

    return run


def reattach_job(client, image: str) -> Callable[[JobContext], Awaitable[None]]:
    """Follow an OS job that was already running when the dashboard restarted."""
    async def run(ctx: JobContext) -> None:
        ctx.log("The dashboard restarted – following the job on the server again from the start\n")
        # Which action it was isn't known here; that message only comes from
        # `dnf remove --oldinstallonly`, so it is safe to accept for any job.
        await _follow(ctx, client, image, _NO_OLD_KERNELS)

    return run
