"""Operation history management for undo/redo functionality.

Implements the Command pattern for reversible operations.
"""
# Created: 2025-08-20

from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from typing import List, Optional, Any, Dict
from datetime import datetime
import logging

from googleapiclient.errors import HttpError

from .models import Video, Playlist
from .bulkedit import BulkEditChanges
from .api_client import QuotaExceededError

logger = logging.getLogger(__name__)

# Operations wrap YouTube API calls; these are the real failure modes to catch and turn into
# a clean "operation failed" (return False). Everything else (AttributeError/TypeError/KeyError
# = a bug, e.g. a stale playlist_item_id) is deliberately left to propagate rather than be
# silently swallowed — that masking is what the roadmap's "narrow except Exception" item targets.
_OPERATION_API_ERRORS = (HttpError, QuotaExceededError)


class Operation(ABC):
    """Abstract base class for reversible operations."""
    
    def __init__(self, description: str = ""):
        """Initialize operation.
        
        Args:
            description: Human-readable description of the operation
        """
        self.description = description
        self.timestamp = datetime.now()
        self.executed = False
        
    @abstractmethod
    def execute(self) -> bool:
        """Execute the operation.
        
        Returns:
            True if successful, False otherwise
        """
        pass
    
    @abstractmethod
    def undo(self) -> bool:
        """Undo the operation.
        
        Returns:
            True if successful, False otherwise
        """
        pass
    
    def remap_playlist_id(self, old: str, new: str) -> bool:
        """Point this operation at playlist `new` wherever it names playlist `old`.

        Called by OperationStack.redo when a redone create minted a new id for a playlist this
        (newer) operation targets. Only playlist ids are rewritten: an operation that acts
        through playlist item ids minted in the old playlist still fails on redo (surfaced as a
        failed redo, which `OperationStack.discard` can drop).

        Returns:
            True if any id changed
        """
        return False

    def progress(self) -> tuple[int, int]:
        """(API calls already done, API calls in all) for this op's next undo (if executed) or
        redo (if not). A nonzero first value means a retry resumes a part-way undo/redo."""
        return 0, 0

    def unfinished(self) -> Optional[str]:
        """What a part-way undo/redo of this op left half-done, naming the video ids, or None.

        Discarding the op drops the only record of this, so OperationStack.discard logs it and
        the MCP discard_history_entry tool shows and returns it.
        """
        return None

    def __str__(self) -> str:
        """String representation of the operation."""
        return self.description or self.__class__.__name__


def _swap(value: Optional[str], old: str, new: str) -> Optional[str]:
    return new if value == old else value


def _part_way(phase: str, parts: List[tuple]) -> Optional[str]:
    """'part-way <phase>: <label>: <ids>; ...' over the parts that name videos, or None."""
    shown = [f"{label}: {', '.join(v.id for v in vs)}" for label, vs in parts if vs]
    return f"part-way {phase}: " + "; ".join(shown) if shown else None


