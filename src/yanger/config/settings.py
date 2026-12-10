"""Settings management for YouTube Ranger.

Handles loading and merging configuration from multiple sources.
"""
# Created: 2025-08-03

import logging
import os
from pathlib import Path
from typing import Dict, Any, List, Optional, Tuple
import yaml
from dataclasses import dataclass, field

from . import paths

logger = logging.getLogger(__name__)


@dataclass
class UISettings:
    """UI-related settings."""
    colorscheme: str = "default"
    confirm_delete: bool = True  # dD asks before removing videos; gd always asks


@dataclass
class CacheSettings:
    """Cache-related settings."""
    # Empty = paths.cache_root() ($XDG_CACHE_HOME/yanger or ~/.cache/yanger). A relative path is relative to home; `~` is expanded.
    # $YANGER_CACHE_DIR wins over it (cache.default_cache_dir).
    directory: str = ""
    ttl_days: int = 7  # Time-to-live in days
    auto_cleanup: bool = True  # Expire old playlists each time a cache is opened
    load_on_startup: bool = True  # Load playlists on startup (from the cache when it has them)
    show_all_virtual_playlists: bool = False  # Show all virtual playlists (not just Watch Later/History)
    auto_fetch_metadata: bool = True  # Auto-fetch metadata for videos without titles
    auto_fetch_batch_size: int = 20  # Number of videos to auto-fetch at once (max 50)


@dataclass
class ProxySettings:
    """Proxy settings for transcript fetching."""
    enabled: bool = False
    type: str = "generic"  # "generic" or "webshare"
    http_url: str = ""  # For generic: http://user:pass@proxy:8080
    https_url: str = ""  # For generic: https://user:pass@proxy:8080
    webshare_username: str = ""  # For webshare
    webshare_password: str = ""  # For webshare
    webshare_locations: list = field(default_factory=list)  # e.g., ["us", "de"]


@dataclass
class TranscriptSettings:
    """Transcript caching settings."""
    enabled: bool = True
    auto_fetch: bool = False  # Auto-fetch on hover vs manual
    export_directory: Optional[str] = None  # External folder for transcript files
    export_txt: bool = True  # Export plain text files
    export_json: bool = True  # Export JSON files with timestamps
    languages: list = field(default_factory=lambda: ["en"])  # Preferred languages
    proxy: ProxySettings = field(default_factory=ProxySettings)  # Proxy configuration
    # batch_fetch_transcripts waits a random number of seconds in
    # [min, max] between two fetches, so requests do not arrive back-to-back.
    fetch_gap_min_seconds: int = 8
    fetch_gap_max_seconds: int = 40
    # External shell command run by `:transcript` against the current video.
    # Supports {url}/{id} placeholders; empty = unset (see resolve_transcript_command).
    transcript_command: str = ""


@dataclass
class YouTubeSettings:
    """YouTube API settings."""
    # Empty = let auth.resolve_*_file() pick the canonical paths.config_dir()
    # location (with legacy fallbacks). A non-empty value here would be treated
    # as an explicit override and bypass that single-source resolution.
    client_secrets_file: str = ""
    token_file: str = ""
    quota_warning_threshold: int = 7500  # Show warning at 75%
    quota_critical_threshold: int = 9000  # Show critical at 90%


@dataclass
class MCPSettings:
    """MCP server settings.

    ``allow_custom_commands`` is an OPT-IN gate (default False) for the MCP
    ``run_custom_command`` tool, which lets a connected LLM invoke the user's registered
    custom commands (arbitrary shell, ``shell=True``) against videos. Off by default because
    it is LLM-driven shell execution; only the user's own registered templates can run. A
    command flagged ``confirm: true`` runs over MCP only after the client's user approves it by
    form elicitation; when the client cannot elicit, it is left out of the tool's enum and
    refused (``yanger://commands`` still lists it, with ``confirm: true``).
    NB: enabling this exposes the ENTIRE registry, including any ``YANGER_CMD_*`` inherited from
    the MCP client's launch environment.
    """
    allow_custom_commands: bool = False


