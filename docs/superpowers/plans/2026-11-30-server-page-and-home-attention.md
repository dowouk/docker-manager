# Server page redesign and homepage server items – Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Give the Server page a verdict banner, one stats strip and a maintenance list. Give the homepage server and images figures in its summary cards and Needs attention, and give the menu badges.

**Architecture:** Pure helpers in `app/view.py` turn the stored `OsStatus` and the latest `CheckResult` into what the templates show (verdict, attention rows, badge counts). The templates and `app.css` change; `app.js` keeps its hooks. No new routes and no new polling.

**Tech Stack:** FastAPI, Jinja2, plain CSS/JS, pytest.

**Spec:** `docs/superpowers/specs/2026-11-30-server-page-and-home-attention-design.md`

## Global Constraints

- UK English and en dashes in all copy.
- Keep every `data-stat` / `data-stat-bar` hook and `data-server-stats` on the Server page. The 5 s polling is unchanged.
- Usage levels: amber from 80 %, red from 90 %.
- Badge counts come only from stored data (the `os_status` meta row and the latest check result). Reading them never runs a check, and any failure hides the badge.
- Admin-only change buttons, the CSRF fields, the `checked_at` stamp and the confirm text stay exactly as they are today.
- Works at phone width; uses the existing colour tokens (light and dark).

## Review Focus

- No stored OS status: the banner says "Not checked yet", there is no Server badge and no server attention rows, and the homepage Server card shows "Not checked yet".
- Unsupported OS (`manager` None, `error` NOT_SUPPORTED): no attention rows and no badge. The banner says "Not supported on this server".
- A failed listing (`status.error` set, manager known): one "Couldn't check the server" attention row. No change buttons, as today.
- A corrupt `os_status` row: `load_status` returns None, so it's treated as not checked. Pages still render.
- No check result yet (a fresh install): the Images badge is hidden and the homepage Unused images card shows "–".

---

### Task 1: View helpers

**Files:** Modify `app/view.py`. Test `tests/test_view_server.py` (new).

**Produces:**
- `server_verdict(status: OsStatus | None) -> Verdict`, a dataclass with `state` (`"unchecked"|"unsupported"|"error"|"reboot"|"updates"|"current"`), `headline: str`.
  - Headlines:
    - "Not checked yet";
    - "Not supported on this server";
    - "Couldn't check the server";
    - "Reboot needed";
    - "N update(s) waiting";
    - "Server is up to date".
  - Order of priority: unchecked → unsupported (`error == NOT_SUPPORTED`; a failed detection can also leave the manager None, and that's an error, not unsupported) → error → updates if any (reboot shown alongside) → reboot → current. *Ruling: when updates are waiting AND a reboot is needed, the headline is the updates. The Reboot counter shows the reboot.*
- `server_attention(status: OsStatus | None) -> list[Attention]`, with `state` "os" for its rows (or "os-error" for the failed-check row). It must never use "error", "update" or "images", which the dashboard template treats as Mailcow or images cards.
  - Rows:
    - OS updates: badge "OS updates", name "N OS updates waiting", text lists the first three names "and N more";
    - Reboot: when `reboot_needed`;
    - Autoremove: "N packages to autoremove";
    - Old kernels: dnf only;
    - The failed-check row, with the error text.
  - None or unsupported → [].
- `nav_counts(status, result) -> dict` with `{"server": int, "images": int}`, where 0 means hidden.
- `package_tags(pkg: Package, manager) -> list[str]`, giving "restarts Docker" for `docker-ce`, `docker-ce-cli`, `containerd.io` and `moby-*`, and "security" for apt packages whose repo contains "-security".

- [ ] Tests for each verdict state, the attention rows (apt, dnf, unsupported, error, none) and nav_counts (none, unsupported, unused None).
- [ ] Implement, then run `pytest tests/test_view_server.py`.
- [ ] Commit "Work out the Server page verdict, server attention rows and menu counts".

### Task 2: Server page

**Files:** `app/templates/server.html`, `app/static/app.css`, `app/static/app.js` (the counter text only), `app/main.py` (pass `verdict`), `tests/test_os_routes.py`.

- [ ] Update the tests first. Headings change from "Updates waiting (2)" to the list rows, so assert the new copy:
  - the banner headline;
  - the counters;
  - the "OS updates" row with pill "2 waiting";
  - "Autoremove" with "1 package";
  - "Remove old kernels" with "1 package" on dnf;
  - the "Reboot" row;
  - "Nothing waiting" / "Nothing to remove" for empty lists;
  - the reboot text.
  - Keep the existing assertions on actions, confirm text and raw output.
- [ ] Rebuild the template as in the spec. The banner counters are static, server-rendered, with no `data-stat`. The old `os-updates`, `container-updates` and `reboot` hooks leave the page; `app.js` already skips missing hooks and is not changed.
- [ ] Package rows show old → new and the source, plus the tags from `package_tags`.
- [ ] CSS: `.verdict`, `.stats-strip` (a 4-column grid, 2 at ≤1000 px, 1 at ≤560 px), and `.maint-list` / `.maint-row`.
- [ ] Run `pytest tests/test_os_routes.py`, then commit "Redesign the Server page around a verdict, a stats strip and a maintenance list".

### Task 3: Homepage cards and attention rows

**Files:** `app/templates/dashboard.html`, `app/main.py` (dashboard context: `os_status`, `server_rows`, `server_glance` – memory % and root disk %, read without waiting: `serverstats.read_memory()` and `app.state.disk_cache.get(now)`, each None on failure), `app/static/app.css`, `tests/test_routes.py`.

- The lede's count includes the server rows.
- Server rows get their own template branch: no `filter_attrs`, and a "Review on Server" link.
- Check errors keep the red `stat-number-error` treatment.

- [ ] Tests:
  - the summary shows the Container updates, Server and Unused images cards;
  - server attention rows appear with a link to `/server`, and are absent when there's no status;
  - the existing counts (`class="card attention-card"`) still hold for container cards. Server rows use a different class (`attention-card attention-server`), so the existing count test keeps its meaning – adjust it only if the class string changes.
- [ ] Implement, run `pytest tests/test_routes.py`, then commit "Show the server and unused images on the homepage".

### Task 4: Menu badges

**Files:** `app/main.py` (a Jinja global `nav_counts()` that reads the store and the latest result and returns zeros on any error), `app/templates/base.html`, `app/static/app.css`, `tests/test_nav_badges.py` (new).

- [ ] Tests:
  - the badge shows on any signed-in page with the right number and a hidden label;
  - it's hidden at 0, with no status, and when reading raises.
- [ ] Implement, run the tests, then commit "Show OS updates and unused images as menu badges".

### Task 5: Docs and the full suite

- [ ] Run `dowo:changelog`: add a Changed entry under `[Unreleased]`.
- [ ] Update README wording if it describes the Server page layout.
- [ ] Run the full suite, then commit.
