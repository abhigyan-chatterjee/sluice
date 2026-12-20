"""Compound/comparison coverage guidance and bounded both-facets preference.

Covers the Gemini choice and Gemini Flash rerankers only: simple queries,
authority ordering, history penalties and fallbacks must be unaffected.
"""

from __future__ import annotations

import json

import httpx
import pytest

from sluice.ranking import (
    _RELEVANCE_GUIDANCE,
    _SOURCE_GUIDANCE,
    _compound_coverage,
    _compound_facets,
    rerank_results,
)

_SETTINGS = {"GEMINI_API_KEY": "k"}
_COMPARISON_QUERY = "compare zstd vs lz4 compression speed"


def _comparison_rows():
    return [
        {
            "url": "https://single.example/zstd",
            "title": "Official Zstd documentation",
            "description": "Zstd compression speed details with benchmarks.",
            "rrf_score": 0.03,
        },
        {
            "url": "https://both.example/compare",
            "title": "Zstd vs Lz4 comparison",
            "description": "Zstd and lz4 compression speed compared side by side.",
            "rrf_score": 0.03,
        },
    ]


def _choice_client(probabilities, captured=None):
    def handler(request):
        if captured is not None:
            captured.append(json.loads(request.content))
        return httpx.Response(
            200, json={"answers": {"best": {"probabilities": probabilities}}}
        )

    return httpx.Client(transport=httpx.MockTransport(handler))


def _flash_client(order, captured=None):
    def handler(request):
        if captured is not None:
            body = json.loads(request.content)
            captured.append(body["contents"][0]["parts"][0]["text"])
        payload = {"candidates": [{"content": {"parts": [{"text": json.dumps({"order": order})}]}}]}
        return httpx.Response(200, json=payload)

    return httpx.Client(transport=httpx.MockTransport(handler))


@pytest.mark.parametrize(
    "query,expected",
    [
        ("compare zstd vs lz4", ({"zstd"}, {"lz4"})),
        ("zstd versus lz4", ({"zstd"}, {"lz4"})),
        (
            "compare zstd vs lz4 compression speed",
            ({"zstd"}, {"lz4"}),
        ),
        (
            "what is the difference between python and ruby",
            ({"python"}, {"ruby"}),
        ),
        (
            "how does rain form and why does snow fall",
            ({"rain"}, {"snow"}),
        ),
        ("fastapi tutorial guide", None),
        ("zstd compression speed", None),
        ("python vs python", None),
        ("Windows 10 vs Windows 11", ({"10"}, {"11"})),
        ("compare Windows 10 and Windows 11", ({"10"}, {"11"})),
    ],
)
def test_compound_facet_extraction(query, expected):
    assert _compound_facets(query) == expected


def test_compound_coverage_is_zero_for_single_facet_rows():
    facets = _compound_facets(_COMPARISON_QUERY)
    rows = _comparison_rows()
    assert _compound_coverage(facets, rows[0]) == 0.0
    assert _compound_coverage(facets, rows[1]) == 1.0
    # Shared topic words alone do not cover a subject; both subject heads do.
    both_subjects = {"url": "https://x.example/", "title": "Zstd vs Lz4", "description": "Names only."}
    assert _compound_coverage(facets, both_subjects) == 1.0


def test_choice_prompt_adds_coverage_guidance_only_for_compound_queries():
    captured = []
    rows = _comparison_rows()
    rerank_results(
        _COMPARISON_QUERY, rows, mode="gemini_choice", settings=_SETTINGS,
        client=_choice_client({"r0": 0.5, "r1": 0.5}, captured),
    )
    q_obj = captured[0]["questions"].get("ans") or captured[0]["questions"]["best"]
    instructions = q_obj["instructions"]
    assert "Ignore source prestige" in instructions  # authority handled as separate trust question
    assert "trust" in captured[0]["questions"]
    assert "cover both facets" in instructions
    assert "only one facet" in instructions

    captured.clear()
    rerank_results(
        "zstd compression speed", rows, mode="gemini_choice", settings=_SETTINGS,
        client=_choice_client({"r0": 0.5, "r1": 0.5}, captured),
    )
    q_simple = captured[0]["questions"].get("ans") or captured[0]["questions"]["best"]
    assert q_simple["instructions"] == _RELEVANCE_GUIDANCE


