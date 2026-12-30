"""Raw-terminal line editor with inline menus for the interactive REPL.

When stdin/stdout are a TTY, the REPL reads lines through this editor instead
of readline:

* typing ``/`` opens a highlighted command menu below the prompt; the menu
  filters as you type and can be driven with the arrow keys, the mouse wheel,
  a mouse click, Tab (insert), or Enter (run);
* typing ``@`` opens a file menu for the current token; selecting an entry
  inserts ``@path`` (workspace file attachment) and keeps editing;
* Tab completes slash commands with arguments, bare workspace paths (for
  example ``run-`` → ``run-agent.py``), and ``@path`` mentions; multiple
  matches open a completion menu;
* while a foreground tool runs, :class:`BackgroundKeyWatcher` (or the active
  prompt dock) listens for Ctrl+B and reports it to the agent (background job);
* ordinary editing keys, history (Up/Down), bracketed paste, and Ctrl+C /
  Ctrl+D behave like a small readline.

The terminal is put into raw mode only for the duration of one line, and the
original attributes, mouse reporting, and cursor visibility are restored in a
``finally`` block.
"""

from __future__ import annotations

import os
import re
import select
import signal
import sys
import threading
import time
from dataclasses import dataclass
from typing import Any, Callable, Sequence

from rich.cells import cell_len
from rich.color import Color, ColorSystem

from . import __version__ as _PACKAGE_VERSION
from .ui import ACCENT, GUTTER, MUTED, TEXT, VIOLET, UI, terminal_size

DEFAULT_VERSION_LABEL = f"V{_PACKAGE_VERSION}"

try:  # POSIX only
    import termios
except ImportError:  # pragma: no cover - non-POSIX platforms
    termios = None  # type: ignore[assignment]


@dataclass
class MenuEntry:
    """One row in an inline menu."""

    label: str
    description: str = ""
    value: str = ""


@dataclass
class Key:
    """A decoded key press (or mouse event)."""

    kind: str
    text: str = ""
    button: int = 0
    x: int = 0
    y: int = 0


# --------------------------------------------------------------------------- #
# Terminal helpers
# --------------------------------------------------------------------------- #

ESC_TIMEOUT = 0.06
SEQ_TIMEOUT = 0.10

_DSR_RE = re.compile(rb"\x1b\[(\d+);(\d+)R")
_UTF8_NEED = {range(0x80, 0xC0): 0, range(0xC0, 0xE0): 2, range(0xE0, 0xF0): 3, range(0xF0, 0xF8): 4}

_CONTROL_KEYS: dict[int, str] = {
    0x0D: "enter",
    0x0A: "enter",
    0x09: "tab",
    0x7F: "backspace",
    0x08: "backspace",
    0x03: "ctrl-c",
    0x04: "ctrl-d",
    0x01: "home",
    0x05: "end",
    0x02: "ctrl-b",
    0x06: "right",
    0x0B: "ctrl-k",
    0x15: "ctrl-u",
    0x17: "ctrl-w",
    0x0C: "ctrl-l",
    0x10: "up",
    0x0E: "down",
    0x14: "ctrl-t",
}

_CSI_KEYS: dict[str, str] = {
    "A": "up",
    "B": "down",
    "C": "right",
    "D": "left",
    "H": "home",
    "F": "end",
    "Z": "shift-tab",
    "M": "enter",  # SS3 application-keypad Enter (ESC O M)
}

_TILDE_KEYS: dict[str, str] = {
    "1": "home",
    "7": "home",
    "4": "end",
    "8": "end",
    "3": "delete",
    "5": "pgup",
    "6": "pgdn",
    "13": "enter",  # xterm-style Enter (ESC [ 13 ~)
}


