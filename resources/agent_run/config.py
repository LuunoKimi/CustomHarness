"""User configuration at ``~/.run/config`` (TOML).

The config file is created with a commented template on first run (or via
``agent-run.py --init-config``). It is intentionally stored under the user's
home directory so it works on platforms where ``/`` is not writable (Termux,
Android, etc.).

What can be configured:

* ``provider`` / ``model`` — defaults used at startup when no CLI flag or
  ``AGENT_RUN_*`` environment variable overrides them; empty starts open;
* ``[providers.<name>]`` — ``base_url``, ``api_key`` and provider extras
  (``type``, ``label``, ``headers``, ``extra_body``, ``requires_api_key``)
  for built-in providers and custom OpenAI-compatible APIs;
* ``[[models]]`` — custom or customized models: add a model the provider does
  not list, set an ``alias`` or display ``label``, or override metadata such as
  ``context_length``, ``capabilities``, ``params``, ``quant``, ``size``, and
  ``description``.
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

try:
    import tomllib
except ImportError:  # pragma: no cover - Python < 3.11
    tomllib = None  # type: ignore[assignment]

CONFIG_DIR_NAME = ".run"
CONFIG_FILE_NAME = "config"

DEFAULT_CONFIG_TEXT = """\
# agent-run configuration — created automatically on first run.
# Plain TOML; edit and restart the agent to apply changes.

# Provider and model used at startup when --provider / --model are not given
# (and AGENT_RUN_PROVIDER / AGENT_RUN_MODEL are unset).
# Leave both empty to start open and connect with /connect or /login.
provider = ""
model = ""

# Built-in providers (use /connect <name> or --provider <name>):
#   ollama      local Ollama server (native API)
#   openrouter  OpenRouter (OpenAI-compatible)
#   openai      OpenAI
#   anthropic   Anthropic / Claude (native Messages API)
#   gemini      Google Gemini (OpenAI-compatible endpoint)
#   deepseek    DeepSeek
#   groq        Groq
#   mistral     Mistral
#   xai         xAI (Grok)
#   together    Together AI
#   fireworks   Fireworks AI
#   perplexity  Perplexity
#   lmstudio    LM Studio (local, OpenAI-compatible)
#   custom      any OpenAI-compatible API — set base_url here or with --base-url
#
# API keys are read from <PROVIDER>_API_KEY (e.g. OPENAI_API_KEY), an api_key
# below, or prompts on connect.

[providers.ollama]
base_url = "http://127.0.0.1:11434"
# api_key = ""

[providers.openrouter]
base_url = "https://openrouter.ai/api/v1"
# api_key = "sk-or-..."
# referer = "https://your-site.example"
# title = "agent-run"

# Custom OpenAI-compatible API.
# Any [providers.<name>] table whose name is not built in becomes a provider.
# Unknown names default to type = "openai" (OpenAI-compatible). Other keys:
#   type = "openai" | "anthropic" | "ollama"
#   label = "Display name"
#   base_url = "https://api.example.com/v1"
#   api_key / api_key_env / requires_api_key
#   headers = { "X-Custom-Header" = "value" }
#   extra_body = { "some_flag" = true }
#
# [providers.myapi]
# label = "My API"
# base_url = "https://api.example.com/v1"
# api_key = "sk-..."
#
# Local OpenAI-compatible servers (vLLM, llama.cpp server, LM Studio, ...):
# [providers.local]
# base_url = "http://127.0.0.1:8000/v1"
# # api_key = "not-needed"
# # requires_api_key = false

[web]
# Endpoint used by the web_search tool. `{query}` is replaced with the
# URL-encoded query; DuckDuckGo's HTML endpoint works without an API key.
search_url = "https://html.duckduckgo.com/html/?q={query}"
# timeout = 20

