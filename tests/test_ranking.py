"""Tests for Sluice's adaptive provider decision model, RRF fusion, and result re-rankers."""

from __future__ import annotations

import json

import httpx
import pytest

from sluice.ranking import (
    canonical_url,
    detect_intent,
    fuse_results,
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
    docs_exa = score_provider("exa", intent="docs", latency_ema_ms=200.0, recent_calls=10, recent_ok=10, avg_quality=0.9)
    docs_brave = score_provider("brave", intent="docs", latency_ema_ms=200.0, recent_calls=10, recent_ok=10, avg_quality=0.9)
    assert docs_exa["score"] > docs_brave["score"]

    news_brave = score_provider("brave", intent="news", latency_ema_ms=200.0, recent_calls=10, recent_ok=10, avg_quality=0.9)
    news_exa = score_provider("exa", intent="news", latency_ema_ms=200.0, recent_calls=10, recent_ok=10, avg_quality=0.9)
    assert news_brave["score"] > news_exa["score"]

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

    # Missing key / HTTP 500 falls back cleanly to local reranker without raising.
    err_client = httpx.Client(transport=httpx.MockTransport(lambda req: httpx.Response(500, text="boom")))
    fb = rerank_results("beta target", rows, mode=mode, settings=settings, client=err_client)
    assert fb[0]["url"] == "https://b.example/2"
    assert "reranker" not in fb[0]


def test_llamacpp_cross_encoder_reranker_and_fallback():
    rows = [
        {"url": "https://a.example/1", "title": "First", "description": "alpha", "position": 1},
        {"url": "https://b.example/2", "title": "Second", "description": "beta target", "position": 2},
    ]

    def ok_handler(request: httpx.Request) -> httpx.Response:
        assert str(request.url) == "http://127.0.0.1:9932/v1/rerank"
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
    assert fb[0]["url"] == "https://b.example/2"
    assert "reranker" not in fb[0]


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
def test_decision_model_result_reranking_and_auto_wiring(provider):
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

    # When reranker_mode is default "local" and decision_model_provider is active, it auto-wires!
    auto_res = rerank_results(
        "beta target",
        rows,
        mode="local",
        settings=settings,
        client=httpx.Client(transport=httpx.MockTransport(ok_handler)),
    )
    assert auto_res[0]["url"] == "https://b.example/2"
    assert auto_res[0]["reranker"] == f"decision:{provider}"

    # HTTP error falls back cleanly to local BM25 without raising.
    fb = rerank_results(
        "beta target",
        rows,
        mode="decision",
        settings=settings,
        client=httpx.Client(transport=httpx.MockTransport(lambda _r: httpx.Response(500))),
    )
    assert fb[0]["url"] == "https://b.example/2"
    assert "reranker" not in fb[0]
