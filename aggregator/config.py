"""Read config.toml. Everything personal (addresses, IDs, passwords) lives there,
never in the code; config.example.toml shows every setting."""

from __future__ import annotations

import re
import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from zoneinfo import ZoneInfo

from .model import PRIVACY_LEVELS

TYPES = ("ews", "graph", "caldav", "ics")
DEFAULT_EVERY = {"ews": 5, "graph": 15, "caldav": 15, "ics": 15}
PLACEHOLDERS = {"", "change-me", "put-password-here"}


class ConfigError(Exception):
    pass


@dataclass
class Source:
    id: str
    name: str
    type: str
    privacy: str = "titles"
    prefix: str = ""
    every_minutes: int = 15
    options: dict = field(default_factory=dict)   # type-specific settings


@dataclass
class Config:
    timezone: ZoneInfo
    days_back: int
    days_ahead: int
    feed_name: str
    public_url: str
    reminders: bool
    busy_label: str
    private_label: str
    sources: list[Source]
    status_password: str = ""
    status_hosts: list[str] = field(default_factory=list)
    signin_allowed_hosts: list[str] = field(default_factory=list)
    locale: str = "en-US"
    browser_sandbox: bool = True


def _str_list(g: dict, key: str) -> list[str]:
    value = g.get(key, [])
    if not isinstance(value, list) or not all(isinstance(v, str) for v in value):
        raise ConfigError(f"[general] {key} must be a list of texts, e.g. [\"example.org\"]")
    return [v.strip().lower() for v in value if v.strip()]


def load(path: Path) -> Config:
    try:
        raw = tomllib.loads(path.read_text())
    except FileNotFoundError:
        raise ConfigError(f"{path.name} is missing (copy config.example.toml)") from None
    except PermissionError:
        raise ConfigError(f"{path.name} cannot be read by the container") from None
    except tomllib.TOMLDecodeError as e:
        raise ConfigError(f"{path.name}: {e}") from None
    g = raw.get("general", {})
    password = str(g.get("status_password", ""))
    if password.strip().lower() in PLACEHOLDERS:
        raise ConfigError("[general] status_password is missing: set a password for the status page")
    if len(password) < 8:
        raise ConfigError("[general] status_password must have at least 8 characters")
    sources, seen = [], set()
    for i, s in enumerate(raw.get("source", []), 1):
        sid = s.get("id", "")
        where = f"source #{i} ({sid or 'no id'})"
        if not re.fullmatch(r"[a-z0-9][a-z0-9-]*", sid):
            raise ConfigError(f"{where}: id must be lower-case letters, digits or '-'")
        if sid in seen or sid == "all":
            raise ConfigError(f"{where}: id '{sid}' is used twice or reserved")
        seen.add(sid)
        if s.get("type") not in TYPES:
            raise ConfigError(f"{where}: type must be one of {', '.join(TYPES)}")
        if s.get("privacy", "titles") not in PRIVACY_LEVELS:
            raise ConfigError(f"{where}: privacy must be one of {', '.join(PRIVACY_LEVELS)}")
        need = {"ews": ["owa_url"], "graph": ["tenant_id", "client_id"],
                "caldav": ["url", "username", "password"], "ics": ["url"]}[s["type"]]
        missing = [k for k in need if str(s.get(k, "")).strip().lower() in PLACEHOLDERS]
        if missing:
            raise ConfigError(f"{where}: missing {', '.join(missing)}")
        common = {"id", "name", "type", "privacy", "prefix", "every_minutes"}
        sources.append(Source(
            id=sid, name=s.get("name", sid), type=s["type"], privacy=s.get("privacy", "titles"),
            prefix=s.get("prefix", ""), every_minutes=int(s.get("every_minutes",
                                                              DEFAULT_EVERY[s["type"]])),
            options={k: v for k, v in s.items() if k not in common}))
    if not sources:
        raise ConfigError("no [[source]] in config.toml")
    return Config(
        timezone=ZoneInfo(g.get("timezone", "Europe/Berlin")),
        days_back=int(g.get("days_back", 7)), days_ahead=int(g.get("days_ahead", 42)),
        feed_name=g.get("feed_name", "Calendar"), public_url=g.get("public_url", "").rstrip("/"),
        reminders=bool(g.get("sign_in_reminders", True)),
        busy_label=g.get("busy_label", "Busy"), private_label=g.get("private_label", "Private"),
        sources=sources, status_password=password,
        status_hosts=_str_list(g, "status_hosts"),
        signin_allowed_hosts=_str_list(g, "signin_allowed_hosts"),
        locale=g.get("locale", "en-US"), browser_sandbox=bool(g.get("browser_sandbox", True)))
