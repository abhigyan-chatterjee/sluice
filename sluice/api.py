"""Dashboard/desktop API logic, with no web framework in it.

``dashboard/plugin_api.py`` is the FastAPI wrapper (six routes from PLAN.md:130-131 plus
the settings and setup routes the pane needs); this module is the behaviour, so the same
calls can be unit-tested without FastAPI and reused by a CLI or a test harness.

Rules that hold for every function here:

* nothing raises out — a failure is ``{"ok": False, "error": str}``;
* no secret value is ever returned, only the presence of a key and the env var name;
* one shared SQLite store per data directory, so a 5 s status poll is a handful of indexed
  reads instead of a fresh connection each time (PLAN.md:133-134).
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import threading
import time
from pathlib import Path
from typing import Any, Callable, Mapping

from . import __version__
from .backends import BACKEND_MODULES, Backend, make_backend, specs
from .config import (
    DECISION_FORMATS,
    DECISION_PROVIDERS,
    DEFAULTS,
    EXTRA_ENVS,
    RERANKER_FALLBACKS,
    RERANKER_MODES,
    RERANKER_RRF_WEIGHT_MAX,
    RERANKER_RRF_WEIGHT_MIN,
    RERANKER_TIMEOUT_MS_MAX,
    RERANKER_TIMEOUT_MS_MIN,
    SEARCH_LEVEL_OPTIONS,
    SECRET_ENVS,
    backend_plan,
    configured_backends,
    disabled_set,
    is_slot_disabled,
    normalize_decision_url,
    load_settings,
    manifest_schema,
    normalize_cdp_url,
    normalize_loopback_url,
    normalize_searxng_url,
    parse_routing_order,
    plan_settings,
    plugin_data_dir,
    tier_order,
)
from .hostctx import host_set_config
from .manage import (
    cdp_list_tabs,
    cdp_version,
    clear_outer_web_cache,
    detect,
    install_plan,
    missing_steps,
    setup_routes,
    start_camofox,
    start_install_job,
    start_llamacpp_server,
    stop_camofox,
    stop_llamacpp_server,
)
from .router import Router, coerce_limit
from .store import Store, open_store

#: Settings the pane may edit. Secrets are not here on purpose: keys go through Hermes'
#: credential route and never through a plugin write (REQUIREMENTS.md §4.2).
EDITABLE_KEYS: tuple[str, ...] = (
    "tier_order",
    "routing_mode",
    "routing_order",
    "disabled_providers",
    "keyless_enabled",
    "per_backend_budget_ms",
    "total_budget_ms",
    "search_ttl_general",
    "search_ttl_news",
    "extract_ttl",
    "negative_ttl",
    "negative_ttl_hard",
    "domain_memory_ttl",
    "circuit_failures",
    "circuit_open_seconds",
    "circuit_quota_seconds",
    "cache_max_mb",
    "usage_retention_days",
    "searxng_url",
    "exa_search_type",
    "parallel_mode",
    "tavily_search_depth",
    "perplexity_context_size",
    "gemini_model",
    "repo_fast_path",
    "cdp_url",
    "vendor_extract_fallback",
    "allowed_domains",
    "blocked_domains",
    "handoffs_enabled",
    "adaptive_routing",
    "search_fanout",
    "reranker_mode",
    "reranker_model",
    "reranker_timeout_ms",
    "reranker_fallback",
    "reranker_rrf_weight",
    "reranker_history",
    "quality_routing",
    "extraction_probe",
    "reranker_ollama_url",
    "decision_model_provider",
    "decision_model",
    "decision_model_base_url",
    "decision_model_format",
    "decision_local_url",
    "reranker_llamacpp_url",
    "reranker_llamacpp_model",
)

ALLOWED_KEY_ENVS: frozenset[str] = frozenset(
    (
        *SECRET_ENVS,
        "BROWSERBASE_API_KEY",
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
)

#: How long a browser-engine probe may be reused by ``/status`` (it is an HTTP health call).
DETECTION_TTL_SECONDS = 30.0
#: The health probe inside ``/status`` must fit the 300 ms budget, so it gets a short leash.
STATUS_HEALTH_TIMEOUT = 0.3

_LOCK = threading.RLock()
_STORE: Store | None = None
_STORE_PATH: Path | None = None
_DETECTION: dict[str, Any] = {"at": 0.0, "value": None}
_DETECTION_LOCK = threading.Lock()


# ── shared state ────────────────────────────────────────────────────────────────


def store(settings: Mapping[str, Any] | None = None) -> Store:
    """One ``Store`` per data directory, shared by every route."""
    global _STORE, _STORE_PATH
    path = Path(plugin_data_dir()) / "sluice.db"
    with _LOCK:
        if _STORE is None or _STORE_PATH != path or not path.exists():
            if _STORE is not None:
                try:
                    _STORE.close()
                except Exception:  # noqa: BLE001 - reopening is more useful than raising
                    pass
            _STORE = open_store(path.parent, settings=settings or load_settings())
            _STORE_PATH = path
        return _STORE


def reset() -> None:
    """Close the shared store and drop caches. Used by tests and by ``cache clear``."""
    global _STORE, _STORE_PATH
    with _LOCK:
        if _STORE is not None:
            try:
                _STORE.close()
            except Exception:  # noqa: BLE001
                pass
        _STORE = None
        _STORE_PATH = None
    with _DETECTION_LOCK:
        _DETECTION["at"] = 0.0
        _DETECTION["value"] = None


def _detection(settings: Mapping[str, Any], *, refresh: bool = False) -> Mapping[str, Any]:
    """Cached browser-engine detection, so a 5 s poll is not an HTTP call each time."""
    now = time.time()
    with _DETECTION_LOCK:
        cached = _DETECTION["value"]
        if not refresh and cached is not None and now - float(_DETECTION["at"]) < DETECTION_TTL_SECONDS:
            return cached
        value = detect(settings=settings, health_timeout=STATUS_HEALTH_TIMEOUT).as_dict()
        _DETECTION["value"] = value
        _DETECTION["at"] = now
        return value


def _health(state: Any, missing: str, *, now: float) -> str:
    if missing:
        return "unconfigured"
    if state.quota_exhausted_until > now:
        return "quota"
    if state.circuit_open_until > now:
        return "circuit"
    if state.last_ok_at and (not state.last_error_at or state.last_ok_at >= state.last_error_at):
        return "ok"
    if state.last_error:
        return "error"
    return "idle"


def _plan_values(settings: Mapping[str, Any]) -> dict[str, str]:
    return {
        vendor: backend_plan(settings, vendor)
        for vendor in BACKEND_MODULES
        if vendor not in ("searxng", "ddgs")
    }


# ── GET /status ────────────────────────────────────────────────────────────────


def _p50_from(samples: list[float]) -> float | None:
    if not samples:
        return None
    ordered = sorted(samples)
    mid = len(ordered) // 2
    if len(ordered) % 2:
        return ordered[mid]
    return (ordered[mid - 1] + ordered[mid]) / 2.0


def _complementarity_summary(state: Any) -> dict[str, Any]:
    """Provider complementarity / learning diagnostics, or an empty version of it.

    Guarded so ``/status`` never breaks on an older or mock store that has no
    ``complementarity_summary`` (or whose implementation raises): learning
    diagnostics are advisory and must stay separated from operational health.
    """
    empty: dict[str, Any] = {"providers": [], "pairs": [], "recommended_combos": []}
    fn = getattr(state, "complementarity_summary", None)
    if not callable(fn):
        return empty
    try:
        raw = fn()
    except Exception:  # noqa: BLE001 - diagnostics must never break status
        return empty
    if not isinstance(raw, Mapping):
        return empty
    summary: dict[str, Any] = {}
    for key in ("providers", "pairs", "recommended_combos"):
        value = raw.get(key)
        summary[key] = list(value) if isinstance(value, (list, tuple)) else []
    return summary


def status_payload(
    *,
    settings: Mapping[str, Any] | None = None,
    state: Store | None = None,
    detection: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Backend table, routing order, cache state, per-domain block report and browser engines."""
    settings = settings or load_settings()
    state = state or store(settings)
    now = time.time()
    registry = specs()
    disabled = disabled_set(settings)
    backends: list[dict[str, Any]] = []
    for vendor in BACKEND_MODULES:
        spec = registry[vendor]
        backend = make_backend(vendor, settings)
        plan = backend_plan(settings, vendor)
        vendor_persisted = state.backend_state(vendor)
        missing = backend.missing_message()
        vendor_disabled = vendor.lower() in disabled
        raw_slots = backend.slots(plan) if hasattr(backend, "slots") else []
        multi_slot = len(raw_slots) > 1
        slot_entries: list[dict[str, Any]] = []
        for slot in raw_slots:
            slot_state_key = slot.slot_id if multi_slot else vendor
            slot_state = state.backend_state(slot_state_key)
            slot_enabled = not is_slot_disabled(settings, vendor, slot.slot_id)
            slot_missing = slot.missing if slot_enabled else "disabled"
            slot_health = (
                "disabled"
                if not slot_enabled
                else _health(slot_state, slot.missing, now=now)
            )
            slot_entries.append(
                {
                    "id": slot.slot_id,
                    "mode": slot.mode,
                    "tier": slot.tier,
                    "enabled": slot_enabled,
                    "available": slot.available and slot_enabled,
                    "health": slot_health,
                    "missing": slot_missing,
                    "circuit_open_until": slot_state.circuit_open_until,
                    "quota_exhausted_until": slot_state.quota_exhausted_until,
                    "consecutive_failures": slot_state.consecutive_failures,
                    "latency_p50_ms": slot_state.latency_p50_ms,
                    "latency_ema_ms": slot_state.latency_ema_ms,
                    "calls": slot_state.calls,
                    "failures": slot_state.failures,
                    "spend_usd": slot_state.spend_usd,
                    "last_error": None if slot_health == "ok" else slot_state.last_error,
                    "last_error_at": slot_state.last_error_at,
                    "last_ok_at": slot_state.last_ok_at,
                }
            )

        # Aggregate vendor metrics strictly across enabled slots for multi-slot vendors,
        # so a disabled keyless slot's quota/rate-limit never bleeds onto an enabled keyed slot.
        if multi_slot:
            enabled_slots = [s for s in slot_entries if s["enabled"]]
            active_slot_states = [
                state.backend_state(s["id"]) for s in (enabled_slots or slot_entries)
            ]
            any_slot_calls = any(st.calls > 0 for st in active_slot_states)
            total_calls = sum(st.calls for st in active_slot_states)
            total_failures = sum(st.failures for st in active_slot_states)
            total_spend = round(sum(st.spend_usd for st in active_slot_states), 6)
            combined_samples = [v for st in active_slot_states for v in st.latency_samples]
            p50 = _p50_from(combined_samples)
            emas = [st.latency_ema_ms for st in active_slot_states if st.latency_ema_ms is not None]
            ema = sum(emas) / len(emas) if emas else None
            ok_times = [st.last_ok_at for st in active_slot_states if st.last_ok_at]
            err_rows = [
                (st.last_error_at or 0.0, st.last_error)
                for st in active_slot_states
                if st.last_error
            ]
            last_ok = max(ok_times) if ok_times else None
            last_err_at, last_err = max(err_rows, key=lambda x: x[0]) if err_rows else (None, None)
            circuit_until = max(st.circuit_open_until for st in active_slot_states)
            quota_until = max(st.quota_exhausted_until for st in active_slot_states)
            consec_failures = max(st.consecutive_failures for st in active_slot_states)
            if vendor_disabled or not enabled_slots:
                health = "disabled"
            elif not any_slot_calls and vendor_persisted.quota_exhausted_until > now:
                health = "quota"
            elif not any_slot_calls and vendor_persisted.circuit_open_until > now:
                health = "circuit"
            elif any(s["health"] == "ok" for s in enabled_slots):
                health = "ok"
            elif any(s["health"] == "error" for s in enabled_slots):
                health = "error"
            elif any(s["health"] == "idle" for s in enabled_slots):
                health = "idle"
            elif any(s["health"] in ("quota", "circuit") for s in enabled_slots):
                health = next(s["health"] for s in enabled_slots if s["health"] in ("quota", "circuit"))
            elif not any_slot_calls:
                health = _health(vendor_persisted, missing, now=now)
            else:
                health = "unconfigured"
        else:
            total_calls = vendor_persisted.calls
            total_failures = vendor_persisted.failures
            total_spend = vendor_persisted.spend_usd
            p50 = vendor_persisted.latency_p50_ms
            ema = vendor_persisted.latency_ema_ms
            last_ok = vendor_persisted.last_ok_at
            last_err = vendor_persisted.last_error
            last_err_at = vendor_persisted.last_error_at
            circuit_until = vendor_persisted.circuit_open_until
            quota_until = vendor_persisted.quota_exhausted_until
            consec_failures = vendor_persisted.consecutive_failures
            health = "disabled" if vendor_disabled else _health(vendor_persisted, missing, now=now)
        if health == "ok":
            last_err = None

        level_meta = SEARCH_LEVEL_OPTIONS.get(vendor)
        search_level = (
            {
                "key": level_meta["key"],
                "value": str(settings.get(level_meta["key"]) or level_meta["default"]),
                "options": list(level_meta["options"]),
            }
            if level_meta
            else None
        )

        backends.append(
            {
                "id": vendor,
                "label": spec.label,
                "summary": spec.summary,
                "task": spec.task,
                "declared_tier": spec.cheapest_tier,
                "tiers": list(spec.tiers),
                "plan": plan,
                "tier": backend.tier(plan),
                "mode": backend.mode(),
                "enabled": not vendor_disabled and any(s["enabled"] for s in slot_entries),
                "slots": slot_entries,
                "search_level": search_level,
                "key_env": spec.secret_env,
                "key_present": bool(backend.key),
                "keyless_capable": backend.keyless_capable,
                "search": spec.search,
                "extract": spec.extract,
                "health": health,
                "missing": missing,
                "circuit_open_until": circuit_until,
                "quota_exhausted_until": quota_until,
                "consecutive_failures": consec_failures,
                "latency_p50_ms": p50,
                "latency_ema_ms": ema,
                "calls": total_calls,
                "failures": total_failures,
                "spend_usd": total_spend,
                "last_error": last_err,
                "last_error_at": last_err_at,
                "last_ok_at": last_ok,
            }
        )

    router_obj = Router(store=state, settings=settings)
    effective_candidates = router_obj.candidates("search", respect_store=False)
    complementarity = _complementarity_summary(state)
    learning_by_slot: dict[str, Any] = {}
    for provider in complementarity.get("providers") or []:
        if isinstance(provider, Mapping) and provider.get("slot") is not None:
            learning_by_slot[str(provider["slot"])] = provider
    by_id = {b["id"]: b for b in backends}
    effective_routing: list[dict[str, Any]] = []
    for cand in effective_candidates:
        b = by_id.get(cand.id) or {}
        slot_meta = next((s for s in b.get("slots") or [] if s["id"] == cand.slot_id), None)
        state_key = cand.effective_state_key
        blocked = state.circuit_reason(state_key)
        decision = router_obj.score_candidate(cand)
        learning_provider = (
            learning_by_slot.get(cand.slot_id)
            or learning_by_slot.get(cand.id)
            or learning_by_slot.get(state_key)
        )
        effective_routing.append(
            {
                "slot_id": cand.slot_id or cand.id,
                "vendor": cand.id,
                "label": b.get("label") or cand.id,
                "mode": cand.mode,
                "tier": cand.tier,
                "health": (slot_meta or b).get("health", "idle"),
                # Learned result quality, kept distinct from operational ``health``.
                "learning_quality": (
                    learning_provider.get("quality_score")
                    if isinstance(learning_provider, Mapping)
                    else None
                ),
                "latency_p50_ms": (slot_meta or b).get("latency_p50_ms"),
                "calls": (slot_meta or b).get("calls", 0),
                "circuit_reason": blocked,
                "decision_score": round(float(decision["score"]), 3),
            }
        )

    recent_jobs = state.list_jobs(limit=10)
    if detection is None:
        with _DETECTION_LOCK:
            det_at = float(_DETECTION.get("at") or 0.0)
            if det_at and any(float(j.get("finished_at") or 0.0) > det_at for j in recent_jobs):
                _DETECTION["at"] = 0.0
                _DETECTION["value"] = None
    det = detection if detection is not None else _detection(settings)

    return {
        "ok": True,
        "plugin": "sluice",
        "version": __version__,
        "generated_at": now,
        "settings": {
            key: settings.get(key, DEFAULTS.get(key))
            for key in (*EDITABLE_KEYS, "camofox_url")
        },
        "backends": backends,
        "routing": {
            "mode": str(settings.get("routing_mode") or "auto"),
            "order": parse_routing_order(settings),
            "effective": effective_routing,
        },
        "searxng": {
            "url": str(settings.get("searxng_url") or ""),
            "url_error": str(settings.get("searxng_url_error") or ""),
        },
        "totals": {
            "backends": len(backends),
            "configured": sum(1 for item in backends if not item["missing"]),
            "active_slots": len(effective_routing),
            "calls": sum(item["calls"] for item in backends),
            "spend_usd": state.total_spend(),
        },
        "cache": state.cache_stats(),
        "domains": state.domain_memory_all(),
        "handoffs": state.list_handoffs("pending"),
        "lent_tabs": state.lent_tabs(),
        "jobs": recent_jobs,
        "browsers": det,
        "browser_gaps": missing_steps(_DetectionView(det), settings=settings),
        "complementarity": complementarity,
    }


