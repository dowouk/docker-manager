"""Server OS updates: read what apt and dnf say is waiting.

This module holds the pure parsers. They are deliberately tolerant: a line they
don't recognise is ignored, never an error, so odd output can't break the page.
"""
import re
from dataclasses import dataclass


@dataclass(frozen=True)
class Package:
    name: str
    current: str | None
    new: str | None
    repo: str | None


_APT_INST = re.compile(r"^Inst (\S+)(?: \[([^\]]+)\])? \((\S+)(?: ([^\s,)\]]+))?")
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


_ARCH = r"(?:x86_64|noarch|aarch64|arm64|armv7hl|i[3-6]86|ppc64le|s390x|src)"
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
