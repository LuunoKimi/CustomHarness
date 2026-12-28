"""User-chosen command name and banner header.

The installer asks which command should launch the agent and which header
(the block-letter banner printed at startup) it should show, then saves both
in ``~/.config/agent-run/brand.json``.  ``<command> --customize`` (or ``-c``)
can change them again later, renaming the installed launcher and updating the
managed shell rc block when the command name changes.

This module is standard-library only at import time so the installer can call
``python -m agent_run.brand`` before optional dependencies are checked.
"""

from __future__ import annotations

import json
import os
import re
import shlex
import shutil
import sys
from dataclasses import dataclass
from pathlib import Path

DEFAULT_NAME = "agent-run"
DEFAULT_BANNER = "AGENT RUN"
MAX_NAME_LEN = 32
MAX_BANNER_LEN = 16

_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")
# Built-in Python data type names are not allowed as command names.
_RESERVED_TYPE_NAMES = frozenset(
    {
        "NoneType",
        "bool",
        "bytearray",
        "bytes",
        "complex",
        "dict",
        "ellipsis",
        "float",
        "frozenset",
        "int",
        "list",
        "memoryview",
        "notimplemented",
        "object",
        "range",
        "set",
        "slice",
        "str",
        "tuple",
        "type",
    }
)
_BANNER_ALLOWED = re.compile(r"[^A-Z0-9 ._!?-]")
LAUNCHER_MARKER = "agent-run launcher"
RC_START = "# >>> agent-run >>>"
RC_END = "# <<< agent-run <<<"


@dataclass
class Brand:
    """Installed identity: launcher name, startup banner header, and rc file."""

    name: str = DEFAULT_NAME
    banner: str = DEFAULT_BANNER
    rc: str = ""


def brand_dir() -> Path:
    home = os.path.expanduser("~")
    base = Path(home) if home and home != "~" else Path.cwd()
    return base / ".config" / "agent-run"


def brand_path() -> Path:
    return brand_dir() / "brand.json"


def default_banner_for(name: str) -> str:
    """Turn a command name into a block-letter header, e.g. kaliAgent -> KALI AGENT."""
    text = re.sub(r"([a-z0-9])([A-Z])", r"\1 \2", (name or "").strip())
    text = re.sub(r"[-_.]+", " ", text)
    cleaned = _BANNER_ALLOWED.sub("", " ".join(text.upper().split()))
    return cleaned[:MAX_BANNER_LEN].strip() or DEFAULT_BANNER


def validate_name(raw: str) -> str | None:
    """Return an error message when ``raw`` is not a usable command name."""
    name = (raw or "").strip()
    if not name:
        return "command name cannot be empty"
    if len(name) > MAX_NAME_LEN:
        return f"command name must be at most {MAX_NAME_LEN} characters"
    if name in (".", ".."):
        return "command name cannot be '.' or '..'"
    if not _NAME_RE.match(name):
        return "use letters, digits, '.', '_' or '-' (it must start with a letter or digit)"
    if name in _RESERVED_TYPE_NAMES:
        return f"'{name}' is a built-in Python data type; choose another command name"
    return None


def sanitize_banner(raw: str, name: str = DEFAULT_NAME) -> str:
    """Uppercase and restrict the banner to glyphs the block font can draw."""
    text = _BANNER_ALLOWED.sub("", (raw or "").upper())
    text = " ".join(text.split())[:MAX_BANNER_LEN].strip()
    return text or default_banner_for(name)


