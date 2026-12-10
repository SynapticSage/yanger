"""Obsidian-ready export (roadmap 4.5): one Markdown note per video with a cached transcript.

Each note has YAML frontmatter (yanger_video_id, title, channel, url, watched_at, duration,
language, playlists), a `Channel: [[<channel>]]` link, and the transcript merged into
paragraphs that each start with a timestamp link to that moment of the video.

yanger_video_id marks a note as yanger's. A re-run finds every note in the folder by that
key, even one the user renamed, and rewrites it in place only when its content changed.
Each note ends with a `## Notes` heading (roadmap 4.17): everything below it is the
person's and its text is carried over (line endings normalized to LF); everything above it
is regenerated. A note is rewritten only when nothing but blank lines and this video's
generated transcript paragraphs follows its `## Transcript` heading (up to `## Notes`);
otherwise it is left alone and counted: no_notes_heading when it has no `## Notes` (a
note from before 4.17, or the heading renamed), text_above_notes when it has one. A note
is replaced atomically (temp file, then os.replace), keeping its file mode.

Reads the cache only (no network): titles, channels and watch times through
transcript_manifest_rows() (roadmap 4.10's "most stable source first" rule, watch times
from roadmap 4.1's watch_events), plus one read for transcript JSON, duration and
playlist membership.

Duration and YouTube playlist membership live in the 7-day playlist cache, which
cleanup_expired() empties. When the cache no longer knows them, a re-run keeps the
values the note already has (counted as kept_from_note) instead of erasing them.
"""

import contextlib
import logging
import os
import re
import stat
import tempfile
import unicodedata
from pathlib import Path
from typing import Dict, List, Optional, Tuple

import yaml

from .cache import _segments_from_json

logger = logging.getLogger(__name__)

# A paragraph breaks after a sentence end once it has run this long, or anywhere once it
# has run HARD seconds (auto-captions have no punctuation, so only the hard limit breaks them).
PARAGRAPH_SOFT_SECONDS = 30
PARAGRAPH_HARD_SECONDS = 60
MAX_STEM_BYTES = 180
# takeout.py imports watch history as this virtual playlist; listing it would repeat watched_at.
HISTORY_PLAYLIST_TITLE = 'History (Imported)'

# Characters that break a file name or an Obsidian [[link]] on some platform.
_UNSAFE_NAME = re.compile(r'[/\\:*?"<>|#^\[\]\x00-\x1f\x7f]')
# Characters Obsidian would read as a tag, a link, HTML, a %% comment %%, an ==highlight==,
# $math$, emphasis, code or ~~strikethrough~~ in body text.
_MARKDOWN_SPECIAL = re.compile(r'([\\#\[\]<%=$*_`~])')

COUNT_KEYS = ('written_new', 'updated', 'unchanged', 'skipped_bad_json', 'skipped_no_json',
              'skipped_changed', 'no_segments', 'no_watched_at', 'no_title', 'no_channel',
              'no_duration', 'kept_from_note', 'refused', 'write_errors', 'unparsed_notes',
              'duplicate_notes', 'no_notes_heading', 'text_above_notes')

NOTES_HEADING = '## Notes'
# The first such line starts the person's section. Generated text never holds one: _md()
# escapes '#', and yaml quotes a title of '## Notes'.
_NOTES_LINE = re.compile(r'^## Notes[ \t]*$', re.M)
_TRANSCRIPT_LINE = re.compile(r'^## Transcript$', re.M)


def paragraphs(segments: List[Tuple[float, str]]) -> List[Tuple[float, str]]:
    """Merge (start, text) caption segments into (start, text) paragraphs.

    Whitespace and newlines inside a segment collapse to single spaces; empty segments
    are dropped.
    """
    result: List[Tuple[float, str]] = []
    start, texts = 0.0, []
    for seg_start, text in segments:
        text = ' '.join(text.split())
        if not text:
            continue
        if texts:
            run = seg_start - start
            if run >= PARAGRAPH_HARD_SECONDS or (
                    run >= PARAGRAPH_SOFT_SECONDS and texts[-1][-1] in '.?!'):
                result.append((start, ' '.join(texts)))
                texts = []
        if not texts:
            start = seg_start
        texts.append(text)
    if texts:
        result.append((start, ' '.join(texts)))
    return result


def _safe_name(text: str) -> str:
    """text made safe as a file name and a link target ('' when nothing is left)."""
    text = _UNSAFE_NAME.sub(' ', unicodedata.normalize('NFC', text))
    text = ' '.join(text.split()).strip(' .')
    # Truncate by bytes; errors='ignore' drops a character cut in half.
    text = text.encode('utf-8')[:MAX_STEM_BYTES].decode('utf-8', errors='ignore')
    return text.strip(' .')


