"""Workspace tools for agent-run: files, search, shell, jobs, web, skills."""

from __future__ import annotations

import fnmatch
import os
import re
import subprocess
import sys
import tempfile
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

from rich.text import Text

from .config import Config
from .jobs import BackgroundJob, JobManager, terminate_process
from .skills import SkillLibrary
from .ui import ACCENT, TEXT, YELLOW, format_size
from .web import WebError, web_fetch, web_search

MUTATING_TOOLS = {"write_file", "edit_file", "run_command"}
SKIP_DIRS = {
    ".git",
    ".hg",
    ".svn",
    "node_modules",
    "__pycache__",
    ".venv",
    "venv",
    ".mypy_cache",
    ".pytest_cache",
    ".ruff_cache",
    ".tox",
    "dist",
    "build",
}
MAX_FILE_BYTES = 2_000_000
MAX_READ_LINES = 400
MAX_LIST_ENTRIES = 300
MAX_GLOB_RESULTS = 200
MAX_OUTPUT_CHARS = 12_000
MAX_LINE_CHARS = 200


class ToolError(Exception):
    """A tool failed in an expected way; the message is returned to the model."""


@dataclass
class ToolResult:
    ok: bool
    output: str
    is_error: bool = False
    exit_code: int | None = None
    backgrounded: bool = False


def _is_relative_to(path: Path, root: Path) -> bool:
    try:
        path.relative_to(root)
        return True
    except ValueError:
        return False


def _truncate(text: str, limit: int = MAX_OUTPUT_CHARS) -> str:
    if len(text) <= limit:
        return text
    head_len = max(limit - 2000, 1000)
    head = text[:head_len]
    tail = text[-1500:]
    omitted = len(text) - len(head) - len(tail)
    return f"{head}\n… ({omitted} chars omitted) …\n{tail}"


class Workspace:
    """Resolves tool paths and confines them to a workspace root directory."""

    def __init__(self, root: Path | str) -> None:
        self.root = Path(root).expanduser().resolve()

    def resolve(self, path: str | None, must_exist: bool = False) -> Path:
        raw = str(path).strip() if path is not None else ""
        if not raw:
            raw = "."
        candidate = Path(raw).expanduser()
        if not candidate.is_absolute():
            candidate = self.root / candidate
        try:
            resolved = candidate.resolve(strict=False)
        except OSError:
            resolved = candidate
        if not _is_relative_to(resolved, self.root):
            raise ToolError(f"path {raw!r} is outside the workspace ({self.root})")
        if must_exist and not resolved.exists():
            raise ToolError(f"path {raw!r} does not exist")
        return resolved

    def rel(self, path: Path) -> str:
        try:
            rel = path.relative_to(self.root)
        except ValueError:
            return str(path)
        text = rel.as_posix()
        return text if text else "."


# --------------------------------------------------------------------------- #
# File / search tool implementations
# --------------------------------------------------------------------------- #

def tool_list_dir(ws: Workspace, path: str = ".") -> ToolResult:
    target = ws.resolve(path, must_exist=True)
    if not target.is_dir():
        raise ToolError(f"{ws.rel(target)} is not a directory")
    try:
        entries = list(target.iterdir())
    except OSError as exc:
        raise ToolError(f"cannot list {ws.rel(target)}: {exc}") from None
    entries.sort(key=lambda p: (0 if _safe_is_dir(p) else 1, p.name.lower()))
    lines: list[str] = []
    for entry in entries[:MAX_LIST_ENTRIES]:
        if _safe_is_dir(entry):
            lines.append(f"{entry.name}/")
        else:
            try:
                size = entry.stat().st_size
            except OSError:
                size = None
            lines.append(f"{entry.name} ({format_size(size)})" if size else entry.name)
    if len(entries) > MAX_LIST_ENTRIES:
        lines.append(f"… (+{len(entries) - MAX_LIST_ENTRIES} more entries)")
    if not lines:
        return ToolResult(True, f"{ws.rel(target)}: (empty directory)")
    return ToolResult(True, "\n".join(lines))


def _safe_is_dir(path: Path) -> bool:
    try:
        return path.is_dir()
    except OSError:
        return False


