"""Slash commands, readline integration, and the interactive REPL."""

from __future__ import annotations

import getpass
import glob
import io
import json
import os
import shlex
import subprocess
import sys
import threading
import time
from datetime import datetime
from typing import Any, Callable

from rich import box
from rich.console import Group
from rich.panel import Panel
from rich.progress import (
    BarColumn,
    DownloadColumn,
    Progress,
    SpinnerColumn,
    TextColumn,
    TimeRemainingColumn,
    TransferSpeedColumn,
)
from rich.table import Table
from rich.text import Text

from .agent import Agent
from .auth import AuthStore
from .dialog import (
    _panel,
    button_bar,
    open_modal,
    prompt_text,
    select_item,
    show_choice,
)
from .lineedit import MenuEntry, edit_line, editor_available
from .tools import SKIP_DIRS
from .providers import (
    ModelInfo,
    ProviderError,
    make_provider,
    provider_names,
    provider_spec,
    provider_specs,
    resolve_model,
)
from .updater import (
    UpdateError,
    apply_update,
    branch_name,
    clear_update_notice,
    load_update_notice,
    perform_update,
    prepare_update,
    repo_url,
    write_update_notice,
)
from .theme import (
    preference_path,
    save_theme_preference,
    theme_list,
)
from .ui import (
    ACCENT,
    CYAN,
    GREEN,
    GUTTER,
    MUTED,
    RED,
    TEXT,
    VIOLET,
    YELLOW,
    UI,
    continues_on_next_line,
    format_size,
    parse_option_value,
    readline,
    short_count,
    think_label,
    tool_status_line,
    user_line,
)

# --------------------------------------------------------------------------- #
# Models table
# --------------------------------------------------------------------------- #

def print_model_table(
    ui: UI,
    models: list[ModelInfo],
    active: str | None = None,
    provider: str | None = None,
) -> None:
    rows: list[tuple[str, str, str, str, str, str]] = []
    for model in models:
        rows.append(
            (
                model.name,
                model.params or "?",
                model.quant or "?",
                format_size(model.size) if model.size else "?",
                short_count(model.context_length) if model.context_length else "?",
                ", ".join(model.capabilities),
            )
        )
    if not rows:
        where = f" from {provider}" if provider else ""
        ui.note(f"no models{where} — pull one with /pull <name> or set a model with /model <name>")
        return

    titles = {
        "params": "params",
        "quant": "quant",
        "size": "size",
        "context": "ctx",
        "capabilities": "capabilities",
    }
    indexes = {"params": 1, "quant": 2, "size": 3, "context": 4, "capabilities": 5}
    widths = {
        key: max([len(title)] + [len(row[indexes[key]]) for row in rows])
        for key, title in titles.items()
    }
    widths["model"] = max([len("model")] + [len(row[0]) for row in rows])
    available = max(ui.console.width - 4, 20)
    active_cost = 3 if active is not None else 0

    def table_cost(columns: list[str]) -> int:
        return active_cost + sum(widths[c] + 2 for c in ["model"] + columns)

    drop_order = ["capabilities", "context", "quant", "params", "size"]
    columns = ["params", "quant", "size", "context", "capabilities"]
    for optional in drop_order:
        if optional in columns and all(row[indexes[optional]] in ("", "?") for row in rows):
            columns.remove(optional)
    while columns and table_cost(columns) > available:
        removable = [key for key in drop_order if key in columns]
        if not removable:
            break
        columns.remove(removable[0])

    table = Table(
        box=box.SIMPLE_HEAD,
        header_style=f"bold {MUTED}",
        padding=(0, 1),
        show_edge=False,
    )
    if active is not None:
        table.add_column("", width=1)
    other_cost = active_cost + sum(widths[c] + 2 for c in columns) + 2
    max_name_width = max(8, available - other_cost)
    table.add_column("model", no_wrap=True, overflow="ellipsis", max_width=max_name_width)
    for key in columns:
        justify = "right" if key in ("params", "size", "context") else "left"
        table.add_column(titles[key], justify=justify, no_wrap=True)
    for name, params, quant, size, context, caps in rows:
        cells: list[Any] = []
        if active is not None:
            selected = name == active
            cells.append(Text("●", style=f"bold {ACCENT}") if selected else Text(" "))
            cells.append(
                Text(name, style=f"bold {ACCENT}" if selected else "", overflow="ellipsis")
            )
        else:
            cells.append(Text(name, style="bold", overflow="ellipsis"))
        values = {
            "params": params,
            "quant": quant,
            "size": size,
            "context": context,
            "capabilities": caps,
        }
        for key in columns:
            cells.append(Text(values[key], style=MUTED))
        table.add_row(*cells)
    title = f"[bold {ACCENT}]models[/]"
    if provider:
        title += f" [dim]· {provider}[/]"
    ui.console.print(
        Panel(
            table,
            box=box.ROUNDED,
            border_style=GUTTER,
            title=title,
            title_align="left",
            padding=(0, 1),
        )
    )


# --------------------------------------------------------------------------- #
# Commands
# --------------------------------------------------------------------------- #

def cmd_jobs(agent: Agent, arg: str) -> None:
    ui = agent.ui
    jobs = agent.jobs
    jobs.poll_all()
    parts = arg.split()
    if parts:
        action = parts[0].lower()
        if action in ("output", "kill") and len(parts) >= 2:
            raw_id = parts[1].lstrip("#")
            try:
                job_id = int(raw_id)
            except ValueError:
                ui.print_error(f"invalid job id {parts[1]!r}")
                return
            job = jobs.get(job_id)
            if job is None:
                ui.print_error(f"no background job with id {job_id}")
                return
            if action == "output":
                output = jobs.read(job, full=True)
                header = Text()
                header.append(f"job #{job.id}", style=f"bold {ACCENT}")
                header.append(
                    f"  {job.status()} · {job.elapsed():.1f}s · {job.kind}: {job.description}",
                    style=MUTED,
                )
                ui.console.print(header)
                ui.console.print(Text(output if output else "(no output)"))
                return
            if job.kind != "command":
                ui.print_error(f"job #{job.id} is a {job.kind} job and cannot be killed")
                return
            try:
                message = jobs.kill(job)
            except ValueError as exc:
                ui.print_error(str(exc))
                return
            ui.ok(message)
            return
        ui.print_error("usage: /jobs [output <id> | kill <id>]")
        return

    all_jobs = jobs.jobs()
    if not all_jobs:
        ui.note("no background jobs — Ctrl+B moves a running command to the background")
        return
    table = Table(
        box=box.SIMPLE_HEAD,
        show_edge=False,
        padding=(0, 2),
        header_style=f"bold {MUTED}",
    )
    table.add_column("id", no_wrap=True)
    table.add_column("status", no_wrap=True)
    table.add_column("time", justify="right", no_wrap=True)
    table.add_column("job", overflow="fold")
    for job in all_jobs:
        if not job.done:
            status_cell = Text("running", style=f"bold {YELLOW}")
        elif job.ok:
            status_cell = Text(job.status(), style=GREEN)
        else:
            status_cell = Text(job.status(), style=RED)
        description = (
            job.description
            if job.kind == "command"
            else f"{job.kind} · {job.description}"
        )
        table.add_row(
            Text(f"#{job.id}", style=f"bold {ACCENT}"),
            status_cell,
            Text(f"{job.elapsed():.1f}s", style=MUTED),
            Text(description),
        )
    hint = Text(
        "/jobs output <id>  ·  /jobs kill <id>  ·  job_output/kill_job tools read and stop jobs",
        style=MUTED,
    )
    ui.console.print(
        Panel(
            Group(table, Text(""), hint),
            box=box.ROUNDED,
            border_style=GUTTER,
            title=f"[bold {ACCENT}]jobs[/]",
            title_align="left",
            padding=(0, 1),
        )
    )


def cmd_skills(agent: Agent, arg: str) -> None:
    ui = agent.ui
    library = agent.tools.skills
    library.reload()
    name = arg.strip()
    if name:
        skill = library.get(name)
        if skill is None:
            available = ", ".join(library.names()) or "(none)"
            ui.print_error(f"unknown skill {name!r} — available: {available}")
            return
        head = Text()
        head.append(skill.name, style=f"bold {ACCENT}")
        if skill.description:
            head.append(f"  ·  {skill.description}", style=MUTED)
        head.append(f"  ·  {skill.source}", style=MUTED)
        ui.console.print(head)
        ui.console.print(Text(""))
        ui.console.print(Text(skill.content))
        return
    if not library.skills:
        ui.note(
            "no skills found — add skills/<name>/SKILL.md in the workspace or "
            "~/.run/skills/<name>/SKILL.md"
        )
        return
    table = Table(
        box=box.SIMPLE_HEAD,
        show_edge=False,
        padding=(0, 2),
        header_style=f"bold {MUTED}",
    )
    table.add_column("skill", no_wrap=True)
    table.add_column("description", overflow="fold")
    table.add_column("source", no_wrap=True)
    for skill in library.skills:
        table.add_row(
            Text(skill.name, style=f"bold {ACCENT}"),
            Text(skill.description or "", style=MUTED),
            Text(skill.source, style=MUTED),
        )
    hint = Text(
        "/skills <name> shows full instructions  ·  the model loads skills with the skill tool",
        style=MUTED,
    )
    ui.console.print(
        Panel(
            Group(table, Text(""), hint),
            box=box.ROUNDED,
            border_style=GUTTER,
            title=f"[bold {ACCENT}]skills[/]",
            title_align="left",
            padding=(0, 1),
        )
    )


def cmd_help(agent: Agent, _arg: str) -> None:
    ui = agent.ui
    tool_note = "enabled" if agent.tools_active() else "disabled"
    rows = [
        ("Chat", "/help", "show this help"),
        ("Chat", "/clear", "clear the screen and conversation, returning to the landing view (alias: /reset)"),
        ("Chat", "/undo", "remove the last user turn, including its tool calls"),
        ("Chat", "/retry", "regenerate the last reply (alias: /regenerate)"),
        ("Chat", "/exit", "quit the session (aliases: /quit, /bye)"),
        (
            "UI",
            "/settings",
            "settings page: theme, approval mode, thinking, model, connection",
        ),
        (
            "Connection",
            "/connect [provider] [model]",
            "open the provider/key picker (alias: /login) or connect directly with options",
        ),
        (
            "Connection",
            "/logout",
            "open the disconnect/credentials UI (alias: /disconnect) and drop the session key",
        ),
        ("Model", "/model [name]", "open the model picker or switch the active model"),
        ("Model", "/provider [name] [model]", "show providers, or switch/connect to one"),
        ("Model", "/pull <name>", "download an Ollama model, e.g. /pull qwen2.5:7b"),
        ("Agent", "/tools", f"list workspace tools ({tool_note})"),
        ("Agent", "/jobs [output|kill <id>]", "list, read, or stop background jobs (Ctrl+B backgrounds a running command)"),
        ("Agent", "/skills [name]", "list available skills or show one skill's instructions"),
        ("Agent", "/mode [ask|auto|read-only]", "pick or set the approval mode for edits and commands"),
        ("Agent", "/system [prompt]", "show, set, or clear (/system clear) extra instructions"),
        ("Agent", "/think [auto|on|off]", "pick or set whether to request model thinking"),
        ("Agent", "/options [k=v ...]", "show/set generation options (/options reset)"),
        ("Session", "/stats", "show session and last-round stats"),
        (
            "Session",
            "/history [list|show|tmp|notmp|saved|load|delete|save]",
            "open the session picker (Enter loads and prints the chat, Ctrl+D twice deletes) · show prints one without loading · tmp uses /tmp",
        ),
        ("Session", "/update", "fetch the latest version from GitHub and update this install"),
        ("Session", "/save [path]", "save the conversation to JSON"),
        ("Session", "/load <path>", "load a conversation from JSON"),
    ]
    table = Table(
        box=box.SIMPLE_HEAD,
        show_edge=False,
        padding=(0, 2),
        header_style=f"bold {MUTED}",
    )
    table.add_column("", style=MUTED, no_wrap=True)
    table.add_column("command", no_wrap=True)
    table.add_column("description", overflow="fold")
    last_group = None
    for group, command, description in rows:
        group_cell = Text(group, style=f"bold {VIOLET}") if group != last_group else Text("")
        last_group = group
        table.add_row(group_cell, Text(command, style=f"bold {ACCENT}"), Text(description))
    hint = Text(
        "Tab completes commands, models, providers, paths, and @files  ·  @path attaches workspace files to a message  ·  !command runs a shell command directly  ·  Ctrl+T expands thinking  ·  Ctrl+B backgrounds a running command  ·  \\ continues on the next line  ·  // sends a literal / message",
        style=MUTED,
    )
    if agent.provider is None:
        hint.append("\nStart open: connect with /connect <provider> [model] or /login.", style=MUTED)
    ui.console.print(
        Panel(
            Group(table, Text(""), hint),
            box=box.ROUNDED,
            border_style=GUTTER,
            title=f"[bold {ACCENT}]help[/]",
            title_align="left",
            padding=(0, 1),
        )
    )


