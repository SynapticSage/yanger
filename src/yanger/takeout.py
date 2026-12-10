"""Google Takeout data parser for YouTube playlists and history.

Extracts Watch Later and History data from Google Takeout exports.
"""
# Modified: 2025-08-14

import collections
import csv
import dataclasses
import html
import io
import json
import logging
import re
import zipfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Dict, List, Optional, Tuple, Union
from dataclasses import dataclass, field

from dateutil import parser as dateutil_parser

from .models import is_valid_video_id

logger = logging.getLogger(__name__)

# watch-history.html (Takeout's default history format). Each record is one
# `<div class="outer-cell ...">`; its body cell holds, <br>-separated:
#   Watched <a href=".../watch?v=ID">TITLE</a>
#   <a href=".../channel/UC...">CHANNEL</a>      (absent on removed videos and ads)
#   Watched at 9:42 PM                     (ads only; one line per impression)
#   Aug 13, 2025, 7:50:23 PM EDT           (always last)
_HTML_BODY_RE = re.compile(r'<div class="content-cell[^"]*mdl-typography--body-1">(.*?)</div>', re.S)
_HTML_ANCHOR_RE = re.compile(r'<a href="([^"]*)">(.*?)</a>', re.S)
_HTML_CHANNEL_RE = re.compile(r'<a href="[^"]*/channel/([^"/?]+)">(.*?)</a>', re.S)
_HTML_WATCH_HREF_RE = re.compile(r'href="[^"]*watch\?v=')
# A record's header cell names the product: "YouTube" or "YouTube Music" (roadmap 4.15).
_HTML_HEADER_RE = re.compile(r'<p class="mdl-typography--title">(.*?)<br>', re.S)
YOUTUBE_MUSIC = "YouTube Music"


def _is_youtube_music(header: Optional[str], url: str) -> bool:
    """Takeout's YouTube Music marker: the record's header, or a music.youtube.com link."""
    return header == YOUTUBE_MUSIC or "music.youtube.com" in url
# Right boundary: a malformed 12-char id is skipped, not truncated to 11.
_WATCH_ID_RE = re.compile(r'watch\?v=([a-zA-Z0-9_-]{11})(?![a-zA-Z0-9_-])')
# Explicit zone table: dateutil resolves "EDT" only when the machine's own zone is US
# Eastern (else it warns and returns a naive time). An unlisted zone counts as unparsed_time.
# Premise, checked on a real export (2016-08 to 2025-08, export taken in August): Google
# stamps every row with the export-time label, winter rows included (all "EDT"), and the
# printed time is that label's fixed offset, not New York local time: rows read
# "Mar 10, 2024, 2:xx AM EDT", an hour that does not exist in New York. So a fixed offset
# per label is right, and an export taken in winter ("EST") gives the same UTC keys.
_HTML_ZONE_OFFSETS = {
    'UTC': 0, 'GMT': 0, 'EST': -5, 'EDT': -4, 'CST': -6, 'CDT': -5, 'MST': -7, 'MDT': -6,
    'PST': -8, 'PDT': -7, 'AKST': -9, 'AKDT': -8, 'HST': -10,
}


def _parse_html_watch_time(stamp: str) -> Optional[datetime]:
    """'Aug 13, 2025, 7:50:23 PM EDT' -> aware UTC datetime, or None if unparseable."""
    text = html.unescape(stamp).replace('\u202f', ' ').replace('\xa0', ' ').strip()
    body, _, zone = text.rpartition(' ')
    if zone not in _HTML_ZONE_OFFSETS:
        return None
    try:
        naive = datetime.strptime(body, '%b %d, %Y, %I:%M:%S %p')
    except ValueError:
        return None
    offset = timezone(timedelta(hours=_HTML_ZONE_OFFSETS[zone]))
    return naive.replace(tzinfo=offset).astimezone(timezone.utc)


