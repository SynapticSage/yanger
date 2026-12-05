"""Headline slice 1b: the `:run` TUI wiring (app.py).

Full key-driven testing needs a Textual pilot (Tier-1 #2, not yet present), so we drive the
real coroutines against a lightweight fake `self` — the methods only touch a small, mockable
surface (settings, selection, notify, suspend, push_screen). This covers the decision logic:
registry resolution, marked-else-current, the large-selection confirm gate, and failure
reporting.
"""

import contextlib
import os
from types import SimpleNamespace

import pytest
import yaml

import yanger.app as appmod
from yanger.app import YouTubeRangerApp, RUN_CONFIRM_THRESHOLD
from yanger.ui.command_input import parse_command
from yanger.core.custom_command import CommandSpec, MODE_BATCH


def _video(vid):
    return SimpleNamespace(id=vid)


@pytest.fixture(autouse=True)
def _no_transcript_env(monkeypatch):
    """An exported transcript hook would add a `transcript` command to every registry (H.6)."""
    monkeypatch.delenv("YANGER_TRANSCRIPT_COMMAND", raising=False)
    monkeypatch.delenv("YANGER_CMD_TRANSCRIPT", raising=False)


def _fake_app(commands=None, selection=None, transcript_command="", override=None):
    """Fake `self` exposing only what handle_run_command / run_custom_command read."""
    app = SimpleNamespace()
    app.settings = SimpleNamespace(
        commands=commands or {},
        transcripts=SimpleNamespace(transcript_command=transcript_command),
    )
    app._transcript_command_override = override
    app.notes = []                                   # (msg, error)
    app._notify_status = lambda msg, error=False: app.notes.append((msg, error))
    app._marked_or_current_videos = lambda: list(selection or [])
    app.ran = []                                     # (spec, videos) actually run
    async def _run(spec, videos):
        app.ran.append((spec, list(videos)))
    app.run_custom_command = _run
    app.pushed = []                                  # modals pushed for confirm
    async def _push(modal):
        app.pushed.append(modal)
    app.push_screen = _push
    return app


# ----- handle_run_command decision branches ------------------------------------

async def test_no_commands_configured_notifies(monkeypatch):
    monkeypatch.delenv("YANGER_CMD_X", raising=False)
    app = _fake_app(commands={})
    await YouTubeRangerApp.handle_run_command(app, ["dl"])
    assert app.notes and "No custom commands configured" in app.notes[-1][0]
    assert app.notes[-1][1] is True


async def test_empty_args_shows_available():
    app = _fake_app(commands={"dl": "yt-dlp {url}"})
    await YouTubeRangerApp.handle_run_command(app, [])
    msg, err = app.notes[-1]
    assert "Usage: :run <name>" in msg and "dl" in msg and err is True


async def test_unknown_name_shows_available():
    app = _fake_app(commands={"dl": "yt-dlp {url}"})
    await YouTubeRangerApp.handle_run_command(app, ["nope"])
    assert "Unknown command 'nope'" in app.notes[-1][0]


async def test_no_video_selected():
    app = _fake_app(commands={"dl": "yt-dlp {url}"}, selection=[])
    await YouTubeRangerApp.handle_run_command(app, ["dl"])
    assert app.notes[-1][0] == "No video selected"


async def test_small_selection_runs_without_confirm():
    app = _fake_app(commands={"dl": "yt-dlp {url}"}, selection=[_video("a")])
    await YouTubeRangerApp.handle_run_command(app, ["dl"])
    assert len(app.ran) == 1
    spec, videos = app.ran[0]
    assert spec.name == "dl" and [v.id for v in videos] == ["a"]
    assert app.pushed == []


async def test_large_selection_confirms_before_running():
    sel = [_video(str(i)) for i in range(RUN_CONFIRM_THRESHOLD + 1)]
    app = _fake_app(commands={"dl": "yt-dlp {url}"}, selection=sel)
    await YouTubeRangerApp.handle_run_command(app, ["dl"])
    assert app.ran == []                      # not run yet — awaiting confirm
    assert len(app.pushed) == 1               # modal shown
    assert app.pushed[0].action == "run_custom_command"
    assert app._pending_run_spec.name == "dl"
    assert len(app._pending_run_videos) == RUN_CONFIRM_THRESHOLD + 1


