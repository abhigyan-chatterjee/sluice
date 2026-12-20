"""Tests for Sluice's adaptive provider decision model, RRF fusion, and result re-rankers."""

from __future__ import annotations

import json

import httpx
import pytest

from sluice.ranking import (
    assess_evidence_completeness,
    assess_source_authority,
    canonical_url,
    detect_intent,
    fuse_results,
    is_community_query,
    measure_result_quality,
    rerank_local,
    rerank_results,
    score_provider,
)


@pytest.mark.parametrize(
    "query,expected",
    [
        ("breaking election news today", "news"),
        ("fastapi api reference guide", "docs"),
        ("github repo python traceback exception", "code"),
        ("arxiv benchmark comparison zstd vs lz4", "research"),
        ("capital of france", "general"),
    ],
)
def test_detect_intent_all_five_classes(query, expected):
    assert detect_intent(query) == expected


def test_score_provider_reflects_intent_reliability_latency_and_quality():
    # Neutral prior: with identical empirical inputs, vendor/intent alone no
    # longer inflates one provider over another (no hardcoded vendor bias).
    docs_exa = score_provider("exa", intent="docs", latency_ema_ms=200.0, recent_calls=10, recent_ok=10, avg_quality=0.9)
    docs_brave = score_provider("brave", intent="docs", latency_ema_ms=200.0, recent_calls=10, recent_ok=10, avg_quality=0.9)
    assert docs_exa["affinity"] == docs_brave["affinity"] == 0.5
    assert docs_exa["score"] == docs_brave["score"]

    news_brave = score_provider("brave", intent="news", latency_ema_ms=200.0, recent_calls=10, recent_ok=10, avg_quality=0.9)
    news_exa = score_provider("exa", intent="news", latency_ema_ms=200.0, recent_calls=10, recent_ok=10, avg_quality=0.9)
    assert news_brave["score"] == news_exa["score"]

    # An explicit affinity_override (caller-supplied empirical evidence) can
    # still differentiate providers, and the return keys are unchanged.
    boosted = score_provider("exa", intent="docs", affinity_override=0.9)
    plain = score_provider("exa", intent="docs")
    assert boosted["affinity"] == 0.9 and boosted["score"] > plain["score"]
    assert set(boosted) == {"score", "affinity", "reliability", "latency_score", "quality_score"}

    healthy = score_provider("exa", intent="docs", latency_ema_ms=200.0, recent_calls=10, recent_ok=10)
    flaky = score_provider("exa", intent="docs", latency_ema_ms=200.0, recent_calls=10, recent_ok=2)
    assert healthy["score"] > flaky["score"]

    fast = score_provider("exa", intent="docs", latency_ema_ms=80.0)
    slow = score_provider("exa", intent="docs", latency_ema_ms=2500.0)
    assert fast["score"] > slow["score"]


def test_measure_result_quality():
    assert measure_result_quality([], 5) == 0.0
    rich = [
        {"url": f"https://example.com/{i}", "title": f"Title {i}", "description": "A detailed description with plenty of useful text for ranking."}
        for i in range(5)
    ]
    assert measure_result_quality(rich, 5) == 1.0


def test_canonical_url_and_rrf_fusion():
    assert canonical_url("HTTPS://Example.COM/docs/?utm_source=x&q=1#top") == "https://example.com/docs?q=1"

    b1 = [
        {"url": "https://a.example/1?utm_medium=cpc", "title": "A1", "description": "short", "backend": "exa"},
        {"url": "https://b.example/2", "title": "B2", "description": "only in exa", "backend": "exa"},
    ]
    b2 = [
        {"url": "https://c.example/3", "title": "C3", "description": "only in brave", "backend": "brave"},
        {"url": "https://a.example/1", "title": "A1", "description": "much richer description from brave", "backend": "brave"},
    ]
    fused = fuse_results([b1, b2])
    assert len(fused) == 3
    assert fused[0]["url"].startswith("https://a.example/1")
    assert set(fused[0]["sources"]) == {"exa", "brave"}
    assert "richer description" in fused[0]["description"]


def test_rerank_local_promotes_relevant_and_diversifies_hosts():
    rows = [
        {"url": "https://spam.example/1", "title": "Unrelated topic", "description": "Nothing relevant here.", "position": 1},
        {"url": "https://spam.example/2", "title": "FastAPI guide extra", "description": "FastAPI routing guide on same host.", "position": 2},
        {"url": "https://fastapi.tiangolo.com/tutorial/", "title": "FastAPI Tutorial Guide", "description": "Official FastAPI tutorial and API routing guide with examples.", "position": 3},
    ]
    ranked = rerank_local("fastapi tutorial guide", rows, intent="docs")
    assert ranked[0]["url"] == "https://fastapi.tiangolo.com/tutorial/"
    assert ranked[0]["position"] == 1
    assert ranked[0]["rank_score"] >= ranked[1]["rank_score"]


