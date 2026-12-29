"""Inline terminal dialogs: searchable picker and masked text input.

These are intentionally small, keyboard-driven panels drawn in place (a few
rows tall) so commands like ``/connect`` and ``/history`` can offer a compact
UI without leaving the REPL.  Pressing Ctrl+D twice on a picker entry invokes
the optional delete callback (used for saved credentials and history).
"""

from __future__ import annotations

import io
import os
import signal
import sys
import time
from typing import Any, Callable, Sequence

from rich import box
from rich.cells import cell_len
from rich.console import Console, Group, RenderableType
from rich.panel import Panel
from rich.text import Text

from .lineedit import Key, MenuEntry, _Terminal, _truncate, editor_available
from .ui import ACCENT, GREEN, GUTTER, MUTED, VIOLET, YELLOW, UI, terminal_size

DOUBLE_CTRL_D_SECONDS = 2.0
STATUS_SECONDS = 3.5


def _render_lines(renderable: RenderableType, ui: UI, width: int) -> list[str]:
    color_system = ui.console.color_system if ui.use_color else None
    console = Console(
        file=io.StringIO(),
        width=max(20, width),
        force_terminal=ui.use_color,
        color_system=color_system,
        legacy_windows=False,
        highlight=False,
        emoji=False,
        soft_wrap=False,
    )
    with console.capture() as capture:
        console.print(renderable)
    text = capture.get().rstrip("\n")
    return text.split("\n") if text else []


class _PanelSession:
    """Places a fixed-size panel at the current cursor row and redraws in place."""

    def __init__(self, ui: UI) -> None:
        self.ui = ui
        self.term = _Terminal(sys.stdin.fileno(), sys.stdout)
        self.top_row = 1
        self.cursor_row = 1
        self._drawn = False
        self._resized = False
        self._prev_winch: Any = None
        self._winch_installed = False

    def _size(self) -> tuple[int, int]:
        fallback = (
            max(20, int(self.ui.console.width or 80)),
            max(8, int(self.ui.console.height or 24)),
        )
        width, height = terminal_size(fallback)
        return max(20, width), max(8, height)

    def __enter__(self) -> "_PanelSession":
        self.term.open()
        self.term.write("\x1b[?2004h\x1b[?25l")
        position = self.term.query_cursor(0.25)
        _width, height = self._size()
        self.cursor_row = position[0] if position is not None else max(1, height)
        if hasattr(signal, "SIGWINCH"):
            def _on_winch(_signum: int, _frame: Any) -> None:
                self._resized = True

            try:
                self._prev_winch = signal.getsignal(signal.SIGWINCH)
                signal.signal(signal.SIGWINCH, _on_winch)
                self._winch_installed = True
            except (ValueError, OSError):
                self._winch_installed = False
        return self

    def __exit__(self, *_exc: Any) -> None:
        self.close()

    def show(self, renderable: RenderableType) -> None:
        width, height = self._size()
        lines = _render_lines(renderable, self.ui, width)
        if self._resized:
            self._resized = False
            self.top_row = max(1, min(self.top_row, max(1, height - len(lines) + 1)))
        if not self._drawn:
            row = max(1, min(self.cursor_row, height))
            scroll = max(0, row + len(lines) - 1 - height)
            if scroll:
                self.term.write(f"\x1b[{height};1H" + "\n" * scroll)
                row = max(1, row - scroll)
            self.top_row = row
            self._drawn = True
        elif self.top_row + len(lines) - 1 > height:
            scroll = self.top_row + len(lines) - 1 - height
            self.term.write(f"\x1b[{height};1H" + "\n" * scroll)
            self.top_row = max(1, self.top_row - scroll)
        self.term.write(f"\x1b[{self.top_row};1H\x1b[J" + "\r\n".join(lines))

    def clear(self) -> None:
        if self._drawn:
            self.term.write(f"\x1b[{self.top_row};1H\x1b[J")
            self._drawn = False

    def close(self) -> None:
        try:
            self.clear()
            if self._winch_installed:
                try:
                    signal.signal(signal.SIGWINCH, self._prev_winch)
                except (ValueError, OSError):
                    pass
            self.term.write("\x1b[?2004l\x1b[?25h")
        finally:
            self.term.close()


