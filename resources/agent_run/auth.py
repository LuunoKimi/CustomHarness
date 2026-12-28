"""Local credential store for providers saved through the connect UI.

Credentials are stored outside the TOML config in ``~/.customharness/auth.json``
(mode 600) so API keys can be pasted once in the interactive UI and reused.
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path


def default_auth_path() -> Path:
    override = os.environ.get("CUSTOMHARNESS_AUTH_FILE") or os.environ.get(
        "AGENT_RUN_AUTH_FILE"
    )
    if override:
        return Path(override).expanduser()
    home = os.environ.get("CUSTOMHARNESS_HOME")
    base = Path(home).expanduser() if home else Path.home() / ".customharness"
    return base / "auth.json"


@dataclass
class Credential:
    provider: str
    api_key: str = ""
    base_url: str = ""
    updated_at: str = ""

    @property
    def has_key(self) -> bool:
        return bool(self.api_key)

    def masked_key(self) -> str:
        if not self.api_key:
            return "(no key)"
        tail = self.api_key[-4:] if len(self.api_key) >= 4 else self.api_key
        return "••••" + tail


class AuthStore:
    """Tiny JSON-backed credential store keyed by provider name."""

    def __init__(self, path: Path | str | None = None) -> None:
        self.path = Path(path).expanduser() if path else default_auth_path()

    def _load_raw(self) -> dict[str, dict[str, str]]:
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError, json.JSONDecodeError):
            return {}
        if not isinstance(data, dict):
            return {}
        raw = data.get("credentials")
        if not isinstance(raw, dict):
            return {}
        cleaned: dict[str, dict[str, str]] = {}
        for name, item in raw.items():
            if not isinstance(name, str) or not isinstance(item, dict):
                continue
            provider = name.strip().lower()
            if not provider:
                continue
            api_key = item.get("api_key")
            base_url = item.get("base_url")
            updated = item.get("updated_at")
            entry: dict[str, str] = {}
            if isinstance(api_key, str) and api_key.strip():
                entry["api_key"] = api_key.strip()
            if isinstance(base_url, str) and base_url.strip():
                entry["base_url"] = base_url.strip()
            if not entry:
                continue
            if isinstance(updated, str) and updated:
                entry["updated_at"] = updated
            cleaned[provider] = entry
        return cleaned

    def _save_raw(self, raw: dict[str, dict[str, str]]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        try:
            os.chmod(self.path.parent, 0o700)
        except OSError:
            pass
        payload = {"version": 1, "credentials": raw}
        tmp = self.path.with_name(self.path.name + ".tmp")
        tmp.write_text(
            json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
        try:
            os.chmod(tmp, 0o600)
        except OSError:
            pass
        tmp.replace(self.path)

    @staticmethod
    def _credential(provider: str, item: dict[str, str]) -> Credential:
        return Credential(
            provider=provider,
            api_key=str(item.get("api_key") or ""),
            base_url=str(item.get("base_url") or ""),
            updated_at=str(item.get("updated_at") or ""),
        )

    def get(self, provider: str) -> Credential | None:
        name = (provider or "").strip().lower()
        if not name:
            return None
        item = self._load_raw().get(name)
        return self._credential(name, item) if item else None

    def list(self) -> list[Credential]:
        raw = self._load_raw()
        return [self._credential(name, raw[name]) for name in sorted(raw)]

    def update(
        self,
        provider: str,
        *,
        api_key: str | None = None,
        base_url: str | None = None,
    ) -> Credential | None:
        """Create/update a credential; pass empty strings to clear a field.

        Returns the saved credential, or None when the entry was removed.
        """
        name = (provider or "").strip().lower()
        if not name:
            return None
        raw = self._load_raw()
        existing = dict(raw.get(name, {}))
        if api_key is not None:
            key = api_key.strip()
            if key:
                existing["api_key"] = key
            else:
                existing.pop("api_key", None)
        if base_url is not None:
            url = base_url.strip()
            if url:
                existing["base_url"] = url
            else:
                existing.pop("base_url", None)
        if not existing:
            raw.pop(name, None)
            self._save_raw(raw)
            return None
        existing["updated_at"] = datetime.now().astimezone().isoformat(timespec="seconds")
        raw[name] = existing
        self._save_raw(raw)
        return self._credential(name, existing)

    def delete(self, provider: str) -> bool:
        name = (provider or "").strip().lower()
        raw = self._load_raw()
        if name not in raw:
            return False
        raw.pop(name, None)
        self._save_raw(raw)
        return True
