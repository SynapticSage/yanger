"""Transcript fetching and processing for YouTube videos.

Handles fetching, compression, and formatting of video transcripts.
Supports proxy configuration to work around YouTube IP blocking.
"""
# Created: 2025-11-07
# Modified: 2025-12-30 - Added proxy support

import gzip
import json
import logging
import shutil
import subprocess
import urllib.request
from typing import Optional, List, Dict, Any, Tuple, TYPE_CHECKING
from dataclasses import dataclass, asdict
from datetime import datetime

if TYPE_CHECKING:
    from .proxy import ProxySettings

logger = logging.getLogger(__name__)

# Only these transcript failure statuses are permanent and safe to cache. Transient
# failures (IP_BLOCKED, ERROR/ERROR:...) must NOT be cached: caching them would make
# skip_cached / get_transcript / the TUI auto-fetch skip the video forever, so a proxy
# configured AFTER a block could never recover it. Leaving them uncached lets a later
# run retry. Owned here (where fetch_transcript emits the statuses) so every caller —
# app.py, mcp_server.py — shares one definition instead of hand-copying it.
TERMINAL_TRANSCRIPT_STATUSES = frozenset({"NOT_AVAILABLE"})


@dataclass
class TranscriptSegment:
    """A single segment of transcript with timing."""
    start: float
    duration: float
    text: str


@dataclass
class TranscriptData:
    """Complete transcript data with metadata."""
    video_id: str
    language: str
    auto_generated: bool
    segments: List[TranscriptSegment]
    fetched_at: str  # ISO 8601 timestamp
    # 'api' / 'yt-dlp': the path that fetched it (set by TranscriptFetcher.fetch_transcript).
    # Not part of to_dict, so the transcript JSON and its sha256 are unchanged.
    source: Optional[str] = None

    def to_dict(self) -> Dict[str, Any]:
        """Convert to dictionary for JSON serialization."""
        return {
            'video_id': self.video_id,
            'language': self.language,
            'auto_generated': self.auto_generated,
            'fetched_at': self.fetched_at,
            'segments': [
                {'start': seg.start, 'duration': seg.duration, 'text': seg.text}
                for seg in self.segments
            ]
        }