def _providers_overview(agent: Agent) -> Table:
    table = Table(
        box=box.SIMPLE_HEAD,
        show_edge=False,
        padding=(0, 2),
        header_style=f"bold {MUTED}",
    )
    table.add_column("", width=1)
    table.add_column("provider", no_wrap=True)
    table.add_column("endpoint", overflow="ellipsis")
    table.add_column("auth", no_wrap=True)
    for spec in provider_specs(agent.config):
        name = spec.name
        cfg = agent.provider_configs.get(name, {})
        override = cfg.get("base_url") or agent.config.base_url(name)
        current = agent.provider is not None and agent.provider.name == name
        if current and agent.provider is not None:
            endpoint = agent.provider.base_url
        else:
            try:
                endpoint = make_provider(
                    name,
                    base_url=override,
                    timeout=1.0,
                    settings=agent.config.provider_settings(name),
                    config=agent.config,
                ).base_url
            except ProviderError:
                endpoint = override or spec.resolve_base() or "(set base_url)"
        marker = Text("●", style=f"bold {ACCENT}") if current else Text(" ")
        auth_bits: list[str] = []
        if cfg.get("api_key"):
            auth_bits.append("session key")
        if agent.config.has_api_key(name):
            auth_bits.append("config key")
        for env_name in (spec.env_key, *spec.env_key_aliases):
            if env_name and os.environ.get(env_name):
                auth_bits.append(env_name)
                break
        if spec.local:
            auth = "local" if not auth_bits else ", ".join(auth_bits)
        elif not spec.requires_api_key:
            auth = ", ".join(auth_bits) if auth_bits else "no key needed"
        elif not auth_bits:
            auth = "prompt on connect"
        else:
            auth = ", ".join(auth_bits)
        table.add_row(
            marker,
            Text(spec.label, style=f"bold {ACCENT}" if current else "bold"),
            Text(endpoint, style=MUTED),
            Text(auth, style=MUTED),
        )
    return table


def connect_agent(
    agent: Agent,
    provider_name: str,
    model: str = "",
    base_url: str | None = None,
    api_key: str | None = None,
    quiet: bool = False,
) -> bool:
    """Create a provider connection and attach it to the agent.

    Handles API key prompting, Ollama model validation, and model defaults
    without failing just because several models are installed.
    """
    ui = agent.ui
    spec = provider_spec(provider_name, agent.config, base_url=base_url)
    if spec is None:
        ui.print_error(
            f"unknown provider {provider_name!r} — choose from: {', '.join(provider_names(agent.config))}"
        )
        return False
    name = spec.name
    auth_store = AuthStore()
    saved_cred = auth_store.get(name)
    cfg = agent.provider_configs.get(name, {})
    eff_base = base_url if base_url is not None else cfg.get("base_url")
    if eff_base is None and saved_cred is not None and saved_cred.base_url:
        eff_base = saved_cred.base_url
    if eff_base is None:
        eff_base = agent.config.base_url(name)
    eff_key = api_key if api_key is not None else cfg.get("api_key")
    if eff_key is None and saved_cred is not None and saved_cred.api_key:
        eff_key = saved_cred.api_key
    if eff_key is None:
        eff_key = agent.config.api_key(name)
    try:
        provider = make_provider(
            name,
            base_url=eff_base,
            api_key=eff_key,
            timeout=agent.timeout,
            settings=agent.config.provider_settings(name),
            model_overrides=agent.config.models_for(name),
            config=agent.config,
        )
    except ProviderError as exc:
        ui.print_error(str(exc))
        return False

    entered_key = False
    if provider.requires_api_key and not provider.api_key:
        key_hint = provider.env_key or f"api_key in [providers.{name}]"
        if sys.stdin.isatty():
            try:
                if editor_available():
                    entered = (
                        prompt_text(
                            ui,
                            "connect",
                            f"API key for {provider.label}",
                            mask=True,
                            required=True,
                            hint=f"paste the key here (or set {key_hint})",
                        )
                        or ""
                    )
                else:
                    entered = getpass.getpass(
                        f"{provider.label} API key (blank to cancel): "
                    ).strip()
            except (EOFError, KeyboardInterrupt):
                ui.console.print()
                ui.print_error("connection cancelled")
                return False
            if not entered:
                ui.print_error(
                    f"an API key is required for {provider.label} — set {key_hint} or pass --api-key"
                )
                return False
            provider.api_key = entered
            eff_key = entered
            entered_key = True
        else:
            ui.print_error(
                f"no API key for {provider.label} — set {key_hint} or pass --api-key"
            )
            return False

    previous_model = (
        agent.model
        if agent.provider is not None and agent.provider.name == name
        else ""
    )
    candidate = (model or "").strip() or previous_model
    if not candidate and provider.env_model:
        candidate = (os.environ.get(provider.env_model) or "").strip()

    models: list[ModelInfo] = []
    if provider.supports_pull:
        try:
            models = provider.list_models()
        except ProviderError as exc:
            ui.print_error(f"cannot connect to {provider.label} at {provider.base_url}: {exc}")
            return False
        names = [m.name for m in models]
        if candidate:
            match = resolve_model(candidate, models)
            if match is None:
                ui.print_error(
                    f"model {candidate!r} is not installed on {provider.base_url}"
                )
                if names:
                    ui.console.print(
                        Text.assemble(("installed models: ", MUTED), (", ".join(names), ""))
                    )
                ui.console.print(
                    Text.assemble(
                        ("pull it first:    ", MUTED),
                        ("/pull " + candidate, f"bold {ACCENT}"),
                    )
                )
                return False
            candidate = match.name
        elif len(names) == 1:
            candidate = names[0]
        # Several installed with no choice: stay connected, pick one via /model.
    else:
        try:
            models = provider.list_models()
        except ProviderError as exc:
            if not candidate:
                ui.print_error(str(exc))
                return False
            models = []
        names = [m.name for m in models]
        if candidate:
            match = resolve_model(candidate, models)
            if match is not None:
                candidate = match.name
        elif len(names) == 1:
            candidate = names[0]

    agent.set_provider(provider)
    agent.models_cache = models or None
    agent.provider_configs[name] = {"base_url": eff_base, "api_key": eff_key or None}
    if entered_key and eff_key:
        try:
            auth_store.update(name, api_key=eff_key)
        except OSError:
            pass

    if candidate:
        entry = next((m for m in models if m.name == candidate), None)
        agent.set_model(candidate, entry)
        if entry is None or provider.supports_pull:
            agent._refresh_model_info()
        if not quiet:
            info = agent.model_info
            bits: list[str] = []
            if info is not None and info.meta_line():
                bits.append(info.meta_line())
            if info is not None and info.context_length:
                bits.append(f"{short_count(info.context_length)} ctx")
            suffix = f" · model: {candidate}" + (
                f" ({' · '.join(bits)})" if bits else ""
            )
            ui.ok(f"connected: {provider.label} · {provider.base_url}{suffix}")
        return True

    agent.model = ""
    agent.model_info = None
    if not quiet:
        ui.ok(f"connected: {provider.label} · {provider.base_url}")
        if not models:
            if provider.supports_pull:
                ui.warn("no models installed — pull one with /pull <name>")
            else:
                ui.warn("no models listed — choose one with /model <name>")
        else:
            ui.warn("no model selected — choose one with /model <name>")
            print_model_table(ui, models, provider=name)
    return True


def _provider_entries(agent: Agent, creds: AuthStore) -> list[MenuEntry]:
    entries: list[MenuEntry] = []
    for name in provider_names(agent.config):
        spec = provider_spec(name, agent.config)
        if spec is None:
            continue
        cred = creds.get(name)
        bits: list[str] = []
        if agent.provider is not None and agent.provider.name == name:
            bits.append("connected")
        if cred is not None and cred.api_key:
            bits.append(f"key {cred.masked_key()}")
        endpoint = (
            (cred.base_url if cred is not None else "")
            or agent.config.base_url(name)
            or spec.resolve_base()
            or spec.default_base
        )
        if endpoint:
            bits.append(endpoint)
        if spec.local:
            bits.append("local")
        elif spec.requires_api_key and not (
            (cred is not None and cred.api_key)
            or agent.config.api_key(name)
            or spec.resolve_api_key()
        ):
            bits.append("api key needed")
        entries.append(
            MenuEntry(label=spec.label, description=" · ".join(bits), value=name)
        )
    return entries


def _model_entries(agent: Agent, current: str = "") -> list[MenuEntry]:
    entries: list[MenuEntry] = []
    active = current or agent.model
    for model in agent.models_cache or []:
        bits: list[str] = []
        if active and model.name == active:
            bits.append("current")
        if model.alias:
            bits.append(f"alias {model.alias}")
        meta = model.meta_line()
        if meta:
            bits.append(meta)
        if model.context_length:
            bits.append(f"{short_count(model.context_length)} ctx")
        if model.capabilities:
            bits.append(", ".join(model.capabilities))
        if model.description:
            bits.append(model.description)
        entries.append(
            MenuEntry(
                label=model.label or model.name,
                description=" · ".join(bits),
                value=model.name,
            )
        )
    return entries


def _interactive_model(agent: Agent) -> None:
    ui = agent.ui
    if agent.provider is None:
        ui.print_error("not connected — use /connect <provider> first")
        return
    try:
        models = agent.refresh_models()
    except ProviderError as exc:
        models = agent.models_cache or []
        if not models:
            ui.print_error(str(exc))
            return
        ui.warn(f"could not refresh models: {exc}")
    if not models:
        ui.note("no models available — use /model or /pull <name>")
        return
    entries = _model_entries(agent, agent.model)
    picked = select_item(
        ui,
        f"model · select model for {agent.provider.label}",
        entries,
        initial=agent.model or None,
    )
    if picked is None:
        return
    _set_model_for_provider(agent, agent.provider.name, picked)


def _interactive_connect(agent: Agent) -> None:
    ui = agent.ui
    creds = AuthStore()

    def entries() -> list[MenuEntry]:
        return _provider_entries(agent, creds)

    def delete_credential(entry: MenuEntry) -> str | None:
        if creds.get(entry.value) is None:
            return None
        creds.delete(entry.value)
        return f"Deleted saved credential for {entry.label}"

    provider_name = select_item(
        ui,
        "connect · select provider",
        entries(),
        on_delete=delete_credential,
        reload=entries,
    )
    if provider_name is None:
        return
    spec = provider_spec(provider_name, agent.config)
    if spec is None:
        ui.print_error(f"unknown provider {provider_name!r}")
        return

    cred = creds.get(provider_name)
    session_cfg = agent.provider_configs.get(provider_name, {})
    default_base = (
        (session_cfg.get("base_url") if isinstance(session_cfg, dict) else None)
        or (cred.base_url if cred is not None else "")
        or agent.config.base_url(provider_name)
        or spec.resolve_base()
        or spec.default_base
        or ""
    )
    chosen_base = default_base
    if provider_name == "custom" or not default_base:
        entered_base = prompt_text(
            ui,
            "connect",
            f"Base URL for {spec.label}",
            value=default_base,
            required=not bool(default_base),
            hint="e.g. http://127.0.0.1:8000/v1 or https://api.example.com/v1",
            validate=lambda value: (
                None
                if not value or value.startswith(("http://", "https://"))
                else "URL should start with http:// or https://"
            ),
        )
        if entered_base is None:
            return
        chosen_base = entered_base.strip() or default_base

    saved_key = cred.api_key if cred is not None else ""
    config_key = agent.config.api_key(provider_name) or ""
    env_key = spec.resolve_api_key() or ""
    ask_key = (
        spec.requires_api_key
        or provider_name == "custom"
        or bool(saved_key)
        or bool(session_cfg.get("api_key") if isinstance(session_cfg, dict) else "")
    )
    used_key: str | None = None
    entered_key = False
    if ask_key:
        hint_bits: list[str] = []
        if saved_key:
            hint_bits.append(
                f"saved key {cred.masked_key()} — Enter keeps it, paste to replace"
            )
        elif config_key:
            hint_bits.append("config key will be used if left blank")
        elif env_key:
            hint_bits.append("environment key will be used if left blank")
        elif spec.requires_api_key:
            hint_bits.append("paste your API key to store it locally")
        else:
            hint_bits.append("optional — Enter skips")
        entered = prompt_text(
            ui,
            f"connect · {spec.label}",
            "API key",
            mask=True,
            required=spec.requires_api_key
            and not bool(saved_key)
            and not bool(config_key)
            and not bool(env_key),
            hint=" · ".join(hint_bits),
        )
        if entered is None:
            return
        if entered:
            used_key = entered
            entered_key = True
        elif saved_key:
            used_key = saved_key
        elif session_cfg.get("api_key"):
            used_key = str(session_cfg.get("api_key"))
    elif saved_key:
        used_key = saved_key

    connected = connect_agent(
        agent,
        provider_name,
        base_url=chosen_base or None,
        api_key=used_key,
        quiet=False,
    )
    if not connected:
        return

    try:
        saved_base = cred.base_url if cred is not None else ""
        if entered_key and used_key:
            creds.update(
                provider_name,
                api_key=used_key,
                base_url=(
                    chosen_base
                    if chosen_base and chosen_base != saved_base
                    else None
                ),
            )
            updated = creds.get(provider_name)
            ui.note(
                f"saved credential: {spec.label} "
                f"({updated.masked_key() if updated is not None else 'saved'})"
            )
        elif chosen_base and chosen_base != saved_base and (
            provider_name == "custom" or chosen_base != default_base
        ):
            creds.update(provider_name, base_url=chosen_base)
    except OSError as exc:
        ui.warn(f"could not save credential: {exc}")

    if agent.provider is not None and agent.models_cache:
        model_entries = _model_entries(agent, agent.model)
        picked = select_item(
            ui,
            f"connect · choose model for {spec.label}",
            model_entries,
            initial=agent.model or None,
        )
        if picked is not None:
            _set_model_for_provider(agent, provider_name, picked)