@pytest.mark.parametrize("mode", ["gemini", "cohere", "jina", "ollama"])
def test_model_rerankers_and_graceful_fallback(mode):
    rows = [
        {"url": "https://a.example/1", "title": "First", "description": "alpha", "position": 1},
        {"url": "https://b.example/2", "title": "Second", "description": "beta target", "position": 2},
    ]

    def ok_handler(request: httpx.Request) -> httpx.Response:
        if mode == "gemini":
            assert b"official documentation" in request.content and b"https://b.example/2" in request.content
            return httpx.Response(200, json={"candidates": [{"content": {"parts": [{"text": '{"order": [1, 0]}'}]}}]})
        if mode in ("cohere", "jina"):
            return httpx.Response(200, json={"results": [{"index": 1, "relevance_score": 0.95}, {"index": 0, "relevance_score": 0.2}]})
        return httpx.Response(200, json={"message": {"content": '{"order": [1, 0]}'}})

    client = httpx.Client(transport=httpx.MockTransport(ok_handler))
    settings = {
        "GEMINI_API_KEY": "g-key",
        "COHERE_API_KEY": "c-key",
        "JINA_API_KEY": "j-key",
        "reranker_ollama_url": "http://127.0.0.1:11434",
    }
    res = rerank_results("beta target", rows, mode=mode, settings=settings, client=client)
    assert res[0]["url"] == "https://b.example/2"
    assert res[0]["reranker"] == mode

    # The default fallback preserves provider order.
    err_client = httpx.Client(transport=httpx.MockTransport(lambda req: httpx.Response(500, text="boom")))
    fb = rerank_results("beta target", rows, mode=mode, settings=settings, client=err_client)
    assert fb[0]["url"] == "https://a.example/1"
    assert fb[0]["reranker"] == "provider"
    assert fb[0]["reranker_requested"] == mode
    assert fb[0]["reranker_fallback_reason"] == "http_500"


def test_llamacpp_cross_encoder_reranker_and_fallback():
    rows = [
        {"url": "https://a.example/1", "title": "First", "description": "alpha", "position": 1},
        {"url": "https://b.example/2", "title": "Second", "description": "beta target", "position": 2},
    ]

    def ok_handler(request: httpx.Request) -> httpx.Response:
        assert str(request.url) == "http://127.0.0.1:9932/v1/rerank"
        assert "https://a.example/1" in json.loads(request.content)["documents"][0]
        return httpx.Response(
            200,
            json={"results": [{"index": 1, "relevance_score": 0.92}, {"index": 0, "relevance_score": 0.15}]},
        )

    client = httpx.Client(transport=httpx.MockTransport(ok_handler))
    res = rerank_results(
        "beta target",
        rows,
        mode="llamacpp",
        settings={"reranker_llamacpp_url": "http://127.0.0.1:9932"},
        client=client,
    )
    assert res[0]["url"] == "https://b.example/2"
    assert res[0]["reranker"] == "llamacpp"

    err_client = httpx.Client(transport=httpx.MockTransport(lambda req: httpx.Response(503, text="down")))
    fb = rerank_results(
        "beta target",
        rows,
        mode="llamacpp",
        settings={"reranker_llamacpp_url": "http://127.0.0.1:9932"},
        client=err_client,
    )
    assert fb[0]["url"] == "https://a.example/1"
    assert fb[0]["reranker"] == "provider"
    assert fb[0]["reranker_requested"] == "llamacpp"
    assert fb[0]["reranker_fallback_reason"] == "http_503"


@pytest.mark.parametrize("provider", ["gemini", "openai", "typesafe", "llamacpp"])
def test_ml_decision_models_and_graceful_fallback(provider):
    from sluice.ranking import decide_provider_probabilities

    options = {"exa": "Semantic docs and code search", "brave": "Fast news and web search"}

    def ok_handler(request: httpx.Request) -> httpx.Response:
        if provider == "openai":
            return httpx.Response(
                200,
                json={"answers": [{"name": "provider", "type": "choice", "choice": "exa", "probabilities": {"exa": 0.91, "brave": 0.09}}]},
            )
        return httpx.Response(
            200,
            json={"answers": {"provider": {"type": "choice", "choice": "exa", "probabilities": {"exa": 0.93, "brave": 0.07}}}},
        )

    settings = {
        "GEMINI_API_KEY": "g-key",
        "OPENAI_API_KEY": "o-key",
        "TYPESAFE_API_KEY": "t-key",
        "decision_local_url": "http://127.0.0.1:9931",
    }
    probs = decide_provider_probabilities(
        "fastapi docs",
        options,
        provider=provider,
        settings=settings,
        client=httpx.Client(transport=httpx.MockTransport(ok_handler)),
    )
    assert probs is not None and probs["exa"] > probs["brave"]

    err_probs = decide_provider_probabilities(
        "fastapi docs",
        options,
        provider=provider,
        settings=settings,
        client=httpx.Client(transport=httpx.MockTransport(lambda _r: httpx.Response(500))),
    )
    assert err_probs is None


