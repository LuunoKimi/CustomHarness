"""Rich UI primitives: consoles, palette, logo, gutters, and live previews."""

from __future__ import annotations

import json
import os
import re
import sys
import time
from typing import Any

from rich.cells import cell_len
from rich.console import Console, Group, RenderableType, RenderResult
from rich.segment import Segment
from rich.style import Style
from rich.text import Text


# --------------------------------------------------------------------------- #
# Palette (Tokyo Night-ish; Rich downgrades automatically on limited terminals)
# --------------------------------------------------------------------------- #

ACCENT = "#7aa2f7"
VIOLET = "#bb9af7"
CYAN = "#7dcfff"
GREEN = "#9ece6a"
YELLOW = "#e0af68"
RED = "#f7768e"
MUTED = "#7a84ad"
GUTTER = "#414868"
THINK_GUTTER = "#565f89"
TEXT = "#c0caf5"

try:
    from pygments.styles import get_all_styles as _get_all_styles

    _available_styles = set(_get_all_styles())
except Exception:  # pragma: no cover - pygments is a rich dependency
    _available_styles = set()

CODE_THEME = next(
    (name for name in ("one-dark", "dracula", "monokai") if name in _available_styles),
    "monokai",
)

try:  # optional: enables line editing, history, and Tab-completion
    import readline
except ImportError:  # pragma: no cover - platform dependent
    readline = None

_READLINE = readline is not None


# --------------------------------------------------------------------------- #
# UI console
# --------------------------------------------------------------------------- #

def terminal_size(
    default: tuple[int, int] = (80, 24),
) -> tuple[int, int]:
    """Return the live terminal (columns, rows), independent of cached env vars."""
    for stream in (sys.stdout, sys.stdin, sys.stderr):
        try:
            fd = stream.fileno()
            size = os.get_terminal_size(fd)
        except (AttributeError, ValueError, OSError):
            continue
        if size.columns > 0 and size.lines > 0:
            return size.columns, size.lines
    try:
        size = os.get_terminal_size()
        if size.columns > 0 and size.lines > 0:
            return size.columns, size.lines
    except (AttributeError, ValueError, OSError):
        pass
    return default