@dataclass
class PasteOperation(Operation):
    """Operation for pasting videos to a playlist."""
    
    api_client: Any  # YouTubeAPIClient
    videos: List[Video]
    target_playlist_id: str
    source_playlist_id: Optional[str] = None
    is_cut: bool = False
    added_item_ids: List[str] = field(default_factory=list)
    position: Optional[int] = None

    def __init__(self, api_client: Any, videos: List[Video],
                 target_playlist_id: str, source_playlist_id: Optional[str] = None,
                 is_cut: bool = False, position: Optional[int] = None):
        """Initialize paste operation.

        `position` is where the first video lands in the target (video i at position + i);
        None appends. Kept so a redo puts the videos back where the first run did.

        execute() and undo() are resumable: each phase keeps a cursor on the op, so a retry
        after a part-way API failure continues where it stopped instead of re-adding (a
        duplicate) or re-removing (an unknown item). A call that succeeded on YouTube but still
        raised (e.g. a timeout after commit) is not seen by the cursor and is retried.
        """
        video_count = len(videos)
        action = "Move" if is_cut else "Copy"
        super().__init__(f"{action} {video_count} video(s)")
        
        self.api_client = api_client
        self.videos = videos
        self.target_playlist_id = target_playlist_id
        self.source_playlist_id = source_playlist_id
        self.is_cut = is_cut
        self.added_item_ids = []
        self.position = position
        self._removed = 0   # cut: source removals done by the current execute()
        self._restored = 0  # cut: source re-adds done by the current undo()

    def execute(self) -> bool:
        """Execute the paste operation."""
        try:
            # Add videos to target playlist. A full undo empties added_item_ids, so a redo
            # starts at 0; a retry after a part-way failure resumes after the last add.
            for i in range(len(self.added_item_ids), len(self.videos)):
                item_id = self.api_client.add_video_to_playlist(
                    self.videos[i].id,
                    self.target_playlist_id,
                    position=None if self.position is None else self.position + i,
                )
                self.added_item_ids.append(item_id)

            # If cut operation, remove from source. video.playlist_item_id is
            # kept current by undo (see below), so this is correct on redo too.
            if self.is_cut and self.source_playlist_id:
                while self._removed < len(self.videos):
                    video = self.videos[self._removed]
                    if video.playlist_item_id:
                        self.api_client.remove_video_from_playlist(
                            video.playlist_item_id
                        )
                    self._removed += 1
                self._removed = 0

            self.executed = True
            logger.info(f"Executed: {self.description}")
            return True
            
        except _OPERATION_API_ERRORS as e:
            logger.error(f"Failed to execute paste operation: {e}")
            return False
    
    def undo(self) -> bool:
        """Undo the paste operation."""
        if not self.executed:
            return False
            
        try:
            # Remove added videos from target, dropping each id as it goes so a retry
            # after a part-way failure resumes instead of re-removing a gone item.
            while self.added_item_ids:
                self.api_client.remove_video_from_playlist(self.added_item_ids[0])
                self.added_item_ids.pop(0)

            # If cut operation, restore to source. Re-adding mints a NEW
            # playlist item id, so capture it back onto the video — otherwise a
            # later redo would try to remove the now-invalid original id and
            # leave the video duplicated in both playlists.
            if self.is_cut and self.source_playlist_id:
                while self._restored < len(self.videos):
                    video = self.videos[self._restored]
                    video.playlist_item_id = self.api_client.add_video_to_playlist(
                        video.id,
                        self.source_playlist_id
                    )
                    self._restored += 1
                self._restored = 0

            self.executed = False
            logger.info(f"Undone: {self.description}")
            return True

        except _OPERATION_API_ERRORS as e:
            logger.error(f"Failed to undo paste operation: {e}")
            return False

    def remap_playlist_id(self, old: str, new: str) -> bool:
        before = (self.target_playlist_id, self.source_playlist_id)
        self.target_playlist_id = _swap(self.target_playlist_id, old, new)
        self.source_playlist_id = _swap(self.source_playlist_id, old, new)
        return (self.target_playlist_id, self.source_playlist_id) != before

    def _moves_source(self) -> bool:
        return bool(self.is_cut and self.source_playlist_id)

    def progress(self) -> tuple[int, int]:
        n = len(self.videos)
        total = 2 * n if self._moves_source() else n
        if self.executed:  # next is undo: target removals, then source re-adds
            return (n - len(self.added_item_ids)) + self._restored, total
        return len(self.added_item_ids) + self._removed, total

    def unfinished(self) -> Optional[str]:
        tgt, src, vs = self.target_playlist_id, self.source_playlist_id, self.videos
        if self.executed:  # a part-way undo
            gone = len(vs) - len(self.added_item_ids)  # removed from the target so far
            if self._moves_source():
                return _part_way("undo", [
                    (f"in neither {tgt} nor {src} (removed from {tgt}, not yet re-added to "
                     f"{src})", vs[self._restored:gone]),
                    (f"re-added to {src}", vs[:self._restored]),
                    (f"still in {tgt}", vs[gone:]),
                ]) if gone else None
            return _part_way("undo", [(f"removed from {tgt}", vs[:gone]),
                                      (f"still in {tgt}", vs[gone:])]) if gone else None
        added = len(self.added_item_ids)  # a part-way redo
        parts = [(f"added to {tgt} again", vs[:added])]
        if self._moves_source():
            parts += [(f"removed from {src} again", vs[:self._removed]),
                      (f"in both {src} and {tgt}", vs[self._removed:added])]
        return _part_way("redo", parts)