def note_stem(title: Optional[str], video_id: str) -> str:
    """File name (without .md) for a note: the sanitised title, else the video id."""
    return _safe_name(title or '') or video_id


def _name_key(name: str) -> str:
    """macOS and Windows treat names equal up to case and Unicode normalization."""
    return unicodedata.normalize('NFC', name).casefold()


def _timestamp(seconds: float) -> str:
    s = int(seconds)
    h, m, s = s // 3600, s // 60 % 60, s % 60
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m}:{s:02d}"


def _md(text: str) -> str:
    return _MARKDOWN_SPECIAL.sub(r'\\\1', text)


def render_note(video_id: str, title: str, channel: Optional[str], watched_at: List[str],
                duration: Optional[str], language: Optional[str], playlists: List[str],
                paras: List[Tuple[float, str]], own: str = '') -> str:
    """The full text of one note: the generated part, then the `## Notes` heading and own
    (the person's section)."""
    frontmatter = yaml.safe_dump({
        'yanger_video_id': video_id,
        'title': title,
        'channel': channel,
        'url': f"https://www.youtube.com/watch?v={video_id}",
        'watched_at': watched_at,
        'duration': duration,
        'language': language,
        'playlists': playlists,
    }, sort_keys=False, allow_unicode=True, width=10**6)
    lines = ['---', frontmatter.rstrip('\n'), '---', '', f"# {_md(title)}", '']
    link = _safe_name(channel or '')
    if link:
        lines += [f"Channel: [[{link}]]", '']
    lines += ['## Transcript', '']
    for start, text in paras:
        lines += [f"[{_timestamp(start)}](https://youtu.be/{video_id}?t={int(start)}) "
                  f"{_md(text)}", '']
    lines += [NOTES_HEADING, '']
    return '\n'.join(lines) + own


def own_section(text: str) -> Optional[str]:
    """Everything after the first `## Notes` line, or None when the note has none."""
    m = _NOTES_LINE.search(text)
    return None if m is None else text[m.end() + 1:]


def _only_transcript_follows(text: str, video_id: str) -> bool:
    """True when text (a note, or its part above `## Notes`) ends with its `## Transcript`
    heading followed only by blank lines and paragraphs in the shape render_note writes
    for video_id, so rewriting it loses nothing the person typed."""
    m = _TRANSCRIPT_LINE.search(text)
    paragraph = re.compile(rf'\[\d+(?::\d\d)+\]\(https://youtu\.be/{re.escape(video_id)}'
                           rf'\?t=\d+\) ')
    return m is not None and all(
        not line.strip() or paragraph.match(line) for line in text[m.end():].split('\n'))


def _write_atomic(path: Path, content: str, mode: int) -> None:
    """Write content to a temp file beside path, then os.replace it over path, so a
    failed or interrupted write leaves the old note whole. The note gets mode."""
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix='.', suffix='.yanger-tmp')
    try:
        with open(fd, 'w', encoding='utf-8', newline='\n') as f:
            f.write(content)
            f.flush()
            os.fsync(f.fileno())
        os.chmod(tmp, mode)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError as e:
            logger.error(f"Obsidian export: cannot remove temp file {tmp}: {e}")
        raise


def _read_frontmatter(path: Path) -> Tuple[bool, Optional[dict]]:
    """(parsed, frontmatter) for a note; frontmatter is None unless it has a
    yanger_video_id. parsed is False when a leading '---' block exists but cannot be
    read; a note without one is simply not yanger's."""
    try:
        text = path.read_text(encoding='utf-8')
    except (OSError, UnicodeDecodeError):
        return False, None
    if not text.startswith('---\n'):
        return True, None
    end = text.find('\n---', 3)
    if end == -1:
        return False, None
    try:
        data = yaml.safe_load(text[4:end + 1])
    except yaml.YAMLError:
        return False, None
    if data is None:
        return True, None
    if not isinstance(data, dict):
        return False, None
    if data.get('yanger_video_id') is None:   # absent: a note yanger does not own
        return True, None
    return True, data


