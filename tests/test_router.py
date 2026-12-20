"""T3 router and provider tests: tier order, budgets, fallback, cache, availability.

Backends here are doubles, not vendors: the point is the routing policy, and a double can
be made slow, failing or quota-blocked on demand. The vendor payloads themselves are covered
in ``tests/test_backends.py``.
"""

from __future__ import annotations

import logging
import time
from pathlib import Path

import pytest

from sluice.backends import BackendSpec
from sluice.config import DEFAULTS
from sluice.provider import SECRET_ENVS, SluiceWebSearchProvider
from sluice.router import (
    PER_BACKEND_BUDGET_MS,
    TOTAL_BUDGET_MS,
    Candidate,
    Router,
    classify_query,
    extract_cache_key,
    search_cache_key,
)
from sluice.store import (
    NS_EXTRACT,
    NS_EXTRACT_NEGATIVE,
    NS_SEARCH_GENERAL,
    Store,
    open_store,
)


class FakeClock:
    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


class FakeBackend:
    """Duck-typed backend: only what the router reads."""

    def __init__(
        self,
        vendor: str,
        tier: str,
        *,
        ok: bool = True,
        error: str = "boom",
        quota: bool = False,
        delay: float = 0.0,
        missing: str = "",
        clock: FakeClock | None = None,
        cost: float = 0.0,
        results: list[dict] | None = None,
    ) -> None:
        self.spec = BackendSpec(
            id=vendor, label=vendor.title(), tiers=(tier,), search=True, extract=True
        )
        self._tier = tier
        self._ok = ok
        self._error = error
        self._quota = quota
        self._delay = delay
        self._missing = missing
        self._clock = clock
        self._cost = cost
        self._results = results
        self.calls: list[dict] = []

    def missing_message(self) -> str:
        return self._missing

    def mode(self) -> str:
        return "unavailable" if self._missing else ("local" if self._tier == "local" else "keyed")

    def tier(self, plan: str = "paid") -> str:
        return self._tier

    def cost_per_call(self) -> float:
        return self._cost

    def search(self, query: str, limit: int = 5, **kwargs):
        self.calls.append({"query": query, "limit": limit, **kwargs})
        if self._clock is not None:
            self._clock.advance(self._delay)
        if self._ok:
            rows = self._results
            if rows is None:
                rows = [
                    {"url": f"https://{self.spec.id}/1", "title": self.spec.id, "description": "d", "position": 1}
                ]
            return {"ok": True, "results": rows}
        return {"ok": False, "error": self._error, "quota": self._quota}


def settings(**overrides) -> dict:
    base = dict(DEFAULTS)
    base.update(overrides)
    return base


@pytest.fixture()
def store(tmp_path):
    s = Store(tmp_path / "sluice.db")
    try:
        yield s
    finally:
        s.close()


def router_with(*backends: FakeBackend, store=None, clock=None, **overrides) -> Router:
    return Router(
        store=store,
        settings=settings(**overrides),
        backends={backend.spec.id: backend for backend in backends},
        clock=clock or FakeClock(),
    )


# ── tier order and candidate selection ───────────────────────────────────────────


def test_quality_routing_respects_tiers_intent_and_custom_order(store, monkeypatch):
    vendors = [FakeBackend(name, 'paid') for name in ('brave', 'deepseek', 'parallel')]
    vendors.append(FakeBackend('keenable', 'keyless'))
    # Seed empirical learning so parallel outranks deepseek without hardcoded priors.
    for _ in range(10):
        store.record_provider_outcome('parallel', 'general', relevance=0.92, authority=0.90,
                                      completeness=0.90, top_k_contrib=0.80, ok=True)
        store.record_provider_outcome('brave', 'general', relevance=0.90, authority=0.88,
                                      completeness=0.88, top_k_contrib=0.75, ok=True)
        store.record_provider_outcome('deepseek', 'general', relevance=0.20, authority=0.25,
                                      completeness=0.25, top_k_contrib=0.10, ok=True)
    router = router_with(*vendors, store=store, search_fanout=3, quality_routing=True)
    result = router.search('capital of Mongolia')
    assert result['success']
    # Keyless tier stays first, followed by empirically stronger paid providers.
    assert [v.spec.id for v in vendors if v.calls] == ['brave', 'parallel', 'keenable']
    assert store.retrieval_stats('brave', 'general')['calls'] == 1
    assert store.retrieval_stats('brave', 'news')['calls'] == 0
    # Fan-out learning records pairwise complementarity.
    ps = store.pair_stats('brave', 'parallel', 'general')
    assert ps['co_runs'] >= 1
    monkeypatch.setattr(router, '_extract_one', lambda u, fmt: dict(block_class='ok', content='word '*80))
    router.extract(['https://brave/1'])
    assert store.retrieval_stats('brave', 'general')['readable'] == 1
    custom = router_with(*vendors, routing_mode='custom', routing_order='deepseek,parallel',
                         decision_model_provider='gemini')
    monkeypatch.setattr('sluice.router.decide_provider_probabilities', lambda *a, **kw: pytest.fail('custom order'))
    assert custom.search('custom')['data']['web'][0]['backend'] == 'deepseek'


def test_probe_only_on_success_and_separate_cache(store, monkeypatch):
    provider = FakeBackend('brave', 'paid', results=[{'url':'https://a'}, {'url':'https://b'}])
    original = provider.search
    def limited(query, limit, **kwargs):
        result = original(query, limit, **kwargs)
        result['results'] = result['results'][:limit]
        return result
    monkeypatch.setattr(provider, 'search', limited)
    router = router_with(provider, store=store, reranker_mode='gemini_choice', extraction_probe=False)
    def ranked(query, pool, **kwargs):
        return [dict(row, reranker='gemini_choice') for row in pool[:kwargs['limit']]]
    monkeypatch.setattr('sluice.router.rerank_results', ranked)
    monkeypatch.setattr('sluice.quality._probe', lambda u, deadline: 'blocked' if u.endswith('a') else 'readable')
    assert router.search('probe', 1)['data']['web'][0]['url'] == 'https://a'
    router._settings['extraction_probe'] = True
    hits = router.search('probe', 1)['data']['web']
    assert len(hits) == 1 and hits[0]['url'] == 'https://b' and not hits[0]['cached']
    assert router.search('probe', 1)['data']['web'][0]['cached']