@dataclass
class CreatePlaylistOperation(Operation):
    """Operation for creating a new playlist."""
    
    api_client: Any
    title: str
    description: str = ""
    privacy_status: str = "private"
    created_playlist_id: Optional[str] = None
    
    def __init__(self, api_client: Any, title: str, 
                 description: str = "", privacy_status: str = "private"):
        """Initialize create playlist operation."""
        super().__init__(f"Create playlist: {title}")
        self.api_client = api_client
        self.title = title
        self.description = description
        self.privacy_status = privacy_status
        self.created_playlist_id = None
    
    def execute(self) -> bool:
        """Create the playlist."""
        try:
            playlist = self.api_client.create_playlist(
                self.title,
                self.description,
                self.privacy_status
            )
            self.created_playlist_id = playlist.id
            self.executed = True
            logger.info(f"Created playlist: {self.title}")
            return True
        except _OPERATION_API_ERRORS as e:
            logger.error(f"Failed to create playlist: {e}")
            return False
    
    def undo(self) -> bool:
        """Delete the created playlist."""
        if not self.executed or not self.created_playlist_id:
            return False
            
        try:
            self.api_client.delete_playlist(self.created_playlist_id)
            self.executed = False
            logger.info(f"Deleted playlist: {self.title}")
            return True
        except _OPERATION_API_ERRORS as e:
            logger.error(f"Failed to delete playlist: {e}")
            return False


@dataclass
class RenameOperation(Operation):
    """Operation for renaming a playlist or video."""
    
    api_client: Any
    item_type: str  # "playlist" or "video"
    item_id: str
    old_title: str
    new_title: str
    playlist_id: Optional[str] = None  # For video renames
    
    def __init__(self, api_client: Any, item_type: str, item_id: str,
                 old_title: str, new_title: str, playlist_id: Optional[str] = None):
        """Initialize rename operation."""
        super().__init__(f"Rename {item_type}: {old_title} → {new_title}")
        self.api_client = api_client
        self.item_type = item_type
        self.item_id = item_id
        self.old_title = old_title
        self.new_title = new_title
        self.playlist_id = playlist_id
    
    def execute(self) -> bool:
        """Execute the rename."""
        try:
            if self.item_type == "playlist":
                self.api_client.rename_playlist(self.item_id, self.new_title)
            else:  # video
                self.api_client.update_video_title(
                    self.item_id, 
                    self.new_title,
                    self.playlist_id
                )
            self.executed = True
            logger.info(f"Renamed {self.item_type}: {self.old_title} → {self.new_title}")
            return True
        except _OPERATION_API_ERRORS as e:
            logger.error(f"Failed to rename {self.item_type}: {e}")
            return False
    
    def undo(self) -> bool:
        """Restore the original name."""
        if not self.executed:
            return False
            
        try:
            if self.item_type == "playlist":
                self.api_client.rename_playlist(self.item_id, self.old_title)
            else:  # video
                self.api_client.update_video_title(
                    self.item_id,
                    self.old_title,
                    self.playlist_id
                )
            self.executed = False
            logger.info(f"Restored {self.item_type} name: {self.new_title} → {self.old_title}")
            return True
        except _OPERATION_API_ERRORS as e:
            logger.error(f"Failed to restore {self.item_type} name: {e}")
            return False

    def remap_playlist_id(self, old: str, new: str) -> bool:
        before = (self.item_id, self.playlist_id)
        if self.item_type == "playlist":
            self.item_id = _swap(self.item_id, old, new)
        self.playlist_id = _swap(self.playlist_id, old, new)
        return (self.item_id, self.playlist_id) != before


