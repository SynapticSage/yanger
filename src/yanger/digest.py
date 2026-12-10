"""`yanger digest` (roadmap 4.3): a Markdown report of what was watched in a window.

Read from the 4.2 view view_watches (table_views) in the local cache only. Channels are
grouped by the display name on each watch, in Top channels and New channels alike.
Hours watched are an estimate: Takeout records no watch length, so each watch counts as one
full play of the video's duration, and a watch whose duration is unknown is counted aside.
Topic clusters, notable claims and questions to revisit need saved per-video analyses
(roadmap 4.6) and are not in the report yet; it says so.
"""

import sqlite3
from collections import Counter, defaultdict
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, Optional, Tuple
from urllib.parse import quote

from . import table_views as tv
from .mcp_server import parse_iso8601_duration

# History older than this (newest watch vs. now) is flagged: a Takeout import lags.
STALE_AFTER = timedelta(days=1)
UNKNOWN_CHANNEL = "(unknown channel)"
GAP_4_6 = ("Topic clusters, notable claims and questions to revisit come from saved "
           "per-video analyses (roadmap 4.6, an analyses table filled by a nightly distill "
           "step), which is not built yet.")
_MD_SPECIAL = "\\|[]*_`<>"


def _utc_now() -> datetime:
    return datetime.now(timezone.utc).replace(microsecond=0)


def _iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S+00:00")


def _as_utc(text: str) -> datetime:
    """A watched_at value as an aware datetime; naive text (Takeout JSON) is UTC."""
    dt = datetime.fromisoformat(text)
    return dt if dt.tzinfo is not None else dt.replace(tzinfo=timezone.utc)


def _md(text: Any) -> str:
    """User text made safe for a Markdown table cell or link text."""
    s = " ".join(str(text).splitlines())
    return "".join("\\" + ch if ch in _MD_SPECIAL else ch for ch in s)


def _url(video_id: str) -> str:
    return "https://www.youtube.com/watch?v=" + quote(video_id, safe="")


def collect_digest(db_path: Path, since: str, top: int, now: datetime) -> Dict[str, Any]:
    """Counts for watches at or after `since` (a parse_since value), as of `now`."""
    with closing(sqlite3.connect(db_path)) as conn:
        conn.execute("PRAGMA busy_timeout = 5000")
        conn.execute("PRAGMA query_only = ON")
        conn.execute("BEGIN")   # one snapshot for every count below
        # Never select view_watches.transcript: it concatenates whole transcripts.
        rows = conn.execute(
            "SELECT watched_at, video_id, title, channel, duration, transcript_status "
            "FROM view_watches WHERE watched_at >= ? ORDER BY watched_at", (since,)).fetchall()
        total, newest = conn.execute(
            "SELECT COUNT(*), MAX(watched_at) FROM watch_events WHERE is_ad = 0").fetchone()
        # Same per-watch channel as Top channels (view_channels groups by the video-level
        # name instead). A NULL channel group is videos with no known channel, not a channel.
        new_channels = [
            {"channel": c, "first_watched": f, "watch_count": n}
            for c, f, n in conn.execute(
                "SELECT channel, MIN(watched_at) AS first_watched, COUNT(*) FROM view_watches "
                "WHERE channel IS NOT NULL GROUP BY channel HAVING first_watched >= ? "
                "ORDER BY first_watched DESC, channel", (since,))]

    seconds = unknown = 0
    per_channel: Dict[Optional[str], Dict[str, Any]] = defaultdict(
        lambda: {"watches": 0, "videos": set(), "seconds": 0})
    per_video: Counter = Counter()
    titles: Dict[str, Optional[str]] = {}
    status: Dict[str, str] = {}
    for _watched_at, video_id, title, channel, duration, t_status in rows:
        secs = parse_iso8601_duration(duration)   # None for missing, unparseable or P0D
        if secs is None:
            unknown += 1
        else:
            seconds += secs
        ch = per_channel[channel]
        ch["watches"] += 1
        ch["videos"].add(video_id)
        ch["seconds"] += secs or 0
        per_video[video_id] += 1
        titles[video_id] = title          # rows are oldest first: the newest title wins
        status[video_id] = t_status

    channels = sorted(
        ({"channel": c, "watches": v["watches"], "videos": len(v["videos"]),
          "seconds": v["seconds"]} for c, v in per_channel.items()),
        key=lambda c: (-c["watches"], -c["seconds"], c["channel"] is None, c["channel"] or ""))
    rewatched = sorted(
        ({"video_id": vid, "title": titles[vid], "watches": n}
         for vid, n in per_video.items() if n >= 2),
        key=lambda v: (-v["watches"], v["title"] or v["video_id"], v["video_id"]))

    warnings = []
    if total == 0:
        warnings.append(tv.WATCH_EVENTS_EMPTY)
    elif now - _as_utc(newest) > STALE_AFTER:
        days = (now - _as_utc(newest)).days
        warnings.append(
            f"The newest watch in the cache is {newest}, {days} day{'' if days == 1 else 's'} "
            "before this digest; "
            "later watches are not in it. Re-import watch history with `yanger takeout` "
            "to update.")
    return {
        "since": since, "now": _iso(now),
        "watch_event_count": total, "newest_watch": newest,
        "watches": len(rows), "videos": len(per_video),
        "channels": len(per_channel), "seconds": seconds, "unknown_duration": unknown,
        "top_channels": channels[:top], "top_channels_total": len(channels),
        "rewatched": rewatched[:top], "rewatched_total": len(rewatched),
        "new_channels": new_channels[:top], "new_channels_total": len(new_channels),
        "transcripts": dict(Counter(status.values())),
        "warnings": warnings,
    }


