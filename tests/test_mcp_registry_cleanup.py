"""H.13: MCP never offers a TUI-only custom command, and refuses one requested by name with a
structured ``tui_only`` error.

A "TUI-only" command is a registry entry whose template uses ``{title}`` or that sets ``stdin``:
both need the TUI's ``:run`` (``resolve_commands(interactive=True)``). ``is_tui_only`` is the one
predicate the MCP enum filter, the MCP handler and the resolver share, so they cannot drift.

Reach of the ``tui_only`` error: when the tool IS listed (some runnable command exists), the MCP
SDK validates ``command`` against the enum before yanger's handler runs, so a TUI-only name gets
the SDK's generic "Input validation error" instead. ``tui_only`` is what a client gets when the
tool is hidden (only TUI-only commands registered) or the handler is reached directly. Both paths
run nothing; the tests below pin each.
"""

import json
import os

import mcp.types as t
import pytest

from yanger.cache import PersistentCache
from yanger.config.settings import MCPSettings, Settings
from yanger.core.custom_command import (
    ENV_PREFIX,
    MODE_BATCH,
    MODE_PER_VIDEO,
    STDIN_IDS,
    STDIN_URLS,
    CommandSpec,
    is_tui_only,
)
from yanger.mcp_server import YangerMCPServer

VID = "abcdefghijk"  # invented, well-formed 11-char id

# Every TUI-only template touches RAN first, so "nothing ran" is observable.
TUI_ONLY = {
    "t": "touch RAN; echo {title}",
    "s": {"run": "touch RAN; cat", "mode": "batch", "stdin": True},
}


@pytest.fixture
def server_with(tmp_path, monkeypatch):
    """Factory: a server whose registry is exactly ``commands``. Clears ``YANGER_CMD_*`` so a
    developer's environment cannot add entries, and gives the server a cache in tmp_path so a
    resource read never opens the real ~/.cache/yanger."""
    for key in [k for k in os.environ if k.startswith(ENV_PREFIX)]:
        monkeypatch.delenv(key)

    def make(commands) -> YangerMCPServer:
        s = YangerMCPServer()
        s._settings = Settings(mcp=MCPSettings(allow_custom_commands=True), commands=commands)
        s.cache = PersistentCache(cache_dir=tmp_path / "cache")
        return s
    return make


async def _list_tools(server):
    handler = server.server.request_handlers[t.ListToolsRequest]
    return (await handler(t.ListToolsRequest(method="tools/list"))).root.tools


async def _call(server, arguments):
    handler = server.server.request_handlers[t.CallToolRequest]
    res = await handler(t.CallToolRequest(method="tools/call", params=t.CallToolRequestParams(
        name="run_custom_command", arguments=arguments)))
    return res.root


def test_is_tui_only_predicate():
    def spec(template, mode=MODE_PER_VIDEO, stdin=None):
        return CommandSpec(name="x", template=template, mode=mode, stdin=stdin)
    assert not is_tui_only(spec("echo {id}"))
    assert not is_tui_only(spec("echo {ids}", mode=MODE_BATCH))
    assert is_tui_only(spec("echo {title}"))
    assert is_tui_only(spec("cat", mode=MODE_BATCH, stdin=STDIN_URLS))
    assert is_tui_only(spec("cat", mode=MODE_BATCH, stdin=STDIN_IDS))
    # An unrecognised stdin value is kept on the spec; it is still never offered over MCP.
    assert is_tui_only(spec("cat", mode=MODE_BATCH, stdin="bogus"))


async def test_enum_excludes_title_and_stdin_commands(server_with):
    server = server_with({
        "g": "echo {id}",
        "t": "echo {title}",
        "s": {"run": "cat", "mode": "batch", "stdin": True},
        "bad": {"run": "cat", "mode": "batch", "stdin": "bogus"},
    })
    rc = next(x for x in await _list_tools(server) if x.name == "run_custom_command")
    assert rc.inputSchema["properties"]["command"]["enum"] == ["g"]


async def test_tool_hidden_when_only_tui_only_commands(server_with):
    server = server_with(TUI_ONLY)
    assert "run_custom_command" not in [x.name for x in await _list_tools(server)]