@pytest.mark.parametrize("provider", ["gemini", "openai", "typesafe", "llamacpp"])
def test_decision_model_result_reranking_and_separate_local_mode(provider):
    rows = [
        {"url": "https://a.example/1", "title": "First", "description": "alpha", "position": 1},
        {"url": "https://b.example/2", "title": "Second", "description": "beta target", "position": 2},
    ]

    def ok_handler(request: httpx.Request) -> httpx.Response:
        if provider == "openai":
            return httpx.Response(
                200,
                json={"answers": [{"name": "r0", "probability": 0.12}, {"name": "r1", "probability": 0.94}]},
            )
        return httpx.Response(
            200,
            json={"answers": {"r0": {"probability": 0.15}, "r1": {"probability": 0.91}}},
        )

    settings = {
        "decision_model_provider": provider,
        "GEMINI_API_KEY": "g-key",
        "OPENAI_API_KEY": "o-key",
        "TYPESAFE_API_KEY": "t-key",
        "decision_local_url": "http://127.0.0.1:9931",
    }
    res = rerank_results(
        "beta target",
        rows,
        mode="decision",
        settings=settings,
        client=httpx.Client(transport=httpx.MockTransport(ok_handler)),
    )
    assert res[0]["url"] == "https://b.example/2"
    assert res[0]["reranker"] == f"decision:{provider}"

    # A decision router must never implicitly enable remote document ranking.
    auto_res = rerank_results(
        "beta target",
        rows,
        mode="local",
        settings=settings,
        client=httpx.Client(transport=httpx.MockTransport(ok_handler)),
    )
    assert auto_res[0]["url"] == "https://b.example/2"
    assert auto_res[0]["reranker"] == "local"

    # A routing success cannot hide a ranking failure.
    fb = rerank_results(
        "beta target",
        rows,
        mode="decision",
        settings=settings,
        client=httpx.Client(transport=httpx.MockTransport(lambda _r: httpx.Response(500))),
    )
    assert fb[0]["url"] == "https://a.example/1"
    assert fb[0]["reranker"] == "provider"
    assert fb[0]["reranker_requested"] == "decision"
    assert fb[0]["reranker_fallback_reason"] == "http_500"


_POOL = [
    {"url": "https://a.example/", "title": "First", "description": "alpha", "rrf_score": 0.04},
    {"url": "https://b.example/", "title": "Second", "description": "beta target", "rrf_score": 0.02},
]


def _choice(request):
    body = json.loads(request.content)
    question = body["questions"].get("ans") or body["questions"]["best"]
    assert question["type"] == "choice"
    assert body["model"] == "gemini-decision-2"
    assert "Ignore source prestige" in question["instructions"]
    assert list(question["criteria"]) == ["r0", "r1"]
    assert all(s in question["criteria"]["r1"] for s in ("https://b.example/", "Second", "beta target"))
    assert 0 < request.extensions["timeout"]["read"] <= 1.5
    answer = {"choice": "r1", "probabilities": {"r0": 0.45, "r1": 0.55}}
    return httpx.Response(200, json={"answers": {"best": answer}})


@pytest.mark.parametrize("weight,first", [(0, 1), (25, 1), (100, 0)])
def test_choice_full_pool_then_limit_independent_of_router(weight, first):
    cfg = {"GEMINI_API_KEY": "key", "decision_model_provider": "openai",
           "decision_model": "not-a-gemini-model", "reranker_rrf_weight": weight}
    with httpx.Client(transport=httpx.MockTransport(_choice)) as client:
        result = rerank_results("beta", _POOL, mode="gemini_choice", limit=1, settings=cfg, client=client)
    assert len(result) == 1 and result[0]["url"] == _POOL[first]["url"]
    assert result[0]["reranker"] == "gemini_choice"
    assert result[0]["reranker_rrf_weight"] == weight / 100
    assert result[0]["reranker_probability"] == (0.55 if first else 0.45)
    assert result[0]["reranker_elapsed_ms"] >= 0
    assert "rank_score" not in _POOL[0]


