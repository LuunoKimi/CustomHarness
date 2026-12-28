#!/bin/sh
# Install agent-run for the current user (or under a custom prefix).
#
# Default prefix: $PREFIX when set (Termux sets this to its usr directory),
# otherwise $HOME/.local. The program is copied to PREFIX/share/agent-run, an
# `agent-run` launcher is written to PREFIX/bin, and an `agent-run` alias plus
# PATH entry is added to your shell rc file (~/.bashrc, ~/.zshrc, ~/.profile).
# The cloned repository is not needed after installation and can be removed.

set -eu

SCRIPT_DIR=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd -P)

usage() {
    cat <<'EOF'
Usage: sh install.sh [options]

Installs agent-run for the current user and adds `agent-run` to your shell
rc file (~/.bashrc or ~/.zshrc based on $SHELL, else ~/.profile).

Options:
  --prefix DIR     install prefix (default: $PREFIX if set, else $HOME/.local)
  --python CMD     Python interpreter to use (default: python3)
  --no-deps        skip the automatic pip install of the 'rich' dependency
  --uninstall      remove the installed program and shell rc entry
                   (keeps config, history, and skills)
  --clean          remove the cloned repository directory after installing
  --no-rc          do not edit any shell rc file
  --no-skills      do not install the bundled skills into ~/.config/agent-run/skills
  --rc FILE        write the shell entry to FILE instead of auto-detecting
  -h, --help       show this help

Layout:
  PREFIX/bin/agent-run            command-line launcher
  PREFIX/share/agent-run/         Python package and entry script
  ~/.config/agent-run/skills/     bundled skills (customize-harness)

After installing, reload your shell (or open a new terminal) and run
`agent-run --help` or `agent-run --init-config`.
Your config lives at ~/.run/config and is created automatically on first run.
EOF
}

die() {
    echo "install.sh: error: $*" >&2
    exit 1
}

PREFIX_OPT=""
PYTHON_ARG=""
UNINSTALL=0
NO_DEPS=0
CLEAN=0
NO_RC=0
NO_SKILLS=0
RC_OPT=""

while [ $# -gt 0 ]; do
    case "$1" in
        --prefix)
            [ $# -ge 2 ] || die "--prefix needs a directory"
            PREFIX_OPT=$2
            shift 2
            ;;
        --prefix=*)
            PREFIX_OPT=${1#*=}
            shift
            ;;
        --python)
            [ $# -ge 2 ] || die "--python needs a command or path"
            PYTHON_ARG=$2
            shift 2
            ;;
        --python=*)
            PYTHON_ARG=${1#*=}
            shift
            ;;
        --rc)
            [ $# -ge 2 ] || die "--rc needs a file path"
            RC_OPT=$2
            shift 2
            ;;
        --rc=*)
            RC_OPT=${1#*=}
            shift
            ;;
        --no-deps)
            NO_DEPS=1
            shift
            ;;
        --uninstall)
            UNINSTALL=1
            shift
            ;;
        --clean)
            CLEAN=1
            shift
            ;;
        --no-rc)
            NO_RC=1
            shift
            ;;
        --no-skills)
            NO_SKILLS=1
            shift
            ;;
        -h|--help)
            usage
            exit 0
            ;;
        *)
            die "unknown option: $1 (try --help)"
            ;;
    esac
done

[ -n "${HOME:-}" ] || die "HOME is not set"

if [ -n "$PREFIX_OPT" ]; then
    PREFIX_DIR=$PREFIX_OPT
elif [ -n "${PREFIX:-}" ]; then
    PREFIX_DIR=$PREFIX
else
    PREFIX_DIR=$HOME/.local
fi

# Remove trailing slashes (except for "/").
while [ "$PREFIX_DIR" != "/" ] && [ "${PREFIX_DIR%/}" != "$PREFIX_DIR" ]; do
    PREFIX_DIR=${PREFIX_DIR%/}
done
[ -n "$PREFIX_DIR" ] || die "install prefix is empty"

BIN_DIR="$PREFIX_DIR/bin"
SHARE_DIR="$PREFIX_DIR/share/agent-run"
LAUNCHER="$BIN_DIR/agent-run"

PY=""
PY_PATH=""

