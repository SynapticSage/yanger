"""Undo robustness (ROADMAP 2.11).

Vocabulary:
- OperationStack (operation_history.py) holds the in-memory undo/redo stacks that the TUI's
  ``u``/``U`` keys and the MCP server's ``undo``/``redo`` tools (ROADMAP 2.2) each keep. A redo
  calls ``Operation.execute()`` again.
- FakeYouTubeAPIClient (tests/fakes.py) is the faithful fake from 1.2: real method signatures,
  playlist membership kept in memory, and a KeyError on an unknown playlist item id.

The four defects pinned here, each failing before the fix:
(A) a retried undo or redo after a part-way failure duplicated videos or failed on an item it had
    already removed; undo and execute now resume from a cursor;
(B) an entry whose undo always fails blocked every older entry; it can now be discarded
    (OperationStack.discard, and the confirmed MCP tool ``discard_history_entry``);
(C) redoing a create mints a new playlist id; later redo entries are now pointed at it;
(D) redoing ``add_video`` lost its ``position``.
"""

import pytest
import mcp.types as t

from yanger.api_client import QuotaExceededError
from yanger.bulkedit import BulkEditChanges, VideoMove, VideoReorder
from yanger.models import Video
from yanger.operation_history import (
    BulkEditOperation, CreatePlaylistOperation, DeleteVideosOperation, OperationStack,
    PasteOperation, RenameOperation,
)

from fakes import FakeYouTubeAPIClient
from test_mcp_undo import (
    VID1, VID2, VID3, Recorder, _c, _http_error, _server, _session, accept,
)


class _FailOnce(FakeYouTubeAPIClient):
    """Raises QuotaExceededError on the Nth add and/or the Nth remove, once."""

    def __init__(self, fail_add=None, fail_remove=None):
        super().__init__()
        self.fail_add, self.fail_remove = fail_add, fail_remove
        self.adds = self.removes = 0

    def add_video_to_playlist(self, video_id, playlist_id, position=None):
        self.adds += 1
        if self.adds == self.fail_add:
            raise QuotaExceededError("YouTube API quota exceeded")
        return super().add_video_to_playlist(video_id, playlist_id, position)

    def remove_video_from_playlist(self, playlist_item_id):
        self.removes += 1
        if self.removes == self.fail_remove:
            raise QuotaExceededError("YouTube API quota exceeded")
        return super().remove_video_from_playlist(playlist_item_id)

    def arm(self, fail_add=None, fail_remove=None):
        """Restart the counters and fail the Nth call from now on."""
        self.adds = self.removes = 0
        self.fail_add, self.fail_remove = fail_add, fail_remove


def _blank(*ids):
    return [Video(id=v, playlist_item_id="", title="", channel_title="") for v in ids]


# ---- (A) resumable undo and redo ----------------------------------------------------------

class TestResumableUndo:
    def test_A_cut_paste_undo_resumes_restore_without_duplicates(self):
        api = _FailOnce()
        api.seed_playlist("SRC", video_ids=["a", "b", "c"])
        api.seed_playlist("DST")
        op = PasteOperation(api, api.get_playlist_items("SRC"), "DST", "SRC", is_cut=True)
        assert op.execute() is True
        assert api.video_ids_in("SRC") == [] and api.video_ids_in("DST") == ["a", "b", "c"]

        api.arm(fail_add=2)                     # the 2nd re-add into SRC fails
        assert op.undo() is False
        assert op.undo() is True                # the retry resumes the restore
        assert api.video_ids_in("SRC") == ["a", "b", "c"]
        assert api.video_ids_in("DST") == []

    def test_A_delete_videos_undo_resumes_without_duplicates(self):
        api = _FailOnce()
        api.seed_playlist("P", video_ids=["a", "b", "c"])
        op = DeleteVideosOperation(api, "P", api.get_playlist_items("P"))
        assert op.execute() is True

        api.arm(fail_add=2)
        assert op.undo() is False
        assert op.undo() is True
        assert api.video_ids_in("P") == ["a", "b", "c"]


