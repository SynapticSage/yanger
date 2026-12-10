"""Bundled default pattern prompts (ROADMAP 2.8).

Fabric (danielmiessler/fabric) keeps each "pattern" as a system prompt at
``~/.config/fabric/patterns/<name>/system.md``. The MCP sampling backend (the connected client's
own model runs the prompt) used to read only that folder, so without a Fabric install every pattern
failed with pattern_not_found. yanger now ships its own ``summarize`` and ``extract_wisdom`` prompts
in ``src/yanger/patterns/<name>/system.md`` and falls back to them.

Load-bearing rules pinned here:
- The user's file always wins, and a user system.md that exists but is broken (blank, a directory,
  a dangling symlink) fails closed; it does NOT fall back (default D1).
- Every result says which source ran: ``pattern_source`` on analyze results, a ``bundled`` field on
  list_fabric_patterns, the description on prompts/list and prompts/get.
- Listing and loading use one shadowing rule, so nothing is listed that then gets refused.
- The bundled files ship in the wheel, and are yanger's own text, not Fabric's.

User folders are built in tmp_path with invented prompt text; no network.
"""

import fnmatch
import os
import re
from pathlib import Path

import pytest
from mcp.shared.exceptions import McpError
from mcp.shared.memory import create_connected_server_and_client_session

import yanger.mcp_server as mod
from yanger.mcp_server import YangerMCPServer

from test_mcp_sampling import Recorder, VID1, VID2, _call, _fabric, _server

BUNDLED = mod._bundled_patterns_dir()
REPO = Path(__file__).resolve().parent.parent


def _bundled_text(name: str) -> str:
    return (BUNDLED / name / "system.md").read_text(encoding="utf-8")


@pytest.fixture
def user_dir(tmp_path, monkeypatch):
    """An empty user Fabric folder; the real bundled folder stays in place."""
    d = tmp_path / "user_patterns"
    d.mkdir()
    monkeypatch.setattr(mod, "_fabric_patterns_dir", lambda: d)
    return d


def _user_pattern(root: Path, name: str, text: str) -> Path:
    (root / name).mkdir(parents=True, exist_ok=True)
    p = root / name / "system.md"
    p.write_text(text, encoding="utf-8")
    return p


# ---- T1: fallback to the bundled prompt -------------------------------------------------------

@pytest.mark.parametrize("missing_dir", [False, True])
async def test_sampling_falls_back_to_bundled_summarize(tmp_path, user_dir, monkeypatch,
                                                        missing_dir):
    if missing_dir:
        monkeypatch.setattr(mod, "_fabric_patterns_dir", lambda: tmp_path / "nowhere")
    cb = Recorder()
    with _fabric(False):
        out = await _call(_server(tmp_path), cb, "fabric_analyze",
                          {"video_id": VID1, "pattern": "summarize"})
    assert out["backend"] == "sampling"
    assert out["pattern_source"] == "bundled"
    (p,) = cb.calls
    assert p.systemPrompt == _bundled_text("summarize")


async def test_batch_reports_bundled_source(tmp_path, user_dir):
    cb = Recorder()
    with _fabric(False):
        out = await _call(_server(tmp_path, (VID1, VID2)), cb, "fabric_analyze_batch",
                          {"pattern": "extract_wisdom", "video_ids": [VID1, VID2]})
    assert out["successful_count"] == 2
    assert out["pattern_source"] == "bundled"
    assert all(r["pattern_source"] == "bundled" for r in out["results"])
    assert all(c.systemPrompt == _bundled_text("extract_wisdom") for c in cb.calls)


# ---- T2: the user's file wins -----------------------------------------------------------------

async def test_user_pattern_wins_over_bundled(tmp_path, user_dir):
    _user_pattern(user_dir, "extract_wisdom", "USER PROMPT")
    cb = Recorder()
    with _fabric(False):
        out = await _call(_server(tmp_path), cb, "fabric_analyze",
                          {"video_id": VID1, "pattern": "extract_wisdom"})
    assert out["pattern_source"] == "user"
    (p,) = cb.calls
    assert p.systemPrompt == "USER PROMPT"


# ---- T3: a broken user file fails closed (D1) -------------------------------------------------

def _break(user_dir: Path, how: str) -> None:
    d = user_dir / "summarize"
    d.mkdir()
    if how == "blank":
        (d / "system.md").write_text("  \n", encoding="utf-8")
    elif how == "directory":
        (d / "system.md").mkdir()
    else:  # dangling symlink
        (d / "system.md").symlink_to(user_dir / "does_not_exist.md")


