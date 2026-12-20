"""Continuous-learning adaptive routing, complementarity selection, and readability checks."""
from __future__ import annotations

import random
import re
import time
from concurrent.futures import ThreadPoolExecutor, wait
from threading import BoundedSemaphore
from typing import Any, Mapping, Sequence
from urllib.parse import urlsplit

from . import ladder
from .config import domain_policy_reason

# Neutral prior strength (pseudo-observations) for shrinking sparse learning stats.
_PRIOR_WEIGHT = 5.0
_NEUTRAL = 0.50


def enabled(settings: Mapping[str, Any]) -> bool:
    return bool(
        settings.get("quality_routing", True)
        and settings.get("adaptive_routing", True)
        and settings.get("routing_mode", "auto") != "custom"
    )


def retrieval_quality_score(stats: Mapping[str, Any]) -> float:
    """Compute a 0..1 learned retrieval-quality score separate from operational health.

    Combines learned relevance, source authority, evidence completeness, top-k
    contribution, and readability outcomes, shrunk smoothly toward neutral (0.50)
    when observation count is low. No hardcoded vendor preferences are applied.
    """
    outcome_calls = max(0, int(stats.get("outcome_calls") or 0))
    ok_calls = max(0, int(stats.get("ok_calls") or 0))
    reads = max(0, int(stats.get("reads") or 0))
    readable_count = max(0, int(stats.get("readable") or 0))

    # Prefer rich outcome stats when available; fall back gently to legacy avg_quality.
    if ok_calls > 0:
        rel = float(stats.get("avg_relevance") if stats.get("avg_relevance") is not None else _NEUTRAL)
        auth = float(stats.get("avg_authority") if stats.get("avg_authority") is not None else _NEUTRAL)
        comp = float(stats.get("avg_completeness") if stats.get("avg_completeness") is not None else _NEUTRAL)
        # Anchor quality primarily on actual pool win share (top_k_contrib) so providers
        # returning idiosyncratic losing URLs can never outrank true winners (Goodhart fix).
        topk = stats.get("avg_top_k_contrib")
        win_share = _NEUTRAL if topk is None else min(1.0, max(0.0, float(topk) * 1.8))
        raw_quality = 0.55 * win_share + 0.25 * auth + 0.15 * rel + 0.05 * comp
        weight = ok_calls / (ok_calls + _PRIOR_WEIGHT)
        quality_part = weight * raw_quality + (1.0 - weight) * _NEUTRAL
    elif int(stats.get("calls") or 0) > 0 and stats.get("avg_quality") is not None:
        calls = int(stats["calls"])
        raw_quality = float(stats["avg_quality"])
        weight = calls / (calls + 8.0)
        quality_part = weight * raw_quality + (1.0 - weight) * _NEUTRAL
    else:
        quality_part = _NEUTRAL

    # Separate readability signal (still distinct from factual correctness).
    if reads > 0:
        read_rate = (readable_count + 2.0 * 0.70) / (reads + 2.0)
        # Small blend: 80% retrieval quality, 20% extraction readability.
        return max(0.0, min(1.0, 0.80 * quality_part + 0.20 * read_rate))
    return max(0.0, min(1.0, quality_part))


def adjust(
    score: float,
    vendor: str,  # kept for signature compatibility; never used for hardcoded bias
    intent: str,
    stats: Mapping[str, Any],
    cost: float = 0.0,
) -> float:
    """Adjust an operational health score using purely empirical retrieval learning.

    No vendor-specific bonuses or penalties exist. Operational health (``score``)
    and learned retrieval quality are blended cleanly, with a small bounded cost tie-break.
    """
    del vendor, intent  # explicitly unused: zero hardcoded vendor priors
    learned = retrieval_quality_score(stats)
    # 60% learned retrieval quality, 40% operational health score.
    blended = 0.40 * max(0.0, min(1.0, float(score))) + 0.60 * learned
    cost_penalty = min(0.05, max(0.0, float(cost)) * 5.0)
    return max(0.0, min(1.0, blended - cost_penalty))