def cmd_connect(agent: Agent, arg: str) -> None:
    ui = agent.ui
    text = arg.strip()
    if not text:
        if ui.live_enabled and editor_available():
            _interactive_connect(agent)
            return
        usage_grid = Table.grid(padding=(0, 2))
        usage_grid.add_column(style=MUTED, no_wrap=True)
        usage_grid.add_column()
        usage_grid.add_row(
            "usage", Text("/connect <provider> [model] [--base-url URL]", style=MUTED)
        )
        usage_grid.add_row("aliases", Text("/login", style=MUTED))
        usage_grid.add_row(
            "examples",
            Text(
                "/connect ollama  ·  /connect openai gpt-4o  ·  "
                "/connect anthropic claude-sonnet-4-5  ·  "
                "/connect custom my-model --base-url http://127.0.0.1:8000/v1",
                style=MUTED,
            ),
        )
        cfg_path = str(agent.config.path) if agent.config.path else "~/.run/config"
        usage_grid.add_row(
            "api keys",
            Text(
                f"read from <PROVIDER>_API_KEY (e.g. OPENAI_API_KEY), {cfg_path}, "
                "or entered when prompted; /logout drops the session key",
                style=MUTED,
            ),
        )
        usage_grid.add_row(
            "config",
            Text(
                f"{cfg_path} — provider endpoints, keys, default model, custom "
                "[providers.<name>] and [[models]]",
                style=MUTED,
            ),
        )
        ui.console.print(
            Panel(
                Group(_providers_overview(agent), Text(""), usage_grid),
                box=box.ROUNDED,
                border_style=GUTTER,
                title=f"[bold {ACCENT}]connect[/]",
                title_align="left",
                padding=(0, 2),
            )
        )
        return

    try:
        tokens = shlex.split(text)
    except ValueError as exc:
        ui.print_error(f"could not parse arguments: {exc}")
        return
    positional: list[str] = []
    base_url: str | None = None
    index = 0
    while index < len(tokens):
        token = tokens[index]
        if token in ("--base-url", "--host"):
            if index + 1 >= len(tokens):
                ui.print_error("--base-url needs a URL")
                return
            base_url = tokens[index + 1]
            index += 2
            continue
        if token.startswith("--base-url="):
            base_url = token.split("=", 1)[1]
            index += 1
            continue
        if token == "--api-key" or token.startswith("--api-key="):
            ui.print_error(
                "API keys are read from the environment or prompted on connect — do not type them in chat"
            )
            return
        if token.startswith("--"):
            ui.print_error(f"unknown option {token!r}")
            return
        positional.append(token)
        index += 1
    if not positional or len(positional) > 2:
        ui.print_error("usage: /connect <provider> [model] [--base-url URL]")
        return
    provider_name = positional[0]
    model = positional[1] if len(positional) > 1 else ""
    connect_agent(agent, provider_name, model, base_url=base_url)


def _disconnect_current(agent: Agent) -> None:
    ui = agent.ui
    if agent.provider is None:
        ui.note("not connected")
        return
    label = agent.provider.label
    endpoint = agent.provider.base_url
    agent.disconnect()
    ui.ok(f"logged out of {label} ({endpoint})")


def _interactive_logout(agent: Agent) -> None:
    ui = agent.ui
    creds = AuthStore()

    def entries() -> list[MenuEntry]:
        out: list[MenuEntry] = []
        if agent.provider is not None:
            bits = ["connected", agent.provider.base_url]
            if agent.model:
                bits.append(f"model {agent.model}")
            out.append(
                MenuEntry(
                    label=f"Disconnect {agent.provider.label}",
                    description=" · ".join(bits),
                    value="__current__",
                )
            )
        for cred in creds.list():
            spec = provider_spec(cred.provider, agent.config)
            label = spec.label if spec is not None else cred.provider
            bits = [cred.provider]
            if cred.api_key:
                bits.append(f"key {cred.masked_key()}")
            base = (
                cred.base_url
                or (spec.resolve_base() if spec is not None else "")
                or (spec.default_base if spec is not None else "")
            )
            if base:
                bits.append(base)
            if agent.provider is not None and agent.provider.name == cred.provider:
                bits.insert(0, "connected")
            out.append(
                MenuEntry(
                    label=label,
                    description=" · ".join(bits),
                    value=f"cred:{cred.provider}",
                )
            )
        return out

    def delete_entry(entry: MenuEntry) -> str | None:
        if entry.value == "__current__":
            if agent.provider is None:
                return None
            provider_name = agent.provider.name
            label = agent.provider.label
        else:
            provider_name = entry.value.split(":", 1)[1]
            spec = provider_spec(provider_name, agent.config)
            label = spec.label if spec is not None else provider_name
        if not creds.delete(provider_name):
            return None
        if agent.provider is not None and agent.provider.name == provider_name:
            endpoint = agent.provider.base_url
            agent.disconnect()
            return (
                f"Deleted saved key for {label} and logged out of {label} ({endpoint})"
            )
        return f"Deleted saved credential for {label}"

    if not entries():
        ui.note("no active connection or saved credentials — use /connect")
        return
    chosen = select_item(
        ui,
        "logout · select connection or saved credential",
        entries(),
        on_delete=delete_entry,
        reload=entries,
    )
    if chosen is None:
        return
    if chosen == "__current__":
        _disconnect_current(agent)
        return
    provider_name = chosen.split(":", 1)[1]
    if agent.provider is not None and agent.provider.name == provider_name:
        _disconnect_current(agent)
        ui.note("saved credential kept — Ctrl+D twice in /logout to delete it")
        return
    spec = provider_spec(provider_name, agent.config)
    label = spec.label if spec is not None else provider_name
    ui.note(
        f"not connected to {label} — Ctrl+D twice on it to delete the saved credential"
    )


def cmd_logout(agent: Agent, _arg: str) -> None:
    ui = agent.ui
    if ui.live_enabled and editor_available():
        _interactive_logout(agent)
        return
    _disconnect_current(agent)


def _set_model_for_provider(agent: Agent, provider_name: str, name: str) -> bool:
    """Switch the agent's model, validating against installed models for Ollama."""
    ui = agent.ui
    if agent.provider is None:
        ui.print_error("not connected — use /connect <provider> [model] first")
        return False
    if agent.provider.supports_pull or provider_name == "ollama":
        try:
            models = agent.refresh_models()
        except ProviderError as exc:
            ui.print_error(str(exc))
            return False
        names = [model.name for model in models]
        match = resolve_model(name, models)
        if match is None:
            ui.print_error(f"model {name!r} is not installed on {agent.provider.base_url}")
            if names:
                ui.console.print(
                    Text.assemble(("installed models: ", MUTED), (", ".join(names), ""))
                )
            ui.console.print(
                Text.assemble(
                    ("pull it first:    ", MUTED), ("/pull " + name, f"bold {ACCENT}")
                )
            )
            return False
        agent.set_model(match.name, match)
        if match.context_length is None:
            agent._refresh_model_info()
        meta = agent.model_info.meta_line() if agent.model_info else ""
        ui.ok(f"model: {agent.model}" + (f" ({meta})" if meta else ""))
        return True
    match = resolve_model(name, agent.models_cache or [])
    agent.set_model(match.name if match is not None else name, match)
    info = agent.model_info
    bits = ""
    if info is not None:
        bits = info.meta_line()
        if info.context_length:
            bits += (" · " if bits else "") + f"{short_count(info.context_length)} ctx"
        if info.capabilities:
            bits += (" · " if bits else "") + ", ".join(info.capabilities)
    ui.ok(f"model: {agent.model}" + (f" ({bits})" if bits else ""))
    return True


def cmd_model(agent: Agent, arg: str) -> None:
    ui = agent.ui
    name = arg.strip()
    if not name:
        if ui.live_enabled and editor_available():
            _interactive_model(agent)
            return
        if agent.provider is None:
            ui.console.print(
                Text.assemble(
                    ("model: ", MUTED),
                    ("(none)", MUTED),
                    ("  ·  not connected — use /connect <provider>", MUTED),
                )
            )
            return
        ui.console.print(
            Text.assemble(("model: ", MUTED), (agent.model or "(none)", f"bold {ACCENT}"))
        )
        return
    if agent.provider is None:
        ui.print_error("not connected — use /connect <provider> [model] first")
        return
    _set_model_for_provider(agent, agent.provider.name, name)


def cmd_provider(agent: Agent, arg: str) -> None:
    ui = agent.ui
    text = arg.strip()
    if not text:
        if ui.live_enabled and editor_available():
            _interactive_connect(agent)
            return
        grid = Table.grid(padding=(0, 2))
        grid.add_column(style=MUTED, no_wrap=True)
        grid.add_column()
        if agent.provider is None:
            grid.add_row("provider", Text("not connected", style=MUTED))
            grid.add_row("model", Text("(none)", style=MUTED))
        else:
            grid.add_row(
                "provider",
                Text(
                    f"{agent.provider.label} ({agent.provider.name})",
                    style=f"bold {ACCENT}",
                ),
            )
            grid.add_row("endpoint", agent.provider.base_url)
            grid.add_row(
                "model",
                Text(
                    agent.model or "(none)",
                    style=f"bold {ACCENT}" if agent.model else MUTED,
                ),
            )
        grid.add_row(
            "switch",
            Text("/provider <name> [model]  ·  /connect  ·  /logout", style=MUTED),
        )
        ui.console.print(
            Panel(
                Group(grid, Text(""), _providers_overview(agent)),
                box=box.ROUNDED,
                border_style=GUTTER,
                title=f"[bold {ACCENT}]provider[/]",
                title_align="left",
                padding=(1, 2),
            )
        )
        return
    cmd_connect(agent, text)


def cmd_tools(agent: Agent, _arg: str) -> None:
    ui = agent.ui
    table = Table(
        box=box.SIMPLE_HEAD,
        show_edge=False,
        padding=(0, 2),
        header_style=f"bold {MUTED}",
    )
    table.add_column("tool", no_wrap=True)
    table.add_column("approval", no_wrap=True)
    table.add_column("description", overflow="fold")
    state_styles = {
        "auto": GREEN,
        "ask": YELLOW,
        "blocked": RED,
        "disabled": MUTED,
    }
    for name, description, state in agent.tools_status():
        table.add_row(
            Text(name, style=f"bold {CYAN}"),
            Text(state, style=f"bold {state_styles.get(state, MUTED)}"),
            Text(description, style=MUTED),
        )
    note_bits = [
        f"mode: {agent.mode_label()}",
        f"workspace: {agent.workspace}",
    ]
    if not agent.tools_enabled:
        note_bits.append("tools disabled by --no-tools")
    elif agent.model_info is not None and not agent.model_info.supports_tools:
        note_bits.append(f"{agent.model} does not advertise tool support")
    ui.console.print(
        Panel(
            Group(table, Text(""), Text("  ·  ".join(note_bits), style=MUTED)),
            box=box.ROUNDED,
            border_style=GUTTER,
            title=f"[bold {ACCENT}]tools[/]",
            title_align="left",
            padding=(0, 1),
        )
    )


_MODE_DESCRIPTIONS: list[tuple[str, str]] = [
    ("ask", "confirm file edits and commands; read-only tools run automatically"),
    ("auto", "run every tool without confirmation (yolo)"),
    ("read-only", "deny all file edits and commands"),
]


def _mode_entries(agent: Agent) -> list[MenuEntry]:
    entries: list[MenuEntry] = []
    for key, description in _MODE_DESCRIPTIONS:
        bits = [key, description]
        if key == agent.mode:
            bits.append("current")
        entries.append(MenuEntry(label=key, description=" · ".join(bits), value=key))
    return entries


def _interactive_mode(agent: Agent) -> None:
    ui = agent.ui
    picked = select_item(
        ui,
        "mode · approval mode",
        _mode_entries(agent),
        initial=agent.mode,
    )
    if picked is None:
        return
    if agent.set_mode(picked):
        ui.ok(f"mode: {agent.mode_label()}")


def cmd_mode(agent: Agent, arg: str) -> None:
    ui = agent.ui
    text = arg.strip().lower()
    if not text:
        if ui.live_enabled and editor_available():
            _interactive_mode(agent)
            return
        ui.console.print(
            Text.assemble(("mode: ", MUTED), (agent.mode_label(), f"bold {ACCENT}"))
        )
        return
    if text in ("yolo", "y"):
        text = "auto"
    if not agent.set_mode(text):
        ui.print_error("usage: /mode [ask|auto|read-only]")
        return
    ui.ok(f"mode: {agent.mode_label()}")


def cmd_system(agent: Agent, arg: str) -> None:
    ui = agent.ui
    if arg == "":
        ui.console.print(
            Panel(
                Text(agent.system_prompt()),
                box=box.ROUNDED,
                border_style=GUTTER,
                title=f"[bold {ACCENT}]system prompt[/]",
                title_align="left",
                padding=(0, 2),
            )
        )
        return
    new_prompt = arg.strip()
    if new_prompt.lower() == "clear":
        agent.extra_system = ""
        ui.ok("extra instructions cleared (base coding prompt kept)")
        return
    agent.extra_system = new_prompt
    ui.ok("extra instructions set (applies to the whole conversation, including earlier turns)")