async def test_name_is_case_insensitive():
    app = _fake_app(commands={"dl": "yt-dlp {url}"}, selection=[_video("a")])
    await YouTubeRangerApp.handle_run_command(app, ["DL"])
    assert len(app.ran) == 1 and app.ran[0][0].name == "dl"


async def test_confirm_true_command_prompts_even_for_one_video():
    """slice 2: a `confirm: true` command shows the modal even below the size threshold."""
    app = _fake_app(commands={"rm": {"run": "rm {url}", "confirm": True}}, selection=[_video("a")])
    await YouTubeRangerApp.handle_run_command(app, ["rm"])
    assert app.ran == []               # not run directly
    assert len(app.pushed) == 1        # confirmed despite a single video
    assert app._pending_run_spec.confirm is True


# ----- run_custom_command execution + reporting --------------------------------

def _runner_app(exit_codes):
    """Fake self for run_custom_command; suspend()/refresh are no-ops."""
    app = SimpleNamespace()
    app.notes = []
    app._notify_status = lambda msg, error=False: app.notes.append((msg, error))
    app.suspend = lambda: contextlib.nullcontext()
    app.refresh = lambda: None
    return app


async def test_run_custom_command_all_success(monkeypatch):
    monkeypatch.setattr(appmod, "run_command", lambda cmd, stdin=None: 0)
    app = _runner_app([0, 0])
    spec = CommandSpec(name="dl", template="yt-dlp {url}")
    await YouTubeRangerApp.run_custom_command(app, spec, [_video("a"), _video("b")])
    assert "finished (2 video(s))" in app.notes[-1][0] and app.notes[-1][1] is False


async def test_run_custom_command_reports_failures(monkeypatch):
    monkeypatch.setattr(appmod, "run_command", lambda cmd, stdin=None: 1)
    app = _runner_app([1])
    spec = CommandSpec(name="dl", template="yt-dlp {url}")
    await YouTubeRangerApp.run_custom_command(app, spec, [_video("a")])
    assert "1 of 1 run(s) exited non-zero" in app.notes[-1][0] and app.notes[-1][1] is True


async def test_run_custom_command_batch_is_single_invocation(monkeypatch):
    """slice 2: a batch command runs ONCE over the whole selection (not per-video)."""
    seen = []
    monkeypatch.setattr(appmod, "run_command", lambda cmd, stdin=None: seen.append(cmd) or 0)
    app = _runner_app([0])
    spec = CommandSpec(name="dlall", template="yt-dlp {urls}", mode=MODE_BATCH)
    await YouTubeRangerApp.run_custom_command(app, spec, [_video("a"), _video("b")])
    assert len(seen) == 1
    assert "watch?v=a" in seen[0] and "watch?v=b" in seen[0]


async def test_run_custom_command_builds_quoted_command(monkeypatch):
    seen = []
    monkeypatch.setattr(appmod, "run_command", lambda cmd, stdin=None: seen.append(cmd) or 0)
    app = _runner_app([0])
    spec = CommandSpec(name="dl", template="yt-dlp {url}")
    await YouTubeRangerApp.run_custom_command(app, spec, [_video("abc123")])
    assert "https://www.youtube.com/watch?v=abc123" in seen[0]


# ----- H.7 batch stdin + H.8 {title} -------------------------------------------

def _titled(vid, title):
    return SimpleNamespace(id=vid, title=title)


async def test_batch_stdin_run_receives_newline_joined_urls(monkeypatch):
    seen = []
    monkeypatch.setattr(appmod, "run_command", lambda cmd, stdin=None: seen.append((cmd, stdin)) or 0)
    app = _runner_app([0])
    spec = CommandSpec(name="s", template="cat", mode=MODE_BATCH, stdin="urls")
    await YouTubeRangerApp.run_custom_command(app, spec, [_video("a"), _video("b")])
    assert seen == [("cat", "https://www.youtube.com/watch?v=a\nhttps://www.youtube.com/watch?v=b\n")]


