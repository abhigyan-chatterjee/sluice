"""Retrieval-quality store tests: per-slot/per-intent stats, attribution, idempotence.

Semantics under test (see ``Store.record_retrieval`` in sluice/store.py):
- every retrieval counts as a call, including quality=0.0 failures with no URLs;
- stats cover only the bounded recent window (latest RETRIEVAL_WINDOW_CALLS calls per
  slot/intent within RETRIEVAL_WINDOW_SECONDS) and avg_quality is None when empty;
- readability credits every slot attributed under the URL's latest intent exactly once,
  duplicates (even with the opposite outcome) change nothing, and a fresh retrieval
  re-attributing the URL re-arms it;
- attributions expire after RETRIEVAL_ATTRIBUTION_TTL_SECONDS and URLs are stored only
  as SHA-256 hashes.
"""

from __future__ import annotations

import hashlib
import sqlite3
import threading
from concurrent.futures import ThreadPoolExecutor

import pytest

from sluice.store import (
    RETRIEVAL_ATTRIBUTION_TTL_SECONDS,
    RETRIEVAL_MAX_URLS_PER_CALL,
    RETRIEVAL_WINDOW_CALLS,
    RETRIEVAL_WINDOW_SECONDS,
    Store,
)

T0 = 1_700_000_000.0
URL = "https://example.com/some/article?x=secret-token-123"


def test_same_timestamp_reattribution_uses_latest_event(store):
    for intent in ('news', 'general', 'news'):
        store.record_retrieval('exa', intent, 1., [URL], now=T0)
    store.record_readability(URL, True, now=T0)
    assert store.retrieval_stats('exa', 'news', now=T0)['readable'] == 1
    assert store.retrieval_stats('exa', 'general', now=T0)['reads'] == 0


@pytest.fixture()
def store(tmp_path):
    s = Store(tmp_path / "sluice.db")
    try:
        yield s
    finally:
        s.close()


def zero():
    return {"calls": 0, "avg_quality": None, "reads": 0, "readable": 0}


# ── basics: calls, failures, isolation ────────────────────────────────────────────


def test_empty_stats_are_zero_dict_with_none_avg(store):
    assert store.retrieval_stats("exa", "news", now=T0) == zero()
    assert store.retrieval_stats("", "news", now=T0) == zero()
    assert set(store.retrieval_stats("exa", "news", now=T0)) == {
        "calls",
        "avg_quality",
        "reads",
        "readable",
    }


def test_calls_include_failures_and_avg_quality(store):
    store.record_retrieval("exa", "news", 1.0, [URL], now=T0)
    store.record_retrieval("exa", "news", 0.0, [], now=T0 + 1)  # failure: still a call
    stats = store.retrieval_stats("exa", "news", now=T0 + 2)
    assert stats["calls"] == 2
    assert stats["avg_quality"] == pytest.approx(0.5)
    assert stats["reads"] == 0
    assert stats["readable"] == 0


def test_isolation_by_slot_and_intent(store):
    store.record_retrieval("exa", "news", 1.0, [URL], now=T0)
    store.record_retrieval("brave", "news", 0.0, [], now=T0)
    store.record_retrieval("exa", "general", 0.25, [], now=T0)

    assert store.retrieval_stats("exa", "news", now=T0)["avg_quality"] == 1.0
    assert store.retrieval_stats("brave", "news", now=T0)["avg_quality"] == 0.0
    assert store.retrieval_stats("exa", "general", now=T0)["calls"] == 1
    assert store.retrieval_stats("exa", "docs", now=T0) == zero()
    # Slot is case-preserved; intent is normalised to lowercase.
    assert store.retrieval_stats("Exa", "news", now=T0) == zero()


def test_intent_is_normalised_and_slot_stripped(store):
    store.record_retrieval("  exa  ", " NEWS ", 0.8, [], now=T0)
    assert store.retrieval_stats("exa", "news", now=T0)["calls"] == 1
    assert store.retrieval_stats("exa", "News", now=T0)["calls"] == 1


def test_quality_is_clamped_and_invalid_values_rejected(store):
    store.record_retrieval("exa", "news", 1.4, [], now=T0)
    store.record_retrieval("exa", "news", -0.5, [], now=T0 + 1)
    stats = store.retrieval_stats("exa", "news", now=T0 + 2)
    assert stats["calls"] == 2
    assert stats["avg_quality"] == pytest.approx(0.5)  # clamped to 1.0 and 0.0

    for bad in (float("nan"), float("inf"), True, "high", None):
        with pytest.raises(ValueError):
            store.record_retrieval("exa", "news", bad, [], now=T0)  # type: ignore[arg-type]
    for bad_slot, bad_intent in (("", "news"), ("exa", ""), ("  ", "news"), (None, "news")):
        with pytest.raises(ValueError):
            store.record_retrieval(bad_slot, bad_intent, 0.5, [], now=T0)  # type: ignore[arg-type]
    # Rejected records left no trace.
    assert store.retrieval_stats("exa", "news", now=T0 + 2)["calls"] == 2


def test_urls_must_not_be_a_single_string(store):
    with pytest.raises(TypeError):
        store.record_retrieval("exa", "news", 1.0, URL, now=T0)  # type: ignore[arg-type]


# ── readability crediting ─────────────────────────────────────────────────────────


def test_readability_credits_all_slots_for_latest_intent(store):
    store.record_retrieval("exa", "news", 1.0, [URL], now=T0)
    store.record_retrieval("brave", "news", 1.0, [URL], now=T0 + 1)
    store.record_readability(URL, True, now=T0 + 2)

    for slot in ("exa", "brave"):
        stats = store.retrieval_stats(slot, "news", now=T0 + 3)
        assert stats["reads"] == 1
        assert stats["readable"] == 1


