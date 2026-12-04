"""`:set` over every wired setting (config/settable.py + YouTubeRangerApp.handle_set_command).

The registry is checked against the real Settings dataclasses, so a new setting cannot be
added without saying whether `:set` may change it and when that takes effect.
"""
from dataclasses import fields, is_dataclass
from types import SimpleNamespace

import pytest
import yaml

import yanger.app as appmod
from yanger.app import YouTubeRangerApp
from yanger.config import settable
from yanger.config.settings import Settings, save_user_setting
from yanger.ui.command_input import CommandSuggester

ENV_VARS = ("YANGER_TRANSCRIPT_COMMAND", "YANGER_MCP_ALLOW_CUSTOM_COMMANDS", "YANGER_PROXY_HTTP",
            "YANGER_PROXY_HTTPS", "YANGER_PROXY_URL", "YANGER_WEBSHARE_USER",
            "YANGER_WEBSHARE_PASS")


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch):
    for name in ENV_VARS:
        monkeypatch.delenv(name, raising=False)


def _leaf_keys(obj, prefix=""):
    for f in fields(obj):
        value = getattr(obj, f.name)
        if is_dataclass(value):
            yield from _leaf_keys(value, f"{prefix}{f.name}.")
        else:
            yield f"{prefix}{f.name}"


# ----- the registry matches the dataclasses ------------------------------------------

def test_every_setting_is_classified_settable_or_unused():
    leaves = {k for k in _leaf_keys(Settings())
              if not k.startswith("keybindings.") and k != "commands"}
    assert leaves == set(settable.SETTABLE) | settable.UNUSED
    assert not set(settable.SETTABLE) & settable.UNUSED


# ----- keys and values --------------------------------------------------------------

def test_resolve_key_alias_unused_and_unknown():
    assert settable.resolve_key("Transcript_Command") == "transcripts.transcript_command"
    with pytest.raises(settable.SettingError, match="nothing in yanger reads ui.confirm_delete"):
        settable.resolve_key("ui.confirm_delete")
    with pytest.raises(settable.SettingError, match="unknown setting 'ui.nope'; sections: "):
        settable.resolve_key("ui.nope")


@pytest.mark.parametrize("key,raw,expected", [
    ("transcripts.auto_fetch", "on", True),
    ("transcripts.auto_fetch", "False", False),
    ("cache.auto_fetch_batch_size", "25", 25),
    ("transcripts.languages", "en, de fr", ["en", "de", "fr"]),
    ("transcripts.export_directory", "none", None),
    ("transcripts.export_directory", "~/t", "~/t"),
    ("transcripts.proxy.type", "webshare", "webshare"),
])
def test_parse_value_by_field_type(key, raw, expected):
    assert settable.parse_value(Settings(), key, raw) == expected


@pytest.mark.parametrize("key,raw,message", [
    ("transcripts.auto_fetch", "maybe", "takes true or false"),
    ("cache.auto_fetch_batch_size", "x", "takes a whole number"),
    ("cache.auto_fetch_batch_size", "51", "between 1 and 50"),
    ("transcripts.proxy.type", "socks", "takes one of generic, webshare"),
])
def test_parse_value_refuses_bad_input(key, raw, message):
    with pytest.raises(settable.SettingError, match=message):
        settable.parse_value(Settings(), key, raw)


def test_display_masks_secrets():
    assert settable.display("transcripts.proxy.webshare_password", "hunter2") == "********"
    assert (settable.display("transcripts.proxy.https_url", "http://u:pw@h:8080")
            == "http://u:****@h:8080")
    assert settable.display("transcripts.export_directory", None) == "(unset)"


def test_env_note_names_the_variable(monkeypatch):
    assert settable.env_note("transcripts.proxy.https_url") is None
    monkeypatch.setenv("YANGER_PROXY_URL", "http://x")
    assert settable.env_note("transcripts.proxy.https_url") == (
        "env YANGER_PROXY_URL is set and is used while this is blank")