class TranscriptFetcher:
    """Fetches and processes YouTube video transcripts."""

    def __init__(
        self,
        preferred_languages: Optional[List[str]] = None,
        proxy_settings: Optional["ProxySettings"] = None,
    ):
        """Initialize transcript fetcher.

        Args:
            preferred_languages: List of preferred language codes (e.g., ['en', 'es'])
            proxy_settings: Optional proxy configuration for bypassing IP blocks
        """
        self.preferred_languages = preferred_languages or ['en']
        self.proxy_settings = proxy_settings
        self._api_instance = None
        # What each path answered on the last fetch_transcript call, e.g.
        # [("api", "IP_BLOCKED"), ("yt-dlp", "ERROR: caption download failed: ...")].
        self.last_attempts: List[Tuple[str, str]] = []
        # yt-dlp is the fallback when youtube-transcript-api fails (see fetch_transcript).
        self.ytdlp_path = shutil.which("yt-dlp")
        if not self.ytdlp_path:
            logger.warning("yt-dlp not on PATH: no fallback when the transcript API fails")

        # Import youtube_transcript_api here to fail gracefully
        try:
            from youtube_transcript_api._errors import (
                TranscriptsDisabled,
                NoTranscriptFound,
                VideoUnavailable
            )
            self.errors = {
                'TranscriptsDisabled': TranscriptsDisabled,
                'NoTranscriptFound': NoTranscriptFound,
                'VideoUnavailable': VideoUnavailable
            }
            self._api_available = True
        except ImportError:
            logger.error("youtube-transcript-api not installed. Install with: pip install youtube-transcript-api")
            self._api_available = False
            self.errors = {}

    @property
    def api(self):
        """Lazy-load the API instance with proxy configuration."""
        if not self._api_available:
            return None

        if self._api_instance is None:
            from .proxy import create_transcript_api
            self._api_instance = create_transcript_api(self.proxy_settings)
            if self.proxy_settings and self.proxy_settings.enabled:
                logger.info(f"Transcript API initialized with proxy: {self.proxy_settings.get_display_info()}")

        return self._api_instance

    def update_proxy_settings(self, proxy_settings: Optional["ProxySettings"]) -> None:
        """Update proxy settings and recreate API instance.

        Args:
            proxy_settings: New proxy configuration
        """
        self.proxy_settings = proxy_settings
        self._api_instance = None  # Force recreation on next access

    def fetch_transcript(self, video_id: str) -> Tuple[Optional[TranscriptData], str]:
        """Fetch transcript for a video: youtube-transcript-api first, then yt-dlp.

        yt-dlp is tried whenever the API does not succeed. Its answer wins when it is
        definite (SUCCESS, or NOT_AVAILABLE: it read the video and found no captions);
        if yt-dlp itself errors, the API's status is returned and the failure logged.
        A SUCCESS result's ``source`` names the path that fetched it: 'api' or 'yt-dlp'.

        Returns:
            Tuple of (TranscriptData, status) where status is:
                'SUCCESS', 'NOT_AVAILABLE', 'ERROR: ...', 'IP_BLOCKED'
        """
        result, status = self._fetch_via_api(video_id)
        self.last_attempts = [("api", status)]
        if status == 'SUCCESS' and result is not None:
            result.source = "api"
        if status == 'SUCCESS' or not self.ytdlp_path:
            return result, status
        fb_result, fb_status = fetch_via_ytdlp(video_id, self.ytdlp_path)
        self.last_attempts.append(("yt-dlp", fb_status))
        if fb_status == 'SUCCESS' and fb_result is not None:
            fb_result.source = "yt-dlp"
        if fb_status == 'SUCCESS' or fb_status in TERMINAL_TRANSCRIPT_STATUSES:
            logger.info(f"yt-dlp fallback for {video_id}: {fb_status} (API said {status})")
            return fb_result, fb_status
        logger.warning(f"yt-dlp fallback failed for {video_id}: {fb_status} (API said {status})")
        return result, status

    def _fetch_via_api(self, video_id: str) -> Tuple[Optional[TranscriptData], str]:
        """Fetch via youtube-transcript-api; same return contract as fetch_transcript."""
        if not self.api:
            return None, 'ERROR'

        try:
            # Try to get transcript in preferred languages
            # 1.x API: instance.list(video_id) (was list_transcripts in 0.x)
            transcript_list = self.api.list(video_id)

            # Try preferred languages first
            transcript = None
            NoTranscriptFound = self.errors.get('NoTranscriptFound', Exception)

            for lang in self.preferred_languages:
                try:
                    transcript = transcript_list.find_transcript([lang])
                    break
                except NoTranscriptFound:
                    # Language not available, try next
                    continue

            # If no preferred language found, get any available transcript
            if not transcript:
                try:
                    transcript = transcript_list.find_generated_transcript(['en'])
                except NoTranscriptFound:
                    # Get first available transcript
                    available = list(transcript_list)
                    if available:
                        transcript = available[0]

            if not transcript:
                return None, 'NOT_AVAILABLE'

            # Fetch the transcript data (1.x returns a FetchedTranscript of snippet objects)
            transcript_data = transcript.fetch()

            # 1.x snippets expose .start/.duration/.text as attributes, not dict keys
            segments = [
                TranscriptSegment(
                    start=snippet.start,
                    duration=snippet.duration,
                    text=snippet.text
                )
                for snippet in transcript_data
            ]

            result = TranscriptData(
                video_id=video_id,
                language=transcript.language_code,
                auto_generated=transcript.is_generated,
                segments=segments,
                fetched_at=datetime.utcnow().isoformat() + 'Z'
            )

            logger.info(f"Successfully fetched transcript for {video_id} ({transcript.language_code})")
            return result, 'SUCCESS'

        except Exception as e:
            error_name = type(e).__name__
            error_str = str(e).lower()

            # IP blocking detection (RequestBlocked, IpBlocked, or an HTTP 429 rate limit,
            # which the library raises as YouTubeRequestFailed)
            if (error_name in ['RequestBlocked', 'IpBlocked'] or 'blocking requests' in error_str
                    or 'too many requests' in error_str):
                logger.warning(f"YouTube is blocking requests for video {video_id}. Consider using a proxy.")
                return None, 'IP_BLOCKED'

            # Known "not available" cases
            if error_name == 'TranscriptsDisabled':
                logger.info(f"Transcripts disabled for video {video_id}")
                return None, 'NOT_AVAILABLE'
            elif error_name == 'NoTranscriptFound':
                logger.info(f"No transcript found for video {video_id}")
                return None, 'NOT_AVAILABLE'
            elif error_name == 'VideoUnavailable':
                logger.warning(f"Video {video_id} unavailable")
                return None, 'NOT_AVAILABLE'
            # Everything else is transient (retried later, never cached). Notably an
            # empty-body ParseError ("no element found") is how an outdated library
            # fails, and every library error message contains the video's https:// URL,
            # so neither may be read as "this video has no transcript".
            else:
                error_msg = f"Error fetching transcript for {video_id}: {error_name}: {str(e)}"
                logger.error(error_msg)
                # The library's str(e) wraps its one-line `cause` in a paragraph of
                # boilerplate; the status carries the cause (full text is logged above).
                return None, f'ERROR: {getattr(e, "cause", "") or str(e)}'

    @staticmethod
    def compress_transcript(text: str) -> bytes:
        """Compress transcript text using gzip.

        Args:
            text: Plain text transcript

        Returns:
            Compressed bytes
        """
        return gzip.compress(text.encode('utf-8'))

    @staticmethod
    def decompress_transcript(data: bytes) -> str:
        """Decompress transcript text.

        Args:
            data: Compressed transcript data

        Returns:
            Plain text transcript
        """
        return gzip.decompress(data).decode('utf-8')

    @staticmethod
    def format_as_text(transcript: TranscriptData) -> str:
        """Format transcript as plain text.

        Args:
            transcript: TranscriptData object

        Returns:
            Plain text transcript
        """
        return '\n'.join(seg.text for seg in transcript.segments)

    @staticmethod
    def format_as_json(transcript: TranscriptData) -> str:
        """Format transcript as JSON with timestamps.

        Args:
            transcript: TranscriptData object

        Returns:
            JSON string
        """
        return json.dumps(transcript.to_dict(), indent=2)

    @staticmethod
    def format_for_display(transcript: TranscriptData, max_chars: int = 1000) -> str:
        """Format transcript for display in preview pane.

        Args:
            transcript: TranscriptData object
            max_chars: Maximum characters to display

        Returns:
            Formatted text for display
        """
        text = TranscriptFetcher.format_as_text(transcript)

        if len(text) > max_chars:
            text = text[:max_chars] + "..."

        type_str = "auto-generated" if transcript.auto_generated else "manual"
        header = f"Transcript ({transcript.language}, {type_str}):\n"

        return header + text


