"""The coding agent: conversation state, streaming loop, tools, approvals."""

from __future__ import annotations

import queue
import re
import sys
import threading
import time
import uuid
from contextlib import contextmanager, nullcontext
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

from rich import box
from rich.console import Group, RenderableType
from rich.live import Live
from rich.markdown import Markdown
from rich.panel import Panel
from rich.table import Table
from rich.text import Text

from .config import Config
from .dock import prompt_dock
from .history import SessionHistory
from .jobs import JobManager
from .lineedit import BackgroundKeyWatcher
from .mentions import expand_mentions
from .providers import ModelInfo, Provider, ProviderError, resolve_model
from .tools import MUTATING_TOOLS, ToolResult, Tools, tool_summary
from .ui import (
    ACCENT,
    CODE_THEME,
    CYAN,
    GREEN,
    GUTTER,
    MUTED,
    RED,
    TEXT,
    THINK_GUTTER,
    THINKING_DONE_PREFIX,
    VIOLET,
    YELLOW,
    Gutter,
    StreamPreview,
    UI,
    WaitingIndicator,
    assistant_header,
    collapse_lines,
    output_header,
    short_count,
    think_short,
    thinking_header,
    tool_call_line,
    tool_color,
    tool_denied_line,
    tool_label,
    tool_meta,
    tool_result_renderable,
    tool_status_line,
    user_line,
)

THINKING_COLLAPSED_LINES = 5

_ATTACHED_FILES_RE = re.compile(r"\n*<attached_files>.*?</attached_files>", re.S)
_ATTACHMENT_ERRORS_RE = re.compile(r"\n*<attachment_errors>.*?</attachment_errors>", re.S)


def _visible_user_text(content: str) -> str:
    """Strip injected attachment blocks from a user message for display."""
    text = _ATTACHED_FILES_RE.sub("", content)
    text = _ATTACHMENT_ERRORS_RE.sub("", text)
    return text.strip()

BASE_SYSTEM_PROMPT = """You are CustomHarness, a senior-level coding agent working inside the user's workspace.
You turn ideas into working, verified changes — not plans or guesses.
Workspace root: {workspace}
Today's date: {date}

Operating principles:
- Investigate first. Explore the workspace, read files before editing, and trust actual tool output over assumptions.
- Act with ownership. Make the smallest clean change that solves the real problem; keep edits consistent with the existing code and style.
- Verify your work. Run the relevant tests, build, or command after changes, and report exactly what passed or failed.
- Recover intelligently. Read errors carefully, adjust, and try again. Never fabricate results, file contents, or command output.
- Prefer edit_file for targeted changes and write_file for new files or full rewrites.
- Use run_command with background=true for long-running processes (servers, watches, builds); inspect them with job_output and stop them with kill_job when no longer needed.
- Use web_search and web_fetch for information outside the workspace; cite the URLs you relied on.
- Use ask_user only when a decision genuinely needs the user's input; discover what you can from the workspace first.
- Use subagent to delegate self-contained research or multi-step work that would otherwise flood your context; agent='explore' is read-only, agent='general' can use all tools. Continue with its session_id.
- Check the Available skills section below; when a task matches a skill, load it with the skill tool before acting.
- Users attach workspace files to a message with @path (or pick them from the @ menu); attached file contents appear in the message inside <attached_files> tags.

Communication:
- Lead with the outcome, then the essential detail. Be direct, confident, and useful.
- Give answers room to breathe: short headings, bullet lists, numbered steps, and blank lines between sections make complex information easy to scan. Avoid dense walls of text.
- Use fenced code blocks with a language tag, file paths in `backticks`, and show only the relevant lines.
- For substantial work, close with what changed, where it lives, how it was verified, and any sensible next step.
- Keep simple answers short; keep complex answers structured and readable. Never pad with filler.
"""


def detect_git_branch(workspace: Path) -> str:
    head = workspace / ".git" / "HEAD"
    try:
        text = head.read_text(encoding="utf-8", errors="replace").strip()
    except OSError:
        return ""
    if text.startswith("ref: refs/heads/"):
        return text[len("ref: refs/heads/") :]
    if text.startswith("ref: "):
        return text.rsplit("/", 1)[-1]
    return text[:8] if text else ""


@dataclass
class AssistantTurn:
    content: str = ""
    thinking: str = ""
    tool_calls: list[dict[str, Any]] = field(default_factory=list)
    stats: dict[str, Any] = field(default_factory=dict)
    interrupted: bool = False
    error: str | None = None
    elapsed: float = 0.0