def _theme_entries() -> list[MenuEntry]:
    from .theme import ACTIVE_THEME, THEMES

    entries: list[MenuEntry] = []
    for name, theme in THEMES.items():
        bits = [name, theme.description]
        if name == ACTIVE_THEME.name:
            bits.append("current")
        entries.append(
            MenuEntry(
                label=theme.label,
                description=" · ".join(bits),
                value=name,
            )
        )
    return entries


def _print_theme_table(agent: Agent) -> None:
    from .theme import ACTIVE_THEME, THEMES

    ui = agent.ui
    table = Table(
        box=box.SIMPLE_HEAD,
        show_edge=False,
        padding=(0, 2),
        header_style=f"bold {MUTED}",
    )
    table.add_column("", width=1)
    table.add_column("name", no_wrap=True)
    table.add_column("palette", no_wrap=True)
    table.add_column("description", overflow="fold")
    table.add_column("editor", style=MUTED, no_wrap=True)
    for name, theme in THEMES.items():
        active = name == ACTIVE_THEME.name
        marker = Text("●", style=f"bold {theme.accent}") if active else Text(" ")
        swatches = Text()
        for index, color in enumerate(
            (theme.accent, theme.violet, theme.cyan, theme.green, theme.yellow, theme.red)
        ):
            if index:
                swatches.append(" ")
            swatches.append("●", style=color)
        table.add_row(
            marker,
            Text(name, style=f"bold {theme.accent}" if active else TEXT),
            swatches,
            Text(theme.description, style=TEXT if active else MUTED),
            Text(theme.code_theme, style=MUTED),
        )
    hint = Text(
        "switch in /settings → Theme  ·  saved to "
        + str(preference_path())
        + "  ·  override with CUSTOMHARNESS_THEME or --theme",
        style=MUTED,
    )
    ui.console.print(
        Panel(
            Group(table, Text(""), hint),
            box=box.ROUNDED,
            border_style=GUTTER,
            title=f"[bold {ACCENT}]themes[/]",
            title_align="left",
            padding=(0, 1),
        )
    )


def _apply_theme_choice(agent: Agent, name: str, *, announce: bool = True) -> bool:
    from .theme import ACTIVE_THEME, normalize_name

    ui = agent.ui
    if normalize_name(name) == ACTIVE_THEME.name:
        if announce:
            ui.note(f"theme: {ACTIVE_THEME.name} · {ACTIVE_THEME.label}")
        return True
    try:
        theme = ui.set_theme(name)
    except ValueError as exc:
        ui.print_error(str(exc))
        return False
    save_theme_preference(theme.name)
    if announce:
        ui.ok(f"theme: {theme.name} · {theme.label}")
    return True


_THINK_OPTIONS: list[tuple[str, str]] = [
    ("auto", "follow the model default"),
    ("on", "always request and display reasoning"),
    ("off", "never request reasoning"),
]


def _think_entries(agent: Agent) -> list[MenuEntry]:
    current = think_short(agent.think)
    entries: list[MenuEntry] = []
    for key, description in _THINK_OPTIONS:
        bits = [key, description]
        if key == current:
            bits.append("current")
        entries.append(MenuEntry(label=key, description=" · ".join(bits), value=key))
    return entries


def _think_value(think: bool | None) -> str:
    return think_short(think)


def _think_from_value(value: str) -> bool | None:
    return {"auto": None, "on": True, "off": False}.get(value, None)


def _interactive_think(agent: Agent) -> None:
    ui = agent.ui
    picked = select_item(
        ui,
        "thinking · choose mode",
        _think_entries(agent),
        initial=_think_value(agent.think),
    )
    if picked is None:
        return
    agent.think = _think_from_value(picked)
    ui.ok(f"thinking: {think_label(agent.think)}")


def _settings_entries(agent: Agent) -> list[MenuEntry]:
    from .theme import ACTIVE_THEME

    provider_text = "not connected"
    if agent.provider is not None:
        provider_text = agent.provider.label
        if agent.model:
            provider_text += f" · {agent.model}"
    return [
        MenuEntry(
            label="Theme",
            description=f"{ACTIVE_THEME.name} · {ACTIVE_THEME.label}",
            value="theme",
        ),
        MenuEntry(
            label="Approval mode",
            description=agent.mode_label(),
            value="mode",
        ),
        MenuEntry(
            label="Thinking",
            description=think_label(agent.think),
            value="think",
        ),
        MenuEntry(
            label="Model",
            description=agent.model or "(none)",
            value="model",
        ),
        MenuEntry(
            label="Connection",
            description=provider_text,
            value="connect",
        ),
    ]


def _print_settings_summary(agent: Agent) -> None:
    from .theme import ACTIVE_THEME

    ui = agent.ui
    rows = [
        ("theme", f"{ACTIVE_THEME.name} · {ACTIVE_THEME.label}"),
        ("mode", agent.mode_label()),
        ("thinking", think_label(agent.think)),
        (
            "model",
            agent.model or "(none)",
        ),
    ]
    for key, value in rows:
        ui.console.print(
            Text.assemble(("  ", ""), (f"{key:<10}", MUTED), (value, TEXT))
        )


def _interactive_settings(agent: Agent, focus: str | None = None) -> None:
    ui = agent.ui
    if not ui.live_enabled or not editor_available():
        _print_settings_summary(agent)
        return
    pending: str | None = None
    with open_modal(ui) as session:
        if session is None:
            return
        view = focus or "root"
        while True:
            if view == "root":
                choice = select_item(
                    ui,
                    "settings",
                    _settings_entries(agent),
                    session=session,
                )
                if choice is None:
                    break
                if choice in ("theme", "mode", "think"):
                    view = choice
                    continue
                pending = choice
                break
            if view == "theme":
                from .theme import ACTIVE_THEME

                picked = select_item(
                    ui,
                    "settings · theme",
                    _theme_entries(),
                    initial=ACTIVE_THEME.name,
                    session=session,
                )
                if picked is not None:
                    _apply_theme_choice(agent, picked, announce=False)
                view = "root"
                continue
            if view == "mode":
                picked = select_item(
                    ui,
                    "settings · approval mode",
                    _mode_entries(agent),
                    initial=agent.mode,
                    session=session,
                )
                if picked is not None:
                    agent.set_mode(picked)
                view = "root"
                continue
            if view == "think":
                picked = select_item(
                    ui,
                    "settings · thinking",
                    _think_entries(agent),
                    initial=_think_value(agent.think),
                    session=session,
                )
                if picked is not None:
                    agent.think = _think_from_value(picked)
                view = "root"
                continue
            break
    if pending == "model":
        if agent.provider is None:
            _interactive_connect(agent)
        else:
            _interactive_model(agent)
    elif pending == "connect":
        _interactive_connect(agent)


def cmd_settings(agent: Agent, arg: str) -> None:
    ui = agent.ui
    text = arg.strip()
    if not text:
        if ui.live_enabled and editor_available():
            _interactive_settings(agent)
        else:
            _print_settings_summary(agent)
        return
    key, _, rest = text.partition(" ")
    key = key.lower()
    rest = rest.strip()
    if key == "theme":
        if not rest:
            if ui.live_enabled and editor_available():
                _interactive_settings(agent, focus="theme")
            else:
                _print_theme_table(agent)
            return
        if rest.lower() in ("list", "ls", "show"):
            _print_theme_table(agent)
            return
        _apply_theme_choice(agent, rest, announce=True)
        return
    if key == "mode":
        cmd_mode(agent, rest)
        return
    if key in ("think", "thinking"):
        cmd_think(agent, rest)
        return
    ui.print_error(
        "usage: /settings [theme [name|list] | mode [ask|auto|read-only] | think [auto|on|off]]"
    )


def cmd_theme(agent: Agent, arg: str) -> None:
    """Legacy /theme entry point; the UI now lives under /settings."""
    ui = agent.ui
    text = arg.strip()
    if not text:
        if ui.live_enabled and editor_available():
            _interactive_settings(agent, focus="theme")
        else:
            _print_theme_table(agent)
        return
    if text.lower() in ("list", "ls", "show"):
        _print_theme_table(agent)
        return
    _apply_theme_choice(agent, text, announce=True)


def _reset_landing_view(agent: Agent, *, clear_transcript: bool = True) -> bool:
    ui = agent.ui
    if not ui.console.is_terminal:
        return False
    ui.clear_screen()
    if clear_transcript:
        ui.transcript.clear()
    ui.landing_top_row = ui.print_landing_title(agent.landing_box_height())
    agent.landing_mode = True
    return True


def cmd_clear(agent: Agent, _arg: str) -> None:
    ui = agent.ui
    agent.clear()
    agent.last_reply_block = None
    if _reset_landing_view(agent, clear_transcript=True):
        return
    ui.ok("conversation cleared")


def cmd_undo(agent: Agent, _arg: str) -> None:
    removed = agent.undo()
    if removed:
        agent.ui.ok(f"removed {removed} message{'s' if removed != 1 else ''}")
    else:
        agent.ui.note("nothing to undo")


def cmd_retry(agent: Agent, _arg: str) -> None:
    if not agent.retry():
        agent.ui.note("nothing to retry — send a message first")


def cmd_options(agent: Agent, arg: str) -> None:
    ui = agent.ui
    text = arg.strip()
    if not text:
        if not agent.options:
            ui.note("generation options: defaults")
            return
        ui.console.print(Text("generation options", style=f"bold {MUTED}"))
        width = max(len(key) for key in agent.options)
        for key in sorted(agent.options):
            line = Text("  ")
            line.append(key.ljust(width), style=CYAN)
            line.append(" = ", style="dim")
            line.append(json.dumps(agent.options[key], ensure_ascii=False))
            ui.console.print(line)
        return
    if text.lower() in ("reset", "clear", "default"):
        agent.options.clear()
        ui.ok("generation options reset to defaults")
        return
    for token in text.split():
        if "=" not in token:
            ui.print_error(f"expected key=value, got {token!r}")
            continue
        key, _, raw = token.partition("=")
        key = key.strip()
        if not key:
            ui.print_error(f"expected key=value, got {token!r}")
            continue
        value = parse_option_value(raw)
        agent.options[key] = value
        line = Text("  ")
        line.append(key, style=CYAN)
        line.append(" = ", style="dim")
        line.append(json.dumps(value, ensure_ascii=False))
        ui.console.print(line)


def cmd_think(agent: Agent, arg: str) -> None:
    ui = agent.ui
    text = arg.strip().lower()
    if not text:
        if ui.live_enabled and editor_available():
            _interactive_think(agent)
            return
        ui.console.print(
            Text.assemble(("thinking: ", MUTED), (think_label(agent.think), ""))
        )
        return
    mapping: dict[str, bool | None] = {
        "auto": None,
        "on": True,
        "off": False,
        "true": True,
        "false": False,
        "1": True,
        "0": False,
    }
    if text not in mapping:
        ui.print_error("usage: /think [auto|on|off]")
        return
    agent.think = mapping[text]
    ui.ok(f"thinking: {think_label(agent.think)}")
    if (
        agent.think is True
        and agent.model_info is not None
        and agent.model_info.capabilities
        and "thinking" not in agent.model_info.capabilities
    ):
        ui.note(f"{agent.model} does not advertise the thinking capability")


def cmd_stats(agent: Agent, _arg: str) -> None:
    grid = Table.grid(padding=(0, 2))
    grid.add_column(style=MUTED, no_wrap=True)
    grid.add_column()
    if agent.provider is None:
        grid.add_row("provider", Text("not connected", style=MUTED))
        grid.add_row("endpoint", "—")
        grid.add_row("model", Text("(none)", style=MUTED))
    else:
        grid.add_row(
            "provider",
            Text(f"{agent.provider.label} ({agent.provider.name})", style=f"bold {ACCENT}"),
        )
        grid.add_row("endpoint", agent.provider.base_url)
        grid.add_row(
            "model",
            Text(
                agent.model or "(none)",
                style=f"bold {ACCENT}" if agent.model else MUTED,
            ),
        )
    grid.add_row("workspace", str(agent.workspace))
    grid.add_row("mode", agent.mode_label())
    users = sum(1 for m in agent.messages if m.get("role") == "user")
    assistants = sum(1 for m in agent.messages if m.get("role") == "assistant")
    tool_msgs = sum(1 for m in agent.messages if m.get("role") == "tool")
    grid.add_row("messages", f"{users} user, {assistants} assistant, {tool_msgs} tool")
    grid.add_row(
        "tools",
        f"{len(agent.tools.names())} available" if agent.tools_active() else "disabled",
    )
    grid.add_row(
        "system",
        "base coding prompt + extra instructions"
        if agent.extra_system.strip()
        else "base coding prompt",
    )
    grid.add_row("thinking", think_label(agent.think))
    options_text = (
        json.dumps(agent.options, ensure_ascii=False) if agent.options else "(defaults)"
    )
    grid.add_row("options", options_text)
    ctx_total = agent.context_window()
    if ctx_total:
        note = " (num_ctx)" if isinstance(agent.options.get("num_ctx"), int) else ""
        grid.add_row("window", f"{short_count(ctx_total)} tokens{note}")
    stats = agent.stats
    if not stats:
        grid.add_row("last reply", "(none yet)")
    elif "last_error" in stats:
        grid.add_row("last reply", Text(f"failed — {stats['last_error']}", style=RED))
    else:
        bits: list[str] = []
        if "prompt_tokens" in stats:
            bits.append(f"{stats['prompt_tokens']} prompt tokens")
        if "completion_tokens" in stats:
            bits.append(f"{stats['completion_tokens']} completion tokens")
        if "tokens_per_second" in stats:
            bits.append(f"{stats['tokens_per_second']} tok/s")
        if "total_seconds" in stats:
            bits.append(f"{stats['total_seconds']}s")
        if stats.get("interrupted"):
            bits.append("interrupted")
        grid.add_row("last reply", ", ".join(bits) if bits else "(no stats reported)")
        if ctx_total and "prompt_tokens" in stats and "completion_tokens" in stats:
            used = stats["prompt_tokens"] + stats["completion_tokens"]
            grid.add_row("context", agent.usage_bar(used, ctx_total))
    agent.ui.console.print(
        Panel(
            grid,
            box=box.ROUNDED,
            border_style=GUTTER,
            title=f"[bold {ACCENT}]session[/]",
            title_align="left",
            padding=(1, 2),
        )
    )


