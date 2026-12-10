"""What `:set` may change at runtime: each wired setting, its type, and when it applies.

The keys are dotted paths into `Settings` (`transcripts.proxy.enabled`). A value's type
comes from the dataclass field, so `:set` parses and checks it before anything is stored.

Every `Settings` field is settable. Keys that were removed because nothing read them
(settings.REMOVED_KEYS) are refused by name. Keybindings live in keybindings.yaml, not
here, and `commands.<name>` keeps its own branch in the app.
"""
import os
from dataclasses import fields, is_dataclass
from typing import Any, Dict, List, Optional, Union, get_args, get_origin, get_type_hints
from urllib.parse import urlsplit

from .settings import QUOTA_THRESHOLD_RANGE, REMOVED_KEYS, TTL_DAYS_RANGE

NOW = "applies now"
NEXT_LOAD = "applies the next time the playlist list loads (gR)"
NEXT_START = "takes effect at the next start"
MCP_START = "takes effect when the MCP server next starts"

# key -> when a change takes effect (checked against where each field is read).
SETTABLE: Dict[str, str] = {
    "ui.colorscheme": NOW,
    "ui.confirm_delete": NOW,
    "cache.directory": NEXT_START,
    "cache.ttl_days": NEXT_START,
    "cache.auto_cleanup": NEXT_START,
    "cache.load_on_startup": NEXT_START,
    "cache.show_all_virtual_playlists": NEXT_LOAD,
    "cache.auto_fetch_metadata": NOW,
    "cache.auto_fetch_batch_size": NOW,
    "transcripts.enabled": NOW,
    "transcripts.auto_fetch": NOW,
    "transcripts.export_directory": NOW,
    "transcripts.export_txt": NOW,
    "transcripts.export_json": NOW,
    "transcripts.languages": NOW,
    "transcripts.transcript_command": NOW,
    "transcripts.proxy.enabled": NOW,
    "transcripts.proxy.type": NOW,
    "transcripts.proxy.http_url": NOW,
    "transcripts.proxy.https_url": NOW,
    "transcripts.proxy.webshare_username": NOW,
    "transcripts.proxy.webshare_password": NOW,
    "transcripts.proxy.webshare_locations": NOW,
    "youtube.client_secrets_file": NEXT_START,
    "youtube.token_file": NEXT_START,
    "youtube.quota_warning_threshold": NEXT_START,
    "youtube.quota_critical_threshold": NEXT_START,
    "mcp.allow_custom_commands": MCP_START,
    "transcripts.fetch_gap_min_seconds": MCP_START,
    "transcripts.fetch_gap_max_seconds": MCP_START,
}

ALIASES = {"transcript_command": "transcripts.transcript_command"}
CHOICES = {"transcripts.proxy.type": ("generic", "webshare")}
BOUNDS = {"cache.auto_fetch_batch_size": (1, 50),  # the API takes at most 50 ids a call
          "transcripts.fetch_gap_min_seconds": (0, 3600),
          "transcripts.fetch_gap_max_seconds": (0, 3600),
          "cache.ttl_days": TTL_DAYS_RANGE,
          "youtube.quota_warning_threshold": QUOTA_THRESHOLD_RANGE,
          "youtube.quota_critical_threshold": QUOTA_THRESHOLD_RANGE}
SECRETS = frozenset({"transcripts.proxy.webshare_password"})
URL_KEYS = frozenset({"transcripts.proxy.http_url", "transcripts.proxy.https_url"})

# Environment variables that change a key's effective value, and how.
_FILLS_BLANK = "is used while this is blank"
ENV: Dict[str, tuple] = {
    "transcripts.transcript_command": (("YANGER_TRANSCRIPT_COMMAND",),
                                       "overrides config.yaml from the next start"),
    "mcp.allow_custom_commands": (("YANGER_MCP_ALLOW_CUSTOM_COMMANDS",), "overrides config.yaml"),
    "cache.directory": (("YANGER_CACHE_DIR",), "overrides config.yaml"),
    "transcripts.proxy.http_url": (("YANGER_PROXY_HTTP",), _FILLS_BLANK),
    "transcripts.proxy.https_url": (("YANGER_PROXY_HTTPS", "YANGER_PROXY_URL"), _FILLS_BLANK),
    "transcripts.proxy.webshare_username": (("YANGER_WEBSHARE_USER",), _FILLS_BLANK),
    "transcripts.proxy.webshare_password": (("YANGER_WEBSHARE_PASS",), _FILLS_BLANK),
}

