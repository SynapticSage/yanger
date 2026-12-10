"""ROADMAP 0.16 and 0.15: the `backend: auto` order, and subprocesses under `yanger mcp` stdin.

0.16: ``backend=auto`` runs local Fabric when it is installed and uses MCP sampling (the
connected client's own model) only when Fabric is missing (ruled 2026-12-10).

0.15: under ``yanger mcp`` fd 0 is the JSON-RPC stream, so ``yt-dlp -J`` and ``fabric --list``
must not inherit it. The stdin tests put a pipe holding fake protocol bytes on fd 0 and run a
stand-in binary that reads stdin, as 2.6 does in test_mcp_custom_command.py.
"""

import os
import stat
from contextlib import contextmanager
from unittest.mock import patch, MagicMock

from mcp.shared.memory import create_connected_server_and_client_session

from yanger.core.transcript_fetcher import fetch_via_ytdlp
from yanger.mcp_server import YangerMCPServer

from test_mcp_sampling import Recorder, VID1, _call, _fabric, _server, patterns  # noqa: F401

PROTOCOL = b'{"jsonrpc":"2.0"}\n'


# ---- 0.16: auto prefers local Fabric ----------------------------------------------------------

async def test_auto_prefers_local_fabric_when_installed_even_with_sampling_client(tmp_path, patterns):
    cb = Recorder()
    with _fabric(True), patch("subprocess.run") as run:
        run.return_value = MagicMock(returncode=0, stdout="# Local", stderr="")
        out = await _call(_server(tmp_path), cb, "fabric_analyze",
                          {"video_id": VID1, "pattern": "extract_wisdom"})
    assert out["backend"] == "fabric"
    assert out["result"] == "# Local"
    assert cb.calls == []


async def test_auto_uses_sampling_when_fabric_missing(tmp_path, patterns):
    cb = Recorder()
    with _fabric(False):
        out = await _call(_server(tmp_path), cb, "fabric_analyze",
                          {"video_id": VID1, "pattern": "extract_wisdom"})
    assert out["backend"] == "sampling"
    assert len(cb.calls) == 1


async def test_auto_batch_prefers_local_fabric(tmp_path, patterns):
    cb = Recorder()
    with _fabric(True), patch("subprocess.run") as run:
        run.return_value = MagicMock(returncode=0, stdout="# Local", stderr="")
        out = await _call(_server(tmp_path), cb, "fabric_analyze_batch",
                          {"pattern": "extract_wisdom", "video_ids": [VID1]})
    assert out["backend"] == "fabric"
    assert out["successful_count"] == 1
    assert cb.calls == []


async def test_auto_fabric_failure_does_not_fall_back_to_sampling(tmp_path, patterns):
    """Under auto, a Fabric run that fails reports Fabric's error; the client's model is not tried."""
    cb = Recorder()
    with _fabric(True), patch("subprocess.run") as run:
        run.return_value = MagicMock(returncode=1, stdout="", stderr="boom")
        out = await _call(_server(tmp_path), cb, "fabric_analyze",
                          {"video_id": VID1, "pattern": "extract_wisdom"})
    assert out["error"] == "fabric_error"
    assert "result" not in out
    assert cb.calls == []


async def test_auto_fabric_failure_names_sampling_when_client_supports_it(tmp_path, patterns):
    """Fabric first must not hide the other backend: its error points at backend='sampling'."""
    with _fabric(True), patch("subprocess.run") as run:
        run.return_value = MagicMock(returncode=1, stdout="", stderr="no API key")
        out = await _call(_server(tmp_path), Recorder(), "fabric_analyze",
                          {"video_id": VID1, "pattern": "extract_wisdom"})
    assert out["error"] == "fabric_error"
    assert out["message"].startswith("no API key")
    assert "backend='sampling'" in out["message"]


async def test_fabric_failure_without_sampling_client_has_no_sampling_hint(tmp_path, patterns):
    with _fabric(True), patch("subprocess.run") as run:
        run.return_value = MagicMock(returncode=1, stdout="", stderr="no API key")
        out = await _call(_server(tmp_path), None, "fabric_analyze",
                          {"video_id": VID1, "pattern": "extract_wisdom"})
    assert out["error"] == "fabric_error"
    assert "sampling" not in out["message"]


async def test_backend_description_says_fabric_first(tmp_path):
    async with create_connected_server_and_client_session(_server(tmp_path).server) as client:
        tools = {x.name: x for x in (await client.list_tools()).tools}
    for name in ("fabric_analyze", "fabric_analyze_batch"):
        desc = tools[name].inputSchema["properties"]["backend"]["description"]
        assert desc.index("Fabric") < desc.index("sampling"), desc
        tool_desc = tools[name].description
        assert tool_desc.index("local Fabric") < tool_desc.index("MCP sampling"), tool_desc


# ---- 0.15: subprocesses do not read the protocol stream ---------------------------------------

def _stdin_reader(path, stdout="", stderr="", code=0):
    """A stand-in binary that drains stdin, like a tool that reads it, then prints and exits."""
    path.write_text(f"#!/bin/sh\ncat >/dev/null\nprintf '{stdout}'\nprintf '{stderr}' >&2\n"
                    f"exit {code}\n")
    path.chmod(path.stat().st_mode | stat.S_IXUSR)
    return path


@contextmanager
def _protocol_on_fd0():
    """Put a pipe holding fake JSON-RPC bytes on fd 0; yield a reader of what is left on it."""
    r_fd, w_fd = os.pipe()
    os.write(w_fd, PROTOCOL)
    os.close(w_fd)
    saved = os.dup(0)
    try:
        os.dup2(r_fd, 0)
        yield lambda: os.read(0, 1024)
    finally:
        os.dup2(saved, 0)
        os.close(saved)
        os.close(r_fd)


def test_fetch_via_ytdlp_does_not_inherit_parent_stdin(tmp_path):
    ytdlp = _stdin_reader(tmp_path / "yt-dlp", stderr="ERROR: x\\n", code=1)
    with _protocol_on_fd0() as leftover:
        data, status = fetch_via_ytdlp("vid", str(ytdlp), timeout=10)
        left = leftover()
    assert data is None and "ERROR" in status
    assert left == PROTOCOL


async def test_list_fabric_patterns_does_not_inherit_parent_stdin(tmp_path, monkeypatch):
    bindir = tmp_path / "bin"
    bindir.mkdir()
    _stdin_reader(bindir / "fabric", stdout="extract_wisdom\\n")
    monkeypatch.setenv("PATH", f"{bindir}{os.pathsep}{os.environ['PATH']}")
    with _protocol_on_fd0() as leftover:
        out = await YangerMCPServer()._list_fabric_patterns({})
        left = leftover()
    assert out["source"] == "fabric --list"
    assert out["patterns"] == ["extract_wisdom"]
    assert left == PROTOCOL
