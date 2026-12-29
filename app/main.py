"""FastAPI app: dashboard pages, update actions and live job logs."""
import asyncio
import contextlib
import dataclasses
import functools
import hashlib
import logging
import os
import re
import secrets
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import docker
import docker.errors
import httpx
import jinja2
from markupsafe import Markup, escape
from fastapi import Depends, FastAPI, Form, HTTPException, Request, Response
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates

from app import __version__
from app.auth import SUMMARY_PATH, RoleDenied, User, csrf_token, require_role, setup_auth, verify_csrf
from app.entra import build_oauth, check_settings, redirect_uri, setup_entra
from app.photos import Photos, setup_photos
from app.checker import CheckResult, ContainerStatus, Status, check_all
from app.compose_edit import (
    EditRefused, apply_options_change, plan_service_options, plan_tag_change,
)
from app.branding import (
    FAVICON, LOGO, Asset, UploadRejected, asset_url, branding_logo, current_asset,
    accent_style, favicon_links, remove_asset, save_asset, signin_look,
)
from app.config import Settings, get_settings
from app.notify.channels import (
    DEFAULT_EVENTS, EVENTS, Channel, ChannelError, ChannelStore,
)
from app.notify.notifier import NO_SUCH_CHANNEL, UNKNOWN_PROVIDER, Notifier
from app.notify.providers import (
    LOGIN_REFUSED, NO_ANSWER, NOT_PRIVATE, PROVIDERS, REJECTED, SMTP_PRESETS, UNREACHABLE,
    shutdown_notify_executor,
)
from app import hostexec, images, osupdates, prefetch, serverstats
from app.digest import update_count
from app.imageref import parse_image_ref
from app.inventory import ContainerInfo, container_key, detect_self_id, list_containers
from app.links import release_notes_url
from app.jobs import BUSY_MESSAGE, BusyError, JobContext, JobRunner, set_docker_config_dir
from app.layout import layout_problems
from app.mailcow import NO_HOST_ACCESS, check_mailcow, run_capture, update_mailcow
from app.keys import KeyUnusable, load_secret_box
from app.registry import RegistryClient, RegistryError
from app.registry_logins import (
    logins_by_host,
    normalise_host,
    test_login,
    write_docker_config,
)
from app.roles import Role
from app.rules import RulesError, RulesStore, shutdown_tag_executor
from app import help as help_mod
from app import skips as skips_mod
from app.skips import SkipStore
from app.sessions import COOKIE, SessionStore
from app.setup import Setup, setup_routes
from app.admin_pages import setup_admin_pages
from app.signin import setup_signin
from app.users import UserStore
from app.settings_service import (
    FIELDS, KEY_UNUSABLE_MESSAGE, MAPPABLE_ROLES, WEEKDAYS, choices_for, SECTIONS, SettingsError,
    SettingsService, key_path, schedule_in_words, schedule_picker,
)
from app.store import Store
from app import stack_config
from app import view
from app.updaters import (
    UpdateFailed,
    apply_config,
    control_service,
    follow_self_update,
    remove_finished_helpers,
    start_self_update,
    stale_services,
    update_build,
    update_version,
    wait_healthy,
)

log = logging.getLogger(__name__)
_HERE = os.path.dirname(__file__)


@functools.lru_cache(maxsize=64)
def _file_hash(path: str, mtime_ns: int) -> str:
    with open(path, "rb") as f:
        return hashlib.sha256(f.read()).hexdigest()[:12]


def static_url(name: str, directory: str | None = None) -> str:
    """/static/<name>?v=<content hash>: a new release gets a new URL, so browsers never keep an old copy.

    Hashing the content rather than using the version also covers images built from main between releases.
    The hash is cached per file and modified time, so a page render costs one stat, not a read.
    """
    path = os.path.join(directory or os.path.join(_HERE, "static"), name)
    return f"/static/{name}?v={_file_hash(path, os.stat(path).st_mtime_ns)}"


_END = "__END__:"
CHANGE_KINDS = {"settings": "Settings", "signin": "Sign-in", "account": "Account",
                "users": "Users", "config": "Config files"}
GLANCE_DISK_MAX_AGE = timedelta(minutes=10)  # older disk readings stay off the homepage
STREAM_RECHECK = 5.0  # seconds between access re-checks on an idle job-log stream

# Flash messages: only these fixed strings are ever shown (no reflected text).
# Each is (text, level); "ok" shows as a status note, "error" as an alert.
FLASH = {
    "busy": (BUSY_MESSAGE, "error"),
    "check_failed": ("The check could not be completed – see the server logs", "error"),
    "edit_refused": ("The compose file can't be edited automatically – update by hand", "error"),
    "changed": ("The compose file changed since the preview – review the change again", "error"),
    "skipped": ("Update hidden – it's listed under Skipped below", "ok"),
    "skip_removed": ("Skip removed – the update shows again", "ok"),
    "rules_saved": ("Watch settings saved – they apply from the next check", "ok"),
    "self_updated": (f"The dashboard restarted – now running version {__version__}", "ok"),
    "tidy_nothing": ("Nothing to tidy", "ok"),
    "images_failed": ("Couldn't read the images from Docker – see the server logs", "error"),
    "os_checked": ("Checked the server for updates", "ok"),
    "os_check_failed": ("Couldn't check the server for updates – see the server logs", "error"),
    "os_list_changed": ("The list changed since you opened the page – look again", "error"),
    "os_no_image": ("The dashboard couldn't find its own container, so it can't run anything "
                    "on the server – see the server logs", "error"),
}

# Same idea for the Settings page.
SETTINGS_FLASH = {
    "saved": ("Settings saved", "ok"),
    "channel_saved": ("Notification channel saved", "ok"),
    "channel_removed": ("Notification channel removed", "ok"),
    "channel_reset": ("The unreadable notification channels were removed – you can add channels again", "ok"),
    "channel_reset_refused": ("Nothing was removed – tick the box to confirm, and the channels must still be unreadable", "error"),
    "channel_unavailable": ("The notification channels can't be changed right now – see the server logs", "error"),
    "registry_saved": ("Registry login saved", "ok"),
    "registry_removed": ("Registry login removed", "ok"),
    "entra_ok": ("Microsoft sign-in settings look right", "ok"),
    "entra_failed": ("Couldn't reach Microsoft with these settings – check the tenant ID", "error"),
    "group_saved": ("Group role saved", "ok"),
    "group_removed": ("Group role removed", "ok"),
    "digest_sent": ("Digest sent", "ok"),
    "digest_nothing": ("Digest skipped – nothing to report", "ok"),
    "digest_unconfigured": ("Digest skipped – no channel gets the digest", "ok"),
    "digest_failed": ("The digest could not be sent – check the server logs", "error"),
    "logo_saved": ("Logo saved", "ok"),
    "logo_reset": ("Now using the default logo", "ok"),
    "favicon_saved": ("Favicon saved", "ok"),
    "favicon_reset": ("Now using the default icon", "ok"),
}

# Uploaded logo and favicon: served from this origin, so never sniffed, never run.
BRANDING_HEADERS = {
    "X-Content-Type-Options": "nosniff",
    "Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'; sandbox",
}

# Every reason a send can fail with, by position: the test result travels in the redirect as
# a number, never as text, so the flash can only ever show one of these.
CHANNEL_REASONS = (LOGIN_REFUSED, UNREACHABLE, REJECTED, NO_ANSWER, NOT_PRIVATE,
                   UNKNOWN_PROVIDER, NO_SUCH_CHANNEL)
CHANNEL_ID = re.compile(r"^(?:[0-9a-f]{16}|env)$")
RECIPIENT_SPLIT = re.compile(r"[,;\s]+")


def known_reason(reason: str | None) -> str:
    return reason if reason in CHANNEL_REASONS else REJECTED


STATUS_LABELS = {
    Status.UP_TO_DATE: "Up to date",
    Status.NEWER_BUILD: "Newer build available",
    Status.PULLED_NOT_RECREATED: "Newer build ready",
    Status.NOT_CHECKABLE: "Can't check",
    Status.ERROR: "Error",
    Status.NOT_WATCHED: "Not watched",
}
JOB_STATUS_LABELS = {"running": "Running", "succeeded": "Succeeded", "failed": "Failed"}
JOB_KIND_LABELS = {
    "build": "Image update",
    "project": "Project update",
    "version": "Version update",
    "mailcow": "Mailcow update",
    "self": "Dashboard self-update",
    "restart": "Restart",
    "stop": "Stop",
    "start": "Start",
    "config": "Apply config",
    "tidy": "Tidy images",
    "os_upgrade": "OS update",
    "os_autoremove": "Autoremove",
    "os_oldkernels": "Remove old kernels",
}
SELF_RESTART_WAIT = 600.0
SELF_UPDATE_GRACE = 30.0
RESTART_CHECK_WAIT = 60.0  # seconds the dashboard waits for the check after a self-update


def _short_digest(cs: ContainerStatus) -> str:
    digests = cs.container.running_repo_digests
    if not digests:
        return "–"
    return digests[0].rsplit("@", 1)[-1].removeprefix("sha256:")[:12]


async def run_check(app: FastAPI) -> CheckResult:
    """Inventory → registry check → store. Concurrent calls are serialised."""
    state = app.state
    try:
        async with state.check_lock:
            await asyncio.to_thread(remove_finished_helpers, state.docker)
            containers = await asyncio.to_thread(list_containers, state.docker, detect_self_id())
            rules_for = state.rules.snapshot()
            result = await check_all(
                containers,
                state.registry,
                state.settings,
                mailcow_check=functools.partial(
                    check_mailcow, state.settings.mailcow_dir, run_capture, state.http
                ),
                rules_for=rules_for,
            )
            result.layout = layout_problems(
                containers, state.settings, rules_for,
                state.settings.data_dir, state.settings.mailcow_dir,
            ) if state.settings.layout_check else None
            visible = None
            try:
                visible = skips_mod.visible_result(result, state.skips)[0]
                result.unused_images = (await asyncio.to_thread(
                    images.scan, state.docker, state.store, visible, datetime.now(timezone.utc),
                )).summary()
            except Exception:
                log.warning("Couldn't scan for unused images", exc_info=True)
            state.store.save_check(result.to_dict(), result.checked_at)
    except Exception:
        state.notifier.after_check(None, True)  # never raises; may alert about repeat failures
        raise
    state.notifier.after_check(result, False)
    if state.settings.prefetch_updates and visible is not None:
        try:
            # Reads compose files, so off the event loop.
            found = await asyncio.to_thread(
                prefetch.targets, visible, containers, prefetch.compose_editable)
            state.prefetcher.request(found)
        except Exception:
            log.warning("Couldn't start to download updates ahead", exc_info=True)
    return result


