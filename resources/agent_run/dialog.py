"""Centered terminal modal dialogs: searchable picker and masked text input.

Commands such as ``/connect``, ``/model``, ``/logout``, ``/history``,
``/mode``, ``/think``, and ``/settings`` open these modals.  Each modal is
centered over a dark backdrop on the alternate screen, keeps the main UI
intact underneath, and exposes a bottom ``esc close`` action that can be
activated with Esc, the arrow keys, Enter, or the mouse.  Pressing Ctrl+D
twice on a picker entry invokes the optional delete callback (used for saved
credentials and history).
"""

from __future__ import annotations

import io
import signal
import sys
import time
from contextlib import contextmanager
from typing import Any, Callable, Iterator, Sequence

from rich import box
from rich.cells import cell_len
from rich.console import Console, Group, RenderableType
from rich.panel import Panel
from rich.text import Text

from .lineedit import Key, MenuEntry, _Terminal, _truncate, editor_available
from .ui import ACCENT, GREEN, GUTTER, MUTED, YELLOW, UI, terminal_size

DOUBLE_CTRL_D_SECONDS = 2.0
STATUS_SECONDS = 3.5

# Width of the ``  esc close`` footer action (``❯ esc close`` when focused).
_CLOSE_WIDTH = 11
_PANEL_BG = "#1c1c24"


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