# ----- persistence -------------------------------------------------------------------

def test_save_user_setting_nests_dotted_keys_and_keeps_the_rest(tmp_path):
    (tmp_path / "config.yaml").write_text("transcripts:\n  languages: [en]\nui: {colorscheme: nord}\n")
    save_user_setting("transcripts.proxy.enabled", True, tmp_path)
    data = yaml.safe_load((tmp_path / "config.yaml").read_text())
    assert data == {"transcripts": {"languages": ["en"], "proxy": {"enabled": True}},
                    "ui": {"colorscheme": "nord"}}


def test_save_user_setting_refuses_a_non_mapping_section(tmp_path):
    (tmp_path / "config.yaml").write_text("transcripts: oops\n")
    with pytest.raises(ValueError, match="'transcripts:' is not a mapping"):
        save_user_setting("transcripts.auto_fetch", True, tmp_path)
    assert (tmp_path / "config.yaml").read_text() == "transcripts: oops\n"


# ----- the app handler ---------------------------------------------------------------

def _app(tmp_path):
    app = SimpleNamespace(config_dir=tmp_path, _transcript_command_override=None,
                          settings=Settings(), notes=[], toasts=[], theme="textual-dark",
                          available_themes={"nord": object(), "textual-dark": object()})
    app._notify_status = lambda msg, error=False: app.notes.append((msg, error))
    app.notify = lambda msg, **kw: app.toasts.append(msg)
    app._show_settings = lambda keys, empty="": YouTubeRangerApp._show_settings(app, keys, empty)
    app._check_colorscheme = lambda name: YouTubeRangerApp._check_colorscheme(app, name)
    return app


def _saved(tmp_path):
    path = tmp_path / "config.yaml"
    return yaml.safe_load(path.read_text()) if path.exists() else None


def test_set_applies_saves_and_says_when(tmp_path):
    app = _app(tmp_path)
    YouTubeRangerApp.handle_set_command(app, ["transcripts.auto_fetch", "on"])
    assert app.settings.transcripts.auto_fetch is True
    assert _saved(tmp_path) == {"transcripts": {"auto_fetch": True}}
    assert app.notes[-1] == ("Set transcripts.auto_fetch = True: applies now; "
                             "saved to config.yaml", False)


def test_set_next_start_key_says_so(tmp_path):
    app = _app(tmp_path)
    YouTubeRangerApp.handle_set_command(app, ["cache.load_on_startup", "true"])
    assert "takes effect at the next start" in app.notes[-1][0]


@pytest.mark.parametrize("args,message", [
    (["ui.confirm_delete", "false"], "Not set: nothing in yanger reads ui.confirm_delete"),
    (["transcripts.auto_fetch", "maybe"], "Not set: transcripts.auto_fetch takes true or false"),
    (["ui.colorscheme", "nrod"], "Not set: no theme 'nrod'; available: default, nord"),
])
def test_refused_values_change_nothing(tmp_path, args, message):
    app = _app(tmp_path)
    before = Settings()
    YouTubeRangerApp.handle_set_command(app, args)
    assert app.notes[-1][1] is True and app.notes[-1][0].startswith(message)
    assert app.settings == before and _saved(tmp_path) is None


def test_alias_sets_transcript_command_and_its_session_override(tmp_path):
    app = _app(tmp_path)
    YouTubeRangerApp.handle_set_command(app, ["transcript_command", "t {url}"])
    assert app.settings.transcripts.transcript_command == "t {url}"
    assert app._transcript_command_override == "t {url}"
    assert _saved(tmp_path) == {"transcripts": {"transcript_command": "t {url}"}}


def test_colorscheme_applies_the_theme_now(tmp_path):
    app = _app(tmp_path)
    YouTubeRangerApp.handle_set_command(app, ["ui.colorscheme", "nord"])
    assert app.theme == "nord"
    YouTubeRangerApp.handle_set_command(app, ["ui.colorscheme", "default"])
    assert app.theme == "textual-dark"


