"""Color themes and active palette synchronization for the terminal UI.

The interface is built from a small set of semantic color tokens (accent,
violet, cyan, success green, warning yellow, error red, muted text, gutters,
and thinking gutters).  Several carefully tuned palettes ship built in; pick
one in ``/settings`` or with ``--theme``, or set ``CUSTOMHARNESS_THEME``.

Older modules import the palette constants from :mod:`agent_run.ui` directly.
:func:`apply_theme` updates both the canonical values in ``ui`` and the copies
held by already-imported modules, so switching themes mid-session recolors
every renderer without restarting.
"""

from __future__ import annotations

import json
import os
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any


@dataclass(frozen=True)
class Theme:
    name: str
    label: str
    description: str
    accent: str
    violet: str
    cyan: str
    green: str
    yellow: str
    red: str
    muted: str
    gutter: str
    think_gutter: str
    text: str
    code_theme: str
    gradient: tuple[str, ...]


THEMES: dict[str, Theme] = {
    "midnight": Theme(
        name="midnight",
        label="Midnight",
        description="Tokyo Night blues, violets, and crisp cyan highlights",
        accent="#7aa2f7",
        violet="#bb9af7",
        cyan="#7dcfff",
        green="#9ece6a",
        yellow="#e0af68",
        red="#f7768e",
        muted="#7a84ad",
        gutter="#414868",
        think_gutter="#565f89",
        text="#c0caf5",
        code_theme="one-dark",
        gradient=("#bb9af7", "#7aa2f7", "#7dcfff"),
    ),
    "catppuccin": Theme(
        name="catppuccin",
        label="Catppuccin Mocha",
        description="Soft pastel Mocha palette — calm and easy on the eyes",
        accent="#89b4fa",
        violet="#cba6f7",
        cyan="#89dceb",
        green="#a6e3a1",
        yellow="#f9e2af",
        red="#f38ba8",
        muted="#7f849c",
        gutter="#45475a",
        think_gutter="#585b70",
        text="#cdd6f4",
        code_theme="monokai",
        gradient=("#f5c2e7", "#cba6f7", "#89b4fa"),
    ),
    "dracula": Theme(
        name="dracula",
        label="Dracula",
        description="High-contrast purple, pink, and neon green",
        accent="#bd93f9",
        violet="#ff79c6",
        cyan="#8be9fd",
        green="#50fa7b",
        yellow="#f1fa8c",
        red="#ff5555",
        muted="#8f9ac9",
        gutter="#44475a",
        think_gutter="#6272a4",
        text="#f8f8f2",
        code_theme="dracula",
        gradient=("#ff79c6", "#bd93f9", "#8be9fd"),
    ),
    "nord": Theme(
        name="nord",
        label="Nord",
        description="Arctic blues and muted frost tones",
        accent="#88c0d0",
        violet="#b48ead",
        cyan="#8fbcbb",
        green="#a3be8c",
        yellow="#ebcb8b",
        red="#bf616a",
        muted="#7b88a1",
        gutter="#4c566a",
        think_gutter="#616e88",
        text="#eceff4",
        code_theme="nord",
        gradient=("#b48ead", "#88c0d0", "#8fbcbb"),
    ),
    "gruvbox": Theme(
        name="gruvbox",
        label="Gruvbox",
        description="Warm retro earth tones with bold orange accents",
        accent="#fabd2f",
        violet="#d3869b",
        cyan="#83a598",
        green="#b8bb26",
        yellow="#fe8019",
        red="#fb4934",
        muted="#a89984",
        gutter="#504945",
        think_gutter="#665c54",
        text="#ebdbb2",
        code_theme="gruvbox-dark",
        gradient=("#fb4934", "#fabd2f", "#b8bb26"),
    ),
    "synthwave": Theme(
        name="synthwave",
        label="Synthwave '84",
        description="Neon magenta, electric cyan, and deep violet glow",
        accent="#ff7edb",
        violet="#b967ff",
        cyan="#00f0ff",
        green="#72f1b8",
        yellow="#fede5d",
        red="#ff4d6d",
        muted="#9585b8",
        gutter="#4b3f72",
        think_gutter="#6c5ca8",
        text="#f8f8f2",
        code_theme="monokai",
        gradient=("#ff7edb", "#b967ff", "#00f0ff"),
    ),
    "matrix": Theme(
        name="matrix",
        label="Matrix",
        description="Phosphor green terminal with vivid contrast",
        accent="#00ff9c",
        violet="#a3ffcf",
        cyan="#00ffea",
        green="#33ff66",
        yellow="#d4ff00",
        red="#ff3355",
        muted="#4f9a73",
        gutter="#1f4d35",
        think_gutter="#2e6f4e",
        text="#b8ffd0",
        code_theme="monokai",
        gradient=("#33ff66", "#00ff9c", "#00ffea"),
    ),
    "amber": Theme(
        name="amber",
        label="Amber CRT",
        description="Warm monochrome amber for a classic terminal feel",
        accent="#ffb000",
        violet="#ffd27d",
        cyan="#ffc35c",
        green="#d6e86b",
        yellow="#ffcc33",
        red="#ff6b5e",
        muted="#a88450",
        gutter="#5c4524",
        think_gutter="#7a5c2f",
        text="#ffe2b0",
        code_theme="monokai",
        gradient=("#ff8a00", "#ffb000", "#ffe08a"),
    ),
}