class _ModalSession:
    """Centered hover window drawn over the current page (alternate screen)."""

    def __init__(self, ui: UI) -> None:
        self.ui = ui
        self.term = _Terminal(sys.stdin.fileno(), sys.stdout)
        self.top_row = 1
        self.left_col = 1
        self.box_width = 80
        self.box_height = 1
        self.footer_row = -1
        self.max_width = 84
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

    def modal_width(
        self, width: int | None = None, max_width: int | None = None
    ) -> int:
        if width is None:
            width, _height = self._size()
        limit = max_width if max_width is not None else self.max_width
        return max(16, min(max(16, int(limit)), width - 4))

    def _backdrop(self, width: int, height: int) -> str:
        # Replay the recorded page into the alternate screen so the hover
        # window floats over the visible background instead of hiding it.
        from .transcript import backdrop_sequence

        return backdrop_sequence(self.ui, width, height)

    def __enter__(self) -> "_ModalSession":
        self.term.open()
        # Alternate screen preserves the main UI exactly while the modal is
        # open, then restores it on close.
        self.term.write(
            "\x1b[?1049h\x1b[?25l\x1b[?2004h\x1b[?1000h\x1b[?1006h"
        )
        width, height = self._size()
        self.term.write(self._backdrop(width, height))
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

    def show(
        self,
        renderable: RenderableType,
        *,
        footer_row: int | None = None,
        footer_last: bool = False,
        max_width: int | None = None,
    ) -> None:
        width, height = self._size()
        box_width = self.modal_width(width, max_width=max_width)
        lines = _render_lines(renderable, self.ui, box_width)
        if self._resized:
            self._resized = False
        box_height = len(lines)
        top = max(1, (height - box_height) // 2 + 1)
        left = max(1, (width - box_width) // 2 + 1)
        parts = [self._backdrop(width, height)]
        for offset, line in enumerate(lines):
            parts.append(
                f"\x1b[{top + offset};{left}H{line}\x1b[0m"
            )
        self.term.write("".join(parts))
        self.top_row = top
        self.left_col = left
        self.box_width = box_width
        self.box_height = box_height
        if footer_last:
            self.footer_row = max(0, box_height - 2)
        else:
            self.footer_row = -1 if footer_row is None else footer_row

    def mouse_local(self, key: Key) -> tuple[int, int] | None:
        """Return 0-based (line, column) inside the modal box, or None."""
        if key.kind != "mouse":
            return None
        if not (self.top_row <= key.y < self.top_row + self.box_height):
            return None
        if not (self.left_col <= key.x < self.left_col + self.box_width):
            return None
        return key.y - self.top_row, key.x - self.left_col

    def clicked_close(self, key: Key) -> bool:
        local = self.mouse_local(key)
        if local is None:
            return False
        line, col = local
        if self.footer_row < 0 or line != self.footer_row:
            return False
        # The footer button is right-aligned inside the 1-cell panel padding.
        return col >= self.box_width - (_CLOSE_WIDTH + 2)

    def close(self) -> None:
        try:
            if self._winch_installed:
                try:
                    signal.signal(signal.SIGWINCH, self._prev_winch)
                except (ValueError, OSError):
                    pass
                self._winch_installed = False
            self.term.write(
                "\x1b[0m\x1b[?1000l\x1b[?1006l\x1b[?2004l\x1b[?1049l\x1b[?25h"
            )
        finally:
            self.term.close()


@contextmanager
def open_modal(ui: UI) -> Iterator[_ModalSession | None]:
    """Open one modal session; nested pickers can share it via ``session=``."""
    if not editor_available():
        yield None
        return
    with _ModalSession(ui) as session:
        yield session


def _close_button(focused: bool) -> Text:
    button = Text()
    if focused:
        button.append("❯ ", style=f"bold {ACCENT}")
    else:
        button.append("  ")
    button.append("esc", style="bold #565f89")
    button.append(" ", style="")
    button.append("close", style="bold #ffffff")
    return button


def _footer_text(
    content_width: int,
    left_text: str,
    focused_close: bool,
    *,
    left_style: str = MUTED,
) -> Text:
    button = _close_button(focused_close)
    button_width = cell_len(button.plain)
    max_left = max(0, content_width - button_width - 1)
    left = _truncate(left_text, max_left)
    row = Text()
    if left:
        row.append(left, style=left_style)
    gap = max(1, content_width - cell_len(left) - button_width)
    row.append(" " * gap)
    row.append_text(button)
    return row


def _panel(title: str, body: Sequence[RenderableType]) -> Panel:
    return Panel(
        Group(*body),
        box=box.ROUNDED,
        border_style=GUTTER,
        style=f"on {_PANEL_BG}",
        title=f"[bold {ACCENT}]{title}[/]",
        title_align="left",
        padding=(0, 1),
    )


def button_bar(
    content_width: int,
    labels: Sequence[str],
    focus: int | None,
) -> tuple[Text, list[tuple[int, int, int]]]:
    """Right-aligned clickable button row; returns ``(row, hitboxes)``.

    Hitboxes are ``(start_col, end_col, index)`` in 0-based content columns.
    """
    labels = list(labels)
    parts: list[str] = []
    for index, label in enumerate(labels):
        prefix = "❯ " if focus is not None and index == focus else "  "
        parts.append(prefix + label)
    sep = "   "
    total = sum(cell_len(part) for part in parts) + len(sep) * max(0, len(parts) - 1)
    if total > content_width:
        sep = " "
        total = sum(cell_len(part) for part in parts) + len(sep) * max(0, len(parts) - 1)
    leading = max(0, content_width - total)
    row = Text(" " * leading)
    hitboxes: list[tuple[int, int, int]] = []
    col = leading
    for index, part in enumerate(parts):
        width = cell_len(part)
        hitboxes.append((col, col + width, index))
        if focus is not None and index == focus:
            row.append(part, style="reverse bold")
        else:
            row.append(part, style=MUTED)
        col += width
        if index != len(parts) - 1:
            row.append(sep)
            col += len(sep)
    return row, hitboxes


def show_choice(
    ui: UI,
    title: str,
    body: Any,
    labels: Sequence[str],
    *,
    focus: int = 0,
    max_width: int = 64,
    session: _ModalSession | None = None,
) -> str | None:
    """Show a hover window with a body and clickable button row.

    Returns the selected label, or None on Esc/Ctrl+C.
    """
    labels = list(labels)
    if not labels:
        labels = ["close"]

    def body_items() -> list[RenderableType]:
        if isinstance(body, str):
            return [Text(line) if line else Text("") for line in body.splitlines()] or [Text("")]
        if isinstance(body, (list, tuple)):
            items: list[RenderableType] = []
            for part in body:
                items.append(Text(part) if isinstance(part, str) else part)
            return items or [Text("")]
        if isinstance(body, Text):
            if "\n" in body.plain:
                return list(body.split("\n"))
            return [body]
        return [body]

    items = body_items()
    if not editor_available():
        return None
    owns_session = session is None
    session = session or _ModalSession(ui)
    if owns_session:
        session.__enter__()
    focus_index = max(0, min(int(focus), len(labels) - 1))
    hitboxes: list[tuple[int, int, int]] = []
    footer_row = 0

    def render() -> None:
        nonlocal hitboxes, footer_row
        width, _height = session._size()
        box_width = session.modal_width(width, max_width=max_width)
        content_width = max(10, box_width - 4)
        footer, hitboxes = button_bar(content_width, labels, focus_index)
        panel = _panel(title, [*items, footer])
        session.show(panel, footer_last=True, max_width=max_width)
        footer_row = session.footer_row

    try:
        render()
        while True:
            key = session.term.read_key(0.12)
            if key is None:
                if session._resized:
                    render()
                continue
            kind = key.kind
            if kind in ("ctrl-c", "esc"):
                return None
            if kind == "mouse":
                local = session.mouse_local(key)
                if local is None:
                    continue
                line, col = local
                if line != footer_row:
                    continue
                content_col = col - 2
                for start, end, index in hitboxes:
                    if start <= content_col < end:
                        return labels[index]
                continue
            if kind in ("left", "up", "shift-tab"):
                focus_index = (focus_index - 1) % len(labels)
            elif kind in ("right", "down", "tab"):
                focus_index = (focus_index + 1) % len(labels)
            elif kind == "home":
                focus_index = 0
            elif kind == "end":
                focus_index = len(labels) - 1
            elif kind == "enter":
                return labels[focus_index]
            else:
                continue
            render()
    finally:
        if owns_session:
            session.close()


def _select_modal(
    session: _ModalSession,
    ui: UI,
    title: str,
    entries: Sequence[MenuEntry],
    *,
    on_delete: Callable[[MenuEntry], str | None] | None = None,
    reload: Callable[[], list[MenuEntry]] | None = None,
    initial: str | None = None,
) -> str | None:
    items = list(entries)
    query = ""
    index = 0
    offset = 0
    close_focus = False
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

    def layout() -> tuple[int, int, int]:
        width, height = session._size()
        box_width = session.modal_width(width)
        content_width = max(10, box_width - 4)
        visible_count = max(1, min(8, height - 8))
        return visible_count, content_width, box_width

    def move(delta: int, filtered: list[MenuEntry]) -> None:
        nonlocal index, offset, close_focus, pending_value
        pending_value = None
        if delta > 0:
            if close_focus:
                if filtered:
                    close_focus = False
                    index = 0
                    offset = 0
                return
            if filtered and index >= len(filtered) - 1:
                close_focus = True
                return
            if filtered:
                index = (index + 1) % len(filtered)
        else:
            if close_focus:
                if filtered:
                    close_focus = False
                    index = len(filtered) - 1
                    visible_count, _, _ = layout()
                    offset = max(0, index - visible_count + 1)
                return
            if filtered and index <= 0:
                close_focus = True
                return
            if filtered:
                index = (index - 1) % len(filtered)

    def render() -> RenderableType:
        nonlocal offset
        visible_count, content_width, _box_width = layout()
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
                selected = absolute == index and not close_focus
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
        if pending_value is not None:
            pending_entry = next(
                (entry for entry in filtered if entry.value == pending_value),
                None,
            )
            pending_label = pending_entry.label if pending_entry else pending_value
            left_text = f"Press Ctrl+D again to delete {pending_label!r}"
            left_style = f"bold {YELLOW}"
        elif status and now - status_time < STATUS_SECONDS:
            left_text = status
            left_style = YELLOW if status_error else GREEN
        else:
            left_text = "↑↓ move · Enter select · type to filter"
            if on_delete is not None:
                left_text += " · Ctrl+D delete"
            left_style = MUTED
        body.append(
            _footer_text(
                content_width,
                left_text,
                close_focus,
                left_style=left_style,
            )
        )
        return _panel(title, body)

    session.show(render(), footer_row=2 + layout()[0])
    try:
        while True:
            key = session.term.read_key(0.12)
            now = time.monotonic()
            if pending_value is not None and now - pending_time > DOUBLE_CTRL_D_SECONDS:
                pending_value = None
                session.show(render(), footer_row=2 + layout()[0])
            if key is None:
                if session._resized:
                    session.show(render(), footer_row=2 + layout()[0])
                continue
            kind = key.kind
            if kind in ("ctrl-c", "esc"):
                return None
            filtered = filtered_entries()
            if kind == "mouse":
                if session.clicked_close(key):
                    return None
                local = session.mouse_local(key)
                if local is None:
                    continue
                line, _col = local
                visible_count, _, _ = layout()
                if key.button == 64:
                    move(-1, filtered)
                    session.show(render(), footer_row=2 + visible_count)
                    continue
                if key.button == 65:
                    move(1, filtered)
                    session.show(render(), footer_row=2 + visible_count)
                    continue
                if key.button == 0 and 2 <= line < 2 + visible_count:
                    local_idx = line - 2
                    absolute = offset + local_idx
                    if 0 <= local_idx < visible_count and absolute < len(filtered):
                        index = absolute
                        close_focus = False
                        return filtered[index].value
                continue
            if kind in ("char", "paste"):
                text = key.text
                if text:
                    query += text
                    index = 0
                    offset = 0
                    close_focus = False
                    pending_value = None
                    status = ""
                session.show(render(), footer_row=2 + layout()[0])
                continue
            if kind == "backspace":
                if query:
                    query = query[:-1]
                    index = 0
                    offset = 0
                    close_focus = False
                    pending_value = None
                    status = ""
                session.show(render(), footer_row=2 + layout()[0])
                continue
            if kind == "ctrl-u":
                if query:
                    query = ""
                    index = 0
                    offset = 0
                    close_focus = False
                pending_value = None
                status = ""
                session.show(render(), footer_row=2 + layout()[0])
                continue
            if kind in ("up", "ctrl-p", "shift-tab"):
                move(-1, filtered)
                session.show(render(), footer_row=2 + layout()[0])
                continue
            if kind in ("down", "ctrl-n", "tab"):
                move(1, filtered)
                session.show(render(), footer_row=2 + layout()[0])
                continue
            if kind == "pgup":
                if filtered:
                    close_focus = False
                    visible_count, _, _ = layout()
                    index = max(0, index - visible_count)
                pending_value = None
                session.show(render(), footer_row=2 + layout()[0])
                continue
            if kind == "pgdn":
                if filtered:
                    close_focus = False
                    visible_count, _, _ = layout()
                    index = min(len(filtered) - 1, index + visible_count)
                pending_value = None
                session.show(render(), footer_row=2 + layout()[0])
                continue
            if kind == "home":
                if filtered:
                    close_focus = False
                    index = 0
                    offset = 0
                pending_value = None
                session.show(render(), footer_row=2 + layout()[0])
                continue
            if kind == "end":
                if filtered:
                    close_focus = False
                    index = len(filtered) - 1
                pending_value = None
                session.show(render(), footer_row=2 + layout()[0])
                continue
            if kind == "enter":
                if close_focus:
                    return None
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
                    visible_count, _, _ = layout()
                    if index >= len(filtered):
                        index = max(0, len(filtered) - 1)
                    offset = max(0, min(offset, max(0, len(filtered) - visible_count)))
                else:
                    pending_value = entry.value
                    pending_time = now
                session.show(render(), footer_row=2 + layout()[0])
                continue
            session.show(render(), footer_row=2 + layout()[0])
    finally:
        pass


def select_item(
    ui: UI,
    title: str,
    entries: Sequence[MenuEntry],
    *,
    on_delete: Callable[[MenuEntry], str | None] | None = None,
    reload: Callable[[], list[MenuEntry]] | None = None,
    initial: str | None = None,
    session: _ModalSession | None = None,
) -> str | None:
    """Show a centered searchable modal picker.

    Returns the selected value, or None on close/cancel.  ``on_delete`` is
    called only after Ctrl+D is pressed twice quickly on the highlighted
    entry; it should return a status message (or None).  ``initial``
    highlights the entry whose value matches it.  Pass an existing
    ``session`` to nest the picker inside a shared modal session.
    """
    if session is not None:
        return _select_modal(
            session,
            ui,
            title,
            entries,
            on_delete=on_delete,
            reload=reload,
            initial=initial,
        )
    if not editor_available():
        return None
    with _ModalSession(ui) as opened:
        return _select_modal(
            opened,
            ui,
            title,
            entries,
            on_delete=on_delete,
            reload=reload,
            initial=initial,
        )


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


def _prompt_modal(
    session: _ModalSession,
    ui: UI,
    title: str,
    label: str,
    *,
    value: str = "",
    mask: bool = False,
    required: bool = False,
    hint: str = "",
    validate: Callable[[str], str | None] | None = None,
) -> str | None:
    field = _TextInput(value=value, mask=mask)
    heading = f"{title} · {label}" if label else title
    close_focus = False

    def content_width() -> int:
        width, _height = session._size()
        box_width = session.modal_width(width)
        return max(10, box_width - 4)

    def input_row(cw: int) -> Text:
        rendered = ["•" if mask else ch for ch in field.chars]
        cursor = max(0, min(field.cursor, len(rendered)))
        items = rendered[:cursor] + ["▌"] + rendered[cursor:]
        budget = max(4, cw - 3)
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
        cw = content_width()
        if field.error:
            left_text = field.error
            left_style = f"bold {YELLOW}"
        else:
            left_text = hint or "Enter confirm"
            left_style = MUTED
        body: list[RenderableType] = [input_row(cw)]
        body.append(
            _footer_text(cw, left_text, close_focus, left_style=left_style)
        )
        return _panel(heading, body)

    def submit() -> str | None:
        entered = field.text.strip()
        if required and not entered:
            field.error = "a value is required (Esc to close)"
            return None
        if validate is not None:
            error = validate(entered)
            if error:
                field.error = error
                return None
        return entered

    session.show(render(), footer_row=2)
    try:
        while True:
            key = session.term.read_key(0.12)
            if key is None:
                if session._resized:
                    session.show(render(), footer_row=2)
                continue
            kind = key.kind
            if kind in ("ctrl-c", "esc"):
                return None
            if kind == "mouse":
                if session.clicked_close(key):
                    return None
                continue
            if close_focus:
                if kind in ("left", "up", "shift-tab"):
                    close_focus = False
                    session.show(render(), footer_row=2)
                    continue
                if kind in ("right", "down", "tab"):
                    continue
                if kind == "enter":
                    return None
                if kind in ("char", "paste"):
                    close_focus = False
                else:
                    continue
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
            elif kind in ("down", "tab"):
                close_focus = True
            elif kind == "enter":
                result = submit()
                if result is not None:
                    return result
                session.show(render(), footer_row=2)
                continue
            session.show(render(), footer_row=2)
    finally:
        pass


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
    session: _ModalSession | None = None,
) -> str | None:
    """Read one line in a centered modal; returns the stripped value or None.

    ``mask=True`` renders bullets instead of the typed/pasted secret. Returns
    None on Esc/Ctrl+C, the footer close action, or an empty Ctrl+D.  Pass an
    existing ``session`` to reuse a nested modal session.
    """
    if session is not None:
        return _prompt_modal(
            session,
            ui,
            title,
            label,
            value=value,
            mask=mask,
            required=required,
            hint=hint,
            validate=validate,
        )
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
    with _ModalSession(ui) as opened:
        return _prompt_modal(
            opened,
            ui,
            title,
            label,
            value=value,
            mask=mask,
            required=required,
            hint=hint,
            validate=validate,
        )
