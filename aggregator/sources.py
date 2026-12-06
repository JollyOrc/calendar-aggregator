"""Readers for the kinds of calendar: Exchange EWS (with the cookies of a browser
sign-in), Microsoft Graph and CalDAV/ICS.

Each reader gets its HTTP transport passed in, so tests can hand it canned
answers. Readers return a list of Events or raise:
  NeedsSignIn  - the credential has ended; a person has to sign in again
  SourceError  - anything else (network, server); try again later
"""

from __future__ import annotations

import datetime as dt
import json
import xml.etree.ElementTree as ET
from urllib.parse import urlencode, urljoin, urlparse

import icalendar
import recurring_ical_events

from .model import Event, timed_or_all_day

UTC = dt.timezone.utc


class NeedsSignIn(Exception):
    pass


class SourceError(Exception):
    pass


def utc_z(t: dt.datetime) -> str:
    return t.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


# --- Exchange Web Services -----------------------------------------------------

T = "{http://schemas.microsoft.com/exchange/services/2006/types}"
M = "{http://schemas.microsoft.com/exchange/services/2006/messages}"

EWS_FIND = """<?xml version="1.0" encoding="utf-8"?>
<soap:Envelope xmlns:soap="http://schemas.xmlsoap.org/soap/envelope/"
 xmlns:t="http://schemas.microsoft.com/exchange/services/2006/types"
 xmlns:m="http://schemas.microsoft.com/exchange/services/2006/messages">
 <soap:Header><t:RequestServerVersion Version="Exchange2010_SP2"/></soap:Header>
 <soap:Body><m:FindItem Traversal="Shallow">
  <m:ItemShape><t:BaseShape>IdOnly</t:BaseShape><t:AdditionalProperties>
   <t:FieldURI FieldURI="item:Subject"/>
   <t:FieldURI FieldURI="item:Sensitivity"/>
   <t:FieldURI FieldURI="calendar:Start"/>
   <t:FieldURI FieldURI="calendar:End"/>
   <t:FieldURI FieldURI="calendar:IsAllDayEvent"/>
   <t:FieldURI FieldURI="calendar:LegacyFreeBusyStatus"/>
   <t:FieldURI FieldURI="calendar:IsCancelled"/>
  </t:AdditionalProperties></m:ItemShape>
  <m:CalendarView StartDate="{start}" EndDate="{end}"/>
  <m:ParentFolderIds><t:DistinguishedFolderId Id="calendar"/></m:ParentFolderIds>
 </m:FindItem></soap:Body></soap:Envelope>"""


def ews_session_ended(status: int, text: str, location: str | None, ews_host: str) -> bool:
    """True when the answer means the gateway/OWA session is gone."""
    if status in (401, 440):
        return True
    if 300 <= status < 400:
        loc = (location or "").lower()
        host = urlparse(loc).hostname
        return (host not in (None, ews_host) or "logon" in loc or "my.policy" in loc
                or "logout" in loc)
    if status == 200:
        head = text.lstrip()[:500].lower()
        return head.startswith("<!doctype html") or head.startswith("<html") or "auth_form" in text
    return False


