"""Provider decision model, RRF result fusion, and local/model result re-rankers."""

from __future__ import annotations

import json
import math
import re
from typing import Any, Mapping, Sequence
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from .config import normalize_loopback_url

INTENTS: tuple[str, ...] = ("news", "code", "docs", "research", "general")

_NEWS_WORDS: tuple[str, ...] = (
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

_CODE_WORDS: tuple[str, ...] = (
    "github",
    "gitlab",
    "repo",
    "repository",
    "commit",
    "stacktrace",
    "traceback",
    "exception",
    "segfault",
    "npm",
    "pypi",
    "crate",
    "cargo",
    "dockerfile",
    "tsconfig",
    "pytest",
    "regex",
    "sql",
)

_DOCS_WORDS: tuple[str, ...] = (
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
    "sdk",
    "cli",
)

_RESEARCH_WORDS: tuple[str, ...] = (
    "paper",
    "arxiv",
    "benchmark",
    "comparison",
    "compare",
    "versus",
    "vs",
    "analysis",
    "study",
    "survey",
    "architecture",
    "whitepaper",
)

_STOP_WORDS: frozenset[str] = frozenset(
    {
        "a",
        "an",
        "and",
        "are",
        "as",
        "at",
        "be",
        "by",
        "for",
        "from",
        "how",
        "in",
        "is",
        "it",
        "of",
        "on",
        "or",
        "that",
        "the",
        "this",
        "to",
        "was",
        "what",
        "when",
        "where",
        "which",
        "who",
        "why",
        "with",
    }
)

_TRACKING_PARAMS: frozenset[str] = frozenset(
    {
        "fbclid",
        "gclid",
        "mc_cid",
        "mc_eid",
        "ref",
        "ref_src",
        "utm_campaign",
        "utm_content",
        "utm_id",
        "utm_medium",
        "utm_source",
        "utm_term",
    }
)

#: Per-vendor prior affinity across the 5 intents.
INTENT_AFFINITY: dict[str, dict[str, float]] = {
    "searxng": {"general": 0.72, "docs": 0.68, "code": 0.68, "news": 0.60, "research": 0.62},
    "ddgs": {"general": 0.72, "docs": 0.52, "code": 0.52, "news": 0.60, "research": 0.52},
    "exa": {"docs": 0.90, "code": 0.88, "research": 0.88, "general": 0.72, "news": 0.45},
    "parallel": {"docs": 0.85, "code": 0.84, "research": 0.86, "general": 0.70, "news": 0.52},
    "firecrawl": {"docs": 0.78, "code": 0.76, "general": 0.72, "research": 0.70, "news": 0.58},
    "tavily": {"news": 0.82, "general": 0.72, "research": 0.75, "docs": 0.66, "code": 0.60},
    "keenable": {"general": 0.72, "docs": 0.62, "code": 0.60, "news": 0.56, "research": 0.58},
    "brave": {"news": 0.88, "general": 0.78, "research": 0.65, "docs": 0.50, "code": 0.50},
    "gemini": {"news": 0.84, "general": 0.80, "docs": 0.76, "code": 0.74, "research": 0.82},
    "perplexity": {"research": 0.88, "news": 0.84, "docs": 0.78, "code": 0.72, "general": 0.76},
    "deepseek": {"code": 0.80, "docs": 0.78, "research": 0.74, "general": 0.62, "news": 0.45},
    "tinyfish": {"general": 0.68, "docs": 0.64, "code": 0.62, "news": 0.58, "research": 0.60},
    "xai": {"news": 0.82, "general": 0.66, "research": 0.60, "docs": 0.50, "code": 0.48},
}

_WHITESPACE = re.compile(r"\s+")
_TOKEN_RE = re.compile(r"[a-z0-9]{2,}")


def _normalize(query: str) -> str:
    return _WHITESPACE.sub(" ", (query or "").strip().lower())


def detect_intent(query: str) -> str:
    """Classify a query into ``news``, ``code``, ``docs``, ``research``, or ``general``."""
    lowered = _normalize(query)
    if not lowered:
        return "general"
    if any(re.search(rf"\b{re.escape(w)}\b", lowered) for w in _NEWS_WORDS):
        return "news"
    if any(re.search(rf"\b{re.escape(w)}\b", lowered) for w in _DOCS_WORDS):
        return "docs"
    if any(re.search(rf"\b{re.escape(w)}\b", lowered) for w in _CODE_WORDS):
        return "code"
    if any(re.search(rf"\b{re.escape(w)}\b", lowered) for w in _RESEARCH_WORDS):
        return "research"
    return "general"


def score_provider(
    vendor: str,
    *,
    intent: str = "general",
    latency_ema_ms: float | None = None,
    recent_calls: int = 0,
    recent_ok: int = 0,
    avg_quality: float | None = None,
) -> dict[str, float]:
    """Compute a composite ``0..1`` decision score for one provider slot."""
    affinity = INTENT_AFFINITY.get(vendor, {}).get(intent, 0.50)
    calls = max(0, int(recent_calls))
    ok_calls = max(0, min(calls, int(recent_ok)))
    reliability = (ok_calls + 2.0) / (calls + 2.0)
    latency_score = (
        1.0 / (1.0 + max(0.0, float(latency_ema_ms)) / 1000.0)
        if latency_ema_ms is not None
        else 0.50
    )
    quality_score = (
        max(0.0, min(1.0, float(avg_quality))) if avg_quality is not None else 0.65
    )
    score = 0.40 * affinity + 0.30 * reliability + 0.20 * latency_score + 0.10 * quality_score
    return {
        "score": round(score, 4),
        "affinity": round(affinity, 4),
        "reliability": round(reliability, 4),
        "latency_score": round(latency_score, 4),
        "quality_score": round(quality_score, 4),
    }


def measure_result_quality(rows: Sequence[Mapping[str, Any]], requested_limit: int) -> float:
    """Measure ``0..1`` richness and fill quality of a provider's search results."""
    if not rows:
        return 0.0
    fill = min(1.0, len(rows) / max(1, int(requested_limit)))
    rich = 0
    for row in rows:
        has_url = bool(str(row.get("url") or "").strip())
        has_title = bool(str(row.get("title") or "").strip())
        has_desc = len(str(row.get("description") or "").strip()) >= 40
        if has_url and has_title and has_desc:
            rich += 1
    rich_ratio = rich / len(rows)
    return round(0.5 * fill + 0.5 * rich_ratio, 4)


def canonical_url(url: str) -> str:
    """Normalize a URL for cross-provider deduplication."""
    raw = str(url or "").strip()
    if not raw:
        return ""
    try:
        parts = urlsplit(raw)
    except ValueError:
        return raw.lower().rstrip("/")
    scheme = (parts.scheme or "https").lower()
    netloc = (parts.netloc or "").lower()
    path = (parts.path or "/").rstrip("/") or "/"
    filtered_q = [
        (k, v)
        for k, v in parse_qsl(parts.query, keep_blank_values=True)
        if k.lower() not in _TRACKING_PARAMS and not k.lower().startswith("utm_")
    ]
    query = urlencode(filtered_q)
    return urlunsplit((scheme, netloc, path, query, ""))


def fuse_results(
    batches: Sequence[Sequence[Mapping[str, Any]]], *, k: int = 60
) -> list[dict[str, Any]]:
    """Merge ranked result lists from multiple providers via Reciprocal Rank Fusion (RRF)."""
    merged: dict[str, dict[str, Any]] = {}
    rrf_scores: dict[str, float] = {}
    sources_map: dict[str, list[str]] = {}

    for batch in batches:
        for idx, row in enumerate(batch):
            url = str(row.get("url") or "").strip()
            key = canonical_url(url) or f"__row_{id(row)}"
            rank = idx + 1
            rrf_scores[key] = rrf_scores.get(key, 0.0) + (1.0 / (k + rank))

            src = str(row.get("backend") or row.get("slot") or "").strip()
            srcs = sources_map.setdefault(key, [])
            if src and src not in srcs:
                srcs.append(src)

            existing = merged.get(key)
            if existing is None:
                merged[key] = dict(row)
            else:
                if len(str(row.get("description") or "")) > len(str(existing.get("description") or "")):
                    existing["description"] = row.get("description") or existing.get("description", "")
                if not existing.get("title") and row.get("title"):
                    existing["title"] = row.get("title")
                if not existing.get("date") and row.get("date"):
                    existing["date"] = row.get("date")

    ordered_keys = sorted(merged.keys(), key=lambda key: rrf_scores[key], reverse=True)
    fused: list[dict[str, Any]] = []
    for pos, key in enumerate(ordered_keys, start=1):
        item = dict(merged[key])
        item["rrf_score"] = round(rrf_scores[key], 6)
        item["sources"] = list(sources_map.get(key, []))
        item["position"] = pos
        fused.append(item)
    return fused


def _tokenize(text: str) -> list[str]:
    return [tok for tok in _TOKEN_RE.findall((text or "").lower()) if tok not in _STOP_WORDS]


def rerank_local(
    query: str,
    rows: Sequence[Mapping[str, Any]],
    *,
    intent: str = "general",
    limit: int | None = None,
) -> list[dict[str, Any]]:
    """Zero-latency local BM25-style + diversity re-ranker over candidate search rows."""
    if not rows:
        return []
    q_tokens = _tokenize(query)
    q_phrase = _normalize(query)

    docs_tokens: list[tuple[list[str], list[str], list[str]]] = []
    df: dict[str, int] = {}
    for row in rows:
        t_toks = _tokenize(str(row.get("title") or ""))
        u_toks = _tokenize(urlsplit(str(row.get("url") or "")).path)
        d_toks = _tokenize(str(row.get("description") or ""))
        docs_tokens.append((t_toks, u_toks, d_toks))
        seen = set(t_toks) | set(u_toks) | set(d_toks)
        for tok in seen:
            df[tok] = df.get(tok, 0) + 1

    n_docs = len(rows)
    max_rrf = max((float(r.get("rrf_score") or 0.0) for r in rows), default=0.0)

    scored_items: list[tuple[float, int, dict[str, Any]]] = []
    for idx, row in enumerate(rows):
        t_toks, u_toks, d_toks = docs_tokens[idx]
        t_set, u_set, d_set = set(t_toks), set(u_toks), set(d_toks)

        if q_tokens:
            max_possible = 0.0
            raw_lex = 0.0
            for tok in q_tokens:
                idf = math.log(1.0 + (n_docs - df.get(tok, 0) + 0.5) / (df.get(tok, 0) + 0.5))
                max_possible += 3.0 * idf
                weight = 0.0
                if tok in t_set:
                    weight += 3.0
                if tok in u_set:
                    weight += 1.5
                if tok in d_set:
                    weight += 1.0
                raw_lex += min(3.0, weight) * idf
            lexical = raw_lex / max_possible if max_possible > 0 else 0.0
            title_lower = _normalize(str(row.get("title") or ""))
            desc_lower = _normalize(str(row.get("description") or ""))
            if q_phrase and (q_phrase in title_lower or q_phrase in desc_lower):
                lexical = min(1.0, lexical + 0.25)
        else:
            lexical = 0.5

        if max_rrf > 0 and row.get("rrf_score"):
            prior = float(row["rrf_score"]) / max_rrf
        else:
            prior = 1.0 / (1.0 + 0.35 * idx)

        desc_len = len(str(row.get("description") or "").strip())
        snippet_quality = min(1.0, desc_len / 140.0) if desc_len else 0.1
        has_date = 1.0 if row.get("date") else 0.4
        freshness = has_date if intent == "news" else 0.5

        base_score = 0.50 * lexical + 0.25 * prior + 0.15 * snippet_quality + 0.10 * freshness
        scored_items.append((base_score, idx, dict(row)))

    # Greedy host-diversity selection so one domain does not monopolize the top slots.
    remaining = list(scored_items)
    host_counts: dict[str, int] = {}
    ranked: list[dict[str, Any]] = []
    while remaining:
        best_pos = 0
        best_adj = -1.0
        for pos, (base_score, _orig_idx, item) in enumerate(remaining):
            host = (urlsplit(str(item.get("url") or "")).hostname or "").lower()
            seen_host = host_counts.get(host, 0) if host else 0
            adj = base_score - (0.12 * seen_host)
            if adj > best_adj:
                best_adj = adj
                best_pos = pos
        base_score, _orig_idx, chosen = remaining.pop(best_pos)
        host = (urlsplit(str(chosen.get("url") or "")).hostname or "").lower()
        if host:
            host_counts[host] = host_counts.get(host, 0) + 1
        chosen["rank_score"] = round(max(0.0, best_adj), 4)
        ranked.append(chosen)

    if limit is not None:
        ranked = ranked[: max(1, int(limit))]
    for pos, item in enumerate(ranked, start=1):
        item["position"] = pos
    return ranked


def _apply_index_order(
    rows: Sequence[Mapping[str, Any]],
    indices: Sequence[int],
    *,
    reranker: str,
    scores: Sequence[float] | None = None,
    limit: int | None = None,
) -> list[dict[str, Any]]:
    used: set[int] = set()
    ordered: list[dict[str, Any]] = []
    for rank_idx, idx in enumerate(indices):
        if not isinstance(idx, int) or idx < 0 or idx >= len(rows) or idx in used:
            continue
        used.add(idx)
        item = dict(rows[idx])
        if scores and rank_idx < len(scores):
            item["rank_score"] = round(float(scores[rank_idx]), 4)
        else:
            item["rank_score"] = round(1.0 / (1.0 + 0.25 * len(ordered)), 4)
        item["reranker"] = reranker
        ordered.append(item)
    for idx, row in enumerate(rows):
        if idx not in used:
            item = dict(row)
            item["rank_score"] = round(0.1 / (1.0 + len(ordered)), 4)
            item["reranker"] = reranker
            ordered.append(item)
    if limit is not None:
        ordered = ordered[: max(1, int(limit))]
    for pos, item in enumerate(ordered, start=1):
        item["position"] = pos
    return ordered


def _rerank_gemini(
    query: str,
    rows: Sequence[Mapping[str, Any]],
    settings: Mapping[str, Any],
    *,
    limit: int | None,
    timeout: float,
    client: Any,
) -> list[dict[str, Any]] | None:
    key = str(settings.get("GEMINI_API_KEY") or "").strip()
    if not key:
        return None
    model = (
        str(settings.get("reranker_model") or "").strip()
        or str(settings.get("gemini_model") or "gemini-3.5-flash-lite").strip()
        or "gemini-3.5-flash-lite"
    )
    items_text = "\n".join(
        f"{i}. {str(r.get('title') or '')[:120]} | {str(r.get('url') or '')} | {str(r.get('description') or '')[:220]}"
        for i, r in enumerate(rows)
    )
    prompt = (
        f"Rank these search results from most to least relevant for the query: {query!r}.\n"
        f"Return JSON strictly as {{\"order\": [indices...]}} containing integers 0..{len(rows) - 1}.\n\n"
        f"{items_text}"
    )
    from .backends._http import new_client

    owns = client is None
    http = client or new_client(timeout)
    try:
        resp = http.post(
            f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent",
            headers={"x-goog-api-key": key, "Content-Type": "application/json"},
            json={
                "contents": [{"parts": [{"text": prompt}]}],
                "generationConfig": {"responseMimeType": "application/json", "temperature": 0.0},
            },
            timeout=timeout,
        )
        if resp.status_code >= 400:
            return None
        data = resp.json() or {}
        text = data["candidates"][0]["content"]["parts"][0]["text"]
        parsed = json.loads(text)
        order = parsed.get("order") if isinstance(parsed, dict) else None
        if not isinstance(order, list):
            return None
        return _apply_index_order(
            rows, [int(x) for x in order if isinstance(x, (int, float))], reranker="gemini", limit=limit
        )
    except Exception:  # noqa: BLE001 - fall back to local reranker
        return None
    finally:
        if owns:
            http.close()


def _rerank_cohere(
    query: str,
    rows: Sequence[Mapping[str, Any]],
    settings: Mapping[str, Any],
    *,
    limit: int | None,
    timeout: float,
    client: Any,
) -> list[dict[str, Any]] | None:
    key = str(settings.get("COHERE_API_KEY") or "").strip()
    if not key:
        return None
    model = str(settings.get("reranker_model") or "").strip() or "rerank-v3.5"
    docs = [
        f"{str(r.get('title') or '')}\n{str(r.get('description') or '')}".strip() or str(r.get("url") or "")
        for r in rows
    ]
    from .backends._http import new_client

    owns = client is None
    http = client or new_client(timeout)
    try:
        resp = http.post(
            "https://api.cohere.com/v2/rerank",
            headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json"},
            json={"model": model, "query": query, "documents": docs, "top_n": len(docs)},
            timeout=timeout,
        )
        if resp.status_code >= 400:
            return None
        results = (resp.json() or {}).get("results") or []
        if not results:
            return None
        indices = [int(item["index"]) for item in results if "index" in item]
        scores = [float(item.get("relevance_score", 0.0)) for item in results if "index" in item]
        return _apply_index_order(rows, indices, reranker="cohere", scores=scores, limit=limit)
    except Exception:  # noqa: BLE001
        return None
    finally:
        if owns:
            http.close()


def _rerank_jina(
    query: str,
    rows: Sequence[Mapping[str, Any]],
    settings: Mapping[str, Any],
    *,
    limit: int | None,
    timeout: float,
    client: Any,
) -> list[dict[str, Any]] | None:
    key = str(settings.get("JINA_API_KEY") or "").strip()
    if not key:
        return None
    model = str(settings.get("reranker_model") or "").strip() or "jina-reranker-v2-base-multilingual"
    docs = [
        f"{str(r.get('title') or '')}\n{str(r.get('description') or '')}".strip() or str(r.get("url") or "")
        for r in rows
    ]
    from .backends._http import new_client

    owns = client is None
    http = client or new_client(timeout)
    try:
        resp = http.post(
            "https://api.jina.ai/v1/rerank",
            headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json"},
            json={"model": model, "query": query, "documents": docs, "top_n": len(docs)},
            timeout=timeout,
        )
        if resp.status_code >= 400:
            return None
        results = (resp.json() or {}).get("results") or []
        if not results:
            return None
        indices = [int(item["index"]) for item in results if "index" in item]
        scores = [float(item.get("relevance_score", 0.0)) for item in results if "index" in item]
        return _apply_index_order(rows, indices, reranker="jina", scores=scores, limit=limit)
    except Exception:  # noqa: BLE001
        return None
    finally:
        if owns:
            http.close()


def _rerank_ollama(
    query: str,
    rows: Sequence[Mapping[str, Any]],
    settings: Mapping[str, Any],
    *,
    limit: int | None,
    timeout: float,
    client: Any,
) -> list[dict[str, Any]] | None:
    raw_url = str(settings.get("reranker_ollama_url") or "http://127.0.0.1:11434").strip()
    base_url, err = normalize_loopback_url(raw_url, name="reranker_ollama_url", probe_path="/api/tags")
    if err or not base_url:
        return None
    model = str(settings.get("reranker_model") or "").strip() or "qwen2.5:3b"
    items_text = "\n".join(
        f"{i}. {str(r.get('title') or '')[:120]} | {str(r.get('url') or '')} | {str(r.get('description') or '')[:220]}"
        for i, r in enumerate(rows)
    )
    prompt = (
        f"Rank these search results from most to least relevant for the query: {query!r}.\n"
        f"Return JSON strictly as {{\"order\": [indices...]}} containing integers 0..{len(rows) - 1}.\n\n"
        f"{items_text}"
    )
    from .backends._http import new_client

    owns = client is None
    http = client or new_client(timeout)
    try:
        resp = http.post(
            f"{base_url}/api/chat",
            json={
                "model": model,
                "stream": False,
                "format": "json",
                "messages": [{"role": "user", "content": prompt}],
            },
            timeout=timeout,
        )
        if resp.status_code >= 400:
            return None
        content = ((resp.json() or {}).get("message") or {}).get("content") or ""
        parsed = json.loads(content)
        order = parsed.get("order") if isinstance(parsed, dict) else None
        if not isinstance(order, list):
            return None
        return _apply_index_order(
            rows, [int(x) for x in order if isinstance(x, (int, float))], reranker="ollama", limit=limit
        )
    except Exception:  # noqa: BLE001
        return None
    finally:
        if owns:
            http.close()


def rerank_results(
    query: str,
    rows: Sequence[Mapping[str, Any]],
    *,
    mode: str = "local",
    settings: Mapping[str, Any] | None = None,
    intent: str = "general",
    limit: int | None = None,
    timeout: float = 2.5,
    client: Any = None,
) -> list[dict[str, Any]]:
    """Re-rank search rows using ``local``, ``decision``, ``off``, or an opt-in model backend."""
    if not rows:
        return []
    cleaned_mode = str(mode or "local").strip().lower()
    if cleaned_mode == "off":
        out = [dict(r) for r in rows[: (max(1, int(limit)) if limit is not None else None)]]
        for pos, item in enumerate(out, start=1):
            item["position"] = pos
        return out

    cfg = settings or {}
    decision_provider = str(cfg.get("decision_model_provider") or "off").strip().lower()
    if cleaned_mode == "decision" or (cleaned_mode == "local" and decision_provider != "off"):
        res = _rerank_decision(query, rows, cfg, limit=limit, timeout=timeout, client=client)
        if res is not None:
            return res
    elif cleaned_mode == "llamacpp":
        res = _rerank_llamacpp(query, rows, cfg, limit=limit, timeout=timeout, client=client)
        if res is not None:
            return res
    elif cleaned_mode == "gemini":
        res = _rerank_gemini(query, rows, cfg, limit=limit, timeout=timeout, client=client)
        if res is not None:
            return res
    elif cleaned_mode == "cohere":
        res = _rerank_cohere(query, rows, cfg, limit=limit, timeout=timeout, client=client)
        if res is not None:
            return res
    elif cleaned_mode == "jina":
        res = _rerank_jina(query, rows, cfg, limit=limit, timeout=timeout, client=client)
        if res is not None:
            return res
    elif cleaned_mode == "ollama":
        res = _rerank_ollama(query, rows, cfg, limit=limit, timeout=timeout, client=client)
        if res is not None:
            return res

    return rerank_local(query, rows, intent=intent, limit=limit)


#: Human-readable criteria passed to System-1 ML decision models for each search vendor.
PROVIDER_CRITERIA: dict[str, str] = {
    "searxng": "Self-hosted metasearch engine for general web queries",
    "ddgs": "General-purpose web metasearch engine without API keys",
    "exa": "Neural semantic search, developer documentation, code, and research papers",
    "parallel": "Agentic search for technical docs, code, and structured web research",
    "firecrawl": "Web search and clean markdown page scraping for docs and general sites",
    "tavily": "Web search optimized for news, current events, and concise agent answers",
    "keenable": "General web search and page extraction",
    "brave": "Fast live web search, current events, and breaking news",
    "gemini": "Google Search grounding for up-to-date general facts, news, and docs",
    "perplexity": "Research-oriented web search across news, technical docs, and analysis",
    "deepseek": "Technical and code-focused search",
    "tinyfish": "General web search",
    "xai": "Live news and social/current-events search",
}


def _extract_choice_probabilities(
    payload: Any, valid_keys: set[str], *, question_key: str = "provider"
) -> dict[str, float] | None:
    if not isinstance(payload, dict):
        return None
    probs: Any = None
    answers = payload.get("answers")
    if isinstance(answers, dict):
        q = answers.get(question_key)
        if isinstance(q, dict):
            probs = q.get("probabilities")
    elif isinstance(answers, list) and answers and isinstance(answers[0], dict):
        probs = answers[0].get("probabilities")
    if probs is None and isinstance(payload.get(question_key), dict):
        probs = payload[question_key].get("probabilities")
    if not isinstance(probs, dict):
        return None
    out: dict[str, float] = {}
    for k, v in probs.items():
        if k in valid_keys:
            try:
                out[k] = float(v)
            except (TypeError, ValueError):
                continue
    return out or None


def decide_provider_probabilities(
    query: str,
    options: Mapping[str, str],
    *,
    provider: str,
    settings: Mapping[str, Any] | None = None,
    timeout: float = 1.5,
    client: Any = None,
) -> dict[str, float] | None:
    """Evaluate candidate search providers with a System-1 ML Decision Model.

    Supports ``gemini`` (``gemini-decision-1``), ``openai`` (``gpt-6-luna``),
    ``typesafe`` (``jev-latest`` / ``/v1/systemone``), and loopback ``llamacpp``
    (``/v1/systemone``). Returns ``None`` on ``off``, missing credentials, or error.
    """
    cleaned = str(provider or "off").strip().lower()
    if cleaned == "off" or len(options) < 2:
        return None

    cfg = settings or {}
    criteria = {str(k): str(v) for k, v in options.items()}
    valid_keys = set(criteria)
    model_override = str(cfg.get("decision_model") or "").strip()

    from .backends._http import new_client

    owns = client is None
    http = client or new_client(timeout)
    try:
        if cleaned == "gemini":
            key = str(cfg.get("GEMINI_API_KEY") or "").strip()
            if not key:
                return None
            model = model_override or "gemini-decision-1"
            resp = http.post(
                "https://generativelanguage.googleapis.com/v1beta/decisions",
                headers={"x-goog-api-key": key, "Content-Type": "application/json"},
                json={
                    "model": model,
                    "input": query,
                    "questions": {
                        "provider": {
                            "type": "choice",
                            "instructions": "Choose the best search provider for this query.",
                            "criteria": criteria,
                        }
                    },
                },
                timeout=timeout,
            )
        elif cleaned == "openai":
            key = str(cfg.get("OPENAI_API_KEY") or "").strip()
            if not key:
                return None
            model = model_override or "gpt-6-luna"
            lines = "\n".join(f"- {k}: {v}" for k, v in criteria.items())
            resp = http.post(
                "https://api.openai.com/v1/decisions",
                headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json"},
                json={
                    "model": model,
                    "input": f"Query: {query}\n\nProviders:\n{lines}",
                    "questions": [
                        {
                            "name": "provider",
                            "type": "choice",
                            "instructions": "Select the best search provider.",
                            "choices": list(criteria.keys()),
                        }
                    ],
                },
                timeout=timeout,
            )
        elif cleaned == "typesafe":
            key = str(cfg.get("TYPESAFE_API_KEY") or "").strip()
            if not key:
                return None
            model = model_override or "jev-latest"
            resp = http.post(
                "https://api.typesafe.ai/v1/systemone",
                headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json"},
                json={
                    "model": model,
                    "state": query,
                    "questions": {
                        "provider": {
                            "type": "choice",
                            "instructions": "Choose the best search provider for this query.",
                            "criteria": criteria,
                        }
                    },
                },
                timeout=timeout,
            )
        elif cleaned == "llamacpp":
            raw_url = str(cfg.get("decision_local_url") or "http://127.0.0.1:9931").strip()
            base_url, err = normalize_loopback_url(
                raw_url, name="decision_local_url", probe_path="/health"
            )
            if err or not base_url:
                return None
            body: dict[str, Any] = {
                "state": query,
                "questions": {
                    "provider": {
                        "type": "choice",
                        "instructions": "Choose the best search provider for this query.",
                        "criteria": criteria,
                    }
                },
            }
            if model_override:
                body["model"] = model_override
            resp = http.post(
                f"{base_url}/v1/systemone",
                headers={"Content-Type": "application/json"},
                json=body,
                timeout=timeout,
            )
        else:
            return None

        if resp.status_code >= 400:
            return None
        return _extract_choice_probabilities(resp.json(), valid_keys)
    except Exception:  # noqa: BLE001 - decision model never breaks routing
        return None
    finally:
        if owns:
            http.close()


def _extract_noul_probabilities(payload: Any, count: int) -> dict[int, float] | None:
    if not isinstance(payload, dict):
        return None
    answers = payload.get("answers")
    by_name: dict[str, Any] = {}
    if isinstance(answers, dict):
        by_name = answers
    elif isinstance(answers, list):
        for item in answers:
            if isinstance(item, dict) and item.get("name"):
                by_name[str(item["name"])] = item
    if not by_name:
        return None

    out: dict[int, float] = {}
    for idx in range(count):
        entry = by_name.get(f"r{idx}")
        if not isinstance(entry, dict):
            continue
        prob: float | None = None
        for key in ("probability", "prob", "score", "value"):
            if key in entry and entry[key] is not None:
                try:
                    prob = float(entry[key])
                    break
                except (TypeError, ValueError):
                    pass
        if prob is None and isinstance(entry.get("probabilities"), dict):
            pdict = entry["probabilities"]
            for yes_key in ("yes", "true", "True", "1"):
                if yes_key in pdict:
                    try:
                        prob = float(pdict[yes_key])
                        break
                    except (TypeError, ValueError):
                        pass
        if prob is not None:
            out[idx] = prob
    return out or None


def _rerank_decision(
    query: str,
    rows: Sequence[Mapping[str, Any]],
    settings: Mapping[str, Any],
    *,
    limit: int | None,
    timeout: float,
    client: Any,
) -> list[dict[str, Any]] | None:
    """Re-rank candidate search results in one forward pass via a System-1 ML Decision Model."""
    provider = str(settings.get("decision_model_provider") or "off").strip().lower()
    if provider == "off" or len(rows) < 2:
        return None

    model_override = str(settings.get("decision_model") or "").strip()
    items_text = "\n".join(
        f"{i}. {str(r.get('title') or '')[:120]} | {str(r.get('url') or '')} | {str(r.get('description') or '')[:220]}"
        for i, r in enumerate(rows)
    )
    input_text = f"Query: {query}\n\nCandidate search results:\n{items_text}"
    dict_questions = {
        f"r{i}": {
            "type": "noul",
            "instructions": f"Is search result #{i} directly relevant and useful for answering the query?",
        }
        for i in range(len(rows))
    }

    from .backends._http import new_client

    owns = client is None
    http = client or new_client(timeout)
    try:
        if provider == "gemini":
            key = str(settings.get("GEMINI_API_KEY") or "").strip()
            if not key:
                return None
            resp = http.post(
                "https://generativelanguage.googleapis.com/v1beta/decisions",
                headers={"x-goog-api-key": key, "Content-Type": "application/json"},
                json={
                    "model": model_override or "gemini-decision-1",
                    "input": input_text,
                    "questions": dict_questions,
                },
                timeout=timeout,
            )
        elif provider == "openai":
            key = str(settings.get("OPENAI_API_KEY") or "").strip()
            if not key:
                return None
            resp = http.post(
                "https://api.openai.com/v1/decisions",
                headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json"},
                json={
                    "model": model_override or "gpt-6-luna",
                    "input": input_text,
                    "questions": [
                        {
                            "name": f"r{i}",
                            "type": "noul",
                            "instructions": f"Is search result #{i} directly relevant and useful for the query?",
                        }
                        for i in range(len(rows))
                    ],
                },
                timeout=timeout,
            )
        elif provider == "typesafe":
            key = str(settings.get("TYPESAFE_API_KEY") or "").strip()
            if not key:
                return None
            resp = http.post(
                "https://api.typesafe.ai/v1/systemone",
                headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json"},
                json={
                    "model": model_override or "jev-latest",
                    "state": input_text,
                    "questions": dict_questions,
                },
                timeout=timeout,
            )
        elif provider == "llamacpp":
            raw_url = str(settings.get("decision_local_url") or "http://127.0.0.1:9931").strip()
            base_url, err = normalize_loopback_url(
                raw_url, name="decision_local_url", probe_path="/health"
            )
            if err or not base_url:
                return None
            body: dict[str, Any] = {"state": input_text, "questions": dict_questions}
            if model_override:
                body["model"] = model_override
            resp = http.post(
                f"{base_url}/v1/systemone",
                headers={"Content-Type": "application/json"},
                json=body,
                timeout=timeout,
            )
        else:
            return None

        if resp.status_code >= 400:
            return None
        probs = _extract_noul_probabilities(resp.json(), len(rows))
        if not probs:
            return None
        ordered_indices = sorted(range(len(rows)), key=lambda i: (-probs.get(i, 0.0), i))
        ordered_scores = [probs.get(i, 0.0) for i in ordered_indices]
        return _apply_index_order(
            rows,
            ordered_indices,
            reranker=f"decision:{provider}",
            scores=ordered_scores,
            limit=limit,
        )
    except Exception:  # noqa: BLE001 - fall back to local reranker
        return None
    finally:
        if owns:
            http.close()


def _rerank_llamacpp(
    query: str,
    rows: Sequence[Mapping[str, Any]],
    settings: Mapping[str, Any],
    *,
    limit: int | None,
    timeout: float,
    client: Any,
) -> list[dict[str, Any]] | None:
    raw_url = str(settings.get("reranker_llamacpp_url") or "http://127.0.0.1:9932").strip()
    base_url, err = normalize_loopback_url(
        raw_url, name="reranker_llamacpp_url", probe_path="/health"
    )
    if err or not base_url:
        return None
    model = (
        str(settings.get("reranker_llamacpp_model") or "").strip()
        or "ggml-org/Qwen3-Reranker-0.6B-Q8_0-GGUF"
    )
    docs = [
        f"{str(r.get('title') or '')}\n{str(r.get('description') or '')}".strip() or str(r.get("url") or "")
        for r in rows
    ]
    from .backends._http import new_client

    owns = client is None
    http = client or new_client(timeout)
    try:
        resp = http.post(
            f"{base_url}/v1/rerank",
            headers={"Content-Type": "application/json"},
            json={"model": model, "query": query, "documents": docs, "top_n": len(docs)},
            timeout=timeout,
        )
        if resp.status_code >= 400:
            return None
        results = (resp.json() or {}).get("results") or []
        if not results:
            return None
        indices = [int(item["index"]) for item in results if "index" in item]
        scores = [float(item.get("relevance_score", 0.0)) for item in results if "index" in item]
        return _apply_index_order(rows, indices, reranker="llamacpp", scores=scores, limit=limit)
    except Exception:  # noqa: BLE001
        return None
    finally:
        if owns:
            http.close()
