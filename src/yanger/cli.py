"""Command-line interface for YouTube Ranger.

Main entry point for the application.
"""
# Created: 2025-08-03

import re
import sys
import json
import time
import shutil
import signal
import sqlite3
import logging
import subprocess
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import List, Optional

import click
from rich.console import Console
from rich.logging import RichHandler

from . import __version__
from .auth import YouTubeAuth, resolve_token_file, config_dir
from .api_client import YouTubeAPIClient
from .cache import PersistentCache, default_cache_dir
from .config import paths
from .takeout import TakeoutParser
from .export import PlaylistExporter
from . import table_views as tv


console = Console()


def setup_logging(verbose: bool = False) -> None:
    """Configure logging with rich handler."""
    level = logging.DEBUG if verbose else logging.INFO
    
    logging.basicConfig(
        level=level,
        format="%(message)s",
        datefmt="[%X]",
        handlers=[RichHandler(console=console, rich_tracebacks=True)]
    )


@click.group(invoke_without_command=True)
@click.option('--version', is_flag=True, help='Show version and exit')
@click.option('-v', '--verbose', is_flag=True, help='Enable verbose logging')
@click.option('--config-dir', type=click.Path(), 
              default=None, help='Configuration directory')
@click.pass_context
def cli(ctx: click.Context, version: bool, verbose: bool, config_dir: Optional[str]):
    """YouTube Ranger - Terminal-based YouTube playlist manager.
    
    Navigate and manage YouTube playlists with vim-like keybindings.
    """
    if version:
        click.echo(f"YouTube Ranger v{__version__}")
        sys.exit(0)
    
    # Setup logging
    setup_logging(verbose)

    # Persist top-level flags so subcommands can read them (ctx.obj was only created
    # when --config-dir was passed, so `run`'s `ctx.obj.get('verbose')` was always
    # falsy — a dead flag). Always ensure the object and store verbose.
    ctx.ensure_object(dict)
    ctx.obj['verbose'] = verbose
    if config_dir:
        ctx.obj['config_dir'] = Path(config_dir)
    
    # If no subcommand, run the main TUI. Pass explicit defaults: ctx.invoke() fills params we
    # DON'T pass with Click's Sentinel.UNSET (not the options' real defaults), which reached the
    # app as log_file=Sentinel (the "Failed to initialize command logger … not 'Sentinel'"
    # warning) and no_cache=Sentinel (truthy -> use_cache=False, silently disabling the cache).
    if ctx.invoked_subcommand is None:
        ctx.invoke(run, no_cache=False, log=None, log_level='INFO')


@cli.command()
@click.option('--no-cache', is_flag=True, help='Disable offline cache')
@click.option('--log', type=click.Path(), help='Log keyboard commands and actions to file')
@click.option('--log-level', type=click.Choice(['DEBUG', 'INFO', 'WARNING', 'ERROR'], case_sensitive=False),
              default='INFO', help='Log level for command logging')
@click.pass_context
def run(ctx: click.Context, no_cache: bool, log: Optional[str], log_level: str):
    """Run the YouTube Ranger TUI application."""
    try:
        # Import here to avoid circular imports and defer heavy imports
        from .app import YouTubeRangerApp
        
        # Get config directory from context
        config_dir = ctx.obj.get('config_dir') if ctx.obj else None
        
        # Create and run the app
        app = YouTubeRangerApp(
            config_dir=config_dir,
            use_cache=not no_cache,
            log_file=log,
            log_level=log_level
        )
        app.run()
        
    except ImportError as e:
        console.print(f"[red]Error:[/red] Missing dependencies: {e}")
        console.print("Please install all requirements: pip install -e .")
        sys.exit(1)
    except Exception as e:
        console.print(f"[red]Error:[/red] {e}")
        if ctx.obj and ctx.obj.get('verbose'):
            console.print_exception()
        sys.exit(1)


@cli.command()
@click.option('--client-secrets', type=click.Path(),
              default=None,
              help='Path to OAuth2 client secrets file (default: client_secret.json in '
                   '~/.config/yanger, or $XDG_CONFIG_HOME/yanger if set)')
@click.option('--token-file', type=click.Path(),
              default=None,
              help='Path to store authentication token (default: token.json in '
                   '~/.config/yanger, or $XDG_CONFIG_HOME/yanger if set)')
def auth(client_secrets: str, token_file: str):
    """Setup or test YouTube API authentication."""
    console.print("[yellow]YouTube API Authentication Setup[/yellow]\n")

    # Always WRITE the token to the canonical, cwd-independent location so the
    # MCP server (which may run from any directory) can find it. Reads elsewhere
    # still fall back to a legacy ./token.json for existing setups.
    if not token_file:
        token_file = str(config_dir() / "token.json")

    try:
        # Create auth handler (client_secrets=None resolves via the shared helper)
        auth_handler = YouTubeAuth(
            client_secrets_file=client_secrets,
            token_file=token_file
        )
        
        # Perform authentication
        console.print("Starting authentication flow...")
        auth_handler.authenticate()
        
        # Test the authentication
        console.print("\nTesting authentication...")
        if auth_handler.test_authentication():
            console.print("\n[green]✓[/green] Authentication successful!")
            # Report the RESOLVED path (the same one `yanger mcp` reads), not the
            # raw option value, so the documented auth->mcp flow is unambiguous.
            console.print(f"Token saved to: {auth_handler.token_file}")
            console.print("\nYou're ready to use YouTube Ranger!")
        else:
            console.print("\n[red]✗[/red] Authentication test failed.")
            sys.exit(1)
            
    except FileNotFoundError as e:
        console.print(f"\n[red]Error:[/red] {e}")
        console.print("\nTo get OAuth2 credentials:")
        console.print("1. Go to https://console.cloud.google.com/")
        console.print("2. Create a project and enable YouTube Data API v3")
        console.print("3. Create OAuth 2.0 credentials (Desktop type)")
        from rich.markup import escape
        console.print("4. Download and save as: "
                      f"{escape(str(config_dir() / 'client_secret.json'))}")
        console.print("   (a ./config/client_secret.json in the repo also works)")
        sys.exit(1)
    except Exception as e:
        console.print(f"\n[red]Error:[/red] {e}")
        console.print_exception()
        sys.exit(1)