def _format_history_time(value: str) -> str:
    try:
        dt = datetime.fromisoformat(value)
    except (TypeError, ValueError):
        return (value or "")[:16]
    return dt.strftime("%Y-%m-%d %H:%M")


def _interactive_history(agent: Agent, store: Any) -> None:
    ui = agent.ui
    records_by_id: dict[str, Any] = {}

    def entries() -> list[MenuEntry]:
        nonlocal records_by_id
        records = store.list_sessions()
        records_by_id = {record.id: record for record in records}
        out: list[MenuEntry] = []
        for record in records:
            bits = [
                record.id,
                f"{record.message_count} msgs",
                _format_history_time(record.updated_at),
            ]
            if record.model:
                bits.append(record.model)
            if record.provider:
                bits.append(record.provider)
            if record.temporary:
                bits.append("tmp")
            if record.id == store.active_id:
                bits.insert(0, "current")
            out.append(
                MenuEntry(
                    label=record.title or "Untitled",
                    description=" · ".join(bits),
                    value=record.id,
                )
            )
        return out

    def delete_entry(entry: MenuEntry) -> str | None:
        record = records_by_id.get(entry.value)
        title = record.title if record is not None else entry.label
        try:
            store.delete(entry.value)
        except (ValueError, OSError) as exc:
            return f"Could not delete session: {exc}"
        return f"Deleted session {entry.value} — {title}"

    if not store.list_sessions():
        ui.note(
            "no saved conversations yet — send a message to start one, "
            "or use /history tmp (or /tmp) for an ephemeral chat"
        )
        return
    chosen = select_item(
        ui,
        "history · select a session",
        entries(),
        on_delete=delete_entry,
        reload=entries,
    )
    if chosen is None:
        return
    try:
        record, note = store.load_into(agent, chosen)
    except (ValueError, OSError, json.JSONDecodeError) as exc:
        ui.print_error(str(exc))
        return
    agent.last_reply_block = None
    ui.ok(
        f"loaded {record.id} — {len(agent.messages)} messages"
        f" from {record.path}{note}"
    )
    agent.print_transcript()


def cmd_history(agent: Agent, arg: str) -> None:
    ui = agent.ui
    store = agent.get_history_store()
    text = arg.strip()
    lower = text.lower()
    if not text and ui.live_enabled and editor_available():
        _interactive_history(agent, store)
        return
    if not text or lower in ("list", "ls"):
        records = store.list_sessions()
        mode = (
            f"tmp · {store.temp_root} (cleared on exit)"
            if store.temporary
            else f"saved · {store.root}"
        )
        header = Text()
        header.append("history  ", style=f"bold {ACCENT}")
        header.append(mode, style=YELLOW if store.temporary else MUTED)
        ui.console.print(header)
        if store.active_id:
            current = Text.assemble(
                ("current  ", MUTED),
                (store.active_id, f"bold {ACCENT}"),
                (f"  ·  {_format_history_time(store.created_at or '')}", MUTED),
            )
            ui.console.print(current)
        if not records:
            ui.note(
                "no saved conversations yet — send a message to start one, "
                "or use /history tmp (or /tmp) for an ephemeral chat"
            )
            ui.console.print(
                Text(
                    "/history tmp · /history saved · /history load <id|#> · "
                    "/history delete <id|#> · /history save [title]",
                    style=MUTED,
                )
            )
            return
        table = Table(
            box=box.SIMPLE_HEAD,
            show_edge=False,
            expand=True,
            padding=(0, 1),
            header_style=f"bold {MUTED}",
        )
        table.add_column("", width=1)
        table.add_column("#", justify="right", style=MUTED, no_wrap=True)
        table.add_column("id", no_wrap=True)
        table.add_column("updated", no_wrap=True)
        table.add_column("msgs", justify="right", no_wrap=True)
        table.add_column("title", ratio=1, no_wrap=True, overflow="ellipsis")
        table.add_column("model", no_wrap=True, overflow="ellipsis", max_width=18)
        shown = records[:20]
        for index, record in enumerate(shown, start=1):
            marker = "●" if record.id == store.active_id else (
                "◇" if record.temporary else " "
            )
            id_text = record.id + (" [tmp]" if record.temporary else "")
            table.add_row(
                Text(marker, style=f"bold {ACCENT if record.id == store.active_id else MUTED}"),
                str(index),
                Text(id_text, style=f"bold {ACCENT}" if record.id == store.active_id else ""),
                Text(_format_history_time(record.updated_at), style=MUTED),
                str(record.message_count),
                Text(record.title or "Untitled"),
                Text(record.model or "—", style=MUTED),
            )
        lines: list[Any] = [table]
        if len(records) > len(shown):
            lines.append(Text(f"… {len(records) - len(shown)} more session(s)", style=MUTED))
        lines.append(Text(""))
        lines.append(
            Text(
                "/history load <id|#>  ·  /history tmp  ·  /history saved  ·  "
                "/history delete <id|#>  ·  /history save [title]",
                style=MUTED,
            )
        )
        ui.console.print(
            Panel(
                Group(*lines),
                box=box.ROUNDED,
                border_style=GUTTER,
                title=f"[bold {ACCENT}]history[/]",
                title_align="left",
                padding=(0, 1),
            )
        )
        return

    parts = text.split(maxsplit=1)
    action = parts[0].lower()
    rest = parts[1].strip() if len(parts) > 1 else ""

    if action in ("tmp", "/tmp") or (
        action == "mode" and rest.lower() in ("tmp", "/tmp")
    ):
        store.set_temporary(True)
        ui.ok(f"tmp session enabled · {store.temp_root}")
        return

    if action in (
        "saved",
        "save-to-disk",
        "persist",
        "persistent",
        "permanent",
        "on",
        "notmp",
        "/notmp",
    ) or (
        action == "mode"
        and rest.lower()
        in ("saved", "persist", "persistent", "permanent", "on", "notmp", "/notmp")
    ):
        was_temporary = store.temporary
        store.set_temporary(False)
        if agent.messages:
            agent.autosave_history()
        if action in ("notmp", "/notmp"):
            if was_temporary and store.active_path is not None:
                ui.ok(
                    f"tmp mode disabled — saved session {store.active_id} "
                    f"to {store.active_path}"
                )
            else:
                ui.ok(f"tmp mode disabled — future sessions are saved under {store.root}")
        elif was_temporary and store.active_path is not None:
            ui.ok(f"saved session {store.active_id} to {store.active_path}")
        else:
            ui.ok(f"sessions are saved under {store.root}")
        return

    if action == "save":
        if not agent.messages:
            ui.note("nothing to save yet — send a message first")
            return
        try:
            path = store.save_snapshot(agent, title=rest or None)
        except OSError as exc:
            ui.print_error(f"could not save session: {exc}")
            return
        if path is None:
            ui.note("nothing to save yet — send a message first")
            return
        ui.ok(f"saved session {store.active_id} to {path}")
        return

    if action in ("load", "open"):
        if not rest:
            ui.print_error("usage: /history load <id|number>")
            return
        try:
            record, note = store.load_into(agent, rest)
        except (ValueError, OSError, json.JSONDecodeError) as exc:
            ui.print_error(str(exc))
            return
        agent.last_reply_block = None
        ui.ok(
            f"loaded {record.id} — {len(agent.messages)} messages"
            f" from {record.path}{note}"
        )
        agent.print_transcript()
        return

    if action in ("show", "view", "print", "cat"):
        if not rest:
            ui.print_error("usage: /history show <id|number>")
            return
        try:
            record, payload = store.read_payload(rest)
        except (ValueError, OSError, json.JSONDecodeError) as exc:
            ui.print_error(str(exc))
            return
        messages = payload.get("messages")
        if not isinstance(messages, list):
            ui.print_error(f"session {record.id} has no messages list")
            return
        shown = agent.print_transcript(
            messages,
            title=f"history · {record.id}",
            note=record.title,
            model=record.model or "",
            provider=record.provider or "",
        )
        if not shown:
            ui.note(f"session {record.id} has no user/assistant text to show")
        return

    if action in ("delete", "rm", "remove"):
        if not rest:
            ui.print_error("usage: /history delete <id|number>")
            return
        try:
            record = store.delete(rest)
        except (ValueError, OSError) as exc:
            ui.print_error(str(exc))
            return
        ui.ok(f"deleted {record.id} — {record.title}")
        return

    if action == "new":
        agent.clear()
        agent.last_reply_block = None
        ui.ok("started a new session")
        return

    if action in ("current", "status"):
        ui.console.print(
            Text.assemble(
                ("session  ", MUTED),
                (store.active_id or "(new)", f"bold {ACCENT}"),
            )
        )
        ui.console.print(Text.assemble(("mode     ", MUTED), ("tmp" if store.temporary else "saved", YELLOW if store.temporary else "")))
        ui.console.print(Text.assemble(("folder   ", MUTED), str(store.active_root)))
        return

    ui.print_error(
        "usage: /history [list|show <id|#>|tmp|notmp|saved|load <id|#>|delete <id|#>|save [title]|new|current]"
    )


def cmd_tmp(agent: Agent, _arg: str) -> None:
    cmd_history(agent, "tmp")


def cmd_notmp(agent: Agent, _arg: str) -> None:
    cmd_history(agent, "notmp")


_UPDATE_SPINNER = "⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏"


def _update_change_bits(result: Any) -> tuple[list[str], str]:
    bits: list[str] = []
    if result.updated:
        bits.append(f"{len(result.updated)} updated")
    if result.added:
        bits.append(f"{len(result.added)} added")
    if result.removed:
        bits.append(f"{len(result.removed)} removed")
    names = result.updated + result.added + result.removed
    preview = ""
    if names:
        preview = ", ".join(names[:6])
        if len(names) > 6:
            preview += f", … +{len(names) - 6} more"
    return bits, preview


