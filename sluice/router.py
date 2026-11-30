"""Tier policy, candidate selection, budgets, fallback and winner metadata.

Contract: PLAN.md:64-72.

* Tier order is ``local, keyless, free, paid`` (configurable through ``tier_order``). A
  backend is skipped when its key is missing, its circuit is open, its quota window is
  exhausted, or it cannot serve the requested capability.
* Candidates inside a tier sort by latency EMA. A light query classifier biases that order
  (news versus docs) and can never move a paid backend above a free one: the tier index is
  the first sort key.
* Each search gets a 2.5 s per-attempt window and an 8 s total budget, run sequentially. The
  total is shared: while another candidate is still behind this one, one default window is
  reserved out of whatever is left, so a single attempt can never consume the whole ladder.
  A backend may declare a wider per-attempt window through ``BackendSpec.budget_ms``
  (``ddgs`` does, for its local multi-engine scrape); the declared value raises the attempt
  up to the reserved ceiling, never past it. With the defaults that gives ddgs 5.5 s
  (8 s total less the 2.5 s reserved for the next candidate) and leaves that candidate its
  full window; raising ``total_budget_ms`` is how ddgs gets its whole declared 8 s. The
  window is passed to the adapter as its request timeout, so it is enforced rather than
  measured after the fact.
* Every search row and extract item carries ``backend``, ``tier``, ``cached``,
  ``fallback_used`` and ``elapsed_ms``. ``fallback_used`` is true when an earlier candidate
  failed *or* was held back by an open circuit or an exhausted quota window; a successful
  fallback also logs one warning naming the winner, the count of candidates that could not
  answer, and their reasons.

Search results are cached by normalized query plus filters and limit (900 s general, 300 s
for news); extraction is cached per URL (3600 s), with a 60 s negative cache for a failed
URL so a dead link is not re-fetched on every call.
"""

from __future__ import annotations

import json
import logging
import re
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from typing import Any, Callable, Mapping, Sequence

from .backends import BACKEND_MODULES, Backend, make_backend
from .config import (
    backend_plan,
    is_slot_disabled,
    load_settings,
    parse_routing_order,
    tier_order,
)
from .ranking import (
    PROVIDER_CRITERIA,
    decide_provider_probabilities,
    detect_intent,
    fuse_results,
    measure_result_quality,
    rerank_results,
    score_provider,
)
from .store import (
    NS_EXTRACT,
    NS_EXTRACT_NEGATIVE,
    NS_SEARCH_GENERAL,
    NS_SEARCH_NEWS,
    Store,
)

logger = logging.getLogger(__name__)

#: Cheapest first (PLAN.md:67, DESIGN.md:136-141). The runtime order comes from settings.
TIER_ORDER: tuple[str, ...] = ("local", "keyless", "free", "paid")

PER_BACKEND_BUDGET_MS = 4500
TOTAL_BUDGET_MS = 15000

#: Keys attached to every search row / extract item (PLAN.md:69).
RESULT_META_KEYS: tuple[str, ...] = ("backend", "tier", "cached", "fallback_used", "elapsed_ms")

#: Which query class each vendor is good at. A bias inside a tier only; it never reorders
#: tiers (DESIGN.md:170-171).
PREFERRED_FOR: dict[str, tuple[str, ...]] = {
    "searxng": ("general",),
    "ddgs": ("general",),
    "exa": ("docs", "general"),
    "parallel": ("docs",),
    "firecrawl": ("general", "docs"),
    "tavily": ("news", "general"),
    "keenable": ("general",),
    "brave": ("news",),
    "gemini": ("news", "general", "docs"),
    "perplexity": ("news", "docs"),
    "deepseek": ("docs",),
    "tinyfish": ("general",),
    "xai": ("news",),
}

_NEWS_WORDS = (
    "news",
    "latest",
    "today",
    "tonight",
    "breaking",
    "headline",
    "headlines",
    "yesterday",
    "this week",
    "this month",
    "election",
    "score",
    "match",
    "weather",
    "stock",
    "market",
    "announced",
)
_DOCS_WORDS = (
    "docs",
    "documentation",
    "api",
    "api reference",
    "reference",
    "how to",
    "tutorial",
    "guide",
    "install",
    "configure",
    "configuration",
    "syntax",
    "example",
    "changelog",
    "release notes",
    "man page",
)
_WHITESPACE = re.compile(r"\s+")


@dataclass(frozen=True)
class Candidate:
    """One routable backend slot with the tier and plan resolved for this request."""

    backend: Backend
    tier: str
    plan: str
    slot_id: str = ""
    mode: str = ""
    state_key: str = ""

    @property
    def id(self) -> str:
        return self.backend.spec.id

    @property
    def effective_state_key(self) -> str:
        return self.state_key or self.id