@cli.command()
@click.option('--reset-token', is_flag=True, help='Remove stored authentication')
@click.option('--reset-cache', is_flag=True, help='Clear offline cache')
@click.option('--reset-config', is_flag=True, help='Reset to default configuration')
@click.option('-y', '--yes', is_flag=True, help='Skip confirmation prompts (for scripting)')
def reset(reset_token: bool, reset_cache: bool, reset_config: bool, yes: bool):
    """Reset various application data.

    Targets the REAL paths yanger uses, all resolved by config.paths: the token via the
    shared resolver, the cache directory default_cache_dir() resolves ($YANGER_CACHE_DIR,
    else config.yaml's cache.directory, else $XDG_CACHE_HOME/yanger or ~/.cache/yanger), and
    config.yaml in the config folder ($XDG_CONFIG_HOME/yanger or ~/.config/yanger). A legacy
    folder still in use is logged as a note. Each destructive action prompts for confirmation
    unless --yes is given. The cache reset deletes only cache.db and its -wal/-shm/-journal
    files, never the folder's other contents, since cache.directory can name a shared folder.
    """
    if not any([reset_token, reset_cache, reset_config]):
        console.print("Nothing to reset. Use --help to see options.")
        return
    # With both an XDG and a legacy folder in use, deleting the XDG markers hands resolution
    # back to the legacy folder and its stale files: compare before and after, and say so.
    roots_before = {"cache": default_cache_dir(), "config": config_dir()}

    if reset_token:
        # Use the shared resolver so we remove the token that auth/mcp actually use.
        token_file = resolve_token_file()
        if token_file.exists():
            if yes or click.confirm(f"Remove authentication token ({token_file})?"):
                token_file.unlink()
                console.print(f"[green]✓[/green] Removed authentication token ({token_file})")
        else:
            console.print(f"No token file found ({token_file})")

    if reset_cache:
        # default_cache_dir() is the same resolver PersistentCache uses, so this can
        # never target a stale path (previously removed a nonexistent ./.yanger_cache).
        cache_dir = default_cache_dir()
        # cache.directory can name a shared folder, and cache.db there proves nothing about
        # the rest of it: delete only the files yanger writes, never the folder's contents.
        from rich.markup import escape
        db_files = [cache_dir / f"cache.db{suffix}" for suffix in ("", "-wal", "-shm", "-journal")]
        if not (cache_dir / "cache.db").exists():
            console.print(f"No cache directory found ({escape(str(cache_dir))})" if not cache_dir.exists()
                          else f"No cache.db in {escape(str(cache_dir))}; nothing to delete")
        elif yes or click.confirm(f"Delete offline cache ({cache_dir / 'cache.db'})? "
                                  "This cannot be undone."):
            for path in db_files:
                path.unlink(missing_ok=True)
            others = sorted(p.name for p in cache_dir.iterdir())
            if others:
                console.print(f"[green]✓[/green] Deleted the cache in {escape(str(cache_dir))}; "
                              f"left {len(others)} other entr{'y' if len(others) == 1 else 'ies'} "
                              f"there, not yanger's cache: {escape(', '.join(others[:5]))}"
                              f"{', ...' if len(others) > 5 else ''}")
            else:
                cache_dir.rmdir()
                console.print(f"[green]✓[/green] Cleared cache directory ({escape(str(cache_dir))})")

    if reset_config:
        # The real user config is config.yaml in paths.config_dir() (settings.py), not the
        # repo-relative config/*.yaml the old code targeted.
        config_file = config_dir() / "config.yaml"
        if config_file.exists():
            if yes or click.confirm(f"Remove user config ({config_file})?"):
                config_file.unlink()
                console.print(f"[green]✓[/green] Removed {config_file}")
        else:
            console.print(f"No user config found ({config_file})")

    from rich.markup import escape
    roots_after = {"cache": default_cache_dir(), "config": config_dir()}
    for kind, before in roots_before.items():
        if roots_after[kind] != before:
            console.print(f"[yellow]Warning:[/yellow] yanger now reads its {kind} from "
                          f"{escape(str(roots_after[kind]))}, not {escape(str(before))}")


@cli.command()
def quota():
    """Check current API quota usage."""
    try:
        # Setup authentication
        auth_handler = YouTubeAuth()
        auth_handler.authenticate()
        
        # Create API client (share the cross-process quota counter via the cache)
        client = YouTubeAPIClient(auth_handler, quota_store=PersistentCache())

        # Get channel info to test and use 1 quota unit
        client._track_quota('playlists.list')
        
        # Display quota info
        console.print("[yellow]YouTube API Quota Status[/yellow]\n")
        console.print(f"Daily limit: {client.daily_quota:,} units")
        console.print(f"Used today: {client.quota_used:,} units")
        console.print(f"Remaining: {client.get_quota_remaining():,} units")
        console.print(f"Percentage: {(client.quota_used / client.daily_quota * 100):.1f}%")
        
        console.print("\n[dim]Operation costs:[/dim]")
        console.print("• List operations: 1 unit")
        console.print("• Write operations: 50 units")
        console.print("• Move video: 100 units (add + remove)")
        
    except Exception as e:
        console.print(f"[red]Error:[/red] {e}")
        sys.exit(1)


def main():
    """Main entry point."""
    try:
        cli()
    except KeyboardInterrupt:
        console.print("\n[yellow]Interrupted by user[/yellow]")
        sys.exit(0)
    except Exception as e:
        console.print(f"\n[red]Unexpected error:[/red] {e}")
        console.print_exception()
        sys.exit(1)


@cli.command()
@click.argument('paths', nargs=-1, required=False, type=click.Path(exists=True))
@click.option('--merge/--replace', default=True, help='Merge with existing virtual playlists')
@click.option('-v', '--verbose', is_flag=True, help='Show detailed progress')
@click.pass_context
def takeout(ctx, paths, merge, verbose):
    """Import YouTube data from Google Takeout.

    Accepts multiple paths (zip files or directories). With no paths given,
    offers to fetch a fresh export through your browser via `yanger sync`.
    Creates virtual playlists for Watch Later and History.

    Examples:
        yanger takeout ~/Downloads/takeout.zip
        yanger takeout Takeout-1/ Takeout-2/ --merge
        yanger takeout                       # no file → guided download
    """
    if verbose:
        setup_logging(verbose=True)

    console.print("[bold cyan]YouTube Takeout Importer[/bold cyan]")

    # No artifacts provided → hand off to the guided browser download flow so the
    # user never hits a bare "Missing argument" error and a dead end.
    if not paths:
        console.print("No takeout files provided.\n")
        if click.confirm(
            "Fetch a fresh export now through your browser (yanger sync)?",
            default=True,
        ):
            ctx.invoke(sync, merge=merge, verbose=verbose)
        else:
            console.print("\nProvide a Takeout zip or folder, e.g.:")
            console.print("  [dim]yanger takeout ~/Downloads/takeout.zip[/dim]")
            console.print("Or run [dim]yanger sync[/dim] to download one interactively.")
        return

    console.print(f"Processing {len(paths)} takeout file(s)...\n")
    console.print(f"Mode: {'Merge with existing' if merge else 'Replace existing'}")
    
    # Initialize parser and cache
    parser = TakeoutParser()
    cache = PersistentCache()
    
    # Process all takeout paths
    all_playlists = parser.process_multiple(list(paths))

    # unrecognized_row = watch links outside any record the parser knows (layout drift):
    # History is not fully read, so the run fails after importing what it could.
    history_unread = parser.history_skipped['unrecognized_row']
    if parser.history_skipped:
        color = 'red' if history_unread > 0 else 'yellow'
        kinds = ", ".join(f"{k}={n}" for k, n in sorted(parser.history_skipped.items()))
        console.print(f"[{color}]  History rows skipped: {kinds}[/{color}]")

    if not all_playlists:
        console.print("[red]No YouTube data found in the provided takeout files.[/red]")
        sys.exit(1)
    
    # Import into database
    imported_count = 0
    updated_count = 0
    total_videos = 0
    
    with console.status("[bold green]Importing playlists...") as status:
        for name, playlist in all_playlists.items():
            # Prepare video data
            videos = [
                {
                    'video_id': v.video_id,
                    'title': v.title,
                    'channel': v.channel,
                    'added_at': v.added_at.isoformat() if v.added_at else None
                }
                for v in playlist.videos
            ]
            
            # Determine description based on source
            if playlist.source == 'watch_later':
                description = f"Watch Later playlist imported from Google Takeout ({len(videos)} videos)"
            elif playlist.source == 'history':
                description = f"Watch History imported from Google Takeout ({len(videos)} videos)"
            else:
                description = f"Playlist imported from Google Takeout ({len(videos)} videos)"
            
            # Check if playlist already exists
            existing = cache.get_virtual_playlist_by_name(name)
            
            # Import or update database
            try:
                if existing and merge:
                    # Merge mode: update existing playlist with new videos
                    playlist_id = cache.update_or_create_virtual_playlist(
                        name=name,
                        videos=videos,
                        source='takeout',
                        description=description,
                        merge=True,
                        newest_first=(playlist.source == 'history'),
                    )
                    updated_count += 1
                    total_videos += len(videos)
                    status.update(f"Updated {updated_count} playlists, imported {imported_count} new...")
                    
                    if verbose:
                        console.print(f"  ⟳ {name}: merged {len(videos)} videos")
                        
                elif existing and not merge:
                    # Replace mode: delete old and create new
                    cache.delete_virtual_playlist(existing['id'])
                    playlist_id = cache.import_virtual_playlist(
                        name=name,
                        videos=videos,
                        source='takeout',
                        description=description
                    )
                    updated_count += 1
                    total_videos += len(videos)
                    status.update(f"Replaced {updated_count} playlists, imported {imported_count} new...")
                    
                    if verbose:
                        console.print(f"  ↻ {name}: replaced with {len(videos)} videos")
                        
                else:
                    # New playlist
                    playlist_id = cache.import_virtual_playlist(
                        name=name,
                        videos=videos,
                        source='takeout',
                        description=description
                    )
                    imported_count += 1
                    total_videos += len(videos)
                    
                    status.update(f"Imported {imported_count} playlists, {total_videos} videos...")
                    
                    if verbose:
                        console.print(f"  ✓ {name}: {len(videos)} videos")

                # Roadmap 4.1: every History watch is also a watch_events row, kept apart
                # from the virtual playlist (--replace never deletes events).
                if playlist.watches:
                    # Dedupe key: watched-at truncated to seconds, so the HTML export
                    # (seconds) and the JSON export (millis) store one row per watch.
                    # ASSUMPTION, unchecked: Google truncates the JSON millis to get the
                    # HTML seconds; if it rounds, an HTML import plus a JSON import of the
                    # same history would duplicate about half of the events.
                    stored = cache.add_watch_events([
                        {
                            'video_id': w.video_id,
                            'watched_at': (w.added_at.replace(microsecond=0).isoformat()
                                           if w.added_at else None),
                            'title': w.title,
                            'channel_title': w.channel,
                            'channel_id': w.channel_id,
                            'is_ad': w.is_ad,
                            'is_music': w.is_music,
                        }
                        for w in playlist.watches
                    ])
                    console.print(f"  Watch events: {stored['new']} new, "
                                  f"{stored['existing']} already stored")
                    if stored['duplicate_in_batch']:
                        console.print(f"[yellow]  {stored['duplicate_in_batch']} repeated "
                                      f"(same video, same second) merged into one event[/yellow]")
                    if stored['no_watched_at']:
                        console.print(f"[yellow]  {stored['no_watched_at']} watches without a "
                                      f"parseable time (not stored as events)[/yellow]")

            except Exception as e:
                console.print(f"  [red]✗ Failed to import {name}: {e}[/red]")
    
    # Show summary
    console.print("\n[bold green]Import Complete![/bold green]")
    if imported_count > 0:
        console.print(f"  New playlists imported: {imported_count}")
    if updated_count > 0:
        console.print(f"  Existing playlists {'merged' if merge else 'replaced'}: {updated_count}")
    console.print(f"  Total videos processed: {total_videos}")
    
    # Special playlist highlights
    if 'Watch Later (Imported)' in all_playlists:
        wl_count = len(all_playlists['Watch Later (Imported)'].videos)
        console.print(f"  📌 Watch Later: {wl_count} videos")
    
    if 'History (Imported)' in all_playlists:
        hist = all_playlists['History (Imported)']
        console.print(f"  📜 History: {len(hist.videos)} videos ({len(hist.watches)} watches)")
    
    console.print("\n[dim]Virtual playlists are now available in yanger.[/dim]")
    console.print("[dim]You can copy videos from these to your YouTube playlists.[/dim]")
    
    # Suggest running deduplication if needed
    if not merge:
        console.print("\n[dim]Tip: Run 'yanger dedupe-virtual' to remove any duplicate playlists.[/dim]")

    if history_unread:
        console.print(f"\n[red]Watch history only partly read: {history_unread} watch row(s) "
                      f"in an unrecognized layout (unrecognized_row).[/red]")
        sys.exit(1)