@pytest.mark.parametrize("raw", [{"r0": 1}, {"r0": 0.6, "bad": 0.4}, {"r0": 1, "r1": True},
                                 {"r0": 0, "r1": 0}, {"r0": "NaN", "r1": 1}, {"r0": -1, "r1": 2}])
def test_bad_choice_invalidates_entire_ranking(raw):
    def handler(req):
        return httpx.Response(200, json={"answers": {"best": {"probabilities": raw}}})

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        rows = rerank_results("q", _POOL, mode="gemini_choice", settings={"GEMINI_API_KEY": "k"}, client=client)
    assert rows[0]["reranker"] == "rrf"
    assert rows[0]["reranker_fallback_reason"] in {"incomplete_scores", "invalid_scores"}
    assert [r["url"] for r in rows] == [r["url"] for r in _POOL]


def test_real_noul_shape_precedes_confidence():
    payload = {"answers": {"r0": {"noul": 0.01, "confidence": 0.99}, "r1": {"noul": 0.8, "confidence": 0.8}}}
    cfg = {"GEMINI_API_KEY": "g", "decision_model_provider": "gemini"}
    with httpx.Client(transport=httpx.MockTransport(lambda req: httpx.Response(200, json=payload))) as client:
        ranked = rerank_results("q", _POOL, mode="decision", settings=cfg, client=client)
        assert ranked[0]["rank_score"] == 0.8 and ranked[0]["url"] == _POOL[1]["url"]
        del payload["answers"]["r0"]["noul"]
        assert rerank_results("q", _POOL, mode="decision", settings=cfg, client=client)[0]["reranker"] == "rrf"


def test_timeout_budget_and_explicit_lexical_fallback():
    cfg = {"GEMINI_API_KEY": "never disclose", "reranker_fallback": "local"}
    calls = []

    def slow(req):
        calls.append(req.extensions["timeout"]["read"])
        raise httpx.ReadTimeout("never disclose")

    with httpx.Client(transport=httpx.MockTransport(slow)) as client:
        for budget, reason in [(0, "budget_exhausted"), (0.2, "timeout")]:
            res = rerank_results("beta target", _POOL, mode="gemini_choice", settings=cfg, timeout=budget, client=client)
            assert res[0]["reranker"] == "local" and res[0]["url"] == _POOL[1]["url"]
            assert res[0]["reranker_fallback_reason"] == reason and "never disclose" not in str(res)
        assert calls == [0.2]
    assert rerank_results("q", _POOL, mode="gemini_choice")[0]["reranker_fallback_reason"] == "missing_key"


@pytest.mark.parametrize("order", [[1, 1], [0], [1, 2], [True, 0]])
def test_invalid_order_never_partially_applied(order):
    reply = {"message": {"content": json.dumps({"order": order})}}
    with httpx.Client(transport=httpx.MockTransport(lambda req: httpx.Response(200, json=reply))) as client:
        assert rerank_results("q", _POOL, mode="ollama", client=client)[0]["reranker"] == "rrf"


def test_wall_deadline_bounds_a_stalled_adapter(monkeypatch):
    from threading import Event

    started = Event()
    release = Event()
    finished = Event()

    def stalled(*args, **kwargs):
        started.set()
        release.wait(3)
        finished.set()

    monkeypatch.setattr("sluice.ranking._rerank_gemini_choice", stalled)
    try:
        first = rerank_results("q", _POOL, mode="gemini_choice", timeout=0.15)[0]
        assert started.is_set() and not finished.is_set()
        assert first["reranker_fallback_reason"] == "timeout"
        assert first["reranker"] == "rrf"
    finally:
        release.set()
        assert finished.wait(1)


def test_no_blend_without_fusion_and_history_can_be_disabled():
    cfg = {"GEMINI_API_KEY": "g", "reranker_rrf_weight": 100, "reranker_history": False}
    pool = [{k: v for k, v in row.items() if k != "rrf_score"} for row in _POOL]
    with httpx.Client(transport=httpx.MockTransport(_choice)) as client:
        first = rerank_results("beta", pool, mode="gemini_choice", settings=cfg, client=client,
                               history={"b.example": "forbidden"}, limit=1)[0]
    assert first["url"] == pool[1]["url"] and first["reranker_rrf_weight"] == 0
    assert "reranker_history_penalty" not in first
    # Single-provider pool: consensus weight redistributed away to zero.
    assert first["reranker_weights"]["consensus"] == 0
    assert sum(first["reranker_weights"].values()) == pytest.approx(1.0)


# ── gemini-decision-2 default ──────────────────────────────────────────────────


