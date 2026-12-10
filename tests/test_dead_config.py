"""Roadmap 1.7: settings nothing read are wired or removed, and a removed key warns.

Wired: ui.confirm_delete (dD), cache.directory / ttl_days / auto_cleanup (every
PersistentCache and `yanger reset`, through cache.py's defaults), and the two quota
thresholds (StatusBar). Removed: the rest, and the whole `keybindings:` section
(key overrides live in keybindings.yaml). Every test sandboxes HOME; none touches the
live cache or the developer's config.
"""
import logging
import sqlite3
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml
from click.testing import CliRunner
from textual.app import App

import yanger.config.settings as settings_mod
from yanger.app import YouTubeRangerApp
from yanger.cache import PersistentCache, default_cache_dir
from yanger.cli import cli
from yanger.config import settable
from yanger.config.settings import (
    REMOVED_KEYS, Settings, configured_cache_settings, load_settings, removed_keys_in,
    save_settings,
)
from yanger.models import Playlist
from yanger.ui.confirmation_modal import ConfirmationModal
from yanger.ui.status_bar import StatusBar

DEFAULT_CONFIG = Path(__file__).parent.parent / "config" / "default_config.yaml"
_REAL_CONFIGURED = configured_cache_settings   # conftest pins it to the defaults


@pytest.fixture(autouse=True)
def home(hermetic_cache_config, monkeypatch, tmp_path):
    """A sandboxed HOME whose config.yaml this module's tests write; the real resolver."""
    monkeypatch.setattr(settings_mod, "configured_cache_settings", _REAL_CONFIGURED)
    monkeypatch.setattr(settings_mod, "_logged", set())
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("YANGER_CACHE_DIR", raising=False)
    return tmp_path


def _user_config(home: Path, data: dict) -> Path:
    config_dir = home / ".config" / "yanger"
    config_dir.mkdir(parents=True, exist_ok=True)
    (config_dir / "config.yaml").write_text(yaml.safe_dump(data))
    return config_dir


def _warnings(caplog):
    return [r for r in caplog.records
            if r.levelno == logging.WARNING and r.name == "yanger.config.settings"]


# ----- the registry: every leaf is settable, nothing is unused ------------------------

def test_every_settings_leaf_is_settable():
    assert not hasattr(settable, "UNUSED")
    assert not hasattr(Settings(), "keybindings")
    for key in REMOVED_KEYS - {"keybindings"}:
        section, name = key.split(".")
        assert not hasattr(getattr(Settings(), section), name), key


# ----- removed keys warn, once, and reach the TUI ----------------------------------

def test_removed_key_in_user_config_warns_once(home, caplog):
    config_dir = _user_config(home, {"ui": {"show_hidden": True},
                                     "keybindings": {"quit": ["q"]},
                                     "transcripts": {"store_in_db": True}})
    notes: list = []
    with caplog.at_level(logging.WARNING):
        load_settings(config_dir=config_dir, warnings=notes)
        load_settings(config_dir=config_dir)        # a second load logs nothing new
    records = _warnings(caplog)
    assert len(records) == 1
    message = records[0].getMessage()
    for key in ("ui.show_hidden", "keybindings", "transcripts.store_in_db"):
        assert key in message
    assert "3 removed setting(s)" in message and "keybindings.yaml" in message
    assert notes == [message]


def test_removed_keys_in_tolerates_odd_sections():
    assert removed_keys_in({"ui": None, "cache": ["x"], "keybindings": None}) == ["keybindings"]
    assert removed_keys_in(None) == []
    assert removed_keys_in({"cache": {"ttl_days": 3, "max_size_mb": 1}}) == ["cache.max_size_mb"]


def test_default_config_has_no_removed_keys(home, caplog):
    data = yaml.safe_load(DEFAULT_CONFIG.read_text())
    assert removed_keys_in(data) == []
    config_dir = _user_config(home, {"ui": {"colorscheme": "nord"}})
    notes: list = []
    with caplog.at_level(logging.WARNING):
        settings = load_settings(config_dir=config_dir, warnings=notes)
    assert notes == [] and _warnings(caplog) == []
    assert settings.cache.directory == "" and settings.cache.ttl_days == 7