class _DetectionView:
    """Read a detection payload dict with the ``Detection`` attribute names."""

    def __init__(self, payload: Mapping[str, Any]) -> None:
        self._payload = payload

    def __getattr__(self, name: str) -> Any:
        return self._payload.get(name)


# ── POST /probe ────────────────────────────────────────────────────────────────


def probe_payload(
    backend_id: str | None = None,
    *,
    mode: str | None = None,
    settings: Mapping[str, Any] | None = None,
    state: Store | None = None,
) -> dict[str, Any]:
    """Probe one backend (or slot), or every configured active search slot concurrently."""
    settings = settings or load_settings()
    state = state or store(settings)
    order = tier_order(settings)

    # Each job is (vendor, backend_obj, slot_id, slot_mode, state_key)
    jobs: list[tuple[str, Any, str, str | None, str]] = []
    if backend_id:
        if backend_id not in BACKEND_MODULES:
            return {"ok": False, "error": f"unknown backend {backend_id!r}"}
        backend = make_backend(backend_id, settings)
        slots_fn = getattr(backend, "slots", None)
        raw_slots = list(slots_fn(backend_plan(settings, backend_id))) if callable(slots_fn) else []
        multi_slot = len(raw_slots) > 1
        if mode:
            slot_id = f"{backend_id}:{mode}"
            jobs.append((backend_id, backend, slot_id, mode, slot_id if multi_slot else backend_id))
        elif raw_slots:
            active_slots = [s for s in raw_slots if s.available and s.tier in order]
            if active_slots:
                for slot in active_slots:
                    jobs.append(
                        (
                            backend_id,
                            backend,
                            slot.slot_id,
                            slot.mode,
                            slot.slot_id if multi_slot else backend_id,
                        )
                    )
            else:
                jobs.append((backend_id, backend, backend_id, None, backend_id))
        else:
            jobs.append((backend_id, backend, backend_id, None, backend_id))
    else:
        for vendor in configured_backends(settings, capability="search"):
            backend = make_backend(vendor, settings)
            slots_fn = getattr(backend, "slots", None)
            if callable(slots_fn):
                raw_slots = list(slots_fn(backend_plan(settings, vendor)))
                multi_slot = len(raw_slots) > 1
                for slot in raw_slots:
                    if not slot.available or slot.tier not in order:
                        continue
                    if is_slot_disabled(settings, vendor, slot.slot_id):
                        continue
                    jobs.append(
                        (
                            vendor,
                            backend,
                            slot.slot_id,
                            slot.mode,
                            slot.slot_id if multi_slot else vendor,
                        )
                    )
            else:
                jobs.append((vendor, backend, vendor, None, vendor))

    def _run_one(job: tuple[str, Any, str, str | None, str]) -> dict[str, Any]:
        vendor, backend, slot_id, slot_mode, state_key = job
        started = time.monotonic()
        if slot_mode is not None and isinstance(backend, Backend):
            result = backend.probe(mode=slot_mode, store=state)
        else:
            result = backend.probe()
        elapsed_ms = round((time.monotonic() - started) * 1000, 1)
        if result.get("ok"):
            state.record_success(state_key, latency_ms=elapsed_ms, kind="probe")
        elif not result.get("skipped"):
            state.record_failure(
                state_key,
                error=str(result.get("error") or "probe failed"),
                quota=bool(result.get("quota")),
                latency_ms=elapsed_ms,
                kind="probe",
            )
        return {"backend": vendor, "slot": slot_id, "elapsed_ms": elapsed_ms, **result}

    if len(jobs) <= 1:
        results = [_run_one(job) for job in jobs]
    else:
        with ThreadPoolExecutor(max_workers=min(8, len(jobs))) as pool:
            results = list(pool.map(_run_one, jobs))

    return {
        "ok": all(item.get("ok") or item.get("skipped") for item in results),
        "probed": len(results),
        "results": results,
    }


