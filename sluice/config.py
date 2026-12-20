"""Settings, credentials and the plugin data directory, resolved in one place.

The manifest (``plugin.yaml config_schema``) is the user-facing schema; this module is the
runtime view of it. Defaults here must match the manifest exactly, and ``tests/test_config.py``
asserts that they do, so the two cannot drift.

Credentials are read, never written. A key set through Settings ▸ Plugins lands in Hermes'
``.env`` and is visible through ``agent.web_search_provider.get_provider_env`` (config-aware,
profile-scope aware). Outside Hermes the same names are read from ``os.environ`` so the
adapters and the CLI work in a bare virtualenv.
"""

from __future__ import annotations

import ipaddress
import os
from pathlib import Path
from typing import Any, Mapping, MutableMapping
from urllib.parse import urlsplit

import httpx

from .backends import BACKEND_MODULES

#: Vendors with a published free allowance default to the free tier; the rest to paid
#: (DESIGN.md:161-165). One key is used either way; the plan only changes routing order.
FREE_PLAN_VENDORS: frozenset[str] = frozenset({"brave", "tavily", "exa", "firecrawl"})


def default_plan(backend_id: str) -> str:
    return "free" if backend_id in FREE_PLAN_VENDORS else "paid"


def plan_key(backend_id: str) -> str:
    return f"plan_{backend_id}"


def plan_settings() -> dict[str, str]:
    """One ``plan_<vendor>`` per keyed vendor: the plan only orders a keyed backend."""
    return {
        plan_key(vendor): default_plan(vendor)
        for vendor in BACKEND_MODULES
        if vendor not in ("searxng", "ddgs")
    }


#: Schemes a SearXNG instance can be reached on. Anything else is refused before a request.
SEARXNG_SCHEMES: tuple[str, ...] = ("http", "https")

#: A SearXNG instance address is a scheme, a host, an optional port and at most a short path
#: prefix. httpx refuses a request URL past its 64 KiB cap with ``InvalidURL``, which is not
#: an ``httpx.HTTPError`` and would escape the adapter boundary; the bound also leaves room
#: for the query the adapter appends.
MAX_SEARXNG_URL_LENGTH = 2048


def _clip(text: str, limit: int = 120) -> str:
    """Shorten a value echoed in a refusal, so a hostile length cannot flood the reason."""
    return text if len(text) <= limit else f"{text[:limit]}..."


def normalize_searxng_url(raw: Any) -> tuple[str, str]:
    """Return ``(base_url, error)`` for one SearXNG instance address.

    An empty value returns ``("", "")``: not configured is not a mistake. A value that is not
    an absolute http(s) URL with a host is dropped and the second element says why, so the
    router never builds a request from it and the user gets the reason instead of httpx's own
    failure long after they typed the address. Trailing slashes are removed so
    ``base + "/search"`` can never double one.

    The port is read here on purpose: ``urlsplit`` parses it lazily, so ``http://host:abc``
    and a port past 65535 pass the split and only raise when ``parts.port`` is touched.
    Left unread they reach ``httpx``, whose ``InvalidURL`` is not an ``httpx.HTTPError`` and
    so escapes the adapter boundary instead of being refused with a reason (F4 residual).

    The address is then handed to ``httpx.URL`` itself. ``parts.hostname`` only proves the
    host is non-empty; httpx IDNA-encodes it and refuses what it cannot encode (a zero-width
    space, an NBSP, a non-breaking hyphen, an emoji, a combining mark) with the same
    ``InvalidURL``. Asking httpx here keeps the validator and the request in agreement.
    """
    text = str(raw or "").strip()
    if not text:
        return "", ""
    if len(text) > MAX_SEARXNG_URL_LENGTH:
        return "", (
            f"SEARXNG_URL is {len(text)} characters long; the limit is "
            f"{MAX_SEARXNG_URL_LENGTH}. A SearXNG address is a scheme, a host, an optional "
            f"port and at most a short path prefix (got {_clip(text)!r})."
        )
    if "://" not in text:
        return "", (
            f"SEARXNG_URL must be a full URL including the scheme, for example "
            f"http://127.0.0.1:8888 (got {text!r}): a bare host and port cannot be routed."
        )
    try:
        parts = urlsplit(text)
        _ = parts.port
    except ValueError as exc:
        return "", f"SEARXNG_URL is not a parseable URL: {text!r} ({exc})"
    scheme = parts.scheme.lower()
    if scheme not in SEARXNG_SCHEMES:
        return "", (
            f"SEARXNG_URL must use http or https (got scheme {parts.scheme!r} in {text!r})."
        )
    # ``http://:8888`` has a netloc but no host, and an unbracketed IPv6 literal
    # (``http://::1:8888``) gives urlsplit no hostname either: both would reach httpx as a
    # request to nowhere.
    if not parts.netloc or not parts.hostname:
        return "", f"SEARXNG_URL has no host: {text!r}."
    # httpx refuses an ASCII control character anywhere in the URL with ``InvalidURL``, which
    # the adapter boundary does not catch; ``urlsplit`` keeps them (it only deletes CR/LF/TAB).
    bad = next((char for char in f"{parts.netloc}{parts.path}" if char.isascii() and not char.isprintable()), "")
    if bad:
        return "", f"SEARXNG_URL contains a non-printable ASCII character {bad!r}: {text!r}."
    if parts.query or parts.fragment:
        return "", (
            f"SEARXNG_URL must point at the instance root or a path prefix, without a query "
            f"or fragment: {text!r}."
        )
    base = f"{scheme}://{parts.netloc}{parts.path}".rstrip("/")
    try:
        # The exact string ``SearxngBackend.search`` builds, not a reconstruction of it.
        httpx.URL(f"{base}/search")
    except (httpx.InvalidURL, UnicodeError) as exc:
        return "", (
            f"SEARXNG_URL is not an address httpx can request ({exc}): {_clip(text)!r}."
        )
    return base, ""


