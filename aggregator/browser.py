"""The sign-in browser, and EWS calls with the cookies it leaves behind.

Chromium runs only while a sign-in is open. Pressing "Sign in" starts a virtual
screen, VNC and noVNC (with a fresh one-time password) and Chromium; all of them
stop when the sign-in has worked, when the window is closed, or after
SIGN_IN_SECONDS. The sign-in browser may only open allowed sites.

Between sign-ins no browser runs: EWS calls go through Playwright's request
client with the saved cookies and the browser's user agent.

Playwright objects may only be used from the thread that created them, so all
work runs as jobs on one thread: `call(fn)` runs fn(browser) there and waits,
`call_later(fn)` only queues it.
"""

from __future__ import annotations

import json
import logging
import queue
import secrets
import subprocess
import threading
import time
from concurrent.futures import Future
from pathlib import Path
from urllib.parse import urlparse

log = logging.getLogger("browser")

SIGN_IN_SECONDS = 600

# Microsoft's sign-in pages and the return to this container. A name also
# allows its subdomains. More (e.g. a company's own sign-in gateway) come from
# config.toml: signin_allowed_hosts.
DEFAULT_ALLOWED_HOSTS = ("localhost", "127.0.0.1", "microsoftonline.com", "microsoft.com",
                         "microsoftonline-p.com", "msauth.net", "msftauth.net", "live.com",
                         "office.com", "office.net")

CHROMIUM_ARGS = [
    "--window-position=0,0", "--window-size=1280,900",
    "--no-first-run", "--no-default-browser-check", "--disable-extensions",
    "--disable-sync", "--disable-background-networking", "--disable-component-update",
    "--disable-default-apps", "--disable-breakpad", "--disable-domain-reliability",
    "--disable-client-side-phishing-detection", "--password-store=basic",
    "--disable-features=PasswordManager,AutofillServerCommunication,Translate,"
    "MediaRouter,OptimizationHints,InterestFeedContentSuggestions",
]

VNC_ALPHABET = "abcdefghijkmnpqrstuvwxyzACDEFGHJKLMNPQRSTUVWXYZ23456789"


def owa_loaded(url: str, owa_host: str) -> bool:
    u = urlparse(url)
    return (u.hostname == owa_host and u.path.lower().startswith("/owa")
            and "logon" not in url.lower() and "/auth" not in u.path.lower())


def host_allowed(url: str, allowed) -> bool:
    """May the sign-in browser load this address? Non-network addresses
    (data:, blob:, about:) stay inside the browser and are allowed."""
    u = urlparse(url)
    if u.scheme not in ("http", "https", "ws", "wss"):
        return True
    host = (u.hostname or "").lower()
    return any(host == a or host.endswith("." + a) for a in allowed)


class Desktop:
    """Virtual screen + VNC (local only) + noVNC, only while a sign-in is open."""

    def __init__(self, popen=subprocess.Popen, display=":99", web_port=6080,
                 tmp=Path("/tmp"), novnc="/usr/share/novnc"):
        self.popen, self.display, self.web_port = popen, display, web_port
        self.tmp, self.novnc = tmp, novnc
        self.procs: list = []
        self.password: str | None = None

    @property
    def running(self) -> bool:
        return bool(self.procs)

    def _spawn(self, args):
        self.procs.append(self.popen(args, stdout=subprocess.DEVNULL,
                                     stderr=subprocess.DEVNULL))

    def start(self) -> str:
        if self.procs:
            return self.password
        self.password = "".join(secrets.choice(VNC_ALPHABET) for _ in range(8))  # VNC's limit
        try:
            self._spawn(["Xvfb", self.display, "-screen", "0", "1280x900x24", "-nolisten", "tcp"])
            sock = self.tmp / ".X11-unix" / f"X{self.display.lstrip(':')}"
            for _ in range(50):
                if sock.exists():
                    break
                time.sleep(0.1)
            pw_file = self.tmp / "vnc-password"
            pw_file.write_text(self.password + "\n")
            pw_file.chmod(0o600)
            # x11vnc reads the file and deletes it ("rm:"); it listens on localhost only
            self._spawn(["x11vnc", "-display", self.display, "-localhost", "-rfbport", "5900",
                         "-forever", "-shared", "-quiet", "-passwdfile", f"rm:{pw_file}"])
            self._spawn(["websockify", "--web", self.novnc, str(self.web_port), "localhost:5900"])
        except Exception:
            self.stop()
            raise
        return self.password

    def stop(self):
        for p in reversed(self.procs):
            p.terminate()
        for p in reversed(self.procs):
            try:
                p.wait(5)
            except Exception:
                p.kill()
        self.procs, self.password = [], None
        (self.tmp / "vnc-password").unlink(missing_ok=True)