def test_a_free_backend_beats_a_paid_one():
    free = FakeBackend("freeone", "free")
    paid = FakeBackend("paidone", "paid")
    router = router_with(paid, free)
    assert [c.id for c in router.candidates("search")] == ["freeone", "paidone"]
    result = router.search("anything")
    assert result["success"] is True
    assert result["data"]["web"][0]["backend"] == "freeone"
    assert paid.calls == []


def test_local_backend_is_tried_first():
    local = FakeBackend("searxng", "local")
    keyless = FakeBackend("ddgs", "keyless")
    router = router_with(keyless, local)
    assert [c.id for c in router.candidates("search")] == ["searxng", "ddgs"]


def test_tier_order_setting_is_honoured():
    paid = FakeBackend("paidone", "paid")
    free = FakeBackend("freeone", "free")
    router = router_with(paid, free, tier_order="paid,free")
    assert [c.id for c in router.candidates("search")] == ["paidone", "freeone"]


def test_query_classification_prefers_a_matching_vendor_inside_the_tier():
    news = FakeBackend("brave", "free")
    docs = FakeBackend("exa", "free")
    # Static non-adaptive preferred-for table still breaks ties when adaptive routing is off.
    router = router_with(news, docs, adaptive_routing=False)
    assert [c.id for c in router.candidates("search", "latest news on the election")] == [
        "brave",
        "exa",
    ]
    assert [c.id for c in router.candidates("search", "api reference for httpx")] == [
        "exa",
        "brave",
    ]


def test_query_classification_never_promotes_paid_above_free():
    paid_news = FakeBackend("brave", "paid")
    free_general = FakeBackend("ddgs", "free")
    router = router_with(paid_news, free_general)
    order = [c.id for c in router.candidates("search", "breaking news")]
    assert order == ["ddgs", "brave"]


def test_latency_ema_orders_inside_a_tier(store):
    fast = FakeBackend("fast", "free")
    slow = FakeBackend("slow", "free")
    store.record_success("slow", latency_ms=900, now=0)
    store.record_success("fast", latency_ms=50, now=0)
    router = router_with(slow, fast, store=store)
    assert [c.id for c in router.candidates("search")] == ["fast", "slow"]


def test_missing_key_is_skipped_and_explained():
    ready = FakeBackend("ready", "free")
    unconfigured = FakeBackend("unconfigured", "paid", missing="X_API_KEY is not set.")
    router = router_with(ready, unconfigured)
    assert [c.id for c in router.candidates("search")] == ["ready"]
    reasons = router.skip_reasons("search")
    assert any("unconfigured" in reason and "X_API_KEY" in reason for reason in reasons)


def test_capability_filter_uses_the_spec_flags():
    """FakeBackend advertises both capabilities, so this checks the real registry filter."""
    real = Router(store=None, settings=settings())
    assert all(c.backend.spec.extract for c in real.candidates("extract"))
    assert all(c.backend.spec.search for c in real.candidates("search"))
    assert "brave" not in [c.id for c in real.candidates("extract")]
    assert "searxng" not in [c.id for c in real.candidates("extract")]


def test_open_circuit_is_skipped(store):
    healthy = FakeBackend("healthy", "free")
    blocked = FakeBackend("blocked", "free")
    store.record_failure("blocked", error="quota", quota=True, now=time.time())
    router = router_with(healthy, blocked, store=store)
    assert [c.id for c in router.candidates("search")] == ["healthy"]
    assert any("blocked" in reason and "quota" in reason for reason in router.skip_reasons("search"))


# ── fallback and metadata ────────────────────────────────────────────────────────


def test_a_failed_backend_falls_through_and_marks_fallback_used():
    failing = FakeBackend("a_failing", "free", ok=False, error="HTTP 500")
    backup = FakeBackend("z_backup", "free")
    router = router_with(failing, backup)
    result = router.search("q", limit=3)
    assert result["success"] is True
    row = result["data"]["web"][0]
    assert row["backend"] == "z_backup"
    assert row["tier"] == "free"
    assert row["fallback_used"] is True
    assert row["cached"] is False
    assert isinstance(row["elapsed_ms"], float)
    assert failing.calls and backup.calls


def test_a_quota_failure_falls_through_and_opens_the_circuit_for_an_hour(store):
    quota = FakeBackend("a_quota", "free", ok=False, error="quota is exhausted", quota=True)
    backup = FakeBackend("z_backup", "free")
    router = router_with(quota, backup, store=store)
    result = router.search("q")
    assert result["success"] is True
    assert result["data"]["web"][0]["backend"] == "z_backup"
    assert len(quota.calls) == 1
    state = store.backend_state("a_quota")
    assert state.quota_exhausted_until > state.last_error_at


def test_a_circuit_skipped_primary_still_marks_the_answer_as_a_fallback(store, caplog):
    """F1 residual: a primary held back by its breaker is still a fallback answer.

    The breaker removes the backend from the candidate list before the loop, so the old
    ``attempted > 0`` test never saw it: the answer from the backup looked like a first
    choice in the row metadata, and nothing was logged.
    """
    primary = FakeBackend("a_primary", "free")
    backup = FakeBackend("z_backup", "free")
    for _ in range(3):
        store.record_failure("a_primary", error="HTTP 503", now=time.time())
    assert store.circuit_reason("a_primary")
    router = router_with(primary, backup, store=store)
    assert [c.id for c in router.candidates("search")] == ["z_backup"]

    with caplog.at_level(logging.WARNING, logger="sluice.router"):
        result = router.search("q")

    assert result["success"] is True
    row = result["data"]["web"][0]
    assert row["backend"] == "z_backup"
    assert row["fallback_used"] is True
    assert primary.calls == []
    warnings = [record for record in caplog.records if record.levelno >= logging.WARNING]
    assert any("a_primary" in record.getMessage() for record in warnings)