@dataclass
class Settings:
    """Main settings container."""
    ui: UISettings = field(default_factory=UISettings)
    cache: CacheSettings = field(default_factory=CacheSettings)
    transcripts: TranscriptSettings = field(default_factory=TranscriptSettings)
    youtube: YouTubeSettings = field(default_factory=YouTubeSettings)
    mcp: MCPSettings = field(default_factory=MCPSettings)
    # User-defined custom-command registry: name -> shell template (str) OR a long-form
    # {run, mode, confirm} dict (the ★ headline feature). A plain dict, not a section
    # dataclass, so from_dict/merge/save handle it explicitly. Interpreted by
    # core.custom_command.load_command_registry.
    commands: Dict[str, Any] = field(default_factory=dict)

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> 'Settings':
        """Create Settings from dictionary."""
        settings = cls()
        
        # Update UI settings
        if 'ui' in data:
            for key, value in data['ui'].items():
                if hasattr(settings.ui, key):
                    setattr(settings.ui, key, value)
        
        # Update cache settings
        if 'cache' in data:
            for key, value in data['cache'].items():
                if hasattr(settings.cache, key):
                    setattr(settings.cache, key, value)

        # Update transcript settings
        if 'transcripts' in data:
            for key, value in data['transcripts'].items():
                if key == 'proxy' and isinstance(value, dict):
                    # Handle nested proxy settings
                    for pkey, pvalue in value.items():
                        if hasattr(settings.transcripts.proxy, pkey):
                            setattr(settings.transcripts.proxy, pkey, pvalue)
                elif hasattr(settings.transcripts, key):
                    setattr(settings.transcripts, key, value)

        # Update YouTube settings
        if 'youtube' in data:
            for key, value in data['youtube'].items():
                if hasattr(settings.youtube, key):
                    setattr(settings.youtube, key, value)

        # Update MCP settings
        if 'mcp' in data:
            for key, value in data['mcp'].items():
                if hasattr(settings.mcp, key):
                    setattr(settings.mcp, key, value)

        # Custom-command registry (name -> shell template str, or a {run, mode, confirm} dict).
        # Stored as-is (lowercased key); load_command_registry validates/normalizes. A bad entry
        # (neither str nor dict) is skipped with a warning so it can't break config load.
        if 'commands' in data and isinstance(data['commands'], dict):
            for name, spec in data['commands'].items():
                if isinstance(spec, (str, dict)):
                    settings.commands[str(name).lower()] = spec
                else:
                    logger.warning(f"Skipping custom command '{name}': expected a string or a mapping")

        return settings
    
    def merge(self, other: 'Settings') -> None:
        """Merge another Settings object into this one."""
        # Merge each section
        for section in ['ui', 'cache', 'transcripts', 'youtube', 'mcp']:
            self_section = getattr(self, section)
            other_section = getattr(other, section)

            for key in vars(other_section):
                value = getattr(other_section, key)
                if value is not None:  # Only override non-None values
                    setattr(self_section, key, value)

        # `commands` is a plain dict, not a section dataclass — merge by key so a user
        # config's commands are added over the defaults rather than dropped.
        if other.commands:
            self.commands.update(other.commands)


# Settings yanger no longer has, because nothing read them (roadmap 1.7). A user
# config.yaml that still sets one gets one warning, and `:set` refuses them by name.
REMOVED_KEYS = frozenset({
    "ui.show_hidden", "ui.preview_lines", "ui.column_ratios", "ui.show_icons",
    "ui.auto_refresh", "ui.refresh_interval",
    "cache.enabled", "cache.persistent", "cache.max_size_mb", "cache.ttl",
    "transcripts.store_in_db", "transcripts.store_compressed",
    "youtube.max_results_per_page",
    "keybindings",  # the whole section: key overrides live in keybindings.yaml
})