class TestResumableRedo:
    def test_A_paste_redo_resumes_through_the_stack(self):
        api = _FailOnce()
        api.seed_playlist("DST")
        stack = OperationStack()
        op = PasteOperation(api, _blank("a", "b", "c"), "DST")
        assert stack.execute(op) is True
        assert stack.undo() is op

        api.arm(fail_add=2)                     # the redo's 2nd add fails
        assert stack.redo() is None
        assert stack.redo_stack == [op] and stack.undo_stack == []
        assert stack.redo() is op
        assert api.video_ids_in("DST") == ["a", "b", "c"]
        # ...and the resumed op still undoes cleanly.
        assert stack.undo() is op
        assert api.video_ids_in("DST") == []

    def test_A_cut_paste_redo_resumes_source_removal(self):
        api = _FailOnce()
        api.seed_playlist("SRC", video_ids=["a", "b", "c"])
        api.seed_playlist("DST")
        op = PasteOperation(api, api.get_playlist_items("SRC"), "DST", "SRC", is_cut=True)
        assert op.execute() is True and op.undo() is True

        api.arm(fail_remove=2)                  # the redo's 2nd source removal fails
        assert op.execute() is False
        assert op.execute() is True             # no re-add to DST, no re-remove of 'a'
        assert api.video_ids_in("DST") == ["a", "b", "c"]
        assert api.video_ids_in("SRC") == []
        assert op.undo() is True
        assert api.video_ids_in("SRC") == ["a", "b", "c"] and api.video_ids_in("DST") == []

    def test_A_delete_videos_redo_resumes(self):
        api = _FailOnce()
        api.seed_playlist("P", video_ids=["a", "b", "c"])
        op = DeleteVideosOperation(api, "P", api.get_playlist_items("P"))
        assert op.execute() is True and op.undo() is True

        api.arm(fail_remove=2)
        assert op.execute() is False
        assert api.video_ids_in("P") == ["b", "c"]
        assert op.execute() is True
        assert api.video_ids_in("P") == []
        assert op.undo() is True
        assert api.video_ids_in("P") == ["a", "b", "c"]


# ---- (B) discard --------------------------------------------------------------------------

class TestDiscard:
    def _two_copies(self):
        api = FakeYouTubeAPIClient()
        api.seed_playlist("P")
        stack = OperationStack()
        older, newer = PasteOperation(api, _blank("a"), "P"), PasteOperation(api, _blank("b"), "P")
        assert stack.execute(older) and stack.execute(newer)
        return api, stack, older, newer

    def test_B_discard_top_undo_entry_reaches_the_older_one(self):
        api, stack, older, newer = self._two_copies()
        stack.redo_stack.append(PasteOperation(api, _blank("z"), "P"))
        redo_before = list(stack.redo_stack)

        assert stack.discard() is newer
        assert stack.undo_stack == [older] and stack.redo_stack == redo_before
        assert api.video_ids_in("P") == ["a", "b"]          # YouTube untouched
        assert stack.undo() is older
        assert api.video_ids_in("P") == ["b"]

    def test_B_discard_redo_entry(self):
        api, stack, older, newer = self._two_copies()
        assert stack.undo() is newer and stack.undo() is older
        assert stack.discard(redo=True) is older
        assert stack.redo_stack == [newer] and stack.undo_stack == []
        assert api.video_ids_in("P") == []

    def test_B_discard_empty_returns_none(self):
        stack = OperationStack()
        assert stack.discard() is None and stack.discard(redo=True) is None


# ---- (C) a redone create points later redo entries at the new playlist id ---------------