def test_flash_prompt_adds_coverage_guidance_only_for_compound_queries():
    captured = []
    rows = _comparison_rows()
    rerank_results(
        _COMPARISON_QUERY, rows, mode="gemini", settings=_SETTINGS,
        client=_flash_client([0, 1], captured),
    )
    assert "official documentation" in captured[0]
    assert "cover both facets" in captured[0]
    assert "only one facet" in captured[0]

    captured.clear()
    rerank_results(
        "zstd compression speed", rows, mode="gemini", settings=_SETTINGS,
        client=_flash_client([0, 1], captured),
    )
    assert captured[0].startswith(_SOURCE_GUIDANCE + " Rank")
    assert "cover both facets" not in captured[0]


def test_choice_both_facets_bonus_flips_a_close_call_before_truncation():
    rows = _comparison_rows()
    client = _choice_client({"r0": 0.51, "r1": 0.49})
    ranked = rerank_results(
        _COMPARISON_QUERY, rows, mode="gemini_choice", settings=_SETTINGS, client=client
    )
    assert ranked[0]["url"] == rows[1]["url"]
    assert ranked[0]["reranker"] == "gemini_choice"
    assert ranked[0]["reranker_probability"] == 0.49  # model score itself untouched
    # The compound bonus itself stays bounded (max +0.05); the total gap can
    # be larger now because evidence completeness and single-sided authority
    # attenuation both favour the page covering both facets.
    assert 0 < ranked[0]["rank_score"] - ranked[1]["rank_score"] <= 0.30

    top = rerank_results(
        _COMPARISON_QUERY, rows, mode="gemini_choice", settings=_SETTINGS,
        client=_choice_client({"r0": 0.51, "r1": 0.49}), limit=1,
    )
    assert [row["url"] for row in top] == [rows[1]["url"]]


def test_choice_bonus_does_not_overturn_a_clear_model_lead():
    rows = _comparison_rows()
    ranked = rerank_results(
        _COMPARISON_QUERY, rows, mode="gemini_choice", settings=_SETTINGS,
        client=_choice_client({"r0": 0.9, "r1": 0.1}),
    )
    # The clearly preferred (official, single-facet) result still wins.
    assert ranked[0]["url"] == rows[0]["url"]


def test_choice_compound_question_prefers_both_facets():
    rows = [
        {
            "url": "https://rain.example/form",
            "title": "Rain form explained",
            "description": "How rain clouds form droplets.",
            "rrf_score": 0.03,
        },
        {
            "url": "https://weather.example/rain-snow",
            "title": "Rain form and snow fall",
            "description": "Rain form in clouds and snow fall in winter.",
            "rrf_score": 0.03,
        },
    ]
    ranked = rerank_results(
        "how does rain form and why does snow fall", rows,
        mode="gemini_choice", settings=_SETTINGS,
        client=_choice_client({"r0": 0.51, "r1": 0.49}),
    )
    assert ranked[0]["url"] == rows[1]["url"]


def test_cookbook_query_attenuates_bare_manpage():
    rows = [
        {
            "url": "https://man7.org/linux/man-pages/man8/ss.8.html",
            "title": "ss(8) - Linux manual page",
            "description": "ss is used to dump socket statistics. Options -l listening, -t TCP, -p processes.",
            "rrf_score": 0.03,
        },
        {
            "url": "https://guide.example/ss-commands",
            "title": "Check listening TCP sockets with ss",
            "description": "Run ss -ltnp to list listening TCP sockets along with process names.",
            "rrf_score": 0.03,
        },
    ]
    ranked = rerank_results(
        "How do I check the listening TCP sockets with process names using ss on Linux?",
        rows,
        mode="gemini_choice",
        settings=_SETTINGS,
        client=_choice_client({"r0": 0.52, "r1": 0.48}),
    )
    assert ranked[0]["url"] == rows[1]["url"]


