"""Search path tests with local fixtures only."""
import time
from contextlib import nullcontext

import pytest

from sluice import quality


def test_neutral_priors_and_empirical_feedback():
    def score(v, intent='general', **stats):
        return quality.adjust(.70, v, intent, stats, 0.)
    # No hardcoded vendor preferences when observations are empty.
    assert score('brave') == score('example') == score('deepseek')
    assert score('parallel', 'research') == score('example', 'research')
    assert score('keenable', 'docs') == score('example', 'docs')
    # Learned outcome metrics move scores up/down regardless of vendor name.
    assert score('alpha', ok_calls=15, avg_relevance=0.95, avg_authority=0.90,
                 avg_completeness=0.90, avg_top_k_contrib=0.80) > score('alpha')
    assert score('alpha', ok_calls=15, avg_relevance=0.15, avg_authority=0.20,
                 avg_completeness=0.20, avg_top_k_contrib=0.10) < score('alpha')
    # Readability feedback adjusts score cleanly.
    assert score('brave', reads=30, readable=0) < score('example')
    assert score('example', calls=50, avg_quality=.95) > score('example')


def test_select_fanout_slots_roles_and_complementarity():
    class Cand:
        def __init__(self, slot_id):
            self.id = slot_id
            self.slot_id = slot_id

    cands = [Cand('a'), Cand('b'), Cand('c'), Cand('d')]
    stats = {
        'a': {'ok_calls': 20, 'avg_relevance': 0.9, 'avg_authority': 0.9, 'avg_completeness': 0.9, 'alpha': 18.0, 'beta': 3.0},
        'b': {'ok_calls': 20, 'avg_relevance': 0.85, 'avg_authority': 0.85, 'avg_completeness': 0.85, 'alpha': 16.0, 'beta': 5.0},
        'c': {'ok_calls': 20, 'avg_relevance': 0.80, 'avg_authority': 0.80, 'avg_completeness': 0.80, 'alpha': 15.0, 'beta': 6.0},
        'd': {'ok_calls': 0, 'alpha': 1.0, 'beta': 1.0},
    }
    health = {'a': 0.9, 'b': 0.85, 'c': 0.8, 'd': 0.6}
    # a and b return almost identical URLs; a and c are highly complementary.
    overlaps = {('a', 'b'): 0.95, ('a', 'c'): 0.05}
    import random
    chosen, roles = quality.select_fanout_slots(
        cands, fanout=3, stats_by_slot=stats, health_by_slot=health,
        pair_overlap=overlaps, rng=random.Random(7), explore_rate=0.0,
    )
    assert [c.slot_id for c in chosen[:2]] == ['a', 'c']
    assert roles['a'] == 'proven'
    assert roles['c'] == 'complementary'
    assert len(chosen) == 3

    # With explore_rate=1.0, slot 3 uses Thompson sampling and can pick underexplored slot.
    seen_third = set()
    rng = random.Random(42)
    for _ in range(40):
        ch, rls = quality.select_fanout_slots(
            cands, fanout=3, stats_by_slot=stats, health_by_slot=health,
            pair_overlap=overlaps, rng=rng, explore_rate=1.0,
        )
        seen_third.add(ch[2].slot_id)
        assert rls[ch[2].slot_id] == 'explore'
    assert 'd' in seen_third


def test_select_fanout_slots_cold_start_exploration():
    class Cand:
        def __init__(self, slot_id):
            self.id = slot_id
            self.slot_id = slot_id

    cands = [Cand('p1'), Cand('p2'), Cand('p3'), Cand('cold')]
    stats = {
        'p1': {'outcome_calls': 30, 'ok_calls': 30, 'avg_relevance': 0.85, 'avg_authority': 0.85, 'avg_completeness': 0.85, 'alpha': 25.0, 'beta': 6.0},
        'p2': {'outcome_calls': 30, 'ok_calls': 30, 'avg_relevance': 0.80, 'avg_authority': 0.80, 'avg_completeness': 0.80, 'alpha': 23.0, 'beta': 8.0},
        'p3': {'outcome_calls': 30, 'ok_calls': 30, 'avg_relevance': 0.70, 'avg_authority': 0.70, 'avg_completeness': 0.70, 'alpha': 20.0, 'beta': 11.0},
        'cold': {'outcome_calls': 0, 'ok_calls': 0, 'alpha': 1.0, 'beta': 1.0},
    }
    health = {'p1': 0.85, 'p2': 0.82, 'p3': 0.78, 'cold': 0.70}
    import random
    rng = random.Random(123)
    cold_picks = 0
    for _ in range(30):
        ch, _ = quality.select_fanout_slots(
            cands, fanout=3, stats_by_slot=stats, health_by_slot=health,
            pair_overlap={}, rng=rng, explore_rate=1.0,
        )
        if ch[2].slot_id == 'cold':
            cold_picks += 1
    assert cold_picks >= 5


