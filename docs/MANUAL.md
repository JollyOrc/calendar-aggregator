# Calendar Aggregator: manual

Calendar Aggregator collects appointments from several calendars (work
Exchange, Microsoft 365, a CalDAV calendar such as Synology Calendar or
Nextcloud, published ICS links) and publishes them as **one calendar feed**. It
was built for e-ink displays such as TRMNL, whose calendar plugin reads a feed
from the internet. Only **titles and times** go into the feed: no descriptions,
places or attendees.

It runs as one Docker container on a machine at home that is always on, for
example a Synology NAS.

This manual is for the person who runs it. You don't need to be a developer,
but you should be able to copy files to your server, edit a text file and
create a Docker project.

---

## 1. How it works

```
 Exchange (Outlook on the web) ─┐
 Microsoft 365 ─────────────────┤      ┌──────────────────────┐      reverse proxy      ┌─────────┐
 CalDAV ────────────────────────┼────▶ │ Calendar Aggregator  │ ──── (HTTPS, 8090) ───▶ │ display │
 ICS link ──────────────────────┘      │ (Docker, at home)    │                         └─────────┘
                                       └──────────┬───────────┘
                                                  │ home network only
                                     status page (8082) + browser view for sign-ins (6081)
```

- The container fetches every calendar regularly (every 5–15 minutes) and
  keeps the last good appointments. If a calendar is unreachable, its last
  known appointments stay in the feed.
- The **feed** is the only part reachable from the internet, through your
  reverse proxy. It is protected by a long random token in its address.
- The **status page** shows each calendar's state and has the sign-in
  buttons. It has a password and must only be reachable from your home network.
- Some calendars need you to **sign in once** in a real browser. For that, the
  container briefly starts a browser that you see and use in a browser tab on
  your computer (the *browser view*). It only runs during the sign-in.

Ports:

| Port on the server | What | Reachable from |
|---|---|---|
| 8090 | the feed | the internet, only through the reverse proxy |
| 8082 | status page (password) | home network only |
| 6081 | browser view, only while a sign-in is open | home network only |

---

## 2. What you need

- A server that is always on and runs Docker with Compose, e.g. a Synology NAS
  with **Container Manager**. About 2 GB of free memory during sign-ins, much
  less otherwise.
- A **domain or subdomain with HTTPS** pointing to your home, and a reverse
  proxy that forwards it to port 8090 (Synology's built-in reverse proxy
  works). Your display's cloud fetches the feed through it.
- Accounts for your calendars, and for some of them a little preparation
  (section 4).

---

## 3. Installation

1. **Copy the project folder to your server**, e.g. on a Synology to
   `/volume1/docker/calendar-aggregator`.