def test_readability_credits_only_the_latest_intent(store):
    store.record_retrieval("exa", "news", 1.0, [URL], now=T0)
    store.record_retrieval("brave", "news", 1.0, [URL], now=T0 + 1)
    store.record_retrieval("tavily", "general", 1.0, [URL], now=T0 + 2)  # latest intent
    store.record_readability(URL, True, now=T0 + 3)

    assert store.retrieval_stats("tavily", "general", now=T0 + 4)["reads"] == 1
    assert store.retrieval_stats("exa", "news", now=T0 + 4)["reads"] == 0
    assert store.retrieval_stats("brave", "news", now=T0 + 4)["reads"] == 0
    # The older attributions were consumed too: a duplicate record credits nobody else.
    store.record_readability(URL, True, now=T0 + 5)
    assert store.retrieval_stats("exa", "news", now=T0 + 6)["reads"] == 0


def test_latest_intent_tie_broken_by_insertion_order(store):
    store.record_retrieval("exa", "news", 1.0, [URL], now=T0)
    store.record_retrieval("exa", "general", 1.0, [URL], now=T0)  # same stamp, inserted later
    store.record_readability(URL, True, now=T0 + 1)

    assert store.retrieval_stats("exa", "general", now=T0 + 2)["reads"] == 1
    assert store.retrieval_stats("exa", "news", now=T0 + 2)["reads"] == 0


def test_unreadable_counts_as_read_but_not_readable(store):
    store.record_retrieval("exa", "docs", 1.0, [URL], now=T0)
    store.record_readability(URL, False, now=T0 + 1)
    stats = store.retrieval_stats("exa", "docs", now=T0 + 2)
    assert stats["reads"] == 1
    assert stats["readable"] == 0


def test_readability_is_idempotent_and_first_outcome_wins(store):
    store.record_retrieval("exa", "news", 1.0, [URL], now=T0)
    store.record_readability(URL, True, now=T0 + 1)
    store.record_readability(URL, True, now=T0 + 2)
    store.record_readability(URL, False, now=T0 + 3)  # opposite duplicate: no-op
    stats = store.retrieval_stats("exa", "news", now=T0 + 4)
    assert (stats["reads"], stats["readable"]) == (1, 1)


def test_unreadable_first_outcome_also_wins(store):
    store.record_retrieval("exa", "news", 1.0, [URL], now=T0)
    store.record_readability(URL, False, now=T0 + 1)
    store.record_readability(URL, True, now=T0 + 2)
    stats = store.retrieval_stats("exa", "news", now=T0 + 3)
    assert (stats["reads"], stats["readable"]) == (1, 0)


def test_reattribution_rearms_readability(store):
    store.record_retrieval("exa", "news", 1.0, [URL], now=T0)
    store.record_readability(URL, True, now=T0 + 1)
    store.record_retrieval("exa", "news", 1.0, [URL], now=T0 + 2)  # fresh attribution
    store.record_readability(URL, False, now=T0 + 3)
    stats = store.retrieval_stats("exa", "news", now=T0 + 4)
    assert stats["calls"] == 2
    assert (stats["reads"], stats["readable"]) == (2, 1)


def test_same_slot_intent_reattributed_before_read_credits_once(store):
    store.record_retrieval("exa", "news", 1.0, [URL], now=T0)
    store.record_retrieval("exa", "news", 0.5, [URL], now=T0 + 1)
    store.record_readability(URL, True, now=T0 + 2)
    stats = store.retrieval_stats("exa", "news", now=T0 + 3)
    assert stats["calls"] == 2
    assert (stats["reads"], stats["readable"]) == (1, 1)


def test_unknown_url_readability_is_noop(store):
    store.record_retrieval("exa", "news", 1.0, [URL], now=T0)
    store.record_readability("https://never-seen.example/x", True, now=T0 + 1)
    assert store.retrieval_stats("exa", "news", now=T0 + 2)["reads"] == 0


def test_readability_validation(store):
    store.record_retrieval("exa", "news", 1.0, [URL], now=T0)
    with pytest.raises(TypeError):
        store.record_readability(URL, 1, now=T0 + 1)  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        store.record_readability("   ", True, now=T0 + 1)
    assert store.retrieval_stats("exa", "news", now=T0 + 2)["reads"] == 0


def test_url_whitespace_is_stripped_before_hashing(store):
    store.record_retrieval("exa", "news", 1.0, [f"  {URL}  "], now=T0)
    store.record_readability(URL, True, now=T0 + 1)
    assert store.retrieval_stats("exa", "news", now=T0 + 2)["readable"] == 1


def test_url_cap_and_junk_entries(store):
    urls = [f"https://example.com/p{i}" for i in range(RETRIEVAL_MAX_URLS_PER_CALL + 10)]
    # Junk entries (empty / non-string) are skipped without consuming cap slots.
    store.record_retrieval("exa", "news", 1.0, ["", None] + urls + [urls[0]], now=T0)  # type: ignore[list-item]
    store.record_readability(urls[-1], True, now=T0 + 1)
    assert store.retrieval_stats("exa", "news", now=T0 + 2)["reads"] == 0
    store.record_readability(urls[0], True, now=T0 + 3)
    assert store.retrieval_stats("exa", "news", now=T0 + 4)["reads"] == 1


# ── expiry and the bounded window ─────────────────────────────────────────────────


def test_attribution_expiry_boundary(store):
    url_a, url_b = "https://example.com/a", "https://example.com/b"
    store.record_retrieval("exa", "news", 1.0, [url_a], now=T0)
    store.record_retrieval("brave", "news", 1.0, [url_b], now=T0)

    store.record_readability(url_a, True, now=T0 + RETRIEVAL_ATTRIBUTION_TTL_SECONDS - 1)
    assert store.retrieval_stats("exa", "news", now=T0)["reads"] == 1

    # At exactly expires_at the attribution is already dead.
    store.record_readability(url_b, True, now=T0 + RETRIEVAL_ATTRIBUTION_TTL_SECONDS)
    assert store.retrieval_stats("brave", "news", now=T0)["reads"] == 0