class Browser:
    def __init__(self, data: Path, *, locale="en-US", timezone="UTC", sandbox=True,
                 allowed_hosts=(), on_signed_in=None, on_given_up=None, desktop=None,
                 clock=time.time):
        self.data, self.locale, self.timezone = data, locale, timezone
        self.sandbox = sandbox
        self.allowed = tuple(DEFAULT_ALLOWED_HOSTS) + tuple(h.lower() for h in allowed_hosts if h)
        self.on_signed_in = on_signed_in or (lambda sid: None)
        self.on_given_up = on_given_up or (lambda sid, reason: None)
        self.desktop = desktop or Desktop()
        self.clock = clock
        self.jobs: queue.Queue = queue.Queue()
        self.ready = threading.Event()
        self.pw = None             # Playwright (driver only; no browser)
        self.browser = None        # Chromium, only while a sign-in is open
        self.sign_ins: dict = {}   # source id -> {ctx, since, done, blocked}
        self.last_blocked: dict = {}
        self.req: dict = {}        # source id -> request client with saved cookies
        self.sandbox_state = "not started yet"
        self.view = {}             # read by the status page (other thread): replaced whole
        self._publish()

    # --- thread plumbing ------------------------------------------------------------
    def start(self):
        threading.Thread(target=self._run, name="browser", daemon=True).start()
        self.ready.wait(60)

    def call(self, fn, timeout=90):
        fut = Future()
        self.jobs.put((fn, fut))
        return fut.result(timeout)

    def call_later(self, fn):
        self.jobs.put((fn, Future()))

    def _run(self):
        from playwright.sync_api import sync_playwright
        with sync_playwright() as pw:
            self.pw = pw
            self.ready.set()
            while True:
                try:
                    fn, fut = self.jobs.get(timeout=1)
                except queue.Empty:
                    self.tick()
                    continue
                try:
                    fut.set_result(fn(self))
                except BaseException as e:  # hand every failure to the caller
                    log.debug("job failed: %s", e)
                    fut.set_exception(e)

    def _publish(self):
        self.view = {
            "sign_ins": {sid: {"until": s["since"] + SIGN_IN_SECONDS,
                               "blocked": sorted(s["blocked"])}
                         for sid, s in self.sign_ins.items()},
            "last_blocked": {sid: sorted(b) for sid, b in self.last_blocked.items()},
            "password": self.desktop.password if self.desktop.running else None,
            "sandbox": self.sandbox_state,
        }

    # --- files --------------------------------------------------------------------------
    def session_file(self, sid: str) -> Path:
        return self.data / f"{sid}-session.json"

    def meta_file(self, sid: str) -> Path:
        return self.data / f"{sid}-signed-in.json"

    def _save_state(self, sid: str, holder):
        """holder: a browser context or a request client (both have storage_state)."""
        f = self.session_file(sid)
        tmp = f.with_suffix(".tmp")
        holder.storage_state(path=str(tmp))
        tmp.chmod(0o600)
        tmp.replace(f)

    # --- EWS with saved cookies (no browser) ----------------------------------------------
    def ews_post(self, sid: str, url: str, body: str, headers: dict):
        """Runs on the browser thread. Returns (status, text, location)."""
        from .sources import NeedsSignIn
        if not self.session_file(sid).exists():
            raise NeedsSignIn("not signed in")
        req = self.req.get(sid)
        if req is None:
            ua = None
            if self.meta_file(sid).exists():
                ua = json.loads(self.meta_file(sid).read_text()).get("user_agent")
            req = self.req[sid] = self.pw.request.new_context(
                storage_state=str(self.session_file(sid)), user_agent=ua,
                extra_http_headers={"Accept-Language": self.locale})
        r = req.post(url, data=body, headers=headers, max_redirects=0, timeout=30000)
        text = r.text()
        if r.status == 200:
            self._save_state(sid, req)   # cookies may have been renewed
        return r.status, text, r.headers.get("location")

    # --- sign-ins -----------------------------------------------------------------------
    def _launch(self):
        kw = dict(headless=False, args=CHROMIUM_ARGS)
        if self.sandbox:
            try:
                b = self.pw.chromium.launch(chromium_sandbox=True, **kw)
                self.sandbox_state = "on"
                return b
            except Exception as e:
                first = (str(e).strip().splitlines() or ["?"])[0][:160]
                log.warning("Chromium sandbox refused, starting without it: %s", first)
                self.sandbox_state = f"off: the sandbox could not start here ({first})"
        else:
            self.sandbox_state = "off (browser_sandbox = false in config.toml)"
        return self.pw.chromium.launch(chromium_sandbox=False, **kw)

    def _guard(self, sid: str, route):
        url = route.request.url
        if host_allowed(url, self.allowed):
            route.continue_()
            return
        s = self.sign_ins.get(sid)
        host = urlparse(url).hostname or url[:60]
        if s is not None and host not in s["blocked"]:
            s["blocked"].add(host)
            log.info("%s: sign-in browser blocked %s", sid, host)
            self._publish()
        route.abort("blockedbyclient")

    def open_sign_in(self, sid: str, url: str, done=None):
        """Open a sign-in page. done(url) -> True once the sign-in has worked; then the
        cookies are saved as the source's session. Without done (Microsoft), the app
        ends the sign-in itself (end_sign_in) when Microsoft returns to it."""
        if sid in self.sign_ins:
            self._close(sid)
        try:
            if self.browser is None:
                self.desktop.start()
                self.browser = self._launch()
            ctx = self.browser.new_context(no_viewport=True, locale=self.locale,
                                           timezone_id=self.timezone, service_workers="block",
                                           accept_downloads=False)
            self.sign_ins[sid] = {"ctx": ctx, "since": self.clock(), "done": done,
                                  "blocked": set()}
            ctx.route("**/*", lambda route: self._guard(sid, route))
            page = ctx.new_page()
        except Exception:
            if sid in self.sign_ins:
                self._close(sid)
            else:
                self._shut_down_if_idle()
            raise
        self._publish()
        try:
            page.goto(url, timeout=30000)
        except Exception as e:   # shows in the browser view; the person can retry there
            log.info("%s: sign-in page did not load: %s", sid, str(e).splitlines()[0][:160])

    def end_sign_in(self, sid: str):
        if sid in self.sign_ins:
            self._close(sid)

    def _close(self, sid: str):
        s = self.sign_ins.pop(sid)
        self.last_blocked[sid] = s["blocked"]
        try:
            s["ctx"].close()
        except Exception:
            pass
        self._shut_down_if_idle()

    def _shut_down_if_idle(self):
        if self.sign_ins:
            self._publish()
            return
        if self.browser is not None:
            try:
                self.browser.close()
            except Exception:
                pass
            self.browser = None
        self.desktop.stop()
        self._publish()

    def _give_up(self, sid: str, reason: str):
        self._close(sid)
        log.info("%s: sign-in given up: %s", sid, reason)
        self.on_given_up(sid, reason)

    def tick(self):
        """Every second on the browser thread: has a sign-in finished or run out?"""
        for sid, s in list(self.sign_ins.items()):
            try:
                pages = s["ctx"].pages
                if not pages:
                    self._give_up(sid, "the browser window was closed")
                    continue
                pages[0].wait_for_timeout(300)   # lets Playwright process browser events
                if s["done"] and any(s["done"](p.url) for p in s["ctx"].pages):
                    pages[0].wait_for_timeout(3000)   # let the site set its cookies
                    ua = pages[0].evaluate("navigator.userAgent")
                    self._save_state(sid, s["ctx"])
                    self.meta_file(sid).write_text(json.dumps(
                        {"signed_in_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
                         "user_agent": ua}))
                    old = self.req.pop(sid, None)   # next EWS call loads the new cookies
                    if old is not None:
                        old.dispose()
                    self._close(sid)
                    log.info("%s: signed in", sid)
                    self.on_signed_in(sid)
                elif self.clock() - s["since"] > SIGN_IN_SECONDS:
                    self._give_up(sid, f"not finished within {SIGN_IN_SECONDS // 60} minutes")
            except Exception as e:
                if sid in self.sign_ins:
                    self._give_up(sid, f"browser error: {str(e).splitlines()[0][:120]}")
