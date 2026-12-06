"""Tests follow the agreed test plans: 1-10 (v1), L/B/E (hardening). Names match."""

import base64
import datetime as dt
import http.client
import http.server
import json
import re
import threading
import tomllib
from pathlib import Path
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import icalendar
import pytest

from aggregator import config as config_mod
from aggregator.model import apply_privacy
from aggregator.service import Aggregator
from aggregator.sources import (GraphAuth, NeedsSignIn, SourceError, fetch_caldav,
                                fetch_ews, fetch_graph, fetch_ics)

TZ = ZoneInfo("Europe/Berlin")
UTC = dt.timezone.utc
START = dt.datetime(2026, 11, 30, tzinfo=TZ)
END = dt.datetime(2026, 12, 14, tzinfo=TZ)
OWA = "https://owa.example.test/owa/"
PASSWORD = "test-status-pw"
GATEWAY = "https://gateway.example.test/my.policy"
ROOT = Path(__file__).resolve().parent.parent


def ews_answer(items):
    body = "".join(f"""<t:CalendarItem><t:ItemId Id="{i['id']}" ChangeKey="x"/>
      <t:Subject>{i['subject']}</t:Subject><t:Sensitivity>{i.get('sens', 'Normal')}</t:Sensitivity>
      <t:Start>{i['start']}</t:Start><t:End>{i['end']}</t:End>
      <t:IsAllDayEvent>{i.get('allday', 'false')}</t:IsAllDayEvent>
      <t:LegacyFreeBusyStatus>{i.get('fb', 'Busy')}</t:LegacyFreeBusyStatus>
      <t:IsCancelled>{i.get('cancelled', 'false')}</t:IsCancelled></t:CalendarItem>"""
                   for i in items)
    return f"""<?xml version="1.0" encoding="utf-8"?>
<s:Envelope xmlns:s="http://schemas.xmlsoap.org/soap/envelope/"><s:Body>
<m:FindItemResponse xmlns:m="http://schemas.microsoft.com/exchange/services/2006/messages"
 xmlns:t="http://schemas.microsoft.com/exchange/services/2006/types"><m:ResponseMessages>
<m:FindItemResponseMessage ResponseClass="Success"><m:ResponseCode>NoError</m:ResponseCode>
<m:RootFolder TotalItemsInView="{len(items)}"><t:Items>{body}</t:Items></m:RootFolder>
</m:FindItemResponseMessage></m:ResponseMessages></m:FindItemResponse></s:Body></s:Envelope>"""


def cfg_text(extra="", general=""):
    return f"""
[general]
timezone = "Europe/Berlin"
feed_name = "Family"
status_password = "{PASSWORD}"
{general}
[[source]]
id = "work"
name = "Work"
type = "ews"
owa_url = "{OWA}"
[[source]]
id = "m365"
name = "Microsoft 365"
type = "graph"
tenant_id = "t"
client_id = "c"
privacy = "busy"
{extra}"""


def cfg_file(tmp_path, extra="", general=""):
    p = tmp_path / "config.toml"
    p.write_text(cfg_text(extra, general))
    return config_mod.load(p)


def make_agg(tmp_path, now=dt.datetime(2026, 12, 6, 10, 0, tzinfo=TZ)):
    return Aggregator(cfg_file(tmp_path), tmp_path / "data", clock=lambda: now)


# 1 -----------------------------------------------------------------------------------------
def test_1_ews_appointments_all_day_cancelled_private():
    answer = ews_answer([
        {"id": "A", "subject": "Jour fixe", "start": "2026-12-07T08:00:00Z",
         "end": "2026-12-07T09:00:00Z"},
        {"id": "B", "subject": "Retreat", "start": "2026-12-08T23:00:00Z",
         "end": "2026-12-09T23:00:00Z", "allday": "true"},
        {"id": "C", "subject": "Cancelled one", "start": "2026-12-07T10:00:00Z",
         "end": "2026-12-07T11:00:00Z", "cancelled": "true"},
        {"id": "D", "subject": "Doctor", "start": "2026-12-10T07:00:00Z",
         "end": "2026-12-10T08:00:00Z", "sens": "Private"},
    ])
    sent = {}

    def post(url, body, headers):
        sent.update(url=url, body=body)
        return 200, answer, None
    events = fetch_ews(post, OWA, START, END, TZ)
    assert sent["url"] == "https://owa.example.test/EWS/Exchange.asmx"
    assert "2026-11-29T23:00:00Z" in sent["body"]          # window start in UTC
    by_title = {e.title: e for e in events}
    assert set(by_title) == {"Jour fixe", "Retreat", "Doctor"}
    retreat = by_title["Retreat"]
    assert retreat.all_day and retreat.start == dt.date(2026, 12, 9)
    assert retreat.end == dt.date(2026, 12, 10)
    assert by_title["Doctor"].private
    shown = apply_privacy(events, "titles")
    assert "Private" in {e.title for e in shown} and "Doctor" not in {e.title for e in shown}