def test_adapter_exception_is_a_failure_not_a_crash():
    class Exploding(FakeBackend):
        def search(self, query, limit=5, **kwargs):
            raise RuntimeError("kaboom")

    router = router_with(Exploding("boom", "free"), FakeBackend("ok", "free"))
    result = router.search("q")
    assert result["success"] is True
    assert result["data"]["web"][0]["backend"] == "ok"


def test_every_row_carries_the_five_metadata_keys():
    router = router_with(FakeBackend("only", "free"))
    row = router.search("q")["data"]["web"][0]
    for key in ("backend", "tier", "cached", "fallback_used", "elapsed_ms"):
        assert key in row


# ── budgets ─────────────────────────────────────────────────────────────────────


def test_per_backend_budget_is_passed_to_the_adapter():
    backend = FakeBackend("only", "free")
    router_with(backend).search("q")
    assert backend.calls[0]["timeout"] == pytest.approx(PER_BACKEND_BUDGET_MS / 1000.0)


def test_a_backend_that_declares_its_own_window_gets_it():
    """F1: a slow local transport is not killed by the global 2.5 s window."""
    backend = FakeBackend("slowlocal", "keyless")
    backend.spec = BackendSpec(
        id="slowlocal", label="slowlocal", tiers=("keyless",), search=True, extract=False,
        budget_ms=6000,
    )
    router_with(backend).search("q")
    assert backend.calls[0]["timeout"] == pytest.approx(6.0)


def test_a_declared_window_never_exceeds_the_total_budget():
    backend = FakeBackend("slowlocal", "keyless")
    backend.spec = BackendSpec(
        id="slowlocal", label="slowlocal", tiers=("keyless",), search=True, extract=False,
        budget_ms=60_000,
    )
    router_with(backend, total_budget_ms=3000).search("q")
    assert backend.calls[0]["timeout"] == pytest.approx(3.0)


class GreedyBackend(FakeBackend):
    """Consumes exactly the window the router handed it, then fails.

    This is what ``ddgs`` did on a miss: the child ran until the router's timeout and then
    reported no results, so the attempt cost the whole window it was given.
    """

    def search(self, query, limit=5, **kwargs):
        self.calls.append({"query": query, "limit": limit, **kwargs})
        if self._clock is not None:
            self._clock.advance(float(kwargs.get("timeout") or 0.0))
        return {"ok": False, "error": f"{self.spec.id} failed: No results found."}


def test_a_backend_that_eats_its_whole_window_cannot_starve_the_next():
    """F1 residual: ddgs declares 8000 ms inside an 8000 ms total, so one miss ended the ladder.

    A widened window is only allowed to use what is left *after* reserving one default window
    for the candidates behind it; the next candidate must still be attemptable and answer.
    """
    clock = FakeClock()
    greedy = GreedyBackend("ddgs", "keyless", clock=clock)
    greedy.spec = BackendSpec(
        id="ddgs", label="ddgs", tiers=("keyless",), search=True, extract=False, budget_ms=8000
    )
    fresh = FakeBackend("keenable", "keyless", clock=clock)
    # Pin the greedy backend first regardless of changing adaptive priors.
    router = router_with(greedy, fresh, clock=clock, routing_mode="custom", routing_order="ddgs,keenable")

    result = router.search("postgres vacuum full z3")

    assert result["success"] is True
    row = result["data"]["web"][0]
    assert row["backend"] == "keenable"
    assert row["fallback_used"] is True
    # Still wider than the default window (F1 must not regress) and shorter than the total.
    assert PER_BACKEND_BUDGET_MS / 1000.0 < greedy.calls[0]["timeout"] < TOTAL_BUDGET_MS / 1000.0
    assert fresh.calls[0]["timeout"] == pytest.approx(PER_BACKEND_BUDGET_MS / 1000.0)


def test_ddgs_asks_for_a_window_wider_than_the_global_default():
    """The real ddgs adapter is a local multi-engine scrape, so it asks for more than 2.5 s."""
    from sluice.backends.ddgs import SPEC

    assert SPEC.budget_ms > PER_BACKEND_BUDGET_MS


def test_total_budget_expiry_returns_each_backends_reason():
    clock = FakeClock()
    slow = [
        FakeBackend(f"slow{index}", "free", ok=False, error=f"timeout {index}", delay=5.0, clock=clock)
        for index in range(4)
    ]
    router = router_with(*slow, clock=clock)
    result = router.search("q")
    assert result["success"] is False
    assert "no backend answered" in result["error"]
    assert "slow0: timeout 0" in result["error"]
    assert "total budget" in result["error"]


def test_an_empty_query_is_rejected_without_calling_anything():
    backend = FakeBackend("only", "free")
    result = router_with(backend).search("   ")
    assert result["success"] is False
    assert backend.calls == []


def test_a_malformed_limit_never_raises_and_falls_back_to_the_default():
    """PLAN.md:64-72 / router.search's "Never raises": a bad limit is a request, not a crash.

    The tool layer hands whatever the caller wrote straight through, so ``limit`` can be a
    string, ``None`` or a container. None of those may escape as a ValueError/TypeError.
    """
    backend = FakeBackend("only", "free")
    router = router_with(backend)
    for bad in ("not-a-number", None, {"five": 5}, [5]):
        result = router.search("zstd", limit=bad)  # type: ignore[arg-type]
        assert result["success"] is True, bad
    assert [call["limit"] for call in backend.calls] == [5, 5, 5, 5]



# ── cache ────────────────────────────────────────────────────────────────────────


def test_a_cache_hit_returns_cached_true_and_skips_the_backend(store):
    backend = FakeBackend("only", "free")
    router = router_with(backend, store=store)
    first = router.search("zstd compression", limit=4)
    assert first["data"]["web"][0]["cached"] is False
    second = router.search("zstd compression", limit=4)
    assert second["data"]["web"][0]["cached"] is True
    assert second["data"]["web"][0]["backend"] == "only"
    assert len(backend.calls) == 1