def _run_update_modal(agent: Agent, target: str | None) -> str | None:
    """Interactive hover-window update flow; returns 'restart' or None."""
    ui = agent.ui
    source = repo_url()
    branch = branch_name()
    state: dict[str, Any] = {
        "phase": "checking",
        "plan": None,
        "result": None,
        "error": None,
    }

    def check_worker() -> None:
        try:
            plan = prepare_update(target=target)
            state["plan"] = plan
            state["result"] = plan.result()
            state["phase"] = "found" if plan.changed else "uptodate"
        except Exception as exc:
            state["error"] = str(exc)
            state["phase"] = "error"

    def apply_worker() -> None:
        plan = state.get("plan")
        try:
            if plan is None:
                raise UpdateError("no prepared update")
            result = apply_update(plan)
            if result.changed:
                write_update_notice(result)
            state["result"] = result
            state["phase"] = "installed" if result.changed else "uptodate"
        except Exception as exc:
            state["error"] = str(exc)
            state["phase"] = "error"

    with open_modal(ui) as session:
        if session is None:
            return None
        threading.Thread(
            target=check_worker, name="agent-run-update-check", daemon=True
        ).start()
        phase = "checking"
        focus = 0
        frame = 0
        labels: list[str] = ["cancel"]
        hits: list[tuple[int, int, int]] = []
        footer_row: int | None = None
        last_drawn: tuple[Any, ...] | None = None
        max_width = 64

        while True:
            current = str(state.get("phase") or phase)
            if current != phase:
                phase = current
                if phase in ("found", "installed"):
                    focus = 1
                else:
                    focus = 0
            animate = phase in ("checking", "applying")
            frame_key = frame if animate else None
            if last_drawn != (phase, frame_key, focus) or session._resized:
                result = state.get("result")
                plan = state.get("plan")
                spin = _UPDATE_SPINNER[frame % len(_UPDATE_SPINNER)]
                body: list[Any]
                if phase == "checking":
                    title = "Checking for Updates"
                    body = [
                        Text.assemble(
                            (spin + " ", f"bold {VIOLET}"),
                            (f"Checking {source} ({branch}) for updates…", TEXT),
                        ),
                        Text("The background session stays visible behind this window.", style=MUTED),
                    ]
                    labels = ["cancel"]
                elif phase == "found" and result is not None:
                    title = "New Update Found"
                    body = [
                        Text(
                            f"New version V{result.new_version} found",
                            style=f"bold {ACCENT}",
                        ),
                        Text(
                            f"Current version V{result.old_version}",
                            style=MUTED,
                        ),
                    ]
                    bits, _preview = _update_change_bits(result)
                    if bits:
                        body.append(Text(" · ".join(bits), style=MUTED))
                    labels = ["cancel", "update"]
                    focus = min(focus, len(labels) - 1)
                elif phase == "applying":
                    new_version = (
                        result.new_version
                        if result is not None
                        else (plan.new_version if plan is not None else "…")
                    )
                    count = 0
                    if result is not None:
                        count = (
                            len(result.updated)
                            + len(result.added)
                            + len(result.removed)
                        )
                    elif plan is not None:
                        count = len(plan.updated) + len(plan.added) + len(plan.removed)
                    title = "Updating"
                    body = [
                        Text.assemble(
                            (spin + " ", f"bold {VIOLET}"),
                            (f"Installing CustomHarness V{new_version}…", TEXT),
                        ),
                        Text(f"Writing {count} changed file(s)…", style=MUTED),
                    ]
                    labels = []
                elif phase == "installed" and result is not None:
                    title = "Restart Required"
                    bits, preview = _update_change_bits(result)
                    body = [
                        Text(
                            f"Updated CustomHarness V{result.old_version} → V{result.new_version}",
                            style=f"bold {GREEN}",
                        )
                    ]
                    if bits:
                        body.append(Text("files: " + " · ".join(bits), style=MUTED))
                    if preview:
                        body.append(Text(preview, style=MUTED))
                    body.append(
                        Text(
                            "Restart the coding harness to use the new version.",
                            style=TEXT,
                        )
                    )
                    labels = ["cancel", "restart"]
                    focus = min(focus, len(labels) - 1)
                elif phase == "uptodate":
                    new_version = (
                        result.new_version
                        if result is not None
                        else (plan.new_version if plan is not None else "")
                    )
                    old_version = (
                        result.old_version
                        if result is not None
                        else (plan.old_version if plan is not None else "")
                    )
                    shown = new_version or old_version
                    title = "Up to Date"
                    body = [
                        Text(
                            f"You're already on the latest version · V{shown}",
                            style=f"bold {GREEN}",
                        ),
                        Text(f"checked {source} ({branch})", style=MUTED),
                    ]
                    labels = ["close"]
                else:
                    title = "Update Failed"
                    body = [
                        Text(str(state.get("error") or "unknown error"), style=RED),
                        Text(
                            "Set CUSTOMHARNESS_REPO_URL / CUSTOMHARNESS_BRANCH for forks.",
                            style=MUTED,
                        ),
                    ]
                    labels = ["close"]
                width, _height = session._size()
                box_width = session.modal_width(width, max_width=max_width)
                content_width = max(10, box_width - 4)
                if labels:
                    focus = max(0, min(focus, len(labels) - 1))
                    footer, hits = button_bar(content_width, labels, focus)
                    panel = _panel(title, [*body, footer])
                    session.show(panel, footer_last=True, max_width=max_width)
                    footer_row = session.footer_row
                else:
                    hits = []
                    footer_row = None
                    panel = _panel(title, body)
                    session.show(panel, max_width=max_width)
                last_drawn = (phase, frame_key, focus)
            key = session.term.read_key(0.08)
            if key is None:
                frame += 1
                continue
            chosen: str | None = None
            if key.kind == "mouse":
                if footer_row is None:
                    continue
                local = session.mouse_local(key)
                if local is None:
                    continue
                line, col = local
                if line != footer_row:
                    continue
                content_col = col - 2
                for start_col, end_col, index in hits:
                    if start_col <= content_col < end_col:
                        chosen = labels[index]
                        break
                if chosen is None:
                    continue
            else:
                kind = key.kind
                if kind in ("ctrl-c", "esc"):
                    if phase == "applying":
                        continue
                    return None
                if not labels:
                    continue
                if kind in ("left", "up", "shift-tab"):
                    focus = (focus - 1) % len(labels)
                    continue
                if kind in ("right", "down", "tab"):
                    focus = (focus + 1) % len(labels)
                    continue
                if kind == "home":
                    focus = 0
                    continue
                if kind == "end":
                    focus = len(labels) - 1
                    continue
                if kind == "enter":
                    chosen = labels[focus]
                else:
                    continue
            if chosen in ("cancel", "close"):
                return None
            if chosen == "update":
                phase = "applying"
                labels = []
                focus = 0
                last_drawn = None
                threading.Thread(
                    target=apply_worker, name="agent-run-update-apply", daemon=True
                ).start()
                continue
            if chosen == "restart":
                return "restart"


def _restart_harness() -> None:
    """Replace the current process with a fresh run of the same command."""
    try:
        sys.stdout.flush()
        sys.stderr.flush()
    except Exception:
        pass
    args = list(sys.argv[1:])
    script = os.path.abspath(sys.argv[0]) if sys.argv and sys.argv[0] else ""
    if script and os.path.isfile(script) and script.endswith(".py"):
        os.execv(sys.executable, [sys.executable, script, *args])
    launcher = os.environ.get("AGENT_RUN_LAUNCHER")
    if launcher and os.path.isfile(launcher):
        os.execv(launcher, [launcher, *args])
    raise OSError("could not locate the harness launcher to restart")


def show_pending_update_notice(agent: Agent) -> None:
    """Show the one-time What's New hover window after an update restart."""
    notice = load_update_notice()
    if not notice:
        return
    from . import __version__

    version = str(notice.get("version") or "").strip()
    if version and version != __version__:
        # Stale notice from a different install/version.
        clear_update_notice()
        return
    ui = agent.ui
    old_version = str(notice.get("old_version") or "").strip()
    updated = [str(x) for x in (notice.get("updated") or [])]
    added = [str(x) for x in (notice.get("added") or [])]
    removed = [str(x) for x in (notice.get("removed") or [])]

    body: list[Any] = []
    if old_version and old_version != version:
        body.append(
            Text(
                f"CustomHarness V{old_version} → V{version}",
                style=f"bold {GREEN}",
            )
        )
    else:
        body.append(Text(f"Now running CustomHarness V{version}", style=f"bold {GREEN}"))
    def summarize(label: str, names: list[str]) -> None:
        if not names:
            return
        shown = ", ".join(names[:8])
        if len(names) > 8:
            shown += f", … +{len(names) - 8} more"
        body.append(Text(f"{label}: {shown}", style=MUTED))

    summarize("Updated", updated)
    summarize("Added", added)
    summarize("Removed", removed)
    if not (updated or added or removed):
        body.append(Text("Runtime files were refreshed.", style=MUTED))
    body.append(Text("Close this window to continue.", style=TEXT))

    if editor_available() and ui.live_enabled:
        show_choice(
            ui,
            f"What's New in V{version}",
            body,
            ["close"],
            focus=0,
            max_width=64,
        )
    else:
        ui.ok(f"updated CustomHarness to V{version}")
        if updated or added or removed:
            names = updated + added + removed
            ui.note("changed: " + ", ".join(names[:10]))
    clear_update_notice()


def cmd_update(agent: Agent, arg: str) -> None:
    ui = agent.ui
    target = arg.strip() or None
    if editor_available() and ui.live_enabled:
        try:
            outcome = _run_update_modal(agent, target)
        except Exception as exc:
            ui.print_error(f"update failed: {exc}")
            return
        if outcome == "restart":
            try:
                _restart_harness()
            except OSError as exc:
                ui.print_error(str(exc))
            return
        return
    source = repo_url()
    branch = branch_name()
    ui.note(f"checking {source} ({branch}) for updates…")
    try:
        if ui.live_enabled:
            with ui.console.status(
                "[bold]fetching latest CustomHarness from GitHub…[/]",
                spinner="dots",
            ):
                result = perform_update(target=target)
        else:
            result = perform_update(target=target)
    except UpdateError as exc:
        ui.print_error(str(exc))
        ui.note(
            "to update from a fork, set CUSTOMHARNESS_REPO_URL "
            "(and optionally CUSTOMHARNESS_BRANCH)"
        )
        return
    if not result.changed:
        ui.ok(f"already up to date — V{result.new_version or result.old_version}")
        ui.note(f"checked {result.source}")
        return
    write_update_notice(result)
    ui.ok(
        f"updated CustomHarness V{result.old_version} → V{result.new_version}"
    )
    ui.note(f"install: {result.target}")
    changed_bits, preview = _update_change_bits(result)
    if changed_bits:
        ui.note("files: " + " · ".join(changed_bits))
    if preview:
        ui.console.print(Text("  " + preview, style=MUTED))
    if result.backup is not None:
        ui.note(f"backup: {result.backup}")
    if result.note:
        ui.warn(result.note)
    ui.note(
        "restart the command to use the new version — config, skills, and history are kept"
    )


def cmd_save(agent: Agent, arg: str) -> None:
    path = arg.strip() or f"agent-run-{datetime.now():%Y%m%d-%H%M%S}.json"
    payload = agent.save_payload()
    try:
        with open(path, "w", encoding="utf-8") as fh:
            json.dump(payload, fh, ensure_ascii=False, indent=2)
            fh.write("\n")
    except OSError as exc:
        agent.ui.print_error(f"could not save to {path}: {exc}")
        return
    agent.ui.ok(f"saved {len(agent.messages)} messages to {path}")


def cmd_load(agent: Agent, arg: str) -> None:
    path = arg.strip()
    if not path:
        agent.ui.print_error("usage: /load <path>")
        return
    try:
        with open(path, encoding="utf-8") as fh:
            data = json.load(fh)
    except OSError as exc:
        agent.ui.print_error(f"could not read {path}: {exc}")
        return
    except json.JSONDecodeError as exc:
        agent.ui.print_error(f"{path} is not valid JSON: {exc}")
        return
    if not isinstance(data, dict):
        agent.ui.print_error(f"{path} is not a saved conversation")
        return
    try:
        note = agent.load_payload(data)
    except ValueError as exc:
        agent.ui.print_error(f"{path}: {exc}")
        return
    if agent.history_store is not None:
        agent.history_store.start_new()
    agent.last_reply_block = None
    agent.ui.ok(f"loaded {len(agent.messages)} messages from {path}{note}")
    agent.print_transcript()


def _end_progress_pull() -> None:
    try:
        sys.stdout.write("\n")
        sys.stdout.flush()
    except Exception:
        pass


def cmd_pull(agent: Agent, arg: str) -> None:
    ui = agent.ui
    name = arg.strip()
    if not name:
        ui.print_error("usage: /pull <model>    e.g. /pull qwen2.5:7b")
        return
    if agent.provider is None:
        ui.print_error("not connected — use /connect ollama first")
        return
    if not agent.provider.supports_pull:
        ui.print_error(
            f"{agent.provider.label} does not support pulling models — "
            "use /provider ollama or set the model with /model"
        )
        return

    if not ui.live_enabled:
        _pull_plain(agent, name)
        return

    ui.console.print(
        Text.assemble(("↓ ", f"bold {VIOLET}"), ("pulling ", MUTED), (name, f"bold {ACCENT}"))
    )
    columns = (
        SpinnerColumn(style=VIOLET),
        TextColumn("{task.description}", markup=False),
        BarColumn(
            bar_width=None,
            style=GUTTER,
            complete_style=ACCENT,
            finished_style=GREEN,
            pulse_style=VIOLET,
        ),
        DownloadColumn(),
        TransferSpeedColumn(),
        TimeRemainingColumn(),
    )
    progress = Progress(*columns, console=ui.console, transient=True, expand=True)
    layers: dict[str, tuple[int, int]] = {}
    stream = agent.provider.pull(name)
    try:
        with progress:
            task_id = progress.add_task("pulling manifest", total=None)
            for chunk in stream:
                status = str(chunk.get("status") or "")
                digest = chunk.get("digest")
                total = chunk.get("total")
                completed = chunk.get("completed")
                if (
                    isinstance(digest, str)
                    and isinstance(total, int)
                    and isinstance(completed, int)
                    and total > 0
                ):
                    layers[digest] = (min(completed, total), total)
                    total_sum = sum(t for _, t in layers.values())
                    done_sum = sum(c for c, _ in layers.values())
                    noun = "layer" if len(layers) == 1 else "layers"
                    progress.update(
                        task_id,
                        description=f"pulling {len(layers)} {noun}",
                        total=total_sum,
                        completed=done_sum,
                    )
                elif status and not layers:
                    progress.update(task_id, description=status)
            if layers:
                total_sum = sum(t for _, t in layers.values())
                noun = "layer" if len(layers) == 1 else "layers"
                progress.update(
                    task_id,
                    description=f"pulled {len(layers)} {noun}",
                    completed=total_sum,
                    total=total_sum,
                )
            else:
                progress.update(task_id, description="pulled")
    except KeyboardInterrupt:
        ui.warn("pull cancelled")
        return
    except ProviderError as exc:
        ui.print_error(str(exc))
        return
    finally:
        close = getattr(stream, "close", None)
        if close is not None:
            try:
                close()
            except Exception:
                pass
    try:
        agent.refresh_models()
    except ProviderError:
        pass
    if agent.model == name:
        ui.ok(f"{name} is ready")
    else:
        ui.ok(f"{name} is ready — switch with /model {name}")


