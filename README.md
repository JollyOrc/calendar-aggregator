# calendar-aggregator

Merges several calendars into one calendar feed (ICS), e.g. for an e-ink
display such as TRMNL. Every appointment shows only its title and time,
nothing else. Runs as one Docker container, e.g. on a Synology NAS.

This project was created as an exercise to learn how to use AI agents for coding. None of the code was written by hand. I am not a developer - use this at your own discretion.

Calendar types:

- **Exchange through Outlook on the web** (`ews`): you sign in once in a
  browser view of the container (also behind a sign-in gateway with 2FA). The
  container keeps that session alive by checking the calendar every few
  minutes, with the saved cookies and without a browser.
- **Microsoft 365** (`graph`): your own Entra app registration (public client,
  redirect URI `http://localhost:8081`, delegated `Calendars.Read` +
  `offline_access`). You sign in once. The container keeps a renewal token,
  no password.
- **CalDAV** (`caldav`): user name and password, best of a separate read-only
  account that can only see the calendar.
- **ICS address** (`ics`): a published calendar link.

All settings, including addresses and passwords, live in `config.toml`
(start from `config.example.toml`). The code holds none of them.

**Full manual** (setup, every setting, sign-ins, troubleshooting):
[docs/MANUAL.md](docs/MANUAL.md).

## Ports

| Host port | What | Who may reach it |
|---|---|---|
| 8090 | the feed | the internet, through your reverse proxy |
| 8082 | status page and sign-in buttons (password) | home network only |
| 6081 | browser view, only while a sign-in is open | home network only |

Publish **only port 8090**.

## Setup (Synology)

1. **Copy this folder to the NAS**, e.g. to `/volume1/docker/calendar-aggregator`.
   Create an empty `data` folder in it (the container will not start without it).
2. **Copy `config.example.toml` to `config.toml`** and fill it in: your
   calendars, a `status_password`, and in `signin_allowed_hosts` your
   organisation's sign-in sites if Outlook on the web sits behind a gateway.
3. **Container Manager → Project → Create.** Pick the folder, then build and
   start. The first build takes a few minutes.
4. **Open `http://<NAS address>:8082`** and enter the status password (any
   user name works). Calendars that need a sign-in say *sign-in*.
5. **Sign in, one calendar at a time:** click **Sign in** next to it. A link to
   the browser view appears on the status page; open it and sign in as usual.
   The browser view closes by itself once the sign-in has worked (or after 10
   minutes), and the status turns *ok* within a minute.
6. **Reverse proxy** (DSM → Control Panel → Login Portal → Advanced → Reverse
   Proxy): from your feed address (HTTPS, 443) to `localhost`, port **8090**,
   HTTP. Put that address into `public_url` in `config.toml` and restart. The
   status page then shows the full feed links.
7. **In your display's calendar plugin:** add the feed link(s) from the status
   page. Use `…/all.ics` for everything, or one link per calendar.

## When a sign-in ends

The calendar's status turns red (*sign-in*), and the feed shows
"⚠ Sign in again: <calendar>" as an all-day appointment today. The last known
appointments stay in the feed until then. Sign in again as in step 5.

How long each Exchange session lasted is written to
`data/<id>-sessions.log`.

## Security

- **Status page:** password from `config.toml`. It answers only under IP
  addresses, `localhost` and the names in `status_hosts`, so a web page can't
  read it through your browser (DNS rebinding). Sign-in buttons work only
  from the status page itself (CSRF). Starting a sign-in doesn't throw the old
  session away; it is replaced only when the new sign-in works.
- **Browser only during sign-ins:** the virtual screen, VNC, noVNC and
  Chromium start when you click **Sign in** and stop afterwards. The browser
  view gets a new one-time password each time. The sign-in browser may only
  open Microsoft's sign-in sites, the Outlook address and
  `signin_allowed_hosts`. Blocked sites are listed on the status page.
- **Container:** a slim Python image with only Chromium, exact versions
  (image by digest, packages by hash). The app runs as an ordinary user (the
  owner of the `data` folder) with no Linux privileges. System files are
  read-only, and memory and processes are limited. Chromium's sandbox is
  tried first. If the server can't run it, the status page says "sandbox: off"
  and why. On servers whose kernel supports seccomp, the optional lines in
  `compose.yaml` (Playwright's `seccomp_profile.json`) let the sandbox work.
- **Private files:** `config.toml` (addresses, IDs, passwords) and `data/`
  (sessions, tokens, cached appointments). Never share them. Both are in
  `.gitignore`.

## Privacy

Only titles and times leave the house. Appointments marked private show as
"Private". Set `privacy = "busy"` on a calendar to show only "Busy".
Descriptions, places and attendees are never read. The feed link contains a
random token (`data/feed-token`). Anyone with the link can read the feed. To
change the link, delete that file and restart.

## Upgrading from the first version

- Move the CalDAV password from `data/<id>-password` into `config.toml`
  (`password = "…"` in that calendar), then delete the file.
- Add `status_password` (and, for a gateway, `signin_allowed_hosts`) to
  `[general]`, and remove any `type = "synology"` calendar.
- Rebuild the project. On its first start the container hands the files in
  `data/` to the app user. Existing sign-ins should keep working; if a
  calendar asks for a sign-in, sign in once more.

## Updating versions

- Base image: new digest of `python:3.13-slim-trixie` in the `Dockerfile`.
- Python packages: new versions and hashes in `requirements.txt`.
- Chromium comes with the Playwright version.

## Development

Tests: `python3 -m venv .venv && .venv/bin/pip install icalendar recurring-ical-events pytest && .venv/bin/python -m pytest`.
Test E3 checks that no shared file contains a value from your own
`config.toml`.

## Licence

MIT, see [`LICENSE`](LICENSE). `seccomp_profile.json` is from Microsoft
Playwright (Apache-2.0); it and the packages the image installs are listed in
[`THIRD_PARTY_NOTICES.md`](THIRD_PARTY_NOTICES.md).