# yt-dlp failures that mean the video itself is gone or locked: terminal, like the
# API's VideoUnavailable. Anything else yt-dlp prints on failure is transient.
_YTDLP_GONE = ("video unavailable", "private video", "has been removed", "account associated")


def _choose_caption_track(info: Dict[str, Any]) -> Optional[Tuple[str, bool, List[Dict]]]:
    """Pick the caption track in the video's ORIGINAL language from yt-dlp's info.

    Order: a manual track in the video's language, any manual track, then YouTube's
    auto-generated "<lang>-orig" track (ASR of the original audio — the other auto
    tracks are machine translations of it). Returns (track_key, auto_generated,
    formats), or None when the video has no usable captions.
    """
    lang = (info.get("language") or "").split("-")[0]  # 'language' is often absent
    manual = {k: v for k, v in (info.get("subtitles") or {}).items() if k != "live_chat"}
    auto = info.get("automatic_captions") or {}
    for key, formats in manual.items():
        if lang and key.split("-")[0] == lang:
            return key, False, formats
    if manual:
        key = next(iter(manual))
        return key, False, manual[key]
    origs = [k for k in auto if k.endswith("-orig")]
    candidates = [f"{lang}-orig", lang] if lang else []
    if len(origs) == 1:  # unknown language but only one original track: unambiguous
        candidates.append(origs[0])
    for key in candidates:
        if key in auto:
            return key, True, auto[key]
    return None


def _parse_json3(body: bytes) -> List[TranscriptSegment]:
    """YouTube's json3 caption format -> segments, dropping empty/newline events."""
    segments = []
    for event in json.loads(body)["events"]:
        text = "".join(seg["utf8"] for seg in event.get("segs", [])).strip()
        if text:
            segments.append(TranscriptSegment(
                start=event["tStartMs"] / 1000,
                duration=event.get("dDurationMs", 0) / 1000,
                text=text,
            ))
    return segments


def fetch_via_ytdlp(video_id: str, ytdlp_path: str,
                    timeout: int = 120) -> Tuple[Optional[TranscriptData], str]:
    """Fetch a transcript with yt-dlp; same (data, status) contract as fetch_transcript.

    One `yt-dlp -J` call reads the video's caption tracks; the chosen track's json3
    URL is then downloaded directly (no yt-dlp file juggling).
    """
    url = f"https://www.youtube.com/watch?v={video_id}"
    try:
        # fd 0 is the JSON-RPC stream under `yanger mcp` (see 2.6)
        proc = subprocess.run([ytdlp_path, "-J", "--skip-download", "--no-warnings", url],
                              stdin=subprocess.DEVNULL, capture_output=True, text=True,
                              timeout=timeout)
    except subprocess.TimeoutExpired:
        return None, "ERROR: yt-dlp timed out"
    if proc.returncode != 0:
        lines = proc.stderr.strip().splitlines()
        message = lines[-1] if lines else f"exit code {proc.returncode}"
        if any(marker in message.lower() for marker in _YTDLP_GONE):
            return None, "NOT_AVAILABLE"
        return None, f"ERROR: yt-dlp: {message}"

    track = _choose_caption_track(json.loads(proc.stdout))
    if track is None:
        return None, "NOT_AVAILABLE"
    key, auto_generated, formats = track
    json3_url = next((f["url"] for f in formats if f.get("ext") == "json3"), None)
    if json3_url is None:
        return None, f"ERROR: yt-dlp: no json3 format for caption track {key}"
    try:
        with urllib.request.urlopen(json3_url, timeout=timeout) as response:
            body = response.read()
    except OSError as e:
        return None, f"ERROR: caption download failed: {e}"
    if not body:  # an empty body is how YouTube refuses a request: transient
        return None, f"ERROR: empty caption response for track {key}"
    segments = _parse_json3(body)
    if not segments:
        return None, f"ERROR: caption track {key} parsed to no text"
    return TranscriptData(
        video_id=video_id,
        language=key.removesuffix("-orig"),
        auto_generated=auto_generated,
        segments=segments,
        fetched_at=datetime.utcnow().isoformat() + 'Z',
    ), 'SUCCESS'