def _latest_per_video(watches: List['TakeoutVideo']) -> List['TakeoutVideo']:
    """One entry per video: the first in `watches` order (newest first, so its latest watch).

    A None title / channel / channel_id / added_at (an unparsed time) is filled from a later
    (older) watch of the same video, so added_at is the newest parseable watch. Entries are
    copies, so the watch events themselves stay as read.
    """
    latest: Dict[str, TakeoutVideo] = {}
    for w in watches:
        kept = latest.get(w.video_id)  # absent = first watch of this video
        if kept is None:
            latest[w.video_id] = dataclasses.replace(w)
            continue
        for name in ('title', 'channel', 'channel_id', 'added_at'):
            if getattr(kept, name) is None:
                setattr(kept, name, getattr(w, name))
    return list(latest.values())


def _watch_sort_key(w: 'TakeoutVideo') -> Tuple[bool, float]:
    """Newest first; watches without a time last."""
    return (w.added_at is None, -w.added_at.timestamp() if w.added_at else 0.0)


def _watch_key(w: 'TakeoutVideo') -> Tuple[str, Optional[datetime]]:
    """Same-watch key across exports: video id + watched-at truncated to seconds, the key
    watch_events is stored under (see cli.takeout)."""
    return (w.video_id, w.added_at.replace(microsecond=0) if w.added_at else None)


@dataclass
class TakeoutVideo:
    """Represents a video from Google Takeout data."""
    video_id: str
    added_at: Optional[datetime] = None
    title: Optional[str] = None
    channel: Optional[str] = None
    duration_ms: Optional[int] = None
    playlist_name: Optional[str] = None
    channel_id: Optional[str] = None
    is_ad: bool = False  # watch history: an ad impression ("From Google Ads")
    is_music: bool = False  # watch history: watched in YouTube Music (roadmap 4.15)

    def to_dict(self) -> Dict:
        """Convert to dictionary for JSON export."""
        return {
            'video_id': self.video_id,
            'added_at': self.added_at.isoformat() if self.added_at else None,
            'title': self.title,
            'channel': self.channel,
            'duration_ms': self.duration_ms,
            'playlist_name': self.playlist_name
        }


@dataclass
class TakeoutPlaylist:
    """Represents a playlist extracted from Google Takeout."""
    name: str
    source: str  # 'watch_later', 'history', or playlist name
    videos: List[TakeoutVideo] = field(default_factory=list)
    extracted_at: datetime = field(default_factory=datetime.now)
    # History only: every watch, newest first (videos holds the latest watch per video).
    watches: List[TakeoutVideo] = field(default_factory=list)
    
    def to_dict(self) -> Dict:
        """Convert to dictionary for JSON export."""
        return {
            'name': self.name,
            'source': self.source,
            'video_count': len(self.videos),
            'videos': [v.to_dict() for v in self.videos],
            'extracted_at': self.extracted_at.isoformat()
        }