def _scan(folder: Path, counts: Dict[str, int]) -> Tuple[Dict[str, Path], Dict[str, dict], set]:
    """Existing yanger notes and their frontmatter by video id, and the name keys of
    every entry in folder."""
    owned: Dict[str, Path] = {}
    frontmatter: Dict[str, dict] = {}
    taken = set()
    if not folder.exists():
        return owned, frontmatter, taken
    entries = sorted(os.scandir(folder), key=lambda e: e.name)
    for entry in entries:
        taken.add(_name_key(entry.name))
        if (not entry.name.endswith('.md') or entry.is_symlink()
                or not entry.is_file(follow_symlinks=False)):
            continue
        parsed, data = _read_frontmatter(Path(entry.path))
        if not parsed:
            counts['unparsed_notes'] += 1
            logger.warning(f"Obsidian export: cannot read frontmatter of {entry.path}")
        elif data is not None:
            video_id = str(data['yanger_video_id'])
            if video_id in owned:
                counts['duplicate_notes'] += 1
                logger.warning(f"Obsidian export: {entry.path} repeats yanger_video_id "
                               f"{video_id} of {owned[video_id]}; left alone")
            else:
                owned[video_id] = Path(entry.path)
                frontmatter[video_id] = data
    return owned, frontmatter, taken


def _cache_extras(cache) -> Tuple[Dict[str, str], Dict[str, str], Dict[str, List[str]],
                                  set, int]:
    """transcript JSON, first cached duration and playlist titles per video; the titles
    of playlists whose membership the cache knows (a YouTube playlist with cached videos,
    any imported playlist); and the number of watch_events rows."""
    transcripts: Dict[str, str] = {}
    durations: Dict[str, str] = {}
    playlists: Dict[str, set] = {}
    with contextlib.closing(cache.db_connection()) as conn:
        for video_id, transcript_json in conn.execute(
                "SELECT video_id, transcript_json FROM video_transcripts "
                "WHERE fetch_status = 'SUCCESS'"):
            transcripts[video_id] = transcript_json
        for video_id, duration in conn.execute(
                "SELECT id, duration FROM videos WHERE NULLIF(duration, '') IS NOT NULL "
                "ORDER BY playlist_item_id"):
            durations.setdefault(video_id, duration)
        for video_id, duration in conn.execute(
                "SELECT video_id, duration FROM virtual_videos "
                "WHERE NULLIF(duration, '') IS NOT NULL ORDER BY id"):
            durations.setdefault(video_id, duration)
        for video_id, title in conn.execute(
                "SELECT v.id, p.title FROM videos v JOIN playlists p ON p.id = v.playlist_id "
                "UNION SELECT vv.video_id, vp.title FROM virtual_videos vv "
                "JOIN virtual_playlists vp ON vp.id = vv.playlist_id "
                "WHERE vp.is_active = 1 AND vp.title != ?", (HISTORY_PLAYLIST_TITLE,)):
            playlists.setdefault(video_id, set()).add(title)
        known_playlists = {title for (title,) in conn.execute(
            "SELECT p.title FROM playlists p WHERE EXISTS "
            "(SELECT 1 FROM videos v WHERE v.playlist_id = p.id) "
            "UNION SELECT title FROM virtual_playlists")}
        watch_events_total = conn.execute("SELECT COUNT(*) FROM watch_events").fetchone()[0]
    return (transcripts, durations,
            {vid: sorted(titles) for vid, titles in playlists.items()}, known_playlists,
            watch_events_total)


def _keep_from_note(old: dict, duration: Optional[str], playlists: List[str],
                    known_playlists: set) -> Tuple[Optional[str], List[str], bool]:
    """duration and playlists with what the note already says added back where the cache
    no longer knows: a duration it has lost, and playlists whose cache expired. Returns
    (duration, playlists, kept_anything)."""
    kept = False
    if duration is None and isinstance(old.get('duration'), str):
        duration, kept = old['duration'], True
    old_playlists = old.get('playlists')
    if isinstance(old_playlists, list):
        unknown = {t for t in old_playlists
                   if isinstance(t, str) and t not in known_playlists and t not in playlists}
        if unknown:
            playlists, kept = sorted(set(playlists) | unknown), True
    return duration, playlists, kept


def _contained(path: Path, folder: Path) -> bool:
    return path.name.endswith('.md') and path.resolve().parent == folder.resolve()