class UI:
    """Owns the Rich consoles and the small set of styled output helpers."""

    def __init__(self, no_color: bool = False, theme: str | None = None) -> None:
        from .theme import apply_theme, load_theme_name

        self.theme = apply_theme(theme if theme is not None else load_theme_name())
        extra: dict[str, Any] = {"color_system": None} if no_color else {}
        # Hide stale COLUMNS/LINES from Rich so every render uses the live
        # terminal size, but keep TERM, COLORTERM and NO_COLOR so Rich detects
        # the real color system (truecolor / 256 / standard) and honors NO_COLOR.
        environ = {
            key: value
            for key, value in os.environ.items()
            if key not in ("COLUMNS", "LINES")
        }
        from .transcript import RecordingConsole, TranscriptLog

        self.transcript = TranscriptLog()
        self.console = RecordingConsole(
            self.transcript,
            highlight=False,
            emoji=False,
            soft_wrap=False,
            _environ=environ,
            **extra,
        )
        self.err_console = RecordingConsole(
            self.transcript,
            stderr=True,
            highlight=False,
            emoji=False,
            soft_wrap=False,
            _environ=environ,
            **extra,
        )
        self.live_enabled = bool(
            self.console.is_terminal and not self.console.is_dumb_terminal
        )
        self.use_color = bool(
            self.console.color_system is not None
            and self.console.is_terminal
            and not self.console.no_color
        )
        # Rows reserved at the bottom by the persistent prompt dock while a
        # response is streaming; live previews must stay above this region.
        self.reserved_rows = 0
        self.dock = None
        self.dock_queue: list[str] = []
        self.dock_draft = ""
        self.dock_status_items = None
        self.dock_command_entries = None
        self.run_manual_shell = None
        self.landing_top_row: int | None = None

    def set_theme(self, name: str) -> Any:
        """Switch the active palette and return the selected Theme."""
        from .theme import apply_theme

        self.theme = apply_theme(name)
        return self.theme

    # -- output helpers --------------------------------------------------- #

    def print_error(self, message: str) -> None:
        try:
            self.console.file.flush()
        except Exception:
            pass
        self.err_console.print(
            Text.assemble(
                ("✗ ", f"bold {RED}"),
                ("error", f"bold {RED}"),
                (" · ", MUTED),
                (message, TEXT),
            )
        )

    def ok(self, message: str) -> None:
        self.console.print(
            Text.assemble(
                ("✓ ", f"bold {GREEN}"),
                ("ok", f"bold {GREEN}"),
                (" · ", MUTED),
                (message, TEXT),
            )
        )

    def warn(self, message: str) -> None:
        self.console.print(
            Text.assemble(
                ("! ", f"bold {YELLOW}"),
                ("warn", f"bold {YELLOW}"),
                (" · ", MUTED),
                (message, YELLOW),
            )
        )

    def note(self, message: str) -> None:
        self.console.print(
            Text.assemble(("· ", MUTED), (message, MUTED))
        )

    def styled_prompt(self, glyph: str, style: str | None = None) -> str:
        """Return an ANSI-styled input prompt that readline accounts for."""
        text = glyph + " "
        if style is None:
            style = f"bold {ACCENT}" if glyph == "❯" else f"bold {MUTED}"
        if not self.use_color:
            return text
        rendered = Style.parse(style).render(text, color_system=self.console.color_system)
        if _READLINE:
            # RL_PROMPT_START_IGNORE / RL_PROMPT_END_IGNORE
            return "\001" + rendered + "\002"
        return rendered

    def clear_screen(self) -> None:
        """Clear the terminal screen and scrollback when attached to a terminal."""
        if not self.console.is_terminal or self.console.is_dumb_terminal:
            return
        try:
            sys.stdout.write("\x1b[2J\x1b[3J\x1b[H")
            sys.stdout.flush()
        except Exception:
            try:
                self.console.clear()
            except Exception:
                pass

    def logo_rows(self) -> int:
        """Number of terminal rows the gradient block-letter banner occupies."""
        from .brand import load_brand

        banner = load_brand().banner
        lines = logo_lines(banner)
        logo_w = max(cell_len(line) for line in lines)
        return 1 if self.console.width < logo_w + 6 else len(lines)

    def print_logo(self, center: bool = True) -> int:
        """Print the gradient block-letter banner (or a compact fallback).

        Returns the number of lines printed so callers can anchor the landing
        input box directly beneath the title without relying on terminal
        cursor-position reports.
        """
        from .brand import load_brand

        brand = load_brand()
        banner = brand.banner
        lines = logo_lines(banner)
        logo_w = max(cell_len(line) for line in lines)
        width = self.console.width

        def indent_for(content_width: int) -> str:
            if not center:
                return "  "
            return " " * max(0, (width - content_width) // 2)

        printed = 0
        if width < logo_w + 6:
            # One-line gradient wordmark for narrow terminals or long banners.
            label = " ".join(banner.split()) or brand.name
            room = max(4, width - 6)
            if len(label) > room:
                label = label[: room - 1] + "…"
            title = Text(indent_for(cell_len(label) + 2))
            title.append("◆ ", style=f"bold {VIOLET}")
            denom = max(len(label) - 1, 1)
            for idx, ch in enumerate(label):
                title.append(ch, style=f"bold {_gradient_color(idx / denom)}")
            self.console.print(title)
            printed += 1
        else:
            denom = max(logo_w - 1, 1)
            pad = indent_for(logo_w)
            for line in lines:
                text = Text(pad)
                for idx, ch in enumerate(line):
                    if ch == " ":
                        text.append(" ")
                    else:
                        text.append(ch, style=_gradient_color(idx / denom))
                self.console.print(text)
                printed += 1
        return printed

    def print_landing_title(self, box_rows: int) -> int:
        """Print the landing title centered in the terminal.

        ``box_rows`` is the height of the centered input + details block that
        follows the title. Returns the 1-based terminal row where the landing
        input box should start.
        """
        title_rows = self.logo_rows()
        height = terminal_size((80, 24))[1]
        total = title_rows + 1 + max(1, int(box_rows))
        top_pad = max(0, (height - total) // 2)
        for _ in range(top_pad):
            self.console.print()
        printed = self.print_logo(center=True)
        self.console.print()
        return top_pad + printed + 2


# --------------------------------------------------------------------------- #
# Small formatting helpers
# --------------------------------------------------------------------------- #

def short_count(value: int) -> str:
    if value < 1000:
        return str(value)
    thousands = value / 1000.0
    if thousands >= 100:
        return f"{thousands:.0f}k"
    return f"{thousands:.1f}k"


def format_size(num: Any) -> str:
    try:
        value = float(num)
    except (TypeError, ValueError):
        return "?"
    if value <= 0:
        return "?"
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if value < 1024 or unit == "TB":
            return f"{int(value)} B" if unit == "B" else f"{value:.1f} {unit}"
        value /= 1024
    return f"{value:.1f} TB"


def think_label(think: bool | None) -> str:
    if think is None:
        return "auto (model default)"
    return "on" if think else "off"


def think_short(think: bool | None) -> str:
    if think is None:
        return "auto"
    return "on" if think else "off"


def parse_option_value(raw: str) -> Any:
    raw = raw.strip()
    if not raw:
        return ""
    try:
        return json.loads(raw)
    except json.JSONDecodeError:
        return raw


def continues_on_next_line(line: str) -> bool:
    """True when the line ends with an odd number of backslashes."""
    stripped = line.rstrip()
    trailing = len(stripped) - len(stripped.rstrip("\\"))
    return trailing % 2 == 1


def collapse_lines(
    text: str, console: Console, width: int, max_lines: int = 5
) -> tuple[str, int]:
    """Fit wrapped text into ``max_lines`` lines for a collapsed preview.

    Returns ``(shown, hidden)``: ``shown`` is the wrapped text that fits (using
    at most ``max_lines - 1`` lines when there is more to show), and ``hidden``
    is the number of wrapped lines omitted. When the whole text fits,
    ``shown`` is the original text and ``hidden`` is 0.
    """
    stripped = text.rstrip("\n")
    if not stripped:
        return "", 0
    wrapped = Text(stripped).wrap(console, max(1, width))
    if len(wrapped) <= max_lines:
        return stripped, 0
    keep = max(1, max_lines - 1)
    shown = "\n".join(line.plain for line in wrapped[:keep])
    return shown, len(wrapped) - keep


def tail_text(text: str, limit: int = 1800) -> str:
    """Return the tail of text, trimmed to start at a line boundary."""
    if len(text) <= limit:
        tail = text
    else:
        tail = text[-limit:]
        newline = tail.find("\n")
        if newline != -1 and newline + 1 < len(tail):
            tail = tail[newline + 1 :]
    return tail.rstrip("\n")


THINKING_DONE_PREFIX = "✻ thinking"
THINK_SPINNER = "✶✸✹✺✻✺✹✸"


def thinking_header(
    active: bool = False,
    started: float | None = None,
    label: str = "thinking",
) -> Text:
    """Header for a reasoning block.

    While a model streams its reasoning this shows an animated starburst and
    elapsed time; after completion it leaves a quiet marker so the finished
    transcript stays easy to scan.
    """
    line = Text()
    if active:
        base = started if started is not None else time.monotonic()
        elapsed = max(time.monotonic() - base, 0.0)
        glyph = THINK_SPINNER[int(elapsed * 8) % len(THINK_SPINNER)]
        line.append(glyph + " ", style=f"bold {VIOLET}")
        line.append(f"{label}…", style=f"bold italic {VIOLET}")
        line.append(f"  {elapsed:.1f}s", style=MUTED)
    else:
        line.append("✻ ", style=f"bold {VIOLET}")
        line.append("thinking", style=f"italic {VIOLET}")
    return line


def output_header(label: str = "response") -> Text:
    """Header separating a model answer from its reasoning block."""
    shown = label[:1].upper() + label[1:] if label else label
    line = Text()
    line.append("◆ ", style=f"bold {VIOLET}")
    line.append(shown, style=f"bold {ACCENT}")
    return line


def assistant_header(model: str, provider: str | None = None) -> Text:
    line = Text()
    line.append("● ", style=f"bold {ACCENT}")
    line.append(model or "(no model)", style=f"bold {ACCENT}")
    if provider:
        line.append("  ·  ", style=MUTED)
        line.append(str(provider), style=MUTED)
    return line


def user_line(text: str) -> Text:
    """A readable prompt echo line for the transcript."""
    line = Text()
    line.append("❯ ", style=f"bold {ACCENT}")
    line.append(text, style=TEXT)
    return line


_TOOL_STYLES: dict[str, tuple[str, str, str]] = {
    "run_command": ("⚡", "Bash", "CYAN"),
    "read_file": ("◉", "Read", "GREEN"),
    "write_file": ("✎", "Write", "YELLOW"),
    "edit_file": ("✎", "Edit", "YELLOW"),
    "list_dir": ("▸", "List", "CYAN"),
    "glob_files": ("◇", "Glob", "CYAN"),
    "grep_files": ("⌕", "Grep", "CYAN"),
    "web_search": ("⊕", "Web search", "VIOLET"),
    "web_fetch": ("⇣", "Fetch", "VIOLET"),
    "ask_user": ("?", "Ask", "YELLOW"),
    "subagent": ("✦", "Subagent", "VIOLET"),
    "skill": ("✧", "Skill", "CYAN"),
    "job_output": ("▤", "Job output", "CYAN"),
    "kill_job": ("■", "Kill job", "RED"),
}


def tool_meta(name: str) -> tuple[str, str, str]:
    """Return (icon, friendly label, active palette color) for a tool."""
    icon, label, color_name = _TOOL_STYLES.get(
        name, ("⚙", name.replace("_", " ").title() or "Tool", "CYAN")
    )
    color = globals().get(color_name, ACCENT)
    return icon, label, color


def tool_label(name: str) -> str:
    return tool_meta(name)[1]


def tool_color(name: str) -> str:
    return tool_meta(name)[2]


def tool_call_line(name: str, summary: str = "") -> Text:
    icon, label, color = tool_meta(name)
    line = Text("  ")
    line.append(icon + " ", style=f"bold {color}")
    line.append(label, style=f"bold {color}")
    line.append(" · ", style=MUTED)
    line.append(name, style=MUTED)
    if summary:
        line.append("  ", style="")
        line.append(summary, style=f"bold {TEXT}")
    return line


def tool_status_line(ok: bool, text: str) -> Text:
    line = Text("  ⎿  ")
    line.append("✓ " if ok else "✗ ", style=f"bold {GREEN if ok else RED}")
    line.append(text, style=MUTED if ok else RED)
    return line


def tool_denied_line(name: str) -> Text:
    line = Text("  ⎿  ")
    line.append("⊘ ", style=f"bold {YELLOW}")
    line.append(f"{name} denied", style=YELLOW)
    return line


def _tool_preview_lines(name: str) -> int:
    if name in ("read_file", "web_search"):
        return 10
    if name in ("web_fetch", "grep_files", "glob_files", "subagent"):
        return 8
    return 8


def _clip_line(line: str, limit: int = 240) -> str:
    return line if len(line) <= limit else line[: limit - 1] + "…"


def _read_result_body(lines: list[str], limit: int) -> RenderableType:
    body = Text()
    shown = lines[:limit]
    for index, raw in enumerate(shown):
        if index:
            body.append("\n")
        clipped = _clip_line(raw)
        match = re.match(r"^(\s*\d+)\|(.*)$", clipped)
        if match:
            body.append(match.group(1), style=CYAN)
            body.append("│", style=GUTTER)
            body.append(match.group(2), style=TEXT)
        elif clipped.startswith("…"):
            body.append(clipped, style=f"italic {YELLOW}")
        else:
            body.append(clipped, style=TEXT)
    if len(lines) > limit:
        body.append(f"\n… (+{len(lines) - limit} more lines)", style=f"italic {MUTED}")
    return body


def _web_search_body(lines: list[str], limit: int) -> RenderableType:
    body = Text()
    header = ""
    start = 0
    if lines and lines[0].startswith("web results"):
        header = lines[0]
        start = 1
    results: list[dict[str, str]] = []
    current: dict[str, str] | None = None
    for raw in lines[start:]:
        line = raw.strip()
        if not line:
            continue
        match = re.match(r"^(\d+)\.\s+(.*)$", line)
        if match:
            current = {"num": match.group(1), "title": match.group(2), "url": "", "snippet": ""}
            results.append(current)
            continue
        if current is None:
            continue
        if not current["url"] and ("://" in line or line.startswith("http")):
            current["url"] = line
        elif not current["snippet"]:
            current["snippet"] = line
        else:
            current["snippet"] += " " + line
    if not results:
        return _generic_result_body(lines, limit, ok=True)
    if header:
        body.append("⌕ ", style=f"bold {VIOLET}")
        body.append(header.rstrip(":"), style=f"italic {MUTED}")
    shown: list[dict[str, str]] = []
    used = 1 if header else 0
    for item in results:
        cost = 1 + (1 if item["url"] else 0) + (1 if item["snippet"] else 0)
        if shown and used + cost > limit:
            break
        shown.append(item)
        used += cost
    for index, item in enumerate(shown):
        if index or header:
            body.append("\n")
        body.append("  ▸ ", style=f"bold {VIOLET}")
        body.append(f"{item['num']}. ", style=f"bold {ACCENT}")
        body.append(_clip_line(item["title"], 180), style=f"bold {TEXT}")
        if item["url"]:
            body.append("\n    " + _clip_line(item["url"], 220), style=CYAN)
        if item["snippet"]:
            body.append("\n    " + _clip_line(item["snippet"], 220), style=MUTED)
    hidden = len(results) - len(shown)
    if hidden > 0:
        body.append(f"\n… (+{hidden} more result{'s' if hidden != 1 else ''})", style=f"italic {MUTED}")
    return body


def _web_fetch_body(lines: list[str], limit: int) -> RenderableType:
    body = Text()
    header_prefixes = ("title:", "url:", "content-type:", "note:")
    index = 0
    header_rows: list[tuple[str, str]] = []
    while index < len(lines):
        line = lines[index]
        if not line.strip():
            index += 1
            break
        lowered = line.lower()
        matched = next((p for p in header_prefixes if lowered.startswith(p)), None)
        if matched:
            key = matched[:-1]
            header_rows.append((key, line[len(matched):].strip()))
            index += 1
        else:
            break
    for row_index, (key, value) in enumerate(header_rows):
        if row_index:
            body.append("\n")
        body.append(f"{key} ", style=f"bold {VIOLET}")
        style = CYAN if key == "url" else (f"italic {YELLOW}" if key == "note" else TEXT)
        body.append(_clip_line(value, 200), style=style)
    content = lines[index:]
    if content:
        if header_rows:
            body.append("\n")
        budget = max(1, limit - len(header_rows))
        for line_index, raw in enumerate(content[:budget]):
            if line_index:
                body.append("\n")
            clipped = _clip_line(raw)
            if clipped.startswith("…"):
                body.append(clipped, style=f"italic {YELLOW}")
            else:
                body.append(clipped, style=TEXT)
        hidden = len(content) - min(len(content), budget)
        if hidden > 0:
            body.append(f"\n… (+{hidden} more lines)", style=f"italic {MUTED}")
    return body


def _grep_result_body(lines: list[str], limit: int, ok: bool = True) -> RenderableType:
    if not ok:
        return _generic_result_body(lines, limit, ok=False)
    body = Text()
    shown = lines[:limit]
    for index, raw in enumerate(shown):
        if index:
            body.append("\n")
        clipped = _clip_line(raw)
        if clipped.startswith("…"):
            body.append(clipped, style=f"italic {YELLOW}")
            continue
        # tools.py emits "relative/path.py:42: matched line"
        match = re.match(r"^(.+?):(\d+):(.*)$", clipped)
        if match:
            body.append(match.group(1), style=f"bold {CYAN}")
            body.append(":", style=GUTTER)
            body.append(match.group(2), style=YELLOW)
            body.append(":", style=GUTTER)
            body.append(match.group(3), style=TEXT)
        else:
            body.append(clipped, style=TEXT)
    if len(lines) > limit:
        body.append(f"\n… (+{len(lines) - limit} more matches)", style=f"italic {MUTED}")
    return body


def _paths_result_body(lines: list[str], limit: int) -> RenderableType:
    body = Text()
    shown = lines[:limit]
    for index, raw in enumerate(shown):
        if index:
            body.append("\n")
        clipped = _clip_line(raw)
        if clipped.startswith("…"):
            body.append(clipped, style=f"italic {YELLOW}")
            continue
        size_match = re.match(r"^(.*?)\s+(\([\d.]+\s+[KMG]?B\))$", clipped)
        name = size_match.group(1) if size_match else clipped
        size = size_match.group(2) if size_match else ""
        if name.endswith("/"):
            body.append("▸ ", style=f"bold {ACCENT}")
            body.append(name, style=f"bold {CYAN}")
        else:
            body.append("· ", style=MUTED)
            body.append(name, style=TEXT)
        if size:
            body.append("  " + size, style=MUTED)
    if len(lines) > limit:
        body.append(f"\n… (+{len(lines) - limit} more entries)", style=f"italic {MUTED}")
    return body


def _generic_result_body(lines: list[str], limit: int, ok: bool = True) -> RenderableType:
    body = Text()
    shown = lines[:limit]
    style = TEXT if ok else RED
    for index, raw in enumerate(shown):
        if index:
            body.append("\n")
        clipped = _clip_line(raw)
        if clipped.startswith("…"):
            body.append(clipped, style=f"italic {YELLOW}")
        else:
            body.append(clipped, style=style)
    if len(lines) > limit:
        body.append(f"\n… (+{len(lines) - limit} more lines)", style=f"italic {MUTED}")
    return body


def _ansi_command_body(text: str, limit: int) -> RenderableType:
    """Render ANSI command output while keeping the preview compact."""
    lines = text.splitlines()
    if len(lines) <= limit:
        return Text.from_ansi(text)
    clipped = "\n".join(lines[:limit])
    body = Text.from_ansi(clipped)
    if body.plain and not body.plain.endswith("\n"):
        pass
    body.append(f"\n… (+{len(lines) - limit} more lines)", style=f"italic {MUTED}")
    return body


def tool_result_renderable(
    name: str,
    output: str,
    ok: bool = True,
    max_lines: int | None = None,
) -> RenderableType | None:
    """Render a compact, category-aware preview of a tool's output."""
    text = (output or "").rstrip("\n")
    if not text.strip():
        return None
    lines = text.splitlines()
    limit = max(1, max_lines or _tool_preview_lines(name))
    if name == "read_file" and ok:
        body = _read_result_body(lines, limit)
    elif name == "web_search" and ok:
        body = _web_search_body(lines, limit)
    elif name == "web_fetch" and ok:
        body = _web_fetch_body(lines, limit)
    elif name == "grep_files" and ok:
        body = _grep_result_body(lines, limit, ok=ok)
    elif name in ("glob_files", "list_dir") and ok:
        body = _paths_result_body(lines, limit)
    elif name == "run_command" and "\x1b[" in text:
        body = _ansi_command_body(text, limit)
    elif name == "subagent" and ok:
        body = Text()
        start = 0
        if lines and lines[0].startswith("session_id:"):
            body.append("✦ ", style=f"bold {VIOLET}")
            body.append(lines[0], style=CYAN)
            start = 1
            while start < len(lines) and not lines[start].strip():
                start += 1
            if start < len(lines):
                body.append("\n")
        remaining = lines[start:]
        preview = _generic_result_body(remaining, max(1, limit - (1 if start else 0)), ok=ok)
        body.append_text(preview)
        body = body
    else:
        body = _generic_result_body(lines, limit, ok=ok)
    bar_style = GUTTER if ok else RED
    return Gutter(body, bar="│", style=bar_style)


# --------------------------------------------------------------------------- #
# Logo: 5x4 block font, gradient colored per column
# --------------------------------------------------------------------------- #

LOGO_LETTERS: dict[str, list[str]] = {
    "A": [" ██ ", "█  █", "████", "█  █", "█  █"],
    "B": ["███ ", "█  █", "███ ", "█  █", "███ "],
    "C": [" ███", "█   ", "█   ", "█   ", " ███"],
    "D": ["███ ", "█  █", "█  █", "█  █", "███ "],
    "E": ["████", "█   ", "███ ", "█   ", "████"],
    "F": ["████", "█   ", "███ ", "█   ", "█   "],
    "G": [" ███", "█   ", "█ ██", "█  █", " ███"],
    "H": ["█  █", "█  █", "████", "█  █", "█  █"],
    "I": ["███ ", " ██ ", " ██ ", " ██ ", "███ "],
    "J": ["  ██", "   █", "   █", "█  █", " ██ "],
    "K": ["█  █", "█ █ ", "██  ", "█ █ ", "█  █"],
    "L": ["█   ", "█   ", "█   ", "█   ", "████"],
    "M": ["█  █", "████", "████", "█  █", "█  █"],
    "N": ["█  █", "██ █", "█ ██", "█  █", "█  █"],
    "O": [" ██ ", "█  █", "█  █", "█  █", " ██ "],
    "P": ["███ ", "█  █", "███ ", "█   ", "█   "],
    "Q": [" ██ ", "█  █", "█  █", "█ █ ", " █ █"],
    "R": ["███ ", "█  █", "███ ", "█ █ ", "█  █"],
    "S": [" ███", "█   ", " ██ ", "   █", "███ "],
    "T": ["████", " ██ ", " ██ ", " ██ ", " ██ "],
    "U": ["█  █", "█  █", "█  █", "█  █", " ██ "],
    "V": ["█  █", "█  █", "█  █", " ██ ", " ██ "],
    "W": ["█  █", "█  █", "████", "████", "█  █"],
    "X": ["█  █", "█  █", " ██ ", "█  █", "█  █"],
    "Y": ["█  █", "█  █", " ██ ", " ██ ", " ██ "],
    "Z": ["████", "   █", " ██ ", "█   ", "████"],
    "0": [" ██ ", "█  █", "█  █", "█  █", " ██ "],
    "1": [" ██ ", "  █ ", "  █ ", "  █ ", " ███"],
    "2": ["███ ", "   █", " ██ ", "█   ", "████"],
    "3": ["███ ", "   █", " ██ ", "   █", "███ "],
    "4": ["█  █", "█  █", "████", "   █", "   █"],
    "5": ["████", "█   ", "███ ", "   █", "███ "],
    "6": [" ███", "█   ", "███ ", "█  █", " ██ "],
    "7": ["████", "   █", "  █ ", " █  ", " █  "],
    "8": [" ██ ", "█  █", " ██ ", "█  █", " ██ "],
    "9": [" ██ ", "█  █", " ███", "   █", "███ "],
    "-": ["    ", "    ", "████", "    ", "    "],
    "_": ["    ", "    ", "    ", "    ", "████"],
    ".": ["    ", "    ", "    ", "    ", " ██ "],
    "!": [" ██ ", " ██ ", " ██ ", "    ", " ██ "],
    "?": ["███ ", "   █", " ██ ", "    ", " ██ "],
    " ": ["  ", "  ", "  ", "  ", "  "],
}

_GRADIENT_STOPS = (VIOLET, ACCENT, CYAN)


def _hex_to_rgb(value: str) -> tuple[int, int, int]:
    value = value.lstrip("#")
    return int(value[0:2], 16), int(value[2:4], 16), int(value[4:6], 16)


def _lerp_hex(start: str, end: str, t: float) -> str:
    r1, g1, b1 = _hex_to_rgb(start)
    r2, g2, b2 = _hex_to_rgb(end)
    t = min(max(t, 0.0), 1.0)
    r = round(r1 + (r2 - r1) * t)
    g = round(g1 + (g2 - g1) * t)
    b = round(b1 + (b2 - b1) * t)
    return f"#{r:02x}{g:02x}{b:02x}"


def _gradient_color(t: float) -> str:
    t = min(max(t, 0.0), 1.0)
    segments = len(_GRADIENT_STOPS) - 1
    scaled = t * segments
    index = min(int(scaled), segments - 1)
    local = scaled - index
    return _lerp_hex(_GRADIENT_STOPS[index], _GRADIENT_STOPS[index + 1], local)


def logo_lines(text: str | None = None) -> list[str]:
    """Render ``text`` (default: the saved banner header) in the 5-row block font."""
    if text is None:
        from .brand import load_brand

        text = load_brand().banner
    text = " ".join(str(text).upper().split())
    words = text.split(" ")
    word_rows: list[list[str]] = []
    for word in words:
        rows = [""] * 5
        for index, ch in enumerate(word):
            glyph = LOGO_LETTERS.get(ch, LOGO_LETTERS[" "])
            for row in range(5):
                rows[row] += (" " if index else "") + glyph[row]
        word_rows.append(rows)
    return ["   ".join(rows[row] for rows in word_rows) for row in range(5)]


# --------------------------------------------------------------------------- #
# Rich renderables (gutter, live waiting indicator, streaming preview)
# --------------------------------------------------------------------------- #

class Gutter:
    """Render a renderable with a styled vertical bar on the left of each line."""

    def __init__(
        self,
        renderable: RenderableType,
        bar: str = "│",
        style: str = GUTTER,
        max_lines: int | None = None,
    ) -> None:
        self.renderable = renderable
        self.bar = bar
        self.style = style
        self.max_lines = max_lines

    def __rich_console__(self, console: Console, options: Any) -> RenderResult:
        prefix = list(console.render(Text(self.bar + " ", style=self.style, end="")))
        inner_width = max(options.max_width - cell_len(self.bar + " "), 8)
        lines = console.render_lines(
            self.renderable, options.update(width=inner_width), pad=False
        )
        if self.max_lines is not None and len(lines) > self.max_lines:
            lines = lines[-self.max_lines :]
        for line in lines:
            yield from prefix
            yield from line
            yield Segment.line()


SPINNER_FRAMES = "⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏"


class WaitingIndicator:
    """Animated status line with label, optional detail, and elapsed time."""

    def __init__(
        self,
        label: str,
        started: float,
        *,
        icon: str | None = None,
        detail: str = "",
        color: str | None = None,
    ) -> None:
        self.label = label
        self.started = started
        self.icon = icon
        self.detail = detail
        self.color = color or VIOLET

    def __rich_console__(self, console: Console, options: Any) -> RenderResult:
        elapsed = max(time.monotonic() - self.started, 0.0)
        line = Text()
        if self.icon:
            frame = THINK_SPINNER[int(elapsed * 8) % len(THINK_SPINNER)]
            line.append(self.icon + " ", style=f"bold {self.color}")
            line.append(frame + " ", style=f"bold {self.color}")
            line.append(f"{self.label}…", style=f"bold {self.color}")
            if self.detail:
                line.append("  " + self.detail, style=TEXT)
            line.append(f"  {elapsed:.1f}s", style=MUTED)
        else:
            frame = SPINNER_FRAMES[int(elapsed * 10) % len(SPINNER_FRAMES)]
            line.append(frame, style=f"bold {self.color}")
            line.append(f"  {self.label}… ", style=MUTED)
            line.append(f"{elapsed:.1f}s", style=MUTED)
        yield line


class StreamPreview:
    """Live, transient preview shown while a model reply is streaming.

    The live area is deliberately small (a fixed number of trailing lines) so
    it always fits on screen; the complete Markdown reply is committed to the
    scrollback once the reply finishes.
    """

    def __init__(
        self,
        console: Console,
        header: RenderableType,
        started: float,
        show_thinking: bool,
        label: str,
        reserved_rows: int = 0,
    ) -> None:
        self.console = console
        self.header = header
        self.started = started
        self.show_thinking = show_thinking
        self.label = label
        self.reserved_rows = reserved_rows
        self.thinking_tail = ""
        self.content_tail = ""
        self.thinking_started: float | None = None
        self.content_started: float | None = None

    def feed_thinking(self, text: str) -> None:
        if self.thinking_started is None:
            self.thinking_started = time.monotonic()
        self.thinking_tail = (self.thinking_tail + text)[-2400:]

    def feed_content(self, text: str) -> None:
        if self.content_started is None:
            self.content_started = time.monotonic()
        self.content_tail = (self.content_tail + text)[-2400:]

    def _reserved_rows(self) -> int:
        value = self.reserved_rows
        if callable(value):
            try:
                value = value()
            except Exception:
                value = 0
        try:
            return max(0, int(value))
        except (TypeError, ValueError):
            return 0

    def render(self) -> RenderableType:
        height = max(6, (self.console.height or 24) - self._reserved_rows())
        # Keep the live area strictly inside the usable scroll region so
        # thinking, output, and the persistent prompt dock never overlap.
        max_total = max(5, height - 2)
        parts: list[RenderableType] = [Text(""), self.header]
        thinking_text = self.thinking_tail.strip() if self.show_thinking else ""
        content_text = self.content_tail.strip()

        if thinking_text and content_text:
            # Thinking is finished once answer content arrives: collapse it to
            # a compact recap, then draw the answer in its own block below.
            think_lines = 2 if max_total >= 12 else 1
            content_budget = max(2, min(12, max_total - 5 - think_lines))
            parts.append(thinking_header(active=False))
            parts.append(
                Gutter(
                    Text(tail_text(thinking_text), style=f"italic {MUTED}"),
                    bar="┊",
                    style=THINK_GUTTER,
                    max_lines=think_lines,
                )
            )
            parts.append(Text(""))
            parts.append(output_header())
            parts.append(
                Gutter(
                    Text(tail_text(content_text)),
                    bar="│",
                    style=GUTTER,
                    max_lines=content_budget,
                )
            )
        elif content_text:
            content_budget = max(2, min(12, max_total - 3))
            parts.append(output_header())
            parts.append(
                Gutter(
                    Text(tail_text(content_text)),
                    bar="│",
                    style=GUTTER,
                    max_lines=content_budget,
                )
            )
        elif thinking_text:
            think_lines = max(2, min(8, max_total - 3))
            parts.append(
                thinking_header(
                    active=True,
                    started=self.thinking_started or self.started,
                    label=self.label,
                )
            )
            parts.append(
                Gutter(
                    Text(tail_text(thinking_text), style=f"italic {MUTED}"),
                    bar="┊",
                    style=THINK_GUTTER,
                    max_lines=think_lines,
                )
            )
        else:
            parts.append(
                Gutter(
                    WaitingIndicator(
                        self.label,
                        self.started,
                        icon="✦",
                        color=VIOLET,
                    ),
                    bar="│",
                    style=GUTTER,
                )
            )
        return Group(*parts)
