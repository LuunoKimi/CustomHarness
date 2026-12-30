"""Transcript recording, hover backdrops, and in-app scrollback.

The main terminal screen keeps normal scrollback for terminal emulators, while
this module records every Rich console print so the harness can:

* draw a hover window over a faithful copy of the current page without hiding
  the background (alternate screen replay);
* open a full-screen scroll view over the transcript from mouse-wheel or
  PageUp input, with a clickable ``Latest message ↓`` button that returns to
  the live view.
"""

from __future__ import annotations

import io
import signal
import sys
from typing import Any

from rich.cells import cell_len
from rich.console import Console

_PRINT_KWARGS = {
    "sep",
    "end",
    "style",
    "justify",
    "overflow",
    "no_wrap",
    "emoji",
    "markup",
    "highlight",
    "width",
    "height",
    "crop",
    "soft_wrap",
    "new_line_start",
}


class TranscriptLog:
    """Ordered record of Rich console prints with width-aware rendering."""

    def __init__(self) -> None:
        self.entries: list[tuple[tuple[Any, ...], dict[str, Any]]] = []
        self.version = 0
        self.enabled = True
        self._cache_width = 0
        self._cache_version = -1
        self._cache_parts: list[list[str]] = []

    def record(self, objects: tuple[Any, ...], kwargs: dict[str, Any]) -> None:
        if not self.enabled:
            return
        clean = {key: value for key, value in kwargs.items() if key in _PRINT_KWARGS}
        self.entries.append((objects, clean))
        if len(self.entries) > 20000:
            del self.entries[: len(self.entries) - 20000]
        self.version += 1
        self._cache_version = -1

    def clear(self) -> None:
        self.entries.clear()
        self.version += 1
        self._cache_version = -1
        self._cache_parts = []

    def lines(self, ui: Any, width: int) -> list[str]:
        """Render the recorded entries as ANSI lines at ``width`` columns."""
        width = max(20, int(width))
        if self._cache_version == self.version and self._cache_width == width:
            return [line for part in self._cache_parts for line in part]
        color_system = ui.console.color_system if ui.use_color else None
        console = Console(
            file=io.StringIO(),
            width=width,
            force_terminal=bool(ui.use_color),
            color_system=color_system,
            legacy_windows=False,
            highlight=False,
            emoji=False,
            soft_wrap=False,
        )
        parts: list[list[str]] = []
        for objects, kwargs in self.entries:
            start = len(console.file.getvalue())
            try:
                console.print(*objects, **kwargs)
            except Exception:
                continue
            chunk = console.file.getvalue()[start:]
            if not chunk:
                parts.append([])
                continue
            chunk = chunk.replace("\r\n", "\n").replace("\r", "\n")
            if chunk.endswith("\n"):
                chunk = chunk[:-1]
            parts.append(chunk.split("\n") if chunk else [""])
        self._cache_width = width
        self._cache_version = self.version
        self._cache_parts = parts
        return [line for part in parts for line in part]