find_python() {
    require_version=$1
    candidate=""
    if [ -n "$PYTHON_ARG" ]; then
        candidate=$PYTHON_ARG
    elif [ -n "${PYTHON:-}" ]; then
        candidate=$PYTHON
    else
        for name in python3 python; do
            if command -v "$name" >/dev/null 2>&1; then
                candidate=$name
                break
            fi
        done
    fi
    [ -n "$candidate" ] || return 1
    if ! command -v "$candidate" >/dev/null 2>&1 && [ ! -x "$candidate" ]; then
        return 1
    fi
    if ! "$candidate" -c 'import sys' >/dev/null 2>&1; then
        return 1
    fi
    if [ "$require_version" = 1 ]; then
        if ! "$candidate" -c 'import sys; raise SystemExit(0 if sys.version_info >= (3, 11) else 1)'; then
            found=$("$candidate" -c 'import sys; print(".".join(map(str, sys.version_info[:3])))' 2>/dev/null || echo unknown)
            die "Python 3.11 or newer is required (found $found); pass --python to choose another interpreter"
        fi
    fi
    PY=$candidate
    PY_PATH=$("$candidate" -c 'import sys; print(sys.executable)') || return 1
    return 0
}

# Pick the shell rc file: zsh -> ~/.zshrc, bash -> ~/.bashrc, else ~/.profile.
detect_rc_file() {
    if [ -n "$RC_OPT" ]; then
        printf '%s\n' "$RC_OPT"
        return
    fi
    if [ -n "${AGENT_RUN_RC:-}" ]; then
        printf '%s\n' "$AGENT_RUN_RC"
        return
    fi
    shell_name=""
    if [ -n "${SHELL:-}" ]; then
        shell_name=$(basename "$SHELL" 2>/dev/null || printf '%s' "$SHELL")
    fi
    case "$shell_name" in
        zsh)
            if [ -n "${ZDOTDIR:-}" ]; then
                printf '%s/.zshrc\n' "$ZDOTDIR"
            else
                printf '%s/.zshrc\n' "$HOME"
            fi
            ;;
        bash)
            printf '%s/.bashrc\n' "$HOME"
            ;;
        *)
            if [ -f "$HOME/.zshrc" ] && [ ! -f "$HOME/.bashrc" ]; then
                printf '%s/.zshrc\n' "$HOME"
            elif [ -f "$HOME/.bashrc" ]; then
                printf '%s/.bashrc\n' "$HOME"
            elif [ -f "$HOME/.zshrc" ]; then
                printf '%s/.zshrc\n' "$HOME"
            else
                printf '%s/.profile\n' "$HOME"
            fi
            ;;
    esac
}

update_rc_file() {
    rc_file=$1
    "$PY_PATH" - "$rc_file" "$BIN_DIR" "$LAUNCHER" <<'PYEOF'
import shlex
import sys
from pathlib import Path

rc_path, bin_dir, launcher = sys.argv[1:4]
path = Path(rc_path).expanduser()
start = "# >>> agent-run >>>"
end = "# <<< agent-run <<<"
try:
    text = path.read_text(encoding="utf-8")
except OSError:
    text = ""
kept = []
skipping = False
for line in text.splitlines():
    stripped = line.strip()
    if stripped == start:
        skipping = True
        continue
    if skipping:
        if stripped == end:
            skipping = False
        continue
    kept.append(line)
while kept and not kept[-1].strip():
    kept.pop()
escaped_bin = bin_dir.replace("\\", "\\\\").replace('"', '\\"')
block = [
    start,
    "# Managed by the agent-run installer. Remove this block to uninstall.",
    'case ":$PATH:" in',
    f'    *:"{escaped_bin}":*) ;;',
    f"    *) export PATH={shlex.quote(bin_dir)}:\"$PATH\" ;;",
    "esac",
    f"alias agent-run={shlex.quote(launcher)}",
    end,
]
if kept:
    kept.append("")
kept.extend(block)
try:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(kept) + "\n", encoding="utf-8")
except OSError as exc:
    sys.stderr.write(f"warning: could not update {path}: {exc}\n")
    raise SystemExit(1)
PYEOF
}