def export_obsidian(cache, folder: Path) -> Dict[str, int]:
    """Write or update one note per SUCCESS transcript in folder (top level only).

    Returns counts: written_new / updated / unchanged notes; skipped_bad_json,
    skipped_no_json, no_segments (no note written); no_watched_at, no_title, no_channel,
    no_duration (note written without that field); refused (a path outside folder, or
    both candidate names taken), write_errors (OSError reading or writing a note);
    no_notes_heading / text_above_notes (a note without / with `## Notes` holding text
    yanger did not generate where it regenerates, left alone so that text is not lost);
    unparsed_notes and
    duplicate_notes found in the folder; transcripts (rows considered) and
    watch_events_total. Raises OSError when folder cannot be created or listed.
    """
    counts = dict.fromkeys(COUNT_KEYS, 0)
    rows, manifest_counts = cache.transcript_manifest_rows()
    counts['skipped_no_json'] = manifest_counts['no_json']
    counts['transcripts'] = len(rows)
    (transcripts, durations, playlists, known_playlists,
     counts['watch_events_total']) = _cache_extras(cache)
    owned, frontmatter, taken = _scan(folder, counts)
    umask = os.umask(0)
    os.umask(umask)
    new_mode = 0o666 & ~umask

    for row in rows:   # ordered by video_id, so the lower id gets the plain name
        video_id = row['video_id']
        if video_id not in transcripts:   # deleted or re-fetched between the two reads
            counts['skipped_changed'] += 1
            logger.warning(f"Obsidian export: transcript of {video_id} changed during the "
                           f"export; re-run to write its note")
            continue
        try:
            paras = paragraphs(_segments_from_json(transcripts[video_id]))
        except (ValueError, KeyError, TypeError):
            counts['skipped_bad_json'] += 1
            continue
        if not paras:
            counts['no_segments'] += 1
            continue

        title = row['title']
        if not title:
            counts['no_title'] += 1
            title = video_id
        if not _safe_name(row['channel'] or ''):
            counts['no_channel'] += 1
        if not row['watched_at']:
            counts['no_watched_at'] += 1
        duration = durations.get(video_id)   # absent: not cached for this video
        video_playlists = playlists.get(video_id, [])   # absent: in no cached playlist
        if video_id in frontmatter:
            duration, video_playlists, kept = _keep_from_note(
                frontmatter[video_id], duration, video_playlists, known_playlists)
            counts['kept_from_note'] += kept
        if duration is None:
            counts['no_duration'] += 1

        path = owned.get(video_id)
        is_new = path is None
        if is_new:
            stem = note_stem(row['title'], video_id)
            for name in (f"{stem}.md", f"{stem} ({video_id}).md"):
                if _name_key(name) not in taken:
                    path = folder / name
                    taken.add(_name_key(name))
                    break
            else:
                counts['refused'] += 1
                logger.error(f"Obsidian export: {stem}.md and its id-suffixed name are both "
                             f"taken in {folder}; {video_id} not written")
                continue
        if not _contained(path, folder):
            counts['refused'] += 1
            logger.error(f"Obsidian export: refusing to write {path} outside {folder}")
            continue

        own = ''
        if not is_new:
            try:
                old = path.read_text(encoding='utf-8')
            except (OSError, UnicodeDecodeError) as e:
                counts['write_errors'] += 1
                logger.error(f"Obsidian export: cannot read {path}; not rewritten so its "
                             f"Notes section is kept: {e}")
                continue
            heading = _NOTES_LINE.search(old)
            generated = old if heading is None else old[:heading.start()]
            if not _only_transcript_follows(generated, video_id):
                if heading is None:
                    counts['no_notes_heading'] += 1
                    logger.error(f"Obsidian export: {path} has no '{NOTES_HEADING}' "
                                 f"heading and holds text yanger did not generate; not "
                                 f"rewritten. Put '{NOTES_HEADING}' above your text to "
                                 f"keep it.")
                else:
                    counts['text_above_notes'] += 1
                    logger.error(f"Obsidian export: {path} has text above "
                                 f"'{NOTES_HEADING}' that yanger did not generate (or no "
                                 f"'## Transcript' heading); not rewritten. Move your text "
                                 f"below '{NOTES_HEADING}' to keep it.")
                continue
            own = own_section(old) or ''   # a note from before 4.17 gains the heading
        content = render_note(video_id, title, row['channel'], row['watched_at'], duration,
                              row['language'], video_playlists, paras, own)

        if is_new and not folder.is_dir():
            folder.mkdir(parents=True)   # OSError propagates: no note could be written
        try:
            if not is_new and old == content:
                counts['unchanged'] += 1
                continue
            mode = new_mode
            if not is_new:
                if not os.access(path, os.W_OK):   # os.replace ignores read-only
                    raise PermissionError(f"note is read-only: {path}")
                mode = stat.S_IMODE(path.stat().st_mode)
            _write_atomic(path, content, mode)
        except OSError as e:
            counts['write_errors'] += 1
            logger.error(f"Obsidian export: cannot write {path}: {e}")
            continue
        counts['written_new' if is_new else 'updated'] += 1
    return counts