@pytest.mark.parametrize("name", ["t", "s"])
async def test_tui_only_command_by_name_returns_structured_error(
        server_with, tmp_path, monkeypatch, name):
    """Tool hidden (registry holds only TUI-only commands), so the SDK has no schema to validate
    against and the request reaches yanger's handler, which refuses with ``tui_only``."""
    monkeypatch.chdir(tmp_path)
    res = await _call(server_with(TUI_ONLY), {"command": name, "video_ids": [VID]})
    payload = json.loads(res.content[0].text)
    assert payload["error"] == "tui_only"
    assert payload["command"] == name
    assert "TUI-only" in payload["message"]
    assert not (tmp_path / "RAN").exists()


async def test_tui_only_refused_before_video_id_validation(
        server_with, tmp_path, monkeypatch):
    """The refusal is a property of the command, so it wins over a bad id."""
    monkeypatch.chdir(tmp_path)
    res = await _call(server_with(TUI_ONLY), {"command": "t", "video_ids": ["bad id; rm"]})
    assert json.loads(res.content[0].text)["error"] == "tui_only"
    assert not (tmp_path / "RAN").exists()


async def test_tui_only_with_confirm_and_elicitation_never_prompts(
        server_with, tmp_path, monkeypatch):
    """The user is never asked to approve something that cannot run."""
    monkeypatch.chdir(tmp_path)
    server = server_with({"tc": {"run": "touch RAN; echo {title}", "confirm": True}})
    asked = []
    monkeypatch.setattr(server, "_elicitation_context", lambda: object())

    async def _ask(ctx, message):
        asked.append(message)
        return None
    monkeypatch.setattr(server, "_ask_to_confirm", _ask)
    res = await _call(server, {"command": "tc", "video_ids": [VID]})
    assert json.loads(res.content[0].text)["error"] == "tui_only"
    assert asked == []
    assert not (tmp_path / "RAN").exists()


async def test_tui_only_name_with_runnable_tool_listed_is_rejected_by_enum(
        server_with, tmp_path, monkeypatch):
    """With a runnable command registered the tool is listed, and the SDK's enum validation
    rejects a TUI-only name before yanger's handler runs. Nothing runs either way."""
    monkeypatch.chdir(tmp_path)
    server = server_with({"g": "touch RAN; echo {id}", **TUI_ONLY})
    res = await _call(server, {"command": "t", "video_ids": [VID]})
    assert res.isError
    assert "Input validation error" in res.content[0].text
    assert not (tmp_path / "RAN").exists()


async def test_handler_direct_call_returns_tui_only_with_runnable_tool_listed(
        server_with, tmp_path, monkeypatch):
    """A client past the SDK's validation (or one whose tool cache predates this change and
    skips it) still reaches the handler's own refusal: defense in depth."""
    monkeypatch.chdir(tmp_path)
    server = server_with({"g": "echo {id}", **TUI_ONLY})
    payload = await server._run_custom_command({"command": "s", "video_ids": [VID]})
    assert payload["error"] == "tui_only"
    assert not (tmp_path / "RAN").exists()


async def _read_commands_resource(server):
    handler = server.server.request_handlers[t.ReadResourceRequest]
    res = await handler(t.ReadResourceRequest(
        method="resources/read", params=t.ReadResourceRequestParams(uri="yanger://commands")))
    return json.loads(res.root.contents[0].text)


async def test_commands_resource_leaves_tui_only_out_like_the_enum(server_with):
    """yanger://commands and the run_custom_command enum name the same commands, so an LLM that
    picks from the resource never picks one the tool cannot run."""
    server = server_with({"g": "echo {id}", **TUI_ONLY})
    out = await _read_commands_resource(server)
    assert [c["name"] for c in out["commands"]] == ["g"]
    rc = next(x for x in await _list_tools(server) if x.name == "run_custom_command")
    assert rc.inputSchema["properties"]["command"]["enum"] == ["g"]


async def test_commands_resource_empty_when_only_tui_only(server_with):
    out = await _read_commands_resource(server_with(TUI_ONLY))
    assert out["commands"] == []


async def test_unknown_command_available_list_leaves_tui_only_out(server_with):
    payload = await server_with({"g": "echo {id}", **TUI_ONLY})._run_custom_command(
        {"command": "nope", "video_ids": [VID]})
    assert payload["error"] == "unknown_command"
    assert payload["available"] == ["g"]


async def test_commands_resource_read_leaves_home_untouched(
        server_with, tmp_path, monkeypatch):
    """Reading yanger://commands here must use the test's own cache, never ~/.cache/yanger."""
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.delenv("YANGER_CACHE_DIR", raising=False)
    await _read_commands_resource(server_with({"g": "echo {id}"}))
    assert list(home.iterdir()) == []