@pytest.mark.parametrize("how", ["blank", "directory", "dangling_symlink"])
async def test_broken_user_file_does_not_fall_back(tmp_path, user_dir, how):
    _break(user_dir, how)
    cb = Recorder()
    with _fabric(False):
        out = await _call(_server(tmp_path), cb, "fabric_analyze",
                          {"video_id": VID1, "pattern": "summarize"})
    assert out["error"] == "pattern_not_found"
    assert str(user_dir / "summarize" / "system.md") in out["message"]
    assert cb.calls == []


@pytest.mark.parametrize("how", ["blank", "directory", "dangling_symlink"])
async def test_broken_user_file_is_not_listed_as_bundled(tmp_path, user_dir, how):
    """One shadowing rule: what prompts/list shows, prompts/get serves."""
    _break(user_dir, how)
    srv = YangerMCPServer()
    async with create_connected_server_and_client_session(srv.server) as c:
        names = [p.name for p in (await c.list_prompts()).prompts]
        with pytest.raises(McpError, match="No usable pattern"):
            await c.get_prompt("summarize", None)
    assert "summarize" not in names
    assert "extract_wisdom" in names
    with _fabric(False):
        out = await srv._list_fabric_patterns({})
    assert "summarize" not in out["bundled"]


@pytest.fixture
def unreadable_summarize(user_dir):
    """A real user summarize/system.md inside a chmod-000 folder (EACCES on any stat under it).
    On Python 3.13+ Path.exists()/is_symlink() return False on EACCES instead of raising."""
    if os.geteuid() == 0:
        pytest.skip("root ignores file permissions")
    _user_pattern(user_dir, "summarize", "USER SUMMARY")
    (user_dir / "summarize").chmod(0)
    yield
    (user_dir / "summarize").chmod(0o755)


async def test_unreadable_user_folder_fails_closed(tmp_path, user_dir, unreadable_summarize):
    cb = Recorder()
    with _fabric(False):
        out = await _call(_server(tmp_path), cb, "fabric_analyze",
                          {"video_id": VID1, "pattern": "summarize"})
    assert out["error"] == "pattern_not_found"
    assert str(user_dir / "summarize" / "system.md") in out["message"]
    assert "unreadable: PermissionError" in out["message"]
    assert cb.calls == []
    assert mod._pattern_prompt_path("summarize")[1] == "user"


async def test_unreadable_user_folder_is_not_listed_as_bundled(user_dir, unreadable_summarize):
    listed = await _prompts(YangerMCPServer())
    assert "summarize" not in listed
    assert "extract_wisdom" in listed
    with _fabric(False):
        out = await YangerMCPServer()._list_fabric_patterns({})
    assert "summarize" not in out["bundled"]


# ---- T3b: the reported source is the copy that was served -------------------------------------

def _vanish_after_first_resolve(monkeypatch, user_file: Path) -> None:
    """The user's file disappears (a concurrent edit) after the first resolution has been read:
    any later resolution of the same request would see only the bundled copy."""
    real = mod._pattern_prompt_path
    calls = []

    def resolve(name):
        calls.append(name)
        if len(calls) > 1 and user_file.exists():
            user_file.unlink()
        return real(name)
    monkeypatch.setattr(mod, "_pattern_prompt_path", resolve)


async def test_source_label_matches_served_copy_analyze(tmp_path, user_dir, monkeypatch):
    _vanish_after_first_resolve(monkeypatch, _user_pattern(user_dir, "summarize", "USER PROMPT"))
    cb = Recorder()
    with _fabric(False):
        out = await _call(_server(tmp_path), cb, "fabric_analyze",
                          {"video_id": VID1, "pattern": "summarize"})
    (p,) = cb.calls
    assert p.systemPrompt == "USER PROMPT"
    assert out["pattern_source"] == "user"


async def test_source_label_matches_served_copy_batch(tmp_path, user_dir, monkeypatch):
    _vanish_after_first_resolve(monkeypatch, _user_pattern(user_dir, "summarize", "USER PROMPT"))
    cb = Recorder()
    with _fabric(False):
        out = await _call(_server(tmp_path, (VID1,)), cb, "fabric_analyze_batch",
                          {"pattern": "summarize", "video_ids": [VID1]})
    assert out["pattern_source"] == "user"


async def test_source_label_matches_served_copy_get_prompt(user_dir, monkeypatch):
    _vanish_after_first_resolve(monkeypatch, _user_pattern(user_dir, "summarize", "USER PROMPT"))
    async with create_connected_server_and_client_session(YangerMCPServer().server) as c:
        res = await c.get_prompt("summarize", None)
    assert res.messages[0].content.text == "USER PROMPT"
    assert "~/.config/fabric/patterns" in res.description


# ---- T4: unknown and invalid names ------------------------------------------------------------

