"""escape_markup: show user, title and caption text literally in widgets that parse markup
(toasts, the status bar, Static/Label, ConfirmationModal)."""

try:
    import textual.markup  # noqa: F401  Textual >= 2 parses its own markup
except ImportError:  # Textual < 2 parses Rich markup, whose tags start lowercase only
    from rich.markup import escape as escape_markup
else:
    def escape_markup(text: str) -> str:
        """Escape EVERY '[' so Textual shows text literally. textual.markup.escape skips a
        '[' before a capital, so '[Music]' would be read as a tag and vanish; Textual ignores
        a backslash before anything but '['."""
        return text.replace("[", "\\[")
