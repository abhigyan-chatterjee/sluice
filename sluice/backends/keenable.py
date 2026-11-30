"""Keenable: public endpoints without a key, keyed paths with one.

Contract: ``references/endpoints.md#keenable`` (lines 118-126) and PLAN.md:82-86.
``X-Keenable-Title: hermes-agent`` is mandatory on every request; fetch is a ``GET`` with
the target URL as a query parameter.
"""

from __future__ import annotations

from typing import Any, Sequence

from . import Backend, BackendSpec
from ._http import (
    call_timeout,
    DEFAULT_FETCH_TIMEOUT,
    DEFAULT_SEARCH_TIMEOUT,
    as_list,
    extract_error,
    extract_item,
    request_json,
    search_row,
)

SPEC = BackendSpec(
    id="keenable",
    label="Keenable",
    tiers=("keyless", "paid"),
    search=True,
    extract=True,
    secret_env="KEENABLE_API_KEY",
    summary="Public /public endpoints without a key, keyed paths with one; the X-Keenable-Title header is mandatory.",
    task="T5",
    settings=("KEENABLE_API_KEY", "KEENABLE_API_URL"),
)

KEENABLE_API_URL = "https://api.keenable.ai"
TITLE_HEADER = "hermes-agent"


class KeenableBackend(Backend):
    """Fetch is a GET with the target URL as a query parameter."""

    spec = SPEC
    capabilities = ("search", "extract")

    @property
    def base_url(self) -> str:
        return str(self.settings.get("KEENABLE_API_URL") or KEENABLE_API_URL).rstrip("/")

    def _headers(self, *, mode: str | None = None) -> dict[str, str]:
        headers = {"X-Keenable-Title": TITLE_HEADER, "Content-Type": "application/json"}
        if mode != "keyless" and self.key:
            headers["Authorization"] = f"Bearer {self.key}"
        return headers

    def _paths(self, *, mode: str | None = None) -> tuple[str, str]:
        use_keyed = mode != "keyless" and bool(self.key)
        suffix = "" if use_keyed else "/public"
        return f"/v1/search{suffix}", f"/v1/fetch{suffix}"

    def search(
        self,
        query: str,
        limit: int = 5,
        *,
        freshness: str | None = None,
        mode: str | None = None,
        **kwargs: Any,
    ) -> dict[str, Any]:
        if mode == "keyed" and not self.key:
            from ._http import failure, missing_key_message

            return failure(missing_key_message("KEENABLE_API_KEY", "keenable"), kind="config")
        path, _ = self._paths(mode=mode)
        safe_limit = max(1, min(int(limit), 20))
        effective = call_timeout(kwargs, DEFAULT_SEARCH_TIMEOUT)
        data, error = request_json(
            "POST",
            f"{self.base_url}{path}",
            vendor="keenable",
            headers=self._headers(mode=mode),
            json_body={"query": query, "max_results": safe_limit},
            timeout=effective,
        )
        if error is not None:
            return error
        rows = [
            search_row(
                hit.get("url") or "",
                hit.get("title") or "",
                hit.get("snippet") or hit.get("description") or "",
                index + 1,
                date=hit.get("date") or hit.get("published_date") or None,
            )
            for index, hit in enumerate(as_list((data or {}).get("results"))[:safe_limit])
        ]
        used_mode = "keyless" if mode == "keyless" or not self.key else "keyed"
        return {"ok": True, "results": rows, "items": [], "error": None, "quota": False,
                "out_of_credit": False, "retry_after": None, "status": 200, "kind": "ok",
                "mode": used_mode}

    def extract(
        self, urls: Sequence[str], *, mode: str | None = None, **kwargs: Any
    ) -> list[dict[str, Any]]:
        targets = [str(item) for item in urls]
        if mode == "keyed" and not self.key:
            from ._http import missing_key_message

            return [
                extract_error(url, missing_key_message("KEENABLE_API_KEY", "keenable"))
                for url in targets
            ]
        _, path = self._paths(mode=mode)
        items: list[dict[str, Any]] = []
        for url in targets:
            data, error = request_json(
                "GET",
                f"{self.base_url}{path}",
                vendor="keenable",
                headers=self._headers(mode=mode),
                params={"url": url},
                timeout=DEFAULT_FETCH_TIMEOUT,
            )
            if error is not None:
                items.append(extract_error(url, error["error"]))
                continue
            payload = data or {}
            content = payload.get("content") or payload.get("text") or ""
            if not content:
                items.append(extract_error(url, "Keenable returned no content for this URL"))
                continue
            items.append(
                extract_item(
                    payload.get("url") or url,
                    content,
                    payload.get("title") or "",
                )
            )
        return items