#: Loopback-only hostnames permitted for local Chrome CDP and local Ollama attachment.
LOOPBACK_HOSTS: frozenset[str] = frozenset({"127.0.0.1", "localhost", "::1"})

#: Supported result re-ranker modes. ``local`` is lexical (BM25/RRF) only;
#: ``decision`` pointwise-scores via the configured decision provider;
#: ``gemini_choice`` asks Gemini Decisions to choose directly among documents,
#: independently of ``decision_model_provider``; ``gemini`` uses the
#: authority-aware Flash listwise prompt; ``off`` keeps raw provider order.
RERANKER_MODES: tuple[str, ...] = (
    "local",
    "decision",
    "llamacpp",
    "off",
    "gemini",
    "gemini_choice",
    "cohere",
    "jina",
    "ollama",
)

#: Ranking used when a re-ranker fails or times out.
RERANKER_FALLBACKS: tuple[str, ...] = ("rrf", "local")

RERANKER_TIMEOUT_MS_MIN = 100
RERANKER_TIMEOUT_MS_MAX = 10000
RERANKER_RRF_WEIGHT_MIN = 0
RERANKER_RRF_WEIGHT_MAX = 100

#: Supported System-1 ML decision model providers (Artificial Analysis Decision Index v2.1 +
#: OpenRouter top-usage rankings + custom endpoint escape hatch).
DECISION_PROVIDERS: tuple[str, ...] = (
    "off",
    "gemini",
    "openrouter",
    "fastino",
    "nace",
    "subq",
    "liquid",
    "perplexity",
    "nvidia",
    "typesafe",
    "openai",
    "llamacpp",
    "custom",
)

#: Wire dialects accepted for ``custom`` decision endpoints.
DECISION_FORMATS: tuple[str, ...] = ("auto", "systemone", "openai")