@pytest.mark.parametrize('first,second,swap', [('blocked','readable',True),
    ('unknown','readable',False), ('blocked','unknown',False), ('readable','readable',False)])
def test_probe_only_reorders_on_evidence(monkeypatch, first, second, swap):
    monkeypatch.setattr(quality, '_probe', lambda u, end: first if u=='a' else second)
    rows = [dict(url=u, position=j) for j,u in enumerate('abc',1)]
    quality.check_leaders(rows, 1.)
    assert ''.join(r['url'] for r in rows) == ('bac' if swap else 'abc')
    assert [r['position'] for r in rows] == [1,2,3]
    assert 'readability_probe' not in rows[-1]


def test_policy_stops(monkeypatch):
    calls = []
    def get(client,url,end):
        calls.append(url)
        return 200, {}, b'User-agent: *\nDisallow: /private'
    monkeypatch.setattr(quality, '_get', get)
    monkeypatch.setattr(quality.ladder, 'page_client', lambda _: nullcontext(None))
    monkeypatch.setattr(quality.ladder, '_is_public_http_target', lambda u: False)
    assert quality._probe('http://localhost', time.monotonic()+1) == 'unknown'
    assert not calls
    monkeypatch.setattr(quality.ladder, '_is_public_http_target', lambda u: True)
    assert quality._probe('https://example.org/private', time.monotonic()+1) == 'blocked'
    assert calls == ['https://example.org/robots.txt']


def test_probe_respects_domain_policy_and_site(monkeypatch):
    called = []
    def probe(url, deadline):
        called.append(url)
        return 'readable'
    monkeypatch.setattr(quality, '_probe', probe)
    rows = [dict(url='https://bad.example'), dict(url='https://ok.example')]
    quality.check_leaders(rows, 1., {'blocked_domains': 'bad.example'}, 'site:bad.example test')
    assert not called
    quality.check_leaders(rows, 1., {'blocked_domains': 'bad.example'})
    assert called == ['https://ok.example'] and rows[0]['url'] == called[0]


def test_body_not_wrapper():
    assert quality.readable('[sluice: stage=http status=ok]\n' + 'word ' * 100)
    assert not quality.readable('[sluice: stage=http status=ok]\n%PDF-' + 'z'*300)
    assert not quality.readable('Checking your browser ' + 'x'*200)


def test_quality_score_anchors_to_win_share_not_idiosyncratic_losers():
    # Mirrors fresh180: DeepSeek had higher raw relevance/authority but 4x lower top_k_contrib.
    deepseek = {"ok_calls": 64, "avg_relevance": 0.692, "avg_authority": 0.659, "avg_completeness": 0.779, "avg_top_k_contrib": 0.134}
    keenable = {"ok_calls": 115, "avg_relevance": 0.620, "avg_authority": 0.625, "avg_completeness": 0.834, "avg_top_k_contrib": 0.517}
    exa = {"ok_calls": 10, "avg_relevance": 0.606, "avg_authority": 0.639, "avg_completeness": 0.774, "avg_top_k_contrib": 0.360}
    brave = {"ok_calls": 100, "avg_relevance": 0.571, "avg_authority": 0.581, "avg_completeness": 0.720, "avg_top_k_contrib": 0.356}
    assert quality.retrieval_quality_score(keenable) > quality.retrieval_quality_score(brave)
    assert quality.retrieval_quality_score(brave) > quality.retrieval_quality_score(deepseek)
    assert quality.retrieval_quality_score(exa) > quality.retrieval_quality_score(deepseek)


