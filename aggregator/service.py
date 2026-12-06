"""Per-source state, the cache of last good appointments, and feed assembly."""

from __future__ import annotations

import datetime as dt
import json
import logging
import threading
from dataclasses import dataclass, field
from pathlib import Path

from .config import Config, Source
from .feed import build_ics
from .model import Event, apply_privacy
from .sources import NeedsSignIn

log = logging.getLogger("aggregator")


@dataclass
class SourceState:
    status: str = "new"          # new | ok | error | sign-in
    message: str = ""
    last_ok: str | None = None
    last_try: float = 0.0        # time.time() of the last attempt
    events: list[Event] = field(default_factory=list)


class Aggregator:
    def __init__(self, cfg: Config, data: Path, clock=None):
        self.cfg, self.data = cfg, data
        self.clock = clock or (lambda: dt.datetime.now(cfg.timezone))
        self.lock = threading.Lock()
        self.cache = data / "cache"
        self.cache.mkdir(parents=True, exist_ok=True)
        self.state = {s.id: self._load(s) for s in cfg.sources}

    # --- cache ---------------------------------------------------------------
    def _load(self, s: Source) -> SourceState:
        f = self.cache / f"{s.id}.json"
        if not f.exists():
            return SourceState()
        try:
            d = json.loads(f.read_text())
            return SourceState(status=d.get("status", "new"), message=d.get("message", ""),
                               last_ok=d.get("last_ok"),
                               events=[Event.from_json(e) for e in d.get("events", [])])
        except (ValueError, KeyError, TypeError) as e:
            log.warning("cache for %s unreadable (%s); starting empty", s.id, e)
            return SourceState()

    def _save(self, sid: str):
        st = self.state[sid]
        f = self.cache / f"{sid}.json"
        tmp = f.with_suffix(".tmp")
        tmp.write_text(json.dumps({"status": st.status, "message": st.message,
                                   "last_ok": st.last_ok,
                                   "events": [e.to_json() for e in st.events]}))
        tmp.chmod(0o600)
        tmp.replace(f)

    # --- time window ---------------------------------------------------------------
    def window(self):
        today = self.clock().replace(hour=0, minute=0, second=0, microsecond=0)
        return (today - dt.timedelta(days=self.cfg.days_back),
                today + dt.timedelta(days=self.cfg.days_ahead))

    # --- refreshing ------------------------------------------------------------------
    def source(self, sid: str) -> Source:
        return next(s for s in self.cfg.sources if s.id == sid)

    def due(self, s: Source, now_ts: float) -> bool:
        return now_ts - self.state[s.id].last_try >= s.every_minutes * 60

    def refresh(self, s: Source, fetch, now_ts: float) -> None:
        """fetch(start, end) -> list[Event]; errors keep the last good events."""
        start, end = self.window()
        with self.lock:
            self.state[s.id].last_try = now_ts
        try:
            result = fetch(start, end)
        except NeedsSignIn as e:
            self.mark(s.id, "sign-in", str(e))
            return
        except Exception as e:  # keep serving the last good appointments
            log.warning("%s: %s", s.id, e)
            self.mark(s.id, "error", f"{type(e).__name__}: {e}")
            return
        with self.lock:
            st = self.state[s.id]
            events, note = result if isinstance(result, tuple) else (result, None)
            st.status, st.events = "ok", events
            st.message = note or f"{len(events)} appointments"
            st.last_ok = self.clock().isoformat(timespec="seconds")
            self._save(s.id)

    def mark(self, sid: str, status: str, message: str = ""):
        with self.lock:
            st = self.state[sid]
            if (st.status, st.message) != (status, message):
                log.info("%s: %s %s", sid, status, message)
            st.status, st.message = status, message
            self._save(sid)

    # --- feed ---------------------------------------------------------------------------
    def _items(self, s: Source, today: dt.date):
        st = self.state[s.id]
        events = apply_privacy(st.events, s.privacy, self.cfg.busy_label,
                               self.cfg.private_label, s.prefix)
        if self.cfg.reminders and st.status == "sign-in":
            events.append(Event(uid=f"sign-in-reminder:{today}",
                                title=f"⚠ Sign in again: {s.name}", start=today,
                                end=today + dt.timedelta(days=1), all_day=True))
        return [(s.id, e) for e in events]

    def feed(self, sid: str | None = None) -> bytes:
        now = self.clock()
        with self.lock:
            if sid is None:
                items = [i for s in self.cfg.sources for i in self._items(s, now.date())]
                name = self.cfg.feed_name
            else:
                s = self.source(sid)
                items, name = self._items(s, now.date()), s.name
        return build_ics(name, items, now)
