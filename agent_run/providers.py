"""LLM providers for agent-run.

Every provider exposes the same small interface:

    list_models() -> list[ModelInfo]
    model_info(model) -> ModelInfo
    chat(model, messages, tools, options, think) -> iterator of events
    pull(model) -> iterator of progress events   (Ollama only)

Events yielded by chat():
    {"type": "thinking", "text": ...}
    {"type": "content", "text": ...}
    {"type": "tool_call", "id": str | None, "name": str, "arguments": dict}
    {"type": "done", "stats": {...}}

Internal message format (provider neutral):
    {"role": "system", "content": str}
    {"role": "user", "content": str}
    {"role": "assistant", "content": str, "tool_calls": [{"id","name","arguments"}]}
    {"role": "tool", "tool_call_id": str, "tool_name": str, "content": str, "is_error": bool}

Built-in providers:
    ollama      native Ollama API (local models)
    openrouter  OpenRouter (OpenAI-compatible)
    openai      OpenAI
    anthropic   Anthropic Messages API (Claude)
    gemini      Google Gemini (OpenAI-compatible endpoint)
    deepseek    DeepSeek
    groq        Groq
    mistral     Mistral
    xai         xAI (Grok)
    together    Together AI
    fireworks   Fireworks AI
    perplexity  Perplexity
    lmstudio    LM Studio (local, OpenAI-compatible)
    custom      any OpenAI-compatible endpoint (set base_url)

Any additional ``[providers.<name>]`` table in the config file also becomes a
provider. Unknown names default to ``type = "openai"`` (OpenAI-compatible);
``type = "anthropic"`` and ``type = "ollama"`` are also supported.
"""

from __future__ import annotations

import http.client
import json
import os
import re
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from dataclasses import dataclass, field, replace
from typing import Any, Iterator

from . import __version__
from .ui import format_size

DEFAULT_OLLAMA_HOST = "http://127.0.0.1:11434"
DEFAULT_OPENROUTER_BASE = "https://openrouter.ai/api/v1"
USER_AGENT = f"agent-run/{__version__}"


class ProviderError(Exception):
    """Any failure while talking to an LLM provider."""


@dataclass
class ModelInfo:
    name: str
    provider: str
    params: str = ""
    quant: str = ""
    size: int | None = None
    context_length: int | None = None
    capabilities: list[str] = field(default_factory=list)
    alias: str = ""
    label: str = ""
    description: str = ""

    @property
    def supports_tools(self) -> bool:
        """Assume tool support unless the provider explicitly lists capabilities."""
        if self.capabilities:
            return "tools" in self.capabilities
        return True

    @property
    def supports_thinking(self) -> bool:
        return "thinking" in self.capabilities

    def meta_line(self) -> str:
        bits = [self.params, self.quant, format_size(self.size) if self.size else ""]
        return " · ".join(bit for bit in bits if bit and bit != "?")


# --------------------------------------------------------------------------- #
# HTTP helpers
# --------------------------------------------------------------------------- #

def _env(name: str) -> str:
    if not name:
        return ""
    return (os.environ.get(name) or "").strip()


def _normalize_url(url: str | None, default: str = "") -> str:
    url = (url or "").strip().rstrip("/")
    return url or default.strip().rstrip("/")


def normalize_ollama_host(host: str | None) -> str:
    host = (host or "").strip().rstrip("/")
    if not host:
        return DEFAULT_OLLAMA_HOST
    if "://" not in host:
        host = "http://" + host
    parsed = urllib.parse.urlsplit(host)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise ValueError(f"invalid Ollama host: {host!r}")
    return host


def _extract_error(raw: str) -> str:
    raw = raw.strip()
    if not raw:
        return ""
    try:
        obj = json.loads(raw)
    except json.JSONDecodeError:
        return raw
    if isinstance(obj, dict):
        err = obj.get("error")
        if isinstance(err, dict):
            return str(err.get("message") or err)
        if err:
            return str(err)
        msg = obj.get("message")
        if msg:
            return str(msg)
    return raw


def _http_error_message(exc: urllib.error.HTTPError) -> str:
    detail = ""
    try:
        detail = _extract_error(exc.read().decode("utf-8", "replace"))
    except Exception:
        detail = ""
    if exc.code == 404 and detail:
        return f"server returned 404: {detail}"
    if detail:
        return f"HTTP {exc.code}: {detail}"
    return f"HTTP {exc.code} {exc.reason}"


def _open_request(
    method: str,
    url: str,
    headers: dict[str, str],
    payload: dict[str, Any] | None,
    timeout: float,
    base_url: str,
) -> Any:
    data = None
    headers = dict(headers)
    if payload is not None:
        data = json.dumps(payload).encode("utf-8")
        headers["Content-Type"] = "application/json"
    request = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        return urllib.request.urlopen(request, timeout=timeout)
    except urllib.error.HTTPError as exc:
        raise ProviderError(_http_error_message(exc)) from None
    except urllib.error.URLError as exc:
        reason = exc.reason
        if isinstance(reason, TimeoutError):
            raise ProviderError(
                f"request to {base_url} timed out after {timeout:g}s"
            ) from None
        detail = getattr(reason, "strerror", None) or str(reason)
        raise ProviderError(
            f"cannot reach {base_url} ({detail})"
        ) from None
    except TimeoutError:
        raise ProviderError(
            f"request to {base_url} timed out after {timeout:g}s"
        ) from None
    except (OSError, http.client.HTTPException) as exc:
        raise ProviderError(f"connection to {base_url} failed: {exc}") from None


def _iter_decoded_lines(response: Any, base_url: str) -> Iterator[str]:
    try:
        for raw in response:
            yield raw.decode("utf-8", "replace").rstrip("\r\n")
    except TimeoutError:
        raise ProviderError(
            f"connection to {base_url} timed out while waiting for the reply"
        ) from None
    except (OSError, http.client.HTTPException) as exc:
        raise ProviderError(f"connection lost while streaming: {exc}") from None


def _parse_arguments(raw: Any) -> dict[str, Any]:
    if isinstance(raw, dict):
        return raw
    if isinstance(raw, str):
        text = raw.strip()
        if not text:
            return {}
        try:
            value = json.loads(text)
        except json.JSONDecodeError:
            return {"_raw": raw}
        return value if isinstance(value, dict) else {"value": value}
    if raw is None:
        return {}
    return {"value": raw}


def _content_text(value: Any) -> str:
    """Extract text from an OpenAI-style content field (string or block list)."""
    if isinstance(value, str):
        return value
    if isinstance(value, list):
        parts: list[str] = []
        for item in value:
            if isinstance(item, str):
                parts.append(item)
            elif isinstance(item, dict):
                text = item.get("text")
                if isinstance(text, str):
                    parts.append(text)
        return "".join(parts)
    return ""


def _as_int(value: Any) -> int:
    return value if isinstance(value, int) and not isinstance(value, bool) else 0


def resolve_model_name(name: str, available: list[str]) -> str | None:
    """Map user input like 'llama3' to an installed name like 'llama3:latest'."""
    name = name.strip()
    if not name:
        return None
    if name in available:
        return name
    if f"{name}:latest" in available:
        return f"{name}:latest"
    matches = [item for item in available if item.startswith(name + ":")]
    if len(matches) == 1:
        return matches[0]
    return None


# --------------------------------------------------------------------------- #
# Provider specs (built-in platforms + config-defined custom providers)
# --------------------------------------------------------------------------- #

