"""Persistent, editable prompt dock shown while a model response is running.

The dock reserves the bottom four terminal rows with a scroll region (DECSTBM)
so streaming previews, tool output, and replies scroll above it.  A small raw
input reader keeps the bottom input box editable while the model streams and
while tools run: ``!command`` lines run while the model is still working, and
normal messages (or slash commands) are queued for the next turn.
"""

from __future__ import annotations

import contextlib
import os
import sys
import threading
from typing import Any, Iterator

from .lineedit import (
    DEFAULT_VERSION_LABEL,
    RESET,
    _Terminal,
    _color_code,
    _truncate,
    render_status_line,
)
from .ui import ACCENT, GUTTER, MUTED, TEXT, VIOLET, YELLOW, UI, terminal_size

try:  # POSIX only
    import termios
except ImportError:  # pragma: no cover - non-POSIX platforms
    termios = None  # type: ignore[assignment]

DOCK_ROWS = 4


def _terminal_size() -> tuple[int, int] | None:
    width, height = terminal_size((0, 0))
    if width <= 0 or height <= 0:
        return None
    return width, height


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


class _LockedWriter:
    """Serialize writes from the streaming thread and the dock input thread."""

    def __init__(self, stream: Any, lock: threading.RLock) -> None:
        self._stream = stream
        self._lock = lock

    def write(self, data: str) -> Any:
        with self._lock:
            return self._stream.write(data)

    def flush(self) -> Any:
        with self._lock:
            return self._stream.flush()

    def __getattr__(self, name: str) -> Any:
        return getattr(self._stream, name)