async def _refresh_os_locked(app: FastAPI, image: str) -> osupdates.OsStatus:
    """List what is waiting on the server, one listing at a time."""
    async with app.state.os_lock:
        return await osupdates.refresh(app.state.docker, image, app.state.store,
                                       datetime.now(timezone.utc))


async def refresh_os(app: FastAPI) -> osupdates.OsStatus | None:
    """List the server's OS updates unless a job is running. Never raises.

    Returns None when it did nothing: the runner was busy (a package manager may be at
    work), or the dashboard couldn't find its own image.
    """
    if app.state.runner.busy:
        return None
    try:
        image = await asyncio.to_thread(hostexec.own_image, app.state.docker)
        return await _refresh_os_locked(app, image)
    except Exception:  # noqa: BLE001 – the page shows the last listing
        log.exception("Couldn't check the server for OS updates")
        return None


def _latest(app: FastAPI) -> CheckResult | None:
    latest = app.state.store.latest_check()
    if not latest:
        return None
    try:
        return CheckResult.from_dict(latest[1])
    except (KeyError, TypeError, ValueError, AttributeError):
        # Saved by an older version in a different shape: treat as no check yet.
        log.warning("Ignoring a stored check that can't be read", exc_info=True)
        return None


async def _visible_now(app: FastAPI) -> CheckResult:
    """The latest check as the dashboard shows it (skipped updates cleared), checking first
    when there is none. What the Images routes protect from: never scan without it, or
    nothing is protected. Raises when the check fails."""
    result = _latest(app) or await run_check(app)
    return skips_mod.visible_result(result, app.state.skips)[0]


async def _scan_images(app: FastAPI, visible: CheckResult) -> images.ImagesReport:
    return await asyncio.to_thread(
        images.scan, app.state.docker, app.state.store, visible, datetime.now(timezone.utc))


async def _refresh_unused_images(app: FastAPI) -> None:
    """Bring the stored check's unused-images summary up to date after a tidy, so the card
    is current without a full check. Saves the same check again: no notifications."""
    latest = app.state.store.latest_check()
    if not latest:
        return
    result = CheckResult.from_dict(latest[1])
    visible = skips_mod.visible_result(result, app.state.skips)[0]
    result.unused_images = (await _scan_images(app, visible)).summary()
    app.state.store.save_check(result.to_dict(), result.checked_at)


async def _tidy_images(app: FastAPI, ctx: JobContext, ids: list[str]) -> None:
    """Delete these unused images, re-reading what is waiting to be applied first. If that
    can't be worked out, nothing is deleted."""
    latest = _latest(app)
    if latest is None:
        # Without a check there's no telling what's waiting to be applied.
        raise RuntimeError("There's no check to work out which images are waiting to "
                           "be applied, so nothing was deleted – check again and retry")
    visible = skips_mod.visible_result(latest, app.state.skips)[0]
    protected = await asyncio.to_thread(
        images.protected_ids, visible, images._image_id_for(app.state.docker))
    await images.delete_images(ctx, app.state.docker, app.state.store, ids, protected)
    try:
        await _refresh_unused_images(app)
    except Exception:  # noqa: BLE001 – the deletes stand; the next check catches up
        log.warning("Couldn't update the unused images after a tidy", exc_info=True)


AUTO_DELETE_USER = "Automatic"


async def auto_delete_images(app: FastAPI) -> int | None:
    """After a scheduled check: start a job deleting images unused for at least
    `auto_delete_days`, when turned on. Returns the job id, or None when nothing was started
    (off, nothing old enough, no check yet, or another job running – the next check retries)."""
    settings = app.state.settings
    if not settings.auto_delete_images:
        return None
    latest = _latest(app)
    if latest is None:
        return None
    visible = skips_mod.visible_result(latest, app.state.skips)[0]
    report = await _scan_images(app, visible)
    days = settings.auto_delete_days
    cutoff = datetime.now(timezone.utc) - timedelta(days=days)
    ids = [r.id for r in report.unused if r.unused_since is not None and r.unused_since <= cutoff]
    if not ids:
        return None
    noun = "unused image" if len(ids) == 1 else "unused images"
    day_word = "day" if days == 1 else "days"
    target = f"{len(ids)} {noun} (unused for {days} {day_word} or more)"
    try:
        return app.state.runner.submit(
            "tidy", target, AUTO_DELETE_USER, lambda ctx: _tidy_images(app, ctx, ids))
    except BusyError:
        log.info("A job is running, so old unused images will be deleted after the next check")
        return None


def _offers_project(result: CheckResult | None, cs: ContainerStatus) -> bool:
    """"Update whole project" only when the image is shared within the project and
    the project doesn't contain this dashboard (it can't recreate itself mid-job)."""
    project = cs.container.project
    if not result or not project:
        return False
    members = [o.container for o in result.containers if o.container.project == project]
    if any(m.is_self for m in members):
        return False
    return sum(1 for m in members if m.image_ref == cs.container.image_ref) >= 2


def _find(app: FastAPI, container_id: str) -> ContainerStatus:
    result = _latest(app)
    for cs in result.containers if result else []:
        if cs.container.id == container_id:
            return cs
    raise HTTPException(status_code=404, detail="Unknown container")


def _find_key(app: FastAPI, key: str) -> ContainerStatus:
    result = _latest(app)
    for cs in result.containers if result else []:
        if container_key(cs.container) == key:
            return cs
    raise HTTPException(status_code=404, detail="Unknown container")


def _rule_fields(rules, form: Mapping[str, str] | None, errors: dict) -> list[dict]:
    """What the watch-settings form shows: the submitted text when re-showing errors,
    else the effective value (a label's value for a field a label sets)."""
    def text(field: str):
        value = getattr(rules, field)
        return "; ".join(value) if isinstance(value, tuple) else (value or "")

    specs = [
        ("watch", "Watch this container", "bool", "Switch off to skip registry checks for it."),
        ("include_tags", "Only consider these tags", "text",
         "Patterns separated by semicolons, matched against the whole tag. Empty means all tags."),
        ("exclude_tags", "Ignore these tags", "text",
         "Patterns separated by semicolons, matched against the whole tag."),
        ("notify", "Include in the digest and Updates found", "bool",
         "Switch off to see its updates here without being told about them."),
        ("release_notes", "Release notes link", "text", "A link starting with https:// or http://."),
        ("layout_ignore", "Leave out of the layout check", "bool", "Skip the file-layout checks for it."),
    ]
    fields = []
    for name, label, kind, help_ in specs:
        locked = name in rules.from_label
        value = text(name) if form is None or locked or name not in form else form[name]
        if kind == "bool":
            value = ("yes" if getattr(rules, name) else "no") if form is None or locked or name not in form \
                else str(form[name])
        fields.append({"name": name, "label": label, "kind": kind, "help": help_,
                       "locked": locked, "value": value, "error": errors.get(name)})
    return fields


def _require_updatable(cs: ContainerStatus) -> None:
    if not cs.updatable or cs.container.is_self:
        raise HTTPException(status_code=400, detail="This container can't be updated here")


def _require_offered_tag(cs: ContainerStatus, tag: str) -> None:
    if not cs.container.service:
        raise HTTPException(status_code=400, detail="The compose service is unknown")
    if not cs.minor_update or tag != cs.minor_update:
        raise HTTPException(status_code=400, detail="That version is not offered")


def _redirect(url: str) -> RedirectResponse:
    return RedirectResponse(url, status_code=303)


def _log_task_failure(task: asyncio.Task) -> None:
    if task.cancelled():
        return
    exc = task.exception()
    if exc is not None:
        log.error("A background task failed", exc_info=exc)


def apply_registry_logins(app: FastAPI) -> None:
    """Checks use saved logins from memory; `docker compose pull` gets them through
    the credential helper named in a generated config (paths only, no secrets)."""
    state = app.state
    logins = state.settings_service.registry_logins()
    state.registry.set_logins(logins_by_host(logins))
    db_path = getattr(state.store, "path", None)
    if db_path is None:  # a store without a known file: nothing for the helper to open
        set_docker_config_dir(None)
        return
    startup = state.startup_settings
    set_docker_config_dir(write_docker_config(
        os.path.join(startup.data_dir, "docker-config"),
        [item["host"] for item in logins if isinstance(item.get("host"), str)],
        db_path,
        key_path(startup),
        state.settings.registry_auth_file,
    ))


def apply_settings(app: FastAPI) -> None:
    """Make a saved settings change take effect in the running app."""
    app.state.settings = app.state.settings_service.effective()
    app.state.oauth = build_oauth(app.state.settings)
    apply_registry_logins(app)
    app.state.templates.env.globals["server_name"] = app.state.settings.server_name
    if app.state.scheduler is not None:
        from app.scheduler import reschedule  # deferred: scheduler imports this module

        reschedule(app)