@dataclass(frozen=True)
class ProviderSpec:
    name: str
    label: str
    kind: str = "openai"  # openai | anthropic | ollama
    default_base: str = ""
    env_key: str = ""
    env_base: str = ""
    env_model: str = ""
    env_key_aliases: tuple[str, ...] = ()
    requires_api_key: bool = True
    local: bool = False
    supports_pull: bool = False

    def resolve_base(self) -> str:
        env_value = _env(self.env_base) if self.env_base else ""
        return _normalize_url(env_value, self.default_base)

    def resolve_api_key(self) -> str | None:
        for variable in (self.env_key, *self.env_key_aliases):
            value = _env(variable) if variable else ""
            if value:
                return value
        return None


BUILTIN_SPECS: dict[str, ProviderSpec] = {
    "ollama": ProviderSpec(
        name="ollama",
        label="Ollama",
        kind="ollama",
        default_base=DEFAULT_OLLAMA_HOST,
        env_key="OLLAMA_API_KEY",
        env_base="OLLAMA_HOST",
        env_model="OLLAMA_MODEL",
        requires_api_key=False,
        local=True,
        supports_pull=True,
    ),
    "openrouter": ProviderSpec(
        name="openrouter",
        label="OpenRouter",
        default_base=DEFAULT_OPENROUTER_BASE,
        env_key="OPENROUTER_API_KEY",
        env_base="OPENROUTER_BASE_URL",
        env_model="OPENROUTER_MODEL",
    ),
    "openai": ProviderSpec(
        name="openai",
        label="OpenAI",
        default_base="https://api.openai.com/v1",
        env_key="OPENAI_API_KEY",
        env_base="OPENAI_BASE_URL",
        env_model="OPENAI_MODEL",
    ),
    "anthropic": ProviderSpec(
        name="anthropic",
        label="Anthropic",
        kind="anthropic",
        default_base="https://api.anthropic.com/v1",
        env_key="ANTHROPIC_API_KEY",
        env_base="ANTHROPIC_BASE_URL",
        env_model="ANTHROPIC_MODEL",
    ),
    "gemini": ProviderSpec(
        name="gemini",
        label="Google Gemini",
        default_base="https://generativelanguage.googleapis.com/v1beta/openai",
        env_key="GEMINI_API_KEY",
        env_base="GEMINI_BASE_URL",
        env_model="GEMINI_MODEL",
        env_key_aliases=("GOOGLE_API_KEY",),
    ),
    "deepseek": ProviderSpec(
        name="deepseek",
        label="DeepSeek",
        default_base="https://api.deepseek.com/v1",
        env_key="DEEPSEEK_API_KEY",
        env_base="DEEPSEEK_BASE_URL",
        env_model="DEEPSEEK_MODEL",
    ),
    "groq": ProviderSpec(
        name="groq",
        label="Groq",
        default_base="https://api.groq.com/openai/v1",
        env_key="GROQ_API_KEY",
        env_base="GROQ_BASE_URL",
        env_model="GROQ_MODEL",
    ),
    "mistral": ProviderSpec(
        name="mistral",
        label="Mistral",
        default_base="https://api.mistral.ai/v1",
        env_key="MISTRAL_API_KEY",
        env_base="MISTRAL_BASE_URL",
        env_model="MISTRAL_MODEL",
    ),
    "xai": ProviderSpec(
        name="xai",
        label="xAI",
        default_base="https://api.x.ai/v1",
        env_key="XAI_API_KEY",
        env_base="XAI_BASE_URL",
        env_model="XAI_MODEL",
    ),
    "together": ProviderSpec(
        name="together",
        label="Together AI",
        default_base="https://api.together.xyz/v1",
        env_key="TOGETHER_API_KEY",
        env_base="TOGETHER_BASE_URL",
        env_model="TOGETHER_MODEL",
    ),
    "fireworks": ProviderSpec(
        name="fireworks",
        label="Fireworks AI",
        default_base="https://api.fireworks.ai/inference/v1",
        env_key="FIREWORKS_API_KEY",
        env_base="FIREWORKS_BASE_URL",
        env_model="FIREWORKS_MODEL",
    ),
    "perplexity": ProviderSpec(
        name="perplexity",
        label="Perplexity",
        default_base="https://api.perplexity.ai",
        env_key="PERPLEXITY_API_KEY",
        env_base="PERPLEXITY_BASE_URL",
        env_model="PERPLEXITY_MODEL",
    ),
    "lmstudio": ProviderSpec(
        name="lmstudio",
        label="LM Studio",
        default_base="http://127.0.0.1:1234/v1",
        env_key="LMSTUDIO_API_KEY",
        env_base="LMSTUDIO_BASE_URL",
        env_model="LMSTUDIO_MODEL",
        requires_api_key=False,
        local=True,
    ),
    "custom": ProviderSpec(
        name="custom",
        label="Custom (OpenAI-compatible)",
        default_base="",
        env_key="CUSTOM_API_KEY",
        env_base="CUSTOM_BASE_URL",
        env_model="CUSTOM_MODEL",
        requires_api_key=False,
    ),
}

SPEC_ALIASES: dict[str, str] = {
    "claude": "anthropic",
    "google": "gemini",
    "openai-compatible": "custom",
    "openai_compatible": "custom",
    "compat": "custom",
}

PROVIDER_NAMES = tuple(BUILTIN_SPECS)


def _clean_provider_name(name: str) -> str:
    return (name or "").strip().lower()


def _custom_spec_from_settings(name: str, settings: dict[str, Any]) -> ProviderSpec:
    kind_raw = str(
        settings.get("type") or settings.get("api") or settings.get("kind") or "openai"
    ).strip().lower()
    kind = {
        "openai": "openai",
        "openai-compatible": "openai",
        "openai_compatible": "openai",
        "compat": "openai",
        "anthropic": "anthropic",
        "claude": "anthropic",
        "ollama": "ollama",
    }.get(kind_raw, "openai")
    upper = re.sub(r"[^A-Za-z0-9]+", "_", name).strip("_").upper() or "CUSTOM"
    label = str(settings.get("label") or "").strip() or name.replace("-", " ").replace("_", " ").title()
    default_base = str(settings.get("base_url") or "").strip()
    env_key = str(settings.get("api_key_env") or settings.get("env_key") or f"{upper}_API_KEY").strip()
    env_base = str(settings.get("base_url_env") or settings.get("env_base") or f"{upper}_BASE_URL").strip()
    env_model = str(settings.get("model_env") or settings.get("env_model") or f"{upper}_MODEL").strip()
    requires = settings.get("requires_api_key")
    requires_key = requires if isinstance(requires, bool) else False
    local = settings.get("local")
    is_local = local if isinstance(local, bool) else (kind == "ollama")
    return ProviderSpec(
        name=name,
        label=label,
        kind=kind,
        default_base=default_base,
        env_key=env_key,
        env_base=env_base,
        env_model=env_model,
        requires_api_key=requires_key,
        local=is_local,
        supports_pull=(kind == "ollama"),
    )


