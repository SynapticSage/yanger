"""Roadmap 3.3: one module resolves yanger's config, cache and state roots.

Every test sandboxes HOME and the XDG variables in tmp_path. A legacy folder counts as
in use only when it holds yanger's own files (a marker), never because it merely exists,
and resolution never creates, moves or deletes anything.
"""
import logging
from pathlib import Path

import pytest
import yaml
from click.testing import CliRunner
from rich.console import Console
from rich.logging import RichHandler

import yanger.cli as cli_mod
import yanger.config.settings as settings_mod
from yanger import auth
from yanger.cache import default_cache_dir
from yanger.cli import cli
from yanger.config import paths
from yanger.config.settings import configured_cache_settings, load_settings, save_user_setting

_REAL_CONFIGURED = configured_cache_settings   # conftest pins it to the defaults


@pytest.fixture
def home(monkeypatch, tmp_path):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.delenv("YANGER_CACHE_DIR", raising=False)
    return home


def _touch(path: Path, data: bytes = b"sentinel") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return path


# ----- (a) defaults, (b) XDG variables ------------------------------------------------

def test_defaults_without_xdg(home):
    assert paths.config_dir() == home / ".config" / "yanger"
    assert paths.cache_root() == home / ".cache" / "yanger"
    assert paths.cache_dir() == home / ".cache" / "yanger"
    assert paths.state_dir() == home / ".local" / "state" / "yanger"
    assert paths.notes() == []


def test_absolute_xdg_vars_are_honoured(home, monkeypatch, tmp_path):
    for var in ("XDG_CONFIG_HOME", "XDG_CACHE_HOME", "XDG_STATE_HOME"):
        monkeypatch.setenv(var, str(tmp_path / var.lower()))
    assert paths.config_dir() == tmp_path / "xdg_config_home" / "yanger"
    assert paths.cache_dir() == tmp_path / "xdg_cache_home" / "yanger"
    assert paths.state_dir() == tmp_path / "xdg_state_home" / "yanger"
    assert paths.notes() == []


@pytest.mark.parametrize("value", ["relative/dir", ""])
def test_relative_or_empty_xdg_var_is_ignored(home, monkeypatch, value):
    monkeypatch.setenv("XDG_CONFIG_HOME", value)
    monkeypatch.setenv("XDG_STATE_HOME", value)
    assert paths.config_dir() == home / ".config" / "yanger"
    assert paths.state_dir() == home / ".local" / "state" / "yanger"


# ----- (c) legacy only, (d) both, (e) never moves -------------------------------------

def test_legacy_state_folder_in_use_keeps_working_and_is_noted(home, caplog):
    sentinel = _touch(home / ".yanger" / "chrome-profile" / "Prefs")
    preferred = home / ".local" / "state" / "yanger"
    with caplog.at_level(logging.WARNING, logger="yanger.config.paths"):
        assert paths.state_dir() == home / ".yanger"
        assert paths.state_dir() == home / ".yanger"      # resolved twice, noted once
    notes = paths.notes()
    assert len(notes) == 1
    assert str(home / ".yanger") in notes[0] and str(preferred) in notes[0]
    assert "move the folder" not in notes[0].lower()   # run.sh cds into ~/.yanger (finding 1)
    assert [r.getMessage() for r in caplog.records] == notes
    assert sentinel.read_bytes() == b"sentinel" and not preferred.exists()


def test_legacy_config_folder_beats_an_unused_xdg_config_home(home, monkeypatch, tmp_path):
    sentinel = _touch(home / ".config" / "yanger" / "config.yaml", b"ui: {}\n")
    xdg = tmp_path / "xdg-config"
    monkeypatch.setenv("XDG_CONFIG_HOME", str(xdg))
    assert paths.config_dir() == home / ".config" / "yanger"
    [note] = paths.notes()
    assert str(home / ".config" / "yanger") in note and str(xdg / "yanger") in note
    assert sentinel.read_bytes() == b"ui: {}\n" and not xdg.exists()


def test_legacy_cache_folder_holding_only_exports_is_not_in_use(home, monkeypatch, tmp_path):
    """transcripts.export_directory defaults to ~/.cache/yanger/transcripts, so that folder
    can exist without yanger's cache in it: it must not capture the cache root."""
    export = _touch(home / ".cache" / "yanger" / "transcripts" / "abc.txt")
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "xdg-cache"))
    assert paths.cache_dir() == tmp_path / "xdg-cache" / "yanger"
    assert paths.notes() == []
    assert export.read_bytes() == b"sentinel"


