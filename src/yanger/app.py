"""Main YouTube Ranger TUI application.

Coordinates the overall application flow and UI components.
"""
# Created: 2025-08-03

import asyncio
import inspect
import math
import random
import sqlite3
from datetime import datetime
from pathlib import Path
from typing import Dict, Optional, List
import logging

from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.containers import Container, Horizontal, Vertical
from textual.widgets import Header, Static
from textual.reactive import reactive
from textual import events

from .auth import YouTubeAuth
from .api_client import YouTubeAPIClient
from .models import Playlist, Video, Clipboard, PrivacyStatus
from .ui.miller_view import MillerView, PlaylistSelected, VideoSelected, MarksChanged, SearchStatusUpdate, SortMenuRequest
from .ui.status_bar import StatusBar
from .ui.markup import escape_markup
from .ui.help_overlay import HelpOverlay
from .ui.command_input import CommandInput, parse_command
from .ui.playlist_creation_modal import PlaylistCreationModal, PlaylistCreated
from .ui.rename_modal import RenameModal, ItemRenamed
from .ui.confirmation_modal import ConfirmationModal, ConfirmationResult
from .ui.bulkedit_preview import BulkEditPreview, BulkEditConfirmed, BulkEditCancelled
from .cache import PersistentCache
from .keybindings import registry, KeySequenceMatcher, MatchResult, load_keybinding_overrides
from .config import paths, settable
from .config.settings import load_settings, save_user_setting
from .core.transcript_command import (
    build_command,
    resolve_transcript_command,
    run_transcript_command,
)
from .core.transcript_fetcher import describe_attempts, fetch_gap
# The pause between two fetches of a paced transcript batch (tests record it instead).
_pace_sleep = asyncio.sleep

from .core.custom_command import (
    load_command_registry, run_command, resolve_commands, build_stdin, shadowing_env_var,
    TRANSCRIPT_COMMAND_NAME,
)
from .operation_history import OperationStack, PasteOperation, CreatePlaylistOperation, RenameOperation, DeleteVideosOperation, BulkEditOperation
from .command_logger import CommandLogger
from .export import PlaylistExporter
from .bulkedit import BulkEditor


logger = logging.getLogger(__name__)

# `:run` prompts for confirmation before executing a custom command on more than this many
# videos (running user shell against a big selection deserves a look-before-you-leap).
RUN_CONFIRM_THRESHOLD = 5


def _load_run_registry(settings, transcript_override: Optional[str]):
    """The `:run` registry and the resolved transcript template it was built with.

    Shared by `:run` and its Tab-completion (H.10) so both always see the same command names.
    """
    transcript_template = resolve_transcript_command(settings, runtime_override=transcript_override)
    registry = load_command_registry(settings, transcript_template=transcript_template)
    return registry, transcript_template


# SEQUENCE-kind action id -> the key it forwards to MillerView.handle_key. Navigation and the
# column-local keys reuse the miller view's own handling (and guards) under its canonical key,
# whatever key the user bound the action to.
_MILLER_KEY_ACTIONS = {
    "move_left": "h", "move_down": "j", "move_up": "k", "move_right": "l",
    "go_top": "g", "go_bottom": "G", "select": "enter", "page_up": "pageup",
    "page_down": "pagedown", "toggle_mark": "space", "visual_mode": "V",
    "invert_selection": "v", "next_match": "n", "prev_match": "N", "cancel": "escape",
    "sort_menu": "o",
}

# SEQUENCE-kind action id -> (app method name, args). Resolved with getattr at call time, and
# awaited only when the handler is async (the handlers are a mix of sync and async).
_APP_KEY_ACTIONS = {
    "refresh_all": ("action_refresh_all", ()),
    "new_playlist": ("action_new_playlist", ()),
    "delete_playlist": ("handle_delete_playlist", ()),
    "rename": ("action_rename", ()),
    "undo": ("action_undo", ()),
    "unmark_all": ("_unmark_all_videos", ()),
    "visual_unmark": ("_enter_visual_unmark", ()),
    "cut": ("execute_ranger_command", ("d",)),
    "copy": ("execute_ranger_command", ("y",)),
    "yank_name": ("yank_to_clipboard", ("name",)),
    "yank_link": ("yank_to_clipboard", ("link",)),
    "yank_transcript": ("yank_transcript", ()),
    "paste": ("execute_ranger_command", ("p",)),
    "delete_videos": ("handle_delete_videos", ()),
    "bulk_edit": ("execute_bulkedit", ()),
    "fetch_transcript": ("fetch_transcripts_for_selection", ()),
    "toggle_auto_transcript": ("toggle_auto_fetch_transcript", ()),
    "export_transcript": ("export_transcript", ()),
}


# Textual's keymap (Binding.id + App.set_keymap) rebinds BINDINGS keys from keybindings.yaml.
# Checked at runtime, not trusted to the pyproject pin: without it, BINDING-kind overrides are
# refused with a warning and the defaults stay.
_KEYMAP_SUPPORTED = "id" in getattr(Binding, "__dataclass_fields__", {}) and hasattr(App, "set_keymap")


def _binding(key: str, action: str, description: str, **kwargs) -> Binding:
    """A Binding whose id is its action (= the registry's action id), so set_keymap can rebind it."""
    if _KEYMAP_SUPPORTED:
        kwargs["id"] = action
    return Binding(key, action, description, **kwargs)


def _key_token(event: events.Key) -> str:
    """The registry token for a keypress: the character itself when it is a single printable
    non-space character ("?", "G"), otherwise Textual's key name ("space", "up", "ctrl+r")."""
    char = event.character
    if char and len(char) == 1 and char.isprintable() and not char.isspace():
        return char
    return event.key


# Videos listed by :grep (each up to SEARCH_HITS_PER_VIDEO hits), so its toast stays short.
GREP_VIDEO_LIMIT = 5