def test_stats_window_expiry(store):
    store.record_retrieval("exa", "news", 1.0, [URL], now=T0)
    store.record_readability(URL, True, now=T0 + 10)

    inside = store.retrieval_stats("exa", "news", now=T0 + RETRIEVAL_WINDOW_SECONDS)
    assert inside["calls"] == 1  # window boundary is inclusive

    outside = store.retrieval_stats("exa", "news", now=T0 + RETRIEVAL_WINDOW_SECONDS + 1)
    assert outside == zero()


def test_bounded_window_keeps_only_latest_calls(store):
    for i in range(5):
        store.record_retrieval("exa", "news", 0.0, [], now=T0 + i)
    for i in range(RETRIEVAL_WINDOW_CALLS):
        store.record_retrieval("exa", "news", 1.0, [], now=T0 + 100 + i)

    stats = store.retrieval_stats("exa", "news", now=T0 + 1000)
    assert stats["calls"] == RETRIEVAL_WINDOW_CALLS
    assert stats["avg_quality"] == pytest.approx(1.0)  # the five 0.0 failures fell out
    # Physically pruned too, not just hidden by the query.
    count = store._conn.execute(
        "SELECT COUNT(*) AS n FROM retrieval_events WHERE slot = 'exa' AND intent = 'news'"
    ).fetchone()["n"]
    assert count == RETRIEVAL_WINDOW_CALLS


def test_credit_leaves_window_with_its_event(store):
    store.record_retrieval("exa", "news", 1.0, [URL], now=T0)
    store.record_readability(URL, True, now=T0 + 1)
    for i in range(RETRIEVAL_WINDOW_CALLS):
        store.record_retrieval("exa", "news", 1.0, [], now=T0 + 10 + i)

    stats = store.retrieval_stats("exa", "news", now=T0 + 500)
    assert stats["calls"] == RETRIEVAL_WINDOW_CALLS
    assert (stats["reads"], stats["readable"]) == (0, 0)


# ── persistence, privacy, migration ───────────────────────────────────────────────


def test_persistence_across_reopen(tmp_path):
    path = tmp_path / "sluice.db"
    first = Store(path)
    first.record_retrieval("exa", "news", 0.75, [URL], now=T0)
    first.close()

    second = Store(path)
    try:
        stats = second.retrieval_stats("exa", "news", now=T0 + 1)
        assert stats["calls"] == 1
        assert stats["avg_quality"] == pytest.approx(0.75)
        # Attribution recorded before the restart still credits after it.
        second.record_readability(URL, True, now=T0 + 2)
        assert second.retrieval_stats("exa", "news", now=T0 + 3)["readable"] == 1
    finally:
        second.close()


def test_no_raw_url_stored_only_sha256_hash(store):
    store.record_retrieval("exa", "news", 1.0, [URL], now=T0)
    store.record_readability(URL, True, now=T0 + 1)

    expected = hashlib.sha256(URL.encode("utf-8")).hexdigest()
    seen_hashes = set()
    for table in ("retrieval_events", "retrieval_attributions", "retrieval_credits"):
        rows = store._conn.execute(f"SELECT * FROM {table}").fetchall()
        assert URL not in repr([dict(r) for r in rows])
        assert "secret-token-123" not in repr([dict(r) for r in rows])
        for row in rows:
            if "url_hash" in row.keys():
                seen_hashes.add(row["url_hash"])
    assert seen_hashes == {expected}
    assert len(expected) == 64


def test_old_db_without_retrieval_tables_migrates(tmp_path):
    path = tmp_path / "sluice.db"
    old = Store(path)
    old.cache_put("ns", "k", {"v": 1}, 3600, now=T0)
    old.record_success("exa", now=T0)
    old.close()

    # Simulate a pre-existing database created before these tables existed.
    conn = sqlite3.connect(str(path))
    for table in ("retrieval_credits", "retrieval_attributions", "retrieval_events"):
        conn.execute(f"DROP TABLE {table}")
    conn.commit()
    conn.close()

    migrated = Store(path)
    try:
        assert {"retrieval_events", "retrieval_attributions", "retrieval_credits"} <= set(
            migrated.table_names()
        )
        assert migrated.cache_get("ns", "k", now=T0 + 1) == {"v": 1}  # old data intact
        assert migrated.backend_state("exa").calls == 1
        migrated.record_retrieval("exa", "news", 1.0, [URL], now=T0)
        migrated.record_readability(URL, True, now=T0 + 1)
        assert migrated.retrieval_stats("exa", "news", now=T0 + 2)["readable"] == 1
    finally:
        migrated.close()


# ── thread safety ─────────────────────────────────────────────────────────────────


def test_concurrent_recording_and_duplicate_reads(store):
    slot_count, calls_per_slot = 8, 20
    barrier = threading.Barrier(slot_count)

    def record_for_slot(index: int) -> None:
        slot = f"slot-{index}"
        barrier.wait(timeout=10)
        for i in range(calls_per_slot):
            store.record_retrieval(slot, "news", 1.0, [URL], now=T0 + i)

    with ThreadPoolExecutor(max_workers=slot_count) as pool:
        list(pool.map(record_for_slot, range(slot_count)))

    for index in range(slot_count):
        assert store.retrieval_stats(f"slot-{index}", "news", now=T0 + 100)["calls"] == calls_per_slot

    # The same readability outcome fired concurrently from many threads credits once each.
    def read(_: int) -> None:
        store.record_readability(URL, True, now=T0 + 200)

    with ThreadPoolExecutor(max_workers=slot_count) as pool:
        list(pool.map(read, range(slot_count * 4)))

    for index in range(slot_count):
        stats = store.retrieval_stats(f"slot-{index}", "news", now=T0 + 300)
        assert (stats["reads"], stats["readable"]) == (1, 1)