def test_news_queries_use_the_shorter_ttl_namespace(store):
    backend = FakeBackend("only", "free")
    router = router_with(backend, store=store)
    router.search("breaking news today")
    assert store.cache_count(NS_SEARCH_GENERAL) == 0
    from sluice.store import NS_SEARCH_NEWS

    assert store.cache_count(NS_SEARCH_NEWS) >= 1


def test_cache_key_normalizes_case_and_whitespace():
    assert search_cache_key("  Zstd   vs gzip ", 5) == search_cache_key("zstd vs gzip", 5)
    assert extract_cache_key("https://a", "markdown") != extract_cache_key("https://a", "text")


def test_extract_is_cached_and_a_failure_uses_the_negative_namespace(store, monkeypatch):
    calls = []

    def fake_fetch(url, **kwargs):
        calls.append(url)
        if url.endswith("bad"):
            return {"url": url, "title": "", "content": "", "error": "blocked",
                    "block_class": "forbidden", "stage": "http", "stages": [], "blocked_by_policy": False}
        return {"url": url, "title": "T", "content": "[sluice: stage=http status=ok]\n\nbody",
                "raw_content": "body", "block_class": "ok", "stage": "http", "stages": [],
                "blocked_by_policy": False}

    monkeypatch.setattr("sluice.ladder.fetch", fake_fetch)
    router = router_with(store=store)
    first = router.extract(["https://a/good", "https://a/bad"])
    assert first[0]["backend"] == "ladder" and first[0]["tier"] == "local"
    assert first[0]["cached"] is False and first[1]["error"] == "blocked"
    assert store.cache_count(NS_EXTRACT) == 1
    assert store.cache_count(NS_EXTRACT_NEGATIVE) == 1

    second = router.extract(["https://a/good", "https://a/bad"])
    assert second[0]["cached"] is True
    assert second[1]["cached"] is True
    assert len(calls) == 2  # the second batch was served from cache


# ── query classifier ────────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    "query,expected",
    [
        ("latest news on the election", "news"),
        ("breaking headlines today", "news"),
        ("how to install httpx", "docs"),
        ("api reference for the client", "docs"),
        ("capital of France", "general"),
        ("zstd vs gzip throughput", "general"),
    ],
)
def test_classify_query(query, expected):
    assert classify_query(query) == expected


# ── provider availability ───────────────────────────────────────────────────────


def _provider(settings_dict) -> SluiceWebSearchProvider:
    """A provider with an in-memory router: never the real plugin data dir or network."""
    provider = SluiceWebSearchProvider()
    provider._settings = dict(settings_dict)
    provider._router = Router(store=None, settings=provider._settings)
    return provider


def test_with_no_keys_and_keyless_disabled_both_are_false():
    provider = _provider({**DEFAULTS, "keyless_enabled": False, **{env: "" for env in SECRET_ENVS}})
    assert provider.is_available() is False
    assert provider.is_keyless_available() is False


def test_a_keyed_backend_makes_the_provider_available():
    base = {**DEFAULTS, **{env: "" for env in SECRET_ENVS}}
    base["EXA_API_KEY"] = "k"
    provider = _provider(base)
    assert provider.is_available() is True
    assert provider.is_keyless_available() is True


def test_keyless_alone_never_makes_is_available_true():
    provider = _provider({**DEFAULTS, "keyless_enabled": True, **{env: "" for env in SECRET_ENVS}})
    assert provider.is_available() is False
    assert provider.is_keyless_available() is True


def test_a_configured_searxng_makes_the_provider_available():
    provider = _provider(
        {**DEFAULTS, "searxng_url": "http://localhost:8080", **{env: "" for env in SECRET_ENVS}}
    )
    assert provider.is_available() is True


def test_provider_search_never_raises_when_the_router_explodes(monkeypatch):
    provider = SluiceWebSearchProvider()
    provider._settings = {**DEFAULTS, **{env: "" for env in SECRET_ENVS}}

    class Broken:
        def search(self, query, limit=5):
            raise RuntimeError("no database")

        def extract(self, urls, **kwargs):
            raise RuntimeError("no database")

    monkeypatch.setattr(provider, "router", lambda: Broken())
    result = provider.search("q")
    assert result["success"] is False and "no database" in result["error"]
    items = provider.extract(["https://a", "https://b"])
    assert [item["url"] for item in items] == ["https://a", "https://b"]
    assert all(item["error"] for item in items)


def test_provider_surfaces_a_clean_failure_when_nothing_is_routable(monkeypatch):
    provider = SluiceWebSearchProvider()
    provider._settings = {**DEFAULTS, "keyless_enabled": False, **{env: "" for env in SECRET_ENVS}}
    result = provider.search("q")
    assert result["success"] is False
    assert "no backend answered" in result["error"]


# ── malformed input: a request, never a crash ───────────────────────────────────


@pytest.mark.parametrize("query", [None, 123, ["q"], "", "   \t\n  "])
def test_an_invalid_query_is_rejected_without_calling_a_backend(query):
    backend = FakeBackend("only", "free")
    result = router_with(backend).search(query)  # type: ignore[arg-type]
    assert result == {"success": False, "error": "sluice-search: empty query"}
    assert backend.calls == []


def test_a_limit_below_one_is_clamped_to_one():
    backend = FakeBackend("only", "free")
    result = router_with(backend).search("zstd", limit=-5)
    assert result["success"] is True
    assert backend.calls[0]["limit"] == 1


def test_a_search_with_zero_matches_is_a_success_and_is_cached(store):
    """An empty answer is still an answer: cache it so a dead query is not re-run."""
    backend = FakeBackend("only", "free", results=[])
    router = router_with(backend, store=store)
    assert store.cache_count() == 0

    first = router.search("a query with no matches")
    assert first == {"success": True, "data": {"web": []}}
    assert store.cache_count() >= 1

    second = router.search("a query with no matches")
    assert second == {"success": True, "data": {"web": []}}
    assert len(backend.calls) == 1