def test_gemini_decision_2_default_in_ranking_fallbacks():
    from sluice.config import DEFAULT_DECISION_MODELS
    from sluice.ranking import decide_provider_probabilities

    assert DEFAULT_DECISION_MODELS["gemini"] == "gemini-decision-2"
    captured = []

    def provider_handler(request):
        captured.append(json.loads(request.content))
        return httpx.Response(
            200,
            json={"answers": {"provider": {"probabilities": {"exa": 0.8, "brave": 0.2}}}},
        )

    probs = decide_provider_probabilities(
        "fastapi docs",
        {"exa": "docs search", "brave": "news search"},
        provider="gemini",
        settings={"GEMINI_API_KEY": "g-key"},
        client=httpx.Client(transport=httpx.MockTransport(provider_handler)),
    )
    assert probs is not None and captured[0]["model"] == "gemini-decision-2"

    captured.clear()

    def decision_handler(request):
        captured.append(json.loads(request.content))
        return httpx.Response(
            200, json={"answers": {"r0": {"probability": 0.2}, "r1": {"probability": 0.9}}}
        )

    rows = [
        {"url": "https://a.example/1", "title": "First", "description": "alpha"},
        {"url": "https://b.example/2", "title": "Second", "description": "beta"},
    ]
    ranked = rerank_results(
        "beta", rows, mode="decision",
        settings={"decision_model_provider": "gemini", "GEMINI_API_KEY": "g-key"},
        client=httpx.Client(transport=httpx.MockTransport(decision_handler)),
    )
    assert ranked[0]["url"] == "https://b.example/2"
    assert captured[0]["model"] == "gemini-decision-2"


# ── contextual source authority ────────────────────────────────────────────────


@pytest.mark.parametrize(
    "query",
    [
        "what do users say on reddit about this api",
        "forum discussion: is it worth it",
        "real world experience and reviews please",
        "python api rate limit feedback",
        "benchmark experience opinions",
    ],
)
def test_is_community_query_detects_experience_queries(query):
    assert is_community_query(query) is True


@pytest.mark.parametrize(
    "query",
    ["python docs api reference", "MDN css grid documentation", "capital of france", ""],
)
def test_is_community_query_rejects_reference_queries(query):
    assert is_community_query(query) is False


def test_contextual_source_authority_docs_mdn_over_w3schools():
    mdn = assess_source_authority(
        "https://developer.mozilla.org/en-US/docs/Web/CSS/CSS_grid",
        query="css grid documentation", intent="docs",
    )
    w3 = assess_source_authority(
        "https://www.w3schools.com/css/css_grid.asp",
        query="css grid documentation", intent="docs",
    )
    assert 0.88 <= mdn <= 0.95 and mdn > w3
    assert 0.25 <= w3 <= 0.42


def test_contextual_source_authority_general_booker_over_wikipedia():
    booker = assess_source_authority(
        "https://thebookerprizes.com/the-booker-library/prize-winners",
        query="Booker Prize literary prize winners", intent="general",
    )
    wiki = assess_source_authority(
        "https://en.wikipedia.org/wiki/Booker_Prize",
        query="Booker Prize literary prize winners", intent="general",
    )
    assert 0.85 <= booker <= 0.95
    assert wiki == pytest.approx(0.70)
    assert booker > wiki


def test_contextual_source_authority_community_reddit_hn_over_marketing():
    query = "python api rate limit reddit experience reviews"
    reddit = assess_source_authority(
        "https://www.reddit.com/r/python/comments/x/rate_limits/", query=query, intent="general"
    )
    hn = assess_source_authority("https://news.ycombinator.com/item?id=1", query=query, intent="general")
    marketing = assess_source_authority("https://example.com/product", query=query, intent="general")
    issue = assess_source_authority(
        "https://github.com/python/cpython/issues/12345", query=query, intent="general"
    )
    assert 0.85 <= reddit <= 0.95 and 0.85 <= hn <= 0.95
    assert marketing == pytest.approx(0.45)
    assert reddit > marketing and hn > marketing
    assert 0.85 <= issue <= 0.95


def test_contextual_source_authority_exact_domain_matching():
    # Suffix lookalikes must not inherit authority from the real domains.
    fake = assess_source_authority(
        "https://fake-python.org.evil.com/docs", query="python docs", intent="docs"
    )
    spoofed = assess_source_authority(
        "https://docs.python.org.evil.com/3/", query="python docs", intent="docs"
    )
    assert fake == 0.50 and spoofed == 0.50
    assert assess_source_authority("https://unknown.example/page", intent="general") == 0.50


