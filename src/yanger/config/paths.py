"""yanger's three roots, config, cache and state, resolved in one place (roadmap 3.3).

XDG Base Directory locations are preferred: $XDG_CONFIG_HOME/yanger, $XDG_CACHE_HOME/yanger
and $XDG_STATE_HOME/yanger, else ~/.config/yanger, ~/.cache/yanger and ~/.local/state/yanger.
An unset, empty or relative XDG variable is ignored, as the spec requires.

Each root has a legacy location: ~/.config/yanger, ~/.cache/yanger and ~/.yanger. A location
is *in use* when it holds one of yanger's own files for that root (a marker below), not
merely because the folder exists: ~/.cache/yanger can hold only transcript exports. When
only the legacy location is in use, yanger keeps using it; when both are, the XDG one wins.
Either way a note is logged once and kept for notes(). Nothing here creates, moves or
deletes a file. Everything is resolved at call time, so a changed HOME or variable applies.
"""

import logging
import os
from pathlib import Path
from typing import Iterable, List

logger = logging.getLogger(__name__)

_CONFIG_MARKERS = ("config.yaml", "token.json", "client_secret.json", ".env", "keybindings.yaml")
_CACHE_MARKERS = ("cache.db",)
_STATE_MARKERS = ("chrome-profile", "takeout-downloads")

_notes: List[str] = []   # legacy-location notes this process has logged, in order


def _note(text: str) -> None:
    if text not in _notes:
        _notes.append(text)
        logger.warning(text)


def notes() -> List[str]:
    """The legacy-location notes recorded so far in this process."""
    return list(_notes)


def _xdg_base(var: str, default_rel: str) -> Path:
    value = os.environ.get(var, "")
    return Path(value) if os.path.isabs(value) else Path.home() / default_rel


def _in_use(folder: Path, markers: Iterable[str]) -> bool:
    """True if a marker exists, or cannot be checked: an unreadable folder may hold the real
    files, so it must never silently lose to an empty one (Path.exists() hides the error)."""
    for marker in markers:
        try:
            os.stat(folder / marker)
            return True
        except (FileNotFoundError, NotADirectoryError):
            continue
        except OSError as e:
            _note(f"cannot check {folder} for yanger's files ({type(e).__name__}: "
                  f"{e.strerror or e}); treating it as in use")
            return True
    return False


def _resolve(kind: str, preferred: Path, legacy: Path, markers: Iterable[str]) -> Path:
    if preferred.resolve() == legacy.resolve() or not _in_use(legacy, markers):
        return preferred
    if not _in_use(preferred, markers):
        _note(f"{kind} folder: using the existing {legacy}, not the XDG location {preferred}; "
              "yanger never moves files between them")
        return legacy
    _note(f"{kind} folder: both {preferred} and {legacy} hold yanger's files; "
          f"using {preferred}, {legacy} is no longer read")
    return preferred


def config_dir() -> Path:
    """Config, OAuth token and client secret, .env and keybindings.yaml."""
    return _resolve("config", _xdg_base("XDG_CONFIG_HOME", ".config") / "yanger",
                    Path.home() / ".config" / "yanger", _CONFIG_MARKERS)


def cache_root() -> Path:
    """The default cache folder, before $YANGER_CACHE_DIR or cache.directory apply."""
    return _resolve("cache", _xdg_base("XDG_CACHE_HOME", ".cache") / "yanger",
                    Path.home() / ".cache" / "yanger", _CACHE_MARKERS)


def cache_dir() -> Path:
    """Where cache.db lives: $YANGER_CACHE_DIR, else config.yaml's cache.directory (relative
    to home, ``~`` expanded), else cache_root(). PersistentCache and `yanger reset` share it."""
    env_dir = os.environ.get("YANGER_CACHE_DIR")
    if env_dir:
        return Path(env_dir).expanduser()
    from .settings import configured_cache_settings  # lazy: settings imports this module
    configured = configured_cache_settings().directory
    if configured:
        return Path.home() / Path(configured).expanduser()  # an absolute path stays absolute
    return cache_root()


def state_dir() -> Path:
    """`yanger sync`'s Chrome profile and Takeout downloads."""
    return _resolve("state", _xdg_base("XDG_STATE_HOME", ".local/state") / "yanger",
                    Path.home() / ".yanger", _STATE_MARKERS)