def tool_read_file(
    ws: Workspace,
    path: str,
    start_line: int | None = None,
    end_line: int | None = None,
) -> ToolResult:
    target = ws.resolve(path, must_exist=True)
    if target.is_dir():
        raise ToolError(f"{ws.rel(target)} is a directory; use list_dir")
    try:
        with open(target, "rb") as fh:
            raw = fh.read(MAX_FILE_BYTES + 1)
    except OSError as exc:
        raise ToolError(f"cannot read {ws.rel(target)}: {exc}") from None
    if b"\x00" in raw[:4096]:
        raise ToolError(f"{ws.rel(target)} looks like a binary file")
    file_cut = len(raw) > MAX_FILE_BYTES
    text = raw[:MAX_FILE_BYTES].decode("utf-8", errors="replace")
    lines = text.splitlines()
    total = len(lines)
    if total == 0:
        return ToolResult(True, f"{ws.rel(target)}: (empty file)")
    try:
        start = int(start_line) if start_line is not None else 1
    except (TypeError, ValueError):
        start = 1
    try:
        end = int(end_line) if end_line is not None else total
    except (TypeError, ValueError):
        end = total
    start = max(1, start)
    end = min(total, end)
    if end < start:
        raise ToolError(f"empty line range ({start}-{end}) for {ws.rel(target)} ({total} lines)")
    cut_by_window = False
    if end - start + 1 > MAX_READ_LINES:
        end = start + MAX_READ_LINES - 1
        cut_by_window = True
    width = max(4, len(str(end)))
    out = [f"{number:>{width}}| {lines[number - 1]}" for number in range(start, end + 1)]
    notes: list[str] = []
    if cut_by_window:
        notes.append(f"showing lines {start}-{end} of {total}; pass start_line to read more")
    elif file_cut:
        notes.append(f"file is larger than {MAX_FILE_BYTES} bytes; content was cut")
    if notes:
        out.append("")
        out.append(f"… ({notes[0]})")
    return ToolResult(True, "\n".join(out))


def tool_write_file(ws: Workspace, path: str, content: str) -> ToolResult:
    target = ws.resolve(path)
    if target.exists() and target.is_dir():
        raise ToolError(f"{ws.rel(target)} is a directory")
    content = "" if content is None else str(content)
    existed = target.exists()
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        with open(target, "w", encoding="utf-8") as fh:
            fh.write(content)
    except OSError as exc:
        raise ToolError(f"cannot write {ws.rel(target)}: {exc}") from None
    data = content.encode("utf-8")
    action = "overwrote" if existed else "created"
    return ToolResult(
        True, f"{action} {ws.rel(target)} ({len(data)} bytes, {len(content.splitlines())} lines)"
    )


def tool_edit_file(
    ws: Workspace,
    path: str,
    old_text: str,
    new_text: str,
    replace_all: bool = False,
) -> ToolResult:
    target = ws.resolve(path, must_exist=True)
    if target.is_dir():
        raise ToolError(f"{ws.rel(target)} is a directory")
    old_text = "" if old_text is None else str(old_text)
    new_text = "" if new_text is None else str(new_text)
    if not old_text:
        raise ToolError("old_text must not be empty")
    try:
        with open(target, "r", encoding="utf-8", errors="replace") as fh:
            text = fh.read()
    except OSError as exc:
        raise ToolError(f"cannot read {ws.rel(target)}: {exc}") from None
    count = text.count(old_text)
    if count == 0:
        raise ToolError(f"old_text was not found in {ws.rel(target)}")
    if count > 1 and not replace_all:
        raise ToolError(
            f"old_text matches {count} times in {ws.rel(target)}; add more context or pass replace_all=true"
        )
    if replace_all:
        updated = text.replace(old_text, new_text)
        replaced = count
    else:
        updated = text.replace(old_text, new_text, 1)
        replaced = 1
    try:
        with open(target, "w", encoding="utf-8") as fh:
            fh.write(updated)
    except OSError as exc:
        raise ToolError(f"cannot write {ws.rel(target)}: {exc}") from None
    return ToolResult(True, f"edited {ws.rel(target)}: replaced {replaced} occurrence(s)")