# ── POST /test ─────────────────────────────────────────────────────────────────


def test_payload(
    query: str,
    *,
    backend_id: str | None = None,
    mode: str | None = None,
    limit: int = 5,
    settings: Mapping[str, Any] | None = None,
    state: Store | None = None,
) -> dict[str, Any]:
    """One query, one answer: which backend served it, its tier and the latency."""
    settings = settings or load_settings()
    state = state or store(settings)
    if not isinstance(query, str) or not query.strip():
        return {"ok": False, "error": "query must be a non-empty string"}
    safe_limit = coerce_limit(limit, maximum=20)

    if backend_id:
        if backend_id not in BACKEND_MODULES:
            return {"ok": False, "error": f"unknown backend {backend_id!r}"}
        backend = make_backend(backend_id, settings)
        missing = backend.missing_message()
        if missing and not mode:
            return {"ok": False, "error": missing, "backend": backend_id}
        started = time.monotonic()
        call_kwargs: dict[str, Any] = {}
        if mode:
            call_kwargs["mode"] = mode
        result = backend.search(query, limit=safe_limit, **call_kwargs)
        elapsed_ms = round((time.monotonic() - started) * 1000, 1)
        plan = backend_plan(settings, backend_id)
        tier = backend.tier(plan)
        if result.get("ok"):
            state.record_success(backend_id, latency_ms=elapsed_ms, kind="test")
        else:
            state.record_failure(
                backend_id,
                error=str(result.get("error") or "search failed"),
                quota=bool(result.get("quota")),
                latency_ms=elapsed_ms,
                kind="test",
            )
        rows = result.get("results") or []
        return {
            "ok": bool(result.get("ok")),
            "backend": backend_id,
            "tier": tier,
            "mode": backend.mode(),
            "latency_ms": elapsed_ms,
            "rows": rows,
            "error": None if result.get("ok") else (result.get("error") or "search failed"),
        }

    started = time.monotonic()
    result = Router(store=state, settings=settings).search(query, safe_limit)
    elapsed_ms = round((time.monotonic() - started) * 1000, 1)
    rows = ((result.get("data") or {}).get("web") or []) if result.get("success") else []
    first = rows[0] if rows else {}
    return {
        "ok": bool(result.get("success")),
        "backend": first.get("backend"),
        "tier": first.get("tier"),
        "mode": first.get("backend") and "routed" or None,
        "latency_ms": first.get("elapsed_ms") or elapsed_ms,
        "reranker": first.get("reranker"),
        "reranker_requested": first.get("reranker_requested"),
        "reranker_elapsed_ms": first.get("reranker_elapsed_ms"),
        "reranker_fallback_reason": first.get("reranker_fallback_reason"),
        "decision_model": first.get("decision_model"),
        "decision_prob": first.get("decision_prob"),
        "rows": rows,
        "error": None if result.get("success") else result.get("error"),
    }


