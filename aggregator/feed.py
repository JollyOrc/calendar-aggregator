"""Turn Events into an ICS file (RFC 5545)."""

from __future__ import annotations

import datetime as dt
import hashlib

import icalendar

from .model import Event

UTC = dt.timezone.utc


def feed_uid(source_id: str, event_uid: str) -> str:
    """Stable, opaque UID: the source's own ids never leave the house."""
    h = hashlib.sha256(f"{source_id}\0{event_uid}".encode()).hexdigest()[:32]
    return f"{h}@calendar-aggregator"


def build_ics(name: str, items: list[tuple[str, Event]], now: dt.datetime) -> bytes:
    """items: (source_id, event) pairs, already privacy-filtered."""
    cal = icalendar.Calendar()
    cal.add("prodid", "-//calendar-aggregator//EN")
    cal.add("version", "2.0")
    cal.add("calscale", "GREGORIAN")
    cal.add("x-wr-calname", name)
    stamp = now.astimezone(UTC)
    for source_id, e in sorted(items, key=lambda p: (str(p[1].start), p[1].title)):
        v = icalendar.Event()
        v.add("uid", feed_uid(source_id, e.uid))
        v.add("dtstamp", stamp)
        v.add("summary", e.title)
        if e.all_day:
            v.add("dtstart", e.start)
            v.add("dtend", e.end)
        else:
            v.add("dtstart", e.start.astimezone(UTC))
            v.add("dtend", e.end.astimezone(UTC))
        if e.free:
            v.add("transp", "TRANSPARENT")
        cal.add_component(v)
    return cal.to_ical()
