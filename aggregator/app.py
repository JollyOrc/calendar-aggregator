"""calendar-aggregator: merge work and private calendars into one ICS feed.

Two web servers:
  FEED_PORT (8090)    GET /<token>/all.ics and /<token>/<source-id>.ics - the only
                      thing to publish through the reverse proxy
  STATUS_PORT (8081)  status page and sign-in buttons (password from config.toml),
                      Microsoft sign-in return - home network only, never publish it
"""

from __future__ import annotations

import base64
import hashlib
import html
import http.server
import ipaddress
import json
import logging
import os
import secrets
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path
from urllib.parse import parse_qs, urlencode, urlparse

from . import config as config_mod
from .browser import owa_loaded
from .service import Aggregator
from .sources import GraphAuth, NeedsSignIn, fetch_caldav, fetch_ews, fetch_graph, fetch_ics

log = logging.getLogger("app")

DATA = Path(os.environ.get("DATA_DIR", "/data"))
CONFIG = Path(os.environ.get("CONFIG", "/app/config.toml"))
STATUS_PORT = int(os.environ.get("STATUS_PORT", "8081"))
FEED_PORT = int(os.environ.get("FEED_PORT", "8090"))
VNC_PORT = os.environ.get("VNC_PUBLIC_PORT", "6080")   # as mapped on the host
REDIRECT = f"http://localhost:{STATUS_PORT}"            # Microsoft sign-in comes back here


# --- plain HTTP ------------------------------------------------------------------------

def http_request(method, url, body=None, headers=None, timeout=30):
    data = body.encode() if isinstance(body, str) else body
    req = urllib.request.Request(url, data=data, method=method, headers=headers or {})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status, r.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode("utf-8", "replace")


def get_json(url, headers):
    status, text = http_request("GET", url, headers=headers)
    try:
        return status, json.loads(text)
    except ValueError:
        return status, None


def post_form(url, fields):
    status, text = http_request("POST", url, urlencode(fields),
                                {"Content-Type": "application/x-www-form-urlencoded"})
    try:
        return status, json.loads(text)
    except ValueError:
        return status, None


def basic_auth(user, password):
    return "Basic " + base64.b64encode(f"{user}:{password}".encode()).decode()


def b64url(b):
    return base64.urlsafe_b64encode(b).rstrip(b"=").decode()


# --- the status page's lock --------------------------------------------------------------

def host_name(host_header: str, extra=()) -> str | None:
    """The host part of a Host header if the status page may answer to it: localhost,
    an IP address, or a name from status_hosts. A web page that rebinds its own
    domain name to this machine (DNS rebinding) gets nothing."""
    h = (host_header or "").strip().lower()
    if h.startswith("["):
        name = h[1:h.find("]")] if "]" in h else ""
    else:
        name = h.rsplit(":", 1)[0] if h.count(":") == 1 else h
    if not name:
        return None
    if name == "localhost" or name in extra:
        return name
    try:
        ipaddress.ip_address(name)
        return name
    except ValueError:
        return None


def password_ok(header: str, password: str) -> bool:
    if not password or not (header or "").startswith("Basic "):
        return False
    try:
        user_pw = base64.b64decode(header[6:].strip(), validate=True).decode("utf-8")
    except (ValueError, UnicodeDecodeError):
        return False
    given = user_pw.split(":", 1)[1] if ":" in user_pw else ""
    return secrets.compare_digest(given.encode(), password.encode())


def same_origin(headers, host_header: str) -> bool:
    """A button press must come from the status page itself, not another web page."""
    origin = headers.get("Origin") or headers.get("Referer") or ""
    o = urlparse(origin)
    return o.scheme in ("http", "https") and o.netloc.lower() == (host_header or "").lower()


# --- the application ------------------------------------------------------------------