def _resolve_spec_and_settings(
    name: str,
    config: Any = None,
    settings: dict[str, Any] | None = None,
    base_url: str | None = None,
) -> tuple[ProviderSpec | None, dict[str, Any]]:
    raw = _clean_provider_name(name)
    mapped = SPEC_ALIASES.get(raw, raw)
    cfg_settings: dict[str, Any] = {}
    if config is not None:
        cfg_settings = config.provider_settings(mapped)
        if not cfg_settings and raw != mapped:
            cfg_settings = config.provider_settings(raw)
    effective: dict[str, Any] = dict(cfg_settings)
    if isinstance(settings, dict):
        effective.update(settings)

    if mapped in BUILTIN_SPECS:
        spec = BUILTIN_SPECS[mapped]
        updates: dict[str, Any] = {}
        label = effective.get("label")
        if isinstance(label, str) and label.strip():
            updates["label"] = label.strip()
        env_key = effective.get("api_key_env") or effective.get("env_key")
        if isinstance(env_key, str) and env_key.strip():
            updates["env_key"] = env_key.strip()
        env_base = effective.get("base_url_env") or effective.get("env_base")
        if isinstance(env_base, str) and env_base.strip():
            updates["env_base"] = env_base.strip()
        env_model = effective.get("model_env") or effective.get("env_model")
        if isinstance(env_model, str) and env_model.strip():
            updates["env_model"] = env_model.strip()
        requires = effective.get("requires_api_key")
        if isinstance(requires, bool):
            updates["requires_api_key"] = requires
        if updates:
            spec = replace(spec, **updates)
        return spec, effective

    if config is not None and mapped in config.providers:
        return _custom_spec_from_settings(mapped, effective), effective
    if base_url is not None and str(base_url).strip():
        return _custom_spec_from_settings(mapped, effective), effective
    return None, effective


def provider_spec(
    name: str,
    config: Any = None,
    settings: dict[str, Any] | None = None,
    base_url: str | None = None,
) -> ProviderSpec | None:
    spec, _ = _resolve_spec_and_settings(name, config, settings, base_url)
    return spec


def provider_names(config: Any = None) -> tuple[str, ...]:
    names = list(BUILTIN_SPECS)
    if config is not None:
        for name in getattr(config, "providers", {}) or {}:
            key = _clean_provider_name(name)
            if key and key not in BUILTIN_SPECS and key not in SPEC_ALIASES and key not in names:
                names.append(key)
    return tuple(names)


def provider_specs(config: Any = None) -> list[ProviderSpec]:
    specs: list[ProviderSpec] = []
    for name in provider_names(config):
        spec = provider_spec(name, config)
        if spec is not None:
            specs.append(spec)
    return specs


def provider_label(name: str, config: Any = None) -> str:
    spec = provider_spec(name, config)
    return spec.label if spec is not None else name


# --------------------------------------------------------------------------- #
# Base provider
# --------------------------------------------------------------------------- #

def apply_model_overrides(
    provider_name: str, models: list[ModelInfo], overrides: list[Any] | None
) -> list[ModelInfo]:
    """Merge config-defined custom models into a provider's model list.

    Entries are matched by ``name`` (or existing alias). An entry with an
    unknown name adds a new model; fields present on the override replace the
    provider's metadata.
    """
    if not overrides:
        return models
    by_name = {model.name: model for model in models}
    by_alias = {model.alias: model for model in models if model.alias}
    for override in overrides:
        owner = str(getattr(override, "provider", "") or "").strip().lower()
        if owner and owner != provider_name:
            continue
        name = str(getattr(override, "name", "") or "").strip()
        alias = str(getattr(override, "alias", "") or "").strip()
        target = by_name.get(name) if name else None
        if target is None and alias:
            target = by_alias.get(alias)
        if target is None and name:
            target = ModelInfo(name=name, provider=provider_name)
            models.append(target)
            by_name[name] = target
        if target is None:
            continue
        if alias:
            target.alias = alias
            by_alias[alias] = target
        label = str(getattr(override, "label", "") or "").strip()
        if label:
            target.label = label
        description = str(getattr(override, "description", "") or "").strip()
        if description:
            target.description = description
        context = getattr(override, "context_length", None)
        if isinstance(context, int) and context > 0:
            target.context_length = context
        caps = getattr(override, "capabilities", None)
        if caps:
            target.capabilities = [str(cap) for cap in caps]
        params = str(getattr(override, "params", "") or "").strip()
        if params:
            target.params = params
        quant = str(getattr(override, "quant", "") or "").strip()
        if quant:
            target.quant = quant
        size = getattr(override, "size", None)
        if isinstance(size, (int, float)) and size > 0:
            target.size = size
    return models


def resolve_model(candidate: str, models: list[ModelInfo]) -> ModelInfo | None:
    """Resolve a user-supplied name or alias against a list of models."""
    wanted = (candidate or "").strip()
    if not wanted:
        return None
    lowered = wanted.lower()
    for model in models:
        if model.name == wanted or (model.alias and model.alias == wanted):
            return model
    for model in models:
        if model.name.lower() == lowered or (
            model.alias and model.alias.lower() == lowered
        ):
            return model
    names = [model.name for model in models]
    exact = resolve_model_name(wanted, names)
    if exact is not None:
        return next((model for model in models if model.name == exact), None)
    matches = [
        model
        for model in models
        if model.alias and model.alias.lower().startswith(lowered)
    ]
    if len(matches) == 1:
        return matches[0]
    return None


class Provider:
    name = "base"
    label = "Base"
    kind = "openai"
    supports_pull = False
    accepts_think = False
    env_key = ""
    env_model = ""
    requires_api_key = False
    local = False

    def __init__(
        self,
        base_url: str,
        api_key: str | None = None,
        timeout: float = 600.0,
        settings: dict[str, Any] | None = None,
        model_overrides: list[Any] | None = None,
        spec: ProviderSpec | None = None,
    ) -> None:
        self.base_url = (base_url or "").rstrip("/")
        self.api_key = api_key
        self.timeout = timeout
        self.settings = dict(settings or {})
        self.model_overrides = list(model_overrides or [])
        if spec is not None:
            self.spec = spec
            self.name = spec.name
            self.label = spec.label
            self.kind = spec.kind
            self.supports_pull = spec.supports_pull
            self.env_key = spec.env_key
            self.env_model = spec.env_model
            self.requires_api_key = spec.requires_api_key
            self.local = spec.local

    # -- low level -------------------------------------------------------- #

    def _extra_headers(self) -> dict[str, str]:
        headers: dict[str, str] = {}
        raw = self.settings.get("headers")
        if isinstance(raw, dict):
            for key, value in raw.items():
                if isinstance(key, str) and key.strip() and value is not None:
                    headers[key.strip()] = str(value)
        return headers

    def _headers(self, accept: str = "application/json") -> dict[str, str]:
        headers = {"Accept": accept, "User-Agent": USER_AGENT}
        headers.update(self._extra_headers())
        if self.api_key:
            header_name = str(self.settings.get("api_key_header") or "Authorization").strip() or "Authorization"
            if header_name.lower() == "authorization":
                headers[header_name] = f"Bearer {self.api_key}"
            else:
                prefix = str(self.settings.get("api_key_prefix") or "").strip()
                headers[header_name] = f"{prefix} {self.api_key}".strip() if prefix else self.api_key
        return headers

    def _request_json(
        self,
        method: str,
        path: str,
        payload: dict[str, Any] | None = None,
        timeout: float | None = None,
    ) -> Any:
        url = self.base_url + path
        effective = self.timeout if timeout is None else timeout
        response = _open_request(
            method, url, self._headers(), payload, effective, self.base_url
        )
        try:
            raw = response.read().decode("utf-8", "replace")
        except TimeoutError:
            raise ProviderError(f"request to {self.base_url} timed out") from None
        except (OSError, http.client.HTTPException) as exc:
            raise ProviderError(f"connection to {self.base_url} failed: {exc}") from None
        finally:
            response.close()
        try:
            return json.loads(raw)
        except json.JSONDecodeError:
            raise ProviderError("server returned invalid JSON") from None

    def _open_stream(self, path: str, payload: dict[str, Any]) -> Any:
        headers = self._headers(
            accept="text/event-stream, application/x-ndjson, application/json"
        )
        return _open_request(
            "POST", self.base_url + path, headers, payload, self.timeout, self.base_url
        )

    # -- public API ------------------------------------------------------- #

    def list_models(self) -> list[ModelInfo]:
        raise ProviderError(f"{self.label} does not support listing models")

    def model_info(self, model: str) -> ModelInfo:
        return ModelInfo(name=model, provider=self.name)

    def chat(
        self,
        model: str,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None = None,
        options: dict[str, Any] | None = None,
        think: bool | None = None,
    ) -> Iterator[dict[str, Any]]:
        raise ProviderError(f"{self.label} does not support chat")

    def pull(self, name: str) -> Iterator[dict[str, Any]]:
        raise ProviderError(f"{self.label} does not support pulling models")