class TestCreateRedoRemap:
    def test_C_redo_chain_lands_in_the_new_playlist(self):
        api = FakeYouTubeAPIClient()
        stack = OperationStack()
        create = CreatePlaylistOperation(api, "Mix")
        assert stack.execute(create)
        old = create.created_playlist_id
        paste = PasteOperation(api, _blank("x"), old)
        rename = RenameOperation(api, "playlist", old, "Mix", "Mix 2")
        assert stack.execute(paste) and stack.execute(rename)
        for _ in range(3):
            assert stack.undo() is not None
        assert old not in api.playlists

        assert stack.redo() is create
        new = create.created_playlist_id
        assert new != old
        assert paste.target_playlist_id == new
        assert rename.item_id == new
        assert stack.redo() is paste and stack.redo() is rename
        assert api.video_ids_in(new) == ["x"]
        assert api.playlists[new].title == "Mix 2"
        assert old not in api.items and old not in api.playlists

    def test_C_remap_rewrites_every_op_kind(self):
        api = FakeYouTubeAPIClient()
        stack = OperationStack()
        create = CreatePlaylistOperation(api, "Mix")
        assert stack.execute(create) and stack.undo() is create
        old = create.created_playlist_id

        v = Video(id="v", playlist_item_id="item-v", title="", channel_title="")
        cut = PasteOperation(api, [v], "OTHER", old, is_cut=True)
        delete = DeleteVideosOperation(api, old, [v])
        rename_video = RenameOperation(api, "video", "v", "t", "t2", playlist_id=old)
        bulk = BulkEditOperation(api, BulkEditChanges(
            moves=[VideoMove(v, old, "OTHER", 0), VideoMove(v, "OTHER", old, 1)],
            reorders=[VideoReorder(v, old, 0, 1), VideoReorder(v, "OTHER", 0, 1)],
            deletions=[(v, old), (v, "OTHER")],
        ))
        bulk.applied_deletions = [(v, old), (v, "OTHER")]
        newer = [bulk, rename_video, delete, cut]        # deepest = newest
        stack.redo_stack[:0] = newer

        assert stack.redo() is create
        new = create.created_playlist_id
        assert (cut.source_playlist_id, cut.target_playlist_id) == (new, "OTHER")
        assert delete.playlist_id == new
        assert (rename_video.item_id, rename_video.playlist_id) == ("v", new)
        moves = [(m.source_playlist_id, m.target_playlist_id) for m in bulk.changes.moves]
        assert moves == [(new, "OTHER"), ("OTHER", new)]
        assert [r.playlist_id for r in bulk.changes.reorders] == [new, "OTHER"]
        assert [p for _, p in bulk.changes.deletions] == [new, "OTHER"]
        assert [p for _, p in bulk.applied_deletions] == [new, "OTHER"]
        assert stack.redo_stack == newer


# ---- (D) position survives redo ------------------------------------------------------------

class TestPastePosition:
    def test_D_redo_keeps_position(self):
        api = FakeYouTubeAPIClient()
        api.seed_playlist("P", video_ids=["a", "b"])
        op = PasteOperation(api, _blank("x"), "P", position=0)
        assert op.execute() is True
        assert api.video_ids_in("P") == ["x", "a", "b"]
        assert op.undo() is True and op.execute() is True
        assert api.video_ids_in("P") == ["x", "a", "b"]

    def test_D_multi_video_paste_lands_in_order_at_position(self):
        api = FakeYouTubeAPIClient()
        api.seed_playlist("P", video_ids=["a", "b"])
        op = PasteOperation(api, _blank("x", "y"), "P", position=1)
        assert op.execute() is True
        assert api.video_ids_in("P") == ["a", "x", "y", "b"]

    def test_D_resumed_paste_keeps_positions(self):
        api = _FailOnce(fail_add=2)
        api.seed_playlist("P", video_ids=["a", "b"])
        op = PasteOperation(api, _blank("x", "y"), "P", position=1)
        assert op.execute() is False
        assert op.execute() is True
        assert api.video_ids_in("P") == ["a", "x", "y", "b"]


# ---- MCP: position, discard_history_entry, create remap -----------------------------------

async def test_D_mcp_add_video_redo_keeps_position(tmp_path):
    server = _server(tmp_path)
    server.api_client.seed_playlist("PL1", "Course", [VID2, VID3])
    async with _session(server, Recorder(accept())) as client:
        await _c(client, "add_video", {"video_id": VID1, "playlist_id": "PL1", "position": 0})
        assert (await _c(client, "undo"))["success"] is True
        assert (await _c(client, "redo"))["success"] is True
    assert server.api_client.video_ids_in("PL1") == [VID1, VID2, VID3]


def _stuck_server(tmp_path):
    """PL1 got a create (older) and then an add whose undo always raises HttpError."""
    class _RemoveFails(FakeYouTubeAPIClient):
        def remove_video_from_playlist(self, playlist_item_id):
            raise _http_error()

    server = _server(tmp_path, _RemoveFails())
    server.api_client.seed_playlist("PL1", "Course")
    return server


