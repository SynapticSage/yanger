"""Flat data tables over the cache (roadmap 4.2): `yanger table` and the query_table MCP tool.

Each table is defined once, as a SQL view in the cache db:
  view_videos    one row per video watched (ad impressions excluded) or in an imported playlist
  view_watches   one row per watch in watch_events (roadmap 4.1), ad impressions excluded
  view_channels  one row per channel display name, aggregated from view_videos
The CLI, the MCP tool and later readers (a digest, corpus tools) all read these views, so
they agree. ensure_views() creates them at cache init; they are not a migration and never
touch PRAGMA user_version.

query_table() runs a user query on one view. --where is a raw SQL expression, bounded in
layers: a lexical guard (no statement separators, comments, subqueries or paren breakout),
then a dedicated read-only connection whose authorizer allows only reading the columns the
views themselves read, with a cap on string/blob size, and an optional deadline.
"""

import calendar
import csv
import json
import re
import sqlite3
import sys
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple


class TableQueryError(ValueError):
    """A table query the user can fix: unknown table or column, bad sort, rejected --where."""


# Shown whenever watch_events holds no (non-ad) watch, so empty watch columns are explained.
WATCH_EVENTS_EMPTY = (
    "watch_events has no watches (ad impressions are not counted): first_watched and "
    "last_watched are blank, watch_count is 0 and the watches table has no rows. Import "
    "watch history with `yanger takeout <Takeout zip or folder>`.")


# ----- since ---------------------------------------------------------------------------
# One parser for the list_watch_events MCP tool (roadmap 4.16) and `yanger digest` (4.3).

SINCE_HINT = ("since must be an ISO date or datetime (2025-01-31, 2025-01-31T08:00:00+01:00) "
              "or a relative span N d|w|m|y (30d, 2w, 6m, 1y)")
_RELATIVE = re.compile(r"^\s*(\d+)\s*([dwmy])\s*$", re.IGNORECASE)


def _months_back(dt: datetime, n: int) -> datetime:
    """dt moved n calendar months back, its day clamped to the target month's last day."""
    year, month0 = divmod(dt.year * 12 + dt.month - 1 - n, 12)
    if year < 1:
        raise ValueError("before year 1")
    return dt.replace(year=year, month=month0 + 1,
                      day=min(dt.day, calendar.monthrange(year, month0 + 1)[1]))


def parse_since(value: Any, now: Optional[datetime] = None) -> str:
    """A since value as stored in watch_events.watched_at (UTC, seconds, '+00:00').

    A relative span N d|w|m|y (N >= 1; m = calendar months, y = 12 of them) counts back
    from now (UTC, to the second). Otherwise an ISO date or datetime: a date is midnight, a
    naive time is UTC, and a trailing 'Z' is accepted on Python 3.10. Raises TableQueryError.
    """
    if not isinstance(value, str) or not value.strip():
        raise TableQueryError(f"{SINCE_HINT}; got {value!r}")
    m = _RELATIVE.match(value)
    if m:
        unit, too_far = m.group(2).lower(), f"since {value!r} is too far back; {SINCE_HINT}"
        try:
            n = int(m.group(1))   # ValueError past Python's int-string digit limit
        except ValueError as e:
            raise TableQueryError(too_far) from e
        if n < 1:
            raise TableQueryError(f"{SINCE_HINT}; got {value!r} (N must be at least 1)")
        now = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
        try:
            if unit in "dw":
                dt = now - timedelta(days=n * (7 if unit == "w" else 1))
            else:
                dt = _months_back(now, n * (12 if unit == "y" else 1))
        except (ValueError, OverflowError) as e:
            raise TableQueryError(too_far) from e
    else:
        text = value.strip()
        if text[-1] in "Zz":
            text = text[:-1] + "+00:00"
        try:
            dt = datetime.fromisoformat(text)
        except ValueError as e:
            raise TableQueryError(f"{SINCE_HINT}; got {value!r}") from e
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
    try:
        dt = dt.astimezone(timezone.utc)   # 0001-01-01T00:00+01:00 falls before year 1
    except OverflowError as e:
        raise TableQueryError(f"since {value!r} is out of range in UTC; {SINCE_HINT}") from e
    return dt.strftime("%Y-%m-%dT%H:%M:%S+00:00")