class TakeoutParser:
    """Parser for Google Takeout YouTube data."""
    
    # Paths within YouTube takeout structure
    YOUTUBE_FOLDER = "YouTube and YouTube Music"
    PLAYLISTS_FOLDER = "playlists"
    HISTORY_FOLDER = "history"
    METADATA_FOLDER = "video metadata"
    
    # Special file names
    WATCH_LATER_FILE = "Watch later-videos.csv"
    WATCH_HISTORY_FILE = "watch-history.html"
    WATCH_HISTORY_JSON_FILE = "watch-history.json"
    SEARCH_HISTORY_FILE = "search-history.html"
    VIDEOS_METADATA_FILE = "videos.csv"
    
    def __init__(self):
        """Initialize the parser."""
        self.watch_later_videos: List[TakeoutVideo] = []
        self.history_videos: List[TakeoutVideo] = []
        self.playlist_videos: Dict[str, List[TakeoutVideo]] = {}
        self.video_metadata: Dict[str, Dict] = {}
        # Watch-history rows not stored, by kind (accumulates across a process_multiple run):
        # no_video_id, unparsed_time (kept as a video, but no event), extra_ad_impression,
        # unrecognized_row (a watch link outside any recognized record: layout drift).
        self.history_skipped: collections.Counter = collections.Counter()

    def process_path(self, path: Union[str, Path]) -> Dict[str, TakeoutPlaylist]:
        """Process a takeout zip file or directory.
        
        Args:
            path: Path to zip file or extracted directory
            
        Returns:
            Dictionary of playlist name to TakeoutPlaylist objects
        """
        path = Path(path)
        
        if not path.exists():
            raise FileNotFoundError(f"Path does not exist: {path}")
        
        if path.is_file() and path.suffix == '.zip':
            return self._process_zip(path)
        elif path.is_dir():
            return self._process_directory(path)
        else:
            raise ValueError(f"Path must be a .zip file or directory: {path}")
    
    def process_multiple(self, paths: List[Union[str, Path]]) -> Dict[str, TakeoutPlaylist]:
        """Process multiple takeout exports and merge results.
        
        Args:
            paths: List of paths to zip files or directories
            
        Returns:
            Merged dictionary of playlists
        """
        all_playlists = {}
        
        for path in paths:
            try:
                logger.info(f"Processing takeout: {path}")
                playlists = self.process_path(path)
                
                # Merge playlists
                for name, playlist in playlists.items():
                    if name in all_playlists and all_playlists[name].watches and playlist.watches:
                        # History: union the watches (one watch seen in two exports is
                        # kept once), then recompute the latest watch per video.
                        merged = all_playlists[name]
                        seen = {_watch_key(w) for w in merged.watches}
                        new_watches = [w for w in playlist.watches if _watch_key(w) not in seen]
                        merged.watches = sorted(merged.watches + new_watches, key=_watch_sort_key)
                        merged.videos = _latest_per_video(merged.watches)
                        logger.info(f"Merged {len(new_watches)} new watches into {name}")
                    elif name in all_playlists:
                        # Merge videos, avoiding duplicates
                        existing_ids = {v.video_id for v in all_playlists[name].videos}
                        new_videos = [v for v in playlist.videos if v.video_id not in existing_ids]
                        all_playlists[name].videos.extend(new_videos)
                        logger.info(f"Merged {len(new_videos)} new videos into {name}")
                    else:
                        all_playlists[name] = playlist
                        
            except Exception as e:
                logger.error(f"Error processing {path}: {e}")
                continue
        
        # A split export (takeout-<stamp>-001.zip, -002.zip, ...) can put videos.csv in a
        # different part than the playlists; re-enrich once every part's metadata is loaded.
        self._enrich_with_metadata(all_playlists)
        return all_playlists
    
    def _process_zip(self, zip_path: Path) -> Dict[str, TakeoutPlaylist]:
        """Process a takeout zip file.
        
        Args:
            zip_path: Path to the zip file
            
        Returns:
            Dictionary of playlists
        """
        logger.info(f"Extracting zip file: {zip_path}")
        
        with zipfile.ZipFile(zip_path, 'r') as zf:
            # Find YouTube folder in zip
            youtube_folder = None
            for name in zf.namelist():
                if self.YOUTUBE_FOLDER in name:
                    youtube_folder = name.split(self.YOUTUBE_FOLDER)[0] + self.YOUTUBE_FOLDER
                    break
            
            if not youtube_folder:
                logger.warning(f"No YouTube data found in {zip_path}")
                return {}
            
            # Extract relevant files
            playlists = {}
            
            # Process Watch Later
            watch_later_path = f"{youtube_folder}/{self.PLAYLISTS_FOLDER}/{self.WATCH_LATER_FILE}"
            if watch_later_path in zf.namelist():
                with zf.open(watch_later_path) as f:
                    content = f.read().decode('utf-8')
                    videos = self._parse_playlist_csv_content(content, "Watch Later")
                    if videos:
                        playlists['Watch Later (Imported)'] = TakeoutPlaylist(
                            name='Watch Later (Imported)',
                            source='watch_later',
                            videos=videos
                        )
                        logger.info(f"Found {len(videos)} videos in Watch Later")
            
            # Process Watch History: prefer JSON (keeps watched-at, title, channel) over HTML
            history_dir = f"{youtube_folder}/{self.HISTORY_FOLDER}"
            json_history_path = f"{history_dir}/{self.WATCH_HISTORY_JSON_FILE}"
            history_path = f"{history_dir}/{self.WATCH_HISTORY_FILE}"
            history_parse = self._parse_watch_history_events_content
            if json_history_path in zf.namelist():
                history_path = json_history_path
                history_parse = self._parse_watch_history_json_events_content
            if history_path in zf.namelist():
                with zf.open(history_path) as f:
                    try:
                        watches = history_parse(f.read().decode('utf-8'))
                    except UnicodeDecodeError as e:  # skip history, keep the playlists
                        logger.error(f"Error reading watch history {history_path}: {e}")
                        watches = []
                    if watches:
                        playlists['History (Imported)'] = self._history_playlist(watches)
            
            # Process other playlists
            playlist_folder = f"{youtube_folder}/{self.PLAYLISTS_FOLDER}/"
            for file_name in zf.namelist():
                if file_name.startswith(playlist_folder) and file_name.endswith('-videos.csv'):
                    if self.WATCH_LATER_FILE not in file_name:  # Skip Watch Later
                        playlist_name = Path(file_name).stem.replace('-videos', '')
                        with zf.open(file_name) as f:
                            content = f.read().decode('utf-8')
                            videos = self._parse_playlist_csv_content(content, playlist_name)
                            if videos:
                                playlists[playlist_name] = TakeoutPlaylist(
                                    name=playlist_name,
                                    source='playlist',
                                    videos=videos
                                )
                                logger.info(f"Found {len(videos)} videos in playlist: {playlist_name}")
            
            # Load video metadata if available (parity with the directory flow)
            metadata_path = f"{youtube_folder}/{self.METADATA_FOLDER}/{self.VIDEOS_METADATA_FILE}"
            if metadata_path in zf.namelist():
                try:
                    with zf.open(metadata_path) as f:
                        self._load_video_metadata_content(f.read().decode('utf-8'))
                except UnicodeDecodeError as e:
                    logger.error(f"Error loading video metadata: {e}")
                self._enrich_with_metadata(playlists)
            
            return playlists
    
    def _process_directory(self, dir_path: Path) -> Dict[str, TakeoutPlaylist]:
        """Process an extracted takeout directory.
        
        Args:
            dir_path: Path to the directory
            
        Returns:
            Dictionary of playlists
        """
        logger.info(f"Processing directory: {dir_path}")
        
        # Find YouTube folder
        youtube_path = dir_path / self.YOUTUBE_FOLDER
        if not youtube_path.exists():
            # Try Takeout/YouTube structure
            if (dir_path / "Takeout" / self.YOUTUBE_FOLDER).exists():
                youtube_path = dir_path / "Takeout" / self.YOUTUBE_FOLDER
            else:
                logger.warning(f"No YouTube data found in {dir_path}")
                return {}
        
        playlists = {}
        
        # Process Watch Later
        watch_later_path = youtube_path / self.PLAYLISTS_FOLDER / self.WATCH_LATER_FILE
        if watch_later_path.exists():
            videos = self._parse_playlist_csv(watch_later_path, "Watch Later")
            if videos:
                playlists['Watch Later (Imported)'] = TakeoutPlaylist(
                    name='Watch Later (Imported)',
                    source='watch_later',
                    videos=videos
                )
                logger.info(f"Found {len(videos)} videos in Watch Later")
        
        # Process Watch History: prefer JSON (keeps watched-at, title, channel) over HTML
        history_path = youtube_path / self.HISTORY_FOLDER / self.WATCH_HISTORY_FILE
        history_parse = self._parse_watch_history_events_content
        json_history_path = youtube_path / self.HISTORY_FOLDER / self.WATCH_HISTORY_JSON_FILE
        if json_history_path.exists():
            history_path = json_history_path
            history_parse = self._parse_watch_history_json_events_content
        if history_path.exists():
            with open(history_path, 'r', encoding='utf-8') as f:
                watches = history_parse(f.read())
            if watches:
                playlists['History (Imported)'] = self._history_playlist(watches)
        
        # Process other playlists
        playlists_dir = youtube_path / self.PLAYLISTS_FOLDER
        if playlists_dir.exists():
            for csv_file in playlists_dir.glob("*-videos.csv"):
                if self.WATCH_LATER_FILE not in csv_file.name:  # Skip Watch Later
                    playlist_name = csv_file.stem.replace('-videos', '')
                    videos = self._parse_playlist_csv(csv_file, playlist_name)
                    if videos:
                        playlists[playlist_name] = TakeoutPlaylist(
                            name=playlist_name,
                            source='playlist',
                            videos=videos
                        )
                        logger.info(f"Found {len(videos)} videos in playlist: {playlist_name}")
        
        # Load video metadata if available
        metadata_path = youtube_path / self.METADATA_FOLDER / self.VIDEOS_METADATA_FILE
        if metadata_path.exists():
            self._load_video_metadata(metadata_path)
            self._enrich_with_metadata(playlists)
        
        return playlists
    
    def _parse_playlist_csv(self, csv_path: Path, playlist_name: str) -> List[TakeoutVideo]:
        """Parse a playlist CSV file.
        
        Args:
            csv_path: Path to the CSV file
            playlist_name: Name of the playlist
            
        Returns:
            List of TakeoutVideo objects
        """
        with open(csv_path, 'r', encoding='utf-8') as f:
            return self._parse_playlist_csv_content(f.read(), playlist_name)
    
    def _parse_playlist_csv_content(self, content: str, playlist_name: str) -> List[TakeoutVideo]:
        """Parse playlist CSV content.
        
        Args:
            content: CSV content as string
            playlist_name: Name of the playlist
            
        Returns:
            List of TakeoutVideo objects
        """
        videos = []
        
        try:
            reader = csv.DictReader(content.splitlines())
            for row in reader:
                video_id = row.get('Video ID', '').strip()
                if video_id and self._is_valid_video_id(video_id):
                    timestamp_str = row.get('Playlist Video Creation Timestamp', '')
                    added_at = None
                    if timestamp_str:
                        try:
                            # Normalize a trailing 'Z' (Zulu/UTC) to +00:00: datetime.fromisoformat
                            # rejects 'Z' on Python < 3.11. The old `.replace('+00:00','+00:00')`
                            # was a no-op, so Z-suffixed watched-at timestamps were silently dropped.
                            added_at = datetime.fromisoformat(timestamp_str.replace('Z', '+00:00'))
                        except (ValueError, TypeError):
                            pass  # unparseable timestamp -> leave added_at None
                    
                    videos.append(TakeoutVideo(
                        video_id=video_id,
                        added_at=added_at,
                        playlist_name=playlist_name
                    ))
        except Exception as e:
            logger.error(f"Error parsing playlist CSV: {e}")
        
        return videos
    
    def _history_playlist(self, watches: List[TakeoutVideo]) -> TakeoutPlaylist:
        """History (Imported): one row per video (its latest watch), plus every watch."""
        videos = _latest_per_video(watches)
        logger.info(f"Found {len(videos)} videos ({len(watches)} watches) in History")
        return TakeoutPlaylist(name='History (Imported)', source='history',
                               videos=videos, watches=watches)

    def _record_history_skips(self, skipped: collections.Counter) -> None:
        """Log this parse's skipped rows by kind and add them to self.history_skipped."""
        for kind, count in sorted(skipped.items()):
            log = logger.error if kind == 'unrecognized_row' else logger.warning
            log(f"Watch history: {count} row(s) skipped ({kind})")
        self.history_skipped.update(skipped)

    def _parse_watch_history_content(self, content: str) -> List[TakeoutVideo]:
        """Parse watch-history.html content: one entry per video, carrying its latest watch."""
        return _latest_per_video(self._parse_watch_history_events_content(content))

    def _parse_watch_history_events_content(self, content: str) -> List[TakeoutVideo]:
        """Parse watch-history.html content into one TakeoutVideo per watch, newest first.

        added_at is the watched-at time in UTC; a rewatch is its own entry. A record whose
        first link is not a watch link (a viewed post, a visited page, a survey) is not a
        watch and is skipped uncounted, unless it starts with "Watched" (e.g. a
        tv.youtube.com watch): that is counted as no_video_id. Every other skip is counted by
        kind in self.history_skipped.
        """
        watches: List[TakeoutVideo] = []
        skipped: collections.Counter = collections.Counter()
        recognized = 0
        for cell in content.split('<div class="outer-cell')[1:]:
            body_match = _HTML_BODY_RE.search(cell)
            if not body_match:
                continue
            body = body_match.group(1)
            anchor = _HTML_ANCHOR_RE.search(body)
            if not anchor or 'watch?v=' not in anchor.group(1):
                if body.startswith('Watched'):
                    skipped['no_video_id'] += 1
                continue
            recognized += 1
            url = html.unescape(anchor.group(1))
            id_match = _WATCH_ID_RE.search(url)
            if not id_match or not self._is_valid_video_id(id_match.group(1)):
                skipped['no_video_id'] += 1
                continue

            segments = body.split('<br>')
            # An ad row lists one "Watched at H:MM PM" line per impression but no date for
            # them, and the row stamp is not reliably any one of them; only the row stamp
            # becomes an event, and the other impressions are counted, not stored.
            impressions = sum(1 for seg in segments if seg.startswith('Watched at'))
            if impressions > 1:
                skipped['extra_ad_impression'] += impressions - 1
            added_at = _parse_html_watch_time(segments[-1])
            if added_at is None:
                skipped['unparsed_time'] += 1  # the video is kept; it just gets no event

            # A removed video's title is its URL: leave None so fetch-metadata can fill it.
            title = html.unescape(anchor.group(2)).strip()
            if not title or title == url:
                title = None
            channel = channel_id = None
            channel_match = _HTML_CHANNEL_RE.search(body)
            if channel_match:
                channel_id = channel_match.group(1)
                channel = html.unescape(channel_match.group(2)).strip() or None
            header_match = _HTML_HEADER_RE.search(cell)
            header = html.unescape(header_match.group(1)).strip() if header_match else None

            watches.append(TakeoutVideo(
                video_id=id_match.group(1),
                added_at=added_at,
                title=title,
                channel=channel,
                playlist_name="History",
                channel_id=channel_id,
                is_ad='From Google Ads' in cell,
                is_music=_is_youtube_music(header, url),
            ))

        # Layout-drift guard: a watch link outside every recognized record would otherwise
        # vanish silently (the old id-only regex caught them all).
        unrecognized = len(_HTML_WATCH_HREF_RE.findall(content)) - recognized
        if unrecognized > 0:
            skipped['unrecognized_row'] += unrecognized
        self._record_history_skips(skipped)
        return watches

    def _parse_watch_history_json_content(self, content: str) -> List[TakeoutVideo]:
        """Parse watch-history.json content: one entry per video. A repeated video keeps
        its first (most recent) record, matching the HTML parser's keep-first dedupe."""
        return _latest_per_video(self._parse_watch_history_json_events_content(content))

    def _parse_watch_history_json_events_content(self, content: str) -> List[TakeoutVideo]:
        """Parse watch-history.json content into one TakeoutVideo per watch, newest first.

        Google publishes no schema; the observed record shape is
        {"title": "Watched <title>", "titleUrl": ".../watch?v=<id>",
         "subtitles": [{"name": <channel>, "url": ".../channel/UC..."}],
         "details": [{"name": "From Google Ads"}], "time": "2024-01-15T12:00:00.123Z", ...}.
        Records without a watch URL (searches, posts) are skipped uncounted; a watch without
        a valid id is counted as no_video_id. added_at is in UTC.
        """
        try:
            records = json.loads(content)
        except ValueError as e:
            logger.error(f"Error parsing watch history JSON: {e}")
            return []
        if not isinstance(records, list):
            logger.error("Watch history JSON is not an array of records")
            return []
        
        videos = []
        skipped: collections.Counter = collections.Counter()
        for record in records:
            if not isinstance(record, dict):
                continue
            url = record.get('titleUrl')  # optional: absent on searches and some posts
            match = _WATCH_ID_RE.search(url) if isinstance(url, str) else None
            if not match or not self._is_valid_video_id(match.group(1)):
                # A watch without a usable id is counted, as the HTML parser counts it.
                title = record.get('title')  # optional
                if ((isinstance(url, str) and 'watch?v=' in url)
                        or (isinstance(title, str) and title.startswith('Watched'))):
                    skipped['no_video_id'] += 1
                continue
            video_id = match.group(1)

            added_at = None
            try:
                # isoparse, not fromisoformat: Py3.10's fromisoformat rejects 'Z' and
                # fractions that are not 3 or 6 digits.
                added_at = dateutil_parser.isoparse(record.get('time'))
                if added_at.tzinfo is not None:  # UTC, so added_at strings sort as text
                    added_at = added_at.astimezone(timezone.utc)
            except (ValueError, TypeError, OverflowError):
                skipped['unparsed_time'] += 1  # the video is kept; it just gets no event
            
            # The "Watched " prefix is English-only; other locales keep their prefix in
            # the title. A removed video's title is its URL: leave None so
            # `yanger fetch-metadata` (which selects empty-title or never-fetched rows) can still fill it.
            title = record.get('title')
            if isinstance(title, str):
                title = title.removeprefix('Watched ').strip()
            if not title or title == url:
                title = None
            
            channel = channel_id = None
            subtitles = record.get('subtitles')
            if isinstance(subtitles, list) and subtitles and isinstance(subtitles[0], dict):
                channel = subtitles[0].get('name')
                channel_url = subtitles[0].get('url')  # optional
                channel_match = (re.search(r'/channel/([^"/?]+)', channel_url)
                                 if isinstance(channel_url, str) else None)
                channel_id = channel_match.group(1) if channel_match else None

            details = record.get('details')  # optional: present on ads
            is_ad = isinstance(details, list) and any(
                isinstance(d, dict) and d.get('name') == 'From Google Ads' for d in details)

            videos.append(TakeoutVideo(
                video_id=video_id,
                added_at=added_at,
                title=title,
                channel=channel,
                playlist_name="History",
                channel_id=channel_id,
                is_ad=is_ad,
                # header is optional: Google's export has no schema.
                is_music=_is_youtube_music(record.get('header'), url),
            ))

        self._record_history_skips(skipped)
        return videos
    
    def _load_video_metadata(self, metadata_path: Path) -> None:
        """Load video metadata from CSV.
        
        Args:
            metadata_path: Path to videos.csv metadata file
        """
        try:
            with open(metadata_path, 'r', encoding='utf-8') as f:
                content = f.read()
        except (OSError, UnicodeDecodeError) as e:
            logger.error(f"Error loading video metadata: {e}")
            return
        self._load_video_metadata_content(content)
    
    def _load_video_metadata_content(self, content: str) -> None:
        """Load video metadata from videos.csv content (the person's own uploads)."""
        try:
            # newline='' keeps a newline inside a quoted field; splitlines() would not.
            reader = csv.DictReader(io.StringIO(content, newline=''))
            for row in reader:
                video_id = row.get('Video ID', '')
                if video_id:
                    self.video_metadata[video_id] = {
                        'title': row.get('Video Title (Original)', ''),
                        'channel_id': row.get('Channel ID', ''),
                        'duration_ms': row.get('Approx Duration (ms)', ''),
                        'privacy': row.get('Privacy', ''),
                        'created_at': row.get('Video Create Timestamp', '')
                    }
            logger.info(f"Loaded metadata for {len(self.video_metadata)} videos")
        except Exception as e:
            logger.error(f"Error loading video metadata: {e}")
    
    def _enrich_with_metadata(self, playlists: Dict[str, TakeoutPlaylist]) -> None:
        """Enrich videos with metadata if available.
        
        Args:
            playlists: Dictionary of playlists to enrich
        """
        if not self.video_metadata:
            return
        
        for playlist in playlists.values():
            for video in playlist.videos:
                if video.video_id in self.video_metadata:
                    metadata = self.video_metadata[video.video_id]
                    if metadata.get('title'):  # never blank a title already known
                        video.title = metadata['title']
                    if metadata.get('duration_ms'):
                        try:
                            video.duration_ms = int(metadata['duration_ms'])
                        except (ValueError, TypeError):
                            pass  # non-numeric duration -> leave unset
    
    def _is_valid_video_id(self, video_id: str) -> bool:
        """Check if a video ID is a well-formed YouTube ID. Delegates to the single
        implementation in models.is_valid_video_id (also used by the MCP command tool)."""
        return is_valid_video_id(video_id)
    
    def export_to_json(self, playlists: Dict[str, TakeoutPlaylist], output_path: Path) -> None:
        """Export playlists to JSON file.
        
        Args:
            playlists: Dictionary of playlists
            output_path: Path for output JSON file
        """
        data = {
            'export_date': datetime.now().isoformat(),
            'playlist_count': len(playlists),
            'total_videos': sum(len(p.videos) for p in playlists.values()),
            'playlists': {name: p.to_dict() for name, p in playlists.items()}
        }
        
        with open(output_path, 'w', encoding='utf-8') as f:
            json.dump(data, f, indent=2, ensure_ascii=False)
        
        logger.info(f"Exported {len(playlists)} playlists to {output_path}")