# ── continuous learning: provider outcomes ────────────────────────────────────────


def zero_learning():
    return {
        "calls": 0,
        "avg_quality": None,
        "reads": 0,
        "readable": 0,
        "outcome_calls": 0,
        "ok_calls": 0,
        "avg_relevance": None,
        "avg_authority": None,
        "avg_completeness": None,
        "avg_unique_urls": None,
        "avg_unique_auth_domains": None,
        "avg_overlap": None,
        "avg_top_k_contrib": None,
        "alpha": 1.0,
        "beta": 1.0,
    }


def _outcome(store, slot="exa", intent="news", at=T0, **kwargs):
    kwargs.setdefault("relevance", 0.8)
    kwargs.setdefault("authority", 0.6)
    kwargs.setdefault("completeness", 1.0)
    store.record_provider_outcome(slot, intent, now=at, **kwargs)


def test_learning_stats_empty_and_unknown_are_zero_dict(store):
    assert store.learning_stats("exa", "news", now=T0) == zero_learning()
    assert store.learning_stats("", "news", now=T0) == zero_learning()
    assert store.learning_stats("exa", "", now=T0) == zero_learning()
    assert store.learning_stats("  ", "news", now=T0) == zero_learning()
    assert store.learning_stats(None, "news", now=T0) == zero_learning()  # type: ignore[arg-type]
    assert set(store.learning_stats("exa", "news", now=T0)) == set(zero_learning())


def test_provider_outcome_recording_and_averages(store):
    _outcome(
        store,
        relevance=0.8,
        authority=0.6,
        completeness=1.0,
        unique_urls=10,
        unique_auth_domains=4,
        overlap_ratio=0.2,
        top_k_contrib=0.5,
        at=T0,
    )
    _outcome(
        store,
        relevance=0.4,
        authority=0.2,
        completeness=0.5,
        unique_urls=6,
        unique_auth_domains=2,
        overlap_ratio=0.4,
        top_k_contrib=0.25,
        at=T0 + 1,
    )
    stats = store.learning_stats("exa", "news", now=T0 + 2)
    assert stats["outcome_calls"] == 2
    assert stats["ok_calls"] == 2
    assert stats["avg_relevance"] == pytest.approx(0.6)
    assert stats["avg_authority"] == pytest.approx(0.4)
    assert stats["avg_completeness"] == pytest.approx(0.75)
    assert stats["avg_unique_urls"] == pytest.approx(8.0)
    assert stats["avg_unique_auth_domains"] == pytest.approx(3.0)
    assert stats["avg_overlap"] == pytest.approx(0.3)
    assert stats["avg_top_k_contrib"] == pytest.approx(0.375)
    # No retrieval events recorded: retrieval half stays zero.
    assert (stats["calls"], stats["avg_quality"], stats["reads"], stats["readable"]) == (
        0,
        None,
        0,
        0,
    )


def test_provider_outcome_defaults_are_zero(store):
    store.record_provider_outcome("exa", "news", relevance=0.5, authority=0.5, completeness=0.5, now=T0)
    stats = store.learning_stats("exa", "news", now=T0)
    assert stats["outcome_calls"] == 1 and stats["ok_calls"] == 1  # ok defaults True
    assert stats["avg_unique_urls"] == 0.0
    assert stats["avg_unique_auth_domains"] == 0.0
    assert stats["avg_overlap"] == 0.0
    assert stats["avg_top_k_contrib"] == 0.0


def test_provider_outcome_isolation_and_normalisation(store):
    _outcome(store, slot="  exa  ", intent=" NEWS ", relevance=1.0, authority=1.0, completeness=1.0)
    _outcome(store, slot="brave", intent="news", relevance=0.0, authority=0.0, completeness=0.0)
    _outcome(store, slot="exa", intent="docs", relevance=0.5, authority=0.5, completeness=0.5)

    assert store.learning_stats("exa", "news", now=T0)["avg_relevance"] == 1.0
    assert store.learning_stats("exa", "News", now=T0)["outcome_calls"] == 1
    assert store.learning_stats("brave", "news", now=T0)["avg_relevance"] == 0.0
    assert store.learning_stats("exa", "docs", now=T0)["outcome_calls"] == 1
    # Slot is case-preserved, as with retrieval_stats.
    assert store.learning_stats("Exa", "news", now=T0) == zero_learning()


def test_provider_outcome_clamping_and_validation(store):
    _outcome(
        store,
        relevance=1.4,
        authority=-0.5,
        completeness=2.0,
        unique_urls=-3,
        unique_auth_domains=-1,
        overlap_ratio=7.5,
        top_k_contrib=-2.0,
    )
    stats = store.learning_stats("exa", "news", now=T0)
    assert stats["avg_relevance"] == 1.0
    assert stats["avg_authority"] == 0.0
    assert stats["avg_completeness"] == 1.0
    assert stats["avg_unique_urls"] == 0.0
    assert stats["avg_unique_auth_domains"] == 0.0
    assert stats["avg_overlap"] == 1.0
    assert stats["avg_top_k_contrib"] == 0.0

    for bad in (float("nan"), float("inf"), float("-inf"), True, "high", None):
        with pytest.raises(ValueError):
            _outcome(store, relevance=bad)  # type: ignore[arg-type]
    for field in ("unique_urls", "unique_auth_domains"):
        with pytest.raises(ValueError):
            _outcome(store, **{field: float("nan")})
        with pytest.raises(ValueError):
            _outcome(store, **{field: "many"})  # type: ignore[arg-type]
    for bad_slot, bad_intent in (("", "news"), ("exa", ""), ("  ", "news"), (None, "news")):
        with pytest.raises(ValueError):
            _outcome(store, slot=bad_slot, intent=bad_intent)  # type: ignore[arg-type]
    # Rejected records left no trace.
    assert store.learning_stats("exa", "news", now=T0)["outcome_calls"] == 1


