"""Persistent prompt dock shown at the bottom while a model is responding.

The dock reserves the bottom four terminal rows with a scroll region (DECSTBM)
so streaming previews, tool output, and replies scroll above it while the input
box stays visible until the response finishes.
"""

from __future__ import annotations

import contextlib
import os
import sys
from typing import Any, Iterator

from .lineedit import (
    DEFAULT_VERSION_LABEL,
    RESET,
    _Terminal,
    _color_code,
    _truncate,
    render_status_line,
)
from .ui import ACCENT, GUTTER, MUTED, UI

DOCK_ROWS = 4


def _terminal_size() -> tuple[int, int] | None:
    try:
        size = os.get_terminal_size(sys.stdout.fileno())
        return size.columns, size.lines
    except OSError:
        try:
            size = os.get_terminal_size()
            return size.columns, size.lines
        except OSError:
            return None


def _query_cursor_row(timeout: float = 0.2) -> int | None:
    try:
        term = _Terminal(sys.stdin.fileno(), sys.stdout)
        term.open()
        try:
            position = term.query_cursor(timeout)
            return position[0] if position is not None else None
        finally:
            term.close()
    except Exception:
        return None


class PromptDock:
    """Draws a fixed input box at the bottom and keeps output above it."""

    def __init__(self, ui: UI) -> None:
        self.ui = ui
        self.enabled = False
        self.width = 80
        self.height = 24
        self.dock_rows = DOCK_ROWS
        self.scroll_bottom = 20
        self._active = False

    def _prepare(self) -> bool:
        if not self.ui.live_enabled:
            return False
        try:
            if not (sys.stdin.isatty() and sys.stdout.isatty()):
                return False
        except Exception:
            return False
        size = _terminal_size()
        if size is None:
            return False
        width, height = size
        if width < 20 or height < DOCK_ROWS + 6:
            return False
        self.width = width
        self.height = height
        self.scroll_bottom = height - self.dock_rows
        return True

    def _rule(self) -> str:
        line = "─" * max(1, self.width)
        code = _color_code(GUTTER, self.ui)
        return code + line + RESET if code else line

    def _status_items(self) -> list[tuple[Any, ...]]:
        callback = getattr(self.ui, "dock_status_items", None)
        if callable(callback):
            try:
                return list(callback())
            except Exception:
                return []
        return []

    def _dock_sequence(self) -> str:
        top = self.scroll_bottom + 1
        input_row = top + 1
        bottom_rule_row = top + 2
        status_row = top + 3

        prompt_code = _color_code(ACCENT, self.ui, bold=True)
        prompt = (prompt_code + "❯ " + RESET) if prompt_code else "❯ "
        muted_code = _color_code(MUTED, self.ui)
        placeholder = _truncate("model responding…", max(0, self.width - 2))
        input_line = prompt + (
            muted_code + placeholder + RESET if muted_code else placeholder
        )
        status_line = render_status_line(
            self.ui,
            self._status_items(),
            self.width,
            DEFAULT_VERSION_LABEL,
        )
        rows = (
            (top, self._rule()),
            (input_row, input_line),
            (bottom_rule_row, self._rule()),
            (status_row, status_line),
        )
        return "".join(
            f"\x1b[{row};1H{content}\x1b[K" for row, content in rows
        )

    def __enter__(self) -> "PromptDock":
        if not self._prepare():
            return self
        row = _query_cursor_row()
        if row is None:
            row = self.height
        row = max(1, min(self.height, row))
        scroll = max(0, row - self.scroll_bottom)
        chunks: list[str] = []
        if scroll:
            chunks.append(f"\x1b[{self.height};1H" + "\n" * scroll)
            row -= scroll
        chunks.append(f"\x1b[1;{self.scroll_bottom}r")
        chunks.append(self._dock_sequence())
        self.output_row = max(1, min(self.scroll_bottom, row))
        chunks.append(f"\x1b[{self.output_row};1H")
        chunks.append("\x1b[?25l")
        try:
            sys.stdout.write("".join(chunks))
            sys.stdout.flush()
            self.ui.reserved_rows = self.dock_rows
            self._active = True
        except Exception:
            self._active = False
            self.ui.reserved_rows = 0
        self.enabled = self._active
        return self

    def __exit__(self, *_exc: Any) -> None:
        if not self._active:
            self.ui.reserved_rows = 0
            return
        try:
            sys.stdout.flush()
            position = _query_cursor_row(0.15)
            output_row = (
                position
                if position is not None
                and 1 <= position <= self.scroll_bottom
                else self.scroll_bottom
            )
            sys.stdout.write(
                "\x1b[r"
                f"\x1b[{self.scroll_bottom + 1};1H\x1b[J"
                f"\x1b[{output_row};1H\x1b[?25h"
            )
            sys.stdout.flush()
        except Exception:
            pass
        finally:
            self.ui.reserved_rows = 0
            self._active = False
            self.enabled = False


@contextlib.contextmanager
def prompt_dock(ui: UI) -> Iterator[PromptDock | None]:
    if getattr(ui, "reserved_rows", 0) > 0:
        yield None
        return
    dock = PromptDock(ui)
    dock.__enter__()
    try:
        yield dock if dock.enabled else None
    finally:
        dock.__exit__(None, None, None)
