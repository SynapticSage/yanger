"""Caching system for YouTube Ranger.

Provides persistent caching of playlist and video data using SQLite.
"""
# Modified: 2025-08-08

import hashlib
import re
import sqlite3
import json
import time
from pathlib import Path
from typing import Dict, List, Optional, Tuple, Any
from dataclasses import dataclass, field, asdict
from datetime import datetime, timedelta
import logging

from .models import Video, Playlist, PrivacyStatus
from .table_views import drop_views, ensure_views


logger = logging.getLogger(__name__)


@dataclass
class CacheEntry:
    """Single cache entry with TTL."""
    videos: List[Video]
    timestamp: float
    hits: int = 0


def default_cache_dir() -> Path:
    """Canonical cache directory, resolved at call time by config.paths.cache_dir().

    ``$YANGER_CACHE_DIR``, else config.yaml's ``cache.directory``, else the XDG cache root
    ($XDG_CACHE_HOME/yanger or ~/.cache/yanger). Shared by ``PersistentCache``, ``yanger
    reset`` and the TUI/MCP/CLI, so they never split.
    """
    from .config import paths
    return paths.cache_dir()


# --- Schema migrations -------------------------------------------------------------
# Ordered, idempotent steps applied via PRAGMA user_version. The Nth entry migrates the db
# TO user_version N. Each must be safe to re-run (guarded), so a legacy db (created before
# this framework, user_version 0) or a partially-migrated db converges correctly. This
# replaces the old no-op schema_version bump (which advanced the number WITHOUT running any
# migration) and the ad-hoc ALTERs that lived in a hot write path.

def _migration_1_virtual_video_metadata(conn) -> None:
    """v1: virtual_videos gains description / thumbnail_url / duration / metadata_fetched_at.

    Previously bolted on by an ALTER inside update_virtual_video_metadata (run on every
    write). Guarded add-if-absent, so it's a no-op on dbs that already have the columns.
    """
    existing = {row[1] for row in conn.execute("PRAGMA table_info(virtual_videos)").fetchall()}
    for name, decl in (
        ("description", "TEXT"),
        ("thumbnail_url", "TEXT"),
        ("duration", "TEXT"),
        ("metadata_fetched_at", "TIMESTAMP"),
    ):
        if name not in existing:
            conn.execute(f"ALTER TABLE virtual_videos ADD COLUMN {name} {decl}")


def _migration_2_quota_usage(conn) -> None:
    """v2: quota_usage table for cross-process YouTube API quota tracking.

    Keyed by the Pacific-midnight reset window (reset_key = YYYY-MM-DD in America/Los_Angeles),
    so the count auto-resets when the window rolls over — a new key simply starts at 0.
    """
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS quota_usage (
            reset_key TEXT PRIMARY KEY,
            used INTEGER NOT NULL DEFAULT 0
        )
        """
    )


def _migration_3_watch_events(conn) -> None:
    """v3 (roadmap 4.1): watch_events, one row per watch read from a Takeout watch history.

    Independent of virtual playlists: replacing or deleting History never deletes events.
    watched_at is ISO-8601 UTC truncated to seconds ('2025-08-13T23:50:23+00:00'), so the
    same watch read from the HTML export (seconds) and the JSON export (millis) is one row.
    is_ad marks an ad impression ("From Google Ads"), so analyses can exclude ads.
    """
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS watch_events (
            video_id TEXT NOT NULL,
            watched_at TEXT NOT NULL,
            title TEXT,
            channel_title TEXT,
            channel_id TEXT,
            is_ad INTEGER NOT NULL DEFAULT 0,
            imported_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            PRIMARY KEY (video_id, watched_at)
        )
        """
    )