# Custom models: add a model the provider does not list, or override metadata
# for a model it does list. Supported keys:
#   provider, name, alias, label, description, context_length, capabilities,
#   params, quant, size
# `alias` is an extra short name accepted by /model and /connect; `label` and
# `description` are shown in menus and model tables.
#
# [[models]]
# provider = "openrouter"
# name = "openai/gpt-4o-mini"
# alias = "gpt-4o-mini"
# label = "GPT-4o mini"
# context_length = 128000
# capabilities = ["tools", "thinking"]
# description = "fast and cheap general model"
#
# [[models]]
# provider = "ollama"
# name = "qwen2.5-coder:7b"
# alias = "qwen-coder"
# context_length = 32768
# capabilities = ["tools"]
"""


def config_path() -> Path:
    """Return the active config path (``RUN_CONFIG`` override, else ~/.run/config)."""
    override = (os.environ.get("RUN_CONFIG") or "").strip()
    if override:
        return Path(os.path.expanduser(override))
    home = os.path.expanduser("~")
    base = Path(home) if home and home != "~" else Path(os.getcwd())
    return base / CONFIG_DIR_NAME / CONFIG_FILE_NAME


def ensure_config() -> tuple[Path, bool]:
    """Create the config file with the default template if it is missing.

    Returns (path, created). Failures (read-only home, etc.) are non-fatal: the
    path is still returned and the agent runs with built-in defaults.
    """
    path = config_path()
    if path.exists():
        return path, False
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        try:
            os.chmod(path.parent, 0o700)
        except OSError:
            pass
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(DEFAULT_CONFIG_TEXT)
        return path, True
    except FileExistsError:
        return path, False
    except OSError:
        return path, False


@dataclass
class ModelOverride:
    provider: str = ""
    name: str = ""
    alias: str = ""
    label: str = ""
    description: str = ""
    context_length: int | None = None
    capabilities: list[str] = field(default_factory=list)
    params: str = ""
    quant: str = ""
    size: int | None = None


@dataclass
class Config:
    path: Path | None = None
    provider: str = ""
    model: str = ""
    providers: dict[str, dict[str, Any]] = field(default_factory=dict)
    models: list[ModelOverride] = field(default_factory=list)
    web: dict[str, Any] = field(default_factory=dict)
    error: str | None = None

    def provider_settings(self, name: str) -> dict[str, Any]:
        data = self.providers.get(name)
        return dict(data) if isinstance(data, dict) else {}

    def base_url(self, name: str) -> str | None:
        value = self.provider_settings(name).get("base_url")
        if isinstance(value, str) and value.strip():
            return value.strip()
        return None

    def api_key(self, name: str) -> str | None:
        value = self.provider_settings(name).get("api_key")
        if isinstance(value, str) and value.strip():
            return value.strip()
        return None

    def has_api_key(self, name: str) -> bool:
        return bool(self.api_key(name))

    def models_for(self, name: str) -> list[ModelOverride]:
        wanted = (name or "").strip().lower()
        return [
            model
            for model in self.models
            if model.provider and model.provider.lower() == wanted
        ]


def _as_str(mapping: dict[str, Any], key: str) -> str:
    value = mapping.get(key)
    return value.strip() if isinstance(value, str) and value.strip() else ""


def _as_int(mapping: dict[str, Any], key: str) -> int | None:
    value = mapping.get(key)
    if isinstance(value, bool):
        return None
    if isinstance(value, int) and value > 0:
        return value
    return None


def _parse_model_override(item: Any) -> ModelOverride | None:
    if not isinstance(item, dict):
        return None
    provider = _as_str(item, "provider").lower()
    name = _as_str(item, "name")
    alias = _as_str(item, "alias")
    if not name and not alias:
        return None
    if not provider:
        return None
    caps_raw = item.get("capabilities")
    capabilities: list[str] = []
    if isinstance(caps_raw, list):
        capabilities = [str(cap).strip() for cap in caps_raw if str(cap).strip()]
    return ModelOverride(
        provider=provider,
        name=name,
        alias=alias,
        label=_as_str(item, "label"),
        description=_as_str(item, "description"),
        context_length=_as_int(item, "context_length"),
        capabilities=capabilities,
        params=_as_str(item, "params"),
        quant=_as_str(item, "quant"),
        size=_as_int(item, "size"),
    )


def load_config(path: Path | str | None = None, create: bool = True) -> Config:
    """Load the config file, creating it with the template when missing."""
    if path is None:
        if create:
            ensure_config()
        target = config_path()
    else:
        target = Path(os.path.expanduser(str(path)))
        if create and not target.exists():
            try:
                target.parent.mkdir(parents=True, exist_ok=True)
                fd = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
                with os.fdopen(fd, "w", encoding="utf-8") as fh:
                    fh.write(DEFAULT_CONFIG_TEXT)
            except OSError:
                pass
    config = Config(path=target)
    if not target.exists():
        return config
    if tomllib is None:
        config.error = f"cannot read {target}: tomllib is not available"
        return config
    try:
        raw = target.read_bytes()
        data = tomllib.loads(raw.decode("utf-8", "replace"))
    except OSError as exc:
        config.error = f"cannot read {target}: {exc}"
        return config
    except Exception as exc:
        config.error = f"{target} is not valid TOML: {exc}"
        return config
    if not isinstance(data, dict):
        config.error = f"{target} must contain a TOML table"
        return config

    config.provider = _as_str(data, "provider").lower()
    config.model = _as_str(data, "model")

    providers = data.get("providers")
    if isinstance(providers, dict):
        for name, settings in providers.items():
            if isinstance(name, str) and isinstance(settings, dict):
                config.providers[name.strip().lower()] = dict(settings)

    models = data.get("models")
    if isinstance(models, list):
        for item in models:
            parsed = _parse_model_override(item)
            if parsed is not None:
                config.models.append(parsed)

    web = data.get("web")
    if isinstance(web, dict):
        config.web = dict(web)

    return config
