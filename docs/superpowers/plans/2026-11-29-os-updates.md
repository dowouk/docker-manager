# Server OS Updates Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** A Server page that lists waiting apt/dnf updates, the reboot flag and what autoremove / old-kernel removal would delete, with Admin buttons that run those changes on the host safely.

**Architecture:** A short-lived privileged helper container (the dashboard's own image, `pid_mode="host"`) `nsenter`s PID 1 to run read-only commands on the host. Changes are handed to the host's systemd with `systemd-run`, writing to a log file that ends in an exit marker; a follower helper streams that file into the job. A dashboard restart re-attaches to a still-running unit instead of marking the job interrupted.

**Tech Stack:** Python 3.12, FastAPI, Jinja2, docker SDK, SQLite (`Store`), pytest.

**Spec:** `docs/superpowers/specs/2026-11-29-os-updates-design.md`

## Global Constraints

- UK English in all copy; en dashes (–), never em dashes.
- Commits: plain English saying what changed. No `Co-Authored-By` trailers, no "Generated with Claude Code" lines.
- Do not bump `__version__`; CHANGELOG entry goes under `[Unreleased]` (use the `dowo:changelog` skill).
- Viewer sees the page; Operator may press Check now; Admin runs Install updates / Autoremove / Remove old kernels. Every POST uses `verify_csrf`.
- Nothing runs on its own: scheduled work only lists, never changes.
- apt env for changes: `DEBIAN_FRONTEND=noninteractive NEEDRESTART_MODE=a`, options `-o Dpkg::Options::=--force-confdef -o Dpkg::Options::=--force-confold -o DPkg::Lock::Timeout=300`.
- apt upgrade command: `apt-get update && apt-get -y <opts> upgrade --with-new-pkgs`. dnf: `dnf -y upgrade`.
- Job timeout for changes: 3600 s.
- Unparseable output never fails the page: the raw output is kept and shown.
- Venv: `uv pip install --python .venv/bin/python -e '.[dev]'`; tests: `.venv/bin/pytest -q`.

## Review Focus

1. **apt lock held by unattended-upgrades during a listing** – the listing reports a readable error ("The package manager is busy…") and keeps the previous list, rather than wiping it. Test in Task 3.
2. **dnf `remove --oldinstallonly` with nothing to remove exits non-zero** – treated as an empty list, not an error. Test in Task 2/3.
3. **Docker restarts mid-upgrade** – on the next start the job re-attaches and finishes with the unit's real exit code; it is not marked "interrupted". Test in Task 5.
4. **Unit killed without writing the exit marker (reboot, OOM)** – the follower ends when the unit is no longer active and the job fails with "The server stopped the job without reporting a result". Test in Task 4.
5. **A host with neither apt nor dnf, or without systemd-run** – the page says "Not supported on this server" and no change buttons are offered; a POST is refused with 400. Tests in Tasks 3 and 6.

---

### File structure

- Create `app/hostexec.py` – running commands on the host via helper containers (one-shot, systemd unit start, follow).
- Create `app/osupdates.py` – package-manager detection, command scripts, output parsers, `OsStatus`, refresh, job work.
- Create `app/templates/server.html` – the Server page.
- Modify `app/store.py` – `mark_interrupted_jobs` leaves OS jobs running; `running_jobs(kinds)`.
- Modify `app/jobs.py` – `JobRunner.resume`.
- Modify `app/main.py` – labels, routes, startup re-attach, nav-visible globals.
- Modify `app/scheduler.py` – refresh OS status after the scheduled check.
- Modify `app/digest.py`, `app/templates/digest.html`, `app/templates/digest.txt`, `app/notify/notifier.py` – OS line.
- Modify `app/templates/base.html` – nav item.
- Modify `README.md`, `examples/*/compose.yml` comments, `CHANGELOG.md`.
- Tests: `tests/test_hostexec.py`, `tests/test_osupdates.py`, `tests/test_os_routes.py`, `tests/fixtures/os/*.txt`, additions to `tests/test_store.py`, `tests/test_jobs.py`, `tests/test_digest.py`.

---

### Task 1: Run a command on the host through a helper container

**Files:**
- Create: `app/hostexec.py`
- Test: `tests/test_hostexec.py`

**Interfaces:**
- Produces:
  - `HELPER_LABEL = "docker-manager.helper"`; helpers use value `"host-exec"`.
  - `class HostExecError(Exception)` – Docker refused to start the helper (message shown to the user).
  - `own_image(client) -> str` – image ID of the dashboard's own container (`client.containers.get(os.environ["HOSTNAME"]).image.id`); raises `HostExecError("The dashboard couldn't find its own container")` on failure.
  - `host_argv(script: str, env: dict[str, str] | None = None) -> list[str]` – `["nsenter", "-t", "1", "-m", "-u", "-i", "-n", "-p", "--", "env", "-i", "PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin", "HOME=/root", "LANG=C.UTF-8", *[f"{k}={v}" for k,v in env], "bash", "-c", script]`.
  - `start_helper(client, image: str, script: str, env=None)` – `client.containers.run(image, entrypoint=host_argv(script, env)`, `command=[]`, `detach=True`, `privileged=True`, `pid_mode="host"`, `labels={HELPER_LABEL: "host-exec"}`, `healthcheck={"test": ["NONE"]}`. Returns the container. Wraps `docker.errors.DockerException` in `HostExecError`.
  - `run_on_host(client, image: str, script: str, timeout: float = 300, env=None) -> tuple[int, str]` – start, `wait(timeout=timeout)`, read `logs()` (stdout+stderr, decoded with `errors="replace"`), always `remove(force=True)`. Timeout → `(-1, output + "Timed out after N s")`. Blocking; callers use `asyncio.to_thread`.

- [ ] **Step 1: Write failing tests** with a fake client (`FakeClient.containers.run` records kwargs and returns a `FakeHelper` with scripted `wait`/`logs`/`remove`):
  - `test_host_argv_enters_pid1_with_clean_env` – `argv[:10] == ["nsenter","-t","1","-m","-u","-i","-n","-p","--","env"]`, `"-i"` follows `env`, last two items are `"-c", script`, `"DEBIAN_FRONTEND=noninteractive"` present when passed in `env`.
  - `test_run_on_host_returns_exit_code_and_output` – wait returns `{"StatusCode": 100}`, logs `b"pkg 1.0\n"` → `(100, "pkg 1.0\n")`; run kwargs include `privileged=True`, `pid_mode="host"`, label `{"docker-manager.helper": "host-exec"}`.
  - `test_run_on_host_removes_helper_even_on_timeout` – wait raises `requests.exceptions.ReadTimeout` → rc `-1`, output ends `"Timed out after 5 s"`, `remove` called with `force=True`.
  - `test_start_helper_wraps_docker_errors` – run raises `docker.errors.APIError("nope")` → `HostExecError`.
  - `test_own_image_uses_hostname` – monkeypatch `HOSTNAME=abc`; fake `containers.get("abc").image.id == "sha256:x"` → `"sha256:x"`.
- [ ] **Step 2:** `.venv/bin/pytest tests/test_hostexec.py -q` – FAIL (module missing).
- [ ] **Step 3:** Implement `app/hostexec.py` to the interfaces above.
- [ ] **Step 4:** `.venv/bin/pytest tests/test_hostexec.py -q` – PASS.
- [ ] **Step 5:** Commit: "Run commands on the server through a short-lived helper container".

---

### Task 2: Parse apt and dnf output

**Files:**
- Create: `app/osupdates.py` (parsers and dataclasses only in this task)
- Create: `tests/fixtures/os/apt_sim_upgrade.txt`, `apt_sim_autoremove.txt`, `dnf4_check_update.txt`, `dnf5_check_update.txt`, `dnf4_autoremove.txt`, `dnf5_autoremove.txt`, `dnf_oldinstallonly.txt`, `dnf_oldinstallonly_none.txt`
- Test: `tests/test_osupdates.py`

**Interfaces:**
- Produces:
  - `@dataclass(frozen=True) class Package: name: str; current: str | None; new: str | None; repo: str | None`
  - `parse_apt_simulate(output: str) -> tuple[list[Package], list[Package]]` – `(installs_or_upgrades, removals)`. `Inst name [old] (new repo …)` → `Package(name, old, new, repo)`; `Inst name (new repo …)` (new package) → `current=None`; `Remv name [ver]` → `Package(name, ver, None, None)`. `repo` is the first word after the version inside the parentheses, with any trailing `[arch]` stripped. Lines that don't match are ignored.
  - `parse_dnf_check_update(output: str) -> list[Package]` – rows of `name.arch  version  repo`; `name` keeps `.arch` stripped (`kernel-core.x86_64` → `kernel-core`); stop at a line starting `Obsoleting Packages`; skip headers (`Last metadata expiration…`, `Updating and loading repositories:`, `Repositories loaded.`, `Available upgrades`, blank); join a row split across two lines (name alone on one line, `version repo` indented on the next). `current=None`.
  - `parse_dnf_transaction(output: str) -> list[Package]` – the "Removing:" table of `--assumeno` output (dnf4: ` name  arch  version  repo  size`; dnf5: ` name  arch  version  repo  size`). Collects rows under any section header starting `Removing` (incl. `Removing unused dependencies:`/`Removing dependent packages:`), stops at `Transaction Summary`/`Transaction Summary:`. `Package(name, version, None, repo)`.
  - `parse_os_release(text: str) -> str | None` – `PRETTY_NAME` value, unquoted.

The fixture files are representative captured outputs written by the implementer from the real formats (include at least: an apt upgrade with a kernel new package and a `[arm64]` arch suffix; dnf4 check-update with an "Obsoleting Packages" section and a wrapped long name; dnf5 check-update; dnf4/dnf5 autoremove tables; `--oldinstallonly` with two old kernels; and the "No old installonly packages found for removal." message).

- [ ] **Step 1: Write failing tests:**
  - `test_apt_simulate_upgrades` – fixture yields `Package("openssl", "3.0.11-1~deb12u2", "3.0.15-1~deb12u1", "Debian-Security:12/stable-security")` among upgrades, and the new kernel package with `current is None`.
  - `test_apt_simulate_autoremove` – `Remv linux-image-6.1.0-18-amd64 [6.1.76-1]` → `Package("linux-image-6.1.0-18-amd64", "6.1.76-1", None, None)` in removals; upgrades empty.
  - `test_dnf4_check_update_stops_at_obsoleting_and_joins_wrapped` – names exclude anything after `Obsoleting Packages`; the wrapped package parsed once with its version and repo.
  - `test_dnf5_check_update` – same assertions on the dnf5 fixture.
  - `test_dnf_transaction_autoremove_dnf4_and_dnf5` – both fixtures give the same package names.
  - `test_dnf_transaction_oldinstallonly` – two `kernel-core` rows with their versions.
  - `test_dnf_transaction_nothing_to_remove` – `"No old installonly packages found for removal."` → `[]`.
  - `test_parsers_ignore_garbage` – `parse_*("random\nnoise\n")` → empty.
  - `test_parse_os_release` – `'NAME="AlmaLinux"\nPRETTY_NAME="AlmaLinux 9.5 (Teal Serval)"\n'` → `"AlmaLinux 9.5 (Teal Serval)"`.
- [ ] **Step 2:** Run `.venv/bin/pytest tests/test_osupdates.py -q` – FAIL.
- [ ] **Step 3:** Implement the parsers with line-oriented regexes.
- [ ] **Step 4:** Run – PASS.
- [ ] **Step 5:** Commit: "Read the package lists that apt and dnf print".

---

### Task 3: Find out what's waiting on the server and keep it

**Files:**
- Modify: `app/osupdates.py`
- Modify: `app/store.py` (only if a helper is needed; `get_meta`/`set_meta` already exist)
- Test: `tests/test_osupdates.py`

**Interfaces:**
- Consumes: `run_on_host` (Task 1), parsers (Task 2), `Store.get_meta/set_meta`.
- Produces:
  - `Manager = Literal["apt", "dnf"]`
  - `@dataclass class OsStatus: checked_at: datetime; manager: Manager | None; os_name: str | None; updates: list[Package]; autoremove: list[Package]; old_kernels: list[Package]; reboot_needed: bool | None; error: str | None = None; raw: str | None = None` with `to_json() -> str` and `@classmethod from_json(text) -> OsStatus`.
  - `NOT_SUPPORTED = "Not supported on this server – it has neither apt nor dnf"`
  - `BUSY = "The package manager is busy (another update may be running) – try again in a few minutes"`
  - `DETECT_SCRIPT` – prints `apt`, `dnf` or `none` on line 1 (`command -v apt-get` first, then `dnf`), then the content of `/etc/os-release`.
  - `LIST_SCRIPTS: dict[Manager, str]` – apt: `apt-get -q -o DPkg::Lock::Timeout=60 update >/dev/null && apt-get -s upgrade --with-new-pkgs && echo @@autoremove@@ && apt-get -s autoremove && echo @@reboot@@ && { [ -f /var/run/reboot-required ] && echo yes || echo no; }`. dnf: `dnf -q check-update; echo @@rc=$?@@; echo @@autoremove@@; dnf -q autoremove --assumeno 2>&1; echo @@oldkernels@@; dnf -q remove --oldinstallonly --assumeno 2>&1; echo @@reboot@@; (dnf needs-restarting -r || needs-restarting -r) >/dev/null 2>&1; case $? in 0) echo no;; 1) echo yes;; *) echo unknown;; esac`. (Sections split on the `@@…@@` markers; `--assumeno` exits non-zero by design, so those exit codes are ignored.)
  - `async def refresh(client, image: str, store: Store, now: datetime) -> OsStatus` – detect, list, parse, save under meta key `"os_status"`, return. Rules: detection `none` → status with `error=NOT_SUPPORTED`. dnf `check-update` rc not in {0, 100} → `error` with the last 5 non-blank lines joined by ` | `. apt list rc ≠ 0 → if output mentions `Could not get lock` or `is held by process` → `error=BUSY`, else the same last-5-lines error. **On any error after detection, keep the previous status's package lists** (load the stored one) and set `error` + `raw`. `HostExecError` → `error=str(exc)`, previous lists kept.
  - `def load_status(store: Store) -> OsStatus | None`
  - `os_lock = asyncio.Lock()` is **not** global – the caller (Task 6) owns one on `app.state`.

- [ ] **Step 1: Write failing tests** (monkeypatch `app.osupdates.run_on_host` with a fake returning scripted `(rc, output)` per call, built from Task 2's fixtures):
  - `test_refresh_apt_lists_updates_autoremove_and_reboot` – manager `"apt"`, updates non-empty, autoremove non-empty, `old_kernels == []`, `reboot_needed is True`, saved and `load_status` round-trips equal.
  - `test_refresh_dnf_rc_100_means_updates` and `test_refresh_dnf_rc_0_means_none`.
  - `test_refresh_dnf_oldinstallonly_nothing_is_empty_not_error` – Review Focus 2.
  - `test_refresh_dnf_reboot_unknown_is_none`.
  - `test_refresh_unsupported_host` – detect prints `none` → `error == NOT_SUPPORTED`, `manager is None`.
  - `test_refresh_apt_lock_keeps_previous_list` – Review Focus 1: store a status with one update; next run returns rc 100 with `E: Could not get lock /var/lib/apt/lists/lock` → `error == BUSY`, `updates` still the stored one, `checked_at` is the new time.
  - `test_refresh_helper_failure_reported` – fake raises `HostExecError("boom")` → `error == "boom"`.
- [ ] **Step 2:** Run – FAIL.
- [ ] **Step 3:** Implement. `run_on_host` called via `asyncio.to_thread`, timeout 600 s for the listing.
- [ ] **Step 4:** Run – PASS.
- [ ] **Step 5:** Commit: "Check the server for waiting OS updates and remember the result".

---

### Task 4: Run a change as a systemd unit on the server and follow its log

**Files:**
- Modify: `app/hostexec.py`, `app/osupdates.py`
- Test: `tests/test_hostexec.py`, `tests/test_osupdates.py`

**Interfaces:**
- Consumes: `start_helper`, `run_on_host` (Task 1); `JobContext` (`ctx.job_id`, `ctx.log`); `app.updaters.UpdateFailed`; `app.logfilter.ProgressFilter` (as `_watch_helper` in `app/updaters.py` uses it).
- Produces (in `app/hostexec.py`):
  - `LOG_DIR = "/var/log/docker-manager"`; `unit_name(job_id) -> f"docker-manager-os-{job_id}"`; `log_path(job_id) -> f"{LOG_DIR}/os-{job_id}.log"`.
  - `EXIT_MARKER = "@@docker-manager-exit "` – the unit's last log line is `f"{EXIT_MARKER}{rc}@@"`.
  - `NO_SYSTEMD = "This server has no systemd-run, so the dashboard can't run updates on it safely"`
  - `NO_RESULT = "The server stopped the job without reporting a result – check the server, it may have rebooted"`
  - `start_unit(client, image, job_id: int, script: str, env: dict[str, str]) -> None` – via `run_on_host`, runs: `command -v systemd-run >/dev/null || exit 127; mkdir -p LOG_DIR; ls -1t LOG_DIR/os-*.log | tail -n +21 | xargs -r rm -f; systemd-run --unit=<unit> --collect --property=Type=exec --setenv=K=V… /bin/bash -c '<script> > LOG 2>&1; echo "@@docker-manager-exit $?@@" >> LOG'` (quote with `shlex.quote`). rc 127 → `UpdateFailed(NO_SYSTEMD)`; other non-zero → `UpdateFailed("Couldn't start the job on the server: " + last lines)`.
  - `async def follow_unit(ctx, client, image, job_id: int, timeout: float = 3600) -> int` – starts a follower with `start_helper` running `tail -n +1 -F LOG 2>/dev/null & T=$!; while systemctl is-active --quiet UNIT; do sleep 2; done; sleep 2; kill $T`, streams its logs into `ctx.log` in a daemon thread (same pattern as `_watch_helper`), removing the marker line from what is logged and returning its rc. Follower ends with no marker → `UpdateFailed(NO_RESULT)`. Timeout → `UpdateFailed(f"Still running on the server after {timeout/60:g} minutes – see unit {unit} there")`. Always removes the follower.
- Produces (in `app/osupdates.py`):
  - `Action = Literal["os_upgrade", "os_autoremove", "os_oldkernels"]`
  - `ACTION_SCRIPTS: dict[tuple[Manager, Action], str]` – apt upgrade: `apt-get <opts> update && apt-get -y <opts> upgrade --with-new-pkgs`; apt autoremove: `apt-get -y <opts> autoremove`; dnf upgrade: `dnf -y upgrade`; dnf autoremove: `dnf -y autoremove`; dnf oldkernels: `dnf -y remove --oldinstallonly`. No `(apt, os_oldkernels)` key. `<opts>` = the Global Constraints apt options.
  - `APT_ENV = {"DEBIAN_FRONTEND": "noninteractive", "NEEDRESTART_MODE": "a"}`
  - `def os_job(client, image: str, manager: Manager, action: Action) -> Callable[[JobContext], Awaitable[None]]` – logs `"Running on the server: <script>\n"`, `start_unit`, `follow_unit`; rc ≠ 0 → `UpdateFailed(f"The package manager stopped with exit code {rc} – see the log above")`. dnf oldkernels rc ≠ 0 with `No old installonly packages` in the output is success ("Nothing to remove").
  - `def reattach_job(client, image: str) -> Callable[[JobContext], Awaitable[None]]` – logs `"The dashboard restarted – following the job on the server again from the start\n"`, then `follow_unit` with the same rc handling.

- [ ] **Step 1: Write failing tests** (fake helper whose `logs(stream=True, follow=True)` yields scripted byte chunks and whose `wait()` returns exit 0):
  - `test_follow_unit_streams_log_and_returns_marker_rc` – chunks `[b"Reading…\n", b"Done\n@@docker-manager-exit 0@@\n"]` → returns 0; job log contains `Done` and not `@@docker-manager-exit`.
  - `test_follow_unit_marker_split_across_chunks` – marker split between two chunks still parsed (rc 100).
  - `test_follow_unit_no_marker_fails` – Review Focus 4: no marker → `UpdateFailed` whose message is `NO_RESULT`.
  - `test_start_unit_without_systemd_run` – `run_on_host` fake returns 127 → `UpdateFailed(NO_SYSTEMD)`.
  - `test_start_unit_script_names_unit_and_log` – captured script contains `--unit=docker-manager-os-42`, `/var/log/docker-manager/os-42.log`, `--setenv=DEBIAN_FRONTEND=noninteractive`.
  - `test_os_job_failure_message` – rc 1 → `"The package manager stopped with exit code 1 – see the log above"`.
  - `test_os_job_oldkernels_nothing_to_remove_is_success`.
  - `test_action_scripts_apt_options` – every apt script contains `--force-confold` and `DPkg::Lock::Timeout=300`; `("apt", "os_oldkernels") not in ACTION_SCRIPTS`.
- [ ] **Step 2:** Run – FAIL.
- [ ] **Step 3:** Implement.
- [ ] **Step 4:** Run – PASS.
- [ ] **Step 5:** Commit: "Run OS updates as a systemd job on the server and follow its log".

---

### Task 5: Pick a running OS job back up after a restart

**Files:**
- Modify: `app/store.py`, `app/jobs.py`, `app/main.py` (lifespan)
- Test: `tests/test_store.py`, `tests/test_jobs.py`, `tests/test_os_routes.py` (new)

**Interfaces:**
- Consumes: `reattach_job`, `own_image` (Tasks 1, 4).
- Produces:
  - `OS_KINDS = ("os_upgrade", "os_autoremove", "os_oldkernels")` in `app/osupdates.py`.
  - `Store.mark_interrupted_jobs(keep_kinds: tuple[str, ...] = ()) -> int` – same as today but leaves rows whose kind is in `keep_kinds` `running`. `create_app` passes `OS_KINDS`.
  - `Store.running_jobs(kinds: tuple[str, ...]) -> list[Job]`.
  - `JobRunner.resume(job_id: int, work) -> None` – like `submit` but reuses the existing row (no `create_job`); raises `BusyError` if busy.
  - In `create_app`'s lifespan, after the scheduler starts: for each `store.running_jobs(OS_KINDS)`, `runner.resume(job.id, <wrapped reattach_job>)` – wrapped so the notifier's `job_finished` is called afterwards, as `submit_job` does (factor the shared "notify after" part out of `submit_job` rather than copying it). If `own_image` fails, finish the row as failed with `NO_RESULT`-style text `"The dashboard restarted and couldn't follow the job on the server again – check the server"`. Only the first such row is resumed (the runner runs one job); any others are marked failed with that text.

- [ ] **Step 1: Write failing tests:**
  - `test_mark_interrupted_keeps_os_jobs_running` – one `build` and one `os_upgrade` running row → after `mark_interrupted_jobs(keep_kinds=("os_upgrade",))` the build row is failed, the OS row still running.
  - `test_runner_resume_reuses_row` – resume a created row; after the work logs `"x"` and returns, the same row is `succeeded` with `"x"` in its log, and `store.list_jobs()` has one row.
  - `test_runner_resume_busy` – while a job runs, `resume` raises `BusyError`.
  - `test_startup_reattaches_running_os_job` (in `tests/test_os_routes.py`, using `make_app` from `test_routes` with `start_scheduler=True` or by entering the lifespan with `TestClient` as a context manager) – Review Focus 3: seed a running `os_upgrade` row; monkeypatch `app.osupdates.follow_unit` to return 0 and `own_image` to return `"sha256:x"`; after start-up the row ends `succeeded` and its log contains `"following the job on the server again"`.
- [ ] **Step 2:** Run – FAIL.
- [ ] **Step 3:** Implement.
- [ ] **Step 4:** Run the three test files – PASS.
- [ ] **Step 5:** Commit: "Pick an OS update back up when the dashboard restarts during it".

---

### Task 6: The Server page, its buttons and the scheduled refresh

**Files:**
- Create: `app/templates/server.html`
- Modify: `app/main.py`, `app/templates/base.html`, `app/scheduler.py`
- Test: `tests/test_os_routes.py`, `tests/test_scheduler.py`

**Interfaces:**
- Consumes: `refresh`, `load_status`, `os_job`, `ACTION_SCRIPTS`, `OS_KINDS`, `NOT_SUPPORTED` (Tasks 3–5), `own_image`.
- Produces:
  - `JOB_KIND_LABELS` gains `"os_upgrade": "OS update"`, `"os_autoremove": "Autoremove"`, `"os_oldkernels": "Remove old kernels"`. In `app/notify/messages.py:82` add `"Autoremove"` and `"Remove old kernels"` to the labels that name themselves (`"OS update"` stays an update).
  - `app.state.os_lock = asyncio.Lock()`.
  - `async def refresh_os(app) -> OsStatus | None` in `app/main.py` – returns `None` without doing anything if `app.state.runner.busy`; otherwise under `os_lock` calls `refresh(app.state.docker, own_image(...), app.state.store, now)`; never raises (logs and returns `None`).
  - Routes:
    - `GET /server` (Viewer) – renders `server.html` with `status=load_status(store)`, `can_check` (Operator+), `can_change` (Admin and `status.manager` set and no `error == NOT_SUPPORTED`), `flash`.
    - `POST /server/check` (Operator, CSRF) – `await refresh_os(app)`; redirect `/server?msg=os_checked` (or `?msg=busy` when the runner is busy).
    - `POST /server/{action}` for `action in OS_KINDS` (Admin, CSRF) – 400 if no stored status, unsupported, or `(manager, action)` not in `ACTION_SCRIPTS`; otherwise `submit(action, server_name, user, os_job(...))`. The job's work, after the change, also calls `refresh_os` – done inside the work after `os_job` (the runner is still busy then, so call `refresh` directly under `os_lock`, not `refresh_os`). Busy → redirect `/server?msg=busy`.
  - `scheduled_check` in `app/scheduler.py` calls `await refresh_os(app)` after `run_check` (inside its own try/except so the heartbeat still goes).
  - Nav: `<a href="/server">Server</a>` after Images, `aria-current` when `path.startswith("/server")`.
- Page content (`server.html`, existing styles, mirror `images.html`):
  - Heading "Server"; line with `os_name`, `manager`, "Checked {{ status.checked_at|uk_date }}"; **Check now** button (Operator).
  - Notice when `reboot_needed`: "The server needs a reboot to finish installing updates – reboot it by hand when it suits you."
  - Error notice with `status.error`; when `raw` is set, a `<details>` "Show the package manager's output" with `<pre>`.
  - "Updates waiting (N)" table: Package, Installed, New, From. Empty: "Everything is up to date."  **Install updates** (Admin) uses `_confirm_dialog.html` with text "Install N updates on the server? Docker may restart if it is one of them – the dashboard will pick the job up again."
  - "Autoremove (N)" table: Package, Version; button **Autoremove** with confirm listing the names. Empty: "Nothing to remove."
  - dnf only: "Old kernels (N)" table and **Remove old kernels** button, same pattern.
  - No status stored yet: "Not checked yet – press Check now." 

- [ ] **Step 1: Write failing tests** (`tests/test_os_routes.py`, using `make_app`/`logged_in_client` and storing an `OsStatus` via `store.set_meta("os_status", status.to_json())`):
  - `test_server_page_lists_updates_for_viewer` – Viewer sees package names and no Install button.
  - `test_server_page_admin_sees_buttons_dnf` – Admin sees Install updates, Autoremove, Remove old kernels.
  - `test_server_page_apt_has_no_old_kernels_button`.
  - `test_server_page_reboot_notice`.
  - `test_server_page_unsupported` – Review Focus 5: `error=NOT_SUPPORTED`, `manager=None` → message shown, no change buttons; `POST /server/os_upgrade` → 400.
  - `test_server_page_not_checked_yet`.
  - `test_change_needs_admin` – Operator POST `/server/os_upgrade` → 403.
  - `test_change_submits_job` – Admin POST with CSRF → redirect to `/jobs/<id>`; the `FakeRunner` recorded kind `"os_upgrade"`.
  - `test_apt_oldkernels_refused` – 400.
  - `test_check_now_operator` – monkeypatched `refresh` called once; redirect `/server?msg=os_checked`.
  - `test_server_routes_guarded` – `assert_all_routes_guarded(app)` still passes.
  - `tests/test_scheduler.py::test_scheduled_check_refreshes_os` – `refresh_os` called after the check; a raising `refresh_os` doesn't stop the heartbeat.
- [ ] **Step 2:** Run – FAIL.
- [ ] **Step 3:** Implement; add `"os_checked": ("Checked the server for updates", "ok")` to `FLASH`.
- [ ] **Step 4:** Run `tests/test_os_routes.py tests/test_scheduler.py tests/test_routes.py` – PASS.
- [ ] **Step 5:** Commit: "Add the Server page for OS updates, autoremove and old kernels".

---

### Task 7: OS updates in the weekly digest

**Files:**
- Modify: `app/digest.py`, `app/templates/digest.html`, `app/templates/digest.txt`, `app/notify/notifier.py`, `app/main.py`
- Test: `tests/test_digest.py`, `tests/test_notifier.py`

**Interfaces:**
- Consumes: `OsStatus`, `load_status`.
- Produces:
  - `render_digest(..., os_status: OsStatus | None = None)` adds ctx `os_line`: `"N OS update(s) waiting"` (via the existing `plural`), with `" – reboot needed"` appended when `reboot_needed`; `"Reboot needed"` alone when 0 updates and reboot needed; `None` otherwise or when `os_status.error` is set and lists are empty. `os_link` = `public_url + "/server"`. Rendered after the unused-images line, same style. Does not change `count`/headline; an `os_line` alone counts as something to report (digest is sent even when `digest_when_none` is false).
  - `Notifier.__init__(..., os_status: Callable[[], OsStatus | None] | None = None)`; `digest()` passes `os_status()` to `render_digest`. `create_app` passes `lambda: load_status(store)`.
- [ ] **Step 1: Write failing tests:** `test_digest_os_line` (3 updates + reboot → `"3 OS updates waiting – reboot needed"` in html and plain, link to `/server`), `test_digest_os_line_singular_no_reboot` (`"1 OS update waiting"`), `test_digest_no_os_status` (no line), `test_digest_sent_for_os_updates_alone` (no container updates, `digest_when_none=False`, 2 OS updates → not `None`).
- [ ] **Step 2:** Run – FAIL. **Step 3:** Implement. **Step 4:** Run `tests/test_digest.py tests/test_notifier.py` – PASS.
- [ ] **Step 5:** Commit: "Mention waiting OS updates in the weekly digest".

---

### Task 8: Docs, changelog and full suite

**Files:**
- Modify: `README.md`, `examples/caddy/compose.yml`, `examples/traefik/compose.yml`, `CHANGELOG.md`

- [ ] **Step 1:** README: add "Server updates" to the contents list and a section after "Images" covering: what the page shows, apt vs dnf commands (exact commands from Global Constraints), that changes run as a systemd unit (`docker-manager-os-<job>`) with logs in `/var/log/docker-manager/` (last 20 kept), that a Docker upgrade restarts the dashboard and it picks the job up again, no Reboot button, apt/dnf only and systemd required. Security section: one bullet – the dashboard starts short-lived helper containers with `privileged` and the server's PID namespace to run apt/dnf as root; no new power beyond the Docker socket, but it's root on the server.
- [ ] **Step 2:** Example compose files: one comment line near the socket mount noting it's also used to run OS updates on the server through a helper container (no extra options needed).
- [ ] **Step 3:** Use the `dowo:changelog` skill to add under `[Unreleased]` → Added: "A Server page that shows waiting apt or dnf updates and whether a reboot is needed, and lets an Admin install them, autoremove and remove old kernels." and "The weekly digest mentions waiting OS updates."
- [ ] **Step 4:** Run `.venv/bin/pytest -q` – all pass (report the count).
- [ ] **Step 5:** Commit: "Document server OS updates".

---

### Task 9: Live server stats on the Server page

Spec: the "Addendum – live server stats" section of the design.

**Files:**
- Create: `app/serverstats.py`
- Modify: `app/main.py`, `app/templates/server.html`, `app/static/app.js`, `app/static/app.css`, `README.md`, `CHANGELOG.md`
- Test: `tests/test_serverstats.py`, `tests/test_os_routes.py`

**Interfaces:**
- Consumes: `hostexec.run_on_host`, `own_image` (Task 1); `load_status` (Task 3); the latest visible check result (`_latest(app)` in `app/main.py`) for the container update count – reuse the count the digest uses (`app.digest._update_count`; make it public as `update_count` and update its callers).
- Produces (in `app/serverstats.py`):
  - `@dataclass(frozen=True) class CpuSample: busy: int; total: int` and `read_cpu(proc: str = "/proc") -> CpuSample` (first `cpu ` line of `stat`; idle = idle + iowait; total = sum of the first 8 fields).
  - `cpu_percent(prev: CpuSample, now: CpuSample) -> float | None` – `None` when `total` didn't move; rounded to 1 dp.
  - `read_memory(proc="/proc") -> dict` – `{"total", "used", "percent", "swap_total", "swap_used"}` in bytes; used = MemTotal − MemAvailable.
  - `read_load(proc="/proc") -> tuple[float, float, float]`, `read_uptime(proc="/proc") -> float` (seconds), `cpu_count() -> int` (`os.cpu_count()`).
  - `DF_SCRIPT = "df -P -B1 -x tmpfs -x devtmpfs -x overlay -x squashfs -x efivarfs"`; `parse_df(output) -> list[dict]` – `{"mount", "size", "used", "percent"}` per row, skipping the header, duplicate mounts and rows with size 0; mount points containing spaces kept whole (mount is everything after the 5th field).
  - `class DiskCache` with `get(now) -> tuple[list[dict] | None, datetime | None]` and `async refresh(client, image)`; at most one refresh in flight; stale after 60 s.
- Route `GET /server/stats` (Viewer) → JSON `{"cpu": {"percent", "load": [..3], "cores"}, "memory": {...}, "disks": [...] | null, "uptime": seconds, "os": {"updates": n | null, "reboot_needed": bool | null}, "containers": {"updates": n | null}}`, header `Cache-Control: no-store`. Keeps the previous `CpuSample` on `app.state`; with none yet, samples twice 0.5 s apart. If disks are stale it starts `DiskCache.refresh` in the background (via `spawn_background`) and returns the cached value (or `null`). Errors reading `/proc` give `null` for that part, never a 500.
- Page: a stats strip at the top of `server.html`, rendered first from the same data server-side (so it works without JS), then updated by `app.js` every 5 s while `document.visibilityState === "visible"`. Bars use `<meter>` or a styled div with `low=80`/`high=90`; amber ≥ 80 %, red ≥ 90 %. Sizes via the existing `human_size` filter (and a JS equivalent). Uptime as "3 days, 4 h". "Reading disks…" while `disks` is null. Outstanding updates: "N OS updates waiting" (+ "reboot needed") linking to the list below, and "N container updates" linking to `/`. The stats strip shows even when OS updates are unsupported.

- [ ] **Step 1: Write failing tests** (`tests/test_serverstats.py` with a temporary fake `/proc` directory):
  - `test_read_cpu_and_percent` – two `stat` snapshots → expected percentage; identical snapshots → `None`.
  - `test_read_memory` – `MemTotal: 8000000 kB`, `MemAvailable: 2000000 kB` → `used == 6_000_000 * 1024`, `percent == 75.0`.
  - `test_read_load_and_uptime`.
  - `test_parse_df` – header skipped; `/`, `/boot`, `/mnt/My Disk` (with a space); size-0 row and a repeated mount dropped.
  - `test_disk_cache_single_flight_and_staleness` – two concurrent refreshes call `run_on_host` once; `get` reports stale after 60 s.
  - In `tests/test_os_routes.py`: `test_stats_json_for_viewer` (keys present, `Cache-Control: no-store`), `test_stats_survive_missing_proc` (monkeypatched readers raise → those parts `null`, status 200), `test_stats_counts_updates` (stored OsStatus with 3 updates → `os.updates == 3`), `test_server_page_shows_stats_when_unsupported`.
- [ ] **Step 2:** Run – FAIL.
- [ ] **Step 3:** Implement.
- [ ] **Step 4:** Run `tests/test_serverstats.py tests/test_os_routes.py tests/test_digest.py` then the full suite – PASS.
- [ ] **Step 5:** README: a paragraph in the "Server updates" section on the live stats (what they show, 5 s refresh, disks once a minute, no history). Use `dowo:changelog` to add under `[Unreleased]` → Added: "Live CPU, memory and disk use on the Server page, with the updates waiting."
- [ ] **Step 6:** Commit: "Show live CPU, memory and disk use on the Server page".