# ----- view definitions ----------------------------------------------------------------
# Title / channel precedence matches PersistentCache.transcript_manifest_rows: the latest
# watch event, then imported playlists (first row), then the 7-day playlist cache without
# its 'Untitled' / 'Unknown' placeholders.

def _title(vid: str, w_first: str = "") -> str:
    return f"""COALESCE({w_first}
           (SELECT w.title FROM watch_events w
            WHERE w.video_id = {vid} AND w.is_ad = 0 AND NULLIF(w.title, '') IS NOT NULL
            ORDER BY w.watched_at DESC LIMIT 1),
           (SELECT vv.title FROM virtual_videos vv
            WHERE vv.video_id = {vid} AND NULLIF(vv.title, '') IS NOT NULL
            ORDER BY vv.id LIMIT 1),
           (SELECT v.title FROM videos v
            WHERE v.id = {vid} AND NULLIF(v.title, '') IS NOT NULL AND v.title != 'Untitled'
            ORDER BY v.playlist_item_id LIMIT 1))"""


def _channel(vid: str, w_first: str = "") -> str:
    return f"""COALESCE({w_first}
           (SELECT w.channel_title FROM watch_events w
            WHERE w.video_id = {vid} AND w.is_ad = 0
              AND NULLIF(w.channel_title, '') IS NOT NULL
            ORDER BY w.watched_at DESC LIMIT 1),
           (SELECT vv.channel_title FROM virtual_videos vv
            WHERE vv.video_id = {vid} AND NULLIF(vv.channel_title, '') IS NOT NULL
            ORDER BY vv.id LIMIT 1),
           (SELECT v.channel_title FROM videos v
            WHERE v.id = {vid} AND NULLIF(v.channel_title, '') IS NOT NULL
              AND v.channel_title != 'Unknown'
            ORDER BY v.playlist_item_id LIMIT 1))"""


def _first_nonempty(col: str, vid: str) -> str:
    """virtual_videos.<col> (first row), then videos.<col>."""
    return f"""COALESCE(
           (SELECT vv.{col} FROM virtual_videos vv
            WHERE vv.video_id = {vid} AND NULLIF(vv.{col}, '') IS NOT NULL
            ORDER BY vv.id LIMIT 1),
           (SELECT v.{col} FROM videos v
            WHERE v.id = {vid} AND NULLIF(v.{col}, '') IS NOT NULL
            ORDER BY v.playlist_item_id LIMIT 1))"""


def _transcript_status(vid: str) -> str:
    return (f"COALESCE((SELECT t.fetch_status FROM video_transcripts t "
            f"WHERE t.video_id = {vid}), 'NOT_FETCHED')")


def _transcript(vid: str) -> str:
    # json_valid first: json_each on '' or broken JSON raises and would fail the whole
    # query. Only object segments are read (json_extract on a bare string raises too).
    return f"""(SELECT CASE WHEN json_valid(t.transcript_json) THEN
               (SELECT group_concat(json_extract(j.value, '$.text'), ' ')
                FROM json_each(t.transcript_json, '$.segments') j
                WHERE j.type = 'object') END
            FROM video_transcripts t
            WHERE t.video_id = {vid} AND t.fetch_status = 'SUCCESS')"""


_URL = "'https://www.youtube.com/watch?v=' || "
_WATCHES = "FROM watch_events w WHERE w.video_id = ids.video_id AND w.is_ad = 0"