# ── install / jobs / cache / settings / setup ─────────────────────────────────


def install_payload(
    target: str,
    *,
    action: str = "install",
    wait: bool = False,
    settings: Mapping[str, Any] | None = None,
    state: Store | None = None,
) -> dict[str, Any]:
    """Start one install job, or start/stop the camofox server. Never runs implicitly."""
    settings = settings or load_settings()
    if action not in ("install", "start", "stop"):
        return {"ok": False, "error": f"unknown action {action!r}; expected install, start or stop"}
    if action == "start":
        if target != "camofox":
            return {"ok": False, "error": "only the camofox server can be started"}
        result = start_camofox(settings)
        with _DETECTION_LOCK:
            _DETECTION["at"] = 0.0
            _DETECTION["value"] = None
        return {"ok": bool(result.get("ok")), "action": "start", "target": target, **result}
    if action == "stop":
        if target != "camofox":
            return {"ok": False, "error": "only the camofox server can be stopped"}
        result = stop_camofox()
        with _DETECTION_LOCK:
            _DETECTION["at"] = 0.0
            _DETECTION["value"] = None
        return {"ok": bool(result.get("stopped")), "action": "stop", "target": target, **result}
    try:
        plan = install_plan(target)
    except KeyError as exc:
        return {"ok": False, "error": str(exc.args[0])}
    if not plan["supported"]:
        return {
            "ok": True,
            "started": False,
            "target": target,
            "job": None,
            "note": plan["note"],
            "next": plan["next"],
        }
    state = state or store(settings)
    result = start_install_job(state, target, wait=wait)
    return {"ok": True, "action": "install", **result}