def classify_query(query: str) -> str:
    """``news``, ``docs`` or ``general`` — a cheap, deterministic bias, not a model call."""
    lowered = _normalize(query)
    if any(re.search(rf"\b{re.escape(word)}\b", lowered) for word in _NEWS_WORDS):
        return "news"
    if any(re.search(rf"\b{re.escape(word)}\b", lowered) for word in _DOCS_WORDS):
        return "docs"
    return "general"


def _normalize(query: str) -> str:
    return _WHITESPACE.sub(" ", (query or "").strip().lower())


def search_cache_key(
    query: str, limit: int, freshness: str = "", qclass: str = "general", mode: str = ""
) -> str:
    """Normalized query plus every input that changes the answer."""
    parts: list[Any] = [_normalize(query), int(limit), freshness or "", qclass]
    if mode:
        parts.append(mode)
    return json.dumps(parts, separators=(",", ":"))


def search_cache_base_key(
    query: str, freshness: str = "", qclass: str = "general", mode: str = ""
) -> str:
    """Normalized query key without limit, used to slice larger cached results."""
    parts: list[Any] = [_normalize(query), freshness or "", qclass, "base"]
    if mode:
        parts.append(mode)
    return json.dumps(parts, separators=(",", ":"))


def extract_cache_key(url: str, fmt: str = "") -> str:
    return json.dumps([str(url), fmt or ""], separators=(",", ":"))


def coerce_limit(raw: Any, default: int = 5, *, maximum: int | None = None) -> int:
    """A usable result limit from an untrusted value.

    :meth:`Router.search` is documented as never raising, and the dashboard routes hand it
    the raw JSON field, so a non-numeric string, ``None`` or a container falls back to
    *default* instead of escaping as ``ValueError``/``TypeError``. The result is always at
    least 1 and, when *maximum* is given, capped there.
    """
    try:
        value = int(raw)
    except (TypeError, ValueError, OverflowError):
        value = default
    value = max(1, value)
    return value if maximum is None else min(value, maximum)


def coerce_budget_ms(raw: Any) -> int:
    """A non-negative millisecond budget from an untrusted spec value.

    ``BackendSpec.budget_ms`` is typed ``int``, but a third-party adapter or a test double
    can hand over a string, a container or ``None``. ``Router.search()`` never raises, so a
    malformed value means "no declared window" (``0``) instead of a ``ValueError`` that
    would abort the whole search rather than merely skipping one backend's widening.
    """
    try:
        value = int(raw)
    except (TypeError, ValueError, OverflowError):
        return 0
    return max(0, value)


def attempt_window(
    declared_ms: Any,
    per_backend: float,
    remaining: float,
    *,
    more_candidates: bool,
) -> float:
    """Seconds one attempt may take, in the shared total budget.

    *per_backend* is the default window. *declared_ms* is what the backend asked for and can
    only widen the attempt. While a candidate is still behind this one, one default window
    is reserved out of *remaining* before a widened attempt may use it, so a slow backend
    cannot starve the rest of the ladder; the reservation never shrinks an attempt below the
    default window. *remaining* is the hard ceiling either way.
    """
    window = max(per_backend, coerce_budget_ms(declared_ms) / 1000.0)
    if more_candidates:
        window = min(window, max(per_backend, remaining - per_backend))
    return max(0.0, min(window, remaining))