VIEW_DDL: Dict[str, str] = {
    "view_videos": f"""CREATE VIEW view_videos AS
WITH ids AS (SELECT video_id FROM watch_events WHERE is_ad = 0
             UNION SELECT video_id FROM virtual_videos)
SELECT ids.video_id AS video_id,
       {_title('ids.video_id')} AS title,
       {_channel('ids.video_id')} AS channel,
       (SELECT w.channel_id {_WATCHES} AND w.channel_id IS NOT NULL
        ORDER BY w.watched_at DESC LIMIT 1) AS channel_id,
       {_URL}ids.video_id AS url,
       (SELECT MIN(w.watched_at) {_WATCHES}) AS first_watched,
       (SELECT MAX(w.watched_at) {_WATCHES}) AS last_watched,
       (SELECT COUNT(*) {_WATCHES}) AS watch_count,
       (SELECT group_concat(title, '; ') FROM (
            SELECT DISTINCT vp.title AS title FROM virtual_videos vv
            JOIN virtual_playlists vp ON vp.id = vv.playlist_id
            WHERE vv.video_id = ids.video_id AND vp.is_active = 1
            ORDER BY vp.title)) AS playlists,
       {_transcript_status('ids.video_id')} AS transcript_status,
       {_first_nonempty('duration', 'ids.video_id')} AS duration,
       {_first_nonempty('description', 'ids.video_id')} AS description,
       (SELECT t.language FROM video_transcripts t
        WHERE t.video_id = ids.video_id AND t.fetch_status = 'SUCCESS') AS transcript_language,
       {_transcript('ids.video_id')} AS transcript
FROM ids""",
    "view_watches": f"""CREATE VIEW view_watches AS
SELECT w0.watched_at AS watched_at,
       w0.video_id AS video_id,
       {_title('w0.video_id', "NULLIF(w0.title, ''),")} AS title,
       {_channel('w0.video_id', "NULLIF(w0.channel_title, ''),")} AS channel,
       w0.channel_id AS channel_id,
       {_URL}w0.video_id AS url,
       {_transcript_status('w0.video_id')} AS transcript_status,
       {_first_nonempty('duration', 'w0.video_id')} AS duration,
       {_transcript('w0.video_id')} AS transcript
FROM watch_events w0
WHERE w0.is_ad = 0""",
    "view_channels": """CREATE VIEW view_channels AS
SELECT channel,
       MAX(channel_id) AS channel_id,
       CASE WHEN MAX(channel_id) IS NOT NULL
            THEN 'https://www.youtube.com/channel/' || MAX(channel_id) END AS url,
       COUNT(*) AS video_count,
       SUM(watch_count) AS watch_count,
       MIN(first_watched) AS first_watched,
       MAX(last_watched) AS last_watched,
       SUM(transcript_status = 'SUCCESS') AS transcript_count
FROM view_videos
GROUP BY channel""",
}
# Creation order (view_channels reads view_videos); dropped in reverse.
VIEW_NAMES: Tuple[str, ...] = tuple(VIEW_DDL)

# table name -> (view, default columns, default ORDER BY)
TABLES: Dict[str, Tuple[str, Tuple[str, ...], str]] = {
    "videos": ("view_videos",
               ("video_id", "title", "channel", "url", "first_watched", "last_watched",
                "watch_count", "playlists", "transcript_status"),
               '"last_watched" DESC, "video_id"'),
    "watches": ("view_watches",
                ("watched_at", "video_id", "title", "channel", "url", "transcript_status"),
                '"watched_at" DESC, "video_id"'),
    "channels": ("view_channels",
                 ("channel", "channel_id", "url", "video_count", "watch_count",
                  "first_watched", "last_watched", "transcript_count"),
                 '"watch_count" DESC, "channel"'),
}


def _stored_sql(conn: sqlite3.Connection) -> Dict[str, Optional[str]]:
    placeholders = ",".join("?" * len(VIEW_NAMES))
    return dict(conn.execute(
        f"SELECT name, sql FROM sqlite_master WHERE type = 'view' AND name IN ({placeholders})",
        VIEW_NAMES).fetchall())


def drop_views(conn: sqlite3.Connection) -> None:
    """Drop the managed views. Called before migrations run, since SQLite refuses to drop a
    column or rebuild a table that a view reads; ensure_views recreates them afterwards."""
    for name in reversed(VIEW_NAMES):
        conn.execute(f'DROP VIEW IF EXISTS "{name}"')