remove_rc_block() {
    rc_file=$1
    [ -f "$rc_file" ] || return 0
    "$PY_PATH" - "$rc_file" <<'PYEOF'
import sys
from pathlib import Path

path = Path(sys.argv[1]).expanduser()
start = "# >>> agent-run >>>"
end = "# <<< agent-run <<<"
try:
    lines = path.read_text(encoding="utf-8").splitlines()
except OSError:
    raise SystemExit(0)
kept = []
skipping = False
changed = False
for line in lines:
    stripped = line.strip()
    if stripped == start:
        skipping = True
        changed = True
        continue
    if skipping:
        if stripped == end:
            skipping = False
        continue
    kept.append(line)
if not changed:
    raise SystemExit(0)
while kept and not kept[-1].strip():
    kept.pop()
try:
    path.write_text(("\n".join(kept) + "\n") if kept else "", encoding="utf-8")
except OSError as exc:
    sys.stderr.write(f"warning: could not update {path}: {exc}\n")
    raise SystemExit(1)
print(path)
PYEOF
}

if [ "$UNINSTALL" = 1 ]; then
    removed=0
    if [ -e "$SHARE_DIR" ] || [ -L "$SHARE_DIR" ]; then
        rm -rf "$SHARE_DIR"
        removed=1
    fi
    if [ -e "$LAUNCHER" ] || [ -L "$LAUNCHER" ]; then
        rm -f "$LAUNCHER"
        removed=1
    fi
    rc_files=""
    if find_python 0; then
        rc_files=$(detect_rc_file)
        for candidate in "$rc_files" "$HOME/.bashrc" "$HOME/.zshrc" "$HOME/.profile"; do
            [ -n "$candidate" ] || continue
            cleaned=$(remove_rc_block "$candidate" || true)
            if [ -n "$cleaned" ]; then
                echo "Removed agent-run entry from $cleaned"
            fi
        done
    else
        echo "warning: python not found; remove the '# >>> agent-run >>>' block from your shell rc manually" >&2
    fi
    if [ "$removed" = 0 ]; then
        echo "agent-run is not installed under $PREFIX_DIR"
    else
        echo "Uninstalled agent-run from $PREFIX_DIR"
    fi
    echo "Kept your config (${RUN_CONFIG:-$HOME/.run/config}), history (~/.local/state/agent-run), and skills (~/.config/agent-run/skills)."
    exit 0
fi

[ -f "$SCRIPT_DIR/agent-run.py" ] || die "agent-run.py not found next to install.sh"
[ -d "$SCRIPT_DIR/agent_run" ] || die "agent_run package not found next to install.sh"

find_python 1 || die "python3 not found; install Python 3.11+ or pass --python"

if ! "$PY" -c 'import rich' >/dev/null 2>&1; then
    if [ "$NO_DEPS" = 1 ]; then
        echo "warning: Python module 'rich' is not installed; agent-run needs it:" >&2
        echo "  $PY -m pip install rich" >&2
    else
        echo "Installing Python dependency: rich"
        if "$PY" -m pip install --user rich; then
            :
        elif "$PY" -m pip install --user --break-system-packages rich; then
            :
        elif "$PY" -m pip install rich; then
            :
        elif "$PY" -m pip install --break-system-packages rich; then
            :
        else
            die "could not install 'rich'; run '$PY -m pip install rich' and rerun install.sh"
        fi
        "$PY" -c 'import rich' >/dev/null 2>&1 || die "'rich' is still not importable by $PY"
    fi
fi