def tool_glob_files(ws: Workspace, pattern: str, path: str = ".") -> ToolResult:
    pattern = (pattern or "").strip()
    if not pattern:
        raise ToolError("pattern must not be empty")
    base = ws.resolve(path, must_exist=True)
    if not base.is_dir():
        raise ToolError(f"{ws.rel(base)} is not a directory")
    try:
        matches = []
        for candidate in base.glob(pattern):
            try:
                resolved = candidate.resolve(strict=False)
            except OSError:
                continue
            if not _is_relative_to(resolved, ws.root):
                continue
            matches.append(candidate)
    except (OSError, ValueError, NotImplementedError) as exc:
        raise ToolError(f"invalid glob pattern {pattern!r}: {exc}") from None
    matches.sort(key=lambda p: ws.rel(p))
    if not matches:
        return ToolResult(True, f"no files matched {pattern!r}")
    lines = []
    for item in matches[:MAX_GLOB_RESULTS]:
        rel = ws.rel(item)
        lines.append(rel + "/" if _safe_is_dir(item) else rel)
    if len(matches) > MAX_GLOB_RESULTS:
        lines.append(f"… (+{len(matches) - MAX_GLOB_RESULTS} more matches)")
    return ToolResult(True, "\n".join(lines))


def tool_grep_files(
    ws: Workspace,
    pattern: str,
    path: str = ".",
    include: str | None = None,
    ignore_case: bool = False,
    max_results: int = 50,
) -> ToolResult:
    pattern = (pattern or "")
    if not pattern:
        raise ToolError("pattern must not be empty")
    flags = re.IGNORECASE if ignore_case else 0
    try:
        regex = re.compile(pattern, flags)
    except re.error as exc:
        raise ToolError(f"invalid regular expression: {exc}") from None
    base = ws.resolve(path, must_exist=True)
    try:
        limit = int(max_results)
    except (TypeError, ValueError):
        limit = 50
    limit = max(1, min(limit, 200))

    candidates: list[Path] = []
    if base.is_file():
        candidates = [base]
    else:
        for dirpath, dirnames, filenames in os.walk(base):
            dirnames[:] = sorted(d for d in dirnames if d not in SKIP_DIRS)  # type: ignore[arg-type]
            for filename in sorted(filenames):
                file_path = Path(dirpath) / filename
                rel = ws.rel(file_path)
                if include and not (
                    fnmatch.fnmatch(filename, include) or fnmatch.fnmatch(rel, include)
                ):
                    continue
                candidates.append(file_path)

    results: list[str] = []
    stopped = False
    for file_path in candidates:
        try:
            if file_path.stat().st_size > 1_000_000:
                continue
            with open(file_path, "rb") as fh:
                raw = fh.read()
        except OSError:
            continue
        if b"\x00" in raw[:1024]:
            continue
        text = raw.decode("utf-8", errors="replace")
        rel = ws.rel(file_path)
        for number, line in enumerate(text.splitlines(), start=1):
            if regex.search(line):
                snippet = line.strip()
                if len(snippet) > MAX_LINE_CHARS:
                    snippet = snippet[:MAX_LINE_CHARS] + "…"
                results.append(f"{rel}:{number}: {snippet}")
                if len(results) >= limit:
                    stopped = True
                    break
        if stopped:
            break
    if not results:
        return ToolResult(True, f"no matches for /{pattern}/")
    out = "\n".join(results)
    if stopped:
        out += f"\n… (stopped at {limit} matches)"
    return ToolResult(True, out)


# --------------------------------------------------------------------------- #
# Job / shell helpers
# --------------------------------------------------------------------------- #

def _one_line(text: str, limit: int = 120) -> str:
    text = " ".join(str(text).split())
    if len(text) > limit:
        return text[: limit - 1] + "…"
    return text


def _read_log_output(log: Any) -> str:
    """Read a temporary command log (head+tail if huge), without moving a cursor."""
    try:
        fd = log.fileno()
        size = os.fstat(fd).st_size
        if size <= 0:
            return ""
        limit = 4_000_000
        if size > limit:
            data = os.pread(fd, limit, size - limit)
            text = "… (earlier output omitted) …\n" + data.decode("utf-8", errors="replace")
        else:
            data = os.pread(fd, size, 0)
            text = data.decode("utf-8", errors="replace")
    except OSError:
        return ""
    return text.rstrip()


def _background_started_text(job: BackgroundJob, moved: bool = False) -> str:
    verb = "moved to background as job" if moved else "started background job"
    lines = [
        f"{verb} #{job.id} (pid {job.pid}): {_one_line(job.description, 120)}",
        f"Use job_output(job_id={job.id}, wait_seconds=...) to read output when ready, "
        f"or kill_job(job_id={job.id}) to stop it.",
        "The job keeps running while you continue; you will be notified when it finishes.",
    ]
    return "\n".join(lines)


# --------------------------------------------------------------------------- #
# Tool specs (neutral schema: name / description / parameters)
# --------------------------------------------------------------------------- #