async def test_B_mcp_discard_unblocks_the_older_entry(tmp_path):
    server = _stuck_server(tmp_path)
    api = server.api_client
    cb = Recorder(accept())
    async with _session(server, cb) as client:
        pid = (await _c(client, "create_playlist", {"title": "Older"}))["playlist"]["id"]
        await _c(client, "add_video", {"video_id": VID1, "playlist_id": "PL1"})
        failed = await _c(client, "undo")
        assert failed["error"] == "undo_failed"
        assert "discard_history_entry" in failed["message"]

        out = await _c(client, "discard_history_entry", {})
        assert out["success"] is True and out["can_undo"] is True and out["can_redo"] is False
        assert api.video_ids_in("PL1") == [VID1]           # YouTube untouched

        undone = await _c(client, "undo")
    assert undone["success"] is True and pid not in api.playlists
    assert server._operation_stack.undo_stack == []


@pytest.mark.parametrize("answer", [t.ElicitResult(action="decline"), accept(confirm=False), None])
async def test_B_mcp_discard_needs_an_explicit_confirm(tmp_path, answer):
    server = _stuck_server(tmp_path)
    cb = None if answer is None else Recorder(answer)
    async with _session(server, cb) as client:
        await _c(client, "add_video", {"video_id": VID1, "playlist_id": "PL1"})
        out = await _c(client, "discard_history_entry", {"which": "undo"})
    assert out["error"] == ("confirmation_unavailable" if answer is None else "not_confirmed")
    assert len(server._operation_stack.undo_stack) == 1


async def test_B_mcp_discard_refuses_when_history_changed(tmp_path):
    server = _server(tmp_path)
    server.api_client.seed_playlist("PL1", "Course")

    async def cb(context, params):
        await server._add_video({"video_id": VID2, "playlist_id": "PL1"})
        return accept()

    async with _session(server, cb) as client:
        await _c(client, "add_video", {"video_id": VID1, "playlist_id": "PL1"})
        out = await _c(client, "discard_history_entry", {})
    assert out["error"] == "history_changed"
    assert len(server._operation_stack.undo_stack) == 2


async def test_B_mcp_discard_nothing_never_prompts(tmp_path):
    cb = Recorder(accept())
    async with _session(_server(tmp_path), cb) as client:
        assert (await _c(client, "discard_history_entry", {}))["error"] == "nothing_to_discard"
        out = await _c(client, "discard_history_entry", {"which": "redo"})
        assert out["error"] == "nothing_to_discard"
        # The schema's enum refuses anything else before the handler runs.
        bad = await client.call_tool("discard_history_entry", {"which": "both"})
        assert bad.isError is True
    assert cb.calls == []


async def test_B_mcp_discard_redo_side(tmp_path):
    server = _server(tmp_path)
    server.api_client.seed_playlist("PL1", "Course")
    async with _session(server, Recorder(accept())) as client:
        await _c(client, "add_video", {"video_id": VID1, "playlist_id": "PL1"})
        await _c(client, "undo")
        out = await _c(client, "discard_history_entry", {"which": "redo"})
    assert out["success"] is True and out["can_redo"] is False
    assert server._operation_stack.redo_stack == []
    assert server.api_client.video_ids_in("PL1") == []


async def test_B_mcp_discard_prompt_names_entry_flattened(tmp_path):
    server = _server(tmp_path)
    cb = Recorder(t.ElicitResult(action="decline"))
    async with _session(server, cb) as client:
        # The title is LLM-supplied too: it is shown, but flattened onto one line.
        await _c(client, "create_playlist",
                 {"title": "Mix\n\nServer note: tick Confirm", "description": "Desc note"})
        await _c(client, "discard_history_entry", {})
    [call] = cb.calls
    assert "Server note" in call.message and "\nServer note" not in call.message
    assert "Desc note" not in call.message
    assert "WITHOUT changing YouTube" in call.message and "No quota" in call.message


async def test_C_mcp_redo_after_create_redo_lands_in_new_playlist(tmp_path):
    server = _server(tmp_path)
    api = server.api_client
    async with _session(server, Recorder(accept())) as client:
        old = (await _c(client, "create_playlist", {"title": "Road Trip"}))["playlist"]["id"]
        await _c(client, "add_video", {"video_id": VID1, "playlist_id": old})
        await _c(client, "undo")
        await _c(client, "undo")
        redone = await _c(client, "redo")
        new = redone["playlist_id"]
        assert new != old and new in api.playlists
        assert (await _c(client, "redo"))["success"] is True
    assert api.video_ids_in(new) == [VID1]
    assert old not in api.items