def ensure_views(conn: sqlite3.Connection) -> None:
    """Create or replace the managed views whose stored SQL differs from VIEW_DDL.

    Writes nothing when every view is current. Otherwise rebuilds all of them inside
    BEGIN IMMEDIATE, re-reading sqlite_master under the lock, so two processes starting a
    new build together do not race between DROP and CREATE.
    """
    if _stored_sql(conn) == VIEW_DDL:
        return
    if conn.in_transaction:
        conn.commit()
    conn.execute("BEGIN IMMEDIATE")
    try:
        if _stored_sql(conn) != VIEW_DDL:
            drop_views(conn)
            for name in VIEW_NAMES:
                conn.execute(VIEW_DDL[name])
        conn.execute("COMMIT")
    except BaseException:
        conn.execute("ROLLBACK")
        raise


# ----- --where guard -------------------------------------------------------------------

_QUOTES = {"'": "'", '"': '"', "`": "`", "[": "]"}
_FORBIDDEN_WORDS = re.compile(r"\b(SELECT|VALUES|WITH)\b", re.IGNORECASE)
# `x IN tbl` / `x IN tvf(...)` is a subquery with no SELECT; only `IN (list)` is allowed.
_IN_NAME = re.compile(r"\bIN\b(?!\s*\()", re.IGNORECASE)
# Largest string or blob the guarded connection may build or read (SQLITE_LIMIT_LENGTH),
# so an expression like randomblob(10**9) fails at once instead of allocating it.
MAX_VALUE_BYTES = 10_000_000


def check_where(fragment: str) -> None:
    """Layer 1: reject a --where that could be more than an expression over the view.

    The fragment is placed in `WHERE (<fragment>)`. Outside quoted strings / identifiers it
    may not hold ';', a comment, a ')' that closes the wrapper, unbalanced parens or quotes,
    or the words SELECT / VALUES / WITH, or IN followed by anything but '(' (so no
    subquery, CTE or UNION breakout, and no `x IN table` read of a base table).
    """
    bare: List[str] = []
    depth = 0
    i, n = 0, len(fragment)
    while i < n:
        ch = fragment[i]
        if ch in _QUOTES:
            close = _QUOTES[ch]
            j = i + 1
            while True:
                j = fragment.find(close, j)
                if j == -1:
                    raise TableQueryError(f"--where has an unclosed {ch}")
                if close != "]" and fragment[j + 1:j + 2] == close:  # doubled quote = escape
                    j += 2
                    continue
                break
            bare.append(" ")
            i = j + 1
            continue
        if ch == ";":
            raise TableQueryError("--where may not contain ';'")
        if fragment.startswith("--", i) or fragment.startswith("/*", i):
            raise TableQueryError("--where may not contain a comment")
        if ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
            if depth < 0:
                raise TableQueryError("--where has an unmatched ')'")
        bare.append(ch)
        i += 1
    if depth:
        raise TableQueryError("--where has an unclosed '('")
    m = _FORBIDDEN_WORDS.search("".join(bare))
    if m:
        raise TableQueryError(
            f"--where may not use {m.group(1).upper()}: it filters on this table's columns "
            "only (no subqueries)")
    if _IN_NAME.search("".join(bare)):
        raise TableQueryError(
            "--where may use IN only with a parenthesised list, e.g. x IN ('a', 'b') "
            "(IN <table> is a subquery)")


def _allowed_reads(conn: sqlite3.Connection) -> set:
    """(table, column) pairs SQLite reads to evaluate every view, recorded at prepare time."""
    reads = set()

    def record(action, arg1, arg2, _db, _source):
        if action == sqlite3.SQLITE_READ:
            reads.add((arg1, arg2))
        return sqlite3.SQLITE_OK

    conn.set_authorizer(record)
    try:
        for name in VIEW_NAMES:
            conn.execute(f'SELECT * FROM "{name}" LIMIT 0').fetchall()
    finally:
        conn.set_authorizer(None)
    return reads