# 2 ------------------------------------------------------------------------------------------
@pytest.mark.parametrize("status,text,location", [
    (302, "", "https://gateway.example.test/my.policy"),
    (302, "", "https://owa.example.test/owa/auth/logon.aspx?url=x"),
    (440, "", None),
    (200, "<!DOCTYPE html><form id='auth_form'>", None),
])
def test_2_expired_session_needs_sign_in_and_keeps_last_events(tmp_path, status, text, location):
    agg = make_agg(tmp_path)
    s = agg.source("work")
    good = ews_answer([{"id": "A", "subject": "Jour fixe", "start": "2026-12-07T08:00:00Z",
                        "end": "2026-12-07T09:00:00Z"}])
    agg.refresh(s, lambda a, b: fetch_ews(lambda *x: (200, good, None), OWA, a, b, TZ), 0)
    agg.refresh(s, lambda a, b: fetch_ews(lambda *x: (status, text, location), OWA, a, b, TZ),
                1000)
    st = agg.state["work"]
    assert st.status == "sign-in"
    assert [e.title for e in st.events] == ["Jour fixe"]


def test_2b_server_error_is_not_a_sign_in(tmp_path):
    agg = make_agg(tmp_path)
    agg.refresh(agg.source("work"),
                lambda a, b: fetch_ews(lambda *x: (503, "busy", None), OWA, a, b, TZ), 0)
    assert agg.state["work"].status == "error"


# 3 + 4 ---------------------------------------------------------------------------------------
def graph_item(i, subject, start, end, **kw):
    return dict({"id": i, "subject": subject, "isAllDay": False, "showAs": "busy",
                 "isCancelled": False, "sensitivity": "normal",
                 "start": {"dateTime": start + ".0000000", "timeZone": "UTC"},
                 "end": {"dateTime": end + ".0000000", "timeZone": "UTC"}}, **kw)


def test_3_graph_two_pages_and_token_rotation(tmp_path):
    pages = {
        "first": {"value": [graph_item("1", "Board", "2026-12-07T13:00:00",
                                       "2026-12-07T14:00:00")],
                  "@odata.nextLink": "https://graph.microsoft.com/next"},
        "https://graph.microsoft.com/next": {"value": [
            graph_item("2", "Holiday", "2026-12-08T23:00:00", "2026-12-09T23:00:00",
                       isAllDay=True),
            graph_item("3", "Gone", "2026-12-07T15:00:00", "2026-12-07T16:00:00",
                       isCancelled=True),
            graph_item("4", "Focus", "2026-12-07T08:00:00", "2026-12-07T09:00:00",
                       showAs="free")]},
    }

    def get(url, headers):
        assert headers["Authorization"] == "Bearer AT1"
        return 200, pages[url if url in pages else "first"]
    events = fetch_graph(get, "AT1", START, END, TZ)
    assert [e.title for e in events] == ["Board", "Holiday", "Focus"]
    assert events[1].all_day and events[1].start == dt.date(2026, 12, 9)
    assert events[2].free

    token = tmp_path / "m365-token.json"
    token.write_text(json.dumps({"refresh_token": "RT1", "signed_in_at": "x"}))
    calls = []

    def post_form(url, fields):
        calls.append(fields)
        return 200, {"access_token": "AT1", "refresh_token": "RT2", "expires_in": 3600}
    auth = GraphAuth("t", "c", token, post_form)
    assert auth.access_token(now=0) == "AT1"
    assert calls[0]["refresh_token"] == "RT1"
    assert json.loads(token.read_text())["refresh_token"] == "RT2"   # rotated and saved
    assert auth.access_token(now=60) == "AT1" and len(calls) == 1      # cached


def test_4_rejected_refresh_token_needs_sign_in(tmp_path):
    token = tmp_path / "m365-token.json"
    token.write_text(json.dumps({"refresh_token": "RT1", "signed_in_at": "x"}))
    auth = GraphAuth("t", "c", token, lambda url, f: (400, {
        "error": "invalid_grant", "error_description": "AADSTS700082: expired"}))
    with pytest.raises(NeedsSignIn, match="AADSTS700082"):
        auth.access_token(now=0)
    assert not auth.signed_in()

    agg = make_agg(tmp_path)
    agg.refresh(agg.source("m365"), lambda a, b: fetch_graph(
        lambda *x: (200, {}), auth.access_token(0), a, b, TZ), 0)
    assert agg.state["m365"].status == "sign-in"