def test_learning_stats_combines_retrieval_stats(store):
    store.record_retrieval("exa", "news", 1.0, [URL], now=T0)
    store.record_retrieval("exa", "news", 0.0, [], now=T0 + 1)  # failed retrieval still a call
    store.record_readability(URL, True, now=T0 + 2)
    _outcome(store, relevance=0.8, authority=0.6, completeness=1.0, at=T0 + 3)

    stats = store.learning_stats("exa", "news", now=T0 + 4)
    assert stats["calls"] == 2
    assert stats["avg_quality"] == pytest.approx(0.5)
    assert stats["reads"] == 1 and stats["readable"] == 1
    assert stats["outcome_calls"] == 1 and stats["ok_calls"] == 1


def test_beta_posterior_math_over_ok_rows(store):
    # Perfect ok row: reward 1.0 -> alpha 2, beta 1.
    _outcome(store, relevance=1.0, authority=1.0, completeness=1.0, at=T0)
    stats = store.learning_stats("exa", "news", now=T0)
    assert stats["alpha"] == 2.0
    assert stats["beta"] == 1.0

    # Zero-reward ok row: alpha unchanged, beta grows by a full count.
    _outcome(store, relevance=0.0, authority=0.0, completeness=0.0, at=T0 + 1)
    stats = store.learning_stats("exa", "news", now=T0 + 2)
    assert stats["alpha"] == 2.0  # 1 + (1.0 + 0.0)
    assert stats["beta"] == 2.0  # 1 + max(0, 2 - 1.0)


def test_beta_reward_weights(store):
    # reward = 0.45*0.8 + 0.30*0.6 + 0.25*1.0 = 0.36 + 0.18 + 0.25 = 0.79
    _outcome(store, relevance=0.8, authority=0.6, completeness=1.0, at=T0)
    stats = store.learning_stats("exa", "news", now=T0)
    assert stats["alpha"] == pytest.approx(1.79)
    assert stats["beta"] == pytest.approx(1.21)


def test_failed_outcome_does_not_feed_beta(store):
    """ok=False is operational failure, kept out of the quality posterior."""
    _outcome(store, relevance=0.8, authority=0.6, completeness=1.0, at=T0)  # ok, reward 0.79
    _outcome(
        store,
        relevance=1.0,
        authority=1.0,
        completeness=1.0,
        ok=False,
        at=T0 + 1,
    )
    stats = store.learning_stats("exa", "news", now=T0 + 2)
    assert stats["outcome_calls"] == 2
    assert stats["ok_calls"] == 1
    # Averages cover all outcome rows...
    assert stats["avg_relevance"] == pytest.approx(0.9)
    # ...but alpha/beta use only the ok row: the failed perfect row earns nothing
    # and costs nothing.
    assert stats["alpha"] == pytest.approx(1.79)
    assert stats["beta"] == pytest.approx(1.21)


def test_outcomes_separate_from_operational_health(store):
    _outcome(store, relevance=0.0, authority=0.0, completeness=0.0, ok=False, at=T0)
    # A failed outcome is not a backend failure: no usage, no circuit damage.
    state = store.backend_state("exa")
    assert state.calls == 0 and state.failures == 0 and state.consecutive_failures == 0

    store.record_failure("exa", error="boom", now=T0 + 1)
    after = store.learning_stats("exa", "news", now=T0 + 2)
    assert after["alpha"] == 1.0 and after["beta"] == 1.0  # operational failure: no quality signal
    # ...and the failure shows up only in operational health, not learning quality.
    assert store.backend_state("exa").failures == 1


def test_outcome_window_expiry(store):
    _outcome(store, at=T0)
    inside = store.learning_stats("exa", "news", now=T0 + RETRIEVAL_WINDOW_SECONDS)
    assert inside["outcome_calls"] == 1  # boundary inclusive, like retrieval_stats
    outside = store.learning_stats("exa", "news", now=T0 + RETRIEVAL_WINDOW_SECONDS + 1)
    assert outside == zero_learning()


def test_outcome_bounded_window_keeps_only_latest_calls(store):
    for i in range(5):
        _outcome(store, relevance=0.0, authority=0.0, completeness=0.0, at=T0 + i)
    for i in range(RETRIEVAL_WINDOW_CALLS):
        _outcome(store, relevance=1.0, authority=1.0, completeness=1.0, at=T0 + 100 + i)

    stats = store.learning_stats("exa", "news", now=T0 + 1000)
    assert stats["outcome_calls"] == RETRIEVAL_WINDOW_CALLS
    assert stats["avg_relevance"] == pytest.approx(1.0)
    assert stats["alpha"] == pytest.approx(1.0 + RETRIEVAL_WINDOW_CALLS)
    assert stats["beta"] == 1.0
    count = store._conn.execute(
        "SELECT COUNT(*) AS n FROM provider_outcomes WHERE slot = 'exa' AND intent = 'news'"
    ).fetchone()["n"]
    assert count == RETRIEVAL_WINDOW_CALLS  # physically pruned, not just hidden


def test_outcome_prune_on_write_drops_expired_rows(store):
    _outcome(store, at=T0)
    _outcome(store, at=T0 + RETRIEVAL_WINDOW_SECONDS + 10)
    count = store._conn.execute(
        "SELECT COUNT(*) AS n FROM provider_outcomes WHERE slot = 'exa' AND intent = 'news'"
    ).fetchone()["n"]
    assert count == 1
    assert store.learning_stats("exa", "news", now=T0 + RETRIEVAL_WINDOW_SECONDS + 10)[
        "outcome_calls"
    ] == 1
    # The other (slot, intent) group is untouched by this prune -- and a fresh
    # group for the same slot keeps its own window.
    _outcome(store, intent="docs", at=T0 + RETRIEVAL_WINDOW_SECONDS + 10)
    assert store.learning_stats("exa", "docs", now=T0 + RETRIEVAL_WINDOW_SECONDS + 10)[
        "outcome_calls"
    ] == 1