def fetch_and_cache_transcript(fetcher: "TranscriptFetcher", cache, video_id: str):
    """Fetch a transcript and apply the single cache-write policy (Tier 1 #1).

    One place owns fetch → format/compress → cache + the terminal-vs-transient rule,
    replacing four hand-copied copies (app.py auto/manual, mcp_server get/batch) that had
    already diverged (the §0 bug lived in one; mcp ``get_transcript`` never cached
    ``NOT_AVAILABLE`` at all → refetched forever). The write invariant is now single-sourced.

    ``cache`` is INJECTED (any object with ``cache_transcript(...)`` and
    ``index_transcript_segments(...)``) so this lives in
    ``core`` without importing ``PersistentCache`` — keeping ``core`` a leaf and avoiding a
    cache⇄fetcher import cycle.

    Returns ``(TranscriptData | None, status)``:
      - ``SUCCESS`` + data: transcript compressed/json/language/source cached, then its segments
        written to the full-text index; returns ``(data, 'SUCCESS')``.
      - terminal (``NOT_AVAILABLE``): status cached with no body; returns ``(None, status)``.
      - transient (``IP_BLOCKED`` / ``ERROR...``): NOT cached (retryable); returns ``(None, status)``.
    """
    data, status = fetcher.fetch_transcript(video_id)

    if status == 'SUCCESS' and data is not None:
        cache.cache_transcript(
            video_id=video_id,
            transcript_text=TranscriptFetcher.compress_transcript(
                TranscriptFetcher.format_as_text(data)
            ),
            transcript_json=TranscriptFetcher.format_as_json(data),
            language=data.language,
            auto_generated=data.auto_generated,
            fetch_status='SUCCESS',
            source=data.source,
        )
        # Full-text index (roadmap 4.4), one row per segment. A failure here raises; the
        # transcript is already cached, and the next search re-indexes it.
        cache.index_transcript_segments(video_id, [(s.start, s.text) for s in data.segments])
        return data, status

    if status in TERMINAL_TRANSCRIPT_STATUSES:
        cache.cache_transcript(
            video_id=video_id,
            transcript_text=None,
            transcript_json=None,
            language=None,
            auto_generated=False,
            fetch_status=status,
        )

    return None, status


def should_refetch(cached_status: Optional[str]) -> bool:
    """True if a cached transcript status warrants a (re)fetch.

    Refetch when there is no cached row, or the cached status is a *transient* failure
    (``IP_BLOCKED`` / ``ERROR...``). A ``SUCCESS`` or terminal (``NOT_AVAILABLE``) status is
    final. Reads ``TERMINAL_TRANSCRIPT_STATUSES`` so it stays correct if the terminal set
    ever grows — unlike the old hardcoded ``['SUCCESS', 'NOT_AVAILABLE']`` gate.
    """
    if not cached_status:
        return True
    return cached_status != 'SUCCESS' and cached_status not in TERMINAL_TRANSCRIPT_STATUSES


def fetch_gap(transcript_settings) -> Tuple[int, int]:
    """(min, max) seconds to wait between two fetches of one batch (the MCP batch and the
    TUI's marked-video fetch), so requests do not arrive back-to-back. ValueError unless
    0 <= min <= max."""
    lo = transcript_settings.fetch_gap_min_seconds
    hi = transcript_settings.fetch_gap_max_seconds
    if not 0 <= lo <= hi:
        raise ValueError(f"transcripts.fetch_gap_min_seconds ({lo}) and fetch_gap_max_seconds "
                         f"({hi}) must satisfy 0 <= min <= max")
    return lo, hi


def describe_attempts(fetcher) -> str:
    """What each path answered on the fetcher's last call: 'api: IP_BLOCKED; yt-dlp: ...'."""
    return "; ".join(f"{name}: {status}" for name, status in fetcher.last_attempts)
