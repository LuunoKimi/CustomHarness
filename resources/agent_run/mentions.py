"""Expansion of ``@path`` file mentions in user messages.

A mention is an ``@token`` at the start of a message or after whitespace. The
referenced file (or directory listing) is read from the workspace and appended
to the message sent to the model inside ``<attached_files>`` tags; the visible
prompt text still shows the original ``@path``.
"""

from __future__ import annotations

import re

from .tools import MAX_FILE_BYTES, ToolError, Workspace

MENTION_RE = re.compile(r"(?<![\w@])@([^\s@]+)")
TRAILING_PUNCTUATION = ",.;:!?)]}\"'"


def expand_mentions(
    ws: Workspace,
    text: str,
    max_files: int = 10,
    max_chars_per_file: int = 40_000,
    max_total_chars: int = 120_000,
) -> tuple[str, list[str], list[str]]:
    """Return (augmented_text, attached_records, error_messages)."""
    matches = list(MENTION_RE.finditer(text or ""))
    if not matches:
        return text, [], []

    blocks: list[str] = []
    records: list[str] = []
    errors: list[str] = []
    seen: set[str] = set()
    budget = max_total_chars

    for match in matches:
        raw = match.group(1)
        candidates = [raw]
        stripped = raw.rstrip(TRAILING_PUNCTUATION)
        if stripped and stripped != raw:
            candidates.append(stripped)
        target = None
        last_error = "path does not exist"
        for candidate in candidates:
            try:
                target = ws.resolve(candidate, must_exist=True)
                break
            except ToolError as exc:
                last_error = str(exc)
        if target is None:
            errors.append(f"@{raw}: {last_error}")
            continue

        rel = ws.rel(target)
        if rel in seen:
            continue
        if len(seen) >= max_files:
            errors.append(f"@{raw}: skipped (too many @ mentions; max {max_files})")
            continue
        seen.add(rel)

        if target.is_dir():
            try:
                entries = sorted(
                    target.iterdir(),
                    key=lambda item: (0 if item.is_dir() else 1, item.name.lower()),
                )
            except OSError as exc:
                errors.append(f"@{raw}: cannot list directory: {exc}")
                continue
            lines: list[str] = []
            for entry in entries[:200]:
                try:
                    is_dir = entry.is_dir()
                except OSError:
                    is_dir = False
                lines.append(entry.name + "/" if is_dir else entry.name)
            if len(entries) > 200:
                lines.append(f"… (+{len(entries) - 200} more entries)")
            blocks.append(
                f'<file path="{rel}/" type="directory">\n'
                + "\n".join(lines)
                + "\n</file>"
            )
            records.append(f"{rel}/ ({len(entries)} entries)")
            continue

        if budget <= 0:
            errors.append(f"@{raw}: skipped (attachment size limit reached)")
            continue
        try:
            with open(target, "rb") as fh:
                data = fh.read(MAX_FILE_BYTES + 1)
        except OSError as exc:
            errors.append(f"@{raw}: cannot read: {exc}")
            continue
        if len(data) > MAX_FILE_BYTES:
            errors.append(f"@{raw}: file is larger than {MAX_FILE_BYTES} bytes")
            continue
        if b"\x00" in data[:4096]:
            errors.append(f"@{raw}: looks like a binary file")
            continue
        content = data.decode("utf-8", errors="replace")
        line_count = len(content.splitlines())
        limit = min(max_chars_per_file, budget)
        truncated = len(content) > limit
        if truncated:
            content = content[:limit]
        budget -= len(content)
        note = "\n… (truncated)" if truncated else ""
        blocks.append(
            f'<file path="{rel}" lines="{line_count}">\n{content}{note}\n</file>'
        )
        records.append(
            f"{rel} ({line_count} lines" + (", truncated" if truncated else "") + ")"
        )

    if not blocks and not errors:
        return text, [], []
    output = text
    if blocks:
        output += "\n\n<attached_files>\n" + "\n\n".join(blocks) + "\n</attached_files>"
    if errors:
        output += (
            "\n\n<attachment_errors>\n" + "\n".join(errors) + "\n</attachment_errors>"
        )
    return output, records, errors