# ── pairwise complementarity ──────────────────────────────────────────────────────


def _pair(store, a="brave", b="exa", intent="news", at=T0, **kwargs):
    kwargs.setdefault("overlap", 0.25)
    kwargs.setdefault("combined_quality", 0.9)
    store.record_pair_complementarity(a, b, intent, now=at, **kwargs)


def test_pair_stats_empty_and_unknown(store):
    stats = store.pair_stats("brave", "exa", "news", now=T0)
    assert stats == {
        "slot_a": "brave",
        "slot_b": "exa",
        "intent": "news",
        "co_runs": 0,
        "avg_overlap": None,
        "complementarity": None,
        "avg_combined_quality": None,
        "unique_a": 0,
        "unique_b": 0,
    }
    # Reversed query still canonicalises slot order in the zero dict.
    assert store.pair_stats("exa", "brave", "news", now=T0)["slot_a"] == "brave"
    assert store.pair_stats("exa", "brave", now=T0)["intent"] is None
    assert store.pair_stats("", "exa", "news", now=T0)["co_runs"] == 0
    assert store.pair_stats("exa", "exa", "news", now=T0)["co_runs"] == 0
    assert store.pair_stats("brave", "exa", "", now=T0)["co_runs"] == 0


def test_pair_canonical_ordering_a_b_vs_b_a(store):
    _pair(store, "brave", "exa", overlap=0.2, combined_quality=0.8, unique_a=3, unique_b=7)
    _pair(store, "exa", "brave", overlap=0.4, combined_quality=1.0, unique_a=5, unique_b=2, at=T0 + 1)
    # Second call passed exa first with unique_a belonging to exa; canonically
    # exa is slot_b, so its 5 lands in unique_b and brave's 2 in unique_a.

    forward = store.pair_stats("brave", "exa", "news", now=T0 + 2)
    reverse = store.pair_stats("exa", "brave", "news", now=T0 + 2)
    assert forward == reverse
    assert forward["slot_a"] == "brave" and forward["slot_b"] == "exa"
    assert forward["co_runs"] == 2
    assert forward["avg_overlap"] == pytest.approx(0.3)
    assert forward["complementarity"] == pytest.approx(0.7)
    assert forward["avg_combined_quality"] == pytest.approx(0.9)
    assert forward["unique_a"] == 5  # 3 (brave) + 2 (brave, swapped in)
    assert forward["unique_b"] == 12  # 7 (exa) + 5 (exa, swapped in)

    # Stored rows are canonical too.
    rows = store._conn.execute("SELECT slot_a, slot_b FROM provider_pairs").fetchall()
    assert {(r["slot_a"], r["slot_b"]) for r in rows} == {("brave", "exa")}


def test_pair_identical_slots_are_ignored(store):
    _pair(store, "exa", "exa")
    _pair(store, " exa ", "exa", at=T0 + 1)
    count = store._conn.execute("SELECT COUNT(*) AS n FROM provider_pairs").fetchone()["n"]
    assert count == 0
    assert store.pair_stats("exa", "exa", "news", now=T0 + 2)["co_runs"] == 0


def test_pair_clamping_and_validation(store):
    _pair(store, overlap=1.6, combined_quality=-0.4, unique_a=-9, unique_b=-1)
    stats = store.pair_stats("brave", "exa", "news", now=T0)
    assert stats["avg_overlap"] == 1.0
    assert stats["complementarity"] == 0.0
    assert stats["avg_combined_quality"] == 0.0
    assert stats["unique_a"] == 0 and stats["unique_b"] == 0

    for bad in (float("nan"), float("inf"), True, "high", None):
        with pytest.raises(ValueError):
            _pair(store, overlap=bad)  # type: ignore[arg-type]
        with pytest.raises(ValueError):
            _pair(store, combined_quality=bad)  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        _pair(store, unique_a=-float("inf"))
    for bad_a, bad_b, bad_intent in (("", "exa", "news"), ("brave", "", "news"), ("brave", "exa", "")):
        with pytest.raises(ValueError):
            store.record_pair_complementarity(
                bad_a, bad_b, bad_intent, overlap=0.5, combined_quality=0.5, now=T0
            )
    assert store.pair_stats("brave", "exa", "news", now=T0)["co_runs"] == 1


def test_pair_stats_intent_filter_and_aggregation(store):
    _pair(store, intent="news", overlap=0.0, combined_quality=1.0, unique_a=4, unique_b=6, at=T0)
    _pair(store, intent="docs", overlap=1.0, combined_quality=0.0, unique_a=1, unique_b=2, at=T0 + 1)

    news = store.pair_stats("brave", "exa", "NEWS", now=T0 + 2)
    assert news["intent"] == "news" and news["co_runs"] == 1
    assert news["complementarity"] == 1.0

    pooled = store.pair_stats("exa", "brave", now=T0 + 2)  # intent=None aggregates
    assert pooled["intent"] is None and pooled["co_runs"] == 2
    assert pooled["avg_overlap"] == pytest.approx(0.5)
    assert pooled["complementarity"] == pytest.approx(0.5)
    assert pooled["avg_combined_quality"] == pytest.approx(0.5)
    assert pooled["unique_a"] == 5 and pooled["unique_b"] == 8


