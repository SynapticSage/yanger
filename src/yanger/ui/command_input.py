"""Command input widget for YouTube Ranger.

Provides a command line interface similar to vim/ranger.
"""
# Modified: 2025-08-08

from typing import Callable, Iterable, Optional, List
import shlex
import logging

from textual.app import ComposeResult
from textual.containers import Container
from textual.widgets import Input, Static
from textual import events
from textual.suggester import Suggester

from ..config import settable
from ..keybindings import registry


logger = logging.getLogger(__name__)


class CommandSuggester(Suggester):
    """Provides command suggestions based on registered commands.

    Completes the verb (``:tra`` -> ``:transcript``) and, given ``run_names``, the custom
    command name after ``:run `` (``:run d`` -> ``:run dl``). ``run_names`` is called on every
    keystroke, so commands added mid-session (``:set commands.<name>``) are offered at once.
    """

    def __init__(self, run_names: Optional[Callable[[], Iterable[str]]] = None) -> None:
        # No cache: the :run registry changes at runtime, and a cached miss would hide new names.
        super().__init__(use_cache=False)
        self.run_names = run_names

    async def get_suggestion(self, value: str) -> Optional[str]:
        """Get suggestion for current input."""
        if not value or not value.startswith(":"):
            return None
            
        # Remove the : prefix
        cmd_text = value[1:].strip()
        if not cmd_text:
            return None
            
        # Split command and args
        parts = cmd_text.split(maxsplit=1)
        if not parts:
            return None
            
        cmd_name = parts[0].lower()

        if cmd_name == "run" and len(parts) == 2:
            # Complete only a single, still-being-typed name token (`:run` takes one name).
            prefix = parts[1]
            if not self.run_names or " " in prefix or value.endswith(" "):
                return None
            try:
                names = sorted(self.run_names())
            except Exception as e:
                # This runs in an Input worker: a raise would exit the app on a keystroke.
                # Offer nothing; `:run` on Enter reports the broken config.
                logger.warning(f":run completion unavailable: {e}")
                return None
            for name in names:
                if name.startswith(prefix) and name != prefix:
                    return value[:len(value) - len(prefix)] + name
            return None

        if cmd_name == "set" and len(parts) == 2:
            # Complete the setting key (the first argument) while it is still being typed.
            prefix = parts[1].lower()
            if " " in prefix or value.endswith(" "):
                return None
            candidates = sorted(set(settable.SETTABLE) | set(settable.SECTIONS))
            for key in candidates:
                if key.startswith(prefix) and key != prefix:
                    return value[:len(value) - len(parts[1])] + key
            return None

        # Find matching commands
        for name, cmd in registry.commands.items():
            if name.startswith(cmd_name) and name != cmd_name:
                # Suggest the full command
                if len(parts) == 1:
                    return ":" + name
                else:
                    # Keep the arguments
                    return ":" + name + " " + parts[1]
                    
        return None