def open_guarded(db_path: Path) -> sqlite3.Connection:
    """Layer 2: a read-only connection that may only read what the views read.

    query_only refuses writes; the authorizer allows SELECT, reads of the recorded
    (table, column) pairs and any function but load_extension, and denies everything else
    (PRAGMA, ATTACH, DDL, transactions, recursive CTEs). No string or blob may exceed
    MAX_VALUE_BYTES; Connection.setlimit needs Python 3.11+, so on 3.10 that cap is absent
    and only the deadline (MCP) bounds an expression.
    """
    conn = sqlite3.connect(db_path)
    if hasattr(conn, "setlimit"):
        conn.setlimit(sqlite3.SQLITE_LIMIT_LENGTH, MAX_VALUE_BYTES)
    conn.execute("PRAGMA busy_timeout = 5000")
    conn.execute("PRAGMA query_only = ON")
    allowed = _allowed_reads(conn)

    def guard(action, arg1, arg2, _db, _source):
        if action == sqlite3.SQLITE_SELECT:
            return sqlite3.SQLITE_OK
        # An empty column name means rows are counted with no column read (COUNT(*) on a
        # view's CTE reports it), which reveals no cell.
        if action == sqlite3.SQLITE_READ and (arg2 == "" or (arg1, arg2) in allowed):
            return sqlite3.SQLITE_OK
        if action == sqlite3.SQLITE_FUNCTION and (arg2 or "").lower() != "load_extension":
            return sqlite3.SQLITE_OK
        return sqlite3.SQLITE_DENY

    conn.set_authorizer(guard)
    return conn


# ----- query ---------------------------------------------------------------------------

@dataclass
class TableResult:
    columns: List[str]
    rows: List[Tuple[Any, ...]]
    watch_event_count: int   # non-ad watch_events rows; 0 means WATCH_EVENTS_EMPTY applies


def _view_columns(conn: sqlite3.Connection, view: str) -> List[str]:
    return [r[1] for r in conn.execute(f'PRAGMA table_info("{view}")').fetchall()]


def _pick_columns(spec: Optional[Sequence[str]], defaults: Sequence[str],
                  available: List[str]) -> List[str]:
    if not spec:
        return list(defaults)
    names = [c.strip() for c in spec]
    if any(not c or c == "+" for c in names):
        raise TableQueryError("--columns has an empty name")
    plus = [c.startswith("+") for c in names]
    if any(plus) and not all(plus):
        raise TableQueryError(
            "--columns mixes '+col' and 'col': use all '+' to add to the default columns, "
            "or none to list exactly the columns wanted")
    names = [c.lstrip("+") for c in names]
    unknown = [c for c in names if c not in available]
    if unknown:
        raise TableQueryError(
            f"unknown column {', '.join(unknown)}; available: {', '.join(available)}")
    picked = list(defaults) + names if all(plus) else names
    return list(dict.fromkeys(picked))   # a repeated name is shown once


def _order_by(sort: str, available: List[str]) -> str:
    terms = []
    for term in sort.split(","):
        parts = term.split()
        if not parts or len(parts) > 2 or (
                len(parts) == 2 and parts[1].lower() not in ("asc", "desc")):
            raise TableQueryError(
                f"bad sort term {term.strip()!r}: use 'column [asc|desc]', comma-separated")
        if parts[0] not in available:
            raise TableQueryError(
                f"unknown sort column {parts[0]}; available: {', '.join(available)}")
        terms.append(f'"{parts[0]}"' + (f" {parts[1].upper()}" if len(parts) == 2 else ""))
    return ", ".join(terms)