def test_both_in_use_prefers_xdg_and_says_legacy_is_no_longer_read(home, monkeypatch, tmp_path):
    legacy_db = _touch(home / ".cache" / "yanger" / "cache.db", b"old")
    _touch(tmp_path / "xdg-cache" / "yanger" / "cache.db", b"new")
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "xdg-cache"))
    assert paths.cache_dir() == tmp_path / "xdg-cache" / "yanger"
    [note] = paths.notes()
    assert "no longer read" in note and str(home / ".cache" / "yanger") in note
    assert legacy_db.read_bytes() == b"old"


def test_xdg_var_naming_the_legacy_folder_through_a_symlink_is_not_both(tmp_path, monkeypatch):
    real = tmp_path / "real-home"
    _touch(real / ".config" / "yanger" / "config.yaml", b"ui: {}\n")
    link = tmp_path / "link-home"
    link.symlink_to(real)
    monkeypatch.setenv("HOME", str(link))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(real / ".config"))
    assert paths.config_dir().resolve() == (real / ".config" / "yanger").resolve()
    assert paths.notes() == []


# ----- (f) cache precedence -------------------------------------------------------------

def test_cache_precedence_env_then_config_then_xdg(home, monkeypatch, tmp_path):
    monkeypatch.setattr(settings_mod, "configured_cache_settings", _REAL_CONFIGURED)
    monkeypatch.setattr(settings_mod, "_logged", set())
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "xdg-cache"))
    assert paths.cache_dir() == tmp_path / "xdg-cache" / "yanger" == default_cache_dir()

    _touch(home / ".config" / "yanger" / "config.yaml",
           yaml.safe_dump({"cache": {"directory": "mycache"}}).encode())
    assert paths.cache_dir() == home / "mycache" == default_cache_dir()

    monkeypatch.setenv("YANGER_CACHE_DIR", str(tmp_path / "env-cache"))
    assert paths.cache_dir() == tmp_path / "env-cache" == default_cache_dir()


# ----- (g) consumers agree ----------------------------------------------------------------

def test_every_consumer_uses_xdg_config_home(home, monkeypatch, tmp_path):
    from yanger.app import YouTubeRangerApp

    xdg = tmp_path / "xdg-config"
    monkeypatch.setenv("XDG_CONFIG_HOME", str(xdg))
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "xdg-cache"))
    expected = xdg / "yanger"
    assert auth.config_dir() == expected
    assert auth.resolve_token_file() == expected / "token.json"

    save_user_setting("transcript_command", "echo {id}")
    assert (expected / "config.yaml").exists()
    assert load_settings().transcripts.transcript_command == "echo {id}"
    assert YouTubeRangerApp().config_dir == expected
    assert not (home / ".config").exists()


def test_load_settings_reports_a_paths_note_for_the_tui(home, monkeypatch, tmp_path):
    _touch(home / ".config" / "yanger" / "config.yaml", b"ui: {}\n")
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg-config"))
    warnings = []
    load_settings(warnings=warnings)
    assert any(str(home / ".config" / "yanger") in w for w in warnings)


# ----- (h) reset, (i) sync defaults ------------------------------------------------------

def test_reset_targets_xdg_roots_and_leaves_the_legacy_folders(home, monkeypatch, tmp_path, caplog):
    xdg_cache = tmp_path / "xdg-cache"
    xdg_config = tmp_path / "xdg-config"
    monkeypatch.setenv("XDG_CACHE_HOME", str(xdg_cache))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(xdg_config))
    _touch(xdg_cache / "yanger" / "cache.db")
    _touch(xdg_config / "yanger" / "config.yaml", b"ui: {}\n")
    decoy_db = _touch(home / ".cache" / "yanger" / "cache.db", b"decoy")
    decoy_cfg = _touch(home / ".config" / "yanger" / "config.yaml", b"decoy")

    with caplog.at_level(logging.WARNING, logger="yanger.config.paths"):
        result = CliRunner().invoke(cli, ["reset", "--reset-cache", "--reset-config", "--yes"])
    assert result.exit_code == 0, result.output
    assert not (xdg_cache / "yanger" / "cache.db").exists()
    assert not (xdg_config / "yanger" / "config.yaml").exists()
    assert decoy_db.read_bytes() == b"decoy" and decoy_cfg.read_bytes() == b"decoy"
    logged = [r.getMessage() for r in caplog.records]
    assert any("no longer read" in m and str(home / ".cache" / "yanger") in m for m in logged)
    assert any("no longer read" in m and str(home / ".config" / "yanger") in m for m in logged)


