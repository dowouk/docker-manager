"""Presentation helpers for the dashboard: pure functions, no I/O.

Every container gets one *state* that drives the filter buttons, the stat cards
and the "Needs attention" cards, so the numbers on the page always agree:

- "error"     – the check failed
- "update"    – a newer build, or a newer minor or major version, is available
- "current"   – up to date
- "unchecked" – can't be checked: a local image, or one pinned by digest. Neutral:
                not a problem, and left out of the fleet-health percentage.
- "not_watched" – switched off by a watch rule. Neutral, like "unchecked".
"""
import re
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime

from app.checker import CheckResult, ContainerStatus, MailcowStatus, Status
from app.imageref import parse_image_ref
from app.images import human_size, plural
from app.osupdates import NOT_SUPPORTED, OsStatus, Package
from app.prefetch import State

BUILD_UPDATE = (Status.NEWER_BUILD, Status.PULLED_NOT_RECREATED)
_ORDER = {"update": 0, "error": 1, "current": 2, "unchecked": 3, "not_watched": 4}


def has_update(cs: ContainerStatus) -> bool:
    return cs.status in BUILD_UPDATE or bool(cs.minor_update or cs.major_update)


def row_state(cs: ContainerStatus) -> str:
    if cs.status == Status.NOT_WATCHED:
        return "not_watched"
    if cs.status == Status.NOT_CHECKABLE:
        return "unchecked"
    if cs.status == Status.ERROR:
        return "error"
    if has_update(cs):
        return "update"
    return "current"


def control_actions(cs: ContainerStatus) -> list[str]:
    """Restart/Stop/Start offered for one container: compose services only, never this
    dashboard (stopping it would take the page down with no way back)."""
    c = cs.container
    if not cs.updatable or c.is_self or not c.service:
        return []
    if c.state == "running":
        # Stopping the proxy in front of the dashboard would cut off this page.
        return ["restart"] if cs.fronts_dashboard else ["restart", "stop"]
    if c.state == "exited":
        return ["start"]
    return []


def config_editable(cs: ContainerStatus) -> bool:
    """Whether "Edit config" is offered: compose containers whose files compose recorded."""
    c = cs.container
    return bool(c.project and c.working_dir and c.config_files)


def filter_state(cs: ContainerStatus) -> str:
    """Space-separated tokens the dashboard filters match on (`data-state`)."""
    state = row_state(cs)
    tokens = {"update": ["needs-update"], "error": ["error"], "current": ["up-to-date"],
              "unchecked": ["not-checkable"], "not_watched": ["not-watched"]}[state]
    if cs.major_update:
        tokens = tokens + ["major"]
    if cs.container.state != "running":
        tokens = tokens + ["stopped"]
    return " ".join(tokens)


def has_layout_data(result: CheckResult | None) -> bool:
    """Whether the check result carries file-layout findings (the Layout chip needs them)."""
    return bool(result is not None and getattr(result, "layout", None))


def layout_problems(result: CheckResult | None, cs: ContainerStatus) -> int:
    """How many layout findings one container has (0 when there are none or no layout data)."""
    if result is None:
        return 0
    return sum(1 for p in getattr(result, "layout", None) or [] if p.container == cs.container.name)


def layout_mounts(result: CheckResult | None, cs: ContainerStatus) -> int:
    """How many of them are mounts outside the compose root."""
    if result is None:
        return 0
    return sum(1 for p in getattr(result, "layout", None) or []
               if p.container == cs.container.name and p.kind in ("bind_outside", "named_volume"))


def layout_anchor(project: str | None) -> str:
    """A safe fragment id for a project's section on the Layout page."""
    if not project:
        return "~no-project"  # "~" can't come out of a slug, so no project can collide with it
    slug = re.sub(r"[^a-z0-9_-]+", "-", (project or "").lower()).strip("-")
    return slug or "~unnamed"


def hint_parts(hint: str) -> list[tuple[bool, str]]:
    """Split a hint on backticks into (is_code, text) pieces; the template escapes each one."""
    return [(i % 2 == 1, part) for i, part in enumerate(hint.split("`")) if part]


def layout_groups(problems) -> list[dict]:
    """Problems grouped by project (containers without one last), problems before notices."""
    groups: dict[str, dict] = {}
    for p in problems:
        g = groups.setdefault(p.project or "", {
            "project": p.project, "anchor": layout_anchor(p.project), "problems": []})
        g["problems"].append(p)
    for g in groups.values():
        g["problems"].sort(key=lambda p: (p.severity != "problem", p.container, p.key))
    return sorted(groups.values(), key=lambda g: (g["project"] is None, (g["project"] or "").lower()))


def mailcow_state(mc: MailcowStatus) -> str:
    if mc.error:
        return "error"
    if mc.update_available:
        return "update"
    return "current"