SKILL_SPEC_DESCRIPTION = (
    "Load a skill's full instructions by name. Use this when a task matches an "
    "available skill."
)

TOOL_SPECS: list[dict[str, Any]] = [
    {
        "name": "list_dir",
        "description": (
            "List files and directories in a workspace directory (one level). "
            "Use this to explore the project layout before reading or editing files."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "path": {
                    "type": "string",
                    "description": "Directory path relative to the workspace root (default '.')",
                }
            },
            "required": [],
        },
    },
    {
        "name": "read_file",
        "description": (
            "Read a text file from the workspace with line numbers. "
            "Use before editing. Optionally pass start_line and end_line "
            "(1-based, inclusive) to read a slice."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "File path relative to the workspace root"},
                "start_line": {"type": "integer", "description": "First line to read (1-based, optional)"},
                "end_line": {"type": "integer", "description": "Last line to read (inclusive, optional)"},
            },
            "required": ["path"],
        },
    },
    {
        "name": "write_file",
        "description": (
            "Create or overwrite a file in the workspace with the given content. "
            "Parent directories are created automatically. "
            "Prefer edit_file for small changes to existing files."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "File path relative to the workspace root"},
                "content": {"type": "string", "description": "Full file content to write"},
            },
            "required": ["path", "content"],
        },
    },
    {
        "name": "edit_file",
        "description": (
            "Replace an exact substring in a workspace file. old_text must match the "
            "file exactly. Fails if old_text is missing or matches multiple times "
            "unless replace_all=true."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "File path relative to the workspace root"},
                "old_text": {"type": "string", "description": "Exact existing text to replace"},
                "new_text": {"type": "string", "description": "Replacement text"},
                "replace_all": {
                    "type": "boolean",
                    "description": "Replace every occurrence instead of requiring a unique match (default false)",
                },
            },
            "required": ["path", "old_text", "new_text"],
        },
    },
    {
        "name": "glob_files",
        "description": (
            "Find files or directories matching a glob pattern (for example '**/*.py' "
            "or 'src/*.ts') relative to the workspace or a subdirectory."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "pattern": {"type": "string", "description": "Glob pattern, e.g. '**/*.py'"},
                "path": {
                    "type": "string",
                    "description": "Directory to search under (default '.')",
                },
            },
            "required": ["pattern"],
        },
    },
    {
        "name": "grep_files",
        "description": (
            "Search file contents in the workspace using a Python regular expression. "
            "Returns matching lines as path:line: text."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "pattern": {"type": "string", "description": "Regular expression to search for"},
                "path": {"type": "string", "description": "File or directory to search (default '.')"},
                "include": {
                    "type": "string",
                    "description": "Only search files matching this glob, e.g. '*.py' (optional)",
                },
                "ignore_case": {"type": "boolean", "description": "Case-insensitive search (default false)"},
                "max_results": {"type": "integer", "description": "Maximum matches to return (default 50)"},
            },
            "required": ["pattern"],
        },
    },
    {
        "name": "run_command",
        "description": (
            "Run a shell command in the workspace root and return its exit code, "
            "stdout and stderr. Commands are non-interactive; pass a timeout in "
            "seconds if the command may be slow. Pass background=true to start the "
            "command as a job and continue immediately (read it with job_output, "
            "stop it with kill_job). While a foreground command runs, the user can "
            "press Ctrl+B to move it to the background."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "command": {"type": "string", "description": "Shell command to run"},
                "timeout": {"type": "integer", "description": "Timeout in seconds (default 120, max 600)"},
                "background": {
                    "type": "boolean",
                    "description": "Start in the background and return a job id immediately (default false)",
                },
            },
            "required": ["command"],
        },
    },
    {
        "name": "job_output",
        "description": (
            "Read output and status from a background job (shell command or subagent). "
            "By default returns output produced since the last read; pass full=true "
            "for all output. wait_seconds waits up to 60s for the job to finish, "
            "then returns whatever new output is available."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "job_id": {"type": "integer", "description": "Job id returned when the job started"},
                "wait_seconds": {
                    "type": "integer",
                    "description": "Seconds to wait for completion/new output (0-60, default 0)",
                },
                "full": {
                    "type": "boolean",
                    "description": "Return the full output instead of only new output (default false)",
                },
            },
            "required": ["job_id"],
        },
    },
    {
        "name": "kill_job",
        "description": (
            "Stop a running background shell command job (its process group is "
            "terminated). Subagent jobs cannot be killed."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "job_id": {"type": "integer", "description": "Background command job id to stop"},
            },
            "required": ["job_id"],
        },
    },
    {
        "name": "web_search",
        "description": (
            "Search the web for a query and return titles, URLs and snippets. Use "
            "web_fetch to read a promising result page in full."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "Search query"},
                "max_results": {
                    "type": "integer",
                    "description": "Maximum number of results to return (default 5, max 10)",
                },
            },
            "required": ["query"],
        },
    },
    {
        "name": "web_fetch",
        "description": (
            "Fetch an http/https URL and return readable text (HTML pages are "
            "stripped to title and body text). Long pages are truncated."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "url": {"type": "string", "description": "Absolute http:// or https:// URL"},
                "max_chars": {
                    "type": "integer",
                    "description": "Maximum characters of output (default 20000)",
                },
            },
            "required": ["url"],
        },
    },
    {
        "name": "ask_user",
        "description": (
            "Ask the user a question in the terminal and wait for their answer. "
            "Use for clarifying requirements or choices that cannot be resolved "
            "from the workspace. Optionally provide selectable options."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "question": {"type": "string", "description": "Question to show the user"},
                "header": {"type": "string", "description": "Short topic label (optional)"},
                "options": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Optional choices; the user may answer with a number",
                },
            },
            "required": ["question"],
        },
    },
    {
        "name": "subagent",
        "description": (
            "Delegate a self-contained task to a subagent with its own fresh "
            "conversation. agent='explore' is a read-only research agent; "
            "agent='general' can use all tools available to you. Set background=true "
            "to run it as a job (returns a job id; read with job_output). Pass the "
            "returned session_id to continue the same subagent conversation."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "prompt": {"type": "string", "description": "Full task instructions for the subagent"},
                "description": {"type": "string", "description": "Short task label (optional)"},
                "agent": {
                    "type": "string",
                    "description": "Agent type: 'general' (default) or 'explore' (read-only research)",
                },
                "background": {
                    "type": "boolean",
                    "description": "Run in the background as a job (default false)",
                },
                "session_id": {
                    "type": "string",
                    "description": "Existing subagent session id to continue (optional)",
                },
            },
            "required": ["prompt"],
        },
    },
    {
        "name": "skill",
        "description": SKILL_SPEC_DESCRIPTION,
        "parameters": {
            "type": "object",
            "properties": {
                "name": {"type": "string", "description": "Skill name to load"},
            },
            "required": ["name"],
        },
    },
]