class App:
    def __init__(self, config_path: Path = CONFIG, data: Path = DATA, browser_factory=None):
        self.data = data
        self.error = None
        self.cfg = self.agg = self.browser = None
        self.pending = {}   # PKCE state -> (source id, verifier)
        try:
            self.cfg = config_mod.load(config_path)
        except config_mod.ConfigError as e:
            self.error = str(e)
            log.error("config: %s", e)
            return
        try:
            data.mkdir(parents=True, exist_ok=True)
            self.agg = Aggregator(self.cfg, data)
            self.token = self._feed_token()
        except PermissionError as e:
            self.error = f"the data folder is not writable for the container ({e.filename})"
            log.error(self.error)
            return
        self.auth = {s.id: GraphAuth(s.options["tenant_id"], s.options["client_id"],
                                     data / f"{s.id}-token.json", post_form)
                     for s in self.cfg.sources if s.type == "graph"}
        if any(s.type in ("ews", "graph") for s in self.cfg.sources):
            self.browser = (browser_factory or self._start_browser)()

    def _start_browser(self):
        from .browser import Browser
        hosts = list(self.cfg.signin_allowed_hosts) + [
            urlparse(s.options["owa_url"]).hostname for s in self.cfg.sources if s.type == "ews"]
        b = Browser(self.data, locale=self.cfg.locale, timezone=str(self.cfg.timezone),
                    sandbox=self.cfg.browser_sandbox, allowed_hosts=hosts,
                    on_signed_in=self.signed_in, on_given_up=self.given_up)
        b.start()
        return b

    def _feed_token(self):
        f = self.data / "feed-token"
        if not f.exists():
            f.write_text(secrets.token_urlsafe(24))
            f.chmod(0o600)
        return f.read_text().strip()

    # --- sign-in ----------------------------------------------------------------------
    def signed_in(self, sid):
        self.agg.mark(sid, "new", "signed in")
        with self.agg.lock:
            self.agg.state[sid].last_try = 0   # fetch right away

    def given_up(self, sid, reason):
        """A sign-in was abandoned: the previous session (if any) is still there."""
        self.pending = {k: v for k, v in self.pending.items() if v[0] != sid}
        self.agg.mark(sid, "new", f"sign-in not finished ({reason}); trying the previous sign-in")
        with self.agg.lock:
            self.agg.state[sid].last_try = 0

    def start_sign_in(self, sid):
        s = self.agg.source(sid)
        if s.type == "ews":
            owa = s.options["owa_url"]
            host = urlparse(owa).hostname
            self.browser.call(lambda b: b.open_sign_in(
                sid, owa, done=lambda url: owa_loaded(url, host)))
        elif s.type == "graph":
            verifier, state = secrets.token_urlsafe(64), secrets.token_urlsafe(16)
            self.pending = {state: (sid, verifier)}   # only the latest link is valid
            url = f"{self.auth[sid].endpoint}/authorize?" + urlencode({
                "client_id": s.options["client_id"], "response_type": "code",
                "redirect_uri": REDIRECT, "response_mode": "query",
                "scope": GraphAuth.SCOPE, "state": state, "prompt": "select_account",
                "code_challenge": b64url(hashlib.sha256(verifier.encode()).digest()),
                "code_challenge_method": "S256"})
            self.browser.call(lambda b: b.open_sign_in(sid, url))
        else:
            return
        self.agg.mark(sid, "sign-in", "sign-in open in the browser view")

    def ms_callback(self, query):
        q = parse_qs(query)
        state = q.get("state", [""])[0]
        if state not in self.pending:
            return "This sign-in link is stale. Use the sign-in button on the status page again."
        sid, verifier = self.pending.pop(state)
        # close the sign-in browser after this answer has gone out
        self.browser.call_later(lambda b: b.end_sign_in(sid))
        if q.get("error"):
            code = q.get("error_description", [""])[0].split(":")[0]
            self.agg.mark(sid, "sign-in", f"sign-in failed: {q['error'][0]} {code}")
            return "Sign-in failed. The status page has the details."
        try:
            self.auth[sid].exchange_code(q["code"][0], verifier, REDIRECT, time.time(),
                                         time.strftime("%Y-%m-%dT%H:%M:%S%z"))
        except Exception as e:
            self.agg.mark(sid, "sign-in", f"sign-in failed: {e}")
            return "Sign-in failed. The status page has the details."
        self.signed_in(sid)
        return "Signed in. The browser view closes by itself."

    # --- fetching -----------------------------------------------------------------------
    def fetcher(self, s):
        tz = self.cfg.timezone
        o = s.options
        if s.type == "ews":
            def post(url, body, headers):
                return self.browser.call(lambda b: b.ews_post(s.id, url, body, headers))

            def fetch(start, end):
                try:
                    return fetch_ews(post, o["owa_url"], start, end, tz)
                except NeedsSignIn as e:   # note how long the session lasted
                    meta = self.data / f"{s.id}-signed-in.json"
                    if meta.exists():
                        t0 = json.loads(meta.read_text())["signed_in_at"]
                        hours = (time.time() - time.mktime(
                            time.strptime(t0, "%Y-%m-%dT%H:%M:%S%z"))) / 3600
                        with (self.data / f"{s.id}-sessions.log").open("a") as f:
                            f.write(f"{t0}\t{time.strftime('%Y-%m-%dT%H:%M:%S%z')}\t"
                                    f"{hours:.1f} h\n")
                        meta.unlink()
                        raise NeedsSignIn(f"{e}; session lasted {hours:.1f} h") from None
                    raise
            return fetch
        if s.type == "graph":
            return lambda start, end: fetch_graph(
                get_json, self.auth[s.id].access_token(time.time()), start, end, tz)
        if s.type == "caldav":
            auth = basic_auth(o["username"], str(o["password"]))

            def request(method, url, body, headers):
                return http_request(method, url, body, dict(headers, Authorization=auth))
            return lambda start, end: fetch_caldav(request, o["url"], start, end, tz,
                                                   o.get("calendars"))
        return lambda start, end: fetch_ics(
            lambda url: http_request("GET", url), o["url"], start, end, tz)

    def scheduler(self):
        while True:
            for s in self.cfg.sources:
                now = time.time()
                if self.agg.state[s.id].status == "sign-in" or not self.agg.due(s, now):
                    continue
                try:
                    self.agg.refresh(s, self.fetcher(s), now)
                except Exception:
                    log.exception("refresh %s", s.id)
            time.sleep(5)

    # --- pages ------------------------------------------------------------------------------
    CSS = ("body{font:16px system-ui;margin:2em;max-width:72em}td,th{border:1px solid #ccc;"
           "padding:.3em .6em;text-align:left}table{border-collapse:collapse}"
           ".sign-in{color:#b00;font-weight:bold}.error{color:#b60}.ok{color:#070}"
           "code{word-break:break-all}")

    def _head(self, refresh=30):
        return (f"<!doctype html><meta charset=utf-8><meta http-equiv=refresh content={refresh}>"
                f"<title>Calendar Aggregator</title><style>{self.CSS}</style>"
                "<h1>Calendar Aggregator</h1>")

    def error_page(self):
        return self._head() + f"<p class=sign-in>Not running: {html.escape(self.error)}</p>"

    def status_page(self, host):
        view = self.browser.view if self.browser else {}
        open_ = view.get("sign_ins", {})
        rows = []
        for s in self.cfg.sources:
            st = self.agg.state[s.id]
            button = ""
            if s.type in ("ews", "graph"):
                button = (f"<form method=post action=/sign-in/{s.id}><button>Sign in</button>"
                          "</form>")
            since = ""
            if s.type == "ews" and (self.data / f"{s.id}-signed-in.json").exists():
                since = json.loads((self.data / f"{s.id}-signed-in.json").read_text()
                                   )["signed_in_at"]
            elif s.type == "graph":
                since = self.auth[s.id].signed_in_at() or ""
            details = st.message
            blocked = (open_.get(s.id) or {}).get("blocked") or view.get(
                "last_blocked", {}).get(s.id)
            if blocked:
                details += f" · blocked sites: {', '.join(blocked)}"
            rows.append(
                f"<tr><td>{html.escape(s.name)}</td><td>{s.type}</td>"
                f"<td class={st.status}>{html.escape(st.status)}</td>"
                f"<td>{html.escape(details)}</td><td>{st.last_ok or '–'}</td>"
                f"<td>{html.escape(since)}</td><td>{button}</td></tr>")
        base = self.cfg.public_url or "https://<your feed address>"
        feeds = [f"<li><code>{html.escape(base)}/{self.token}/all.ics</code> (all calendars)</li>"]
        feeds += [f"<li><code>{html.escape(base)}/{self.token}/{s.id}.ics</code> "
                  f"({html.escape(s.name)})</li>" for s in self.cfg.sources]
        if view.get("password"):
            until = max(i["until"] for i in open_.values()) if open_ else time.time()
            link = f"http://{host}:{VNC_PORT}/vnc.html?" + urlencode(
                {"autoconnect": 1, "resize": "scale", "password": view["password"]})
            browser = (f"<p><b>Browser view open</b> until {time.strftime('%H:%M', time.localtime(until))}: "
                       f"<a href=\"{html.escape(link)}\" target=_blank>open the browser view</a> "
                       "and sign in there as usual. It closes by itself afterwards.</p>")
        elif self.browser:
            browser = ("<p>To sign in: click <b>Sign in</b>. A link to the browser view appears "
                       "here; it works only during that sign-in.</p>")
        else:
            browser = ""
        sandbox = (f"<p>Browser sandbox: {html.escape(view['sandbox'])}</p>"
                   if self.browser else "")
        return self._head(10 if open_ else 30) + f"""
<table><tr><th>Calendar</th><th>Type</th><th>Status</th><th>Details</th><th>Last update</th>
<th>Signed in</th><th></th></tr>{''.join(rows)}</table>
{browser}{sandbox}
<h2>Feed addresses</h2><p>For TRMNL. Keep them private: the token is the only protection.</p>
<ul>{''.join(feeds)}</ul>"""