class _Terminal:
    """Raw-mode terminal I/O with key and escape-sequence decoding."""

    def __init__(self, in_fd: int, out: Any) -> None:
        self.in_fd = in_fd
        self.out = out
        self.buf = bytearray()
        self._saved: list[Any] | None = None

    # -- raw bytes --------------------------------------------------------- #

    def write(self, text: str) -> None:
        try:
            self.out.write(text)
            self.out.flush()
        except Exception:
            pass

    def open(self) -> None:
        if termios is None:
            raise OSError("termios is not available on this platform")
        self._saved = termios.tcgetattr(self.in_fd)
        iflag, oflag, cflag, lflag, ispeed, ospeed, cc = termios.tcgetattr(self.in_fd)
        iflag &= ~(
            termios.IGNBRK
            | termios.BRKINT
            | termios.PARMRK
            | termios.ISTRIP
            | termios.INLCR
            | termios.IGNCR
            | termios.ICRNL
            | termios.IXON
        )
        oflag &= ~termios.OPOST
        lflag &= ~(
            termios.ECHO
            | termios.ECHONL
            | termios.ICANON
            | termios.ISIG
            | termios.IEXTEN
        )
        cflag &= ~(termios.CSIZE | termios.PARENB)
        cflag |= termios.CS8
        cc = list(cc)
        cc[termios.VMIN] = 1
        cc[termios.VTIME] = 0
        termios.tcsetattr(
            self.in_fd,
            termios.TCSADRAIN,
            [iflag, oflag, cflag, lflag, ispeed, ospeed, cc],
        )

    def close(self) -> None:
        if self._saved is not None and termios is not None:
            try:
                termios.tcsetattr(self.in_fd, termios.TCSADRAIN, self._saved)
            except Exception:
                pass
            self._saved = None

    def set_newline_mode(self, enabled: bool) -> None:
        """Toggle output post-processing (OPOST/ONLCR) while staying raw."""
        if termios is None or self._saved is None:
            return
        try:
            attrs = termios.tcgetattr(self.in_fd)
            oflag = attrs[1]
            if enabled:
                oflag |= termios.OPOST | getattr(termios, "ONLCR", 0)
            else:
                oflag &= ~termios.OPOST
            attrs[1] = oflag
            termios.tcsetattr(self.in_fd, termios.TCSADRAIN, attrs)
        except Exception:
            pass

    def _select(self, timeout: float | None) -> bool:
        try:
            ready, _, _ = select.select([self.in_fd], [], [], timeout)
        except (InterruptedError, OSError, ValueError):
            return False
        return bool(ready)

    def _read_chunk(self, timeout: float | None) -> bytes:
        if not self._select(timeout):
            return b""
        try:
            data = os.read(self.in_fd, 4096)
        except OSError:
            return b""
        if data:
            self.buf.extend(data)
        return data

    def _ensure(self, minimum: int, deadline: float | None) -> bool:
        while len(self.buf) < minimum:
            wait = None
            if deadline is not None:
                wait = deadline - time.monotonic()
                if wait <= 0:
                    return False
            if not self._read_chunk(wait):
                return False
        return True

    # -- cursor position report ------------------------------------------- #

    def query_cursor(self, timeout: float = 0.3) -> tuple[int, int] | None:
        """Ask the terminal where the cursor is (row, col), 1-based.

        Returns None when the terminal does not answer in time. Any typed-ahead
        bytes are kept in the input buffer.
        """
        self.write("\x1b[6n")
        deadline = time.monotonic() + timeout
        while True:
            match = _DSR_RE.search(self.buf)
            if match is not None:
                row, col = int(match.group(1)), int(match.group(2))
                del self.buf[match.start() : match.end()]
                return row, col
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return None
            self._read_chunk(min(remaining, 0.05))

    # -- key decoding ------------------------------------------------------ #

    def read_key(self, timeout: float | None = None) -> Key | None:
        if not self.buf:
            data = self._read_chunk(timeout)
            if not data:
                return None
        return self._parse_key()

    def _parse_key(self) -> Key:
        buf = self.buf
        first = buf[0]

        if first == 0x1B:
            if len(buf) == 1:
                if not self._ensure(2, time.monotonic() + ESC_TIMEOUT):
                    del buf[0]
                    return Key("esc")
            second = buf[1]
            if second == ord("["):
                return self._parse_csi()
            if second == ord("O"):
                deadline = time.monotonic() + SEQ_TIMEOUT
                while True:
                    final_index = None
                    for index in range(2, len(buf)):
                        byte = buf[index]
                        if 0x40 <= byte <= 0x7E:
                            final_index = index
                            break
                        if not (0x20 <= byte <= 0x3F):
                            del buf[: index + 1]
                            return Key("unknown")
                    if final_index is not None:
                        break
                    if not self._ensure(len(buf) + 1, deadline):
                        del buf[0]
                        return Key("esc")
                final = chr(buf[final_index])
                params = bytes(buf[2:final_index]).decode("ascii", "replace")
                del buf[: final_index + 1]
                if final == "M":
                    return Key("enter")
                return Key(_CSI_KEYS.get(final, "unknown"))
            # Alt+key (or stray ESC): report Esc and keep the next byte.
            del buf[0]
            return Key("esc")

        if first in _CONTROL_KEYS:
            del buf[0]
            return Key(_CONTROL_KEYS[first])

        if first < 0x20:
            del buf[0]
            return Key("unknown")

        if first < 0x80:
            del buf[0]
            return Key("char", text=chr(first))

        need = 0
        for candidates, length in _UTF8_NEED.items():
            if first in candidates:
                need = length
                break
        if need == 0:
            del buf[0]
            return Key("unknown")
        if not self._ensure(need, time.monotonic() + SEQ_TIMEOUT):
            del buf[0]
            return Key("unknown")
        raw = bytes(buf[:need])
        del buf[:need]
        try:
            return Key("char", text=raw.decode("utf-8"))
        except UnicodeDecodeError:
            return Key("unknown")

    def _parse_csi(self) -> Key:
        buf = self.buf
        deadline = time.monotonic() + SEQ_TIMEOUT
        while True:
            final_index = None
            for index in range(2, len(buf)):
                byte = buf[index]
                if 0x40 <= byte <= 0x7E:
                    final_index = index
                    break
                if not (0x20 <= byte <= 0x3F):
                    del buf[: index + 1]
                    return Key("unknown")
            if final_index is not None:
                break
            if not self._ensure(len(buf) + 1, deadline):
                del buf[0]
                return Key("esc")

        params = bytes(buf[2:final_index]).decode("ascii", "replace")
        final = chr(buf[final_index])
        total = final_index + 1

        if final == "~" and params == "200":
            del buf[:total]
            return self._parse_paste()

        # Mouse events: \x1b[<button;x;yM (press) or m (release)
        if final in ("M", "m"):
            if params.startswith("<"):
                parts = params[1:].split(";")
                if len(parts) == 3:
                    try:
                        button, x, y = (int(p) for p in parts)
                    except ValueError:
                        del buf[:total]
                        return Key("unknown")
                    del buf[:total]
                    return Key(
                        "mouse",
                        button=button if final == "M" else -1,
                        x=x,
                        y=y,
                    )
            del buf[:total]
            if final == "M" and not params:
                return Key("enter")
            return Key("unknown")

        if final == "R":  # stray cursor position report
            del buf[:total]
            return Key("unknown")

        del buf[:total]
        if final == "~":
            if params and params.split(";")[-1] == "13":
                return Key("enter")  # xterm modifyOtherKeys Enter
            return Key(_TILDE_KEYS.get(params, "unknown"))
        if final == "u":
            if params.split(";")[0] == "13":
                return Key("enter")  # kitty CSI-u Enter
            return Key("unknown")
        return Key(_CSI_KEYS.get(final, "unknown"))

    def _parse_paste(self) -> Key:
        marker = b"\x1b[201~"
        deadline = time.monotonic() + 0.6
        while marker not in self.buf:
            if not self._read_chunk(0.05):
                if time.monotonic() > deadline:
                    break
        index = self.buf.find(marker)
        if index == -1:
            payload = bytes(self.buf)
            self.buf.clear()
        else:
            payload = bytes(self.buf[:index])
            del self.buf[: index + len(marker)]
        text = payload.decode("utf-8", "replace")
        text = text.replace("\r\n", " ").replace("\r", " ").replace("\n", " ")
        return Key("paste", text=text)


# --------------------------------------------------------------------------- #
# Ctrl+B watcher for foreground tool execution
# --------------------------------------------------------------------------- #