class PromptDock:
    """Editable input box at the bottom; output scrolls above it."""

    def __init__(self, ui: UI) -> None:
        self.ui = ui
        self.enabled = False
        self.width = 80
        self.height = 24
        self.dock_rows = DOCK_ROWS
        self.scroll_bottom = 20
        self.output_row = 1
        self._active = False

        self._write_lock = threading.RLock()
        self._input_lock = threading.Lock()
        self._input_chars: list[str] = []
        self._input_cursor = 0
        self._shell_commands: list[str] = []
        self._commands: list[str] = []

        self._thread: threading.Thread | None = None
        self._stop = threading.Event()
        self._term: _Terminal | None = None
        self._raw_active = False
        self._raw_saved: Any = None
        self._raw_fd: int | None = None
        self._paused = False
        self._background_callback: Any = None

        self._orig_stdout: Any = None
        self._orig_stderr: Any = None
        self._orig_console_file: Any = None
        self._orig_err_file: Any = None

    # -- layout helpers ---------------------------------------------------- #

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

    def _write_raw(self, text: str) -> None:
        if self._orig_stdout is None:
            return
        with self._write_lock:
            try:
                self._orig_stdout.write(text)
                self._orig_stdout.flush()
            except Exception:
                pass

    def _rule(self) -> str:
        line = "─" * max(1, self.width)
        code = _color_code(GUTTER, self.ui)
        return code + line + RESET if code else line

    def _status_items(self) -> list[tuple[Any, ...]]:
        items: list[tuple[Any, ...]] = [("state", "responding…", VIOLET)]
        callback = getattr(self.ui, "dock_status_items", None)
        if callable(callback):
            try:
                items.extend(list(callback()))
            except Exception:
                pass
        with self._input_lock:
            queued = len(getattr(self.ui, "dock_queue", []) or [])
            shells = len(self._shell_commands)
            commands = len(self._commands)
        if queued:
            items.append(("queued", str(queued), YELLOW))
        if commands:
            items.append(("command", str(commands), YELLOW))
        if shells:
            items.append(("shell", str(shells), YELLOW))
        return items

    def _input_text(self) -> tuple[str, int]:
        with self._input_lock:
            return "".join(self._input_chars), self._input_cursor

    def _input_row(self) -> str:
        text, cursor = self._input_text()
        prompt_code = _color_code(ACCENT, self.ui, bold=True)
        muted_code = _color_code(MUTED, self.ui)
        prompt = (prompt_code + "❯ " + RESET) if prompt_code else "❯ "
        budget = max(4, self.width - 2)
        if not text:
            placeholder = "message, /command or !command…"
            placeholder = _truncate(placeholder, max(0, budget - 2))
            cursor_code = _color_code(ACCENT, self.ui, bold=True)
            cur = (cursor_code + "▌" + RESET) if cursor_code else "▌"
            tail = muted_code + " " + placeholder + RESET if muted_code else " " + placeholder
            return prompt + cur + tail
        cursor = max(0, min(cursor, len(text)))
        items = list(text[:cursor]) + ["▌"] + list(text[cursor:])
        if len(items) > budget:
            start = max(0, min(cursor - budget // 2, len(items) - budget))
            items = items[start : start + budget]
            if start > 0:
                items[0] = "…"
            if start + budget < len(text) + 1:
                items[-1] = "…"
        body = ""
        for ch in items:
            if ch == "▌":
                code = _color_code(ACCENT, self.ui, bold=True)
                body += (code + ch + RESET) if code else ch
            elif ch == "…":
                body += (muted_code + ch + RESET) if muted_code else ch
            else:
                body += ch
        return prompt + body

    def _full_sequence(self) -> str:
        top = self.scroll_bottom + 1
        status = render_status_line(
            self.ui,
            self._status_items(),
            self.width,
            DEFAULT_VERSION_LABEL,
        )
        rows = (
            (top, self._rule()),
            (top + 1, self._input_row()),
            (top + 2, self._rule()),
            (top + 3, status),
        )
        return "".join(f"\x1b[{row};1H{content}\x1b[K" for row, content in rows)

    def _redraw_light(self) -> None:
        if not self._active:
            return
        status = render_status_line(
            self.ui,
            self._status_items(),
            self.width,
            DEFAULT_VERSION_LABEL,
        )
        seq = (
            "\x1b7"
            f"\x1b[{self.scroll_bottom + 2};1H{self._input_row()}\x1b[K"
            f"\x1b[{self.scroll_bottom + 4};1H{status}\x1b[K"
            "\x1b8"
        )
        self._write_raw(seq)

    def _check_resize(self) -> None:
        if not self._active:
            return
        size = _terminal_size()
        if size is None:
            return
        width, height = size
        if width < 20 or height < self.dock_rows + 4:
            return
        if width == self.width and height == self.height:
            return
        old_top = self.scroll_bottom + 1
        self.width = width
        self.height = height
        self.scroll_bottom = height - self.dock_rows
        new_top = self.scroll_bottom + 1
        rows: set[int] = set()
        for row in range(old_top, old_top + self.dock_rows):
            if 1 <= row <= height:
                rows.add(row)
        for row in range(new_top, new_top + self.dock_rows):
            if 1 <= row <= height:
                rows.add(row)
        with self._write_lock:
            seq = ["\x1b7", "\x1b[r"]
            for row in sorted(rows):
                seq.append(f"\x1b[{row};1H\x1b[2K")
            seq.append(f"\x1b[1;{self.scroll_bottom}r")
            seq.append(self._full_sequence())
            seq.append("\x1b8")
            self._write_raw("".join(seq))

    # -- writer wrappers --------------------------------------------------- #

    def _install_writers(self) -> None:
        self._orig_stdout = sys.stdout
        self._orig_stderr = sys.stderr
        self._orig_console_file = getattr(self.ui.console, "file", None)
        self._orig_err_file = getattr(self.ui.err_console, "file", None)
        out = _LockedWriter(self._orig_stdout, self._write_lock)
        err = _LockedWriter(self._orig_stderr, self._write_lock)
        sys.stdout = out  # type: ignore[assignment]
        sys.stderr = err  # type: ignore[assignment]
        try:
            self.ui.console.file = out
        except Exception:
            pass
        try:
            self.ui.err_console.file = err
        except Exception:
            pass

    def _restore_writers(self) -> None:
        if self._orig_stdout is not None:
            sys.stdout = self._orig_stdout
        if self._orig_stderr is not None:
            sys.stderr = self._orig_stderr
        if self._orig_console_file is not None:
            try:
                self.ui.console.file = self._orig_console_file
            except Exception:
                pass
        if self._orig_err_file is not None:
            try:
                self.ui.err_console.file = self._orig_err_file
            except Exception:
                pass
        self._orig_stdout = None
        self._orig_stderr = None
        self._orig_console_file = None
        self._orig_err_file = None

    # -- editable input thread -------------------------------------------- #

    def _start_input(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        if termios is None:
            return
        try:
            fd = sys.stdin.fileno()
            if not os.isatty(fd):
                return
            saved = termios.tcgetattr(fd)
            attrs = termios.tcgetattr(fd)
            lflag = attrs[3]
            lflag &= ~(
                termios.ICANON
                | termios.ECHO
                | termios.ECHONL
                | getattr(termios, "IEXTEN", 0)
            )
            lflag |= getattr(termios, "ISIG", 0)
            attrs[3] = lflag
            cc = list(attrs[6])
            cc[termios.VMIN] = 1
            cc[termios.VTIME] = 0
            attrs[6] = cc
            termios.tcsetattr(fd, termios.TCSADRAIN, attrs)
            self._raw_saved = saved
            self._raw_fd = fd
            self._raw_active = True
            self._term = _Terminal(fd, sys.stdout)
        except Exception:
            self._raw_active = False
            self._raw_saved = None
            self._raw_fd = None
            self._term = None
            return
        self._write_raw("\x1b[?2004h")
        self._stop.clear()
        self._thread = threading.Thread(
            target=self._input_loop,
            name="agent-run-dock-input",
            daemon=True,
        )
        self._thread.start()

    def _stop_input(self) -> None:
        self._stop.set()
        thread = self._thread
        if (
            thread is not None
            and thread.is_alive()
            and thread is not threading.current_thread()
        ):
            thread.join(timeout=0.5)
        self._thread = None
        self._term = None
        if self._raw_active:
            self._write_raw("\x1b[?2004l")
            if termios is not None and self._raw_fd is not None and self._raw_saved is not None:
                try:
                    termios.tcsetattr(
                        self._raw_fd, termios.TCSADRAIN, self._raw_saved
                    )
                except Exception:
                    pass
            self._raw_active = False
            self._raw_saved = None
            self._raw_fd = None

    def _input_loop(self) -> None:
        while not self._stop.is_set() and self._term is not None:
            try:
                self._check_resize()
                key = self._term.read_key(0.12)
            except Exception:
                break
            if key is None or self._stop.is_set():
                continue
            try:
                self._handle_key(key)
            except Exception:
                pass

    def _insert_input(self, text: str) -> None:
        if not text:
            return
        with self._input_lock:
            chars = list(text)
            cursor = max(0, min(self._input_cursor, len(self._input_chars)))
            self._input_chars[cursor:cursor] = chars
            self._input_cursor = cursor + len(chars)

    def _handle_key(self, key: Any) -> None:
        kind = key.kind
        if kind in ("char", "paste"):
            self._insert_input(key.text)
            self._redraw_light()
            return
        if kind == "backspace":
            with self._input_lock:
                if self._input_cursor > 0:
                    del self._input_chars[self._input_cursor - 1]
                    self._input_cursor -= 1
            self._redraw_light()
            return
        if kind == "delete":
            with self._input_lock:
                if self._input_cursor < len(self._input_chars):
                    del self._input_chars[self._input_cursor]
            self._redraw_light()
            return
        if kind == "ctrl-b":
            callback = self._background_callback
            if callable(callback):
                try:
                    callback()
                except Exception:
                    pass
                return
            kind = "left"
        if kind == "left":
            with self._input_lock:
                self._input_cursor = max(0, self._input_cursor - 1)
            self._redraw_light()
            return
        if kind == "right":
            with self._input_lock:
                self._input_cursor = min(
                    len(self._input_chars), self._input_cursor + 1
                )
            self._redraw_light()
            return
        if kind == "home":
            with self._input_lock:
                self._input_cursor = 0
            self._redraw_light()
            return
        if kind == "end":
            with self._input_lock:
                self._input_cursor = len(self._input_chars)
            self._redraw_light()
            return
        if kind == "ctrl-u":
            with self._input_lock:
                if self._input_cursor > 0:
                    del self._input_chars[: self._input_cursor]
                    self._input_cursor = 0
            self._redraw_light()
            return
        if kind == "ctrl-k":
            with self._input_lock:
                if self._input_cursor < len(self._input_chars):
                    del self._input_chars[self._input_cursor :]
            self._redraw_light()
            return
        if kind == "ctrl-w":
            with self._input_lock:
                end = self._input_cursor
                start = end
                while start > 0 and self._input_chars[start - 1].isspace():
                    start -= 1
                while start > 0 and not self._input_chars[start - 1].isspace():
                    start -= 1
                if start < end:
                    del self._input_chars[start:end]
                    self._input_cursor = start
            self._redraw_light()
            return
        if kind == "esc":
            with self._input_lock:
                self._input_chars = []
                self._input_cursor = 0
            self._redraw_light()
            return
        if kind == "enter":
            with self._input_lock:
                text = "".join(self._input_chars).strip()
                self._input_chars = []
                self._input_cursor = 0
            if text:
                if text.startswith("!"):
                    command = text[1:].strip()
                    if command:
                        with self._input_lock:
                            self._shell_commands.append(command)
                elif text.startswith("/") and not text.startswith("//"):
                    with self._input_lock:
                        self._commands.append(text)
                else:
                    queue = getattr(self.ui, "dock_queue", None)
                    if isinstance(queue, list):
                        queue.append(text)
            self._redraw_light()
            return

    def set_background_callback(self, callback: Any) -> Any:
        """Install the Ctrl+B callback used while a foreground command runs."""
        previous = self._background_callback
        self._background_callback = callback
        return previous

    def pause_input(self) -> None:
        """Temporarily release the terminal for an interactive tool prompt."""
        if not self._active or self._paused:
            return
        self._paused = True
        self._stop_input()

    def resume_input(self) -> None:
        if not self._active or not self._paused:
            return
        self._paused = False
        self._start_input()

    def take_shell_commands(self) -> list[str]:
        with self._input_lock:
            commands = list(self._shell_commands)
            self._shell_commands.clear()
            return commands

    def take_commands(self) -> list[str]:
        with self._input_lock:
            commands = list(self._commands)
            self._commands.clear()
            return commands

    # -- enter / exit ------------------------------------------------------ #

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
        chunks.append(self._full_sequence())
        self.output_row = max(1, min(self.scroll_bottom, row))
        chunks.append(f"\x1b[{self.output_row};1H")
        chunks.append("\x1b[?25l")
        try:
            sys.stdout.write("".join(chunks))
            sys.stdout.flush()
            self._install_writers()
            self.ui.reserved_rows = self.dock_rows
            self.ui.dock = self
            draft = str(getattr(self.ui, "dock_draft", "") or "")
            if draft:
                with self._input_lock:
                    self._input_chars = list(draft)
                    self._input_cursor = len(self._input_chars)
                self.ui.dock_draft = ""
            self._active = True
            self._start_input()
            self._redraw_light()
        except Exception:
            self._active = False
            self.ui.reserved_rows = 0
            self.ui.dock = None
            self._restore_writers()
        self.enabled = self._active
        return self

    def __exit__(self, *_exc: Any) -> None:
        if not self._active:
            self.ui.reserved_rows = 0
            if getattr(self.ui, "dock", None) is self:
                self.ui.dock = None
            return
        try:
            self._stop_input()
            self._check_resize()
            with self._input_lock:
                draft = "".join(self._input_chars)
                if draft:
                    self.ui.dock_draft = draft
                self._input_chars = []
                self._input_cursor = 0
                leftover = list(self._shell_commands)
                self._shell_commands.clear()
                leftover_commands = list(self._commands)
                self._commands.clear()
            if leftover or leftover_commands:
                queue = getattr(self.ui, "dock_queue", None)
                if isinstance(queue, list):
                    for command in leftover:
                        queue.append("!" + command)
                    for command in leftover_commands:
                        queue.append(command)
            sys.stdout.flush()
            position = _query_cursor_row(0.15)
            output_row = (
                position
                if position is not None
                and 1 <= position <= self.scroll_bottom
                else self.scroll_bottom
            )
            self._write_raw(
                "\x1b[r"
                f"\x1b[{self.scroll_bottom + 1};1H\x1b[J"
                f"\x1b[{output_row};1H\x1b[?25h"
            )
        except Exception:
            pass
        finally:
            self._restore_writers()
            self.ui.reserved_rows = 0
            if getattr(self.ui, "dock", None) is self:
                self.ui.dock = None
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