def make_status_handler(app: App):
    extra = tuple(app.cfg.status_hosts) if app.cfg else ()

    class H(http.server.BaseHTTPRequestHandler):
        timeout = 30

        def log_message(self, *a):
            pass

        def send(self, code, body, ctype="text/html; charset=utf-8", headers=()):
            data = body.encode()
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Frame-Options", "DENY")
            for k, v in headers:
                self.send_header(k, v)
            self.end_headers()
            self.wfile.write(data)

        def gate(self):
            """True if the request may go on; otherwise the answer has been sent."""
            host = self.headers.get("Host", "")
            name = host_name(host, extra)
            if name is None:
                self.send(403, "unknown address", "text/plain")
                return False
            if app.error:
                self.send(503, app.error_page())
                return False
            if not password_ok(self.headers.get("Authorization", ""), app.cfg.status_password):
                self.send(401, "password needed", "text/plain",
                          [("WWW-Authenticate", 'Basic realm="Calendar Aggregator", charset="UTF-8"')])
                return False
            return True

        def do_GET(self):
            u = urlparse(self.path)
            if u.path == "/health":
                return self.send(200, "ok", "text/plain")
            host = self.headers.get("Host", "")
            # Microsoft's return, from the browser inside this container: guarded by the
            # one-time state, not by the password (that browser doesn't know it)
            if (u.path == "/" and "state=" in u.query and not app.error
                    and host_name(host) == "localhost"):
                msg = app.ms_callback(u.query)
                return self.send(200, "<!doctype html><meta charset=utf-8><p style='font:20px "
                                      f"system-ui'>{html.escape(msg)}</p>")
            if not self.gate():
                return
            if u.path != "/":
                return self.send(404, "not found", "text/plain")
            self.send(200, app.status_page(host[:host.find("]") + 1] if host.startswith("[")
                                           else host.rsplit(":", 1)[0]))

        def do_POST(self):
            u = urlparse(self.path)
            if not self.gate():
                return
            if not same_origin(self.headers, self.headers.get("Host", "")):
                return self.send(403, "refused: not sent from the status page", "text/plain")
            parts = u.path.strip("/").split("/")
            if len(parts) == 2 and parts[0] == "sign-in" and parts[1] in app.agg.state:
                try:
                    app.start_sign_in(parts[1])
                except Exception as e:
                    app.agg.mark(parts[1], "error", f"could not open sign-in: {e}")
            self.send_response(303)
            self.send_header("Location", "/")
            self.send_header("Content-Length", "0")
            self.end_headers()
    return H