# 5 ---------------------------------------------------------------------------------------------
WEEKLY = """BEGIN:VCALENDAR
VERSION:2.0
PRODID:test
BEGIN:VEVENT
UID:yoga
SUMMARY:Yoga
DESCRIPTION:secret description
LOCATION:secret place
ATTENDEE:mailto:someone@example.test
DTSTART;TZID=Europe/Berlin:20261117T180000
DTEND;TZID=Europe/Berlin:20261117T190000
RRULE:FREQ=WEEKLY
END:VEVENT
BEGIN:VEVENT
UID:yoga
RECURRENCE-ID;TZID=Europe/Berlin:20261208T180000
SUMMARY:Yoga (moved)
DTSTART;TZID=Europe/Berlin:20261209T180000
DTEND;TZID=Europe/Berlin:20261209T190000
END:VEVENT
BEGIN:VEVENT
UID:xmas
SUMMARY:Christmas market
DTSTART;VALUE=DATE:20261205
DTEND;VALUE=DATE:20261206
END:VEVENT
BEGIN:VEVENT
UID:old
SUMMARY:Cancelled dinner
STATUS:CANCELLED
DTSTART;TZID=Europe/Berlin:20261203T190000
DTEND;TZID=Europe/Berlin:20261203T210000
END:VEVENT
END:VCALENDAR
"""


def test_5_recurring_with_exception_inside_window_only():
    events = fetch_ics(lambda url: (200, WEEKLY), "https://cal.test/x.ics", START, END, TZ)
    yoga = sorted((e.start, e.title) for e in events if e.title.startswith("Yoga"))
    assert yoga == [
        (dt.datetime(2026, 12, 1, 18, tzinfo=TZ), "Yoga"),
        (dt.datetime(2026, 12, 9, 18, tzinfo=TZ), "Yoga (moved)"),
    ]
    assert any(e.title == "Christmas market" and e.all_day for e in events)
    assert not any("Cancelled" in e.title for e in events)


def dav_server(calendars_xml):
    """A tiny fake CalDAV server: principal -> home -> calendars -> events."""
    ms = lambda inner: (f'<?xml version="1.0"?><d:multistatus xmlns:d="DAV:" '
                        f'xmlns:cal="urn:ietf:params:xml:ns:caldav">{inner}</d:multistatus>')
    events = ms(f"""<d:response><d:href>/caldav/x/1.ics</d:href><d:propstat><d:prop>
      <cal:calendar-data>{WEEKLY.replace('&', '&amp;')}</cal:calendar-data>
      </d:prop></d:propstat></d:response>""")
    calls = []

    def request(method, url, body, headers):
        calls.append((method, url, headers["Depth"]))
        if method == "PROPFIND" and url.endswith("/caldav/"):
            return 207, ms("""<d:response><d:href>/caldav/</d:href><d:propstat><d:prop>
              <d:resourcetype><d:collection/></d:resourcetype><d:current-user-principal>
              <d:href>/caldav/reader/</d:href></d:current-user-principal>
              </d:prop></d:propstat></d:response>""")
        if method == "PROPFIND" and headers["Depth"] == "0":
            return 207, ms("""<d:response><d:href>/caldav/reader/</d:href><d:propstat>
              <d:prop><cal:calendar-home-set><d:href>/caldav/reader/</d:href>
              </cal:calendar-home-set></d:prop></d:propstat></d:response>""")
        if method == "PROPFIND":
            return 207, ms(calendars_xml)
        assert body and 'start="20261129T230000Z"' in body
        return 207, events
    return request, calls


def cal_entry(href, name, comp="VEVENT"):
    return f"""<d:response><d:href>{href}</d:href><d:propstat><d:prop>
      <d:resourcetype><d:collection/><cal:calendar/></d:resourcetype>
      <d:displayname>{name}</d:displayname><cal:supported-calendar-component-set>
      <cal:comp name="{comp}"/></cal:supported-calendar-component-set></d:prop></d:propstat>
      </d:response>"""


def test_5b_caldav_finds_calendars_from_server_address():
    listing = ("""<d:response><d:href>/caldav/reader/</d:href><d:propstat><d:prop>
      <d:resourcetype><d:collection/></d:resourcetype></d:prop></d:propstat></d:response>"""
               + cal_entry("/caldav/alex/home/", "Alex")
               + cal_entry("/caldav/reader/tasks/", "Tasks", "VTODO"))
    request, calls = dav_server(listing)
    events = fetch_caldav(request, "https://nas.test/caldav/", START, END, TZ)
    assert len([e for e in events if e.title.startswith("Yoga")]) == 2
    reports = [c for c in calls if c[0] == "REPORT"]
    assert reports == [("REPORT", "https://nas.test/caldav/alex/home/", "1")]  # no tasks

    request, _ = dav_server(listing)
    with pytest.raises(SourceError, match="no calendar found named Work"):
        fetch_caldav(request, "https://nas.test/caldav/", START, END, TZ, only=["Work"])
    with pytest.raises(SourceError, match="login rejected"):
        fetch_caldav(lambda *a: (401, ""), "https://nas.test/caldav/", START, END, TZ)