def select_fanout_slots(
    candidates: Sequence[Any],
    *,
    fanout: int,
    stats_by_slot: Mapping[str, Mapping[str, Any]],
    health_by_slot: Mapping[str, float],
    pair_overlap: Mapping[tuple[str, str], float] | None = None,
    rng: random.Random | None = None,
    explore_rate: float = 0.20,
) -> tuple[list[Any], dict[str, str]]:
    """Select up to *fanout* candidates inside one tier with controlled exploration.

    Roles assigned for fan-out >= 2:
    - Slot 1 (``proven``): highest blended learned quality + operational health.
    - Slot 2 (``complementary``): highest marginal score weighted by ``1 - overlap``
      against Slot 1 (using observed pairwise Jaccard overlap when recorded, else 0.5).
    - Slot 3+ (``explore`` or ``complementary``): Thompson sampling over each remaining
      candidate's Beta(alpha, beta) retrieval posterior so underexplored eligible providers
      receive controlled traffic without overriding tier/health/circuit rules.

    Returns ``(selected_candidates, roles_by_slot)``.
    """
    if fanout <= 0 or not candidates:
        return [], {}
    if len(candidates) <= fanout:
        roles = {
            (getattr(c, "slot_id", None) or getattr(c, "id")): (
                "proven" if i == 0 else ("complementary" if i == 1 else "explore")
            )
            for i, c in enumerate(candidates)
        }
        return list(candidates), roles

    gen = rng or random
    pair_map = pair_overlap or {}

    def _slot(cand: Any) -> str:
        return getattr(cand, "slot_id", None) or getattr(cand, "id")

    def _base_score(cand: Any) -> float:
        sl = _slot(cand)
        st = stats_by_slot.get(sl) or {}
        h = float(health_by_slot.get(sl, _NEUTRAL))
        return adjust(h, getattr(cand, "id", sl), "", st, 0.0)

    def _overlap(a: str, b: str) -> float:
        key = (a, b) if a <= b else (b, a)
        return max(0.0, min(1.0, float(pair_map.get(key, 0.35))))

    remaining = list(candidates)
    selected: list[Any] = []
    roles: dict[str, str] = {}

    # Slot 1: Proven best (with tiny exploration swap only if explore_rate triggers and
    # multiple candidates exist — keep Slot 1 reliable most of the time).
    remaining.sort(key=lambda c: -_base_score(c))
    first = remaining.pop(0)
    selected.append(first)
    first_slot = _slot(first)
    roles[first_slot] = "proven"

    # Remaining executed slots: bounded complementarity (0.80 + 0.20 * comp) so low-overlap
    # losing providers can never hijack slots from stronger or untested ones. Controlled
    # exploration runs on the LAST executed slot (whenever fanout >= 2) so untested eligible
    # providers get real traffic even when an earlier tier (e.g. keyless) consumed Slot 1.
    while len(selected) < fanout and remaining:
        is_last_slot = len(selected) == fanout - 1
        if is_last_slot and gen.random() < explore_rate:
            untested = [
                c for c in remaining
                if max(0, int((stats_by_slot.get(_slot(c)) or {}).get("outcome_calls") or 0)) == 0
            ]
            pool = untested if untested else remaining

            def _thompson(cand: Any) -> float:
                sl = _slot(cand)
                st = stats_by_slot.get(sl) or {}
                alpha = max(0.5, float(st.get("alpha") or 1.0))
                beta = max(0.5, float(st.get("beta") or 1.0))
                outcome_calls = max(0, int(st.get("outcome_calls") or 0))
                cold_bonus = 0.12 / (1.0 + outcome_calls)
                sample = gen.betavariate(alpha, beta) + cold_bonus
                avg_ov = sum(_overlap(_slot(prev), sl) for prev in selected) / len(selected)
                return sample * (0.80 + 0.20 * (1.0 - avg_ov))

            pool.sort(key=lambda c: -_thompson(c))
            chosen = pool[0]
            remaining.remove(chosen)
            role = "explore"
        else:
            def _marginal(cand: Any) -> float:
                sl = _slot(cand)
                avg_ov = sum(_overlap(_slot(prev), sl) for prev in selected) / len(selected)
                return _base_score(cand) * (0.80 + 0.20 * (1.0 - avg_ov))

            remaining.sort(key=lambda c: -_marginal(c))
            chosen = remaining.pop(0)
            role = "complementary"

        selected.append(chosen)
        roles[_slot(chosen)] = role

    return selected, roles