def select_item(
    ui: UI,
    title: str,
    entries: Sequence[MenuEntry],
    *,
    on_delete: Callable[[MenuEntry], str | None] | None = None,
    reload: Callable[[], list[MenuEntry]] | None = None,
    initial: str | None = None,
) -> str | None:
    """Show a searchable picker. Returns the selected value, or None on cancel.

    ``on_delete`` is called only after Ctrl+D is pressed twice quickly on the
    highlighted entry; it should return a status message (or None).
    ``initial`` highlights the entry whose value matches it.
    """
    if not editor_available():
        return None
    items = list(entries)
    query = ""
    index = 0
    offset = 0
    if initial is not None:
        for pos, entry in enumerate(items):
            if entry.value == initial:
                index = pos
                offset = pos
                break
    pending_value: str | None = None
    pending_time = 0.0
    status = ""
    status_time = 0.0
    status_error = False

    def filtered_entries() -> list[MenuEntry]:
        if not query:
            return items
        needle = query.lower()
        return [
            entry
            for entry in items
            if needle in entry.label.lower()
            or needle in entry.description.lower()
            or needle in entry.value.lower()
        ]

    with _PanelSession(ui) as session:
        def layout() -> tuple[int, int]:
            width, height = session._size()
            return max(2, min(8, height - 6)), max(10, width - 4)

        def render() -> RenderableType:
            nonlocal offset
            visible_count, content_width = layout()
            filtered = filtered_entries()
            if index < offset:
                offset = index
            if index >= offset + visible_count:
                offset = index - visible_count + 1
            max_offset = max(0, len(filtered) - visible_count)
            offset = max(0, min(offset, max_offset))

            search_plain = (
                f"⌕ {query}"
                if query
                else "⌕ type to filter…"
            )
            body: list[RenderableType] = [
                Text(
                    _truncate(search_plain, content_width),
                    style=ACCENT if query else MUTED,
                )
            ]
            window = filtered[offset : offset + visible_count]
            label_width = min(
                28,
                max((cell_len(entry.label) for entry in window), default=12),
            )
            label_width = max(12, min(label_width, max(12, content_width // 2)))
            desc_width = max(0, content_width - label_width - 4)

            if not window:
                rows = [Text("  no matches", style=MUTED)]
            else:
                rows = []
                for local_idx, entry in enumerate(window):
                    absolute = offset + local_idx
                    selected = absolute == index
                    label = _truncate(entry.label, label_width)
                    pad = " " * max(0, label_width - cell_len(label))
                    desc = (
                        _truncate(entry.description, desc_width)
                        if entry.description and desc_width >= 4
                        else ""
                    )
                    left = ("❯ " if selected else "  ") + label + pad
                    if desc:
                        left += "  " + desc
                    left = _truncate(left, content_width)
                    if selected:
                        left = left + " " * max(0, content_width - cell_len(left))
                        rows.append(Text(left, style="reverse"))
                    else:
                        row = Text("  ")
                        row.append(label, style=f"bold {ACCENT}")
                        row.append(pad)
                        if desc:
                            row.append("  ")
                            row.append(desc, style=MUTED)
                        rows.append(row)
            # Keep the panel height fixed so redraws never jump or scroll.
            while len(rows) < visible_count:
                rows.append(Text(""))
            body.extend(rows[:visible_count])

            now = time.monotonic()
            footer_text: Text
            if pending_value is not None:
                pending_entry = next(
                    (entry for entry in filtered if entry.value == pending_value),
                    None,
                )
                pending_label = pending_entry.label if pending_entry else pending_value
                footer_text = Text(
                    _truncate(
                        f"Press Ctrl+D again to delete {pending_label!r}",
                        content_width,
                    ),
                    style=f"bold {YELLOW}",
                )
            elif status and now - status_time < STATUS_SECONDS:
                footer_text = Text(
                    _truncate(status, content_width),
                    style=YELLOW if status_error else GREEN,
                )
            else:
                hint = "↑↓ navigate · Enter select · Esc cancel · type to filter"
                if on_delete is not None:
                    hint += " · Ctrl+D twice delete"
                footer_text = Text(_truncate(hint, content_width), style=MUTED)
            body.append(footer_text)
            return Panel(
                Group(*body),
                box=box.ROUNDED,
                border_style=GUTTER,
                title=f"[bold {ACCENT}]{title}[/]",
                title_align="left",
                padding=(0, 1),
            )

        session.show(render())
        try:
            while True:
                key = session.term.read_key(0.12)
                now = time.monotonic()
                if pending_value is not None and now - pending_time > DOUBLE_CTRL_D_SECONDS:
                    pending_value = None
                    session.show(render())
                if key is None:
                    if session._resized:
                        session.show(render())
                    continue
                kind = key.kind
                if kind in ("ctrl-c", "esc"):
                    return None
                filtered = filtered_entries()
                if kind in ("char", "paste"):
                    text = key.text
                    if text:
                        query += text
                        index = 0
                        offset = 0
                        pending_value = None
                        status = ""
                    session.show(render())
                    continue
                if kind == "backspace":
                    if query:
                        query = query[:-1]
                        index = 0
                        offset = 0
                        pending_value = None
                        status = ""
                    session.show(render())
                    continue
                if kind == "ctrl-u":
                    if query:
                        query = ""
                        index = 0
                        offset = 0
                    pending_value = None
                    status = ""
                    session.show(render())
                    continue
                if kind in ("up", "ctrl-p"):
                    if filtered:
                        index = (index - 1) % len(filtered)
                    pending_value = None
                    session.show(render())
                    continue
                if kind in ("down", "ctrl-n", "tab"):
                    if filtered:
                        index = (index + 1) % len(filtered)
                    pending_value = None
                    session.show(render())
                    continue
                if kind == "pgup":
                    if filtered:
                        visible_count, _ = layout()
                        index = max(0, index - visible_count)
                    pending_value = None
                    session.show(render())
                    continue
                if kind == "pgdn":
                    if filtered:
                        visible_count, _ = layout()
                        index = min(len(filtered) - 1, index + visible_count)
                    pending_value = None
                    session.show(render())
                    continue
                if kind == "home":
                    index = 0
                    pending_value = None
                    session.show(render())
                    continue
                if kind == "end":
                    if filtered:
                        index = len(filtered) - 1
                    pending_value = None
                    session.show(render())
                    continue
                if kind == "enter":
                    if filtered:
                        return filtered[index].value
                    continue
                if kind == "ctrl-d":
                    if not filtered or on_delete is None:
                        continue
                    entry = filtered[index]
                    if (
                        pending_value == entry.value
                        and now - pending_time <= DOUBLE_CTRL_D_SECONDS
                    ):
                        pending_value = None
                        try:
                            message = on_delete(entry)
                        except Exception as exc:  # keep the UI alive on error
                            message = f"Could not delete: {exc}"
                        if not message:
                            message = f"Nothing saved to delete for {entry.label}"
                        status = message
                        status_time = time.monotonic()
                        status_error = message.lower().startswith(
                            ("nothing", "no ", "could", "failed")
                        )
                        items = reload() if reload is not None else [
                            item for item in items if item.value != entry.value
                        ]
                        filtered = filtered_entries()
                        visible_count, _ = layout()
                        if index >= len(filtered):
                            index = max(0, len(filtered) - 1)
                        offset = max(0, min(offset, max(0, len(filtered) - visible_count)))
                    else:
                        pending_value = entry.value
                        pending_time = now
                    session.show(render())
                    continue
                session.show(render())
        finally:
            session.close()


class _TextInput:
    def __init__(self, value: str = "", mask: bool = False) -> None:
        self.chars: list[str] = list(value)
        self.cursor = len(self.chars)
        self.mask = mask
        self.error = ""

    @property
    def text(self) -> str:
        return "".join(self.chars)

    def insert(self, text: str) -> None:
        if not text:
            return
        chars = list(text)
        self.chars[self.cursor : self.cursor] = chars
        self.cursor += len(chars)
        self.error = ""

    def backspace(self) -> None:
        if self.cursor > 0:
            del self.chars[self.cursor - 1]
            self.cursor -= 1
            self.error = ""

    def delete(self) -> None:
        if self.cursor < len(self.chars):
            del self.chars[self.cursor]
            self.error = ""

    def ctrl_u(self) -> None:
        if self.cursor > 0:
            del self.chars[: self.cursor]
            self.cursor = 0
            self.error = ""

    def ctrl_k(self) -> None:
        if self.cursor < len(self.chars):
            del self.chars[self.cursor :]
            self.error = ""

    def ctrl_w(self) -> None:
        end = self.cursor
        start = end
        while start > 0 and self.chars[start - 1].isspace():
            start -= 1
        while start > 0 and not self.chars[start - 1].isspace():
            start -= 1
        if start < end:
            del self.chars[start:end]
            self.cursor = start
            self.error = ""


def prompt_text(
    ui: UI,
    title: str,
    label: str = "",
    *,
    value: str = "",
    mask: bool = False,
    required: bool = False,
    hint: str = "",
    validate: Callable[[str], str | None] | None = None,
) -> str | None:
    """Read one line in a compact panel; returns the stripped value or None.

    ``mask=True`` renders bullets instead of the typed/pasted secret. Returns
    None on Esc, Ctrl+C, or an empty Ctrl+D.
    """
    field = _TextInput(value=value, mask=mask)
    heading = f"{title} · {label}" if label else title
    if not editor_available():
        import getpass

        prompt = f"{label or title}: "
        try:
            if mask:
                entered = getpass.getpass(prompt).strip()
            else:
                entered = input(prompt).strip()
        except (EOFError, KeyboardInterrupt):
            return None
        if required and not entered:
            return None
        if validate is not None:
            error = validate(entered)
            if error:
                ui.print_error(error)
                return None
        return entered

    with _PanelSession(ui) as session:
        def input_row(content_width: int) -> Text:
            rendered = ["•" if mask else ch for ch in field.chars]
            cursor = max(0, min(field.cursor, len(rendered)))
            items = rendered[:cursor] + ["▌"] + rendered[cursor:]
            budget = max(4, content_width - 3)
            if len(items) > budget:
                start = max(0, min(cursor - budget // 2, len(items) - budget))
                shown = items[start : start + budget]
                if start > 0:
                    shown = ["…"] + shown[1:]
                if start + budget < len(items):
                    shown = shown[:-1] + ["…"]
            else:
                shown = items
            row = Text("  ")
            for ch in shown:
                if ch == "▌":
                    row.append(ch, style=f"bold {ACCENT}")
                elif ch == "…":
                    row.append(ch, style=MUTED)
                else:
                    row.append(ch, style="" if not mask else MUTED)
            return row

        def render() -> RenderableType:
            width, _height = session._size()
            content_width = max(10, width - 4)
            if field.error:
                detail = Text(_truncate(field.error, content_width), style=f"bold {YELLOW}")
            else:
                detail = Text(_truncate(hint, content_width), style=MUTED)
            return Panel(
                Group(input_row(content_width), detail),
                box=box.ROUNDED,
                border_style=GUTTER,
                title=f"[bold {ACCENT}]{heading}[/]",
                title_align="left",
                padding=(0, 1),
            )

        def submit() -> str | None:
            entered = field.text.strip()
            if required and not entered:
                field.error = "a value is required (Esc to cancel)"
                return None
            if validate is not None:
                error = validate(entered)
                if error:
                    field.error = error
                    return None
            return entered

        session.show(render())
        try:
            while True:
                key = session.term.read_key(0.12)
                if key is None:
                    if session._resized:
                        session.show(render())
                    continue
                kind = key.kind
                if kind in ("ctrl-c", "esc"):
                    return None
                if kind in ("char", "paste"):
                    field.insert(key.text)
                elif kind == "backspace":
                    field.backspace()
                elif kind == "delete":
                    field.delete()
                elif kind in ("left", "ctrl-b"):
                    field.cursor = max(0, field.cursor - 1)
                elif kind == "right":
                    field.cursor = min(len(field.chars), field.cursor + 1)
                elif kind == "home":
                    field.cursor = 0
                elif kind == "end":
                    field.cursor = len(field.chars)
                elif kind == "ctrl-u":
                    field.ctrl_u()
                elif kind == "ctrl-k":
                    field.ctrl_k()
                elif kind == "ctrl-w":
                    field.ctrl_w()
                elif kind == "ctrl-d":
                    if not field.chars:
                        return None
                    field.delete()
                elif kind == "enter":
                    result = submit()
                    if result is not None:
                        return result
                    session.show(render())
                    continue
                session.show(render())
        finally:
            session.close()