class BulkEditOperation(Operation):
    """Operation for bulk edit changes (moves, reorders, renames, deletions)."""

    def __init__(self, api_client, changes: BulkEditChanges):
        """Initialize bulk edit operation.

        Args:
            api_client: YouTube API client
            changes: BulkEditChanges containing all changes to apply
        """
        super().__init__(f"Bulk edit: {changes.summary()}")
        self.api_client = api_client
        self.changes = changes
        self.applied_moves = []
        self.applied_reorders = []
        self.applied_deletions = []

    def execute(self) -> bool:
        """Execute bulk edit changes.

        Returns:
            True if successful (even partial), False if complete failure
        """
        success_count = 0
        total_operations = (len(self.changes.moves) + len(self.changes.reorders) +
                          len(self.changes.deletions))

        # Process deletions first
        for video, playlist_id in self.changes.deletions:
            try:
                self.api_client.remove_video_from_playlist(video.playlist_item_id)
                self.applied_deletions.append((video, playlist_id))
                success_count += 1
                logger.info(f"Deleted '{video.title}' from playlist")
            except _OPERATION_API_ERRORS as e:
                logger.error(f"Failed to delete '{video.title}': {e}")

        # Process moves
        for move in self.changes.moves:
            try:
                # Add to target
                new_item_id = self.api_client.add_video_to_playlist(
                    move.video.id,
                    move.target_playlist_id,
                    position=move.new_position
                )
                # Remove from source
                self.api_client.remove_video_from_playlist(
                    move.video.playlist_item_id
                )
                self.applied_moves.append((move, new_item_id))
                success_count += 1
                logger.info(f"Moved '{move.video.title}' to different playlist")
            except _OPERATION_API_ERRORS as e:
                logger.error(f"Failed to move '{move.video.title}': {e}")

        # Process reorders
        for reorder in sorted(self.changes.reorders, key=lambda r: r.new_position):
            try:
                self.api_client.update_video_position(
                    reorder.video.playlist_item_id,
                    reorder.playlist_id,
                    reorder.video.id,
                    reorder.new_position
                )
                self.applied_reorders.append(reorder)
                success_count += 1
                logger.info(f"Reordered '{reorder.video.title}' to position {reorder.new_position}")
            except _OPERATION_API_ERRORS as e:
                logger.error(f"Failed to reorder '{reorder.video.title}': {e}")

        self.executed = success_count > 0

        if self.executed:
            logger.info(f"Bulk edit completed: {success_count}/{total_operations} operations successful")

        return self.executed

    def undo(self) -> bool:
        """Undo bulk edit changes.

        Note: This is a best-effort undo. Some operations may not be fully reversible.

        Returns:
            True if undo attempted, False otherwise
        """
        if not self.executed:
            return False

        undo_count = 0

        # Undo reorders (restore original positions)
        for reorder in self.applied_reorders:
            try:
                self.api_client.update_video_position(
                    reorder.video.playlist_item_id,
                    reorder.playlist_id,
                    reorder.video.id,
                    reorder.old_position
                )
                undo_count += 1
                logger.info(f"Restored position of '{reorder.video.title}'")
            except _OPERATION_API_ERRORS as e:
                logger.error(f"Failed to restore position of '{reorder.video.title}': {e}")

        # Undo moves (move back to original playlist)
        for move, new_item_id in self.applied_moves:
            try:
                # Remove from target
                self.api_client.remove_video_from_playlist(new_item_id)
                # Add back to source
                self.api_client.add_video_to_playlist(
                    move.video.id,
                    move.source_playlist_id
                )
                undo_count += 1
                logger.info(f"Moved '{move.video.title}' back to original playlist")
            except _OPERATION_API_ERRORS as e:
                logger.error(f"Failed to move '{move.video.title}' back: {e}")

        # Undo deletions (re-add videos)
        for video, playlist_id in self.applied_deletions:
            try:
                self.api_client.add_video_to_playlist(
                    video.id,
                    playlist_id
                )
                undo_count += 1
                logger.info(f"Restored '{video.title}' to playlist")
            except _OPERATION_API_ERRORS as e:
                logger.error(f"Failed to restore '{video.title}': {e}")

        self.executed = False
        logger.info(f"Bulk edit undo completed: {undo_count} operations undone")

        return True

    def remap_playlist_id(self, old: str, new: str) -> bool:
        # applied_moves/applied_reorders hold these same VideoMove/VideoReorder objects.
        changed = (any(old in (m.source_playlist_id, m.target_playlist_id)
                       for m in self.changes.moves)
                   or any(r.playlist_id == old for r in self.changes.reorders)
                   or any(pid == old for pairs in (self.changes.deletions,
                                                   self.applied_deletions)
                          for _, pid in pairs))
        for move in self.changes.moves:
            move.source_playlist_id = _swap(move.source_playlist_id, old, new)
            move.target_playlist_id = _swap(move.target_playlist_id, old, new)
        for reorder in self.changes.reorders:
            reorder.playlist_id = _swap(reorder.playlist_id, old, new)
        for pairs in (self.changes.deletions, self.applied_deletions):
            pairs[:] = [(video, _swap(pid, old, new)) for video, pid in pairs]
        return changed