def readable(text: str) -> bool:
    text = (text or "").strip()
    if text.startswith("[sluice: stage="):
        text = text.partition("\n")[2].strip()
    return len(text) >= 100 and not text.startswith("%PDF-") and not re.search(
        r"checking your browser|verify you are human|enable javascript and cookies to continue",
        text[:500],
        re.I,
    )


# No unbounded queue of speculative HTTP work across simultaneous searches.
_WORKERS = ThreadPoolExecutor(max_workers=4, thread_name_prefix="sluice-read")
_SLOTS = BoundedSemaphore(4)


def _get(client: Any, url: str, deadline: float):
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        return None
    with client.stream(
        "GET",
        url,
        timeout=remaining,
        follow_redirects=False,
        headers={"User-Agent": ladder.USER_AGENT, "Accept-Encoding": "identity"},
    ) as res:
        if 300 <= res.status_code < 400 or res.headers.get("content-encoding", "identity") != "identity":
            return None
        data = bytearray()
        for chunk in res.iter_bytes(chunk_size=16384):
            if time.monotonic() > deadline or len(data) + len(chunk) > 524288:
                return None
            data.extend(chunk)
        return res.status_code, res.headers, bytes(data)


def _probe(url: str, deadline: float) -> str:
    try:
        parts = urlsplit(url)
        if (
            parts.scheme not in ("https", "http")
            or parts.username is not None
            or parts.port not in (None, 80, 443)
            or not ladder._is_public_http_target(url)
        ):
            return "unknown"
        with ladder.page_client(1.5) as client:
            robots = _get(client, f"{parts.scheme}://{parts.netloc}/robots.txt", deadline)
            if not robots:
                return "unknown"
            status, _, data = robots
            if status == 200:
                path = (parts.path or "/") + ("?" + parts.query if parts.query else "")
                if not ladder.parse_robots(data.decode("utf-8-sig", "replace")).allowed(path)[0]:
                    return "blocked"
            elif status not in (404, 410):
                return "unknown"
            response = _get(client, url, deadline)
            if not response:
                return "unknown"
            status, headers, data = response
            if ladder.response_policy_block(headers):
                return "blocked"
            mime = headers.get("content-type", "").lower()
            kind = ladder.classify(status, headers, data, mime)
            if kind != "ok":
                return "blocked" if kind not in ("js_required", "error") or status in (404, 410) else "unknown"
            if data.startswith(b"%PDF-"):
                return "unreadable"
            if "html" in mime:
                text = ladder.extract_text(data, url)
            elif mime.startswith("text/"):
                text = data.decode("utf-8", "replace")
            else:
                return "unknown"
            return "readable" if readable(text) else "unreadable"
    except Exception:  # optional check: no provider failure on transport/parser errors
        return "unknown"


def check_leaders(rows: list[dict[str, Any]], budget: float, settings: Mapping[str, Any] | None = None, query: str = "") -> list[dict[str, Any]]:
    """Only replace a demonstrably bad lead with a readable runner-up."""
    if len(rows) < 2 or budget < 0.1:
        return rows
    deadline = time.monotonic() + min(1.5, budget)
    jobs = {}
    site = re.search(r"(?:^|\s)site:([a-z0-9.-]+)", query, re.I)
    for row in rows[:2]:
        try:
            url = row.get("url") or ""
            host = (urlsplit(url).hostname or "").lower()
            if site and not ("." + host).endswith("." + site.group(1).lower()):
                continue
            if domain_policy_reason(url, settings) or row.get("reranker_block_class") in {
                "policy_blocked",
                "challenge",
                "rate_limited",
                "forbidden",
                "auth_required",
                "payment_required",
            }:
                row["readability_probe"] = "blocked"
                continue
        except ValueError:
            continue
        if not _SLOTS.acquire(blocking=False):
            break
        try:
            job = _WORKERS.submit(_probe, row["url"], deadline)
        except Exception:
            _SLOTS.release()
            break
        job.add_done_callback(lambda _: _SLOTS.release())
        jobs[job] = row
    done, _ = wait(jobs, timeout=max(0.0, deadline - time.monotonic()))
    for job, row in jobs.items():
        row["readability_probe"] = job.result() if job in done else "unknown"
    if (
        rows[0].get("readability_probe") in ("blocked", "unreadable")
        and rows[1].get("readability_probe") == "readable"
    ):
        rows[0], rows[1] = rows[1], rows[0]
        rows[0]["position"], rows[1]["position"] = 1, 2
    return rows
