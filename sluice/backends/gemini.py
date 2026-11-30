"""Gemini: Google Search grounding via ``generateContent`` with ``googleSearch``.

Uses ``gemini-3.5-flash-lite`` by default (overridable via ``gemini_model`` /
``GEMINI_SEARCH_MODEL``) because it is the current low-cost Flash-Lite model
supporting Google Search grounding.
"""

from __future__ import annotations

from typing import Any, Sequence
from urllib.parse import urljoin, urlsplit

from . import Backend, BackendSpec
from ._http import (
    DEFAULT_SEARCH_TIMEOUT,
    SIGNUP_URLS,
    as_list,
    call_timeout,
    failure,
    new_client,
    request_json,
    search_row,
)

SPEC = BackendSpec(
    id="gemini",
    label="Gemini",
    tiers=("free", "paid"),
    search=True,
    extract=False,
    secret_env="GEMINI_API_KEY",
    summary="Google Search grounding via Gemini generateContent (default gemini-3.5-flash-lite); paid tier by default.",
    task="T6",
    budget_ms=6000,
    settings=("GEMINI_API_KEY", "gemini_model", "GEMINI_SEARCH_MODEL", "GEMINI_BASE_URL"),
)

GEMINI_API_URL = "https://generativelanguage.googleapis.com"
DEFAULT_MODEL = "gemini-3.5-flash-lite"
_REDIRECT_PREFIX = "https://vertexaisearch.cloud.google.com/grounding-api-redirect/"


def _resolve_redirect(url: str, *, timeout: float = 1.5) -> str:
    """Resolve Vertex grounding redirect URLs to their public destination, or return *url*."""
    if not url.startswith(_REDIRECT_PREFIX):
        return url
    try:
        from ..ladder import _is_public_http_target
    except Exception:  # noqa: BLE001
        _is_public_http_target = None  # type: ignore[assignment]

    try:
        client = new_client(timeout=timeout)
        try:
            response = client.head(url, follow_redirects=False, timeout=timeout)
        finally:
            client.close()
        location = (response.headers.get("location") or "").strip()
        if not location:
            return url
        resolved = urljoin(url, location)
        parts = urlsplit(resolved)
        if parts.scheme.lower() not in ("http", "https") or not parts.netloc:
            return url
        if _is_public_http_target is not None and not _is_public_http_target(resolved):
            return url
        return resolved
    except Exception:  # noqa: BLE001 - redirect resolution is best effort
        return url


def _snippets_by_chunk(metadata: dict[str, Any]) -> dict[int, str]:
    """Map ``groundingChunkIndices`` from ``groundingSupports`` into concise snippets."""
    by_idx: dict[int, list[str]] = {}
    for support in as_list(metadata.get("groundingSupports")):
        if not isinstance(support, dict):
            continue
        segment = support.get("segment")
        text = str(segment.get("text") or "").strip() if isinstance(segment, dict) else ""
        if not text:
            continue
        for idx in as_list(support.get("groundingChunkIndices")):
            if isinstance(idx, int):
                bucket = by_idx.setdefault(idx, [])
                if text not in bucket:
                    bucket.append(text)
    return {idx: " ".join(parts)[:320] for idx, parts in by_idx.items()}


class GeminiBackend(Backend):
    """Search-only backend powered by Gemini Google Search grounding."""

    spec = SPEC
    capabilities = ("search",)

    @property
    def base_url(self) -> str:
        return str(self.settings.get("GEMINI_BASE_URL") or GEMINI_API_URL).rstrip("/")

    @property
    def model(self) -> str:
        raw = str(
            self.settings.get("gemini_model")
            or self.settings.get("GEMINI_SEARCH_MODEL")
            or DEFAULT_MODEL
        ).strip()
        return raw or DEFAULT_MODEL

    def missing_message(self) -> str:
        if self.key:
            return ""
        return (
            f"GEMINI_API_KEY is not set. Get a key at {SIGNUP_URLS['GEMINI_API_KEY']} "
            "(used for Gemini Google Search grounding)."
        )

    def search(
        self,
        query: str,
        limit: int = 5,
        *,
        freshness: str | None = None,
        **kwargs: Any,
    ) -> dict[str, Any]:
        missing = self.missing_message()
        if missing:
            return failure(missing, kind="config")
        safe_limit = max(1, min(int(limit), 20))
        effective = call_timeout(kwargs, DEFAULT_SEARCH_TIMEOUT)

        data, error = request_json(
            "POST",
            f"{self.base_url}/v1beta/models/{self.model}:generateContent",
            vendor="gemini",
            headers={
                "x-goog-api-key": self.key,
                "Content-Type": "application/json",
            },
            json_body={
                "contents": [
                    {
                        "parts": [
                            {
                                "text": (
                                    "Search the web and provide concise factual findings "
                                    f"for: {query}"
                                )
                            }
                        ]
                    }
                ],
                "tools": [{"googleSearch": {}}],
                "generationConfig": {"temperature": 0.0, "maxOutputTokens": 512},
            },
            timeout=effective,
        )
        if error is not None:
            msg = str(error.get("error") or "").lower()
            if any(token in msg for token in ("billing", "free tier", "grounding")):
                error = dict(error)
                error["quota"] = True
                error["out_of_credit"] = True
            return error

        payload = data if isinstance(data, dict) else {}
        envelope = payload.get("error")
        if isinstance(envelope, dict):
            message = str(envelope.get("message") or envelope.get("status") or "unknown error")
            return failure(f"Gemini returned an error envelope: {message}", kind="vendor")

        candidates = as_list(payload.get("candidates"))
        first = candidates[0] if candidates and isinstance(candidates[0], dict) else {}
        metadata = first.get("groundingMetadata")
        if not isinstance(metadata, dict):
            metadata = {}

        snippets = _snippets_by_chunk(metadata)
        chunks = as_list(metadata.get("groundingChunks"))
        rows: list[dict[str, Any]] = []
        seen_urls: set[str] = set()
        for idx, chunk in enumerate(chunks):
            if not isinstance(chunk, dict):
                continue
            web = chunk.get("web")
            if not isinstance(web, dict):
                continue
            raw_uri = str(web.get("uri") or "").strip()
            if not raw_uri:
                continue
            resolved_url = _resolve_redirect(raw_uri)
            if resolved_url in seen_urls:
                continue
            seen_urls.add(resolved_url)
            title = str(web.get("title") or "").strip()
            description = snippets.get(idx, "")
            rows.append(search_row(resolved_url, title, description, len(rows) + 1))
            if len(rows) >= safe_limit:
                break

        return {
            "ok": True,
            "results": rows,
            "items": [],
            "error": None,
            "quota": False,
            "out_of_credit": False,
            "retry_after": None,
            "status": 200,
            "kind": "ok",
            "mode": "keyed",
        }

    def extract(self, urls: Sequence[str], **kwargs: Any) -> list[dict[str, Any]]:
        raise NotImplementedError("gemini is search-only; extraction runs through the fetch ladder")
