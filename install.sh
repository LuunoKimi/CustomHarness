#!/bin/sh
# Install CustomHarness (agent-run) for the current user (or under a custom prefix).
#
# Default prefix: $PREFIX when set (Termux sets this to its usr directory),
# otherwise $HOME/.local. The program is copied to PREFIX/share/agent-run.
# In a terminal the installer asks for the command name written to PREFIX/bin
# (default: agent-run) and the banner header shown at startup (default: derived
# from the command name, e.g. KALI AGENT for kaliAgent). A PATH entry and an
# alias for that command are added to your shell rc file (~/.bashrc,
# ~/.zshrc, ~/.profile), and the choices are saved to
# ~/.config/agent-run/brand.json. Change them later with `<command> --customize`
# (or `-c`). The cloned repository is not needed after installation.

set -eu

SCRIPT_DIR=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd -P)
RESOURCES_DIR="$SCRIPT_DIR/resources"

usage() {
    cat <<'EOF'
Usage: sh install.sh [options]

Installs CustomHarness for the current user. In a terminal it asks two
questions (press Enter to accept a default):

  Command name   the launcher written to PREFIX/bin (default: agent-run)
  Banner header  the block-letter banner shown at startup (default: derived
                 from the command name, e.g. KALI AGENT for kaliAgent)

The command is also added to your shell rc file (~/.bashrc or ~/.zshrc based
on $SHELL, else ~/.profile). Change the command name or banner later with
`<command> --customize` (or `-c`).

Options:
  --prefix DIR     install prefix (default: $PREFIX if set, else $HOME/.local)
  --python CMD     Python interpreter to use (default: best python3.x on PATH)
  --no-python-install  do not try to install Python 3.11+ automatically
  --name NAME      command name to install, e.g. --name kaliAgent
  --banner TEXT    banner header shown at startup, e.g. --banner "KALI AGENT"
  --no-prompt      never ask; use --name/--banner or the defaults
  --no-deps        skip the automatic pip install of the 'rich' dependency
  --uninstall      remove the installed program and shell rc entry
                   (keeps config, history, brand settings, and skills)
  --clean          remove the cloned repository directory after installing
  --no-rc          do not edit any shell rc file
  --no-skills      do not install the bundled skills into ~/.config/agent-run/skills
  --rc FILE        write the shell entry to FILE instead of auto-detecting
  -h, --help       show this help

Layout:
  PREFIX/bin/<command>            command-line launcher (default: agent-run)
  PREFIX/share/agent-run/         Python package and entry script
  ~/.config/agent-run/brand.json  command name and banner header
  ~/.config/agent-run/skills/     bundled skills (customize-harness)

After installing, reload your shell (or open a new terminal) and run
`<command> --help` or `<command> --init-config`.
Your config lives at ~/.run/config and is created automatically on first run.
EOF
}

die() {
    echo "install.sh: error: $*" >&2
    exit 1
}

PREFIX_OPT=""
PYTHON_ARG=""
NAME_OPT=""
NAME_SET=0
BANNER_OPT=""
BANNER_SET=0
NO_PROMPT=0
UNINSTALL=0
NO_DEPS=0
NO_PYTHON_INSTALL=0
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
        --name)
            [ $# -ge 2 ] || die "--name needs a command name"
            NAME_OPT=$2
            NAME_SET=1
            shift 2
            ;;
        --name=*)
            NAME_OPT=${1#*=}
            NAME_SET=1
            shift
            ;;
        --banner)
            [ $# -ge 2 ] || die "--banner needs banner text"
            BANNER_OPT=$2
            BANNER_SET=1
            shift 2
            ;;
        --banner=*)
            BANNER_OPT=${1#*=}
            BANNER_SET=1
            shift
            ;;
        --no-prompt)
            NO_PROMPT=1
            shift
            ;;
        --no-deps)
            NO_DEPS=1
            shift
            ;;
        --no-python-install)
            NO_PYTHON_INSTALL=1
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

PY=""
PY_PATH=""
OLD_PY_FOUND=""