def job_payload(job_id: str, *, settings: Mapping[str, Any] | None = None, state: Store | None = None) -> dict[str, Any]:
    state = state or store(settings or load_settings())
    job = state.get_job(str(job_id))
    if job is None:
        return {"ok": False, "error": f"no job {job_id!r}", "status": 404}
    return {"ok": True, "job": job}


def cache_clear_payload(
    *, settings: Mapping[str, Any] | None = None, state: Store | None = None
) -> dict[str, Any]:
    settings = settings or load_settings()
    state = state or store(settings)
    rows = state.cache_clear()
    outer = clear_outer_web_cache()
    return {"ok": True, "sluice_rows": rows, "outer": outer}


def settings_payload(*, settings: Mapping[str, Any] | None = None) -> dict[str, Any]:
    settings = settings or load_settings()
    schema = manifest_schema()
    return {
        "ok": True,
        "values": {key: settings.get(key, DEFAULTS.get(key)) for key in EDITABLE_KEYS},
        # F4: ``load_settings`` drops a rejected SEARXNG_URL, so without this the pane
        # re-reads an empty field and is never told what was wrong with what it saved.
        "searxng_url_error": str(settings.get("searxng_url_error") or ""),
        "cdp_url_error": str(settings.get("cdp_url_error") or ""),
        "reranker_ollama_url_error": str(settings.get("reranker_ollama_url_error") or ""),
        "decision_local_url_error": str(settings.get("decision_local_url_error") or ""),
        "reranker_llamacpp_url_error": str(settings.get("reranker_llamacpp_url_error") or ""),
        "plans": _plan_values(settings),
        "key_envs": {env: bool(settings.get(env)) for env in (*SECRET_ENVS, "BROWSERBASE_API_KEY")},
        "editable": list(EDITABLE_KEYS),
        # The pane renders its settings page from these, so a label or explanation is
        # written once, in the manifest, and cannot drift from what Settings shows.
        "schema": {
            key: {
                "label": str(schema.get(key, {}).get("label") or key.replace("_", " ")),
                "description": str(schema.get(key, {}).get("description") or ""),
                "type": str(schema.get(key, {}).get("type") or "str"),
            }
            for key in EDITABLE_KEYS
        },
        "plan_key_pattern": "plan_<vendor>",
        "tier_choices": ["local", "keyless", "free", "paid"],
    }