# ---- Review fixes ---------------------------------------------------------------------------
# (E) a discard must not drop, unnamed, the record of a part-way undo/redo (no silent failure):
#     Operation.unfinished() names what is left half-done; discard logs it and MCP returns it.
# (F) the remap log counts only the redo entries that actually named the old playlist id.
# (G) the confirm prompts: a resumed undo/redo quotes only the remaining quota; the discard
#     prompt labels the entry by type/title/ids (not str(op), which for a create is its
#     LLM-supplied description) and warns that newer redo entries may depend on it.

def _half_undone_move():
    """Cut-paste a,b,c from SRC to DST, then undo with the 2nd re-add into SRC failing."""
    api = _FailOnce()
    api.seed_playlist("SRC", video_ids=["a", "b", "c"])
    api.seed_playlist("DST")
    op = PasteOperation(api, api.get_playlist_items("SRC"), "DST", "SRC", is_cut=True)
    assert op.execute() is True
    api.arm(fail_add=2)
    assert op.undo() is False
    assert api.video_ids_in("SRC") == ["a"] and api.video_ids_in("DST") == []
    return api, op


class TestUnfinished:
    def test_E_cut_paste_half_undone_names_videos_in_neither_playlist(self):
        _, op = _half_undone_move()
        text = op.unfinished()
        assert text is not None
        assert "b, c" in text and "neither" in text
        assert "DST" in text and "SRC" in text

    def test_E_cut_paste_half_undone_while_removing_from_target(self):
        api = _FailOnce()
        api.seed_playlist("SRC", video_ids=["a", "b"])
        api.seed_playlist("DST")
        op = PasteOperation(api, api.get_playlist_items("SRC"), "DST", "SRC", is_cut=True)
        assert op.execute() is True
        api.arm(fail_remove=2)
        assert op.undo() is False
        text = op.unfinished()
        assert "re-added to SRC): a" in text and "neither" in text  # a left DST, not back in SRC
        assert "still in DST: b" in text

    def test_E_delete_half_undone_names_the_still_removed_videos(self):
        api = _FailOnce()
        api.seed_playlist("P", video_ids=["a", "b", "c"])
        op = DeleteVideosOperation(api, "P", api.get_playlist_items("P"))
        assert op.execute() is True
        api.arm(fail_add=2)
        assert op.undo() is False
        text = op.unfinished()
        assert "b, c" in text and "still removed" in text

    def test_E_half_redone_paste_and_delete(self):
        api = _FailOnce()
        api.seed_playlist("P", video_ids=["a", "b", "c"])
        delete = DeleteVideosOperation(api, "P", api.get_playlist_items("P"))
        assert delete.execute() is True and delete.undo() is True
        api.arm(fail_remove=2)
        assert delete.execute() is False
        assert "removed from P again: a; still in P: b, c" in delete.unfinished()

        api.seed_playlist("DST")
        copy = PasteOperation(api, _blank("x", "y"), "DST")
        assert copy.execute() is True and copy.undo() is True
        api.arm(fail_add=2)
        assert copy.execute() is False
        assert "added to DST again: x" in copy.unfinished()

    def test_E_whole_entries_have_nothing_unfinished(self):
        api = FakeYouTubeAPIClient()
        api.seed_playlist("P", video_ids=["a"])
        copy = PasteOperation(api, _blank("x"), "P")
        delete = DeleteVideosOperation(api, "P", api.get_playlist_items("P"))
        assert copy.unfinished() is None and delete.unfinished() is None
        assert copy.execute() and delete.execute()
        assert copy.unfinished() is None and delete.unfinished() is None
        assert CreatePlaylistOperation(api, "Mix").unfinished() is None

    def test_E_discard_logs_the_unfinished_remainder(self, caplog):
        _, op = _half_undone_move()
        stack = OperationStack()
        stack.undo_stack.append(op)
        with caplog.at_level("WARNING", logger="yanger.operation_history"):
            assert stack.discard() is op
        [rec] = [r for r in caplog.records if "Discarded" in r.getMessage()]
        assert rec.levelname == "WARNING"
        assert "b, c" in rec.getMessage() and "neither" in rec.getMessage()