class DeleteVideosOperation(Operation):
    """Operation to delete videos from a playlist (with undo support)."""
    
    def __init__(self, api_client, playlist_id: str, videos: List[Video]):
        """Initialize delete videos operation.
        
        Args:
            api_client: YouTube API client
            playlist_id: ID of the playlist
            videos: List of videos to delete
        """
        video_count = len(videos)
        video_word = "video" if video_count == 1 else "videos"
        super().__init__(f"Delete {video_count} {video_word}")
        
        self.api_client = api_client
        self.playlist_id = playlist_id
        self.videos = videos
        self.deleted_videos_data = []  # Store video data for potential undo
        # Resume cursors (as in PasteOperation): removals done by the current execute() and
        # re-adds done by the current undo(). Each resets to 0 when its phase completes.
        self._removed = 0
        self._restored = 0

    def execute(self) -> bool:
        """Delete the videos from the playlist.

        Resumable: a retry after a part-way failure removes only the videos not yet removed.

        Returns:
            True if successful, False otherwise
        """
        try:
            if self._removed == 0:
                # Store video data before deletion for undo capability
                self.deleted_videos_data = [{
                    'video_id': video.id,
                    'playlist_item_id': video.playlist_item_id,
                    'position': video.position,
                    'title': video.title
                } for video in self.videos]

            while self._removed < len(self.videos):
                video = self.videos[self._removed]
                self.api_client.remove_video_from_playlist(video.playlist_item_id)
                logger.info(f"Deleted video '{video.title}' from playlist")
                self._removed += 1
            self._removed = 0

            self.executed = True
            return True
            
        except _OPERATION_API_ERRORS as e:
            logger.error(f"Failed to delete videos: {e}")
            return False
    
    def undo(self) -> bool:
        """Restore the deleted videos to the playlist.
        
        Note: This adds the videos back but may not preserve original positions.
        
        Returns:
            True if successful, False otherwise
        """
        if not self.executed:
            return False
            
        try:
            # Re-add videos to the playlist. Re-adding mints a NEW playlist item id, so
            # capture it back onto the video (as PasteOperation.undo does); otherwise a
            # redo would try to remove the now-invalid original id. A retry resumes after
            # the last re-add, so a part-way failure does not duplicate videos.
            while self._restored < len(self.videos):
                video = self.videos[self._restored]
                video_data = self.deleted_videos_data[self._restored]
                video.playlist_item_id = self.api_client.add_video_to_playlist(
                    video_data['video_id'],
                    self.playlist_id
                )
                logger.info(f"Restored video '{video_data['title']}' to playlist")
                self._restored += 1
            self._restored = 0

            self.executed = False
            return True

        except _OPERATION_API_ERRORS as e:
            logger.error(f"Failed to restore deleted videos: {e}")
            return False

    def remap_playlist_id(self, old: str, new: str) -> bool:
        changed = self.playlist_id == old
        self.playlist_id = _swap(self.playlist_id, old, new)
        return changed

    def progress(self) -> tuple[int, int]:
        return (self._restored if self.executed else self._removed), len(self.videos)

    def unfinished(self) -> Optional[str]:
        pid, vs = self.playlist_id, self.videos
        if self.executed:  # a part-way undo
            done = self._restored
            return _part_way("undo", [(f"re-added to {pid}", vs[:done]),
                                      (f"still removed from {pid}", vs[done:])]) if done else None
        done = self._removed  # a part-way redo
        return _part_way("redo", [(f"removed from {pid} again", vs[:done]),
                                  (f"still in {pid}", vs[done:])]) if done else None