@cli.command(name='history-add')
@click.argument('videos', nargs=-1)
@click.option('--from-json', 'json_path', type=click.Path(exists=True, dir_okay=False),
              help='A youtube.com/feed/history scrape (the youtube-history-sync skill writes it)')
def history_add(videos, json_path):
    """Add watched videos to History (Imported) without a Takeout export.

    VIDEOS are ids or watch URLs, recorded as watched now. --from-json reads a scrape of
    youtube.com/feed/history, dated by its day headings. New videos go to the top of
    History; a video already there moves up if this watch is newer. No watch events are
    written (a day heading is not a watch time; see browser_history.py).

    \b
    Examples:
        yanger history-add drOg1MMECHI
        yanger history-add --from-json history-scrape.json
    """
    from .browser_history import HISTORY_PLAYLIST, scrape_to_videos
    from .models import is_valid_video_id

    if not videos and not json_path:
        raise click.UsageError("Give video ids or URLs, or --from-json.")
    rows, counts = [], {}
    if json_path:
        try:
            rows, counts = scrape_to_videos(json.loads(Path(json_path).read_text()))
        except (ValueError, KeyError, TypeError) as e:
            console.print(f"[red]Scrape not imported, nothing written: {e!r}[/red]")
            sys.exit(1)
    now = datetime.now(timezone.utc).replace(microsecond=0).isoformat()
    for arg in videos:
        match = re.search(r'(?:v=|youtu\.be/|shorts/)([A-Za-z0-9_-]{11})', arg)
        vid = match.group(1) if match else arg
        if not is_valid_video_id(vid):
            console.print(f"[red]Not a video id or watch URL: {arg}[/red]")
            sys.exit(1)
        rows.insert(0, {'video_id': vid, 'title': None, 'channel': None, 'added_at': now})

    cache = PersistentCache()
    existing = cache.get_virtual_playlist_by_name(HISTORY_PLAYLIST)
    before = ({v['video_id'] for v in cache.get_virtual_videos(existing['id'])}
              if existing else set())
    cache.update_or_create_virtual_playlist(
        name=HISTORY_PLAYLIST, videos=rows, source='browser',
        description=existing['description'] if existing else
        'Watch history added from the browser and by hand',
        merge=True, newest_first=True)
    new = len({r['video_id'] for r in rows} - before)
    console.print(f"History (Imported): {new} new, {len(rows) - new} already there "
                  f"(moved up where this watch is newer)")
    if counts.get('repeated'):
        console.print(f"  {counts['repeated']} listed again on an older day: kept the newest")
    if counts.get('shorts_skipped'):
        console.print(f"[yellow]  {counts['shorts_skipped']} Shorts on the page were not "
                      f"added[/yellow]")


# --- YouTube data sync (Puppeteer-assisted Takeout) -------------------------
# The routine lives in scripts/takeout-refresh/ (Node). It attaches to a Chrome
# the user is already logged into and drives Google Takeout — we never automate
# credentials, which keeps us on Google's sanctioned data-portability path.

SYNC_SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "takeout-refresh"


def _devtools_up(port: int) -> bool:
    """Return True if a Chrome DevTools endpoint is reachable on `port`."""
    try:
        with urllib.request.urlopen(
            f"http://127.0.0.1:{port}/json/version", timeout=2
        ) as resp:
            return resp.status == 200
    except Exception:
        return False


def _find_chrome() -> Optional[str]:
    """Locate a Chrome/Chromium binary (macOS app bundles first, then PATH)."""
    candidates = [
        "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
        "/Applications/Google Chrome Canary.app/Contents/MacOS/Google Chrome Canary",
        "/Applications/Chromium.app/Contents/MacOS/Chromium",
    ]
    for path in candidates:
        if Path(path).exists():
            return path
    for name in ("google-chrome", "google-chrome-stable", "chromium", "chromium-browser"):
        found = shutil.which(name)
        if found:
            return found
    return None