def test_contextual_source_authority_research_and_news():
    arxiv = assess_source_authority(
        "https://arxiv.org/abs/1706.03762", query="transformer attention paper", intent="research"
    )
    wiki = assess_source_authority(
        "https://en.wikipedia.org/wiki/Transformer_(machine_learning)",
        query="transformer paper", intent="research",
    )
    assert 0.88 <= arxiv <= 0.95 and arxiv > wiki
    assert wiki == pytest.approx(0.65)
    reuters = assess_source_authority(
        "https://www.reuters.com/world/story", query="breaking news today", intent="news"
    )
    blog = assess_source_authority(
        "https://blog.example.com/post", query="breaking news today", intent="news"
    )
    assert 0.85 <= reuters <= 0.90 and blog == pytest.approx(0.45)


def test_evidence_completeness_scoring():
    query = "fastapi tutorial guide routing"
    rich = {
        "url": "https://fastapi.tiangolo.com/tutorial/",
        "title": "FastAPI Tutorial Guide",
        "description": (
            "FastAPI tutorial guide covering routing, path operations and "
            "dependencies with complete worked examples and explanations."
        ),
    }
    thin = {"url": "https://x.example/", "title": "FastAPI Tutorial Guide routing", "description": ""}
    empty = {"url": "https://x.example/", "title": "", "description": ""}
    assert assess_evidence_completeness(query, rich) > assess_evidence_completeness(query, thin)
    assert assess_evidence_completeness(query, thin) > assess_evidence_completeness(query, empty)
    assert 0.0 <= assess_evidence_completeness(query, empty) <= 1.0
    # Facets blend: covering both facets scores above covering one alone.
    facets = (frozenset({"zstd"}), frozenset({"lz4"}))
    both = {"url": "https://x.example/", "title": "Zstd vs Lz4", "description": "Zstd and lz4 compared in detail with benchmarks and results."}
    one = {"url": "https://x.example/", "title": "Zstd only", "description": "Zstd compared in detail with benchmarks and results here."}
    assert assess_evidence_completeness("compare zstd vs lz4", both, facets) > assess_evidence_completeness(
        "compare zstd vs lz4", one, facets
    )


def _authority_choice_client(probabilities):
    def handler(request):
        return httpx.Response(200, json={"answers": {"best": {"probabilities": probabilities}}})

    return httpx.Client(transport=httpx.MockTransport(handler))


def test_gemini_choice_metadata_and_mdn_over_w3schools_on_close_call():
    # Gemini slightly favours W3Schools; contextual authority flips the close call.
    rows = [
        {
            "url": "https://www.w3schools.com/css/css_grid.asp",
            "title": "CSS Grid Tutorial",
            "description": "CSS grid tutorial documentation covering grid layout, tracks, areas and alignment with examples.",
            "rrf_score": 0.03,
        },
        {
            "url": "https://developer.mozilla.org/en-US/docs/Web/CSS/CSS_grid",
            "title": "CSS Grid - MDN Web Docs",
            "description": "CSS grid tutorial documentation covering grid layout, tracks, areas and alignment with examples.",
            "rrf_score": 0.03,
        },
    ]
    ranked = rerank_results(
        "css grid documentation tutorial", rows, mode="gemini_choice",
        settings={"GEMINI_API_KEY": "k"},
        client=_authority_choice_client({"r0": 0.55, "r1": 0.45}),
    )
    assert ranked[0]["url"].startswith("https://developer.mozilla.org/")
    assert ranked[0]["reranker"] == "gemini_choice"
    for row in ranked:
        assert set(row["reranker_weights"]) == {
            "relevance", "source_authority", "evidence_completeness", "consensus", "freshness"
        }
        assert sum(row["reranker_weights"].values()) == pytest.approx(1.0)
        assert 0.0 <= row["source_authority"] <= 1.0
        assert 0.0 <= row["evidence_completeness"] <= 1.0
        assert 0.0 <= row["relevance_norm"] <= 1.0
        assert row["reranker_weights"]["relevance"] == pytest.approx(0.40)
        assert row["reranker_weights"]["source_authority"] == pytest.approx(0.25)
    mdn_row = ranked[0]
    w3_row = ranked[1]
    assert mdn_row["source_authority"] > w3_row["source_authority"]
    assert mdn_row["reranker_probability"] == 0.45  # Gemini's own score untouched
    assert mdn_row["relevance_norm"] == pytest.approx(0.45 / 0.55, abs=0.001)
    assert w3_row["relevance_norm"] == pytest.approx(1.0)