def _pull_plain(agent: Agent, name: str) -> None:
    ui = agent.ui
    print(f"pulling {name} …")
    last_status: str | None = None
    progress_width = 0
    progress_open = False
    layers: dict[str, tuple[int, int]] = {}

    def end_progress() -> None:
        nonlocal progress_open, progress_width
        if progress_open:
            sys.stdout.write("\n")
            sys.stdout.flush()
            progress_open = False
            progress_width = 0

    stream = agent.provider.pull(name)
    try:
        for chunk in stream:
            status = str(chunk.get("status") or "")
            digest = chunk.get("digest")
            total = chunk.get("total")
            completed = chunk.get("completed")
            if (
                isinstance(digest, str)
                and isinstance(total, int)
                and isinstance(completed, int)
                and total > 0
            ):
                layers[digest] = (min(completed, total), total)
                done = sum(c for c, _ in layers.values())
                full = sum(t for _, t in layers.values())
                pct = 100.0 * done / full if full else 100.0
                line = f"  {status}  {pct:5.1f}%  {format_size(done)} / {format_size(full)}"
                pad = max(progress_width - len(line), 0)
                sys.stdout.write("\r" + line + " " * pad)
                sys.stdout.flush()
                progress_width = len(line)
                progress_open = True
            else:
                end_progress()
                if status and status != last_status:
                    print("  " + status)
                    last_status = status
        end_progress()
    except KeyboardInterrupt:
        end_progress()
        print("pull cancelled")
        return
    except ProviderError as exc:
        end_progress()
        ui.print_error(str(exc))
        return
    finally:
        close = getattr(stream, "close", None)
        if close is not None:
            try:
                close()
            except Exception:
                pass
    try:
        agent.refresh_models()
    except ProviderError:
        pass
    if agent.model == name:
        ui.ok(f"{name} is ready")
    else:
        ui.ok(f"{name} is ready — switch with /model {name}")


# --------------------------------------------------------------------------- #
# Command dispatch
# --------------------------------------------------------------------------- #

_ALIASES = {
    "/login": "/connect",
    "/disconnect": "/logout",
    "/reset": "/clear",
    "/regenerate": "/retry",
    "/set": "/options",
    "/quit": "/exit",
    "/bye": "/exit",
    "/upgrade": "/update",
}

_COMMANDS: dict[str, Callable[[Agent, str], None]] = {
    "/help": cmd_help,
    "/connect": cmd_connect,
    "/logout": cmd_logout,
    "/model": cmd_model,
    "/provider": cmd_provider,
    "/tools": cmd_tools,
    "/jobs": cmd_jobs,
    "/skills": cmd_skills,
    "/mode": cmd_mode,
    "/settings": cmd_settings,
    "/pull": cmd_pull,
    "/system": cmd_system,
    "/clear": cmd_clear,
    "/undo": cmd_undo,
    "/retry": cmd_retry,
    "/options": cmd_options,
    "/think": cmd_think,
    "/stats": cmd_stats,
    "/history": cmd_history,
    "/tmp": cmd_tmp,
    "/notmp": cmd_notmp,
    "/update": cmd_update,
    "/save": cmd_save,
    "/load": cmd_load,
}

_COMPLETION_COMMANDS = sorted(set(_COMMANDS) | set(_ALIASES) | {"/exit"})

# --------------------------------------------------------------------------- #
# Inline prompt menu, completions, and status line
# --------------------------------------------------------------------------- #

_MENU_ITEMS: list[tuple[str, str]] = [
    ("/help", "show all commands"),
    ("/connect", "provider/key picker (alias /login)"),
    ("/login", "alias for /connect"),
    ("/logout", "disconnect / manage saved credentials"),
    ("/disconnect", "alias for /logout"),
    ("/model", "open the model picker or switch the active model"),
    ("/provider", "show providers, or switch to one"),
    ("/pull", "download an Ollama model"),
    ("/clear", "clear the screen and conversation, return to the landing view"),
    ("/undo", "remove the last user turn"),
    ("/retry", "regenerate the last reply"),
    ("/tools", "list workspace tools"),
    ("/jobs", "list and control background jobs"),
    ("/skills", "list or show available skills"),
    ("/mode", "pick the approval mode (ask/auto/read-only)"),
    ("/settings", "settings: theme, approval mode, thinking, model, connection"),
    ("/system", "show or set extra instructions"),
    ("/think", "pick thinking mode (auto/on/off)"),
    ("/options", "show or set generation options"),
    ("/stats", "show session and last-round stats"),
    ("/history", "session picker: loads chat + provider/model, Ctrl+D twice deletes"),
    ("/tmp", "start a tmp chat session (not saved)"),
    ("/notmp", "disable tmp mode and save to history"),
    ("/update", "fetch the latest version from GitHub and update"),
    ("/save", "save the conversation to JSON"),
    ("/load", "load a conversation from JSON"),
    ("/exit", "quit the session (aliases /quit, /bye)"),
]


def command_menu_entries() -> list[MenuEntry]:
    return [MenuEntry(label=cmd, description=desc, value=cmd) for cmd, desc in _MENU_ITEMS]


def _model_description(agent: Agent, name: str) -> str:
    for model in agent.models_cache or []:
        if model.name == name:
            bits: list[str] = []
            if model.label:
                bits.append(model.label)
            if model.description:
                bits.append(model.description)
            meta = model.meta_line()
            if meta:
                bits.append(meta)
            return " · ".join(bits)
    return ""


def _model_completion_entries(
    agent: Agent, cmd_prefix: str, prefix: str
) -> list[tuple[str, str]]:
    """Model names and config aliases matching prefix, as completion lines."""
    lowered = prefix.lower()
    out: list[tuple[str, str]] = []
    seen: set[str] = set()
    for model in agent.models_cache or []:
        values = [model.name]
        if model.alias:
            values.append(model.alias)
        for value in values:
            if value.lower().startswith(lowered) and value not in seen:
                seen.add(value)
                out.append((cmd_prefix + value, _model_description(agent, model.name)))
    return out


def _current_token(line: str) -> tuple[int, str]:
    """Return (start_index, token) of the whitespace-delimited token at the end."""
    if not line or line[-1].isspace():
        return len(line), ""
    index = max(line.rfind(" "), line.rfind("\t")) + 1
    return index, line[index:]


def _file_completion_candidates(
    agent: Agent,
    line: str,
    token_start: int,
    token: str,
    mention: bool = False,
) -> list[tuple[str, str]]:
    raw = token[1:] if mention else token
    if raw.startswith("~") or raw.startswith("/"):
        return []
    workspace = agent.tools.workspace
    if "/" in raw:
        dir_part, _, base = raw.rpartition("/")
        search_rel = dir_part + "/"
        if dir_part in ("", "."):
            search_dir = workspace.root
        else:
            try:
                search_dir = workspace.resolve(dir_part, must_exist=False)
            except Exception:
                return []
    else:
        search_rel = ""
        base = raw
        search_dir = workspace.root
    try:
        if not search_dir.is_dir():
            return []
        entries = list(os.scandir(search_dir))
    except OSError:
        return []
    show_hidden = base.startswith(".")
    matches: list[tuple[str, bool, int]] = []
    for entry in entries:
        name = entry.name
        if name.startswith(".") and not show_hidden:
            continue
        try:
            is_dir = entry.is_dir()
        except OSError:
            is_dir = False
        if is_dir and name in SKIP_DIRS and not show_hidden:
            continue
        size = 0
        if not is_dir:
            try:
                size = entry.stat().st_size
            except OSError:
                size = 0
        matches.append((name, is_dir, size))
    if base:
        chosen = [item for item in matches if item[0].startswith(base)]
        if not chosen:
            lowered = base.lower()
            chosen = [item for item in matches if item[0].lower().startswith(lowered)]
    else:
        chosen = matches
    chosen.sort(key=lambda item: (0 if item[1] else 1, item[0].lower(), item[0]))

    prefix_text = line[:token_start]
    results: list[tuple[str, str]] = []
    for name, is_dir, size in chosen[:50]:
        rel = search_rel + name
        suffix = "/" if is_dir else ""
        description = "dir" if is_dir else (format_size(size) or "file")
        if mention:
            value = prefix_text + "@" + rel + suffix
        else:
            value = prefix_text + rel + suffix
        if not is_dir:
            value += " "
        results.append((value, description))
    return results


def completion_candidates(agent: Agent, line: str) -> list[tuple[str, str]]:
    """Return (replacement_line, description) candidates for inline completion."""
    if line.startswith("/"):
        if " " not in line:
            prefix = line.lower()
            return [
                (cmd + " ", "command")
                for cmd in _COMPLETION_COMMANDS
                if cmd.startswith(prefix)
            ]
        cmd, _, rest = line.partition(" ")
        cmd = cmd.lower()
    else:
        token_start, token = _current_token(line)
        if not token:
            return []
        if token.startswith("@"):
            return _file_completion_candidates(
                agent, line, token_start, token, mention=True
            )
        if "@" in token:
            return []
        return _file_completion_candidates(agent, line, token_start, token)
    if cmd == "/settings":
        tokens = rest.split()
        if len(tokens) == 0 or (len(tokens) == 1 and not rest.endswith(" ")):
            prefix = tokens[0].lower() if tokens else ""
            return [
                (f"{cmd} {action}", "settings")
                for action in ("theme", "mode", "think")
                if action.startswith(prefix)
            ]
        if tokens[0].lower() == "theme":
            prefix = tokens[1].lower() if len(tokens) == 2 and not rest.endswith(" ") else ""
            if len(tokens) > 2:
                return []
            return [
                (f"{cmd} theme {theme.name}", f"{theme.label} — {theme.description}")
                for theme in theme_list()
                if theme.name.startswith(prefix)
            ]
        if tokens[0].lower() == "mode":
            prefix = tokens[1].lower() if len(tokens) == 2 and not rest.endswith(" ") else ""
            if len(tokens) > 2:
                return []
            return [
                (f"{cmd} mode {name}", "")
                for name in ("ask", "auto", "read-only")
                if name.startswith(prefix)
            ]
        if tokens[0].lower() == "think":
            prefix = tokens[1].lower() if len(tokens) == 2 and not rest.endswith(" ") else ""
            if len(tokens) > 2:
                return []
            return [
                (f"{cmd} think {name}", "")
                for name in ("auto", "on", "off")
                if name.startswith(prefix)
            ]
        return []
    if cmd == "/model":
        if " " in rest.strip():
            return []
        prefix = rest.strip()
        return _model_completion_entries(agent, f"{cmd} ", prefix)
    if cmd in ("/provider", "/connect", "/login"):
        tokens = rest.split()
        if len(tokens) == 0 or (len(tokens) == 1 and not rest.endswith(" ")):
            prefix = tokens[0] if tokens else ""
            return [
                (f"{cmd} {name}", "provider")
                for name in provider_names(agent.config)
                if name.startswith(prefix)
            ]
        provider_tok = tokens[0].lower()
        if len(tokens) == 1:
            prefix = ""
        elif len(tokens) == 2 and not rest.endswith(" "):
            prefix = tokens[1]
        else:
            return []
        if agent.provider is not None and agent.provider.name == provider_tok:
            return _model_completion_entries(agent, f"{cmd} {tokens[0]} ", prefix)
        return []
    if cmd == "/mode":
        if " " in rest.strip():
            return []
        prefix = rest.strip()
        return [
            (f"{cmd} {name}", "")
            for name in ("ask", "auto", "read-only")
            if name.startswith(prefix)
        ]
    if cmd == "/think":
        if " " in rest.strip():
            return []
        prefix = rest.strip()
        return [
            (f"{cmd} {name}", "")
            for name in ("auto", "on", "off")
            if name.startswith(prefix)
        ]
    if cmd in ("/load", "/save"):
        if " " in rest.strip():
            return []
        prefix = rest.strip()
        try:
            found = sorted(glob.glob(os.path.expanduser(prefix) + "*"))
        except OSError:
            found = []
        return [(f"{cmd} {path}", "file") for path in found if os.path.isfile(path)]
    if cmd == "/jobs":
        tokens = rest.split()
        if len(tokens) == 0 or (len(tokens) == 1 and not rest.endswith(" ")):
            prefix = tokens[0] if tokens else ""
            return [
                (f"{cmd} {action}", "job action")
                for action in ("output", "kill")
                if action.startswith(prefix)
            ]
        if len(tokens) == 2 and not rest.endswith(" ") and tokens[0] in ("output", "kill"):
            prefix = tokens[1].lstrip("#")
            out: list[tuple[str, str]] = []
            for job in agent.jobs.jobs():
                if str(job.id).startswith(prefix):
                    out.append((f"{cmd} {tokens[0]} #{job.id}", job.status()))
            return out
        return []
    if cmd == "/skills":
        if " " in rest.strip():
            return []
        prefix = rest.strip().lower()
        agent.tools.skills.reload()
        return [
            (f"{cmd} {skill.name}", skill.description or "skill")
            for skill in agent.tools.skills.skills
            if skill.name.lower().startswith(prefix)
        ]
    if cmd == "/history":
        tokens = rest.split()
        actions = (
            "list",
            "show",
            "view",
            "tmp",
            "notmp",
            "saved",
            "load",
            "save",
            "delete",
            "new",
            "current",
        )
        if len(tokens) == 0 or (len(tokens) == 1 and not rest.endswith(" ")):
            prefix = tokens[0].lower() if tokens else ""
            return [
                (f"{cmd} {action}", "history")
                for action in actions
                if action.startswith(prefix)
            ]
        if tokens[0].lower() in ("load", "open", "show", "view", "print", "cat", "delete", "rm", "remove") and len(tokens) <= 2:
            prefix = tokens[1] if len(tokens) == 2 and not rest.endswith(" ") else ""
            store = agent.history_store
            if store is None:
                return []
            return [
                (f"{cmd} {tokens[0]} {record.id}", record.title)
                for record in store.list_sessions()
                if record.id.startswith(prefix)
            ]
        return []
    return []