def by_urgency(result: CheckResult) -> list[ContainerStatus]:
    """Updates first, then problems, then what's current, then what can't be checked; by name within each."""
    return sorted(result.containers, key=lambda cs: (_ORDER[row_state(cs)], cs.container.name))


@dataclass
class Overview:
    total: int
    stacks: int
    current: int
    updates: int
    majors: int
    errors: int
    unchecked: int
    not_watched: int = 0

    @property
    def attention(self) -> int:
        return self.updates + self.errors

    @property
    def percent_current(self) -> int:
        checked = self.total - self.unchecked - self.not_watched
        return round(100 * self.current / checked) if checked else 0


def overview(result: CheckResult) -> Overview:
    states = [row_state(cs) for cs in result.containers]
    if result.mailcow:
        states.append(mailcow_state(result.mailcow))
    stacks = {cs.container.project or cs.container.name for cs in result.containers}
    return Overview(
        total=len(states),
        stacks=len(stacks) + (1 if result.mailcow else 0),
        current=states.count("current"),
        updates=states.count("update"),
        majors=sum(1 for cs in result.containers if cs.major_update),
        errors=states.count("error"),
        unchecked=states.count("unchecked"),
        not_watched=states.count("not_watched"),
    )


@dataclass
class Attention:
    """One "Needs attention" card. `cs` is None for the Mailcow and unused-images cards."""
    state: str
    badge: str
    tag: str
    name: str
    text: str
    cs: ContainerStatus | None = None


def _error_badge(cs: ContainerStatus) -> str:
    message = (cs.message or "").lower()
    if "rate limit" in message:
        return "Rate limited"
    if re.search(r"\b401\b", message):
        return "Auth failed · 401"
    return "Error"


def _registry(image_ref: str) -> str:
    try:
        return parse_image_ref(image_ref).registry
    except ValueError:
        return image_ref


def _update_card(cs: ContainerStatus) -> Attention:
    c = cs.container
    if cs.status == Status.NEWER_BUILD:
        badge, text = "Newer build", "A newer build of the same tag is ready to pull."
    elif cs.status == Status.PULLED_NOT_RECREATED:
        badge, text = "Ready", "The newer build is downloaded – updating restarts it on the new image."
    elif cs.minor_update:
        badge, text = "New version", f"Version {cs.minor_update} is available."
    else:
        badge, text = "Major version", f"Version {cs.major_update} is available – update by hand."
    return Attention("update", badge, c.image_ref, c.name, text, cs)


@dataclass(frozen=True)
class PrefetchNote:
    badge: str | None  # "16.4 ready" | "Newer build ready" | "16.4 – downloading…" | None
    text: str | None  # "Downloaded 2 h ago" | the failure line | None
    ready: bool


FAILED_AHEAD = "Couldn't download ahead – will try again at the next check"


def _ago(then: datetime, now: datetime) -> str | None:
    """"7 min", "5 h", "3 days" – or None when it was under a minute ago."""
    seconds = max(0, int((now - then).total_seconds()))
    if seconds < 60:
        return None
    if seconds < 3600:
        return f"{seconds // 60} min"
    if seconds < 86400:
        return f"{seconds // 3600} h"
    days = seconds // 86400
    return f"{days} day" if days == 1 else f"{days} days"


def prefetch_note(cs: ContainerStatus, state_for: Callable[[str], State | None],
                  now: datetime) -> PrefetchNote | None:
    """What to show under the status badge about a download-ahead; None when there's nothing to say."""
    pulled = cs.status == Status.PULLED_NOT_RECREATED
    if cs.minor_update and not pulled and cs.status != Status.NEWER_BUILD:
        try:
            key = parse_image_ref(cs.container.image_ref).with_tag(cs.minor_update)
        except ValueError:
            return None
        ready_badge, label = f"{cs.minor_update} ready", cs.minor_update
    elif cs.status in (Status.NEWER_BUILD, Status.PULLED_NOT_RECREATED):
        key, ready_badge, label = cs.container.image_ref, "Newer build ready", "Newer build"
    else:
        return None
    state = state_for(key)
    if state is None:
        return PrefetchNote(None, None, True) if pulled else None
    if state.status == "downloading":
        return PrefetchNote(f"{label} – downloading…", None, False)
    if state.status == "failed":
        return PrefetchNote(None, FAILED_AHEAD, False)
    ago = _ago(state.at, now)
    text = f"Downloaded {ago} ago" if ago else "Downloaded just now"
    return PrefetchNote(None if pulled else ready_badge, text, True)


