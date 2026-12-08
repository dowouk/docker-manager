# Branded sign-in page and expired-session redirect – design

Date: 2026-12-08

## Intent

Two things, asked for together:

1. **Expired sessions land on the sign-in page.** Today, when a session has run out and someone submits a form (for example Check now on the Updates page), the browser shows the raw JSON `{"detail":"Not signed in"}`. They should be taken to the sign-in page instead.
2. **The sign-in page follows the DOWO sign-in design** (the "Sign-in screen" in `../dowo-branding`, `web.signin` in its `brand.json` and `_signin_mock` in `page_sections.py`), and because Docker Manager is a public repo used by people other than DOWO, its look can be changed from Docker Manager's own Settings: colours, logo and text. Admins can also replace the favicon (the browser tab icon) across the whole dashboard. Docker Manager has its own default look, separate from DOWO's brand. Nothing DOWO-specific (no DOWO theme, colours or logo) ships in the image beyond the existing footer credit. DOWO's own deployment sets DOWO Group's colours and uploads its logo by hand.

## Goals

- Any signed-out browser request for a page or form submission ends on `/auth/login`, never on JSON.
- The signed-out pages (sign-in, first-run setup, invite, two-step code) use the split layout: a dark brand panel on the left, a white form panel on the right.
- Anton (headings) and Satoshi (text) are bundled in the image and used on those pages.
- An Admin can choose the panel colours, upload a logo and set the headline, strapline and left-hand footer from Settings.
- An Admin can upload a favicon that replaces the default on every page, signed in or not.

## Non-goals

- Custom fonts. Colours and logo only; no font upload or font choice.
- Restyling the signed-in app. It keeps Geist and its light/dark themes.
- A live preview in Settings (considered as approach C, deferred).
- Returning the person to the page they were on after signing in again. They land where sign-in already sends them.

## Anti-goals

- Loading anything from a third-party server on the sign-in page (fonts, images). Everything is served by Docker Manager.
- An uploaded logo becoming a way to run script on the dashboard's origin.
- Breaking API callers or the dashboard's own `fetch` calls, which rely on getting a 401 JSON answer.

## Constraints