#: Declarative registry of verified Decision API endpoints, auth headers, and dialects.
#: ``dialect``: ``"gemini"`` (input + questions map), ``"systemone"`` (state + questions map),
#: or ``"openai"`` (input + questions list).
DECISION_SPECS: dict[str, dict[str, str]] = {
    "gemini": {
        "url": "https://generativelanguage.googleapis.com/v1beta/decisions",
        "model": "gemini-decision-2",
        "env": "GEMINI_API_KEY",
        "auth": "x-goog-api-key",
        "dialect": "gemini",
    },
    "openrouter": {
        "url": "https://openrouter.ai/api/v1/decisions",
        "model": "typesafe/jev-latest",
        "env": "OPENROUTER_API_KEY",
        "auth": "bearer",
        "dialect": "systemone",
    },
    "fastino": {
        "url": "https://api.fastino.ai/v1/systemone",
        "model": "fastino/GLiDE",
        "env": "FASTINO_API_KEY",
        "auth": "x-api-key",
        "dialect": "systemone",
    },
    "nace": {
        "url": "https://console.nace.ai/v1/systemone",
        "model": "drex-max-v2",
        "env": "NACE_API_KEY",
        "auth": "bearer",
        "dialect": "systemone",
    },
    "subq": {
        "url": "https://api.subq.ai/v1/systemone",
        "model": "subq-snap-1.3",
        "env": "SUBQ_API_KEY",
        "auth": "bearer",
        "dialect": "systemone",
    },
    "liquid": {
        "url": "https://api.liquid.ai/decisions/v1/systemone",
        "model": "d1.3-ultra",
        "env": "LIQUID_API_KEY",
        "auth": "bearer",
        "dialect": "systemone",
    },
    "perplexity": {
        "url": "https://api.perplexity.ai/v1/decisions",
        "model": "pplx-decider-latest",
        "env": "PERPLEXITY_API_KEY",
        "auth": "bearer",
        "dialect": "systemone",
    },
    "nvidia": {
        "url": "https://integrate.api.nvidia.com/v1/systemone",
        "model": "nvidia/nemotron-3.5-decision-8b",
        "env": "NVIDIA_API_KEY",
        "auth": "bearer",
        "dialect": "systemone",
    },
    "typesafe": {
        "url": "https://api.typesafe.ai/v1/systemone",
        "model": "jev-latest",
        "env": "TYPESAFE_API_KEY",
        "auth": "bearer",
        "dialect": "systemone",
    },
    "openai": {
        "url": "https://api.openai.com/v1/decisions",
        "model": "gpt-6-luna",
        "env": "OPENAI_API_KEY",
        "auth": "bearer",
        "dialect": "openai",
    },
    "llamacpp": {
        "url": "",
        "model": "LiquidAI/d1-2B-GGUF",
        "env": "",
        "auth": "none",
        "dialect": "systemone",
    },
    "custom": {
        "url": "",
        "model": "",
        "env": "CUSTOM_DECISION_API_KEY",
        "auth": "bearer",
        "dialect": "systemone",
    },
}

DEFAULT_DECISION_MODELS: dict[str, str] = {
    name: spec["model"] for name, spec in DECISION_SPECS.items() if spec["model"]
}


_BLOCKED_DECISION_HOSTS: frozenset[str] = frozenset({
    "metadata.google.internal",
    "metadata.goog",
    "metadata",
    "instance-data",
})


def _is_loopback_or_lan_host(host: str) -> bool:
    lower = host.lower().rstrip(".")
    if lower == "localhost" or lower.endswith(".localhost"):
        return True
    try:
        addr = ipaddress.ip_address(lower)
    except ValueError:
        return False
    if addr.is_loopback:
        return True
    if addr.is_link_local or addr.is_unspecified or addr.is_multicast:
        return False
    return addr.is_private


def normalize_decision_url(raw: Any, *, name: str = "decision_model_base_url") -> tuple[str, str]:
    """Validate a user-supplied custom decision model endpoint or base URL.

    Requires ``https://`` for remote hosts; permits plaintext ``http://`` only for
    loopback (``localhost``, ``127.0.0.0/8``, ``::1``) or RFC 1918 / ULA private LAN
    IP literals. Always refuses link-local/cloud-metadata/unspecified/multicast
    addresses, credentials, query strings, fragments, and control characters.
    """
    text = str(raw or "").strip()
    if not text:
        return "", ""
    if len(text) > MAX_SEARXNG_URL_LENGTH:
        return "", f"{name} is {len(text)} characters long; the limit is {MAX_SEARXNG_URL_LENGTH}."
    if "://" not in text:
        return "", f"{name} must include http:// or https:// (got {text!r})."
    try:
        parts = urlsplit(text)
        _ = parts.port
    except ValueError as exc:
        return "", f"{name} is not a parseable URL: {text!r} ({exc})"
    scheme = parts.scheme.lower()
    if scheme not in ("http", "https"):
        return "", f"{name} must use http or https (got {parts.scheme!r})."
    if not parts.netloc or not parts.hostname:
        return "", f"{name} has no host: {text!r}."
    if parts.username is not None or parts.password is not None:
        return "", f"{name} must not contain credentials."
    bad = next((ch for ch in f"{parts.netloc}{parts.path}" if ch.isascii() and not ch.isprintable()), "")
    if bad:
        return "", f"{name} contains a non-printable ASCII character {bad!r}."
    if parts.query or parts.fragment:
        return "", f"{name} must not contain a query string or fragment."
    host = parts.hostname.lower().rstrip(".")
    if host in _BLOCKED_DECISION_HOSTS:
        return "", f"{name} must not point to cloud metadata host {host!r}."
    try:
        addr = ipaddress.ip_address(host)
    except ValueError:
        addr = None
    if addr is not None and (addr.is_link_local or addr.is_unspecified or addr.is_multicast):
        return "", f"{name} must not point to link-local, unspecified, or multicast address {host!r}."
    if scheme == "http" and not _is_loopback_or_lan_host(host):
        return (
            "",
            f"{name} must use https:// for non-local hosts (plaintext http:// is restricted to loopback and private LAN IPs; got {host!r}).",
        )
    return f"{scheme}://{parts.netloc}{parts.path}".rstrip("/"), ""


