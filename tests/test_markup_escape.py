"""Roadmap 0.14: user, title and caption text reaches toasts, the status bar and modals
literally. Those widgets parse Textual markup, and textual.markup.escape escapes only a '['
before a lowercase letter, '#', '/' or '@', so '[Music]' was read as a style tag and vanished.

Each test asserts what the widget would SHOW: textual.markup.to_content(msg).plain.
"""
import contextlib
from types import SimpleNamespace

import pytest
from textual.app import App
from textual.markup import to_content
from textual.widgets import Static

import yanger.app as appmod
import yanger.core.transcript_fetcher as fetcher_mod
from yanger.app import YouTubeRangerApp
from yanger.core.custom_command import CommandSpec
from yanger.ui.confirmation_modal import ConfirmationModal
from yanger.ui.markup import escape_markup


def shown(markup: str) -> str:
    return to_content(markup).plain


@pytest.fixture(autouse=True)
def _no_command_env(monkeypatch):
    monkeypatch.delenv("YANGER_TRANSCRIPT_COMMAND", raising=False)
    monkeypatch.delenv("YANGER_CMD_TRANSCRIPT", raising=False)


# ----- the helper ----------------------------------------------------------------------

@pytest.mark.parametrize("text", [
    "[Music] intro", "[Verse 1]", "[Errno 2] No such file", "[/]", "[bold]x[/bold]",
    "a\\[b]", "trailing\\", "[@click=app.quit]x", "$x [y]", "[MUSIC][Applause]", "",
])
def test_escape_markup_round_trips(text):
    assert shown(escape_markup(text)) == text


# ----- fakes ---------------------------------------------------------------------------

def _video(vid, title="t"):
    return SimpleNamespace(id=vid, title=title)


def _fake_app(commands=None, selection=None):
    """`self` for handle_run_command / run_custom_command (cf. test_run_command_app.py)."""
    app = SimpleNamespace(
        settings=SimpleNamespace(commands=commands or {},
                                 transcripts=SimpleNamespace(transcript_command="")),
        _transcript_command_override=None, notes=[], pushed=[], ran=[])
    app._notify_status = lambda msg, error=False: app.notes.append(msg)
    app._marked_or_current_videos = lambda: list(selection or [])
    app.suspend = lambda: contextlib.nullcontext()
    app.refresh = lambda: None

    async def _push(modal):
        app.pushed.append(modal)
    app.push_screen = _push
    return app


# ----- :run ----------------------------------------------------------------------------

async def test_unknown_run_name_is_shown_literally():
    app = _fake_app(commands={"dl": "yt-dlp {url}"})
    await YouTubeRangerApp.handle_run_command(app, ["[x]"])
    assert shown(app.notes[-1]).startswith("Unknown command '[x]'. Available: dl")


async def test_run_usage_lists_bracketed_names():
    app = _fake_app(commands={"[m]": "echo {url}"})
    await YouTubeRangerApp.handle_run_command(app, [])
    assert "(available: [m])" in shown(app.notes[-1])


async def test_run_refusal_reason_is_shown_literally(monkeypatch):
    def refuse(*a, **kw):
        raise ValueError("[Music] has no title")
    monkeypatch.setattr(appmod, "resolve_commands", refuse)
    app = _fake_app(commands={"[m]": "echo {url}"}, selection=[_video("a")])
    await YouTubeRangerApp.handle_run_command(app, ["[m]"])
    assert shown(app.notes[-1]) == "Command '[m]': [Music] has no title"


async def test_run_confirm_modal_shows_name_and_template():
    app = _fake_app(commands={"[m]": {"run": "echo [Music] {url}", "confirm": True}},
                    selection=[_video("a")])
    await YouTubeRangerApp.handle_run_command(app, ["[m]"])
    modal = app.pushed[0]
    assert "'[m]'" in shown(modal.message)
    assert shown(modal.details) == "Command: echo [Music] {url}"