#: Wire types a settings value must have, keyed by the manifest type (F5). ``ctx.set_config``
#: stores what it is given, so the type check lives here, next to the key list it applies to.
_SETTING_TYPES: dict[str, type] = {"bool": bool, "int": int, "str": str}


def _setting_kind(key: str) -> str:
    """``bool`` | ``int`` | ``str`` for one editable key, taken from the manifest defaults."""
    default = DEFAULTS.get(key, "")
    if isinstance(default, bool):
        return "bool"
    if isinstance(default, int):
        return "int"
    return "str"


def _refuse_wrong_type(key: str, value: Any) -> str:
    """``""`` when *value* matches the manifest type for *key*, else the reason (F5)."""
    kind = _setting_kind(key)
    if kind == "bool":
        ok = isinstance(value, bool)
    elif kind == "int":
        ok = isinstance(value, int) and not isinstance(value, bool)
    else:
        ok = isinstance(value, str)
    if ok:
        return ""
    return f"{key!r} should be {_SETTING_TYPES[kind].__name__} (got {type(value).__name__})"


def save_settings_payload(
    values: Mapping[str, Any],
    *,
    writer: Callable[[Mapping[str, Any]], Any] | None = None,
) -> dict[str, Any]:
    """Validate, then write each key through ``ctx.set_config``.

    F5: the write goes through Hermes' documented plugin API (``PluginContext.set_config``),
    never a private core module and never a direct ``config.yaml`` edit (DESIGN.md:63-64).
    That call keeps the managed-install and administrator-managed refusals and the
    cross-process lock. Keys are written one at a time, so a refusal after a success leaves
    the earlier keys written; types and the SEARXNG address are checked up front so a bad
    value cannot be stored as "saved" and silently dropped on the next read (F4 residual).
    """
    if not isinstance(values, Mapping) or not values:
        return {"ok": False, "error": "no settings supplied"}
    plan_keys = plan_settings()
    unknown = [
        key
        for key in values
        if str(key) not in EDITABLE_KEYS and str(key) not in plan_keys
    ]
    if unknown:
        return {"ok": False, "error": f"not editable through Sluice: {', '.join(sorted(unknown))}"}
    for key, value in values.items():
        reason = _refuse_wrong_type(str(key), value)
        if reason:
            return {"ok": False, "error": reason}
    if "searxng_url" in values:
        # The runtime drops a rejected address (``load_settings``), so accepting it here
        # would report "saved" and then show an empty field. Refuse it with the same reason.
        _, searxng_error = normalize_searxng_url(values["searxng_url"])
        if searxng_error:
            return {"ok": False, "error": searxng_error}
    if "cdp_url" in values:
        _, cdp_error = normalize_cdp_url(values["cdp_url"])
        if cdp_error:
            return {"ok": False, "error": cdp_error}
    if "reranker_ollama_url" in values and str(values["reranker_ollama_url"] or "").strip():
        _, ollama_error = normalize_loopback_url(
            values["reranker_ollama_url"], name="reranker_ollama_url", probe_path="/api/tags"
        )
        if ollama_error:
            return {"ok": False, "error": ollama_error}
    if "reranker_mode" in values:
        rmode = str(values["reranker_mode"]).strip().lower()
        if rmode not in RERANKER_MODES:
            return {"ok": False, "error": f"reranker_mode must be one of: {', '.join(RERANKER_MODES)}"}
    if "reranker_timeout_ms" in values:
        timeout_val = int(values["reranker_timeout_ms"])
        if timeout_val < RERANKER_TIMEOUT_MS_MIN or timeout_val > RERANKER_TIMEOUT_MS_MAX:
            return {
                "ok": False,
                "error": (
                    f"reranker_timeout_ms must be between {RERANKER_TIMEOUT_MS_MIN} "
                    f"and {RERANKER_TIMEOUT_MS_MAX}"
                ),
            }
    if "reranker_fallback" in values:
        fallback_val = str(values["reranker_fallback"]).strip().lower()
        if fallback_val not in RERANKER_FALLBACKS:
            return {"ok": False, "error": f"reranker_fallback must be one of: {', '.join(RERANKER_FALLBACKS)}"}
    if "reranker_rrf_weight" in values:
        weight_val = int(values["reranker_rrf_weight"])
        if weight_val < RERANKER_RRF_WEIGHT_MIN or weight_val > RERANKER_RRF_WEIGHT_MAX:
            return {
                "ok": False,
                "error": (
                    f"reranker_rrf_weight must be between {RERANKER_RRF_WEIGHT_MIN} "
                    f"and {RERANKER_RRF_WEIGHT_MAX}"
                ),
            }
    if "decision_model_provider" in values:
        dprov = str(values["decision_model_provider"]).strip().lower()
        if dprov not in DECISION_PROVIDERS:
            return {"ok": False, "error": f"decision_model_provider must be one of: {', '.join(DECISION_PROVIDERS)}"}
    if "decision_model_format" in values:
        dfmt = str(values["decision_model_format"]).strip().lower()
        if dfmt not in DECISION_FORMATS:
            return {"ok": False, "error": f"decision_model_format must be one of: {', '.join(DECISION_FORMATS)}"}
    if "decision_model_base_url" in values and str(values["decision_model_base_url"] or "").strip():
        _, durl_error = normalize_decision_url(values["decision_model_base_url"])
        if durl_error:
            return {"ok": False, "error": durl_error}
    if "decision_local_url" in values and str(values["decision_local_url"] or "").strip():
        _, dlocal_error = normalize_loopback_url(
            values["decision_local_url"], name="decision_local_url", probe_path="/health"
        )
        if dlocal_error:
            return {"ok": False, "error": dlocal_error}
    if "reranker_llamacpp_url" in values and str(values["reranker_llamacpp_url"] or "").strip():
        _, rlcpp_error = normalize_loopback_url(
            values["reranker_llamacpp_url"], name="reranker_llamacpp_url", probe_path="/health"
        )
        if rlcpp_error:
            return {"ok": False, "error": rlcpp_error}
    if "search_fanout" in values:
        fanout_val = int(values["search_fanout"])
        if fanout_val < 1 or fanout_val > 3:
            return {"ok": False, "error": "search_fanout must be between 1 and 3"}
    if "routing_mode" in values:
        mode_val = str(values["routing_mode"]).strip().lower()
        if mode_val not in ("auto", "custom"):
            return {"ok": False, "error": "routing_mode must be 'auto' or 'custom'"}
    for level_meta in SEARCH_LEVEL_OPTIONS.values():
        k = level_meta["key"]
        if k in values and k != "gemini_model":
            val = str(values[k]).strip().lower()
            if val not in level_meta["options"]:
                return {"ok": False, "error": f"{k} must be one of: {', '.join(level_meta['options'])}"}
    if writer is None:
        set_config = host_set_config()
        if set_config is None:
            return {
                "ok": False,
                "error": (
                    "no Hermes plugin context in this process: enable Sluice with "
                    "`hermes plugins` and restart Hermes, then save from Settings ▸ Plugins"
                ),
            }

        def writer(payload: Mapping[str, Any]) -> Any:  # type: ignore[misc]
            written: list[str] = []
            for key, value in payload.items():
                set_config(str(key), value)
                written.append(str(key))
            return written

    try:
        written = writer(dict(values))
    except (ValueError, PermissionError) as exc:
        return {"ok": False, "error": str(exc)}
    if any(
        k in values
        for k in (
            "cdp_url",
            "reranker_mode",
            "decision_model_provider",
            "decision_model_base_url",
            "decision_model_format",
            "reranker_llamacpp_url",
            "decision_local_url",
        )
    ):
        with _DETECTION_LOCK:
            _DETECTION["at"] = 0.0
            _DETECTION["value"] = None
    return {"ok": True, "written": list(written or values.keys())}