def _launch_chrome(port: int, profile_dir: Path) -> bool:
    """Launch Chrome with a debug port on a DEDICATED profile.

    Chrome 136+ ignores --remote-debugging-port on the *default* profile, so we
    point at an isolated user-data-dir (also keeps it apart from normal browsing).
    Returns True once the DevTools endpoint comes up.
    """
    chrome = _find_chrome()
    if not chrome:
        console.print("[red]Could not find Google Chrome.[/red] Start it manually with:")
        console.print(
            f"  [dim]<chrome> --remote-debugging-port={port} "
            f"--user-data-dir={profile_dir} https://takeout.google.com/[/dim]"
        )
        return False
    profile_dir.mkdir(parents=True, exist_ok=True)
    console.print(
        f"[cyan]Launching Chrome[/cyan] (debug port {port}, profile {profile_dir})"
    )
    console.print("[dim]First run: sign into Google in the new window.[/dim]")
    subprocess.Popen(
        [
            chrome,
            f"--remote-debugging-port={port}",
            f"--user-data-dir={profile_dir}",
            "--no-first-run",
            "--no-default-browser-check",
            "https://takeout.google.com/",
        ],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    for _ in range(30):
        if _devtools_up(port):
            return True
        time.sleep(1)
    return False


def _ensure_node_deps() -> bool:
    """Install the routine's npm deps on first run. Returns True when ready."""
    if not (SYNC_SCRIPT / "refresh.js").exists():
        console.print(f"[red]Sync routine not found at {SYNC_SCRIPT}[/red]")
        return False
    if (SYNC_SCRIPT / "node_modules").exists():
        return True
    if not shutil.which("npm"):
        console.print("[red]npm not found.[/red] Install Node.js to use `yanger sync`.")
        return False
    console.print("[cyan]Installing routine dependencies (first run)…[/cyan]")
    return subprocess.run(["npm", "install"], cwd=SYNC_SCRIPT).returncode == 0


def _last_json_line(text: str) -> Optional[dict]:
    """Parse the final JSON object the Node routine prints on stdout."""
    for line in reversed((text or "").strip().splitlines()):
        line = line.strip()
        if line.startswith("{") and line.endswith("}"):
            try:
                return json.loads(line)
            except json.JSONDecodeError:
                continue
    return None


def _print_finish_later(downloads: Path) -> None:
    """Explain how to finish the import from the email link.

    Google generates the export asynchronously and it routinely takes longer
    than we're willing to block the terminal — so a timeout is expected, not a
    failure. These instructions make the email link a first-class resume path.
    """
    console.print(
        "\n[bold]The export is still being generated on Google's side.[/bold] "
        "This is normal — it can take from a few minutes to several hours, so you "
        "do not need to keep this open."
    )
    console.print(
        "\nWhen the [bold]“Your Google data is ready”[/bold] email arrives "
        "(the link stays valid ~1 week):"
    )
    console.print("  1. Open it and click [bold]Download your files[/bold]; save the zip anywhere.")
    console.print("  2. Finish the import by pointing yanger at that zip:")
    console.print("       [dim]yanger takeout ~/Downloads/takeout-XXXXXXXX.zip[/dim]")
    console.print(
        f"\n[dim]Tip: if you save it into {downloads} (or click the email link in the "
        f"yanger Chrome window), `yanger sync --resume` imports it without "
        f"re-submitting an export.[/dim]"
    )


# Takeout's split-export naming, e.g. takeout-20240101T000000Z-001.zip, -002.zip.
# A GUESS from observed filenames (Google documents no scheme): the parts of one
# export share everything before the trailing -NNN. Any other name stands alone.
_SPLIT_PART = re.compile(r'^(takeout-.+)-\d{3}\.zip$', re.IGNORECASE)


def _partial_downloads(downloads: Path) -> List[Path]:
    """Chrome's in-progress (or abandoned) download files in `downloads`."""
    return sorted(p for p in downloads.iterdir() if p.suffix in ('.crdownload', '.tmp'))


def _export_parts(zip_path: Path) -> List[Path]:
    """Every finished part of `zip_path`'s export, sorted by name (itself if unsplit)."""
    match = _SPLIT_PART.match(zip_path.name)
    if not match:
        return [zip_path]
    stem = match.group(1).lower()
    parts = []
    for p in zip_path.parent.iterdir():
        m = _SPLIT_PART.match(p.name)
        if m and m.group(1).lower() == stem and p.is_file() and p.stat().st_size > 0:
            parts.append(p)
    return sorted(parts)


def _latest_export_zips(downloads: Path) -> List[Path]:
    """The newest finished export zip in `downloads` plus its split siblings.

    Returns [] while any download is partial: fail closed rather than import half
    an export.
    """
    if _partial_downloads(downloads):
        return []
    zips = [p for p in downloads.iterdir()
            if p.suffix.lower() == '.zip' and p.is_file() and p.stat().st_size > 0]
    if not zips:
        return []
    return _export_parts(max(zips, key=lambda p: p.stat().st_mtime))


def _home_downloads_partials() -> List[Path]:
    """Takeout downloads still in progress in ~/Downloads (Chrome's default folder)."""
    folder = Path.home() / "Downloads"
    return sorted(folder.glob("takeout-*.crdownload")) if folder.is_dir() else []


def _home_downloads_export_zips() -> List[Path]:
    """The newest takeout-*.zip in ~/Downloads plus its split siblings.

    Once the sync routine exits, its download-dir override ends with it, so Chrome
    saves a late export here instead. Only takeout-* names: this folder holds
    unrelated zips. Fails closed while a takeout part is still downloading.
    """
    folder = Path.home() / "Downloads"
    if not folder.is_dir() or _home_downloads_partials():
        return []
    zips = [p for p in folder.glob("takeout-*.zip") if p.is_file() and p.stat().st_size > 0]
    if not zips:
        return []
    return _export_parts(max(zips, key=lambda p: p.stat().st_mtime))


def _sync_dirs(profile_dir: Optional[str], download_dir: Optional[str]):
    """sync's Chrome profile and download folders: the options, else under the state dir."""
    if profile_dir and download_dir:
        return Path(profile_dir), Path(download_dir)
    state = paths.state_dir()
    return (Path(profile_dir) if profile_dir else state / "chrome-profile",
            Path(download_dir) if download_dir else state / "takeout-downloads")


@cli.command()
@click.option('--debug-port', default=9222, show_default=True,
              help='Chrome remote-debugging port to attach to.')
@click.option('--profile-dir', type=click.Path(), default=None,
              help='Dedicated Chrome profile (default: chrome-profile in the state folder, '
                   '$XDG_STATE_HOME/yanger or ~/.local/state/yanger, or ~/.yanger if '
                   'it already holds yanger\'s files).')
@click.option('--download-dir', type=click.Path(), default=None,
              help='Where Takeout zips land (default: takeout-downloads in the state folder).')
@click.option('--start-chrome/--no-start-chrome', default=True,
              help='Launch Chrome with the debug port if not already running.')
@click.option('--wait-minutes', default=120, show_default=True,
              help='How long to watch for the export download (0 = configure only).')
@click.option('--merge/--replace', default=True,
              help='Merge with existing virtual playlists when importing.')
@click.option('--resume', is_flag=True,
              help='Do not submit a new export; import a zip already in --download-dir, '
                   'or wait for one (download-only).')
@click.option('-v', '--verbose', is_flag=True, help='Show detailed progress.')
@click.pass_context
def sync(ctx, debug_port, profile_dir, download_dir, start_chrome,
         wait_minutes, merge, resume, verbose):
    """Sync your YouTube data (history, playlists, Watch Later) from Google Takeout.

    Brings your local copy up to date by driving Google Takeout in your own
    browser: attaches to a Chrome started with --remote-debugging-port,
    pre-configures a YouTube-only export, waits for you to click "Create export",
    then downloads and imports the result. Your credentials are never automated —
    you stay signed into your own session (Google's sanctioned Takeout path).

    Examples:
        yanger sync
        yanger sync --wait-minutes 0     # configure now, import later
        yanger sync --resume             # import the emailed export, no re-submit
    """
    if verbose:
        setup_logging(verbose=True)

    profile, downloads = _sync_dirs(profile_dir, download_dir)
    downloads.mkdir(parents=True, exist_ok=True)

    console.print("[bold cyan]YouTube Data Sync[/bold cyan]")

    # 0. --resume: import an export already downloaded, before touching Chrome.
    if resume:
        for partial in _partial_downloads(downloads) + _home_downloads_partials():
            console.print(
                f"[yellow]In progress or abandoned:[/yellow] {partial.name} "
                f"[dim](in {partial.parent})[/dim] — delete it if stale (it blocks "
                f"import and the download wait)"
            )
        zips = _latest_export_zips(downloads) or _home_downloads_export_zips()
        if zips:
            console.print(f"Finished export in {zips[0].parent}:")
            for z in zips:
                saved = datetime.fromtimestamp(z.stat().st_mtime).strftime('%Y-%m-%d %H:%M')
                console.print(f"  {z.name}  [dim](saved {saved})[/dim]")
            # default=False: the newest zip here is often an earlier, already-imported
            # export, and Enter should not silently import it instead of the new one.
            if click.confirm(f"Import {', '.join(z.name for z in zips)}?", default=False):
                ctx.invoke(takeout, paths=tuple(map(str, zips)), merge=merge, verbose=verbose)
                return
        if wait_minutes <= 0:
            if not zips:
                console.print(f"\nNo finished export in {downloads} or ~/Downloads.")
            _print_finish_later(downloads)
            return
        console.print("Waiting for a new download instead of submitting an export.")

    # 1. Ensure a debuggable Chrome is reachable.
    if _devtools_up(debug_port):
        console.print(f"[green]Attached[/green] to Chrome on port {debug_port}")
    elif start_chrome:
        if not _launch_chrome(debug_port, profile):
            console.print("[red]Chrome debug endpoint never came up.[/red]")
            sys.exit(1)
    else:
        console.print(f"[red]No Chrome DevTools endpoint on port {debug_port}.[/red]")
        console.print("Start Chrome with --remote-debugging-port, or drop --no-start-chrome.")
        sys.exit(1)

    # 2. Ensure the Node routine can run.
    if not shutil.which("node"):
        console.print("[red]node not found.[/red] Install Node.js to use `yanger sync`.")
        sys.exit(1)
    if not _ensure_node_deps():
        sys.exit(1)

    # 3. Drive the browser. stdout is captured for the JSON result; stderr/stdin
    #    stay attached to the terminal so the routine can prompt the user live.
    cmd = [
        "node", str(SYNC_SCRIPT / "refresh.js"),
        "--browser-url", f"http://127.0.0.1:{debug_port}",
        "--download-dir", str(downloads),
        "--wait-minutes", str(wait_minutes),
    ]
    if resume:
        cmd.append("--download-only")
    # Ctrl+C reaches the routine too. Ignore it here while the routine runs, so
    # it can report where it stopped (aborted vs. interrupted) instead of us
    # dying without its result. (Node resets inherited signal dispositions.)
    previous_sigint = signal.signal(signal.SIGINT, signal.SIG_IGN)
    try:
        proc = subprocess.run(cmd, stdout=subprocess.PIPE, text=True)
    finally:
        signal.signal(signal.SIGINT, previous_sigint)
    result = _last_json_line(proc.stdout)
    status = result.get("status") if result else None

    # 4. Act on the routine's outcome.
    if status == "downloaded":
        zip_path = result["zipPath"]
        console.print(f"\n[green]Downloaded:[/green] {zip_path}")
        # Fail closed: another part still downloading means the export is incomplete.
        partials = _partial_downloads(downloads)
        if partials:
            console.print(
                f"[yellow]Not importing: still downloading "
                f"{', '.join(p.name for p in partials)}.[/yellow] When it finishes, run "
                f"`yanger sync --resume`."
            )
            return
        # Imports the parts already on disk; a part not yet started cannot be seen.
        parts = tuple(map(str, _export_parts(Path(zip_path))))
        console.print(
            f"[cyan]Importing {len(parts)} part(s) into yanger…[/cyan] If more parts "
            f"download later, run `yanger sync --resume`.\n"
        )
        ctx.invoke(takeout, paths=parts, merge=merge, verbose=verbose)
    elif status == "configured":
        console.print("\n[green]Export request submitted.[/green]")
        _print_finish_later(downloads)
    elif status in ("timeout", "interrupted"):
        why = "you pressed Ctrl+C" if status == "interrupted" else "the export wasn't ready in time"
        console.print(f"\n[yellow]Stopped waiting — {why}.[/yellow]")
        _print_finish_later(downloads)
    elif status == "aborted":
        console.print("\n[yellow]Aborted.[/yellow]")
    else:
        msg = result.get("message") if result else "no result from routine"
        console.print(f"\n[red]Sync failed:[/red] {msg}")
        sys.exit(1)


@cli.command()
@click.option('--format', '-f', type=click.Choice(['json', 'csv', 'yaml', 'obsidian']),
              default='json', help='Export format (obsidian: one note per transcript)')
@click.option('--output', '-o', type=click.Path(), help='Output file path')
@click.option('--include-virtual/--no-virtual', default=True, 
              help='Include virtual playlists')
@click.option('--include-real/--no-real', default=True, 
              help='Include real YouTube playlists')
@click.option('-v', '--verbose', is_flag=True, help='Show detailed progress')
def export(format, output, include_virtual, include_real, verbose):
    """Export all playlists (real and virtual) to file.
    
    Examples:
        yanger export -o backup.json
        yanger export --format csv -o playlists/
        yanger export --no-real --format yaml
        yanger export --format obsidian -o ~/Vault/YouTube
    """
    from datetime import datetime

    if format == 'obsidian':
        # The obsidian export reads every cached transcript; playlist filters do not apply.
        for flag, kept in (('--no-real', include_real), ('--no-virtual', include_virtual)):
            if not kept:
                raise click.UsageError(f"{flag} does not apply to --format obsidian")
        if verbose:
            setup_logging(verbose=True)
        _export_obsidian(output)
        return
    
    if verbose:
        setup_logging(verbose=True)
    
    console.print("[bold cyan]YouTube Playlist Exporter[/bold cyan]\n")
    
    # Determine output path
    if output:
        output_path = Path(output)
    else:
        timestamp = datetime.now().strftime('%Y%m%d_%H%M%S')
        if format == 'csv':
            output_path = Path(f'yanger_export_{timestamp}')
        else:
            output_path = Path(f'yanger_export_{timestamp}.{format}')
    
    # Initialize components
    cache = PersistentCache()
    api_client = None
    
    # Setup API client if exporting real playlists
    if include_real:
        try:
            auth = YouTubeAuth()
            auth.authenticate()
            api_client = YouTubeAPIClient(auth, quota_store=PersistentCache())
        except Exception as e:
            console.print(f"[yellow]Warning: Could not authenticate YouTube API: {e}[/yellow]")
            console.print("[yellow]Skipping real playlists...[/yellow]\n")
            include_real = False
    
    # Initialize exporter
    exporter = PlaylistExporter(api_client=api_client, cache=cache)
    
    # Export with progress
    with console.status("[bold green]Exporting playlists...") as status:
        try:
            stats = exporter.export_all(
                output_path=output_path,
                format=format,
                include_virtual=include_virtual,
                include_real=include_real
            )
            
            # Show results
            console.print("\n[bold green]Export Complete![/bold green]")
            console.print(f"  Output: {output_path}")
            
            if include_real:
                console.print(f"  Real playlists: {stats['real_playlist_count']}")
                console.print(f"  Real videos: {stats['total_real_videos']}")
            
            if include_virtual:
                console.print(f"  Virtual playlists: {stats['virtual_playlist_count']}")
                console.print(f"  Virtual videos: {stats['total_virtual_videos']}")
            
            # Show file size
            if output_path.exists():
                if output_path.is_file():
                    size_kb = output_path.stat().st_size / 1024
                    console.print(f"\n  File size: {size_kb:.1f} KB")
            
        except Exception as e:
            console.print(f"\n[red]Export failed: {e}[/red]")
            if verbose:
                console.print_exception()
            sys.exit(1)


@cli.command(name='table')
@click.argument('table', type=click.Choice(list(tv.TABLES)),
                default='videos')
@click.option('-c', '--columns',
              help="Comma-separated columns: 'a,b' replaces the defaults, '+a,+b' adds to them.")
@click.option('-w', '--where', help="SQL expression over this table's columns, e.g. "
                                    "\"watch_count >= 2 AND channel LIKE '%talk%'\".")
@click.option('-s', '--sort', help="'column [asc|desc]', comma-separated.")
@click.option('-n', '--limit', type=click.IntRange(min=1), help='At most N rows.')
@click.option('-o', '--output', type=click.Path(dir_okay=False, path_type=Path),
              help='Write .csv, .tsv, .jsonl or .parquet (by suffix) instead of printing.')
def table_command(table, columns, where, sort, limit, output):
    """Flat tables of what you watch, for data science (roadmap 4.2).

    TABLE is videos (one row per video), watches (one row per watch) or channels. Read from
    the cache only; ad impressions are left out. Printed as a table on a terminal and as
    TSV when piped.

    Examples:
        yanger table --where 'watch_count >= 3' --sort 'last_watched desc'
        yanger table watches -o watches.parquet
        yanger table videos --columns +duration,+transcript -o corpus.jsonl
    """
    # Log lines go to stdout through the shared console; move them to stderr so piped
    # stdout holds only the table.
    for handler in logging.getLogger().handlers:
        if isinstance(handler, RichHandler):
            handler.console = Console(stderr=True)
    try:
        if output:
            try:
                tv.check_output(output)   # suffix, and pyarrow for .parquet, before the query
            except ImportError as e:
                raise click.ClickException(str(e))
        cache = PersistentCache(auto_cleanup=False)   # a read; never expire playlists
        result = tv.query_table(cache.db_path, table,
                                columns=columns.split(',') if columns else None,
                                where=where, sort=sort, limit=limit)
    except tv.TableQueryError as e:
        raise click.UsageError(str(e))
    except sqlite3.Error as e:   # e.g. 'database is locked': exit 1 with the reason
        raise click.ClickException(f"cache query failed: {e}")
    if result.watch_event_count == 0:
        click.echo(tv.WATCH_EVENTS_EMPTY, err=True)
    if output:
        try:
            tv.write_file(output, result)
        except OSError as e:
            raise click.ClickException(f"cannot write {output}: {e}")
        click.echo(f"Wrote {len(result.rows)} rows to {output}", err=True)
        return
    # A closed pipe (`| head`) raises EPIPE here; click's main turns that into a quiet exit 1.
    if tv.stdout_is_tty():
        tv.print_rich(result)
    else:
        tv.write_delimited(sys.stdout, result, '\t')
        sys.stdout.flush()
    click.echo(f"{len(result.rows)} rows", err=True)


@cli.command(name='digest')
@click.option('--since', default='30d', show_default=True,
              help='Window start: a relative span N d|w|m|y (30d, 2w, 6m, 1y) or an ISO date.')
@click.option('-n', '--top', type=click.IntRange(min=1), default=10, show_default=True,
              help='Rows per list (top channels, most-watched videos, new channels).')
@click.option('-o', '--output', type=click.Path(dir_okay=False, path_type=Path),
              help='Write the Markdown to FILE instead of stdout.')
def digest_command(since, top, output):
    """A Markdown report of what you watched (roadmap 4.3), from the cache only.

    Examples:
        yanger digest
        yanger digest --since 2w -o digest.md
    """
    from . import digest as digest_mod

    for handler in logging.getLogger().handlers:   # stdout holds only the report
        if isinstance(handler, RichHandler):
            handler.console = Console(stderr=True)
    try:
        cache = PersistentCache(auto_cleanup=False)   # creates or refreshes the views
        markdown, data = digest_mod.build_digest(cache.db_path, since, top)
    except tv.TableQueryError as e:
        raise click.UsageError(str(e))
    except sqlite3.Error as e:
        raise click.ClickException(f"cache query failed: {e}")
    for warning in data['warnings']:
        click.echo(warning, err=True)
    if output:
        try:
            output.write_text(markdown, encoding='utf-8')
        except OSError as e:
            raise click.ClickException(f"cannot write {output}: {e}")
        click.echo(f"Wrote digest ({data['watches']} watches in the window) to {output}",
                   err=True)
        return
    click.echo(markdown, nl=False)   # plain echo: '[' in a title is not rich markup


def _export_obsidian(output: Optional[str]) -> None:
    """`yanger export --format obsidian`: cache only, no YouTube call (roadmap 4.5)."""
    from rich.markup import escape
    from .obsidian import export_obsidian

    if not output:
        raise click.UsageError("--format obsidian needs -o FOLDER")
    folder = Path(output).expanduser()
    if folder.exists() and not folder.is_dir():
        raise click.UsageError(f"-o {output} is not a folder")
    # auto_cleanup would delete expired videos rows (duration, playlists) as a side effect.
    cache = PersistentCache(auto_cleanup=False)
    try:
        counts = export_obsidian(cache, folder)
    except OSError as e:
        console.print(f"[red]Obsidian export failed: {escape(str(e))}[/red]")
        sys.exit(1)

    if counts['transcripts'] == 0:
        console.print("No cached transcripts to export")
    console.print(f"Obsidian export to {escape(str(folder))}: {counts['written_new']} new, "
                  f"{counts['updated']} updated, {counts['unchanged']} unchanged",
                  soft_wrap=True)
    problems = [f"{key.removeprefix('skipped_')} {counts[key]}" for key in (
        'skipped_bad_json', 'skipped_no_json', 'skipped_changed', 'no_segments',
        'no_watched_at', 'no_title', 'no_channel', 'no_duration', 'kept_from_note', 'refused',
        'write_errors', 'unparsed_notes', 'duplicate_notes', 'no_notes_heading',
        'text_above_notes') if counts[key]]
    if problems:
        console.print(f"[yellow]Reported: {', '.join(problems)}[/yellow]", soft_wrap=True)
    if counts['no_watched_at'] and counts['watch_events_total'] == 0:
        console.print("[yellow]watch_events is empty: notes have no watched_at; run "
                      "`yanger takeout` to import watch history[/yellow]", soft_wrap=True)
    if (counts['refused'] or counts['write_errors'] or counts['no_notes_heading']
            or counts['text_above_notes']):
        sys.exit(1)


@cli.command(name='dedupe-virtual')
@click.option('--dry-run', is_flag=True, help='Show what would be removed without making changes')
@click.option('--verbose', '-v', is_flag=True, help='Show detailed progress')
def dedupe_virtual(dry_run, verbose):
    """Remove duplicate virtual playlists from database.
    
    Keeps the oldest version of each playlist and merges videos.
    """
    from rich.console import Console
    console = Console()
    
    console.print("\n[bold cyan]Virtual Playlist Deduplicator[/bold cyan]")
    
    try:
        from .cache import PersistentCache
        cache = PersistentCache()
        
        # Check for duplicates
        with cache.db_connection() as conn:
            cursor = conn.execute("""
                SELECT title, COUNT(*) as count
                FROM virtual_playlists
                WHERE is_active = 1
                GROUP BY title
                HAVING count > 1
            """)
            
            duplicates = cursor.fetchall()
            
            if not duplicates:
                console.print("[green]No duplicate playlists found![/green]")
                return
            
            # Show what will be removed
            console.print(f"\nFound [bold]{len(duplicates)}[/bold] playlists with duplicates:")
            total_duplicates = 0
            for title, count in duplicates:
                console.print(f"  - {title}: {count} copies ({count-1} will be removed)")
                total_duplicates += (count - 1)
            
            if dry_run:
                console.print(f"\n[yellow]Dry run - would remove {total_duplicates} duplicate playlists[/yellow]")
                return
            
            # Confirm
            if not click.confirm(f"\nRemove {total_duplicates} duplicate playlists?"):
                console.print("[yellow]Cancelled[/yellow]")
                return
            
            # Perform deduplication
            console.print("\n[bold]Deduplicating...[/bold]")
            removed = cache.deduplicate_virtual_playlists()
            
            console.print(f"\n[bold green]Success![/bold green]")
            console.print(f"Removed {removed} duplicate playlists")
            console.print("Videos have been merged into the remaining playlists")
            
            # Show final stats
            with cache.db_connection() as conn:
                cursor = conn.execute("""
                    SELECT COUNT(*) FROM virtual_playlists WHERE is_active = 1
                """)
                final_count = cursor.fetchone()[0]
                console.print(f"\nTotal virtual playlists now: {final_count}")
                
    except Exception as e:
        console.print(f"[red]Error: {e}[/red]")
        if verbose:
            console.print_exception()
        sys.exit(1)


@cli.command(name='import-transcripts')
@click.argument('data_dir', type=click.Path(exists=True, file_okay=False, path_type=Path))
@click.option('--overwrite', is_flag=True,
              help='Replace cache rows that differ from the files (a different transcript, '
                   'or NOT_AVAILABLE).')
def import_transcripts(data_dir: Path, overwrite: bool):
    """Rebuild transcript rows in the cache from DATA_DIR (roadmap 4.10).

    Reads DATA_DIR/manifest.jsonl and DATA_DIR/transcripts/<id>.json, as written by
    scripts/daily-transcripts/export_new.py, and writes each transcript plus its
    full-text index into the cache (default_cache_dir(): $YANGER_CACHE_DIR, else
    config.yaml's cache.directory, else paths.cache_root()). Each row's source
    ('api' / 'yt-dlp', or null when it was not recorded) is kept.
    Exits 1 if any row conflicts, any file or manifest line is missing or damaged, or a
    transcripts/*.json is not in the manifest; every valid row is still imported.
    """
    cache = PersistentCache(auto_cleanup=False)   # never expire playlists as a side effect
    try:
        counts, problems = cache.import_transcripts(data_dir, overwrite=overwrite)
    except FileNotFoundError as e:
        click.echo(f"Error: no manifest.jsonl in {data_dir}: {e}")
        sys.exit(1)
    click.echo(f"{cache.db_path}: " + ", ".join(f"{k} {n}" for k, n in counts.items()))
    for ref, kind in problems:
        click.echo(f"  {kind} {ref}")
    if counts['conflict']:
        click.echo("Conflicting rows were left as they are; rerun with --overwrite to "
                   "replace them with the files.")
    if any(counts[k] for k in PersistentCache.IMPORT_ERROR_KINDS):
        sys.exit(1)


@cli.command(name='fetch-metadata')
@click.option('--playlist', '-p', help='Virtual playlist name to fetch metadata for')
@click.option('--batch-size', '-b', default=50, help='Number of videos per API call (max 50)')
@click.option('--limit', '-l', type=int, help='Maximum number of videos to process')
@click.option('--since', '-s', help='Only fetch metadata for videos added after this date (YYYY-MM-DD)')
@click.option('--days-ago', '-d', type=int, help='Only fetch metadata for videos added in the last N days')
@click.option('--dry-run', is_flag=True, help='Show what would be fetched without making API calls')
@click.option('--verbose', '-v', is_flag=True, help='Show detailed progress')
def fetch_metadata(playlist, batch_size, limit, since, days_ago, dry_run, verbose):
    """Fetch video metadata from YouTube API for virtual playlists.
    
    Examples:
        yanger fetch-metadata --playlist "Watch Later (Imported)"
        yanger fetch-metadata --limit 100 --dry-run
        yanger fetch-metadata --since 2024-01-01
        yanger fetch-metadata --days-ago 30
    """
    from rich.console import Console
    from rich.progress import Progress, SpinnerColumn, TextColumn, BarColumn, TaskProgressColumn
    from datetime import datetime, timedelta
    console = Console()
    
    console.print("\n[bold cyan]YouTube Video Metadata Fetcher[/bold cyan]")
    
    # Validate date options
    if since and days_ago:
        console.print("[red]Error: Cannot use both --since and --days-ago options[/red]")
        sys.exit(1)
    
    # Parse date filters
    since_date = None
    if since:
        try:
            since_date = datetime.strptime(since, "%Y-%m-%d")
        except ValueError:
            console.print(f"[red]Invalid date format: {since}. Use YYYY-MM-DD[/red]")
            sys.exit(1)
    elif days_ago:
        since_date = datetime.now() - timedelta(days=days_ago)
    
    try:
        # Initialize cache
        from .cache import PersistentCache
        cache = PersistentCache()
        
        # Get virtual playlists
        virtual_playlists = cache.get_virtual_playlists()
        
        if not virtual_playlists:
            console.print("[yellow]No virtual playlists found. Import data using 'yanger takeout' first.[/yellow]")
            return
        
        # Filter by playlist name if specified
        target_playlist_id = None
        if playlist:
            for vp in virtual_playlists:
                if vp['title'] == playlist:
                    target_playlist_id = vp['id']
                    break
            if not target_playlist_id:
                console.print(f"[red]Playlist '{playlist}' not found.[/red]")
                console.print("\nAvailable virtual playlists:")
                for vp in virtual_playlists:
                    console.print(f"  - {vp['title']} ({vp['video_count']} videos)")
                sys.exit(1)
        
        # Get videos without metadata, with date filtering
        video_ids = cache.get_virtual_videos_without_metadata(
            playlist_id=target_playlist_id,
            limit=limit,
            since_date=since_date
        )
        
        if not video_ids:
            console.print("[green]All videos already have metadata![/green]")
            return
        
        # Calculate quota cost
        batch_size = min(batch_size, 50)  # YouTube API max
        num_batches = (len(video_ids) + batch_size - 1) // batch_size
        quota_cost = num_batches  # 1 quota unit per batch
        
        # A YouTube category too (roadmap 4.15): videos fetched before it are offered once.
        console.print(f"\nFound [bold]{len(video_ids)}[/bold] videos without metadata "
                      "or a YouTube category")
        if since_date:
            if since:
                console.print(f"Filtering videos added after: [bold]{since}[/bold]")
            else:
                console.print(f"Filtering videos added in the last [bold]{days_ago}[/bold] days")
        console.print(f"Will make [bold]{num_batches}[/bold] API calls (batches of {batch_size})")
        console.print(f"Estimated quota usage: [bold]{quota_cost}[/bold] units")
        
        if dry_run:
            console.print("\n[yellow]Dry run mode - no API calls will be made[/yellow]")
            if verbose:
                console.print("\nSample video IDs that would be processed:")
                for vid in video_ids[:10]:
                    console.print(f"  - {vid}")
                if len(video_ids) > 10:
                    console.print(f"  ... and {len(video_ids) - 10} more")
            return
        
        # Confirm with user
        if not click.confirm(f"\nProceed with fetching metadata? This will use {quota_cost} quota units"):
            console.print("[yellow]Cancelled[/yellow]")
            return
        
        # Initialize API client
        from .auth import YouTubeAuth
        from .api_client import YouTubeAPIClient
        
        console.print("\nAuthenticating...")
        auth = YouTubeAuth()
        auth.authenticate()
        # `cache` (created above) backs the shared, cross-process quota counter.
        api_client = YouTubeAPIClient(auth, quota_store=cache)

        # Fetch metadata with progress bar
        updated_count = 0
        marked_count = 0   # rows set to category '' (fetched, YouTube has none)
        failed_ids = []

        with Progress(
            SpinnerColumn(),
            TextColumn("[progress.description]{task.description}"),
            BarColumn(),
            TaskProgressColumn(),
            console=console
        ) as progress:
            task = progress.add_task("Fetching metadata...", total=len(video_ids))
            
            for i in range(0, len(video_ids), batch_size):
                batch = video_ids[i:i + batch_size]
                
                try:
                    # Fetch metadata from YouTube
                    videos_data = api_client.get_videos_by_ids(batch)
                    
                    # Update database
                    for video_data in videos_data:
                        if cache.update_virtual_video_metadata(video_data['video_id'], video_data):
                            updated_count += 1
                            if verbose:
                                console.print(f"  ✓ {video_data['title'][:60]}...")
                    
                    # Track videos that weren't found
                    found_ids = {v['video_id'] for v in videos_data}
                    missing = [vid for vid in batch if vid not in found_ids]
                    for vid in missing:
                        failed_ids.append(vid)
                        if verbose:
                            console.print(f"  ✗ {vid} - Video not found or private")
                    # Their category is unavailable: stop re-selecting them for it. An API
                    # error raises (below), so an empty answer here means all are gone.
                    marked_count += cache.mark_category_unavailable(missing)

                except Exception as e:
                    console.print(f"[red]Error fetching batch: {e}[/red]")
                    failed_ids.extend(batch)
                
                progress.update(task, advance=len(batch))
        
        # Summary
        console.print(f"\n[bold green]Metadata fetching complete![/bold green]")
        console.print(f"  Successfully updated: {updated_count} videos")
        if failed_ids:
            console.print(f"  Failed/not found: {len(failed_ids)} videos")
            if verbose and len(failed_ids) <= 20:
                console.print("\n  Failed video IDs:")
                for vid in failed_ids:
                    console.print(f"    - {vid}")
        if marked_count:
            console.print(f"  Marked {marked_count} videos as having no YouTube category "
                          "(deleted or private); they will not be requested again")

        console.print(f"\nQuota used: {quota_cost} units")
        console.print(f"Remaining quota: {api_client.get_quota_remaining()}/10000")
        
    except Exception as e:
        console.print(f"\n[red]Error: {e}[/red]")
        if verbose:
            console.print_exception()
        sys.exit(1)


@cli.group()
def proxy():
    """Manage proxy settings for transcript fetching.

    YouTube may block transcript requests from certain IPs.
    Configure a proxy to work around these blocks.
    """
    pass


@proxy.command(name='status')
def proxy_status():
    """Show current proxy configuration."""
    from .config.settings import load_settings
    from .core.proxy import ProxySettings as CoreProxySettings

    settings = load_settings()
    proxy_cfg = settings.transcripts.proxy

    console.print("\n[bold]Proxy Configuration[/bold]")
    console.print("-" * 40)
    console.print(f"Enabled: {'[green]Yes[/green]' if proxy_cfg.enabled else '[yellow]No[/yellow]'}")
    console.print(f"Type: {proxy_cfg.type}")

    if proxy_cfg.type == "webshare":
        console.print(f"Webshare User: {proxy_cfg.webshare_username or '[dim]not set[/dim]'}")
        console.print(f"Webshare Pass: {'***' if proxy_cfg.webshare_password else '[dim]not set[/dim]'}")
        if proxy_cfg.webshare_locations:
            console.print(f"Locations: {', '.join(proxy_cfg.webshare_locations)}")
    else:
        console.print(f"HTTP URL: {proxy_cfg.http_url or '[dim]not set[/dim]'}")
        # Mask password in HTTPS URL
        https_display = proxy_cfg.https_url
        if https_display and '@' in https_display:
            parts = https_display.split('@')
            https_display = f"***@{parts[-1]}"
        console.print(f"HTTPS URL: {https_display or '[dim]not set[/dim]'}")

    console.print("\n[dim]Environment variables:[/dim]")
    console.print("  YANGER_PROXY_URL, YANGER_PROXY_HTTP, YANGER_PROXY_HTTPS")
    console.print("  YANGER_WEBSHARE_USER, YANGER_WEBSHARE_PASS")


@proxy.command(name='test')
@click.option('--video-id', '-v', default='dQw4w9WgXcQ',
              help='Video ID to test with (default: Rick Astley)')
def proxy_test(video_id: str):
    """Test proxy connection by fetching a transcript."""
    from .config.settings import load_settings
    from .core.proxy import ProxySettings as CoreProxySettings, test_proxy_connection

    console.print("\n[bold]Testing Proxy Connection[/bold]")
    console.print("-" * 40)

    settings = load_settings()
    proxy_cfg = settings.transcripts.proxy

    # Convert to core ProxySettings
    core_proxy = CoreProxySettings(
        enabled=proxy_cfg.enabled,
        type=proxy_cfg.type,
        http_url=proxy_cfg.http_url,
        https_url=proxy_cfg.https_url,
        webshare_username=proxy_cfg.webshare_username,
        webshare_password=proxy_cfg.webshare_password,
        webshare_locations=proxy_cfg.webshare_locations,
    )

    console.print(f"Proxy: {core_proxy.get_display_info()}")
    console.print(f"Test video: {video_id}")
    console.print()

    with console.status("Fetching transcript..."):
        result = test_proxy_connection(core_proxy, video_id)

    if result["success"]:
        console.print(f"[green]SUCCESS[/green] - Fetched {result['transcript_length']} segments")
    else:
        console.print(f"[red]FAILED[/red] - {result['error']}")

        if "blocking" in str(result.get("error", "")).lower():
            console.print("\n[yellow]YouTube is blocking requests.[/yellow]")
            console.print("Try configuring a proxy with: yanger proxy set --help")

        # Non-zero exit so scripts/CI can detect a failed proxy test (was exit 0).
        sys.exit(1)


@proxy.command(name='set')
@click.option('--type', 'proxy_type', type=click.Choice(['generic', 'webshare']),
              help='Proxy type')
@click.option('--url', 'https_url', help='HTTPS proxy URL (generic type)')
@click.option('--http-url', help='HTTP proxy URL (generic type)')
@click.option('--webshare-user', help='Webshare username')
@click.option('--webshare-pass', help='Webshare password')
@click.option('--locations', help='Webshare IP locations (comma-separated, e.g., us,de)')
@click.option('--enable/--disable', default=None, help='Enable or disable proxy')
def proxy_set(proxy_type, https_url, http_url, webshare_user, webshare_pass, locations, enable):
    """Configure proxy settings.

    Examples:

        # Set generic HTTPS proxy
        yanger proxy set --type generic --url https://user:pass@proxy:8080 --enable

        # Set Webshare rotating proxy
        yanger proxy set --type webshare --webshare-user myuser --webshare-pass mypass --enable

        # Disable proxy
        yanger proxy set --disable
    """
    from .config.settings import load_settings, save_settings

    settings = load_settings()
    proxy_cfg = settings.transcripts.proxy
    changed = False

    if enable is not None:
        proxy_cfg.enabled = enable
        changed = True

    if proxy_type:
        proxy_cfg.type = proxy_type
        changed = True

    if https_url:
        proxy_cfg.https_url = https_url
        proxy_cfg.type = "generic"
        changed = True

    if http_url:
        proxy_cfg.http_url = http_url
        changed = True

    if webshare_user:
        proxy_cfg.webshare_username = webshare_user
        proxy_cfg.type = "webshare"
        changed = True

    if webshare_pass:
        proxy_cfg.webshare_password = webshare_pass
        changed = True

    if locations:
        proxy_cfg.webshare_locations = [loc.strip() for loc in locations.split(',')]
        changed = True

    if changed:
        save_settings(settings)
        console.print("[green]Proxy settings updated.[/green]")
        console.print(f"Enabled: {proxy_cfg.enabled}")
        console.print(f"Type: {proxy_cfg.type}")
    else:
        console.print("[yellow]No changes made.[/yellow] Use --help for options.")


@cli.command()
@click.option('--verbose', '-v', is_flag=True, help='Enable verbose logging')
def mcp(verbose):
    """Start the MCP (Model Context Protocol) server.

    Exposes yanger's playlist management capabilities to Claude
    and other MCP-compatible tools via stdio.

    Example Claude Code configuration:
        {
            "mcpServers": {
                "yanger": {
                    "command": "yanger",
                    "args": ["mcp"]
                }
            }
        }
    """
    # The cli group logs through the stdout console, and stdout is the JSON-RPC channel
    # here: a config or path note there would corrupt it. Send log lines to stderr.
    for handler in logging.getLogger().handlers:
        if isinstance(handler, RichHandler):
            handler.console = Console(stderr=True)
    try:
        from .mcp_server import main as mcp_main, MCP_AVAILABLE

        if not MCP_AVAILABLE:
            console.print("[red]Error:[/red] MCP package not installed.")
            console.print("\nInstall with: [bold]pip install 'yanger[mcp]'[/bold]")
            sys.exit(1)

        if verbose:
            setup_logging(verbose=True)

        mcp_main()

    except ImportError as e:
        console.print(f"[red]Error:[/red] Missing dependencies: {e}")
        console.print("\nInstall MCP support with: [bold]pip install 'yanger[mcp]'[/bold]")
        sys.exit(1)
    except Exception as e:
        console.print(f"[red]Error:[/red] {e}")
        if verbose:
            console.print_exception()
        sys.exit(1)


if __name__ == '__main__':
    main()