_SPEC_BY_NAME = {spec["name"]: spec for spec in TOOL_SPECS}


# --------------------------------------------------------------------------- #
# Registry
# --------------------------------------------------------------------------- #

def _coerce_value(value: Any, schema: dict[str, Any]) -> Any:
    kind = schema.get("type")
    if kind == "integer" and isinstance(value, str):
        text = value.strip()
        if text.lstrip("-").isdigit():
            return int(text)
    if kind == "boolean" and isinstance(value, str):
        lowered = value.strip().lower()
        if lowered in ("true", "yes", "1"):
            return True
        if lowered in ("false", "no", "0"):
            return False
    return value


class Tools:
    """Registry that validates arguments and executes workspace tools."""

    def __init__(
        self,
        workspace: Path | str,
        config: Config | None = None,
        ui: Any = None,
        jobs: JobManager | None = None,
        disabled: set[str] | None = None,
    ) -> None:
        self.workspace = Workspace(workspace)
        self.config = config if config is not None else Config()
        self.ui = ui
        self.jobs = jobs if jobs is not None else JobManager()
        self.skills = SkillLibrary(self.workspace.root)
        self.disabled: set[str] = set(disabled or ())
        self.background_requested = threading.Event()
        self.subagent_handler: Callable[[dict[str, Any]], ToolResult] | None = None
        self._impls: dict[str, Callable[..., ToolResult]] = {
            "list_dir": lambda **kw: tool_list_dir(self.workspace, **kw),
            "read_file": lambda **kw: tool_read_file(self.workspace, **kw),
            "write_file": lambda **kw: tool_write_file(self.workspace, **kw),
            "edit_file": lambda **kw: tool_edit_file(self.workspace, **kw),
            "glob_files": lambda **kw: tool_glob_files(self.workspace, **kw),
            "grep_files": lambda **kw: tool_grep_files(self.workspace, **kw),
            "run_command": self._run_command,
            "job_output": self._job_output,
            "kill_job": self._kill_job,
            "web_search": self._web_search,
            "web_fetch": self._web_fetch,
            "ask_user": self._ask_user,
            "subagent": self._subagent,
            "skill": self._skill,
        }

    # -- descriptions / specs --------------------------------------------- #

    def _skill_spec(self) -> dict[str, Any]:
        spec = dict(_SPEC_BY_NAME["skill"])
        names = self.skills.names()
        if names:
            lines = []
            for skill in self.skills.skills:
                if skill.description:
                    lines.append(f"- {skill.name}: {skill.description}")
                else:
                    lines.append(f"- {skill.name}")
            spec["description"] = (
                SKILL_SPEC_DESCRIPTION + " Available skills:\n" + "\n".join(lines)
            )
        else:
            spec["description"] = SKILL_SPEC_DESCRIPTION + " No skills are currently installed."
        return spec

    def names(self) -> list[str]:
        return [spec["name"] for spec in self.specs()]

    def specs(self) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        for spec in TOOL_SPECS:
            name = spec["name"]
            if name in self.disabled:
                continue
            if name == "skill":
                out.append(self._skill_spec())
            else:
                out.append(spec)
        return out

    def spec(self, name: str) -> dict[str, Any] | None:
        if name in self.disabled:
            return None
        if name not in _SPEC_BY_NAME:
            return None
        if name == "skill":
            return self._skill_spec()
        return _SPEC_BY_NAME[name]

    def describe(self, name: str) -> str:
        spec = self.spec(name)
        return spec["description"] if spec else ""

    # -- execution --------------------------------------------------------- #

    def request_background(self) -> None:
        self.background_requested.set()

    def execute(self, name: str, arguments: dict[str, Any] | None) -> ToolResult:
        if name in self.disabled:
            return ToolResult(False, f"tool {name!r} is not available here", is_error=True)
        impl = self._impls.get(name)
        base_spec = _SPEC_BY_NAME.get(name)
        if impl is None or base_spec is None:
            return ToolResult(False, f"unknown tool {name!r}", is_error=True)
        args = arguments if isinstance(arguments, dict) else {}
        properties = base_spec["parameters"].get("properties", {})
        clean: dict[str, Any] = {}
        for key, value in args.items():
            if key in properties:
                clean[key] = _coerce_value(value, properties[key])
        missing = [
            key
            for key in base_spec["parameters"].get("required", [])
            if key not in clean or clean[key] is None
        ]
        if missing:
            return ToolResult(
                False,
                f"missing required argument(s): {', '.join(missing)}",
                is_error=True,
            )
        try:
            return impl(**clean)
        except ToolError as exc:
            return ToolResult(False, str(exc), is_error=True)
        except Exception as exc:  # keep the agent alive if a tool hits an unexpected bug
            return ToolResult(False, f"{type(exc).__name__}: {exc}", is_error=True)

    # -- shell / jobs ------------------------------------------------------ #

    def _run_command(
        self,
        command: str,
        timeout: int | float | str = 120,
        background: bool = False,
    ) -> ToolResult:
        ws = self.workspace
        command = str(command or "").strip()
        if not command:
            raise ToolError("command must not be empty")
        try:
            seconds = float(timeout)
        except (TypeError, ValueError):
            seconds = 120.0
        seconds = max(1.0, min(seconds, 600.0))
        if bool(background):
            try:
                job = self.jobs.start_command(command, ws.root)
            except OSError as exc:
                raise ToolError(f"cannot start background command: {exc}") from None
            return ToolResult(True, _background_started_text(job))

        log = tempfile.TemporaryFile(mode="w+b", buffering=0)
        started = time.monotonic()
        try:
            proc = subprocess.Popen(
                command,
                shell=True,
                cwd=str(ws.root),
                stdin=subprocess.DEVNULL,
                stdout=log,
                stderr=subprocess.STDOUT,
                start_new_session=True,
            )
        except OSError as exc:
            log.close()
            raise ToolError(f"cannot run command: {exc}") from None

        self.background_requested.clear()
        handed_off = False
        try:
            while True:
                returncode = proc.poll()
                if returncode is not None:
                    break
                if self.background_requested.is_set():
                    self.background_requested.clear()
                    job = self.jobs.register_command(command, proc, log, started)
                    handed_off = True
                    return ToolResult(
                        True,
                        _background_started_text(job, moved=True),
                        backgrounded=True,
                    )
                if time.monotonic() - started >= seconds:
                    terminate_process(proc)
                    try:
                        proc.wait(timeout=1.0)
                    except Exception:
                        pass
                    output = _read_log_output(log)
                    message = f"command timed out after {seconds:g}s"
                    if output:
                        message += "\n" + _truncate(output)
                    return ToolResult(False, message, is_error=True)
                time.sleep(0.05)
            output = _read_log_output(log)
            combined = _truncate(output) if output else "(no output)"
            return ToolResult(
                returncode == 0,
                combined,
                is_error=returncode != 0,
                exit_code=returncode,
            )
        finally:
            if not handed_off:
                try:
                    log.close()
                except Exception:
                    pass

    def _job_by_id(self, job_id: Any) -> BackgroundJob:
        try:
            number = int(job_id)
        except (TypeError, ValueError):
            raise ToolError("job_id must be an integer") from None
        job = self.jobs.get(number)
        if job is None:
            raise ToolError(f"no background job with id {number}")
        return job

    def _job_output(
        self,
        job_id: int,
        wait_seconds: int | float | str = 0,
        full: bool = False,
    ) -> ToolResult:
        job = self._job_by_id(job_id)
        try:
            wait = float(wait_seconds or 0)
        except (TypeError, ValueError):
            wait = 0.0
        wait = max(0.0, min(wait, 60.0))
        if wait > 0:
            self.jobs.wait(job, wait)
        else:
            self.jobs.poll(job)
        chunk = self.jobs.read(job, full=bool(full))
        header = (
            f"job #{job.id} · {job.status()} · {job.elapsed():.1f}s · "
            f"{job.kind}: {_one_line(job.description, 100)}"
        )
        if full:
            header += " · full output"
        if chunk:
            body = chunk
        elif full or job.done:
            body = "(no output)"
        else:
            body = "(no new output yet)"
        if job.done:
            if job.kind == "command":
                ok = job.returncode == 0
            else:
                ok = job.ok
        else:
            ok = True
        output = header + "\n" + body
        if len(output) > MAX_OUTPUT_CHARS:
            output = _truncate(output, MAX_OUTPUT_CHARS)
        return ToolResult(
            ok,
            output,
            is_error=not ok,
            exit_code=job.returncode if job.kind == "command" else None,
        )

    def _kill_job(self, job_id: int) -> ToolResult:
        job = self._job_by_id(job_id)
        if job.kind != "command":
            raise ToolError(f"job #{job.id} is a {job.kind} job and cannot be killed")
        if job.done:
            return ToolResult(True, f"job #{job.id} already finished ({job.status()})")
        message = self.jobs.kill(job)
        tail = self.jobs.read(job, full=True)
        output = message
        if tail:
            output += "\n" + _truncate(tail)
        return ToolResult(True, output, exit_code=job.returncode)

    # -- web --------------------------------------------------------------- #

    def _web_settings(self) -> tuple[str | None, float | None]:
        settings = self.config.web if isinstance(self.config.web, dict) else {}
        search_url = settings.get("search_url")
        if not isinstance(search_url, str) or not search_url.strip():
            search_url = None
        timeout_value = settings.get("timeout")
        timeout: float | None = None
        if isinstance(timeout_value, (int, float)) and not isinstance(timeout_value, bool):
            if timeout_value > 0:
                timeout = float(min(timeout_value, 120.0))
        return search_url, timeout

    def _web_search(self, query: str, max_results: int = 5) -> ToolResult:
        search_url, timeout = self._web_settings()
        try:
            output = web_search(
                str(query or ""), max_results, search_url=search_url, timeout=timeout
            )
        except WebError as exc:
            raise ToolError(str(exc)) from None
        return ToolResult(True, output)

    def _web_fetch(self, url: str, max_chars: int = 20_000) -> ToolResult:
        _search_url, timeout = self._web_settings()
        try:
            output = web_fetch(str(url or ""), max_chars, timeout=timeout)
        except WebError as exc:
            raise ToolError(str(exc)) from None
        return ToolResult(True, output)

    # -- ask user ---------------------------------------------------------- #

    def _ask_user(
        self,
        question: str,
        header: str = "",
        options: Any = None,
    ) -> ToolResult:
        if self.ui is None or not sys.stdin.isatty():
            raise ToolError("ask_user requires an interactive terminal")
        question = str(question or "").strip()
        if not question:
            raise ToolError("question must not be empty")
        header = str(header or "").strip()
        if isinstance(options, str):
            option_list = [part.strip() for part in options.split(",") if part.strip()]
        elif isinstance(options, list):
            option_list = [str(part).strip() for part in options if str(part).strip()]
        else:
            option_list = []
        ui = self.ui
        title = f"{header}: {question}" if header else question
        ui.console.print(
            Text.assemble(("? ", f"bold {YELLOW}"), (title, f"bold {TEXT}"))
        )
        for index, option in enumerate(option_list, start=1):
            ui.console.print(
                Text.assemble(("  ", ""), (f"{index}. ", f"bold {ACCENT}"), (option, ""))
            )
        try:
            answer = input(ui.styled_prompt("?"))
        except (EOFError, KeyboardInterrupt):
            ui.console.print()
            raise ToolError("ask_user was cancelled by the user") from None
        answer = answer.strip()
        if not answer:
            return ToolResult(True, "(no answer)")
        if option_list and answer.isdigit():
            index = int(answer)
            if 1 <= index <= len(option_list):
                return ToolResult(True, option_list[index - 1])
        return ToolResult(True, answer)

    # -- subagent / skills ------------------------------------------------- #

    def _subagent(self, **arguments: Any) -> ToolResult:
        if self.subagent_handler is None:
            return ToolResult(
                False, "subagents are not available in this context", is_error=True
            )
        return self.subagent_handler(arguments)

    def _skill(self, name: str) -> ToolResult:
        name = str(name or "").strip()
        skill = self.skills.get(name)
        if skill is None:
            available = ", ".join(self.skills.names()) or "(none)"
            raise ToolError(f"unknown skill {name!r}; available skills: {available}")
        header = f"skill: {skill.name}"
        if skill.description:
            header += f"\n{skill.description}"
        return ToolResult(True, f"{header}\n\n{skill.content}")