def test_dual_slots_fall_over_from_keyless_to_keyed_with_independent_circuits(store):
    from sluice.backends import Backend, BackendSlot, BackendSpec

    class DualBackend(Backend):
        spec = BackendSpec(
            id="exa", label="Exa", tiers=("keyless", "free", "paid"),
            search=True, extract=False, secret_env="EXA_API_KEY",
        )
        capabilities = ("search",)

        def __init__(self, settings):
            super().__init__(settings)
            self.modes_called = []

        def slots(self, plan="paid"):
            return [
                BackendSlot("exa:keyless", "exa", "keyless", "keyless", True),
                BackendSlot("exa:keyed", "exa", "keyed", "free" if plan == "free" else "paid", True),
            ]

        def search(self, query, limit=5, *, mode=None, **kwargs):
            self.modes_called.append(mode)
            if mode == "keyless":
                return {"ok": False, "error": "rate limited", "quota": True}
            return {"ok": True, "results": [{"url": "https://exa.ai/1", "title": "Exa", "description": "ok", "position": 1}]}

    dual = DualBackend(settings(EXA_API_KEY="k"))
    router = Router(store=store, settings=settings(EXA_API_KEY="k"), backends={"exa": dual})
    res = router.search("docs")
    assert res["success"] is True
    assert dual.modes_called == ["keyless", "keyed"]
    assert res["data"]["web"][0]["slot"] == "exa:keyed"
    assert res["data"]["web"][0]["tier"] == "free"
    assert store.is_available("exa:keyless") is False
    assert store.is_available("exa:keyed") is True


def test_custom_routing_order_and_disabled_providers(store):
    paid = FakeBackend("paidone", "paid")
    free = FakeBackend("freeone", "free")
    skip = FakeBackend("skipme", "local")
    router = router_with(
        paid,
        free,
        skip,
        store=store,
        routing_mode="custom",
        routing_order="paidone,freeone",
        disabled_providers="skipme",
    )
    assert [c.id for c in router.candidates("search")] == ["paidone", "freeone"]


def test_larger_limit_cache_slices_smaller_requests(store):
    backend = FakeBackend(
        "only",
        "free",
        results=[
            {"url": f"https://ex/{i}", "title": f"t{i}", "description": "d", "position": i}
            for i in range(1, 6)
        ],
    )
    router = router_with(backend, store=store)
    res5 = router.search("python", limit=5)
    assert len(res5["data"]["web"]) == 5
    res2 = router.search("python", limit=2)
    assert len(res2["data"]["web"]) == 2
    assert res2["data"]["web"][0]["cached"] is True
    assert len(backend.calls) == 1


def test_split_negative_extract_ttl_uses_longer_ttl_for_hard_blocks(store, monkeypatch):
    import sluice.ladder as ladder_mod

    monkeypatch.setattr(
        ladder_mod,
        "fetch",
        lambda url, **kw: {
            "url": url,
            "title": "",
            "content": "",
            "error": "HTTP 403",
            "block_class": "forbidden",
            "status": 403,
            "stage": "http",
            "stages": [],
            "blocked_by_policy": False,
        },
    )
    router = router_with(store=store, negative_ttl=60, negative_ttl_hard=300)
    router.extract(["https://forbidden.example/page"])
    row = store._conn.execute(
        "SELECT expires_at - created_at AS ttl FROM cache WHERE namespace = ?",
        (NS_EXTRACT_NEGATIVE,),
    ).fetchone()
    assert pytest.approx(row["ttl"], abs=2.0) == 300.0


def test_extract_of_an_empty_list_is_an_empty_batch(store):
    assert router_with(store=store).extract([]) == []


def test_extract_turns_a_none_entry_into_one_failed_item(store, monkeypatch):
    """One bad URL never fails the batch; the item carries the error."""

    def refuses(url, **kwargs):
        raise ValueError(f"not a URL: {url!r}")

    monkeypatch.setattr("sluice.ladder.fetch", refuses)
    items = router_with(store=store).extract([None])  # type: ignore[list-item]
    assert len(items) == 1
    assert items[0]["url"] == "None"
    assert items[0]["error"] and items[0]["block_class"] == "error"


# ── budgets from malformed settings ────────────────────────────────────────────


def test_a_non_numeric_per_backend_budget_falls_back_to_the_default():
    backend = FakeBackend("only", "free")
    router = router_with(backend, per_backend_budget_ms="abc")
    assert router.search("q")["success"] is True
    assert backend.calls[0]["timeout"] == pytest.approx(PER_BACKEND_BUDGET_MS / 1000.0)


def test_a_negative_total_budget_is_clamped_and_never_raises():
    backend = FakeBackend("only", "free")
    router = router_with(backend, total_budget_ms=-10)
    result = router.search("q")
    assert result["success"] is True
    assert backend.calls[0]["timeout"] == pytest.approx(0.001)


@pytest.mark.parametrize("bad_budget", ["eight thousand", [8000], {"ms": 8000}, None])
def test_a_non_numeric_declared_window_cannot_escape_search(bad_budget):
    """``Router.search`` never raises: a malformed ``budget_ms`` means "no declared window".

    It used to go straight into ``int()`` while the search was already running, so a broken
    spec failed the whole search instead of just losing its widening.
    """
    backend = FakeBackend("only", "keyless")
    backend.spec = BackendSpec(
        id="only", label="only", tiers=("keyless",), search=True, extract=False,
        budget_ms=bad_budget,
    )
    result = router_with(backend).search("q")
    assert result["success"] is True
    assert backend.calls[0]["timeout"] == pytest.approx(PER_BACKEND_BUDGET_MS / 1000.0)


# ── a cached answer is only valid while its backend stays routable ─────────────


class KeyedBackend(FakeBackend):
    """A keyed backend whose availability follows the settings dict, like a real adapter."""

    def __init__(self, vendor: str, tier: str, env: str, live: dict) -> None:
        super().__init__(vendor, tier)
        self.env = env
        self.live = live

    def missing_message(self) -> str:
        return "" if self.live.get(self.env) else f"{self.env} is not set."

    def mode(self) -> str:
        return "unavailable" if self.missing_message() else "keyed"