def test_pair_window_expiry_and_pruning(store):
    _pair(store, at=T0)
    assert store.pair_stats("brave", "exa", "news", now=T0 + RETRIEVAL_WINDOW_SECONDS)[
        "co_runs"
    ] == 1
    assert store.pair_stats("brave", "exa", "news", now=T0 + RETRIEVAL_WINDOW_SECONDS + 1)[
        "co_runs"
    ] == 0

    for i in range(RETRIEVAL_WINDOW_CALLS + 5):
        _pair(store, overlap=0.0, combined_quality=1.0, at=T0 + 100 + i)
    stats = store.pair_stats("brave", "exa", "news", now=T0 + 1000)
    assert stats["co_runs"] == RETRIEVAL_WINDOW_CALLS
    count = store._conn.execute(
        "SELECT COUNT(*) AS n FROM provider_pairs "
        "WHERE slot_a = 'brave' AND slot_b = 'exa' AND intent = 'news'"
    ).fetchone()["n"]
    assert count == RETRIEVAL_WINDOW_CALLS


# ── complementarity_summary ───────────────────────────────────────────────────────


def test_complementarity_summary_empty(store):
    empty = {"providers": [], "pairs": [], "recommended_combos": []}
    assert store.complementarity_summary(now=T0) == empty
    assert store.complementarity_summary(intent="news", now=T0) == empty
    assert store.complementarity_summary(intent="", now=T0) == empty
    assert store.complementarity_summary(intent="  ", now=T0) == empty


def test_summary_providers_quality_and_readability(store):
    store.record_retrieval("exa", "news", 1.0, [URL], now=T0)
    url_b = "https://example.com/other-article"
    store.record_retrieval("exa", "news", 1.0, [url_b], now=T0 + 1)
    store.record_readability(URL, True, now=T0 + 2)
    store.record_readability(url_b, False, now=T0 + 3)
    _outcome(store, relevance=0.8, authority=0.6, completeness=1.0, at=T0 + 4)
    _outcome(store, slot="brave", relevance=0.4, authority=0.4, completeness=0.4, ok=False, at=T0 + 4)

    summary = store.complementarity_summary(intent="news", now=T0 + 5)
    assert set(summary) == {"providers", "pairs", "recommended_combos"}
    providers = {p["slot"]: p for p in summary["providers"]}
    assert set(providers) == {"exa", "brave"}

    exa = providers["exa"]
    assert set(exa) == {
        "slot",
        "calls",
        "ok_calls",
        "avg_relevance",
        "avg_authority",
        "avg_completeness",
        "avg_unique_urls",
        "avg_unique_auth_domains",
        "avg_overlap",
        "avg_top_k_contrib",
        "readability_rate",
        "quality_score",
        "reads",
        "readable",
    }
    assert exa["calls"] == 1 and exa["ok_calls"] == 1
    assert exa["quality_score"] == pytest.approx(0.25 * 0.6 + 0.15 * 0.8 + 0.05 * 1.0)
    assert exa["reads"] == 2 and exa["readable"] == 1
    assert exa["readability_rate"] == pytest.approx(0.5)

    brave = providers["brave"]
    assert brave["calls"] == 1 and brave["ok_calls"] == 0
    assert brave["quality_score"] is None
    assert brave["avg_relevance"] is None
    assert brave["avg_authority"] is None
    assert brave["avg_completeness"] is None
    assert brave["reads"] == 0 and brave["readable"] == 0
    assert brave["readability_rate"] is None


def test_summary_retrieval_only_provider_has_no_quality_score(store):
    store.record_retrieval("tavily", "news", 1.0, [URL], now=T0)
    store.record_readability(URL, True, now=T0 + 1)

    providers = store.complementarity_summary(intent="news", now=T0 + 2)["providers"]
    assert [p["slot"] for p in providers] == ["tavily"]
    (tavily,) = providers
    assert tavily["calls"] == 0 and tavily["ok_calls"] == 0
    assert tavily["avg_relevance"] is None
    assert tavily["quality_score"] is None
    assert tavily["reads"] == 1 and tavily["readable"] == 1
    assert tavily["readability_rate"] == 1.0


def test_summary_intent_filter_and_pooled_providers(store):
    _outcome(store, intent="news", relevance=1.0, authority=1.0, completeness=1.0, at=T0)
    _outcome(store, intent="docs", relevance=0.0, authority=0.0, completeness=0.0, at=T0 + 1)
    _pair(store, intent="news", overlap=0.0, combined_quality=1.0, at=T0 + 2)
    _pair(store, intent="docs", overlap=1.0, combined_quality=0.0, at=T0 + 3)

    news = store.complementarity_summary(intent="news", now=T0 + 4)
    assert news["providers"][0]["calls"] == 1
    assert news["providers"][0]["avg_relevance"] == 1.0
    assert news["pairs"][0]["intent"] == "news"
    assert news["pairs"][0]["co_runs"] == 1

    pooled = store.complementarity_summary(now=T0 + 4)
    assert pooled["providers"][0]["calls"] == 2
    assert pooled["providers"][0]["avg_relevance"] == pytest.approx(0.5)
    # _outcome() defaults top_k_contrib=0.0, so 0.55*0 + (0.25+0.15+0.05)*0.5 = 0.225.
    assert pooled["providers"][0]["quality_score"] == pytest.approx(0.225)
    assert pooled["pairs"][0]["intent"] is None
    assert pooled["pairs"][0]["co_runs"] == 2
    assert pooled["pairs"][0]["avg_overlap"] == pytest.approx(0.5)


def test_summary_pairs_score_and_recommended_combos(store):
    _pair(store, "brave", "exa", "news", overlap=0.25, combined_quality=0.9, unique_a=3, unique_b=7)
    summary = store.complementarity_summary(intent="news", now=T0)
    (pair,) = summary["pairs"]
    assert pair["slot_a"] == "brave" and pair["slot_b"] == "exa" and pair["intent"] == "news"
    assert pair["co_runs"] == 1
    assert pair["complementarity"] == pytest.approx(0.75)
    # score = 0.9 * (0.6 + 0.4 * 0.75) = 0.9 * 0.9
    assert pair["score"] == pytest.approx(0.81)
    assert pair["unique_a"] == 3 and pair["unique_b"] == 7
    assert summary["recommended_combos"] == summary["pairs"]