2. In that folder, **create an empty folder `data`**. The container stores its
   sign-ins, tokens and cached appointments there. Create it with your own
   account (File Station, or your computer's file manager): the container then
   runs as that account's user, not as root.
3. **Copy `config.example.toml` to `config.toml`** in the same folder and fill
   it in (section 4). At the very least: `status_password` and your calendars.
4. **Create the Docker project.** On a Synology: Container Manager → Project →
   Create → name `calendar-aggregator`, path = the folder, "Use existing
   docker-compose.yml". Then build and start. The first build downloads about
   1 GB and takes a few minutes.
5. **Open the status page:** `http://<server address>:8082`. Your browser asks
   for a user name and password. Any user name works; the password is your
   `status_password`.
6. **Sign in** to the calendars that need it (section 6).
7. **Set up the reverse proxy and the feed** (section 7).

---

## 4. Settings (`config.toml`)

`config.toml` holds everything personal: addresses, IDs, user names and
passwords. **Never share it.** After any change, restart the project
(Container Manager → Project → Stop, Start).

If something in it is wrong or missing, the container doesn't start
fetching. The status page shows the problem in one line, e.g.
`[general] status_password is missing`.

### 4.1 General settings (`[general]`)

| Setting | Meaning | Example |
|---|---|---|
| `timezone` | your time zone | `"Europe/Berlin"` |
| `feed_name` | name of the calendar in your display | `"Family"` |
| `days_back`, `days_ahead` | how many days before and after today the feed contains | `7`, `42` |
| `public_url` | the address your reverse proxy publishes the feed under. Only used to show complete feed links on the status page | `"https://calendar.example.org"` |
| `sign_in_reminders` | puts "⚠ Sign in again: …" into today's feed when a sign-in has ended | `true` |
| `busy_label`, `private_label` | words shown instead of titles (see 4.3) | `"Busy"`, `"Private"` |
| `status_password` | password of the status page, at least 8 characters | |
| `status_hosts` | names under which you open the status page, if you don't use the IP address (e.g. `["nas.local"]`). IP addresses and `localhost` always work | `[]` |
| `signin_allowed_hosts` | extra websites the sign-in browser may open (section 6.3) | `["example.org"]` |
| `locale` | language of the sign-in pages | `"en-US"`, `"en-GB"` |
| `browser_sandbox` | use Chromium's sandbox if the server can run it. Leave at `true` | `true` |

### 4.2 Calendars (`[[source]]`)

Each calendar is one `[[source]]` block. Settings common to all:

| Setting | Meaning |
|---|---|
| `id` | short name: lower-case letters, digits, `-`. Used in the calendar's own feed link. `all` is reserved |
| `name` | name shown on the status page and in sign-in reminders |
| `type` | `ews`, `graph`, `caldav` or `ics` (below) |
| `privacy` | `"titles"` (title and time) or `"busy"` (only "Busy" and time) |
| `prefix` | optional text in front of every title, e.g. `"W: "` |
| `every_minutes` | how often to fetch (defaults: ews 5, others 15) |

#### Exchange through Outlook on the web (`type = "ews"`)

For an organisation's own Exchange server that you reach through Outlook on
the web, also behind a sign-in gateway with two-factor authentication.

```toml
[[source]]
id = "work"
name = "Work"
type = "ews"
owa_url = "https://mail.example.org/owa/"
every_minutes = 5
```

- You sign in once in the browser view (section 6). The container keeps that
  session alive by fetching every few minutes. Keep `every_minutes` below the
  server's idle timeout, often 15 minutes.
- If the sign-in starts at a separate gateway (e.g. `connect.example.org`
  while mail is `mail.example.org`), add the organisation's domain to
  `signin_allowed_hosts`: `signin_allowed_hosts = ["example.org"]`.
- Sessions end eventually (the gateway's maximum session length). The feed
  then shows a reminder and you sign in again. How long each session lasted is
  written to `data/<id>-sessions.log`.
- Check first whether your organisation's IT rules allow a calendar reader
  that keeps a mail session open.

#### Microsoft 365 (`type = "graph"`)

For calendars in Microsoft 365 / Exchange Online. You need your own *app
registration* in the organisation's Microsoft Entra (Azure AD). Someone with
the right permissions may have to create it or approve it:

1. Entra admin centre → **App registrations → New registration**. Name: e.g.
   "Calendar Aggregator". Supported accounts: *this organisation only*.
2. Redirect URI: platform **Mobile and desktop applications** (also called
   *Public client/native*), value
   **`http://localhost:8081`** (exactly this, even though the container runs
   elsewhere: the sign-in happens inside the container).
3. **API permissions → Add → Microsoft Graph → Delegated**: `Calendars.Read`
   and `offline_access`. If your organisation requires it, have an admin
   grant consent.
4. From the app's overview page, copy the **Directory (tenant) ID** and
   **Application (client) ID**.

```toml
[[source]]
id = "m365"
name = "Microsoft 365"
type = "graph"
tenant_id = "<directory (tenant) ID>"
client_id = "<application (client) ID>"
```

You sign in once in the browser view. The container then keeps a renewal
token, not your password. It renews itself as long as it is used at least
every few weeks.

#### CalDAV (`type = "caldav"`)

For Synology Calendar, Nextcloud, iCloud (with an app password), mailbox.org
and other CalDAV servers.

```toml
[[source]]
id = "home"
name = "Home"
type = "caldav"
url = "https://calendar.example.org/caldav/"
username = "calendar-reader"
password = "…"
# calendars = ["Family"]   # optional: only these calendars
```

- `url` can be the server's CalDAV address. The container finds all
  calendars the account can see. With `calendars = [...]` you pick some by
  their display names.
- **Use a separate read-only account**, since its password is stored in
  `config.toml`. On a Synology: create a user (e.g. `calendar-reader`) without
  admin rights, allow only the Calendar application, and share your calendars
  with it as *view only*. The CalDAV address is
  `https://<your calendar address>/caldav/`.

#### Published ICS link (`type = "ics"`)

For calendars that offer a public link (holidays, sports clubs, shared
calendars):

```toml
[[source]]
id = "holidays"
name = "Holidays"
type = "ics"
url = "https://example.org/holidays.ics"
```

### 4.3 Privacy

- `privacy = "titles"` shows the title and time. Appointments marked
  *private* or *confidential* in the source show as `private_label`
  ("Private").
- `privacy = "busy"` shows only `busy_label` ("Busy") and the time.
- Descriptions, places and attendees are never read, so they can't reach the
  feed.
- Think about titles: other people's meeting invitations carry *their*
  titles, and booking confirmations may contain personal details. Everything
  in the feed ends up with your display's cloud service. When in doubt, use
  `"busy"` for that calendar.

---

## 5. The status page

`http://<server address>:8082`, password = `status_password`.

| Column | Meaning |
|---|---|
| Calendar, Type | from `config.toml` |
| Status | **ok**: last fetch worked. **new**: not fetched yet. **error**: last fetch failed; old appointments stay in the feed and the container retries. **sign-in**: someone has to sign in (section 6) |
| Details | number of appointments, or what went wrong, and any blocked sites during a sign-in |
| Last update | time of the last successful fetch |
| Signed in | when the current sign-in started (`ews` and `graph`) |

Below the table:

- During a sign-in, the link to the **browser view**.
- **Browser sandbox:** whether Chromium's extra protection is running
  (section 8).
- **Feed addresses** (section 7). They contain the secret token: keep them
  private.

The page refreshes itself every 30 seconds (every 10 seconds during a
sign-in).

---

## 6. Signing in

Needed once for each `ews` and `graph` calendar, and again whenever its status
turns *sign-in*.

### 6.1 Steps

1. On the status page, click **Sign in** next to the calendar.
2. A line **"Browser view open until hh:mm"** appears, with a link. Click it.
   A new tab shows a browser running inside the container. The link contains
   a one-time password, so no extra password is asked for.
3. Sign in there exactly as you would at work or at Microsoft (password,
   two-factor code, "stay signed in" if offered).
4. When the sign-in has worked, the browser view closes by itself. The status
   turns *ok* within a minute.

Do one calendar at a time.

### 6.2 Time limit and cancelling

- A sign-in that isn't finished within **10 minutes** is cancelled, and the
  browser stops. A sign-in you started and abandoned doesn't throw away the
  previous one: the container keeps using the old session until a new sign-in
  succeeds.
- Clicking **Sign in** again restarts that sign-in with a fresh page.

### 6.3 Blocked sites

The sign-in browser may only open:

- Microsoft's sign-in sites (`microsoftonline.com`, `microsoft.com`,
  `live.com`, `msauth.net`, `msftauth.net`, `office.com`, `office.net`, …)
- the host in each `owa_url`
- the sites in `signin_allowed_hosts` (a name also allows its subdomains)

Everything else is blocked. This keeps the sign-in browser from wandering off
to other websites. If a sign-in page looks broken or stops, check the
calendar's *Details*: blocked sites are listed there ("blocked sites: …").
Add the ones that belong to your organisation's sign-in to
`signin_allowed_hosts`, restart, and sign in again.

---

## 7. The feed and your display

### 7.1 Reverse proxy

The display's cloud fetches the feed from the internet, so port 8090 has to be
published over HTTPS. On a Synology:

1. DSM → Control Panel → Login Portal → Advanced → **Reverse Proxy → Create**.
2. Source: HTTPS, your feed address (e.g. `calendar.example.org`), port 443.
3. Destination: HTTP, `localhost`, port **8090**.
4. Make sure the address has a certificate (Control Panel → Security →
   Certificate).
5. Put the address into `public_url` in `config.toml` and restart. The status
   page now shows complete feed links.

**Only publish port 8090.** Never forward 8082 or 6081 from your router. To
check: on your phone, with Wi-Fi off, `http://<your public address>:8082` and
`:6081` must not load.

### 7.2 Feed links

- `https://<feed address>/<token>/all.ics`: all calendars together.
- `https://<feed address>/<token>/<id>.ics`: one calendar, e.g. so the display
  can colour them differently.

Copy them from the status page into your display's calendar plugin (on TRMNL:
the calendar plugin's "ICS / iCal URL").

### 7.3 Changing the token

Anyone who has a feed link can read the feed. If a link may have leaked:

1. Delete `data/feed-token`.
2. Restart the project. A new token is created.
3. Put the new links from the status page into your display.

---

## 8. Security, in short

- **Status page:** password, and it answers only under IP addresses,
  `localhost` and `status_hosts`, so other websites can't read it through your
  browser. Sign-in buttons only work from the status page itself.
- **Browser only during sign-ins:** the browser, its virtual screen and the
  browser view are started for a sign-in and stopped afterwards. Each sign-in
  gets a new one-time password for the browser view. Between sign-ins, Exchange
  is read with the saved session cookies, without a browser.
- **Container:** a slim image with only Chromium and exact, checked package
  versions. The app runs as an ordinary user (the owner of `data`) with no
  special Linux privileges. System files are read-only; memory and process
  numbers are limited.
- **Chromium sandbox:** tried first. On servers whose kernel lacks *seccomp*
  (e.g. Synology) it can't run; the status page then says "Browser sandbox:
  off" and why. Everything else above still applies. On other servers you can
  enable it with the optional lines in `compose.yaml` (see the comments
  there).
- **Private files:** `config.toml` (passwords, IDs, addresses) and `data/`
  (sessions, tokens, cached appointments). Anyone who can read `data/` can use
  your sign-ins: make sure only you (and the container) can read that folder,
  and think about whether backups should include it. A lost `data/` folder
  only means signing in again.

---

## 9. Troubleshooting

| What you see | What it means | What to do |
|---|---|---|
| The container doesn't start: *"seccomp is not enabled in your kernel"* | the optional seccomp lines in `compose.yaml` are switched on, but your server can't use them | comment them out again (as shipped) |
| Status page: *"unknown address"* | you opened it under a name that isn't an IP address | use the IP address, or add the name to `status_hosts` |
| Status page keeps asking for the password | wrong `status_password` | check `config.toml`; any user name works |
| *"Not running: …"* on the status page | a setting is missing or wrong | fix the setting named in the message, restart |
| *"the data folder is not writable for the container"* | the `data` folder's permissions | make sure `data` belongs to the account that owns the project folder; create it with that account |
| *"refused: not sent from the status page"* | a sign-in button was pressed from another page or an old bookmark | open the status page fresh and click again |
| Status **sign-in** | a session or token has ended | sign in again (section 6) |
| *"sign-in not finished (…)"* | the sign-in was cancelled after 10 minutes, or the window was closed | sign in again |
| *"blocked sites: …"* during a sign-in | the sign-in needs a site that isn't allowed | add it to `signin_allowed_hosts` if it belongs to your organisation |
| *"CalDAV login rejected"* | wrong user name or password | check `username` and `password` |
| *"CalDAV: no calendar found named …"* | the names in `calendars` don't match | remove `calendars` once to see everything, then check the names |
| *"EWS HTTP 5xx"* or network errors | the server is unreachable | nothing: the container retries, and old appointments stay |
| Status *sign-in* right after every Exchange sign-in | the organisation's gateway refuses calls without a browser | report it as an issue: this variant needs a hidden browser for the calls |
| The display shows nothing | the feed link is wrong or the reverse proxy is not set up | open the feed link in your browser: it should download an `.ics` file |

The container's own log (Container Manager → Container → calendar-aggregator →
Log) shows each fetch and sign-in. It never contains passwords or tokens.

---

## 10. Maintenance

- **Changed `config.toml`:** restart the project.
- **New version of the code:** copy the new files over the old ones, but
  keep your `config.toml` and the `data` folder. Then Stop → Build → Start.
  Check the README's "Upgrading" section for new settings.
- **Updating Chromium and packages:** new versions go into the `Dockerfile`
  (image digest) and `requirements.txt` (versions with hashes), then rebuild.
  Do this every few months: the browser is the part that ages fastest.
- **Removing it:** delete the project in Container Manager, then the folder
  (including `data`). If you created an app registration or a read-only
  CalDAV account just for this, delete those too.
