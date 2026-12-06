"""Appointments as every source delivers them, and the privacy filter.

An Event carries only what the feed may ever show: title, start, end, all-day,
free/busy and private flags. Descriptions, locations and attendees are never
read into it, so they cannot leak into the feed.
"""

from __future__ import annotations

import datetime as dt
from dataclasses import asdict, dataclass

PRIVACY_LEVELS = ("titles", "busy")


@dataclass(frozen=True)
class Event:
    uid: str                  # stable id from the source (occurrence-specific)
    title: str
    start: dt.datetime | dt.date
    end: dt.datetime | dt.date
    all_day: bool = False
    free: bool = False        # shown as free in the source (TRANSP:TRANSPARENT)
    private: bool = False     # marked private in the source

    def to_json(self) -> dict:
        d = asdict(self)
        d["start"], d["end"] = self.start.isoformat(), self.end.isoformat()
        return d

    @classmethod
    def from_json(cls, d: dict) -> "Event":
        parse = dt.date.fromisoformat if d["all_day"] else dt.datetime.fromisoformat
        return cls(**dict(d, start=parse(d["start"]), end=parse(d["end"])))


def timed_or_all_day(start_utc: dt.datetime, end_utc: dt.datetime, all_day: bool,
                     tz: dt.tzinfo) -> tuple:
    """Exchange and Graph send all-day events as midnight-to-midnight in some zone;
    turn them into local dates. Timed events stay as aware datetimes."""
    if not all_day:
        return start_utc, end_utc
    start = start_utc.astimezone(tz)
    end = end_utc.astimezone(tz)
    # midnight in another zone can land on 23:00/01:00 locally: round to the nearest day
    def day(t):
        return (t + dt.timedelta(hours=12)).date()
    s, e = day(start), day(end)
    return s, max(e, s + dt.timedelta(days=1))


def apply_privacy(events: list[Event], level: str, busy_label: str = "Busy",
                  private_label: str = "Private", prefix: str = "") -> list[Event]:
    out = []
    for e in events:
        if level == "busy":
            title = busy_label
        elif e.private:
            title = private_label
        else:
            title = e.title.strip() or busy_label
        out.append(Event(e.uid, prefix + title, e.start, e.end, e.all_day, e.free, e.private))
    return out