def fetch_ews(post, owa_url: str, start: dt.datetime, end: dt.datetime, tz) -> list[Event]:
    """post(url, body, headers) -> (status, text, location_header)."""
    u = urlparse(owa_url)
    url = f"{u.scheme}://{u.netloc}/EWS/Exchange.asmx"
    status, text, location = post(url, EWS_FIND.format(start=utc_z(start), end=utc_z(end)),
                                  {"Content-Type": "text/xml; charset=utf-8"})
    if ews_session_ended(status, text, location, u.hostname):
        raise NeedsSignIn(f"session ended (HTTP {status})")
    if status != 200:
        raise SourceError(f"EWS HTTP {status}")
    try:
        root = ET.fromstring(text)
    except ET.ParseError as e:
        raise SourceError(f"EWS answer is not XML: {e}") from None
    for msg in root.iter(f"{M}FindItemResponseMessage"):
        if msg.get("ResponseClass") == "Error":
            code = msg.findtext(f"{M}ResponseCode") or "unknown"
            raise SourceError(f"EWS error {code}")
    events = []
    for item in root.iter(f"{T}CalendarItem"):
        if (item.findtext(f"{T}IsCancelled") or "").lower() == "true":
            continue
        s = dt.datetime.fromisoformat(item.findtext(f"{T}Start").replace("Z", "+00:00"))
        e = dt.datetime.fromisoformat(item.findtext(f"{T}End").replace("Z", "+00:00"))
        all_day = (item.findtext(f"{T}IsAllDayEvent") or "").lower() == "true"
        s, e = timed_or_all_day(s, e, all_day, tz)
        item_id = item.find(f"{T}ItemId").get("Id")
        events.append(Event(
            uid=f"{item_id}:{start_key(s)}",
            title=item.findtext(f"{T}Subject") or "",
            start=s, end=e, all_day=all_day,
            free=(item.findtext(f"{T}LegacyFreeBusyStatus") or "") == "Free",
            private=(item.findtext(f"{T}Sensitivity") or "Normal") in ("Private", "Confidential")))
    return events


def start_key(t) -> str:
    return t.isoformat()


# --- Microsoft Graph -------------------------------------------------------------

def parse_graph_time(value: dict) -> dt.datetime:
    # "2026-12-07T09:00:00.0000000" in UTC (we ask for UTC); 7 fractional digits
    s = value["dateTime"]
    if "." in s:
        head, frac = s.split(".", 1)
        s = f"{head}.{frac[:6]}"
    return dt.datetime.fromisoformat(s).replace(tzinfo=UTC)


def fetch_graph(get, access_token: str, start: dt.datetime, end: dt.datetime, tz) -> list[Event]:
    """get(url, headers) -> (status, parsed_json_or_None)."""
    url = "https://graph.microsoft.com/v1.0/me/calendarView?" + urlencode({
        "startDateTime": utc_z(start), "endDateTime": utc_z(end),
        "$select": "id,subject,start,end,isAllDay,showAs,isCancelled,sensitivity",
        "$top": "200"})
    headers = {"Authorization": "Bearer " + access_token,
               "Prefer": 'outlook.timezone="UTC"'}
    events = []
    while url:
        status, data = get(url, headers)
        if status == 401:
            raise NeedsSignIn("Graph refused the access token")
        if status != 200 or data is None:
            raise SourceError(f"Graph HTTP {status}")
        for it in data.get("value", []):
            if it.get("isCancelled"):
                continue
            s, e = timed_or_all_day(parse_graph_time(it["start"]), parse_graph_time(it["end"]),
                                    bool(it.get("isAllDay")), tz)
            events.append(Event(
                uid=f"{it['id']}:{start_key(s)}", title=it.get("subject") or "",
                start=s, end=e, all_day=bool(it.get("isAllDay")),
                free=it.get("showAs") == "free",
                private=it.get("sensitivity") in ("private", "confidential")))
        url = data.get("@odata.nextLink")
    return events