# The cache directory the old default_config.yaml shipped. `yanger proxy set` dumps every
# field, so it can sit in a user's config.yaml without the user ever choosing it.
LEGACY_CACHE_DIRECTORY = ".yanger_cache"
DEFAULT_CONFIG_PATH = Path(__file__).parent.parent.parent.parent / "config" / "default_config.yaml"
TTL_DAYS_RANGE = (1, 3650)
QUOTA_THRESHOLD_RANGE = (1, 1_000_000)

_logged: set = set()  # config notes this process has already logged


def _log_once(note: str) -> None:
    """Log a config note once per process: PersistentCache reads the config on every build."""
    if note not in _logged:
        _logged.add(note)
        logger.warning(note)


def removed_keys_in(data: Any) -> List[str]:
    """The REMOVED_KEYS a parsed config file sets, in file order."""
    if not isinstance(data, dict):
        return []
    found = []
    for section, body in data.items():
        if section == "keybindings":
            found.append("keybindings")
        elif isinstance(body, dict):
            found += [f"{section}.{key}" for key in body if f"{section}.{key}" in REMOVED_KEYS]
    return found


def _removed_note(path: Path, removed: List[str]) -> str:
    listing = ", ".join(
        "keybindings (key overrides live in keybindings.yaml)" if key == "keybindings" else key
        for key in removed)
    return f"{path} sets {len(removed)} removed setting(s) that nothing reads: {listing}; delete them"


def _in_range(value: Any, bounds: tuple) -> bool:
    low, high = bounds
    return isinstance(value, int) and not isinstance(value, bool) and low <= value <= high


# Wired settings whose bad value would break or mislead the code that reads them.
_CHECKS = (
    ("ui", "confirm_delete", lambda v: isinstance(v, bool), "true or false"),
    ("cache", "directory", lambda v: isinstance(v, str), "a path"),
    ("cache", "auto_cleanup", lambda v: isinstance(v, bool), "true or false"),
    ("cache", "ttl_days", lambda v: _in_range(v, TTL_DAYS_RANGE),
     "a whole number of days from %d to %d" % TTL_DAYS_RANGE),
    ("youtube", "quota_warning_threshold", lambda v: _in_range(v, QUOTA_THRESHOLD_RANGE),
     "a whole number from %d to %d" % QUOTA_THRESHOLD_RANGE),
    ("youtube", "quota_critical_threshold", lambda v: _in_range(v, QUOTA_THRESHOLD_RANGE),
     "a whole number from %d to %d" % QUOTA_THRESHOLD_RANGE),
)


def _check_wired(settings: Settings, source) -> List[str]:
    """Put each wired value of the wrong type or range back to its default; say which.

    ``source(section, name)`` is the config file that set the value, for the note.
    """
    notes = []
    defaults = Settings()
    for section, name, ok, expected in _CHECKS:
        owner = getattr(settings, section)
        value = getattr(owner, name)
        if not ok(value):
            default = getattr(getattr(defaults, section), name)
            setattr(owner, name, default)
            notes.append(f"{source(section, name)} {section}.{name} is {value!r}, not "
                         f"{expected}; using {default!r}")
    youtube = settings.youtube
    if youtube.quota_warning_threshold >= youtube.quota_critical_threshold:
        # StatusBar tests critical first, so the warning state could never show.
        files = sorted({str(source("youtube", n)) for n in
                        ("quota_warning_threshold", "quota_critical_threshold")})
        notes.append(f"{' and '.join(files)} "
                     f"youtube.quota_warning_threshold ({youtube.quota_warning_threshold}) must be "
                     f"below quota_critical_threshold ({youtube.quota_critical_threshold}); using "
                     f"{defaults.youtube.quota_warning_threshold} and "
                     f"{defaults.youtube.quota_critical_threshold}")
        youtube.quota_warning_threshold = defaults.youtube.quota_warning_threshold
        youtube.quota_critical_threshold = defaults.youtube.quota_critical_threshold
    if settings.cache.directory == LEGACY_CACHE_DIRECTORY:
        settings.cache.directory = ""
        notes.append(f"{source('cache', 'directory')} cache.directory "
                     f"{LEGACY_CACHE_DIRECTORY!r} is the old shipped default, not a choice; ignoring it and using the default cache folder "
                     "(delete the line, or set a real path)")
    return notes