python_version() {
    candidate=$1
    [ -n "$candidate" ] || return 1
    if ! command -v "$candidate" >/dev/null 2>&1 && [ ! -x "$candidate" ]; then
        return 1
    fi
    "$candidate" -c 'import sys; print(".".join(map(str, sys.version_info[:3])))' 2>/dev/null
}

python_ge_311() {
    candidate=$1
    "$candidate" -c 'import sys; raise SystemExit(0 if sys.version_info >= (3, 11) else 1)' >/dev/null 2>&1
}

find_python() {
    require_version=$1
    candidates=""
    if [ -n "$PYTHON_ARG" ]; then
        candidates=$PYTHON_ARG
    elif [ -n "${PYTHON:-}" ]; then
        candidates=$PYTHON
    else
        for name in python3.14 python3.13 python3.12 python3.11 python3 python; do
            if command -v "$name" >/dev/null 2>&1; then
                candidates="$candidates $name"
            fi
        done
    fi
    OLD_PY_FOUND=""
    for candidate in $candidates; do
        version=$(python_version "$candidate") || continue
        if [ "$require_version" = 1 ] && ! python_ge_311 "$candidate"; then
            if [ -z "$OLD_PY_FOUND" ]; then
                OLD_PY_FOUND=$version
            fi
            continue
        fi
        PY=$candidate
        PY_PATH=$("$candidate" -c 'import sys; print(sys.executable)') || return 1
        return 0
    done
    return 1
}

is_termux() {
    [ -n "${TERMUX_VERSION:-}" ] && return 0
    case "${PREFIX:-}" in
        *com.termux*) return 0 ;;
    esac
    [ -d /data/data/com.termux/files/usr ] && return 0
    return 1
}

run_as_admin() {
    if [ "$(id -u 2>/dev/null || echo 1)" = 0 ]; then
        "$@"
    elif command -v sudo >/dev/null 2>&1; then
        if [ ! -t 0 ] && ! sudo -n true 2>/dev/null; then
            return 126
        fi
        if [ -t 0 ]; then
            echo "  administrator permission is needed — enter your password if sudo asks." >&2
        fi
        sudo "$@"
    elif command -v doas >/dev/null 2>&1; then
        doas "$@"
    else
        return 127
    fi
}