def gemini_choice_model(settings: Mapping[str, Any]) -> str:
    """Model for ``reranker_mode = gemini_choice`` (Gemini Decisions direct choice).

    The ``decision_model`` override is reused only when the decision provider
    is Gemini; with any other provider (or none) the shipped Gemini Decisions
    default applies, so a GPT/Jev/llama.cpp override is never sent to Gemini.
    Works on raw or loaded settings alike.
    """
    provider = str(settings.get("decision_model_provider") or "off").strip().lower()
    if provider == "gemini":
        override = str(settings.get("decision_model") or "").strip()
        if override:
            return override
    return DEFAULT_DECISION_MODELS["gemini"]


RECOMMENDED_RERANKER_GGUFS: tuple[str, ...] = (
    "ggml-org/Qwen3-Reranker-0.6B-Q8_0-GGUF",
    "gpustack/bge-reranker-v2-m3-GGUF",
    "ggml-org-dev/jina-reranker-v1-tiny-en-GGUF",
)

RECOMMENDED_DECISION_GGUFS: tuple[str, ...] = (
    "LiquidAI/d1-2B-GGUF",
    "LiquidAI/d1-omni-600M-GGUF",
    "ggml-org/Kev-4B-GGUF",
)


def normalize_loopback_url(
    raw: Any, *, name: str = "url", probe_path: str = ""
) -> tuple[str, str]:
    """Return ``(base_url, error)`` for a loopback-only HTTP(S) endpoint."""
    text = str(raw or "").strip()
    if not text:
        return "", ""
    if len(text) > MAX_SEARXNG_URL_LENGTH:
        return "", f"{name} is {len(text)} characters long; the limit is {MAX_SEARXNG_URL_LENGTH}."
    if "://" not in text:
        return "", f"{name} must include http:// or https:// (got {text!r})."
    try:
        parts = urlsplit(text)
        _ = parts.port
    except ValueError as exc:
        return "", f"{name} is not a parseable URL: {text!r} ({exc})"
    scheme = parts.scheme.lower()
    if scheme not in SEARXNG_SCHEMES:
        return "", f"{name} must use http or https (got {parts.scheme!r} in {text!r})."
    hostname = (parts.hostname or "").lower()
    if not parts.netloc or not hostname:
        return "", f"{name} has no host: {text!r}."
    if hostname not in LOOPBACK_HOSTS:
        return "", f"{name} must point to a loopback address (127.0.0.1, localhost, or ::1)"
    bad = next((char for char in f"{parts.netloc}{parts.path}" if char.isascii() and not char.isprintable()), "")
    if bad:
        return "", f"{name} contains a non-printable ASCII character {bad!r}: {text!r}."
    if parts.query or parts.fragment:
        return "", f"{name} must be a base URL without query or fragment: {text!r}."
    base = f"{scheme}://{parts.netloc}{parts.path}".rstrip("/")
    try:
        httpx.URL(f"{base}{probe_path}")
    except (httpx.InvalidURL, UnicodeError) as exc:
        return "", f"{name} is not an address httpx can request ({exc}): {_clip(text)!r}."
    return base, ""


def normalize_cdp_url(raw: Any) -> tuple[str, str]:
    """Return ``(base_url, error)`` for a loopback-only Chrome DevTools Protocol endpoint."""
    return normalize_loopback_url(raw, name="cdp_url", probe_path="/json/version")