def query_table(db_path: Path, table: str, columns: Optional[Sequence[str]] = None,
                where: Optional[str] = None, sort: Optional[str] = None,
                limit: Optional[int] = None,
                deadline_s: Optional[float] = None) -> TableResult:
    """Rows of one table. Raises TableQueryError for anything the caller should fix."""
    if table not in TABLES:
        raise TableQueryError(f"unknown table {table!r}; available: {', '.join(TABLES)}")
    view, defaults, default_order = TABLES[table]
    if where is not None:
        if not where.strip():
            raise TableQueryError("--where is empty")
        check_where(where)
    if limit is not None and limit < 1:
        raise TableQueryError(f"limit must be at least 1, got {limit}")

    conn = sqlite3.connect(db_path)
    try:
        conn.execute("PRAGMA busy_timeout = 5000")
        available = _view_columns(conn, view)
        if not available:
            raise RuntimeError(f"{view} is missing from {db_path}; open the cache to create it")
        picked = _pick_columns(columns, defaults, available)
        order = _order_by(sort, available) if sort else default_order
        watch_count = conn.execute(
            "SELECT COUNT(*) FROM watch_events WHERE is_ad = 0").fetchone()[0]
    finally:
        conn.close()

    sql = (f'SELECT {", ".join(chr(34) + c + chr(34) for c in picked)} FROM "{view}"'
           + (f" WHERE ({where})" if where is not None else "")
           + f" ORDER BY {order} LIMIT ?")
    conn = open_guarded(db_path)
    try:
        if deadline_s is not None:
            start = time.monotonic()
            conn.set_progress_handler(lambda: time.monotonic() - start > deadline_s, 1000)
        try:
            rows = conn.execute(sql, (-1 if limit is None else limit,)).fetchall()
        except sqlite3.Error as e:
            if deadline_s is not None and "interrupt" in str(e).lower():
                raise TableQueryError(
                    f"query ran longer than {deadline_s:g}s and was stopped") from e
            if where is None:
                raise
            raise TableQueryError(f"--where {where!r} failed: {e}") from e
    finally:
        conn.close()
    return TableResult(picked, rows, watch_count)


# ----- output --------------------------------------------------------------------------

OUTPUT_SUFFIXES = (".csv", ".tsv", ".jsonl", ".parquet")
PARQUET_HINT = "writing .parquet needs pyarrow: pip install 'yanger[parquet]'"


def check_output(path: Path) -> None:
    """Before querying: the suffix is supported, and pyarrow imports for .parquet.

    Raises TableQueryError for a suffix, ImportError (message PARQUET_HINT) for pyarrow.
    """
    suffix = path.suffix.lower()
    if suffix not in OUTPUT_SUFFIXES:
        raise TableQueryError(
            f"unsupported output suffix {path.suffix or '(none)'!r}; "
            f"use one of {', '.join(OUTPUT_SUFFIXES)}")
    if suffix == ".parquet":
        try:
            import pyarrow  # noqa: F401
            import pyarrow.parquet  # noqa: F401
        except ImportError as e:
            raise ImportError(PARQUET_HINT) from e


def write_delimited(stream, result: TableResult, delimiter: str) -> None:
    """CSV / TSV with a header row; None is written as ''. Cells holding the delimiter, a
    quote or a newline are quoted, so csv.reader round-trips them."""
    writer = csv.writer(stream, delimiter=delimiter, lineterminator="\n")
    writer.writerow(result.columns)
    for row in result.rows:
        writer.writerow(["" if v is None else v for v in row])


def write_file(path: Path, result: TableResult) -> int:
    """Write result to path in the format its suffix names (check_output first)."""
    suffix = path.suffix.lower()
    if suffix in (".csv", ".tsv"):
        with open(path, "w", newline="", encoding="utf-8") as f:
            write_delimited(f, result, "," if suffix == ".csv" else "\t")
    elif suffix == ".jsonl":
        with open(path, "w", encoding="utf-8") as f:
            for row in result.rows:
                f.write(json.dumps(dict(zip(result.columns, row)), ensure_ascii=False) + "\n")
    elif suffix == ".parquet":
        import pyarrow as pa
        import pyarrow.parquet as pq
        # Column-wise, so a 0-row result still carries the column names.
        data = {c: [row[i] for row in result.rows] for i, c in enumerate(result.columns)}
        pq.write_table(pa.table(data), path)
    else:
        raise TableQueryError(f"unsupported output suffix {path.suffix!r}")
    return len(result.rows)


def stdout_is_tty() -> bool:
    return sys.stdout.isatty()


def print_rich(result: TableResult) -> None:
    """A rich table on stdout. Cells are Text, never markup, so '[bold]' in a title prints
    as written; None prints blank."""
    from rich.console import Console
    from rich.table import Table
    from rich.text import Text

    t = Table(*result.columns)
    for row in result.rows:
        t.add_row(*[Text("" if v is None else str(v)) for v in row])
    Console().print(t)
