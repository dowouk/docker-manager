# Server OS updates – design

2026-11-29. Owner asked for this, then said to start; the calls below are mine unless marked as theirs.

## Intent

The dashboard looks after the containers on a server, but the server underneath still needs `apt`/`dnf` updates, `autoremove`, and old kernels clearing out. The owner wants the same treatment for those: see what's waiting, and let an Admin run it with one click, with the live log and History entry every other job gets.

## Goals

- A new **Server** page (nav item after Images) showing, for the host OS:
  - which package manager it uses (apt or dnf) and the OS name/version from `/etc/os-release`;
  - the list of packages with an update waiting (name, installed version, new version, repo), and when this was last checked;
  - whether a reboot is needed;
  - what **autoremove** would remove, and (dnf only) what **remove old kernels** (`dnf remove --oldinstallonly`) would remove – shown as a preview before the button, like the version-preview pattern.
- Buttons (Admin only, CSRF, through `JobRunner` so they can't overlap a container update):
  - **Install updates** – apt: `apt-get update` then `apt-get -y upgrade --with-new-pkgs` (same as `apt upgrade`: installs new dependencies such as new kernels, never removes anything); dnf: `dnf -y upgrade`.
  - **Autoremove** – apt: `apt-get -y autoremove`; dnf: `dnf -y autoremove`.
  - **Remove old kernels** – dnf only: `dnf -y remove --oldinstallonly`. On apt, old kernels go with autoremove, so the button isn't shown.
  - **Check now** on the page (Operator), which refreshes the list.
- The list refreshes with every scheduled container check (every 6 h by default) and after each OS job.
- The weekly digest gains one line: "N OS updates waiting" (and "reboot needed" when it is), when there are any.
- History and notifications label the jobs **OS update**, **Autoremove**, **Remove old kernels**; job-failed/job-finished events cover them.

## Non-goals

- A **Reboot** button. The page says a reboot is needed; rebooting stays a hand job.
- Choosing individual packages, holding packages, security-only updates, or unattended scheduling of upgrades. Nothing runs on its own – same rule as the rest of the dashboard.
- Package managers other than apt and dnf (yum-only, zypper, apk, pacman). Such hosts show "Not supported on this server".
- The "new compose project" section – separate piece of work, to be brainstormed after this ships.

## Anti-goals

- Leaving dpkg/rpm half-configured because Docker restarted mid-upgrade (a `docker-ce`/`containerd.io` upgrade does exactly that).
- Hanging on a prompt (conffile questions, needrestart, a held lock).
- Removing anything the user didn't see listed first.

## Constraints

- The dashboard runs in a container with the Docker socket, without `pid: host` on most servers.
- The owner's Mac has no Docker, so parsers are written from known output formats and must be tolerant: if a line doesn't parse, keep the raw output visible rather than failing. Real-server checks on one apt and one dnf host are owed.
- Tests alongside the code; full suite must pass.

## Approaches considered

1. **nsenter from the dashboard itself** (as Mailcow does). Needs `pid: host` + `privileged: true` added to every server's compose file, and the upgrade runs as a child of the dashboard – killed if Docker restarts. Rejected.
2. **Short-lived privileged helper container that nsenters the host and runs apt/dnf directly.** No compose change, but the package manager is still a child of a container, so a Docker restart kills it mid-transaction. Fine for read-only listing, not for changes.
3. **Helper container hands the change off to systemd on the host** (`systemd-run` transient unit), writing its output and exit code to files on the host; the dashboard follows the log file. The package manager is owned by the host's systemd and survives Docker restarting. **Chosen.**

## How it works

### Running things on the host

`app/hostexec.py`:

- `run_on_host(client, image, script, timeout) -> (rc, output)` – starts a container from the dashboard's own image with `privileged=True`, `pid_mode="host"`, healthcheck disabled, label `docker-manager.helper=host-exec`, entrypoint `nsenter -t 1 -m -u -i -n -p -- env -i PATH=… HOME=/root LANG=C.UTF-8 bash -lc <script>`, waits for it, captures logs, removes it. Blocking Docker SDK; call through `asyncio.to_thread`. Used for detection, listing and previews.
- `start_host_unit(client, image, job_id, script)` – via `run_on_host`, runs `systemd-run --unit=docker-manager-os-<job_id> --collect --property=Type=exec bash -c '<script> > /var/log/docker-manager/os-<job_id>.log 2>&1; echo $? > /var/log/docker-manager/os-<job_id>.rc'`. Refuses with a clear message if `systemd-run` is missing.
- Following: the job polls (every 1 s) the log file's new bytes and the `.rc` file through a long-lived read-only helper (`tail -c +N`, or one helper running `tail -F` streamed like `_watch_helper`). Builder's call which; the requirement is a live log and the exit code.
- Old `.log`/`.rc` files: keep the last 20, delete older ones after each job.

### Surviving a Docker restart

A dashboard restart leaves the job row `running`; today `mark_interrupted_jobs` marks it interrupted on start. For OS jobs (kinds `os_upgrade`, `os_autoremove`, `os_oldkernels`), startup instead re-attaches: if the `.rc` file exists, copy the rest of the log into the job and finish it with that result; if the unit is still running, keep following it in a background task. The `JobRunner` must treat that re-attached job as busy so nothing else starts meanwhile.

### Detection and listing

- Detect: `command -v apt-get` → apt; else `command -v dnf` → dnf; else unsupported. Read `/etc/os-release` `PRETTY_NAME`.
- apt list: `apt-get update -qq` then `apt-get -s -o Debug::NoLocking=1 upgrade --with-new-pkgs`; parse `Inst <name> [<old>] (<new> <repo> …)` lines.
- dnf list: `dnf -q check-update`; exit 100 = updates, 0 = none, anything else = failure. Parse `name.arch  version  repo` rows, stopping at "Obsoleting Packages"; tolerate dnf5's format and wrapped lines.
- apt autoremove preview: `apt-get -s autoremove` → `Remv <name> [<ver>]`.
- dnf previews: `dnf -q autoremove --assumeno` and `dnf -q remove --oldinstallonly --assumeno`; parse the package table; "nothing to do" / "No old installonly packages" (non-zero exit on some versions) means an empty list, not a failure.
- Reboot needed: apt – `/var/run/reboot-required` exists; dnf – `needs-restarting -r` (or `dnf needs-restarting -r`), exit 1 = needed.
- Result stored as one JSON blob in the `meta` table (`os_status`), with `checked_at` and any error text.

### Non-interactive changes

- apt: `DEBIAN_FRONTEND=noninteractive NEEDRESTART_MODE=a`, `-o Dpkg::Options::=--force-confdef -o Dpkg::Options::=--force-confold`, `-o DPkg::Lock::Timeout=300` (waits for unattended-upgrades instead of failing).
- dnf: `-y`.
- Job timeout 1 h, as for Mailcow.

### Page and permissions

- Viewer: sees the page. Operator: Check now. Admin: the three change buttons, each behind the existing confirm dialog that repeats the package list it will act on.
- Errors shown on the page as notices (e.g. "Not supported on this server", "Couldn't reach the server's package manager: …").

### Docs

README: new "Server updates" section; Security section notes that the helper runs privileged with the host's PID namespace (no new power beyond the socket, but say it). CHANGELOG entry under `[Unreleased]` via `dowo:changelog`; no version bump.

## Left to the builder

- Polling vs streamed tail for following the host log.
- Exact table/markup of the page, within the existing styles.
- Parser details, as long as unparsed output is still shown and covered by tests with captured sample outputs for apt, dnf4 and dnf5.

## Owed on real servers

One apt (Debian/Ubuntu) and one dnf (Alma/Rocky/Fedora) host: listing, previews, each button, a `docker-ce` upgrade mid-job with re-attach, and the reboot flag.

## Addendum – live server stats (owner, 2026-11-29)

Owner asked for "server stats – cpu / mem / disk – no need for historic, just live view – including outstanding updates". Calls below are mine.

- A stats strip at the top of the Server page: CPU use (% over the last few seconds, plus load average and core count), memory (used / total, %; swap if any), each real disk (mount point, used / size, %), uptime, and the outstanding updates – OS updates waiting (and "reboot needed"), and container updates available from the latest check (linking to Containers).
- Live: the page polls `GET /server/stats` (JSON, Viewer) every 5 s while the tab is visible; nothing is stored, no history, no charts.
- CPU, memory, load and uptime come from `/proc` read inside the dashboard container – a container sees the host's `/proc/stat`, `/proc/meminfo`, `/proc/loadavg` and `/proc/uptime`, so no helper is needed. CPU % is the difference between this sample and the previous one kept in memory.
- Disks come from `df` on the host through the host helper (Task 1), at most once a minute while someone has the page open (cached; the first request starts it and shows "Reading disks…"). Pseudo and container filesystems (tmpfs, devtmpfs, overlay, squashfs, efivarfs) are left out.
- Bars turn amber at 80 % and red at 90 %. Works on any Linux host, including ones where OS updates aren't supported.
- Non-goals: history, graphs, per-process or per-container figures, alerts.