class YouTubeRangerApp(App):
    """Main application class for YouTube Ranger."""
    
    CSS_PATH = "app.tcss"
    TITLE = "YouTube Ranger"
    SUB_TITLE = "Navigate playlists like files"
    
    # Keybindings
    BINDINGS = [
        _binding("q", "quit", "Quit", priority=True),
        _binding("?", "help", "Help"),
        _binding(":", "command_mode", "Command"),
        _binding("/", "search", "Search"),
        _binding("r", "open_in_browser", "Open in Browser"),
        # 'u' is intentionally NOT a binding: it's a ranger-style prefix handled
        # in on_key (uv = unmark all, uV = visual unmark, bare u = undo). A
        # binding would fire undo before the follow-up key, making uv/uV unreachable.
        _binding("U", "redo", "Redo"),
        _binding("ctrl+r", "refresh", "Refresh"),
        # refresh_all is reached via 'gR' in on_key, NOT a Binding: terminals can't
        # deliver the Ctrl+Shift+R chord, so advertising it in the footer/palette was
        # misleading (Tier 0.7).
        _binding("ctrl+q", "force_quit", "Force Quit", show=False),
    ]
    
    # Reactive attributes
    command_mode = reactive(False)
    
    def __init__(self, 
                 config_dir: Optional[Path] = None,
                 use_cache: bool = True,
                 log_file: Optional[str] = None,
                 log_level: str = "INFO"):
        """Initialize the application.
        
        Args:
            config_dir: Configuration directory path
            use_cache: Whether to use offline cache
            log_file: Optional path to log file for command logging
            log_level: Log level for command logging
        """
        super().__init__()
        
        self.config_dir = config_dir or paths.config_dir()
        self.use_cache = use_cache
        
        # Initialize command logger if a real log-file path was specified. The isinstance guard
        # is defensive: only a str/Path should ever init the logger (a truthy non-path like a
        # Click Sentinel would otherwise raise inside CommandLogger).
        self.command_logger: Optional[CommandLogger] = None
        if log_file and isinstance(log_file, (str, Path)):
            try:
                self.command_logger = CommandLogger(log_file, log_level)
                logger.info(f"Command logging enabled to {log_file}")
            except Exception as e:
                logger.warning(f"Failed to initialize command logger: {e}")
        
        # Core components (initialized in on_mount)
        self.auth: Optional[YouTubeAuth] = None
        self.api_client: Optional[YouTubeAPIClient] = None
        self._clipboard = Clipboard()
        self._operation_stack = OperationStack()
        self._cache = PersistentCache()  # Persistent SQLite cache
        self.offline_mode = False  # Track if running in offline mode
        self.bulk_editor: Optional[BulkEditor] = None  # Initialized when API is ready
        
        # Data
        self.playlists: List[Playlist] = []
        self.current_playlist: Optional[Playlist] = None
        self.current_videos: List[Video] = []
        self.current_video: Optional[Video] = None
        # Runtime override from `:set transcript_command` — must beat the env var
        # (precedence: :set > YANGER_TRANSCRIPT_COMMAND > YAML).
        self._transcript_command_override: Optional[str] = None
        self.unfiltered_videos: List[Video] = []  # Original videos before filtering
        self._transcript_worker = None  # the paced marked-video transcript fetch (g t)
        self.playlists_loaded: bool = False  # Track if playlists have been loaded
        
        # Settings. Config problems (a removed key, a bad value) are logged now and shown
        # once in on_mount, next to the keybinding warnings: a log line is invisible here.
        self._config_warnings: List[str] = []
        self.settings = load_settings(warnings=self._config_warnings)
        
        # User key overrides (roadmap 3.5). Applied on every construction, which also resets
        # the process-global registry; warnings are logged now and shown once in on_mount.
        overrides, self._keybinding_warnings = load_keybinding_overrides(
            self.config_dir / "keybindings.yaml")
        self._keybinding_warnings += registry.apply_overrides(
            overrides, rebind_bindings=_KEYMAP_SUPPORTED)
        for warning in self._keybinding_warnings:
            logger.warning(warning)

        # Ranger command state
        self._pending_sort: bool = False
        # SEQUENCE-kind keys (gn, dd, u*, hjkl...) dispatch through the registry's matcher.
        self._key_matcher = KeySequenceMatcher(registry.sequence_bindings())
        # Armed while a prefix that is also an action (bare 'u' = undo) waits for a follow-up.
        self._pending_key_timer = None
        
        # UI components
        self.miller_view: Optional[MillerView] = None
        self.status_bar: Optional[StatusBar] = None
        self.command_input: Optional[CommandInput] = None
        
    def compose(self) -> ComposeResult:
        """Create the application layout."""
        yield Header()
        
        # Main content area
        with Container(id="main-container"):
            # Miller view will be added here
            yield Static("Initializing...", id="loading-message")
        
        # Command input (hidden by default, docked at bottom)
        self.command_input = CommandInput(
            on_submit=lambda cmd: self.call_later(self.execute_command, cmd),
            on_cancel=self.cancel_command,
            run_names=lambda: _load_run_registry(  # H.10: Tab-complete `:run <name>`
                self.settings, self._transcript_command_override
            )[0],
            id="command-input"
        )
        yield self.command_input
        
        # Status bar at bottom (below command input when visible)
        yield StatusBar(id="status-bar",
                        warning_threshold=self.settings.youtube.quota_warning_threshold,
                        critical_threshold=self.settings.youtube.quota_critical_threshold)

        # Help is a ModalScreen pushed on demand (see action_help), not an embedded widget.
    
    @staticmethod
    def _resolve_colorscheme_theme(colorscheme: str, available_themes) -> Optional[str]:
        """Map a configured colorscheme to a Textual native theme name (Tier 0.11).

        Returns the theme to apply, or None to keep Textual's built-in default. "default"
        and unknown names (e.g. a config typo) return None so startup can never crash on
        an invalid theme. Textual ships nord/gruvbox/dracula/etc., so `colorscheme: nord`
        just works — closing the previously-dead colorscheme config string.
        """
        if colorscheme and colorscheme != "default" and colorscheme in available_themes:
            return colorscheme
        return None

    def _apply_colorscheme(self) -> None:
        """Apply settings.ui.colorscheme to Textual's native theme system, if available.

        `available_themes` was added in Textual 0.86; an OLDER *installed* Textual raises
        AttributeError here and would crash startup (the pyproject `>=0.86` pin does NOT upgrade
        an already-installed environment). Guard at runtime and degrade to the built-in theme.
        """
        try:
            available_themes = self.available_themes
        except AttributeError:
            available_themes = {}
        theme = self._resolve_colorscheme_theme(
            getattr(self.settings.ui, "colorscheme", "default"), available_themes
        )
        if theme:
            self.theme = theme

    async def on_mount(self) -> None:
        """Initialize the application after mounting."""
        self._apply_colorscheme()
        keymap = registry.binding_keymap()  # empty unless _KEYMAP_SUPPORTED (see __init__)
        if keymap:
            self.set_keymap(keymap)
        for warning in self._config_warnings + self._keybinding_warnings:
            self.notify(escape_markup(warning), severity="warning", timeout=10)
        try:
            # Best-effort: ensure our CSS is loaded even when running from a
            # different working directory (e.g. editable installs, tests)
            try:
                from pathlib import Path as _Path
                candidates = [
                    _Path(__file__).with_name("app.tcss"),
                    _Path.cwd() / "src" / "yanger" / "app.tcss",
                    _Path.cwd() / "app.tcss",
                ]
                for css_path in candidates:
                    if css_path.is_file():
                        # Merge/override any existing stylesheet rules
                        self.stylesheet.read(css_path)
                        break
            except Exception:
                # Non-fatal; proceed with defaults if stylesheet can't be read
                pass

            # Setup authentication
            await self.setup_authentication()
            
            # Create miller view
            loading_msg = self.query_one("#loading-message")
            await loading_msg.remove()
            
            container = self.query_one("#main-container")
            self.miller_view = MillerView(cache=self._cache, settings=self.settings, id="miller-view")
            await container.mount(self.miller_view)
            
            # Get status bar reference
            self.status_bar = self.query_one("#status-bar", StatusBar)
            
            # Handle offline mode
            if self.offline_mode:
                # Load only virtual playlists in offline mode
                self._append_virtual_playlists()
                if self.miller_view and self.playlists:
                    await self.miller_view.set_playlists(self.playlists)
                if self.status_bar:
                    self.status_bar.update_status(
                        f"Offline Mode - {len(self.playlists)} virtual playlists",
                        "OFFLINE"
                    )
            # Check if we should load playlists on startup
            elif self.settings.cache.load_on_startup:
                await self.load_playlists()
            else:
                # Show empty state with instructions
                if self.status_bar:
                    self.status_bar.update_status(
                        "Press Ctrl+R to load playlists",
                        f"{self.api_client.get_quota_remaining() if self.api_client else 10000}/10000"
                    )
                self.notify("Press Ctrl+R to load playlists", timeout=5)
            
        except Exception as e:
            logger.error(f"Error during initialization: {e}")
            self.notify(f"Initialization error: {escape_markup(str(e))}", severity="error")
            self.exit(1)
    
    def _append_virtual_playlists(self) -> None:
        """Load and append virtual playlists from database."""
        try:
            virtual_playlists = self._cache.get_virtual_playlists()
            
            # Filter to only show Watch Later and History by default
            # Unless show_all_virtual_playlists is enabled
            show_all = getattr(self.settings.cache, 'show_all_virtual_playlists', False)
            
            for vp in virtual_playlists:
                # Only show Watch Later and History unless show_all is True
                if not show_all and vp['title'] not in ['Watch Later (Imported)', 'History (Imported)']:
                    continue
                    
                playlist = Playlist(
                    id=f"virtual_{vp['id']}",
                    title=f"💾 {vp['title']}",
                    description=f"{vp['description']} (Virtual playlist from {vp['source']})",
                    item_count=vp['video_count'],
                    is_virtual=True,
                    is_special=True,  # Prevent YouTube sync operations
                    source=vp['source'],
                    imported_at=vp.get('imported_at'),
                    privacy_status=PrivacyStatus.PRIVATE
                )
                self.playlists.append(playlist)
            
            if virtual_playlists:
                shown = len([vp for vp in virtual_playlists 
                           if show_all or vp['title'] in ['Watch Later (Imported)', 'History (Imported)']])
                logger.debug(f"Added {shown} virtual playlists (total: {len(virtual_playlists)})")
        except Exception as e:
            logger.warning(f"Could not load virtual playlists: {e}")
    
    def _append_special_playlists(self) -> None:
        """Append special playlists (Watch Later, History) to the playlist list.
        
        Note: As of 2024, YouTube API v3 no longer provides access to Watch Later (WL)
        or History (HL) playlist contents. These are shown for awareness but will
        appear empty when accessed.
        """
        # Define special playlists with notes about limitations
        special_playlists = [
            Playlist(
                id="WL",
                title="📌 Watch Later (API Limited)",
                description="Watch Later playlist - API access restricted by YouTube since 2016",
                channel_title="YouTube",
                is_special=True,
                privacy_status=PrivacyStatus.PRIVATE,
                item_count=0  # Will always be 0 due to API restrictions
            ),
            Playlist(
                id="HL",
                title="📜 History (Not Available)",
                description="Watch History - No longer available via API. Use Google Takeout instead",
                channel_title="YouTube",
                is_special=True,
                privacy_status=PrivacyStatus.PRIVATE,
                item_count=0  # Not accessible via API
            ),
        ]
        
        # Remove any existing special playlists to avoid duplicates
        self.playlists = [p for p in self.playlists if not p.is_special]
        
        # Add special playlists at the end
        self.playlists.extend(special_playlists)
        logger.debug(f"Added {len(special_playlists)} special playlists (with API limitations)")
    
    async def setup_authentication(self) -> None:
        """Setup YouTube API authentication."""
        try:
            self.auth = YouTubeAuth()
            self.auth.authenticate()
            # Share the quota counter with the MCP process via the SQLite cache.
            self.api_client = YouTubeAPIClient(self.auth, quota_store=self._cache)
            self.offline_mode = False

            # Initialize bulk editor with API client
            self.bulk_editor = BulkEditor(self.api_client)
            
        except FileNotFoundError:
            self.notify(
                "OAuth2 credentials not found. Running in offline mode (virtual playlists only).\n"
                "Run 'yanger auth' to setup YouTube access.",
                severity="warning",
                timeout=10
            )
            self.offline_mode = True
            self.api_client = None
        except Exception as e:
            self.notify(
                f"Authentication error: {escape_markup(str(e))}\n"
                "Running in offline mode (virtual playlists only).\n"
                "Run 'yanger auth' to re-authenticate.",
                severity="warning",
                timeout=10
            )
            self.offline_mode = True
            self.api_client = None
    
    async def load_playlists(self, force_refresh: bool = False) -> None:
        """Load user's playlists.
        
        Args:
            force_refresh: Force refresh from API even if cached
        """
        if not self.api_client:
            # In offline mode, just load virtual playlists
            if self.offline_mode:
                self._append_virtual_playlists()
                if self.miller_view:
                    await self.miller_view.set_playlists(self.playlists)
                if self.status_bar:
                    self.status_bar.update_status(
                        f"Offline Mode - {len(self.playlists)} virtual playlists",
                        "OFFLINE"
                    )
            return
        
        # Mark that we've loaded playlists at least once
        self.playlists_loaded = True
            
        try:
            # Try to load from cache first
            if not force_refresh:
                cached_playlists = self._cache.get_playlists()
                if cached_playlists:
                    self.playlists = cached_playlists
                    
                    # Append special playlists
                    self._append_special_playlists()
                    
                    # Append virtual playlists
                    self._append_virtual_playlists()
                    
                    # Update UI immediately with cached data
                    if self.miller_view:
                        await self.miller_view.set_playlists(self.playlists)
                    
                    # Update status
                    if self.status_bar:
                        self.status_bar.update_status(
                            escape_markup(f"Loaded {len(self.playlists)} playlists [cached]"),
                            f"{self.api_client.get_quota_remaining()}/10000"
                        )
                    
                    logger.debug(f"Loaded {len(self.playlists)} playlists from cache")
                    return
            
            # Show loading state only when fetching from API
            if self.miller_view:
                await self.miller_view.show_loading_playlists()
            
            # Create progress callback for pagination
            def update_progress(page: int, total: int):
                """Update loading progress for paginated playlist fetching."""
                if self.status_bar:
                    self.status_bar.update_status(
                        f"Loading playlists: page {page}, {total} so far...",
                        f"Quota: {self.api_client.get_quota_remaining()}/10000"
                    )
            
            # Load playlists from API (without special playlists to avoid caching them)
            self.playlists = await asyncio.to_thread(
                self.api_client.get_playlists,
                True,  # mine
                None,  # channel_id
                50,    # max_results per page
                False,  # Don't include special playlists from API
                update_progress  # progress callback
            )
            
            # Cache the regular playlists (not special ones)
            self._cache.set_playlists(self.playlists)
            
            # Now append special playlists after caching
            self._append_special_playlists()
            
            # Append virtual playlists
            self._append_virtual_playlists()
            
            # Update UI
            if self.miller_view:
                await self.miller_view.set_playlists(self.playlists)
            
            # Update status
            if self.status_bar:
                quota_info = f"{self.api_client.get_quota_remaining()}/10000"
                self.status_bar.update_status(
                    f"Loaded {len(self.playlists)} playlists",
                    quota_info
                )
                
        except Exception as e:
            logger.error(f"Error loading playlists: {e}")
            self.notify(f"Failed to load playlists: {escape_markup(str(e))}", severity="error")
            # Log error
            if self.command_logger:
                self.command_logger.log_error(str(e), "load_playlists")
    
    def _adjust_item_count(self, playlist_id: str, delta: int) -> None:
        """Move a real playlist's video count by delta: in memory, in the cache, on screen."""
        playlist = next((p for p in self.playlists if p.id == playlist_id), None)
        if playlist is None or playlist.is_virtual or playlist.is_special:
            return  # not in the column (virtual/special counts are not YouTube's)
        playlist.item_count = max(0, playlist.item_count + delta)
        self._cache.set_playlists([playlist])
        if self.miller_view and self.miller_view.playlist_column:
            self.miller_view.playlist_column.refresh_counts()

    async def refresh_playlist_list(self) -> None:
        """Helper method to refresh the playlist list.
        
        This invalidates the cache and forces a fresh fetch from the API.
        Use this after operations that modify the playlist list itself.
        """
        self._cache.invalidate_playlists_cache()
        await self.load_playlists(force_refresh=True)
    
    async def load_playlist_videos(self, playlist: Playlist, force_refresh: bool = False,
                                   auto_fetch: bool = True) -> None:
        """Load videos for a specific playlist.
        
        Args:
            playlist: Playlist to load videos for
            force_refresh: Force refresh from API even if cached
            auto_fetch: For a virtual playlist, start one metadata batch. The reloads
                after a metadata fetch pass False, so a fetch never starts another
                (each reload used to, and on videos YouTube no longer has, that looped).
        """
        # Track the selected playlist for ALL types up-front. Every branch below
        # (virtual / WL / HL / cached) returns early, so setting it here is the
        # only place guaranteed to run — otherwise gd/:export/:stats/open-in-browser
        # would act on the previously-selected real playlist (delete-wrong-playlist).
        self.current_playlist = playlist

        try:
            # Virtual playlists are served entirely from the local cache (Takeout
            # imports etc.) and need NO api_client. Handle them BEFORE the
            # api_client guard below: offline mode is the ONLY mode they're shown
            # in, so gating them on api_client made them always render 0 videos.
            if playlist.is_virtual:
                # Load videos from virtual playlist database
                if playlist.id.startswith("virtual_"):
                    virtual_id = playlist.id.replace("virtual_", "")
                    videos_data = self._cache.get_virtual_videos(virtual_id)
                    
                    # Convert to Video objects
                    self.current_videos = []
                    for v in videos_data:
                        # Use video ID as fallback if title is empty
                        title = (v.get('title') or '').strip()
                        if not title:
                            title = f"[Video: {v['video_id']}]"
                        
                        channel = (v.get('channel_title') or '').strip()
                        if not channel:
                            channel = 'Unknown Channel'
                        
                        video = Video(
                            id=v['video_id'],
                            playlist_item_id=f"virtual_{v['video_id']}",
                            title=title,
                            channel_title=channel,
                            position=v.get('position', 0)
                        )
                        self.current_videos.append(video)
                    
                    self.unfiltered_videos = self.current_videos.copy()
                    
                    # Update UI
                    if self.miller_view:
                        await self.miller_view.set_videos(self.current_videos)
                    
                    # Update status
                    if self.status_bar:
                        self.status_bar.update_status(
                            f"Loaded {len(self.current_videos)} videos from virtual playlist",
                            "Virtual"
                        )
                    
                    # One metadata batch per open, chosen by the cache's rule (never asked,
                    # or no category), so videos YouTube no longer has are not asked again.
                    # Without the API (not signed in) nothing is promised.
                    if (auto_fetch and self.api_client
                            and self.settings.cache.auto_fetch_metadata):
                        batch = self._cache.get_virtual_videos_without_metadata(
                            playlist_id=virtual_id,
                            limit=self.settings.cache.auto_fetch_batch_size)
                        if batch:
                            self.notify(
                                f"Auto-fetching metadata for {len(batch)} videos (press 'M' to fetch all)...",
                                timeout=3
                            )
                            self.call_later(self._auto_fetch_metadata_batch, batch, virtual_id)
                    
                    self.notify(f"Loaded {len(self.current_videos)} videos from {escape_markup(playlist.title)}", timeout=2)
                    return

            # Everything past here needs the live API; offline mode stops here.
            if not self.api_client:
                return

            # Check if this is a restricted special playlist
            if playlist.id == "WL":
                self.notify(
                    "Watch Later playlist is restricted by YouTube API since 2016. Cannot retrieve videos.",
                    severity="warning",
                    timeout=5
                )
                self.current_videos = []
                if self.miller_view:
                    await self.miller_view.set_videos([])
                return
            elif playlist.id == "HL":
                self.notify(
                    "History playlist is not available via API. Use Google Takeout to export your watch history.",
                    severity="warning",
                    timeout=5
                )
                self.current_videos = []
                if self.miller_view:
                    await self.miller_view.set_videos([])
                return

            # (current_playlist already set at the top of this method)

            # Check cache first (unless force refresh)
            if not force_refresh:
                cached_videos = self._cache.get_videos(playlist.id)
                if cached_videos is not None:
                    # Use cached data
                    self.current_videos = cached_videos
                    self.unfiltered_videos = cached_videos.copy()
                    
                    # Update UI immediately
                    if self.miller_view:
                        await self.miller_view.set_videos(self.current_videos)
                    
                    # Update status
                    if self.status_bar:
                        self.status_bar.update_context(
                            escape_markup(f"{playlist.title} ({len(self.current_videos)} videos) [cached]")
                        )
                        
                    logger.debug(f"Loaded {len(cached_videos)} videos from cache for {playlist.title}")
                    return
            
            # Check if this is a large playlist (>50 videos)
            is_large_playlist = playlist.item_count > 50
            if is_large_playlist:
                logger.info(f"Large playlist detected: {playlist.title} has {playlist.item_count} videos")
                # Show loading state with progress for large playlists
                if self.miller_view:
                    await self.miller_view.show_loading_videos(
                        f"Loading {playlist.item_count} videos..."
                    )
            else:
                # Show loading state only when fetching from API
                if self.miller_view:
                    await self.miller_view.show_loading_videos()
            
            # Create progress callback for pagination
            def update_progress(loaded: int, total: int):
                """Update loading progress for paginated requests."""
                if self.status_bar:
                    self.status_bar.update_status(
                        f"Loading videos: {loaded}/{total}",
                        f"Quota: {self.api_client.get_quota_remaining()}/10000"
                    )
                # Also update the loading message
                if self.miller_view and is_large_playlist:
                    self.call_later(
                        self.miller_view.show_loading_videos,
                        f"Loading videos... {loaded}/{total}"
                    )
            
            # Load videos from API with progress callback for large playlists
            self.current_videos = await asyncio.to_thread(
                self.api_client.get_playlist_items,
                playlist.id,
                50,  # max_results per page
                update_progress if is_large_playlist else None
            )
            self.unfiltered_videos = self.current_videos.copy()
            
            # Cache the results
            self._cache.set_videos(playlist.id, self.current_videos)
            
            # Update UI
            if self.miller_view:
                await self.miller_view.set_videos(self.current_videos)
            
            # Update status
            if self.status_bar:
                quota_info = f"{self.api_client.get_quota_remaining()}/10000"
                self.status_bar.update_context(
                    f"{escape_markup(playlist.title)} ({len(self.current_videos)} videos)"
                )
                self.status_bar.update_status("", quota_info)
                
        except Exception as e:
            logger.error(f"Error loading videos: {e}")
            self.notify(f"Failed to load videos: {escape_markup(str(e))}", severity="error")
    
    def check_action(self, action: str, parameters):  # type: ignore[override]
        """Gate global bindings while a modal/pushed screen is open.

        The 'quit' binding is priority=True, so Textual fires it BEFORE the key
        is forwarded to the active screen — meaning a child modal's event.stop()
        cannot block it. Disable 'quit' whenever a screen is pushed on top of the
        base screen so 'q' can't quit the app mid-confirmation.
        """
        if action == "quit" and len(self.screen_stack) > 1:
            return False
        return True

    def action_quit(self) -> None:
        """Quit the application."""
        if self.command_logger:
            self.command_logger.log_action("quit")
        self.exit(0)
    
    def action_force_quit(self) -> None:
        """Force quit without confirmation."""
        self.exit(0)
    
    async def action_refresh(self) -> None:
        """Refresh current view (Ctrl+R)."""
        if self.offline_mode:
            self.notify("Cannot refresh in offline mode. Run 'yanger auth' to re-authenticate.", 
                       severity="warning", timeout=5)
            return
            
        if not self.playlists_loaded:
            # First time loading playlists - use cache if available
            await self.load_playlists(force_refresh=False)
            self.notify("Loaded playlists", timeout=2)
        elif self.current_playlist:
            # Force refresh current playlist from API
            await self.load_playlist_videos(self.current_playlist, force_refresh=True)
            self.notify(f"Refreshed {escape_markup(self.current_playlist.title)}", timeout=2)
        else:
            # Force refresh playlist list
            await self.load_playlists(force_refresh=True)
            self.notify("Refreshed playlists", timeout=2)
    
    async def action_refresh_all(self) -> None:
        """Refresh all playlists (Ctrl+Shift+R)."""
        if self.offline_mode:
            self.notify("Cannot refresh in offline mode. Run 'yanger auth' to re-authenticate.", 
                       severity="warning", timeout=5)
            return
            
        # Clear entire cache
        self._cache.clear()
        
        # Reload playlists from API
        await self.load_playlists(force_refresh=True)
        
        # If we have a current playlist, reload its videos too
        if self.current_playlist:
            await self.load_playlist_videos(self.current_playlist, force_refresh=True)
        
        self.notify("Refreshed all playlists", timeout=3)
    
    def action_help(self) -> None:
        """Show help overlay."""
        if self.command_logger:
            self.command_logger.log_action("show_help")
        self.push_screen(HelpOverlay())
    
    def action_open_in_browser(self) -> None:
        """Open selected video(s) or playlist in browser."""
        import webbrowser
        
        if not self.miller_view:
            return
        
        # Log the action
        if self.command_logger:
            self.command_logger.log_action("open_in_browser")
        
        urls_to_open = []
        
        # Check if we have marked videos
        if self.miller_view.video_column:
            marked_videos = self.miller_view.video_column.get_marked_videos()
            
            if marked_videos:
                # Open marked videos (limit to 10 to prevent browser overwhelm)
                if len(marked_videos) > 10:
                    self.notify(
                        f"Opening first 10 of {len(marked_videos)} marked videos (browser tab limit)",
                        severity="warning",
                        timeout=3
                    )
                    marked_videos = marked_videos[:10]
                
                for video in marked_videos:
                    urls_to_open.append(f"https://www.youtube.com/watch?v={video.id}")
                
                # Open URLs
                for url in urls_to_open:
                    webbrowser.open(url)
                
                self.notify(f"Opened {len(urls_to_open)} videos in browser", timeout=2)
                return
            
            # No marked videos - open current video
            if (self.miller_view.video_column.selected_index >= 0 and 
                self.miller_view.video_column.selected_index < len(self.miller_view.video_column.videos)):
                
                video = self.miller_view.video_column.videos[self.miller_view.video_column.selected_index]
                url = f"https://www.youtube.com/watch?v={video.id}"
                webbrowser.open(url)
                self.notify(f"Opened video in browser: {escape_markup(video.title)}", timeout=2)
                return
        
        # Check if we're in playlist column
        if self.miller_view.playlist_column and self.current_playlist:
            # Check if it's a virtual playlist
            if self.current_playlist.is_virtual:
                self.notify(
                    "Virtual playlists cannot be opened on YouTube (local only)",
                    severity="warning",
                    timeout=3
                )
                return
            
            # Check for special playlists with restrictions
            if self.current_playlist.id in ["WL", "HL"]:
                if self.current_playlist.id == "WL":
                    # Watch Later has a special URL
                    url = "https://www.youtube.com/playlist?list=WL"
                else:
                    self.notify(
                        "History playlist cannot be opened directly on YouTube",
                        severity="warning",
                        timeout=3
                    )
                    return
            else:
                # Regular playlist
                url = f"https://www.youtube.com/playlist?list={self.current_playlist.id}"
            
            webbrowser.open(url)
            self.notify(f"Opened playlist in browser: {escape_markup(self.current_playlist.title)}", timeout=2)
            return
        
        # No selection
        self.notify("No video or playlist selected", severity="warning", timeout=2)
    
    async def yank_to_clipboard(self, what: str) -> None:
        """yn / yp: copy the title(s) or link(s) of the marked videos, else the current one,
        to the system clipboard, one per line (ranger's yank-name / yank-path)."""
        column = self.miller_view.video_column
        videos = column.get_marked_videos()
        if not videos and 0 <= column.selected_index < len(column.videos):
            videos = [column.videos[column.selected_index]]
        if not videos:
            self._notify_status("No video to copy", error=True)
            return
        if what == "name":
            lines = [v.title for v in videos]
        else:
            lines = [f"https://www.youtube.com/watch?v={v.id}" for v in videos]
        noun = ("title" if what == "name" else "link") + ("s" if len(lines) > 1 else "")
        await self._copy_text("\n".join(lines),
                              lines[0] if len(lines) == 1 else f"{len(lines)} {noun}")

    async def yank_transcript(self) -> None:
        """y t: copy the cached transcript(s) of the marked videos, else the current one.
        With nothing marked and nothing cached, it fetches first, as g t does. Marked videos
        are copied from the cache only, each under its title; the rest are counted, not
        fetched (g t fetches them, paced)."""
        from .core.transcript_fetcher import TranscriptFetcher

        def cached(video):
            row = self._cache.get_transcript(video.id)
            if row and row["fetch_status"] == "SUCCESS" and row["transcript_text"]:
                return TranscriptFetcher.decompress_transcript(row["transcript_text"])
            return None

        column = self.miller_view.video_column
        marked = column.get_marked_videos()
        if not marked:
            video = self.current_video
            if video is None:
                self._notify_status("No video to copy", error=True)
                return
            text = cached(video)
            if text is None:
                # Fetches, or says why it cannot (not available, blocked, error).
                await self.fetch_transcript_for_current_video()
                text = cached(video)
            if text is None:
                self._notify_status("No transcript copied", error=True)
                return
            await self._copy_text(text, f"transcript of {video.title}")
            return

        found = [(v, t) for v in marked if (t := cached(v)) is not None]
        missing = len(marked) - len(found)
        if not found:
            self._notify_status(f"None of the {len(marked)} marked videos has a cached "
                                "transcript (g t fetches them)", error=True)
            return
        text = "\n\n".join(f"# {v.title}\nhttps://www.youtube.com/watch?v={v.id}\n\n{t}"
                            for v, t in found)
        shown = f"{len(found)} transcript{'s' if len(found) > 1 else ''}"
        if missing:
            shown += f" ({missing} marked had none cached; g t fetches them)"
        await self._copy_text(text, shown)

    async def _copy_text(self, text: str, shown: str) -> None:
        """Copy text to the system clipboard and say what was copied and how."""
        import subprocess
        from .core.system_clipboard import ClipboardUnavailable, copy_text

        try:
            via = await asyncio.to_thread(copy_text, text)
        except ClipboardUnavailable:
            # No OS clipboard command: the terminal's OSC 52 escape works only where the
            # terminal allows it, so say which route was taken.
            self.copy_to_clipboard(text)
            via = "the terminal (OSC 52; needs terminal support)"
        except (OSError, RuntimeError, subprocess.TimeoutExpired) as e:
            self._notify_status(f"Copy failed: {escape_markup(str(e))}", error=True)
            return

        self.notify(escape_markup(f"Copied {shown} via {via}"), timeout=3)

    def action_undo(self) -> None:
        """Undo the last operation."""
        if not self._operation_stack.can_undo():
            self.notify("Nothing to undo", severity="info", timeout=2)
            return
        
        # Get description of what we're undoing
        description = self._operation_stack.get_undo_description()
        
        # Log the undo action
        if self.command_logger:
            self.command_logger.log_action("undo", {"operation": description})
        
        # Perform undo in background
        self.call_later(self._perform_undo, description)
    
    async def _perform_undo(self, description: str) -> None:
        """Perform the undo operation asynchronously."""
        try:
            operation = await asyncio.to_thread(self._operation_stack.undo)
            if operation:
                # Check if this is a playlist-level operation
                is_playlist_operation = (
                    operation.__class__.__name__ == 'CreatePlaylistOperation' or
                    (operation.__class__.__name__ == 'RenameOperation' and 
                     hasattr(operation, 'item_type') and operation.item_type == 'playlist')
                )
                
                if is_playlist_operation:
                    # For playlist operations, refresh the playlist list
                    await self.refresh_playlist_list()
                else:
                    # For video operations, invalidate affected playlists
                    if hasattr(operation, 'target_playlist_id'):
                        self._cache.invalidate_playlist(operation.target_playlist_id)
                    if hasattr(operation, 'source_playlist_id') and operation.source_playlist_id:
                        self._cache.invalidate_playlist(operation.source_playlist_id)
                    
                    # Refresh current view
                    if self.current_playlist:
                        await self.load_playlist_videos(self.current_playlist)
                
                self.notify(f"Undone: {escape_markup(str(description))}", timeout=2)
                
                # Update status bar
                if self.status_bar:
                    if self._operation_stack.can_redo():
                        self.status_bar.update_status(
                            "Press 'U' to redo",
                            f"{self.api_client.get_quota_remaining()}/10000"
                        )
                    else:
                        self.status_bar.update_status(
                            "",
                            f"{self.api_client.get_quota_remaining()}/10000"
                        )
            else:
                self.notify("Undo failed", severity="error", timeout=2)
        except Exception as e:
            logger.error(f"Error during undo: {e}")
            self.notify(f"Undo failed: {escape_markup(str(e))}", severity="error")
    
    def action_redo(self) -> None:
        """Redo the last undone operation."""
        if not self._operation_stack.can_redo():
            self.notify("Nothing to redo", severity="info", timeout=2)
            return
        
        # Get description of what we're redoing
        description = self._operation_stack.get_redo_description()
        
        # Log the redo action
        if self.command_logger:
            self.command_logger.log_action("redo", {"operation": description})
        
        # Perform redo in background
        self.call_later(self._perform_redo, description)
    
    async def _perform_redo(self, description: str) -> None:
        """Perform the redo operation asynchronously."""
        try:
            operation = await asyncio.to_thread(self._operation_stack.redo)
            if operation:
                # Check if this is a playlist-level operation
                is_playlist_operation = (
                    operation.__class__.__name__ == 'CreatePlaylistOperation' or
                    (operation.__class__.__name__ == 'RenameOperation' and 
                     hasattr(operation, 'item_type') and operation.item_type == 'playlist')
                )
                
                if is_playlist_operation:
                    # For playlist operations, refresh the playlist list
                    await self.refresh_playlist_list()
                else:
                    # For video operations, invalidate affected playlists
                    if hasattr(operation, 'target_playlist_id'):
                        self._cache.invalidate_playlist(operation.target_playlist_id)
                    if hasattr(operation, 'source_playlist_id') and operation.source_playlist_id:
                        self._cache.invalidate_playlist(operation.source_playlist_id)
                    
                    # Refresh current view
                    if self.current_playlist:
                        await self.load_playlist_videos(self.current_playlist)
                
                self.notify(f"Redone: {escape_markup(str(description))}", timeout=2)
                
                # Update status bar
                if self.status_bar:
                    if self._operation_stack.can_undo():
                        self.status_bar.update_status(
                            "Press 'u' to undo",
                            f"{self.api_client.get_quota_remaining()}/10000"
                        )
                    else:
                        self.status_bar.update_status(
                            "",
                            f"{self.api_client.get_quota_remaining()}/10000"
                        )
            else:
                self.notify("Redo failed", severity="error", timeout=2)
        except Exception as e:
            logger.error(f"Error during redo: {e}")
            self.notify(f"Redo failed: {escape_markup(str(e))}", severity="error")
    
    def action_new_playlist(self) -> None:
        """Show modal to create a new playlist."""
        if self.command_logger:
            self.command_logger.log_action("new_playlist_modal")
        self.push_screen(PlaylistCreationModal())
    
    def action_rename(self) -> None:
        """Show modal to rename current playlist or video."""
        if not self.miller_view:
            return
        
        # Log the rename action
        if self.command_logger:
            self.command_logger.log_action("rename_modal")
        
        # Determine what to rename based on current focus
        if self.miller_view.video_column and self.miller_view.video_column.has_focus:
            # Rename video
            if (self.miller_view.video_column.selected_index >= 0 and 
                self.miller_view.video_column.selected_index < len(self.miller_view.video_column.videos)):
                video = self.miller_view.video_column.videos[self.miller_view.video_column.selected_index]
                self.push_screen(RenameModal("video", video.id, video.title))
        elif self.current_playlist:
            # Rename playlist
            # Check if it's a virtual playlist (can't rename those)
            if self.current_playlist.is_virtual:
                self.notify(
                    "Cannot rename virtual playlists (imported from Takeout)",
                    severity="warning",
                    timeout=3
                )
                return
            
            # Check for special playlists that shouldn't be renamed
            if self.current_playlist.id in ['WL', 'HL', 'LL']:
                self.notify(
                    "Cannot rename system playlists (Watch Later, History, Liked)",
                    severity="warning",
                    timeout=3
                )
                return
            
            self.push_screen(RenameModal("playlist", self.current_playlist.id, self.current_playlist.title))
    
    def action_search(self) -> None:
        """Start search in the current context."""
        if not self.miller_view:
            self.notify("Search not available - UI not initialized", severity="warning")
            return
        if not self.miller_view.search_input:
            self.notify("Search not available - search input not initialized", severity="warning")
            return
        
        # Determine context and placeholder based on focused column
        if self.miller_view.focused_column == 0:
            context = "playlist"
            placeholder = "Search playlists..."
        else:
            context = "video"
            placeholder = "Search videos..."
        
        # Log the search action
        if self.command_logger:
            self.command_logger.log_action("search_start", {"context": context})
        
        # Show the search input with appropriate placeholder
        self.miller_view.search_active = True
        self.miller_view.search_input.show(placeholder)
    
    def action_command_mode(self) -> None:
        """Enter command mode."""
        if self.command_input:
            self.command_input.show(":")

    def _new_transcript_fetcher(self):
        """A fetcher with the configured languages and proxy (`yanger proxy set`)."""
        from .core.proxy import ProxySettings
        from .core.transcript_fetcher import TranscriptFetcher
        return TranscriptFetcher(
            preferred_languages=self.settings.transcripts.languages,
            proxy_settings=ProxySettings.from_config(self.settings.transcripts.proxy),
        )

    async def _auto_fetch_transcript(self, video: Video) -> None:
        """Auto-fetch transcript in background (silent, no notifications)."""
        try:
            from .core.transcript_fetcher import fetch_and_cache_transcript
            fetcher = self._new_transcript_fetcher()

            # Fetch + apply the shared cache-write policy in one thread hop (I/O bound).
            # The service owns the format/compress/cache + terminal-vs-transient rule.
            transcript_data, status = await asyncio.to_thread(
                fetch_and_cache_transcript, fetcher, self._cache, video.id
            )

            if status == 'SUCCESS' and transcript_data:
                # Refresh preview pane if this is still the current video
                if self.current_video and self.current_video.id == video.id:
                    if self.status_bar:
                        lang_str = f"{transcript_data.language}" + (" [auto]" if transcript_data.auto_generated else "")
                        self.status_bar.update_status(
                            f"Transcript loaded ({escape_markup(lang_str)})", "")
                    if self.miller_view and self.miller_view.preview_pane:
                        await self.miller_view.preview_pane.show_video(video)
        except Exception as e:
            # Silent failure for auto-fetch - log but don't notify
            logger.warning(f"Auto-fetch transcript failed for {video.id}: {e}")

    async def fetch_transcript_for_current_video(self, refetch: bool = False) -> None:
        """Fetch transcript for the currently selected video: the cached one when there is
        one, unless refetch (`:transcript --refetch`)."""
        if not self.current_video:
            self.notify("No video selected", severity="warning")
            return

        if not refetch:
            from .core.transcript_fetcher import should_refetch
            cached = self._cache.get_transcript(self.current_video.id)
            if cached and not should_refetch(cached.get("fetch_status")):
                if cached["fetch_status"] == "SUCCESS":
                    self.notify(f"Transcript already cached ({cached.get('language')}); "
                                "`:transcript --refetch` fetches it again", timeout=5)
                    if self.miller_view and self.miller_view.preview_pane:
                        await self.miller_view.preview_pane.show_video(self.current_video)
                else:
                    self.notify("No transcript for this video (found before); "
                                "`:transcript --refetch` asks YouTube again", severity="warning")
                return

        # Show feedback that fetch is starting
        self.notify(f"Fetching transcript for: {escape_markup(self.current_video.title[:50])}...")

        # Use the shared fetch+cache service (owns compress/cache + terminal policy).
        from .core.transcript_fetcher import fetch_and_cache_transcript
        fetcher = self._new_transcript_fetcher()

        # Run in thread since it's I/O bound
        transcript_data, status = await asyncio.to_thread(
            fetch_and_cache_transcript, fetcher, self._cache, self.current_video.id
        )

        if status == 'SUCCESS' and transcript_data:
            lang_str = f"{transcript_data.language}" + (" [auto]" if transcript_data.auto_generated else "")
            self.notify(f"Transcript fetched ({escape_markup(lang_str)})", timeout=3)

            # Refresh preview pane to show transcript
            if self.miller_view and self.miller_view.preview_pane:
                await self.miller_view.preview_pane.show_video(self.current_video)

        elif status == 'NOT_AVAILABLE':
            # Already cached by the service; just inform the user.
            self.notify("No transcript available for this video", severity="warning")
        elif status == 'IP_BLOCKED':
            self.notify(
                escape_markup(
                    "YouTube is refusing caption requests from this IP "
                    f"({describe_attempts(fetcher)}). Nothing was cached; try again later, "
                    "from another network, or through a proxy: yanger proxy set ..."),
                severity="error",
            )
            logger.error(f"Transcript fetch for {self.current_video.id}: IP_BLOCKED")
        else:
            # Error status - extract error message if present
            error_msg = "Error fetching transcript"
            if status.startswith('ERROR:'):
                error_details = status[6:].strip()  # Remove "ERROR:" prefix
                error_msg = f"Transcript error: {escape_markup(error_details)}"

            self.notify(error_msg, severity="error")
            logger.error(f"Transcript fetch failed for {self.current_video.id}: {status}")

    async def fetch_transcripts_for_selection(self, refetch: bool = False) -> None:
        """g t (and :transcript with no command set): the marked videos, paced, in the
        background with a progress line; with nothing marked, the current video. Cached
        transcripts are used, not fetched again, unless refetch (`:transcript --refetch`)."""
        column = self.miller_view.video_column if self.miller_view else None
        marked = column.get_marked_videos() if column else []
        if not marked:
            await self.fetch_transcript_for_current_video(refetch=refetch)
            return
        if self._transcript_worker is not None and self._transcript_worker.is_running:
            self._notify_status("A transcript fetch is already running (Esc stops it)", error=True)
            return
        try:
            gap = fetch_gap(self.settings.transcripts)
        except ValueError as e:
            self._notify_status(f"{escape_markup(str(e))}; nothing was fetched", error=True)
            return
        self._transcript_worker = self.run_worker(
            self._fetch_transcripts_paced(marked, gap, refetch), group="transcripts",
            exit_on_error=False)

    def _show_transcript_progress(self, done: int, total: int, gap, phase: str) -> None:
        if not self.status_bar:
            return
        filled = round(20 * done / total)
        bar = "█" * filled + "░" * (20 - filled)
        self.status_bar.update_status(escape_markup(
            f"Transcripts {bar} {done}/{total} · {phase} · paced {gap[0]}–{gap[1]} s apart "
            f"to avoid an IP block · Esc stops"), "")

    async def _fetch_transcripts_paced(self, videos: List[Video], gap,
                                       refetch: bool = False) -> None:
        """Fetch each video's transcript, a random gap apart; stop at the first IP block."""
        from .core.transcript_fetcher import fetch_and_cache_transcript, should_refetch
        fetcher = self._new_transcript_fetcher()
        total, done, requested = len(videos), 0, False
        counts = {"fetched": 0, "no transcript": 0, "already cached": 0, "failed": 0}
        blocked = None
        try:
            for video in videos:
                cached = None if refetch else self._cache.get_transcript(video.id)
                if cached and not should_refetch(cached.get("fetch_status")):
                    counts["already cached"] += 1   # no request, so no gap
                    done += 1
                    continue
                if requested:
                    wait = random.uniform(*gap)
                    while wait > 0:
                        self._show_transcript_progress(done, total, gap,
                                                       f"next in {math.ceil(wait)} s")
                        step = min(1.0, wait)
                        await _pace_sleep(step)
                        wait -= step
                self._show_transcript_progress(done, total, gap, f"fetching {video.title[:40]}")
                requested = True
                _data, status = await asyncio.to_thread(
                    fetch_and_cache_transcript, fetcher, self._cache, video.id)
                done += 1
                if status == "SUCCESS":
                    counts["fetched"] += 1
                elif status == "NOT_AVAILABLE":
                    counts["no transcript"] += 1
                else:
                    counts["failed"] += 1
                    logger.error(f"Transcript fetch for {video.id}: {describe_attempts(fetcher)}")
                if status == "IP_BLOCKED":
                    blocked = describe_attempts(fetcher)
                    break
        except asyncio.CancelledError:
            self._notify_status(f"Stopped the transcript fetch after {done} of {total}")
            raise
        finally:
            if self.status_bar:
                self.status_bar.update_hints()

        summary = "Transcripts: " + ", ".join(f"{n} {k}" for k, n in counts.items() if n)
        if blocked:
            summary += (f". Stopped after {done} of {total}: YouTube is refusing caption "
                        f"requests from this IP ({blocked}); the rest were not tried")
        self.notify(escape_markup(summary), timeout=10,
                    severity="error" if blocked or counts["failed"] else "information")
        if (self.current_video and self.miller_view and self.miller_view.preview_pane
                and any(v.id == self.current_video.id for v in videos)):
            await self.miller_view.preview_pane.show_video(self.current_video)

    async def toggle_auto_fetch_transcript(self) -> None:
        """Toggle auto-fetch transcript mode."""
        # Toggle the setting
        self.settings.transcripts.auto_fetch = not self.settings.transcripts.auto_fetch

        if self.settings.transcripts.auto_fetch:
            self.notify("Auto-fetch transcripts: ON", timeout=3)
        else:
            self.notify("Auto-fetch transcripts: OFF", timeout=3)

    async def export_transcript(self) -> None:
        """Export transcript for the currently selected video."""
        if not self.current_video:
            self.notify("No video selected", severity="warning")
            return

        # Check if transcript is cached
        transcript_data = self._cache.get_transcript(self.current_video.id)
        if not transcript_data or transcript_data['fetch_status'] != 'SUCCESS':
            self.notify("No transcript cached. Press 'gt' to fetch first.", severity="warning")
            return

        # Check export directory configuration
        export_dir = self.settings.transcripts.export_directory
        if not export_dir:
            self.notify("No export directory configured in settings", severity="warning")
            return

        video_id = self.current_video.id
        export_path = Path(export_dir).expanduser()
        export_txt = self.settings.transcripts.export_txt
        export_json = self.settings.transcripts.export_json

        # The files the cache method will write: a format must be switched on and cached.
        # A format switched on but not cached is named in the toast.
        names, missing = [], []
        if export_txt:
            if transcript_data['transcript_text']:
                names.append(f"{video_id}.txt")
            else:
                missing.append("text not cached")
        if export_json:
            if transcript_data['transcript_json']:
                names.append(f"{video_id}.json")
            else:
                missing.append("JSON not cached")
        if not names:
            if not export_txt and not export_json:
                why = "transcripts.export_txt and export_json are both off; :set one to true"
            else:
                why = "the format you asked for is not cached for this video"
            self.notify(f"Nothing exported: {why}", severity="warning")
            return

        try:
            ok, error = await asyncio.to_thread(
                self._cache.export_transcript, video_id, export_path,
                export_txt=export_txt, export_json=export_json)
            if ok:
                suffix = f" ({', '.join(missing)})" if missing else ""
                self.notify(f"Exported {', '.join(names)} to "
                            f"{escape_markup(str(export_path))}{suffix}", timeout=4,
                            severity="warning" if missing else "information")
            else:
                logger.error(f"Export failed for {video_id}: {error}")
                self.notify(f"Export failed: {escape_markup(str(error))}", severity="error")
        except Exception as e:
            logger.error(f"Error exporting transcript: {e}")
            self.notify(f"Export failed: {escape_markup(str(e))}", severity="error")


    async def on_key(self, event: events.Key) -> None:
        """Handle global key events."""
        
        # IMPORTANT: Let Input widgets handle their own keys when focused
        # Check if command input has focus
        if (self.command_input and 
            hasattr(self.command_input, 'input_widget') and 
            self.command_input.input_widget and 
            self.command_input.input_widget.has_focus):
            return  # Let the command input handle it
        
        # Check if search input has focus
        if (self.miller_view and 
            self.miller_view.search_input and 
            hasattr(self.miller_view.search_input, 'input_field') and
            self.miller_view.search_input.input_field and 
            self.miller_view.search_input.input_field.has_focus):
            # Only handle ESC to cancel search
            if event.key == "escape":
                self.miller_view.search_input.hide()
                self.miller_view.search_active = False
                if self.miller_view.video_column:
                    self.miller_view.video_column.clear_search()
                if self.miller_view.playlist_column:
                    self.miller_view.playlist_column.clear_search()
                event.stop()
            return  # Let the search input handle other keys
        
        # Esc stops a paced transcript fetch running in the background (g t on marks).
        if (event.key == "escape" and self._transcript_worker is not None
                and self._transcript_worker.is_running):
            self._transcript_worker.cancel()
            event.stop()
            return

        # Log the key press if logger is enabled
        if self.command_logger:
            # Determine current context
            context = "global"
            if self.miller_view:
                if self.miller_view.video_column and self.miller_view.video_column.has_focus:
                    context = "video_list"
                elif self.miller_view.playlist_column and self.miller_view.playlist_column.has_focus:
                    context = "playlist_list"
                elif self.miller_view.preview_pane and self.miller_view.preview_pane.has_focus:
                    context = "preview"
            
            # Log the key with modifiers
            modifiers = {
                "ctrl": event.ctrl,
                "shift": event.shift,
                "meta": event.meta
            } if hasattr(event, 'ctrl') else None
            
            self.command_logger.log_key(event.key, context, modifiers)
        
        # FIRST: Check for pending sort selection
        if hasattr(self, '_pending_sort') and self._pending_sort:
            if event.key in ['t', 'd', 'p', 'v', 'D', 'escape']:
                await self.handle_sort_key(event.key)
            self._pending_sort = False
            event.stop()
        # THEN: SEQUENCE-kind keys (gn, dd, cw, u*, B, hjkl...) via the registry's matcher.
        else:
            await self._dispatch_key_sequence(event)

    async def _dispatch_key_sequence(self, event: events.Key) -> None:
        """Feed one keypress to the sequence matcher and act on the result.

        A key no sequence starts with is left alone (no event.stop()), so Textual BINDINGS
        such as ':' and '/' still fire. Note event.stop() does not block App BINDINGS either:
        they run from App._on_key after this handler; the registry keeps BINDING keys out of
        every sequence so one key never does both.
        """
        was_pending = self._key_matcher.pending
        result = self._key_matcher.feed(_key_token(event), self._key_action_enabled)
        if result.kind == MatchResult.NONE:
            return
        event.stop()
        self._cancel_pending_key_timer()
        if result.kind == MatchResult.PENDING:
            if self.status_bar:
                self.status_bar.update_status(self._pending_key_hint(result), "")
            if result.action:  # a prefix that is also an action: fire it if nothing follows
                self._pending_key_timer = self.set_timer(0.4, self._resolve_pending_key)
            return
        if was_pending and self.status_bar:
            self.status_bar.update_status("", "")  # clear the prefix hint
        if result.action:
            await self._run_key_action(result.action)

    def _pending_key_hint(self, result: MatchResult) -> str:
        """Status-bar hint for a pending prefix, generated from the registry descriptions."""
        hint = " ".join(
            f"'{token}':{registry.get_action(action).description}"
            for token, action in result.children
        )
        if result.action:
            hint += f" (or wait: {registry.get_action(result.action).description})"
        return hint

    def _key_action_enabled(self, action: str) -> bool:
        """Context guards, matching where each key armed before 3.5's matcher existed."""
        mv = self.miller_view
        if action in _MILLER_KEY_ACTIONS:
            return mv is not None
        if action in ("cut", "copy", "delete_videos", "yank_name", "yank_link"):
            return bool(mv and mv.focused_column == 1 and mv.video_column)
        if action == "paste":
            return bool(mv and mv.focused_column == 1)
        if action in ("unmark_all", "visual_unmark"):
            return bool(mv and mv.video_column)
        return True

    async def _run_key_action(self, action: str) -> None:
        """Run a SEQUENCE-kind action by id."""
        if action in _MILLER_KEY_ACTIONS:
            if self.miller_view:
                await self.miller_view.handle_key(_MILLER_KEY_ACTIONS[action])
            return
        name, args = _APP_KEY_ACTIONS[action]
        result = getattr(self, name)(*args)
        if inspect.isawaitable(result):
            await result

    def _unmark_all_videos(self) -> None:
        """uv: clear every mark in the video column."""
        video_column = self.miller_view.video_column
        video_column.unselect_all()
        self.post_message(MarksChanged(0))
        self.notify("Unmarked all videos", timeout=2)

    def _enter_visual_unmark(self) -> None:
        """uV: visual mode that unmarks the range."""
        video_column = self.miller_view.video_column
        if not video_column.visual_mode:
            video_column.enter_visual_mode(unmark_mode=True)

    def _cancel_pending_key_timer(self) -> None:
        """Stop any in-flight pending-prefix timer."""
        if self._pending_key_timer is not None:
            self._pending_key_timer.stop()
            self._pending_key_timer = None

    async def _resolve_pending_key(self) -> None:
        """Timer callback: a prefix with no follow-up key fires its own action (bare u = undo)."""
        self._pending_key_timer = None
        if not self._key_matcher.pending:
            return
        action = self._key_matcher.timeout(self._key_action_enabled)
        if self.status_bar:
            self.status_bar.update_status("", "")
        if action:
            await self._run_key_action(action)

    def on_playlist_selected(self, message: PlaylistSelected) -> None:
        """Handle playlist selection message."""
        # Create task to handle async operation
        self.call_later(self.handle_playlist_selection, message.playlist)
    
    def on_video_selected(self, message: VideoSelected) -> None:
        """Handle video selection message."""
        self.call_later(self.handle_video_selection, message.video)
    
    async def handle_playlist_selection(self, playlist: Playlist) -> None:
        """Handle playlist selection."""
        # Log playlist navigation
        if self.command_logger:
            prev_playlist = self.current_playlist.title if self.current_playlist else "None"
            self.command_logger.log_navigation(prev_playlist, playlist.title, "select_playlist")
        
        await self.load_playlist_videos(playlist)
    
    async def handle_video_selection(self, video: Video) -> None:
        """Handle video selection."""
        self.current_video = video
        if self.miller_view:
            await self.miller_view.update_preview(video)

        # Auto-fetch transcript if enabled
        if self.settings.transcripts.enabled and self.settings.transcripts.auto_fetch:
            from .core.transcript_fetcher import should_refetch
            # Fetch only if uncached or a transient failure (SUCCESS / NOT_AVAILABLE are
            # final). should_refetch tracks TERMINAL_TRANSCRIPT_STATUSES, unlike the old
            # hardcoded ['SUCCESS','NOT_AVAILABLE'] gate.
            if should_refetch(self._cache.get_transcript_status(video.id)):
                # Fetch in background without blocking UI
                asyncio.create_task(self._auto_fetch_transcript(video))
    
    async def fetch_metadata_for_current_playlist(self) -> None:
        """Fetch metadata for videos in current virtual playlist."""
        if not self.current_playlist or not self.current_playlist.is_virtual:
            return
        
        # Get virtual playlist ID
        virtual_id = self.current_playlist.id.replace("virtual_", "")
        
        # Get videos without metadata (limit to current page for performance)
        video_ids = self._cache.get_virtual_videos_without_metadata(
            playlist_id=virtual_id,
            limit=100  # Fetch metadata for up to 100 videos at a time
        )
        
        if not video_ids:
            self.notify("All videos already have metadata!", severity="success")
            return
        
        # Calculate quota cost
        num_batches = (len(video_ids) + 49) // 50  # 50 videos per batch
        quota_cost = num_batches
        
        # Show confirmation
        self.notify(
            f"Fetching metadata for {len(video_ids)} videos ({quota_cost} quota units)...",
            timeout=5
        )
        
        try:
            if not self.api_client:
                self.notify("API client not initialized. Please restart the app.", severity="error")
                return
            
            # Fetch metadata
            updated_count = 0
            videos_data = self.api_client.get_videos_by_ids(video_ids)
            
            # Update database
            for video_data in videos_data:
                if self._cache.update_virtual_video_metadata(video_data['video_id'], video_data):
                    updated_count += 1
            gone = self._mark_not_returned(video_ids, videos_data)
            
            # Reload current playlist to show updated titles
            await self.load_playlist_videos(self.current_playlist, force_refresh=False,
                                            auto_fetch=False)
            
            self.notify(
                f"Successfully updated {updated_count} videos"
                f"{f', {gone} no longer on YouTube' if gone else ''}! "
                f"Quota remaining: {self.api_client.get_quota_remaining()}/10000",
                severity="success",
                timeout=5
            )
            
        except Exception as e:
            self.notify(f"Error fetching metadata: {escape_markup(str(e))}", severity="error")
            logger.error(f"Error fetching metadata: {e}")
    
    async def _auto_fetch_metadata_batch(self, video_ids: List[str], virtual_id: str) -> None:
        """Background task to fetch metadata for a batch of videos.
        
        Args:
            video_ids: List of video IDs to fetch metadata for
            virtual_id: Virtual playlist ID
        """
        try:
            if not self.api_client:
                return
            
            # Fetch metadata
            updated_count = 0
            videos_data = self.api_client.get_videos_by_ids(video_ids)
            
            # Update database
            for video_data in videos_data:
                if self._cache.update_virtual_video_metadata(video_data['video_id'], video_data):
                    updated_count += 1
            gone = self._mark_not_returned(video_ids, videos_data)
            
            # Reload current playlist to show updated titles if still viewing same playlist
            if (self.current_playlist and 
                self.current_playlist.id == f"virtual_{virtual_id}"):
                await self.load_playlist_videos(self.current_playlist, force_refresh=False,
                                                auto_fetch=False)
                
                self.notify(
                    f"Auto-fetched metadata for {updated_count} videos"
                    f"{f'; {gone} no longer on YouTube' if gone else ''}",
                    severity="success",
                    timeout=2
                )
            
        except Exception as e:
            logger.error(f"Error auto-fetching metadata: {e}")
            self.notify(f"Metadata auto-fetch failed: {escape_markup(str(e))}",
                        severity="warning", timeout=4)

    def _mark_not_returned(self, asked: List[str], answered: List[Dict]) -> int:
        """Record the ids a successful videos.list did not return (deleted or private), so
        no metadata fetch asks for them again. Returns how many there were."""
        returned = {v['video_id'] for v in answered}
        missing = [vid for vid in asked if vid not in returned]
        self._cache.mark_category_unavailable(missing)
        return len(missing)
    
    def on_marks_changed(self, message: MarksChanged) -> None:
        """Handle marks changed message."""
        if self.status_bar and self.current_playlist:
            # Update context to show Mrk indicator
            playlist_info = f"{escape_markup(self.current_playlist.title)} ({len(self.current_videos)} videos)"
            self.status_bar.update_context(playlist_info, marked_count=message.count)
            
            # Clear the status message if no marks
            if message.count == 0:
                self.status_bar.update_status(
                    "",
                    f"{self.api_client.get_quota_remaining()}/10000" if self.api_client else ""
                )
    
    def on_search_status_update(self, message: SearchStatusUpdate) -> None:
        """Handle search status update message."""
        if self.status_bar:
            if message.total > 0:
                self.status_bar.update_status(
                    f"Search: {message.current}/{message.total} matches",
                    f"{self.api_client.get_quota_remaining()}/10000" if self.api_client else ""
                )
    
            elif message.current == 0 and message.total == 0:
                # Search cancelled or no matches
                self.status_bar.update_status(
                    "No matches" if self.miller_view and self.miller_view.search_active else "",
                    f"{self.api_client.get_quota_remaining()}/10000" if self.api_client else ""
                )
    
    def on_playlist_created(self, message: PlaylistCreated) -> None:
        """Handle playlist creation from modal."""
        if not self.api_client:
            return
        
        # Create the playlist in background
        self.call_later(
            self.create_playlist,
            message.title,
            message.description,
            message.privacy
        )
    
    async def create_playlist(self, title: str, description: str, privacy: str) -> None:
        """Create a new playlist via API."""
        try:
            # Create operation for undo support
            create_op = CreatePlaylistOperation(
                api_client=self.api_client,
                title=title,
                description=description,
                privacy_status=privacy
            )
            
            # Execute through operation stack
            success = await asyncio.to_thread(self._operation_stack.execute, create_op)
            
            if success:
                self.notify(f"Created playlist: {escape_markup(title)}", timeout=2)
                
                # Log playlist creation
                if self.command_logger:
                    self.command_logger.log_operation(
                        "create_playlist",
                        success=True,
                        details={"title": title, "privacy": privacy}
                    )
                
                # Refresh playlist list to show the new one
                await self.refresh_playlist_list()
                
                # Update status bar
                if self.status_bar:
                    self.status_bar.update_status(
                        "Press 'u' to undo",
                        f"{self.api_client.get_quota_remaining()}/10000"
                    )
            else:
                self.notify("Failed to create playlist", severity="error")
                
        except Exception as e:
            logger.error(f"Error creating playlist: {e}")
            self.notify(f"Error: {escape_markup(str(e))}", severity="error")
    
    def on_item_renamed(self, message: ItemRenamed) -> None:
        """Handle rename from modal."""
        if not self.api_client:
            return
        
        # Rename the item in background
        self.call_later(
            self.rename_item,
            message.item_type,
            message.item_id,
            message.old_name,
            message.new_name
        )
    
    async def rename_item(self, item_type: str, item_id: str, 
                          old_name: str, new_name: str) -> None:
        """Rename a playlist or video via API."""
        try:
            # Create operation for undo support
            playlist_id = self.current_playlist.id if item_type == "video" else None
            rename_op = RenameOperation(
                api_client=self.api_client,
                item_type=item_type,
                item_id=item_id,
                old_title=old_name,
                new_title=new_name,
                playlist_id=playlist_id
            )
            
            # Execute through operation stack
            success = await asyncio.to_thread(self._operation_stack.execute, rename_op)
            
            if success:
                self.notify(f"Renamed {item_type}: {escape_markup(new_name)}", timeout=2)
                
                # Log rename operation
                if self.command_logger:
                    self.command_logger.log_operation(
                        f"rename_{item_type}",
                        success=True,
                        details={"old_name": old_name, "new_name": new_name}
                    )
                
                # Refresh current view to show the new name
                if item_type == "playlist":
                    # Refresh playlist list to show the new name
                    await self.refresh_playlist_list()
                else:
                    # Refresh videos if renamed a video
                    if self.current_playlist:
                        self._cache.invalidate_playlist(self.current_playlist.id)
                        await self.load_playlist_videos(self.current_playlist)
                
                # Update status bar
                if self.status_bar:
                    self.status_bar.update_status(
                        "Press 'u' to undo",
                        f"{self.api_client.get_quota_remaining()}/10000"
                    )
            else:
                self.notify(f"Failed to rename {item_type}", severity="error")
                
        except Exception as e:
            logger.error(f"Error renaming {item_type}: {e}")
            self.notify(f"Error: {escape_markup(str(e))}", severity="error")
    
    def on_sort_menu_request(self, message: SortMenuRequest) -> None:
        """Handle sort menu request."""
        # For now, show a simple notification with sort options
        # In the future, this could be a proper overlay widget
        self.notify(
            "Sort by: (t)itle, (d)ate added, (p)osition, (v)iews, (D)uration\n"
            "Press key to sort, ESC to cancel",
            timeout=5
        )
        self._pending_sort = True
    
    async def handle_sort_key(self, key: str) -> None:
        """Handle sort key selection."""
        if key == 'escape':
            self.notify("Sort cancelled", timeout=1)
            return
            
        if not self.miller_view or not self.miller_view.video_column:
            return
            
        videos = self.miller_view.video_column.videos
        if not videos:
            return
            
        # Sort the videos based on the key
        if key == 't':  # Title
            sorted_videos = sorted(videos, key=lambda v: v.title.lower())
            sort_type = "title"
        elif key == 'd':  # Date added
            sorted_videos = sorted(videos, key=lambda v: v.added_at or datetime.min, reverse=True)
            sort_type = "date added"
        elif key == 'p':  # Position
            sorted_videos = sorted(videos, key=lambda v: v.position)
            sort_type = "position"
        elif key == 'v':  # Views
            sorted_videos = sorted(videos, key=lambda v: v.view_count or 0, reverse=True)
            sort_type = "views"
        elif key == 'D':  # Duration
            sorted_videos = sorted(videos, key=lambda v: v.duration or "", reverse=True)
            sort_type = "duration"
        else:
            return
            
        # Update the video column with sorted videos
        await self.miller_view.set_videos(sorted_videos)
        self.notify(f"Sorted by {sort_type}", timeout=2)
    
    async def execute_ranger_command(self, command: str) -> None:
        """Execute a ranger-style command."""
        if not self.miller_view or not self.miller_view.video_column:
            return
            
        video_column = self.miller_view.video_column
        
        # Log the ranger command
        if self.command_logger:
            self.command_logger.log_action(f"ranger_command_{command}", {"command": command})
        
        if command == 'd':  # Cut
            marked_videos = video_column.get_marked_videos()
            if marked_videos:
                # Cut marked videos
                self._clipboard.cut(marked_videos, self.current_playlist.id)
                msg = f"Cut {len(marked_videos)} videos"
                # Log clipboard operation
                if self.command_logger:
                    self.command_logger.log_clipboard("cut", len(marked_videos), 
                                                     source=self.current_playlist.title)
            elif 0 <= video_column.selected_index < len(video_column.videos):
                # Cut current video
                video = video_column.videos[video_column.selected_index]
                self._clipboard.cut([video], self.current_playlist.id)
                msg = f"Cut: {escape_markup(video.title)}"
                # Log clipboard operation
                if self.command_logger:
                    self.command_logger.log_clipboard("cut", 1, source=self.current_playlist.title)
            else:
                msg = "Nothing to cut"
                
            self.notify(msg, timeout=2)
            if self.status_bar and self.current_playlist:
                self.status_bar.update_status(
                    f"{len(self._clipboard)} in clipboard (cut)",
                    f"{self.api_client.get_quota_remaining()}/10000" if self.api_client else ""
                )
                
        elif command == 'y':  # Copy (yank)
            marked_videos = video_column.get_marked_videos()
            if marked_videos:
                # Copy marked videos
                self._clipboard.copy(marked_videos, self.current_playlist.id)
                msg = f"Copied {len(marked_videos)} videos"
                # Log clipboard operation
                if self.command_logger:
                    self.command_logger.log_clipboard("copy", len(marked_videos), 
                                                     source=self.current_playlist.title)
            elif 0 <= video_column.selected_index < len(video_column.videos):
                # Copy current video
                video = video_column.videos[video_column.selected_index]
                self._clipboard.copy([video], self.current_playlist.id)
                msg = f"Copied: {escape_markup(video.title)}"
                # Log clipboard operation
                if self.command_logger:
                    self.command_logger.log_clipboard("copy", 1, source=self.current_playlist.title)
            else:
                msg = "Nothing to copy"
                
            self.notify(msg, timeout=2)
            if self.status_bar:
                self.status_bar.update_status(
                    f"{len(self._clipboard)} in clipboard (copy)",
                    f"{self.api_client.get_quota_remaining()}/10000" if self.api_client else ""
                )
                
        elif command == 'p':  # Paste
            if self._clipboard.is_empty():
                self.notify("Clipboard is empty", severity="warning")
                return
                
            if not self.current_playlist:
                self.notify("No playlist selected", severity="warning")
                return

            if not self.api_client:
                self.notify("Cannot paste in offline mode", severity="warning")
                return

            # Check quota
            operation_cost = 50 * len(self._clipboard)  # Each insert costs 50
            if self._clipboard.get_operation_type() == "cut":
                operation_cost *= 2  # Cut also requires delete
                
            if self.api_client.get_quota_remaining() < operation_cost:
                self.notify(
                    f"Not enough quota. Need {operation_cost}, have {self.api_client.get_quota_remaining()}",
                    severity="error"
                )
                return
                
            # Perform paste operation
            self.call_later(self.paste_videos)
            
    async def paste_videos(self) -> None:
        """Paste videos from clipboard to current playlist."""
        if not self.api_client or not self.current_playlist:
            return
            
        try:
            operation_type = self._clipboard.get_operation_type()
            videos = [item.video for item in self._clipboard.items]
            source_playlist_id = self._clipboard.items[0].source_playlist_id if self._clipboard.items else None
            
            # Create paste operation
            paste_op = PasteOperation(
                api_client=self.api_client,
                videos=videos,
                target_playlist_id=self.current_playlist.id,
                source_playlist_id=source_playlist_id,
                is_cut=(operation_type == "cut")
            )
            
            # Execute operation through the stack (enables undo)
            success = await asyncio.to_thread(self._operation_stack.execute, paste_op)
            
            if success:
                pasted_count = len(videos)
                
                # Log paste operation
                if self.command_logger:
                    self.command_logger.log_clipboard(
                        "paste", 
                        pasted_count,
                        source=source_playlist_id,
                        target=self.current_playlist.title
                    )
                
                # Clear clipboard after successful paste
                self._clipboard.clear()
                
                # Clear marks in video column
                if self.miller_view and self.miller_view.video_column:
                    self.miller_view.video_column.clear_marks()
                    # Clear marks indicator
                    self.post_message(MarksChanged(0))
                
                # Invalidate cache for affected playlists
                # (invalidate_playlist drops the playlist's row too; _adjust_item_count
                # writes it back.) A copy leaves the source unchanged, so it is kept.
                moved_within = (operation_type == "cut"
                                and source_playlist_id == self.current_playlist.id)
                self._cache.invalidate_playlist(self.current_playlist.id)
                self._adjust_item_count(self.current_playlist.id,
                                        0 if moved_within else pasted_count)
                if operation_type == "cut" and source_playlist_id and not moved_within:
                    self._cache.invalidate_playlist(source_playlist_id)
                    self._adjust_item_count(source_playlist_id, -pasted_count)
                
                # Refresh current playlist
                await self.load_playlist_videos(self.current_playlist)
                
                self.notify(f"Pasted {pasted_count} videos", timeout=2)
                
                # Update status bar to show undo is available
                if self.status_bar:
                    self.status_bar.update_status(
                        "Press 'u' to undo",
                        f"{self.api_client.get_quota_remaining()}/10000"
                    )
            else:
                self.notify("Paste operation failed", severity="error")
                
        except Exception as e:
            logger.error(f"Error pasting videos: {e}")
            self.notify(f"Paste failed: {escape_markup(str(e))}", severity="error")
    
    async def handle_export_command(self, args: List[str]) -> None:
        """Handle the export command.
        
        Args:
            args: Command arguments
        """
        try:
            # Determine output path and format
            if not args:
                # Default: export current playlist to JSON
                if not self.current_playlist:
                    self.notify("No playlist selected", severity="warning")
                    return
                
                # Clean filename from playlist title
                import re
                safe_title = re.sub(r'[^\w\s-]', '', self.current_playlist.title)
                safe_title = re.sub(r'[-\s]+', '-', safe_title)
                output_path = Path(f"{safe_title}.json")
                format = "json"
                export_all = False
                
            elif args[0] == "all":
                # Export all playlists
                output_path = Path("youtube_playlists_export.json")
                format = "json"
                export_all = True
                if len(args) > 1:
                    output_path = Path(args[1])
                    # Detect format from extension
                    if output_path.suffix == ".yaml" or output_path.suffix == ".yml":
                        format = "yaml"
                    elif output_path.suffix == ".csv":
                        format = "csv"
                        
            else:
                # Export current playlist to specified file
                if not self.current_playlist:
                    self.notify("No playlist selected", severity="warning")
                    return
                    
                output_path = Path(args[0])
                export_all = False
                
                # Detect format from extension
                if output_path.suffix == ".yaml" or output_path.suffix == ".yml":
                    format = "yaml"
                elif output_path.suffix == ".csv":
                    format = "csv"
                else:
                    format = "json"
            
            # Create exporter
            exporter = PlaylistExporter(
                api_client=self.api_client,
                cache=self._cache
            )
            
            # Perform export
            if export_all:
                # Export all playlists
                stats = await asyncio.to_thread(
                    exporter.export_all,
                    output_path,
                    format=format,
                    include_virtual=True,
                    include_real=True
                )
                
                self.notify(
                    f"Exported {stats['real_playlist_count']} real and "
                    f"{stats['virtual_playlist_count']} virtual playlists to {escape_markup(str(output_path))}",
                    timeout=5
                )
                
            else:
                # Export single playlist with current videos
                if not self.current_videos:
                    self.notify("No videos to export", severity="warning")
                    return
                
                # Build export data
                export_data = {
                    "export_date": datetime.now().isoformat(),
                    "playlist": {
                        "id": self.current_playlist.id,
                        "title": self.current_playlist.title,
                        "description": self.current_playlist.description,
                        "channel": self.current_playlist.channel_title,
                        "privacy": self.current_playlist.privacy_status.value if self.current_playlist.privacy_status else "private",
                        "video_count": len(self.current_videos),
                        "is_virtual": self.current_playlist.is_virtual
                    },
                    "videos": []
                }
                
                # Add video data
                for i, video in enumerate(self.current_videos):
                    video_data = {
                        "position": i + 1,
                        "video_id": video.id,
                        "title": video.title,
                        "channel": video.channel_title,
                        "description": video.description[:500] if video.description else "",  # Truncate long descriptions
                        "duration": video.duration,
                        "view_count": video.view_count,
                        "like_count": video.like_count,
                        "published_at": video.published_at.isoformat() if video.published_at else None,
                        "added_at": video.added_at.isoformat() if video.added_at else None,
                        "url": f"https://www.youtube.com/watch?v={video.id}"
                    }
                    export_data["videos"].append(video_data)
                
                # Write to file based on format
                import json
                import yaml
                
                if format == "json":
                    with open(output_path, 'w', encoding='utf-8') as f:
                        json.dump(export_data, f, indent=2, ensure_ascii=False)
                        
                elif format == "yaml":
                    with open(output_path, 'w', encoding='utf-8') as f:
                        yaml.dump(export_data, f, default_flow_style=False, allow_unicode=True)
                        
                elif format == "csv":
                    import csv
                    with open(output_path, 'w', newline='', encoding='utf-8') as f:
                        if export_data["videos"]:
                            fieldnames = ["position", "video_id", "title", "channel", "url", "duration", "view_count"]
                            writer = csv.DictWriter(f, fieldnames=fieldnames, extrasaction='ignore')
                            writer.writeheader()
                            writer.writerows(export_data["videos"])
                
                self.notify(
                    f"Exported {len(self.current_videos)} videos from '{escape_markup(self.current_playlist.title)}' "
                    f"to {escape_markup(str(output_path))}",
                    timeout=5
                )
                
            # Log the export
            if self.command_logger:
                self.command_logger.log_operation(
                    "export",
                    success=True,
                    details={
                        "output": str(output_path),
                        "format": format,
                        "export_all": export_all
                    }
                )
                
        except Exception as e:
            logger.error(f"Export failed: {e}")
            self.notify(f"Export failed: {escape_markup(str(e))}", severity="error")
    
    def execute_command(self, command: str) -> None:
        """Execute a command entered in command mode.
        
        Args:
            command: Command string starting with ':'
        """
        # Parse command
        cmd_name, args = parse_command(command)
        
        if not cmd_name:
            return
        
        # Log the command execution
        if self.command_logger:
            self.command_logger.log_command(cmd_name, " ".join(args) if args else None)
            
        # Handle built-in commands
        if cmd_name == "quit" or cmd_name == "q":
            self.exit(0)
            
        elif cmd_name == "help":
            if args and args[0] in registry.commands:
                # Show help for specific command
                cmd = registry.get_command(args[0])
                if cmd:
                    help_text = f"{cmd.name}: {cmd.description}\n"
                    help_text += f"Syntax: {cmd.syntax}\n"
                    help_text += "Examples:\n"
                    for example in cmd.examples:
                        help_text += f"  {example}\n"
                    self.notify(help_text, timeout=10)
            else:
                # Show general help
                self.action_help()
                
        elif cmd_name == "refresh":
            if args and args[0] == "all":
                # Refresh all playlists
                self.call_later(self.action_refresh_all)
            else:
                # Refresh current view
                self.call_later(self.action_refresh)
        
        elif cmd_name == "cache":
            if not args:
                # Show cache status
                stats = self._cache.get_stats()
                cache_info = f"""Cache Statistics:
                Playlists: {stats['playlist_count']}
                Videos: {stats['video_count']}
                Total Hits: {stats['total_hits']}
                Size: {stats['cache_size_mb']:.2f} MB
                Path: {escape_markup(str(stats['cache_path']))}
                TTL: {stats['ttl_days']} days"""
                self.notify(cache_info, timeout=10)
            elif args[0] == "clear":
                self._cache.clear()
                self.notify("Cache cleared", timeout=2)
            elif args[0] == "expire" and len(args) > 1:
                playlist_id = args[1]
                self._cache.invalidate_playlist(playlist_id)
                self.notify(f"Expired cache for playlist {escape_markup(playlist_id)}", timeout=2)
            else:
                self.notify("Usage: :cache [clear|expire <playlist_id>]", severity="warning")
                
        elif cmd_name == "clear":
            if not args:
                self.notify("Usage: :clear [marks|filter|search]", severity="warning")
            elif args[0] == "marks":
                if self.miller_view and self.miller_view.video_column:
                    self.miller_view.video_column.clear_marks()
                    self.post_message(MarksChanged(0))
                    self.notify("Cleared all marks", timeout=2)
            elif args[0] == "filter":
                # Clear filter and restore original videos
                if self.miller_view and self.miller_view.video_column and self.unfiltered_videos:
                    self.call_later(self.miller_view.set_videos, self.unfiltered_videos)
                    self.current_videos = self.unfiltered_videos.copy()
                    self.notify("Cleared filter", timeout=2)
            elif args[0] == "search":
                if self.miller_view and self.miller_view.video_column:
                    self.miller_view.video_column.clear_search()
                    self.notify("Cleared search", timeout=2)
                    
        elif cmd_name == "quota":
            if self.api_client:
                quota_used = 10000 - self.api_client.get_quota_remaining()
                quota_remaining = self.api_client.get_quota_remaining()
                percentage = (quota_used / 10000) * 100
                self.notify(
                    f"API Quota: {quota_used}/10000 used ({percentage:.1f}%)\n"
                    f"Remaining: {quota_remaining}",
                    timeout=5
                )
                
        elif cmd_name == "sort":
            # Sort videos in current playlist
            if not args:
                self.notify("Usage: :sort <field> [asc|desc]", severity="warning")
                self.notify("Fields: title, date, views, duration, position", severity="info")
                return
            
            field = args[0].lower()
            reverse = False
            if len(args) > 1:
                order = args[1].lower()
                reverse = (order == "desc")
            
            self.call_later(self.sort_videos, field, reverse)
            
        elif cmd_name == "filter":
            if not args:
                # Clear filter
                if self.miller_view and self.miller_view.video_column and self.unfiltered_videos:
                    self.call_later(self.miller_view.set_videos, self.unfiltered_videos)
                    self.current_videos = self.unfiltered_videos.copy()
                    self.notify("Cleared filter", timeout=2)
            else:
                # Apply advanced filter
                filter_expression = ' '.join(args)
                if self.miller_view and self.miller_view.video_column and self.unfiltered_videos:
                    from .filters import VideoFilter
                    
                    video_filter = VideoFilter()
                    try:
                        # Always filter from the unfiltered set to allow re-filtering
                        filtered_videos = video_filter.filter(self.unfiltered_videos, filter_expression)
                        
                        if filtered_videos:
                            self.call_later(self.miller_view.set_videos, filtered_videos)
                            self.current_videos = filtered_videos
                            self.notify(f"Filtered: {len(filtered_videos)}/{len(self.unfiltered_videos)} videos", timeout=3)
                        else:
                            self.notify("No matches found", severity="warning")
                    except Exception as e:
                        logger.error(f"Filter error: {e}")
                        self.notify(f"Filter error: {escape_markup(str(e))}", severity="error")
            
        elif cmd_name == "fetch-metadata":
            # Fetch metadata for current virtual playlist
            if self.current_playlist and self.current_playlist.is_virtual:
                self.call_later(self.fetch_metadata_for_current_playlist)
            else:
                self.notify("This command only works for virtual playlists", severity="warning")
            
        elif cmd_name == "stats" or cmd_name == "statistics":
            # Show playlist statistics
            self.call_later(self.show_statistics, args)
            
        elif cmd_name == "duplicates" or cmd_name == "dupes":
            # Find duplicate videos
            self.call_later(self.find_duplicates, args)
            
        elif cmd_name == "export":
            # Export current playlist or all playlists
            self.call_later(self.handle_export_command, args)
            
        elif cmd_name == "delete":
            # Delete videos or playlist
            if not args or args[0] == "videos":
                # Delete selected/marked videos
                self.call_later(self.handle_delete_videos)
            elif args[0] == "playlist":
                # Delete current playlist  
                self.call_later(self.handle_delete_playlist)
            else:
                self.notify("Usage: :delete [videos|playlist]", severity="warning")
        
        elif cmd_name == "bulkedit":
            # Execute bulk edit
            dry_run = "--dry-run" in args if args else False
            self.call_later(self.execute_bulkedit, dry_run=dry_run)

        elif cmd_name == "transcript":
            # Run the user-configured transcript command, else the built-in fetch (cached
            # transcripts are used); --refetch forces the built-in fetch to ask YouTube again.
            if args == ["--refetch"]:
                self.call_later(self.fetch_transcripts_for_selection, True)
            elif args:
                self._notify_status(f"Unknown :transcript option {escape_markup(repr(' '.join(args)))}; "
                                    "the one option is --refetch", error=True)
            else:
                self.call_later(self.run_transcript_for_current_video)

        elif cmd_name == "grep":
            # Full-text search of cached transcripts (roadmap 4.4)
            self.call_later(self.grep_transcripts, " ".join(args))

        elif cmd_name == "run":
            # Run a named custom command on the current/marked videos (headline registry).
            self.call_later(self.handle_run_command, args)

        elif cmd_name == "set":
            # Update a setting at runtime (and persist it to the user config)
            self.handle_set_command(args)

        else:
            # Unknown command
            self.notify(f"Unknown command: {escape_markup(cmd_name)}", severity="error")
            
    def cancel_command(self) -> None:
        """Handle command cancellation."""
        # Just hide the command input
        if self.command_input:
            self.command_input.hide()

    async def run_transcript_for_current_video(self) -> None:
        """Run the user-configured transcript command on the current video.

        Resolves the command (`:set` > env > YAML), substitutes {url}/{id}, then
        runs it inside `with self.suspend():` so streaming tools (e.g. fabric)
        render directly in the terminal. Errors surface on the status bar.
        With no command configured, falls back to the built-in fetch (`g t`).
        """
        if not self.current_video:
            self._notify_status("No video selected", error=True)
            return

        template = resolve_transcript_command(
            self.settings, runtime_override=self._transcript_command_override
        )
        if not template:
            self._notify_status(
                'No transcript command set, so using the built-in fetch (g t). '
                'Run your own with :set transcript_command "yeet {url} | fabric -sp summarize"'
            )
            await self.fetch_transcripts_for_selection()
            return

        cmd = build_command(template, self.current_video)
        try:
            with self.suspend():
                exit_code = await asyncio.to_thread(run_transcript_command, cmd)
        except Exception as e:
            logger.error(f"Transcript command failed: {e}")
            self._notify_status(f"Transcript command error: {escape_markup(str(e))}", error=True)
            return
        finally:
            # Redraw the TUI after the external program returns.
            self.refresh()

        if exit_code == 0:
            self._notify_status("Transcript command finished")
        else:
            self._notify_status(f"Transcript command exited with code {exit_code}", error=True)

    def _marked_or_current_videos(self) -> List[Video]:
        """Videos a selection-aware command acts on: marked if any, else the current one.

        Mirrors the dd/yy/delete marked-else-current convention via the video column.
        """
        if not self.miller_view or not self.miller_view.video_column:
            return []
        vc = self.miller_view.video_column
        marked = vc.get_marked_videos()
        if marked:
            return list(marked)
        if 0 <= vc.selected_index < len(vc.videos):
            return [vc.videos[vc.selected_index]]
        return []

    async def handle_run_command(self, args: List[str]) -> None:
        """`:run <name>` — run a configured custom command on the current/marked videos.

        Resolves the registry (YAML ``commands:`` + ``YANGER_CMD_*``, plus ``transcript`` from the
        same resolver ``:transcript`` uses), operates on the marked selection if any else the
        current video, and confirms before running on a large selection. `:run` with no/unknown
        name surfaces the available command names.
        """
        registry, transcript_template = _load_run_registry(
            self.settings, self._transcript_command_override
        )
        if not registry:
            self._notify_status(
                "No custom commands configured. Add a 'commands:' map to config.yaml "
                "or set YANGER_CMD_<NAME>.",
                error=True,
            )
            return

        available = escape_markup(", ".join(sorted(registry)))
        if not args:
            self._notify_status(f"Usage: :run <name>   (available: {available})", error=True)
            return

        name = args[0].strip().lower()
        spec = registry.get(name)
        if spec is None:
            self._notify_status(f"Unknown command '{escape_markup(name)}'. Available: {available}",
                                error=True)
            return
        if (name == TRANSCRIPT_COMMAND_NAME and transcript_template
                and spec.template != transcript_template):
            logger.warning(
                f"custom command '{name}' ({spec.template!r}) overrides transcript_command "
                f"({transcript_template!r}) for :run; :transcript still runs the latter"
            )

        videos = self._marked_or_current_videos()
        if not videos:
            self._notify_status("No video selected", error=True)
            return

        # Refuse a doomed run (e.g. a video with no {title}) before asking the user to confirm it.
        try:
            resolve_commands(spec, videos, interactive=True)
        except ValueError as e:
            self._notify_status(f"Command '{escape_markup(name)}': {escape_markup(str(e))}",
                                error=True)
            return

        if spec.confirm or len(videos) > RUN_CONFIRM_THRESHOLD:
            # Confirm before running the user's shell: a `confirm: true` command always, or any
            # selection larger than the threshold (also guards a big batch against ARG_MAX).
            self._pending_run_spec = spec
            self._pending_run_videos = videos
            modal = ConfirmationModal(
                title="Confirm Run",
                message=f"Run '{escape_markup(name)}' on {len(videos)} videos?",
                details=f"Command: {escape_markup(spec.template)}",
                confirm_text="Run",
                cancel_text="Cancel",
                action="run_custom_command",
                dangerous=False,
            )
            await self.push_screen(modal)
        else:
            await self.run_custom_command(spec, videos)

    async def run_custom_command(self, spec, videos: List[Video]) -> None:
        """Run ``spec`` over ``videos`` inside a single suspend() block; report failures.

        - ``per-video``: one command per video, run sequentially (interactive/streaming tools
          render in the terminal).
        - ``batch``: ONE command with ``{urls}``/``{ids}`` for the whole selection.
        suspend() wraps the WHOLE run (not each command) to avoid screen flicker. All injected
        url/id are shlex-quoted by build_command/build_batch_command.
        """
        # resolve_commands owns the batch/per-video dispatch (shared with the MCP tool).
        # interactive=True enables the TUI-only {title} and stdin; a refusal (e.g. a video with
        # no title) is reported here, before suspend(), so nothing runs.
        try:
            runs = resolve_commands(spec, videos, interactive=True)
        except ValueError as e:
            self._notify_status(
                f"Command '{escape_markup(spec.name)}': {escape_markup(str(e))}", error=True)
            return
        exit_codes: List[int] = []
        try:
            with self.suspend():
                for ids, cmd in runs:
                    exit_codes.append(
                        await asyncio.to_thread(run_command, cmd, build_stdin(spec, ids))
                    )
        except Exception as e:
            logger.error(f"Custom command '{spec.name}' failed: {e}")
            self._notify_status(
                f"Command '{escape_markup(spec.name)}' error: {escape_markup(str(e))}", error=True)
            return
        finally:
            # Redraw the TUI after the external program(s) return.
            self.refresh()

        failures = [rc for rc in exit_codes if rc != 0]
        if not failures:
            self._notify_status(f"'{escape_markup(spec.name)}' finished ({len(videos)} video(s))")
        else:
            # Denominator is invocation count (batch = 1 run over N videos).
            self._notify_status(
                f"'{escape_markup(spec.name)}': {len(failures)} of {len(runs)} run(s) exited non-zero",
                error=True,
            )

    def handle_set_command(self, args: List[str]) -> None:
        """`:set`: show or change a setting, in memory and in the user's config.yaml.

        :set                         settings that differ from the built-in default
        :set <section>               every setting in a section, e.g. transcripts.proxy
        :set <key>                   one setting's value (a trailing ? is accepted)
        :set <key> <value>           change it: the value is type-checked, and the reply
                                     says when the change takes effect (config/settable.py)
        :set commands.<name> "<t>"   a bare-string custom command
        """
        if not args:
            self._show_settings(
                settable.changed_keys(self.settings),
                empty="All settings are at their built-in defaults. "
                      f"List a section with :set <section>: {', '.join(settable.SECTIONS)}",
            )
            return

        key = args[0].rstrip("?")
        if key.lower().startswith("commands."):
            if len(args) < 2:
                self._notify_status('Usage: :set commands.<name> "<template>"', error=True)
                return
            value = " ".join(args[1:])  # parse_command already strips matched quotes
            name = key[len("commands."):].strip().lower()
            if not name or not value.strip():
                self._notify_status('Usage: :set commands.<name> "<template>"', error=True)
                return
            # Status bar and toast parse markup: escape user text (a '[/]' would crash them).
            shown = escape_markup(name)
            if isinstance(self.settings.commands.get(name), dict):
                # Overwriting would silently drop its mode/confirm/stdin keys.
                self._notify_status(
                    f"commands.{shown} is a long-form entry; edit it in config.yaml", error=True
                )
                return
            try:
                save_user_setting(f"commands.{name}", value, self.config_dir)
            except ValueError as e:
                # Refused by the on-disk state (long-form entry, non-mapping commands:): no change.
                self._notify_status(f"Not set: {escape_markup(str(e))}", error=True)
                return
            except Exception as e:
                logger.error(f"Failed to persist commands.{name}: {e}")
                self.settings.commands[name] = value
                self._notify_status(
                    f"Set in memory, but failed to persist: {escape_markup(str(e))}", error=True
                )
                return
            self.settings.commands[name] = value  # usable by :run at once
            # Echo the stored template: parse_command's shlex drops unprotected inner quotes.
            msg = f"Set commands.{shown} = {escape_markup(value)} (persisted to user config)"
            if env_key := shadowing_env_var(name):
                msg += f" (shadowed this session by {escape_markup(env_key)})"
            self._notify_status(msg)
            return

        if key.lower() in settable.SECTIONS:
            self._show_settings(settable.keys_in(key.lower()))
            return
        try:
            key = settable.resolve_key(key)
            if len(args) == 1:
                self._show_settings([key])
                return
            value = settable.parse_value(self.settings, key, " ".join(args[1:]))
            if key == "ui.colorscheme":
                self._check_colorscheme(value)
        except settable.SettingError as e:
            prefix = "Not set: " if len(args) > 1 else ""
            self._notify_status(escape_markup(f"{prefix}{e}"), error=True)
            return

        settable.set_value(self.settings, key, value)
        if key == "transcripts.transcript_command":
            # The runtime override beats an exported YANGER_TRANSCRIPT_COMMAND this session.
            self._transcript_command_override = value
        elif key == "ui.colorscheme":
            self.theme = value if value != "default" else "textual-dark"
        when = settable.SETTABLE[key]
        shown = f"{key} = {settable.display(key, value)}"
        try:
            save_user_setting(key, value, self.config_dir)
        except Exception as e:
            logger.error(f"Failed to persist {key}: {e}")
            self._notify_status(
                escape_markup(f"Set {shown} in memory ({when}), but failed to save: {e}"),
                error=True,
            )
            return
        msg = f"Set {shown}: {when}; saved to config.yaml"
        if note := settable.env_note(key):
            msg += f" (but {note})"
        self._notify_status(escape_markup(msg))

    def _check_colorscheme(self, name: str) -> None:
        """Refuse a theme Textual does not have, rather than set a no-op."""
        try:
            available = self.available_themes
        except AttributeError:  # Textual < 0.86 has no themes (see _apply_colorscheme)
            raise settable.SettingError("this Textual version has no themes") from None
        if name != "default" and name not in available:
            raise settable.SettingError(
                f"no theme {name!r}; available: default, {', '.join(sorted(available))}")

    def _show_settings(self, keys: List[str], empty: str = "") -> None:
        """List settings with their values, and any environment variable that changes one."""
        if not keys:
            self._notify_status(empty)
            return
        lines = []
        for key in keys:
            line = f"{key} = {settable.display(key, settable.get_value(self.settings, key))}"
            if note := settable.env_note(key):
                line += f"  ({note})"
            lines.append(line)
        self.notify(escape_markup("\n".join(lines)), timeout=15)

    async def grep_transcripts(self, query: str) -> None:
        """`:grep <text>`: search all cached transcripts and list the hits in one toast."""
        if not query.strip():
            self._notify_status("Usage: :grep <text>", error=True)
            return
        try:
            found = await asyncio.to_thread(self._cache.search_transcript_segments,
                                            query, None, GREP_VIDEO_LIMIT)
        except (sqlite3.Error, ValueError) as e:  # ValueError: a query of only NULs
            logger.error(f"Transcript search failed: {e}")
            self._notify_status(f"Transcript search failed: {escape_markup(str(e))}",
                                error=True)
            return
        # One toast line per hit: newlines inside a caption are flattened. Toasts parse
        # markup, so every '[' in transcript text and titles is escaped (escape_markup).
        def literal(text: str) -> str:
            return escape_markup(" ".join(text.split()))

        lines = []
        for hit in found["hits"]:
            secs = int(hit["start"])
            name = literal(hit["title"] or hit["video_id"])
            lines.append(f"{secs // 60:02d}:{secs % 60:02d}  {name}: {literal(hit['snippet'])}")
        summary = (f"{len(lines)} transcript hits in {found['video_count']} videos"
                   if lines else "No transcript matches")
        if found["errors"]:
            kinds = ", ".join(f"{k}: {n}" for k, n in sorted(found["errors"].items()))
            lines.append(f"{sum(found['errors'].values())} transcripts not searchable ({kinds})")
        self.notify("\n".join([summary, *lines]), timeout=15,
                    severity="warning" if found["errors"] else "information")
        if self.status_bar:
            self.status_bar.update_status(f"grep: {summary}", "")

    def _notify_status(self, message: str, error: bool = False) -> None:
        """Show a message on both the toast and the status bar."""
        self.notify(message, severity="error" if error else "information", timeout=5)
        if self.status_bar:
            self.status_bar.update_status(message, "")

    async def execute_bulkedit(self, dry_run: bool = False) -> None:
        """Execute bulk edit functionality."""
        if not self.bulk_editor:
            self.notify("Bulk editor not available", severity="error")
            return

        if not self.playlists:
            self.notify("No playlists available for bulk edit", severity="warning")
            return

        # Prepare data for bulk edit
        videos_by_playlist = {}

        # Collect all videos from all playlists
        for playlist in self.playlists:
            if playlist.is_virtual:
                continue  # Skip virtual playlists

            # Try to get cached videos first
            videos = self._cache.get_videos(playlist.id)

            if not videos and self.api_client:
                # Fetch from API if not cached
                try:
                    videos = await asyncio.to_thread(
                        self.api_client.get_playlist_items,
                        playlist.id
                    )
                    # Cache the fetched videos
                    self._cache.set_videos(playlist.id, videos)
                except Exception as e:
                    logger.warning(f"Failed to fetch videos for playlist {playlist.title}: {e}")
                    videos = []

            videos_by_playlist[playlist.id] = videos

        # Execute bulk edit. The external editor (vim/etc.) needs the raw
        # terminal, so suspend the TUI and run the whole parse-and-return step
        # off the event loop in a worker thread -- mirrors the :transcript
        # handler (run_transcript_for_current_video). bulk_edit is synchronous.
        try:
            try:
                with self.suspend():
                    changes, results = await asyncio.to_thread(
                        self.bulk_editor.bulk_edit,
                        self.playlists,
                        videos_by_playlist,
                        dry_run=dry_run,
                    )
            finally:
                # Redraw the TUI after the editor returns (even if parsing
                # raised), mirroring the transcript handler's finally-refresh.
                self.refresh()

            # Propagate the CLI --dry-run flag onto changes so the confirm
            # handler (on_bulk_edit_confirmed) honors it. Without this, only the
            # preview's "Dry Run" button set the flag and `:bulkedit --dry-run`
            # would apply REAL mutations on Apply.
            changes.dry_run = dry_run

            if changes.is_empty():
                self.notify("No changes made", timeout=2)
                return

            # Show preview modal
            preview = BulkEditPreview(changes)
            preview.dry_run = dry_run
            self.push_screen(preview)

        except Exception as e:
            logger.error(f"Error during bulk edit: {e}")
            self.notify(f"Bulk edit failed: {escape_markup(str(e))}", severity="error")

    async def on_bulk_edit_confirmed(self, message: BulkEditConfirmed) -> None:
        """Handle bulk edit confirmation."""
        if not self.bulk_editor or not self.api_client:
            self.notify("Bulk editor not available", severity="error")
            return

        changes = message.changes
        dry_run = getattr(changes, 'dry_run', False)

        try:
            # Create operation for undo support
            if not dry_run:
                bulk_op = BulkEditOperation(self.api_client, changes)
                success = await asyncio.to_thread(self._operation_stack.execute, bulk_op)

                if success:
                    self.notify(f"Bulk edit completed: {changes.summary()}", timeout=5)

                    # Invalidate cache for affected playlists
                    affected_playlists = set()
                    for move in changes.moves:
                        affected_playlists.add(move.source_playlist_id)
                        affected_playlists.add(move.target_playlist_id)
                    for reorder in changes.reorders:
                        affected_playlists.add(reorder.playlist_id)
                    for video, playlist_id in changes.deletions:
                        affected_playlists.add(playlist_id)

                    for playlist_id in affected_playlists:
                        self._cache.invalidate_playlist(playlist_id)

                    # Refresh current view
                    if self.current_playlist:
                        await self.load_playlist_videos(self.current_playlist)

                    # Update status bar
                    if self.status_bar:
                        self.status_bar.update_status(
                            "Press 'u' to undo bulk edit",
                            f"{self.api_client.get_quota_remaining()}/10000"
                        )
                else:
                    self.notify("Bulk edit failed", severity="error")
            else:
                # Dry run - just show what would happen
                self.notify(f"DRY RUN - Would apply: {changes.summary()}", timeout=5)

        except Exception as e:
            logger.error(f"Error applying bulk edit: {e}")
            self.notify(f"Bulk edit failed: {escape_markup(str(e))}", severity="error")

    def on_bulk_edit_cancelled(self, message: BulkEditCancelled) -> None:
        """Handle bulk edit cancellation."""
        self.notify("Bulk edit cancelled", timeout=2)
    
    async def handle_delete_videos(self) -> None:
        """Handle dD command to delete videos from playlist."""
        if not self.miller_view or not self.miller_view.video_column:
            self.notify("No videos to delete", severity="warning")
            return
        
        video_column = self.miller_view.video_column
        
        # Get videos to delete (marked or current)
        marked_videos = video_column.get_marked_videos()
        if marked_videos:
            videos_to_delete = marked_videos
            message = f"Delete {len(marked_videos)} marked videos?"
            details = "This will permanently remove them from the playlist."
        elif 0 <= video_column.selected_index < len(video_column.videos):
            videos_to_delete = [video_column.videos[video_column.selected_index]]
            message = f"Delete '{escape_markup(videos_to_delete[0].title)}'?"
            details = "This will permanently remove it from the playlist."
        else:
            self.notify("No video selected", severity="warning")
            return

        # ui.confirm_delete: false skips the dialog. `u` undoes a video delete; gd (no undo)
        # always asks.
        if not self.settings.ui.confirm_delete:
            await self.execute_delete_videos(videos_to_delete)
            return
        
        # Show confirmation dialog
        modal = ConfirmationModal(
            title="Confirm Delete",
            message=message,
            details=details,
            confirm_text="Delete",
            cancel_text="Cancel",
            action="delete_videos",
            dangerous=True
        )
        
        # Store the videos for deletion after confirmation
        self._pending_delete_videos = videos_to_delete
        await self.push_screen(modal)
    
    async def handle_delete_playlist(self) -> None:
        """Handle gd command to delete a playlist."""
        if not self.current_playlist:
            self.notify("No playlist selected", severity="warning")
            return
        
        # Check if it's a special playlist that can't be deleted
        if self.current_playlist.is_special:
            self.notify(f"Cannot delete special playlist "
                        f"'{escape_markup(self.current_playlist.title)}'", severity="error")
            return
        
        # Get video count for warning
        video_count = len(self.current_videos) if self.current_videos else 0
        
        message = f"Delete playlist '{escape_markup(self.current_playlist.title)}'?"
        if video_count > 0:
            details = f"WARNING: This playlist contains {video_count} videos. Deletion cannot be undone!"
        else:
            details = "This action cannot be undone."
        
        # Show confirmation dialog
        modal = ConfirmationModal(
            title="Confirm Playlist Deletion",
            message=message,
            details=details,
            confirm_text="Delete Playlist",
            cancel_text="Cancel",
            action="delete_playlist",
            dangerous=True
        )
        
        await self.push_screen(modal)
    
    def on_confirmation_result(self, message: ConfirmationResult) -> None:
        """Handle confirmation dialog result."""
        if not message.confirmed:
            self.notify("Cancelled", timeout=1)
            return
        
        if message.action == "delete_videos":
            # Execute video deletion
            if hasattr(self, '_pending_delete_videos'):
                self.call_later(self.execute_delete_videos, self._pending_delete_videos)
                delattr(self, '_pending_delete_videos')
        elif message.action == "delete_playlist":
            # Execute playlist deletion
            self.call_later(self.execute_delete_playlist)
        elif message.action == "run_custom_command":
            # Execute the custom command confirmed for a large selection.
            spec = getattr(self, "_pending_run_spec", None)
            videos = getattr(self, "_pending_run_videos", None)
            if spec is not None and videos:
                self.call_later(self.run_custom_command, spec, videos)
            self._pending_run_spec = None
            self._pending_run_videos = None
    
    async def execute_delete_videos(self, videos: List[Video]) -> None:
        """Execute the actual video deletion."""
        try:
            if not self.current_playlist:
                return
            
            # Create delete operation for undo support
            delete_op = DeleteVideosOperation(
                api_client=self.api_client,
                playlist_id=self.current_playlist.id,
                videos=videos
            )
            
            # Execute through operation stack
            success = await asyncio.to_thread(self._operation_stack.execute, delete_op)
            
            if success:
                # Remove videos from UI
                if self.miller_view and self.miller_view.video_column:
                    remaining_videos = [v for v in self.current_videos if v not in videos]
                    self.current_videos = remaining_videos
                    await self.miller_view.set_videos(remaining_videos)

                    # Clear marks if any
                    self.miller_view.video_column.clear_marks()

                # The whole playlist (not a filtered view) minus the deleted, so neither
                # clearing a filter nor revisiting from the cache brings them back.
                self.unfiltered_videos = [v for v in self.unfiltered_videos if v not in videos]
                self._cache.set_videos(self.current_playlist.id, self.unfiltered_videos)
                self._adjust_item_count(self.current_playlist.id, -len(videos))

                video_word = "video" if len(videos) == 1 else "videos"
                self.notify(f"Deleted {len(videos)} {video_word}", timeout=2)
                
                # Log the deletion
                if self.command_logger:
                    self.command_logger.log_operation(
                        "delete_videos",
                        success=True,
                        details={"count": len(videos), "playlist": self.current_playlist.title}
                    )
                
                # Update status bar
                if self.status_bar:
                    self.status_bar.update_status(
                        "",
                        f"{self.api_client.get_quota_remaining()}/10000"
                    )
            else:
                self.notify("Delete operation failed", severity="error")
                
        except Exception as e:
            logger.error(f"Error deleting videos: {e}")
            self.notify(f"Delete failed: {escape_markup(str(e))}", severity="error")
    
    async def sort_videos(self, field: str, reverse: bool = False) -> None:
        """Sort videos in the current playlist.
        
        Args:
            field: Field to sort by (title, date, views, duration, position)
            reverse: Whether to sort in descending order
        """
        if not self.miller_view or not self.miller_view.video_column:
            self.notify("No videos to sort", severity="warning")
            return
        
        videos = self.current_videos
        if not videos:
            self.notify("No videos to sort", severity="warning")
            return
        
        try:
            # Sort based on field
            if field == "title":
                sorted_videos = sorted(videos, key=lambda v: v.title.lower(), reverse=reverse)
                sort_desc = f"title ({'desc' if reverse else 'asc'})"
            elif field == "date":
                sorted_videos = sorted(videos, 
                                     key=lambda v: v.added_at or datetime.min, 
                                     reverse=not reverse)  # Most recent first by default
                sort_desc = f"date added ({'oldest first' if reverse else 'newest first'})"
            elif field == "views":
                sorted_videos = sorted(videos, 
                                     key=lambda v: v.view_count or 0, 
                                     reverse=not reverse)  # Most views first by default
                sort_desc = f"views ({'least first' if reverse else 'most first'})"
            elif field == "duration":
                # Parse ISO 8601 duration for sorting
                def parse_duration(duration_str):
                    if not duration_str:
                        return 0
                    # Simple parser for PT#M#S format
                    import re
                    match = re.match(r'PT(?:(\d+)H)?(?:(\d+)M)?(?:(\d+)S)?', duration_str)
                    if match:
                        hours = int(match.group(1) or 0)
                        minutes = int(match.group(2) or 0)  
                        seconds = int(match.group(3) or 0)
                        return hours * 3600 + minutes * 60 + seconds
                    return 0
                
                sorted_videos = sorted(videos, 
                                     key=lambda v: parse_duration(v.duration), 
                                     reverse=not reverse)  # Longest first by default
                sort_desc = f"duration ({'shortest first' if reverse else 'longest first'})"
            elif field == "position":
                sorted_videos = sorted(videos, key=lambda v: v.position, reverse=reverse)
                sort_desc = f"position ({'reverse' if reverse else 'original'})"
            else:
                self.notify(f"Unknown sort field: {escape_markup(field)}", severity="error")
                self.notify("Valid fields: title, date, views, duration, position", severity="info")
                return
            
            # Update the video column with sorted videos
            self.current_videos = sorted_videos
            await self.miller_view.set_videos(sorted_videos)
            
            self.notify(f"Sorted by {sort_desc}", timeout=2)
            
            # Log the sort operation
            if self.command_logger:
                self.command_logger.log_operation(
                    "sort_videos",
                    success=True,
                    details={"field": field, "reverse": reverse, "count": len(sorted_videos)}
                )
                
        except Exception as e:
            logger.error(f"Error sorting videos: {e}")
            self.notify(f"Sort failed: {escape_markup(str(e))}", severity="error")
    
    async def execute_delete_playlist(self) -> None:
        """Execute the actual playlist deletion."""
        try:
            if not self.current_playlist:
                return
            
            playlist_to_delete = self.current_playlist
            playlist_title = playlist_to_delete.title
            
            # Delete the playlist
            if playlist_to_delete.is_virtual:
                # Delete virtual playlist from cache
                self._cache.delete_virtual_playlist(playlist_to_delete.id)
                logger.info(f"Deleted virtual playlist: {playlist_title}")
            else:
                # Delete real playlist via API
                await asyncio.to_thread(
                    self.api_client.delete_playlist,
                    playlist_to_delete.id
                )
                logger.info(f"Deleted playlist: {playlist_title}")
            
            self.notify(f"Deleted playlist: {escape_markup(playlist_title)}", timeout=3)
            
            # Log the deletion
            if self.command_logger:
                self.command_logger.log_operation(
                    "delete_playlist",
                    success=True,
                    details={"playlist": playlist_title, "virtual": playlist_to_delete.is_virtual}
                )
            
            # Refresh playlist list and navigate to first available playlist
            await self.refresh_playlist_list()
            
            # Select first playlist if available
            if self.miller_view and self.miller_view.playlist_column:
                if self.miller_view.playlist_column.playlists:
                    self.miller_view.playlist_column.selected_index = 0
                    first_playlist = self.miller_view.playlist_column.playlists[0]
                    await self.handle_playlist_selection(first_playlist)
                else:
                    # No playlists left
                    self.current_playlist = None
                    self.current_videos = []
                    if self.miller_view:
                        await self.miller_view.set_videos([])
                        
        except Exception as e:
            logger.error(f"Error deleting playlist: {e}")
            self.notify(f"Delete failed: {escape_markup(str(e))}", severity="error")
    
    async def show_statistics(self, args: List[str]) -> None:
        """Show statistics for current playlist or all playlists.
        
        Args:
            args: Command arguments (e.g., ["all"] for all playlists)
        """
        from .statistics import PlaylistAnalyzer
        
        analyzer = PlaylistAnalyzer()
        
        # Check if we want stats for all playlists
        if args and args[0] == "all":
            # TODO: Implement all playlists comparison
            self.notify("All playlists statistics not yet implemented", severity="warning")
            return
        
        # Show stats for current playlist
        if not self.current_videos:
            self.notify("No videos loaded to analyze", severity="warning")
            return
        
        # Check if detailed stats requested
        detailed = args and args[0] == "detailed"
        
        # Analyze current playlist
        playlist_name = self.current_playlist.title if self.current_playlist else "Current Videos"
        stats = analyzer.analyze(self.current_videos, playlist_name)
        
        # Format and display
        formatted_stats = analyzer.format_stats(stats, detailed=detailed)
        
        # Use notify with longer timeout for stats
        self.notify(escape_markup(formatted_stats), timeout=30)
    
    async def find_duplicates(self, args: List[str]) -> None:
        """Find duplicate videos in current playlist or across all playlists.
        
        Args:
            args: Command arguments (e.g., ["all"] for cross-playlist search)
        """
        from .duplicates import DuplicateDetector
        
        detector = DuplicateDetector()
        
        # Check if we want cross-playlist duplicate search
        if args and args[0] == "all":
            # Find duplicates across all playlists
            if not self.playlists:
                self.notify("No playlists loaded", severity="warning")
                return
            
            # Gather all playlists and their videos
            all_playlist_videos = []
            for playlist in self.playlists:
                # Skip special and virtual playlists
                if playlist.is_special or playlist.is_virtual:
                    continue
                
                # Try to get from cache first
                videos = self._cache.get_videos(playlist.id)
                if videos:
                    all_playlist_videos.append((playlist, videos))
            
            if not all_playlist_videos:
                self.notify("No playlist videos cached. Load some playlists first.", severity="warning")
                return
            
            # Find cross-playlist duplicates
            duplicates = detector.find_duplicates_across(all_playlist_videos)
            formatted = detector.format_duplicates(duplicates)
            self.notify(escape_markup(formatted), timeout=30)
            
        else:
            # Find duplicates in current playlist
            if not self.current_videos:
                self.notify("No videos loaded to check for duplicates", severity="warning")
                return
            
            playlist_name = self.current_playlist.title if self.current_playlist else "Current Videos"
            duplicates = detector.find_duplicates(self.current_videos, playlist_name)
            
            # Format and display
            formatted = detector.format_duplicates(duplicates)
            self.notify(escape_markup(formatted), timeout=20)