try_install_python() {
    # Try the platform's package manager first, then fall back to a per-user
    # download with uv (which needs no administrator password).
    if [ -n "$OLD_PY_FOUND" ]; then
        echo "Python 3.11+ not found (found $OLD_PY_FOUND); installing a newer Python..." >&2
    else
        echo "Python 3.11+ not found; installing Python..." >&2
    fi
    if is_termux && command -v pkg >/dev/null 2>&1; then
        echo "  using Termux pkg..." >&2
        if pkg install -y python >/dev/null 2>&1 && find_python 1; then
            return 0
        fi
    fi
    if command -v apt-get >/dev/null 2>&1; then
        echo "  using apt-get..." >&2
        run_as_admin env DEBIAN_FRONTEND=noninteractive apt-get update -qq >/dev/null 2>&1 || true
        for pkgname in python3.13 python3.12 python3.11 python3; do
            if [ "$pkgname" != "python3" ] && ! apt-cache show "$pkgname" >/dev/null 2>&1; then
                continue
            fi
            if run_as_admin env DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends "$pkgname" >/dev/null 2>&1; then
                if find_python 1; then
                    return 0
                fi
            fi
        done
    elif command -v dnf >/dev/null 2>&1; then
        echo "  using dnf..." >&2
        for pkgname in python3.13 python3.12 python3.11 python3; do
            if [ "$pkgname" != "python3" ] && ! run_as_admin dnf -q list --available "$pkgname" >/dev/null 2>&1; then
                continue
            fi
            if run_as_admin dnf -y install "$pkgname" >/dev/null 2>&1; then
                if find_python 1; then
                    return 0
                fi
            fi
        done
    elif command -v yum >/dev/null 2>&1; then
        echo "  using yum..." >&2
        for pkgname in python3.13 python3.12 python3.11 python3; do
            if run_as_admin yum -y install "$pkgname" >/dev/null 2>&1; then
                if find_python 1; then
                    return 0
                fi
            fi
        done
    elif command -v pacman >/dev/null 2>&1; then
        echo "  using pacman..." >&2
        if run_as_admin pacman -Sy --noconfirm python >/dev/null 2>&1 && find_python 1; then
            return 0
        fi
    elif command -v zypper >/dev/null 2>&1; then
        echo "  using zypper..." >&2
        for pkgname in python313 python312 python311 python3; do
            if run_as_admin zypper --non-interactive install "$pkgname" >/dev/null 2>&1; then
                if find_python 1; then
                    return 0
                fi
            fi
        done
    elif command -v apk >/dev/null 2>&1; then
        echo "  using apk..." >&2
        if run_as_admin apk add --no-cache python3 >/dev/null 2>&1 && find_python 1; then
            return 0
        fi
    elif command -v xbps-install >/dev/null 2>&1; then
        echo "  using xbps-install..." >&2
        if run_as_admin xbps-install -Sy python3 >/dev/null 2>&1 && find_python 1; then
            return 0
        fi
    elif command -v brew >/dev/null 2>&1; then
        echo "  using Homebrew..." >&2
        for pkgname in python@3.12 python@3.13 python; do
            if brew install "$pkgname" >/dev/null 2>&1 && find_python 1; then
                return 0
            fi
        done
    fi
    if command -v curl >/dev/null 2>&1 || command -v wget >/dev/null 2>&1; then
        echo "  downloading Python 3.11 with uv (no administrator permission needed)..." >&2
        if ! command -v uv >/dev/null 2>&1; then
            if command -v curl >/dev/null 2>&1; then
                curl -LsSf https://astral.sh/uv/install.sh | sh >/dev/null 2>&1 || true
            else
                wget -qO- https://astral.sh/uv/install.sh | sh >/dev/null 2>&1 || true
            fi
        fi
        uv_bin=""
        if command -v uv >/dev/null 2>&1; then
            uv_bin=$(command -v uv)
        elif [ -x "$HOME/.local/bin/uv" ]; then
            uv_bin="$HOME/.local/bin/uv"
        fi
        if [ -n "$uv_bin" ] && "$uv_bin" python install 3.11 >/dev/null 2>&1; then
            uv_py=$("$uv_bin" python find 3.11 2>/dev/null || true)
            if [ -n "$uv_py" ] && python_version "$uv_py" >/dev/null 2>&1 && python_ge_311 "$uv_py"; then
                PY=$uv_py
                PY_PATH=$("$uv_py" -c 'import sys; print(sys.executable)') || return 1
                return 0
            fi
        fi
    fi
    return 1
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
    alias_name=$2
    launcher_path=$3
    "$PY_PATH" - "$rc_file" "$BIN_DIR" "$launcher_path" "$alias_name" <<'PYEOF'
import shlex
import sys
from pathlib import Path

rc_path, bin_dir, launcher, alias_name = sys.argv[1:5]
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
    f"alias {alias_name}={shlex.quote(launcher)}",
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
    launcher_names="agent-run"
    has_python=0
    if find_python 0; then
        has_python=1
    fi
    old_rc=""
    if [ "$has_python" = 1 ]; then
        old_brand=$("$PY" -c 'import json, os
try:
    data = json.load(open(os.path.expanduser("~/.config/agent-run/brand.json"), encoding="utf-8"))
    print(data.get("name", "") if isinstance(data, dict) else "")
except Exception:
    pass' 2>/dev/null || true)
        old_rc=$("$PY" -c 'import json, os
try:
    data = json.load(open(os.path.expanduser("~/.config/agent-run/brand.json"), encoding="utf-8"))
    print(data.get("rc", "") if isinstance(data, dict) else "")
except Exception:
    pass' 2>/dev/null || true)
        if [ -n "$old_brand" ]; then
            launcher_names="$launcher_names $old_brand"
        fi
    fi
    if [ "$NAME_SET" = 1 ] && [ -n "$NAME_OPT" ]; then
        launcher_names="$launcher_names $NAME_OPT"
    fi
    if [ -e "$SHARE_DIR" ] || [ -L "$SHARE_DIR" ]; then
        rm -rf "$SHARE_DIR"
        removed=1
    fi
    for launcher_name in $launcher_names; do
        candidate="$BIN_DIR/$launcher_name"
        if [ -e "$candidate" ] || [ -L "$candidate" ]; then
            if [ "$launcher_name" = "agent-run" ] || [ "$launcher_name" = "${NAME_OPT:-}" ] \
                || grep -q "agent-run launcher" "$candidate" 2>/dev/null; then
                rm -f "$candidate"
                removed=1
            fi
        fi
    done
    rc_files=""
    if [ "$has_python" = 1 ]; then
        rc_files=$(detect_rc_file)
        for candidate in "$rc_files" "$old_rc" "$HOME/.bashrc" "$HOME/.zshrc" "$HOME/.profile"; do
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
    echo "Kept your config (${RUN_CONFIG:-$HOME/.run/config}), history (~/.local/state/agent-run), brand settings (~/.config/agent-run/brand.json), and skills (~/.config/agent-run/skills)."
    exit 0
fi

[ -f "$RESOURCES_DIR/agent-run.py" ] || die "resources/agent-run.py not found next to install.sh"
[ -d "$RESOURCES_DIR/agent_run" ] || die "resources/agent_run package not found next to install.sh"

if ! find_python 1; then
    if [ -n "$PYTHON_ARG" ] || [ -n "${PYTHON:-}" ]; then
        die "Python 3.11 or newer is required (found ${OLD_PY_FOUND:-unknown}); pass --python with a newer interpreter"
    fi
    if [ "$NO_PYTHON_INSTALL" = 1 ]; then
        die "Python 3.11 or newer is required (found ${OLD_PY_FOUND:-none}); install Python 3.11+ or omit --no-python-install"
    fi
    if try_install_python; then
        if ! find_python 1; then
            die "installed Python, but no Python 3.11+ interpreter was found"
        fi
    else
        die "Python 3.11 or newer is required (found ${OLD_PY_FOUND:-none}); install Python 3.11+ (or pass --python CMD) and rerun install.sh"
    fi
fi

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

# Read the existing brand (if any) and resolve the command name + banner header.
brand_helper() {
    PYTHONPATH="$RESOURCES_DIR" "$PY_PATH" -m agent_run.brand "$@"
}

brand_env=$(brand_helper env) || die "could not read brand settings"
eval "$brand_env"

NAME=$BRAND_NAME
if [ "$NAME_SET" = 1 ]; then
    if ! NAME=$(brand_helper check-name "$NAME_OPT"); then
        die "$NAME"
    fi
elif [ "$NO_PROMPT" = 0 ] && [ -t 0 ]; then
    echo
    echo "Customize your install — press Enter to accept the default."
    echo
    while :; do
        printf '  Command name [%s]: ' "$BRAND_NAME"
        IFS= read -r reply || reply=""
        reply=${reply:-$BRAND_NAME}
        if NAME=$(brand_helper check-name "$reply"); then
            break
        fi
        echo "  $NAME"
        NAME=$BRAND_NAME
    done
fi

BANNER_DEFAULT=$(brand_helper default-banner "$NAME") || die "could not resolve banner default"
BANNER=$BANNER_DEFAULT
if [ "$BANNER_SET" = 1 ]; then
    BANNER=$(brand_helper normalize-banner "$BANNER_OPT" "$NAME") || die "could not normalize banner header"
elif [ "$NO_PROMPT" = 0 ] && [ -t 0 ]; then
    printf '  Banner header [%s]: ' "$BANNER_DEFAULT"
    IFS= read -r reply || reply=""
    reply=${reply:-$BANNER_DEFAULT}
    BANNER=$(brand_helper normalize-banner "$reply" "$NAME") || die "could not normalize banner header"
fi
echo

LAUNCHER="$BIN_DIR/$NAME"

mkdir -p "$BIN_DIR" "$SHARE_DIR" || die "cannot create $PREFIX_DIR (permission denied? try --prefix \$HOME/.local)"
rm -rf "$SHARE_DIR/agent_run" "$SHARE_DIR/agent-run.py"
mkdir -p "$SHARE_DIR/agent_run"
cp "$RESOURCES_DIR/agent-run.py" "$SHARE_DIR/agent-run.py"
for file in "$RESOURCES_DIR"/agent_run/*.py; do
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
    "# agent-run launcher (installed by install.sh); customize with --customize\n"
    'AGENT_RUN_LAUNCHER="$0"\n'
    "export AGENT_RUN_LAUNCHER\n"
    f"exec {shlex.quote(python)} {shlex.quote(script)} \"$@\"\n"
)
Path(target).write_text(text, encoding="utf-8")
PYEOF
chmod 755 "$LAUNCHER"

# Install bundled skills (never overwrites user-created skills of other names).
SKILLS_DIR="$HOME/.config/agent-run/skills"
SKILLS_INSTALLED=0
if [ "$NO_SKILLS" = 0 ] && [ -d "$RESOURCES_DIR/skills" ]; then
    for skill_dir in "$RESOURCES_DIR"/skills/*/; do
        [ -f "${skill_dir}SKILL.md" ] || continue
        name=$(basename "$skill_dir")
        mkdir -p "$SKILLS_DIR/$name"
        cp "${skill_dir}SKILL.md" "$SKILLS_DIR/$name/SKILL.md"
        SKILLS_INSTALLED=$((SKILLS_INSTALLED + 1))
    done
fi

RC_FILE=""
RC_UPDATED=0
if [ "$NO_RC" = 0 ]; then
    RC_FILE=$(detect_rc_file)
    case "$RC_FILE" in
        "~/"*) RC_FILE="$HOME/${RC_FILE#~/}" ;;
    esac
    if update_rc_file "$RC_FILE" "$NAME" "$LAUNCHER"; then
        RC_UPDATED=1
    else
        echo "warning: could not add $NAME to $RC_FILE" >&2
    fi
fi

if [ -n "$RC_FILE" ]; then
    brand_helper save "$NAME" "$BANNER" "$RC_FILE" || die "could not save brand settings"
else
    brand_helper save "$NAME" "$BANNER" || die "could not save brand settings"
fi

if "$PY" -c 'import rich' >/dev/null 2>&1; then
    VERSION=$("$LAUNCHER" --version 2>&1) || die "installed command failed to run: $VERSION"
else
    VERSION="$NAME (not verified: 'rich' is missing)"
fi

echo
echo "Installed: $VERSION"
echo "  command:  $LAUNCHER"
echo "  banner:   $BANNER"
echo "  package:  $SHARE_DIR"
echo "  python:   $PY_PATH"
echo "  config:   ${RUN_CONFIG:-$HOME/.run/config}"
if [ "$SKILLS_INSTALLED" -gt 0 ]; then
    echo "  skills:   $SKILLS_DIR ($SKILLS_INSTALLED bundled)"
elif [ "$NO_SKILLS" = 1 ]; then
    echo "  skills:   not changed (--no-skills)"
fi
if [ "$RC_UPDATED" = 1 ]; then
    echo "  shell:    $RC_FILE ($NAME alias added)"
elif [ "$NO_RC" = 1 ]; then
    echo "  shell:    not changed (--no-rc)"
fi
echo
if [ "$RC_UPDATED" = 1 ]; then
    echo "Reload your shell to use $NAME:"
    echo "  . \"$RC_FILE\"    # or open a new terminal"
    echo
fi
echo "Get started:"
echo "  $NAME --help"
echo "  $NAME --init-config"
echo "  $NAME --customize          # change the command name and banner header"
echo "  $NAME --provider ollama"
echo "  $NAME --provider openai gpt-4o"
echo "  $NAME --provider anthropic claude-sonnet-4-5"
echo "  $NAME --provider custom my-model --base-url http://127.0.0.1:8000/v1"
echo

if [ "$CLEAN" = 1 ]; then
    case "$SCRIPT_DIR" in
        "/"|"$HOME") die "refusing to remove $SCRIPT_DIR" ;;
    esac
    if [ ! -f "$RESOURCES_DIR/agent-run.py" ] || [ ! -d "$RESOURCES_DIR/agent_run" ]; then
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