def test_explore_tick_prioritizes_untested_eligible_slots():
    from types import SimpleNamespace
    import random

    cands = [SimpleNamespace(id=n, slot_id=f"{n}:keyed") for n in ("a", "b", "c", "untested")]
    stats = {
        "a:keyed": {"ok_calls": 20, "outcome_calls": 20, "avg_top_k_contrib": 0.5, "avg_authority": 0.7, "avg_relevance": 0.7, "avg_completeness": 0.7, "alpha": 15, "beta": 5},
        "b:keyed": {"ok_calls": 20, "outcome_calls": 20, "avg_top_k_contrib": 0.35, "avg_authority": 0.6, "avg_relevance": 0.6, "avg_completeness": 0.6, "alpha": 12, "beta": 8},
        "c:keyed": {"ok_calls": 20, "outcome_calls": 20, "avg_top_k_contrib": 0.2, "avg_authority": 0.6, "avg_relevance": 0.6, "avg_completeness": 0.6, "alpha": 10, "beta": 10},
        "untested:keyed": {"ok_calls": 0, "outcome_calls": 0, "alpha": 1, "beta": 1},
    }
    health = {f"{n}:keyed": 0.8 for n in ("a", "b", "c", "untested")}
    chosen, roles = quality.select_fanout_slots(
        cands, fanout=3, stats_by_slot=stats, health_by_slot=health,
        rng=random.Random(0), explore_rate=1.0,
    )
    assert [c.id for c in chosen][-1] == "untested"
    assert roles["untested:keyed"] == "explore"


def test_two_slot_fanout_explores_untested_and_bounds_overlap_bonus():
    from types import SimpleNamespace
    import random

    # Mirrors keenable taking global slot 1 so paid tier receives remaining_fanout=2.
    cands = [SimpleNamespace(id=n, slot_id=f"{n}:keyed") for n in ("brave", "deepseek", "exa", "parallel")]
    stats = {
        "brave:keyed": {"ok_calls": 50, "outcome_calls": 50, "avg_top_k_contrib": 0.37, "avg_authority": 0.58, "avg_relevance": 0.57, "avg_completeness": 0.72, "alpha": 30, "beta": 20},
        "deepseek:keyed": {"ok_calls": 50, "outcome_calls": 50, "avg_top_k_contrib": 0.11, "avg_authority": 0.66, "avg_relevance": 0.69, "avg_completeness": 0.78, "alpha": 15, "beta": 35},
        "exa:keyed": {"ok_calls": 10, "outcome_calls": 10, "avg_top_k_contrib": 0.42, "avg_authority": 0.64, "avg_relevance": 0.61, "avg_completeness": 0.77, "alpha": 8, "beta": 2},
        "parallel:keyed": {"ok_calls": 0, "outcome_calls": 0, "alpha": 1, "beta": 1},
    }
    health = {f"{n}:keyed": 0.8 for n in ("brave", "deepseek", "exa", "parallel")}
    # DeepSeek has near-zero overlap; Exa has default 0.35 overlap. Bounded complementarity keeps Exa ahead.
    chosen_comp, _ = quality.select_fanout_slots(
        cands, fanout=2, stats_by_slot=stats, health_by_slot=health,
        pair_overlap={("brave:keyed", "deepseek:keyed"): 0.02},
        rng=random.Random(0), explore_rate=0.0,
    )
    assert [c.id for c in chosen_comp] == ["exa", "brave"]

    # On explore ticks, slot 2 picks the untested provider (parallel) directly.
    chosen_exp, roles_exp = quality.select_fanout_slots(
        cands, fanout=2, stats_by_slot=stats, health_by_slot=health,
        pair_overlap={("brave:keyed", "deepseek:keyed"): 0.02},
        rng=random.Random(0), explore_rate=1.0,
    )
    assert [c.id for c in chosen_exp][1] == "parallel"
    assert roles_exp["parallel:keyed"] == "explore"