async def test_per_video_title_run_quotes_sanitized_title(monkeypatch):
    seen = []
    monkeypatch.setattr(appmod, "run_command", lambda cmd, stdin=None: seen.append((cmd, stdin)) or 0)
    app = _runner_app([0])
    spec = CommandSpec(name="t", template="echo {title}")
    await YouTubeRangerApp.run_custom_command(app, spec, [_titled("a", "My Video")])
    assert seen == [("echo My_Video", None)]


async def test_empty_title_refuses_before_suspend(monkeypatch):
    seen = []
    monkeypatch.setattr(appmod, "run_command", lambda cmd, stdin=None: seen.append(cmd) or 0)
    app = _runner_app([0])
    entered = []
    app.suspend = lambda: entered.append(True) or contextlib.nullcontext()
    spec = CommandSpec(name="t", template="echo {title}")
    await YouTubeRangerApp.run_custom_command(app, spec, [_titled("ok", "x"), _titled("empty123", "")])
    assert seen == [] and entered == []
    msg, err = app.notes[-1]
    assert err is True and "empty123" in msg and "'t'" in msg


async def test_title_refusal_surfaces_before_confirm_modal():
    """Plan finding 2: a doomed run is refused BEFORE the user is asked to confirm it."""
    app = _fake_app(commands={"t": {"run": "echo {title}", "confirm": True}},
                    selection=[_titled("empty123", "")])
    await YouTubeRangerApp.handle_run_command(app, ["t"])
    assert app.pushed == [] and app.ran == []
    assert "empty123" in app.notes[-1][0] and app.notes[-1][1] is True


# ----- H.6: `:run transcript` runs the template `:transcript` resolves ----------

async def test_run_transcript_uses_yaml_transcript_command():
    app = _fake_app(transcript_command="t {url}", selection=[_video("a")])
    await YouTubeRangerApp.handle_run_command(app, ["transcript"])
    assert len(app.ran) == 1
    spec, _ = app.ran[0]
    assert spec.name == "transcript" and spec.template == "t {url}"


async def test_run_transcript_runtime_override_beats_yaml_and_is_listed():
    app = _fake_app(transcript_command="yaml {url}", override="set {url}",
                    commands={"dl": "yt-dlp {url}"}, selection=[_video("a")])
    await YouTubeRangerApp.handle_run_command(app, [])
    assert "dl, transcript" in app.notes[-1][0]
    await YouTubeRangerApp.handle_run_command(app, ["transcript"])
    assert app.ran[0][0].template == "set {url}"


async def test_run_transcript_explicit_command_keeps_its_confirm_gate():
    app = _fake_app(transcript_command="t {url}", selection=[_video("a")],
                    commands={"transcript": {"run": "mine {url}", "confirm": True}})
    await YouTubeRangerApp.handle_run_command(app, ["transcript"])
    assert app.ran == [] and len(app.pushed) == 1
    assert app._pending_run_spec.template == "mine {url}"


async def test_transcript_mismatch_warns_only_on_run_transcript(caplog):
    app = _fake_app(transcript_command="t {url}", selection=[_video("a")],
                    commands={"transcript": "mine {url}", "dl": "yt-dlp {url}"})
    with caplog.at_level("WARNING"):
        await YouTubeRangerApp.handle_run_command(app, ["dl"])
    assert caplog.text == ""
    with caplog.at_level("WARNING"):
        await YouTubeRangerApp.handle_run_command(app, ["transcript"])
    assert "mine {url}" in caplog.text and "t {url}" in caplog.text
    assert app.ran[-1][0].template == "mine {url}"



# ----- `:transcript` with nothing configured falls back to the built-in fetch ----

def _transcript_app(transcript_command="", override=None):
    app = _fake_app(transcript_command=transcript_command, override=override)
    app.current_video = SimpleNamespace(id="dQw4w9WgXcQ", title="t")
    app.fetched = []
    async def _fetch():
        app.fetched.append(app.current_video.id)
    app.fetch_transcripts_for_selection = _fetch   # g t: marked videos, else the current one
    app.suspend = contextlib.nullcontext
    app.refresh = lambda: None
    return app


async def test_transcript_unset_uses_builtin_fetch_and_says_so(monkeypatch):
    ran = []
    monkeypatch.setattr(appmod, "run_transcript_command", lambda cmd: ran.append(cmd) or 0)
    app = _transcript_app()
    await YouTubeRangerApp.run_transcript_for_current_video(app)
    assert app.fetched == ["dQw4w9WgXcQ"] and ran == []
    msg, error = app.notes[0]
    assert "built-in fetch" in msg and ":set transcript_command" in msg and error is False