# 6 -----------------------------------------------------------------------------------------------
def test_6_privacy_nothing_but_titles_and_times_leaves(tmp_path):
    agg = make_agg(tmp_path)
    s = agg.source("work")
    agg.refresh(s, lambda a, b: fetch_ics(lambda u: (200, WEEKLY), "x", a, b, TZ), 0)
    agg.refresh(agg.source("m365"),
                lambda a, b: fetch_ics(lambda u: (200, WEEKLY), "x", a, b, TZ), 0)
    text = agg.feed().decode()
    for leak in ("secret description", "secret place", "someone@example.test",
                 "DESCRIPTION", "LOCATION", "ATTENDEE", "yoga"):
        assert leak not in text
    m365 = agg.feed("m365").decode()
    assert "Yoga" not in m365 and "SUMMARY:Busy" in m365           # privacy = busy


# 7 -------------------------------------------------------------------------------------------------
def test_7_feed_valid_stable_all_day(tmp_path):
    agg = make_agg(tmp_path)
    agg.refresh(agg.source("work"),
                lambda a, b: fetch_ics(lambda u: (200, WEEKLY), "x", a, b, TZ), 0)
    one, two = agg.feed(), agg.feed()
    cal = icalendar.Calendar.from_ical(one)
    evs = cal.walk("VEVENT")
    # window 2026-11-29 .. 2027-01-17: 7 Tuesdays of yoga (one moved) + the market
    assert cal["X-WR-CALNAME"] == "Family" and len(evs) == 8
    uids = lambda b: sorted(str(e["UID"]) for e in icalendar.Calendar.from_ical(b).walk("VEVENT"))
    assert uids(one) == uids(two) and len(set(uids(one))) == 8
    market = next(e for e in evs if str(e["SUMMARY"]) == "Christmas market")
    assert market.decoded("DTSTART") == dt.date(2026, 12, 5)
    yoga = next(e for e in evs if str(e["SUMMARY"]) == "Yoga")
    assert yoga.decoded("DTSTART") == dt.datetime(2026, 12, 1, 17, tzinfo=UTC)
    assert b"Christmas market" in agg.feed("work")
    assert b"Christmas market" not in agg.feed("m365")


# 8 --------------------------------------------------------------------------------------------------
def serve(handler):
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv


def ask(srv, method, path, host=None, password=None, headers=None):
    c = http.client.HTTPConnection("127.0.0.1", srv.server_address[1], timeout=10)
    h = {"Host": host or f"127.0.0.1:{srv.server_address[1]}"}
    if password is not None:
        h["Authorization"] = "Basic " + base64.b64encode(f"me:{password}".encode()).decode()
    h.update(headers or {})
    c.request(method, path, headers=h)
    r = c.getresponse()
    body = r.read().decode("utf-8", "replace")
    c.close()
    return r.status, body, r


def test_8_feed_server_token_and_no_status_page(tmp_path):
    from aggregator import app as app_mod

    class FakeApp:
        error = None
        token = "s3cret-token"
        agg = make_agg(tmp_path)
    srv = serve(app_mod.make_feed_handler(FakeApp))
    status, _, r = ask(srv, "GET", "/s3cret-token/all.ics")
    assert (status, r.getheader("Content-Type")) == (200, "text/calendar; charset=utf-8")
    assert ask(srv, "GET", "/s3cret-token/work.ics")[0] == 200
    for bad in ("/wrong-token/all.ics", "/all.ics", "/", "/s3cret-token/",
                "/s3cret-token/nope.ics", "/s3cret-token/all", "/sign-in/work"):
        assert ask(srv, "GET", bad)[0] == 404, bad
    srv.shutdown()


# 9 ---------------------------------------------------------------------------------------------------
def test_9_sign_in_reminder_comes_and_goes(tmp_path):
    agg = make_agg(tmp_path)
    agg.mark("work", "sign-in", "session ended")
    feed = icalendar.Calendar.from_ical(agg.feed())
    reminder = [e for e in feed.walk("VEVENT") if "Sign in again" in str(e["SUMMARY"])]
    assert len(reminder) == 1 and str(reminder[0]["SUMMARY"]) == "⚠ Sign in again: Work"
    assert reminder[0].decoded("DTSTART") == dt.date(2026, 12, 6)
    agg.mark("work", "ok")
    assert b"Sign in again" not in agg.feed()


# 10 -------------------------------------------------------------------------------------------------
def test_10_restart_keeps_cached_appointments(tmp_path):
    agg = make_agg(tmp_path)
    agg.refresh(agg.source("work"),
                lambda a, b: fetch_ics(lambda u: (200, WEEKLY), "x", a, b, TZ), 0)
    agg.mark("work", "sign-in", "session ended")
    again = make_agg(tmp_path)          # new process, same data folder
    st = again.state["work"]
    assert st.status == "sign-in" and len(st.events) == 8
    assert again.feed().count(b"BEGIN:VEVENT") == 9       # 8 + reminder
    assert oct((tmp_path / "data" / "cache" / "work.json").stat().st_mode & 0o777) == "0o600"


