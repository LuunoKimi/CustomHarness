"""Skill discovery and loading for agent-run.

A skill is a Markdown file with optional ``name:`` and ``description:``
frontmatter. Skills are discovered from (in priority order):

* ``skills/``, ``.run/skills/``, ``.opencode/skills/`` in the workspace;
* ``~/.run/skills/`` and ``~/.config/agent-run/skills/``.

Both ``<id>/SKILL.md`` directories and plain ``<id>.md`` files are supported.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path


@dataclass
class Skill:
    name: str
    description: str
    content: str
    path: Path
    source: str


def _split_frontmatter(text: str) -> tuple[dict[str, str], str]:
    lines = text.splitlines()
    if not lines or lines[0].strip() != "---":
        return {}, text
    meta: dict[str, str] = {}
    for index in range(1, len(lines)):
        line = lines[index]
        if line.strip() == "---":
            body = "\n".join(lines[index + 1 :]).lstrip("\n")
            return meta, body
        key, sep, value = line.partition(":")
        if sep and key.strip():
            value = value.strip()
            if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
                value = value[1:-1]
            meta[key.strip().lower()] = value
    return {}, text


def _fallback_description(body: str) -> str:
    for line in body.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#") or stripped.startswith("```"):
            continue
        return stripped[:200]
    return ""


class SkillLibrary:
    WORKSPACE_ROOTS = ("skills", ".run/skills", ".opencode/skills")

    def __init__(self, workspace: Path | str) -> None:
        self.workspace = Path(workspace).expanduser().resolve()
        self.skills: list[Skill] = []
        self.reload()

    def _roots(self) -> list[Path]:
        roots = [self.workspace / rel for rel in self.WORKSPACE_ROOTS]
        home_text = os.path.expanduser("~")
        if home_text and home_text != "~":
            home = Path(home_text)
            roots.append(home / ".run" / "skills")
            roots.append(home / ".config" / "agent-run" / "skills")
        return roots

    def _display(self, path: Path) -> str:
        try:
            return path.relative_to(self.workspace).as_posix()
        except ValueError:
            pass
        home_text = os.path.expanduser("~")
        if home_text and home_text != "~":
            try:
                return "~/" + path.relative_to(Path(home_text)).as_posix()
            except ValueError:
                pass
        return str(path)

    def reload(self) -> None:
        found: dict[str, Skill] = {}
        for root in self._roots():
            if not root.is_dir():
                continue
            try:
                entries = sorted(root.iterdir(), key=lambda item: item.name.lower())
            except OSError:
                continue
            for entry in entries:
                if entry.name.startswith("."):
                    continue
                try:
                    if entry.is_dir():
                        markdown = entry / "SKILL.md"
                        if not markdown.is_file():
                            markdown = entry / "skill.md"
                        if not markdown.is_file():
                            continue
                        default_name = entry.name
                    elif entry.is_file() and entry.suffix.lower() == ".md":
                        markdown = entry
                        default_name = entry.stem
                    else:
                        continue
                    raw = markdown.read_text(encoding="utf-8", errors="replace")
                except OSError:
                    continue
                meta, body = _split_frontmatter(raw)
                name = (meta.get("name") or default_name).strip()
                if not name:
                    continue
                key = name.lower()
                if key in found:
                    continue
                description = (meta.get("description") or _fallback_description(body)).strip()
                found[key] = Skill(
                    name=name,
                    description=description,
                    content=(body.strip() or raw.strip()),
                    path=markdown,
                    source=self._display(markdown),
                )
        self.skills = sorted(found.values(), key=lambda skill: skill.name.lower())

    def names(self) -> list[str]:
        return [skill.name for skill in self.skills]

    def get(self, name: str) -> Skill | None:
        wanted = (name or "").strip().lower()
        if not wanted:
            return None
        for skill in self.skills:
            if skill.name.lower() == wanted:
                return skill
        # A skill may have been added to disk during the session.
        self.reload()
        for skill in self.skills:
            if skill.name.lower() == wanted:
                return skill
        return None

    def prompt_block(self) -> str:
        if not self.skills:
            return ""
        lines = [
            "# Available skills",
            'Call the skill tool with name="<skill>" to load full instructions before doing work it covers.',
            "",
        ]
        for skill in self.skills:
            if skill.description:
                lines.append(f"- {skill.name}: {skill.description}")
            else:
                lines.append(f"- {skill.name}")
        return "\n".join(lines) + "\n"