class KeylessBackend(FakeBackend):
    """A keyless-only backend whose availability follows ``keyless_enabled``."""

    def __init__(self, vendor: str, live: dict) -> None:
        super().__init__(vendor, "keyless")
        self.live = live

    def missing_message(self) -> str:
        return "" if self.live.get("keyless_enabled") else "the keyless tier is disabled."

    def mode(self) -> str:
        return "unavailable" if self.missing_message() else "keyless"


def test_a_cached_hit_is_dropped_when_the_winning_backend_loses_its_key(store):
    live = {"BRAVE_API_KEY": "k"}
    backend = KeyedBackend("brave", "free", "BRAVE_API_KEY", live)
    router = Router(store=store, settings=settings(BRAVE_API_KEY="k"), backends={"brave": backend})
    assert router.search("zstd", limit=2)["success"] is True

    live["BRAVE_API_KEY"] = ""
    second = router.search("zstd", limit=2)
    assert second["success"] is False
    assert "no backend answered" in second["error"]
    assert len(backend.calls) == 1


def test_a_cached_hit_is_dropped_when_the_keyless_tier_is_switched_off(store):
    live = {"keyless_enabled": True}
    backend = KeylessBackend("ddgs", live)
    router = Router(store=store, settings=settings(), backends={"ddgs": backend})
    assert router.search("zstd")["success"] is True

    live["keyless_enabled"] = False
    second = router.search("zstd")
    assert second["success"] is False
    assert "keyless" in second["error"]
    assert len(backend.calls) == 1


def test_a_cached_hit_is_dropped_when_the_winning_backends_circuit_opens(store):
    backend = FakeBackend("only", "free")
    router = router_with(backend, store=store)
    assert router.search("zstd")["success"] is True

    for _ in range(3):
        store.record_failure("only", error="HTTP 503")
    second = router.search("zstd")
    assert second["success"] is False
    assert "circuit" in second["error"]
    # Named once: the loop's skip and skip_reasons() must not both report the same backend.
    assert second["error"].count("only:") == 1
    assert len(backend.calls) == 1


# ── the provider end to end, against a hermetic data directory ─────────────────


class HermeticContext:
    """A PluginContext whose only job is to hand back a temporary data directory."""

    def __init__(self, data_dir: Path) -> None:
        self._data_dir = data_dir

    def plugin_data_dir(self) -> Path:
        return self._data_dir


def test_provider_search_and_extract_persist_in_the_context_data_dir(tmp_path, monkeypatch):
    """PLAN.md:53-72 — the provider owns a SQLite store under ``ctx.plugin_data_dir()``.

    The vendor, the ladder fetch and the settings are all injected: this proves the provider
    wiring (store, cache, metadata), not vendor behaviour, and it never reads the real
    Hermes state directory.
    """
    data_dir = tmp_path / "plugin-data"
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "hermes"))
    monkeypatch.setenv("SLUICE_DATA_DIR", str(tmp_path / "must-not-be-used"))

    def never_the_default() -> Path:
        raise AssertionError("the provider must use ctx.plugin_data_dir(), not the fallback")

    monkeypatch.setattr("sluice.store.default_data_dir", never_the_default)

    backend = FakeBackend("exa", "keyless")

    def make_fake(vendor, settings_dict):
        assert vendor == "exa"
        return backend

    monkeypatch.setattr("sluice.router.BACKEND_MODULES", ("exa",))
    monkeypatch.setattr("sluice.router.make_backend", make_fake)

    fetches: list[str] = []

    def fake_fetch(url, **kwargs):
        fetches.append(url)
        return {
            "url": url,
            "title": "Example",
            "content": "[sluice: stage=http status=ok]\n\nbody",
            "raw_content": "body",
            "block_class": "ok",
            "stage": "http",
            "stages": [],
            "blocked_by_policy": False,
        }

    monkeypatch.setattr("sluice.ladder.fetch", fake_fetch)

    provider = SluiceWebSearchProvider(HermeticContext(data_dir))
    provider._settings = {**DEFAULTS, **{env: "" for env in SECRET_ENVS}, "keyless_enabled": True}
    try:
        result = provider.search("zstd vs gzip", limit=3)
        assert result["success"] is True
        row = result["data"]["web"][0]
        assert row["backend"] == "exa" and row["cached"] is False

        database = data_dir / "sluice.db"
        assert database.is_file(), "the provider did not open its store in the data dir"
        with open_store(data_dir, settings=provider._settings) as reopened:
            assert reopened.cache_count() >= 1
            assert reopened.backend_state("exa").calls == 1

        cached = provider.search("zstd vs gzip", limit=3)
        assert cached["data"]["web"][0]["cached"] is True
        assert len(backend.calls) == 1

        items = provider.extract(["https://example.com/a"])
        assert items[0]["title"] == "Example" and items[0]["cached"] is False
        assert provider.extract(["https://example.com/a"])[0]["cached"] is True
        assert fetches == ["https://example.com/a"]
    finally:
        provider.close()


# ── Phase 2: opt-in vendor extract fallback ────────────────────────────────────


class _FakeExtractBackend(FakeBackend):
    def __init__(self, name: str, tier: str = "keyless", *, content: str = "", error: str = "") -> None:
        super().__init__(name, tier, ok=True)
        self.spec = type(self.spec)(
            id=name,
            label=name,
            tiers=(tier,),
            search=True,
            extract=True,
            secret_env=None if tier == "keyless" else f"{name.upper()}_API_KEY",
        )
        self.capabilities = ("search", "extract")
        self._extract_content = content
        self._extract_error = error
        self.extract_calls: list[list[str]] = []

    def extract(self, urls, **kwargs):
        self.extract_calls.append(list(urls))
        if self._extract_error:
            return [{"url": urls[0], "error": self._extract_error}]
        return [{"url": urls[0], "title": f"{self.spec.id} title", "content": self._extract_content}]