class BackgroundKeyWatcher:
    """Watch stdin for Ctrl+B while a foreground tool is running.

    Between editor lines the terminal is in cooked mode. The watcher switches
    stdin to non-canonical, no-echo input for the duration of a tool run (keeping
    ISIG so Ctrl+C still interrupts), reads available bytes in a short polling
    loop, and invokes ``on_ctrl_b`` when it sees 0x02. ``stop()`` restores the
    saved terminal attributes. Other keys typed during the tool run are
    discarded (keystrokes are not echoed or queued for the next prompt).
    """

    def __init__(self, on_ctrl_b: Callable[[], None]) -> None:
        self.on_ctrl_b = on_ctrl_b
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._fd: int | None = None
        self._saved: Any = None

    def start(self) -> bool:
        if termios is None:
            return False
        try:
            fd = sys.stdin.fileno()
            if not os.isatty(fd):
                return False
        except Exception:
            return False
        try:
            saved = termios.tcgetattr(fd)
            attrs = termios.tcgetattr(fd)
            lflag = attrs[3]
            lflag &= ~(termios.ICANON | termios.ECHO | termios.ECHONL)
            lflag |= termios.ISIG
            attrs[3] = lflag
            cc = list(attrs[6])
            cc[termios.VMIN] = 1
            cc[termios.VTIME] = 0
            attrs[6] = cc
            termios.tcsetattr(fd, termios.TCSADRAIN, attrs)
        except Exception:
            return False
        self._fd = fd
        self._saved = saved
        self._stop.clear()
        self._thread = threading.Thread(target=self._loop, daemon=True)
        self._thread.start()
        return True

    def _loop(self) -> None:
        fd = self._fd
        while not self._stop.is_set() and fd is not None:
            try:
                ready, _, _ = select.select([fd], [], [], 0.05)
            except (InterruptedError, OSError, ValueError):
                break
            if not ready:
                continue
            try:
                data = os.read(fd, 64)
            except OSError:
                continue
            if not data:
                continue
            if b"\x02" in data:
                try:
                    self.on_ctrl_b()
                except Exception:
                    pass

    def stop(self) -> None:
        self._stop.set()
        thread = self._thread
        if thread is not None and thread.is_alive() and thread is not threading.current_thread():
            thread.join(timeout=0.3)
        if self._fd is not None and self._saved is not None and termios is not None:
            try:
                termios.tcsetattr(self._fd, termios.TCSADRAIN, self._saved)
            except Exception:
                pass
        self._saved = None
        self._thread = None
        self._fd = None


# --------------------------------------------------------------------------- #
# Text measurement / styling helpers
# --------------------------------------------------------------------------- #

def _truncate(text: str, width: int) -> str:
    """Cut text to at most ``width`` terminal cells, adding an ellipsis."""
    if width <= 0:
        return ""
    if cell_len(text) <= width:
        return text
    if width == 1:
        return "…"
    out: list[str] = []
    used = 0
    for ch in text:
        w = cell_len(ch)
        if used + w > width - 1:
            break
        out.append(ch)
        used += w
    return "".join(out) + "…"


def _pad_right(text: str, width: int) -> str:
    pad = width - cell_len(text)
    return text + " " * pad if pad > 0 else text


def _truncate_left(text: str, width: int) -> str:
    """Cut the start of text to fit ``width`` cells, keeping the tail."""
    if width <= 0:
        return ""
    if cell_len(text) <= width:
        return text
    if width == 1:
        return "…"
    kept: list[str] = []
    used = 0
    for ch in reversed(text):
        w = cell_len(ch)
        if used + w > width - 1:
            break
        kept.append(ch)
        used += w
    return "…" + "".join(reversed(kept))


def _visible_width(text: str) -> int:
    """Width of a single ANSI-styled row after stripping SGR sequences."""
    return cell_len(re.sub(r"\x1b\[[0-9;?]*[A-Za-z]", "", text))


_COLOR_SYSTEMS = {
    "truecolor": ColorSystem.TRUECOLOR,
    "256": ColorSystem.EIGHT_BIT,
    "standard": ColorSystem.STANDARD,
    "windows": ColorSystem.WINDOWS,
}


def _color_code(hex_color: str, ui: UI, bold: bool = False) -> str:
    """ANSI SGR prefix for a palette color, downgraded for the terminal."""
    codes: list[str] = []
    if bold:
        codes.append("1")
    if ui.use_color:
        name = str(ui.console.color_system or "standard")
        system = _COLOR_SYSTEMS.get(name, ColorSystem.STANDARD)
        try:
            color = Color.parse(hex_color).downgrade(system)
            codes.extend(color.get_ansi_codes())
        except Exception:
            pass
    if not codes:
        return ""
    return "\x1b[" + ";".join(codes) + "m"


RESET = "\x1b[0m"
REVERSE = "\x1b[7m"


def command_menu_matches(
    entries: Sequence[MenuEntry],
    line: str,
    suppressed: str | None = None,
) -> list[MenuEntry]:
    """Filter slash-command entries for the current input line.

    Slash commands only appear while the line is still the command token (no
    argument yet). An exact match is always selected first so Enter runs what
    was typed, while prefix matches remain discoverable.
    """
    if suppressed is not None and line == suppressed:
        return []
    if not line.startswith("/") or " " in line or "\t" in line:
        return []
    prefix = line.lower()
    matches = [
        entry
        for entry in entries
        if entry.label.lower().startswith(prefix)
    ]
    matches.sort(key=lambda entry: 0 if entry.label.lower() == prefix else 1)
    return matches