mkdir -p "$BIN_DIR" "$SHARE_DIR" || die "cannot create $PREFIX_DIR (permission denied? try --prefix \$HOME/.local)"
rm -rf "$SHARE_DIR/agent_run" "$SHARE_DIR/agent-run.py"
mkdir -p "$SHARE_DIR/agent_run"
cp "$SCRIPT_DIR/agent-run.py" "$SHARE_DIR/agent-run.py"
for file in "$SCRIPT_DIR"/agent_run/*.py; do
    [ -f "$file" ] || continue
    cp "$file" "$SHARE_DIR/agent_run/"
done
chmod 755 "$SHARE_DIR/agent-run.py"

# Write the launcher using Python so paths with spaces or quotes are safe.
"$PY_PATH" - "$PY_PATH" "$SHARE_DIR/agent-run.py" "$LAUNCHER" <<'PYEOF'
import shlex
import sys
from pathlib import Path

python, script, target = sys.argv[1:4]
text = (
    "#!/bin/sh\n"
    "# agent-run launcher (installed by install.sh)\n"
    f"exec {shlex.quote(python)} {shlex.quote(script)} \"$@\"\n"
)
Path(target).write_text(text, encoding="utf-8")
PYEOF
chmod 755 "$LAUNCHER"

# Install bundled skills (never overwrites user-created skills of other names).
SKILLS_DIR="$HOME/.config/agent-run/skills"
SKILLS_INSTALLED=0
if [ "$NO_SKILLS" = 0 ] && [ -d "$SCRIPT_DIR/skills" ]; then
    for skill_dir in "$SCRIPT_DIR"/skills/*/; do
        [ -f "${skill_dir}SKILL.md" ] || continue
        name=$(basename "$skill_dir")
        mkdir -p "$SKILLS_DIR/$name"
        cp "${skill_dir}SKILL.md" "$SKILLS_DIR/$name/SKILL.md"
        SKILLS_INSTALLED=$((SKILLS_INSTALLED + 1))
    done
fi

if "$PY" -c 'import rich' >/dev/null 2>&1; then
    VERSION=$("$LAUNCHER" --version 2>&1) || die "installed command failed to run: $VERSION"
else
    VERSION="agent-run (not verified: 'rich' is missing)"
fi

RC_FILE=""
RC_UPDATED=0
if [ "$NO_RC" = 0 ]; then
    RC_FILE=$(detect_rc_file)
    case "$RC_FILE" in
        "~/"*) RC_FILE="$HOME/${RC_FILE#~/}" ;;
    esac
    if update_rc_file "$RC_FILE"; then
        RC_UPDATED=1
    else
        echo "warning: could not add agent-run to $RC_FILE" >&2
    fi
fi

echo
echo "Installed: $VERSION"
echo "  command:  $LAUNCHER"
echo "  package:  $SHARE_DIR"
echo "  python:   $PY_PATH"
echo "  config:   ${RUN_CONFIG:-$HOME/.run/config}"
if [ "$SKILLS_INSTALLED" -gt 0 ]; then
    echo "  skills:   $SKILLS_DIR ($SKILLS_INSTALLED bundled)"
elif [ "$NO_SKILLS" = 1 ]; then
    echo "  skills:   not changed (--no-skills)"
fi
if [ "$RC_UPDATED" = 1 ]; then
    echo "  shell:    $RC_FILE (agent-run alias added)"
elif [ "$NO_RC" = 1 ]; then
    echo "  shell:    not changed (--no-rc)"
fi
echo
if [ "$RC_UPDATED" = 1 ]; then
    echo "Reload your shell to use agent-run:"
    echo "  . \"$RC_FILE\"    # or open a new terminal"
    echo
fi
echo "Get started:"
echo "  agent-run --help"
echo "  agent-run --init-config"
echo "  agent-run --provider ollama"
echo "  agent-run --provider openai gpt-4o"
echo "  agent-run --provider anthropic claude-sonnet-4-5"
echo "  agent-run --provider custom my-model --base-url http://127.0.0.1:8000/v1"
echo

if [ "$CLEAN" = 1 ]; then
    case "$SCRIPT_DIR" in
        "/"|"$HOME") die "refusing to remove $SCRIPT_DIR" ;;
    esac
    if [ ! -f "$SCRIPT_DIR/agent-run.py" ] || [ ! -d "$SCRIPT_DIR/agent_run" ]; then
        die "refusing to remove unexpected directory: $SCRIPT_DIR"
    fi
    cd /
    rm -rf "$SCRIPT_DIR"
    echo "Removed cloned files: $SCRIPT_DIR"
else
    quoted_dir=$("$PY_PATH" -c 'import shlex, sys; print(shlex.quote(sys.argv[1]))' "$SCRIPT_DIR")
    echo "The cloned files are no longer needed. Remove them with:"
    echo "  rm -rf $quoted_dir"
fi