class GraphAuth:
    """Refresh-token keeper for one Microsoft 365 account (PKCE public client)."""

    SCOPE = "offline_access Calendars.Read"

    def __init__(self, tenant: str, client: str, token_file, post_form):
        self.tenant, self.client, self.file = tenant, client, token_file
        self.post_form = post_form   # (url, fields) -> (status, parsed_json)
        self.access, self.access_until = None, 0.0

    @property
    def endpoint(self):
        return f"https://login.microsoftonline.com/{self.tenant}/oauth2/v2.0"

    def signed_in(self) -> bool:
        return self.file.exists()

    def signed_in_at(self):
        return json.loads(self.file.read_text()).get("signed_in_at") if self.signed_in() else None

    def _token(self, fields: dict) -> dict:
        status, data = self.post_form(self.endpoint + "/token",
                                      dict(fields, client_id=self.client, scope=self.SCOPE))
        if status == 200 and data and "access_token" in data:
            return data
        err = (data or {}).get("error", f"HTTP {status}")
        code = ((data or {}).get("error_description") or "").split(":")[0]
        if err in ("invalid_grant", "interaction_required", "invalid_client"):
            raise NeedsSignIn(f"{err} {code}".strip())
        raise SourceError(f"token endpoint: {err} {code}".strip())

    def _store(self, tok: dict, signed_in_at: str, now: float):
        tmp = self.file.with_suffix(".tmp")
        tmp.write_text(json.dumps({"refresh_token": tok["refresh_token"],
                                   "signed_in_at": signed_in_at}))
        tmp.chmod(0o600)
        tmp.replace(self.file)
        self.access = tok["access_token"]
        self.access_until = now + int(tok.get("expires_in", 3600)) - 120

    def exchange_code(self, code: str, verifier: str, redirect: str, now: float, when: str):
        tok = self._token({"grant_type": "authorization_code", "code": code,
                           "redirect_uri": redirect, "code_verifier": verifier})
        self._store(tok, when, now)

    def access_token(self, now: float) -> str:
        if self.access and now < self.access_until:
            return self.access
        if not self.signed_in():
            raise NeedsSignIn("not signed in")
        saved = json.loads(self.file.read_text())
        try:
            tok = self._token({"grant_type": "refresh_token",
                               "refresh_token": saved["refresh_token"]})
        except NeedsSignIn:
            self.file.rename(self.file.with_name(self.file.stem + "-ended.json"))
            self.access = None
            raise
        self._store(tok, saved["signed_in_at"], now)
        return self.access


# --- CalDAV / ICS ------------------------------------------------------------------

DAV = "{DAV:}"
CAL = "{urn:ietf:params:xml:ns:caldav}"

CALDAV_QUERY = """<?xml version="1.0" encoding="utf-8"?>
<C:calendar-query xmlns:D="DAV:" xmlns:C="urn:ietf:params:xml:ns:caldav">
 <D:prop><C:calendar-data/></D:prop>
 <C:filter><C:comp-filter name="VCALENDAR"><C:comp-filter name="VEVENT">
  <C:time-range start="{start}" end="{end}"/>
 </C:comp-filter></C:comp-filter></C:filter>
</C:calendar-query>"""


PROPFIND_START = """<?xml version="1.0" encoding="utf-8"?>
<D:propfind xmlns:D="DAV:"><D:prop><D:resourcetype/><D:current-user-principal/></D:prop>
</D:propfind>"""
PROPFIND_HOME = """<?xml version="1.0" encoding="utf-8"?>
<D:propfind xmlns:D="DAV:" xmlns:C="urn:ietf:params:xml:ns:caldav">
<D:prop><C:calendar-home-set/></D:prop></D:propfind>"""
PROPFIND_LIST = """<?xml version="1.0" encoding="utf-8"?>
<D:propfind xmlns:D="DAV:" xmlns:C="urn:ietf:params:xml:ns:caldav">
<D:prop><D:resourcetype/><D:displayname/><C:supported-calendar-component-set/></D:prop>
</D:propfind>"""


def _dav(request, method, url, body, depth):
    status, text = request(method, url, body, {"Depth": depth,
                                               "Content-Type": "application/xml; charset=utf-8"})
    if status == 401:
        raise SourceError("CalDAV login rejected (check user name and password)")
    if status != 207:
        raise SourceError(f"CalDAV {method} HTTP {status}")
    try:
        return ET.fromstring(text)
    except ET.ParseError as e:
        raise SourceError(f"CalDAV answer is not XML: {e}") from None


def _href_in(root, prop):
    el = root.find(f".//{DAV}{prop}/{DAV}href") if prop.startswith("current") else \
        root.find(f".//{CAL}{prop}/{DAV}href")
    return el.text.strip() if el is not None and el.text else None