def make_feed_handler(app: App):
    class H(http.server.BaseHTTPRequestHandler):
        timeout = 30

        def log_message(self, *a):
            pass

        def do_GET(self):
            path = urlparse(self.path).path
            if path == "/health":
                return self._send(200, b"ok", "text/plain")
            parts = path.strip("/").split("/")
            if (app.error or len(parts) != 2 or not parts[1].endswith(".ics")
                    or not secrets.compare_digest(parts[0].encode(), app.token.encode())):
                return self._send(404, b"not found", "text/plain")
            name = parts[1][:-4]
            if name != "all" and name not in app.agg.state:
                return self._send(404, b"not found", "text/plain")
            self._send(200, app.agg.feed(None if name == "all" else name),
                       "text/calendar; charset=utf-8")

        def _send(self, code, data, ctype):
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(data)
    return H


def main():
    os.umask(0o077)   # every file the app writes is private
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(message)s")
    app = App()
    if not app.error:
        threading.Thread(target=app.scheduler, name="scheduler", daemon=True).start()
        threading.Thread(target=http.server.ThreadingHTTPServer(
            ("", FEED_PORT), make_feed_handler(app)).serve_forever, daemon=True).start()
    http.server.ThreadingHTTPServer(("", STATUS_PORT), make_status_handler(app)).serve_forever()


if __name__ == "__main__":
    main()