def _settings_from_files(config_dir: Optional[Path] = None) -> Tuple[Settings, List[str]]:
    """default_config.yaml merged with the user config.yaml, and the notes to report.

    No dotenv, no environment overrides, and no logging: the caller reports the notes, so
    the many PersistentCache constructions that read this do not repeat them.
    """
    if config_dir is None:
        config_dir = paths.config_dir()
    settings = Settings()
    notes: List[str] = []
    user_data: Any = None

    default_config_path = DEFAULT_CONFIG_PATH
    if default_config_path.exists():
        try:
            with open(default_config_path) as f:
                data = yaml.safe_load(f)
                if data:
                    settings = Settings.from_dict(data)
        except Exception as e:
            notes.append(f"Failed to load default config: {e}")

    user_config_path = config_dir / "config.yaml"
    if user_config_path.exists():
        try:
            with open(user_config_path) as f:
                data = user_data = yaml.safe_load(f)
            if removed := removed_keys_in(data):
                notes.append(_removed_note(user_config_path, removed))
            if data:
                settings.merge(Settings.from_dict(data))
        except Exception as e:
            notes.append(f"Failed to load user config: {e}")

    def source(section: str, name: str) -> Path:
        body = user_data.get(section) if isinstance(user_data, dict) else None
        return user_config_path if isinstance(body, dict) and name in body else default_config_path

    notes += _check_wired(settings, source)
    return settings, notes


def configured_cache_settings(config_dir: Optional[Path] = None) -> CacheSettings:
    """The cache section of the config files, checked; what PersistentCache defaults to."""
    settings, notes = _settings_from_files(config_dir)
    for note in notes:
        _log_once(note)
    return settings.cache


def load_settings(config_dir: Optional[Path] = None,
                  warnings: Optional[List[str]] = None) -> Settings:
    """Load settings from configuration files.
    
    Loads from multiple sources in order of precedence:
    1. Default settings (built-in)
    2. System config file
    3. User config file
    4. Environment variables
    
    Args:
        config_dir: Optional config directory override
        warnings: When given, receives each config problem (a removed key, a bad value)
            so a caller with a UI can show it; each is also logged once per process.
        
    Returns:
        Merged Settings object
    """
    # Load .env files so env-var overrides below (and resolve_transcript_command)
    # see them. User config .env wins over a project-local .env; neither overrides
    # variables already exported in the shell (load_dotenv default).
    from dotenv import load_dotenv
    load_dotenv(paths.config_dir() / ".env")
    load_dotenv()

    # Route to stderr via logging: stdout is the MCP JSON-RPC channel.
    settings, notes = _settings_from_files(config_dir)
    for note in notes:
        _log_once(note)
    if warnings is not None:
        warnings.extend(notes)
        warnings.extend(paths.notes())   # a legacy config or cache folder in use (roadmap 3.3)

    # Override with environment variables
    if api_key := os.environ.get('YOUTUBE_API_KEY'):
        settings.youtube.api_key = api_key

    # NB: YANGER_CACHE_DIR is honored by cache.default_cache_dir() (the single resolver used by
    # PersistentCache + `reset`), ahead of cache.directory; it is not copied into settings.

    if transcript_cmd := os.environ.get('YANGER_TRANSCRIPT_COMMAND'):
        settings.transcripts.transcript_command = transcript_cmd

    # Opt-in the LLM-driven custom-command tool from the (MCP client's) environment, so it can be
    # enabled without editing config.yaml. Truthy = 1/true/yes/on (case-insensitive).
    if (raw := os.environ.get('YANGER_MCP_ALLOW_CUSTOM_COMMANDS')) is not None:
        settings.mcp.allow_custom_commands = raw.strip().lower() in ('1', 'true', 'yes', 'on')

    return settings