# L: the status page's lock -----------------------------------------------------------------------
class FakeBrowser:
    """Stands in for the sign-in browser: records what the app asks of it."""

    def __init__(self):
        self.view = {"sign_ins": {}, "last_blocked": {}, "password": None, "sandbox": "on"}
        self.opened, self.later = [], []

    def call(self, fn, timeout=90):
        return fn(self)

    def call_later(self, fn):
        self.later.append(fn)

    def open_sign_in(self, sid, url, done=None):
        self.opened.append((sid, url, done))

    def end_sign_in(self, sid):
        self.opened.append(("ended", sid, None))


@pytest.fixture
def status_server(tmp_path):
    from aggregator import app as app_mod
    made = []

    def make(general=""):
        (tmp_path / "config.toml").write_text(cfg_text(general=general))
        fake = FakeBrowser()
        app = app_mod.App(tmp_path / "config.toml", tmp_path / "data", browser_factory=lambda: fake)
        srv = serve(app_mod.make_status_handler(app))
        made.append(srv)
        return srv, app, fake
    yield make
    for s in made:
        s.shutdown()


def test_L1_status_page_needs_the_password(status_server):
    srv, app, _ = status_server()
    status, _, r = ask(srv, "GET", "/")
    assert status == 401 and "Basic" in r.getheader("WWW-Authenticate")
    assert ask(srv, "GET", "/", password="wrong-password")[0] == 401
    status, body, _ = ask(srv, "GET", "/", password=PASSWORD)
    assert status == 200 and app.token in body
    assert app.token not in ask(srv, "GET", "/", password="wrong-password")[1]


def test_L2_foreign_address_is_refused_even_with_password(status_server):
    srv, _, _ = status_server(general='status_hosts = ["nas.home"]')
    assert ask(srv, "GET", "/", host="evil.example", password=PASSWORD)[0] == 403
    assert ask(srv, "GET", "/", host="evil.example:8082", password=PASSWORD)[0] == 403
    assert ask(srv, "GET", "/", host="nas.home:8082", password=PASSWORD)[0] == 200
    assert ask(srv, "GET", "/", host="192.168.1.10:8082", password=PASSWORD)[0] == 200
    assert ask(srv, "GET", "/", host="[::1]:8082", password=PASSWORD)[0] == 200


def test_L3_sign_in_button_from_another_page_is_refused(status_server):
    srv, app, fake = status_server()
    own = f"http://127.0.0.1:{srv.server_address[1]}"
    for headers in ({"Origin": "http://evil.example"}, {"Referer": "http://evil.example/x"},
                    {"Origin": "null"}, {}):
        assert ask(srv, "POST", "/sign-in/work", password=PASSWORD, headers=headers)[0] == 403
    assert fake.opened == [] and app.agg.state["work"].status == "new"
    assert ask(srv, "POST", "/sign-in/work", headers={"Origin": own})[0] == 401   # no password
    assert fake.opened == []
    assert ask(srv, "POST", "/sign-in/work", password=PASSWORD,
               headers={"Origin": own})[0] == 303
    assert [o[:2] for o in fake.opened] == [("work", OWA)]
    assert app.agg.state["work"].status == "sign-in"


def test_L4_microsoft_return_needs_the_one_time_code_not_the_password(status_server):
    srv, app, fake = status_server()
    app.start_sign_in("m365")
    state = re.search(r"state=([^&]+)", fake.opened[0][1]).group(1)
    exchanged = []
    app.auth["m365"].exchange_code = lambda code, *a: exchanged.append(code)
    status, body, _ = ask(srv, "GET", "/?code=abc&state=wrong", host="localhost:8081")
    assert status == 200 and "stale" in body and exchanged == []
    # the same return under the network address is not the in-container browser: password
    assert ask(srv, "GET", f"/?code=abc&state={state}")[0] == 401 and exchanged == []
    status, body, _ = ask(srv, "GET", f"/?code=abc&state={state}", host="localhost:8081")
    assert status == 200 and "Signed in" in body and exchanged == ["abc"]
    assert len(fake.later) == 1                       # the sign-in browser closes afterwards
    assert "stale" in ask(srv, "GET", f"/?code=abc&state={state}", host="localhost:8081")[1]


def test_L5_health_needs_no_password(status_server):
    srv, _, _ = status_server()
    assert ask(srv, "GET", "/health")[:2] == (200, "ok")
    assert ask(srv, "GET", "/health", host="anything.example")[0] == 200


# Fakes for the browser module (no real Chromium in tests) ----------------------------------------
class FakeRoute:
    def __init__(self, url):
        self.request = SimpleNamespace(url=url)
        self.result = None

    def continue_(self):
        self.result = "continue"

    def abort(self, code=None):
        self.result = "abort"