DEFAULT_THEME = "midnight"

_ALIASES = {
    "tokyo": "midnight",
    "tokyonight": "midnight",
    "tokyo-night": "midnight",
    "cat": "catppuccin",
    "mocha": "catppuccin",
    "neon": "synthwave",
    "synthwave84": "synthwave",
    "green": "matrix",
    "hacker": "matrix",
    "crt": "amber",
    "retro": "amber",
}

ACTIVE_THEME: Theme = THEMES[DEFAULT_THEME]

_COLOR_NAMES = (
    "ACCENT",
    "VIOLET",
    "CYAN",
    "GREEN",
    "YELLOW",
    "RED",
    "MUTED",
    "GUTTER",
    "THINK_GUTTER",
    "TEXT",
    "CODE_THEME",
)


def normalize_name(name: str | None) -> str:
    raw = (name or "").strip().lower().replace(" ", "-")
    if raw in _ALIASES:
        raw = _ALIASES[raw]
    return raw


def resolve_name(name: str | None) -> str:
    """Return a valid theme name, raising ``ValueError`` for unknown ones."""
    key = normalize_name(name)
    if not key:
        return DEFAULT_THEME
    if key not in THEMES:
        names = ", ".join(THEMES)
        raise ValueError(f"unknown theme {name!r} — choose from: {names}")
    return key


def get_theme(name: str | None = None) -> Theme:
    return THEMES[resolve_name(name)]


def theme_names() -> list[str]:
    return list(THEMES)


def theme_list() -> list[Theme]:
    return [THEMES[name] for name in THEMES]


def theme_choices_text() -> str:
    return ", ".join(THEMES)


def preference_path() -> Path:
    override = (
        os.environ.get("CUSTOMHARNESS_THEME_FILE")
        or os.environ.get("AGENT_RUN_THEME_FILE")
        or ""
    ).strip()
    if override:
        return Path(override).expanduser()
    home = os.environ.get("CUSTOMHARNESS_HOME") or os.path.expanduser("~")
    return Path(home).expanduser() / ".config" / "agent-run" / "theme.json"


def load_saved_theme() -> str | None:
    path = preference_path()
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if isinstance(data, dict):
        name = data.get("theme")
    else:
        name = data
    if not isinstance(name, str):
        return None
    key = normalize_name(name)
    return key if key in THEMES else None


def save_theme_preference(name: str) -> Path:
    key = resolve_name(name)
    path = preference_path()
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        try:
            os.chmod(path.parent, 0o700)
        except OSError:
            pass
        tmp = path.with_suffix(".json.tmp")
        tmp.write_text(
            json.dumps({"theme": key}, indent=2) + "\n", encoding="utf-8"
        )
        try:
            os.chmod(tmp, 0o600)
        except OSError:
            pass
        tmp.replace(path)
    except OSError:
        pass
    return path


def load_theme_name() -> str:
    env_name = (
        os.environ.get("CUSTOMHARNESS_THEME") or os.environ.get("AGENT_RUN_THEME")
    )
    if env_name:
        key = normalize_name(env_name)
        if key in THEMES:
            return key
    saved = load_saved_theme()
    return saved or DEFAULT_THEME


def palette_values(theme: Theme) -> dict[str, Any]:
    return {
        "ACCENT": theme.accent,
        "VIOLET": theme.violet,
        "CYAN": theme.cyan,
        "GREEN": theme.green,
        "YELLOW": theme.yellow,
        "RED": theme.red,
        "MUTED": theme.muted,
        "GUTTER": theme.gutter,
        "THINK_GUTTER": theme.think_gutter,
        "TEXT": theme.text,
        "CODE_THEME": theme.code_theme,
    }


def apply_theme(name: str | None = None) -> Theme:
    """Activate a theme and synchronize every module that imported the tokens."""
    global ACTIVE_THEME
    key = resolve_name(name)
    theme = THEMES[key]
    ACTIVE_THEME = theme
    values = palette_values(theme)

    # Update already-imported modules that hold copies of the color globals.
    # Keep the explicit list first, then catch any future module that imported
    # one of the same names.
    module_names = (
        "agent_run.ui",
        "agent_run.agent",
        "agent_run.commands",
        "agent_run.dialog",
        "agent_run.dock",
        "agent_run.lineedit",
        "agent_run.tools",
    )
    seen: set[str] = set(module_names)
    for mod_name, module in list(sys.modules.items()):
        if module is None or not mod_name.startswith("agent_run"):
            continue
        seen.add(mod_name)
    for mod_name in seen:
        module = sys.modules.get(mod_name)
        if module is None:
            continue
        for token, value in values.items():
            if token in _COLOR_NAMES and hasattr(module, token):
                setattr(module, token, value)
        if mod_name == "agent_run.ui" and hasattr(module, "_GRADIENT_STOPS"):
            setattr(module, "_GRADIENT_STOPS", theme.gradient)
    return theme