def _shown(shown: int, total: int, noun: str) -> list:
    return [f"Showing {shown} of {total} {noun}.", ""] if shown < total else []


def _hours(seconds: int) -> str:
    return f"{seconds / 3600:.1f}"


def render_markdown(data: Dict[str, Any]) -> str:
    """The report for a collect_digest result."""
    out = [f"# YouTube digest: {data['since'][:10]} to {data['now'][:10]}", "",
           f"Window: {data['since']} to {data['now']} (UTC). Generated {data['now']}.", ""]
    for w in data["warnings"]:
        out += [f"> **Warning:** {w}", ""]

    out += ["## Summary", ""]
    if data["watch_event_count"] and not data["watches"]:
        out += [f"No watches in this window; the newest watch in the cache is "
                f"{data['newest_watch']}; re-import Takeout to update.", ""]
    out += ["| Measure | Value |", "| --- | --- |",
            f"| Watches | {data['watches']} |",
            f"| Videos | {data['videos']} |",
            f"| Channels | {data['channels']} |",
            f"| Estimated hours | {_hours(data['seconds'])} |", ""]
    out += ["Estimated hours count each watch as one full play of the video (Takeout records "
            "no watch length)."]
    if data["unknown_duration"]:
        out[-1] += (f" {data['unknown_duration']} of {data['watches']} watches have no known "
                    "duration and are not counted; run `yanger fetch-metadata` to fill "
                    "durations.")
    out.append("")
    if data["watch_event_count"]:
        out += [f"History in the cache runs to {data['newest_watch']}.", ""]

    out += ["## Top channels", ""]
    if data["top_channels"]:
        out += ["| Channel | Watches | Videos | Est. hours |", "| --- | --- | --- | --- |"]
        out += [f"| {_md(c['channel'] or UNKNOWN_CHANNEL)} | {c['watches']} | {c['videos']} "
                f"| {_hours(c['seconds'])} |" for c in data["top_channels"]]
        out.append("")
        out += _shown(len(data["top_channels"]), data["top_channels_total"], "channels")
    else:
        out += ["No watches in this window.", ""]

    out += ["## Most-watched videos", ""]
    if data["rewatched"]:
        out += ["| Video | Watches |", "| --- | --- |"]
        out += [f"| [{_md(v['title'] or v['video_id'])}]({_url(v['video_id'])}) "
                f"| {v['watches']} |" for v in data["rewatched"]]
        out.append("")
        out += _shown(len(data["rewatched"]), data["rewatched_total"], "rewatched videos")
    else:
        out += ["No video was watched more than once in this window.", ""]

    out += ["## New channels", "",
            "Channels first watched in this window. Channels here and in Top channels are "
            "grouped by the channel name recorded on each watch, so a renamed channel shows "
            "under each name and can appear here as new under its new name.", ""]
    if data["new_channels"]:
        out += ["| Channel | First watched | Watches |", "| --- | --- | --- |"]
        out += [f"| {_md(c['channel'])} | {c['first_watched']} | {c['watch_count']} |"
                for c in data["new_channels"]]
        out.append("")
        out += _shown(len(data["new_channels"]), data["new_channels_total"], "new channels")
    else:
        out += ["No new channels in this window.", ""]

    out += ["## Transcript coverage", ""]
    if data["videos"]:
        have = data["transcripts"].get("SUCCESS", 0)
        out += [f"{have} of {data['videos']} videos have a transcript.", "",
                "| Status | Videos |", "| --- | --- |"]
        out += [f"| {_md(s)} | {n} |" for s, n in sorted(
            data["transcripts"].items(), key=lambda kv: (-kv[1], kv[0]))]
        out.append("")
    else:
        out += ["No videos in this window.", ""]

    out += ["## Not in this digest yet", "", GAP_4_6, ""]
    return "\n".join(out)


def build_digest(db_path: Path, since_text: str, top: int,
                 now: Optional[datetime] = None) -> Tuple[str, Dict[str, Any]]:
    """(Markdown, collect_digest data). Raises TableQueryError for a bad since or top."""
    if top < 1:
        raise tv.TableQueryError(f"top must be at least 1, got {top}")
    now = now or _utc_now()
    since = tv.parse_since(since_text, now=now)
    data = collect_digest(db_path, since, top, now)
    return render_markdown(data), data