class FakePage:
    def __init__(self, ctx):
        self.ctx, self.url = ctx, "about:blank"

    def goto(self, url, timeout=None):
        r = FakeRoute(url)
        self.ctx.handler(r)
        if r.result == "abort":
            raise RuntimeError("net::ERR_BLOCKED_BY_CLIENT")
        # like the real one: OWA sends a signed-out visitor to the sign-in gateway
        self.url = GATEWAY if url == OWA else url

    def wait_for_timeout(self, ms):
        pass

    def evaluate(self, js):
        return "FakeChrome/1.0"


class FakeContext:
    def __init__(self, kw):
        self.kw, self.pages, self.closed, self.handler = kw, [], False, None

    def route(self, pattern, handler):
        self.handler = handler

    def new_page(self):
        p = FakePage(self)
        self.pages.append(p)
        return p

    def storage_state(self, path):
        Path(path).write_text(json.dumps({"cookies": [{"name": "s", "value": "new"}]}))

    def close(self):
        self.closed, self.pages = True, []


class FakeChromium:
    def __init__(self, refuse_sandbox=False):
        self.refuse, self.launches = refuse_sandbox, []

    def launch(self, chromium_sandbox, **kw):
        self.launches.append((chromium_sandbox, kw))
        if chromium_sandbox and self.refuse:
            raise RuntimeError("No usable sandbox!\nmore details")
        b = SimpleNamespace(contexts=[], closed=False)
        b.new_context = lambda **k: b.contexts.append(FakeContext(k)) or b.contexts[-1]
        b.close = lambda: setattr(b, "closed", True)
        return b


class FakeRequestClient:
    def __init__(self, kw):
        self.kw, self.posts, self.disposed = kw, [], False

    def post(self, url, **kw):
        self.posts.append((url, kw))
        return SimpleNamespace(status=200, text=lambda: "<ok/>", headers={})

    def storage_state(self, path):
        Path(path).write_text(json.dumps({"cookies": [{"name": "s", "value": "renewed"}]}))

    def dispose(self):
        self.disposed = True


class FakeProcess:
    def __init__(self, args):
        self.args, self.terminated = args, False

    def terminate(self):
        self.terminated = True

    def wait(self, timeout=None):
        return 0


def make_browser(tmp_path, refuse_sandbox=False, extra_hosts=("example.test",)):
    from aggregator.browser import Browser, Desktop
    tmp_path.mkdir(parents=True, exist_ok=True)
    procs = []

    def popen(args, **kw):
        if args[0] == "Xvfb":
            (tmp_path / ".X11-unix").mkdir(exist_ok=True)
            (tmp_path / ".X11-unix" / "X99").touch()
        procs.append(FakeProcess(args))
        return procs[-1]
    now = [1000.0]
    events = []
    data = tmp_path / "data"
    data.mkdir(exist_ok=True)
    b = Browser(data, allowed_hosts=extra_hosts, desktop=Desktop(popen=popen, tmp=tmp_path),
                clock=lambda: now[0], on_signed_in=lambda sid: events.append(("in", sid)),
                on_given_up=lambda sid, why: events.append(("gave up", sid, why)))
    requests = []
    b.pw = SimpleNamespace(
        chromium=FakeChromium(refuse_sandbox),
        request=SimpleNamespace(new_context=lambda **kw: requests.append(
            FakeRequestClient(kw)) or requests[-1]))
    return SimpleNamespace(b=b, procs=procs, now=now, events=events, requests=requests, data=data)


def open_work(t):
    from aggregator.browser import owa_loaded
    t.b.open_sign_in("work", OWA, done=lambda url: owa_loaded(url, "owa.example.test"))
    return t.b.sign_ins["work"]["ctx"]


# B: the browser only during sign-ins ---------------------------------------------------------------
def test_B1_nothing_runs_after_start(tmp_path):
    t = make_browser(tmp_path)
    assert t.b.pw.chromium.launches == [] and t.procs == []
    assert t.b.view["password"] is None and t.b.view["sign_ins"] == {}


def test_B2_sign_in_starts_screen_browser_and_view_with_one_time_password(tmp_path):
    t = make_browser(tmp_path)
    ctx = open_work(t)
    names = [p.args[0] for p in t.procs]
    assert names == ["Xvfb", "x11vnc", "websockify"]
    xvfb, vnc, _ = (p.args for p in t.procs)
    assert "-nolisten" in xvfb and "tcp" in xvfb
    assert "-localhost" in vnc and any(a.startswith("rm:") for a in vnc)   # file read, then gone
    password = t.b.view["password"]
    assert password and len(password) == 8
    assert len(t.b.pw.chromium.launches) == 1 and t.b.pw.chromium.launches[0][0] is True
    assert ctx.kw["service_workers"] == "block" and ctx.pages[0].url == GATEWAY
    assert "work" in t.b.view["sign_ins"]