def save_key_payload(
    env_name: str,
    value: str | None = None,
    *,
    action: str = "set",
    env_writer: Callable[[str, str], Any] | None = None,
    env_remover: Callable[[str], Any] | None = None,
) -> dict[str, Any]:
    """Persist or clear one declared provider API key in Hermes' ``.env``.

    Never returns the key value. Only allowlisted provider env names are accepted.
    """
    name = str(env_name or "").strip()
    if name not in ALLOWED_KEY_ENVS:
        return {"ok": False, "error": f"unsupported credential env {name!r}"}
    act = str(action or "set").strip().lower()
    if act not in ("set", "delete"):
        return {"ok": False, "error": f"unknown key action {act!r}; expected set or delete"}

    cleaned = str(value or "").strip()
    removing = act == "delete" or not cleaned

    if removing and name in {"OPENAI_API_KEY", "GEMINI_API_KEY", "XAI_API_KEY", "DEEPSEEK_API_KEY"}:
        return {"ok": False, "error": "Remove shared model keys through Hermes settings."}

    if removing:
        if env_remover is not None:
            env_remover(name)
        else:
            try:
                from hermes_cli.config import remove_env_value

                remove_env_value(name)
            except ImportError:
                return {"ok": False, "error": "Hermes settings service unavailable."}
        return {"ok": True, "env": name, "present": False}

    if env_writer is not None:
        env_writer(name, cleaned)
    else:
        try:
            from hermes_cli.config import save_env_value

            save_env_value(name, cleaned)
        except ImportError:
            return {"ok": False, "error": "Hermes settings service unavailable."}
    try:
        registry = specs()
        for vendor, spec in registry.items():
            if spec.secret_env == name:
                st = store()
                st.reset_backend(vendor)
                st.reset_backend(f"{vendor}:keyed")
                break
    except Exception:  # noqa: BLE001 - key save must not fail on store reset
        pass
    return {"ok": True, "env": name, "present": True}