def tool_summary(name: str, arguments: dict[str, Any] | None) -> str:
    """Short human-readable argument summary used in tool call lines."""
    args = arguments if isinstance(arguments, dict) else {}
    if name == "run_command":
        text = _one_line("$ " + str(args.get("command", "")))
        if args.get("background"):
            text += " (background)"
        return text
    if name == "read_file":
        text = _one_line(str(args.get("path", "")))
        start = args.get("start_line")
        end = args.get("end_line")
        if start is not None or end is not None:
            text += f" [{start or 1}:{end or ''}]"
        return text
    if name == "write_file":
        content = str(args.get("content", ""))
        return _one_line(f"{args.get('path', '')} ({len(content)} chars)")
    if name == "edit_file":
        text = _one_line(str(args.get("path", "")))
        if args.get("replace_all"):
            text += " (replace all)"
        return text
    if name == "list_dir":
        return _one_line(str(args.get("path") or "."))
    if name == "glob_files":
        base = args.get("path") or "."
        pattern = _one_line(str(args.get("pattern", "")))
        return pattern if base == "." else f"{pattern} in {_one_line(str(base))}"
    if name == "grep_files":
        text = f"/{_one_line(str(args.get('pattern', '')))}/"
        base = args.get("path")
        if base and base != ".":
            text += f" in {_one_line(str(base))}"
        if args.get("include"):
            text += f" ({_one_line(str(args['include']))})"
        return text
    if name == "job_output":
        text = f"#{args.get('job_id', '?')}"
        wait = args.get("wait_seconds")
        if wait:
            text += f" (wait {wait}s)"
        if args.get("full"):
            text += " (full)"
        return text
    if name == "kill_job":
        return f"#{args.get('job_id', '?')}"
    if name == "web_search":
        return _one_line(str(args.get("query", "")))
    if name == "web_fetch":
        return _one_line(str(args.get("url", "")))
    if name == "ask_user":
        question = _one_line(str(args.get("question", "")))
        header = args.get("header")
        return f"{_one_line(str(header))}: {question}" if header else question
    if name == "subagent":
        description = args.get("description")
        agent_kind = str(args.get("agent") or "general")
        label = _one_line(str(description)) if description else _one_line(str(args.get("prompt", "")))
        text = f"{agent_kind}: {label}"
        if args.get("session_id"):
            text += f" (session {args.get('session_id')})"
        if args.get("background"):
            text += " (background)"
        return text
    if name == "skill":
        return _one_line(str(args.get("name", "")))
    return ""