#: Every setting declared in ``plugin.yaml config_schema`` with its default. The plan
#: keys are per-vendor (`plan_exa`, `plan_brave`, ...) so the pane's toggle writes one key.
DEFAULTS: dict[str, Any] = {
    "tier_order": "local,keyless,free,paid",
    "routing_mode": "auto",
    "routing_order": "",
    "disabled_providers": "",
    "keyless_enabled": True,
    "per_backend_budget_ms": 4500,
    "total_budget_ms": 15000,
    "search_ttl_general": 1800,
    "search_ttl_news": 300,
    "extract_ttl": 3600,
    "negative_ttl": 60,
    "negative_ttl_hard": 300,
    "domain_memory_ttl": 86400,
    "circuit_failures": 3,
    "circuit_open_seconds": 300,
    "circuit_quota_seconds": 3600,
    "cache_max_mb": 200,
    "usage_retention_days": 30,
    "searxng_url": "",
    "exa_search_type": "auto",
    "parallel_mode": "fast",
    "tavily_search_depth": "basic",
    "perplexity_context_size": "low",
    "gemini_model": "gemini-3.5-flash-lite",
    "repo_fast_path": True,
    "cdp_url": "",
    "vendor_extract_fallback": False,
    "allowed_domains": "",
    "blocked_domains": "",
    "handoffs_enabled": True,
    "adaptive_routing": True,
    "search_fanout": 1,
    "reranker_mode": "local",
    "reranker_model": "",
    "reranker_timeout_ms": 1500,
    "reranker_fallback": "rrf",
    "reranker_rrf_weight": 25,
    "reranker_history": True,
    "quality_routing": True,
    "extraction_probe": False,
    "reranker_ollama_url": "http://127.0.0.1:11434",
    "decision_model_provider": "off",
    "decision_model": "",
    "decision_model_base_url": "",
    "decision_model_format": "auto",
    "decision_local_url": "http://127.0.0.1:9931",
    "reranker_llamacpp_url": "http://127.0.0.1:9932",
    "reranker_llamacpp_model": "ggml-org/Qwen3-Reranker-0.6B-Q8_0-GGUF",
    **plan_settings(),
    #: Not in the manifest: the local Camofox REST server address, overridable by
    #: ``CAMOFOX_URL`` like the official plugin does.
    "camofox_url": "http://localhost:9377",
}

#: Per-provider search level / depth / model choices exposed in the UI and validated on write.
SEARCH_LEVEL_OPTIONS: dict[str, dict[str, Any]] = {
    "exa": {
        "key": "exa_search_type",
        "options": ("auto", "fast", "instant", "neural", "keyword", "deep"),
        "default": "auto",
    },
    "parallel": {
        "key": "parallel_mode",
        "options": ("fast", "one-shot", "agentic"),
        "default": "fast",
    },
    "tavily": {
        "key": "tavily_search_depth",
        "options": ("ultra-fast", "fast", "basic", "advanced"),
        "default": "basic",
    },
    "perplexity": {
        "key": "perplexity_context_size",
        "options": ("low", "medium", "high"),
        "default": "low",
    },
    "gemini": {
        "key": "gemini_model",
        "options": (
            "gemini-3.5-flash-lite",
            "gemini-3.1-flash-lite",
            "gemini-3.5-flash",
            "gemini-3-flash-preview",
        ),
        "default": "gemini-3.5-flash-lite",
    },
}

#: Secrets declared by the manifest, in the same order.
SECRET_ENVS: tuple[str, ...] = (
    "EXA_API_KEY",
    "PARALLEL_API_KEY",
    "FIRECRAWL_API_KEY",
    "TAVILY_API_KEY",
    "KEENABLE_API_KEY",
    "BRAVE_API_KEY",
    "GEMINI_API_KEY",
    "PERPLEXITY_API_KEY",
    "XAI_API_KEY",
    "DEEPSEEK_API_KEY",
    "TINYFISH_API_KEY",
)

#: Not a Sluice backend: Browserbase is a browser-engine choice Hermes owns, CAMOFOX_URL
#: configures the local Camofox server, GITHUB_TOKEN raises public GitHub API rate limits,
#: and COHERE_API_KEY / JINA_API_KEY power optional semantic result re-rankers.
EXTRA_ENVS: tuple[str, ...] = (
    "BROWSERBASE_API_KEY",
    "CAMOFOX_URL",
    "GITHUB_TOKEN",
    "COHERE_API_KEY",
    "JINA_API_KEY",
    "OPENAI_API_KEY",
    "TYPESAFE_API_KEY",
    "OPENROUTER_API_KEY",
    "FASTINO_API_KEY",
    "NACE_API_KEY",
    "SUBQ_API_KEY",
    "LIQUID_API_KEY",
    "NVIDIA_API_KEY",
    "CUSTOM_DECISION_API_KEY",
)

#: The manifest name, also the plugin id Hermes stores settings under.
PLUGIN_ID = "sluice-search"


def saved_settings() -> dict[str, Any]:
    """Values written by Settings ▸ Plugins (``plugins.entries.sluice-search.settings``).

    Read-only and Hermes-optional: outside Hermes the CLI and tests run on defaults plus
    the environment, exactly as they did before this function existed.
    """
    try:
        from hermes_cli.config import load_config_readonly
    except ImportError:
        return {}
    try:
        config = load_config_readonly() or {}
        plugins = config.get("plugins")
        entries = plugins.get("entries") if isinstance(plugins, MutableMapping) else None
        entry = entries.get(PLUGIN_ID) if isinstance(entries, MutableMapping) else None
        values = entry.get("settings") if isinstance(entry, MutableMapping) else None
    except Exception:  # noqa: BLE001 - a config read must never break a search
        return {}
    return dict(values) if isinstance(values, MutableMapping) else {}


