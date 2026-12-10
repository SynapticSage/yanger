"""Settings management for YouTube Ranger.

Handles loading and merging configuration from multiple sources.
"""
# Created: 2025-08-03

import logging
import os
from pathlib import Path
from typing import Dict, Any, Optional
import yaml
from dataclasses import dataclass, field

logger = logging.getLogger(__name__)


@dataclass
class UISettings:
    """UI-related settings."""
    colorscheme: str = "default"
    show_hidden: bool = False  # Show private playlists
    preview_lines: int = 10
    column_ratios: list = field(default_factory=lambda: [0.3, 0.4, 0.3])
    show_icons: bool = True
    confirm_delete: bool = True
    auto_refresh: bool = False
    refresh_interval: int = 300  # seconds


@dataclass
class KeybindingSettings:
    """Keybinding configuration."""
    quit: list = field(default_factory=lambda: ['q', 'Q'])
    help: list = field(default_factory=lambda: ['?'])
    command: list = field(default_factory=lambda: [':'])
    search: list = field(default_factory=lambda: ['/'])
    
    # Navigation
    up: list = field(default_factory=lambda: ['k'])
    down: list = field(default_factory=lambda: ['j'])
    left: list = field(default_factory=lambda: ['h'])
    right: list = field(default_factory=lambda: ['l'])
    top: list = field(default_factory=lambda: ['g', 'g'])
    bottom: list = field(default_factory=lambda: ['G'])
    
    # Selection
    mark: list = field(default_factory=lambda: [' '])  # space
    visual: list = field(default_factory=lambda: ['v'])
    unselect_all: list = field(default_factory=lambda: ['u', 'v'])
    invert_selection: list = field(default_factory=lambda: ['V'])
    
    # Operations
    copy: list = field(default_factory=lambda: ['y', 'y'])
    cut: list = field(default_factory=lambda: ['d', 'd'])
    paste: list = field(default_factory=lambda: ['p', 'p'])
    delete: list = field(default_factory=lambda: ['d', 'D'])
    rename: list = field(default_factory=lambda: ['c', 'w'])
    
    # Playlist operations
    new_playlist: list = field(default_factory=lambda: ['g', 'n'])
    delete_playlist: list = field(default_factory=lambda: ['g', 'd'])
    refresh: list = field(default_factory=lambda: ['g', 'r'])
    refresh_all: list = field(default_factory=lambda: ['g', 'R'])


@dataclass
class CacheSettings:
    """Cache-related settings."""
    enabled: bool = True
    persistent: bool = True  # Use persistent SQLite cache
    directory: str = ".cache/yanger"  # Relative to home directory
    ttl_days: int = 7  # Time-to-live in days
    auto_cleanup: bool = True  # Automatically clean expired entries
    max_size_mb: int = 100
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
    store_in_db: bool = True  # Store in SQLite database
    store_compressed: bool = True  # Compress transcripts in DB (gzip)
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
    # Empty = let auth.resolve_*_file() pick the canonical ~/.config/yanger
    # location (with legacy fallbacks). A non-empty value here would be treated
    # as an explicit override and bypass that single-source resolution.
    client_secrets_file: str = ""
    token_file: str = ""
    max_results_per_page: int = 50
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
    keybindings: KeybindingSettings = field(default_factory=KeybindingSettings)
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
        
        # Update keybindings
        if 'keybindings' in data:
            for key, value in data['keybindings'].items():
                if hasattr(settings.keybindings, key):
                    # Ensure keybindings are lists
                    if isinstance(value, str):
                        value = [value]
                    setattr(settings.keybindings, key, value)
        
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
        for section in ['ui', 'keybindings', 'cache', 'transcripts', 'youtube', 'mcp']:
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


def load_settings(config_dir: Optional[Path] = None) -> Settings:
    """Load settings from configuration files.
    
    Loads from multiple sources in order of precedence:
    1. Default settings (built-in)
    2. System config file
    3. User config file
    4. Environment variables
    
    Args:
        config_dir: Optional config directory override
        
    Returns:
        Merged Settings object
    """
    # Load .env files so env-var overrides below (and resolve_transcript_command)
    # see them. User config .env wins over a project-local .env; neither overrides
    # variables already exported in the shell (load_dotenv default).
    from dotenv import load_dotenv
    load_dotenv(Path.home() / ".config" / "yanger" / ".env")
    load_dotenv()

    settings = Settings()

    # Determine config directory
    if config_dir is None:
        config_dir = Path.home() / ".config" / "yanger"

    # Load system default config
    default_config_path = Path(__file__).parent.parent.parent.parent / "config" / "default_config.yaml"
    if default_config_path.exists():
        try:
            with open(default_config_path) as f:
                data = yaml.safe_load(f)
                if data:
                    settings = Settings.from_dict(data)
        except Exception as e:
            # Route to stderr via logging: stdout is the MCP JSON-RPC channel.
            logger.warning(f"Failed to load default config: {e}")

    # Load user config
    user_config_path = config_dir / "config.yaml"
    if user_config_path.exists():
        try:
            with open(user_config_path) as f:
                data = yaml.safe_load(f)
                if data:
                    user_settings = Settings.from_dict(data)
                    settings.merge(user_settings)
        except Exception as e:
            logger.warning(f"Failed to load user config: {e}")

    # Override with environment variables
    if api_key := os.environ.get('YOUTUBE_API_KEY'):
        settings.youtube.api_key = api_key

    # NB: YANGER_CACHE_DIR is honored by cache.default_cache_dir() (the single resolver used by
    # PersistentCache + `reset`), not here — it used to be assigned to settings.cache.directory,
    # which nothing ever read, so the env var was silently dead.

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
        config_dir = Path.home() / ".config" / "yanger"
    
    # Ensure directory exists
    config_dir.mkdir(parents=True, exist_ok=True)
    
    # Convert to dictionary
    transcript_data = dict(vars(settings.transcripts))
    # Handle nested proxy settings
    if hasattr(settings.transcripts, 'proxy'):
        transcript_data['proxy'] = vars(settings.transcripts.proxy)

    data = {
        'ui': vars(settings.ui),
        'keybindings': vars(settings.keybindings),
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
        config_dir = Path.home() / ".config" / "yanger"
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