def attention(result: CheckResult, unused_warn_gb: float = 0) -> list[Attention]:
    cards: list[Attention] = []
    mc = result.mailcow
    if mc and mailcow_state(mc) == "update":
        cards.append(Attention("update", "Update available", mc.latest_release or "mailcow", "Mailcow",
                               f"Installed {mc.current_version or 'unknown'} – the newest release is "
                               f"{mc.latest_release or 'unknown'}."))
    for cs in by_urgency(result):
        state = row_state(cs)
        if state == "update":
            cards.append(_update_card(cs))
        elif state == "error":
            text = cs.message or cs.not_updatable_reason or "The check failed."
            cards.append(Attention("error", _error_badge(cs), _registry(cs.container.image_ref),
                                   cs.container.name, text, cs))
    if mc and mailcow_state(mc) == "error":
        cards.append(Attention("error", "Error", "mailcow", "Mailcow", mc.error or "The check failed."))
    unused = result.unused_images
    if unused_warn_gb > 0 and unused and unused.size > unused_warn_gb * 1_000_000_000:
        cards.append(Attention("images", "Unused images", "", "Unused images",
                               f"{plural(unused.count, 'image')}, {human_size(unused.size)} could be freed."))
    return cards


def initials(name: str) -> str:
    """Two letters for a container tile: the first letters of the first two words,
    or the first two characters of a single word ("uptime-kuma" → "uk", "caddy" → "ca")."""
    words = [w for w in re.split(r"[-_.\s]+", name) if w]
    if not words:
        return "?"
    if len(words) >= 2 and words[1][0].isalpha():
        return (words[0][0] + words[1][0]).lower()
    return words[0][:2].lower()


def user_initials(name: str) -> str:
    # "Steve Hardy (DOWO Digital)" is SH: a bracketed company or department isn't part of the name.
    words = re.sub(r"\([^)]*\)|\[[^\]]*\]", " ", name).split() or re.sub(r"[()\[\]]", "", name).split()
    if not words:
        return "?"
    letters = words[0][0] + (words[-1][0] if len(words) > 1 else "")
    return letters.upper()


def first_name(name: str) -> str:
    words = name.split()
    return words[0] if words else "there"


def greeting(now: datetime) -> str:
    if now.hour < 12:
        return "Good morning"
    if now.hour < 18:
        return "Good afternoon"
    return "Good evening"


@dataclass(frozen=True)
class Verdict:
    """The Server page banner: one state and its headline."""
    state: str  # "unchecked" | "unsupported" | "error" | "reboot" | "updates" | "current"
    headline: str


def _unsupported(status: OsStatus) -> bool:
    return status.error == NOT_SUPPORTED


def server_verdict(status: OsStatus | None) -> Verdict:
    if status is None:
        return Verdict("unchecked", "Not checked yet")
    if _unsupported(status):
        return Verdict("unsupported", "Not supported on this server")
    if status.error:
        return Verdict("error", "Couldn't check the server")
    if status.updates:
        # Updates win over a pending reboot; the Reboot counter still shows the reboot.
        return Verdict("updates", f"{plural(len(status.updates), 'update')} waiting")
    if status.reboot_needed:
        return Verdict("reboot", "Reboot needed")
    return Verdict("current", "Server is up to date")


def _package_names(packages) -> str:
    names = [p.name for p in packages]
    text = ", ".join(names[:3])
    return f"{text} and {len(names) - 3} more" if len(names) > 3 else text


def server_attention(status: OsStatus | None) -> list[Attention]:
    """Server rows for the homepage "Needs attention" list. They use their own states ("os",
    "os-error") so the template never mistakes them for Mailcow or unused-images cards."""
    if status is None or _unsupported(status):
        return []
    if status.error:
        # The lists may be stale after a failed check, so show only the failure.
        return [Attention("os-error", "Server", "", "Couldn't check the server", status.error)]
    rows: list[Attention] = []
    if status.updates:
        rows.append(Attention("os", "OS updates", "", f"{plural(len(status.updates), 'OS update')} waiting",
                              _package_names(status.updates)))
    if status.reboot_needed:
        rows.append(Attention("os", "Reboot", "", "Reboot needed", "Restart the server to finish updating."))
    if status.autoremove:
        rows.append(Attention("os", "Autoremove", "", f"{plural(len(status.autoremove), 'package')} to autoremove",
                              _package_names(status.autoremove)))
    if status.manager == "dnf" and status.old_kernels:
        rows.append(Attention("os", "Old kernels", "", f"{plural(len(status.old_kernels), 'old kernel')} to remove",
                              _package_names(status.old_kernels)))
    return rows


def nav_counts(status: OsStatus | None, result: CheckResult | None) -> dict[str, int]:
    """Menu badge numbers; 0 means the badge is hidden."""
    server = 0
    if status is not None and not status.error:
        server = len(status.updates)
    unused = getattr(result, "unused_images", None) if result is not None else None
    return {"server": server, "images": unused.count if unused else 0}


_DOCKER_PACKAGES = ("docker-ce", "docker-ce-cli", "containerd.io", "docker.io", "containerd", "runc")


def package_tags(pkg: Package, manager: str | None) -> list[str]:
    tags = []
    if pkg.name in _DOCKER_PACKAGES or pkg.name.startswith("moby-"):
        tags.append("restarts Docker")
    if manager == "apt" and pkg.repo and "-security" in pkg.repo:
        tags.append("security")
    return tags