def test_B3_everything_stops_after_sign_in_or_ten_minutes(tmp_path):
    t = make_browser(tmp_path)
    ctx = open_work(t)
    first = t.b.view["password"]
    t.b.tick()
    assert t.events == []                                   # still on the sign-in page
    ctx.pages[0].url = "https://owa.example.test/owa/#path=/mail"
    t.b.tick()
    assert t.events == [("in", "work")]
    assert json.loads((t.data / "work-session.json").read_text())["cookies"][0]["value"] == "new"
    meta = json.loads((t.data / "work-signed-in.json").read_text())
    assert meta["user_agent"] == "FakeChrome/1.0"
    assert ctx.closed and t.b.browser is None and all(p.terminated for p in t.procs)
    assert t.b.view["password"] is None and not (tmp_path / "vnc-password").exists()

    open_work(t)
    assert t.b.view["password"] not in (None, first)       # a new password each time
    t.now[0] += 601
    t.b.tick()
    assert t.events[-1][:2] == ("gave up", "work") and "10 minutes" in t.events[-1][2]
    assert t.b.browser is None and t.b.view["password"] is None


def test_B4_work_calendar_read_from_saved_cookies_without_browser(tmp_path):
    t = make_browser(tmp_path)
    with pytest.raises(NeedsSignIn):
        t.b.ews_post("work", "https://owa.example.test/EWS/Exchange.asmx", "<q/>", {})
    (t.data / "work-session.json").write_text('{"cookies": []}')
    (t.data / "work-signed-in.json").write_text('{"signed_in_at": "x", "user_agent": "UA/1"}')
    status, text, location = t.b.ews_post("work", "https://owa.example.test/EWS/Exchange.asmx",
                                          "<q/>", {"Content-Type": "text/xml"})
    assert (status, text, location) == (200, "<ok/>", None)
    req = t.requests[0]
    assert req.kw["storage_state"].endswith("work-session.json") and req.kw["user_agent"] == "UA/1"
    assert req.posts[0][1]["max_redirects"] == 0
    assert "renewed" in (t.data / "work-session.json").read_text()   # renewed cookies kept
    assert t.b.pw.chromium.launches == [] and t.procs == []          # no browser, no screen


def test_B5_sign_in_browser_only_opens_allowed_sites(tmp_path):
    from aggregator.browser import host_allowed
    allowed = ("microsoftonline.com", "msftauth.net", "example.org", "localhost")
    for url in ("https://login.microsoftonline.com/x", "https://aadcdn.msftauth.net/a.js",
                "https://connect.example.org/my.policy", "http://localhost:8081/?code=1",
                "data:image/png;base64,AA", "blob:https://example.org/1"):
        assert host_allowed(url, allowed), url
    for url in ("https://evil.example/", "https://microsoftonline.com.evil.example/",
                "https://evilmicrosoftonline.com/", "wss://tracker.example/"):
        assert not host_allowed(url, allowed), url

    t = make_browser(tmp_path)
    t.b.open_sign_in("work", "https://evil.example/start")
    ctx = t.b.sign_ins["work"]["ctx"]
    assert ctx.pages[0].url == "about:blank"                         # not loaded
    assert t.b.view["sign_ins"]["work"]["blocked"] == ["evil.example"]


def test_B6_sandbox_falls_back_and_says_so(tmp_path):
    t = make_browser(tmp_path, refuse_sandbox=True)
    open_work(t)
    assert [launch[0] for launch in t.b.pw.chromium.launches] == [True, False]
    assert t.b.view["sandbox"].startswith("off: the sandbox could not start")
    t2 = make_browser(tmp_path / "ok")
    open_work(t2)
    assert t2.b.view["sandbox"] == "on"


def test_L6_abandoned_sign_in_keeps_the_previous_session(tmp_path):
    t = make_browser(tmp_path)
    (t.data / "work-session.json").write_text('{"cookies": [{"name": "s", "value": "old"}]}')
    open_work(t)
    assert "old" in (t.data / "work-session.json").read_text()       # not deleted at start
    t.now[0] += 601
    t.b.tick()
    assert t.events[-1][:2] == ("gave up", "work")
    assert "old" in (t.data / "work-session.json").read_text()

    from aggregator import app as app_mod
    (tmp_path / "config.toml").write_text(cfg_text())
    app = app_mod.App(tmp_path / "config.toml", t.data, browser_factory=FakeBrowser)
    app.agg.mark("work", "sign-in", "sign-in open in the browser view")
    app.given_up("work", "the browser window was closed")
    st = app.agg.state["work"]
    assert st.status == "new" and st.last_try == 0 and "previous sign-in" in st.message


# E: settings in config.toml ---------------------------------------------------------------------
EXAMPLE = ROOT / "config.example.toml"


