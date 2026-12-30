"""Command-line entry point for agent-run."""

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path
from typing import Any

from . import __version__
from .agent import Agent
from .brand import load_brand, run_customize
from .commands import connect_agent, print_model_table
from .config import config_path, ensure_config, load_config
from .providers import ProviderError, make_provider, provider_names
from .theme import resolve_name as resolve_theme_name, theme_choices_text
from .ui import UI


def build_parser() -> argparse.ArgumentParser:
    name = load_brand().name
    parser = argparse.ArgumentParser(
        prog=name,
        description=(
            "A Rich-powered terminal coding agent for Ollama, OpenAI, Anthropic, "
            "OpenRouter, Gemini, DeepSeek, Groq, Mistral, xAI, and any "
            "OpenAI-compatible API. Starts open; connect with /connect inside."
        ),
        epilog=(
            "examples:\n"
            f"  {name}                                      start open, then /connect inside\n"
            f"  {name} --provider ollama                    connect to Ollama (choose with /model)\n"
            f"  {name} --provider openai gpt-4o             connect and start coding\n"
            f"  {name} --provider anthropic claude-sonnet-4-5 --yolo\n"
            f"  {name} --provider openrouter anthropic/claude-sonnet-4\n"
            f"  {name} --provider deepseek deepseek-chat --list\n"
            f"  {name} --provider ollama -p 'summarize this repo' --yolo\n"
            f"  {name} --provider custom my-model --base-url http://127.0.0.1:8000/v1\n"
            f"  {name} --provider myapi my-model            provider from [providers.myapi] in config\n"
            f"  {name} --init-config                        create ~/.run/config\n"
            f"  {name} --customize                          change the command name and banner header\n"
            "\n"
            "inside the agent:\n"
            "  /connect [provider] [model]   connect: opens the provider/API-key picker when no args (alias: /login)\n"
            "  /settings                    settings page: theme, approval mode, thinking, model, connection\n"
            "  /logout                       disconnect/credentials picker (alias: /disconnect)\n"
            "  /model                        open the model picker (works even when a model is selected)\n"
            "  /clear                        clear the screen and conversation, return to the landing view\n"
            "  /history                      session picker (Enter loads chat + provider/model, prints transcript; Ctrl+D twice deletes)\n"
            "  /update                       fetch the latest version from GitHub and update this install\n"
            "  !<shell command>              run a shell command directly in the workspace\n"
            "  /help                         all commands; /exit or Ctrl+D quits\n"
            "\n"
            "config:\n"
            "  ~/.run/config   TOML created on first run: built-in provider endpoints and keys,\n"
            "                   custom [providers.<name>] APIs, startup provider/model, [[models]]\n"
            f"  ~/.config/agent-run/brand.json   command name and banner header (--customize)\n"
            "  ~/.config/agent-run/theme.json   saved CLI color theme (/settings → Theme)\n"
            "  ~/.customharness/history/        auto-saved conversation history (tmp: /tmp/customharness/history)\n"
            "  RUN_CONFIG      override the config file path\n"
            "\n"
            "environment:\n"
            "  AGENT_RUN_PROVIDER   provider to connect at startup (overrides config)\n"
            "  AGENT_RUN_MODEL      model to use when connecting at startup\n"
            "  OLLAMA_HOST, OLLAMA_MODEL, OLLAMA_API_KEY\n"
            "  OPENAI_API_KEY, OPENAI_BASE_URL, OPENAI_MODEL\n"
            "  ANTHROPIC_API_KEY, ANTHROPIC_BASE_URL, ANTHROPIC_MODEL\n"
            "  OPENROUTER_API_KEY, OPENROUTER_BASE_URL, OPENROUTER_MODEL\n"
            "  GEMINI_API_KEY, DEEPSEEK_API_KEY, GROQ_API_KEY, MISTRAL_API_KEY, ...\n"
            "  CUSTOMHARNESS_HISTORY_DIR  override ~/.customharness/history\n"
            "  CUSTOMHARNESS_REPO_URL     GitHub repo used by /update (default: LuunoKimi/CustomHarness)\n"
            "  CUSTOMHARNESS_AUTH_FILE    credential store path (default: ~/.customharness/auth.json)\n"
            f"  CUSTOMHARNESS_THEME        color theme: {theme_choices_text()}\n"
            "  NO_COLOR              disable colored output"
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument(
        "model",
        nargs="?",
        help="model name for the startup connection (optional; requires --provider)",
    )
    parser.add_argument("-m", "--model", dest="model_opt", default=None, help="model name (same as the positional argument)")
    parser.add_argument(
        "--provider",
        default=None,
        help=(
            f"connect to a provider at startup: {', '.join(provider_names())} "
            "(plus any [providers.<name>] from config; default: $AGENT_RUN_PROVIDER, "
            "config provider, otherwise start open and use /connect)"
        ),
    )
    parser.add_argument(
        "--base-url", "--host",
        dest="base_url",
        default=None,
        help="provider API base URL for the startup connection (defaults: config, then the provider's *_BASE_URL / OLLAMA_HOST env var; required for custom endpoints)",
    )
    parser.add_argument("--api-key", dest="api_key", default=None, help="API key for the startup connection (defaults: config, then the provider's environment variable)")
    parser.add_argument(
        "-s", "--system",
        default=None,
        help="extra instructions appended to the built-in coding agent system prompt",
    )
    parser.add_argument(
        "--cwd",
        default=".",
        help="workspace directory the agent may read and edit (default: current directory)",
    )
    mode_group = parser.add_mutually_exclusive_group()
    mode_group.add_argument(
        "--yolo",
        action="store_true",
        help="auto-approve all tool calls, including file edits and commands",
    )
    mode_group.add_argument(
        "--read-only",
        action="store_true",
        help="block all file edits and command execution",
    )
    parser.add_argument("--no-tools", action="store_true", help="disable workspace tools (plain chat mode)")
    parser.add_argument("--no-clear", action="store_true", help="do not clear the screen at startup")
    parser.add_argument("--max-steps", type=int, default=24, help="maximum tool steps per user turn (default: 24)")
    parser.add_argument("-p", "--prompt", default=None, help="run one prompt non-interactively and exit")
    parser.add_argument(
        "--think",
        choices=("auto", "on", "off"),
        default="auto",
        help="request and display model thinking: auto (model default), on, off",
    )
    parser.add_argument(
        "--show-thinking",
        action="store_true",
        help="show thinking text even when output is not a terminal",
    )
    parser.add_argument("--temperature", type=float, default=None, help="sampling temperature")
    parser.add_argument("--top-p", type=float, dest="top_p", default=None, help="nucleus sampling top_p")
    parser.add_argument("--num-ctx", type=int, dest="num_ctx", default=None, help="context window size (Ollama)")
    parser.add_argument("--num-predict", type=int, dest="num_predict", default=None, help="max tokens to generate")
    parser.add_argument("--seed", type=int, default=None, help="random seed")
    parser.add_argument(
        "--timeout",
        type=float,
        default=600.0,
        help="socket timeout in seconds for server requests (default: 600)",
    )
    parser.add_argument("--list", action="store_true", help="list models for the given provider and exit")
    parser.add_argument(
        "--init-config",
        action="store_true",
        help="create ~/.run/config with the default template (if missing) and exit",
    )
    parser.add_argument(
        "-c",
        "--customize",
        action="store_true",
        help="change the banner header and the command name used to launch the agent",
    )
    parser.add_argument(
        "--name",
        "--command",
        dest="customize_name",
        default=None,
        metavar="COMMAND",
        help="with --customize: new command name, e.g. nova (skips the prompt)",
    )
    parser.add_argument(
        "--banner",
        dest="customize_banner",
        default=None,
        metavar="TEXT",
        help="with --customize: new banner header, e.g. 'NOVA AGENT' (skips the prompt)",
    )
    parser.add_argument(
        "--theme",
        default=None,
        metavar="NAME",
        help=(
            "CLI color theme for this run: "
            f"{theme_choices_text()} (default: saved /settings theme choice, else midnight)"
        ),
    )
    parser.add_argument("--no-color", action="store_true", help="disable colored output")
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    if args.customize:
        return run_customize(args.customize_name, args.customize_banner)
    if args.customize_name is not None or args.customize_banner is not None:
        parser.error("--name and --banner can only be used with --customize")

    selected_theme: str | None = None
    if args.theme is not None:
        try:
            selected_theme = resolve_theme_name(args.theme)
        except ValueError as exc:
            parser.error(str(exc))
    ui = UI(no_color=args.no_color, theme=selected_theme)

    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is not None:
            try:
                reconfigure(errors="replace")
            except (ValueError, OSError):
                pass

    if args.init_config:
        path, created = ensure_config()
        if created:
            ui.ok(f"created {path}")
        else:
            ui.note(f"config already exists: {path}")
        ui.note("edit it to add provider keys, endpoints, a default model, and custom models")
        return 0

    config = load_config()
    if config.error:
        ui.warn(config.error)

    provider_name = (
        args.provider
        or os.environ.get("AGENT_RUN_PROVIDER")
        or config.provider
        or ""
    ).strip().lower()
    requested = (
        args.model_opt or args.model or os.environ.get("AGENT_RUN_MODEL") or ""
    ).strip()
    if not requested and provider_name and provider_name == config.provider:
        requested = config.model.strip()

    if args.list:
        if not provider_name:
            ui.print_error(
                f"--list needs a provider — pass --provider {'|'.join(provider_names(config))} "
                f"(or set AGENT_RUN_PROVIDER or provider in {config_path()})"
            )
            return 2
        try:
            eff_base = args.base_url if args.base_url is not None else config.base_url(provider_name)
            eff_key = args.api_key if args.api_key is not None else config.api_key(provider_name)
            provider = make_provider(
                provider_name,
                base_url=eff_base,
                api_key=eff_key,
                timeout=args.timeout,
                settings=config.provider_settings(provider_name),
                model_overrides=config.models_for(provider_name),
                config=config,
            )
            models = provider.list_models()
        except ProviderError as exc:
            ui.print_error(str(exc))
            return 2
        print_model_table(ui, models, provider=provider.name)
        return 0

    workspace = Path(args.cwd).expanduser().resolve()
    if not workspace.is_dir():
        ui.print_error(f"workspace directory not found: {args.cwd}")
        return 1

    if requested and not provider_name:
        ui.print_error(
            f"a model was given without a provider — add --provider {'|'.join(provider_names(config))}, "
            "or start with no arguments and use /connect inside the agent"
        )
        return 1

    options: dict[str, Any] = {}
    for key in ("temperature", "num_ctx", "top_p", "num_predict", "seed"):
        value = getattr(args, key)
        if value is not None:
            options[key] = value

    think = {"auto": None, "on": True, "off": False}[args.think]
    extra_system = (
        args.system.strip()
        if isinstance(args.system, str) and args.system.strip()
        else None
    )
    mode = "auto" if args.yolo else ("read-only" if args.read_only else "ask")

    try:
        os.chdir(workspace)
    except OSError as exc:
        ui.print_error(f"cannot enter workspace {workspace}: {exc}")
        return 1

    # Start open: no provider, no model. Explicit --provider / env connects below.
    agent = Agent(
        None,
        "",
        ui,
        workspace,
        options=options,
        think=think,
        show_thinking=args.show_thinking,
        extra_system=extra_system,
        mode=mode,
        tools_enabled=not args.no_tools,
        max_steps=args.max_steps,
        no_clear=args.no_clear,
        timeout=args.timeout,
        config=config,
    )

    if provider_name:
        connected = connect_agent(
            agent,
            provider_name,
            requested,
            base_url=args.base_url,
            api_key=args.api_key,
        )
        if not connected:
            return 1

    if args.prompt is not None:
        if not args.prompt.strip():
            ui.print_error("--prompt requires non-empty text")
            return 1
        if agent.provider is None:
            ui.print_error(
                f"--prompt needs a provider — pass --provider {'|'.join(provider_names(config))} "
                "(or set AGENT_RUN_PROVIDER)"
            )
            return 1
        if not agent.model:
            ui.print_error(
                "no model selected — pass a model name, or set AGENT_RUN_MODEL / the provider's model env var"
            )
            return 1
        try:
            agent.ask(args.prompt)
        finally:
            agent.jobs.shutdown()
        return 0

    agent.run()
    return 0