class RecordingConsole(Console):
    """Rich console that records prints into a :class:`TranscriptLog`."""

    def __init__(self, transcript: TranscriptLog, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self._transcript = transcript

    def print(self, *objects: Any, **kwargs: Any) -> None:
        try:
            if self._transcript is not None:
                self._transcript.record(objects, kwargs)
        except Exception:
            pass
        super().print(*objects, **kwargs)


def _paint_rows(
    lines: list[str],
    width: int,
    height: int,
    *,
    top: int = 1,
    clear: bool = True,
) -> str:
    parts: list[str] = []
    if clear:
        parts.append("\x1b[0m")
    for row in range(1, height + 1):
        line = lines[row - 1] if row - 1 < len(lines) else ""
        parts.append(f"\x1b[{top + row - 1};1H")
        if line:
            parts.append(line)
        parts.append("\x1b[K")
    return "".join(parts)


def backdrop_sequence(ui: Any, width: int, height: int) -> str:
    """Return ANSI rows that recreate the current page from the transcript."""
    lines = ui.transcript.lines(ui, width)
    if len(lines) > height:
        lines = lines[-height:]
    return _paint_rows(lines, width, height)


def run_scroll_overlay(ui: Any, initial_offset: int = 3) -> None:
    """Show a full-screen scrollable transcript view until returning to latest.

    Scroll offset counts lines above the bottom. Wheel up/down and p/arrow keys
    navigate; clicking the bottom-right ``Latest message ↓`` chip or pressing
    End/Esc returns to the live view.
    """
    from .lineedit import _Terminal
    from .ui import terminal_size

    width, height = terminal_size((80, 24))
    width, height = max(20, width), max(6, height)
    if len(ui.transcript.lines(ui, width)) <= height:
        return
    try:
        term = _Terminal(sys.stdin.fileno(), sys.stdout)
        term.open()
    except Exception:
        return
    resized = False
    previous_winch: Any = None
    winch_installed = False
    if hasattr(signal, "SIGWINCH"):
        def _on_winch(_signum: int, _frame: Any) -> None:
            nonlocal resized
            resized = True

        try:
            previous_winch = signal.getsignal(signal.SIGWINCH)
            signal.signal(signal.SIGWINCH, _on_winch)
            winch_installed = True
        except (ValueError, OSError):
            winch_installed = False

    offset = max(0, int(initial_offset))
    button_hitbox: tuple[int, int, int] | None = None

    def paint() -> None:
        nonlocal button_hitbox, width, height
        lines = ui.transcript.lines(ui, width)
        total = len(lines)
        max_offset = max(0, total - height)
        offset_clamped = max(0, min(offset, max_offset))
        start = max(0, total - height - offset_clamped)
        visible = lines[start : start + height]
        parts = ["\x1b[?25l"]
        parts.append(_paint_rows(visible, width, height, clear=False))
        if offset_clamped > 0:
            label = " Latest message ↓ "
            if cell_len(label) <= width:
                col = max(1, width - cell_len(label) + 1)
                parts.append(
                    f"\x1b[{height};{col}H\x1b[7m\x1b[1m{label}\x1b[0m"
                )
                button_hitbox = (height, col, width)
            else:
                button_hitbox = None
        else:
            button_hitbox = None
        term.write("".join(parts))

    try:
        term.write("\x1b[?1049h\x1b[?25l\x1b[?1000h\x1b[?1006h\x1b[?2004l")
        paint()
        while True:
            if resized:
                resized = False
                width, height = terminal_size((80, 24))
                width, height = max(20, width), max(6, height)
                paint()
            key = term.read_key(0.12)
            if key is None:
                continue
            size = terminal_size((80, 24))
            size = (max(20, size[0]), max(6, size[1]))
            if size != (width, height):
                width, height = size
                paint()
            kind = key.kind
            lines = ui.transcript.lines(ui, width)
            max_offset = max(0, len(lines) - height)
            if kind == "mouse":
                if (
                    button_hitbox is not None
                    and key.button == 0
                    and key.y == button_hitbox[0]
                    and button_hitbox[1] <= key.x <= button_hitbox[2]
                ):
                    break
                if key.button == 64:
                    offset = min(max_offset, offset + 3)
                    paint()
                elif key.button == 65:
                    offset = max(0, offset - 3)
                    if offset <= 0:
                        break
                    paint()
                continue
            if kind in ("up", "k"):
                offset = min(max_offset, offset + 1)
            elif kind in ("pgup", "ctrl-b"):
                offset = min(max_offset, offset + max(1, height - 1))
            elif kind == "home":
                offset = max_offset
            elif kind in ("down", "j"):
                offset = max(0, offset - 1)
                if offset <= 0:
                    break
            elif kind in ("pgdn", "space"):
                offset = max(0, offset - max(1, height - 1))
                if offset <= 0:
                    break
            elif kind == "end":
                break
            elif kind in ("esc", "ctrl-c", "q", "enter"):
                break
            elif kind in ("char", "paste"):
                break
            if max_offset <= 0:
                break
            paint()
    finally:
        if winch_installed:
            try:
                signal.signal(signal.SIGWINCH, previous_winch)
            except (ValueError, OSError):
                pass
        term.write("\x1b[0m\x1b[?1000l\x1b[?1006l\x1b[?25h\x1b[?1049l")
        term.close()