class CommandInput(Container):
    """Command input widget for entering commands."""
    
    DEFAULT_CSS = """
    CommandInput {
        dock: bottom;
        width: 100%;
        height: 3;
        display: none;
        background: $surface;
        padding: 0 1;
    }
    
    CommandInput.visible {
        display: block;
    }
    
    CommandInput > Input {
        width: 100%;
        height: 1;
        color: white !important;
        background: black !important;
        text-style: not dim !important;
        border: none;
    }

    CommandInput > Input:focus {
        /* MUST stay border: none. Textual borders consume one full row top AND bottom,
           so any border inside height:1 leaves 0 content rows — the value text is never
           composited (the "typing is invisible" bug: only border glyphs were painted). */
        border: none;
        color: white !important;
        background: rgb(20, 20, 20) !important;
        text-style: not dim !important;
    }

    /* Target the actual text content area */
    CommandInput Input > .input--placeholder {
        color: gray !important;
    }

    /* NOTE: no .input--cursor override here — a past white-on-white one made the
       character under the cursor invisible. Theme defaults render it correctly. */

    CommandInput Input .input--suggestion {
        color: darkgray !important;
    }
    
    CommandInput .command-hint {
        height: 1;
        color: $text-muted;
        text-align: left;
    }
    """
    
    def __init__(self, 
                 on_submit: Optional[Callable[[str], None]] = None,
                 on_cancel: Optional[Callable[[], None]] = None,
                 run_names: Optional[Callable[[], Iterable[str]]] = None,
                 *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.run_names = run_names
        self.on_submit_callback = on_submit
        self.on_cancel_callback = on_cancel
        self.command_history: List[str] = []
        self.history_index = -1
        self.input_widget: Optional[Input] = None
        self.hint_widget: Optional[Static] = None
        
    def compose(self) -> ComposeResult:
        """Create command input layout."""
        self.input_widget = Input(
            placeholder="Enter command...",
            suggester=CommandSuggester(run_names=self.run_names),
            id="command-input-field",
            # Focus must NOT select the pre-filled ":" — with select_on_focus the first
            # keystroke replaced it, so submissions lost their ':' prefix and silently
            # failed the startswith(":") gate in on_input_submitted.
            select_on_focus=False,
        )
        # Force dark mode and explicit styles
        self.input_widget.styles.color = "white"
        self.input_widget.styles.background = "black"
        self.input_widget.styles.text_style = "not dim"
        
        self.hint_widget = Static("", classes="command-hint")
        
        yield self.hint_widget
        yield self.input_widget
        
    def show(self, initial_text: str = ":") -> None:
        """Show the command input."""
        self.add_class("visible")
        if self.input_widget:
            self.input_widget.value = initial_text
            # Setting value does not move the cursor: after hide() cleared it, the cursor sat at 0
            # and the next keystrokes went BEFORE the ':' (the submission then failed the gate).
            self.input_widget.cursor_position = len(initial_text)

            # Force styles directly on the Input widget after showing
            self.input_widget.styles.color = "white"
            self.input_widget.styles.background = "rgb(0,0,0)"
            self.input_widget.styles.text_style = "bold"

            self.input_widget.focus()
            self._update_hint(initial_text)

            # Debug: Log actual styles
            logger.debug(f"Input widget value: '{self.input_widget.value}'")
            logger.debug(f"Input color: {self.input_widget.styles.color}")
            logger.debug(f"Input background: {self.input_widget.styles.background}")
            logger.debug(f"Input has focus: {self.input_widget.has_focus}")
            
    def hide(self) -> None:
        """Hide the command input."""
        self.remove_class("visible")
        if self.input_widget:
            self.input_widget.value = ""
        if self.hint_widget:
            self.hint_widget.update("")
            
    def _update_hint(self, value: str) -> None:
        """Update hint based on current input."""
        if not self.hint_widget:
            return
            
        if not value or not value.startswith(":"):
            self.hint_widget.update("")
            return
            
        # Remove : prefix
        cmd_text = value[1:].strip()
        if not cmd_text:
            # Show available commands
            commands = ", ".join(sorted(registry.commands.keys()))
            self.hint_widget.update(f"Commands: {commands}")
            return
            
        # Parse command
        parts = cmd_text.split(maxsplit=1)
        cmd_name = parts[0].lower()
        
        # Find exact or partial match
        exact_match = registry.get_command(cmd_name)
        if exact_match:
            # Show syntax for exact match
            self.hint_widget.update(f"Syntax: {exact_match.syntax}")
        else:
            # Show matching commands
            matches = [name for name in registry.commands.keys() 
                      if name.startswith(cmd_name)]
            if matches:
                self.hint_widget.update(f"Did you mean: {', '.join(matches)}?")
            else:
                self.hint_widget.update("Unknown command")
                
    async def on_input_changed(self, event: Input.Changed) -> None:
        """Handle input changes."""
        if event.input.id == "command-input-field":
            self._update_hint(event.value)
            
    async def on_input_submitted(self, event: Input.Submitted) -> None:
        """Handle command submission."""
        if event.input.id == "command-input-field":
            command = event.value.strip()
            
            if command and command.startswith(":"):
                # Add to history
                if command not in self.command_history:
                    self.command_history.append(command)
                self.history_index = -1
                
                # Execute callback
                if self.on_submit_callback:
                    self.on_submit_callback(command)
                    
            self.hide()
            
    async def on_key(self, event: events.Key) -> None:
        """Handle key events."""
        if event.key == "escape":
            if self.on_cancel_callback:
                self.on_cancel_callback()
            self.hide()
            event.stop()
            
        elif event.key == "up":
            # Navigate command history
            if self.command_history and self.input_widget:
                if self.history_index < len(self.command_history) - 1:
                    self.history_index += 1
                    self.input_widget.value = self.command_history[
                        -(self.history_index + 1)
                    ]
            event.stop()
            
        elif event.key == "down":
            # Navigate command history
            if self.command_history and self.input_widget:
                if self.history_index > 0:
                    self.history_index -= 1
                    self.input_widget.value = self.command_history[
                        -(self.history_index + 1)
                    ]
                elif self.history_index == 0:
                    self.history_index = -1
                    self.input_widget.value = ":"
            event.stop()
            
        elif event.key == "tab":
            # Accept the current auto-suggestion. Textual exposes NO public accessor for the
            # computed suggestion — it lives on the private reactive `_suggestion` (present on
            # every Textual we run: 6.5.0 and 8.2.8). There is no `Input.suggestion`, which is
            # why the old code crashed with AttributeError on any Tab press.
            suggestion = getattr(self.input_widget, "_suggestion", "") if self.input_widget else ""
            if suggestion:
                self.input_widget.value = suggestion
                self.input_widget.cursor_position = len(self.input_widget.value)
            event.stop()


def parse_command(command: str) -> tuple[str, List[str]]:
    """Parse a command string into name and arguments.
    
    Args:
        command: Command string starting with ':'
        
    Returns:
        Tuple of (command_name, arguments)
    """
    if not command or not command.startswith(":"):
        return "", []
        
    # Remove : prefix
    cmd_text = command[1:].strip()
    if not cmd_text:
        return "", []
        
    # Use shlex to properly handle quoted arguments
    try:
        parts = shlex.split(cmd_text)
    except ValueError:
        # Fallback to simple split if shlex fails
        parts = cmd_text.split()
        
    if not parts:
        return "", []
        
    return parts[0].lower(), parts[1:]