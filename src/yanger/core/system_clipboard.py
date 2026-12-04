"""Put text on the OS clipboard, so `yn` / `yp` output pastes into a shell.

Tries the platform's clipboard command. When none is installed, `copy_text` raises
ClipboardUnavailable and the caller falls back to the terminal's OSC 52 escape, which works
only where the terminal allows it, so the caller must say which route it took.
"""
import shutil
import subprocess
import sys

# In order of preference; the first one on PATH is used.
_COMMANDS = (
    ["pbcopy"],                               # macOS
    ["wl-copy"],                              # Wayland
    ["xclip", "-selection", "clipboard"],     # X11
    ["xsel", "--clipboard", "--input"],       # X11
    ["clip.exe"],                             # Windows, WSL
)


class ClipboardUnavailable(Exception):
    """No clipboard command is installed."""


def copy_text(text: str) -> str:
    """Copy `text` to the clipboard and return the command's name.

    Raises ClipboardUnavailable when no command exists, and RuntimeError when one fails.
    """
    commands = [["pbcopy"]] if sys.platform == "darwin" else _COMMANDS
    for cmd in commands:
        if shutil.which(cmd[0]):
            proc = subprocess.run(cmd, input=text, text=True, capture_output=True, timeout=5)
            if proc.returncode != 0:
                raise RuntimeError(f"{cmd[0]} exited {proc.returncode}: {proc.stderr.strip()}")
            return cmd[0]
    raise ClipboardUnavailable("no clipboard command found (pbcopy, wl-copy, xclip, xsel)")