def prompt_status_items(agent: Agent) -> list[tuple[str, str, str | None]]:
    """Model/usage/context/tokens line shown under the prompt."""
    model = agent.model or "(none)"
    stats = agent.stats or {}
    used = 0
    if "prompt_tokens" in stats or "completion_tokens" in stats:
        used = int(stats.get("prompt_tokens") or 0) + int(stats.get("completion_tokens") or 0)
    ctx_total = agent.context_window()
    if ctx_total:
        pct = min(100.0, (100.0 * used / ctx_total) if used else 0.0)
        usage = f"{pct:.0f}%"
        context = short_count(ctx_total)
        usage_color: str | None = GREEN if pct < 60 else (YELLOW if pct < 85 else RED)
    else:
        usage = "—"
        context = "—"
        usage_color = None
    tokens = short_count(used) if used else "0"
    items: list[tuple[str, str, str | None]] = [
        ("model", model, None),
        ("usage", usage, usage_color),
        ("context", context, None),
        ("tokens", tokens, None),
    ]
    try:
        running = agent.jobs.running_count()
    except Exception:
        running = 0
    if running:
        items.append(("bg", str(running), YELLOW))
    store = agent.history_store
    if store is not None and store.temporary:
        items.append(("history", "tmp", YELLOW))
    return items


_IMMEDIATE_DOCK_COMMANDS = {
    "/connect",
    "/login",
    "/logout",
    "/disconnect",
    "/model",
    "/provider",
    "/help",
    "/stats",
    "/mode",
    "/settings",
    "/think",
    "/options",
    "/tools",
    "/skills",
    "/jobs",
    "/system",
    "/update",
    "/upgrade",
}

_LANDING_REFRESH_COMMANDS = {
    "/connect",
    "/login",
    "/logout",
    "/disconnect",
    "/model",
    "/settings",
    "/mode",
    "/think",
    "/theme",
    "/update",
    "/upgrade",
    "/help",
    "/tools",
    "/skills",
    "/jobs",
    "/stats",
    "/options",
    "/system",
    "/provider",
}

_HOVER_OUTPUT_COMMANDS = {
    "/help",
    "/tools",
    "/skills",
    "/jobs",
    "/stats",
    "/options",
    "/system",
}


def is_immediate_dock_command(text: str) -> bool:
    """True for slash commands that are safe to run while a reply streams."""
    parts = text.strip().split(maxsplit=1)
    if not parts:
        return False
    name = _ALIASES.get(parts[0].lower(), parts[0].lower())
    return name in _IMMEDIATE_DOCK_COMMANDS


def handle_command(agent: Agent, text: str) -> bool:
    parts = text.split(maxsplit=1)
    raw_name = parts[0].lower()
    arg = parts[1] if len(parts) > 1 else ""
    if raw_name == "/theme":
        # Legacy shortcut: the UI lives in /settings, but keep direct theme
        # switching working for existing scripts/history entries.
        try:
            cmd_theme(agent, arg)
        except KeyboardInterrupt:
            agent.ui.note("cancelled")
        except ProviderError as exc:
            agent.ui.print_error(str(exc))
        except Exception as exc:
            agent.ui.print_error(f"{type(exc).__name__}: {exc}")
        return True
    name = _ALIASES.get(raw_name, raw_name)
    if name == "/exit":
        return False
    handler = _COMMANDS.get(name)
    if handler is None:
        agent.ui.print_error(f"unknown command {parts[0]!r} — type /help for the list")
        return True
    capture_hover = (
        name in _HOVER_OUTPUT_COMMANDS
        and editor_available()
        and agent.ui.live_enabled
    )
    if capture_hover:
        ui = agent.ui
        out_buf = io.StringIO()
        err_buf = io.StringIO()
        old_console_file = ui.console.file
        old_err_file = ui.err_console.file
        old_console_size = ui.console.size
        old_err_size = ui.err_console.size
        was_enabled = ui.transcript.enabled
        hover_width = min(84, max(24, old_console_size.width - 4))
        capture_width = max(20, hover_width - 4)
        captured = ""
        try:
            ui.console.file = out_buf
            ui.err_console.file = err_buf
            ui.console.size = (capture_width, old_console_size.height)
            ui.err_console.size = (capture_width, old_err_size.height)
            ui.transcript.enabled = False
            try:
                handler(agent, arg)
            except KeyboardInterrupt:
                ui.note("cancelled")
            except ProviderError as exc:
                ui.print_error(str(exc))
            except Exception as exc:
                ui.print_error(f"{type(exc).__name__}: {exc}")
            captured = (out_buf.getvalue() + err_buf.getvalue()).rstrip("\n")
        finally:
            ui.console.file = old_console_file
            ui.err_console.file = old_err_file
            ui.console.size = old_console_size
            ui.err_console.size = old_err_size
            ui.transcript.enabled = was_enabled
        if captured.strip():
            body = Text.from_ansi(captured)
            show_choice(
                ui,
                name.lstrip("/") or "command",
                body,
                ["close"],
                focus=0,
                max_width=hover_width,
            )
        return True
    try:
        handler(agent, arg)
    except KeyboardInterrupt:
        agent.ui.note("cancelled")
    except ProviderError as exc:
        agent.ui.print_error(str(exc))
    except Exception as exc:
        agent.ui.print_error(f"{type(exc).__name__}: {exc}")
    return True


# --------------------------------------------------------------------------- #
# Readline: history and Tab-completion
# --------------------------------------------------------------------------- #

def history_file_path() -> str | None:
    base = os.environ.get("XDG_STATE_HOME") or ""
    if not base:
        home = os.path.expanduser("~")
        if not home or home == "~":
            return None
        base = os.path.join(home, ".local", "state")
    return os.path.join(base, "agent-run", "history")


def make_completer(agent: Agent) -> Callable[[str, int], str | None]:
    def complete(text: str, state: int) -> str | None:
        matches = [value for value, _ in completion_candidates(agent, text)]
        if state < len(matches):
            return matches[state]
        return None

    return complete


def load_history_lines() -> list[str]:
    path = history_file_path()
    if not path:
        return []
    try:
        with open(path, encoding="utf-8", errors="replace") as fh:
            lines = [line.rstrip("\n") for line in fh]
    except OSError:
        return []
    return [line for line in lines if line.strip()][-5000:]


def save_history_lines(lines: list[str]) -> None:
    path = history_file_path()
    if not path:
        return
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as fh:
            for line in lines[-5000:]:
                fh.write(line.replace("\n", " ") + "\n")
        try:
            os.chmod(path, 0o600)
        except OSError:
            pass
    except OSError:
        pass


def setup_readline(agent: Agent) -> None:
    if readline is None:
        return
    try:
        readline.set_completer(make_completer(agent))
        # No word delimiters: the completer receives the whole line so it can
        # complete both command names and their arguments.
        readline.set_completer_delims("")
        readline.parse_and_bind("tab: complete")
        readline.set_history_length(5000)
        path = history_file_path()
        if path and os.path.exists(path):
            readline.read_history_file(path)
    except (OSError, ValueError):
        pass


def save_history() -> None:
    if readline is None:
        return
    path = history_file_path()
    if not path:
        return
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        readline.write_history_file(path)
        try:
            os.chmod(path, 0o600)
        except OSError:
            pass
    except (OSError, ValueError):
        pass


# --------------------------------------------------------------------------- #
# REPL
# --------------------------------------------------------------------------- #

def prompt_line(prompt: str) -> str | None:
    try:
        return input(prompt)
    except EOFError:
        return None


def run_manual_command(agent: Agent, command: str) -> None:
    """Run a user-typed shell command directly with ``!command``."""
    ui = agent.ui
    command = command.strip()
    if not command:
        ui.print_error("usage: !<shell command>  (e.g. !ls or !git status)")
        return
    line = Text()
    line.append("  ! ", style=f"bold {CYAN}")
    line.append(command, style=f"bold {TEXT}")
    ui.console.print(line)
    started = time.monotonic()
    capture = getattr(ui, "dock", None) is not None
    try:
        if capture:
            completed = subprocess.run(
                command,
                shell=True,
                cwd=str(agent.workspace),
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                errors="replace",
            )
        else:
            completed = subprocess.run(
                command,
                shell=True,
                cwd=str(agent.workspace),
            )
    except KeyboardInterrupt:
        ui.console.print()
        ui.console.print(Text("  ⊘ interrupted", style=f"bold {YELLOW}"))
        return
    except OSError as exc:
        ui.print_error(f"could not run command: {exc}")
        return
    elapsed = time.monotonic() - started
    code = completed.returncode
    if capture:
        output = (completed.stdout or "").rstrip("\n")
        if output:
            ui.console.print(Text(output, style="" if code == 0 else MUTED))
    ui.console.print()
    ui.console.print(tool_status_line(code == 0, f"exit {code} · {elapsed:.2f}s"))


def repl(agent: Agent, interactive: bool) -> bool:
    """Read-and-execute loop. Returns True when ended by EOF, False on /exit."""
    ui = agent.ui
    last_interrupt = 0.0
    use_editor = interactive and editor_available()
    history: list[str] = []
    menu_entries = command_menu_entries()

    def completer(line: str) -> list[tuple[str, str]]:
        return completion_candidates(agent, line)

    def status_items() -> list[tuple[str, str, str | None]]:
        return prompt_status_items(agent)

    ui.dock_status_items = status_items
    ui.dock_command_entries = menu_entries
    ui.run_manual_shell = lambda command: run_manual_command(agent, command)

    def notifier() -> list[Any]:
        notes = agent.collect_job_notifications()
        if notes:
            # Output printed above the prompt shifts the clickable thinking block.
            agent.last_reply_block = None
        return notes

    if agent.history_store is None:
        agent.history_store = agent.get_history_store()

    if use_editor:
        history = load_history_lines()
    elif interactive:
        setup_readline(agent)

    pending: list[str] = []
    try:
        while True:
            landing_prompt = bool(getattr(agent, "landing_mode", False))
            from_pending = bool(pending)
            if pending:
                text = pending.pop(0)
                agent.last_reply_block = None
                ui.console.print(user_line(text))
            else:
                buf: list[str] = []
                eof = False
                draft = str(getattr(ui, "dock_draft", "") or "")
                if draft:
                    ui.dock_draft = ""
                while True:
                    glyph = "❯" if not buf else "…"
                    try:
                        if use_editor:
                            show_landing = landing_prompt and not buf
                            line = edit_line(
                                glyph,
                                ui,
                                menu_entries,
                                completer=completer,
                                history=history,
                                status_items=status_items,
                                thinking_region=agent.thinking_region,
                                thinking_toggle=agent.toggle_thinking,
                                notifier=notifier,
                                initial_text=draft if not buf else "",
                                landing=show_landing,
                                landing_details=(
                                    agent.landing_details() if show_landing else None
                                ),
                            )
                        else:
                            prompt_text = ui.styled_prompt(glyph) if interactive else ""
                            if not buf and draft:
                                prompt_text += draft
                            line = prompt_line(prompt_text)
                    except KeyboardInterrupt:
                        agent.last_reply_block = None
                        now = time.monotonic()
                        if not buf and now - last_interrupt < 1.5:
                            ui.console.print()
                            return False
                        if not buf:
                            last_interrupt = now
                            ui.console.print(
                                Text(
                                    "(press Ctrl+C again or Ctrl+D to exit)",
                                    style=MUTED,
                                )
                            )
                        else:
                            ui.console.print(Text("(input cancelled)", style=MUTED))
                        buf = []
                        break
                    # The prompt box stays on screen after this line, so a clickable
                    # thinking block above it is no longer directly adjacent.
                    agent.last_reply_block = None
                    if line is None:
                        if not buf:
                            eof = True
                        break
                    if not buf:
                        if not line.strip():
                            break
                        last_interrupt = 0.0
                    if continues_on_next_line(line):
                        buf.append(line.rstrip()[:-1])
                        continue
                    buf.append(line)
                    break
                if eof:
                    return True
                if not buf:
                    continue
                text = "\n".join(buf).strip()
                if not text:
                    continue
            if not from_pending:
                ui.transcript.record((user_line(text),), {})
            landing_command = landing_prompt and (
                text.startswith("!")
                or (text.startswith("/") and not text.startswith("//"))
            )
            if landing_prompt and not landing_command:
                agent.landing_mode = False
            if text.startswith("!"):
                run_manual_command(agent, text[1:])
                continue
            if text.startswith("//"):
                text = text[1:]
            elif text.startswith("/"):
                command_name = text.split(maxsplit=1)[0].lower()
                if not handle_command(agent, text):
                    return False
                if not text.lower().startswith(("/history", "/tmp", "/notmp")):
                    agent.autosave_history()
                if (
                    landing_prompt
                    and agent.landing_mode
                    and ui.console.is_terminal
                    and command_name in _LANDING_REFRESH_COMMANDS
                ):
                    _reset_landing_view(agent, clear_transcript=True)
                continue
            agent.ask(text)
            queued = getattr(ui, "dock_queue", None)
            if queued:
                pending.extend(list(queued))
                queued.clear()
    finally:
        if use_editor:
            save_history_lines(history)
        elif interactive:
            save_history()
        if agent.history_store is not None:
            agent.history_store.cleanup_temp()