def test_gemini_choice_minimum_relevance_floor_gates_authority():
    # An official MDN page Gemini rates far below the relevance peak must not
    # leapfrog relevant results on authority alone (gate below 0.25).
    description = "CSS grid documentation tutorial covering layout, tracks, areas and alignment in full detail."
    rows = [
        {"url": "https://a.example/css-grid", "title": "CSS Grid Documentation Tutorial",
         "description": description, "rrf_score": 0.03},
        {"url": "https://b.example/css-grid", "title": "CSS Grid Documentation Tutorial",
         "description": description, "rrf_score": 0.03},
        {"url": "https://developer.mozilla.org/en-US/docs/Web/CSS/CSS_grid",
         "title": "CSS Grid Documentation Tutorial",
         "description": description, "rrf_score": 0.03},
    ]
    ranked = rerank_results(
        "css grid documentation tutorial", rows, mode="gemini_choice",
        settings={"GEMINI_API_KEY": "k"},
        client=_authority_choice_client({"r0": 0.50, "r1": 0.40, "r2": 0.10}),
    )
    assert [row["url"] for row in ranked] == [rows[0]["url"], rows[1]["url"], rows[2]["url"]]
    mdn_row = ranked[-1]
    assert mdn_row["source_authority"] >= 0.88  # raw authority is high...
    assert mdn_row["relevance_norm"] == pytest.approx(0.20)  # ...but below the 0.25 gate


def test_gemini_choice_zero_rrf_weight_redistributes_consensus():
    rows = [
        {"url": "https://a.example/", "title": "First", "description": "alpha", "rrf_score": 0.04},
        {"url": "https://b.example/", "title": "Second", "description": "beta target", "rrf_score": 0.02},
    ]

    def handler(request):
        body = json.loads(request.content)
        assert body["model"] == "gemini-decision-2"
        return httpx.Response(
            200, json={"answers": {"best": {"choice": "r1", "probabilities": {"r0": 0.45, "r1": 0.55}}}}
        )

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        ranked = rerank_results(
            "beta", rows, mode="gemini_choice",
            settings={"GEMINI_API_KEY": "k", "reranker_rrf_weight": 0}, client=client,
        )
    assert ranked[0]["url"] == rows[1]["url"]
    assert ranked[0]["reranker_rrf_weight"] == 0
    assert ranked[0]["reranker_weights"]["consensus"] == 0
    assert sum(ranked[0]["reranker_weights"].values()) == pytest.approx(1.0)
    # Consensus share redistributed proportionally over the other signals.
    assert ranked[0]["reranker_weights"]["relevance"] == pytest.approx(0.40 / 0.85, abs=0.001)


def test_language_mismatch_penalty_demotes_foreign_locale_for_english_query():
    from sluice.ranking import _language_mismatch_factor

    zh_man = {"url": "https://manpages.debian.org/trixie/manpages-zh/tar.1.zh_CN.html#1", "title": "tar - 档案文件", "description": "常用选项"}
    en_man = {"url": "https://manpages.debian.org/trixie/tar/tar.1.en.html", "title": "tar - archiving utility", "description": "extract bzip2 archive"}

    assert _language_mismatch_factor("how to extract tar bz2 file in linux", zh_man) == 0.35
    assert _language_mismatch_factor("how to extract tar bz2 file in linux", en_man) == 1.0
    # Queries in non-Latin script or naming the language are left untouched.
    assert _language_mismatch_factor("tar chinese manpage", zh_man) == 1.0
    assert _language_mismatch_factor("日本の首都はどこですか？", {"url": "https://ja.wikipedia.org/wiki/東京", "title": "東京", "description": "日本の首都"}) == 1.0


