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
    MenuEntry,
    _Terminal,
    _color_code,
    _truncate,
    command_menu_matches,
    render_command_menu,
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

        # Inline slash-command palette, rendered above the dock while active.
        self._menu_mode: str | None = None
        self._menu_entries: list[MenuEntry] = []
        self._menu_index = 0
        self._menu_scroll = 0
        self._menu_shown = 0
        self._menu_top = 0
        self._menu_prefix: str | None = None
        self._menu_suppressed: str | None = None
        self._menu_reserve = 0
        self._mouse_on = False
        self._command_entries: list[MenuEntry] | None = None
        self._resize_pending = False
        self._scroll_request = 0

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
        self.dock_rows = DOCK_ROWS
        self._menu_reserve = 0
        self.scroll_bottom = height - self.dock_rows
        return True

    def _dock_top(self) -> int:
        return self.height - DOCK_ROWS + 1

    def _max_menu_entries(self) -> int:
        # Two frame rows (header + hint) plus at least three output rows.
        return max(1, min(8, self.height - DOCK_ROWS - 5))

    def _enable_mouse(self) -> None:
        if self._mouse_on:
            return
        self._write_raw("\x1b[?1000h\x1b[?1006h")
        self._mouse_on = True

    def _disable_mouse(self) -> None:
        if not self._mouse_on:
            return
        self._write_raw("\x1b[?1000l\x1b[?1006l")
        self._mouse_on = False

    def _all_command_entries(self) -> list[MenuEntry]:
        if self._command_entries is not None:
            return self._command_entries
        entries = getattr(self.ui, "dock_command_entries", None)
        if callable(entries):
            try:
                entries = entries()
            except Exception:
                entries = None
        if entries is None:
            try:
                from .commands import command_menu_entries

                entries = command_menu_entries()
            except Exception:
                entries = []
        self._command_entries = list(entries or [])
        return self._command_entries

    def _menu_lines(self) -> list[str]:
        if self._menu_mode != "command":
            return []
        query, _cursor = self._input_text()
        rows, shown, scroll = render_command_menu(
            self.ui,
            self._menu_entries,
            self._menu_index,
            self._menu_scroll,
            self.width,
            self._max_menu_entries(),
            title="Slash commands",
            hint="↑↓ move · Enter run · Tab insert · Esc close · type to filter",
            query=query,
        )
        self._menu_scroll = scroll
        self._menu_shown = shown
        return rows

    def _menu_sequence(self) -> str:
        if self._menu_mode is None or self._menu_reserve <= 0:
            self._menu_shown = 0
            self._menu_top = 0
            return ""
        rows = self._menu_lines()
        menu_start = self.scroll_bottom + 1
        dock_top = self._dock_top()
        start = dock_top - len(rows)
        by_row: dict[int, str] = {}
        for offset, line in enumerate(rows):
            row = start + offset
            if menu_start <= row < dock_top:
                by_row[row] = line
        seq: list[str] = []
        for row in range(menu_start, dock_top):
            seq.append(f"\x1b[{row};1H{by_row.get(row, '')}\x1b[K")
        self._menu_top = start + 1 if rows else 0
        if not rows:
            self._menu_shown = 0
            self._menu_top = 0
        return "".join(seq)

    def _apply_dock_rows(self, new_rows: int) -> None:
        """Resize the reserved dock region while preserving scrollback."""
        old_rows = self.dock_rows
        if new_rows == old_rows:
            self.ui.reserved_rows = new_rows
            return
        old_scroll = self.height - old_rows
        new_scroll = self.height - new_rows
        grow = new_scroll < old_scroll
        delta = old_scroll - new_scroll if grow else new_scroll - old_scroll
        with self._write_lock:
            seq = ["\x1b7"]
            if grow:
                # Scroll the transcript up so opening the menu does not erase
                # output that was just above the dock.
                seq.append(f"\x1b[{old_scroll};1H" + "\n" * delta)
            seq.append("\x1b[r")
            seq.append(f"\x1b[1;{new_scroll}r")
            # On shrink, the old menu rows become part of the output scroll
            # region; clear them too so a dismissed palette leaves no ghosts.
            clear_from = min(old_scroll, new_scroll) + 1
            for row in range(clear_from, self.height + 1):
                seq.append(f"\x1b[{row};1H\x1b[2K")
            self.dock_rows = new_rows
            self.scroll_bottom = new_scroll
            self.ui.reserved_rows = new_rows
            seq.append(self._full_sequence())
            seq.append("\x1b8")
            if grow and delta > 0:
                seq.append(f"\x1b[{delta}A")
            self._write_raw("".join(seq))

    def _close_command_menu(self) -> None:
        if self._menu_mode is None:
            return
        with self._input_lock:
            self._menu_mode = None
            self._menu_entries = []
            self._menu_index = 0
            self._menu_scroll = 0
            self._menu_shown = 0
            self._menu_top = 0
            self._menu_prefix = None
            self._menu_reserve = 0
        self._apply_dock_rows(DOCK_ROWS)

    def _cancel_menu_state(self) -> None:
        """Forget the menu without drawing (used by resize/exit paths)."""
        with self._input_lock:
            self._menu_mode = None
            self._menu_entries = []
            self._menu_index = 0
            self._menu_scroll = 0
            self._menu_shown = 0
            self._menu_top = 0
            self._menu_prefix = None
            self._menu_suppressed = None
            self._menu_reserve = 0

    def _refresh_command_menu(self) -> None:
        text, _cursor = self._input_text()
        with self._input_lock:
            suppressed = self._menu_suppressed
        if (
            suppressed == text
            or not text.startswith("/")
            or " " in text
            or "\t" in text
        ):
            if self._menu_mode is not None:
                self._close_command_menu()
            return
        entries = command_menu_matches(
            self._all_command_entries(), text, suppressed
        )
        open_now = False
        with self._input_lock:
            if self._menu_mode != "command":
                self._menu_mode = "command"
                self._menu_entries = entries
                self._menu_index = 0
                self._menu_scroll = 0
                self._menu_prefix = text
                open_now = True
            else:
                if self._menu_prefix != text:
                    self._menu_prefix = text
                    self._menu_index = 0
                    self._menu_scroll = 0
                self._menu_entries = entries
                if entries and self._menu_index >= len(entries):
                    self._menu_index = len(entries) - 1
                elif not entries:
                    self._menu_index = 0
        reserve = (
            3
            if not entries
            else 2 + min(len(entries), self._max_menu_entries())
        )
        if open_now:
            self._menu_reserve = reserve
            self._apply_dock_rows(DOCK_ROWS + reserve)
        elif self._menu_mode == "command" and reserve != self._menu_reserve:
            self._menu_reserve = reserve
            self._apply_dock_rows(DOCK_ROWS + reserve)
        self._enable_mouse()

    def _after_edit(self) -> None:
        self._menu_suppressed = None
        self._refresh_command_menu()
        self._redraw_light()

    def _selected_menu_value(self) -> str | None:
        with self._input_lock:
            if self._menu_mode != "command" or not self._menu_entries:
                return None
            index = max(0, min(self._menu_index, len(self._menu_entries) - 1))
            return self._menu_entries[index].value

    def _move_menu(self, delta: int) -> None:
        with self._input_lock:
            if self._menu_mode != "command" or not self._menu_entries:
                return
            self._menu_index = (self._menu_index + delta) % len(self._menu_entries)

    def _submit_text(self, selected: str | None = None) -> None:
        with self._input_lock:
            if selected is None:
                text = "".join(self._input_chars).strip()
            else:
                text = selected.strip()
            self._input_chars = []
            self._input_cursor = 0
            self._menu_suppressed = None
        if self._menu_mode is not None:
            self._close_command_menu()
        if text:
            if text.startswith("!"):
                command = text[1:].strip()
                if command:
                    with self._input_lock:
                        self._shell_commands.append(command)
            elif text.startswith("/") and not text.startswith("//"):
                try:
                    from .commands import is_immediate_dock_command

                    immediate = is_immediate_dock_command(text)
                except Exception:
                    immediate = True
                if immediate:
                    with self._input_lock:
                        self._commands.append(text)
                else:
                    # Deferred commands share the ordered message queue so a
                    # slash command typed before a message still runs first.
                    queue = getattr(self.ui, "dock_queue", None)
                    if isinstance(queue, list):
                        queue.append(text)
                    else:
                        with self._input_lock:
                            self._commands.append(text)
            else:
                queue = getattr(self.ui, "dock_queue", None)
                if isinstance(queue, list):
                    queue.append(text)
        self._redraw_light()

    def _open_selected_in_input(self) -> None:
        selected = self._selected_menu_value()
        if selected is None:
            return
        with self._input_lock:
            self._input_chars = list(selected + " ")
            self._input_cursor = len(self._input_chars)
            self._menu_suppressed = None
        if self._menu_mode is not None:
            self._close_command_menu()
        self._redraw_light()

    def _handle_menu_mouse(self, key: Any) -> bool:
        with self._input_lock:
            if self._menu_mode != "command" or not self._menu_entries:
                return False
            menu_top = self._menu_top
            shown = self._menu_shown
        if menu_top <= 0:
            return False
        # Only react to pointer events over the palette itself (header through
        # footer); wheel/click events elsewhere belong to the terminal/input.
        block_top = menu_top - 1
        block_bottom = menu_top + shown
        if not (block_top <= key.y <= block_bottom):
            return False
        if key.button == 64:  # wheel up
            self._move_menu(-1)
            self._redraw_light()
            return True
        if key.button == 65:  # wheel down
            self._move_menu(1)
            self._redraw_light()
            return True
        if key.button == 0 and shown > 0:
            offset = key.y - menu_top
            if 0 <= offset < shown:
                with self._input_lock:
                    index = self._menu_scroll + offset
                    if not (0 <= index < len(self._menu_entries)):
                        return True
                    self._menu_index = index
                selected = self._selected_menu_value()
                if selected is not None:
                    self._submit_text(selected)
                return True
        return False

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
        top = self._dock_top()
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
        menu = self._menu_sequence()
        return menu + "".join(
            f"\x1b[{row};1H{content}\x1b[K" for row, content in rows
        )

    def _redraw_light(self) -> None:
        if not self._active:
            return
        status = render_status_line(
            self.ui,
            self._status_items(),
            self.width,
            DEFAULT_VERSION_LABEL,
        )
        dock_top = self._dock_top()
        menu = self._menu_sequence() if self._menu_mode is not None else ""
        seq = (
            "\x1b7"
            + menu
            + f"\x1b[{dock_top + 1};1H{self._input_row()}\x1b[K"
            + f"\x1b[{dock_top + 3};1H{status}\x1b[K"
            + "\x1b8"
        )
        self._write_raw(seq)

    def _check_resize(self) -> None:
        if not self._active:
            return
        size = _terminal_size()
        if size is None:
            return
        width, height = size
        if width < 20 or height < DOCK_ROWS + 6:
            self._resize_pending = True
            return
        if (
            width == self.width
            and height == self.height
            and not self._resize_pending
        ):
            return
        self._resize_pending = False
        old_rows = self.dock_rows
        old_top = self.scroll_bottom + 1
        text, _cursor = self._input_text()
        saved_menu_index = self._menu_index
        saved_menu_scroll = self._menu_scroll
        saved_menu_prefix = self._menu_prefix
        with self._input_lock:
            suppressed = self._menu_suppressed
            menu_was_open = self._menu_mode is not None
        self._cancel_menu_state()
        self.width = width
        self.height = height
        self.dock_rows = DOCK_ROWS
        self.scroll_bottom = height - DOCK_ROWS
        new_top = self.scroll_bottom + 1
        rows: set[int] = set()
        for row in range(old_top, old_top + old_rows):
            if 1 <= row <= height:
                rows.add(row)
        for row in range(new_top, new_top + DOCK_ROWS):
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
        # Keep the palette open across a resize when it was open before,
        # preserving the highlighted command and scroll position.
        if menu_was_open and suppressed != text and text.startswith("/"):
            with self._input_lock:
                self._menu_suppressed = suppressed
            self._refresh_command_menu()
            with self._input_lock:
                if self._menu_mode == "command" and self._menu_entries:
                    last = len(self._menu_entries) - 1
                    self._menu_index = max(0, min(saved_menu_index, last))
                    self._menu_scroll = max(0, saved_menu_scroll)
                    self._menu_prefix = saved_menu_prefix
            self._redraw_light()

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
        self._disable_mouse()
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
        if kind == "mouse":
            if self._menu_mode == "command" and self._menu_entries:
                if self._handle_menu_mouse(key):
                    return
            if key.button == 64:  # wheel up -> open transcript scroll view
                self._scroll_request = min(999, self._scroll_request + 3)
            return
        if kind in ("char", "paste"):
            self._insert_input(key.text)
            self._after_edit()
            return
        if kind == "tab":
            if self._menu_mode == "command" and self._menu_entries:
                self._open_selected_in_input()
            return
        if kind == "shift-tab":
            if self._menu_mode is not None:
                self._move_menu(-1)
                self._redraw_light()
            return
        if kind == "backspace":
            with self._input_lock:
                if self._input_cursor > 0:
                    del self._input_chars[self._input_cursor - 1]
                    self._input_cursor -= 1
            self._after_edit()
            return
        if kind == "delete":
            with self._input_lock:
                if self._input_cursor < len(self._input_chars):
                    del self._input_chars[self._input_cursor]
            self._after_edit()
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
            self._after_edit()
            return
        if kind == "ctrl-k":
            with self._input_lock:
                if self._input_cursor < len(self._input_chars):
                    del self._input_chars[self._input_cursor :]
            self._after_edit()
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
            self._after_edit()
            return
        if kind == "esc":
            if self._menu_mode is not None:
                with self._input_lock:
                    self._menu_suppressed = "".join(self._input_chars)
                self._close_command_menu()
                return
            with self._input_lock:
                self._input_chars = []
                self._input_cursor = 0
                self._menu_suppressed = None
            self._redraw_light()
            return
        if kind in ("up", "down", "pgup", "pgdn"):
            if self._menu_mode is not None:
                if kind == "up":
                    self._move_menu(-1)
                elif kind == "down":
                    self._move_menu(1)
                elif kind == "pgup":
                    self._move_menu(-max(1, self._menu_shown))
                else:
                    self._move_menu(max(1, self._menu_shown))
                self._redraw_light()
            elif kind == "pgup":
                self._scroll_request = min(
                    999, self._scroll_request + max(1, self.scroll_bottom - 1)
                )
            return
        if kind == "enter":
            selected = self._selected_menu_value()
            self._submit_text(selected)
            return

    def refresh(self) -> None:
        """Redraw the dock and palette after external queue changes."""
        if self._active:
            redraw = getattr(self, "_redraw_light", None)
            if callable(redraw):
                redraw()

    def set_background_callback(self, callback: Any) -> Any:
        """Install the Ctrl+B callback used while a foreground command runs."""
        previous = self._background_callback
        self._background_callback = callback
        return previous

    def pause_input(self) -> None:
        """Temporarily release the terminal for an interactive tool prompt."""
        if not self._active or self._paused:
            return
        if self._menu_mode is not None:
            self._close_command_menu()
        self._paused = True
        self._stop_input()

    def resume_input(self) -> None:
        if not self._active or not self._paused:
            return
        self._paused = False
        self._start_input()
        self._enable_mouse()
        self._redraw_light()

    def take_scroll_request(self) -> int:
        with self._input_lock:
            value = self._scroll_request
            self._scroll_request = 0
            return value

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
        self._cancel_menu_state()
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
            self._scroll_request = 0
            self._start_input()
            self._enable_mouse()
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
            self._cancel_menu_state()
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