def test_env_override_is_named_when_setting(tmp_path, monkeypatch):
    monkeypatch.setenv("YANGER_MCP_ALLOW_CUSTOM_COMMANDS", "1")
    app = _app(tmp_path)
    YouTubeRangerApp.handle_set_command(app, ["mcp.allow_custom_commands", "false"])
    assert app.notes[-1][0].endswith(
        "(but env YANGER_MCP_ALLOW_CUSTOM_COMMANDS is set and overrides config.yaml)")


def test_show_key_section_and_changed(tmp_path):
    app = _app(tmp_path)
    YouTubeRangerApp.handle_set_command(app, [])
    assert app.notes[-1][0].startswith("All settings are at their built-in defaults")

    app.settings.transcripts.proxy.webshare_password = "hunter2"
    YouTubeRangerApp.handle_set_command(app, [])
    assert app.toasts[-1] == "transcripts.proxy.webshare_password = ********"

    YouTubeRangerApp.handle_set_command(app, ["transcripts.auto_fetch?"])
    assert app.toasts[-1] == "transcripts.auto_fetch = False"

    YouTubeRangerApp.handle_set_command(app, ["transcripts.proxy"])
    assert app.toasts[-1].splitlines()[0] == "transcripts.proxy.enabled = False"
    assert len(app.toasts[-1].splitlines()) == len(settable.keys_in("transcripts.proxy"))
    assert _saved(tmp_path) is None  # showing never writes


def test_save_failure_keeps_the_value_in_memory_and_says_so(tmp_path, monkeypatch):
    def _boom(*a, **k):
        raise OSError("disk full")
    monkeypatch.setattr(appmod, "save_user_setting", _boom)
    app = _app(tmp_path)
    YouTubeRangerApp.handle_set_command(app, ["transcripts.auto_fetch", "on"])
    assert app.settings.transcripts.auto_fetch is True
    assert app.notes[-1] == ("Set transcripts.auto_fetch = True in memory (applies now), "
                             "but failed to save: disk full", True)


# ----- Tab completion ------------------------------------------------------------------

async def test_tab_completes_setting_keys():
    s = CommandSuggester()
    assert await s.get_suggestion(":set transcripts.pr") == ":set transcripts.proxy"
    assert await s.get_suggestion(":set transcripts.proxy.e") == ":set transcripts.proxy.enabled"
    assert await s.get_suggestion(":set transcripts.auto_fetch ") is None  # value: no completion


# ----- the real app, headless (Tab in the real Input; toasts render) -------------------

@pytest.fixture
async def real_app(monkeypatch, tmp_path):
    monkeypatch.setenv("HOME", str(tmp_path))  # config and cache land in tmp

    async def _offline(self):
        self.offline_mode = True
        self.api_client = None

    monkeypatch.setattr(YouTubeRangerApp, "setup_authentication", _offline)
    app = YouTubeRangerApp()
    async with app.run_test() as pilot:
        yield app, pilot, tmp_path


async def test_real_app_tab_completes_and_set_applies(real_app):
    app, pilot, home = real_app
    await pilot.press(":")
    await pilot.press(*"set ui.col")
    await pilot.pause()
    await pilot.press("tab")
    assert app.command_input.input_widget.value == ":set ui.colorscheme"
    await pilot.press(*" nord", "enter")
    await pilot.pause()
    assert app.theme == "nord" and app.settings.ui.colorscheme == "nord"
    saved = yaml.safe_load((home / ".config" / "yanger" / "config.yaml").read_text())
    assert saved["ui"]["colorscheme"] == "nord"

    app.handle_set_command(["transcripts"])  # a multi-line toast with '[' in no value
    await pilot.pause()
    assert any("transcripts.languages = en" in n.message for n in app._notifications)