async def test_run_custom_command_messages_show_name(monkeypatch):
    spec = CommandSpec(name="[m]", template="echo {url}")
    app = _fake_app()
    monkeypatch.setattr(appmod, "run_command", lambda cmd, stdin=None: 0)
    await YouTubeRangerApp.run_custom_command(app, spec, [_video("a")])
    assert shown(app.notes[-1]) == "'[m]' finished (1 video(s))"

    monkeypatch.setattr(appmod, "run_command", lambda cmd, stdin=None: 1)
    await YouTubeRangerApp.run_custom_command(app, spec, [_video("a")])
    assert shown(app.notes[-1]) == "'[m]': 1 of 1 run(s) exited non-zero"

    def boom(cmd, stdin=None):
        raise OSError("[Errno] gone")
    monkeypatch.setattr(appmod, "run_command", boom)
    await YouTubeRangerApp.run_custom_command(app, spec, [_video("a")])
    assert shown(app.notes[-1]) == "Command '[m]' error: [Errno] gone"


async def test_run_custom_command_refusal_shows_reason(monkeypatch):
    def refuse(*a, **kw):
        raise ValueError("[Music] has no title")
    monkeypatch.setattr(appmod, "resolve_commands", refuse)
    app = _fake_app()
    await YouTubeRangerApp.run_custom_command(app, CommandSpec(name="[m]", template="x"),
                                              [_video("a")])
    assert shown(app.notes[-1]) == "Command '[m]': [Music] has no title"


# ----- other commands ------------------------------------------------------------------

def test_unknown_colon_command_is_shown_literally():
    toasts = []
    app = SimpleNamespace(command_logger=None,
                          notify=lambda msg, **kw: toasts.append(msg))
    YouTubeRangerApp.execute_command(app, ":[Music]")
    assert shown(toasts[-1]) == "Unknown command: [music]"  # parse_command lowercases


def test_set_command_template_is_shown_literally(tmp_path):
    from yanger.config.settings import Settings
    app = SimpleNamespace(config_dir=tmp_path, _transcript_command_override=None,
                          settings=Settings(), notes=[])
    app._notify_status = lambda msg, error=False: app.notes.append(msg)
    YouTubeRangerApp.handle_set_command(app, ["commands.x", "echo [Music] {url}"])
    assert "echo [Music] {url}" in shown(app.notes[-1])


async def test_export_failure_reason_is_shown_literally():
    notes = []
    cache = SimpleNamespace(
        get_transcript=lambda vid: {"fetch_status": "SUCCESS", "transcript_text": b"x",
                                    "transcript_json": "{}"},
        export_transcript=lambda *a, **kw: (False, "[Music] denied"))
    app = SimpleNamespace(
        current_video=SimpleNamespace(id="v", title="t"), _cache=cache,
        settings=SimpleNamespace(transcripts=SimpleNamespace(
            export_directory="/nonexistent", export_txt=True, export_json=True)),
        notify=lambda msg, **kw: notes.append(msg))
    await YouTubeRangerApp.export_transcript(app)
    assert shown(notes[-1]) == "Export failed: [Music] denied"


async def test_transcript_command_error_is_shown_literally(monkeypatch):
    def boom(cmd):
        raise OSError("[Errno] not found")
    monkeypatch.setattr(appmod, "run_transcript_command", boom)
    app = SimpleNamespace(
        current_video=_video("abc"), _transcript_command_override="echo {url}",
        settings=SimpleNamespace(transcripts=SimpleNamespace(transcript_command="")),
        suspend=lambda: contextlib.nullcontext(), refresh=lambda: None, notes=[])
    app._notify_status = lambda msg, error=False: app.notes.append(msg)
    await YouTubeRangerApp.run_transcript_for_current_video(app)
    assert shown(app.notes[-1]) == "Transcript command error: [Errno] not found"