async def test_transcript_configured_runs_it_not_builtin(monkeypatch):
    ran = []
    monkeypatch.setattr(appmod, "run_transcript_command", lambda cmd: ran.append(cmd) or 0)
    app = _transcript_app(transcript_command="echo {id}")
    await YouTubeRangerApp.run_transcript_for_current_video(app)
    assert app.fetched == [] and ran == ["echo dQw4w9WgXcQ"]
    assert app.notes[-1] == ("Transcript command finished", False)

# ----- H.9: `:set commands.<name> <template>` -----------------------------------

def _set_app(tmp_path, commands=None):
    app = SimpleNamespace(config_dir=tmp_path, _transcript_command_override=None)
    app.settings = SimpleNamespace(commands=dict(commands or {}),
                                   transcripts=SimpleNamespace(transcript_command=""))
    app.notes = []
    app._notify_status = lambda msg, error=False: app.notes.append((msg, error))
    return app


def _no_cmd_env(monkeypatch):
    for k in [k for k in os.environ if k.startswith("YANGER_CMD_")]:
        monkeypatch.delenv(k)


def test_set_command_persists_and_is_usable_now(tmp_path, monkeypatch):
    _no_cmd_env(monkeypatch)
    app = _set_app(tmp_path)
    YouTubeRangerApp.handle_set_command(app, ["commands.DL", "yt-dlp {url}"])
    assert app.settings.commands["dl"] == "yt-dlp {url}"
    assert yaml.safe_load((tmp_path / "config.yaml").read_text())["commands"] == {"dl": "yt-dlp {url}"}
    msg, err = app.notes[-1]
    assert err is False and "commands.dl" in msg and "yt-dlp {url}" in msg and "persisted" in msg
    assert "shadowed" not in msg


def test_set_command_quoted_template_round_trips_exactly(tmp_path, monkeypatch):
    """Wrapping the whole template in double quotes keeps its inner single quotes."""
    _no_cmd_env(monkeypatch)
    template = "yt-dlp -o {title}'.%(ext)s' {url}"
    _, args = parse_command(f':set commands.dl "{template}"')
    app = _set_app(tmp_path)
    YouTubeRangerApp.handle_set_command(app, args)
    assert app.settings.commands["dl"] == template
    assert yaml.safe_load((tmp_path / "config.yaml").read_text())["commands"]["dl"] == template


def test_set_command_notes_env_shadow(tmp_path, monkeypatch):
    _no_cmd_env(monkeypatch)
    monkeypatch.setenv("YANGER_CMD_Dl", "env {url}")
    app = _set_app(tmp_path)
    YouTubeRangerApp.handle_set_command(app, ["commands.dl", "yt-dlp {url}"])
    assert "shadowed this session by YANGER_CMD_Dl" in app.notes[-1][0]


@pytest.mark.parametrize("args", [["commands.", "x {url}"], ["commands.dl", "   "]])
def test_set_command_refuses_empty_name_or_template(tmp_path, args):
    app = _set_app(tmp_path)
    YouTubeRangerApp.handle_set_command(app, args)
    assert app.notes[-1][1] is True
    assert app.settings.commands == {} and not (tmp_path / "config.yaml").exists()


def test_set_command_refuses_long_form_entry(tmp_path):
    long_form = {"run": "rm {url}", "confirm": True}
    app = _set_app(tmp_path, commands={"wipe": long_form})
    YouTubeRangerApp.handle_set_command(app, ["commands.wipe", "echo {url}"])
    msg, err = app.notes[-1]
    assert err is True and "config.yaml" in msg
    assert app.settings.commands["wipe"] == long_form and not (tmp_path / "config.yaml").exists()


def test_set_command_message_with_markup_brackets_renders(tmp_path, monkeypatch):
    """A template like tr '[/]' must not crash the markup-parsing status bar or toast."""
    from textual.markup import to_content
    _no_cmd_env(monkeypatch)
    template = "tr '[/]' _ {url}"
    _, args = parse_command(f':set commands.fix "{template}"')
    app = _set_app(tmp_path)
    YouTubeRangerApp.handle_set_command(app, args)
    msg, err = app.notes[-1]
    assert err is False and template in to_content(msg).plain