def load_brand() -> Brand:
    """Read ``brand.json``; missing or broken files fall back to the defaults."""
    try:
        data = json.loads(brand_path().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return Brand()
    if not isinstance(data, dict):
        return Brand()
    name = str(data.get("name") or "").strip()
    if validate_name(name) is not None:
        name = DEFAULT_NAME
    banner_raw = data.get("banner")
    if isinstance(banner_raw, str) and banner_raw.strip():
        banner = sanitize_banner(banner_raw, name)
    else:
        banner = default_banner_for(name)
    rc_raw = data.get("rc")
    rc = rc_raw.strip() if isinstance(rc_raw, str) else ""
    return Brand(name=name, banner=banner, rc=rc)


def save_brand(brand: Brand) -> Path:
    path = brand_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(path.parent, 0o700)
    except OSError:
        pass
    payload: dict[str, str] = {"name": brand.name, "banner": brand.banner}
    if brand.rc:
        payload["rc"] = brand.rc
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    try:
        os.chmod(tmp, 0o600)
    except OSError:
        pass
    tmp.replace(path)
    return path


# --------------------------------------------------------------------------- #
# Launcher and shell rc block
# --------------------------------------------------------------------------- #

def render_launcher(python: str, script: str) -> str:
    """Shell launcher body shared by install.sh and --customize."""
    return (
        "#!/bin/sh\n"
        f"# {LAUNCHER_MARKER} (installed by install.sh); customize with --customize\n"
        'AGENT_RUN_LAUNCHER="$0"\n'
        "export AGENT_RUN_LAUNCHER\n"
        f"exec {shlex.quote(python)} {shlex.quote(script)} \"$@\"\n"
    )


def is_our_launcher(path: Path) -> bool:
    try:
        head = path.read_text(encoding="utf-8", errors="replace")[:400]
    except OSError:
        return False
    return LAUNCHER_MARKER in head


def rc_block(alias_name: str, launcher: Path, bin_dir: Path) -> list[str]:
    escaped_bin = str(bin_dir).replace("\\", "\\\\").replace('"', '\\"')
    return [
        RC_START,
        "# Managed by the agent-run installer. Remove this block to uninstall.",
        'case ":$PATH:" in',
        f'    *:"{escaped_bin}":*) ;;',
        f"    *) export PATH={shlex.quote(str(bin_dir))}:\"$PATH\" ;;",
        "esac",
        f"alias {alias_name}={shlex.quote(str(launcher))}",
        RC_END,
    ]


def update_rc_block(rc_path: Path | str, alias_name: str, launcher: Path) -> Path:
    """Replace (or append) the managed alias block in a shell rc file."""
    path = Path(rc_path).expanduser()
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        text = ""
    kept: list[str] = []
    skipping = False
    for line in text.splitlines():
        stripped = line.strip()
        if stripped == RC_START:
            skipping = True
            continue
        if skipping:
            if stripped == RC_END:
                skipping = False
            continue
        kept.append(line)
    while kept and not kept[-1].strip():
        kept.pop()
    if kept:
        kept.append("")
    kept.extend(rc_block(alias_name, launcher, launcher.parent))
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(kept) + "\n", encoding="utf-8")
    return path


def detect_rc_file() -> str:
    """Mirror install.sh's rc detection: $AGENT_RUN_RC, $SHELL, then existing files."""
    override = (os.environ.get("AGENT_RUN_RC") or "").strip()
    if override:
        return os.path.expanduser(override)
    home = Path.home()
    shell_name = os.path.basename(os.environ.get("SHELL", "") or "")
    if shell_name == "zsh":
        zdot = os.environ.get("ZDOTDIR")
        return str((Path(zdot) if zdot else home) / ".zshrc")
    if shell_name == "bash":
        return str(home / ".bashrc")
    if (home / ".zshrc").exists() and not (home / ".bashrc").exists():
        return str(home / ".zshrc")
    if (home / ".bashrc").exists():
        return str(home / ".bashrc")
    if (home / ".zshrc").exists():
        return str(home / ".zshrc")
    return str(home / ".profile")


def _resolve_launcher(current: Brand) -> Path | None:
    candidates: list[Path] = []
    env = (os.environ.get("AGENT_RUN_LAUNCHER") or "").strip()
    if env:
        candidates.append(Path(os.path.abspath(os.path.expanduser(env))))
    which = shutil.which(current.name)
    if which:
        candidates.append(Path(which))
    for candidate in candidates:
        try:
            if candidate.is_file() and is_our_launcher(candidate):
                return candidate
        except OSError:
            continue
    return None