def test_all_decision_providers_and_custom_endpoint():
    from sluice.config import DECISION_PROVIDERS, DECISION_SPECS, normalize_decision_url
    from sluice.ranking import _extract_choice_probabilities, decide_provider_probabilities

    for expected in (
        "gemini", "openrouter", "fastino", "nace", "subq", "liquid",
        "perplexity", "nvidia", "typesafe", "openai", "llamacpp", "custom",
    ):
        assert expected in DECISION_PROVIDERS
        assert expected in DECISION_SPECS

    # OpenAI list-of-objects probabilities format (previously returned None!).
    openai_payload = {
        "answers": [{
            "name": "provider",
            "type": "choice",
            "probabilities": [
                {"value": "exa", "probability": 0.72},
                {"value": "brave", "probability": 0.28},
            ],
        }]
    }
    assert _extract_choice_probabilities(openai_payload, {"exa", "brave"}) == {
        "exa": 0.72, "brave": 0.28
    }

    # Custom URL normalization requires https:// for remote hosts, restricts plaintext http://
    # to loopback/private LAN IPs, and rejects metadata/link-local/unspecified/credentials/queries.
    assert normalize_decision_url("https://gateway.example.com/v1/systemone")[1] == ""
    assert normalize_decision_url("http://127.0.0.1:9931")[1] == ""
    assert normalize_decision_url("http://localhost:8080/v1/systemone")[1] == ""
    assert normalize_decision_url("http://[::1]:8080/v1/systemone")[1] == ""
    assert normalize_decision_url("http://192.168.1.50:8080/v1/systemone")[1] == ""
    assert normalize_decision_url("http://10.0.0.5:8080/v1/systemone")[1] == ""
    assert normalize_decision_url("http://gateway.example.com/v1/systemone")[1] != ""
    assert normalize_decision_url("http://169.254.169.254/latest/meta-data")[1] != ""
    assert normalize_decision_url("https://169.254.169.254/v1/systemone")[1] != ""
    assert normalize_decision_url("http://metadata.google.internal/v1/systemone")[1] != ""
    assert normalize_decision_url("https://metadata.google.internal/v1/systemone")[1] != ""
    assert normalize_decision_url("http://0.0.0.0:8080/v1/systemone")[1] != ""
    assert normalize_decision_url("ftp://bad.example.com")[1] != ""
    assert normalize_decision_url("https://u:***@bad.example.com")[1] != ""
    assert normalize_decision_url("https://bad.example.com?k=v")[1] != ""

    # Fastino uses X-API-Key header; OpenRouter/Nace/SubQ/Liquid/Perplexity/NVIDIA use Bearer.
    seen = []
    def handler(req: httpx.Request) -> httpx.Response:
        seen.append((str(req.url), dict(req.headers), json.loads(req.content)))
        if str(req.url).endswith("/decisions") and "openai" in str(req.url):
            return httpx.Response(200, json=openai_payload)
        return httpx.Response(200, json={"answers": {"provider": {"probabilities": {"exa": 0.6, "brave": 0.4}}}})

    opts = {"exa": "docs", "brave": "news"}
    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        for prov, env, header_key, expected_host in (
            ("openrouter", "OPENROUTER_API_KEY", "authorization", "openrouter.ai"),
            ("fastino", "FASTINO_API_KEY", "x-api-key", "api.fastino.ai"),
            ("nace", "NACE_API_KEY", "authorization", "console.nace.ai"),
            ("subq", "SUBQ_API_KEY", "authorization", "api.subq.ai"),
            ("liquid", "LIQUID_API_KEY", "authorization", "api.liquid.ai"),
            ("perplexity", "PERPLEXITY_API_KEY", "authorization", "api.perplexity.ai"),
            ("nvidia", "NVIDIA_API_KEY", "authorization", "integrate.api.nvidia.com"),
            ("openai", "OPENAI_API_KEY", "authorization", "api.openai.com"),
        ):
            res = decide_provider_probabilities("test", opts, provider=prov, settings={env: "k"}, client=client)
            assert res is not None and res["exa"] > res["brave"]
            assert expected_host in seen[-1][0]
            assert header_key in {k.lower() for k in seen[-1][1]}

        # Custom endpoint auto-appends /v1/systemone and respects explicit /v1/decisions openai format.
        c1 = decide_provider_probabilities(
            "test", opts, provider="custom",
            settings={"decision_model_base_url": "https://my-gw.example.com", "decision_model": "koa-1", "CUSTOM_DECISION_API_KEY": "ck"},
            client=client,
        )
        assert c1 == {"exa": 0.6, "brave": 0.4}
        assert seen[-1][0] == "https://my-gw.example.com/v1/systemone"
        assert seen[-1][2]["model"] == "koa-1"
        assert "state" in seen[-1][2]

        c2 = decide_provider_probabilities(
            "test", opts, provider="custom",
            settings={"decision_model_base_url": "https://my-gw.example.com/v1/decisions", "decision_model_format": "openai"},
            client=client,
        )
        assert c2 == {"exa": 0.6, "brave": 0.4}
        assert seen[-1][0] == "https://my-gw.example.com/v1/decisions"
        assert isinstance(seen[-1][2]["questions"], list)

    # Custom decision requests disable redirects so Bearer headers never follow bounces.
    class _NoRedirectClient:
        def __init__(self):
            self.kwargs = None
        def post(self, _url, **kwargs):
            self.kwargs = kwargs
            return httpx.Response(302, headers={"location": "http://169.254.169.254/"})

    nrc = _NoRedirectClient()
    assert decide_provider_probabilities(
        "test", opts, provider="custom",
        settings={"decision_model_base_url": "https://my-gw.example.com", "CUSTOM_DECISION_API_KEY": "ck"},
        client=nrc,
    ) is None
    assert nrc.kwargs["follow_redirects"] is False