def test_E1_example_settings_read_correctly(tmp_path):
    text = (EXAMPLE.read_text().replace('status_password = "change-me"',
                                        'status_password = "a-good-password"')
            .replace('password = "put-password-here"', 'password = "reader-pw"'))
    (tmp_path / "config.toml").write_text(text)
    cfg = config_mod.load(tmp_path / "config.toml")
    assert [s.type for s in cfg.sources] == ["ews", "graph", "caldav"]
    assert cfg.status_password == "a-good-password" and cfg.status_hosts == []
    assert cfg.signin_allowed_hosts == ["example.org"] and cfg.browser_sandbox is True
    assert cfg.sources[2].options["password"] == "reader-pw"


def test_E2a_unfilled_example_says_what_is_missing(tmp_path):
    (tmp_path / "config.toml").write_text(EXAMPLE.read_text())
    with pytest.raises(config_mod.ConfigError, match="status_password is missing"):
        config_mod.load(tmp_path / "config.toml")
    with pytest.raises(config_mod.ConfigError, match="config.example.toml"):
        config_mod.load(tmp_path / "nothing.toml")


@pytest.mark.parametrize("extra,general,msg", [
    ('[[source]]\nid = "m365"\ntype = "ics"\nurl = "x"', "", "used twice"),
    ('[[source]]\nid = "Bad Id"\ntype = "ics"\nurl = "x"', "", "lower-case"),
    ('[[source]]\nid = "x"\ntype = "ics"', "", "missing url"),
    ('[[source]]\nid = "x"\ntype = "ics"\nurl = "x"\nprivacy = "full"', "", "privacy"),
    ('[[source]]\nid = "x"\ntype = "caldav"\nurl = "u"\nusername = "r"', "", "missing password"),
    ('[[source]]\nid = "x"\ntype = "caldav"\nurl = "u"\nusername = "r"\n'
     'password = "put-password-here"', "", "missing password"),
    ('[[source]]\nid = "x"\ntype = "synology"\nurl = "u"', "", "type must be"),
    ("", 'signin_allowed_hosts = "example.org"', "must be a list"),
])
def test_E2_wrong_settings_give_readable_errors(tmp_path, extra, general, msg):
    with pytest.raises(config_mod.ConfigError, match=msg):
        cfg_file(tmp_path, extra, general)


def test_E2b_short_status_password_is_refused(tmp_path):
    (tmp_path / "config.toml").write_text(cfg_text().replace(PASSWORD, "short"))
    with pytest.raises(config_mod.ConfigError, match="at least 8"):
        config_mod.load(tmp_path / "config.toml")


def test_E2c_config_error_shows_on_status_page_without_starting(tmp_path):
    from aggregator import app as app_mod
    (tmp_path / "config.toml").write_text("[general]\n")
    app = app_mod.App(tmp_path / "config.toml", tmp_path / "data",
                      browser_factory=lambda: pytest.fail("no browser on a config error"))
    srv = serve(app_mod.make_status_handler(app))
    status, body, _ = ask(srv, "GET", "/")
    assert status == 503 and "status_password is missing" in body
    srv.shutdown()


SHIPPED_SKIP = {"config.toml", ".DS_Store"}
SHIPPED_SKIP_DIRS = {"data", ".venv", ".pytest_cache", "__pycache__", ".git"}


def personal_values():
    """Every value in the real config.toml that the example doesn't also have:
    names, addresses, IDs, passwords - and the domains inside addresses."""
    real = ROOT / "config.toml"
    if not real.exists():
        pytest.skip("no personal config.toml here")

    def strings(x):
        if isinstance(x, dict):
            for v in x.values():
                yield from strings(v)
        elif isinstance(x, list):
            for v in x:
                yield from strings(v)
        elif isinstance(x, str):
            yield x
    generic = set(strings(tomllib.loads(EXAMPLE.read_text())))
    values = set()
    for v in strings(tomllib.loads(real.read_text())):
        if v in generic or len(v) < 4:
            continue
        values.add(v)
        host = re.match(r"https?://([^/:]+)", v)
        if host:
            values.add(host.group(1))
            values.add(".".join(host.group(1).split(".")[-2:]))
    return values


def test_E3_no_shipped_file_contains_personal_settings():
    values = personal_values()
    assert values                                       # the check checks something
    found = []
    for f in ROOT.rglob("*"):
        rel = f.relative_to(ROOT)
        if (not f.is_file() or rel.name in SHIPPED_SKIP
                or SHIPPED_SKIP_DIRS & set(rel.parts)):
            continue
        text = f.read_text("utf-8", "replace")
        for v in values:
            if re.search(rf"(?<![\w.-]){re.escape(v)}(?![\w-])", text, re.IGNORECASE):
                found.append(f"{rel}: a value from config.toml")   # never print the value
    assert found == []