def test_set_command_name_with_markup_brackets_renders(tmp_path, monkeypatch):
    from textual.markup import to_content
    _no_cmd_env(monkeypatch)
    app = _set_app(tmp_path)
    YouTubeRangerApp.handle_set_command(app, ["commands.[/]", "echo {url}"])
    assert "[/]" in to_content(app.notes[-1][0]).plain


def test_set_command_on_disk_refusal_leaves_memory_unchanged(tmp_path, monkeypatch):
    """config.yaml gained a long-form entry mid-session: refused, and memory is not replaced."""
    _no_cmd_env(monkeypatch)
    (tmp_path / "config.yaml").write_text(
        yaml.safe_dump({"commands": {"dl": {"run": "yt-dlp {url}", "confirm": True}}})
    )
    app = _set_app(tmp_path, commands={"dl": "old {url}"})
    YouTubeRangerApp.handle_set_command(app, ["commands.dl", "new {url}"])
    msg, err = app.notes[-1]
    assert err is True and "long-form" in msg and "Set in memory" not in msg
    assert app.settings.commands["dl"] == "old {url}"


def test_set_command_persist_failure_reports(tmp_path, monkeypatch):
    def _boom(*a, **k):
        raise OSError("disk full")
    monkeypatch.setattr(appmod, "save_user_setting", _boom)
    app = _set_app(tmp_path)
    YouTubeRangerApp.handle_set_command(app, ["commands.dl", "yt-dlp {url}"])
    msg, err = app.notes[-1]
    assert err is True and "Set in memory, but failed to persist" in msg and "disk full" in msg
    assert app.settings.commands["dl"] == "yt-dlp {url}"


# ----- on_confirmation_result routing (confirm -> run) --------------------------

def test_confirm_result_runs_pending_command():
    app = SimpleNamespace()
    calls = []
    app.call_later = lambda fn, *a: calls.append((fn, a))
    app.notify = lambda *a, **k: None
    runner = object()
    app.run_custom_command = runner
    spec = CommandSpec(name="dl", template="yt-dlp {url}")
    videos = [_video("a")]
    app._pending_run_spec = spec
    app._pending_run_videos = videos

    msg = SimpleNamespace(confirmed=True, action="run_custom_command")
    YouTubeRangerApp.on_confirmation_result(app, msg)

    assert calls == [(runner, (spec, videos))]
    assert app._pending_run_spec is None and app._pending_run_videos is None


def test_cancelled_result_does_not_run():
    app = SimpleNamespace()
    calls = []
    app.call_later = lambda fn, *a: calls.append((fn, a))
    app.notify = lambda *a, **k: None
    app._pending_run_spec = CommandSpec(name="dl", template="x")
    app._pending_run_videos = [_video("a")]

    msg = SimpleNamespace(confirmed=False, action="run_custom_command")
    YouTubeRangerApp.on_confirmation_result(app, msg)

    assert calls == []  # cancelled -> nothing runs


# ----- _marked_or_current_videos ------------------------------------------------

def _selection_app(marked, selected_index=0, videos=None):
    vc = SimpleNamespace(
        get_marked_videos=lambda: marked,
        selected_index=selected_index,
        videos=videos if videos is not None else [],
    )
    return SimpleNamespace(miller_view=SimpleNamespace(video_column=vc))


def test_marked_wins_when_present():
    app = _selection_app(marked=[_video("m1"), _video("m2")], videos=[_video("cur")])
    result = YouTubeRangerApp._marked_or_current_videos(app)
    assert [v.id for v in result] == ["m1", "m2"]


def test_falls_back_to_current_when_none_marked():
    app = _selection_app(marked=[], selected_index=1, videos=[_video("a"), _video("b")])
    result = YouTubeRangerApp._marked_or_current_videos(app)
    assert [v.id for v in result] == ["b"]


def test_empty_when_no_miller_view():
    app = SimpleNamespace(miller_view=None)
    assert YouTubeRangerApp._marked_or_current_videos(app) == []