# --------------------------------------------------------------------------- #
# Ollama (native API)
# --------------------------------------------------------------------------- #

def _ollama_stats(final: dict[str, Any], elapsed: float) -> dict[str, Any]:
    info: dict[str, Any] = {"wall_seconds": round(elapsed, 2)}
    prompt_tokens = final.get("prompt_eval_count")
    completion_tokens = final.get("eval_count")
    if isinstance(prompt_tokens, int):
        info["prompt_tokens"] = prompt_tokens
    if isinstance(completion_tokens, int):
        info["completion_tokens"] = completion_tokens
    total_ns = final.get("total_duration")
    if isinstance(total_ns, int) and total_ns > 0:
        info["total_seconds"] = round(total_ns / 1e9, 2)
    eval_ns = final.get("eval_duration")
    if (
        isinstance(eval_ns, int)
        and eval_ns > 0
        and isinstance(completion_tokens, int)
        and completion_tokens > 0
    ):
        info["tokens_per_second"] = round(completion_tokens / (eval_ns / 1e9), 1)
    elif isinstance(completion_tokens, int) and completion_tokens > 0 and elapsed > 0:
        info["tokens_per_second"] = round(completion_tokens / elapsed, 1)
    reason = final.get("done_reason")
    if isinstance(reason, str):
        info["done_reason"] = reason
    return info