def test_sync_default_dirs_come_from_the_state_dir(home, tmp_path):
    state = home / ".local" / "state" / "yanger"
    assert cli_mod._sync_dirs(None, None) == (state / "chrome-profile",
                                              state / "takeout-downloads")
    _touch(home / ".yanger" / "takeout-downloads" / "old.zip")
    assert cli_mod._sync_dirs(None, None) == (home / ".yanger" / "chrome-profile",
                                              home / ".yanger" / "takeout-downloads")
    assert cli_mod._sync_dirs(str(tmp_path / "p"), str(tmp_path / "d")) == (tmp_path / "p",
                                                                           tmp_path / "d")


# ----- yanger mcp: log lines never reach stdout (the JSON-RPC channel) -----------------

def test_mcp_moves_console_logging_to_stderr(monkeypatch):
    """The cli group logs through a RichHandler on the stdout console; under `yanger mcp`
    a note on stdout would corrupt JSON-RPC."""
    import yanger.mcp_server as mcp_server

    handler = RichHandler(console=cli_mod.console)
    root = logging.getLogger()
    root.addHandler(handler)
    monkeypatch.setattr(mcp_server, "MCP_AVAILABLE", True)
    monkeypatch.setattr(mcp_server, "main",
                        lambda: logging.getLogger("yanger.config.paths").warning("a path note"))
    try:
        result = CliRunner().invoke(cli, ["mcp"])
    finally:
        root.removeHandler(handler)
    assert result.exit_code == 0, result.output
    assert "a path note" not in result.stdout
    assert isinstance(handler.console, Console) and handler.console.stderr


# ----- review fixes ----------------------------------------------------------------------

def test_unreadable_legacy_folder_counts_as_in_use_and_is_noted(home, monkeypatch, tmp_path):
    """A legacy folder yanger cannot look into may hold the real cache: resolution must not
    silently switch to an empty XDG folder (review finding 2)."""
    import os
    if os.geteuid() == 0:
        pytest.skip("root reads through chmod 000")
    legacy = home / ".cache" / "yanger"
    _touch(legacy / "cache.db", b"real")
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "xdg-cache"))
    legacy.chmod(0)
    try:
        assert paths.cache_root() == legacy
    finally:
        legacy.chmod(0o755)
    assert any("cannot check" in n and str(legacy) in n for n in paths.notes())
    assert not (tmp_path / "xdg-cache").exists()


def test_auth_failure_hint_names_the_resolved_config_dir(home, monkeypatch, tmp_path):
    xdg = tmp_path / "xdg-config"
    monkeypatch.setenv("XDG_CONFIG_HOME", str(xdg))
    monkeypatch.setattr(cli_mod, "console", Console(width=1000))

    def missing(self):
        raise FileNotFoundError("no client secret")
    monkeypatch.setattr(cli_mod.YouTubeAuth, "authenticate", missing)
    result = CliRunner().invoke(cli, ["auth"])
    assert result.exit_code == 1
    assert str(xdg / "yanger" / "client_secret.json") in result.output
    assert "~/.config/yanger/client_secret.json" not in result.output


def test_reset_says_when_a_legacy_folder_takes_over(home, monkeypatch, tmp_path):
    """Both locations in use: deleting the XDG markers hands resolution back to the stale
    legacy folder, and reset must say so (review finding 5)."""
    xdg_cache = tmp_path / "xdg-cache"
    xdg_config = tmp_path / "xdg-config"
    monkeypatch.setenv("XDG_CACHE_HOME", str(xdg_cache))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(xdg_config))
    monkeypatch.setattr(cli_mod, "console", Console(width=1000))
    _touch(xdg_cache / "yanger" / "cache.db")
    _touch(xdg_config / "yanger" / "config.yaml", b"ui: {}\n")
    _touch(home / ".cache" / "yanger" / "cache.db", b"old")
    _touch(home / ".config" / "yanger" / "config.yaml", b"old")

    result = CliRunner().invoke(cli, ["reset", "--reset-cache", "--reset-config", "--yes"])
    assert result.exit_code == 0, result.output
    lines = [line for line in result.output.splitlines() if "now reads" in line]
    assert any(str(home / ".cache" / "yanger") in line for line in lines), result.output
    assert any(str(home / ".config" / "yanger") in line for line in lines), result.output


def test_reset_without_a_takeover_prints_no_takeover_line(home, monkeypatch, tmp_path):
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "xdg-cache"))
    monkeypatch.setattr(cli_mod, "console", Console(width=1000))
    _touch(tmp_path / "xdg-cache" / "yanger" / "cache.db")
    result = CliRunner().invoke(cli, ["reset", "--reset-cache", "--yes"])
    assert result.exit_code == 0, result.output
    assert "now reads" not in result.output
