# Server page redesign and server items on the homepage – design

2026-11-30. The owner looked at mock-ups on a design canvas and chose "the merged page" for Server and "Home 2" for the homepage, then said to build it. Anything not covered by those choices is marked as my call.

## Intent

The 0.6.0 Server page works but reads as a stack of separate boxes. You have to scroll to find out whether anything needs doing. The homepage says nothing about the server or unused images unless you open their pages. The owner wants:

- each page to answer "is anything waiting?" at a glance;
- the homepage to point at the server work, while the doing stays on the Server page.

## Approaches considered

- **Server page:**
  - A – a big verdict banner with dials;
  - B – a two-column console;
  - C – a thin stats strip above one maintenance list.
  - **Chosen: A's banner on top of C's strip and list.**
- **Homepage:**
  - 1 – an overview hub, with containers moved to their own page;
  - 2 – keep containers as the homepage and add the server and images to its summary and Needs attention.
  - **Chosen: 2.** Containers are what the dashboard is for. A hub would add a click to the most common job.

## Server page

1. **Verdict banner.**
   - An icon and headline taken from the OS status, in this order of priority:
     1. "Not checked yet";
     2. "Not supported on this server";
     3. "Couldn't check the server" when the last listing failed;
     4. "Reboot needed" when a reboot is needed and nothing is waiting;
     5. "N updates waiting";
     6. "Server is up to date".
   - Under the headline: OS name · package manager · Checked <date>.
   - Three counters on the right:
     - OS updates, linking to the maintenance list;
     - Container updates, linking to `/`;
     - Reboot (Needed / Not needed / Unknown).
   - Reboot is left out when the OS isn't supported.
2. **Stats strip.** One card split into cells: CPU, Memory, Disks and Up for.
   - It keeps every existing `data-stat` and `data-stat-bar` hook and the 5-second polling.
   - The Disks cell keeps its list, one line and bar per disk, as today.
   - The 80 % and 90 % levels are unchanged.
   - Uptime moves out of the banner's subline and into the strip.
   - The "OS updates waiting" and "container updates" links leave the strip, because the banner now carries them. The script already skips missing hooks.
   - The banner counters are drawn when the page loads and are not updated live, so they always agree with the headline and the list below them. A fresh page load or Check now refreshes them. `app.js` itself doesn't change.
3. **Maintenance list.** One card with a row per job. Each row has an icon, a title, a count pill, one line of text and the button.
   - **OS updates.**
     - The package table opens in place, in a `<details>` that starts open when there are 1–20 updates and closed when there are more.
     - Install button for Admins, with the same confirm text as today.
     - When updates are waiting, the line says Docker may restart if it's in the list.
     - Each package row shows old → new version and the source.
     - A "restarts Docker" tag goes on `docker-ce`, `docker-ce-cli`, `containerd.io` and `moby-*` packages.
     - A "security" tag goes on apt rows whose source contains `-security`. dnf's check-update doesn't say, so dnf rows get no tag, rather than a guess.
   - **Autoremove.** The package names in monospace, with the same button and confirm as today.
   - **Remove old kernels.** dnf only, same as today.
   - **Reboot.** Status only, no button – reboots stay a hand job.
   - Empty rows stay, with a green tick and "Nothing waiting" or "Nothing to remove", so you can see each job was checked.
4. **The package manager's output** stays a `<details>` under the list.
5. Errors and flashes stay as notices above the banner.

## Homepage

1. **Summary cards.** The four cards become:
   - **Fleet health** – unchanged;
   - **Container updates** – count, majors, plus "N errors · N skipped";
   - **Server** – OS updates count, linking to `/server`, plus memory % and root disk % when they can be read without waiting (memory from `/proc`, disk from the existing 60 s cache; no CPU, which needs two samples) and "reboot needed" when it is;
   - **Unused images** – size that could be freed and the count, linking to `/images`.
   - The old "Up to date" and "Check errors" cards go: their figures move into Fleet health's bar and the Container updates card.
   - The Server and Unused images cards show "Not checked yet" or "–" when there's no data.
2. **Needs attention** gets server rows after the container cards, each linking to `/server`:
   - "N OS updates waiting";
   - "Reboot needed";
   - "N packages to autoremove";
   - "N old kernels to remove" (dnf);
   - "Couldn't check the server" when the last listing failed. This one is left out for "not supported", which isn't something to act on.
   - The existing unused-images card stays as it is, with the existing size threshold.
3. **The lede counts the server rows too**, so it never says "everything is up to date" above a Needs attention section.
   - Check errors keep their red treatment when shown on the Container updates card.
4. **No new live polling on the homepage.** The Server card shows the last listing and a one-off memory and disk reading, not CPU.

## Rulings

- "Not supported" means `error == NOT_SUPPORTED`. A failed detection can also leave the package manager blank, so any other error means "Couldn't check the server". (I checked `osupdates.refresh`.)
- Server attention rows use their own states (`os`, `os-error`) and their own branch in the template, so they never pick up Mailcow's filter attributes or count towards the Errors chip.

## Menu badges (every signed-in page)

- **Server** – the number of OS updates waiting, in the blue update colour, shown when above 0.
- **Images** – the number of unused images from the latest check, in a quiet grey, shown when above 0.
- Badges come from data already stored: the `os_status` meta row and the latest check result. They never trigger a check, and a failure to read them hides the badge.
- Each badge has a visually hidden label for screen readers, such as "5 OS updates waiting".

## Non-goals

- No hub homepage, and the container table doesn't move.
- No security tag on dnf (see above), and no CPU on the homepage.

## Constraints

- Plain templates and CSS, using the existing tokens, so dark mode comes for free.
- The page works at phone width: the strip becomes 2 × 2, then one column, and list rows wrap.
- Tests are updated alongside, and the full suite must pass.
- Changelog: an entry under `[Unreleased]`, with no version bump.

## Left to the builder

The exact class names and markup, within the existing styles.

## Addendum – phone menu (owner, 2026-11-30)

The owner looked at the "Phone menu – today vs proposed" mock-up and said yes to it as drawn, with Check now staying in the bar.

**Why:** at phone width the header takes about 240 px over five rows, on every page.

**Below the existing 760 px breakpoint:**
- **One slim bar:** logo and server name, then the page's header action (Check now, shown as an icon-only button with an accessible name, still one tap away), then a menu button.
- **Menu button:** a `<details>` summary showing a burger icon, which becomes ✕ when open, with `aria-label` "Menu".
  - When the Server or Images badge count is above 0, a small update-blue dot shows on the button, and the label says "Menu – updates waiting".
- **The open panel** drops down under the bar, full width, over the page with a dimmed backdrop.
  - The same links as the desktop menu, as full-width 48 px rows. The current page is highlighted, and badges are written in words ("5 updates", "1 unused").
  - A divider, then the account name, an Auto / Light / Dark segmented choice (three submit buttons on the existing `/account/theme` form, with the current one marked `aria-pressed`), Account, and Sign out.
- **Nothing else from the header shows on phone:** the desktop links, theme button and avatar menu are hidden there.
- **Works without JS.** With JS, the panel closes on Escape (focus back to the button) and on a click outside, like the account menu.

**At and above 760 px nothing changes.**

**My calls:**
- Render the links from one Jinja macro so the two menus can't drift apart.
- Hide the Check now text on phone with a `visually-hidden` label span, in the two templates that set `header_actions` (dashboard, server).