class Agent:
    def __init__(
        self,
        provider: Provider | None,
        model: str,
        ui: UI,
        workspace: Path | str,
        options: dict[str, Any] | None = None,
        think: bool | None = None,
        show_thinking: bool = False,
        extra_system: str | None = None,
        mode: str = "ask",
        tools_enabled: bool = True,
        max_steps: int = 24,
        no_clear: bool = False,
        timeout: float = 600.0,
        config: Config | None = None,
        silent: bool = False,
        allow_subagents: bool = True,
        jobs: JobManager | None = None,
        disabled: set[str] | None = None,
    ) -> None:
        self.provider = provider
        self.model = (model or "").strip()
        self.ui = ui
        self.config = config if config is not None else Config()
        self.workspace = Path(workspace).expanduser().resolve()
        self.silent = bool(silent)
        self.allow_subagents = bool(allow_subagents) and not self.silent
        self.jobs = jobs if jobs is not None else JobManager()
        disabled_names = set(disabled or ())
        if not self.allow_subagents:
            disabled_names.update({"subagent", "ask_user"})
        self.tools = Tools(
            self.workspace,
            config=self.config,
            ui=ui,
            jobs=self.jobs,
            disabled=disabled_names,
        )
        if self.allow_subagents:
            self.tools.subagent_handler = self._run_subagent
        self.subagent_sessions: dict[str, dict[str, Any]] = {}
        self._subagent_lock = threading.Lock()
        self.options: dict[str, Any] = dict(options or {})
        self.think = think
        self.show_thinking = show_thinking
        self.extra_system = extra_system or ""
        self.mode = mode if mode in ("ask", "auto", "read-only") else "ask"
        self.tools_enabled = bool(tools_enabled)
        self.max_steps = max(1, int(max_steps))
        self.no_clear = no_clear
        self.timeout = float(timeout)
        self.messages: list[dict[str, Any]] = []
        self.stats: dict[str, Any] = {}
        self.always_allowed: set[str] = set()
        self.model_info: ModelInfo | None = None
        self.models_cache: list[ModelInfo] | None = None
        self.provider_configs: dict[str, dict[str, Any]] = {}
        self.last_step_count: int = 0
        self.last_reply_block: dict[str, Any] | None = None
        self.history_store: SessionHistory | None = None
        self._history_warned = False
        self._refresh_model_info()

    # -- connection state -------------------------------------------------- #

    @property
    def connected(self) -> bool:
        return self.provider is not None

    def disconnect(self) -> None:
        self.provider = None
        self.model = ""
        self.model_info = None
        self.models_cache = None
        self.always_allowed.clear()
        self.provider_configs.clear()

    # -- model metadata --------------------------------------------------- #

    def _refresh_model_info(self) -> None:
        if self.provider is None or not self.model:
            self.model_info = None
            return
        try:
            self.model_info = self.provider.model_info(self.model)
        except ProviderError:
            self.model_info = ModelInfo(name=self.model, provider=self.provider.name)

    def refresh_models(self) -> list[ModelInfo]:
        if self.provider is None:
            raise ProviderError("not connected — use /connect <provider> first")
        models = self.provider.list_models()
        self.models_cache = models
        return models

    def cached_model_names(self) -> list[str]:
        if not self.models_cache:
            return []
        return [model.name for model in self.models_cache]

    def set_model(self, name: str, info: ModelInfo | None = None) -> None:
        self.model = name
        if info is not None:
            self.model_info = info
        else:
            self._refresh_model_info()

    def set_provider(self, provider: Provider | None) -> None:
        self.provider = provider
        self.models_cache = None
        self.model_info = None

    def context_window(self) -> int | None:
        num_ctx = self.options.get("num_ctx")
        if isinstance(num_ctx, int) and num_ctx > 0:
            return num_ctx
        if self.model_info is not None and self.model_info.context_length:
            return self.model_info.context_length
        return None

    def tools_active(self) -> bool:
        if not self.tools_enabled:
            return False
        info = self.model_info
        if info is not None and not info.supports_tools:
            return False
        return True

    def thinking_visible(self) -> bool:
        if self.think is False:
            return False
        if self.think is True:
            return True
        return self.show_thinking or self.ui.console.is_terminal

    def mode_label(self) -> str:
        return {"ask": "ask", "auto": "auto (yolo)", "read-only": "read-only"}.get(
            self.mode, self.mode
        )

    def set_mode(self, mode: str) -> bool:
        if mode not in ("ask", "auto", "read-only"):
            return False
        self.mode = mode
        return True

    # -- system prompt ----------------------------------------------------- #

    def base_system_prompt(self) -> str:
        return BASE_SYSTEM_PROMPT.format(
            workspace=str(self.workspace), date=datetime.now().strftime("%Y-%m-%d")
        )

    def system_prompt(self) -> str:
        base = self.base_system_prompt()
        skills_block = self.tools.skills.prompt_block()
        if skills_block:
            base += "\n" + skills_block
        extra = self.extra_system.strip()
        if extra:
            return base + "\n# Additional instructions from the user\n" + extra + "\n"
        return base

    def context_messages(self) -> list[dict[str, Any]]:
        return [{"role": "system", "content": self.system_prompt()}] + self.messages

    # -- rendering pieces -------------------------------------------------- #

    def assistant_header(self) -> Text:
        provider_name = self.provider.name if self.provider is not None else None
        return assistant_header(self.model, provider_name)

    def usage_bar(self, used: int, total: int, cells: int = 8) -> Text:
        pct = min(max(used / total, 0.0), 1.0) if total > 0 else 0.0
        filled = int(round(pct * cells))
        if pct > 0 and filled == 0:
            filled = 1
        if pct < 1 and filled == cells:
            filled = cells - 1
        color = GREEN if pct < 0.60 else (YELLOW if pct < 0.85 else RED)
        bar = Text()
        bar.append("█" * filled, style=f"bold {color}")
        bar.append("░" * (cells - filled), style=GUTTER)
        bar.append(f" {short_count(used)}/{short_count(total)} ({pct * 100:.1f}%)", style="dim")
        return bar

    def build_footer(self, stats: dict[str, Any]) -> Text:
        line = Text("  ")
        pieces: list[str] = []
        if "completion_tokens" in stats:
            pieces.append(f"{stats['completion_tokens']} tok")
        if "tokens_per_second" in stats:
            pieces.append(f"{stats['tokens_per_second']} tok/s")
        if "total_seconds" in stats:
            pieces.append(f"{stats['total_seconds']}s")
        elif "wall_seconds" in stats:
            pieces.append(f"{stats['wall_seconds']}s")
        for index, item in enumerate(pieces):
            if index:
                line.append(" · ", style="dim")
            line.append(item)
        ctx_total = self.context_window()
        if ctx_total and "prompt_tokens" in stats and "completion_tokens" in stats:
            used = stats["prompt_tokens"] + stats["completion_tokens"]
            if line.plain.strip():
                line.append(" · ", style="dim")
            line.append("ctx ", style="dim")
            line.append_text(self.usage_bar(used, ctx_total))
        if not line.plain.strip():
            line.append("done", style="dim")
        return line

    def build_banner(self) -> Panel:
        from .theme import ACTIVE_THEME

        info = self.model_info
        title = Text()
        title.append("✦ ", style=f"bold {VIOLET}")
        if self.provider is None:
            title.append("open session", style=f"bold {YELLOW}")
            subtitle = Text(
                "not connected — use /connect <provider> or /login", style=MUTED
            )
            model_name = Text(
                "(no model)", style=MUTED, no_wrap=True, overflow="ellipsis"
            )
            model_meta = Text("idle", style=MUTED, no_wrap=True, overflow="ellipsis")
        else:
            title.append(self.provider.label, style=f"bold {ACCENT}")
            subtitle = Text(self.provider.base_url, style=MUTED)
            model_name = Text(
                self.model or "(no model)",
                style=f"bold {TEXT}" if self.model else MUTED,
                no_wrap=True,
                overflow="ellipsis",
            )
            if info is not None and info.meta_line():
                meta_bits = info.meta_line()
            elif self.model:
                meta_bits = self.provider.name
            else:
                meta_bits = "pick one with /model"
            model_meta = Text(
                meta_bits, style=MUTED, no_wrap=True, overflow="ellipsis"
            )
        head = Table.grid(expand=True)
        head.add_column(ratio=1)
        head.add_column(justify="right")
        head.add_row(Group(title, subtitle), Group(model_name, model_meta))

        ctx = self.context_window()
        branch = detect_git_branch(self.workspace)
        workspace_text = str(self.workspace) + (f"  ({branch})" if branch else "")
        if not self.tools_enabled:
            tools_text = "disabled"
            tools_color = MUTED
        elif self.provider is None:
            tools_text = f"{len(self.tools.names())} ready"
            tools_color = CYAN
        else:
            tools_text = (
                f"{len(self.tools.names())} enabled"
                if self.tools_active()
                else "disabled"
            )
            tools_color = CYAN if self.tools_active() else MUTED
        mode_text = self.mode_label()
        mode_color = {
            "ask": YELLOW,
            "auto": GREEN,
            "read-only": CYAN,
        }.get(self.mode, TEXT)
        meta = Table.grid(expand=True, padding=(0, 1))
        meta.add_column(no_wrap=True, style=MUTED)
        meta.add_column(ratio=1)
        meta.add_column(no_wrap=True, style=MUTED)
        meta.add_column(ratio=1)
        meta.add_row(
            Text("model", style=MUTED),
            Text(
                self.model or "(none)",
                style=f"bold {TEXT}" if self.model else MUTED,
                no_wrap=True,
                overflow="ellipsis",
            ),
            Text("thinking", style=MUTED),
            Text(
                think_short(self.think),
                style=GREEN if self.think is True else (MUTED if self.think is False else TEXT),
            ),
        )
        meta.add_row(
            Text("workspace", style=MUTED),
            Text(workspace_text, no_wrap=True, overflow="ellipsis", style=TEXT),
            Text("mode", style=MUTED),
            Text(mode_text, style=mode_color),
        )
        meta.add_row(
            Text("context", style=MUTED),
            Text(short_count(ctx) if ctx else "unknown", style=TEXT),
            Text("tools", style=MUTED),
            Text(tools_text, style=tools_color),
        )
        history_text = "disabled"
        history_color = MUTED
        if self.history_store is not None:
            store = self.history_store
            if store.temporary:
                history_text = f"tmp · {store.temp_root} (removed on exit)"
                history_color = YELLOW
            else:
                history_text = f"auto-saved · {store.root}"
                history_color = MUTED
        meta.add_row(
            Text("theme", style=MUTED),
            Text(
                f"{ACTIVE_THEME.name} · {ACTIVE_THEME.label}",
                style=ACCENT,
                no_wrap=True,
                overflow="ellipsis",
            ),
            Text("history", style=MUTED),
            Text(
                history_text,
                style=history_color,
                no_wrap=True,
                overflow="ellipsis",
            ),
        )

        tips = Text()
        if self.provider is None:
            tip_items = [
                ("/connect", "connect"),
                ("/settings", "theme"),
                ("/help", "commands"),
                ("Tab", "completes"),
                ("Ctrl+D", "quits"),
            ]
        else:
            tip_items = [
                ("/help", "commands"),
                ("/settings", "theme"),
                ("@", "files"),
                ("!", "shell"),
                ("Tab", "completes"),
                ("Ctrl+T", "thinking"),
                ("Ctrl+D", "quits"),
            ]
        for index, (key, description) in enumerate(tip_items):
            if index:
                tips.append("  ·  ", style=GUTTER)
            tips.append(key, style=f"bold {ACCENT}")
            tips.append(" " + description, style=MUTED)

        body = Group(
            head,
            Text(""),
            meta,
            Text(""),
            tips,
        )
        return Panel(
            body,
            box=box.ROUNDED,
            border_style=GUTTER,
            title=f"[bold {ACCENT}] session [/]",
            title_align="left",
            padding=(1, 2),
        )

    def build_reply_renderable(
        self,
        thinking: str,
        content: str,
        show_thinking: bool,
        footer: Text | None = None,
        status: Text | None = None,
        expanded: bool = False,
        header: RenderableType | None = None,
    ) -> RenderableType:
        parts: list[RenderableType] = [
            Text(""),
            header if header is not None else self.assistant_header(),
        ]
        if show_thinking and thinking:
            parts.append(thinking_header(active=False))
            body = Text()
            if expanded:
                body.append(thinking, style=f"italic {MUTED}")
            else:
                inner_width = max(8, self.ui.console.width - 2)
                shown, hidden = collapse_lines(
                    thinking,
                    self.ui.console,
                    inner_width,
                    THINKING_COLLAPSED_LINES,
                )
                if shown:
                    body.append(shown, style=f"italic {MUTED}")
                if hidden:
                    if body.plain:
                        body.append("\n")
                    noun = "line" if hidden == 1 else "lines"
                    body.append(
                        f"… {hidden} more {noun} · Ctrl+T to expand",
                        style=f"italic {YELLOW}",
                    )
            parts.append(Gutter(body, bar="┊", style=THINK_GUTTER))
        if content:
            if show_thinking and thinking:
                parts.append(Text(""))
            parts.append(output_header())
            parts.append(
                Gutter(
                    Markdown(content, code_theme=CODE_THEME),
                    bar="│",
                    style=GUTTER,
                )
            )
        if status is not None:
            parts.append(Text(""))
            parts.append(status)
        if footer is not None:
            parts.append(Text(""))
            parts.append(footer)
        parts.append(Text(""))
        return Group(*parts)

    # -- collapsible thinking block ---------------------------------------- #

    def _reply_renderable(self, block: dict[str, Any]) -> RenderableType:
        return self.build_reply_renderable(
            block["thinking"],
            block["content"],
            bool(block.get("show_thinking")),
            footer=block.get("footer"),
            status=block.get("status"),
            expanded=bool(block.get("expanded")),
        )

    def _measure_reply(
        self, renderable: RenderableType
    ) -> tuple[int, int | None, int | None]:
        """Return (total_lines, thinking_start_line, thinking_end_line)."""
        console = self.ui.console
        try:
            options = console.options.update(width=console.width)
            lines = console.render_lines(renderable, options, pad=False)
        except Exception:
            return 0, None, None
        plains = ["".join(segment.text for segment in line) for line in lines]
        start: int | None = None
        end: int | None = None
        for index, text in enumerate(plains):
            if start is None:
                if text.startswith(THINKING_DONE_PREFIX):
                    start = index
                continue
            if text.startswith("┊"):
                end = index
            else:
                break
        if start is not None and end is None:
            end = start
        return len(plains), start, end

    def _print_final_reply(
        self,
        thinking: str,
        content: str,
        show_thinking: bool,
        footer: Text | None = None,
        status: Text | None = None,
    ) -> None:
        block: dict[str, Any] = {
            "thinking": thinking,
            "content": content,
            "show_thinking": show_thinking,
            "footer": footer,
            "status": status,
            "expanded": False,
            "total_lines": 0,
            "thinking_start": None,
            "thinking_end": None,
        }
        renderable = self._reply_renderable(block)
        total, start, end = self._measure_reply(renderable)
        block["total_lines"] = total
        block["thinking_start"] = start
        block["thinking_end"] = end
        block["measured_width"] = self.ui.console.width
        self.last_reply_block = block
        self.ui.console.print(renderable)

    def thinking_region(self) -> tuple[int, int | None, int | None] | None:
        """Layout of the collapsed thinking block in the last reply.

        Returns (total_lines, start_line, end_line) of the reply renderable, or
        None when the last reply has no visible thinking block.
        """
        block = self.last_reply_block
        if not block:
            return None
        if block.get("thinking_start") is None:
            return None
        # Terminal resizes re-wrap the reply; re-measure so clearing rows and
        # click/keyboard toggling stay aligned with what is really on screen.
        width = self.ui.console.width
        if block.get("measured_width") != width:
            renderable = self._reply_renderable(block)
            total, start, end = self._measure_reply(renderable)
            if start is None:
                return None
            block["total_lines"] = total
            block["thinking_start"] = start
            block["thinking_end"] = end
            block["measured_width"] = width
        total = int(block.get("total_lines") or 0)
        if total <= 0:
            return None
        start = block.get("thinking_start")
        end = block.get("thinking_end")
        return total, int(start), int(end if end is not None else start)

    def toggle_thinking(self) -> bool:
        """Expand or collapse the last reply's thinking block and reprint it.

        The caller positions the cursor at the start of the reply and enables
        normal newline translation before calling; the reply is reprinted in
        place from the current cursor position.
        """
        block = self.last_reply_block
        if block is None or block.get("thinking_start") is None:
            return False
        block["expanded"] = not bool(block.get("expanded"))
        renderable = self._reply_renderable(block)
        total, start, end = self._measure_reply(renderable)
        block["total_lines"] = total
        block["thinking_start"] = start
        block["thinking_end"] = end
        block["measured_width"] = self.ui.console.width
        self.ui.console.print(renderable)
        return True

    # -- conversation ------------------------------------------------------ #

    def run(self) -> None:
        from .commands import repl

        if self.history_store is None and not self.silent:
            self.history_store = SessionHistory()
        interactive = sys.stdin.isatty()
        if self.ui.console.is_terminal:
            if not self.no_clear:
                self.ui.clear_screen()
            self.ui.print_logo()
            self.ui.console.print()
            self.ui.console.print(self.build_banner())
            self.ui.console.print()
        try:
            ended_by_eof = repl(self, interactive)
            if interactive and ended_by_eof:
                self.ui.console.print()
        finally:
            self.jobs.shutdown()

    def ask(self, text: str) -> None:
        if self.provider is None:
            self.ui.print_error(
                "not connected — use /connect <provider> [model] or /login first"
            )
            return
        if not self.model:
            self.ui.print_error("no model selected — use /model <name> first")
            return
        augmented, attached, problems = expand_mentions(self.tools.workspace, text)
        if attached and not self.silent:
            self.ui.note("attached " + ", ".join(attached))
        if problems and not self.silent:
            for problem in problems:
                self.ui.warn(f"attachment {problem}")
        self.messages.append({"role": "user", "content": augmented})
        self.run_loop()
        self.autosave_history()

    # -- session history --------------------------------------------------- #

    def get_history_store(self) -> SessionHistory:
        if self.history_store is None:
            self.history_store = SessionHistory()
        return self.history_store

    def autosave_history(self) -> Path | None:
        store = self.history_store
        if store is None or not self.messages:
            return None
        try:
            self._history_warned = False
            return store.save(self)
        except OSError as exc:
            if not self._history_warned and not self.silent:
                self.ui.warn(f"could not save session history: {exc}")
                self._history_warned = True
            return None

    def _drain_dock_shell_commands(self, live: Live | None = None) -> None:
        """Run ``!command`` lines typed into the dock while the model streams."""
        dock = getattr(self.ui, "dock", None)
        if dock is None:
            return
        commands = dock.take_shell_commands()
        if not commands:
            return
        stopped = False
        if live is not None:
            try:
                live.stop()
                stopped = True
            except Exception:
                stopped = False
        try:
            runner = getattr(self.ui, "run_manual_shell", None)
            for command in commands:
                if callable(runner):
                    runner(command)
                else:
                    from .commands import run_manual_command

                    run_manual_command(self, command)
        finally:
            if stopped and live is not None:
                try:
                    live.start(refresh=True)
                except Exception:
                    pass

    def _drain_dock_commands(self, live: Live | None = None) -> None:
        """Run slash commands typed into the dock while the model streams.

        UI-safe commands (connect/model/help/etc.) open their normal dialogs
        immediately: the live preview stops, the dock yields the screen, the
        command runs, and then the dock and preview are restored. Commands that
        mutate the conversation are deferred until the turn finishes.
        """
        dock = getattr(self.ui, "dock", None)
        if dock is None:
            return
        take = getattr(dock, "take_commands", None)
        if not callable(take):
            return
        commands = take()
        if not commands:
            return
        from .commands import handle_command, is_immediate_dock_command

        immediate = [text for text in commands if is_immediate_dock_command(text)]
        deferred = [text for text in commands if not is_immediate_dock_command(text)]
        if deferred:
            pending = getattr(self.ui, "dock_queue", None)
            if isinstance(pending, list):
                pending.extend(deferred)
            refresh = getattr(dock, "refresh", None)
            if callable(refresh):
                refresh()
        if not immediate:
            return
        stopped = False
        if live is not None:
            try:
                live.stop()
                stopped = True
            except Exception:
                stopped = False
        dock_left = False
        try:
            dock.__exit__(None, None, None)
            dock_left = True
            for text in immediate:
                handle_command(self, text)
        finally:
            if dock_left:
                try:
                    dock.__enter__()
                except Exception:
                    pass
            if stopped and live is not None:
                try:
                    live.start(refresh=True)
                except Exception:
                    pass

    def collect_job_notifications(self) -> list[Text]:
        """Report newly finished background jobs and queue them as notes.

        Returns styled lines for display (the REPL prints them above the prompt
        while idle; run_loop prints them before the next model step).
        """
        if self.silent:
            return []
        finished = self.jobs.take_completed()
        notes: list[Text] = []
        for job in finished:
            output = self.jobs.read(job, full=True)
            if job.kind == "command":
                status = f"exit {job.returncode}" if job.returncode is not None else (
                    "done" if job.ok else "failed"
                )
                head = (
                    f"background job #{job.id} finished "
                    f"({status}, {job.elapsed():.1f}s) · {job.description}"
                )
            else:
                head = (
                    f"background {job.kind} job #{job.id} finished "
                    f"({'ok' if job.ok else 'failed'}, {job.elapsed():.1f}s) · "
                    f"{job.description}"
                )
            head = " ".join(head.split())
            if len(head) > 160:
                head = head[:159] + "…"
            content = f"[background job notification] {head}"
            if output.strip():
                content += "\n" + output.strip()[-6000:]
            content += (
                f"\nUse job_output(job_id={job.id}, full=true) for the complete output "
                "if needed, then continue the user's task now that this job has finished."
            )
            self.messages.append({"role": "user", "content": content})
            line = Text()
            line.append("  ● ", style=f"bold {GREEN if job.ok else RED}")
            line.append(head, style=f"bold {YELLOW}")
            preview = " ".join(output.strip().split())
            if preview:
                if len(preview) > 140:
                    preview = preview[:139] + "…"
                line.append("  " + preview, style=MUTED)
            notes.append(line)
        return notes

    def run_loop(self) -> None:
        if self.provider is None:
            if not self.silent:
                self.ui.print_error(
                    "not connected — use /connect <provider> [model] or /login first"
                )
            return
        if not self.model:
            if not self.silent:
                self.ui.print_error("no model selected — use /model <name> first")
            return
        self.last_step_count = 0
        dock_ctx = nullcontext() if self.silent else prompt_dock(self.ui)
        with dock_ctx:
            for step in range(1, self.max_steps + 1):
                notes = self.collect_job_notifications()
                if notes and not self.silent:
                    self.ui.console.print()
                    for note in notes:
                        self.ui.console.print(note)
                turn = self._stream_assistant()
                self._drain_dock_shell_commands()
                self._drain_dock_commands()
                if turn.error is not None or turn.interrupted:
                    return
                if not turn.tool_calls:
                    return
                self.last_step_count = step
                for call in turn.tool_calls:
                    self._execute_tool(call)
                self._drain_dock_shell_commands()
                self._drain_dock_commands()
            if not self.silent:
                self.ui.warn(
                    f"stopped after {self.max_steps} tool steps — send another message to continue"
                )

    def _stream_assistant(self) -> AssistantTurn:
        ui = self.ui
        provider = self.provider
        if provider is None:
            ui.print_error("not connected — use /connect <provider> [model] or /login first")
            return AssistantTurn(error="not connected")
        show_thinking = self.thinking_visible() and not self.silent
        live_ok = ui.live_enabled and not self.silent
        header = self.assistant_header()

        thinking_parts: list[str] = []
        content_parts: list[str] = []
        tool_calls: list[dict[str, Any]] = []
        seen_ids: set[str] = set()
        stats: dict[str, Any] = {}
        interrupted = False
        error: str | None = None
        started = time.monotonic()
        plain_last = ""
        plain_content_started = False

        tools_for_model = self.tools.specs() if self.tools_active() else None
        think_arg = self.think if getattr(provider, "accepts_think", False) else None

        stream = provider.chat(
            self.model,
            self.context_messages(),
            tools=tools_for_model,
            options=self.options,
            think=think_arg,
        )
        live: Live | None = None
        preview: StreamPreview | None = None
        if live_ok:
            thinking_model = self.think is True or (
                self.think is None
                and self.model_info is not None
                and self.model_info.supports_thinking
            )
            label = "Thinking" if thinking_model else "Working"
            preview = StreamPreview(
                ui.console,
                header,
                started,
                show_thinking,
                label,
                reserved_rows=lambda: getattr(ui, "reserved_rows", 0),
            )
            live = Live(
                get_renderable=preview.render,
                console=ui.console,
                auto_refresh=True,
                refresh_per_second=12,
                transient=True,
            )
            try:
                live.start(refresh=True)
            except Exception:
                live = None
                preview = None

        # Consume the provider stream in a worker thread so the main loop can
        # keep draining dock commands even while the model is slow to yield
        # the next token (or before the first token arrives). The bounded queue
        # applies backpressure while an immediate command or shell escape owns
        # the screen, and the stop event lets the worker exit cleanly on
        # interrupt/error without racing stream.close() from the main thread.
        stream_queue: queue.Queue[tuple[str, Any]] = queue.Queue(maxsize=256)
        stop_stream = threading.Event()
        producer_done = threading.Event()

        def _put_stream_message(message: tuple[str, Any]) -> bool:
            while not stop_stream.is_set():
                try:
                    stream_queue.put(message, timeout=0.05)
                    return True
                except queue.Full:
                    continue
            return False

        def _produce_stream() -> None:
            try:
                iterator = iter(stream)
                while not stop_stream.is_set():
                    try:
                        item = next(iterator)
                    except StopIteration:
                        break
                    except BaseException as exc:  # delivered to the main thread
                        if not stop_stream.is_set():
                            _put_stream_message(("error", exc))
                        return
                    if not _put_stream_message(("event", item)):
                        return
                else:
                    return
                if not stop_stream.is_set():
                    _put_stream_message(("end", None))
            finally:
                producer_done.set()

        producer = threading.Thread(
            target=_produce_stream,
            name="agent-run-stream",
            daemon=True,
        )
        producer.start()

        try:
            self._drain_dock_shell_commands(live)
            self._drain_dock_commands(live)
            while True:
                self._drain_dock_shell_commands(live)
                self._drain_dock_commands(live)
                try:
                    tag, payload = stream_queue.get(timeout=0.05)
                except queue.Empty:
                    continue
                if tag == "end":
                    break
                if tag == "error":
                    raise payload
                event = payload
                kind = event.get("type")
                if kind == "thinking":
                    text = event.get("text") or ""
                    if text:
                        thinking_parts.append(text)
                        if preview is not None:
                            preview.feed_thinking(text)
                        elif show_thinking:
                            sys.stdout.write(text)
                            sys.stdout.flush()
                            plain_last = text[-1]
                elif kind == "content":
                    text = event.get("text") or ""
                    if text:
                        content_parts.append(text)
                        if preview is not None:
                            preview.feed_content(text)
                        elif not self.silent:
                            if (
                                show_thinking
                                and thinking_parts
                                and not plain_content_started
                                and plain_last not in ("", "\n")
                            ):
                                sys.stdout.write("\n")
                                plain_last = "\n"
                            sys.stdout.write(text)
                            sys.stdout.flush()
                            plain_last = text[-1]
                            plain_content_started = True
                elif kind == "tool_call":
                    call_id = event.get("id")
                    if not isinstance(call_id, str) or not call_id or call_id in seen_ids:
                        call_id = f"call_{uuid.uuid4().hex[:12]}"
                    seen_ids.add(call_id)
                    name = str(event.get("name") or "")
                    if not name:
                        continue
                    arguments = event.get("arguments")
                    tool_calls.append(
                        {
                            "id": call_id,
                            "name": name,
                            "arguments": arguments if isinstance(arguments, dict) else {},
                        }
                    )
                elif kind == "done":
                    event_stats = event.get("stats")
                    if isinstance(event_stats, dict):
                        stats = event_stats
        except KeyboardInterrupt:
            interrupted = True
        except ProviderError as exc:
            error = str(exc)
        except Exception as exc:  # defensive: never crash the REPL from a provider bug
            error = f"{type(exc).__name__}: {exc}"
        finally:
            stop_stream.set()
            producer.join(timeout=0.1)
            # Only close from here once the worker has exited; calling close()
            # while a generator is executing raises and races the iterator.
            if not producer.is_alive():
                close = getattr(stream, "close", None)
                if close is not None:
                    try:
                        close()
                    except Exception:
                        pass

        elapsed = time.monotonic() - started
        content = "".join(content_parts)
        thinking = "".join(thinking_parts)

        if live is not None:
            try:
                live.stop()
            except Exception:
                pass

        # -- errors -------------------------------------------------------- #
        if error is not None:
            self.stats = {"last_error": error}
            if content:
                self.messages.append({"role": "assistant", "content": content})
            if live_ok:
                if content or (show_thinking and thinking.strip()):
                    ui.console.print(
                        self.build_reply_renderable(thinking, content, show_thinking)
                    )
            elif not self.silent and plain_last and plain_last != "\n":
                sys.stdout.write("\n")
                sys.stdout.flush()
            if not self.silent:
                ui.print_error(error)
            return AssistantTurn(
                content=content,
                thinking=thinking,
                stats=self.stats,
                error=error,
                elapsed=elapsed,
            )

        # -- interrupted --------------------------------------------------- #
        if interrupted:
            tool_calls = []
            if content:
                self.messages.append({"role": "assistant", "content": content})
            self.stats = {"interrupted": True, "wall_seconds": round(elapsed, 2)}
            if live_ok:
                status = Text.assemble(
                    ("  ", ""),
                    ("⊘ ", f"bold {YELLOW}"),
                    (f"interrupted after {elapsed:.1f}s", f"italic {YELLOW}"),
                )
                ui.console.print(
                    self.build_reply_renderable(
                        thinking, content, show_thinking, status=status
                    )
                )
            elif not self.silent:
                if plain_last and plain_last != "\n":
                    sys.stdout.write("\n")
                sys.stdout.write("[interrupted]\n")
                sys.stdout.flush()
            return AssistantTurn(
                content=content,
                thinking=thinking,
                stats=self.stats,
                interrupted=True,
                elapsed=elapsed,
            )

        # -- stats --------------------------------------------------------- #
        info: dict[str, Any] = dict(stats)
        info["wall_seconds"] = round(elapsed, 2)
        info.setdefault("total_seconds", round(elapsed, 2))
        info["interrupted"] = False
        info["chars"] = len(content)
        self.stats = info

        visible_thinking = show_thinking and bool(thinking.strip())

        # -- tool call round ----------------------------------------------- #
        if tool_calls:
            self.messages.append(
                {"role": "assistant", "content": content, "tool_calls": tool_calls}
            )
            if live_ok:
                if content or visible_thinking:
                    ui.console.print(
                        self.build_reply_renderable(thinking, content, show_thinking)
                    )
            elif plain_last and plain_last != "\n":
                sys.stdout.write("\n")
                sys.stdout.flush()
            return AssistantTurn(
                content=content,
                thinking=thinking,
                tool_calls=tool_calls,
                stats=info,
                elapsed=elapsed,
            )

        # -- final answer round -------------------------------------------- #
        if content:
            self.messages.append({"role": "assistant", "content": content})

        if live_ok:
            footer: Text | None = None
            status_text: Text | None = None
            if content:
                footer = self.build_footer(info)
            else:
                status_text = Text.assemble(
                    ("  ", ""),
                    ("⚠ ", f"bold {YELLOW}"),
                    (
                        "the model returned an empty response — try /retry or another /model",
                        YELLOW,
                    ),
                )
            self._print_final_reply(
                thinking, content, show_thinking, footer=footer, status=status_text
            )
        elif not self.silent:
            if not content:
                sys.stdout.write(
                    "(the model returned an empty response — try /retry or another /model)\n"
                )
                sys.stdout.flush()
            elif plain_last and plain_last != "\n":
                sys.stdout.write("\n")
                sys.stdout.flush()
        return AssistantTurn(
            content=content,
            thinking=thinking,
            stats=info,
            elapsed=elapsed,
        )

    # -- tools ------------------------------------------------------------- #

    @contextmanager
    def _suspend_dock_input(self):
        """Release raw input only for interactive prompts (approval/ask_user)."""
        dock = getattr(self.ui, "dock", None)
        pause = getattr(dock, "pause_input", None)
        resume = getattr(dock, "resume_input", None)
        if callable(pause):
            pause()
        try:
            yield
        finally:
            if callable(resume):
                resume()

    def _approve(self, name: str, arguments: dict[str, Any], summary: str) -> str:
        if name not in MUTATING_TOOLS:
            return "allow"
        if self.mode == "read-only":
            return "deny"
        if self.mode == "auto" or name in self.always_allowed:
            return "allow"
        if self.silent:
            # A nested subagent cannot prompt the user from inside the parent turn.
            return "deny"
        if not sys.stdin.isatty():
            return "deny"
        ui = self.ui
        if name == "run_command":
            if arguments.get("background"):
                question = "Run this command in the background?"
            else:
                question = "Run this command?"
        elif name == "write_file":
            question = f"Allow writing {arguments.get('path', '?')}?"
        elif name == "edit_file":
            question = f"Allow editing {arguments.get('path', '?')}?"
        else:
            question = f"Allow {name}?"
        with self._suspend_dock_input():
            ui.console.print(
                Text.assemble(
                    ("  ? ", f"bold {YELLOW}"),
                    (question, YELLOW),
                    ("  [y]es / [n]o / [a]lways", MUTED),
                )
            )
            while True:
                try:
                    answer = input(ui.styled_prompt("?", style=f"bold {YELLOW}")).strip().lower()
                except (EOFError, KeyboardInterrupt):
                    ui.console.print()
                    return "deny"
                if answer in ("y", "yes"):
                    return "allow"
                if answer in ("a", "always"):
                    self.always_allowed.add(name)
                    return "allow"
                if answer in ("", "n", "no"):
                    return "deny"
                ui.console.print(
                    Text.assemble(("  ? ", f"bold {YELLOW}"), ("please answer y, n, or a", MUTED))
                )

    def _run_with_spinner(self, name: str, arguments: dict[str, Any]) -> ToolResult:
        ui = self.ui
        if self.silent or not ui.live_enabled:
            return self.tools.execute(name, arguments)
        started = time.monotonic()
        icon, label, color = tool_meta(name)
        summary = tool_summary(name, arguments)
        indicator = Gutter(
            WaitingIndicator(
                f"running {label}",
                started,
                icon=icon,
                detail=summary,
                color=color,
            ),
            bar="│",
            style=GUTTER,
        )
        live = Live(
            get_renderable=lambda: indicator,
            console=ui.console,
            auto_refresh=True,
            refresh_per_second=12,
            transient=True,
        )
        try:
            live.start(refresh=True)
        except Exception:
            return self.tools.execute(name, arguments)
        try:
            return self.tools.execute(name, arguments)
        finally:
            try:
                live.stop()
            except Exception:
                pass

    def _execute_tool(self, call: dict[str, Any]) -> None:
        ui = self.ui
        name = str(call.get("name") or "")
        arguments = call.get("arguments") if isinstance(call.get("arguments"), dict) else {}
        call_id = str(call.get("id") or "")
        summary = tool_summary(name, arguments)
        if not self.silent:
            ui.console.print(tool_call_line(name, summary))

        if self.tools.spec(name) is None:
            result = ToolResult(False, f"tool {name!r} is not available here", is_error=True)
            self._finish_tool(call, result, 0.0)
            return

        decision = self._approve(name, arguments, summary)
        if decision == "deny":
            if not self.silent:
                ui.console.print(tool_denied_line(name))
            if self.mode == "read-only":
                reason = "read-only mode is active"
            elif self.silent and self.mode not in ("auto", "read-only"):
                reason = (
                    "nested subagents cannot ask for approval; use read-only tools "
                    "or run the parent with /mode auto"
                )
            else:
                reason = "the user or approval policy declined"
            text = (
                f"Error: {name} was denied ({reason}). "
                "Explain what you wanted to do or propose an alternative approach."
            )
            self.messages.append(
                {
                    "role": "tool",
                    "tool_call_id": call_id,
                    "tool_name": name,
                    "content": text,
                    "is_error": True,
                }
            )
            return

        watcher: BackgroundKeyWatcher | None = None
        dock_setter = None
        dock_previous_callback = None
        dock = getattr(ui, "dock", None)
        foreground_command = (
            name == "run_command"
            and not arguments.get("background")
            and not self.silent
        )
        if foreground_command:
            if dock is not None and callable(
                getattr(dock, "set_background_callback", None)
            ):
                dock_setter = dock.set_background_callback
                self.tools.background_requested.clear()
                dock_previous_callback = dock_setter(self.tools.request_background)
            else:
                try:
                    interactive_tty = bool(sys.stdin.isatty() and sys.stdout.isatty())
                except Exception:
                    interactive_tty = False
                if interactive_tty:
                    self.tools.background_requested.clear()
                    watcher = BackgroundKeyWatcher(self.tools.request_background)
                    if not watcher.start():
                        watcher = None

        started = time.monotonic()
        try:
            if name == "ask_user":
                with self._suspend_dock_input():
                    result = self.tools.execute(name, arguments)
            elif self.silent:
                result = self.tools.execute(name, arguments)
            else:
                result = self._run_with_spinner(name, arguments)
        finally:
            if watcher is not None:
                watcher.stop()
            if dock_setter is not None:
                dock_setter(dock_previous_callback)
        duration = time.monotonic() - started
        self._finish_tool(call, result, duration)

    def _finish_tool(self, call: dict[str, Any], result: ToolResult, duration: float) -> None:
        ui = self.ui
        name = str(call.get("name") or "")
        call_id = str(call.get("id") or "")
        ok = bool(result.ok)
        if result.backgrounded:
            status = f"moved to background · {duration:.2f}s"
        elif name == "run_command" and result.exit_code is not None:
            status = f"exit {result.exit_code} · {duration:.2f}s"
        elif name in ("job_output", "kill_job") and result.exit_code is not None:
            status = f"exit {result.exit_code} · {duration:.2f}s"
        else:
            status = f"{'done' if ok else 'failed'} · {duration:.2f}s"
        if not self.silent:
            ui.console.print(tool_status_line(ok, status))
            rendered = tool_result_renderable(name, result.output or "", ok=ok)
            if rendered is not None:
                ui.console.print(rendered)

        output = result.output or ""

        if ok:
            content = output if output else "(no output)"
        else:
            content = "Error: " + (output if output else "tool failed")
        if len(content) > 12_000:
            content = content[:12_000] + "\n… (truncated)"
        self.messages.append(
            {
                "role": "tool",
                "tool_call_id": call_id,
                "tool_name": name,
                "content": content,
                "is_error": bool(result.is_error or not ok),
            }
        )

    # -- subagents --------------------------------------------------------- #

    def _run_subagent(self, arguments: dict[str, Any]) -> ToolResult:
        if not self.allow_subagents or self.silent:
            return ToolResult(
                False, "subagents are not available in this context", is_error=True
            )
        if self.provider is None or not self.model:
            return ToolResult(
                False, "subagents need a connected provider and model", is_error=True
            )
        prompt = str(arguments.get("prompt") or "").strip()
        if not prompt:
            return ToolResult(False, "prompt must not be empty", is_error=True)
        description = str(arguments.get("description") or "").strip()
        if not description:
            description = " ".join(prompt.split())[:60]
        agent_kind = str(arguments.get("agent") or "general").strip().lower()
        if agent_kind not in ("general", "explore"):
            agent_kind = "general"
        background = bool(arguments.get("background"))
        session_id = str(arguments.get("session_id") or "").strip()

        if background:
            if agent_kind != "explore" and self.mode != "auto":
                return ToolResult(
                    False,
                    "background subagents require agent='explore' or /mode auto",
                    is_error=True,
                )

            def runner() -> str:
                result = self._subagent_run(agent_kind, prompt, description, session_id)
                if not result.ok:
                    raise RuntimeError(result.output)
                return result.output

            job = self.jobs.start_callable(
                "subagent",
                f"{agent_kind}: {description}",
                runner,
                meta={"agent": agent_kind, "session_id": session_id or None},
            )
            return ToolResult(
                True,
                f"started background subagent job #{job.id} (agent={agent_kind}): {description}\n"
                f"Use job_output(job_id={job.id}, wait_seconds=...) to read the result; "
                "you will be notified when it finishes.",
            )

        return self._subagent_run(agent_kind, prompt, description, session_id)

    def _subagent_last_answer(self, nested: "Agent") -> tuple[str, bool, str | None]:
        stats = nested.stats or {}
        if stats.get("interrupted"):
            return "(subagent was interrupted)", False, None
        error = stats.get("last_error")
        for message in reversed(nested.messages):
            if message.get("role") == "assistant":
                content = (message.get("content") or "").strip()
                if content and not message.get("tool_calls"):
                    return content, error is None, error
        for message in reversed(nested.messages):
            if message.get("role") == "assistant":
                content = (message.get("content") or "").strip()
                if content:
                    return content, error is None, error
        if error:
            return f"subagent error: {error}", False, error
        return "(subagent produced no output)", error is None, error

    def _subagent_mode(self, agent_kind: str) -> str:
        if agent_kind == "explore" or self.mode == "read-only":
            return "read-only"
        if self.mode == "auto":
            return "auto"
        return "ask"

    def _subagent_run(
        self,
        agent_kind: str,
        prompt: str,
        description: str,
        session_id: str,
    ) -> ToolResult:
        if self.provider is None or not self.model:
            return ToolResult(
                False, "subagents need a connected provider and model", is_error=True
            )
        session: dict[str, Any] | None = None
        if session_id:
            with self._subagent_lock:
                session = self.subagent_sessions.get(session_id)
            if session is None:
                return ToolResult(
                    False,
                    f"unknown subagent session_id {session_id!r} — start a new "
                    "subagent without session_id first",
                    is_error=True,
                )
            nested = session["agent"]
            agent_kind = session["kind"]
            nested.mode = self._subagent_mode(agent_kind)
        else:
            prompt_text = prompt
            if agent_kind == "explore":
                extra = (
                    "You are a read-only explore subagent delegated by the main agent. "
                    "Investigate the workspace and report findings clearly and concisely. "
                    "Do not modify files or run mutating commands."
                )
            else:
                extra = (
                    "You are a general-purpose subagent delegated by the main agent. "
                    "Complete the delegated task with the tools available, then report "
                    "the result clearly and concisely."
                )
            nested = Agent(
                self.provider,
                self.model,
                self.ui,
                self.workspace,
                options=dict(self.options),
                think=self.think,
                show_thinking=False,
                extra_system=extra,
                mode=self._subagent_mode(agent_kind),
                tools_enabled=self.tools_enabled,
                max_steps=self.max_steps,
                no_clear=True,
                timeout=self.timeout,
                config=self.config,
                silent=True,
                allow_subagents=False,
                jobs=self.jobs,
                disabled={"subagent", "ask_user"},
            )
            session_id = f"sub_{uuid.uuid4().hex[:8]}"
            session = {
                "agent": nested,
                "kind": agent_kind,
                "description": description,
                "created": time.time(),
            }
            with self._subagent_lock:
                if len(self.subagent_sessions) >= 20:
                    oldest = next(iter(self.subagent_sessions))
                    self.subagent_sessions.pop(oldest, None)
                self.subagent_sessions[session_id] = session
            nested.ask(prompt_text)

        if session is not None and session["agent"] is nested and nested.messages:
            if session.get("started"):
                nested.messages.append({"role": "user", "content": prompt})
                nested.run_loop()
            else:
                session["started"] = True
        answer, ok, error = self._subagent_last_answer(nested)
        output = f"session_id: {session_id}\n\n{answer}"
        if error and ok:
            output += f"\n\n(last error: {error})"
        return ToolResult(ok, output, is_error=not ok)

    def tools_status(self) -> list[tuple[str, str, str]]:
        rows: list[tuple[str, str, str]] = []
        for spec in self.tools.specs():
            name = spec["name"]
            if not self.tools_active():
                state = "disabled"
            elif name not in MUTATING_TOOLS:
                state = "auto"
            elif self.mode == "read-only":
                state = "blocked"
            elif self.mode == "auto" or name in self.always_allowed:
                state = "auto"
            else:
                state = "ask"
            description = spec["description"].split(". ")[0].rstrip(".")
            rows.append((name, description, state))
        return rows

    # -- history operations ------------------------------------------------ #

    def print_transcript(
        self,
        messages: list[Any] | None = None,
        *,
        title: str = "restored conversation",
        note: str = "",
        model: str | None = None,
        provider: str | None = None,
    ) -> int:
        """Print the user and assistant text of a saved conversation.

        Returns the number of displayed messages.  Tool calls, tool output,
        and injected attachment contents are omitted.
        """
        ui = self.ui
        source = self.messages if messages is None else messages
        entries: list[tuple[str, str]] = []
        for item in source:
            if not isinstance(item, dict):
                continue
            role = item.get("role")
            content = item.get("content")
            if not isinstance(content, str):
                continue
            if role == "user":
                text = _visible_user_text(content)
                if text:
                    entries.append(("user", text))
            elif role == "assistant" and content.strip():
                entries.append(("assistant", content))
        if not entries:
            return 0
        ui.console.print()
        head = Text()
        head.append("⟲ ", style=f"bold {VIOLET}")
        head.append(title, style=f"bold {ACCENT}")
        noun = "message" if len(entries) == 1 else "messages"
        head.append(f"  ·  {len(entries)} {noun}", style=MUTED)
        if note:
            head.append(f"  ·  {note}", style=MUTED)
        ui.console.print(head)
        header = assistant_header(
            self.model if model is None else model,
            (
                (self.provider.name if self.provider is not None else None)
                if provider is None
                else provider
            ),
        )
        for role, content in entries:
            if role == "user":
                ui.console.print()
                ui.console.print(user_line(content))
            else:
                ui.console.print(
                    self.build_reply_renderable("", content, False, header=header)
                )
        return len(entries)

    def undo(self) -> int:
        removed = 0
        while self.messages and self.messages[-1].get("role") != "user":
            self.messages.pop()
            removed += 1
        if self.messages and self.messages[-1].get("role") == "user":
            self.messages.pop()
            removed += 1
        return removed

    def retry(self) -> bool:
        if self.provider is None:
            self.ui.print_error(
                "not connected — use /connect <provider> [model] or /login first"
            )
            return True
        if not self.model:
            self.ui.print_error("no model selected — use /model <name> first")
            return True
        while self.messages and self.messages[-1].get("role") != "user":
            self.messages.pop()
        if not self.messages or self.messages[-1].get("role") != "user":
            return False
        self.run_loop()
        self.autosave_history()
        return True

    def clear(self) -> None:
        self.messages = []
        self.stats = {}
        self.last_step_count = 0
        if self.history_store is not None:
            self.history_store.start_new()

    # -- save / load ------------------------------------------------------- #

    def save_payload(self) -> dict[str, Any]:
        return {
            "version": 2,
            "agent": "agent-run",
            "saved_at": datetime.now().astimezone().isoformat(timespec="seconds"),
            "provider": self.provider.name if self.provider is not None else None,
            "base_url": self.provider.base_url if self.provider is not None else None,
            "model": self.model,
            "system": self.extra_system or None,
            "options": self.options,
            "think": self.think,
            "messages": self.messages,
        }

    def load_payload(self, data: dict[str, Any]) -> str:
        raw_messages = data.get("messages")
        if not isinstance(raw_messages, list):
            raise ValueError("saved conversation is missing a 'messages' list")
        messages: list[dict[str, Any]] = []
        legacy_system: str | None = None
        for item in raw_messages:
            if not isinstance(item, dict):
                raise ValueError("invalid message entry")
            role = item.get("role")
            if role == "system":
                if legacy_system is None and isinstance(item.get("content"), str):
                    legacy_system = item["content"]
                continue
            if role not in ("user", "assistant", "tool"):
                raise ValueError(f"invalid message role {role!r}")
            content = item.get("content")
            if not isinstance(content, str):
                raise ValueError("message content must be a string")
            entry: dict[str, Any] = {"role": role, "content": content}
            if role == "assistant":
                calls = item.get("tool_calls")
                if isinstance(calls, list) and calls:
                    clean_calls: list[dict[str, Any]] = []
                    for call in calls:
                        if not isinstance(call, dict):
                            continue
                        name = call.get("name")
                        if not isinstance(name, str) or not name:
                            continue
                        arguments = call.get("arguments")
                        clean_calls.append(
                            {
                                "id": str(call.get("id") or f"call_{uuid.uuid4().hex[:12]}"),
                                "name": name,
                                "arguments": arguments if isinstance(arguments, dict) else {},
                            }
                        )
                    if clean_calls:
                        entry["tool_calls"] = clean_calls
            elif role == "tool":
                entry["tool_call_id"] = str(item.get("tool_call_id") or item.get("id") or "")
                entry["tool_name"] = str(item.get("tool_name") or item.get("name") or "")
                if item.get("is_error"):
                    entry["is_error"] = True
            messages.append(entry)

        self.messages = messages
        self.stats = {}
        self.last_step_count = 0

        saved_system = data.get("system")
        if isinstance(saved_system, str) and saved_system.strip():
            self.extra_system = saved_system.strip()
        elif legacy_system is not None and not self.extra_system:
            self.extra_system = legacy_system.strip()

        if isinstance(data.get("options"), dict):
            self.options = dict(data["options"])
        if "think" in data and data.get("think") in (None, True, False):
            self.think = data.get("think")

        saved_provider = data.get("provider")
        saved_model = data.get("model")
        saved_base_url = data.get("base_url")
        saved_model_text = saved_model if isinstance(saved_model, str) else ""
        saved_provider_text = (
            saved_provider.strip() if isinstance(saved_provider, str) else ""
        )
        saved_base = (
            saved_base_url.strip() if isinstance(saved_base_url, str) else ""
        )
        note = ""
        if saved_provider_text:
            same_provider = (
                self.provider is not None
                and self.provider.name == saved_provider_text
            )
            same_endpoint = same_provider and (
                not saved_base or self.provider.base_url == saved_base
            )
            if not same_endpoint:
                from .commands import connect_agent

                connected = connect_agent(
                    self,
                    saved_provider_text,
                    saved_model_text,
                    base_url=saved_base or None,
                    quiet=True,
                )
                if not connected:
                    return (
                        f" (saved provider {saved_provider_text} could not be "
                        "restored; use /connect)"
                    )
                # connect_agent already selected the saved model if it exists;
                # keep the normal validation path for providers with model lists.
                if saved_model_text:
                    note = self._restore_saved_model(saved_model_text)
                return note
            if saved_model_text:
                note = self._restore_saved_model(saved_model_text)
            return note
        if saved_model_text:
            return self._restore_saved_model(saved_model_text, saved_provider_text)
        return note

    def _restore_saved_model(
        self, saved_model: str, saved_provider: str = ""
    ) -> str:
        """Apply a saved model name to the current provider, noting mismatches."""
        if not saved_model:
            return ""
        if self.provider is None:
            who = saved_provider or "a provider"
            return (
                f" (saved with {who} and model {saved_model}; use /connect to resume)"
            )
        if saved_provider and saved_provider != self.provider.name:
            return (
                f" (saved with provider {saved_provider}; keeping current provider "
                f"{self.provider.name} and model {self.model or '(none)'})"
            )
        if getattr(self.provider, "supports_pull", False):
            try:
                models = self.refresh_models()
            except ProviderError:
                models = self.models_cache or []
            match = resolve_model(saved_model, models)
            if match is not None:
                self.set_model(match.name, match)
                if match.context_length is None:
                    self._refresh_model_info()
            elif saved_model != self.model:
                return (
                    f" (saved model {saved_model} is not installed; "
                    f"keeping {self.model})"
                )
            return ""
        match = resolve_model(saved_model, self.models_cache or [])
        self.set_model(match.name if match is not None else saved_model)
        return ""