def test_summary_recommended_combos_top5_by_score(store):
    # Overlap 0 for all, so score == combined_quality; six pairs, top 5 win.
    cases = [
        ("s1", "s2", 0.9),
        ("s1", "s3", 0.8),
        ("s1", "s4", 0.7),
        ("s2", "s3", 0.6),
        ("s2", "s4", 0.5),
        ("s3", "s4", 0.4),
    ]
    for a, b, quality in cases:
        _pair(store, a, b, "news", overlap=0.0, combined_quality=quality)

    summary = store.complementarity_summary(intent="news", now=T0)
    assert len(summary["pairs"]) == 6
    recommended = summary["recommended_combos"]
    assert len(recommended) == 5
    assert [p["score"] for p in recommended] == pytest.approx([0.9, 0.8, 0.7, 0.6, 0.5])
    assert [(p["slot_a"], p["slot_b"]) for p in recommended] == [
        ("s1", "s2"),
        ("s1", "s3"),
        ("s1", "s4"),
        ("s2", "s3"),
        ("s2", "s4"),
    ]
    # High overlap is penalised: a perfect-but-identical pair scores only 0.6.
    _pair(store, "s9", "s8", "news", overlap=1.0, combined_quality=1.0, at=T0 + 1)
    penalised = store.complementarity_summary(intent="news", now=T0 + 2)["pairs"]
    (identical,) = [p for p in penalised if p["slot_a"] == "s8"]
    assert identical["complementarity"] == 0.0
    assert identical["score"] == pytest.approx(0.6)


def test_summary_respects_window(store):
    _outcome(store, at=T0)
    _pair(store, at=T0)
    later = T0 + RETRIEVAL_WINDOW_SECONDS + 1
    assert store.complementarity_summary(intent="news", now=later) == {
        "providers": [],
        "pairs": [],
        "recommended_combos": [],
    }


# ── persistence, privacy, migration ───────────────────────────────────────────────


def test_new_tables_exist_with_expected_columns(store):
    assert {"provider_outcomes", "provider_pairs"} <= set(store.table_names())
    outcome_cols = [
        r[1] for r in store._conn.execute("PRAGMA table_info(provider_outcomes)").fetchall()
    ]
    assert outcome_cols == [
        "id",
        "slot",
        "intent",
        "relevance",
        "authority",
        "completeness",
        "unique_urls",
        "unique_auth_domains",
        "overlap_ratio",
        "top_k_contrib",
        "ok",
        "at",
    ]
    pair_cols = [
        r[1] for r in store._conn.execute("PRAGMA table_info(provider_pairs)").fetchall()
    ]
    assert pair_cols == [
        "id",
        "slot_a",
        "slot_b",
        "intent",
        "overlap",
        "combined_quality",
        "unique_a",
        "unique_b",
        "at",
    ]


def test_no_raw_url_or_query_in_new_tables(store):
    store.record_retrieval("exa", "news", 1.0, [URL], now=T0)
    _outcome(store, at=T0 + 1)
    _pair(store, at=T0 + 1)
    for table in ("provider_outcomes", "provider_pairs"):
        rows = store._conn.execute(f"SELECT * FROM {table}").fetchall()
        assert rows
        blob = repr([dict(r) for r in rows])
        assert URL not in blob
        assert "secret-token-123" not in blob
        assert "some/article" not in blob


def test_outcomes_and_pairs_persist_across_reopen(tmp_path):
    path = tmp_path / "sluice.db"
    first = Store(path)
    first.record_provider_outcome(
        "exa", "news", relevance=0.8, authority=0.6, completeness=1.0, now=T0
    )
    first.record_pair_complementarity(
        "exa", "brave", "news", overlap=0.25, combined_quality=0.9, now=T0
    )
    first.close()

    second = Store(path)
    try:
        stats = second.learning_stats("exa", "news", now=T0 + 1)
        assert stats["outcome_calls"] == 1
        assert stats["alpha"] == pytest.approx(1.79)
        assert second.pair_stats("brave", "exa", "news", now=T0 + 1)["co_runs"] == 1
    finally:
        second.close()


def test_old_db_without_new_tables_migrates(tmp_path):
    path = tmp_path / "sluice.db"
    old = Store(path)
    old.cache_put("ns", "k", {"v": 1}, 3600, now=T0)
    old.record_retrieval("exa", "news", 0.75, [URL], now=T0)
    old.close()

    conn = sqlite3.connect(str(path))
    for table in ("provider_pairs", "provider_outcomes"):
        conn.execute(f"DROP TABLE {table}")
    conn.commit()
    conn.close()

    migrated = Store(path)
    try:
        assert {"provider_outcomes", "provider_pairs"} <= set(migrated.table_names())
        assert migrated.cache_get("ns", "k", now=T0 + 1) == {"v": 1}  # old data intact
        assert migrated.retrieval_stats("exa", "news", now=T0 + 1)["calls"] == 1
        migrated.record_provider_outcome(
            "exa", "news", relevance=1.0, authority=1.0, completeness=1.0, now=T0 + 2
        )
        migrated.record_pair_complementarity(
            "exa", "brave", "news", overlap=0.0, combined_quality=1.0, now=T0 + 2
        )
        assert migrated.learning_stats("exa", "news", now=T0 + 3)["alpha"] == 2.0
        assert migrated.pair_stats("brave", "exa", "news", now=T0 + 3)["complementarity"] == 1.0
    finally:
        migrated.close()