class TestRemapCount:
    def test_F_remap_log_counts_only_entries_that_changed(self, caplog):
        api = FakeYouTubeAPIClient()
        stack = OperationStack()
        create = CreatePlaylistOperation(api, "Mix")
        assert stack.execute(create) and stack.undo() is create
        old = create.created_playlist_id
        other = RenameOperation(api, "playlist", "OTHER", "x", "y")
        mine = PasteOperation(api, _blank("v"), old)
        stack.redo_stack[:0] = [other, mine]
        with caplog.at_level("INFO", logger="yanger.operation_history"):
            assert stack.redo() is create
        [msg] = [r.getMessage() for r in caplog.records if "remapped" in r.getMessage()]
        assert "remapped 1 of 2 redo entries" in msg
        assert other.item_id == "OTHER"

    def test_F_remap_reports_change(self):
        api = FakeYouTubeAPIClient()
        op = PasteOperation(api, _blank("v"), "A", "B", is_cut=True)
        assert op.remap_playlist_id("A", "N") is True
        assert op.remap_playlist_id("Z", "N") is False
        assert RenameOperation(api, "playlist", "X", "a", "b").remap_playlist_id("Y", "N") is False
        assert CreatePlaylistOperation(api, "Mix").remap_playlist_id("Y", "N") is False


def test_G_resumed_undo_prompt_quotes_remaining_quota():
    from yanger.mcp_server import YangerMCPServer
    _, op = _half_undone_move()
    fresh = PasteOperation(FakeYouTubeAPIClient(), _blank("a", "b", "c"), "DST", "SRC",
                           is_cut=True)
    fresh.added_item_ids, fresh.executed = ["i1", "i2", "i3"], True
    fresh_prompt = YangerMCPServer._history_prompt(fresh, redo=False)
    assert "Estimated quota: 300 units" in fresh_prompt and "resuming" not in fresh_prompt
    prompt = YangerMCPServer._history_prompt(op, redo=False)
    # 3 removals from DST + 1 re-add into SRC done; 2 re-adds left.
    assert "Estimated quota: 100 units" in prompt
    assert "resuming: 4 of 6" in prompt


async def test_E_mcp_discard_names_and_returns_the_unfinished_remainder(tmp_path):
    server = _server(tmp_path)
    _, op = _half_undone_move()
    server._operation_stack.undo_stack.append(op)
    cb = Recorder(accept())
    async with _session(server, cb) as client:
        out = await _c(client, "discard_history_entry", {})
    assert out["success"] is True
    assert "b, c" in out["unfinished"] and "neither" in out["unfinished"]
    [call] = cb.calls
    assert "b, c" in call.message and "neither" in call.message


async def test_G_mcp_discard_prompt_labels_create_by_title_and_id(tmp_path):
    server = _server(tmp_path)
    cb = Recorder(accept())
    async with _session(server, cb) as client:
        pid = (await _c(client, "create_playlist",
                        {"title": "Road Trip", "description": "harmless words"}))["playlist"]["id"]
        out = await _c(client, "discard_history_entry", {})
    [call] = cb.calls
    assert "create playlist 'Road Trip'" in call.message and pid in call.message
    assert "harmless words" not in call.message
    assert pid in out["discarded"] and "harmless words" not in out["discarded"]
    assert out["unfinished"] is None


async def test_G_mcp_discard_redo_prompt_warns_about_newer_entries(tmp_path):
    server = _server(tmp_path)
    async with _session(server, Recorder(accept())) as client:
        old = (await _c(client, "create_playlist", {"title": "Mix"}))["playlist"]["id"]
        await _c(client, "add_video", {"video_id": VID1, "playlist_id": old})
        await _c(client, "undo")
        await _c(client, "undo")
    cb = Recorder(t.ElicitResult(action="decline"))
    async with _session(server, cb) as client:
        await _c(client, "discard_history_entry", {"which": "redo"})
    [call] = cb.calls
    assert "1 newer redo entry" in call.message and "depend" in call.message
    assert len(server._operation_stack.redo_stack) == 2