def test_set_refuses_removed_key():
    with pytest.raises(settable.SettingError, match="ui.show_hidden was removed"):
        settable.resolve_key("ui.show_hidden")
    with pytest.raises(settable.SettingError, match="unknown setting 'ui.nope'"):
        settable.resolve_key("ui.nope")


# ----- cache.directory / ttl_days / auto_cleanup reach every PersistentCache ---------

def test_cache_dir_from_config(home, monkeypatch):
    _user_config(home, {"cache": {"directory": str(home / "c")}})
    assert default_cache_dir() == home / "c"
    monkeypatch.setenv("YANGER_CACHE_DIR", str(home / "env"))
    assert default_cache_dir() == home / "env"            # the env var wins
    monkeypatch.delenv("YANGER_CACHE_DIR")
    _user_config(home, {"cache": {"directory": "mycache"}})
    assert default_cache_dir() == home / "mycache"        # relative = relative to home
    _user_config(home, {"cache": {"directory": "~/tilde"}})
    assert default_cache_dir() == home / "tilde"


def test_legacy_yanger_cache_dir_is_ignored_and_reported(home, caplog):
    config_dir = _user_config(home, {"cache": {"directory": ".yanger_cache"}})
    with caplog.at_level(logging.WARNING):
        assert default_cache_dir() == home / ".cache" / "yanger"
        assert default_cache_dir() == home / ".cache" / "yanger"
    assert len(_warnings(caplog)) == 1 and ".yanger_cache" in _warnings(caplog)[0].getMessage()
    notes: list = []
    load_settings(config_dir=config_dir, warnings=notes)
    assert len(notes) == 1 and ".yanger_cache" in notes[0]


@pytest.mark.parametrize("cache,bad", [
    ({"ttl_days": "thirty"}, "cache.ttl_days"),
    ({"ttl_days": 0}, "cache.ttl_days"),
    ({"auto_cleanup": "false"}, "cache.auto_cleanup"),
    ({"directory": 5}, "cache.directory"),
])
def test_bad_cache_value_falls_back_and_is_reported(home, cache, bad):
    config_dir = _user_config(home, {"cache": cache})
    resolved = configured_cache_settings()
    assert (resolved.ttl_days, resolved.auto_cleanup, resolved.directory) == (7, True, "")
    notes: list = []
    load_settings(config_dir=config_dir, warnings=notes)
    assert len(notes) == 1 and bad in notes[0]


def _seed_playlist_cached_days_ago(cache_dir: Path, days: int) -> None:
    seed = PersistentCache(cache_dir=cache_dir, ttl_days=365, auto_cleanup=False)
    seed.set_playlists([Playlist(id="PLinvented01", title="Invented")])
    stamp = (datetime.now() - timedelta(days=days)).isoformat()
    with sqlite3.connect(seed.db_path) as conn:
        conn.execute("UPDATE playlists SET cached_at = ?", (stamp,))


def _playlist_count(cache_dir: Path) -> int:
    with sqlite3.connect(cache_dir / "cache.db") as conn:
        return conn.execute("SELECT COUNT(*) FROM playlists").fetchone()[0]


def test_cache_ttl_and_cleanup_from_config(home):
    _user_config(home, {"cache": {"ttl_days": 30, "auto_cleanup": False}})
    cache = PersistentCache(cache_dir=home / "x")
    assert (cache.ttl_days, cache.auto_cleanup) == (30, False)
    assert PersistentCache(cache_dir=home / "x", ttl_days=3).ttl_days == 3   # explicit wins


def test_configured_ttl_decides_what_a_bare_cache_expires(home):
    """A playlist cached 10 days ago survives a bare PersistentCache() under ttl 30 and is
    expired by the default 7, so the TUI, MCP and CLI all follow the configured ttl."""
    _user_config(home, {"cache": {"ttl_days": 30}})
    _seed_playlist_cached_days_ago(default_cache_dir(), 10)
    PersistentCache()
    assert _playlist_count(default_cache_dir()) == 1
    _user_config(home, {"cache": {"ttl_days": 7}})
    PersistentCache()
    assert _playlist_count(default_cache_dir()) == 0