def test_vendor_extract_fallback_is_off_by_default(monkeypatch):
    backend = _FakeExtractBackend("exa", "keyless", content="from exa")
    monkeypatch.setattr("sluice.ladder.fetch", lambda url, **kw: {
        "url": url, "title": "", "content": "[sluice: stage=chromium status=js_required]",
        "raw_content": "", "block_class": "js_required", "stage": "chromium",
        "stages": [], "blocked_by_policy": False,
    })
    router = router_with(backend)
    items = router.extract(["https://example.com/app"])
    assert items[0]["block_class"] == "js_required"
    assert items[0]["fallback_used"] is False
    assert backend.extract_calls == []


def test_vendor_extract_fallback_runs_on_js_required_and_error_when_enabled(store, monkeypatch):
    backend = _FakeExtractBackend("exa", "keyless", content="extracted markdown")
    monkeypatch.setattr("sluice.ladder.fetch", lambda url, **kw: {
        "url": url, "title": "", "content": "[sluice: stage=chromium status=js_required]",
        "raw_content": "", "block_class": "js_required", "stage": "chromium",
        "stages": [{"stage": "http", "block_class": "js_required"}], "blocked_by_policy": False,
    })
    settings = {**DEFAULTS, **{env: "" for env in SECRET_ENVS}, "keyless_enabled": True, "vendor_extract_fallback": True}
    router = Router(store=store, settings=settings)
    monkeypatch.setattr("sluice.router.BACKEND_MODULES", ("exa",))
    monkeypatch.setattr("sluice.router.make_backend", lambda vendor, s: backend)

    store.domain_memory_put("example.com", "js_required", None)
    items = router.extract(["https://example.com/spa"])
    assert store.domain_memory_get("example.com")["stage_that_worked"] == "vendor:exa"
    assert items[0]["block_class"] == "ok"
    assert items[0]["stage"] == "vendor:exa"
    assert items[0]["backend"] == "exa"
    assert items[0]["fallback_used"] is True
    assert items[0]["raw_content"] == "extracted markdown"
    assert items[0]["content"].startswith("[sluice: stage=vendor:exa status=ok]")
    assert len(backend.extract_calls) == 1


@pytest.mark.parametrize(
    "block_class,blocked_by_policy",
    [
        ("policy_blocked", True),
        ("forbidden", False),
        ("auth_required", False),
        ("payment_required", False),
        ("challenge", False),
        ("rate_limited", False),
    ],
)
def test_vendor_extract_fallback_never_overrides_hard_stops(monkeypatch, block_class, blocked_by_policy):
    backend = _FakeExtractBackend("exa", "keyless", content="should not run")
    monkeypatch.setattr("sluice.ladder.fetch", lambda url, **kw: {
        "url": url, "title": "", "content": f"[sluice: stage=http status={block_class}]",
        "raw_content": "", "error": "stopped", "block_class": block_class,
        "stage": "http", "stages": [], "blocked_by_policy": blocked_by_policy,
    })
    settings = {**DEFAULTS, **{env: "" for env in SECRET_ENVS}, "keyless_enabled": True, "vendor_extract_fallback": True}
    router = Router(store=None, settings=settings)
    monkeypatch.setattr("sluice.router.BACKEND_MODULES", ("exa",))
    monkeypatch.setattr("sluice.router.make_backend", lambda vendor, s: backend)

    items = router.extract(["https://example.com/gated"])
    assert items[0]["block_class"] == block_class
    assert items[0]["fallback_used"] is False
    assert backend.extract_calls == []


@pytest.mark.parametrize("block_class", ["auth_required", "payment_required", "challenge"])
def test_router_extract_queues_handoff_when_enabled(store, monkeypatch, block_class):
    monkeypatch.setattr("sluice.ladder.fetch", lambda url, **kw: {
        "url": url, "title": "", "content": f"[sluice: stage=http status={block_class}]",
        "raw_content": "", "error": f"HTTP stopped ({block_class})", "block_class": block_class,
        "stage": "http", "stages": [], "blocked_by_policy": False,
    })
    router = Router(store=store, settings={**DEFAULTS, "handoffs_enabled": True})
    items = router.extract(["https://portal.example.com/login"])
    assert items[0].get("handoff_id")
    assert "WAIT" in items[0]["error"]
    pending = store.list_handoffs("pending")
    assert len(pending) == 1
    assert pending[0]["id"] == items[0]["handoff_id"]


def test_router_extract_skips_handoff_when_disabled(store, monkeypatch):
    monkeypatch.setattr("sluice.ladder.fetch", lambda url, **kw: {
        "url": url, "title": "", "content": "[sluice: stage=http status=auth_required]",
        "raw_content": "", "error": "HTTP 401", "block_class": "auth_required",
        "stage": "http", "stages": [], "blocked_by_policy": False,
    })
    router = Router(store=store, settings={**DEFAULTS, "handoffs_enabled": False})
    items = router.extract(["https://portal.example.com/login"])
    assert "handoff_id" not in items[0]
    assert store.list_handoffs("pending") == []


# ── adaptive decision model, fan-out RRF, and result re-ranker ─────────────────


def test_adaptive_decision_model_demotes_flaky_provider_within_tier(store):
    reliable = FakeBackend("reliable", "free")
    flaky = FakeBackend("flaky", "free")
    for i in range(5):
        store.record_success("reliable", latency_ms=150, kind="search", now=100 + i)
        store.record_failure("flaky", error="500", latency_ms=150, kind="search", now=100 + i)
    # Reset flaky's circuit so it stays routable, while recent failure history remains in usage.
    store.reset_backend("flaky", now=110)

    router = router_with(flaky, reliable, store=store, adaptive_routing=True)
    assert [c.id for c in router.candidates("search", "general query")] == ["reliable", "flaky"]