class Router:
    """Sequential free-first router over the backend registry."""

    def __init__(
        self,
        store: Store | None = None,
        settings: Mapping[str, Any] | None = None,
        *,
        backends: Mapping[str, Backend] | None = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._store = store
        self._settings = dict(settings) if settings is not None else load_settings()
        self._backends = dict(backends or {})
        # An injected registry replaces the vendor list entirely, so a test can describe
        # routing with doubles instead of instantiating twelve real adapters.
        self._vendors = list(backends) if backends is not None else list(BACKEND_MODULES)
        self._clock = clock

    # ── configuration ───────────────────────────────────────────────────────────

    @property
    def settings(self) -> Mapping[str, Any]:
        return self._settings

    def _int_setting(self, key: str, default: int) -> int:
        raw = self._settings.get(key, default)
        try:
            return max(1, int(raw))
        except (TypeError, ValueError):
            return default

    def backend(self, vendor: str) -> Backend:
        if vendor not in self._backends:
            self._backends[vendor] = make_backend(vendor, self._settings)
        return self._backends[vendor]

    def score_candidate(
        self, candidate: Candidate, query: str = "", *, respect_circuit_history: bool = True
    ) -> dict[str, float]:
        """Compute the adaptive decision score for one candidate slot."""
        intent = detect_intent(query) if query else "general"
        ema = None
        stats: dict[str, Any] = {"calls": 0, "ok": 0, "avg_quality": None}
        if self._store is not None:
            st = self._store.backend_state(candidate.effective_state_key)
            ema = st.latency_ema_ms
            if ema is None and candidate.effective_state_key != candidate.id:
                ema = self._store.backend_state(candidate.id).latency_ema_ms
            if respect_circuit_history or self._store.is_available(candidate.effective_state_key):
                stats = self._store.recent_backend_stats(candidate.effective_state_key)
                if stats["calls"] == 0 and candidate.effective_state_key != candidate.id:
                    stats = self._store.recent_backend_stats(candidate.id)
        return score_provider(
            candidate.id,
            intent=intent,
            latency_ema_ms=ema,
            recent_calls=int(stats["calls"]),
            recent_ok=int(stats["ok"]),
            avg_quality=stats["avg_quality"],
        )

    def candidates(
        self, capability: str = "search", query: str = "", *, respect_store: bool = True
    ) -> list[Candidate]:
        """Routable backend slots in tier/custom order, then decision score, then latency EMA."""
        order = tier_order(self._settings)
        qclass = classify_query(query) if query else "general"
        adaptive = bool(self._settings.get("adaptive_routing", True))
        out: list[Candidate] = []
        for vendor in self._vendors:
            try:
                backend = self.backend(vendor)
            except Exception:  # noqa: BLE001 - one broken adapter must not break routing
                continue
            spec = backend.spec
            if capability == "search" and not spec.search:
                continue
            if capability == "extract" and not spec.extract:
                continue
            plan = backend_plan(self._settings, vendor)
            slots_fn = getattr(backend, "slots", None)
            if callable(slots_fn):
                slots = list(slots_fn(plan))
                multi_slot = len(slots) > 1
                for slot in slots:
                    if not slot.available or slot.tier not in order:
                        continue
                    if is_slot_disabled(self._settings, vendor, slot.slot_id):
                        continue
                    state_key = slot.slot_id if multi_slot else vendor
                    if respect_store and self._store is not None:
                        if not self._store.is_available(state_key):
                            continue
                    out.append(
                        Candidate(
                            backend=backend,
                            tier=slot.tier,
                            plan=plan,
                            slot_id=slot.slot_id,
                            mode=slot.mode,
                            state_key=state_key,
                        )
                    )
            else:
                if backend.mode() == "unavailable":
                    continue
                if is_slot_disabled(self._settings, vendor, vendor):
                    continue
                tier = backend.tier(plan)
                if tier not in order:
                    continue
                if respect_store and self._store is not None and not self._store.is_available(vendor):
                    continue
                out.append(
                    Candidate(
                        backend=backend,
                        tier=tier,
                        plan=plan,
                        slot_id=vendor,
                        mode=backend.mode(),
                        state_key=vendor,
                    )
                )

        def auto_key(candidate: Candidate) -> tuple:
            ema = None
            if self._store is not None:
                ema = self._store.backend_state(candidate.effective_state_key).latency_ema_ms
                if ema is None and candidate.effective_state_key != candidate.id:
                    ema = self._store.backend_state(candidate.id).latency_ema_ms
            if adaptive:
                scored = self.score_candidate(
                    candidate, query, respect_circuit_history=respect_store
                )
                return (
                    order.index(candidate.tier),
                    -round(scored["score"], 6),
                    ema if ema is not None else float("inf"),
                    candidate.slot_id or candidate.id,
                )
            preferred = 0 if qclass in PREFERRED_FOR.get(candidate.id, ()) else 1
            return (
                order.index(candidate.tier),
                preferred,
                ema if ema is not None else float("inf"),
                candidate.slot_id or candidate.id,
            )

        routing_mode = str(self._settings.get("routing_mode") or "auto").strip().lower()
        custom_order = parse_routing_order(self._settings) if routing_mode == "custom" else []
        if custom_order:
            pos_map = {token: idx for idx, token in enumerate(custom_order)}

            def custom_key(candidate: Candidate) -> tuple:
                slot_pos = pos_map.get((candidate.slot_id or "").lower())
                if slot_pos is None:
                    slot_pos = pos_map.get(candidate.id.lower())
                if slot_pos is not None:
                    return (0, slot_pos, auto_key(candidate))
                return (1, 0, auto_key(candidate))

            return sorted(out, key=custom_key)

        return sorted(out, key=auto_key)

    def skip_reasons(self, capability: str = "search") -> list[str]:
        """Why each unroutable backend is out, for the total-budget error and the pane."""
        reasons: list[str] = []
        order = tier_order(self._settings)
        for vendor in self._vendors:
            try:
                backend = self.backend(vendor)
            except Exception as exc:  # noqa: BLE001
                reasons.append(f"{vendor}: adapter failed to load ({exc})")
                continue
            spec = backend.spec
            if (capability == "search" and not spec.search) or (
                capability == "extract" and not spec.extract
            ):
                reasons.append(f"{vendor}: no {capability} capability")
                continue
            missing = backend.missing_message()
            if missing:
                reasons.append(f"{vendor}: {missing}")
                continue
            tier = backend.tier(backend_plan(self._settings, vendor))
            if tier not in order:
                reasons.append(f"{vendor}: tier {tier!r} is disabled by tier_order")
                continue
            if self._store is not None:
                blocked = self._store.circuit_reason(vendor)
                if blocked:
                    reasons.append(f"{vendor}: {blocked}")
        return reasons

    # ── search ──────────────────────────────────────────────────────────────────

    def search(
        self,
        query: str,
        limit: int = 5,
        *,
        freshness: str | None = None,
    ) -> dict[str, Any]:
        """Run one query through the ladder of backends. Never raises."""
        if not isinstance(query, str) or not query.strip():
            return {"success": False, "error": "sluice-search: empty query"}
        safe_limit = coerce_limit(limit)
        qclass = classify_query(query)
        intent = detect_intent(query)
        try:
            fanout = max(1, min(3, int(self._settings.get("search_fanout") or 1)))
        except (TypeError, ValueError):
            fanout = 1
        reranker_mode = str(self._settings.get("reranker_mode") or "local").strip().lower()
        decision_provider = str(self._settings.get("decision_model_provider") or "off").strip().lower()
        mode_parts: list[str] = []
        if fanout != 1 or reranker_mode != "local":
            mode_parts.append(f"f{fanout}:{reranker_mode}")
        if decision_provider != "off":
            mode_parts.append(f"d:{decision_provider}")
        cache_mode = "|".join(mode_parts)

        namespace = NS_SEARCH_NEWS if qclass == "news" else NS_SEARCH_GENERAL
        ttl = self._int_setting(
            "search_ttl_news" if qclass == "news" else "search_ttl_general",
            300 if qclass == "news" else 1800,
        )
        key = search_cache_key(query, safe_limit, freshness or "", qclass, mode=cache_mode)
        base_key = search_cache_base_key(query, freshness or "", qclass, mode=cache_mode)

        if self._store is not None:
            hit = self._store.cache_get(namespace, key)
            hit_rows = (hit.get("rows") or []) if hit is not None else []
            if hit is None:
                base_hit = self._store.cache_get(namespace, base_key)
                if base_hit is not None and int(base_hit.get("limit") or 0) >= safe_limit:
                    hit = base_hit
                    hit_rows = list(base_hit.get("rows") or [])[:safe_limit]
            # A cached answer from a backend/slot that has since been disabled is stale policy.
            if hit is not None and not self._routable(hit.get("backend"), hit.get("slot")):
                hit = None
            if hit is not None:
                rows = []
                for row in hit_rows:
                    cached_row = dict(row)
                    cached_row.update(
                        backend=hit.get("backend"),
                        tier=hit.get("tier"),
                        cached=True,
                        fallback_used=False,
                        elapsed_ms=0,
                    )
                    if hit.get("slot"):
                        cached_row["slot"] = hit.get("slot")
                    rows.append(cached_row)
                return {"success": True, "data": {"web": rows}}

        try:
            # The full ladder, including candidates the breaker would hold back: the loop
            # needs to see them to count them, so a fallback answer is labelled as one.
            ordered = self.candidates("search", query, respect_store=False)
        except Exception as exc:  # noqa: BLE001 - routing never raises to the tool layer
            return {"success": False, "error": f"sluice-search: could not build the backend list ({exc})"}

        ordered, decision_meta = self._apply_decision_model(query, ordered)

        per_backend = self._int_setting("per_backend_budget_ms", PER_BACKEND_BUDGET_MS) / 1000.0
        total = self._int_setting("total_budget_ms", TOTAL_BUDGET_MS) / 1000.0
        started = self._clock()
        reasons: list[str] = []
        attempted = 0
        skipped = 0
        last_index = len(ordered) - 1
        start_idx = 0

        if fanout > 1 and ordered:
            batch: list[tuple[int, Candidate]] = []
            for idx, cand in enumerate(ordered):
                if self._store is not None:
                    blocked = self._store.circuit_reason(cand.effective_state_key)
                    if blocked:
                        reasons.append(f"{cand.slot_id or cand.id}: {blocked}")
                        skipped += 1
                        start_idx = idx + 1
                        continue
                batch.append((idx, cand))
                start_idx = idx + 1
                if len(batch) >= fanout:
                    break

            if len(batch) >= 2:
                remaining = total - (self._clock() - started)
                if remaining > 0:
                    def _run_one(cand: Candidate, win: float) -> tuple[Candidate, dict[str, Any], float]:
                        t0 = self._clock()
                        res = self._call_search(cand, query, safe_limit, freshness, win)
                        ms = round(max(0.0, self._clock() - t0) * 1000, 1)
                        return cand, res, ms

                    more_after = start_idx <= last_index
                    with ThreadPoolExecutor(max_workers=len(batch)) as pool:
                        futs = [
                            pool.submit(
                                _run_one,
                                cand,
                                attempt_window(
                                    getattr(cand.backend.spec, "budget_ms", 0),
                                    per_backend,
                                    remaining,
                                    more_candidates=more_after,
                                ),
                            )
                            for _idx, cand in batch
                        ]
                        outcomes = [f.result() for f in futs]

                    ok_batches: list[list[dict[str, Any]]] = []
                    lead_cand: Candidate | None = None
                    lead_ms = 0.0
                    for cand, res, ms in outcomes:
                        sk = cand.effective_state_key
                        lbl = cand.slot_id or cand.id
                        if res.get("ok"):
                            raw_rows = res.get("results") or []
                            if lead_cand is None:
                                lead_cand = cand
                                lead_ms = ms
                            stamped = self._stamp_rows(
                                raw_rows,
                                cand,
                                cached=False,
                                fallback_used=skipped > 0,
                                elapsed_ms=ms,
                            )
                            ok_batches.append(stamped)
                            if self._store is not None:
                                self._store.record_success(
                                    sk,
                                    latency_ms=ms,
                                    kind="search",
                                    cost_usd=float(res.get("cost_usd") or cand.backend.cost_per_call()),
                                    quality_score=measure_result_quality(raw_rows, safe_limit),
                                )
                        else:
                            attempted += 1
                            reasons.append(f"{lbl}: {res.get('error') or 'failed'}")
                            if self._store is not None:
                                self._store.record_failure(
                                    sk,
                                    error=str(res.get("error") or "search failed"),
                                    quota=bool(res.get("quota")),
                                    latency_ms=ms,
                                    kind="search",
                                )

                    if ok_batches and lead_cand is not None:
                        merged = fuse_results(ok_batches) if len(ok_batches) >= 2 else ok_batches[0]
                        rows = rerank_results(
                            query,
                            merged,
                            mode=reranker_mode,
                            settings=self._settings,
                            intent=intent,
                            limit=safe_limit,
                        )
                        for row in rows:
                            row.setdefault("backend", lead_cand.id)
                            row.setdefault("slot", lead_cand.slot_id or lead_cand.id)
                            row.setdefault("tier", lead_cand.tier)
                            row["cached"] = False
                            row["fallback_used"] = skipped > 0
                            row["elapsed_ms"] = lead_ms
                        self._stamp_decision_meta(rows, decision_meta, lead_cand.slot_id or lead_cand.id)
                        if self._store is not None:
                            cached_payload = {
                                "rows": [_strip_meta(row) for row in rows],
                                "limit": safe_limit,
                                "backend": lead_cand.id,
                                "slot": lead_cand.slot_id or lead_cand.id,
                                "tier": lead_cand.tier,
                            }
                            self._store.cache_put(namespace, key, cached_payload, ttl)
                            existing_base = self._store.cache_get(namespace, base_key)
                            if existing_base is None or safe_limit >= int(existing_base.get("limit") or 0):
                                self._store.cache_put(namespace, base_key, cached_payload, ttl)
                        return {"success": True, "data": {"web": rows}}
            else:
                start_idx = 0
                skipped = 0
                reasons.clear()

        for index in range(start_idx, len(ordered)):
            candidate = ordered[index]
            state_key = candidate.effective_state_key
            label = candidate.slot_id or candidate.id
            if self._store is not None:
                blocked = self._store.circuit_reason(state_key)
                if blocked:
                    reasons.append(f"{label}: {blocked}")
                    skipped += 1
                    continue
            remaining = total - (self._clock() - started)
            if remaining <= 0:
                reasons.append(f"{label}: total budget of {int(total * 1000)} ms exhausted")
                break
            # A backend whose transport is inherently slower than the global window asks for
            # its own (``spec.budget_ms``); that only ever widens this attempt, and only up to
            # what is left after reserving one default window for the candidates behind it.
            timeout = attempt_window(
                getattr(candidate.backend.spec, "budget_ms", 0),
                per_backend,
                remaining,
                more_candidates=index < last_index,
            )
            attempt_started = self._clock()
            result = self._call_search(candidate, query, safe_limit, freshness, timeout)
            elapsed_ms = round(max(0.0, self._clock() - attempt_started) * 1000, 1)

            if result.get("ok"):
                fallback_used = attempted > 0 or skipped > 0
                if fallback_used:
                    logger.warning(
                        "sluice-search: %s answered %r after %d candidate(s) could not: %s",
                        label,
                        query,
                        attempted + skipped,
                        "; ".join(reasons),
                    )
                raw_rows = result.get("results") or []
                rows = self._stamp_rows(
                    raw_rows,
                    candidate,
                    cached=False,
                    fallback_used=fallback_used,
                    elapsed_ms=elapsed_ms,
                )
                rows = rerank_results(
                    query,
                    rows,
                    mode=reranker_mode,
                    settings=self._settings,
                    intent=intent,
                    limit=safe_limit,
                )
                self._stamp_decision_meta(rows, decision_meta, label)
                if self._store is not None:
                    self._store.record_success(
                        state_key,
                        latency_ms=elapsed_ms,
                        kind="search",
                        cost_usd=float(result.get("cost_usd") or candidate.backend.cost_per_call()),
                        quality_score=measure_result_quality(raw_rows, safe_limit),
                    )
                    cached_payload = {
                        "rows": [_strip_meta(row) for row in rows],
                        "limit": safe_limit,
                        "backend": candidate.id,
                        "slot": label,
                        "tier": candidate.tier,
                    }
                    self._store.cache_put(namespace, key, cached_payload, ttl)
                    existing_base = self._store.cache_get(namespace, base_key)
                    if existing_base is None or safe_limit >= int(existing_base.get("limit") or 0):
                        self._store.cache_put(namespace, base_key, cached_payload, ttl)
                return {"success": True, "data": {"web": rows}}

            attempted += 1
            reasons.append(f"{label}: {result.get('error') or 'failed'}")
            if self._store is not None:
                self._store.record_failure(
                    state_key,
                    error=str(result.get("error") or "search failed"),
                    quota=bool(result.get("quota")),
                    latency_ms=elapsed_ms,
                    kind="search",
                )

        reported = {reason.partition(":")[0] for reason in reasons}
        reasons.extend(
            f"not routable — {reason}"
            for reason in self.skip_reasons("search")
            if reason.partition(":")[0] not in reported
        )
        detail = "; ".join(reasons) if reasons else "no backend is configured or routable"
        return {
            "success": False,
            "error": f"sluice-search: no backend answered for {query!r}. {detail}",
        }

    def _routable(self, vendor: str | None, slot_id: str | None = None) -> bool:
        """Whether *vendor* (or *slot_id*) could answer right now; used to validate cache."""
        if not vendor:
            return False
        try:
            backend = self.backend(vendor)
        except Exception:  # noqa: BLE001
            return False
        target_slot = slot_id or vendor
        if is_slot_disabled(self._settings, vendor, target_slot):
            return False
        slots_fn = getattr(backend, "slots", None)
        if callable(slots_fn):
            plan = backend_plan(self._settings, vendor)
            slots = list(slots_fn(plan))
            matched = [s for s in slots if s.slot_id == target_slot] if slot_id else [s for s in slots if s.available]
            if not matched or not any(s.available and s.tier in tier_order(self._settings) for s in matched):
                return False
            state_key = target_slot if (len(slots) > 1 and slot_id) else vendor
            return self._store is None or self._store.is_available(state_key)
        if backend.mode() == "unavailable":
            return False
        if backend.tier(backend_plan(self._settings, vendor)) not in tier_order(self._settings):
            return False
        return self._store is None or self._store.is_available(vendor)

    def _apply_decision_model(
        self, query: str, ordered: list[Candidate]
    ) -> tuple[list[Candidate], dict[str, Any] | None]:
        """Re-order the first multi-candidate runnable tier using an ML Decision Model.

        Tier boundaries are strictly preserved: a paid backend is never promoted above
        a free, keyless, or local one. Falls back silently to *ordered* on failure.
        """
        provider = str(self._settings.get("decision_model_provider") or "off").strip().lower()
        if provider == "off" or len(ordered) < 2:
            return ordered, None

        # Find the first tier that has >= 2 runnable (non-circuit-blocked) candidates.
        target_tier: str | None = None
        tier_indices: list[int] = []
        runnable_in_tier: list[Candidate] = []
        for idx, cand in enumerate(ordered):
            if self._store is not None and self._store.circuit_reason(cand.effective_state_key):
                continue
            if target_tier is None:
                target_tier = cand.tier
            if cand.tier == target_tier:
                tier_indices.append(idx)
                runnable_in_tier.append(cand)
            else:
                if len(runnable_in_tier) >= 2:
                    break
                target_tier = cand.tier
                tier_indices = [idx]
                runnable_in_tier = [cand]

        if len(runnable_in_tier) < 2:
            return ordered, None

        criteria_map = {
            (c.slot_id or c.id): PROVIDER_CRITERIA.get(c.id, f"{c.id} web search provider")
            for c in runnable_in_tier
        }
        probs = decide_provider_probabilities(
            query,
            criteria_map,
            provider=provider,
            settings=self._settings,
            timeout=1.5,
        )
        if not probs:
            return ordered, None

        ranked_tier = sorted(
            runnable_in_tier,
            key=lambda c: -(
                0.60 * probs.get(c.slot_id or c.id, 0.0)
                + 0.40 * self.score_candidate(c, query)["score"]
            ),
        )
        updated = list(ordered)
        for pos, cand in zip(tier_indices, ranked_tier):
            updated[pos] = cand
        return updated, {"provider": provider, "probs": probs}

    @staticmethod
    def _stamp_decision_meta(
        rows: list[dict[str, Any]],
        decision_meta: Mapping[str, Any] | None,
        winning_slot: str,
    ) -> None:
        for row in rows:
            if decision_meta:
                row["decision_model"] = decision_meta["provider"]
                probs = decision_meta.get("probs") or {}
                if winning_slot in probs:
                    row["decision_prob"] = round(float(probs[winning_slot]), 4)
            else:
                reranker = str(row.get("reranker") or "")
                if reranker.startswith("decision:"):
                    row.setdefault("decision_model", reranker.split(":", 1)[1])

    def _call_search(
        self,
        candidate: Candidate,
        query: str,
        limit: int,
        freshness: str | None,
        timeout: float,
    ) -> dict[str, Any]:
        extra_kwargs: dict[str, Any] = {}
        if isinstance(candidate.backend, Backend) and candidate.mode:
            extra_kwargs["mode"] = candidate.mode
            if candidate.id == "searxng":
                extra_kwargs["store"] = self._store
        try:
            result = candidate.backend.search(
                query, limit, freshness=freshness, timeout=timeout, **extra_kwargs
            )
        except NotImplementedError:
            return {"ok": False, "error": f"{candidate.id} has no search adapter"}
        except Exception as exc:  # noqa: BLE001 - adapter contract guard
            return {"ok": False, "error": f"{candidate.id} raised: {exc}"}
        if not isinstance(result, dict):
            return {"ok": False, "error": f"{candidate.id} returned {type(result).__name__}"}
        return result

    def _stamp_rows(
        self,
        rows: Sequence[Mapping[str, Any]],
        candidate: Candidate,
        *,
        cached: bool,
        fallback_used: bool,
        elapsed_ms: float,
    ) -> list[dict[str, Any]]:
        stamped: list[dict[str, Any]] = []
        for index, row in enumerate(rows):
            stamped.append(
                {
                    **dict(row),
                    "position": row.get("position") or index + 1,
                    "backend": candidate.id,
                    "slot": candidate.slot_id or candidate.id,
                    "tier": candidate.tier,
                    "cached": cached,
                    "fallback_used": fallback_used,
                    "elapsed_ms": elapsed_ms,
                }
            )
        return stamped

    # ── extract ─────────────────────────────────────────────────────────────────

    _VENDOR_FALLBACK_ELIGIBLE_CLASSES: frozenset[str] = frozenset({"js_required", "error"})
    _HANDOFF_CLASSES: frozenset[str] = frozenset({"auth_required", "payment_required", "challenge"})

    def extract(self, urls: Sequence[str], **kwargs: Any) -> list[dict[str, Any]]:
        """Per-URL extraction through the local ladder, cached and isolated per URL.

        When ``vendor_extract_fallback`` is explicitly enabled and local extraction fails
        with ``js_required`` or ``error`` (never on policy/auth/paywall/forbidden/
        challenge/rate-limit stops), falls back to enabled extract candidates in routing
        order.
        """
        fmt = str(kwargs.get("format") or "")
        items: list[dict[str, Any]] = []
        for url in [str(item) for item in urls]:
            items.append(self._extract_one(url, fmt))
        return items

    def _vendor_extract_fallback(
        self, url: str, local_item: Mapping[str, Any]
    ) -> dict[str, Any] | None:
        if not bool(self._settings.get("vendor_extract_fallback", False)):
            return None
        if local_item.get("blocked_by_policy"):
            return None
        if local_item.get("block_class") not in self._VENDOR_FALLBACK_ELIGIBLE_CLASSES:
            return None

        for candidate in self.candidates("extract"):
            state_key = candidate.effective_state_key
            attempt_started = self._clock()
            try:
                try:
                    results = candidate.backend.extract([url], mode=candidate.mode)
                except TypeError:
                    results = candidate.backend.extract([url])
            except NotImplementedError:
                continue
            except Exception as exc:  # noqa: BLE001 - adapter contract guard
                attempt_ms = round(max(0.0, self._clock() - attempt_started) * 1000, 1)
                if self._store is not None:
                    self._store.record_failure(
                        state_key,
                        error=f"{candidate.id} raised: {exc}",
                        latency_ms=attempt_ms,
                        kind="extract",
                    )
                continue

            attempt_ms = round(max(0.0, self._clock() - attempt_started) * 1000, 1)
            res = results[0] if isinstance(results, list) and results else None
            if not isinstance(res, Mapping) or res.get("error") or not str(res.get("content") or "").strip():
                err_msg = (
                    str(res.get("error"))
                    if isinstance(res, Mapping) and res.get("error")
                    else f"{candidate.id} returned no extract content"
                )
                if self._store is not None:
                    self._store.record_failure(
                        state_key,
                        error=err_msg,
                        quota=bool(isinstance(res, Mapping) and res.get("quota")),
                        latency_ms=attempt_ms,
                        kind="extract",
                    )
                continue

            if self._store is not None:
                self._store.record_success(
                    state_key,
                    latency_ms=attempt_ms,
                    kind="extract",
                    cost_usd=float(res.get("cost_usd") or candidate.backend.cost_per_call()),
                )

            body = str(res.get("content") or "").strip()
            stage_name = f"vendor:{candidate.id}"
            header = f"[sluice: stage={stage_name} status=ok]"
            return {
                "url": str(res.get("url") or url),
                "title": str(res.get("title") or ""),
                "content": f"{header}\n\n{body}",
                "raw_content": body,
                "block_class": "ok",
                "stage": stage_name,
                "stages": [
                    *(local_item.get("stages") or []),
                    {
                        "stage": stage_name,
                        "block_class": "ok",
                        "ms": attempt_ms,
                        "skipped": False,
                        "reason": "",
                        "signals": [],
                    },
                ],
                "blocked_by_policy": False,
                "status": 200,
                "backend": candidate.id,
                "slot": candidate.slot_id or candidate.id,
                "tier": candidate.tier,
                "cached": False,
                "fallback_used": True,
            }
        return None

    def _extract_one(self, url: str, fmt: str) -> dict[str, Any]:
        key = extract_cache_key(url, fmt)
        if self._store is not None:
            for namespace in (NS_EXTRACT, NS_EXTRACT_NEGATIVE):
                hit = self._store.cache_get(namespace, key)
                if hit is not None and isinstance(hit.get("item"), dict):
                    cached = dict(hit["item"])
                    cached.update(cached=True, fallback_used=False, elapsed_ms=0)
                    return cached

        started = self._clock()
        try:
            from .ladder import fetch as ladder_fetch

            item = ladder_fetch(url, store=self._store, settings=self._settings)
        except Exception as exc:  # noqa: BLE001 - one URL never fails the batch
            item = {
                "url": url,
                "title": "",
                "content": "",
                "error": f"sluice-search: extract failed: {exc}",
                "block_class": "error",
                "stage": "router",
                "stages": [],
                "blocked_by_policy": False,
            }
        fallback_item = None
        if bool(item.get("error")) or item.get("block_class") != "ok":
            fallback_item = self._vendor_extract_fallback(url, item)
        elapsed_ms = round(max(0.0, self._clock() - started) * 1000, 1)
        if fallback_item is not None:
            item = {**fallback_item, "elapsed_ms": elapsed_ms}
        else:
            item = {
                **item,
                "backend": "ladder",
                "tier": "local",
                "cached": False,
                "fallback_used": False,
                "elapsed_ms": elapsed_ms,
            }
        if (
            item.get("block_class") in self._HANDOFF_CLASSES
            and self._store is not None
            and bool(self._settings.get("handoffs_enabled", True))
        ):
            from urllib.parse import urlparse

            domain = urlparse(url).netloc.lower() or url
            handoff = self._store.create_handoff(
                url,
                domain,
                str(item["block_class"]),
                str(item.get("error") or ""),
            )
            item["handoff_id"] = handoff["id"]
            note = " — handoff queued in Sluice (WAIT): complete in your browser and click Continue"
            item["error"] = f"{item.get('error') or item['block_class']}{note}"
            if item.get("content", "").startswith("[sluice:"):
                item["content"] = f"{item['content']}\n\n{item['error']}"
        if self._store is not None:
            failed = bool(item.get("error"))
            namespace = NS_EXTRACT_NEGATIVE if failed else NS_EXTRACT
            if failed:
                hard_failure = (
                    item.get("block_class")
                    in ("forbidden", "auth_required", "payment_required", "policy_blocked")
                    or item.get("status") in (401, 402, 403, 404, 410)
                )
                ttl = (
                    self._int_setting("negative_ttl_hard", 300)
                    if hard_failure
                    else self._int_setting("negative_ttl", 60)
                )
            else:
                ttl = self._int_setting("extract_ttl", 3600)
            self._store.cache_put(
                namespace, key, {"item": _strip_meta(item)}, ttl
            )
        return item


def _strip_meta(row: Mapping[str, Any]) -> dict[str, Any]:
    """Row/item as cached: everything except the per-request metadata keys."""
    return {key: value for key, value in row.items() if key not in ("cached", "elapsed_ms", "fallback_used")}