# --------------------------------------------------------------------------- #
# Interactive customizer (--customize / -c)
# --------------------------------------------------------------------------- #

def _ask(prompt: str) -> str | None:
    try:
        return input(prompt)
    except (EOFError, KeyboardInterrupt):
        print()
        return None


def _print_preview(banner: str) -> None:
    from rich.console import Console
    from rich.text import Text

    from .ui import VIOLET, _gradient_color, logo_lines

    console = Console(highlight=False, emoji=False)
    lines = logo_lines(banner)
    width = max((len(line) for line in lines), default=0)
    console.print()
    if width + 6 > (console.width or 80):
        title = Text("  ")
        title.append("◆ ", style=f"bold {VIOLET}")
        denom = max(len(banner) - 1, 1)
        for index, char in enumerate(banner):
            title.append(char, style=f"bold {_gradient_color(index / denom)}")
        console.print(title)
    else:
        denom = max(width - 1, 1)
        for line in lines:
            text = Text("  ")
            for index, char in enumerate(line):
                if char == " ":
                    text.append(" ")
                else:
                    text.append(char, style=_gradient_color(index / denom))
            console.print(text)
    console.print()


def run_customize(name_opt: str | None = None, banner_opt: str | None = None) -> int:
    """Prompt for (or apply) a new command name and banner header."""
    current = load_brand()
    flags_given = name_opt is not None or banner_opt is not None
    interactive = not flags_given
    if interactive and not sys.stdin.isatty():
        print(
            "customize: no terminal to prompt on; pass --name and/or --banner",
            file=sys.stderr,
        )
        return 2

    if interactive:
        print()
        print("Customize CustomHarness — press Enter to keep the current value.")
        print()

    # -- command name ------------------------------------------------------ #
    if name_opt is not None:
        error = validate_name(name_opt)
        if error:
            print(f"customize: {error}", file=sys.stderr)
            return 2
        new_name = name_opt.strip()
    elif interactive:
        while True:
            reply = _ask(f"  Command name [{current.name}]: ")
            if reply is None:
                print("cancelled — nothing changed")
                return 1
            candidate = reply.strip() or current.name
            error = validate_name(candidate)
            if error is None:
                new_name = candidate
                break
            print(f"  {error}")
    else:
        new_name = current.name

    # -- banner header ----------------------------------------------------- #
    if new_name != current.name and current.banner == default_banner_for(current.name):
        banner_default = default_banner_for(new_name)
    else:
        banner_default = current.banner

    if banner_opt is not None:
        new_banner = sanitize_banner(banner_opt, new_name)
    elif interactive:
        reply = _ask(f"  Banner header [{banner_default}]: ")
        if reply is None:
            print("cancelled — nothing changed")
            return 1
        new_banner = sanitize_banner(reply.strip() or banner_default, new_name)
    else:
        new_banner = sanitize_banner(banner_default, new_name)

    brand = Brand(name=new_name, banner=new_banner, rc=current.rc)
    renamed = new_name != current.name
    launcher = _resolve_launcher(current)
    new_launcher: Path | None = None
    rc_updated: Path | None = None
    rename_failed = False
    not_installed = False

    if renamed and launcher is not None:
        target = launcher.parent / new_name
        script = Path(__file__).resolve().parent.parent / "agent-run.py"
        if not script.is_file():
            print(f"customize: cannot find agent-run.py at {script}", file=sys.stderr)
            rename_failed = True
        elif target.exists() and target != launcher and not is_our_launcher(target):
            print(
                f"customize: {target} already exists and was not installed by CustomHarness",
                file=sys.stderr,
            )
            rename_failed = True
        else:
            try:
                target.write_text(
                    render_launcher(sys.executable, str(script)), encoding="utf-8"
                )
                os.chmod(target, 0o755)
            except OSError as exc:
                print(f"customize: could not write {target}: {exc}", file=sys.stderr)
                rename_failed = True
            else:
                new_launcher = target
                if launcher != target:
                    try:
                        if is_our_launcher(launcher):
                            launcher.unlink()
                    except OSError as exc:
                        print(
                            f"customize: could not remove old launcher {launcher}: {exc}",
                            file=sys.stderr,
                        )
    elif renamed and launcher is None:
        not_installed = True

    if rename_failed:
        brand.name = current.name
        new_name = current.name

    if new_launcher is not None:
        rc_target = (
            Path(current.rc).expanduser() if current.rc else Path(detect_rc_file())
        )
        try:
            rc_updated = update_rc_block(rc_target, new_name, new_launcher)
            brand.rc = str(rc_updated)
        except OSError as exc:
            print(f"! could not update {rc_target}: {exc}", file=sys.stderr)

    try:
        save_brand(brand)
    except OSError as exc:
        print(f"customize: could not save {brand_path()}: {exc}", file=sys.stderr)
        return 1

    if interactive:
        _print_preview(brand.banner)

    print(f"✓ banner header: {brand.banner}")
    if brand.name != current.name:
        print(f"✓ command: {brand.name} (was {current.name})")
        if new_launcher is not None:
            print(f"  launcher: {new_launcher}")
            if rc_updated is not None:
                print(
                    f"  shell:    {rc_updated} — reload it or open a new terminal "
                    f"to use `{brand.name}`"
                )
        elif not_installed:
            print(
                "  saved only — no installed launcher was found; run install.sh "
                f"to install `{brand.name}`"
            )
    elif brand.name == current.name:
        print(f"✓ command: {brand.name} (unchanged)")
    if rename_failed:
        print("! command name was not changed")
        return 1
    return 0