def test_simple_query_choice_ranking_is_unchanged():
    # No compound facets and no compound bonus for a simple query; the
    # multi-signal gemini_choice score still puts the Gemini favourite first.
    rows = _comparison_rows()
    ranked = rerank_results(
        "zstd compression speed", rows, mode="gemini_choice", settings=_SETTINGS,
        client=_choice_client({"r0": 0.51, "r1": 0.49}),
    )
    assert ranked[0]["url"] == rows[0]["url"]
    assert ranked[0]["rank_score"] > ranked[1]["rank_score"]
    assert ranked[0]["rank_score"] == pytest.approx(0.8451, abs=0.01)
    assert "source_authority" in ranked[0] and "evidence_completeness" in ranked[0]
    assert "compound" not in str(ranked[0])


def test_flash_both_facets_row_promoted_one_place_before_truncation():
    rows = _comparison_rows()
    top = rerank_results(
        _COMPARISON_QUERY, rows, mode="gemini", settings=_SETTINGS,
        client=_flash_client([0, 1]), limit=1,
    )
    assert [row["url"] for row in top] == [rows[1]["url"]]
    assert top[0]["reranker"] == "gemini"


def test_flash_promotion_is_bounded_to_one_position():
    rows = [
        {"url": "https://a.example/zstd", "title": "Zstd only", "description": "Zstd compression speed."},
        {"url": "https://b.example/lz4", "title": "Lz4 only", "description": "Lz4 compression speed."},
        {"url": "https://c.example/both", "title": "Zstd vs Lz4", "description": "Zstd and lz4 compression speed."},
        {"url": "https://d.example/other", "title": "Cooking", "description": "Pasta tomato basil recipes."},
    ]
    ranked = rerank_results(
        _COMPARISON_QUERY, rows, mode="gemini", settings=_SETTINGS,
        client=_flash_client([0, 1, 2, 3]),
    )
    # The both-facets row passes only the row immediately ahead of it.
    assert [row["url"] for row in ranked] == [
        rows[0]["url"], rows[2]["url"], rows[1]["url"], rows[3]["url"]
    ]


def test_flash_simple_query_order_is_unchanged():
    rows = _comparison_rows()
    ranked = rerank_results(
        "zstd compression speed", rows, mode="gemini", settings=_SETTINGS,
        client=_flash_client([0, 1]),
    )
    assert [row["url"] for row in ranked] == [rows[0]["url"], rows[1]["url"]]


def test_history_penalty_still_overrides_the_compound_bonus():
    rows = _comparison_rows()
    ranked = rerank_results(
        _COMPARISON_QUERY, rows, mode="gemini_choice", settings=_SETTINGS,
        client=_choice_client({"r0": 0.51, "r1": 0.49}),
        history={"both.example": "forbidden"},
    )
    assert ranked[0]["url"] == rows[0]["url"]
    assert ranked[1]["url"] == rows[1]["url"]
    assert ranked[1]["reranker_history_penalty"] == 0.4


@pytest.mark.parametrize("mode", ["gemini_choice", "gemini"])
def test_failed_gemini_ranking_falls_back_without_compound_preference(mode):
    rows = _comparison_rows()
    err = httpx.Client(
        transport=httpx.MockTransport(lambda req: httpx.Response(500, text="boom"))
    )
    ranked = rerank_results(
        _COMPARISON_QUERY, rows, mode=mode, settings=_SETTINGS, client=err
    )
    assert [row["url"] for row in ranked] == [rows[0]["url"], rows[1]["url"]]
    assert ranked[0]["reranker"] == "rrf"
    assert ranked[0]["reranker_fallback_reason"] == "http_500"