def save_settings(settings: Settings, config_dir: Optional[Path] = None) -> None:
    """Save settings to user config file.
    
    Args:
        settings: Settings object to save
        config_dir: Optional config directory override
    """
    if config_dir is None:
        config_dir = paths.config_dir()
    
    # Ensure directory exists
    config_dir.mkdir(parents=True, exist_ok=True)
    
    # Convert to dictionary
    transcript_data = dict(vars(settings.transcripts))
    # Handle nested proxy settings
    if hasattr(settings.transcripts, 'proxy'):
        transcript_data['proxy'] = vars(settings.transcripts.proxy)

    data = {
        'ui': vars(settings.ui),
        'cache': vars(settings.cache),
        'transcripts': transcript_data,
        'youtube': vars(settings.youtube),
        'mcp': vars(settings.mcp),
        'commands': dict(settings.commands),
    }
    
    # Save to file
    config_path = config_dir / "config.yaml"
    with open(config_path, 'w') as f:
        yaml.dump(data, f, default_flow_style=False, sort_keys=False)


# Maps a `:set` key to the config-file section it is stored under.
_USER_SETTING_SECTIONS = {
    "transcript_command": "transcripts",
}


def save_user_setting(key: str, value: Any, config_dir: Optional[Path] = None) -> None:
    """Persist a single setting to the user config YAML, merging (not overwriting).

    Used by the runtime `:set` command so a one-off tweak doesn't rewrite every
    default. Known keys (e.g. transcript_command) are stored under their section
    so they load back correctly, as is a dotted key (``transcripts.proxy.enabled``).
    ``commands.<name>`` stores a bare-string template in
    the ``commands:`` map; a long-form (mapping) entry is refused, never overwritten.

    Raises (and leaves the file untouched) when the existing config cannot be parsed.
    """
    if config_dir is None:
        config_dir = paths.config_dir()
    config_dir.mkdir(parents=True, exist_ok=True)
    config_path = config_dir / "config.yaml"

    data: Dict[str, Any] = {}
    if config_path.exists():
        # A parse error propagates: rewriting a config we could not read would drop every key.
        with open(config_path) as f:
            data = yaml.safe_load(f) or {}

    section = _USER_SETTING_SECTIONS.get(key)
    if key.startswith("commands."):
        name = key[len("commands."):].strip().lower()
        if not name:
            raise ValueError("commands.<name>: the command name is empty")
        commands = data.get("commands")  # optional section; YAML `commands:` alone is None
        if commands is None:
            commands = data["commands"] = {}
        elif not isinstance(commands, dict):
            raise ValueError("config.yaml 'commands:' is not a mapping; fix it by hand")
        # from_dict lowercases names, so drop case variants (`DL:`) rather than leave duplicates.
        variants = [k for k in commands if str(k).strip().lower() == name]
        if any(isinstance(commands[k], dict) for k in variants):
            raise ValueError(f"commands.{name} is a long-form entry; edit it in config.yaml")
        for k in variants:
            del commands[k]
        commands[name] = value
    elif section:
        data.setdefault(section, {})[key] = value
    elif "." in key:
        # A dotted settings key (`transcripts.proxy.enabled`) nests under its sections.
        *path, name = key.split(".")
        node = data
        for part in path:
            child = node.get(part)
            if child is None:
                child = node[part] = {}
            elif not isinstance(child, dict):
                raise ValueError(f"config.yaml '{part}:' is not a mapping; fix it by hand")
            node = child
        node[name] = value
    else:
        data[key] = value

    with open(config_path, 'w') as f:
        yaml.dump(data, f, default_flow_style=False, sort_keys=False)