def secret(env: str) -> str:
    """Resolve one credential without ever raising. Empty string when it is not set."""
    try:
        from agent.web_search_provider import get_provider_env
    except ImportError:
        return (os.environ.get(env) or "").strip()
    try:
        return (get_provider_env(env) or "").strip()
    except Exception:  # noqa: BLE001 - existence checks must not raise
        return ""


def load_settings(ctx: Any = None) -> dict[str, Any]:
    """Defaults, then the user's plugin settings, then credentials and env overrides.

    ``ctx.get_config(key, default)`` returns the default when the user has not set the key,
    so a missing value keeps the manifest default instead of becoming ``None``. Without a
    context (the CLI, the dashboard API, the desktop pane's backend) the same values are
    read straight from Hermes' config file — ``plugins.entries.sluice-search.settings`` — so every
    surface sees one configuration.
    """
    settings: dict[str, Any] = dict(DEFAULTS)

    if ctx is not None:
        getter = getattr(ctx, "get_config", None)
        if callable(getter):
            for key, default in list(settings.items()):
                try:
                    value = getter(key, default)
                except Exception:  # noqa: BLE001 - a broken context must not kill a search
                    continue
                if value is not None:
                    settings[key] = value
    else:
        for key, value in saved_settings().items():
            if key in settings and value is not None:
                settings[key] = value

    for env in SECRET_ENVS:
        settings[env] = secret(env)
    for env in EXTRA_ENVS:
        value = secret(env)
        if value:
            settings[env] = value
    if not settings.get("camofox_url"):
        settings["camofox_url"] = os.environ.get("CAMOFOX_URL", DEFAULTS["camofox_url"])
    # ``SEARXNG_URL`` is how the CLI, the adapter messages and docker/searxng name the
    # control; the plugin setting wins when both are set, so an explicit value is never
    # shadowed by a stale shell export. Either way the value is validated once, here, and a
    # rejected address is dropped with its reason kept beside it (``searxng_url_error``) so
    # every surface can explain what is wrong instead of reporting "not set" (F4).
    searxng_raw = str(settings.get("searxng_url") or "").strip() or os.environ.get("SEARXNG_URL", "").strip()
    settings["searxng_url"], settings["searxng_url_error"] = normalize_searxng_url(searxng_raw)

    settings["tier_order"] = _normalize_tier_order(settings.get("tier_order"))
    settings["keyless_enabled"] = _as_bool(settings.get("keyless_enabled"), True)
    settings["repo_fast_path"] = _as_bool(settings.get("repo_fast_path"), True)
    settings["vendor_extract_fallback"] = _as_bool(settings.get("vendor_extract_fallback"), False)
    settings["handoffs_enabled"] = _as_bool(settings.get("handoffs_enabled"), True)
    settings["adaptive_routing"] = _as_bool(settings.get("adaptive_routing"), True)
    try:
        fanout = int(settings.get("search_fanout", 1))
    except (TypeError, ValueError):
        fanout = 1
    settings["search_fanout"] = max(1, min(3, fanout))
    rmode = str(settings.get("reranker_mode") or "local").strip().lower()
    settings["reranker_mode"] = rmode if rmode in RERANKER_MODES else "local"
    settings["reranker_timeout_ms"] = _as_int_clamped(
        settings.get("reranker_timeout_ms"),
        DEFAULTS["reranker_timeout_ms"],
        RERANKER_TIMEOUT_MS_MIN,
        RERANKER_TIMEOUT_MS_MAX,
    )
    rfallback = str(settings.get("reranker_fallback") or "rrf").strip().lower()
    settings["reranker_fallback"] = rfallback if rfallback in RERANKER_FALLBACKS else "rrf"
    settings["reranker_rrf_weight"] = _as_int_clamped(
        settings.get("reranker_rrf_weight"),
        DEFAULTS["reranker_rrf_weight"],
        RERANKER_RRF_WEIGHT_MIN,
        RERANKER_RRF_WEIGHT_MAX,
    )
    settings["reranker_history"] = _as_bool(settings.get("reranker_history"), True)
    settings["quality_routing"] = _as_bool(settings.get("quality_routing"), True)
    settings["extraction_probe"] = _as_bool(settings.get("extraction_probe"), False)
    ollama_raw = str(settings.get("reranker_ollama_url") or "").strip() or DEFAULTS["reranker_ollama_url"]
    ollama_url, ollama_err = normalize_loopback_url(
        ollama_raw, name="reranker_ollama_url", probe_path="/api/tags"
    )
    settings["reranker_ollama_url"] = ollama_url or DEFAULTS["reranker_ollama_url"]
    settings["reranker_ollama_url_error"] = ollama_err
    dprov = str(settings.get("decision_model_provider") or "off").strip().lower()
    settings["decision_model_provider"] = dprov if dprov in DECISION_PROVIDERS else "off"
    dfmt = str(settings.get("decision_model_format") or "auto").strip().lower()
    settings["decision_model_format"] = dfmt if dfmt in DECISION_FORMATS else "auto"
    durl_raw = str(settings.get("decision_model_base_url") or "").strip()
    durl, durl_err = normalize_decision_url(durl_raw)
    settings["decision_model_base_url"] = durl
    settings["decision_model_base_url_error"] = durl_err
    dlocal_raw = str(settings.get("decision_local_url") or "").strip() or DEFAULTS["decision_local_url"]
    dlocal_url, dlocal_err = normalize_loopback_url(
        dlocal_raw, name="decision_local_url", probe_path="/health"
    )
    settings["decision_local_url"] = dlocal_url or DEFAULTS["decision_local_url"]
    settings["decision_local_url_error"] = dlocal_err
    rlcpp_raw = str(settings.get("reranker_llamacpp_url") or "").strip() or DEFAULTS["reranker_llamacpp_url"]
    rlcpp_url, rlcpp_err = normalize_loopback_url(
        rlcpp_raw, name="reranker_llamacpp_url", probe_path="/health"
    )
    settings["reranker_llamacpp_url"] = rlcpp_url or DEFAULTS["reranker_llamacpp_url"]
    settings["reranker_llamacpp_url_error"] = rlcpp_err
    cdp_raw = str(settings.get("cdp_url") or "").strip() or os.environ.get("SLUICE_CDP_URL", "").strip()
    settings["cdp_url"], settings["cdp_url_error"] = normalize_cdp_url(cdp_raw)
    mode = str(settings.get("routing_mode") or "auto").strip().lower()
    settings["routing_mode"] = mode if mode in ("auto", "custom") else "auto"
    return settings