def create_app(
    settings: Settings,
    *,
    docker_client=None,
    http: httpx.AsyncClient | None = None,
    store: Store | None = None,
    runner: JobRunner | None = None,
    start_scheduler: bool = True,
    providers=None,
    settings_service: SettingsService | None = None,
) -> FastAPI:
    owns_http = http is None
    if docker_client is None:
        docker_client = docker.from_env()
    if http is None:
        http = httpx.AsyncClient(timeout=20, follow_redirects=True)
    if store is None:
        store = Store(os.path.join(settings.data_dir, "dashboard.db"))
    if runner is None:
        runner = JobRunner(store)
    # OS jobs carry on on the server while the dashboard restarts: start-up picks them up.
    self_updated = store.mark_interrupted_jobs(keep_kinds=osupdates.OS_KINDS)
    if settings_service is None:
        settings_service = SettingsService(
            settings, store, load_secret_box(key_path(settings))
        )

    @asynccontextmanager
    async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
        scheduler = None
        app.state.photos.loop = asyncio.get_running_loop()  # for lookups from worker threads
        if start_scheduler:
            from app.scheduler import build_scheduler  # deferred: scheduler imports this module

            scheduler = build_scheduler(app, app.state.settings)
            scheduler.start()
            app.state.scheduler = scheduler
        try:
            await resume_os_jobs()
        except Exception as exc:  # noqa: BLE001 - never stops start-up
            log.warning("Couldn't pick up the OS jobs left running: %s", type(exc).__name__)
        if self_updated:
            # Just replaced by a self-update: check straight away (no random delay), so the
            # dashboard no longer offers the update it just applied.
            task = asyncio.create_task(run_check(app))
            app.state.restart_check = task
            app.state.background.add(task)
            task.add_done_callback(app.state.background.discard)
            task.add_done_callback(_log_task_failure)
        try:
            yield
        finally:
            try:
                if scheduler is not None:
                    scheduler.shutdown(wait=False)
            finally:
                shutdown_notify_executor()
                shutdown_tag_executor()
                if owns_http:
                    await http.aclose()

    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None, lifespan=lifespan)
    app.state.scheduler = None
    app.state.restart_check = None
    app.state.settings_service = settings_service
    app.state.settings = settings_service.effective()
    app.state.docker = docker_client
    app.state.http = http
    app.state.startup_settings = settings
    app.state.store = store
    app.state.registry = RegistryClient(http, app.state.settings.registry_auth_file)
    apply_registry_logins(app)
    app.state.runner = runner
    # Changes on every start: the restart page compares it to tell when this process is replaced.
    app.state.boot_id = secrets.token_hex(8)
    app.state.check_lock = asyncio.Lock()
    app.state.os_lock = asyncio.Lock()
    app.state.cpu_sampler = serverstats.CpuSampler()
    app.state.disk_cache = serverstats.DiskCache()
    app.state.background = set()

    def spawn_background(coro) -> asyncio.Task:
        task = asyncio.create_task(coro)
        app.state.background.add(task)
        task.add_done_callback(app.state.background.discard)
        task.add_done_callback(_log_task_failure)
        return task

    def notify_when_finished(kind: str, target: str, user_email: str, job_id: int | None) -> None:
        """Tell the channels how a job ended, once the runner has recorded it."""
        async def wait_and_notify() -> None:
            # The runner records the final status just after the work returns: wait for it.
            if job_id is None:
                return
            for _ in range(200):
                found = app.state.store.get_job(job_id)
                if found is None or found.status != "running":
                    break
                await asyncio.sleep(0.05)
            if found is not None and found.status != "running":
                app.state.notifier.job_finished(kind, target, found.status, user_email, found.id)

        spawn_background(wait_and_notify())

    async def list_os_again(ctx: JobContext, image: str) -> None:
        """After an OS job: list what is waiting again, so the page isn't stale."""
        ctx.log("Checking the server for updates again…\n")
        try:
            await _refresh_os_locked(app, image)
        except Exception:  # noqa: BLE001 – the job's own outcome stands
            log.exception("The OS listing after a job failed")
            ctx.log("Checking the server again failed – press Check now on the Server page\n")

    async def resume_os_jobs() -> None:
        """Follow again an OS job a restart left running; it carried on on the server.

        The runner runs one job, so only the oldest such row is picked up; any others
        (and all of them, if the dashboard can't find its own image) are marked failed.
        """
        client = app.state.docker
        # Docker restarting kills a running helper (a job's log follower) and leaves it behind.
        await asyncio.to_thread(hostexec.remove_exited_helpers, client)
        rows = store.running_jobs(osupdates.OS_KINDS)
        if not rows:
            return
        try:
            image = await asyncio.to_thread(hostexec.own_image, client)
        except Exception:  # noqa: BLE001 - reported on the job rows
            log.exception("Couldn't find the dashboard's own image to follow an OS job")
            image = None
        resumed = rows[0] if image is not None else None
        for job in rows:
            if job is resumed:
                continue
            gap = "" if not job.log or job.log.endswith("\n") else "\n"
            store.append_log(job.id, gap + osupdates.REATTACH_FAILED + "\n")
            store.finish_job(job.id, "failed")
            notify_when_finished(job.kind, job.target, job.user, job.id)
        if resumed is None:
            return
        follow = osupdates.reattach_job(client, image)

        async def work(ctx: JobContext) -> None:
            try:
                await follow(ctx)
            except asyncio.CancelledError:
                raise
            except Exception:
                await list_os_again(ctx, image)
                notify_when_finished(resumed.kind, resumed.target, resumed.user, resumed.id)
                raise
            else:
                await list_os_again(ctx, image)
                notify_when_finished(resumed.kind, resumed.target, resumed.user, resumed.id)

        runner.resume(resumed.id, work)

    app.state.prefetcher = prefetch.Prefetcher(
        prefetch.run_pull,
        functools.partial(prefetch.image_present, docker_client),
        lambda: datetime.now(timezone.utc),
        platform=functools.partial(prefetch.image_platform, docker_client),
        spawn=spawn_background,
    )
    backup_dir = os.path.join(settings.data_dir, "backups")

    app.state.users = UserStore(store, settings_service._box)
    app.state.sessions = SessionStore(store)
    app.state.sessions.purge_expired()  # dead rows would otherwise pile up
    # Before anything is served: migrate old allow rules, or open first-start setup.
    app.state.setup = Setup(store, app.state.users, settings_service, settings.data_dir)
    app.state.setup.prepare(settings)
    app.state.rules = RulesStore(store)
    app.state.skips = SkipStore(store)
    app.state.channels = ChannelStore(store, settings_service._box, lambda: settings)
    app.state.channels.migrate_0_2_email()
    app.state.notifier = Notifier(
        store, app.state.channels, lambda: app.state.settings, http,
        providers if providers is not None else PROVIDERS,
        background=app.state.background, kind_labels=JOB_KIND_LABELS,
        skips_getter=lambda: app.state.skips, rules_snapshot=lambda: app.state.rules.snapshot(),
        os_status=lambda: osupdates.load_status(store))
    app.state.settings = settings_service.effective()  # the migrations may have changed it
    app.state.entra_setup_hook = app.state.setup.complete_with_entra
    app.state.setup.on_close.append(lambda: setattr(app.state, "entra_setup_hook", None))
    if not app.state.setup.is_open():
        app.state.entra_setup_hook = None
    setup_auth(app, settings, app.state.sessions, setup_open=app.state.setup.is_open)
    app.state.photos = Photos(lambda: app.state.users, lambda: app.state.http,
                              lambda: app.state.settings.gravatar)
    setup_entra(app)
    setup_photos(app)
    app.mount("/static", StaticFiles(directory=os.path.join(_HERE, "static")), name="static")

    env = jinja2.Environment(
        loader=jinja2.FileSystemLoader(os.path.join(_HERE, "templates")),
        autoescape=True,
    )

    def uk_date(dt: datetime | None) -> str:
        if dt is None:
            return "–"
        local = dt.astimezone(ZoneInfo(app.state.settings.tz))
        return f"{local.day} {local:%b %Y, %H:%M}"

    env.filters["uk_date"] = uk_date

    def uk_day(dt: datetime | None) -> str:
        if dt is None:
            return "–"
        local = dt.astimezone(ZoneInfo(app.state.settings.tz))
        return f"{local.day} {local:%b %Y}"

    env.filters["uk_day"] = uk_day
    env.filters["human_size"] = images.human_size

    def breakable(text) -> Markup:
        # Long image names wrap after / and : rather than mid-word. Escaped first.
        return Markup(str(escape(text)).replace("/", "/<wbr>").replace(":", ":<wbr>"))

    env.filters["breakable"] = breakable

    def nav_counts() -> dict[str, int]:
        """Menu badge numbers from what is already stored; never runs a check, and any failure hides them."""
        try:
            latest = _latest(app)
            counts = view.nav_counts(osupdates.load_status(app.state.store), latest)
            # The same count as the Server page's "Container updates": skipped ones left out
            counts["containers"] = (
                update_count(skips_mod.visible_result(latest, app.state.skips)[0]) if latest else 0)
            return counts
        except Exception:
            log.warning("Couldn't work out the menu badges", exc_info=True)
            return {"containers": 0, "server": 0, "images": 0}

    env.globals.update(
        nav_counts=nav_counts,
        layout_on=lambda: app.state.settings.layout_check,
        server_name=app.state.settings.server_name,
        signin_look=lambda: signin_look(app.state.settings),
        accent_style=lambda: accent_style(app.state.settings),
        branding_logo=lambda: branding_logo(app.state.settings.data_dir),
        favicon_links=lambda: favicon_links(app.state.settings.data_dir),
        app_version=__version__,
        static_url=static_url,
        current_year=lambda: datetime.now(ZoneInfo(app.state.settings.tz)).year,
        STATUS_LABELS=STATUS_LABELS,
        JOB_STATUS_LABELS=JOB_STATUS_LABELS,
        JOB_KIND_LABELS=JOB_KIND_LABELS,
        BUILD_UPDATE=view.BUILD_UPDATE,
        short_digest=_short_digest,
        container_key=container_key,
        skip_items=skips_mod.container_items,
        skip_kind_labels=skips_mod.KIND_LABELS,
        mailcow_skip_items=lambda result: [i for i in [skips_mod.mailcow_item(result)] if i],
        row_state=view.row_state,
        control_actions=view.control_actions,
        config_editable=view.config_editable,
        filter_state=view.filter_state,
        layout_problems=view.layout_problems,
        layout_mounts=view.layout_mounts,
        layout_anchor=view.layout_anchor,
        hint_parts=view.hint_parts,
        mailcow_state=view.mailcow_state,
        mailcow_needs_host=lambda mc: mc is not None and mc.error == NO_HOST_ACCESS,
        initials=view.initials,
        user_initials=view.user_initials,
        photo_url=lambda person: app.state.photos.url(person),
        Role=Role,
        can=lambda user, role: user is not None and user.role >= role,
        legacy_banner=lambda user: bool(
            user is not None and user.role == Role.ADMIN
            and app.state.settings.default_role == "admin_legacy"),
    )
    templates = Jinja2Templates(env=env)
    app.state.templates = templates
    setup_signin(app)
    setup_admin_pages(app)
    setup_routes(app)

    def render(request: Request, name: str, user: User, status_code: int = 200, **ctx):
        return templates.TemplateResponse(
            request, name, {"user": user, "csrf": csrf_token(request), **ctx},
            status_code=status_code,
        )

    def submit_job(
        kind: str, target: str, user: User, work: Callable[[JobContext], Awaitable[None]]
    ) -> int:
        """Submit a job that refreshes the dashboard afterwards. Raises BusyError."""
        job_ids: list[int] = []  # filled once the runner has accepted the job

        async def check_again(ctx: JobContext) -> None:
            # Part of the job, so it only shows as finished once the dashboard is up to date.
            ctx.log("Checking for updates again…\n")
            try:
                await run_check(app)
            except Exception:  # noqa: BLE001 – the job's own outcome stands
                log.exception("The check after a job failed")
                ctx.log("The check after this job failed – press Check now on the dashboard\n")

        async def job(ctx: JobContext) -> None:
            try:
                await work(ctx)
            except asyncio.CancelledError:
                raise
            except Exception:
                await check_again(ctx)
                raise
            else:
                await check_again(ctx)
            finally:
                notify_when_finished(kind, target, user.email, job_ids[0] if job_ids else None)

        job_id = runner.submit(kind, target, user.email, job)
        job_ids.append(job_id)
        return job_id

    def submit(
        kind: str, target: str, user: User, work: Callable[[JobContext], Awaitable[None]]
    ) -> RedirectResponse:
        try:
            job_id = submit_job(kind, target, user, work)
        except BusyError:
            return _redirect("/?msg=busy")
        return _redirect(f"/jobs/{job_id}")

    def server_glance(status: osupdates.OsStatus | None) -> dict:
        """Memory and root disk % for the homepage's Server card, from what can be read at once:
        /proc and the disks cache. Never refreshes the disks or samples the CPU; a part that
        can't be read is None."""
        glance: dict = {"memory": None, "disk": None,
                        "reboot": bool(status is not None and not status.error and status.reboot_needed)}
        try:
            glance["memory"] = round(serverstats.read_memory()["percent"])
        except Exception:  # noqa: BLE001 – no /proc (or an odd one): leave it out
            pass
        try:
            cache = app.state.disk_cache
            now = datetime.now(timezone.utc)
            if cache.stale(now) and not cache.refreshing:
                spawn_background(cache.refresh(app.state.docker))  # for the next visit; never awaited
            disks, fetched = cache.get(now)
            if fetched is not None and now - fetched <= GLANCE_DISK_MAX_AGE:
                root = next((d for d in disks or [] if d["mount"] == "/"), None)
                if root is not None:
                    glance["disk"] = round(root["percent"])
        except Exception:  # noqa: BLE001
            pass
        return glance

    @app.get("/", response_class=HTMLResponse)
    async def dashboard(request: Request, msg: str = "", user: User = Depends(require_role(Role.VIEWER))):
        pending = app.state.restart_check
        if pending is not None and not pending.done():
            # Back from a self-update: show the fresh check, not the one from before it.
            with contextlib.suppress(Exception):
                await asyncio.wait_for(asyncio.shield(pending), RESTART_CHECK_WAIT)
        result = _latest(app)
        error = None
        if result is None:
            try:
                result = await run_check(app)
            except Exception as exc:  # noqa: BLE001 – show the page even if docker is down
                log.exception("Check failed while loading the dashboard")
                error = f"The check could not be completed: {str(exc) or type(exc).__name__}"
        shown, hidden = skips_mod.visible_result(result, app.state.skips) if result else (None, [])
        if shown is not None and not app.state.settings.layout_check:
            shown = dataclasses.replace(shown, layout=None)  # switched off: no badges or chip
        rules_for = app.state.rules.snapshot()
        notes = {cs.container.id: release_notes_url(cs.container, rules_for(cs.container))
                 for cs in (shown.containers if shown else [])}
        prefetcher = app.state.prefetcher
        state_for = prefetcher.state if app.state.settings.prefetch_updates else (lambda key: None)
        now = datetime.now(timezone.utc)
        prefetch_notes = {cs.container.id: n for cs in (shown.containers if shown else [])
                          if (n := view.prefetch_note(cs, state_for, now))}
        os_status = osupdates.load_status(app.state.store)
        return render(
            request, "dashboard.html", user,
            result=shown,
            prefetch_notes=prefetch_notes,
            skipped=app.state.skips.active(),
            notes_by_id={k: v for k, v in notes.items() if v},
            has_layout=view.has_layout_data(shown),
            compose_root=app.state.settings.compose_root,
            hidden_by_id={(cs.container.id if cs else "mailcow"): sk for cs, sk in hidden},
            rows=view.by_urgency(shown) if shown else [],
            overview=view.overview(shown) if shown else None,
            attention=view.attention(shown, app.state.settings.unused_images_warn_gb) if shown else [],
            os_status=os_status,
            os_verdict=view.server_verdict(os_status),
            server_rows=view.server_attention(os_status),
            server_glance=server_glance(os_status),
            greeting=view.greeting(datetime.now(ZoneInfo(app.state.settings.tz))),
            first_name=view.first_name(user.name),
            flash=FLASH.get(msg),
            offers_project=functools.partial(_offers_project, result),
            error=error,
        )

    @app.post("/check", dependencies=[Depends(verify_csrf)])
    async def check_now(user: User = Depends(require_role(Role.OPERATOR))):
        try:
            await run_check(app)
        except Exception:  # noqa: BLE001
            log.exception("Check now failed")
            return _redirect("/?msg=check_failed")
        return _redirect("/")

    @app.post("/digest/send", dependencies=[Depends(verify_csrf)])
    async def digest_send(user: User = Depends(require_role(Role.ADMIN))):
        try:
            result = _latest(app) or await run_check(app)
        except Exception:  # noqa: BLE001
            log.exception("The check before sending the digest failed")
            return _redirect("/settings?msg=digest_failed#digest")
        outcome = await app.state.notifier.digest(result)  # never raises
        code = {
            "sent": "digest_sent",
            "skipped – nothing to report": "digest_nothing",
            "skipped – no channel gets the digest": "digest_unconfigured",
            "failed": "digest_failed",
        }[outcome]
        return _redirect(f"/settings?msg={code}#digest")

    @app.post("/containers/{container_id}/update", dependencies=[Depends(verify_csrf)])
    async def update_container(
        container_id: str, mode: str = Form(...), user: User = Depends(require_role(Role.OPERATOR))
    ):
        cs = _find(app, container_id)
        _require_updatable(cs)
        if mode not in ("build", "project"):
            raise HTTPException(status_code=400, detail="Unknown update mode")
        if mode == "project" and not _offers_project(_latest(app), cs):
            raise HTTPException(status_code=400, detail="The whole project can't be updated here")
        info = cs.container
        whole = mode == "project"
        target = info.project if whole else info.name
        def stale():
            return asyncio.to_thread(stale_services, docker_client, info, whole)

        return submit(
            mode, target, user,
            lambda ctx: update_build(ctx, info, whole_project=whole, stale=stale),
        )

    @app.post("/containers/{container_id}/control", dependencies=[Depends(verify_csrf)])
    async def control_container(
        container_id: str, action: str = Form(...), user: User = Depends(require_role(Role.OPERATOR))
    ):
        cs = _find(app, container_id)
        if action not in view.control_actions(cs):
            raise HTTPException(status_code=400, detail="That action isn't offered for this container")
        info = cs.container
        return submit(action, info.name, user, lambda ctx: control_service(ctx, info, action))

    @app.post("/containers/{container_id}/skip", dependencies=[Depends(verify_csrf)])
    async def skip_update(
        container_id: str, kind: str = Form(...), mode: str = Form(...),
        value: str = Form(""), reason: str = Form(""),
        user: User = Depends(require_role(Role.OPERATOR)),
    ):
        result = _latest(app)
        if container_id == "mailcow":
            offered = [i for i in [skips_mod.mailcow_item(result)] if i] if result else []
            if not offered:
                raise HTTPException(status_code=404, detail="Mailcow not found")
        else:
            offered = skips_mod.container_items(_find(app, container_id))
        if kind not in skips_mod.KINDS or mode not in ("skip", "snooze7", "snooze30"):
            raise HTTPException(status_code=400, detail="Unknown skip option")
        item = next((i for i in offered if i.kind == kind), None)
        if item is None:
            raise HTTPException(status_code=400, detail="That update is not offered")
        if value and value != item.value:
            raise HTTPException(status_code=400, detail="That update is not offered")
        reason = skips_mod.clean_reason(reason)
        note = f" – reason: {reason}" if reason else ""
        label = skips_mod.KIND_LABELS[kind].lower()
        if mode == "skip":
            app.state.skips.skip(item.container_key, kind, item.value, user.email, reason)
            summary = f"Skipped {label} {item.value} for {item.container_key}{note}"
        else:
            days = 7 if mode == "snooze7" else 30
            app.state.skips.snooze(item.container_key, kind, days, user.email, reason)
            summary = f"Snoozed {label} updates for {item.container_key} for {days} days{note}"
        app.state.store.add_audit(user.email, "updates", summary)
        return _redirect("/?msg=skipped")

    @app.post("/skips/{skip_id}/remove", dependencies=[Depends(verify_csrf)])
    async def remove_skip(skip_id: int, user: User = Depends(require_role(Role.OPERATOR))):
        skip = app.state.skips.remove(skip_id)
        if skip is None:
            raise HTTPException(status_code=404, detail="Unknown skip")
        what = "snooze" if skip.snoozed else "skip"
        app.state.store.add_audit(
            user.email, "updates",
            f"Removed {what} of {skips_mod.KIND_LABELS[skip.kind].lower()} for {skip.key}")
        return _redirect("/?msg=skip_removed")

    def _rules_page(request: Request, user: User, key: str, form=None, errors=None, status_code=200):
        cs = _find_key(app, key)
        rules = app.state.rules.effective(cs.container)
        return render(
            request, "container_rules.html", user, status_code=status_code,
            cs=cs, key=key, rules=rules,
            fields=_rule_fields(rules, form, errors or {}),
        )

    @app.get("/containers/{key:path}/rules", response_class=HTMLResponse)
    async def container_rules(request: Request, key: str,
                              user: User = Depends(require_role(Role.OPERATOR))):
        return _rules_page(request, user, key)

    @app.post("/containers/{key:path}/rules", dependencies=[Depends(verify_csrf)])
    async def container_rules_save(request: Request, key: str,
                                   user: User = Depends(require_role(Role.OPERATOR))):
        _find_key(app, key)
        form = {k: v for k, v in (await request.form()).items() if isinstance(v, str)}
        try:
            app.state.rules.save(key, form, user.email)
        except RulesError as exc:
            return _rules_page(request, user, key, form, exc.errors, status_code=400)
        return _redirect("/?msg=rules_saved")

    @app.get("/containers/{container_id}/version-preview", response_class=HTMLResponse)
    async def version_preview(
        request: Request, container_id: str, tag: str = "", user: User = Depends(require_role(Role.OPERATOR))
    ):
        cs = _find(app, container_id)
        _require_updatable(cs)
        _require_offered_tag(cs, tag)
        info = cs.container
        new_image = parse_image_ref(info.image_ref).with_tag(tag)
        change, refused = None, None
        try:
            change = await asyncio.to_thread(
                plan_tag_change, info.config_files, info.service, new_image
            )
        except EditRefused as exc:
            refused = str(exc)
        except OSError as exc:
            refused = f"The compose file could not be read ({exc.strerror or exc}) – update by hand"
        return render(
            request, "preview.html", user,
            cs=cs, tag=tag, new_image=new_image, change=change, refused=refused,
        )

    @app.post("/containers/{container_id}/version", dependencies=[Depends(verify_csrf)])
    async def update_container_version(
        container_id: str,
        tag: str = Form(...),
        sha: str = Form(...),
        user: User = Depends(require_role(Role.OPERATOR)),
    ):
        cs = _find(app, container_id)
        _require_updatable(cs)
        _require_offered_tag(cs, tag)
        info = cs.container
        new_image = parse_image_ref(info.image_ref).with_tag(tag)
        try:
            change = await asyncio.to_thread(
                plan_tag_change, info.config_files, info.service, new_image
            )
        except (EditRefused, OSError):
            log.exception("Version update of %s to %s refused", info.name, tag)
            return _redirect("/?msg=edit_refused")
        if change.file_sha256 != sha:
            # Only ever apply the exact diff the user saw in the preview.
            return _redirect("/?msg=changed")

        async def wait(i, t):
            return await wait_healthy(docker_client, i, t)

        return submit(
            "version", f"{info.name} → {tag}", user,
            lambda ctx: update_version(
                ctx, info, change, backup_dir, wait,
                health_timeout=app.state.settings.health_timeout_seconds,
                tz=ZoneInfo(app.state.settings.tz),
            ),
        )

    @app.post("/mailcow/update", dependencies=[Depends(verify_csrf)])
    async def mailcow_update(user: User = Depends(require_role(Role.ADMIN))):
        result = _latest(app)
        if result is None or result.mailcow is None:
            raise HTTPException(status_code=404, detail="Mailcow not found")
        return submit(
            "mailcow", "Mailcow", user, lambda ctx: update_mailcow(ctx, app.state.settings.mailcow_dir)
        )

    def _dashboard_container() -> ContainerInfo:
        result = _latest(app)
        me = next((cs for cs in result.containers if cs.container.is_self), None) if result else None
        if me is None:
            raise HTTPException(status_code=404, detail="The dashboard container was not found")
        if not me.updatable:
            raise HTTPException(status_code=400, detail="This container can't be updated here")
        return me.container

    def _restart_dashboard(request: Request, user: User, info: ContainerInfo, target: str,
                           before: Callable[[JobContext], None] | None = None,
                           steps: list[list[str]] | None = None):
        """Recreate the dashboard with a helper container, as a "self" job."""
        async def work(ctx: JobContext) -> None:
            if before is not None:
                before(ctx)
            ctx.log("Starting a helper container to pull and recreate the dashboard\n")
            try:
                helper = await asyncio.to_thread(
                    start_self_update, docker_client, info, settings.compose_root, steps
                )
            except (UpdateFailed, docker.errors.DockerException):
                log.exception("Could not start the dashboard self-update")
                raise
            ctx.log(
                "Helper started – the dashboard will restart shortly. After the restart"
                " this job is marked \"Dashboard restarted – self-update applied\".\n"
            )
            # Holds the runner (no other update starts) until the helper exits or
            # this dashboard is replaced.
            await follow_self_update(
                ctx, helper, timeout=SELF_RESTART_WAIT, grace=SELF_UPDATE_GRACE
            )

        try:
            job_id = submit_job("self", target, user, work)
        except BusyError:
            return _redirect("/?msg=busy")
        return render(
            request, "message.html", user,
            title="Updating the dashboard",
            message="Updating the dashboard – this page will refresh by itself once it's back.",
            job_id=job_id,
            await_restart=True,
            boot_id=app.state.boot_id,
        )

    @app.post("/self/update", response_class=HTMLResponse, dependencies=[Depends(verify_csrf)])
    async def self_update(request: Request, user: User = Depends(require_role(Role.ADMIN))):
        info = _dashboard_container()
        return _restart_dashboard(request, user, info, info.name)

    def _plan_mailcow_access(info: ContainerInfo):
        """(change or None, refusal message or None) for the dashboard's own compose file."""
        try:
            return plan_service_options(info.config_files, info.service), None
        except EditRefused as exc:
            return None, str(exc)
        except OSError as exc:
            return None, f"The compose file could not be read ({exc.strerror or exc}) – update by hand"

    @app.get("/mailcow/host-access", response_class=HTMLResponse)
    async def mailcow_access_preview(request: Request,
                                     user: User = Depends(require_role(Role.ADMIN))):
        info = _dashboard_container()
        change, refused = await asyncio.to_thread(_plan_mailcow_access, info)
        return render(request, "mailcow_access.html", user, change=change, refused=refused)

    @app.post("/mailcow/host-access", response_class=HTMLResponse,
              dependencies=[Depends(verify_csrf)])
    async def mailcow_access(request: Request, sha: str = Form(...),
                             user: User = Depends(require_role(Role.ADMIN))):
        info = _dashboard_container()
        change, _ = await asyncio.to_thread(_plan_mailcow_access, info)
        if change is None or change.file_sha256 != sha:
            # Only ever apply the exact diff the user saw in the preview.
            return _redirect("/?msg=changed")

        def edit(ctx: JobContext) -> None:
            try:
                backup = apply_options_change(change, backup_dir, info.project or info.name,
                                              datetime.now(ZoneInfo(app.state.settings.tz)))
            except (EditRefused, OSError) as exc:
                raise UpdateFailed(f"The compose file wasn't changed ({exc})") from exc
            ctx.log(f"Added pid: host and privileged: true to {change.path}"
                    f" (backup: {backup})\n{change.diff}\n")
            store.add_audit(user.email, "settings",
                            f"Gave the dashboard host access for Mailcow in {change.path}")

        return _restart_dashboard(request, user, info, f"{info.name} – Mailcow access", edit)

    def _stack(project: str) -> tuple[ContainerInfo, bool]:
        """A container of the project to read its compose labels from, and whether the
        project holds this dashboard."""
        result = _latest(app)
        members = [cs for cs in (result.containers if result else [])
                   if cs.container.project == project and view.config_editable(cs)]
        if not members:
            raise HTTPException(status_code=404, detail="Unknown stack")
        me = next((cs for cs in members if cs.container.is_self), None)
        # The dashboard's own container: the self-update helper runs on its image.
        return (me or members[0]).container, me is not None

    def _config_page(request: Request, user: User, project: str, files, texts=None,
                     error: str | None = None, saved: bool = False, status_code: int = 200,
                     restored=None):
        info, holds_self = _stack(project)
        result = _latest(app)
        fronts = any(cs.fronts_dashboard for cs in (result.containers if result else [])
                     if cs.container.project == project)
        return render(
            request, "stack_config.html", user, status_code=status_code,
            project=project, info=info, holds_self=holds_self, error=error, saved=saved,
            fronts_dashboard=fronts,
            files=list(zip(files, texts if texts is not None else [f.text for f in files])),
            backups=stack_config.list_backups(files, backup_dir, project), restored=restored,
        )

    @app.get("/stacks/{project}/config", response_class=HTMLResponse)
    async def stack_config_page(request: Request, project: str, msg: str = "", restore: str = "",
                                user: User = Depends(require_role(Role.OPERATOR))):
        info, _ = _stack(project)
        files = await asyncio.to_thread(stack_config.stack_files, info, settings.compose_root)
        if restore:
            # Only loads the backup into the editor: nothing is written until Save.
            try:
                backup, texts = await asyncio.to_thread(
                    stack_config.load_backup, files, backup_dir, project, restore)
            except stack_config.ConfigError as exc:
                return _config_page(request, user, project, files, error=str(exc), status_code=404)
            return _config_page(request, user, project, files, texts, restored=backup)
        return _config_page(request, user, project, files, saved=msg == "saved")

    @app.post("/stacks/{project}/config", response_class=HTMLResponse,
              dependencies=[Depends(verify_csrf)])
    async def stack_config_save(request: Request, project: str,
                                user: User = Depends(require_role(Role.OPERATOR))):
        info, holds_self = _stack(project)
        form = await request.form()
        then = form.get("then")
        if then not in ("save", "apply"):
            raise HTTPException(status_code=400, detail="Unknown action")
        files = await asyncio.to_thread(stack_config.stack_files, info, settings.compose_root)
        texts, shas = [], []
        for i, f in enumerate(files):
            text, sha = form.get(f"text_{i}"), form.get(f"sha_{i}")
            if not isinstance(sha, str) or (f.editable and not isinstance(text, str)):
                raise HTTPException(status_code=400, detail="The form doesn't match the stack's files")
            # Files that can't be edited keep what is on disk, whatever was sent.
            texts.append(stack_config.normalise(text) if f.editable else f.text)
            shas.append(sha)

        restored = form.get("restored") or ""
        if not isinstance(restored, str) or (restored and not stack_config.STAMP_RE.match(restored)):
            raise HTTPException(status_code=400, detail="Unknown backup")
        restored_from = next((b for b in stack_config.list_backups(files, backup_dir, project, None)
                              if b.stamp == restored), None) if restored else None
        if restored and restored_from is None:
            raise HTTPException(status_code=400, detail="Unknown backup")

        def again(error: str):
            return _config_page(request, user, project, files, texts, error=error, status_code=400,
                                restored=restored_from)

        if any(len(t.encode()) > stack_config.MAX_BYTES for t in texts):
            return again("A file is over 1 MB – edit it on the server")
        try:
            stack_config.check_unchanged(files, shas)
        except stack_config.ConfigError as exc:
            return again(str(exc))
        todo = stack_config.changed(files, texts)
        if not todo and then == "save":
            return _redirect(f"/stacks/{project}/config")
        if todo:
            try:
                await stack_config.validate(info, files, texts)
            except stack_config.ConfigError as exc:
                return again(f"Nothing was saved – docker compose found a problem:\n{exc}")
        if then == "apply" and app.state.runner.busy:
            return again(BUSY_MESSAGE + " – nothing was saved")
        if todo:
            try:
                summary, diff = await asyncio.to_thread(
                    stack_config.save, files, texts, backup_dir, project,
                    datetime.now(ZoneInfo(app.state.settings.tz)))
            except stack_config.ConfigError as exc:
                return again(str(exc))
            except OSError as exc:
                log.exception("Saving the config of %s failed", project)
                return again(f"The files could not be saved ({exc.strerror or exc})")
            if restored_from is not None:
                summary += f" (restored from the backup of {restored_from.label})"
            store.add_audit(user.email, "config", summary + ("\n" + diff if diff else ""))
        if then == "save":
            return _redirect(f"/stacks/{project}/config?msg=saved")
        target = f"{project} – config"
        if holds_self:
            return _restart_dashboard(request, user, info, target, steps=[["up", "-d"]])
        return submit("config", project, user, lambda ctx: apply_config(ctx, info))

    @app.get("/jobs/{job_id}", response_class=HTMLResponse)
    async def job_page(request: Request, job_id: int, user: User = Depends(require_role(Role.OPERATOR))):
        job = store.get_job(job_id)
        if job is None:
            raise HTTPException(status_code=404, detail="Unknown job")
        return render(request, "job.html", user, job=job)

    @app.get("/jobs/{job_id}/status")
    async def job_status(job_id: int, user: User = Depends(require_role(Role.OPERATOR))):
        job = store.get_job(job_id)
        if job is None:
            raise HTTPException(status_code=404, detail="Unknown job")
        return JSONResponse({"status": job.status}, headers={"Cache-Control": "no-store"})

    @app.get("/jobs/{job_id}/stream")
    async def job_stream(request: Request, job_id: int,
                         user: User = Depends(require_role(Role.OPERATOR))):
        cookie = request.cookies.get(COOKIE)
        session_hash = SessionStore.token_hash(cookie) if cookie else None

        def still_allowed() -> bool:
            """The stream outlives the request that opened it, so re-check the account
            and the session whenever something is about to be sent."""
            rec = app.state.users.get(user.id)
            if rec is None or rec.disabled or session_hash is None:
                return False
            try:
                if Role(rec.role) < Role.OPERATOR:
                    return False
            except ValueError:
                return False
            return store.session_get(session_hash) is not None

        async def events() -> AsyncIterator[str]:
            async for chunk in runner.subscribe(job_id, idle=STREAM_RECHECK):
                if not still_allowed():
                    return
                if chunk is None:  # idle: nothing to send, the check above was the point
                    continue
                if chunk.startswith(_END):
                    yield f"event: end\ndata: {chunk[len(_END):]}\n\n"
                    return
                lines = chunk.splitlines() or [""]
                yield "".join(f"data: {line}\n" for line in lines) + "\n"

        return StreamingResponse(
            events(),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )

    def settings_fields(section: str, submitted=None, errors=None) -> list[dict]:
        """What the template needs per field. `submitted` (a re-render after an error)
        replaces non-secret values; secrets are never filled in."""
        service = app.state.settings_service
        values = service.form_values(section)
        out = []
        for f in (f for f in FIELDS if f.section == section):
            locked = service.locked(f.name)
            value = values[f.name]
            if submitted is not None and not locked and f.kind != "secret":
                value = submitted.get(f.name, "")
            out.append({
                "name": f.name, "label": f.label, "kind": f.kind, "help": f.help,
                "minimum": f.minimum, "maximum": f.maximum,
                "choices": choices_for(f, value) if f.kind == "choice" else (),
                "value": value, "locked": locked,
                "error": (errors or {}).get(f.name),
                "has_secret": f.kind == "secret" and service.has_secret(f.name),
                "unreadable": f.name in service.unreadable,
                "picker": schedule_field(f.name, value, submitted) if f.kind == "cron" else None,
            })
        return out

    def schedule_field(name: str, value: str, submitted) -> dict:
        """Days, time and mode for the schedule picker: what was sent after an error,
        otherwise read from the saved schedule (custom when it isn't days and a time)."""
        if submitted is not None and submitted.get(f"{name}_mode") in ("days", "custom"):
            return {"mode": submitted[f"{name}_mode"],
                    "days": submitted.get(f"{name}_days", "").split(","),
                    "time": submitted.get(f"{name}_time", ""),
                    "words": schedule_in_words(value)}
        picked = schedule_picker(value)
        return {"mode": "days" if picked else "custom",
                "days": picked["days"] if picked else ["mon"],
                "time": picked["time"] if picked else "08:00",
                "words": schedule_in_words(value)}

    def render_settings(
        request: Request, user: User, status_code: int = 200, *, msg: str = "",
        section: str | None = None, submitted=None, errors=None,
        registry_form=None, registry_error=None, group_form=None, group_error=None,
        branding_error=None, flash=None,
    ):
        service = app.state.settings_service
        fields = {key: settings_fields(
            key, submitted if key == section else None, errors if key == section else None,
        ) for key in SECTIONS}
        logins = service.registry_logins()  # read after the fields: it can mark them unreadable
        return render(
            request, "settings.html", user, status_code,
            sections=[(key, title, fields[key]) for key, title in SECTIONS.items()],
            section=section, tz=app.state.settings.tz, weekdays=WEEKDAYS,
            registry_logins=[{"host": i.get("host", ""), "username": i.get("username", "")}
                             for i in logins],
            registry_unreadable="registry_logins" in service.unreadable,
            registry_form=registry_form or {"host": "", "username": ""},
            registry_error=registry_error,
            redirect_uri=redirect_uri(app.state.settings),
            group_mappings=service.group_mappings(),
            group_roles=MAPPABLE_ROLES,
            group_form=group_form or {"group_id": "", "role": "viewer"},
            group_error=group_error,
            branding_error=branding_error,
            favicon_url=asset_url(app.state.settings.data_dir, FAVICON),
            channels=channel_rows(),
            channels_unreadable=app.state.channels.unreadable,
            providers=PROVIDERS,
            digest_enabled=bool(app.state.channels.subscribed("digest")),
            flash=flash or SETTINGS_FLASH.get(msg),
        )

    def channel_rows() -> list[dict]:
        rows = []
        for c in app.state.channels.list():
            provider = PROVIDERS.get(c.provider)
            last = app.state.notifier.last_result(c.id)
            status, at = "Not used yet", None
            if last is not None:
                if last.get("ok"):
                    status = "sent"
                    try:
                        at = datetime.fromisoformat(str(last.get("at")))
                    except ValueError:
                        status, at = "Not used yet", None
                else:
                    status = f"Last attempt failed – {known_reason(last.get('reason'))}"
            rows.append({
                "id": c.id, "name": c.name, "enabled": c.enabled, "readonly": c.readonly,
                "provider": provider.label if provider else c.provider,
                "recipients": ", ".join(c.recipients),
                "events": [label for key, label in EVENTS.items() if key in c.events],
                "status": status, "at": at,
                "failed": status.startswith("Last attempt failed"),
            })
        return rows

    def channel_flash(msg: str, channel: str, reason: str):
        """Test results: the name comes from the store (escaped by the template) and the
        reason from CHANNEL_REASONS by number – nothing from the query is shown."""
        if msg not in ("channel_test_ok", "channel_test_failed") or not CHANNEL_ID.match(channel):
            return None
        found = app.state.channels.get(channel)
        if found is None:
            return None
        if msg == "channel_test_ok":
            return (f"Test sent to {found.name}", "ok")
        if not (reason.isascii() and reason.isdecimal() and len(reason) <= 2
                and int(reason) < len(CHANNEL_REASONS)):
            return None
        return (f"The test couldn't be sent to {found.name} – {CHANNEL_REASONS[int(reason)]}",
                "error")

    @app.get("/settings", response_class=HTMLResponse)
    async def settings_page(
        request: Request, msg: str = "", channel: str = "", reason: str = "",
        user: User = Depends(require_role(Role.ADMIN)),
    ):
        return render_settings(request, user, msg=msg, flash=channel_flash(msg, channel, reason))

    # The fixed paths below are declared before /settings/{section} so they win.
    # -- notification channels ---------------------------------------------------------------
    def sync_digest() -> None:
        if app.state.scheduler is not None:
            from app.scheduler import sync_digest_job  # deferred: scheduler imports this module

            try:
                sync_digest_job(app)
            except Exception as exc:  # noqa: BLE001 – the change is saved; don't 500 over scheduling
                log.warning("Rescheduling the digest failed (%s)", type(exc).__name__)

    def channel_or_404(channel_id: str, *, editable: bool = True) -> Channel:
        found = app.state.channels.get(channel_id) if CHANNEL_ID.match(channel_id) else None
        if found is None or (editable and found.readonly):
            raise HTTPException(status_code=404)
        return found

    def render_channel_form(
        request: Request, user: User, provider_key: str, status_code: int = 200, *,
        channel: Channel | None = None, submitted=None, errors=None,
    ):
        provider = PROVIDERS[provider_key]
        if submitted is not None:
            values = {"name": submitted.get("name", ""), "recipients": submitted.get("recipients", ""),
                      "events": set(submitted.getlist("events")),
                      "enabled": submitted.get("enabled") == "on"}
        elif channel is not None:
            values = {"name": channel.name, "recipients": ", ".join(channel.recipients),
                      "events": set(channel.events), "enabled": channel.enabled}
        else:
            values = {"name": "", "recipients": "", "events": set(DEFAULT_EVENTS), "enabled": True}
        fields = []
        for f in provider.fields:
            if f.kind == "secret":
                value = ""
            elif submitted is not None:
                value = submitted.get(f.name, "")
            elif channel is not None and channel.provider == provider_key:
                value = channel.config.get(f.name, "")
            else:
                value = f.default
            fields.append({
                "name": f.name, "label": f.label, "kind": f.kind, "help": f.help,
                "choices": f.choices, "value": value, "error": (errors or {}).get(f.name),
                "has_secret": f.kind == "secret" and channel is not None
                and channel.provider == provider_key
                and app.state.channels.has_secret(channel.id, f.name),
            })
        return render(
            request, "channel_form.html", user, status_code,
            provider=provider, channel=channel, values=values, fields=fields,
            events=EVENTS, errors=errors or {},
            presets=SMTP_PRESETS if provider_key == "smtp" else {},
        )

    @app.get("/settings/channels/new", response_class=HTMLResponse)
    async def channel_new(request: Request, provider: str = "",
                          user: User = Depends(require_role(Role.ADMIN))):
        if provider not in PROVIDERS:
            raise HTTPException(status_code=404)
        return render_channel_form(request, user, provider)

    @app.get("/settings/channels/{channel_id}", response_class=HTMLResponse)
    async def channel_edit(channel_id: str, request: Request,
                           user: User = Depends(require_role(Role.ADMIN))):
        found = channel_or_404(channel_id)
        if found.provider not in PROVIDERS:
            raise HTTPException(status_code=404)
        return render_channel_form(request, user, found.provider, channel=found)

    async def save_channel(request: Request, user: User, existing: Channel | None):
        form = await request.form()
        provider_key = existing.provider if existing else str(form.get("provider") or "")
        if provider_key not in PROVIDERS:
            raise HTTPException(status_code=404)
        candidate = Channel(
            existing.id if existing else "", str(form.get("name") or ""), provider_key, {},
            [r for r in RECIPIENT_SPLIT.split(str(form.get("recipients") or "")) if r],
            {str(e) for e in form.getlist("events")}, form.get("enabled") == "on",
        )
        config = {f.name: str(form.get(f.name) or "") for f in PROVIDERS[provider_key].fields}
        try:
            app.state.channels.save(candidate, config, user.email)
        except ChannelError as err:
            return render_channel_form(request, user, provider_key, 400, channel=existing,
                                       submitted=form, errors=err.errors)
        sync_digest()
        return _redirect("/settings?msg=channel_saved#notifications")

    @app.post("/settings/channels", dependencies=[Depends(verify_csrf)])
    async def channel_create(request: Request, user: User = Depends(require_role(Role.ADMIN))):
        return await save_channel(request, user, None)

    @app.post("/settings/channels/reset-unreadable", dependencies=[Depends(verify_csrf)])
    async def channel_reset_unreadable(
        confirm: str = Form(""), user: User = Depends(require_role(Role.ADMIN)),
    ):
        if not confirm or not app.state.channels.reset_unreadable(user.email):
            return _redirect("/settings?msg=channel_reset_refused#notifications")
        sync_digest()
        return _redirect("/settings?msg=channel_reset#notifications")

    @app.post("/settings/channels/{channel_id}", dependencies=[Depends(verify_csrf)])
    async def channel_update(channel_id: str, request: Request,
                             user: User = Depends(require_role(Role.ADMIN))):
        return await save_channel(request, user, channel_or_404(channel_id))

    @app.post("/settings/channels/{channel_id}/delete", dependencies=[Depends(verify_csrf)])
    async def channel_delete(channel_id: str, user: User = Depends(require_role(Role.ADMIN))):
        channel_or_404(channel_id)
        try:
            app.state.channels.delete(channel_id, user.email)
        except ChannelError:
            return _redirect("/settings?msg=channel_unavailable#notifications")
        sync_digest()
        return _redirect("/settings?msg=channel_removed#notifications")

    @app.post("/settings/channels/{channel_id}/test", dependencies=[Depends(verify_csrf)])
    async def channel_test(channel_id: str, user: User = Depends(require_role(Role.ADMIN))):
        channel_or_404(channel_id, editable=False)  # the environment channel can be tested
        reason = await app.state.notifier.test(channel_id)
        if reason is None:
            return _redirect(f"/settings?msg=channel_test_ok&channel={channel_id}#notifications")
        code = CHANNEL_REASONS.index(known_reason(reason))
        return _redirect(
            f"/settings?msg=channel_test_failed&channel={channel_id}&reason={code}#notifications")

    @app.post("/settings/registries", dependencies=[Depends(verify_csrf)])
    async def settings_registry_add(
        request: Request,
        host: str = Form(""),
        username: str = Form(""),
        password: str = Form(""),
        user: User = Depends(require_role(Role.ADMIN)),
    ):
        def refuse(message: str):
            return render_settings(
                request, user, 400, section="registries", registry_error=message,
                registry_form={"host": host.strip(), "username": username.strip()},
            )

        try:
            registry = normalise_host(host)
        except ValueError:
            return refuse("Enter a registry host, for example ghcr.io")
        username = username.strip()
        if not username or not password:
            return refuse("Enter a username and password")
        try:
            await test_login(app.state.http, registry, username, password)
        except RegistryError as exc:  # fixed messages only
            return refuse(str(exc))
        service = app.state.settings_service
        logins = [i for i in service.registry_logins() if i.get("host") != registry]
        logins.append({"host": registry, "username": username, "password": password})
        try:
            service.save_registry_logins(logins, user.email, f"Registry login {registry} added")
        except KeyUnusable:
            return refuse(KEY_UNUSABLE_MESSAGE)
        apply_settings(app)
        return _redirect("/settings?msg=registry_saved#registries")

    @app.post("/settings/registries/{host:path}/delete", dependencies=[Depends(verify_csrf)])
    async def settings_registry_delete(host: str, user: User = Depends(require_role(Role.ADMIN))):
        try:
            registry = normalise_host(host)
        except ValueError:
            raise HTTPException(status_code=404, detail="Unknown registry") from None
        service = app.state.settings_service
        logins = service.registry_logins()
        kept = [i for i in logins if i.get("host") != registry]
        if len(kept) != len(logins):
            service.save_registry_logins(kept, user.email, f"Registry login {registry} removed")
            apply_settings(app)
        return _redirect("/settings?msg=registry_removed#registries")

    @app.post("/settings/signin/test", dependencies=[Depends(verify_csrf)])
    async def settings_signin_test(user: User = Depends(require_role(Role.ADMIN))):
        ok = await check_settings(app.state.http, app.state.settings)
        return _redirect(f"/settings?msg={'entra_ok' if ok else 'entra_failed'}#signin")

    @app.post("/settings/group-mappings", dependencies=[Depends(verify_csrf)])
    async def settings_group_add(
        request: Request,
        group_id: str = Form(""),
        role: str = Form(""),
        user: User = Depends(require_role(Role.ADMIN)),
    ):
        service = app.state.settings_service
        gid = group_id.strip().lower()
        mappings = [m for m in service.group_mappings() if m["group_id"].lower() != gid]
        mappings.append({"group_id": gid, "role": role})
        try:
            service.save_group_mappings(
                mappings, user.email, f"Group {gid} mapped to {MAPPABLE_ROLES.get(role, role)}")
        except ValueError as exc:  # fixed messages only
            return render_settings(
                request, user, 400, section="signin", group_error=str(exc),
                group_form={"group_id": group_id.strip(), "role": role})
        return _redirect("/settings?msg=group_saved#signin")

    @app.post("/settings/group-mappings/{group_id}/delete", dependencies=[Depends(verify_csrf)])
    async def settings_group_delete(group_id: str, user: User = Depends(require_role(Role.ADMIN))):
        service = app.state.settings_service
        gid = group_id.strip().lower()
        mappings = service.group_mappings()
        kept = [m for m in mappings if m["group_id"].lower() != gid]
        if len(kept) != len(mappings):
            service.save_group_mappings(kept, user.email, f"Group {gid} role removed")
        return _redirect("/settings?msg=group_removed#signin")

    async def branding_upload(request: Request, user: User, asset: Asset):
        # verify_csrf has already parsed the form; the file is read once, and never past the cap.
        upload = (await request.form()).get("file")
        data = b""
        if upload is not None and not isinstance(upload, str):
            data = await upload.read(asset.max_bytes + 1)
        try:
            save_asset(app.state.settings.data_dir, asset, data)
        except UploadRejected as exc:  # fixed messages only
            return render_settings(request, user, 400, section="branding",
                                   branding_error=(asset.name, str(exc)))
        store.add_audit(user.email, "settings", f"Branding: {asset.name} replaced")
        return _redirect(f"/settings?msg={asset.name}_saved#branding")

    def branding_reset(user: User, asset: Asset):
        remove_asset(app.state.settings.data_dir, asset)
        store.add_audit(user.email, "settings", f"Branding: {asset.name} reset")
        return _redirect(f"/settings?msg={asset.name}_reset#branding")

    @app.post("/settings/branding/logo", dependencies=[Depends(verify_csrf)])
    async def settings_logo(request: Request, user: User = Depends(require_role(Role.ADMIN))):
        return await branding_upload(request, user, LOGO)

    @app.post("/settings/branding/logo/reset", dependencies=[Depends(verify_csrf)])
    async def settings_logo_reset(user: User = Depends(require_role(Role.ADMIN))):
        return branding_reset(user, LOGO)

    @app.post("/settings/branding/favicon", dependencies=[Depends(verify_csrf)])
    async def settings_favicon(request: Request, user: User = Depends(require_role(Role.ADMIN))):
        return await branding_upload(request, user, FAVICON)

    @app.post("/settings/branding/favicon/reset", dependencies=[Depends(verify_csrf)])
    async def settings_favicon_reset(user: User = Depends(require_role(Role.ADMIN))):
        return branding_reset(user, FAVICON)

    def branding_file(request: Request, asset: Asset) -> Response:
        """Public (the sign-in page needs them); 404 with no upload, 304 when unchanged."""
        found = current_asset(app.state.settings.data_dir, asset)
        if found is None:
            raise HTTPException(status_code=404, headers=BRANDING_HEADERS)
        media_type, version, data = found
        etag = f'"{version}"'
        headers = {**BRANDING_HEADERS, "Cache-Control": "no-cache", "ETag": etag}
        sent = [t.strip().removeprefix("W/")
                for t in request.headers.get("if-none-match", "").split(",")]
        if etag in sent or "*" in sent:
            return Response(status_code=304, headers=headers)
        return Response(data, media_type=media_type, headers=headers)

    @app.get("/branding/logo", include_in_schema=False)
    async def branding_logo_file(request: Request):
        return branding_file(request, LOGO)

    @app.get("/branding/favicon", include_in_schema=False)
    async def branding_favicon_file(request: Request):
        return branding_file(request, FAVICON)

    @app.post("/settings/{section}", dependencies=[Depends(verify_csrf)])
    async def settings_save(
        request: Request, section: str, user: User = Depends(require_role(Role.ADMIN))
    ):
        if section not in SECTIONS:
            raise HTTPException(status_code=404, detail="Unknown settings section")
        data = await request.form()
        form = {k: v for k, v in data.items() if isinstance(v, str)}
        for f in FIELDS:  # the schedule picker's day boxes send one value each
            if f.kind == "cron" and f"{f.name}_days" in data:
                form[f"{f.name}_days"] = ",".join(
                    v for v in data.getlist(f"{f.name}_days") if isinstance(v, str))
        try:
            app.state.settings_service.save(section, form, user.email)
        except SettingsError as exc:
            return render_settings(
                request, user, 400, section=section, submitted=form, errors=exc.errors
            )
        apply_settings(app)
        return _redirect(f"/settings?msg=saved#{section}")

    @app.get("/history", response_class=HTMLResponse)
    async def history(request: Request, view: str = "", kind: str = "",
                      user: User = Depends(require_role(Role.VIEWER))):
        if view == "changes":
            if user.role < Role.ADMIN:
                raise RoleDenied()
            kind = kind if kind in CHANGE_KINDS else ""  # unknown: show everything
            return render(request, "history.html", user, view="changes", kind=kind,
                          change_kinds=CHANGE_KINDS, changes=store.list_audit(kind=kind or None))
        return render(request, "history.html", user, view="updates", jobs=store.list_jobs())

    @app.get("/layout", response_class=HTMLResponse)
    async def layout_page(request: Request, user: User = Depends(require_role(Role.VIEWER))):
        settings = app.state.settings
        result = _latest(app)
        problems = result.layout if (result and settings.layout_check) else None
        return render(
            request, "layout.html", user,
            enabled=settings.layout_check, checked=problems is not None,
            compose_root=settings.compose_root,
            groups=view.layout_groups(problems or []),
        )

    @app.get("/help", response_class=HTMLResponse)
    async def help_page(request: Request, user: User = Depends(require_role(Role.VIEWER))):
        guide = await asyncio.to_thread(help_mod.guide_html)
        return render(request, "help.html", user, guide=guide, repo=help_mod.REPO)

    def tidy_work(ids: list[str]) -> Callable[[JobContext], Awaitable[None]]:
        async def work(ctx: JobContext) -> None:
            # A check since the page was shown may have put an image on offer again.
            await _tidy_images(app, ctx, ids)
        return work

    async def images_report() -> images.ImagesReport | RedirectResponse:
        """A fresh scan for the delete routes, or where to send the user when there's none."""
        try:
            visible = await _visible_now(app)
        except Exception:  # noqa: BLE001
            log.exception("The check before deleting images failed")
            return _redirect("/images?msg=check_failed")
        try:
            return await _scan_images(app, visible)
        except Exception:  # noqa: BLE001
            log.exception("Couldn't read the images from Docker")
            return _redirect("/images?msg=images_failed")

    @app.get("/images", response_class=HTMLResponse)
    async def images_page(request: Request, msg: str = "",
                          user: User = Depends(require_role(Role.VIEWER))):
        report, error = None, None
        try:
            visible = await _visible_now(app)
        except Exception as exc:  # noqa: BLE001 – show the page even if docker is down
            log.exception("Check failed while loading the Images page")
            error = f"The check could not be completed: {str(exc) or type(exc).__name__}"
        else:
            try:
                report = await _scan_images(app, visible)
            except Exception:  # noqa: BLE001
                log.exception("Couldn't read the images from Docker")
                error = FLASH["images_failed"][0]
        return render(
            request, "images.html", user,
            report=report,
            summary=report.summary() if report else None,
            can_delete=user.role >= Role.OPERATOR,
            flash=FLASH.get(msg),
            error=error,
        )

    @app.post("/images/tidy", dependencies=[Depends(verify_csrf)])
    async def images_tidy(user: User = Depends(require_role(Role.OPERATOR))):
        report = await images_report()
        if isinstance(report, RedirectResponse):
            return report
        ids = [r.id for r in report.unused]
        if not ids:
            return _redirect("/images?msg=tidy_nothing")
        noun = "unused image" if len(ids) == 1 else "unused images"
        return submit("tidy", f"{len(ids)} {noun}", user, tidy_work(ids))

    @app.post("/images/{image_id}/delete", dependencies=[Depends(verify_csrf)])
    async def image_delete(image_id: str, user: User = Depends(require_role(Role.OPERATOR))):
        report = await images_report()
        if isinstance(report, RedirectResponse):
            return report
        # Only an unused one: a protected or in-use image is never deletable this way.
        row = next((r for r in report.unused if r.id == image_id), None)
        if row is None:
            raise HTTPException(status_code=404, detail="Not an unused image")
        return submit("tidy", row.name, user, tidy_work([row.id]))

    def os_changeable(status: osupdates.OsStatus | None) -> bool:
        return bool(status is not None and status.manager
                    and status.error != osupdates.NOT_SUPPORTED)

    async def server_stats(status: osupdates.OsStatus | None) -> dict:
        """What the stats strip shows. A part that can't be read is None; never raises."""
        def proc_parts() -> dict:
            parts: dict = {}
            for key, reader in (("memory", serverstats.read_memory),
                                ("load", serverstats.read_load),
                                ("uptime", serverstats.read_uptime)):
                try:
                    parts[key] = reader()
                except Exception:  # noqa: BLE001 – no /proc (or an odd one): leave it out
                    parts[key] = None
            return parts

        try:
            percent = await app.state.cpu_sampler.percent()
            cpu_ok = True
        except Exception:  # noqa: BLE001
            percent, cpu_ok = None, False
        parts = await asyncio.to_thread(proc_parts)
        cpu = None
        if cpu_ok or parts["load"] is not None:
            cpu = {"percent": percent,
                   "load": list(parts["load"]) if parts["load"] is not None else None,
                   "cores": serverstats.cpu_count()}

        cache = app.state.disk_cache
        now = datetime.now(timezone.utc)
        if cache.stale(now) and not cache.refreshing:
            spawn_background(cache.refresh(app.state.docker))
        disks = cache.get(now)[0]

        supported = status is not None and status.manager is not None
        containers = None
        try:
            latest = _latest(app)
            if latest is not None:
                containers = update_count(skips_mod.visible_result(latest, app.state.skips)[0])
        except Exception:  # noqa: BLE001 – the rest of the strip still shows
            log.warning("Couldn't count the container updates", exc_info=True)
        return {
            "cpu": cpu,
            "memory": parts["memory"],
            "disks": disks,
            "disks_error": cache.error if disks is None else None,
            "uptime": parts["uptime"],
            "os": {"updates": len(status.updates) if supported else None,
                   "reboot_needed": status.reboot_needed if status is not None else None},
            "containers": {"updates": containers},
        }

    @app.get("/server", response_class=HTMLResponse)
    async def server_page(request: Request, msg: str = "",
                          user: User = Depends(require_role(Role.VIEWER))):
        status = osupdates.load_status(app.state.store)
        return render(
            request, "server.html", user,
            status=status,
            verdict=view.server_verdict(status),
            package_tags=view.package_tags,
            stats=await server_stats(status),
            uptime_text=serverstats.uptime_text,
            can_check=user.role >= Role.OPERATOR,
            # After a failed listing the lists shown may be out of date: nothing to act on.
            can_change=(user.role >= Role.ADMIN and os_changeable(status)
                        and not status.error),
            list_stamp=osupdates.list_stamp(status) if status else "",
            flash=FLASH.get(msg),
        )

    @app.get("/server/stats")
    async def server_stats_json(user: User = Depends(require_role(Role.VIEWER))):
        data = await server_stats(osupdates.load_status(app.state.store))
        return JSONResponse(data, headers={"Cache-Control": "no-store"})

    # Before /server/{action}, so the fixed path is never taken for an action.
    @app.post("/server/check", dependencies=[Depends(verify_csrf)])
    async def server_check(user: User = Depends(require_role(Role.OPERATOR))):
        if runner.busy:
            return _redirect("/server?msg=busy")
        if await refresh_os(app) is None:
            return _redirect("/server?msg=busy" if runner.busy else "/server?msg=os_check_failed")
        return _redirect("/server?msg=os_checked")

    @app.post("/server/{action}", dependencies=[Depends(verify_csrf)])
    async def server_change(action: str, checked_at: str = Form(""),
                            user: User = Depends(require_role(Role.ADMIN))):
        if action not in osupdates.OS_KINDS:
            raise HTTPException(status_code=404, detail="Not found")
        status = osupdates.load_status(app.state.store)
        if status is None:
            raise HTTPException(status_code=400, detail="The server hasn't been checked yet")
        if not os_changeable(status) or (status.manager, action) not in osupdates.ACTION_SCRIPTS:
            raise HTTPException(status_code=400, detail="Not supported on this server")
        # Act only on the list the Admin saw: the one the page showed, from a listing that worked.
        if status.error or checked_at != osupdates.list_stamp(status):
            return _redirect("/server?msg=os_list_changed")
        # A unit from a job the dashboard lost track of may still be running on the server.
        # A listing in progress holds os_lock; a change must not start under it.
        if (runner.busy or app.state.os_lock.locked()
                or app.state.store.running_jobs(osupdates.OS_KINDS)):
            return _redirect("/server?msg=busy")
        client = app.state.docker
        try:
            image = await asyncio.to_thread(hostexec.own_image, client)
        except hostexec.HostExecError:
            log.exception("Couldn't find the dashboard's own image for an OS job")
            return _redirect("/server?msg=os_no_image")
        change = osupdates.os_job(client, image, status.manager, action)

        async def work(ctx: JobContext) -> None:
            try:
                await change(ctx)
            except asyncio.CancelledError:
                raise
            except Exception:
                await list_os_again(ctx, image)
                raise
            else:
                await list_os_again(ctx, image)

        try:
            job_id = submit_job(action, app.state.settings.server_name, user, work)
        except BusyError:
            return _redirect("/server?msg=busy")
        return _redirect(f"/jobs/{job_id}")

    @app.api_route("/healthz", methods=["GET", "HEAD"], include_in_schema=False)
    async def healthz():
        """Liveness for the container HEALTHCHECK: public, never cached. Also the version and
        this start's random ID, which the restart page watches for a change."""
        if app.state.store.ping():
            body, status = {"status": "ok"}, 200
        else:
            body, status = {"status": "unavailable"}, 503
        body.update(version=__version__, started=app.state.boot_id)
        return JSONResponse(body, status_code=status, headers={"Cache-Control": "no-store"})

    @app.get(SUMMARY_PATH, include_in_schema=False)
    async def summary(request: Request):
        """How many updates are waiting, for the DOWO staff dashboard. Off (404) until DASHBOARD_TOKEN
        is set. Reads only what is stored; it never runs a check."""
        expected = app.state.settings.dashboard_token
        if not expected:
            raise HTTPException(status_code=404)
        scheme, _, supplied = request.headers.get("authorization", "").partition(" ")
        if scheme.lower() != "bearer" or not secrets.compare_digest(supplied.encode(), expected.encode()):
            raise HTTPException(status_code=401, detail="Unauthorised", headers={"WWW-Authenticate": "Bearer"})
        latest = _latest(app)
        if latest is None:
            raise HTTPException(status_code=503, detail="No check has finished yet")
        os_status = osupdates.load_status(app.state.store)
        # A failed OS check keeps its last lists. No manager means it isn't supported here.
        known = os_status is not None and os_status.manager is not None
        return JSONResponse({
            # The same count as the menu badge: skipped ones left out
            "container_updates": update_count(skips_mod.visible_result(latest, app.state.skips)[0]),
            "os_updates": len(os_status.updates) if known else None,
        }, headers={"Cache-Control": "no-store"})

    return app


class HealthzAccessFilter(logging.Filter):
    """Drop uvicorn access-log lines for /healthz so the 30-second probe doesn't fill the log."""

    def filter(self, record: logging.LogRecord) -> bool:
        args = record.args
        if isinstance(args, tuple) and len(args) >= 3 and isinstance(args[2], str):
            return args[2].split("?", 1)[0] != "/healthz"
        return True


def configure_logging() -> None:
    logging.basicConfig(level=logging.INFO)
    # httpx logs every request URL at INFO, and the heartbeat URL carries a secret ping token.
    for name in ("httpx", "httpcore"):
        logging.getLogger(name).setLevel(logging.WARNING)
    access = logging.getLogger("uvicorn.access")
    if not any(isinstance(f, HealthzAccessFilter) for f in access.filters):
        access.addFilter(HealthzAccessFilter())


def build_app() -> FastAPI:
    """Factory for `uvicorn --factory app.main:build_app`."""
    configure_logging()
    return create_app(get_settings())
