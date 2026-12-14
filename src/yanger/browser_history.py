"""Read a scrape of youtube.com/feed/history into History (Imported) rows.

The youtube-history-sync skill (.claude/skills/youtube-history-sync/) drives Chrome to the
history page and saves what it read as JSON:

    {"scraped_at": "2026-12-13T21:04:00-05:00",          # local time, with its offset
     "sections": [{"label": "Today",
                   "videos": [{"video_id": "drOg1MMECHI", "title": "...", "channel": "..."}]},
                  {"label": "Dec 3", "videos": [...]}],
     "shorts_skipped": 4}

The page gives each video a day heading, not a time. So added_at is that local day's
midnight, in UTC, plus one second per place above the day's last video, which keeps the
page's order when History is re-sequenced newest first. No watch_events are written from
this: a day is not a watch time, and a later Takeout import would store the same watch
again under its real second (watch_events is keyed by video and second).
"""

import re
from datetime import date, datetime, time, timedelta, timezone
from typing import Dict, List, Tuple

from .models import is_valid_video_id

HISTORY_PLAYLIST = "History (Imported)"

_WEEKDAYS = ["monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday"]
_MONTHS = {m: i for i, m in enumerate(
    ["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"], 1)}
_MONTH_DAY = re.compile(r"^([a-z]+)\.? (\d{1,2})(?:, (\d{4}))?$")


def resolve_day_label(label: str, today: date) -> date:
    """The date an English history heading names, seen on `today` (the scrape's local day).

    Headings: Today, Yesterday, a weekday name (the past week), "Dec 3" or "December 3"
    (this year, or last year when that date is still ahead), "Dec 3, 2024".
    Raises ValueError for anything else, such as another locale's headings.
    """
    text = " ".join(label.split()).casefold()
    if text == "today":
        return today
    if text == "yesterday":
        return today - timedelta(days=1)
    if text in _WEEKDAYS:
        back = (today.weekday() - _WEEKDAYS.index(text)) % 7 or 7
        return today - timedelta(days=back)
    match = _MONTH_DAY.match(text)
    if match and match.group(1)[:3] in _MONTHS:
        month, day = _MONTHS[match.group(1)[:3]], int(match.group(2))
        if match.group(3):
            return date(int(match.group(3)), month, day)
        guess = date(today.year, month, day)
        return guess if guess <= today else date(today.year - 1, month, day)
    raise ValueError(f"unrecognized history heading {label!r}")


def scrape_to_videos(scrape: Dict) -> Tuple[List[Dict], Dict[str, int]]:
    """History rows from a scrape, newest first, and counts of what was dropped.

    Rows are {'video_id', 'title', 'channel', 'added_at'} as update_or_create_virtual_playlist
    takes them. A video listed again lower down (an older day) keeps its newest place.
    Raises ValueError, naming every bad heading and id, rather than import part of a page
    that was read wrong.
    """
    scraped_at = datetime.fromisoformat(scrape["scraped_at"])
    if scraped_at.tzinfo is None:
        raise ValueError("scraped_at has no UTC offset; the day headings are local days")
    today = scraped_at.date()
    errors: List[str] = []
    rows: List[Dict] = []
    seen = set()
    counts = {"repeated": 0, "shorts_skipped": int(scrape.get("shorts_skipped") or 0)}
    for section in scrape["sections"]:
        try:
            day = resolve_day_label(section["label"], today)
        except ValueError as e:
            errors.append(str(e))
            continue
        midnight = datetime.combine(day, time(), tzinfo=scraped_at.tzinfo)
        videos = section["videos"]
        for i, video in enumerate(videos):
            vid = video["video_id"]
            if not is_valid_video_id(vid):
                errors.append(f"bad video id {vid!r} under {section['label']!r}")
                continue
            if vid in seen:
                counts["repeated"] += 1
                continue
            seen.add(vid)
            added = midnight + timedelta(seconds=len(videos) - i)
            rows.append({
                "video_id": vid,
                "title": video.get("title") or None,      # optional: removed videos
                "channel": video.get("channel") or None,
                "added_at": added.astimezone(timezone.utc).isoformat(),
            })
    if errors:
        raise ValueError("; ".join(errors))
    return rows, counts