class OperationStack:
    """Manages undo and redo stacks for operations."""
    
    def __init__(self, max_size: int = 100):
        """Initialize operation stack.
        
        Args:
            max_size: Maximum number of operations to keep in history
        """
        self.undo_stack: List[Operation] = []
        self.redo_stack: List[Operation] = []
        self.max_size = max_size
    
    def execute(self, operation: Operation) -> bool:
        """Execute an operation and add to undo stack.
        
        Args:
            operation: Operation to execute
            
        Returns:
            True if successful, False otherwise
        """
        if operation.execute():
            self.record(operation)
            return True
        return False

    def record(self, operation: Operation) -> None:
        """Add an operation that has ALREADY been executed to the undo stack.

        For callers that make the API call themselves (the MCP server, so the call's
        exceptions reach its error contract) and then build the matching operation.

        Raises:
            ValueError: if the operation is not marked executed (it could not be undone).
        """
        if not operation.executed:
            raise ValueError(f"Cannot record an operation that has not run: {operation}")
        self.undo_stack.append(operation)

        # Limit stack size
        if len(self.undo_stack) > self.max_size:
            self.undo_stack.pop(0)

        # Clear redo stack (new operation invalidates redo history)
        self.redo_stack.clear()

        logger.debug(f"Operation recorded: {operation}")
    
    def undo(self) -> Optional[Operation]:
        """Undo the last operation.
        
        Returns:
            The undone operation, or None if nothing to undo
        """
        if not self.undo_stack:
            return None
        
        operation = self.undo_stack.pop()
        try:
            undone = operation.undo()
        except BaseException:
            # An error the operation does not catch (a bug, or e.g. ValueError "playlist
            # not found"): keep the op where it was rather than drop it from both stacks.
            self.undo_stack.append(operation)
            raise
        if undone:
            self.redo_stack.append(operation)
            logger.debug(f"Operation undone: {operation}")
            return operation
        else:
            # Failed to undo, put it back
            self.undo_stack.append(operation)
            return None
    
    def redo(self) -> Optional[Operation]:
        """Redo the last undone operation.
        
        Returns:
            The redone operation, or None if nothing to redo
        """
        if not self.redo_stack:
            return None
        
        operation = self.redo_stack.pop()
        is_create = isinstance(operation, CreatePlaylistOperation)
        old_playlist_id = operation.created_playlist_id if is_create else None
        try:
            redone = operation.execute()
        except BaseException:
            self.redo_stack.append(operation)  # as in undo(): never lose the op
            raise
        if redone:
            self.undo_stack.append(operation)
            logger.debug(f"Operation redone: {operation}")
            new_playlist_id = operation.created_playlist_id if is_create else None
            if old_playlist_id and new_playlist_id != old_playlist_id:
                # Re-creating minted a new id. Every entry newer than the create is still on
                # the redo stack (none older can name it): point them at the new playlist.
                changed = sum(later.remap_playlist_id(old_playlist_id, new_playlist_id)
                              for later in self.redo_stack)
                logger.info(f"Redone create moved playlist {old_playlist_id} -> "
                            f"{new_playlist_id}; remapped {changed} of {len(self.redo_stack)} "
                            f"redo entries")
            return operation
        else:
            # Failed to redo, put it back
            self.redo_stack.append(operation)
            return None
    
    def discard(self, redo: bool = False) -> Optional[Operation]:
        """Drop the top entry of the undo (or redo) stack WITHOUT touching YouTube.

        For an entry whose undo/redo always fails and so blocks every older entry. Whatever
        the operation (or a part-way undo/redo of it) did stays as it is; a part-way state
        (Operation.unfinished, naming the video ids) is logged here at warning level.

        Returns:
            The discarded operation, or None if that stack is empty
        """
        stack = self.redo_stack if redo else self.undo_stack
        if not stack:
            return None
        operation = stack.pop()
        unfinished = operation.unfinished()
        logger.warning(f"Discarded from the {'redo' if redo else 'undo'} history "
                       f"without changing YouTube: {operation}"
                       + (f"; it was left at a {unfinished}" if unfinished else ""))
        return operation

    def can_undo(self) -> bool:
        """Check if undo is available."""
        return len(self.undo_stack) > 0
    
    def can_redo(self) -> bool:
        """Check if redo is available."""
        return len(self.redo_stack) > 0
    
    def get_undo_description(self) -> Optional[str]:
        """Get description of operation that would be undone."""
        if self.undo_stack:
            return str(self.undo_stack[-1])
        return None
    
    def get_redo_description(self) -> Optional[str]:
        """Get description of operation that would be redone."""
        if self.redo_stack:
            return str(self.redo_stack[-1])
        return None
    
    def clear(self) -> None:
        """Clear all operation history."""
        self.undo_stack.clear()
        self.redo_stack.clear()
        logger.debug("Operation history cleared")
    
    def get_history_size(self) -> Dict[str, int]:
        """Get the size of undo/redo stacks."""
        return {
            "undo": len(self.undo_stack),
            "redo": len(self.redo_stack)
        }