def test_reset_follows_configured_cache_dir(home):
    _user_config(home, {"cache": {"directory": "elsewhere"}})
    PersistentCache()                                     # creates elsewhere/cache.db
    assert (home / "elsewhere" / "cache.db").exists()
    result = CliRunner().invoke(cli, ["reset", "--reset-cache", "--yes"])
    assert result.exit_code == 0, result.output
    assert not (home / "elsewhere").exists()


@pytest.mark.parametrize("directory", [".", "Documents"])
def test_reset_refuses_a_directory_yanger_does_not_own(home, directory):
    """cache.directory is settable, so `reset --yes` must never rmtree HOME or a folder
    with no cache.db in it."""
    (home / "Documents").mkdir()
    (home / "Documents" / "keep.txt").write_text("mine")
    _user_config(home, {"cache": {"directory": directory}})
    result = CliRunner().invoke(cli, ["reset", "--reset-cache", "--yes"])
    assert result.exit_code == 1
    assert "Refusing" in result.output
    assert (home / "Documents" / "keep.txt").read_text() == "mine"


# ----- ui.confirm_delete -----------------------------------------------------------

def _delete_app(confirm: bool):
    video = SimpleNamespace(id="a", title="v")
    column = SimpleNamespace(get_marked_videos=lambda: [], selected_index=0, videos=[video])
    settings = Settings()
    settings.ui.confirm_delete = confirm
    app = SimpleNamespace(
        settings=settings, miller_view=SimpleNamespace(video_column=column),
        current_playlist=SimpleNamespace(title="p", is_special=False),
        current_videos=[video], pushed=[], deleted=[], toasts=[])
    app.notify = lambda msg, **kw: app.toasts.append(msg)

    async def _push(modal):
        app.pushed.append(modal)

    async def _delete(videos):
        app.deleted.append(videos)
    app.push_screen = _push
    app.execute_delete_videos = _delete
    return app, video


async def test_confirm_delete_false_skips_modal():
    app, video = _delete_app(confirm=False)
    await YouTubeRangerApp.handle_delete_videos(app)
    assert app.deleted == [[video]] and app.pushed == []


async def test_confirm_delete_true_asks():
    app, _ = _delete_app(confirm=True)
    await YouTubeRangerApp.handle_delete_videos(app)
    assert app.deleted == [] and isinstance(app.pushed[0], ConfirmationModal)


async def test_playlist_delete_always_asks():
    app, _ = _delete_app(confirm=False)
    await YouTubeRangerApp.handle_delete_playlist(app)
    assert isinstance(app.pushed[0], ConfirmationModal)


# ----- quota thresholds ------------------------------------------------------------

class _BarHost(App):
    def __init__(self, bar: StatusBar):
        super().__init__()
        self.bar = bar

    def compose(self):
        yield self.bar


async def _classes(bar: StatusBar, quota: str) -> set:
    bar.update_status("x", quota)
    return {c for c in bar.right_widget.classes if c.startswith("quota-")}


async def test_status_bar_thresholds():
    bar = StatusBar(warning_threshold=100, critical_threshold=200)
    async with _BarHost(bar).run_test():
        assert await _classes(bar, "9950/10000") == set()             # 50 used
        assert await _classes(bar, "9850/10000") == {"quota-warning"}  # 150 used
        assert await _classes(bar, "9700/10000") == {"quota-critical"}  # 300 used

    default = StatusBar()
    async with _BarHost(default).run_test():
        assert await _classes(default, "2600/10000") == set()             # 74% used
        assert await _classes(default, "2500/10000") == {"quota-warning"}  # 75%
        assert await _classes(default, "1000/10000") == {"quota-critical"}  # 90%


# ----- save_settings writes no removed keys ----------------------------------------

def test_save_settings_writes_no_removed_keys(home):
    save_settings(Settings(), home / "out")
    data = yaml.safe_load((home / "out" / "config.yaml").read_text())
    assert "keybindings" not in data and removed_keys_in(data) == []