def setup_payload(*, apply: bool = False) -> dict[str, Any]:
    """The three ``hermes config set`` routes; run only with ``apply``."""
    results = setup_routes(apply=bool(apply))
    return {
        "ok": all(item["ok"] for item in results if item["applied"]) if apply else True,
        "applied": bool(apply),
        "routes": results,
    }


def cdp_tabs_payload(
    *,
    settings: Mapping[str, Any] | None = None,
    state: Store | None = None,
    http_get: Callable[[str, float], Any] | None = None,
) -> dict[str, Any]:
    """List open user tabs from the configured loopback CDP browser, annotated with lent state."""
    settings = settings or load_settings()
    state = state or store(settings)
    cdp_url = str(settings.get("cdp_url") or "").strip()
    if not cdp_url:
        return {"ok": True, "cdp_url": "", "connected": False, "browser": "", "tabs": []}
    ver = cdp_version(cdp_url, http_get=http_get, timeout=STATUS_HEALTH_TIMEOUT)
    if ver is None:
        return {"ok": True, "cdp_url": cdp_url, "connected": False, "browser": "", "tabs": []}
    raw_tabs = cdp_list_tabs(cdp_url, http_get=http_get, timeout=1.0)
    lent_rows = state.lent_tabs()
    lent_ids = {str(row.get("target_id") or "") for row in lent_rows}
    lent_urls = {str(row.get("url") or "").split("#", 1)[0].rstrip("/") for row in lent_rows}
    tabs = [
        {
            **tab,
            "lent": (
                tab["id"] in lent_ids
                or tab["url"].split("#", 1)[0].rstrip("/") in lent_urls
            ),
        }
        for tab in raw_tabs
    ]
    return {
        "ok": True,
        "cdp_url": cdp_url,
        "connected": True,
        "browser": str(ver.get("Browser") or ""),
        "tabs": tabs,
    }


def lend_tab_payload(
    target_id: str,
    url: str = "",
    title: str = "",
    *,
    action: str = "lend",
    settings: Mapping[str, Any] | None = None,
    state: Store | None = None,
) -> dict[str, Any]:
    """Lend or unlend a CDP browser tab for live-DOM extraction."""
    act = str(action or "lend").strip().lower()
    if act not in ("lend", "unlend"):
        return {"ok": False, "error": f"unknown lend action {act!r}; expected lend or unlend"}
    tid = str(target_id or "").strip()
    if not tid:
        return {"ok": False, "error": "target_id is required"}
    settings = settings or load_settings()
    state = state or store(settings)
    if act == "unlend":
        state.unlend_tab(tid)
        return {"ok": True, "action": "unlend", "target_id": tid, "lent_tabs": state.lent_tabs()}
    cleaned_url = str(url or "").strip()
    if not (cleaned_url.startswith("http://") or cleaned_url.startswith("https://")):
        return {"ok": False, "error": "only http(s) tabs can be lent"}
    state.lend_tab(tid, cleaned_url, str(title or "").strip())
    return {"ok": True, "action": "lend", "target_id": tid, "lent_tabs": state.lent_tabs()}


def resolve_handoff_payload(
    handoff_id: str,
    *,
    action: str = "continue",
    settings: Mapping[str, Any] | None = None,
    state: Store | None = None,
) -> dict[str, Any]:
    """Mark a pending handoff resolved (continue) or dismissed."""
    act = str(action or "continue").strip().lower()
    if act not in ("continue", "dismiss"):
        return {"ok": False, "error": f"unknown handoff action {act!r}; expected continue or dismiss"}
    hid = str(handoff_id or "").strip()
    if not hid:
        return {"ok": False, "error": "handoff_id is required"}
    settings = settings or load_settings()
    state = state or store(settings)
    updated = state.resolve_handoff(hid, action=act)
    if updated is None:
        return {"ok": False, "error": f"no handoff {hid!r}", "status": 404}
    return {"ok": True, "handoff": updated, "pending": state.list_handoffs("pending")}


def llamacpp_action_payload(
    kind: str,
    *,
    action: str = "start",
    settings: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Start or stop a local ``llama.cpp`` reranker or decision server."""
    if kind not in ("reranker", "decision"):
        return {"ok": False, "error": f"unknown llamacpp server kind {kind!r}"}
    act = str(action or "start").strip().lower()
    if act not in ("start", "stop"):
        return {"ok": False, "error": f"unknown action {act!r}; expected start or stop"}
    settings = settings or load_settings()
    if act == "stop":
        res = stop_llamacpp_server(kind)
    else:
        try:
            res = start_llamacpp_server(kind, settings)
        except Exception as exc:  # noqa: BLE001
            res = {"ok": False, "error": str(exc)}
    with _DETECTION_LOCK:
        _DETECTION["at"] = 0.0
        _DETECTION["value"] = None
    return res


# ``Store`` is referenced in annotations above; re-exported for callers that inject one.
__all__ = [
    "ALLOWED_KEY_ENVS",
    "DETECTION_TTL_SECONDS",
    "EDITABLE_KEYS",
    "cache_clear_payload",
    "cdp_tabs_payload",
    "install_payload",
    "job_payload",
    "lend_tab_payload",
    "llamacpp_action_payload",
    "probe_payload",
    "reset",
    "resolve_handoff_payload",
    "save_key_payload",
    "save_settings_payload",
    "settings_payload",
    "setup_payload",
    "status_payload",
    "store",
    "test_payload",
]