# --------------------------------------------------------------------------- #
# Small CLI used by install.sh
# --------------------------------------------------------------------------- #

def _main(argv: list[str]) -> int:
    if not argv:
        print(
            "usage: python -m agent_run.brand "
            "env | name | check-name RAW | default-banner NAME | "
            "normalize-banner RAW NAME | save NAME BANNER [RC]",
            file=sys.stderr,
        )
        return 2
    command, rest = argv[0], argv[1:]
    if command == "env":
        brand = load_brand()
        print(f"BRAND_NAME={shlex.quote(brand.name)}")
        print(f"BRAND_BANNER={shlex.quote(brand.banner)}")
        print(f"BRAND_RC={shlex.quote(brand.rc)}")
        return 0
    if command == "name":
        print(load_brand().name)
        return 0
    if command == "check-name" and len(rest) >= 1:
        error = validate_name(rest[0])
        if error:
            print(error)
            return 1
        print(rest[0].strip())
        return 0
    if command == "default-banner" and len(rest) >= 1:
        name = rest[0].strip()
        brand = load_brand()
        if brand_path().exists() and name == brand.name:
            print(brand.banner)
        else:
            print(default_banner_for(name))
        return 0
    if command == "normalize-banner" and len(rest) >= 2:
        print(sanitize_banner(rest[0], rest[1].strip() or DEFAULT_NAME))
        return 0
    if command == "save" and len(rest) >= 2:
        name = rest[0].strip()
        error = validate_name(name)
        if error:
            print(error, file=sys.stderr)
            return 1
        rc = rest[2].strip() if len(rest) >= 3 else load_brand().rc
        save_brand(
            Brand(
                name=name,
                banner=sanitize_banner(rest[1], name),
                rc=rc,
            )
        )
        return 0
    print(f"brand: invalid arguments: {' '.join(argv)}", file=sys.stderr)
    return 2


if __name__ == "__main__":
    raise SystemExit(_main(sys.argv[1:]))
