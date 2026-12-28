#!/usr/bin/env python3
"""agent-run.py — entry point for the agent-run coding agent platform.

The implementation lives in the sibling ``agent_run`` package:

    agent_run/cli.py        command-line interface
    agent_run/agent.py      coding-agent loop, tools, approvals, history
    agent_run/providers.py  Ollama, Anthropic, and OpenAI-compatible providers
    agent_run/tools.py      file, search, shell, job, web, ask, subagent, skill tools
    agent_run/jobs.py       background shell commands and subagent jobs
    agent_run/web.py        web_search and web_fetch (stdlib HTTP + HTML parsing)
    agent_run/skills.py     skill discovery/loading (SKILL.md frontmatter)
    agent_run/mentions.py   @path file attachment expansion for user messages
    agent_run/commands.py   slash commands, completion, file/@ mentions, REPL
    agent_run/lineedit.py   raw-mode line editor with inline menus, clickable thinking, Ctrl+B watcher
    agent_run/config.py     ~/.run/config (TOML) loading and template creation
    agent_run/ui.py         Rich consoles, logo, palette and live previews

Install for the current user with ``sh install.sh`` (adds an ``agent-run``
command under ~/.local/bin, or $PREFIX/bin on Termux).
Run ``./agent-run.py --help`` for usage, or type ``/help`` inside the agent.
"""

import sys
from pathlib import Path

try:
    from agent_run.cli import main
except ImportError as exc:  # pragma: no cover - missing dependency path
    if "rich" in str(exc).lower():
        sys.stderr.write(
            "agent-run needs the 'rich' package.\n"
            "Install it with:  python3 -m pip install rich\n"
        )
        raise SystemExit(1)
    if isinstance(exc, ModuleNotFoundError) and exc.name == "agent_run":
        # Allow running from another working directory: add script dir to sys.path.
        sys.path.insert(0, str(Path(__file__).resolve().parent))
        from agent_run.cli import main
    else:
        raise


if __name__ == "__main__":
    sys.exit(main())