- **Satoshi licence (ITF Free Font License v2.0).** It may be embedded but not modified: no subsetting, conversion or renaming. The owner has confirmed embedding unmodified files is fine. Ship Fontshare's own web font files, downloaded from Fontshare and left unchanged, with the licence text beside them, as `app/static/Satoshi-FFL.txt`. Anton is SIL OFL: ship `anton-400.woff2` with an OFL licence file, as Geist is today.
- The DOWO standard says sign-in screens are light only. These pages ignore the dark theme.
- In interface copy set in Satoshi, use a spaced hyphen, not an en dash, between phrases (DOWO rule: Satoshi's en dash is as long as an em dash). Code comments and docs keep en dashes.
- Settings live in the existing `SettingsService` (`app/settings_service.py`); uploaded files go under `settings.data_dir` (`/data`).
- The CHANGELOG gets an entry under `[Unreleased]`; no version bump.

## Approaches considered

- **A. A "Sign-in page" card in Settings (chosen).** It uses the existing `Field` and section machinery for colours and text, plus a small upload form for the logo. It is saved like every other setting and takes effect straight away.
- **B. Environment variables in the compose file.** Rejected: every change needs a restart and access to the server, and a logo upload doesn't fit.
- **C. A plus a live preview in Settings.** Deferred: about a third more work for something set once.

The owner picked A.

## Design

### 1. Expired-session redirect (`app/auth.py`, `AuthMiddleware._refuse`)

Today only `GET`/`HEAD` requests whose `Accept` includes `text/html` are redirected (302). The change: **any method** whose `Accept` includes `text/html` is redirected, with **303** for non-GET (so the browser follows it with a GET). A browser form submission sends `Accept: text/html…`; the dashboard's `fetch` calls send `*/*` and keep getting 401 JSON. The redirect target for a signed-out user becomes `/auth/login?expired=1` when the request carried a session cookie that no longer maps to a signed-in user, or that had timed out; the sign-in page then shows the note "Your session has expired - sign in again." A plain first visit with no session goes to `/auth/login` with no note. (Builder: if telling "expired" apart from "never signed in" is awkward with the session store, show the note on every redirect from a non-GET form submission and never on a GET.)

The 403 cases (forced page, pending) keep their current behaviour, but the same "any method with `text/html`" rule applies to them, so a form submitted by a pending user is redirected to `/pending` rather than shown JSON.

### 2. Fonts

- Add `app/static/Anton-Regular.woff2` (+ `Anton-OFL.txt`) and Satoshi's unmodified web font(s) (+ `Satoshi-FFL.txt`).
- `@font-face` rules in `app.css`, preloaded only by `base_public.html`.
- The `Dockerfile` and `.dockerignore` already ship `app/static`; check `test_packaging.py` for anything listing static files.

### 3. Settings: a new "Sign-in page" section

The new section key is `branding`, titled "Branding", placed after "Sign-in" in `SECTIONS`. It holds the sign-in page fields below, the logo upload (section 4) and the favicon upload (section 4a). There is no theme switch and no DOWO preset: the fields are the theme, and their defaults are Docker Manager's own look.

| Field | Kind | Default | Notes |
|---|---|---|---|
| `signin_bg` | colour | `#0B1220` | Panel background (deep navy) |
| `signin_colour_1` | colour | `#2496ED` | Gradient start; also the top-right glow |
| `signin_colour_2` | colour, optional | `#38BDF8` | Gradient middle; blank gives a two-colour gradient |
| `signin_colour_2_at` | int 1–99 | `50` | Where the middle colour sits, in % |
| `signin_colour_3` | colour | `#2DD4BF` | Gradient end; also the bottom-left glow |
| `signin_headline_1` | text | `Every container.` | Headline line 1 (white) |
| `signin_headline_2` | text | `Always up to date.` | Headline line 2 (in the gradient) |
| `signin_tagline` | text (2 lines) | `Updates for this server, in one place.` / `What's new, what changed and what's next.` | The two-line strapline; one textarea, at most two lines |
| `signin_footer` | text, optional | `Docker Manager` | Left-hand footer; blank hides it |

- A new `colour` field kind: `<input type="color">` (with a text fallback so an optional colour can be blank), validated to `#rrggbb` and lower-cased on save.
- The defaults (blue to sky to teal on deep navy) are Docker Manager's own look and my proposal; the owner can change them. DOWO's deployment can reproduce the DOWO Group design exactly by setting background `#0C0824`, colours `#5A3FE8`, `#E0338A` at `45`, and `#FF7A3D`. The README says how to set your own colours, but doesn't mention DOWO.
- The text defaults are my proposal too.

The panel background follows the dowo-branding recipe (`signin_glow`): `radial-gradient(circle at 85% 10%, rgba(colour1,.45), transparent 45%), radial-gradient(circle at 30% 120%, rgba(colour3,.4), transparent 50%), bg`. The headline gradient is `linear-gradient(90deg, colour1, colour2 at%, colour3)`, or two stops without the middle colour. Colours reach the page as CSS custom properties in a `style` attribute on the panel (`--si-bg`, `--si-g1`, `--si-g3`, `--si-grad`), built server-side from validated hex values only.

### 4. Logo upload

- The Branding card has a separate form (`POST /settings/signin-logo`, Admin, CSRF, multipart) with a file input and a "Use the default logo" button (`POST /settings/signin-logo/reset`).
- Accepted: PNG, JPEG, WebP or SVG, up to 512 KB, checked by magic bytes (and for SVG, that it parses as XML with an `<svg>` root). The file is stored as `/data/signin-logo` plus the type in settings (`signin_logo_type`), replacing any previous one.
- It is served at `GET /branding/logo` with no sign-in needed (the sign-in page shows it), `Cache-Control: no-cache` plus an ETag, `X-Content-Type-Options: nosniff`, and for every type `Content-Security-Policy: default-src 'none'; style-src 'unsafe-inline'; sandbox`, so an SVG opened directly can't run script. The page shows it only through `<img>`.
- The auth middleware's public-path list gains `/branding/logo`.
- Default (nothing uploaded): the current cube mark, drawn in white, with the server name beside it in Satoshi 700, as now but on the dark panel.
- The help text says the logo sits on the dark panel, so a light or white version works best, shown at 44 px high.

### 4a. Favicon upload

- The same pattern as the logo: a form in the Branding card (`POST /settings/favicon`, Admin, CSRF, multipart) and a "Use the default icon" button (`POST /settings/favicon/reset`).
- Accepted: PNG, ICO or SVG, up to 256 KB, checked by magic bytes (SVG as for the logo). A PNG must be square, read from its header, and should be at least 180 px; a smaller one is still accepted, but the help text recommends a 512 px square PNG.
- Stored as `/data/favicon` plus the type in settings (`favicon_type`); served at `GET /branding/favicon` with no sign-in needed, with the same headers as the logo (ETag, `no-cache`, nosniff, the sandbox CSP). Add it to the middleware's public paths.
- `base.html` and `base_public.html` both get their icon links from one template global. With nothing uploaded, they keep today's links (`/static/favicon.ico`, `/static/icon-512.png`, apple-touch-icon). With an upload, they get a single `<link rel="icon">` with the right `type` pointing at `/branding/favicon?v={etag}` (the version busts browser caches, which hold favicons stubbornly), plus `apple-touch-icon` at the same URL when it's a PNG.
- There is no `/favicon.ico` route today and none is added; the `<link>` tags are enough.

### 5. The layout (`base_public.html`, `signin.html`, `app.css`)

This follows the dowo-branding mock-up (`.wsx-au` and friends) at real sizes, 1 em = 15 px:

- **Full height, two equal columns.** Below 800 px it becomes one column with the panel on top, the headline drops to 40 px and the left footer is hidden.
- **Left panel:** background as above; padding 34 px 40 px; logo top left (44 px high); headline in Anton, upper case, 60 px, line height .98, pushed to the middle with auto margins. Line 2 uses the gradient (`background-clip: text`). The two-line strapline is in Satoshi 500, `#C9CBE0`, max 40ch, one line under the other. The footer (`signin_footer`) at the foot is 12 px, `#8D90AE`.
- **Right panel:** white, with the form centred, max 340 px wide, centred text. The heading "Sign in" is Anton 40 px upper case. Then the notes and errors (existing `.notice` styles, restyled to fit), then the buttons:
  - **Sign in with Microsoft** (when Entra is set up): a full-width 48 px ink pill (`#0F131F`, hover `#262C3E`) with Microsoft's four squares drawn in CSS, as in dowo-branding's `_ms_button`.
  - **Local sign-in** (when enabled): under the Microsoft button. When both are on, an "or" divider comes first. When Microsoft is off, the local form is the only thing shown, with no divider. The `hide_local_for_non_admins` "Admin sign-in" disclosure stays as it is, styled to fit. Fields follow the DOWO standard: 38 px high, 8 px radius, `#D6D8E1` border, 2 px focus outline in the gradient's start colour; labels Satoshi 600 13 px. The submit button is an ink pill, or a quiet pill (white, `#E3E5EC` border) when Microsoft is also shown.
  - **Right footer:** centred at the foot, `© {year} DOWO UK` linking to the repo as now, 12 px `#8D93A5`, with the version `v{app_version}` after it. Not configurable.
- **Page title:** `Sign in - {server_name}` (spaced hyphen).
- **Other pages:** setup, invite and two-step use the same shell, with their own heading in place of "Sign in" and their existing forms restyled with the same field and button rules. The `_PENDING_PAGE` in `auth.py` is out of scope.
- **Light only:** `color-scheme: light` on these pages; they ignore the user's theme.

### 6. Where the values come from

`base_public.html` needs the branding on every public page. Add one helper (for example `branding_context(settings)` in a new `app/branding.py`) that returns the resolved colours, gradient, text lines, footer and logo URL. Register it as a template global, as `server_name` is, so every public page gets it without each route passing it. Keep the defaults and colour maths (hex to rgba) in that module, with unit tests.

## Tests (unit, alongside the code)

- Middleware: POST with `Accept: text/html` and no session gives 303 to `/auth/login`; POST with `Accept: */*` gives 401 JSON; GET behaviour unchanged; the 403 paths with `text/html` redirect.
- Settings: the colour kind accepts `#abc123`, lower-cases, and rejects `red`, `#abc` and `url(...)`; the optional middle colour may be blank; the position is 1–99; the tagline allows at most two lines.
- Branding helper: the defaults resolve to the Docker Manager look; three colours give a three-stop gradient at the set position; a blank middle colour gives two stops; hex converts to the right rgba.
- Favicon: upload accepts PNG, ICO and SVG; rejects a non-square PNG, a wrong magic number and an oversize file; the icon links change on signed-in and signed-out pages and carry the version; reset restores the default links.
- Logo: upload accepts each type and rejects a wrong magic number, an oversize file and a non-SVG XML file; it is Admin-only and needs CSRF; it serves the CSP, nosniff and ETag headers; reset falls back to the default mark.
- Sign-in page renders: Microsoft only, local only, both (divider present), hide-local disclosure, expired note, custom footer, blank footer hidden.
- Packaging: the new font files and licences are in the image.

## Changes after approval (owner, 2026-12-08)

- The default name is **DOWO Docker Manager**: the `server_name` default (`app/config.py`, README table) and the `signin_footer` default.
- The bundled default favicon is DOWO's Docker Manager icon from `../dowo-branding/assets/apps/docker-manager/` (`favicon.ico`, `icon-512.png`, and `icon-180.png` as the apple-touch-icon), replacing `app/static/favicon.ico` and `app/static/icon-512.png`. An uploaded favicon still replaces it. This relaxes the "nothing DOWO-specific ships" rule for the name and favicon only; the sign-in colours and logo stay Docker Manager's own.

## Calls made after the builder check

- The session middleware drops an expired session before the auth guard sees it, so "expired" can't be told apart from "never signed in". Use the fallback: show the expired note on any redirect from a non-GET form submission, and never on a GET.
- The new settings go in `UI_ONLY`, so environment variables never lock them (approach B was rejected).
- Satoshi comes straight from Fontshare's own download, unchanged. The licence text is copied from `../dowo-branding/assets/type/fonts/Satoshi-FFL.txt`.
- Existing messages that appear on the signed-out pages (for example `LOCKED_MESSAGE` and "Sign-in isn't set up – see the README") switch to a spaced hyphen.
- Once a logo has been uploaded, the server name is no longer shown beside it.

## Left to the builder

- Exact CSS class names and how `app.css` is organised (keep it in `app.css`).
- Whether colour fields hide with JS.
- The storage format for `signin_logo_type` (a plain setting is fine).
- README: a short "Sign-in page" note under configuration.