def disabled_set(settings: Mapping[str, Any]) -> frozenset[str]:
    """Lowercased vendor or slot IDs disabled by ``disabled_providers``."""
    raw = str(settings.get("disabled_providers") or "")
    return frozenset(part.strip().lower() for part in raw.split(",") if part.strip())


def is_slot_disabled(settings: Mapping[str, Any], vendor: str, slot_id: str) -> bool:
    """True when either *vendor* or *slot_id* is listed in ``disabled_providers``."""
    disabled = disabled_set(settings)
    return vendor.lower() in disabled or slot_id.lower() in disabled


def parse_domain_patterns(raw: Any) -> list[str]:
    """Parse comma/whitespace-separated domain or wildcard patterns."""
    tokens = str(raw or "").replace(",", " ").split()
    seen: list[str] = []
    for token in tokens:
        cleaned = token.strip().lower()
        if "://" in cleaned:
            cleaned = urlsplit(cleaned).hostname or ""
        else:
            cleaned = cleaned.split("/", 1)[0].split(":", 1)[0]
        cleaned = cleaned.rstrip(".")
        if cleaned and cleaned not in seen:
            seen.append(cleaned)
    return seen


def domain_matches(host: str, pattern: str) -> bool:
    """Match a hostname against an exact domain or ``*.domain`` wildcard."""
    norm_host = str(host or "").strip().lower().rstrip(".")
    norm_pat = str(pattern or "").strip().lower().rstrip(".")
    if not norm_host or not norm_pat:
        return False
    if norm_pat.startswith("*."):
        base = norm_pat[2:]
        return bool(base) and (norm_host == base or norm_host.endswith("." + base))
    if norm_pat.startswith("."):
        base = norm_pat[1:]
        return bool(base) and (norm_host == base or norm_host.endswith("." + base))
    return norm_host == norm_pat


def domain_policy_reason(url: str, settings: Mapping[str, Any] | None) -> str | None:
    """Return a refusal reason if *url* violates ``blocked_domains`` or ``allowed_domains``."""
    if not settings:
        return None
    blocked = parse_domain_patterns(settings.get("blocked_domains"))
    allowed = parse_domain_patterns(settings.get("allowed_domains"))
    if not blocked and not allowed:
        return None
    host = (urlsplit(str(url or "")).hostname or "").strip().lower().rstrip(".")
    if not host:
        return None
    for pat in blocked:
        if domain_matches(host, pat):
            return f"blocked_domains rule ({pat}) disallows {host}"
    if allowed and not any(domain_matches(host, pat) for pat in allowed):
        return f"allowed_domains policy excludes {host}"
    return None