def test_search_fanout_fuses_and_reranks_across_providers():
    b1 = FakeBackend(
        "one",
        "free",
        results=[
            {"url": "https://other.example/x", "title": "Other", "description": "generic", "position": 1},
            {"url": "https://shared.example/doc", "title": "Shared Guide", "description": "short", "position": 2},
        ],
    )
    b2 = FakeBackend(
        "two",
        "free",
        results=[
            {"url": "https://shared.example/doc?utm_source=ref", "title": "Shared Guide", "description": "Detailed shared guide for sqlite wal mode.", "position": 1},
            {"url": "https://onlytwo.example/y", "title": "Only Two", "description": "extra", "position": 2},
        ],
    )
    router = router_with(b1, b2, search_fanout=2, reranker_mode="local")
    res = router.search("sqlite wal guide", limit=3)
    assert res["success"] is True
    rows = res["data"]["web"]
    assert rows[0]["url"].startswith("https://shared.example/doc")
    assert set(rows[0]["sources"]) == {"one", "two"}
    assert b1.calls and b2.calls


def test_reranker_mode_off_preserves_raw_order():
    backend = FakeBackend(
        "only",
        "free",
        results=[
            {"url": "https://a.example/1", "title": "Unrelated", "description": "nothing", "position": 1},
            {"url": "https://b.example/2", "title": "Exact Target Match", "description": "Exact Target Match guide", "position": 2},
        ],
    )
    raw = router_with(backend, reranker_mode="off").search("exact target match", limit=2)
    assert raw["data"]["web"][0]["url"] == "https://a.example/1"

    reranked = router_with(backend, reranker_mode="local").search("exact target match", limit=2)
    assert reranked["data"]["web"][0]["url"] == "https://b.example/2"


def test_ml_decision_model_reorders_within_tier_and_respects_tier_order(monkeypatch):
    free_a = FakeBackend("free_a", "free")
    free_b = FakeBackend("free_b", "free")
    paid_c = FakeBackend("paid_c", "paid")

    monkeypatch.setattr(
        "sluice.router.decide_provider_probabilities",
        lambda query, opts, **kw: {"free_b": 0.95, "free_a": 0.05},
    )
    router = router_with(free_a, free_b, paid_c, decision_model_provider="gemini")
    res = router.search("conceptual query")
    assert res["success"] is True
    assert res["data"]["web"][0]["backend"] == "free_b"
    assert res["data"]["web"][0]["decision_model"] == "gemini"
    assert res["data"]["web"][0]["decision_prob"] == 0.95
    assert paid_c.calls == []

    # test_payload surfaces decision_model and reranker metadata.
    from sluice import api as sluice_api

    monkeypatch.setattr("sluice.router.BACKEND_MODULES", ("free_a", "free_b", "paid_c"))
    by_name = {"free_a": free_a, "free_b": free_b, "paid_c": paid_c}
    monkeypatch.setattr("sluice.router.make_backend", lambda vendor, s: by_name[vendor])
    payload = sluice_api.test_payload("conceptual query", settings=router.settings, state=None)
    assert payload["ok"] is True
    assert payload["decision_model"] == "gemini"
    assert payload["decision_prob"] == 0.95

    # On failure (returns None), falls back cleanly to local order.
    monkeypatch.setattr("sluice.router.decide_provider_probabilities", lambda *a, **kw: None)
    fb = router_with(free_a, free_b, paid_c, decision_model_provider="gemini").search("conceptual query")
    assert fb["success"] is True


@pytest.mark.parametrize("fanout", [1, 2])
def test_rank_history_cache_and_source_provenance(monkeypatch, store, fanout):
    import httpx

    a = {"url": "https://a.example/1", "title": "First", "description": "alpha"}
    b = {"url": "https://b.example/2", "title": "Second", "description": "beta"}
    backends = [FakeBackend("a", "free", results=[a, b] if fanout == 1 else [a])]
    if fanout == 2:
        backends.append(FakeBackend("b", "free", results=[b]))
    settings = dict(search_fanout=fanout, reranker_mode="gemini_choice", GEMINI_API_KEY="g")
    responses = []

    def post(req):
        responses.append(req)
        if len(responses) == 1:
            return httpx.Response(503)
        answer = {"choice": "r1", "probabilities": {"r0": 0.48, "r1": 0.52}}
        return httpx.Response(200, json={"answers": {"best": answer}})

    monkeypatch.setattr("sluice.backends._http.new_client", lambda t: httpx.Client(transport=httpx.MockTransport(post)))
    router = router_with(*backends, store=store, **settings)

    def search():
        return router.search("lookup", limit=2)["data"]["web"]

    failure = search()[0]
    assert failure["reranker_fallback_reason"] == "http_503"
    assert failure["reranker"] == ("provider" if fanout == 1 else "rrf")
    assert not failure["fallback_used"]
    ok = search()
    assert ok[0]["url"] == b["url"] and not ok[0]["cached"]
    cached = search()
    assert cached[0]["cached"] and cached[0]["reranker_elapsed_ms"] == 0
    assert [r["backend"] for r in cached] == [r["backend"] for r in ok]
    assert len(responses) == 2
    store.domain_memory_put("b.example", "challenge", None)
    blocked = search()
    assert blocked[0]["url"] == a["url"] and blocked[1]["reranker_history_penalty"] > 0
    assert search()[0]["cached"]
    store.domain_memory_put("b.example", "challenge", "chromium")
    assert search()[0]["url"] == b["url"]
    settings["reranker_rrf_weight"] = 50
    router = router_with(*backends, store=store, **settings)
    assert not search()[0]["cached"]
    assert len(responses) == 5


def test_no_remote_ranking_if_search_budget_exhausted(store):
    clock = FakeClock()
    backend = FakeBackend("a", "free", clock=clock, delay=9.0, results=[
        {"url": "https://a.example/1"}, {"url": "https://a.example/2"},
    ])
    router = router_with(backend, store=store, clock=clock, reranker_mode="gemini_choice", total_budget_ms=8000)
    result = router.search("lookup")["data"]["web"]
    assert result[0]["reranker_fallback_reason"] == "budget_exhausted"
    assert not store.cache_count()