def render_command_menu(
    ui: UI,
    entries: Sequence[MenuEntry],
    index: int,
    scroll: int,
    width: int,
    max_visible: int,
    *,
    title: str = "Slash commands",
    hint: str = "↑↓ move · Enter run · Tab insert · Esc close · type to filter",
    query: str = "",
) -> tuple[list[str], int, int]:
    """Render a command palette as ANSI rows (header, entries, footer hint).

    Returns ``(rows, shown_count, scroll_offset)``. The header and footer make
    the menu read as one surface in both the idle editor and the live dock.
    With no matching entries the palette stays visible with a no-match row so
    the input does not jump around and Enter still submits the typed line.
    """
    entries = list(entries)
    total = len(entries)
    accent = _color_code(ACCENT, ui, bold=True)
    muted = _color_code(MUTED, ui)
    rows: list[str] = []
    noun = "match" if total == 1 else "matches"
    if accent:
        header = accent + "  ◆ " + title + RESET
    else:
        header = "  ◆ " + title
    header += muted + f"  ·  {total} {noun}" + RESET if muted else f"  ·  {total} {noun}"
    rows.append(_truncate_ansi(header, width) if width > 0 else "")

    if not entries:
        token = query.strip() or "/"
        message = f"  No matching commands for {token} · Enter submits it as typed"
        message = _truncate(message, width)
        rows.append(muted + message + RESET if muted else message)
        empty_hint = "  Esc close · Backspace edit · type / to list all commands"
        empty_hint = _truncate(empty_hint, width)
        rows.append(muted + empty_hint + RESET if muted else empty_hint)
        return rows, 0, 0

    max_visible = max(1, int(max_visible))
    max_visible = min(total, max_visible)
    index = max(0, min(index, total - 1))

    if index < scroll:
        scroll = index
    elif index >= scroll + max_visible:
        scroll = index - max_visible + 1
    scroll = max(0, min(scroll, max(0, total - max_visible)))
    visible = entries[scroll : scroll + max_visible]
    label_width = max((cell_len(entry.label) for entry in entries), default=0)
    label_width = min(label_width, max(4, min(18, width // 3)))

    for offset, entry in enumerate(visible):
        row_index = scroll + offset
        selected = row_index == index
        marker = "  ❯ " if selected else "    "
        budget = max(0, width - cell_len(marker))
        label_budget = min(label_width, max(4, budget - 6))
        label = _truncate(entry.label, label_budget)
        label_pad = " " * max(0, label_budget - cell_len(label))
        desc_budget = budget - label_budget - 2
        desc = ""
        if entry.description and desc_budget >= 6:
            desc = _truncate(entry.description, desc_budget)

        if selected:
            plain = marker + label + label_pad
            if desc:
                plain += "  " + desc
            plain = _pad_right(plain, width)
            rows.append(REVERSE + plain + RESET)
        else:
            line = (accent + marker + RESET) if accent else marker
            if accent:
                line += accent + label + RESET
            else:
                line += label
            line += label_pad
            if desc:
                if muted:
                    line += "  " + muted + desc + RESET
                else:
                    line += "  " + desc
            rows.append(line)

    footer = f"  {hint}  ·  {index + 1}/{total}"
    footer = _truncate(footer, width)
    if muted:
        footer = muted + footer + RESET
    rows.append(footer)
    return rows, len(visible), scroll


def _truncate_ansi(text: str, width: int) -> str:
    """Trim a styled one-line ANSI string to ``width`` terminal cells."""
    if width <= 0:
        return ""
    if cell_len(text) <= width:
        return text
    # Header text is short; if it overflows, rebuild it as plain clipped text.
    plain = re.sub(r"\x1b\[[0-9;]*m", "", text)
    return _truncate(plain, width)


def render_status_line(
    ui: UI,
    items: Sequence[tuple[Any, ...]] | None,
    width: int,
    version_label: str = DEFAULT_VERSION_LABEL,
) -> str:
    """Render the prompt footer: model/usage/context/tokens plus version badge."""
    muted = _color_code(MUTED, ui)
    accent = _color_code(ACCENT, ui, bold=True)
    version_code = _color_code(VIOLET, ui, bold=True)
    entries = list(items or [])
    right = version_label
    right_w = cell_len(right)

    pieces: list[tuple[str, str]] = [("  ", "")]
    for index, item in enumerate(entries):
        if len(item) < 2:
            continue
        label = str(item[0])
        value = str(item[1])
        color = item[2] if len(item) > 2 else None
        if index:
            pieces.append(("  ·  ", muted))
        pieces.append((label + " ", muted))
        if color:
            value_code = _color_code(str(color), ui, bold=True)
        else:
            value_code = accent
        pieces.append((value, value_code))

    avail = max(0, width - right_w - 1)
    parts: list[str] = []
    used = 0
    for text, code in pieces:
        if used >= avail:
            break
        remaining = avail - used
        if cell_len(text) > remaining:
            text = _truncate(text, remaining)
        used += cell_len(text)
        if code:
            parts.append(code + text + RESET)
        else:
            parts.append(text)
    gap = max(1, width - used - right_w)
    version = version_code + right + RESET if version_code else right
    return "".join(parts) + " " * gap + version


# --------------------------------------------------------------------------- #
# Line editor
# --------------------------------------------------------------------------- #

class _Editor:
    def __init__(
        self,
        term: _Terminal,
        ui: UI,
        prompt_glyph: str,
        command_entries: list[MenuEntry],
        completer: Callable[[str], list[tuple[str, str]]] | None,
        history: list[str],
        status_items: Callable[[], Sequence[tuple[Any, ...]]] | None = None,
        version_label: str = DEFAULT_VERSION_LABEL,
        thinking_region: Callable[[], tuple[int, int | None, int | None] | None] | None = None,
        thinking_toggle: Callable[[], bool] | None = None,
        notifier: Callable[[], Sequence[Any]] | None = None,
        landing: bool = False,
        landing_details: dict[str, str] | None = None,
    ) -> None:
        self.term = term
        self.ui = ui
        self.command_entries = list(command_entries)
        self.completer = completer
        self.history = history
        self.status_items = status_items
        self.version_label = version_label
        self.thinking_region = thinking_region
        self.thinking_toggle = thinking_toggle
        self.notifier = notifier
        self.landing = landing
        self.landing_details = dict(landing_details or {})
        self._thinking_hit: tuple[int, int] | None = None
        self._resized = False
        self._placeholder_plain = "Type a message or /command to start…"

        self.chars: list[str] = []
        self.cursor = 0

        self.hist_index: int | None = None
        self.hist_draft = ""

        self.menu_mode: str | None = None  # "command" | "file" | "complete" | None
        self.menu_entries: list[MenuEntry] = []
        self.menu_index = 0
        self.menu_scroll = 0
        self.menu_shown = 0
        self.menu_top = 0
        self.command_prefix: str | None = None
        self.menu_suppressed: str | None = None

        self.top_row = 1
        self.input_rows = 1
        self.mouse_on = False

        self._prompt_plain = prompt_glyph + " "
        self._prompt_w = cell_len(self._prompt_plain)
        prompt_color = ACCENT if prompt_glyph == "❯" else MUTED
        prompt_code = _color_code(prompt_color, ui, bold=True)
        self._prompt_ansi = (
            prompt_code + self._prompt_plain + RESET if prompt_code else self._prompt_plain
        )
        self._accent = _color_code(ACCENT, ui, bold=True)
        self._muted = _color_code(MUTED, ui)
        self._text = _color_code(TEXT, ui)
        self._gutter = _color_code(GUTTER, ui)
        self._version_code = _color_code(VIOLET, ui, bold=True)

    # -- text state -------------------------------------------------------- #

    @property
    def text(self) -> str:
        return "".join(self.chars)

    def set_text(self, value: str, cursor: int | None = None) -> None:
        self.chars = list(value)
        if cursor is None:
            self.cursor = len(self.chars)
        else:
            self.cursor = max(0, min(cursor, len(self.chars)))

    def _insert(self, text: str) -> None:
        if not text:
            return
        chars = list(text)
        self.chars[self.cursor : self.cursor] = chars
        self.cursor += len(chars)
        self._on_edit()

    def _on_edit(self) -> None:
        self.hist_index = None
        self.hist_draft = ""
        self.menu_suppressed = None
        if self.menu_mode == "complete":
            self._close_menu()
        self._refresh_command_menu()

    def _remember(self, text: str) -> None:
        if not text.strip():
            return
        if not self.history or self.history[-1] != text:
            self.history.append(text)
        if len(self.history) > 5000:
            del self.history[: len(self.history) - 5000]

    # -- menus ------------------------------------------------------------- #

    def _close_menu(self) -> None:
        self.menu_mode = None
        self.menu_entries = []
        self.menu_index = 0
        self.menu_scroll = 0
        self.menu_shown = 0
        self.menu_top = 0
        self.command_prefix = None

    _AT_TOKEN_RE = re.compile(r"(?:^|\s)@([^\s]*)$")

    def _at_token(self) -> bool:
        return self._AT_TOKEN_RE.search(self.text) is not None

    def _file_menu_entries(self, line: str) -> list[MenuEntry]:
        if self.completer is None:
            return []
        try:
            candidates = self.completer(line)
        except Exception:
            return []
        entries: list[MenuEntry] = []
        for value, description in candidates:
            stripped = value.strip()
            label = stripped.rsplit(None, 1)[-1] if stripped else value
            entries.append(MenuEntry(label=label, description=description, value=value))
        return entries

    def _refresh_command_menu(self) -> None:
        if self.menu_mode == "complete":
            return
        line = self.text
        if line.startswith("/") and " " not in line and line != self.menu_suppressed:
            entries = command_menu_matches(
                self.command_entries, line, self.menu_suppressed
            )
            if self.menu_mode != "command" or self.command_prefix != line:
                self.command_prefix = line
                self.menu_entries = entries
                self.menu_index = 0
                self.menu_scroll = 0
                self.menu_mode = "command"
            else:
                self.menu_entries = entries
                if entries and self.menu_index >= len(entries):
                    self.menu_index = len(entries) - 1
                elif not entries:
                    self.menu_index = 0
            return
        if (
            self._at_token()
            and line != self.menu_suppressed
            and self.completer is not None
        ):
            entries = self._file_menu_entries(line)
            if not entries:
                if self.menu_mode == "file":
                    self._close_menu()
                return
            if self.menu_mode != "file" or self.command_prefix != line:
                self.command_prefix = line
                self.menu_entries = entries
                self.menu_index = 0
                self.menu_scroll = 0
                self.menu_mode = "file"
            else:
                self.menu_entries = entries
                if self.menu_index >= len(entries):
                    self.menu_index = len(entries) - 1
            return
        if self.menu_mode in ("command", "file"):
            self._close_menu()

    def _move_menu(self, delta: int) -> None:
        if not self.menu_entries:
            return
        self.menu_index = (self.menu_index + delta) % len(self.menu_entries)

    def _apply_menu_entry(self) -> str | None:
        """Apply the highlighted entry.

        Command menus return the command to submit; completion menus update
        the line and return None so editing continues.
        """
        if not self.menu_entries:
            return None
        entry = self.menu_entries[self.menu_index]
        mode = self.menu_mode
        self.set_text(entry.value)
        self._close_menu()
        if mode == "command":
            return entry.value
        return None

    def _handle_tab(self) -> None:
        if self.menu_mode == "command":
            if not self.menu_entries:
                return
            entry = self.menu_entries[self.menu_index]
            self.set_text(entry.value + " ")
            self._close_menu()
            self.menu_suppressed = None
            return
        if self.menu_mode in ("complete", "file"):
            self._apply_menu_entry()
            return
        if self.completer is None:
            return
        candidates = self.completer(self.text)
        if not candidates:
            return
        if len(candidates) == 1:
            value, _ = candidates[0]
            if value != self.text:
                self.set_text(value)
                self._on_edit()
            return
        self.menu_mode = "complete"
        self.menu_entries = [
            MenuEntry(label=value, description=description, value=value)
            for value, description in candidates
        ]
        self.menu_index = 0
        self.menu_scroll = 0
        self.command_prefix = None
        self.menu_suppressed = None

    def _handle_mouse(self, key: Key) -> str | None:
        if self.menu_mode is not None and self.menu_entries and self.menu_top > 0:
            block_top = self.menu_top - 1
            block_bottom = self.menu_top + self.menu_shown
            if not (block_top <= key.y <= block_bottom):
                return None
            if key.button == 64:  # wheel up
                self._move_menu(-1)
                return None
            if key.button == 65:  # wheel down
                self._move_menu(1)
                return None
            if key.button == 0:
                offset = key.y - self.menu_top
                if 0 <= offset < self.menu_shown:
                    index = self.menu_scroll + offset
                    if 0 <= index < len(self.menu_entries):
                        self.menu_index = index
                        return self._apply_menu_entry()
        return None

    # -- history ----------------------------------------------------------- #

    def _history_move(self, delta: int) -> None:
        if not self.history:
            return
        if self.hist_index is None:
            if delta >= 0:
                return
            self.hist_draft = self.text
            self.hist_index = len(self.history) - 1
        else:
            new_index = self.hist_index + delta
            if new_index < 0:
                return
            if new_index >= len(self.history):
                self.hist_index = None
                self.set_text(self.hist_draft)
                self.menu_suppressed = self.text
                self._close_menu()
                return
            self.hist_index = new_index
        self.set_text(self.history[self.hist_index])
        self.menu_suppressed = self.text
        self._close_menu()

    # -- key handling ------------------------------------------------------ #

    def handle_key(self, key: Key) -> tuple[str, str] | None:
        kind = key.kind

        if kind == "char":
            self._insert(key.text)
            return None
        if kind == "paste":
            self._insert(key.text)
            return None
        if kind == "enter":
            if self.menu_mode == "command":
                value = self._apply_menu_entry()
                return ("submit", value if value is not None else self.text)
            if self.menu_mode in ("complete", "file"):
                self._apply_menu_entry()
                return None
            return ("submit", self.text)
        if kind == "tab":
            self._handle_tab()
            return None
        if kind == "shift-tab":
            if self.menu_mode is not None:
                self._move_menu(-1)
            return None
        if kind == "backspace":
            if self.cursor > 0:
                del self.chars[self.cursor - 1]
                self.cursor -= 1
                self._on_edit()
            return None
        if kind == "delete":
            if self.cursor < len(self.chars):
                del self.chars[self.cursor]
                self._on_edit()
            return None
        if kind in ("left", "ctrl-b"):
            self.cursor = max(0, self.cursor - 1)
            return None
        if kind == "right":
            self.cursor = min(len(self.chars), self.cursor + 1)
            return None
        if kind == "home":
            self.cursor = 0
            return None
        if kind == "end":
            self.cursor = len(self.chars)
            return None
        if kind == "ctrl-k":
            if self.cursor < len(self.chars):
                del self.chars[self.cursor :]
                self._on_edit()
            return None
        if kind == "ctrl-u":
            if self.cursor > 0:
                del self.chars[: self.cursor]
                self.cursor = 0
                self._on_edit()
            return None
        if kind == "ctrl-w":
            end = self.cursor
            start = end
            while start > 0 and self.chars[start - 1].isspace():
                start -= 1
            while start > 0 and not self.chars[start - 1].isspace():
                start -= 1
            if start < end:
                del self.chars[start:end]
                self.cursor = start
                self._on_edit()
            return None
        if kind == "ctrl-l":
            self.term.write("\x1b[2J\x1b[H")
            self.top_row = 1
            return None
        if kind == "ctrl-t":
            self._toggle_thinking()
            return None
        if kind == "esc":
            if self.menu_mode in ("command", "file"):
                self.menu_suppressed = self.text
                self._close_menu()
            elif self.menu_mode is not None:
                self._close_menu()
            return None
        if kind == "up":
            if self.menu_mode is not None:
                self._move_menu(-1)
            else:
                self._history_move(-1)
            return None
        if kind == "down":
            if self.menu_mode is not None:
                self._move_menu(1)
            else:
                self._history_move(1)
            return None
        if kind == "pgup":
            if self.menu_mode is not None:
                self._move_menu(-max(1, self.menu_shown))
            else:
                return ("scroll", "up")
            return None
        if kind == "pgdn":
            if self.menu_mode is not None:
                self._move_menu(max(1, self.menu_shown))
            return None
        if kind == "mouse":
            if self.menu_mode is not None and self.menu_entries:
                submitted = self._handle_mouse(key)
                if submitted is not None:
                    return ("submit", submitted)
                return None
            if key.button == 64:  # wheel up
                return ("scroll", "up")
            return None
        if kind == "ctrl-c":
            return ("interrupt", "")
        if kind == "ctrl-d":
            if not self.chars:
                return ("eof", "")
            if self.cursor < len(self.chars):
                del self.chars[self.cursor]
                self._on_edit()
            return None
        return None

    # -- rendering --------------------------------------------------------- #

    def _size(self) -> tuple[int, int]:
        fallback = (
            max(20, int(self.ui.console.width or 80)),
            max(6, int(self.ui.console.height or 24)),
        )
        width, height = terminal_size(fallback)
        return max(20, width), max(6, height)

    def _render_input(self, width: int) -> tuple[list[str], int, int]:
        prompt_ansi = self._prompt_ansi
        prompt_w = self._prompt_w
        if prompt_w > width:
            prompt_plain = _truncate(self._prompt_plain, width)
            prompt_ansi = prompt_plain
            prompt_w = cell_len(prompt_plain)

        rows: list[list[str]] = [[prompt_ansi]]
        row_w = prompt_w
        cursor_row: int | None = None
        cursor_col = 0

        if self.cursor == 0:
            cursor_row, cursor_col = 0, row_w

        for index, ch in enumerate(self.chars):
            w = cell_len(ch)
            if row_w + w > width and row_w > 0:
                rows.append([])
                row_w = 0
            if index == self.cursor:
                cursor_row, cursor_col = len(rows) - 1, row_w
            rows[-1].append(ch)
            row_w += w

        if cursor_row is None:
            cursor_row, cursor_col = len(rows) - 1, row_w
        if cursor_col >= width:
            cursor_row += 1
            cursor_col = 0

        rendered = ["".join(parts) for parts in rows]
        return rendered, cursor_row, cursor_col

    def _render_landing(self, width: int) -> tuple[list[str], int, int, int, int]:
        """Render the centered landing input + attached details box.

        Returns ``(rows, cursor_row, cursor_col, left, box_width)`` where row
        and column are zero-based coordinates within the rendered rows.
        """
        box_w = max(12, min(width - 4, 72))
        inner_w = max(1, box_w - 4)
        input_rows, cursor_row, cursor_col = self._render_input(inner_w)
        if not self.chars:
            avail = max(0, inner_w - self._prompt_w)
            if avail > 0:
                placeholder = _truncate(self._placeholder_plain, avail)
                if self._muted:
                    placeholder = self._muted + placeholder + RESET
                input_rows[0] += placeholder

        fitted: list[str] = []
        for row in input_rows:
            visible = _visible_width(row)
            if visible < inner_w:
                row += " " * (inner_w - visible)
            elif visible > inner_w:
                row = _truncate_ansi(row, inner_w)
            fitted.append(row)

        details = self.landing_details
        agent_name = str(details.get("agent") or "Build")
        model_name = str(details.get("model") or "no model")
        provider_name = str(details.get("provider") or "not connected")
        directory = str(details.get("directory") or "")

        agent_code = _color_code(ACCENT, self.ui, bold=True)
        model_code = _color_code(VIOLET, self.ui, bold=True)
        provider_code = self._muted
        info_plain_parts = [agent_name, "  ·  ", model_name]
        if provider_name:
            info_plain_parts.extend(["  ·  ", provider_name])
        info_plain = "".join(info_plain_parts)
        if cell_len(info_plain) > inner_w:
            # Keep the agent name and fit the rest as a single clipped line.
            room_for_rest = max(0, inner_w - cell_len(agent_name) - 2)
            info_plain = agent_name + "  ·  " + _truncate(
                model_name + ("  ·  " + provider_name if provider_name else ""),
                room_for_rest,
            )
            info_plain = _truncate(info_plain, inner_w)
        info_row = (
            (agent_code + agent_name + RESET if agent_code else agent_name)
            + "  ·  "
            + (model_code + model_name + RESET if model_code else model_name)
        )
        remaining = inner_w - cell_len(agent_name) - 5 - cell_len(model_name)
        if provider_name and remaining >= 5:
            shown_provider = _truncate(provider_name, max(0, remaining - 5))
            info_row += "  ·  " + (
                provider_code + shown_provider + RESET
                if provider_code
                else shown_provider
            )
        visible = _visible_width(info_row)
        if visible < inner_w:
            info_row += " " * (inner_w - visible)
        elif visible > inner_w:
            info_row = _truncate_ansi(info_row, inner_w)

        left = max(0, (width - box_w) // 2)
        pad = " " * left
        top_rule = "╭" + "─" * (box_w - 2) + "╮"
        middle_rule = "├" + "─" * (box_w - 2) + "┤"
        bottom_rule = "╰" + "─" * (box_w - 2) + "╯"
        if self._gutter:
            top_rule = self._gutter + top_rule + RESET
            middle_rule = self._gutter + middle_rule + RESET
            bottom_rule = self._gutter + bottom_rule + RESET
            wall = self._gutter + "│" + RESET
        else:
            wall = "│"
        rows = [pad + top_rule]
        for row in fitted:
            rows.append(pad + wall + " " + row + " " + wall)
        rows.append(pad + middle_rule)
        rows.append(pad + wall + " " + info_row + " " + wall)
        rows.append(pad + bottom_rule)

        # Directory lives in its own compact box aligned to the left edge
        # below the input/details box, without labels.
        if directory:
            dir_text = _truncate_left(directory, max(4, box_w - 6))
            dir_w = min(box_w, max(12, cell_len(dir_text) + 6))
            dir_inner = max(1, dir_w - 4)
            dir_text = _truncate_left(directory, dir_inner)
            dir_styled = (
                self._text + dir_text + RESET if self._text else dir_text
            )
            dir_visible = _visible_width(dir_styled)
            if dir_visible < dir_inner:
                dir_styled += " " * (dir_inner - dir_visible)
            dir_top = "╭" + "─" * (dir_w - 2) + "╮"
            dir_bottom = "╰" + "─" * (dir_w - 2) + "╯"
            if self._gutter:
                dir_top = self._gutter + dir_top + RESET
                dir_bottom = self._gutter + dir_bottom + RESET
            dir_pad = " " * left
            rows.append(dir_pad + dir_top)
            rows.append(dir_pad + wall + " " + dir_styled + " " + wall)
            rows.append(dir_pad + dir_bottom)

        cursor_row += 1
        cursor_col = left + 2 + cursor_col
        return rows, cursor_row, cursor_col, left, box_w

    def _rule(self, width: int) -> str:
        line = "─" * max(1, width)
        if self._gutter:
            return self._gutter + line + RESET
        return line

    def _render_status(self, width: int) -> str:
        items: list[tuple[Any, ...]] = []
        if self.status_items is not None:
            try:
                items = list(self.status_items())
            except Exception:
                items = []
        return render_status_line(self.ui, items, width, self.version_label)

    def _update_thinking_hit(self, height: int) -> None:
        self._thinking_hit = None
        if self.thinking_region is None:
            return
        try:
            info = self.thinking_region()
        except Exception:
            return
        if not info:
            return
        total, start, end = info
        if start is None or total <= 0:
            return
        if end is None:
            end = start
        lo = max(1, self.top_row - total + start)
        hi = min(height, self.top_row - total + end)
        if lo <= hi:
            self._thinking_hit = (lo, hi)

    def _toggle_thinking(self) -> None:
        if self.thinking_toggle is None or self.thinking_region is None:
            return
        try:
            info = self.thinking_region()
        except Exception:
            return
        if not info:
            return
        total, start, _end = info
        if start is None or total <= 0:
            return
        clear_row = max(1, self.top_row - total)
        self.term.write(f"\x1b[{clear_row};1H\x1b[J")
        self.term.set_newline_mode(True)
        try:
            self.thinking_toggle()
        finally:
            self.term.set_newline_mode(False)
        position = self.term.query_cursor(0.25)
        if position is not None:
            self.top_row = max(1, position[0])
        else:
            try:
                info2 = self.thinking_region()
            except Exception:
                info2 = None
            total2 = info2[0] if info2 else total
            height = self._size()[1]
            self.top_row = max(1, min(height, clear_row + total2))
        self.draw()

    def _render_menu(
        self,
        width: int,
        height: int,
        base_count: int,
        room_override: int | None = None,
    ) -> tuple[list[str], int]:
        if self.menu_mode is None:
            return [], 0
        entries = self.menu_entries

        # Leave room for the header, footer hint, and a little breathing room.
        if room_override is None:
            room = max(1, height - base_count - 3)
        else:
            room = max(1, room_override)
        max_visible = max(1, min(len(entries), 9, room)) if entries else 1
        hint = (
            "↑↓ move · Enter run · Tab insert · Esc close · type to filter"
            if self.menu_mode == "command"
            else "↑↓ move · Enter insert · Tab insert · Esc close · type to filter"
        )
        rows, shown, scroll = render_command_menu(
            self.ui,
            entries,
            self.menu_index,
            self.menu_scroll,
            width,
            max_visible,
            title="Slash commands" if self.menu_mode == "command" else "Files & completions",
            hint=hint,
            query=self.text if self.menu_mode == "command" else "",
        )
        self.menu_scroll = scroll
        return rows, shown

    def draw(self) -> None:
        width, height = self._size()
        if self.landing:
            base_rows, cursor_row, cursor_col, left, box_w = self._render_landing(width)
            base_count = len(base_rows)
            box_bottom = self.top_row + base_count - 1
            # Keep the palette below the box without pushing the centered
            # landing block upward (header + hint take two rows).
            menu_room = max(1, height - box_bottom - 2)
            menu_rows, shown = self._render_menu(
                box_w, height, base_count, room_override=menu_room
            )
            menu_rows = [" " * left + row for row in menu_rows]
            menu_count = len(menu_rows)
            all_rows = base_rows + menu_rows
        else:
            input_rows, cursor_row, cursor_col = self._render_input(width)
            self.input_rows = len(input_rows)
            # top rule, prompt input, bottom rule, status line (model/usage/context/tokens)
            base_rows = (
                [self._rule(width)]
                + input_rows
                + [self._rule(width), self._render_status(width)]
            )
            base_count = len(base_rows)
            menu_rows, shown = self._render_menu(width, height, base_count)
            menu_count = len(menu_rows)
            all_rows = menu_rows + base_rows
        total = len(all_rows)

        top = self.top_row
        scroll = max(0, top + total - 1 - height)
        if scroll:
            top = max(1, top - scroll)
        if top + total - 1 > height:
            top = max(1, height - total + 1)
        self.top_row = top

        self.menu_shown = shown
        if self.landing:
            # The command palette sits just below the centered input box.
            self.menu_top = top + base_count + 1 if menu_rows else 0
        else:
            # Menu rows sit directly above the top rule: header, entries, hint.
            self.menu_top = top + 1 if menu_rows else 0
        self._update_thinking_hit(height)

        out: list[str] = []
        # Keep mouse reporting on so wheel events can open the in-app
        # scrollback view and clicks can drive the menu.
        if not self.mouse_on:
            out.append("\x1b[?1000h\x1b[?1006h")
            self.mouse_on = True

        out.append("\x1b[?25l")
        if scroll:
            # LF at the bottom row scrolls the screen; this keeps previously
            # printed output intact instead of overwriting it.
            out.append(f"\x1b[{height};1H" + "\n" * scroll)
        out.append(f"\x1b[{top};1H\x1b[J")

        for index, row in enumerate(all_rows):
            if index:
                out.append("\r\n")
            out.append(row)
            out.append("\x1b[K")

        if self.landing:
            crow = top + cursor_row
            bottom_row = top + total - 1
            if bottom_row < height and self.version_label:
                version = self.version_label
                vcol = max(1, width - cell_len(version) + 1)
                styled = (
                    self._version_code + version + RESET
                    if self._version_code
                    else version
                )
                out.append(f"\x1b[{height};{vcol}H{styled}")
        else:
            # cursor sits inside the prompt input row (below menu + top rule)
            crow = top + menu_count + 1 + cursor_row
        ccol = cursor_col + 1
        if ccol > width:
            crow += 1
            ccol = 1
        out.append(f"\x1b[{crow};{ccol}H\x1b[?25h")
        self.term.write("".join(out))

    def _finish_prompt(self, submitted: str | None = None) -> None:
        """Erase the prompt chrome and leave a single transcript line.

        With *submitted* the line is reprinted as ``❯ text`` in the row where
        the top rule was; with None (EOF / interrupt) the chrome is just
        cleared so later output starts at the same row.
        """
        row = max(1, self.top_row)
        out = [f"\x1b[{row};1H\x1b[J"]
        if submitted is not None:
            out.append(self._prompt_ansi + submitted + "\r\n")
        self.term.write("".join(out))

    def _print_above_prompt(self, notes: Sequence[Any]) -> None:
        """Print notification lines above the prompt chrome and redraw."""
        if not notes:
            return
        _width, height = self._size()
        row = max(1, self.top_row)
        self.term.write(f"\x1b[{row};1H\x1b[J")
        self.term.set_newline_mode(True)
        try:
            for index, note in enumerate(notes):
                if index:
                    self.ui.console.print()
                self.ui.console.print(note)
        finally:
            self.term.set_newline_mode(False)
        position = self.term.query_cursor(0.25)
        if position is not None:
            self.top_row = max(1, position[0])
        else:
            self.top_row = max(1, min(height, row + len(notes)))
        self.draw()

    def _handle_resize(self) -> None:
        """Re-anchor the prompt after SIGWINCH and redraw at the new size."""
        self._resized = False
        self._close_menu()
        width, height = self._size()
        if self.landing:
            self.top_row = max(1, min(self.top_row, height))
        else:
            _rows, cursor_row, _cursor_col = self._render_input(width)
            position = self.term.query_cursor(0.2)
            if position is not None:
                self.top_row = max(1, min(height, position[0] - 1 - cursor_row))
            else:
                self.top_row = max(1, min(self.top_row, height))
        self.term.write(f"\x1b[{self.top_row};1H\x1b[J")
        self.draw()

    # -- main loop --------------------------------------------------------- #

    def run(self) -> str | None:
        width, height = self._size()
        position = self.term.query_cursor(0.25)
        fallback = getattr(self.ui, "landing_top_row", None)
        if position is not None:
            self.top_row = position[0]
        elif self.landing and fallback:
            self.top_row = max(1, int(fallback))
        else:
            self.top_row = max(1, height - 1)
        previous_winch: Any = None
        winch_installed = False
        if hasattr(signal, "SIGWINCH"):
            def _on_winch(_signum: int, _frame: Any) -> None:
                self._resized = True

            try:
                previous_winch = signal.getsignal(signal.SIGWINCH)
                signal.signal(signal.SIGWINCH, _on_winch)
                winch_installed = True
            except (ValueError, OSError):
                winch_installed = False
        self.draw()
        try:
            while True:
                if self._resized:
                    self._handle_resize()
                key = self.term.read_key(0.15)
                if key is None:
                    if self._resized:
                        self._handle_resize()
                        continue
                    if self.notifier is not None:
                        try:
                            notes = list(self.notifier() or [])
                        except Exception:
                            notes = []
                        if notes:
                            self._print_above_prompt(notes)
                    continue
                if self._resized:
                    self._handle_resize()
                if key.kind == "unknown":
                    continue
                if key.kind == "mouse" and key.button == -1:
                    continue
                result = self.handle_key(key)
                if result is None:
                    self.draw()
                    continue
                action, payload = result
                if action == "submit":
                    self._close_menu()
                    if self.landing and not payload.strip():
                        self.set_text("")
                        self.draw()
                        continue
                    self.draw()
                    self._remember(payload)
                    self._finish_prompt(payload)
                    return payload
                if action == "scroll":
                    self._close_menu()
                    from .transcript import run_scroll_overlay

                    run_scroll_overlay(self.ui, initial_offset=3)
                    self.mouse_on = False
                    self.draw()
                    continue
                if action == "eof":
                    self._close_menu()
                    self.draw()
                    self._finish_prompt(None)
                    return None
                if action == "interrupt":
                    self._close_menu()
                    self.draw()
                    self._finish_prompt(None)
                    raise KeyboardInterrupt
        finally:
            if winch_installed:
                try:
                    signal.signal(signal.SIGWINCH, previous_winch)
                except (ValueError, OSError):
                    pass
            tail = ""
            if self.mouse_on:
                tail += "\x1b[?1000l\x1b[?1006l"
                self.mouse_on = False
            tail += "\x1b[?25h"
            self.term.write(tail)


def editor_available() -> bool:
    """True when the raw-mode editor can be used for this process."""
    if termios is None:
        return False
    try:
        return bool(sys.stdin.isatty() and sys.stdout.isatty())
    except Exception:
        return False


def edit_line(
    prompt_glyph: str,
    ui: UI,
    command_entries: list[MenuEntry],
    completer: Callable[[str], list[tuple[str, str]]] | None = None,
    history: list[str] | None = None,
    status_items: Callable[[], Sequence[tuple[Any, ...]]] | None = None,
    version_label: str = DEFAULT_VERSION_LABEL,
    thinking_region: Callable[[], tuple[int, int | None, int | None] | None] | None = None,
    thinking_toggle: Callable[[], bool] | None = None,
    notifier: Callable[[], Sequence[Any]] | None = None,
    initial_text: str = "",
    landing: bool = False,
    landing_details: dict[str, str] | None = None,
) -> str | None:
    """Read one line with the inline menu editor.

    Returns the submitted line, or None on Ctrl+D with an empty line. Raises
    KeyboardInterrupt on Ctrl+C. The terminal is restored before returning.
    """
    term = _Terminal(sys.stdin.fileno(), sys.stdout)
    editor = _Editor(
        term,
        ui,
        prompt_glyph,
        command_entries,
        completer,
        history if history is not None else [],
        status_items=status_items,
        version_label=version_label,
        thinking_region=thinking_region,
        thinking_toggle=thinking_toggle,
        notifier=notifier,
        landing=landing,
        landing_details=landing_details,
    )
    if initial_text:
        editor.set_text(initial_text)
    term.open()
    try:
        return editor.run()
    finally:
        tail = ""
        if editor.mouse_on:
            tail += "\x1b[?1000l\x1b[?1006l"
        tail += "\x1b[?25h"
        term.write(tail)
        term.close()
