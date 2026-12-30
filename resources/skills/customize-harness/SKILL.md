---
name: customize-harness
description: Reshape CustomHarness itself — change providers, models, skills, instructions, approval modes, CLI themes/palette/logo, tools, or commands, then verify the change.
---

# Customize CustomHarness

CustomHarness is a deliberately hackable coding agent. Almost everything is a plain file or a small Python module. When the user asks to customize it, make the change in the right place, verify it, and tell them what to restart.

## Where things live

- Installed program: `~/.local/share/agent-run/` (or `$PREFIX/share/agent-run/` on Termux/custom prefixes). Contains `agent-run.py` and the `agent_run/` package. If running from a git clone, that checkout is the source — edit it in `resources/`.
- Brand: `~/.config/agent-run/brand.json` holds the chosen `name` (the launcher command in `~/.local/bin/<name>`), `banner` (the block-letter header printed at startup), and `rc` (shell rc file with the managed alias block). Users change these with `<command> --customize` (`-c`), or edit the JSON directly. Implementation: `agent_run/brand.py`; block font and header printing: `agent_run/ui.py`.
- Config: `~/.run/config` (TOML; override with `RUN_CONFIG`). Created on first run or with `agent-run --init-config`.
- User skills: `~/.config/agent-run/skills/<name>/SKILL.md` or `~/.run/skills/<name>/SKILL.md`. Also `skills/`, `.run/skills/`, and `.opencode/skills/` inside any workspace.
- Updates: `/update` (alias `/upgrade`) downloads the latest GitHub branch archive, syncs runtime files and the bundled skill, and backs up the previous runtime to `~/.customharness/backups/updates/`. Implementation: `agent_run/updater.py` and `cmd_update` in `commands.py`; override with `CUSTOMHARNESS_REPO_URL` / `CUSTOMHARNESS_BRANCH`.
- Auth credentials: `~/.customharness/auth.json` (mode 600; override `CUSTOMHARNESS_AUTH_FILE` or `CUSTOMHARNESS_HOME`) stores API keys saved through the `/connect` mini-UI. Implementation: `agent_run/auth.py`; the picker/masked-input panels live in `agent_run/dialog.py`; connect/logout flows are `_interactive_connect` and `_interactive_logout` in `commands.py`.
- Input history: `~/.local/state/agent-run/history`.
- Conversation history: `~/.customharness/history/` (override with `CUSTOMHARNESS_HISTORY_DIR` or `CUSTOMHARNESS_HOME`). Auto-saved after each turn; `/history` lists/loads/deletes sessions, and `/history tmp` or `/tmp` switches to an ephemeral session under `/tmp/customharness/history/` that is removed on exit (`/history notmp` or `/notmp` disables tmp mode and returns to saved history). Implementation: `agent_run/history.py`, with autosave hooks in `agent.py` and command handlers in `commands.py`.

## Common requests → where to edit