def _migration_4_transcript_fts(conn) -> None:
    """v4 (roadmap 4.4): full-text index of transcripts, one FTS5 row per caption segment.

    transcript_fts holds each segment's text plus its video_id and start second (not
    indexed), so a hit can link to the moment it was said. transcript_fts_state has one row
    per indexed video: fetched_at is the video_transcripts.fetched_at the rows were built
    from (a re-fetch changes it, which marks the video for re-indexing), and error is
    'no_json' / 'bad_json' / 'no_segments' for a transcript that could not be indexed. DDL only: existing
    transcripts are indexed by the first search (index_pending_transcripts).
    """
    conn.execute(
        "CREATE VIRTUAL TABLE IF NOT EXISTS transcript_fts USING fts5("
        "text, video_id UNINDEXED, start UNINDEXED, "
        "tokenize='porter unicode61 remove_diacritics 2')"
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS transcript_fts_state (
            video_id TEXT PRIMARY KEY,
            fetched_at TEXT,
            segment_count INTEGER NOT NULL,
            error TEXT,
            indexed_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
        """
    )


def _migration_5_transcript_source(conn) -> None:
    """v5 (roadmap 4.12): video_transcripts.source, the path that fetched a transcript.

    'api' (youtube-transcript-api) or 'yt-dlp' (the fallback). NULL means not recorded:
    the row was written by a yanger that did not record it, or is not a SUCCESS row.
    Existing rows are not backfilled. Guarded add-if-absent, like migration 1.
    """
    existing = {row[1] for row in conn.execute("PRAGMA table_info(video_transcripts)")}
    if "source" not in existing:
        conn.execute("ALTER TABLE video_transcripts ADD COLUMN source TEXT")


def _migration_6_music_signals(conn) -> None:
    """v6 (roadmap 4.15): YouTube's own music signals, for the backfill queue's skip_music.

    virtual_videos.category_id is the API's snippet.categoryId, cached by fetch-metadata:
    NULL = not fetched since 4.15, '' = fetched but YouTube gave none (or no longer returns
    the video), '10' = Music. watch_events.is_music is Takeout's YouTube Music marker:
    NULL = imported before 4.15, 0 = YouTube, 1 = YouTube Music. Existing rows are not
    backfilled. Guarded add-if-absent, like migrations 1 and 5.
    """
    for table, column, decl in (("virtual_videos", "category_id", "TEXT"),
                                ("watch_events", "is_music", "INTEGER")):
        existing = {row[1] for row in conn.execute(f"PRAGMA table_info({table})")}
        if column not in existing:
            conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {decl}")


# Append new migrations here; never reorder or delete existing entries (user_version is a
# durable index into this tuple).
_MIGRATIONS = (
    _migration_1_virtual_video_metadata,
    _migration_2_quota_usage,
    _migration_3_watch_events,
    _migration_4_transcript_fts,
    _migration_5_transcript_source,
    _migration_6_music_signals,
)


def _segments_from_json(transcript_json: str) -> List[Tuple[float, str]]:
    """(start, text) per segment of a cached transcript JSON (TranscriptData.to_dict).

    Raises ValueError / KeyError / TypeError when the JSON is not that shape.
    """
    segments = []
    for seg in json.loads(transcript_json)['segments']:
        text = seg['text']
        if not isinstance(text, str):
            raise TypeError(f"segment text is {type(text).__name__}, not str")
        segments.append((float(seg['start']), text))
    return segments


class PersistentCache:
    """SQLite-based persistent cache for playlists and videos."""

    # Latest schema version = number of migrations. Stored per-db in PRAGMA user_version.
    SCHEMA_VERSION = len(_MIGRATIONS)

    def __init__(self, cache_dir: Optional[Path] = None, 
                 ttl_days: Optional[int] = None,
                 auto_cleanup: Optional[bool] = None):
        """Initialize persistent cache.
        
        Args:
            cache_dir: Directory for cache database (default: default_cache_dir())
            ttl_days: Time-to-live in days (default: config cache.ttl_days, 7)
            auto_cleanup: Automatically clean expired entries (default: config
                cache.auto_cleanup, True). An explicit argument beats the config.
        """
        if ttl_days is None or auto_cleanup is None:
            from .config.settings import configured_cache_settings
            configured = configured_cache_settings()
            ttl_days = configured.ttl_days if ttl_days is None else ttl_days
            auto_cleanup = configured.auto_cleanup if auto_cleanup is None else auto_cleanup
        self.ttl_days = ttl_days
        self.auto_cleanup = auto_cleanup
        
        # Setup cache directory
        if cache_dir is None:
            cache_dir = default_cache_dir()
        self.cache_dir = Path(cache_dir)
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        
        # Database path
        self.db_path = self.cache_dir / "cache.db"
        
        # Initialize database
        self._init_database()
        
        # Cleanup expired entries on startup
        if auto_cleanup:
            self.cleanup_expired()
            
        logger.info(f"Initialized persistent cache at {self.db_path}")
    
    def _connect(self) -> sqlite3.Connection:
        """Open a SQLite connection with foreign keys enforced.

        SQLite enforces foreign keys per-connection (default OFF), so every
        connection in this module must opt in or ON DELETE CASCADE silently
        no-ops (leaking orphaned videos / virtual_videos rows).
        """
        conn = sqlite3.connect(self.db_path)
        conn.execute("PRAGMA foreign_keys = ON")
        # WAL lets a reader and a writer coexist; busy_timeout makes a blocked
        # connection wait+retry instead of raising immediately. Both matter now that
        # MCP off-loads writes to a thread while the TUI reads — otherwise concurrent
        # access surfaces "database is locked". journal_mode persists in the db file;
        # busy_timeout is per-connection so it is set on every connect.
        conn.execute("PRAGMA busy_timeout = 5000")
        conn.execute("PRAGMA journal_mode = WAL")
        return conn

    def db_connection(self):
        """Get a database connection context manager."""
        return self._connect()

    def _init_database(self) -> None:
        """Initialize SQLite database with schema."""
        with self._connect() as conn:
            # Create tables
            conn.execute("""
                CREATE TABLE IF NOT EXISTS cache_metadata (
                    key TEXT PRIMARY KEY,
                    value TEXT,
                    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                )
            """)
            
            conn.execute("""
                CREATE TABLE IF NOT EXISTS playlists (
                    id TEXT PRIMARY KEY,
                    title TEXT NOT NULL,
                    description TEXT,
                    item_count INTEGER,
                    privacy_status TEXT,
                    channel_id TEXT,
                    channel_title TEXT,
                    etag TEXT,
                    cached_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    accessed_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    hit_count INTEGER DEFAULT 0
                )
            """)
            
            conn.execute("""
                CREATE TABLE IF NOT EXISTS videos (
                    id TEXT,
                    playlist_id TEXT,
                    playlist_item_id TEXT PRIMARY KEY,
                    title TEXT NOT NULL,
                    channel_title TEXT,
                    description TEXT,
                    position INTEGER,
                    duration TEXT,
                    view_count INTEGER,
                    added_at TIMESTAMP,
                    published_at TIMESTAMP,
                    cached_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    FOREIGN KEY (playlist_id) REFERENCES playlists(id) ON DELETE CASCADE
                )
            """)
            
            # Create indices for performance
            conn.execute("CREATE INDEX IF NOT EXISTS idx_videos_playlist ON videos(playlist_id)")
            # The 4.2 table views look videos up by id once per row.
            conn.execute("CREATE INDEX IF NOT EXISTS idx_videos_id ON videos(id)")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_playlists_cached ON playlists(cached_at)")
            
            # Virtual playlists tables
            conn.execute("""
                CREATE TABLE IF NOT EXISTS virtual_playlists (
                    id TEXT PRIMARY KEY,
                    title TEXT NOT NULL,
                    description TEXT,
                    source TEXT,  -- 'takeout', 'manual'
                    imported_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    video_count INTEGER DEFAULT 0,
                    is_active BOOLEAN DEFAULT 1
                )
            """)
            
            conn.execute("""
                CREATE TABLE IF NOT EXISTS virtual_videos (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    playlist_id TEXT NOT NULL,
                    video_id TEXT NOT NULL,
                    title TEXT,
                    channel_title TEXT,
                    added_at TIMESTAMP,
                    position INTEGER,
                    FOREIGN KEY (playlist_id) REFERENCES virtual_playlists(id) ON DELETE CASCADE,
                    UNIQUE(playlist_id, video_id)
                )
            """)
            
            # Create indices for virtual tables
            conn.execute("CREATE INDEX IF NOT EXISTS idx_virtual_videos_playlist ON virtual_videos(playlist_id)")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_virtual_videos_video ON virtual_videos(video_id)")

            # Video transcripts table
            conn.execute("""
                CREATE TABLE IF NOT EXISTS video_transcripts (
                    video_id TEXT PRIMARY KEY,
                    transcript_text BLOB,  -- Compressed transcript (gzip)
                    transcript_json TEXT,  -- JSON with timestamps and metadata
                    language TEXT,
                    fetched_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    auto_generated BOOLEAN,
                    fetch_status TEXT  -- 'SUCCESS', 'NOT_AVAILABLE', 'ERROR'
                )
            """)

            # Create index for transcript lookups
            conn.execute("CREATE INDEX IF NOT EXISTS idx_transcripts_video ON video_transcripts(video_id)")

            # Apply versioned migrations (PRAGMA user_version), replacing the former no-op
            # schema_version bump. The 4.2 table views are dropped first (SQLite refuses to
            # drop or rebuild what a view reads) and recreated after.
            if conn.execute("PRAGMA user_version").fetchone()[0] < self.SCHEMA_VERSION:
                drop_views(conn)
            self._run_migrations(conn)
            ensure_views(conn)

            conn.commit()

    def _run_migrations(self, conn) -> None:
        """Bring the db up to SCHEMA_VERSION via ordered steps keyed on PRAGMA user_version.

        Each migration runs once; user_version is bumped only AFTER the step succeeds, so a
        crash mid-step leaves user_version un-advanced and the step re-runs next construction.
        A legacy db is at user_version 0 and gets every step.

        IMPORTANT: steps are NOT rolled back as a unit — Python's sqlite3 auto-commits before
        DDL/PRAGMA, so there is no enclosing transaction around the ALTERs. Every migration
        must therefore be individually IDEMPOTENT (e.g. guarded add-if-absent), so a partial
        or repeated run converges rather than erroring.
        """
        current = conn.execute("PRAGMA user_version").fetchone()[0]
        if current >= self.SCHEMA_VERSION:
            return
        for version, migrate in enumerate(_MIGRATIONS, start=1):
            if version > current:
                logger.info(f"Applying cache migration -> v{version}")
                migrate(conn)
                # PRAGMA can't be parameterized; `version` is a controlled int from enumerate.
                conn.execute(f"PRAGMA user_version = {version}")

    # --- API quota (shared across processes; keyed to the Pacific reset window) ---

    def get_quota_used(self, reset_key: str) -> int:
        """Units used in the given quota window (0 if the window has no row yet)."""
        with self._connect() as conn:
            row = conn.execute(
                "SELECT used FROM quota_usage WHERE reset_key = ?", (reset_key,)
            ).fetchone()
            return row[0] if row else 0

    def add_quota_used(self, units: int, reset_key: str) -> int:
        """Atomically add `units` to the window's total and return the new total.

        The atomic UPSERT (`ON CONFLICT DO UPDATE SET used = used + excluded.used`) is what lets
        the TUI and MCP processes share one running count instead of each keeping its own.
        """
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO quota_usage (reset_key, used) VALUES (?, ?)
                ON CONFLICT(reset_key) DO UPDATE SET used = used + excluded.used
                """,
                (reset_key, units),
            )
            row = conn.execute(
                "SELECT used FROM quota_usage WHERE reset_key = ?", (reset_key,)
            ).fetchone()
            conn.commit()
            return row[0] if row else units

    def get_playlists(self) -> Optional[List[Playlist]]:
        """Get all cached playlists.
        
        Returns:
            List of playlists if cached and fresh, None if cache is empty or expired
        """
        with self._connect() as conn:
            conn.row_factory = sqlite3.Row
            
            # First check if we have any playlists and when they were cached
            cursor = conn.execute("""
                SELECT MIN(cached_at) as oldest_cache, COUNT(*) as count 
                FROM playlists 
                WHERE id NOT LIKE 'virtual_%'
            """)
            
            row = cursor.fetchone()
            if not row or row['count'] == 0:
                return None
            
            # Check if the oldest cached playlist is expired
            if row['oldest_cache']:
                cached_at = datetime.fromisoformat(row['oldest_cache'])
                if datetime.now() - cached_at > timedelta(days=self.ttl_days):
                    logger.debug(f"Playlist cache expired (oldest: {row['oldest_cache']})")
                    return None
            
            # Get all playlists
            cursor = conn.execute("""
                SELECT * FROM playlists 
                ORDER BY title
            """)
            
            rows = cursor.fetchall()
            if not rows:
                return None
                
            playlists = []
            for row in rows:
                playlist = Playlist(
                    id=row['id'],
                    title=row['title'],
                    description=row['description'] or '',
                    item_count=row['item_count'] or 0,
                    privacy_status=PrivacyStatus(row['privacy_status']) if row['privacy_status'] else PrivacyStatus.PRIVATE,
                    channel_id=row['channel_id'],
                    channel_title=row['channel_title']
                )
                playlists.append(playlist)
                
            logger.debug(f"Loaded {len(playlists)} playlists from cache")
            return playlists
    
    def set_playlists(self, playlists: List[Playlist]) -> None:
        """Cache a list of playlists.
        
        Args:
            playlists: List of playlists to cache
        """
        with self._connect() as conn:
            # Upsert in place rather than INSERT OR REPLACE: with foreign keys ON,
            # REPLACE deletes the existing row first, which CASCADE-deletes that
            # playlist's cached videos. ON CONFLICT DO UPDATE keeps the row (and its
            # videos) so a plain playlist-list refresh doesn't wipe the video cache.
            for playlist in playlists:
                conn.execute("""
                    INSERT INTO playlists
                    (id, title, description, item_count, privacy_status, channel_id, channel_title, cached_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, CURRENT_TIMESTAMP)
                    ON CONFLICT(id) DO UPDATE SET
                        title=excluded.title,
                        description=excluded.description,
                        item_count=excluded.item_count,
                        privacy_status=excluded.privacy_status,
                        channel_id=excluded.channel_id,
                        channel_title=excluded.channel_title,
                        cached_at=CURRENT_TIMESTAMP
                """, (
                    playlist.id,
                    playlist.title,
                    playlist.description,
                    playlist.item_count,
                    playlist.privacy_status.value,
                    playlist.channel_id,
                    playlist.channel_title
                ))
            
            conn.commit()
            logger.debug(f"Cached {len(playlists)} playlists")
    
    def get_videos(self, playlist_id: str) -> Optional[List[Video]]:
        """Get videos for a playlist from cache.
        
        Args:
            playlist_id: ID of the playlist
            
        Returns:
            List of videos if cached and fresh, None otherwise
        """
        with self._connect() as conn:
            conn.row_factory = sqlite3.Row
            
            # Check if playlist exists and is not expired
            cursor = conn.execute("""
                SELECT cached_at, item_count FROM playlists WHERE id = ?
            """, (playlist_id,))

            row = cursor.fetchone()
            if row is None:
                return None
            playlist_item_count = row['item_count'] or 0
                
            # Check if expired
            cached_at = datetime.fromisoformat(row['cached_at'])
            if datetime.now() - cached_at > timedelta(days=self.ttl_days):
                logger.debug(f"Cache expired for playlist {playlist_id}")
                return None
            
            # Get videos
            cursor = conn.execute("""
                SELECT * FROM videos 
                WHERE playlist_id = ?
                ORDER BY position
            """, (playlist_id,))
            
            rows = cursor.fetchall()
            if not rows:
                # Empty result: distinguish a genuinely-empty cached playlist from
                # one whose videos were never fetched. set_playlists writes a
                # metadata-only row (cached_at fresh, item_count from the API) with
                # zero video rows, so we lean on item_count: 0 means a real empty
                # playlist -> return [] (a hit, no re-fetch); >0 means videos are
                # simply not cached yet -> return None (a miss) to trigger a fetch.
                if playlist_item_count == 0:
                    logger.debug(f"Cache hit: playlist {playlist_id} is empty")
                    return []
                return None

            # Update access stats
            conn.execute("""
                UPDATE playlists 
                SET accessed_at = CURRENT_TIMESTAMP, hit_count = hit_count + 1
                WHERE id = ?
            """, (playlist_id,))
            conn.commit()
            
            videos = []
            for row in rows:
                video = Video(
                    id=row['id'],
                    playlist_item_id=row['playlist_item_id'],
                    title=row['title'],
                    channel_title=row['channel_title'] or '',
                    description=row['description'] or '',
                    position=row['position'] or 0,
                    duration=row['duration'],
                    view_count=row['view_count'],
                    added_at=datetime.fromisoformat(row['added_at']) if row['added_at'] else None,
                    published_at=datetime.fromisoformat(row['published_at']) if row['published_at'] else None
                )
                videos.append(video)
                
            logger.debug(f"Cache hit: loaded {len(videos)} videos for playlist {playlist_id}")
            return videos
        
    def set_videos(self, playlist_id: str, videos: List[Video]) -> None:
        """Cache videos for a playlist.
        
        Args:
            playlist_id: ID of the playlist
            videos: List of videos to cache
        """
        with self._connect() as conn:
            # Ensure the parent playlist row exists. With foreign_keys=ON, inserting
            # into `videos` requires a matching `playlists` row; callers like the MCP
            # server cache videos without first priming the playlists table (and
            # invalidate_playlists_cache DELETEs all rows), so without this stub the
            # insert raises IntegrityError. A later set_playlists() upsert corrects it.
            conn.execute(
                "INSERT OR IGNORE INTO playlists (id, title, item_count) VALUES (?, ?, ?)",
                (playlist_id, playlist_id, len(videos)),
            )

            # Delete existing videos for this playlist
            conn.execute("DELETE FROM videos WHERE playlist_id = ?", (playlist_id,))

            # Insert new videos
            for video in videos:
                conn.execute("""
                    INSERT INTO videos 
                    (id, playlist_id, playlist_item_id, title, channel_title, description,
                     position, duration, view_count, added_at, published_at, cached_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, CURRENT_TIMESTAMP)
                """, (
                    video.id,
                    playlist_id,
                    video.playlist_item_id,
                    video.title,
                    video.channel_title,
                    video.description,
                    video.position,
                    video.duration,
                    video.view_count,
                    video.added_at.isoformat() if video.added_at else None,
                    video.published_at.isoformat() if video.published_at else None
                ))
            
            # Update playlist cache time
            conn.execute("""
                UPDATE playlists 
                SET cached_at = CURRENT_TIMESTAMP 
                WHERE id = ?
            """, (playlist_id,))
            
            conn.commit()
            logger.debug(f"Cached {len(videos)} videos for playlist {playlist_id}")
        
    def invalidate_playlist(self, playlist_id: str) -> None:
        """Invalidate cache for a specific playlist.
        
        Args:
            playlist_id: ID of the playlist to invalidate
        """
        with self._connect() as conn:
            # Delete videos first (cascade should handle this, but be explicit)
            conn.execute("DELETE FROM videos WHERE playlist_id = ?", (playlist_id,))
            # Delete playlist
            conn.execute("DELETE FROM playlists WHERE id = ?", (playlist_id,))
            conn.commit()
            logger.debug(f"Invalidated cache for playlist {playlist_id}")
    
    def invalidate_playlists_cache(self) -> None:
        """Invalidate the entire playlists cache.
        
        This forces a fresh fetch from the API on the next load_playlists call.
        Useful after operations that modify the playlist list itself (create, rename, delete).
        """
        with self._connect() as conn:
            # Delete all playlist entries but keep virtual playlists
            conn.execute("DELETE FROM playlists")
            conn.execute("DELETE FROM videos")
            conn.commit()
            logger.debug("Invalidated playlists cache")
            
    def clear(self) -> None:
        """Clear entire cache."""
        with self._connect() as conn:
            conn.execute("DELETE FROM videos")
            conn.execute("DELETE FROM playlists")
            conn.commit()
            logger.info("Cleared entire cache")
        
    def cleanup_expired(self) -> int:
        """Remove expired cache entries.
        
        Returns:
            Number of entries removed
        """
        cutoff_date = datetime.now() - timedelta(days=self.ttl_days)
        
        with self._connect() as conn:
            # Get count before deletion
            cursor = conn.execute(
                "SELECT COUNT(*) FROM playlists WHERE cached_at < ?",
                (cutoff_date.isoformat(),)
            )
            count = cursor.fetchone()[0]
            
            # Delete expired playlists (videos cascade)
            conn.execute(
                "DELETE FROM playlists WHERE cached_at < ?",
                (cutoff_date.isoformat(),)
            )
            conn.commit()
            
            if count > 0:
                logger.info(f"Cleaned up {count} expired cache entries")
            
            return count
    
    def get_stats(self) -> Dict[str, Any]:
        """Get cache statistics.
        
        Returns:
            Dictionary with cache stats
        """
        with self._connect() as conn:
            stats = {}
            
            # Count playlists
            cursor = conn.execute("SELECT COUNT(*) FROM playlists")
            stats['playlist_count'] = cursor.fetchone()[0]
            
            # Count videos
            cursor = conn.execute("SELECT COUNT(*) FROM videos")
            stats['video_count'] = cursor.fetchone()[0]
            
            # Total hits
            cursor = conn.execute("SELECT SUM(hit_count) FROM playlists")
            stats['total_hits'] = cursor.fetchone()[0] or 0
            
            # Cache size
            stats['cache_size_mb'] = self.db_path.stat().st_size / (1024 * 1024)
            
            # Oldest and newest entries
            cursor = conn.execute("SELECT MIN(cached_at), MAX(cached_at) FROM playlists")
            row = cursor.fetchone()
            if row[0]:
                stats['oldest_entry'] = row[0]
                stats['newest_entry'] = row[1]
            
            stats['ttl_days'] = self.ttl_days
            stats['cache_path'] = str(self.db_path)
            
            return stats
    
    # Virtual Playlist Methods
    
    def import_virtual_playlist(self, name: str, videos: List[Dict], 
                              source: str = 'takeout', 
                              description: str = '') -> str:
        """Import a virtual playlist from takeout or other source.
        
        Args:
            name: Playlist name
            videos: List of video dictionaries with 'video_id' and optional metadata
            source: Source of the playlist ('takeout', 'manual', etc.)
            description: Playlist description
            
        Returns:
            Playlist ID
        """
        import uuid
        playlist_id = str(uuid.uuid4())
        
        with self._connect() as conn:
            # Insert playlist
            conn.execute("""
                INSERT INTO virtual_playlists (id, title, description, source, video_count)
                VALUES (?, ?, ?, ?, ?)
            """, (playlist_id, name, description, source, len(videos)))
            
            # Insert videos
            for position, video in enumerate(videos):
                conn.execute("""
                    INSERT OR IGNORE INTO virtual_videos 
                    (playlist_id, video_id, title, channel_title, added_at, position)
                    VALUES (?, ?, ?, ?, ?, ?)
                """, (
                    playlist_id,
                    video['video_id'],
                    video.get('title', ''),
                    video.get('channel', ''),
                    video.get('added_at'),
                    position
                ))
            
            conn.commit()
            logger.info(f"Imported virtual playlist '{name}' with {len(videos)} videos")
            
        return playlist_id
    
    def update_or_create_virtual_playlist(self, name: str, videos: List[Dict],
                                         source: str = 'takeout',
                                         description: str = '',
                                         merge: bool = True,
                                         newest_first: bool = False) -> str:
        """Update existing virtual playlist or create new one.
        
        Args:
            name: Playlist name
            videos: List of video dictionaries with 'video_id' and optional metadata
            source: Source of the playlist ('takeout', 'manual', etc.)
            description: Playlist description
            merge: If True, merge with existing videos. If False, replace all videos.
            newest_first: History (4.11): after a merge, re-sequence position by
                added_at, newest first. Leave False for playlists whose stored order
                is the person's own. Merge only: ignored when merge=False or when the
                playlist is created, where the rows keep the order of `videos` (the
                Takeout History parser already yields it newest first).

        Returns:
            Playlist ID
        """
        existing = self.get_virtual_playlist_by_name(name)
        
        if existing:
            playlist_id = existing['id']
            
            with self._connect() as conn:
                if merge:
                    # Get existing video IDs to avoid duplicates
                    cursor = conn.execute("""
                        SELECT video_id FROM virtual_videos
                        WHERE playlist_id = ?
                    """, (playlist_id,))
                    existing_video_ids = {row[0] for row in cursor.fetchall()}
                    
                    # Get max position for appending
                    cursor = conn.execute("""
                        SELECT COALESCE(MAX(position), -1) FROM virtual_videos
                        WHERE playlist_id = ?
                    """, (playlist_id,))
                    max_position = cursor.fetchone()[0]
                    
                    # Add new videos; backfill empty fields of existing ones (S16)
                    new_videos_count = 0
                    backfilled_count = 0
                    for video in videos:
                        if video['video_id'] in existing_video_ids:
                            backfilled_count += self._backfill_virtual_video(
                                conn, playlist_id, video)
                        else:
                            max_position += 1
                            conn.execute("""
                                INSERT OR IGNORE INTO virtual_videos
                                (playlist_id, video_id, title, channel_title, added_at, position)
                                VALUES (?, ?, ?, ?, ?, ?)
                            """, (
                                playlist_id,
                                video['video_id'],
                                video.get('title', ''),
                                video.get('channel', ''),
                                video.get('added_at'),
                                max_position
                            ))
                            new_videos_count += 1

                    resequenced = (self._resequence_newest_first(conn, playlist_id)
                                   if newest_first else 0)

                    # Update video count
                    conn.execute("""
                        UPDATE virtual_playlists
                        SET video_count = (
                            SELECT COUNT(*) FROM virtual_videos
                            WHERE playlist_id = ?
                        ),
                        description = ?
                        WHERE id = ?
                    """, (playlist_id, description, playlist_id))
                    
                    conn.commit()
                    logger.info(f"Merged {new_videos_count} new videos into playlist '{name}'; "
                                f"backfilled {backfilled_count} existing; "
                                f"re-sequenced {resequenced} rows newest first")

                else:
                    # Replace mode: delete existing videos and add new ones
                    conn.execute("DELETE FROM virtual_videos WHERE playlist_id = ?", (playlist_id,))
                    
                    # Insert new videos
                    for position, video in enumerate(videos):
                        conn.execute("""
                            INSERT OR IGNORE INTO virtual_videos
                            (playlist_id, video_id, title, channel_title, added_at, position)
                            VALUES (?, ?, ?, ?, ?, ?)
                        """, (
                            playlist_id,
                            video['video_id'],
                            video.get('title', ''),
                            video.get('channel', ''),
                            video.get('added_at'),
                            position
                        ))
                    
                    # Update playlist info
                    conn.execute("""
                        UPDATE virtual_playlists
                        SET video_count = ?, description = ?
                        WHERE id = ?
                    """, (len(videos), description, playlist_id))
                    
                    conn.commit()
                    logger.info(f"Replaced playlist '{name}' with {len(videos)} videos")
            
            return playlist_id
        else:
            # Create new playlist
            return self.import_virtual_playlist(name, videos, source, description)
    
    @staticmethod
    def _resequence_newest_first(conn, playlist_id: str) -> int:
        """Rewrite position 0..n-1 by added_at, newest first (4.11). Rows without
        added_at go last; ties keep their prior order. added_at compares as text, which
        is chronological for the UTC ISO strings the Takeout parsers produce. Returns
        the number of rows re-sequenced."""
        video_ids = [row[0] for row in conn.execute("""
            SELECT video_id FROM virtual_videos WHERE playlist_id = ?
            ORDER BY added_at IS NULL, added_at DESC, position, id
        """, (playlist_id,))]
        conn.executemany(
            "UPDATE virtual_videos SET position = ?"
            " WHERE playlist_id = ? AND video_id = ?",
            [(i, playlist_id, vid) for i, vid in enumerate(video_ids)])
        return len(video_ids)

    @staticmethod
    def _backfill_virtual_video(conn, playlist_id: str, video: Dict) -> int:
        """Merge mode (S16): fill an existing row's empty title / channel and move added_at
        forward, never overwriting a known title (e.g. one fetch-metadata wrote) or moving
        added_at back. Returns 1 if the row changed, else 0.

        added_at compares as text, which is chronological for the UTC ISO strings the
        Takeout parsers produce.
        """
        result = conn.execute("""
            UPDATE virtual_videos SET
                title = COALESCE(NULLIF(title, ''), NULLIF(:title, ''), title),
                channel_title = COALESCE(NULLIF(channel_title, ''), NULLIF(:channel, ''),
                                         channel_title),
                added_at = CASE WHEN :added_at IS NOT NULL
                                 AND (added_at IS NULL OR added_at < :added_at)
                                THEN :added_at ELSE added_at END
            WHERE playlist_id = :playlist_id AND video_id = :video_id AND (
                (COALESCE(title, '') = '' AND COALESCE(:title, '') != '')
                OR (COALESCE(channel_title, '') = '' AND COALESCE(:channel, '') != '')
                OR (:added_at IS NOT NULL AND (added_at IS NULL OR added_at < :added_at))
            )
        """, {
            'playlist_id': playlist_id,
            'video_id': video['video_id'],
            'title': video.get('title'),       # optional, as on insert
            'channel': video.get('channel'),
            'added_at': video.get('added_at'),
        })
        return result.rowcount

    def add_watch_events(self, events: List[Dict]) -> Dict[str, int]:
        """Store watch events (roadmap 4.1), one row per (video_id, watched_at).

        Each event needs video_id, watched_at (UTC ISO seconds, or None), title,
        channel_title, channel_id and is_ad. is_music (roadmap 4.15, Takeout's YouTube
        Music marker) is optional on purpose: an event without it is stored as NULL, "not
        recorded", as every import before 4.15 was. A re-import is idempotent: an existing
        row is kept, and only its NULL title / channel / channel id / is_music are filled.
        Returns {'new', 'existing', 'duplicate_in_batch', 'no_watched_at'}: existing counts
        keys stored before this call, duplicate_in_batch repeats of a key within `events`
        (merged into one row), and an event without a watched_at time cannot be keyed, so it
        is counted and not stored.
        """
        counts = {'new': 0, 'existing': 0, 'duplicate_in_batch': 0, 'no_watched_at': 0}
        rows = []
        for e in events:
            if e['watched_at'] is None:
                counts['no_watched_at'] += 1
                continue
            is_music = e.get('is_music')
            rows.append((e['video_id'], e['watched_at'], e['title'], e['channel_title'],
                         e['channel_id'], int(e['is_ad']),
                         None if is_music is None else int(is_music)))
        with self._connect() as conn:
            before = conn.execute("SELECT COUNT(*) FROM watch_events").fetchone()[0]
            conn.executemany("""
                INSERT INTO watch_events
                    (video_id, watched_at, title, channel_title, channel_id, is_ad, is_music)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(video_id, watched_at) DO UPDATE SET
                    title = COALESCE(watch_events.title, excluded.title),
                    channel_title = COALESCE(watch_events.channel_title, excluded.channel_title),
                    channel_id = COALESCE(watch_events.channel_id, excluded.channel_id),
                    is_music = COALESCE(watch_events.is_music, excluded.is_music)
            """, rows)
            after = conn.execute("SELECT COUNT(*) FROM watch_events").fetchone()[0]
            conn.commit()
        keys = len({(r[0], r[1]) for r in rows})
        counts['new'] = after - before
        counts['existing'] = keys - counts['new']
        counts['duplicate_in_batch'] = len(rows) - keys
        return counts

    def get_virtual_playlists(self) -> List[Dict]:
        """Get all virtual playlists.
        
        Returns:
            List of playlist dictionaries
        """
        with self._connect() as conn:
            conn.row_factory = sqlite3.Row
            cursor = conn.execute("""
                SELECT * FROM virtual_playlists 
                WHERE is_active = 1
                ORDER BY imported_at DESC
            """)
            
            playlists = []
            for row in cursor:
                playlists.append({
                    'id': row['id'],
                    'title': row['title'],
                    'description': row['description'],
                    'source': row['source'],
                    'imported_at': row['imported_at'],
                    'video_count': row['video_count']
                })
            
            return playlists
    
    def get_virtual_playlist_by_name(self, name: str) -> Optional[Dict]:
        """Get a virtual playlist by name.
        
        Args:
            name: Playlist name
            
        Returns:
            Playlist dictionary or None
        """
        with self._connect() as conn:
            conn.row_factory = sqlite3.Row
            cursor = conn.execute("""
                SELECT * FROM virtual_playlists
                WHERE title = ? AND is_active = 1
                LIMIT 1
            """, (name,))
            
            row = cursor.fetchone()
            if row:
                return {
                    'id': row['id'],
                    'title': row['title'],
                    'description': row['description'],
                    'source': row['source'],
                    'video_count': row['video_count'],
                    'imported_at': row['imported_at']
                }
            return None
    
    def get_virtual_videos(self, playlist_id: str) -> List[Dict]:
        """Get videos from a virtual playlist.
        
        Args:
            playlist_id: Virtual playlist ID, raw or as shown to users/tools
                ("virtual_<id>", the TUI and MCP convention)

        Returns:
            List of video dictionaries
        """
        # Callers mostly hold the displayed "virtual_<id>" form; rows store the raw id.
        # Passing it through unstripped silently matched nothing (an empty playlist).
        playlist_id = playlist_id.removeprefix("virtual_")
        with self._connect() as conn:
            conn.row_factory = sqlite3.Row
            cursor = conn.execute("""
                SELECT * FROM virtual_videos
                WHERE playlist_id = ?
                ORDER BY position
            """, (playlist_id,))
            
            videos = []
            for row in cursor:
                videos.append({
                    'video_id': row['video_id'],
                    'title': row['title'] or '',
                    'channel_title': row['channel_title'] or '',
                    'added_at': row['added_at'],
                    'position': row['position']
                })
            
            return videos
    
    def delete_virtual_playlist(self, playlist_id: str) -> bool:
        """Delete a virtual playlist.
        
        Args:
            playlist_id: Virtual playlist ID
            
        Returns:
            True if deleted
        """
        with self._connect() as conn:
            # Videos will be deleted automatically due to CASCADE
            result = conn.execute(
                "DELETE FROM virtual_playlists WHERE id = ?",
                (playlist_id,)
            )
            conn.commit()
            
            if result.rowcount > 0:
                logger.info(f"Deleted virtual playlist {playlist_id}")
                return True
            return False
    
    def update_virtual_video_metadata(self, video_id: str, metadata: Dict[str, Any]) -> bool:
        """Update metadata for a virtual video.
        
        Args:
            video_id: YouTube video ID
            metadata: Dictionary with title, channel_title, description, etc.
            
        Returns:
            True if updated
        """
        with self._connect() as conn:
            # The metadata columns are guaranteed by migration v1 (run at init), so the
            # former per-write PRAGMA table_info + ALTER dance is gone.
            result = conn.execute("""
                UPDATE virtual_videos
                SET title = ?,
                    channel_title = ?,
                    description = ?,
                    thumbnail_url = ?,
                    duration = ?,
                    category_id = ?,
                    metadata_fetched_at = CURRENT_TIMESTAMP
                WHERE video_id = ?
            """, (
                metadata.get('title', ''),
                metadata.get('channel_title', ''),
                metadata.get('description', ''),
                metadata.get('thumbnail_url', ''),
                metadata.get('duration', ''),
                # '' = fetched, no category (migration 6), so the row is not re-selected.
                metadata.get('category_id') or '',
                video_id
            ))
            
            conn.commit()
            return result.rowcount > 0

    def mark_category_unavailable(self, video_ids: List[str]) -> int:
        """Record ids a successful videos.list did not return (deleted or private) as asked
        and empty: category_id '' where NULL, metadata_fetched_at now where NULL. Without
        both, get_virtual_videos_without_metadata re-selects them on every fetch-metadata run
        and every TUI auto-fetch (which then looped on the same ids, 2026-12-13). A title
        already known (e.g. from Takeout) is kept. Returns the number of rows changed."""
        if not video_ids:
            return 0
        with self._connect() as conn:
            result = conn.execute(
                f"UPDATE virtual_videos SET category_id = COALESCE(category_id, ''), "
                f"metadata_fetched_at = COALESCE(metadata_fetched_at, CURRENT_TIMESTAMP) "
                f"WHERE (category_id IS NULL OR metadata_fetched_at IS NULL) "
                f"AND video_id IN ({','.join('?' * len(video_ids))})", list(video_ids))
            conn.commit()
            return result.rowcount

    def get_virtual_videos_without_metadata(self, playlist_id: Optional[str] = None, 
                                           limit: Optional[int] = None,
                                           since_date: Optional[datetime] = None) -> List[str]:
        """Get video IDs that don't have metadata yet.
        
        Args:
            playlist_id: Optional playlist ID to filter by
            limit: Optional limit on number of IDs to return
            since_date: Optional date filter - only return videos added after this date
            
        Returns:
            List of video IDs that need metadata
        """
        with self._connect() as conn:
            query = """
                SELECT DISTINCT video_id 
                FROM virtual_videos 
                WHERE (metadata_fetched_at IS NULL OR category_id IS NULL)
            """
            # Not "no title": a video YouTube no longer returns keeps an empty title, and
            # mark_category_unavailable records it as asked instead. A never-fetched row has
            # no metadata_fetched_at whatever its title: a JSON-history import arrives titled
            # but without description / thumbnail / duration (and maybe a locale-prefixed title).
            # category_id too (roadmap 4.15): a row fetched before migration 6 has no
            # category, and this is the only way it gains one. Cost: one re-fetch of each
            # such video, 1 quota unit per 50 ids.
            params = []
            
            if playlist_id:
                query += " AND playlist_id = ?"
                params.append(playlist_id)
            
            if since_date:
                query += " AND added_at >= ?"
                params.append(since_date.isoformat())
            
            # Sort by added_at to prioritize newer videos
            query += " ORDER BY added_at DESC"
            
            if limit:
                query += f" LIMIT {limit}"
            
            cursor = conn.execute(query, params)
            return [row[0] for row in cursor.fetchall()]
    
    def deduplicate_virtual_playlists(self) -> int:
        """Remove duplicate virtual playlists, keeping the oldest.
        
        Returns:
            Number of duplicates removed
        """
        with self._connect() as conn:
            # Find duplicates (same title)
            cursor = conn.execute("""
                SELECT title, COUNT(*) as count, MIN(imported_at) as oldest
                FROM virtual_playlists
                WHERE is_active = 1
                GROUP BY title
                HAVING count > 1
            """)
            
            duplicates_removed = 0
            
            for row in cursor.fetchall():
                title = row[0]
                
                # Get all playlists with this title
                dup_cursor = conn.execute("""
                    SELECT id FROM virtual_playlists
                    WHERE title = ? AND is_active = 1
                    ORDER BY imported_at ASC
                """, (title,))
                
                playlist_ids = [r[0] for r in dup_cursor.fetchall()]
                
                if len(playlist_ids) > 1:
                    # Keep the first (oldest), mark others as inactive
                    keep_id = playlist_ids[0]
                    remove_ids = playlist_ids[1:]
                    
                    # Merge videos from duplicates into the keeper
                    for remove_id in remove_ids:
                        # Get videos from duplicate
                        videos = conn.execute("""
                            SELECT video_id, title, channel_title, added_at, position
                            FROM virtual_videos
                            WHERE playlist_id = ?
                        """, (remove_id,)).fetchall()
                        
                        # Add unique videos to keeper playlist
                        for video in videos:
                            conn.execute("""
                                INSERT OR IGNORE INTO virtual_videos
                                (playlist_id, video_id, title, channel_title, added_at, position)
                                VALUES (?, ?, ?, ?, ?, ?)
                            """, (keep_id, video[0], video[1], video[2], video[3], video[4]))
                        
                        # Mark duplicate playlist as inactive
                        conn.execute("""
                            UPDATE virtual_playlists
                            SET is_active = 0
                            WHERE id = ?
                        """, (remove_id,))
                        
                        duplicates_removed += 1
                        logger.info(f"Merged and removed duplicate playlist: {title} (id: {remove_id})")
                    
                    # Update video count for keeper
                    conn.execute("""
                        UPDATE virtual_playlists
                        SET video_count = (
                            SELECT COUNT(DISTINCT video_id)
                            FROM virtual_videos
                            WHERE playlist_id = ?
                        )
                        WHERE id = ?
                    """, (keep_id, keep_id))
            
            conn.commit()
            
            if duplicates_removed > 0:
                logger.info(f"Removed {duplicates_removed} duplicate playlists")
            
            return duplicates_removed
        
    def has_playlist(self, playlist_id: str) -> bool:
        """Check if a playlist is in cache.
        
        Args:
            playlist_id: ID of the playlist
            
        Returns:
            True if playlist is cached and not expired
        """
        with self._connect() as conn:
            cursor = conn.execute("""
                SELECT cached_at FROM playlists WHERE id = ?
            """, (playlist_id,))
            
            row = cursor.fetchone()
            if row is None:
                return False
                
            # Check if expired
            cached_at = datetime.fromisoformat(row[0])
            if datetime.now() - cached_at > timedelta(days=self.ttl_days):
                return False
                
            return True

    # Transcript caching methods

    def get_transcript(self, video_id: str) -> Optional[Dict[str, Any]]:
        """Get cached transcript for a video.

        Args:
            video_id: YouTube video ID

        Returns:
            Dictionary with transcript data or None if not cached
        """
        with self._connect() as conn:
            conn.row_factory = sqlite3.Row
            cursor = conn.execute("""
                SELECT * FROM video_transcripts WHERE video_id = ?
            """, (video_id,))

            row = cursor.fetchone()
            if row is None:
                return None

            return {
                'video_id': row['video_id'],
                'transcript_text': row['transcript_text'],
                'transcript_json': row['transcript_json'],
                'language': row['language'],
                'fetched_at': row['fetched_at'],
                'auto_generated': bool(row['auto_generated']),
                'fetch_status': row['fetch_status'],
                'source': row['source'],
            }

    def get_transcript_statuses(self, video_ids: List[str]) -> Dict[str, str]:
        """fetch_status for each video that has a transcript row (absent = never fetched)."""
        statuses: Dict[str, str] = {}
        with self._connect() as conn:
            for start in range(0, len(video_ids), 500):  # stay under SQLite's variable limit
                chunk = video_ids[start:start + 500]
                rows = conn.execute(
                    f"SELECT video_id, fetch_status FROM video_transcripts "
                    f"WHERE video_id IN ({','.join('?' * len(chunk))})", chunk)
                statuses.update(dict(rows.fetchall()))
        return statuses

    def cache_transcript(self, video_id: str, transcript_text: Optional[bytes],
                        transcript_json: Optional[str], language: Optional[str],
                        auto_generated: bool, fetch_status: str,
                        source: Optional[str] = None) -> None:
        """Cache a transcript for a video.

        Args:
            video_id: YouTube video ID
            transcript_text: Compressed transcript text (gzip)
            transcript_json: JSON string with timestamps
            language: Language code
            auto_generated: Whether transcript is auto-generated
            fetch_status: 'SUCCESS', 'NOT_AVAILABLE', or 'ERROR'
            source: 'api' / 'yt-dlp', the path that fetched it; None = not recorded
        """
        with self._connect() as conn:
            conn.execute("""
                INSERT OR REPLACE INTO video_transcripts
                (video_id, transcript_text, transcript_json, language,
                 fetched_at, auto_generated, fetch_status, source)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """, (
                video_id,
                transcript_text,
                transcript_json,
                language,
                datetime.now().isoformat(),
                auto_generated,
                fetch_status,
                source,
            ))
            conn.commit()

        logger.debug(f"Cached transcript for video {video_id} (status: {fetch_status})")

    def export_transcript(self, video_id: str, directory: Path, *, export_txt: bool = True,
                          export_json: bool = True) -> Tuple[bool, Optional[str]]:
        """Export transcript to text and JSON files.

        Args:
            video_id: YouTube video ID
            directory: Export directory path
            export_txt: write <id>.txt when the cached row has text
            export_json: write <id>.json when the cached row has JSON

        Returns:
            Tuple of (success, error_message); a failure after a file was written names it
        """
        written = []
        try:
            # Get transcript from cache
            transcript_data = self.get_transcript(video_id)
            if not transcript_data or transcript_data['fetch_status'] != 'SUCCESS':
                return False, "Transcript not available"

            # Ensure directory exists
            directory.mkdir(parents=True, exist_ok=True)

            # Export plain text
            if export_txt and transcript_data['transcript_text']:
                from .core.transcript_fetcher import TranscriptFetcher
                text = TranscriptFetcher.decompress_transcript(transcript_data['transcript_text'])
                txt_path = directory / f"{video_id}.txt"
                with open(txt_path, 'w', encoding='utf-8') as f:
                    f.write(text)
                written.append(txt_path.name)
                logger.info(f"Exported transcript text to {txt_path}")

            # Export JSON
            if export_json and transcript_data['transcript_json']:
                json_path = directory / f"{video_id}.json"
                with open(json_path, 'w', encoding='utf-8') as f:
                    f.write(transcript_data['transcript_json'])
                logger.info(f"Exported transcript JSON to {json_path}")

            return True, None

        except Exception as e:
            error = f"{e} (already wrote {', '.join(written)})" if written else str(e)
            logger.error(f"Error exporting transcript for {video_id}: {error}")
            return False, error

    def get_transcript_status(self, video_id: str) -> Optional[str]:
        """Check if transcript is cached and get its status.

        Args:
            video_id: YouTube video ID

        Returns:
            Status string ('SUCCESS', 'NOT_AVAILABLE', 'ERROR') or None if not cached
        """
        with self._connect() as conn:
            cursor = conn.execute("""
                SELECT fetch_status FROM video_transcripts WHERE video_id = ?
            """, (video_id,))

            row = cursor.fetchone()
            return row[0] if row else None

    def clear_transcript_cache(self) -> int:
        """Clear all cached transcripts.

        Returns:
            Number of transcripts cleared
        """
        with self._connect() as conn:
            cursor = conn.execute("SELECT COUNT(*) FROM video_transcripts")
            count = cursor.fetchone()[0]

            conn.execute("DELETE FROM video_transcripts")
            conn.execute("DELETE FROM transcript_fts")
            conn.execute("DELETE FROM transcript_fts_state")
            conn.commit()

        logger.info(f"Cleared {count} cached transcripts")
        return count

    # --- Transcript full-text search (roadmap 4.4) ---

    @staticmethod
    def _write_segment_index(conn, video_id: str, fetched_at: Optional[str],
                             segments: List[Tuple[float, str]],
                             error: Optional[str]) -> Optional[str]:
        """Replace one video's FTS rows and state row; returns the error kind recorded.

        The caller opened the write transaction with BEGIN IMMEDIATE and commits it: the
        "rows may exist?" check below and the insert must be atomic against another writer
        (another process, or a concurrent search's backfill), or both skip the DELETE and
        the video's rows are duplicated for good. A SUCCESS transcript with no segments is
        recorded as 'no_segments', so it is counted rather than silently unsearchable.
        """
        if not conn.in_transaction:
            raise RuntimeError("_write_segment_index needs the caller's BEGIN IMMEDIATE")
        if error is None and not segments:
            error = 'no_segments'
        if conn.execute("SELECT 1 FROM transcript_fts_state WHERE video_id = ?",
                        (video_id,)).fetchone():
            # A full scan (video_id is not indexed in FTS5), so only when rows may exist:
            # rows and state are written in one transaction, so no state row means no rows.
            conn.execute("DELETE FROM transcript_fts WHERE video_id = ?", (video_id,))
        conn.executemany(
            "INSERT INTO transcript_fts (text, video_id, start) VALUES (?, ?, ?)",
            [(text, video_id, start) for start, text in segments],
        )
        conn.execute("""
            INSERT INTO transcript_fts_state (video_id, fetched_at, segment_count, error)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(video_id) DO UPDATE SET
                fetched_at = excluded.fetched_at,
                segment_count = excluded.segment_count,
                error = excluded.error,
                indexed_at = CURRENT_TIMESTAMP
        """, (video_id, fetched_at, len(segments), error))
        return error

    def index_transcript_segments(self, video_id: str,
                                  segments: List[Tuple[float, str]]) -> int:
        """Index a cached transcript's (start, text) segments; returns the segment count.

        Replaces any earlier rows for the video, so a re-fetch never duplicates hits.
        Call it after cache_transcript: the state row records that row's fetched_at.
        """
        segments = list(segments)
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute("SELECT fetched_at FROM video_transcripts WHERE video_id = ?",
                               (video_id,)).fetchone()
            self._write_segment_index(conn, video_id, row[0] if row else None, segments, None)
            conn.commit()
        return len(segments)

    def index_pending_transcripts(self) -> Dict[str, int]:
        """Index every SUCCESS transcript the FTS index does not reflect yet.

        Pending means no state row (cached before v4, or the index write after the fetch
        failed) or a state row from an older fetch (a re-fetch whose index write failed).
        A transcript without JSON ('no_json'), with JSON of the wrong shape ('bad_json') or
        with no segments ('no_segments') gets a state row carrying that error, so it is not
        retried on every search but is counted by search_transcript_segments. Returns
        {'indexed', 'segments', 'no_json', 'bad_json', 'no_segments'} for this call.
        """
        counts = {'indexed': 0, 'segments': 0, 'no_json': 0, 'bad_json': 0,
                  'no_segments': 0}
        pending_from = """
            FROM video_transcripts t
            LEFT JOIN transcript_fts_state s ON s.video_id = t.video_id
            WHERE t.fetch_status = 'SUCCESS'
              AND (s.video_id IS NULL OR s.fetched_at IS NOT t.fetched_at)
        """
        with self._connect() as conn:
            pending = [video_id for (video_id,) in conn.execute(
                "SELECT t.video_id " + pending_from).fetchall()]
            for video_id in pending:
                # One video's JSON at a time, and a commit per video: a first backfill of a
                # large cache keeps memory flat and never holds the write lock for long.
                # Re-read under the write lock: since the list was read, another writer may
                # have indexed, re-fetched or cleared this video; then there is nothing to do.
                conn.execute("BEGIN IMMEDIATE")
                row = conn.execute(
                    "SELECT t.fetched_at, t.transcript_json " + pending_from
                    + " AND t.video_id = ?", (video_id,)).fetchone()
                if row is None:
                    conn.rollback()
                    continue
                fetched_at, transcript_json = row
                segments: List[Tuple[float, str]] = []
                error = None
                if transcript_json is None:
                    error = 'no_json'
                else:
                    try:
                        segments = _segments_from_json(transcript_json)
                    except (ValueError, KeyError, TypeError) as e:
                        logger.debug(f"Transcript JSON of {video_id} not indexable: {e!r}")
                        error = 'bad_json'
                error = self._write_segment_index(conn, video_id, fetched_at, segments, error)
                conn.commit()
                if error:
                    counts[error] += 1
                else:
                    counts['indexed'] += 1
                    counts['segments'] += len(segments)
        if counts['no_json'] or counts['bad_json'] or counts['no_segments']:
            logger.warning(
                f"Transcript index: {counts['no_json']} without JSON, {counts['bad_json']} "
                f"with malformed JSON, {counts['no_segments']} with no segments are not "
                f"searchable ({counts['indexed']} indexed)")
        return counts

    # Most segment hits returned per video, so one dense video cannot fill every result.
    SEARCH_HITS_PER_VIDEO = 3

    def search_transcript_segments(self, query: str, playlist_id: Optional[str] = None,
                                   limit: int = 10) -> Dict[str, Any]:
        """Full-text search over cached transcripts, one hit per matching caption segment.

        The query is matched as one FTS5 phrase (typed FTS syntax is inert), stemmed
        ('running' matches 'run'). Words must match whole: a part of a word, or of an
        unsegmented CJK run, does not match, and a phrase split across two segments is not
        found. `limit` counts videos, ranked by their best bm25 segment; each returns up to
        SEARCH_HITS_PER_VIDEO hits. playlist_id 'virtual_<id>' scopes to an imported
        playlist, any other id to a cached YouTube playlist.

        Indexes pending transcripts first. Returns {'hits': [{video_id, title, channel,
        snippet, start, url, language}], 'video_count', 'indexed_now', 'errors': {kind: n}};
        errors counts every SUCCESS transcript that is not searchable, on every call.
        Raises ValueError on an empty query (NUL characters are dropped first: FTS5 cannot
        parse them) and on a `limit` that is not a positive integer.
        """
        query = query.replace("\x00", "")
        if not query.strip():
            raise ValueError("Empty search query")
        if isinstance(limit, bool) or not isinstance(limit, int) or limit < 1:
            raise ValueError(f"limit must be a positive integer, got {limit!r}")
        pending = self.index_pending_transcripts()
        params: Dict[str, Any] = {
            'phrase': '"' + query.replace('"', '""') + '"',
            'limit': limit,
            'per_video': self.SEARCH_HITS_PER_VIDEO,
        }
        scope = ""
        if playlist_id is not None:
            if playlist_id.startswith("virtual_"):
                scope = ("AND f.video_id IN "
                         "(SELECT video_id FROM virtual_videos WHERE playlist_id = :scope_id)")
                params['scope_id'] = playlist_id.removeprefix("virtual_")
            else:
                scope = "AND f.video_id IN (SELECT id FROM videos WHERE playlist_id = :scope_id)"
                params['scope_id'] = playlist_id

        # Stale rows (the transcript is no longer SUCCESS) are filtered inside `matched`,
        # before the LIMIT, so they never take a result slot. Ranking uses bm25 alone; the
        # snippet (the costly part for a common word) is built only for the returned rows.
        sql = f"""
            WITH matched AS (
                SELECT f.rowid AS rid, f.video_id AS video_id, f.start AS start,
                       bm25(transcript_fts) AS score
                FROM transcript_fts f
                JOIN video_transcripts t
                  ON t.video_id = f.video_id AND t.fetch_status = 'SUCCESS'
                WHERE transcript_fts MATCH :phrase {scope}
            ),
            ranked AS (
                SELECT *,
                       ROW_NUMBER() OVER (PARTITION BY video_id ORDER BY score, start) AS rn,
                       MIN(score) OVER (PARTITION BY video_id) AS best
                FROM matched
            ),
            top_videos AS (
                SELECT video_id, best FROM ranked WHERE rn = 1
                ORDER BY best, video_id LIMIT :limit
            )
            SELECT r.video_id, r.start,
                   (SELECT snippet(transcript_fts, 0, '**', '**', '…', 16)
                    FROM transcript_fts
                    WHERE transcript_fts MATCH :phrase AND rowid = r.rid) AS snippet,
                   t.language,
                   COALESCE(
                       (SELECT NULLIF(v.title, '') FROM videos v
                        WHERE v.id = r.video_id AND NULLIF(v.title, '') IS NOT NULL LIMIT 1),
                       (SELECT vv.title FROM virtual_videos vv
                        WHERE vv.video_id = r.video_id AND NULLIF(vv.title, '') IS NOT NULL
                        LIMIT 1),
                       (SELECT w.title FROM watch_events w
                        WHERE w.video_id = r.video_id AND NULLIF(w.title, '') IS NOT NULL
                        ORDER BY w.watched_at DESC LIMIT 1)) AS title,
                   COALESCE(
                       (SELECT v.channel_title FROM videos v
                        WHERE v.id = r.video_id AND NULLIF(v.channel_title, '') IS NOT NULL
                        LIMIT 1),
                       (SELECT vv.channel_title FROM virtual_videos vv
                        WHERE vv.video_id = r.video_id
                          AND NULLIF(vv.channel_title, '') IS NOT NULL LIMIT 1),
                       (SELECT w.channel_title FROM watch_events w
                        WHERE w.video_id = r.video_id
                          AND NULLIF(w.channel_title, '') IS NOT NULL
                        ORDER BY w.watched_at DESC LIMIT 1)) AS channel
            FROM ranked r
            JOIN top_videos tv ON tv.video_id = r.video_id
            JOIN video_transcripts t ON t.video_id = r.video_id
            WHERE r.rn <= :per_video
            ORDER BY tv.best, r.video_id, r.rn
        """
        with self._connect() as conn:
            rows = conn.execute(sql, params).fetchall()
            errors = dict(conn.execute("""
                SELECT s.error, COUNT(*) FROM transcript_fts_state s
                JOIN video_transcripts t
                  ON t.video_id = s.video_id AND t.fetch_status = 'SUCCESS'
                WHERE s.error IS NOT NULL
                GROUP BY s.error
            """).fetchall())

        hits = [{
            'video_id': video_id,
            'title': title,
            'channel': channel,
            'snippet': snippet,
            'start': start,
            'url': f"https://youtu.be/{video_id}?t={int(start)}",
            'language': language,
        } for video_id, start, snippet, language, title, channel in rows]
        return {
            'hits': hits,
            'video_count': len({h['video_id'] for h in hits}),
            'indexed_now': pending['indexed'],
            'errors': errors,
        }

    # --- Rebuildable data set: manifest and import (roadmap 4.10) ---

    def transcript_manifest_rows(self) -> Tuple[List[Dict[str, Any]], Dict[str, int]]:
        """One manifest row per SUCCESS transcript with JSON, ordered by video_id.

        Row keys, in order: video_id, title, channel, watched_at (ascending, ad impressions
        excluded), transcript_sha256 (of transcript_json as UTF-8, i.e. of the exported
        <id>.json), language, auto_generated, fetched_at (the video_transcripts column,
        which the FTS staleness check compares), source ('api' / 'yt-dlp', the path that
        fetched it; None = not recorded: written by a yanger that did not record it, e.g.
        before roadmap 4.12. Not backfilled: fetched_at cannot date a row reliably).
        title / channel come from the most stable source first (latest watch event, then
        imported playlists, then the 7-day playlist cache without its 'Untitled' /
        'Unknown' placeholders), so a line does not change when a playlist cache expires.
        Counts: {'rows', 'no_json': SUCCESS rows without JSON, NULL or '' (left out: export
        writes no <id>.json for them, so they cannot be rebuilt), 'bad_json': listed rows
        whose JSON is not a transcript (not searchable)}.
        """
        counts = {'rows': 0, 'no_json': 0, 'bad_json': 0}
        with self._connect() as conn:
            watched: Dict[str, List[str]] = {}
            for video_id, watched_at in conn.execute(
                    "SELECT video_id, watched_at FROM watch_events WHERE is_ad = 0 "
                    "ORDER BY video_id, watched_at"):
                watched.setdefault(video_id, []).append(watched_at)
            counts['no_json'] = conn.execute(
                "SELECT COUNT(*) FROM video_transcripts WHERE fetch_status = 'SUCCESS' "
                "AND NULLIF(transcript_json, '') IS NULL").fetchone()[0]
            cursor = conn.execute("""
                SELECT t.video_id,
                       COALESCE(
                           (SELECT w.title FROM watch_events w
                            WHERE w.video_id = t.video_id AND NULLIF(w.title, '') IS NOT NULL
                            ORDER BY w.watched_at DESC LIMIT 1),
                           (SELECT vv.title FROM virtual_videos vv
                            WHERE vv.video_id = t.video_id AND NULLIF(vv.title, '') IS NOT NULL
                            ORDER BY vv.id LIMIT 1),
                           (SELECT v.title FROM videos v
                            WHERE v.id = t.video_id AND NULLIF(v.title, '') IS NOT NULL
                              AND v.title != 'Untitled'
                            ORDER BY v.playlist_item_id LIMIT 1)) AS title,
                       COALESCE(
                           (SELECT w.channel_title FROM watch_events w
                            WHERE w.video_id = t.video_id
                              AND NULLIF(w.channel_title, '') IS NOT NULL
                            ORDER BY w.watched_at DESC LIMIT 1),
                           (SELECT vv.channel_title FROM virtual_videos vv
                            WHERE vv.video_id = t.video_id
                              AND NULLIF(vv.channel_title, '') IS NOT NULL
                            ORDER BY vv.id LIMIT 1),
                           (SELECT v.channel_title FROM videos v
                            WHERE v.id = t.video_id
                              AND NULLIF(v.channel_title, '') IS NOT NULL
                              AND v.channel_title != 'Unknown'
                            ORDER BY v.playlist_item_id LIMIT 1)) AS channel,
                       t.transcript_json, t.language, t.auto_generated, t.fetched_at,
                       t.source
                FROM video_transcripts t
                WHERE t.fetch_status = 'SUCCESS' AND NULLIF(t.transcript_json, '') IS NOT NULL
                ORDER BY t.video_id
            """)
            rows = []
            for (video_id, title, channel, transcript_json, language, auto_generated,
                 fetched_at, source) in cursor:
                try:
                    _segments_from_json(transcript_json)
                except (ValueError, KeyError, TypeError):
                    counts['bad_json'] += 1
                rows.append({
                    'video_id': video_id,
                    'title': title,
                    'channel': channel,
                    'watched_at': watched.get(video_id, []),   # no watch events: []
                    'transcript_sha256': hashlib.sha256(
                        transcript_json.encode('utf-8')).hexdigest(),
                    'language': language,
                    'auto_generated': bool(auto_generated),
                    'fetched_at': fetched_at,
                    'source': source,
                })
        counts['rows'] = len(rows)
        return rows, counts

    # Import outcomes that mean the data set was not fully rebuilt (the CLI exits 1).
    IMPORT_ERROR_KINDS = ('conflict', 'missing_file', 'hash_mismatch', 'bad_encoding',
                          'bad_manifest_line', 'unlisted')
    # A manifest video_id is used as a file name: no path separators or dots.
    _MANIFEST_VIDEO_ID = re.compile(r'[A-Za-z0-9_-]+')

    def import_transcripts(self, data_dir: Path, overwrite: bool = False
                           ) -> Tuple[Dict[str, int], List[Tuple[str, str]]]:
        """Rebuild transcript rows from data_dir/manifest.jsonl + data_dir/transcripts/<id>.json.

        Per manifest row: the file must exist ('missing_file'), match the row's sha256
        ('hash_mismatch') and be UTF-8 ('bad_encoding'). An existing SUCCESS row with the
        same JSON, language, auto_generated, fetched_at and text is 'unchanged' when the
        row's source is null (not recorded: it never erases a recorded one, even with
        overwrite) or equal; a recorded source that differs from the cache's, null included,
        makes it a 'conflict' (overwrite writes it). A
        differing SUCCESS or a NOT_AVAILABLE row is a 'conflict' and stays untouched unless
        overwrite ('overwritten'); no row, or a transient one should_refetch() would
        replace (ERROR / IP_BLOCKED), is 'imported'. The row and its full-text index are written in
        one transaction. A JSON that is not a transcript is still imported as it was (its
        hash matched), with FTS error 'bad_json' and its text from <id>.txt when export
        wrote one (not hash-checked), and counted. A line that does not parse, lacks a key,
        has a wrong-typed field, a source other than null / 'api' / 'yt-dlp', or a video_id
        that is not [A-Za-z0-9_-]+ is 'bad_manifest_line'; a transcripts/*.json the
        manifest does not list is 'unlisted'.
        Valid rows are imported whatever else fails.
        Returns ({kind: count} for every kind, [(video_id or 'line N', kind)] per problem).
        Raises FileNotFoundError when the manifest is absent.
        """
        from .core.transcript_fetcher import TranscriptFetcher, should_refetch

        data_dir = Path(data_dir)
        lines = (data_dir / 'manifest.jsonl').read_text(encoding='utf-8').splitlines()
        counts = {k: 0 for k in ('imported', 'overwritten', 'unchanged', 'conflict',
                                 'missing_file', 'hash_mismatch', 'bad_encoding',
                                 'bad_json', 'bad_manifest_line', 'unlisted')}
        problems: List[Tuple[str, str]] = []
        listed = set()

        def problem(ref: str, kind: str) -> None:
            counts[kind] += 1
            problems.append((ref, kind))

        with self._connect() as conn:
            for line_no, line in enumerate(lines, start=1):
                try:
                    row = json.loads(line)
                    vid = row['video_id']
                    expected = (row['transcript_sha256'], row['language'],
                                row['auto_generated'], row['fetched_at'], row['source'])
                    sha256, language, auto_generated, fetched_at, source = expected
                    if not (isinstance(vid, str) and self._MANIFEST_VIDEO_ID.fullmatch(vid)
                            and isinstance(sha256, str) and isinstance(auto_generated, bool)
                            and all(v is None or isinstance(v, str)
                                    for v in (language, fetched_at))
                            and source in (None, 'api', 'yt-dlp')):
                        raise ValueError("wrong-typed field or video_id")
                except (ValueError, KeyError, TypeError):
                    problem(f"line {line_no}", 'bad_manifest_line')
                    continue
                listed.add(vid)
                path = data_dir / 'transcripts' / f'{vid}.json'
                if not path.is_file():
                    problem(vid, 'missing_file')
                    continue
                body = path.read_bytes()
                if hashlib.sha256(body).hexdigest() != sha256:
                    problem(vid, 'hash_mismatch')
                    continue
                try:
                    transcript_json = body.decode('utf-8')
                    try:
                        segments = _segments_from_json(transcript_json)
                        error = None
                        plain = '\n'.join(t for _, t in segments)
                    except (ValueError, KeyError, TypeError):
                        segments, error = [], 'bad_json'
                        txt = path.with_suffix('.txt')   # export's copy of the row's text
                        plain = txt.read_text(encoding='utf-8') if txt.is_file() else None
                except UnicodeDecodeError:
                    problem(vid, 'bad_encoding')
                    continue

                conn.execute("BEGIN IMMEDIATE")
                old = conn.execute(
                    "SELECT fetch_status, transcript_json, language, auto_generated, "
                    "fetched_at, transcript_text, source FROM video_transcripts "
                    "WHERE video_id = ?", (vid,)).fetchone()
                old_text = (None if old is None or old[5] is None
                            else TranscriptFetcher.decompress_transcript(old[5]))
                # A null source ("not recorded") never contradicts a recorded one.
                if old is not None and old[0] == 'SUCCESS' \
                        and (old[1], old[2], bool(old[3]), old[4], old_text) \
                        == (transcript_json, language, auto_generated, fetched_at, plain) \
                        and source in (None, old[6]):
                    conn.rollback()
                    counts['unchanged'] += 1
                    continue
                replaceable = old is None or should_refetch(old[0])
                if not replaceable and not overwrite:
                    conn.rollback()
                    problem(vid, 'conflict')
                    continue
                text = None if plain is None else TranscriptFetcher.compress_transcript(plain)
                conn.execute("""
                    INSERT OR REPLACE INTO video_transcripts
                    (video_id, transcript_text, transcript_json, language,
                     fetched_at, auto_generated, fetch_status, source)
                    VALUES (?, ?, ?, ?, ?, ?, 'SUCCESS', ?)
                """, (vid, text, transcript_json, language, fetched_at, auto_generated,
                      source))
                # Same transaction: an overwrite with an unchanged fetched_at would
                # otherwise keep the old segments searchable.
                self._write_segment_index(conn, vid, fetched_at, segments, error)
                conn.commit()
                counts['imported' if replaceable else 'overwritten'] += 1
                if error:
                    problem(vid, 'bad_json')

        transcripts_dir = data_dir / 'transcripts'
        if transcripts_dir.is_dir():
            for path in sorted(transcripts_dir.glob('*.json')):
                if path.stem not in listed:
                    problem(path.stem, 'unlisted')
        return counts, problems


# Keep the old PlaylistCache for backwards compatibility during migration
class PlaylistCache(PersistentCache):
    """Backwards compatibility wrapper for PersistentCache."""
    
    def __init__(self, ttl_seconds: int = 300, max_entries: int = 50):
        # Convert seconds to days for persistent cache
        ttl_days = max(1, ttl_seconds // 86400)  # At least 1 day
        super().__init__(ttl_days=ttl_days)
        logger.info("Using PersistentCache with backwards compatibility mode")
    
    def get(self, playlist_id: str) -> Optional[List[Video]]:
        """Compatibility wrapper for get_videos."""
        return self.get_videos(playlist_id)
    
    def set(self, playlist_id: str, videos: List[Video]) -> None:
        """Compatibility wrapper for set_videos."""
        self.set_videos(playlist_id, videos)
    
    def invalidate(self, playlist_id: str) -> None:
        """Compatibility wrapper for invalidate_playlist."""
        self.invalidate_playlist(playlist_id)
    
    def invalidate_all(self) -> None:
        """Compatibility wrapper for clear."""
        self.clear()