class OllamaProvider(Provider):
    name = "ollama"
    label = "Ollama"
    kind = "ollama"
    supports_pull = True
    accepts_think = True
    env_key = "OLLAMA_API_KEY"
    env_model = "OLLAMA_MODEL"
    requires_api_key = False
    local = True

    def __init__(
        self,
        base_url: str | None = None,
        api_key: str | None = None,
        timeout: float = 600.0,
        settings: dict[str, Any] | None = None,
        model_overrides: list[Any] | None = None,
        spec: ProviderSpec | None = None,
    ) -> None:
        host = normalize_ollama_host(
            base_url or _env("OLLAMA_HOST") or DEFAULT_OLLAMA_HOST
        )
        key = api_key if api_key is not None else (_env("OLLAMA_API_KEY") or None)
        super().__init__(
            host,
            api_key=key or None,
            timeout=timeout,
            settings=settings,
            model_overrides=model_overrides,
            spec=spec,
        )
        self._tags_cache: list[dict[str, Any]] | None = None

    def _tags(self) -> list[dict[str, Any]]:
        data = self._request_json("GET", "/api/tags", timeout=min(self.timeout, 15.0))
        models = data.get("models") if isinstance(data, dict) else None
        self._tags_cache = [m for m in models if isinstance(m, dict)] if isinstance(models, list) else []
        return self._tags_cache

    def _to_info(self, item: dict[str, Any]) -> ModelInfo:
        details = item.get("details") if isinstance(item.get("details"), dict) else {}
        caps = item.get("capabilities")
        size = item.get("size")
        return ModelInfo(
            name=str(item.get("name") or item.get("model") or "?"),
            provider=self.name,
            params=str(details.get("parameter_size") or ""),
            quant=str(details.get("quantization_level") or ""),
            size=size if isinstance(size, (int, float)) else None,
            capabilities=[str(c) for c in caps] if isinstance(caps, list) else [],
        )

    def list_models(self) -> list[ModelInfo]:
        models = [self._to_info(item) for item in self._tags()]
        return apply_model_overrides(self.name, models, self.model_overrides)

    def model_info(self, model: str) -> ModelInfo:
        info: ModelInfo | None = None
        for candidate in self.list_models():
            if candidate.name == model:
                info = candidate
                break
        if info is None:
            info = ModelInfo(name=model, provider=self.name)
        try:
            data = self._request_json(
                "POST", "/api/show", {"name": model}, timeout=min(self.timeout, 15.0)
            )
        except ProviderError:
            return info
        if not isinstance(data, dict):
            return info
        model_info = data.get("model_info") if isinstance(data.get("model_info"), dict) else {}
        for key, value in model_info.items():
            if key.endswith(".context_length") and isinstance(value, int):
                info.context_length = value
                break
        if info.context_length is None and isinstance(model_info.get("context_length"), int):
            info.context_length = model_info["context_length"]
        caps = data.get("capabilities")
        if isinstance(caps, list):
            info.capabilities = [str(c) for c in caps]
        return info

    def _serialize_messages(self, messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        for message in messages:
            role = message.get("role")
            if role == "assistant":
                entry: dict[str, Any] = {
                    "role": "assistant",
                    "content": message.get("content") or "",
                }
                calls = message.get("tool_calls") or []
                if calls:
                    entry["tool_calls"] = [
                        {
                            "function": {
                                "name": call.get("name"),
                                "arguments": call.get("arguments") or {},
                            }
                        }
                        for call in calls
                        if isinstance(call, dict)
                    ]
                out.append(entry)
            elif role == "tool":
                out.append(
                    {
                        "role": "tool",
                        "content": message.get("content") or "",
                        "tool_name": message.get("tool_name") or message.get("name") or "",
                    }
                )
            else:
                out.append({"role": role or "user", "content": message.get("content") or ""})
        return out

    def chat(
        self,
        model: str,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None = None,
        options: dict[str, Any] | None = None,
        think: bool | None = None,
    ) -> Iterator[dict[str, Any]]:
        payload: dict[str, Any] = {
            "model": model,
            "messages": self._serialize_messages(messages),
            "stream": True,
        }
        if options:
            payload["options"] = dict(options)
        if tools:
            payload["tools"] = [
                {
                    "type": "function",
                    "function": {
                        "name": tool["name"],
                        "description": tool.get("description", ""),
                        "parameters": tool.get("parameters") or {"type": "object", "properties": {}},
                    },
                }
                for tool in tools
            ]
        if think is not None:
            payload["think"] = think

        started = time.monotonic()
        response = self._open_stream("/api/chat", payload)
        final: dict[str, Any] | None = None
        try:
            for line in _iter_decoded_lines(response, self.base_url):
                line = line.strip()
                if not line:
                    continue
                try:
                    obj = json.loads(line)
                except json.JSONDecodeError:
                    raise ProviderError(f"malformed response from server: {line[:200]!r}") from None
                if not isinstance(obj, dict):
                    continue
                if obj.get("error"):
                    raise ProviderError(str(obj["error"]))
                message = obj.get("message") if isinstance(obj.get("message"), dict) else {}
                thinking = message.get("thinking") or ""
                if thinking:
                    yield {"type": "thinking", "text": thinking}
                content = message.get("content") or ""
                if content:
                    yield {"type": "content", "text": content}
                calls = message.get("tool_calls")
                if isinstance(calls, list):
                    for call in calls:
                        if not isinstance(call, dict):
                            continue
                        function = call.get("function") if isinstance(call.get("function"), dict) else {}
                        name = function.get("name") or call.get("name")
                        if not name:
                            continue
                        arguments = _parse_arguments(
                            function.get("arguments", call.get("arguments"))
                        )
                        yield {
                            "type": "tool_call",
                            "id": call.get("id") or None,
                            "name": str(name),
                            "arguments": arguments,
                        }
                if obj.get("done"):
                    final = obj
                    break
        finally:
            response.close()
        elapsed = time.monotonic() - started
        yield {"type": "done", "stats": _ollama_stats(final or {}, elapsed)}

    def pull(self, name: str) -> Iterator[dict[str, Any]]:
        response = self._open_stream("/api/pull", {"name": name, "stream": True})
        try:
            for line in _iter_decoded_lines(response, self.base_url):
                line = line.strip()
                if not line:
                    continue
                try:
                    obj = json.loads(line)
                except json.JSONDecodeError:
                    raise ProviderError(f"malformed response from server: {line[:200]!r}") from None
                if isinstance(obj, dict) and obj.get("error"):
                    raise ProviderError(str(obj["error"]))
                if isinstance(obj, dict):
                    yield obj
        finally:
            response.close()


# --------------------------------------------------------------------------- #
# OpenAI-compatible Chat Completions API
# (OpenAI, OpenRouter, Gemini, DeepSeek, Groq, Mistral, xAI, Together,
#  Fireworks, Perplexity, LM Studio, Ollama /v1, vLLM, llama.cpp, custom...)
# --------------------------------------------------------------------------- #

def _openai_stats(
    usage: dict[str, Any], elapsed: float, finish_reason: str | None
) -> dict[str, Any]:
    info: dict[str, Any] = {
        "wall_seconds": round(elapsed, 2),
        "total_seconds": round(elapsed, 2),
    }
    prompt_tokens = usage.get("prompt_tokens")
    completion_tokens = usage.get("completion_tokens")
    if isinstance(prompt_tokens, int):
        info["prompt_tokens"] = prompt_tokens
    if isinstance(completion_tokens, int):
        info["completion_tokens"] = completion_tokens
        if completion_tokens > 0 and elapsed > 0:
            info["tokens_per_second"] = round(completion_tokens / elapsed, 1)
    if finish_reason:
        info["done_reason"] = finish_reason
    return info


class OpenAICompatibleProvider(Provider):
    kind = "openai"
    env_key = ""
    env_model = ""
    requires_api_key = True

    def __init__(
        self,
        base_url: str | None = None,
        api_key: str | None = None,
        timeout: float = 600.0,
        settings: dict[str, Any] | None = None,
        model_overrides: list[Any] | None = None,
        spec: ProviderSpec | None = None,
    ) -> None:
        url = _normalize_url(base_url, "")
        super().__init__(
            url,
            api_key=api_key,
            timeout=timeout,
            settings=settings,
            model_overrides=model_overrides,
            spec=spec,
        )
        self._include_usage = True
        self._models_cache: list[ModelInfo] | None = None
        if self.name == "openrouter":
            self.referer = str(
                self.settings.get("referer") or _env("OPENROUTER_REFERER") or ""
            ).strip()
            self.title = str(
                self.settings.get("title") or _env("OPENROUTER_TITLE") or USER_AGENT
            ).strip()
        else:
            self.referer = str(self.settings.get("referer") or "").strip()
            self.title = str(self.settings.get("title") or "").strip()

    def _headers(self, accept: str = "application/json") -> dict[str, str]:
        headers = super()._headers(accept)
        if self.referer:
            headers["HTTP-Referer"] = self.referer
        if self.title:
            headers["X-Title"] = self.title
        return headers

    def list_models(self) -> list[ModelInfo]:
        try:
            data = self._request_json("GET", "/models", timeout=min(self.timeout, 20.0))
        except ProviderError:
            if self.model_overrides:
                models = apply_model_overrides(self.name, [], self.model_overrides)
                self._models_cache = models
                return models
            raise
        items: Any = None
        if isinstance(data, dict):
            items = data.get("data")
            if items is None:
                items = data.get("models")
        elif isinstance(data, list):
            items = data
        models: list[ModelInfo] = []
        if isinstance(items, list):
            for item in items:
                if isinstance(item, str):
                    if item.strip():
                        models.append(ModelInfo(name=item.strip(), provider=self.name))
                    continue
                if not isinstance(item, dict):
                    continue
                name = item.get("id") or item.get("name") or item.get("model")
                if not isinstance(name, str) or not name.strip():
                    continue
                name = name.strip()
                params = item.get("supported_parameters")
                caps: list[str] = []
                if isinstance(params, list):
                    caps = ["completion"]
                    if "tools" in params:
                        caps.append("tools")
                    if any(p in params for p in ("reasoning", "include_reasoning")):
                        caps.append("thinking")
                context = (
                    item.get("context_length")
                    or item.get("context_window")
                    or item.get("max_context_length")
                    or item.get("max_model_len")
                )
                if not isinstance(context, int) or isinstance(context, bool):
                    top = item.get("top_provider") if isinstance(item.get("top_provider"), dict) else {}
                    context = top.get("context_length")
                label = item.get("display_name") or item.get("label")
                if not isinstance(label, str) or label == name:
                    label = ""
                description = item.get("description")
                if not isinstance(description, str):
                    description = ""
                models.append(
                    ModelInfo(
                        name=name,
                        provider=self.name,
                        context_length=context if isinstance(context, int) and not isinstance(context, bool) else None,
                        capabilities=caps,
                        label=label,
                        description=description,
                    )
                )
        models.sort(key=lambda model: model.name.lower())
        models = apply_model_overrides(self.name, models, self.model_overrides)
        self._models_cache = models
        return models

    def model_info(self, model: str) -> ModelInfo:
        for candidate in self._models_cache or []:
            if candidate.name == model or (candidate.alias and candidate.alias == model):
                return candidate
        if self.model_overrides:
            for candidate in apply_model_overrides(self.name, [], self.model_overrides):
                if candidate.name == model or (
                    candidate.alias and candidate.alias == model
                ):
                    return candidate
        return ModelInfo(name=model, provider=self.name)

    def _serialize_messages(self, messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        for message in messages:
            role = message.get("role")
            if role == "assistant":
                entry: dict[str, Any] = {
                    "role": "assistant",
                    "content": message.get("content") or "",
                }
                calls = message.get("tool_calls") or []
                if calls:
                    entry["tool_calls"] = [
                        {
                            "id": call.get("id") or "",
                            "type": "function",
                            "function": {
                                "name": call.get("name"),
                                "arguments": json.dumps(
                                    call.get("arguments") or {}, ensure_ascii=False
                                ),
                            },
                        }
                        for call in calls
                        if isinstance(call, dict)
                    ]
                out.append(entry)
            elif role == "tool":
                entry = {
                    "role": "tool",
                    "tool_call_id": message.get("tool_call_id") or message.get("id") or "",
                    "content": message.get("content") or "",
                }
                name = message.get("tool_name") or message.get("name")
                if name:
                    entry["name"] = name
                out.append(entry)
            else:
                out.append({"role": role or "user", "content": message.get("content") or ""})
        return out

    def chat(
        self,
        model: str,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None = None,
        options: dict[str, Any] | None = None,
        think: bool | None = None,
    ) -> Iterator[dict[str, Any]]:
        payload: dict[str, Any] = {
            "model": model,
            "messages": self._serialize_messages(messages),
            "stream": True,
        }
        if self._include_usage:
            payload["stream_options"] = {"include_usage": True}
        if tools:
            payload["tools"] = [
                {
                    "type": "function",
                    "function": {
                        "name": tool["name"],
                        "description": tool.get("description", ""),
                        "parameters": tool.get("parameters") or {"type": "object", "properties": {}},
                    },
                }
                for tool in tools
            ]
        opts = options or {}
        if isinstance(opts.get("temperature"), (int, float)):
            payload["temperature"] = opts["temperature"]
        if isinstance(opts.get("top_p"), (int, float)):
            payload["top_p"] = opts["top_p"]
        max_tokens = opts.get("num_predict")
        if not isinstance(max_tokens, int) or isinstance(max_tokens, bool):
            max_tokens = opts.get("max_tokens")
        if isinstance(max_tokens, int) and not isinstance(max_tokens, bool):
            payload["max_tokens"] = max_tokens
        if isinstance(opts.get("seed"), int) and not isinstance(opts.get("seed"), bool):
            payload["seed"] = opts["seed"]
        if isinstance(opts.get("stop"), (str, list)):
            payload["stop"] = opts["stop"]
        if isinstance(opts.get("frequency_penalty"), (int, float)):
            payload["frequency_penalty"] = opts["frequency_penalty"]
        if isinstance(opts.get("presence_penalty"), (int, float)):
            payload["presence_penalty"] = opts["presence_penalty"]
        # Provider-specific request fields (e.g. reasoning config, chat template kwargs).
        extra_body = self.settings.get("extra_body")
        if isinstance(extra_body, dict):
            for key, value in extra_body.items():
                if isinstance(key, str) and key not in ("model", "messages", "stream"):
                    payload[key] = value

        try:
            yield from self._stream_chat(payload)
        except ProviderError as exc:
            if "stream_options" in payload and "stream_options" in str(exc).lower():
                # Some OpenAI-compatible servers reject stream_options; retry without it.
                self._include_usage = False
                payload.pop("stream_options", None)
                yield from self._stream_chat(payload)
            else:
                raise

    def _stream_chat(self, payload: dict[str, Any]) -> Iterator[dict[str, Any]]:
        started = time.monotonic()
        response = self._open_stream("/chat/completions", payload)
        calls: dict[int, dict[str, Any]] = {}
        usage: dict[str, Any] = {}
        finish_reason: str | None = None
        try:
            for line in _iter_decoded_lines(response, self.base_url):
                line = line.strip()
                if not line or line.startswith(":") or line.startswith("event:") or line.startswith("id:"):
                    continue
                data = line[5:].strip() if line.startswith("data:") else line
                if not data:
                    continue
                if data == "[DONE]":
                    break
                try:
                    obj = json.loads(data)
                except json.JSONDecodeError:
                    raise ProviderError(f"malformed response from server: {line[:200]!r}") from None
                if not isinstance(obj, dict):
                    continue
                if obj.get("error"):
                    error = obj["error"]
                    if isinstance(error, dict):
                        raise ProviderError(str(error.get("message") or error))
                    raise ProviderError(str(error))
                if isinstance(obj.get("usage"), dict):
                    usage = obj["usage"]
                choices = obj.get("choices")
                if not isinstance(choices, list) or not choices:
                    continue
                choice = choices[0] if isinstance(choices[0], dict) else {}
                message = choice.get("message") if isinstance(choice.get("message"), dict) else None
                delta = choice.get("delta") if isinstance(choice.get("delta"), dict) else None
                if message is not None and delta is None:
                    # Non-streaming JSON reply from a server that ignored stream=true.
                    reasoning = message.get("reasoning_content") or message.get("reasoning") or ""
                    if isinstance(reasoning, dict):
                        reasoning = reasoning.get("content") or ""
                    reasoning = _content_text(reasoning)
                    if reasoning:
                        yield {"type": "thinking", "text": reasoning}
                    content = _content_text(message.get("content"))
                    if content:
                        yield {"type": "content", "text": content}
                    for tc in message.get("tool_calls") or []:
                        if not isinstance(tc, dict):
                            continue
                        function = tc.get("function") if isinstance(tc.get("function"), dict) else {}
                        name = function.get("name") or tc.get("name")
                        if not name:
                            continue
                        yield {
                            "type": "tool_call",
                            "id": tc.get("id") or None,
                            "name": str(name),
                            "arguments": _parse_arguments(function.get("arguments", tc.get("arguments"))),
                        }
                    reason = choice.get("finish_reason")
                    if isinstance(reason, str) and reason:
                        finish_reason = reason
                    continue
                delta = delta or {}
                reasoning = delta.get("reasoning_content") or delta.get("reasoning") or ""
                if isinstance(reasoning, dict):
                    reasoning = reasoning.get("content") or ""
                reasoning_text = _content_text(reasoning)
                if reasoning_text:
                    yield {"type": "thinking", "text": reasoning_text}
                content = _content_text(delta.get("content"))
                if content:
                    yield {"type": "content", "text": content}
                for tc in delta.get("tool_calls") or []:
                    if not isinstance(tc, dict):
                        continue
                    index = tc.get("index", 0)
                    if not isinstance(index, int) or isinstance(index, bool):
                        index = 0
                    slot = calls.setdefault(index, {"id": None, "name": "", "arguments": ""})
                    if tc.get("id"):
                        slot["id"] = tc["id"]
                    function = tc.get("function") if isinstance(tc.get("function"), dict) else {}
                    if isinstance(function.get("name"), str):
                        slot["name"] += function["name"]
                    if isinstance(function.get("arguments"), str):
                        slot["arguments"] += function["arguments"]
                    elif isinstance(function.get("arguments"), dict):
                        # Some servers send complete argument objects in deltas.
                        slot["arguments"] = json.dumps(function["arguments"], ensure_ascii=False)
                reason = choice.get("finish_reason")
                if isinstance(reason, str) and reason:
                    finish_reason = reason
        finally:
            response.close()
        elapsed = time.monotonic() - started
        for index in sorted(calls):
            slot = calls[index]
            if not slot.get("name"):
                continue
            arguments = _parse_arguments(slot.get("arguments"))
            yield {
                "type": "tool_call",
                "id": slot.get("id") or None,
                "name": slot["name"],
                "arguments": arguments,
            }
        yield {"type": "done", "stats": _openai_stats(usage, elapsed, finish_reason)}


# --------------------------------------------------------------------------- #
# Anthropic (native Messages API, Claude)
# --------------------------------------------------------------------------- #

class AnthropicProvider(Provider):
    name = "anthropic"
    label = "Anthropic"
    kind = "anthropic"
    accepts_think = True
    env_key = "ANTHROPIC_API_KEY"
    env_model = "ANTHROPIC_MODEL"
    requires_api_key = True
    API_VERSION = "2023-06-01"

    def __init__(
        self,
        base_url: str | None = None,
        api_key: str | None = None,
        timeout: float = 600.0,
        settings: dict[str, Any] | None = None,
        model_overrides: list[Any] | None = None,
        spec: ProviderSpec | None = None,
    ) -> None:
        super().__init__(
            base_url or "",
            api_key=api_key,
            timeout=timeout,
            settings=settings,
            model_overrides=model_overrides,
            spec=spec,
        )
        self._models_cache: list[ModelInfo] | None = None

    def _headers(self, accept: str = "application/json") -> dict[str, str]:
        headers = {
            "Accept": accept,
            "User-Agent": USER_AGENT,
            "anthropic-version": str(
                self.settings.get("anthropic_version") or self.API_VERSION
            ),
        }
        headers.update(self._extra_headers())
        if self.api_key:
            header_name = str(self.settings.get("api_key_header") or "").strip()
            if header_name.lower() == "authorization":
                headers[header_name] = f"Bearer {self.api_key}"
            else:
                headers[header_name or "x-api-key"] = self.api_key
        beta = self.settings.get("anthropic_beta") or _env("ANTHROPIC_BETA")
        if beta:
            headers["anthropic-beta"] = str(beta)
        return headers

    def list_models(self) -> list[ModelInfo]:
        models: list[ModelInfo] = []
        after: str | None = None
        try:
            for _ in range(20):
                path = "/models?limit=1000"
                if after:
                    path += "&after_id=" + urllib.parse.quote(after)
                data = self._request_json("GET", path, timeout=min(self.timeout, 20.0))
                if not isinstance(data, dict):
                    break
                items = data.get("data")
                if isinstance(items, list):
                    for item in items:
                        if not isinstance(item, dict):
                            continue
                        name = item.get("id") or item.get("name")
                        if not isinstance(name, str) or not name.strip():
                            continue
                        label = item.get("display_name")
                        if not isinstance(label, str):
                            label = ""
                        models.append(
                            ModelInfo(
                                name=name.strip(),
                                provider=self.name,
                                capabilities=["completion", "tools", "thinking"],
                                label=label,
                            )
                        )
                if not data.get("has_more"):
                    break
                last_id = data.get("last_id")
                if not isinstance(last_id, str) or not last_id:
                    break
                after = last_id
        except ProviderError:
            if not self.model_overrides:
                raise
            models = []
        models.sort(key=lambda model: model.name)
        models = apply_model_overrides(self.name, models, self.model_overrides)
        self._models_cache = models
        return models

    def model_info(self, model: str) -> ModelInfo:
        for candidate in self._models_cache or []:
            if candidate.name == model or (candidate.alias and candidate.alias == model):
                return candidate
        if self.model_overrides:
            for candidate in apply_model_overrides(self.name, [], self.model_overrides):
                if candidate.name == model or (
                    candidate.alias and candidate.alias == model
                ):
                    return candidate
        return ModelInfo(name=model, provider=self.name)

    def _serialize_messages(
        self, messages: list[dict[str, Any]]
    ) -> tuple[str, list[dict[str, Any]]]:
        system_parts: list[str] = []
        out: list[dict[str, Any]] = []

        def append(role: str, blocks: list[dict[str, Any]]) -> None:
            if not blocks:
                return
            if out and out[-1]["role"] == role:
                out[-1]["content"].extend(blocks)
            else:
                out.append({"role": role, "content": list(blocks)})

        for message in messages:
            role = message.get("role")
            content = message.get("content") or ""
            if role == "system":
                if content:
                    system_parts.append(str(content))
            elif role == "assistant":
                blocks: list[dict[str, Any]] = []
                if content:
                    blocks.append({"type": "text", "text": str(content)})
                for call in message.get("tool_calls") or []:
                    if not isinstance(call, dict):
                        continue
                    name = call.get("name")
                    if not name:
                        continue
                    arguments = call.get("arguments")
                    blocks.append(
                        {
                            "type": "tool_use",
                            "id": str(call.get("id") or f"toolu_{uuid.uuid4().hex[:16]}"),
                            "name": str(name),
                            "input": arguments if isinstance(arguments, dict) else {},
                        }
                    )
                append("assistant", blocks if blocks else [{"type": "text", "text": ""}])
            elif role == "tool":
                block: dict[str, Any] = {
                    "type": "tool_result",
                    "tool_use_id": str(
                        message.get("tool_call_id") or message.get("id") or ""
                    ),
                    "content": str(content or ""),
                }
                if message.get("is_error"):
                    block["is_error"] = True
                append("user", [block])
            else:
                append("user", [{"type": "text", "text": str(content or "")}])
        return "\n\n".join(system_parts), out

    def chat(
        self,
        model: str,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None = None,
        options: dict[str, Any] | None = None,
        think: bool | None = None,
    ) -> Iterator[dict[str, Any]]:
        system, serialized = self._serialize_messages(messages)
        opts = options or {}
        max_tokens = opts.get("max_tokens")
        if not isinstance(max_tokens, int) or isinstance(max_tokens, bool):
            max_tokens = opts.get("num_predict")
        if not isinstance(max_tokens, int) or isinstance(max_tokens, bool):
            max_tokens = self.settings.get("max_tokens", 8192)
        if not isinstance(max_tokens, int) or isinstance(max_tokens, bool):
            max_tokens = 8192
        max_tokens = max(256, max_tokens)
        payload: dict[str, Any] = {
            "model": model,
            "max_tokens": max_tokens,
            "messages": serialized,
            "stream": True,
        }
        if system:
            payload["system"] = system
        if tools:
            payload["tools"] = [
                {
                    "name": tool["name"],
                    "description": tool.get("description", ""),
                    "input_schema": tool.get("parameters")
                    or {"type": "object", "properties": {}},
                }
                for tool in tools
            ]
        if isinstance(opts.get("temperature"), (int, float)):
            payload["temperature"] = opts["temperature"]
        if isinstance(opts.get("top_p"), (int, float)):
            payload["top_p"] = opts["top_p"]
        if isinstance(opts.get("stop"), str):
            payload["stop_sequences"] = [opts["stop"]]
        elif isinstance(opts.get("stop"), list):
            payload["stop_sequences"] = opts["stop"]
        if think is True:
            budget_raw = self.settings.get("thinking_budget", min(8192, max(1024, max_tokens // 2)))
            try:
                budget = max(1024, int(budget_raw))
            except (TypeError, ValueError):
                budget = min(8192, max(1024, max_tokens // 2))
            if max_tokens <= budget:
                max_tokens = budget + 1024
                payload["max_tokens"] = max_tokens
            payload["thinking"] = {"type": "enabled", "budget_tokens": budget}
            # Extended thinking requires the default temperature and no top_p.
            payload.pop("temperature", None)
            payload.pop("top_p", None)
        extra_body = self.settings.get("extra_body")
        if isinstance(extra_body, dict):
            for key, value in extra_body.items():
                if isinstance(key, str) and key not in ("model", "messages", "stream"):
                    payload[key] = value
        yield from self._stream_chat(payload)

    def _stream_chat(self, payload: dict[str, Any]) -> Iterator[dict[str, Any]]:
        started = time.monotonic()
        response = self._open_stream("/messages", payload)
        blocks: dict[int, dict[str, Any]] = {}
        emitted: set[int] = set()
        stop_reason: str | None = None
        input_tokens = 0
        output_tokens = 0
        try:
            for line in _iter_decoded_lines(response, self.base_url):
                line = line.strip()
                if (
                    not line
                    or line.startswith(":")
                    or line.startswith("event:")
                    or line.startswith("id:")
                ):
                    continue
                data = line[5:].strip() if line.startswith("data:") else line
                if not data or data == "[DONE]":
                    continue
                try:
                    obj = json.loads(data)
                except json.JSONDecodeError:
                    raise ProviderError(f"malformed response from server: {line[:200]!r}") from None
                if not isinstance(obj, dict):
                    continue
                event_type = obj.get("type")
                if event_type == "error":
                    error = obj.get("error")
                    if isinstance(error, dict):
                        message = error.get("message") or error
                    else:
                        message = error or "unknown error"
                    raise ProviderError(str(message))
                if event_type == "message_start":
                    message = obj.get("message") if isinstance(obj.get("message"), dict) else {}
                    usage = message.get("usage") if isinstance(message.get("usage"), dict) else {}
                    input_tokens = (
                        _as_int(usage.get("input_tokens"))
                        + _as_int(usage.get("cache_creation_input_tokens"))
                        + _as_int(usage.get("cache_read_input_tokens"))
                    )
                    output_tokens = max(output_tokens, _as_int(usage.get("output_tokens")))
                    continue
                if event_type == "content_block_start":
                    index = obj.get("index", 0)
                    if not isinstance(index, int) or isinstance(index, bool):
                        index = 0
                    block = obj.get("content_block") if isinstance(obj.get("content_block"), dict) else {}
                    slot = {
                        "type": block.get("type") or "text",
                        "text": "",
                        "thinking": "",
                        "name": block.get("name") or "",
                        "id": block.get("id") or None,
                        "input": block.get("input") if isinstance(block.get("input"), dict) else {},
                        "partial_json": "",
                    }
                    blocks[index] = slot
                    if slot["type"] == "text" and isinstance(block.get("text"), str) and block["text"]:
                        slot["text"] += block["text"]
                        yield {"type": "content", "text": block["text"]}
                    elif slot["type"] == "thinking" and isinstance(block.get("thinking"), str) and block["thinking"]:
                        slot["thinking"] += block["thinking"]
                        yield {"type": "thinking", "text": block["thinking"]}
                    continue
                if event_type == "content_block_delta":
                    index = obj.get("index", 0)
                    if not isinstance(index, int) or isinstance(index, bool):
                        index = 0
                    slot = blocks.setdefault(
                        index,
                        {
                            "type": "text",
                            "text": "",
                            "thinking": "",
                            "name": "",
                            "id": None,
                            "input": {},
                            "partial_json": "",
                        },
                    )
                    delta = obj.get("delta") if isinstance(obj.get("delta"), dict) else {}
                    delta_type = delta.get("type")
                    if delta_type == "text_delta":
                        text = delta.get("text") or ""
                        if isinstance(text, str) and text:
                            slot["text"] = slot.get("text", "") + text
                            yield {"type": "content", "text": text}
                    elif delta_type == "thinking_delta":
                        text = delta.get("thinking") or ""
                        if isinstance(text, str) and text:
                            slot["thinking"] = slot.get("thinking", "") + text
                            yield {"type": "thinking", "text": text}
                    elif delta_type == "input_json_delta":
                        partial = delta.get("partial_json") or ""
                        if isinstance(partial, str):
                            slot["partial_json"] += partial
                    continue
                if event_type == "content_block_stop":
                    index = obj.get("index", 0)
                    if not isinstance(index, int) or isinstance(index, bool):
                        index = 0
                    slot = blocks.get(index)
                    if slot and slot.get("type") == "tool_use":
                        raw = slot.get("partial_json") or ""
                        if raw.strip():
                            arguments = _parse_arguments(raw)
                        else:
                            arguments = slot.get("input") if isinstance(slot.get("input"), dict) else {}
                        name = slot.get("name")
                        if name:
                            emitted.add(index)
                            yield {
                                "type": "tool_call",
                                "id": slot.get("id"),
                                "name": str(name),
                                "arguments": arguments if isinstance(arguments, dict) else {},
                            }
                    continue
                if event_type == "message_delta":
                    delta = obj.get("delta") if isinstance(obj.get("delta"), dict) else {}
                    reason = delta.get("stop_reason")
                    if isinstance(reason, str) and reason:
                        stop_reason = reason
                    usage = obj.get("usage") if isinstance(obj.get("usage"), dict) else {}
                    output_tokens = max(output_tokens, _as_int(usage.get("output_tokens")))
                    continue
                if event_type == "message_stop":
                    break
        finally:
            response.close()
        elapsed = time.monotonic() - started
        for index in sorted(blocks):
            if index in emitted:
                continue
            slot = blocks[index]
            if slot.get("type") != "tool_use" or not slot.get("name"):
                continue
            raw = slot.get("partial_json") or ""
            if raw.strip():
                arguments = _parse_arguments(raw)
            else:
                arguments = slot.get("input") if isinstance(slot.get("input"), dict) else {}
            yield {
                "type": "tool_call",
                "id": slot.get("id"),
                "name": str(slot["name"]),
                "arguments": arguments if isinstance(arguments, dict) else {},
            }
        stats: dict[str, Any] = {
            "wall_seconds": round(elapsed, 2),
            "total_seconds": round(elapsed, 2),
        }
        if input_tokens:
            stats["prompt_tokens"] = input_tokens
        if output_tokens:
            stats["completion_tokens"] = output_tokens
            if elapsed > 0:
                stats["tokens_per_second"] = round(output_tokens / elapsed, 1)
        if stop_reason:
            stats["done_reason"] = stop_reason
        yield {"type": "done", "stats": stats}


# --------------------------------------------------------------------------- #
# Factory
# --------------------------------------------------------------------------- #

PROVIDER_CLASSES: dict[str, type[Provider]] = {
    name: (
        OllamaProvider
        if spec.kind == "ollama"
        else AnthropicProvider
        if spec.kind == "anthropic"
        else OpenAICompatibleProvider
    )
    for name, spec in BUILTIN_SPECS.items()
}


def _resolve_base_url(
    spec: ProviderSpec, base_url: str | None, settings: dict[str, Any]
) -> str:
    chosen = ""
    if isinstance(base_url, str) and base_url.strip():
        chosen = base_url.strip()
    elif isinstance(settings.get("base_url"), str) and settings["base_url"].strip():
        chosen = settings["base_url"].strip()
    else:
        chosen = spec.resolve_base()
    chosen = chosen.strip().rstrip("/")
    if not chosen:
        env_hint = spec.env_base or "the provider's base URL environment variable"
        raise ProviderError(
            f"provider {spec.name!r} needs a base URL — pass --base-url URL, "
            f"set {env_hint}, or add base_url under [providers.{spec.name}] in the config"
        )
    if spec.kind == "ollama":
        try:
            return normalize_ollama_host(chosen)
        except ValueError as exc:
            raise ProviderError(str(exc)) from None
    parsed = urllib.parse.urlsplit(chosen)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise ProviderError(f"invalid base URL for {spec.name!r}: {chosen!r}")
    if spec.kind == "anthropic":
        append_v1 = settings.get("append_v1")
        if append_v1 is not False and not parsed.path.rstrip("/").endswith("/v1"):
            chosen = chosen + "/v1"
    elif spec.kind == "openai" and (spec.name not in BUILTIN_SPECS or spec.name == "custom"):
        append_v1 = settings.get("append_v1")
        if append_v1 is not False and not parsed.path.strip("/"):
            chosen = chosen + "/v1"
    return chosen


def make_provider(
    name: str,
    base_url: str | None = None,
    api_key: str | None = None,
    timeout: float = 600.0,
    settings: dict[str, Any] | None = None,
    model_overrides: list[Any] | None = None,
    config: Any = None,
) -> Provider:
    spec, merged_settings = _resolve_spec_and_settings(name, config, settings, base_url)
    if spec is None:
        choices = provider_names(config)
        raise ProviderError(
            f"unknown provider {name!r} (choose from: {', '.join(choices)}; "
            "custom providers can be defined under [providers.<name>] in the config)"
        )
    effective_base = _resolve_base_url(spec, base_url, merged_settings)
    explicit_key = api_key if isinstance(api_key, str) and api_key.strip() else ""
    config_key = merged_settings.get("api_key")
    if explicit_key:
        effective_key: str | None = explicit_key
    elif isinstance(config_key, str) and config_key.strip():
        effective_key = config_key.strip()
    else:
        effective_key = spec.resolve_api_key()
    overrides = model_overrides
    if overrides is None and config is not None:
        overrides = config.models_for(spec.name)
    cls = (
        OllamaProvider
        if spec.kind == "ollama"
        else AnthropicProvider
        if spec.kind == "anthropic"
        else OpenAICompatibleProvider
    )
    try:
        return cls(
            base_url=effective_base,
            api_key=effective_key,
            timeout=timeout,
            settings=merged_settings,
            model_overrides=list(overrides or []),
            spec=spec,
        )
    except ValueError as exc:
        raise ProviderError(str(exc)) from None