def parse_routing_order(settings: Mapping[str, Any]) -> list[str]:
    """Ordered, deduplicated vendor or slot IDs from ``routing_order``."""
    raw = str(settings.get("routing_order") or "")
    seen: list[str] = []
    for part in raw.split(","):
        token = part.strip().lower()
        if token and token not in seen:
            seen.append(token)
    return seen


def _normalize_tier_order(raw: Any) -> str:
    """Keep only known tiers, in the user's order, and always append what is missing."""
    known = ("local", "keyless", "free", "paid")
    parts = [part.strip().lower() for part in str(raw or "").split(",")]
    ordered = [part for part in parts if part in known]
    ordered.extend(tier for tier in known if tier not in ordered)
    return ",".join(dict.fromkeys(ordered))


def _as_bool(value: Any, default: bool) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        lowered = value.strip().lower()
        if lowered in ("1", "true", "yes", "on"):
            return True
        if lowered in ("0", "false", "no", "off"):
            return False
    return default


def _as_int_clamped(value: Any, default: int, minimum: int, maximum: int) -> int:
    """Parse *value* as an int and clamp to ``[minimum, maximum]``; garbage keeps *default*."""
    if isinstance(value, bool):
        return default
    try:
        parsed = int(str(value).strip()) if isinstance(value, str) else int(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return default
    return max(minimum, min(maximum, parsed))


def tier_order(settings: Mapping[str, Any]) -> list[str]:
    return [tier for tier in _normalize_tier_order(settings.get("tier_order")).split(",") if tier]


def backend_plan(settings: Mapping[str, Any], backend_id: str) -> str:
    raw = str(settings.get(plan_key(backend_id)) or default_plan(backend_id)).strip().lower()
    return raw if raw in ("free", "paid") else default_plan(backend_id)


def configured_backends(
    settings: Mapping[str, Any], *, capability: str | None = None
) -> list[str]:
    """Backend ids that have what they need to run, without touching the network.

    ``capability`` filters to ``search`` or ``extract``; unknown ids are ignored.
    """
    from .backends import specs

    usable: list[str] = []
    for vendor, spec in specs().items():
        if capability == "search" and not spec.search:
            continue
        if capability == "extract" and not spec.extract:
            continue
        if vendor.lower() in disabled_set(settings):
            continue
        if spec.id == "searxng":
            has_local = bool(str(settings.get("searxng_url") or "").strip()) and not is_slot_disabled(
                settings, "searxng", "searxng:local"
            )
            if not has_local:
                continue
            usable.append(vendor)
            continue
        has_key = bool(spec.secret_env and settings.get(spec.secret_env)) and not is_slot_disabled(
            settings, vendor, f"{vendor}:keyed"
        )
        has_keyless = (
            "keyless" in spec.tiers
            and bool(settings.get("keyless_enabled", True))
            and not is_slot_disabled(settings, vendor, f"{vendor}:keyless")
        )
        if not (has_key or has_keyless):
            continue
        usable.append(vendor)
    return usable


def plugin_data_dir(ctx: Any = None) -> Path:
    """``ctx.plugin_data_dir()`` when the host offers it, else Hermes' plugin-data home."""
    getter = getattr(ctx, "plugin_data_dir", None) if ctx is not None else None
    if callable(getter):
        try:
            return Path(getter())
        except Exception:  # noqa: BLE001 - fall through to the convention
            pass
    from .store import default_data_dir

    return default_data_dir()


def apply_overrides(base: Mapping[str, Any], overrides: Mapping[str, Any]) -> dict[str, Any]:
    """Copy *base* and apply *overrides*; small helper for tests and the plugin API."""
    merged: MutableMapping[str, Any] = dict(base)
    merged.update(overrides)
    return dict(merged)


def manifest_schema() -> dict[str, dict[str, Any]]:
    """``config_schema`` from the shipped ``plugin.yaml``, keyed by setting name.

    The manifest is the one place a setting's human label and explanation are written, so
    the desktop pane reads them from here instead of hardcoding a second copy that drifts.
    Returns ``{}`` when the manifest cannot be read: a missing label is a cosmetic loss and
    must never stop the pane from rendering.
    """
    try:
        import yaml

        path = Path(__file__).resolve().parents[1] / "plugin.yaml"
        data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    except Exception:  # noqa: BLE001 - a cosmetic lookup never breaks the pane
        return {}
    schema = data.get("config_schema")
    if not isinstance(schema, dict):
        return {}
    return {str(key): value for key, value in schema.items() if isinstance(value, dict)}
