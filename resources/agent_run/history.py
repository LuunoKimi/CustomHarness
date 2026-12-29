"""Persistent conversation history for CustomHarness.

Interactive conversations are auto-saved to ``~/.customharness/history`` by
default.  A tmp session (``/history tmp`` or ``/tmp``) is written under
the system tmp directory instead and removed when the session exits.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import tempfile
import uuid
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, TYPE_CHECKING

if TYPE_CHECKING:  # pragma: no cover - typing only
    from .agent import Agent

HISTORY_VERSION = 1


def _now_iso() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def default_history_root() -> Path:
    override = os.environ.get("CUSTOMHARNESS_HISTORY_DIR") or os.environ.get(
        "AGENT_RUN_HISTORY_DIR"
    )
    if override:
        return Path(override).expanduser()
    home = os.environ.get("CUSTOMHARNESS_HOME")
    base = Path(home).expanduser() if home else Path.home() / ".customharness"
    return base / "history"


def default_temp_root() -> Path:
    override = os.environ.get("CUSTOMHARNESS_TMP_HISTORY_DIR")
    if override:
        return Path(override).expanduser()
    return Path(tempfile.gettempdir()) / "customharness" / "history"


def _clean_message_text(text: str) -> str:
    text = re.sub(r"<attached_files>.*?</attached_files>", " ", text, flags=re.S)
    return " ".join(text.split())


def _truncate(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    return text[: max(1, limit - 1)].rstrip() + "…"


def derive_title(messages: list[Any]) -> str:
    for item in messages:
        if not isinstance(item, dict) or item.get("role") != "user":
            continue
        content = item.get("content")
        if not isinstance(content, str):
            continue
        cleaned = _clean_message_text(content)
        if cleaned:
            return _truncate(cleaned, 72)
    return "New conversation"


def derive_preview(messages: list[Any]) -> str:
    for item in reversed(messages):
        if not isinstance(item, dict) or item.get("role") != "assistant":
            continue
        content = item.get("content")
        if not isinstance(content, str):
            continue
        cleaned = _clean_message_text(content)
        if cleaned:
            return _truncate(cleaned, 96)
    return ""


@dataclass
class SessionRecord:
    """Summary of one saved conversation."""

    id: str
    path: Path
    title: str
    updated_at: str
    created_at: str
    message_count: int
    model: str
    provider: str
    workspace: str
    preview: str
    temporary: bool


class SessionHistory:
    """Reads and writes conversation snapshots under a history directory."""

    def __init__(
        self,
        root: Path | str | None = None,
        temp_root: Path | str | None = None,
    ) -> None:
        self.root = Path(root).expanduser() if root else default_history_root()
        self.temp_root = (
            Path(temp_root).expanduser() if temp_root else default_temp_root()
        )
        self.temporary = False
        self.active_id: str | None = None
        self.created_at: str | None = None
        self.title_override: str | None = None
        self._active_path: Path | None = None
        self._temp_files: set[Path] = set()

    # -- paths and session identity --------------------------------------- #

    @property
    def active_root(self) -> Path:
        return self.temp_root if self.temporary else self.root

    @property
    def active_path(self) -> Path | None:
        return self._active_path

    def new_id(self) -> str:
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
        return f"{stamp}-{uuid.uuid4().hex[:4]}"

    def start_new(self, *, cleanup_temp: bool = True) -> None:
        if (
            cleanup_temp
            and self._active_path is not None
            and self._active_path in self._temp_files
        ):
            try:
                self._active_path.unlink(missing_ok=True)
            except OSError:
                pass
            self._temp_files.discard(self._active_path)
        self.active_id = None
        self.created_at = None
        self.title_override = None
        self._active_path = None

    def set_temporary(self, temporary: bool) -> None:
        temporary = bool(temporary)
        if temporary == self.temporary:
            return
        if temporary:
            # Begin a fresh temporary session so the persistent snapshot above
            # is not silently overwritten or mixed with the ephemeral chat.
            self.temporary = True
            self.start_new(cleanup_temp=False)
            return
        old_path = self._active_path
        self.temporary = False
        if (
            old_path is not None
            and old_path.exists()
            and self._same_dir(old_path.parent, self.temp_root)
        ):
            try:
                self._ensure_dir(self.root)
                dest = self.root / old_path.name
                shutil.move(str(old_path), str(dest))
                self._active_path = dest
                self._temp_files.discard(old_path)
            except OSError:
                pass

    @staticmethod
    def _same_dir(a: Path, b: Path) -> bool:
        try:
            return a.resolve() == b.resolve()
        except OSError:
            return a == b

    @staticmethod
    def _ensure_dir(path: Path) -> None:
        path.mkdir(parents=True, exist_ok=True)
        try:
            os.chmod(path, 0o700)
        except OSError:
            pass

    # -- save / load ------------------------------------------------------- #

    def save(self, agent: "Agent", title: str | None = None) -> Path | None:
        messages = getattr(agent, "messages", None) or []
        if not messages:
            return None
        if title is not None and title.strip():
            self.title_override = title.strip()
        if self.active_id is None:
            self.active_id = self.new_id()
        now = _now_iso()
        if self.created_at is None:
            self.created_at = now

        root = self.active_root
        self._ensure_dir(root)
        path = root / f"{self.active_id}.json"
        payload = agent.save_payload()
        title_text = (
            self.title_override
            if self.title_override
            else derive_title(messages)
        )
        record = {
            "history_version": HISTORY_VERSION,
            "id": self.active_id,
            "title": title_text,
            "created_at": self.created_at,
            "updated_at": now,
            "workspace": str(agent.workspace),
            "model": agent.model,
            "provider": agent.provider.name if agent.provider is not None else None,
            "message_count": len(messages),
            "preview": derive_preview(messages),
            "payload": payload,
        }
        tmp = path.with_name(path.name + ".tmp")
        tmp.write_text(
            json.dumps(record, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
        try:
            os.chmod(tmp, 0o600)
        except OSError:
            pass
        tmp.replace(path)
        self._active_path = path
        if self.temporary:
            self._temp_files.add(path)
        return path

    def save_snapshot(self, agent: "Agent", title: str | None = None) -> Path | None:
        """Save the active conversation to persistent history even from /tmp."""
        if self.temporary:
            self.set_temporary(False)
        return self.save(agent, title=title)

    def _read_data(self, path: Path) -> dict[str, Any]:
        data = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            raise ValueError("not a saved conversation object")
        return data

    def _record_from_data(
        self, path: Path, data: dict[str, Any], *, temporary: bool
    ) -> SessionRecord:
        payload = data.get("payload")
        if not isinstance(payload, dict):
            payload = data
        messages = payload.get("messages") if isinstance(payload, dict) else []
        if not isinstance(messages, list):
            messages = []
        created = data.get("created_at")
        updated = data.get("updated_at")
        if not isinstance(created, str) or not created:
            try:
                created = datetime.fromtimestamp(path.stat().st_mtime).astimezone().isoformat(
                    timespec="seconds"
                )
            except OSError:
                created = ""
        if not isinstance(updated, str) or not updated:
            updated = created
        title = data.get("title")
        if not isinstance(title, str) or not title.strip():
            title = derive_title(messages)
        preview = data.get("preview")
        if not isinstance(preview, str):
            preview = derive_preview(messages)
        model = data.get("model") or payload.get("model") or ""
        provider = data.get("provider") or payload.get("provider") or ""
        workspace = data.get("workspace") or ""
        message_count = data.get("message_count")
        if not isinstance(message_count, int):
            message_count = len(messages)
        session_id = data.get("id")
        if not isinstance(session_id, str) or not session_id:
            session_id = path.stem
        return SessionRecord(
            id=session_id,
            path=path,
            title=title,
            updated_at=str(updated),
            created_at=str(created),
            message_count=message_count,
            model=str(model),
            provider=str(provider),
            workspace=str(workspace),
            preview=preview,
            temporary=temporary,
        )

    def list_sessions(self, *, include_temp: bool = True) -> list[SessionRecord]:
        records: list[SessionRecord] = []
        roots = [(self.root, False)]
        if include_temp and not self._same_dir(self.temp_root, self.root):
            roots.append((self.temp_root, True))
        for root, temporary in roots:
            try:
                paths = sorted(root.glob("*.json"))
            except OSError:
                paths = []
            for path in paths:
                try:
                    data = self._read_data(path)
                    record = self._record_from_data(
                        path, data, temporary=temporary
                    )
                except (OSError, ValueError, json.JSONDecodeError):
                    continue
                records.append(record)
        records.sort(key=lambda r: (r.updated_at, r.created_at, r.id), reverse=True)
        return records

    def find(self, query: str) -> SessionRecord:
        raw = (query or "").strip()
        if not raw:
            raise ValueError("missing session id or number")
        direct = Path(raw).expanduser()
        try:
            if direct.is_file():
                data = self._read_data(direct)
                temporary = self._same_dir(
                    direct.parent, self.temp_root
                ) and not self._same_dir(direct.parent, self.root)
                return self._record_from_data(
                    direct, data, temporary=temporary
                )
        except OSError:
            pass
        records = self.list_sessions()
        if raw.isdigit():
            index = int(raw) - 1
            if 0 <= index < len(records):
                return records[index]
        for record in records:
            if record.id == raw:
                return record
        matches = [record for record in records if record.id.startswith(raw)]
        if len(matches) == 1:
            return matches[0]
        if len(matches) > 1:
            raise ValueError(f"ambiguous session id {raw!r} — use more characters")
        title_matches = [
            record for record in records if record.title.lower() == raw.lower()
        ]
        if len(title_matches) == 1:
            return title_matches[0]
        raise ValueError(f"no saved session matches {raw!r}")

    def read_payload(self, query: str) -> tuple[SessionRecord, dict[str, Any]]:
        record = self.find(query)
        data = self._read_data(record.path)
        payload = data.get("payload")
        if not isinstance(payload, dict):
            payload = data
        return record, payload

    def load_into(self, agent: "Agent", query: str) -> tuple[SessionRecord, str]:
        record, payload = self.read_payload(query)
        note = agent.load_payload(payload)
        self.active_id = record.id
        self.created_at = record.created_at or _now_iso()
        self.title_override = record.title
        self._active_path = record.path
        self.temporary = record.temporary
        if record.temporary:
            self._temp_files.add(record.path)
        return record, note

    def delete(self, query: str) -> SessionRecord:
        record = self.find(query)
        try:
            record.path.unlink(missing_ok=True)
        except OSError as exc:
            raise OSError(f"could not delete {record.path}: {exc}") from exc
        self._temp_files.discard(record.path)
        if self._active_path is not None and self._active_path == record.path:
            self.active_id = None
            self.created_at = None
            self.title_override = None
            self._active_path = None
        return record

    def cleanup_temp(self) -> None:
        for path in list(self._temp_files):
            try:
                path.unlink(missing_ok=True)
            except OSError:
                pass
        self._temp_files.clear()
        try:
            self.temp_root.rmdir()
        except OSError:
            pass