SECTIONS = tuple(sorted({k.rsplit(".", 1)[0] for k in SETTABLE}))
_TRUE = {"true", "on", "yes", "1"}
_FALSE = {"false", "off", "no", "0"}


class SettingError(ValueError):
    """A key or value `:set` refuses; the message says why."""


def resolve_key(raw: str) -> str:
    """The canonical key for `raw`, or SettingError naming why it cannot be set."""
    key = ALIASES.get(raw.strip().lower(), raw.strip().lower())
    if key in SETTABLE:
        return key
    if key in REMOVED_KEYS or key.startswith("keybindings."):
        raise SettingError(f"{key} was removed: nothing in yanger read it")
    raise SettingError(f"unknown setting {raw!r}; sections: {', '.join(SECTIONS)}")


def keys_in(section: str) -> List[str]:
    return [k for k in SETTABLE if k.rsplit(".", 1)[0] == section]


def _owner(settings: Any, key: str):
    *path, name = key.split(".")
    obj = settings
    for part in path:
        obj = getattr(obj, part)
    return obj, name


def get_value(settings: Any, key: str) -> Any:
    owner, name = _owner(settings, key)
    return getattr(owner, name)


def set_value(settings: Any, key: str, value: Any) -> None:
    owner, name = _owner(settings, key)
    setattr(owner, name, value)


def _field_type(settings: Any, key: str):
    owner, name = _owner(settings, key)
    assert is_dataclass(owner) and name in {f.name for f in fields(owner)}, key
    return get_type_hints(type(owner))[name]


def parse_value(settings: Any, key: str, raw: str) -> Any:
    """`raw` converted to the field's type, or SettingError saying what was expected."""
    ftype = _field_type(settings, key)
    optional = get_origin(ftype) is Union and type(None) in get_args(ftype)
    if optional:
        if raw.strip().lower() in ("", "none"):
            return None
        ftype = next(a for a in get_args(ftype) if a is not type(None))
    if ftype is bool:
        word = raw.strip().lower()
        if word in _TRUE or word in _FALSE:
            return word in _TRUE
        raise SettingError(f"{key} takes true or false, not {raw!r}")
    if ftype is int:
        try:
            value = int(raw.strip())
        except ValueError:
            raise SettingError(f"{key} takes a whole number, not {raw!r}") from None
        low, high = BOUNDS.get(key, (None, None))
        if (low is not None and value < low) or (high is not None and value > high):
            raise SettingError(f"{key} must be between {low} and {high}")
        # The status bar tests critical first, so warning >= critical never shows a warning.
        if key == "youtube.quota_warning_threshold" and \
                value >= settings.youtube.quota_critical_threshold:
            raise SettingError(f"{key} must be below quota_critical_threshold "
                               f"({settings.youtube.quota_critical_threshold})")
        if key == "youtube.quota_critical_threshold" and \
                value <= settings.youtube.quota_warning_threshold:
            raise SettingError(f"{key} must be above quota_warning_threshold "
                               f"({settings.youtube.quota_warning_threshold})")
        return value
    if ftype is list:
        return [part for part in raw.replace(",", " ").split() if part]
    if key in CHOICES and raw not in CHOICES[key]:
        raise SettingError(f"{key} takes one of {', '.join(CHOICES[key])}, not {raw!r}")
    return raw


def display(key: str, value: Any) -> str:
    """The value as `:set` shows it: lists joined, secrets and URL passwords masked."""
    if value is None or value == "":
        return "(unset)"
    if key in SECRETS:
        return "********"
    if key in URL_KEYS:
        parts = urlsplit(value)
        if parts.password:
            return value.replace(f":{parts.password}@", ":****@", 1)
    if isinstance(value, list):
        return ", ".join(str(v) for v in value) or "(empty)"
    return str(value)


def env_note(key: str) -> Optional[str]:
    """Which set environment variable changes this key's effective value, if any."""
    names, how = ENV.get(key, ((), ""))
    live = [n for n in names if os.environ.get(n)]
    return f"env {live[0]} is set and {how}" if live else None


def changed_keys(settings: Any) -> List[str]:
    """Keys whose value differs from the built-in default (what bare `:set` lists)."""
    defaults = type(settings)()
    return [k for k in SETTABLE if get_value(settings, k) != get_value(defaults, k)]