def find_calendars(request, url: str) -> list[tuple[str, str]]:
    """From a server address (e.g. .../caldav/) to the event calendars the user sees:
    principal -> calendar home -> its calendar collections. [(url, display name)]"""
    root = _dav(request, "PROPFIND", url, PROPFIND_START, "0")
    if root.find(f".//{DAV}resourcetype/{CAL}calendar") is not None:
        return [(url, "")]                               # already a calendar
    principal = _href_in(root, "current-user-principal")
    if not principal:
        raise SourceError("CalDAV server named no user principal")
    home = _href_in(_dav(request, "PROPFIND", urljoin(url, principal), PROPFIND_HOME, "0"),
                    "calendar-home-set")
    if not home:
        raise SourceError("CalDAV server named no calendar home")
    home_url = urljoin(url, home)
    found = []
    for resp in _dav(request, "PROPFIND", home_url, PROPFIND_LIST, "1").iter(f"{DAV}response"):
        if resp.find(f".//{DAV}resourcetype/{CAL}calendar") is None:
            continue
        comps = [c.get("name") for c in resp.iter(f"{CAL}comp")]
        if comps and "VEVENT" not in comps:
            continue                                     # a task list, not a calendar
        href = resp.findtext(f"{DAV}href").strip()
        found.append((urljoin(home_url, href), (resp.findtext(f".//{DAV}displayname") or "").strip()))
    return found


def fetch_caldav(request, url: str, start: dt.datetime, end: dt.datetime, tz,
                 only: list[str] | None = None) -> list[Event]:
    """request(method, url, body, headers) -> (status, text). `only`: display names."""
    fmt = "%Y%m%dT%H%M%SZ"
    calendars = find_calendars(request, url)
    if only:
        calendars = [c for c in calendars if c[1] in only]
    if not calendars:
        raise SourceError("CalDAV: no calendar found" + (f" named {', '.join(only)}" if only else ""))
    events = []
    for cal_url, _name in calendars:
        root = _dav(request, "REPORT", cal_url, CALDAV_QUERY.format(
            start=start.astimezone(UTC).strftime(fmt), end=end.astimezone(UTC).strftime(fmt)), "1")
        blobs = [el.text for el in root.iter(f"{CAL}calendar-data") if el.text]
        events += expand_ics(blobs, start, end, tz)
    return events


def fetch_ics(get_text, url: str, start: dt.datetime, end: dt.datetime, tz) -> list[Event]:
    """get_text(url) -> (status, text)."""
    status, text = get_text(url)
    if status != 200:
        raise SourceError(f"ICS HTTP {status}")
    return expand_ics([text], start, end, tz)


def _as_aware(value, tz):
    if isinstance(value, dt.datetime):
        return value if value.tzinfo else value.replace(tzinfo=tz)
    return value


def expand_ics(blobs: list[str], start: dt.datetime, end: dt.datetime, tz) -> list[Event]:
    events = []
    for blob in blobs:
        try:
            cal = icalendar.Calendar.from_ical(blob)
        except ValueError as e:
            raise SourceError(f"calendar data unreadable: {e}") from None
        for ev in recurring_ical_events.of(cal).between(start, end):
            if str(ev.get("STATUS", "")).upper() == "CANCELLED":
                continue
            s = _as_aware(ev.decoded("DTSTART"), tz)
            all_day = not isinstance(s, dt.datetime)
            if "DTEND" in ev:
                e = _as_aware(ev.decoded("DTEND"), tz)
            elif "DURATION" in ev:
                e = s + ev.decoded("DURATION")
            else:
                e = s + dt.timedelta(days=1) if all_day else s
            rid = ev.get("RECURRENCE-ID")
            occ = rid.dt.isoformat() if rid is not None else start_key(s)
            events.append(Event(
                uid=f"{ev.get('UID', '')}:{occ}", title=str(ev.get("SUMMARY", "")),
                start=s, end=e, all_day=all_day,
                free=str(ev.get("TRANSP", "")).upper() == "TRANSPARENT",
                private=str(ev.get("CLASS", "")).upper() in ("PRIVATE", "CONFIDENTIAL")))
    return events