async def test_unknown_pattern_names_the_bundled_set(tmp_path, user_dir):
    cb = Recorder()
    with _fabric(False):
        out = await _call(_server(tmp_path), cb, "fabric_analyze",
                          {"video_id": VID1, "pattern": "no_such_pattern"})
    assert out["error"] == "pattern_not_found"
    assert str(user_dir / "no_such_pattern" / "system.md") in out["message"]
    assert "yanger bundles: extract_wisdom, summarize" in out["message"]
    assert cb.calls == []


async def test_traversal_name_is_invalid(tmp_path, user_dir):
    with _fabric(False):
        out = await _call(_server(tmp_path), Recorder(), "fabric_analyze",
                          {"video_id": VID1, "pattern": "../summarize"})
    assert out["error"] == "invalid_arguments"


async def test_missing_bundled_dir_still_fails_closed(tmp_path, user_dir, monkeypatch):
    monkeypatch.setattr(mod, "_bundled_patterns_dir", lambda: tmp_path / "no_bundled")
    with _fabric(False):
        out = await _call(_server(tmp_path), Recorder(), "fabric_analyze",
                          {"video_id": VID1, "pattern": "summarize"})
    assert out["error"] == "pattern_not_found"
    assert "yanger bundles: none" in out["message"]


# ---- T5: MCP prompts --------------------------------------------------------------------------

async def _prompts(srv):
    async with create_connected_server_and_client_session(srv.server) as c:
        return {p.name: p.description for p in (await c.list_prompts()).prompts}


async def test_prompts_list_includes_bundled(user_dir):
    listed = await _prompts(YangerMCPServer())
    assert {"summarize", "extract_wisdom"} <= set(listed)
    assert "bundled with yanger" in listed["summarize"]


async def test_prompts_list_user_shadows_bundled(user_dir):
    _user_pattern(user_dir, "summarize", "USER SUMMARY")
    listed = await _prompts(YangerMCPServer())
    assert "~/.config/fabric/patterns" in listed["summarize"]
    assert "bundled with yanger" in listed["extract_wisdom"]


async def test_prompts_get_serves_bundled_text(user_dir):
    async with create_connected_server_and_client_session(YangerMCPServer().server) as c:
        res = await c.get_prompt("summarize", None)
    assert res.messages[0].content.text == _bundled_text("summarize")
    assert "bundled with yanger" in res.description


# ---- T6: list_fabric_patterns without a binary ------------------------------------------------

async def test_list_fabric_patterns_without_binary_or_user_folder(tmp_path, monkeypatch):
    monkeypatch.setattr(mod, "_fabric_patterns_dir", lambda: tmp_path / "nowhere")
    with _fabric(False):
        out = await YangerMCPServer()._list_fabric_patterns({})
    assert "error" not in out
    assert out["source"] == "filesystem"
    assert {"summarize", "extract_wisdom"} <= set(out["patterns"])
    assert set(out["bundled"]) == {"summarize", "extract_wisdom"}


async def test_list_fabric_patterns_bundled_field_skips_shadowed(user_dir):
    _user_pattern(user_dir, "summarize", "USER SUMMARY")
    _user_pattern(user_dir, "mine", "MINE")
    with _fabric(False):
        out = await YangerMCPServer()._list_fabric_patterns({})
    assert out["patterns"] == ["extract_wisdom", "mine", "summarize"]
    assert out["bundled"] == ["extract_wisdom"]


# ---- T7: packaging guard ----------------------------------------------------------------------

def test_bundled_files_ship_and_are_usable():
    tomllib = pytest.importorskip("tomllib")
    pyproject = tomllib.loads((REPO / "pyproject.toml").read_text(encoding="utf-8"))
    globs = pyproject["tool"]["setuptools"]["package-data"]["yanger"]
    files = sorted(BUNDLED.glob("*/system.md"))
    names = {f.parent.name for f in files}
    assert {"summarize", "extract_wisdom"} <= names
    for f in files:
        rel = f.relative_to(BUNDLED.parent).as_posix()
        assert any(fnmatch.fnmatch(rel, g) for g in globs), f"{rel} is not package data"
        assert re.fullmatch(r"[A-Za-z0-9_-]+", f.parent.name)
        assert f.read_text(encoding="utf-8").strip()
    readme = BUNDLED / "README.md"
    assert any(fnmatch.fnmatch("patterns/README.md", g) for g in globs)
    text = readme.read_text(encoding="utf-8")
    assert "https://github.com/danielmiessler/fabric" in text
    assert "written for yanger" in text


# ---- T8: provenance tripwire ------------------------------------------------------------------

@pytest.mark.parametrize("phrase", ["IDENTITY and PURPOSE",
                                    "Take a step back and think step-by-step"])
def test_bundled_prompts_do_not_carry_fabric_signature_phrases(phrase):
    for f in BUNDLED.glob("*/system.md"):
        assert phrase.lower() not in f.read_text(encoding="utf-8").lower(), f