async def test_transcript_fetch_error_and_title_are_shown_literally(monkeypatch):
    monkeypatch.setattr(fetcher_mod, "fetch_and_cache_transcript",
                        lambda f, c, vid: (None, "ERROR: [Music] blocked"))
    toasts = []
    app = SimpleNamespace(
        current_video=_video("abc", "[Music] Song"),
        _cache=SimpleNamespace(get_transcript=lambda vid: None),
        _new_transcript_fetcher=lambda: object(),
        notify=lambda msg, **kw: toasts.append(msg))
    await YouTubeRangerApp.fetch_transcript_for_current_video(app, refetch=True)
    assert [shown(t) for t in toasts] == ["Fetching transcript for: [Music] Song...",
                                          "Transcript error: [Music] blocked"]


# ----- delete modals -------------------------------------------------------------------

def _delete_app(video_title="v", playlist_title="p", special=False):
    column = SimpleNamespace(get_marked_videos=lambda: [], selected_index=0,
                             videos=[_video("a", video_title)])
    app = SimpleNamespace(
        miller_view=SimpleNamespace(video_column=column),
        current_playlist=SimpleNamespace(title=playlist_title, is_special=special),
        current_videos=[], pushed=[], toasts=[])
    app.notify = lambda msg, **kw: app.toasts.append(msg)

    async def _push(modal):
        app.pushed.append(modal)
    app.push_screen = _push
    return app


async def test_delete_video_modal_shows_title():
    app = _delete_app(video_title="[Music] Song")
    await YouTubeRangerApp.handle_delete_videos(app)
    assert shown(app.pushed[0].message) == "Delete '[Music] Song'?"


async def test_delete_playlist_modal_shows_title():
    app = _delete_app(playlist_title="[Music] Mix")
    await YouTubeRangerApp.handle_delete_playlist(app)
    assert shown(app.pushed[0].message) == "Delete playlist '[Music] Mix'?"


async def test_special_playlist_refusal_shows_title():
    app = _delete_app(playlist_title="[Music] Mix", special=True)
    await YouTubeRangerApp.handle_delete_playlist(app)
    assert shown(app.toasts[-1]) == "Cannot delete special playlist '[Music] Mix'"


# ----- the real widget -----------------------------------------------------------------

async def test_confirmation_modal_renders_escaped_details():
    class Host(App):
        pass

    host = Host()
    async with host.run_test() as pilot:
        await host.push_screen(ConfirmationModal(details=escape_markup("Command: [Music]")))
        await pilot.pause()
        details = host.screen.query_one(".modal-details", Static)
        assert str(details.render()) == "Command: [Music]"


async def test_auto_generated_language_suffix_is_shown(monkeypatch):
    """'[auto]' is lowercase, so Textual read it as a tag and toasted 'Transcript fetched (en )'."""
    data = SimpleNamespace(language="en", auto_generated=True)
    monkeypatch.setattr(fetcher_mod, "fetch_and_cache_transcript",
                        lambda f, c, vid: (data, "SUCCESS"))
    toasts = []
    app = SimpleNamespace(
        current_video=_video("abc"), miller_view=None,
        _cache=SimpleNamespace(get_transcript=lambda vid: None),
        _new_transcript_fetcher=lambda: object(),
        notify=lambda msg, **kw: toasts.append(msg))
    await YouTubeRangerApp.fetch_transcript_for_current_video(app, refetch=True)
    assert shown(toasts[-1]) == "Transcript fetched (en [auto])"


def test_cache_expire_shows_playlist_id_literally():
    toasts = []
    app = SimpleNamespace(command_logger=None,
                          _cache=SimpleNamespace(invalidate_playlist=lambda pid: None),
                          notify=lambda msg, **kw: toasts.append(msg))
    YouTubeRangerApp.execute_command(app, ":cache expire [PL]")
    assert shown(toasts[-1]) == "Expired cache for playlist [PL]"
