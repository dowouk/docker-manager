# Branded sign-in page and expired-session redirect – implementation plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Send expired form submissions to sign-in instead of JSON, give the signed-out pages the DOWO split sign-in layout, and let Admins set its colours, text, logo and the site favicon from Settings.

**Architecture:**
- The auth guard redirects any `text/html` request, not only GET.
- A new `app/branding.py` does three things:
  - turns settings into the sign-in panel's look (CSS custom properties, text lines);
  - stores, validates and serves the uploaded logo and favicon in `{data_dir}/branding/`;
  - provides template globals that both base templates read.
- New `Settings` fields plus a `colour` field kind slot into the existing Settings machinery as a "Branding" section.

**Tech stack:** FastAPI, Jinja2, pydantic-settings, pytest, plain CSS in `app/static/app.css`.

**Spec:** `docs/superpowers/specs/2026-12-08-branded-sign-in-design.md`

## Global constraints

- UK English. Interface copy on the signed-out pages (shown in Satoshi) uses a spaced hyphen ` - `, not an en dash. Code comments, docs and the CHANGELOG keep en dashes, and never use em dashes.
- No requests to third-party servers from any page. All fonts and images are served by the app.
- Satoshi files are Fontshare's own, byte for byte, with `Satoshi-FFL.txt` beside them. Anton is OFL, with `Anton-OFL.txt`.
- The only DOWO-specific things that ship are the right-hand footer credit `© {year} DOWO UK`, the default name "DOWO Docker Manager" and the default favicon (DOWO's Docker Manager icon). The sign-in colours and logo are Docker Manager's own.
- The signed-out pages are light only (`color-scheme: light`). The signed-in app keeps Geist and its themes.
- Commit messages are plain English saying what changed. No `Co-Authored-By` trailers or "Generated with" lines. Don't bump the version.
- Run the full suite with `.venv/bin/pytest -q`. If there's no `.venv`, use `python -m pytest -q`.

## Review focus

1. **An upload that isn't what it claims.** A `.png` that's really HTML, an SVG carrying `<script>` or `<!ENTITY>`, an empty file, or a 10 MB file. Each is refused with a clear message, the old file is kept, and the served response always carries the sandbox CSP. Task 4 owns this.
2. **A form submitted with an expired session.** Every POST form (Check now, Update, Settings save, Sign out) with `Accept: text/html` ends on `/auth/login?msg=expired`, while the dashboard's own `fetch` calls (`Accept: */*`) still get 401 JSON. Task 1 owns this.
3. **Hostile colour values.** A value such as `#000;background:url(x)`, `red` or `#ABC` saved through the form never reaches the page's `style` attribute. Task 2 owns this.
4. **Empty or whitespace text fields.** A blank headline line, strapline or footer doesn't leave empty elements or a stray `<br>`. Optional fields hide, and required ones show the field error. Tasks 2 and 5 own this.
5. **A favicon or logo deleted from disk behind the app's back.** The pages fall back to the defaults with no 500 error. Task 4 owns this.

---

### Task 1: Redirect expired form submissions to sign-in

**Files:**
- Modify: `app/auth.py` (`AuthGuardMiddleware._refuse`)
- Modify: `app/signin.py` (`SIGNIN_NOTES`)
- Test: `tests/test_auth.py`, `tests/test_signin_routes.py`

**Interfaces:** Produces the sign-in note key `expired`.

- [ ] **Step 1: Write the failing tests.** In `tests/test_auth.py`, replace the POST half of `test_non_html_or_post_gets_401_json` and add tests:

```python
def test_non_html_gets_401_json(client_app):
    r = client_app.get("/", headers={"Accept": "application/json"})
    assert r.status_code == 401 and r.json() == {"detail": "Not signed in"}
    r = client_app.post("/check", headers={"Accept": "*/*"})
    assert r.status_code == 401 and r.json() == {"detail": "Not signed in"}

def test_html_form_post_redirects_to_login_with_expired_note(client_app):
    r = client_app.post("/check", headers={"Accept": "text/html,application/xhtml+xml"})
    assert r.status_code == 303 and r.headers["location"] == "/auth/login?msg=expired"

def test_html_get_has_no_expired_note(client_app):
    r = client_app.get("/", headers={"Accept": "text/html"})
    assert r.status_code == 302 and r.headers["location"] == "/auth/login"
```

  Add one test for the 403 path: a pending user POSTing with `Accept: text/html` gets 303 to `/pending`. Build it in the same way as `test_pending_user_only_reaches_pending_page`.

  In `tests/test_signin_routes.py`, add a test: `GET /auth/login?msg=expired` shows `Your session has expired - sign in again.`

- [ ] **Step 2: Run them and check they fail.** Run `.venv/bin/pytest tests/test_auth.py tests/test_signin_routes.py -q`. The new tests should fail on the status code, 401 instead of 303.

- [ ] **Step 3: Implement.** In `_refuse`, treat any request whose `Accept` contains `text/html` as a browser navigation:
  - **GET/HEAD:** a 302 redirect to `location`, as now.
  - **Other methods:** a 303 redirect. When `location == "/auth/login"` and the status is 401, the target becomes `/auth/login?msg=expired`.
  - Leave the JSON branches as they are.
  - Add `"expired": "Your session has expired - sign in again."` to `SIGNIN_NOTES`.
  - Update the module docstring line if it describes the GET-only rule.

- [ ] **Step 4: Run the full suite and check everything passes.** Run `.venv/bin/pytest -q`.

- [ ] **Step 5: Commit** – "Send expired form submissions to the sign-in page instead of showing JSON".

---

### Task 2: Branding settings and the colour field kind

**Files:**
- Modify: `app/config.py`, `app/settings_service.py`, `app/templates/settings.html`
- Test: `tests/test_settings_service.py` (add to it if it exists; otherwise create it)

**Interfaces:**
- Produces new `Settings` attributes, all in `UI_ONLY`:
  - `signin_bg: str = "#0b1220"`
  - `signin_colour_1: str = "#2496ed"`
  - `signin_colour_2: str | None = "#38bdf8"`
  - `signin_colour_2_at: int = 50`
  - `signin_colour_3: str = "#2dd4bf"`
  - `signin_headline_1: str = "Every container."`
  - `signin_headline_2: str = "Always up to date."`
  - `signin_tagline: Annotated[list[str], NoDecode] = ["Updates for this server, in one place.", "What's new, what changed and what's next."]`
  - `signin_footer: str | None = "DOWO Docker Manager"`
- Produces `SECTIONS["branding"] == "Branding"`, ordered right after `"signin"`.
- Produces `Field.kind` gaining `"colour"` and `"lines"`.

- [ ] **Step 1: Write the failing tests.** Use `SettingsService` with a temp store, following the existing tests' pattern.
  - `test_colour_field_lowercases`: saving `signin_colour_1="#ABC123"` stores `"#abc123"`.
  - `test_colour_field_rejects` (parametrised over `"red"`, `"#abc"`, `"#abc1234"`, `"#000;background:url(x)"`, `"url(x)"`): raises `SettingsError` with `"signin_colour_1"` in `.errors`.
  - `test_optional_middle_colour_may_be_blank`: `signin_colour_2=""` gives `effective().signin_colour_2 is None`. A blank `signin_colour_1` is an error.
  - `test_middle_position_bounds`: 0 and 100 are errors; 1, 45 and 99 are fine.
  - `test_tagline_at_most_two_lines`: `"a\nb"` is stored as `["a", "b"]`; `"a\nb\nc"` is an error; blank lines are dropped; `""` is an error.
  - `test_branding_fields_are_never_locked_by_env`: set the environment variable `SIGNIN_BG=#ffffff`; `locked("signin_bg")` is `None`.
  - `test_blank_footer_clears`: `signin_footer=""` gives `None`.
  - `test_default_name`: `Settings(_env_file=None)` without `SERVER_NAME` has `server_name == "DOWO Docker Manager"` and `signin_footer == "DOWO Docker Manager"`.
  - `test_branding_section_after_signin`: `list(SECTIONS)` places `"branding"` right after `"signin"`.

- [ ] **Step 2: Run them and check they fail.**

- [ ] **Step 3: Implement.**
  - Add the attributes to `Settings`. Add `signin_tagline` to the `_split_commas` validator's sibling as its own `mode="before"` validator, which splits a string on newlines.
  - Change the `server_name` default to `"DOWO Docker Manager"`. Search the tests for anything that assumed `"Docker Manager"` as the default name.
  - Add all nine names to `UI_ONLY`.
  - Add the `FIELDS`, with `section="branding"`, in the table's order. Labels and help text:
    - "Background" – "The dark panel behind the logo and headline."
    - "Gradient start" – "Also the glow at the top right."
    - "Gradient middle (optional)" – "Leave blank for a two-colour gradient."
    - "Middle colour position (%)" – 1–99.
    - "Gradient end" – "Also the glow at the bottom left."
    - "Headline, first line"
    - "Headline, second line (in the gradient)"
    - "Strapline" – "Up to two lines, one under the other." – kind `lines`.
    - "Footer text" – "Shown at the foot of the panel. Leave blank to hide it." – optional.
  - `_parse`:
    - `colour`: blank becomes `None` if optional, otherwise "Enter a colour". The value must match `^#[0-9a-fA-F]{6}$`, otherwise "Use a colour like #2496ed". Lower-case it.
    - `lines`: split on lines, strip each, drop blanks. 0 lines gives "Enter a value"; more than 2 gives "Use at most two lines".
  - `_form_string`: a `lines` list joins with `"\n"`.
  - `settings.html`, `colour` kind: a `<input type="color">` paired with a text input of the same `name` would post twice. Use one text input `class="input mono input-short"` with `pattern="#[0-9a-fA-F]{6}"`, and beside it an `<input type="color" aria-hidden="true" tabindex="-1" data-colour-for="f-{{ name }}">`. A few lines in `app.js` keep the two in step both ways. The picker has no `name`.
  - `settings.html`, `lines` kind: render as the existing textarea with `rows="2"`.

- [ ] **Step 4: Run the full suite and check everything passes.**

- [ ] **Step 5: Commit** – "Add sign-in page colour and text settings".

---

### Task 3: Turn the settings into the panel's look

**Files:**
- Create: `app/branding.py`
- Modify: `app/main.py` (template globals in `create_app` near line 651, and `apply_settings`)
- Test: `tests/test_branding.py`

**Interfaces:**
- Consumes: the Task 2 settings attributes.
- Produces: `signin_look(settings: Settings) -> dict`, with these keys:
  - `style`: a string for a `style=""` attribute, e.g. `--si-bg:#0b1220;--si-glow-1:rgba(36,150,237,.45);--si-glow-3:rgba(45,212,191,.4);--si-grad:linear-gradient(90deg,#2496ed,#38bdf8 50%,#2dd4bf);--si-accent:#2496ed`;
  - `headline`: a tuple of two strings;
  - `tagline`: a list of strings;
  - `footer`: a string or `None`.
- Produces: the Jinja global `signin_look` – a zero-argument callable returning `signin_look(app.state.settings)`, so it is always current after a save.

- [ ] **Step 1: Write the failing tests.**
  - `test_defaults`: `signin_look(Settings(_env_file=None))["style"]` contains `--si-bg:#0b1220`, `rgba(36,150,237,.45)`, `rgba(45,212,191,.4)` and `linear-gradient(90deg,#2496ed,#38bdf8 50%,#2dd4bf)`.
  - `test_three_stops_at_position`: colours `#5a3fe8`, `#e0338a` at 45 and `#ff7a3d` give `linear-gradient(90deg,#5a3fe8,#e0338a 45%,#ff7a3d)`.
  - `test_two_stops_without_middle`: `signin_colour_2=None` gives `linear-gradient(90deg,#2496ed,#2dd4bf)`.
  - `test_bad_stored_colour_falls_back`: a `Settings` built with `signin_bg="red;x"` (simulating a bad stored row) gives the default `#0b1220`. Validate with the same regex; never trust the stored value.
  - `test_blank_footer_is_none`.

- [ ] **Step 2: Run them and check they fail.**

- [ ] **Step 3: Implement `signin_look`** in `app/branding.py`.
  - Add `DEFAULTS`, a dict of the five colour defaults, so the fallback and `config.py` agree. Have `config.py` import from `branding` or the other way round; choose one, but don't define the colours twice.
  - Add `_rgba(hex, alpha) -> str`.
  - Register `signin_look` in `env.globals.update(...)` in `create_app`.

- [ ] **Step 4: Run the full suite and check everything passes.**

- [ ] **Step 5: Commit** – "Work out the sign-in panel's colours and text from the settings".

---

### Task 4: Logo and favicon uploads

**Files:**
- Modify: `app/branding.py`, `app/auth.py` (`_PUBLIC_PREFIXES`), `app/main.py` (routes and globals), `app/templates/settings.html`, `app/templates/base.html`, `app/templates/base_public.html`
- Test: `tests/test_branding.py`, `tests/test_branding_routes.py`

**Interfaces:**
- Produces in `app/branding.py`:
  - `class UploadRejected(ValueError)` – its message is user-facing.
  - `LOGO = Asset("logo", max_bytes=512 * 1024, types=("png", "jpeg", "webp", "svg"))`
  - `FAVICON = Asset("favicon", max_bytes=256 * 1024, types=("png", "ico", "svg"), square_png=True)`
  - `sniff(data: bytes) -> str | None` returns `"png" | "jpeg" | "webp" | "ico" | "svg" | None`.
  - `save_asset(data_dir: str, asset: Asset, data: bytes) -> None` validates and writes `{data_dir}/branding/{asset.name}.{ext}` atomically (temp file, then `os.replace`), and removes any other extension's file for that asset. It raises `UploadRejected`.
  - `remove_asset(data_dir, asset) -> None`.
  - `current_asset(data_dir, asset) -> tuple[str, str, bytes] | None` returns (media type, version, bytes), where the version is the first 12 hex characters of the SHA-256. A missing or unreadable file gives `None`.
- Produces routes:
  - `GET /branding/logo` and `GET /branding/favicon`: public, 404 when there is no upload.
  - `POST /settings/branding/logo`, `POST /settings/branding/logo/reset`, `POST /settings/branding/favicon`, `POST /settings/branding/favicon/reset`: Admin only, `Depends(verify_csrf)`, each redirecting to `/settings?msg=…#branding`.
- Produces Jinja globals:
  - `branding_logo()` returns the URL `/branding/logo?v={version}` or `None`.
  - `favicon_links()` returns a list of `{"rel", "href", "type", "sizes"}` dicts.

- [ ] **Step 1: Write the failing unit tests** in `tests/test_branding.py`:
  - `sniff`: PNG, JPEG, WebP (`RIFF....WEBP`), ICO (`\x00\x00\x01\x00`) and SVG are each recognised; for SVG, after stripping a BOM and whitespace, it starts with `<?xml` or `<svg`, and parsing gives a root tag ending in `svg`.
  - `save_asset` rejects:
    - an empty file – "Choose a file";
    - an oversize file – "That file is too big – the limit is 512 KB" (written with a spaced hyphen: "…too big - the limit…");
    - a wrong type for the asset, e.g. ICO as the logo – "Use a PNG, JPEG, WebP or SVG file";
    - an SVG containing `<!DOCTYPE` or `<!ENTITY` (case-insensitive) – "That SVG can't be used";
    - an SVG containing `<script` or ` on…=` event attributes – the same message;
    - a non-square PNG favicon, read from the IHDR width and height (bytes 16–24) – "Use a square image".
  - After a rejected upload, the previous file is untouched.
  - `save_asset` replacing a PNG logo with an SVG leaves only `logo.svg`.
  - `current_asset` returns `None` after the file is deleted by hand.

- [ ] **Step 2: Write the failing route tests** in `tests/test_branding_routes.py`, using `make_app` and `logged_in_client` as in `tests/test_routes.py`:
  - Upload a PNG logo as an Admin (multipart field `file`, plus `csrf_token`), and get a 303 to `/settings?msg=logo_saved#branding`.
  - `GET /branding/logo` without a session gives 200, `image/png`, and these headers:
    - `X-Content-Type-Options: nosniff`;
    - `Content-Security-Policy: default-src 'none'; style-src 'unsafe-inline'; sandbox`;
    - `Cache-Control: no-cache`;
    - an `ETag`.
  - A request with a matching `If-None-Match` gets a 304.
  - A Viewer or Operator gets 403 on the upload; a request with no CSRF token is refused.
  - A rejected upload re-renders Settings with status 400 and the message in the Branding card.
  - Reset gives a 404 from `/branding/logo` afterwards.
  - The favicon: after an upload, `GET /` (signed in) and `GET /auth/login` both contain `href="/branding/favicon?v=` and no longer contain `/static/favicon.ico`. After reset, both contain `/static/favicon.ico` again.
  - `/branding/../check` is still guarded. Add `/branding/` to the existing prefix-tricks parametrisation as `"/branding/../check"`.
  - Add the new routes to `assert_all_routes_guarded`'s public list if it keeps one; check `tests/auth_helpers.py`.

- [ ] **Step 3: Run them and check they fail.**

- [ ] **Step 4: Implement.**
  - **Public path:** add `"/branding/"` to `_PUBLIC_PREFIXES`.
  - **Upload routes:** read `UploadFile` with a size cap. Read `max_bytes + 1` and reject if longer, so an oversize file is never read whole. Audit `"Branding: logo replaced"` / `"logo reset"` / `"favicon replaced"` / `"favicon reset"` with `store.add_audit(user.email, "settings", …)`.
  - **Flash messages:** add `logo_saved`, `logo_reset`, `favicon_saved` and `favicon_reset` to `SETTINGS_FLASH`.
  - **Rejection message:** on `UploadRejected`, call `render_settings(..., 400, section="branding", flash=(str(exc), "error"))`, or pass a new `branding_error`; choose whichever the template shows inside the card.
  - **Serving:** return a `Response` with the bytes and the headers above. Media types:
    - `png` – `image/png`
    - `jpeg` – `image/jpeg`
    - `webp` – `image/webp`
    - `ico` – `image/x-icon`
    - `svg` – `image/svg+xml`
  - **`favicon_links()`:**
    - **No upload:** the default links – icon `/static/favicon.ico` at sizes `16x16 32x32`, icon `/static/icon-512.png` at `512x512`, and `apple-touch-icon` `/static/icon-180.png`.
  - **Default icon files:** copy DOWO's Docker Manager icons from `../dowo-branding/assets/apps/docker-manager/` over `app/static/favicon.ico` and `app/static/icon-512.png`, and add `app/static/icon-180.png`. Check `grep -rn icon-512 app` for other users, such as a web manifest or emails, and keep them working.
    - **Upload:** one `icon` link with `type`, plus an `apple-touch-icon` when the upload is a PNG.
  - **Templates:** `base.html` and `base_public.html` loop over `favicon_links()` in place of their hard-coded links.
  - **Settings card:** in the Branding card of `settings.html`, after the fields form, add two small forms with `enctype="multipart/form-data"`, a file input (`accept` matching the types) and a reset button, shown only when an upload exists. For the logo, show a preview (`<img>` on a `--si-bg` swatch).
    - Logo help text: "Shown at the top left of the sign-in panel, 44 px high. The panel is dark, so a white or light logo works best. PNG, JPEG, WebP or SVG, up to 512 KB."
    - Favicon help text: "The icon in the browser tab, on every page. A 512 px square PNG works best. PNG, ICO or SVG, up to 256 KB."

- [ ] **Step 5: Run the full suite and check everything passes.**

- [ ] **Step 6: Commit** – "Let Admins upload a sign-in logo and a favicon".

---

### Task 5: Fonts and the split sign-in layout

**Files:**
- Create:
  - `app/static/Anton-Regular.woff2` and `app/static/Anton-OFL.txt`;
  - Satoshi's Fontshare web file or files (e.g. `app/static/Satoshi-Variable.woff2`) and `app/static/Satoshi-FFL.txt`.
- Modify:
  - `app/static/app.css`;
  - `app/templates/base_public.html`, `signin.html`, `setup.html`, `invite.html` and `totp.html`;
  - `app/signin.py` (`LOCKED_MESSAGE`) and `app/setup.py` (user-facing strings shown on these pages: en dash to spaced hyphen).
- Test: `tests/test_signin_routes.py`, `tests/test_setup.py`, `tests/test_packaging.py`.

**Interfaces:** Consumes `signin_look()` from Task 3, and `branding_logo()` and `favicon_links()` from Task 4.

- [ ] **Step 1: Get the fonts.**
  - **Anton:** copy `../dowo-branding/sources/fonts/anton-400.woff2` to `app/static/Anton-Regular.woff2`. Fetch the OFL text from `https://raw.githubusercontent.com/google/fonts/main/ofl/anton/OFL.txt` into `Anton-OFL.txt`.
  - **Satoshi:** download the family zip from `https://api.fontshare.com/v2/fonts/download/satoshi` into the scratchpad. Copy its `Fonts/WEB/fonts/Satoshi-Variable.woff2` (and `Satoshi-VariableItalic.woff2` only if a page uses italics; none do, so skip it) unchanged.
  - **Licence:** copy `../dowo-branding/assets/type/fonts/Satoshi-FFL.txt`.
  - **Check:** confirm with `shasum` that the copied Satoshi file matches the one in the zip.

- [ ] **Step 2: Write the failing tests.**
  - `tests/test_signin_routes.py`:
    - **Microsoft and local:** the page has `class="si-ms"` ("Sign in with Microsoft"), then `class="si-or"`, then the email field, in that order (compare `.index()` positions).
    - **Local only (Entra not configured):** no `si-ms` and no `si-or`.
    - **Hide-local on with Entra:** the `<details>` disclosure is present, and `si-or` is inside it or absent; choose one and pin it.
    - **Panel and footers:** the `si-page` element carries `style="--si-bg:#0b1220;`, the headline texts, the two strapline lines with `<br>` between them and none at the ends, `DOWO Docker Manager` in `class="si-foot"`, and `© ` with `DOWO UK` in `class="si-copy"`.
    - **Blank footer:** after saving `signin_footer=""`, there is no `si-foot` element.
    - **Uploaded logo:** the panel shows `<img` with `/branding/logo?v=` and not the server name. With no upload, it shows the cube SVG and `test-server`.
    - **Title and theme:** `<title>Sign in - test-server</title>`, and the page has no `data-theme`.
    - **No dashes:** no `–` character in the rendered sign-in page, its locked message, or the setup, invite and two-step pages.
  - `tests/test_setup.py`: the setup page renders inside `class="si-page"`.
  - `tests/test_packaging.py`: `app/static` holds `Anton-Regular.woff2`, `Anton-OFL.txt`, `Satoshi-FFL.txt` and at least one `Satoshi-*.woff2`.

- [ ] **Step 3: Run them and check they fail.**

- [ ] **Step 4: Implement.** `base_public.html` becomes the split shell:

```
<body class="si-body">
  <main class="si-page" style="{{ look.style }}">        (look = signin_look())
    <section class="si-panel">
      logo: <img class="si-logo-img" src=branding_logo() alt="{{ server_name }}">  OR  cube SVG + server_name
      <h2 class="si-big">{{ headline[0] }}<br><span class="si-grad">{{ headline[1] }}</span></h2>
      <p class="si-tag">lines joined with <br></p>
      {% if look.footer %}<p class="si-foot">{{ look.footer }}</p>{% endif %}
    </section>
    <section class="si-side">
      <div class="si-form">{% block content %}{% endblock %}</div>
      <p class="si-copy">© {{ current_year() }} <a href="https://github.com/dowouk/docker-manager">DOWO UK</a> · v{{ app_version }}</p>
    </section>
  </main>
</body>
```

  The `<head>`:
  - preloads both woff2 files;
  - has `<meta name="color-scheme" content="light">`;
  - sets the title block suffix to ` - {{ server_name }}`;
  - includes `favicon_links()`.

  `_footer.html` is not included here.

  **CSS** (a new block in `app.css`; sizes from the spec, section 5):
  - **Fonts:** `@font-face` for `"Anton"` (400) and `"Satoshi"` (300–900, variable).
  - **Page:** `.si-page`: a grid of `1fr 1fr`, with `min-height: 100vh` and `min-height: 100dvh`.
  - **Panel:**
    - `.si-panel`: background `radial-gradient(circle at 85% 10%, var(--si-glow-1), transparent 45%), radial-gradient(circle at 30% 120%, var(--si-glow-3), transparent 50%), var(--si-bg)`; white text; padding 34px 40px; flex column.
    - `.si-logo-img`: height 44px, width auto.
    - `.si-big`: margin `auto 0 .3em`; Anton 60px/.98; upper case.
    - `.si-grad`: `background: var(--si-grad)` with `background-clip: text`, text colour transparent.
    - `.si-tag`: `#C9CBE0`, max-width 40ch, `margin: 0 0 auto`.
    - `.si-foot`: 12px, `#8D90AE`.
  - **Form side:**
    - `.si-side`: white; padding 34px 40px; flex column.
    - `.si-form`: margin auto; max-width 340px; width 100%; centred text.
    - `.si-form h1`: Anton 40px, upper case, line height 1.
  - **Microsoft button and divider:**
    - `.si-ms`: a 48px ink pill, `#0F131F` with hover `#262C3E`, Satoshi 700 15px. The four squares are drawn as in `_ms_button`, 8px each with a 2px gap: `#F25022 #7FBA00 #00A4EF #FFB900`.
    - `.si-or`: a divider with lines either side.
  - **Fields and labels:** 38px high, 8px radius, a `#D6D8E1` border, and a `2px solid var(--si-accent)` focus outline with a 1px offset. Labels are Satoshi 600 13px and left-aligned.
  - **Submit buttons:** pill. Ink, or quiet when Microsoft is shown: white with a `#E3E5EC` border that turns ink on hover.
  - **Notices:** restyle `.notice` inside `.si-form`.
  - **Copyright:** `.si-copy` is centred, 12px, `#8D93A5`.
  - **Below 800px:** one column, the panel padding 24px, `.si-big` 40px, `.si-foot` hidden, `min-height` auto.

  The style sits on `.si-page`, so the form side can use `--si-accent` too.

  **Templates:**
  - **`signin.html`:**
    - The Microsoft button becomes `<a class="si-ms" href="/auth/entra"><i aria-hidden="true"><b></b><b></b><b></b><b></b></i>Sign in with Microsoft</a>`.
    - When `entra and local and not disclosure`, add `<p class="si-or"><span>or</span></p>` before the form.
    - Keep `.auth-disclosure`, styled to fit.
    - Change "Sign-in isn't set up – see the README" to use a spaced hyphen.
  - **`setup.html`, `invite.html`, `totp.html`:** keep their forms and headings; only the classes they need for the new field and button styles change. Check each still renders and its tests pass.

- [ ] **Step 5: Run the full suite and check everything passes.**

- [ ] **Step 6: Look at it.** Start the app locally (see the README's development section) and open `/auth/login` at 1280px and 390px wide. Check it against the dowo-branding mock-up (`../dowo-branding/site/index.html`, "Sign-in screen"). Fix the spacing until the two look alike.

- [ ] **Step 7: Commit** – "Give the sign-in pages the split branded layout with Anton and Satoshi".

---

### Task 6: README and CHANGELOG

**Files:** `README.md`, `CHANGELOG.md`

- [ ] **Step 1: README.** Add a "Sign-in page and favicon" part under configuration. It says:
  - where the Branding card is;
  - what each colour does;
  - the logo and favicon limits.

  Update the `SERVER_NAME` default in the settings table to `DOWO Docker Manager`. Don't mention DOWO's own colours.

- [ ] **Step 2: CHANGELOG.** Use the `dowo:changelog` skill to add entries under `[Unreleased]`:
  - Added: the branded split sign-in page with its colour, text, logo and favicon settings.
  - Changed: the signed-out pages use Anton and Satoshi; the default name is "DOWO Docker Manager"; the default favicon is the DOWO Docker Manager icon.
  - Fixed: an expired session no longer shows `{"detail":"Not signed in"}` after submitting a form.

- [ ] **Step 3: Run the full suite** – `.venv/bin/pytest -q`, including the CHANGELOG and version check.

- [ ] **Step 4: Commit** – "Document the sign-in page settings".
