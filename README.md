# CustomHarness

**CustomHarness** (default command `agent-run`) is a fully user-customisable, Rich-powered terminal coding agent with streaming output, selectable CLI themes, tool approvals, background jobs, subagents, skills, and `@file` mentions. Works with local Ollama models and hosted platforms (OpenAI, Anthropic, OpenRouter, Gemini, DeepSeek, Groq, Mistral, xAI, Together, Fireworks, Perplexity, LM Studio) as well as any custom OpenAI-compatible API.

At install time you pick the command name it runs under (for example `kaliAgent`) and the block-letter banner shown in the startup landing title (for example `KALI AGENT`). Change either later with `<command> --customize` (`-c`).

## Requirements

- Python 3.11+ (`install.sh` checks for it, installs a newer interpreter with the system package manager — asking for your password via `sudo` when needed — or falls back to a per-user download with `uv`; pass `--no-python-install` to disable)
- [`rich`](https://github.com/Textualize/rich) (installed automatically by `install.sh` if missing)

Works on Linux, macOS, and Termux/Android. Pure standard library otherwise (no build step, no virtualenv required).

## Installation

```bash
git clone https://github.com/LuunoKimi/CustomHarness.git
cd CustomHarness
./install.sh
```

In a terminal the installer asks two questions (press Enter to accept the default shown):

```text
Customize your install — press Enter to accept the default.

  Command name [agent-run]: kaliAgent
  Banner header [KALI AGENT]:
```

It then:

1. Copies the program to `~/.local/share/agent-run` (or `$PREFIX/share/agent-run` on Termux).
2. Writes the `<command>` launcher (here `~/.local/bin/kaliAgent`) and saves the command name and banner header in `~/.config/agent-run/brand.json`.
3. Adds an alias for `<command>` (and a `PATH` entry) to `~/.bashrc` or `~/.zshrc`, based on your `$SHELL` (falls back to `~/.profile`).

Non-interactive installs and scripts can pass the answers directly:

```bash
./install.sh --name kaliAgent --banner "KALI AGENT"
./install.sh --no-prompt            # keep current values or the defaults
```

Reload your shell, then remove the clone:

```bash
source ~/.bashrc      # or: source ~/.zshrc
cd ..
rm -rf CustomHarness
```

Or let the installer remove the clone itself:

```bash
./install.sh --clean
```

### Installer options

| Option | Description |
| --- | --- |
| `--prefix DIR` | Install prefix (default: `$PREFIX` if set, else `~/.local`) |
| `--python CMD` | Python interpreter to use (default: best `python3.x` on `PATH`, preferring 3.11+) |
| `--no-python-install` | Do not try to install Python 3.11+ automatically when missing/too old |
| `--name NAME` | Command name to install (default: `agent-run`, or the saved name) |
| `--banner TEXT` | Banner header shown at startup (default: derived from `--name`, e.g. `KALI AGENT` for `kaliAgent`) |
| `--no-prompt` | Never ask; use `--name`/`--banner` or the current/default values |
| `--no-deps` | Skip the automatic `pip install rich` |
| `--clean` | Remove the cloned repository directory after installing |
| `--no-rc` | Do not edit any shell rc file |
| `--no-skills` | Do not install the bundled skills into `~/.config/agent-run/skills` |
| `--rc FILE` | Write the shell entry to `FILE` instead of auto-detecting |
| `--uninstall` | Remove the launcher, installed package, and shell rc entry (keeps config, history, brand settings, and skills) |

The installer is idempotent: re-running it replaces the managed `# >>> agent-run >>>` block instead of duplicating it, under whichever command name you choose.

## Quick start

The examples below use the default command name `agent-run`; substitute the name you installed (`kaliAgent`, `orbit`, …).

```bash
agent-run --init-config     # creates ~/.run/config
agent-run --customize       # change the command name and banner header (-c)
agent-run                   # start open, then use /connect inside
```

Connect directly from the command line:

```bash
agent-run --theme catppuccin      # pick a CLI color theme for this run
agent-run --provider ollama
agent-run --provider openai gpt-4o
agent-run --provider anthropic claude-sonnet-4-5
agent-run --provider openrouter anthropic/claude-sonnet-4
agent-run --provider gemini gemini-2.5-pro
agent-run --provider deepseek deepseek-chat
agent-run --provider custom my-model --base-url http://127.0.0.1:8000/v1
```

Inside the agent:

```text
/connect <provider> [model]   connect or switch provider (alias /login)
/connect custom my-model --base-url http://127.0.0.1:8000/v1
/model [name]                 open the centered model picker, or switch directly to a model name
/clear                        clear the screen and conversation, returning to the landing view (keeps provider/model)
/settings                     settings page: theme, approval mode, thinking, model, connection
/mode [ask|auto|read-only]    pick or set the approval mode for edits and commands
/think [auto|on|off]          pick or set model reasoning
/history                      browse saved conversations; /history tmp (or /tmp) for an ephemeral chat
/notmp                        disable tmp chat and return to saved history
/update                       fetch the latest version from GitHub and update this install
!ls                           run a shell command directly in the workspace (manual shell escape)
/help                         all commands; /exit or Ctrl+D quits
```

Startup shows a centered landing view: the centered gradient title, one centered input box, and an attached box directly beneath it with no labels — first the agent name (`Build` or `Plan`) separated by a dot from the model name and provider name (each in its own color). The start directory sits in its own compact box aligned to the left edge beneath the main box. `Build` can edit files and execute commands; `Plan` (read-only mode or tools disabled) can only plan and never executes mutating commands. The version badge sits in the bottom-right corner of the screen. Slash commands such as `/connect`, `/model`, `/settings`, or `/help` keep you on the landing view with updated details — a session starts only when you enter an actual prompt. `/clear` resets the conversation and returns to the landing view.

Prefix any input with `!` to run it as a shell command in the workspace without sending it to the model — for example `!git status`, `!ls -la`, or `!pytest -q`. The command inherits your terminal, works with continuations, and reports its exit status below its output. During a model response, `!command` runs immediately with captured output, while the model keeps working.

While the model thinks, the header shows an animated spinner and elapsed time; `Ctrl+T` expands or collapses the last thinking block, keeping the answer in its own section below. Mouse-wheel up or PageUp opens the in-app transcript scroll view; when scrolled above the latest line, a clickable `Latest message ↓` chip appears at the bottom right and returns to the live/currently generating response (click it, press End, or scroll back to the bottom).

The TUI is fully adaptive to terminal resizes and fullscreen toggles: Rich output, the line editor, prompt dock, pickers, and masked inputs all query the live terminal size, re-anchor their panels, and re-layout immediately on `SIGWINCH` (stale `COLUMNS`/`LINES` environment values are ignored).

While a response is running — including while tools are executing — the prompt box stays docked at the bottom of the terminal **and remains editable**; streaming thinking, output, tool calls, and the final reply scroll above it in a reserved scroll region. You can:

- type a normal message and press Enter — it is queued, shown in the prompt status (`queued 1`), and sent to the model automatically as soon as the current task finishes;
- type `!command` and press Enter — it runs immediately and its output appears above the dock while the model continues;
- type `/` — a polished slash-command palette opens above the dock, filters as you type, shows a no-match state instead of vanishing, ranks exact matches first, and supports ↑/↓, Page Up/Page Down, mouse wheel/click, Tab to insert, Enter to run, and Esc to dismiss exactly like the idle prompt;
- type a UI slash command such as `/connect` or `/model` — its picker opens immediately, then the dock and live response resume; conversation-changing commands are queued for the next turn in the same order they were typed alongside queued messages;
- keep editing or leave a draft — unfinished input is preserved and restored into the next prompt.

Provider streaming runs on a worker thread, so dock commands, shell escapes, and immediate slash commands are drained every ~50 ms even while waiting for a slow model's first token. The dock palette reserves its own rows above the prompt, scrolls transcript output up instead of erasing it, keeps its state across terminal resizes, clears its rows on dismissal, and adapts the live preview height while open. Both the idle editor and the dock share the same command-palette renderer (`agent_run/lineedit.py`), so labels, descriptions, exact-match priority, header counts, and control hints stay identical everywhere. Enter recognizes return, newline, application-keypad (`ESC O M`), and xterm (`ESC [ 13 ~`) encodings.

The dock’s input pauses briefly while tools/approval prompts run, then resumes automatically.

## Themes and terminal UI

CustomHarness ships with a real CLI theme system. Pick a palette in `/settings` → Theme, launch with `--theme NAME`, or set `CUSTOMHARNESS_THEME`:

| Theme | Look |
| --- | --- |
| `midnight` | Tokyo Night blues, violets, and crisp cyan highlights (default) |
| `catppuccin` | Soft pastel Catppuccin Mocha — calm and easy on the eyes |
| `dracula` | High-contrast purple, pink, and neon green |
| `nord` | Arctic blues and muted frost tones |
| `gruvbox` | Warm retro earth tones with bold orange accents |
| `synthwave` | Neon magenta, electric cyan, and deep violet glow |
| `matrix` | Phosphor green terminal with vivid contrast |
| `amber` | Warm monochrome amber for a classic terminal feel |

Inside the session, `/settings` opens a centered settings page; choose **Theme** to open the searchable palette picker. `/settings theme <name>` (and the legacy `/theme <name>`) switches instantly and saves the choice to `~/.config/agent-run/theme.json`; `/settings theme list` (or `/theme list`) prints the palette table with swatches. Aliases such as `tokyo`, `cat`, `neon`, `hacker`, and `crt` work too. Switching recolors the landing title and input box, prompt, status line, dialogs, tool cards, thinking blocks, and Markdown code highlighting without restarting. Use `--theme NAME` for a one-run override or set `CUSTOMHARNESS_THEME`; `NO_COLOR` still disables color output.

Every part of the transcript has its own visual language:

- **Thinking** — an animated starburst and elapsed timer while reasoning, then a compact `✻ thinking` marker and a dimmed vertical gutter; `Ctrl+T` expands or collapses the last block.
- **Responses** — a `◆ Response` header with a clean gutter and syntax-highlighted Markdown. Model answers, restored history transcripts, and user prompts are visually distinct.
- **Tool calls** — each tool gets an icon, friendly name, and semantic color (Bash, Read, Write/Edit, List/Glob/Grep, Web search/Fetch, Subagent, Skill, jobs), a compact argument summary, an animated `running …` line with elapsed time, and a clear `⎿ ✓/✗` result badge.
- **Command output** — ANSI colors are preserved while long output is clipped; errors use the theme's red gutter.
- **File reads** — line numbers are aligned and colored like an editor gutter next to the content.
- **Web search** — results render as numbered cards with a violet marker, cyan URL, and muted snippet.
- **Web fetch, grep, glob/list, subagents, and job output** — category-aware previews highlight URLs/headers, `path:line:` matches, directory entries, subagent session IDs, and clipped output counts.
- **Landing and prompt** — the startup landing centers the title, input box, and an attached label-free info box showing the agent (`Build`/`Plan`), model, and provider; the start directory is in its own left-aligned box underneath, and the version sits at the bottom right. There is no startup session/context banner. Once a session starts, the prompt shows model/usage/context/tokens and the version badge (with `/settings`, `/stats`, `/help`, and the status line carrying the detailed metadata); the persistent prompt dock keeps the same input box editable while the model streams and tools run.
- **Hover windows** — `/model`, `/connect`, `/disconnect`, `/mode`, `/think`, `/settings`, `/history`, `/update`, informational commands, and masked inputs open as small centered windows hovering over a faithful copy of the current page (the background stays visible instead of switching to a blank screen). Arrow keys and the mouse move through options, buttons are clickable, and standard modals keep the bottom action row with `esc close` (dimmed `esc`, bright `close`). Hover windows adapt to terminal resizes, and `/update` works immediately even while the model is generating.

Themes live in `resources/agent_run/theme.py` and expose semantic tokens (`accent`, `violet`, `cyan`, `green`, `yellow`, `red`, `muted`, `gutter`, `think_gutter`, `text`, `code_theme`, and a logo `gradient`). Add a palette there to make it selectable everywhere. Rendering primitives live in `resources/agent_run/ui.py`.

## Interactive modal UI

- `/connect` or `/login` (with no arguments) opens a centered searchable provider picker. Use ↑/↓ and Enter (or type to filter, or click an entry), pick a provider, edit the base URL when needed (custom endpoints), and paste an API key into the masked modal input. Keys are stored in `~/.customharness/auth.json` (mode 600), and the model picker opens with the current model highlighted — even when a model is already selected. `/connect` works while a response is streaming too: the picker opens immediately and the response resumes when you finish.
- `/model` (with no arguments) opens the same centered searchable model picker for the connected provider, with the current model highlighted — even when a model is already selected. `/model <name>` still switches directly. `/models` was merged into `/model` and removed.
- `/settings` opens the settings page with Theme, Approval mode, Thinking, Model, and Connection. Theme switching lives here; changing an option returns to the updated settings page.
- `/mode` and `/think` without arguments open centered option pickers for `ask`/`auto`/`read-only` and `auto`/`on`/`off`.
- `/clear` (or `/reset`) clears the whole screen and conversation, then returns to the centered landing title, input box, and attached details box like a fresh start while keeping the connected provider and model.
- `/logout` or `/disconnect` opens the centered connection/credentials picker. Selecting the active connection or a saved credential disconnects it; **Ctrl+D twice** on an entry permanently deletes its saved credential (and logs out if it is active).
- In `/connect`, **Ctrl+D twice** on a provider in the picker deletes its saved credential without connecting.
- Every modal has a bottom action row with `esc close` (`esc` dimmed, `close` bright white) that can be clicked or selected with the arrow keys. Pickers support Esc/Ctrl+C to close, type-to-filter, single-click selection, mouse wheel, and bracketed paste. Existing argument forms like `/connect openai gpt-4o` still work.

## Sessions and history

Conversations are saved automatically after each turn to `~/.customharness/history/` (readable JSON snapshots). Loading a session restores its conversation, provider connection, endpoint, and model together and **reprints the saved user/model messages** so you can read the previous chat. In a terminal, `/history` opens a session picker where Enter loads and displays the highlighted session and **Ctrl+D twice** deletes it. `/history list` prints the table instead; `/history show <id or #>` prints a saved conversation without switching to it:

| Command | What it does |
| --- | --- |
| `/history` | Open the session picker (Enter loads, Ctrl+D twice deletes) |
| `/history list` | Show storage mode, the current session, and saved conversations |
| `/history load <id or #>` | Resume a saved conversation from the list and reprint its user/model messages (prefixes work) |
| `/history show <id or #>` | Print a saved conversation's user/model messages without loading it |
| `/history delete <id or #>` | Delete a saved conversation |
| `/history save [title]` | Save the current conversation immediately, with an optional title |
| `/history new` | Start a fresh session |
| `/history tmp` or `/tmp` | Switch to a tmp session stored under `/tmp/customharness/history/` and removed on exit |
| `/history notmp` or `/notmp` | Disable tmp mode and save under `~/.customharness/history/`, migrating the current tmp session |
| `/history saved` | Alias for returning to persistent history and migrating the current tmp session |

The status line shows `history tmp` while tmp mode is active. You can override the storage folder with `CUSTOMHARNESS_HISTORY_DIR` (or the base folder with `CUSTOMHARNESS_HOME`). The `/save` and `/load` commands still work for explicit JSON files.

## Updating

Run `/update` (or `/upgrade`) inside the agent — it opens a hover window immediately, even while the model is generating. It checks GitHub in the background; when an update exists the window shows **New Update Found** with `New version Vx.xx found` and clickable `cancel` / `update` buttons. Choosing `update` applies the update inside the same window and then shows a **Restart Required** prompt with `cancel` / `restart` buttons. Choosing `restart` re-execs the harness in place; restarting later manually works too.

A successful update is backed up to `~/.customharness/backups/updates/` and records a one-time **What's New** hover window with the changed files on the next launch. Closing that window (or pressing Esc) permanently dismisses it. Your config, conversation history, and custom skills are untouched. For forks or branches, set `CUSTOMHARNESS_REPO_URL` (for example `https://github.com/you/CustomHarness`) and optionally `CUSTOMHARNESS_BRANCH`.

## Providers

| Provider | Key | Default endpoint |
| --- | --- | --- |
| `ollama` | — | `http://127.0.0.1:11434` (native API) |
| `openai` | `OPENAI_API_KEY` | `https://api.openai.com/v1` |
| `anthropic` | `ANTHROPIC_API_KEY` | `https://api.anthropic.com/v1` (native Messages API) |
| `openrouter` | `OPENROUTER_API_KEY` | `https://openrouter.ai/api/v1` |
| `gemini` | `GEMINI_API_KEY` | `https://generativelanguage.googleapis.com/v1beta/openai` |
| `deepseek` | `DEEPSEEK_API_KEY` | `https://api.deepseek.com/v1` |
| `groq` | `GROQ_API_KEY` | `https://api.groq.com/openai/v1` |
| `mistral` | `MISTRAL_API_KEY` | `https://api.mistral.ai/v1` |
| `xai` | `XAI_API_KEY` | `https://api.x.ai/v1` |
| `together` | `TOGETHER_API_KEY` | `https://api.together.xyz/v1` |
| `fireworks` | `FIREWORKS_API_KEY` | `https://api.fireworks.ai/inference/v1` |
| `perplexity` | `PERPLEXITY_API_KEY` | `https://api.perplexity.ai` |
| `lmstudio` | — | `http://127.0.0.1:1234/v1` |
| `custom` | `CUSTOM_API_KEY` (optional) | set with `--base-url` or config |

Aliases: `claude` → `anthropic`, `google` → `gemini`, `openai-compatible` → `custom`.

Each provider also supports `<PROVIDER>_BASE_URL` and `<PROVIDER>_MODEL` environment variables (for example `OPENAI_BASE_URL`, `OPENAI_MODEL`; Ollama uses `OLLAMA_HOST`, `OLLAMA_MODEL`, `OLLAMA_API_KEY`). API keys can be set in the environment, in the config file, or entered when prompted on `/connect`.

## Custom OpenAI-compatible APIs

Any provider name you define under `[providers.<name>]` in `~/.run/config` becomes a provider. Unknown names default to `type = "openai"` and work with vLLM, llama.cpp server, LiteLLM, LM Studio, Ollama's `/v1` endpoint, or any SaaS with an OpenAI-compatible API:

```toml
# ~/.run/config
provider = "myapi"      # optional startup default
model = "my-model"

[providers.myapi]
label = "My API"
base_url = "https://api.example.com/v1"
api_key = "sk-..."      # or api_key_env = "MYAPI_API_KEY"

# Optional extras:
# type = "openai"       # "openai" (default), "anthropic", or "ollama"
# requires_api_key = true
# headers = { "X-Custom-Header" = "value" }
# extra_body = { "some_flag" = true }
# append_v1 = false     # don't auto-append /v1 when base_url has no path
```

Then use it:

```bash
agent-run --provider myapi my-model
# or inside the agent:
/connect myapi my-model
```

A local OpenAI-compatible server without an API key:

```toml
[providers.local]
base_url = "http://127.0.0.1:8000/v1"
requires_api_key = false
```

Models that a server does not list can still be added or annotated with `[[models]]`:

```toml
[[models]]
provider = "myapi"
name = "my-local-model"
alias = "local"
context_length = 128000
capabilities = ["tools", "thinking"]
description = "custom model entry"
```

## Make it yours

CustomHarness is built to be reshaped. Every meaningful part of the agent is plain files you control:

- **Command name and banner** — run `<command> --customize` (or `-c`) to prompt for a new command name and startup banner, or pass flags directly: `kaliAgent -c --name novaAgent --banner "NOVA AGENT"`. Renaming rewrites the launcher and updates the managed shell rc alias. Built-in Python data type names such as `int`, `str`, and `list` are rejected as command names. Values live in `~/.config/agent-run/brand.json`; you can also edit that file by hand.
- **Providers and models** — edit `~/.run/config` to set endpoints, keys, custom `[providers.<name>]` APIs, model aliases, context lengths, and capabilities. Use any OpenAI-compatible or Anthropic-compatible endpoint.
- **Skills** — drop a `SKILL.md` in `skills/`, `.run/skills/`, `~/.run/skills/`, or `~/.config/agent-run/skills/`. The agent discovers it and loads it with the `skill` tool when a task matches.
- **Instructions** — add standing instructions with `/system <text>` or `agent-run -s "..."`; switch approval behaviour with `/mode ask|auto|read-only`.
- **Generation and UI** — tune `/options`, `/think`, `/mode`, and `/settings`; switch palettes in `/settings` → Theme; tweak palettes in `resources/agent_run/theme.py`, rendering in `resources/agent_run/ui.py`, or the block-letter font and commands in the Python source (`resources/agent_run/brand.py`).
- **Use AI to customise it** — because CustomHarness is a coding agent, you can point it at its own files (`agent-run --cwd ~`) and ask it to write a skill, rewrite your instructions, add a provider, or change the UI. You get the change without editing code by hand. The installer also drops the bundled `customize-harness` skill into `~/.config/agent-run/skills/`, so you can just ask: *“use the customize-harness skill to add a provider for my local vLLM server.”*

## Configuration

- Config file: `~/.run/config` (override with `RUN_CONFIG=/path/to/config`). Plain TOML, created with a commented template on first run or via `agent-run --init-config`.
- Brand: `~/.config/agent-run/brand.json` holds the installed command name, startup banner header, and the shell rc file that carries the managed alias block. Change it with `<command> --customize` or edit the JSON directly.
- Theme: `~/.config/agent-run/theme.json` stores the active CLI palette chosen in `/settings` (or with `--theme`; override the path with `CUSTOMHARNESS_THEME_FILE`).
- Auth credentials: `~/.customharness/auth.json` (mode 600) stores API keys pasted through the `/connect` UI; override with `CUSTOMHARNESS_AUTH_FILE` or `CUSTOMHARNESS_HOME`.
- Input history: `~/.local/state/agent-run/history` (or `$XDG_STATE_HOME/agent-run/history`).
- Conversation history: `~/.customharness/history/` auto-saves interactive chats; tmp sessions live in `/tmp/customharness/history/` and are deleted on exit. Override with `CUSTOMHARNESS_HISTORY_DIR` or `CUSTOMHARNESS_HOME`.
- Skills: `skills/<name>/SKILL.md`, `.run/skills/<name>/SKILL.md`, `.opencode/skills/` in the workspace, or `~/.run/skills/<name>/SKILL.md`.

Global environment overrides:

- `AGENT_RUN_PROVIDER` — provider to connect at startup
- `AGENT_RUN_MODEL` — model used for the startup connection
- `RUN_CONFIG` — config file path
- `CUSTOMHARNESS_HISTORY_DIR` — conversation history directory (default `~/.customharness/history`)
- `CUSTOMHARNESS_HOME` — base directory for CustomHarness data (default `~/.customharness`)
- `CUSTOMHARNESS_REPO_URL` — GitHub repository used by `/update` (default `https://github.com/LuunoKimi/CustomHarness`)
- `CUSTOMHARNESS_BRANCH` — branch fetched by `/update` (default `main`)
- `CUSTOMHARNESS_UPDATE_NOTICE` — path to the pending one-time What's New notice (default `~/.config/agent-run/update_notice.json`)
- `CUSTOMHARNESS_AUTH_FILE` — credential store path (default `~/.customharness/auth.json`)
- `CUSTOMHARNESS_THEME` — CLI theme name (`midnight`, `catppuccin`, `dracula`, `nord`, `gruvbox`, `synthwave`, `matrix`, `amber`); overrides the saved `/settings` theme choice
- `CUSTOMHARNESS_THEME_FILE` — path to the saved theme preference (default `~/.config/agent-run/theme.json`)
- `NO_COLOR` — disable colored output

## Uninstall

From a clone of the repository:

```bash
git clone https://github.com/LuunoKimi/CustomHarness.git
cd CustomHarness
./install.sh --uninstall
```

This removes the launcher (whatever command name you chose), `PREFIX/share/agent-run`, and the `# >>> agent-run >>>` rc block. Your config (`~/.run/config`), history, brand settings (`~/.config/agent-run/brand.json`), and skills are kept. If you no longer have the clone, delete the installed files manually:

```bash
# use the "name" value from ~/.config/agent-run/brand.json if you renamed the command
rm -f ~/.local/bin/kaliAgent
rm -rf ~/.local/share/agent-run
# then remove the "# >>> agent-run >>>" ... "# <<< agent-run <<<" block from your shell rc file
```

## Repository layout

```text
README.md                project overview and usage
install.sh               per-user installer with shell rc and skill setup
resources/
  agent-run.py           entry script
  agent_run/
    cli.py               command-line interface
    brand.py             command name, banner header, launcher/rc management, --customize
    agent.py             coding-agent loop, tools, approvals, autosave hooks
    history.py           conversation snapshots, /history list/load/delete, /tmp sessions
    auth.py              ~/.customharness/auth.json credential store for the connect UI
    dialog.py            inline searchable picker and masked input panels (Ctrl+D twice delete)
    dock.py              persistent bottom prompt dock while a response is streaming
    updater.py           GitHub archive fetch, backup, and in-place runtime update
    providers.py         Ollama, Anthropic, and OpenAI-compatible providers
    tools.py             file, search, shell, job, web, ask, subagent, skill tools
    jobs.py              background shell commands and subagent jobs
    web.py               web_search and web_fetch
    skills.py            skill discovery/loading (SKILL.md frontmatter)
    mentions.py          @path file attachment expansion
    commands.py          slash commands, completion, REPL
    lineedit.py          raw-mode line editor with inline menus
    config.py            ~/.run/config (TOML) loading and template
    theme.py             built-in color themes, theme persistence, live palette sync
    ui.py                Rich consoles, logo, tool cards, headers, live previews
  skills/
    customize-harness/   bundled skill for AI-driven self-customisation
  requirements.txt       Python dependency list (rich)
  LICENSE                MIT license
```

## License

MIT — see [LICENSE](resources/LICENSE).