- **Add or change a provider / model / alias / context length**: edit `~/.run/config`. Custom endpoints go under `[providers.<name>]` with `base_url`, `api_key` or `api_key_env`, optional `headers`, `extra_body`, `type = "openai" | "anthropic" | "ollama"`. Per-model overrides go under `[[models]]`. Provider defaults live in `agent_run/providers.py`.
- **Add a skill**: create `~/.config/agent-run/skills/<name>/SKILL.md` with `name:` and `description:` frontmatter and instructions in the body. The agent discovers it on the next turn.
- **Change standing instructions**: prefer `/system <text>` in the session or `-s "..."` on the command line. For a permanent built-in prompt change, edit `BASE_SYSTEM_PROMPT` in `agent_run/agent.py`.
- **Change approval behaviour**: `/mode` opens the centered picker (or `/mode ask|auto|read-only` / `/settings` → Approval mode) in the session (maps to `--yolo` / `--read-only` at startup). Mode handling lives in `agent_run/agent.py`.
- **Change the command name or banner header**: use `<command> --customize` (`-c`) — interactive, or `--name NAME --banner TEXT` non-interactively. That renames the launcher, updates the managed rc block, and saves `~/.config/agent-run/brand.json`. For behaviour changes (limits, validation, auto-derived banner), edit `agent_run/brand.py`.
- **Change the theme/UI**: built-in CLI themes live in `agent_run/theme.py` (`THEMES`, each with semantic tokens: `accent`, `violet`, `cyan`, `green`, `yellow`, `red`, `muted`, `gutter`, `think_gutter`, `text`, `code_theme`, `gradient`, plus name/label/description). The theme picker lives inside the `/settings` page (Theme row); `/settings theme <name>`, `--theme NAME`, or `CUSTOMHARNESS_THEME` also select one, and the choice is saved in `~/.config/agent-run/theme.json` (override `CUSTOMHARNESS_THEME_FILE`). Add a `Theme(...)` entry to `THEMES` to make a new palette selectable everywhere. Rendering lives in `agent_run/ui.py`: palette token defaults, `Gutter`, `StreamPreview`, `WaitingIndicator`, `thinking_header`, `output_header`, `assistant_header`, `user_line`, `tool_meta`, `tool_call_line`, `tool_status_line`, `tool_result_renderable` (category previews for reads, web search, fetch, grep, glob/list, subagents, ANSI command output), the block-letter font `LOGO_LETTERS`, and `logo_lines()`.
- **Add or change a command**: commands are defined in `agent_run/commands.py`; argument completion lives beside them (see `cmd_history` for `/history` and `/tmp`).
- **Change the streaming UI**: thinking/output live previews, spinner frames, and headers live in `agent_run/ui.py` (`StreamPreview`, `WaitingIndicator`, `thinking_header`, `output_header`); final reply layout and thinking measurement are in `agent_run/agent.py` (`build_reply_renderable`, `_measure_reply`). The editable bottom prompt dock used while responses stream and tools run is `agent_run/dock.py` (`PromptDock` reserves a scroll region, runs a raw input thread, queues normal messages on `ui.dock_queue`, and exposes `!command` shell commands drained by `Agent._drain_dock_shell_commands`; `ui.reserved_rows` keeps live previews above it). Provider streaming is consumed by a worker thread feeding a queue in `Agent._stream_assistant`, so the main loop drains dock commands and shell escapes every ~50 ms even before the model yields its first token. Keyboard input stays active during tool execution; `pause_input()`/`resume_input()` are used only around interactive approval/`ask_user` prompts, and the dock handles Ctrl+B through `set_background_callback()` while a foreground command runs. The inline slash-command palette used by both `edit_line` and `PromptDock` is built by `command_menu_matches()` and `render_command_menu()` in `agent_run/lineedit.py`; it includes a no-match state, exact-match priority, filtered mouse hit-testing, and resize preservation. The dock dynamically reserves menu rows above its input, supports filtering/arrows/Tab/Enter/Esc and mouse selection, and keeps the streaming preview height synchronized through `ui.reserved_rows`.
- **Change manual shell escape**: `!command` is handled by `run_manual_command` in `commands.py` (direct terminal commands when idle; captured output when the dock is active).
- **Change interactive dialogs**: centered modal pop-ups built on `_ModalSession` with `select_item` and `prompt_text` in `agent_run/dialog.py` power `/connect`, `/login`, `/logout`, `/disconnect`, `/model`, `/settings`, `/mode`, `/think`, and `/history`. Each modal sits centered over a dark backdrop with a bottom `esc close` action, mouse/arrow selection, and `open_modal`/`session=` support for nested pickers. `select_item(..., initial=value)` highlights the current entry, Ctrl+D twice on a picker row invokes the delete callback, and masked text inputs support bracketed paste. Layout dimensions are recomputed on every render so dialogs adapt to terminal resize/fullscreen changes; `agent_run/ui.py` exposes `terminal_size()` and the consoles ignore stale `COLUMNS`/`LINES` env values.
- **Prompt dock input**: normal text queues for the next turn, `!command` runs immediately, and typing `/` opens the same slash-command palette shown at the idle prompt. UI-safe slash commands (for example `/connect`, `/model`, `/logout`) run immediately while the response streams by temporarily yielding the screen (`agent_run/dock.py`, `Agent._drain_dock_commands`); Enter works even while the model is slow to yield. Conversation-changing slash commands are placed directly on the ordered `ui.dock_queue` so they run after the current turn in the order typed relative to normal queued messages.
- **History restore**: `Agent.load_payload` reconnects to the saved provider/base URL through `connect_agent` and applies the saved model; `/history` load and `/load` both use it and then call `Agent.print_transcript()` to reprint the saved user/assistant text. `/history show <id|#>` reads a snapshot via `SessionHistory.read_payload` and prints it without changing the active session. `/clear` clears the screen and conversation, returns to the centered landing title + input box, and keeps the provider/model.
- **Startup landing view**: `Agent.run()` prints the centered gradient title via `UI.print_logo(center=True)` and nothing else; the REPL's first `edit_line(..., landing=True)` draws the centered rounded input box directly beneath it (`_Editor._render_landing` in `agent_run/lineedit.py`). Submitting any non-empty line leaves landing mode and starts the regular transcript/session UI; the slash-command palette still opens from `/`. `/clear` resets `agent.landing_mode` and `ui.landing_top_row`. There is no startup session/context banner: `Agent.build_banner` was removed in V1.20, and landing hides the prompt status line.
- **Add or change a tool**: tool schemas and handlers are in `agent_run/tools.py` (filesystem, search, shell, jobs, web, ask, subagent, skill). `agent_run/jobs.py` handles background shells and subagents.

## Working safely

1. Read the current file before editing; keep a short backup of installed source if the user is experimenting (`cp file file.bak`).
2. Prefer config or a skill over source edits when that can do the job — upgrades and `--uninstall` are safer.
3. Never put API keys into source, skills, or chat output. Use `api_key_env` or the config file.
4. Verify Python edits with `python3 -m py_compile <file>` and, when possible, a quick non-interactive run:
   `python3 resources/agent-run.py --help` or `agent-run --version`.
5. If you edited the installed package at `~/.local/share/agent-run`, restart `agent-run` to pick up code changes (skills are reloaded live; config is read at startup).
6. Tell the user exactly which files changed and how to undo it.

## Example requests that should use this skill

- "Add a provider for my local vLLM server at http://127.0.0.1:8000/v1."
- "Write a skill that makes you always run the test suite before finishing."
- "Rename the command to kaliAgent and show a KALI AGENT banner at startup."
- "Change the accent colour to green and rename the logo tagline."
- "Add a new CLI theme called sunset and make `/settings theme sunset` switch to it."
- "Make tool output and thinking blocks easier to read."
- "Add a `/review` command that asks the model to review the current diff."
- "Set my default model and make edits ask for approval again."
