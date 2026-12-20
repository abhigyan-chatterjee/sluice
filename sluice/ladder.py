"""Block classifier and fetch ladder.

Contract: PLAN.md:95-106 and RESEARCH-blocks.md:129-182 (§6, the feature spec). The classifier
is deterministic and offline: status, headers, cookie names, body markers, body size and
content type in, one of nine classes out. The ladder is policy, honest HTTP (``Sluice/1.0``
plus trafilatura), real Chromium through Playwright, then the Camofox REST server, then stop.

Hard rules this module enforces (PLAN.md:105):

* 401, 402 and 403 stop the ladder. A 403 is never retried, in this session or another.
* A 429 honours ``Retry-After`` and retries once, and only once.
* A CAPTCHA is never solved, no solver service is called, identity is never rotated.
* A robots.txt, ``X-Robots-Tag`` or ``Content-Signal`` disallow returns
  ``blocked_by_policy`` with the rule quoted.

Because ``tools/web_tools_truncate._trim_results`` drops every extract key except ``url``,
``title``, ``content``, ``error`` and ``blocked_by_policy`` (DESIGN.md:73-77), the class and
the final stage ride as one short line at the top of ``content`` instead of in ``metadata``.
"""

from __future__ import annotations

import re
import shutil
import subprocess
import time
from dataclasses import dataclass, field
from html import unescape
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping, Sequence
from urllib.parse import urljoin, urlparse

from .store import NS_ROBOTS, Store

#: The nine classes, in the order PLAN.md:98 lists them.
BLOCK_CLASSES: tuple[str, ...] = (
    "ok",
    "js_required",
    "rate_limited",
    "challenge",
    "forbidden",
    "auth_required",
    "payment_required",
    "policy_blocked",
    "error",
)

#: Classes that stop the ladder instead of climbing (RESEARCH-blocks.md:145-149).
STOP_CLASSES: frozenset[str] = frozenset(
    {"forbidden", "auth_required", "payment_required", "policy_blocked", "error"}
)

#: Classes a browser rung can plausibly fix, so a remembered verdict starts higher.
CLIMB_CLASSES: frozenset[str] = frozenset({"challenge", "js_required"})

#: Ladder rungs, cheapest first (RESEARCH-blocks.md:151-163).
STAGES: tuple[str, ...] = ("http", "chromium", "camofox")

CHROMIUM_TIMEOUT_SECONDS = 15
ROBOTS_TTL_SECONDS = 86400  # PLAN.md:99
HTTP_TIMEOUT_SECONDS = 20.0
RETRY_AFTER_CAP_SECONDS = 5.0
PDF_MAX_BYTES = 25 * 1024 * 1024
PDF_TIMEOUT_SECONDS = 8.0
USER_AGENT = "Sluice/1.0"
PROVENANCE_PREFIX = "[sluice: stage={stage} status={block_class}]"

#: Body text no legitimate page carries. Checked only when the status already looks like a
#: refusal, because a blog post may legitimately discuss CAPTCHAs.
_BODY_CHALLENGE_MARKERS = (
    "just a moment...",
    "attention required! | cloudflare",
    "cf_chl_opt",
    "cf_chl_prog",
    "px-captcha",
    "captcha-delivery.com",
    "enable javascript and cookies to continue",
    "_incapsula_resource",
)
_JS_HINTS = (
    "enable javascript",
    "javascript is required",
    "javascript must be enabled",
    "please turn on javascript",
    "requires javascript",
)
_COOKIE_MARKERS = (
    "__cf_bm",
    "cf_clearance",
    "datadome",
    "_px3",
    "visid_incap",
    "incap_ses",
    "_abck",
    "_fs_ch_",
    "_fs_cd_cp_",
)
_BLOCK_STATUSES = frozenset({401, 402, 403, 406, 429, 503})


# ── classifier ─────────────────────────────────────────────────────────────────────


def _lower_headers(headers: Mapping[str, str] | None) -> dict[str, str]:
    if not headers:
        return {}
    merged: dict[str, list[str]] = {}
    for key, value in headers.items():
        merged.setdefault(str(key).lower(), []).append(str(value))
    return {key: ", ".join(values) for key, values in merged.items()}


def classify(
    status: int,
    headers: Mapping[str, str] | None = None,
    body: bytes | str = b"",
    content_type: str = "",
) -> str:
    """Name what a response is. Deterministic, offline, no guessing.

    Vendor markers are checked before status codes because the status alone lies: Cloudflare
    challenges arrive as 2xx or 403, Imperva answers 200 with an 83-byte page, AWS WAF uses
    202/405, Kasada 429 and Fastly 406 (RESEARCH-blocks.md:42-61).
    """
    head = _lower_headers(headers)
    raw = body if isinstance(body, bytes) else str(body or "").encode("utf-8", "replace")
    text = raw.decode("utf-8", errors="replace")
    lowered = text[:20_000].lower()
    ctype = (content_type or head.get("content-type", "")).lower()
    size = len(raw)

    if _has_challenge_marker(status, head, lowered):
        return "challenge"
    if status == 401:
        return "auth_required"
    if status == 402 or "crawler-price" in head:
        return "payment_required"
    if status == 403:
        return "forbidden"
    if status == 429:
        return "rate_limited"
    if status == 503 and "retry-after" in head:
        return "rate_limited"
    if status >= 500:
        return "error"
    if status >= 400 or status == 0:
        return "error"

    # 2xx from here. A non-HTML body (JSON, plain text, PDF) has no shell to detect.
    if ctype and "html" not in ctype and "xml" not in ctype:
        return "ok"
    if _looks_like_js_shell(lowered, size):
        return "js_required"
    return "ok"


def _has_challenge_marker(status: int, head: Mapping[str, str], lowered_body: str) -> bool:
    """Vendor markers, strongest first (RESEARCH-blocks.md:51-61).

    A cookie name alone is diagnostic, not decisive: ``__cf_bm`` and ``_abck`` are set on
    successful responses too. Cookies only name a challenge when the status is also a block
    status.
    """
    if "challenge" in head.get("cf-mitigated", "").lower():
        return True
    if "protected" in head.get("x-datadome", "").lower():
        return True
    if head.get("x-amzn-waf-action", "").lower() in ("challenge", "captcha"):
        return True
    if head.get("x-amzn-waf-action") and status in (202, 405):
        return True
    if any(key.startswith("x-kpsdk-") for key in head):
        return True
    if head.get("sec-cpt") and status == 428:
        return True
    if head.get("akamai-grn") and status in (403, 428):
        return True
    if head.get("x-iinfo") and (status in (403, 429) or len(lowered_body) < 1024):
        return True
    if status in (406, 403) and any(token in head.get("set-cookie", "") for token in ("_fs_ch_", "_fs_cd_cp_")):
        return True
    if status in _BLOCK_STATUSES and any(token in head.get("set-cookie", "").lower() for token in _COOKIE_MARKERS):
        return True
    return any(marker in lowered_body for marker in _BODY_CHALLENGE_MARKERS)


def _looks_like_js_shell(lowered_body: str, size: int) -> bool:
    # Strip script/style/noscript first so harmless <noscript> UI banners inside full
    # static HTML articles (e.g. medlineplus.gov) never trigger a false js_required.
    visible = re.sub(
        r"<(script|style|noscript|template)\b.*?</\1>|<[^>]+>",
        " ",
        lowered_body,
        flags=re.DOTALL,
    )
    words = visible.split()
    if len(words) < 8 and size < 600:
        return True
    if any(hint in lowered_body for hint in _JS_HINTS):
        return len(words) < 80
    return False


# ── policy stage ──────────────────────────────────────────────────────────────────


@dataclass
class RobotsRules:
    """One origin's rules for our token, merged from every matching group."""

    rules: list[tuple[bool, str]] = field(default_factory=list)  # (allow?, pattern)
    crawl_delay: float | None = None
    source_status: int = 200

    def allowed(self, path: str) -> tuple[bool, str]:
        """Longest match wins; Allow wins a tie (RFC 9309 §2.2.2)."""
        best: tuple[int, bool, str] | None = None
        for allow, pattern in self.rules:
            if not pattern:
                continue
            if _match_rule(pattern, path):
                score = len(pattern)
                if best is None or score > best[0] or (score == best[0] and allow and not best[1]):
                    best = (score, allow, pattern)
        if best is None:
            return True, ""
        return best[1], best[2]


def _match_rule(pattern: str, path: str) -> bool:
    anchored = pattern.endswith("$")
    body = pattern[:-1] if anchored else pattern
    regex = re.escape(body).replace(r"\*", ".*") + ("$" if anchored else ".*")
    try:
        return re.match(regex, path) is not None
    except re.error:  # pragma: no cover - re.escape output is always valid
        return False


def parse_robots(text: str, *, token: str = "sluice") -> RobotsRules:
    """Parse robots.txt for our product token, falling back to the ``*`` group.

    Groups are separated by blank lines (RFC 9309 §2.2.1); a ``User-agent`` line that
    follows rules starts a new group even without a blank line, which is how most real
    files are written. A group with no rules means "no restriction" and must still shadow
    the ``*`` group for the agents it names.
    """
    normalized = (text or "").replace("\r\n", "\n").replace("\r", "\n")
    groups: list[tuple[list[str], list[tuple[bool, str]], float | None]] = []

    def flush(agents: list[str], rules: list[tuple[bool, str]], delay: float | None) -> None:
        if agents:
            groups.append((list(agents), list(rules), delay))

    agents: list[str] = []
    rules: list[tuple[bool, str]] = []
    delay: float | None = None
    for raw in normalized.split("\n"):
        line = raw.split("#", 1)[0].strip()
        if not line:
            flush(agents, rules, delay)
            agents, rules, delay = [], [], None
            continue
        if ":" not in line:
            continue
        key, value = line.split(":", 1)
        key = key.strip().lower()
        value = value.strip()
        if key == "user-agent":
            if rules:
                flush(agents, rules, delay)
                agents, rules, delay = [], [], None
            agents.append(value.lower())
        elif key in ("allow", "disallow"):
            if agents:
                rules.append((key == "allow", value))
        elif key == "crawl-delay":
            try:
                delay = float(value)
            except ValueError:
                delay = None
    flush(agents, rules, delay)

    exact_rules: list[tuple[bool, str]] | None = None
    exact_delay: float | None = None
    wildcard_rules: list[tuple[bool, str]] | None = None
    wildcard_delay: float | None = None
    for group_agents, group_rules, group_delay in groups:
        names = [agent.split("/")[0].strip() for agent in group_agents]
        if token in names and exact_rules is None:
            exact_rules, exact_delay = group_rules, group_delay
        if "*" in names and wildcard_rules is None:
            wildcard_rules, wildcard_delay = group_rules, group_delay
    if exact_rules is not None:
        return RobotsRules(rules=exact_rules, crawl_delay=exact_delay)
    if wildcard_rules is not None:
        return RobotsRules(rules=wildcard_rules, crawl_delay=wildcard_delay)
    return RobotsRules()


def robots_allowed(
    url: str,
    *,
    store: Store | None = None,
    client: Any = None,
    now: float | None = None,
) -> tuple[bool, str]:
    """``(allowed, rule)`` for one URL, from a 24 h per-origin cache.

    RFC 9309: a 4xx answer means crawlable, a 5xx answer means treat as disallowed
    (RESEARCH-blocks.md:109-112). A transport error is not an answer; the fetch proceeds and
    reports its own failure.
    """
    parsed = urlparse(url)
    origin = f"{parsed.scheme}://{parsed.netloc}"
    path = parsed.path or "/"
    if parsed.query:
        path = f"{path}?{parsed.query}"
    stamp = time.time() if now is None else float(now)

    cached = store.cache_get(NS_ROBOTS, origin, now=stamp) if store is not None else None
    if cached is None:
        status, text = _fetch_robots(origin, client)
        cached = {"status": status, "text": text}
        if store is not None:
            store.cache_put(NS_ROBOTS, origin, cached, ROBOTS_TTL_SECONDS, now=stamp)

    status = int(cached.get("status") or 0)
    if 400 <= status < 500:
        return True, ""
    if status >= 500:
        return False, f"robots.txt returned HTTP {status}, treated as disallow (RFC 9309)"
    if status == 0:
        return True, ""

    rules = parse_robots(str(cached.get("text") or ""))
    allowed, pattern = rules.allowed(path)
    if allowed:
        return True, ""
    return False, pattern


#: Hostnames that are always non-public, even when private URLs are allowed.
_BLOCKED_HOSTNAMES = frozenset({"metadata.google.internal", "metadata.goog"})


def _is_public_http_target(url: str) -> bool:
    """True if ``url`` is an http(s) URL whose host resolves to a public address.

    Redirect-hop and navigation guard for the ladder's own fetches: Hermes
    already refuses a private requested URL, but a public URL can redirect (or,
    in Chromium, navigate) to a LAN or cloud metadata address afterwards.
    Prefers Hermes' ``tools.url_safety.is_safe_url`` when running inside
    Hermes; the stdlib fallback checks the same classes (private, loopback,
    link-local including 169.254.169.254, reserved, multicast, unspecified
    and 100.64/10 CGNAT) and fails closed on DNS errors.
    """
    try:
        from tools.url_safety import is_safe_url as _hermes_is_safe_url  # type: ignore

        return bool(_hermes_is_safe_url(url))
    except ImportError:
        pass
    except Exception:  # noqa: BLE001 - a broken safety import must not open the gate
        return False
    try:
        parsed = urlparse(url)
        if parsed.scheme not in ("http", "https"):
            return False
        hostname = (parsed.hostname or "").lower()
        if not hostname or hostname in _BLOCKED_HOSTNAMES:
            return False
        if hostname in ("localhost",):
            return False
        import ipaddress
        import socket

        # A literal IP needs no DNS.
        try:
            ip = ipaddress.ip_address(hostname)
        except ValueError:
            ip = None
        if ip is not None:
            if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
                ip = ip.ipv4_mapped
            return _is_global_ip(ip)
        try:
            infos = socket.getaddrinfo(hostname, None)
        except Exception:  # noqa: BLE001 - fail closed on DNS errors
            return False
        for info in infos:
            sockaddr = info[4]
            if not sockaddr:
                return False
            try:
                resolved = ipaddress.ip_address(sockaddr[0])
            except ValueError:
                return False
            if isinstance(resolved, ipaddress.IPv6Address) and resolved.ipv4_mapped is not None:
                resolved = resolved.ipv4_mapped
            if not _is_global_ip(resolved):
                return False
        return bool(infos)
    except Exception:  # noqa: BLE001 - parsing edge cases fail closed
        return False


def _is_global_ip(ip: Any) -> bool:
    """True only for a globally routable address (stdlib complement of the allowlist)."""
    if getattr(ip, "is_unspecified", False) or getattr(ip, "is_loopback", False):
        return False
    if getattr(ip, "is_private", False) and getattr(ip, "is_global", True) is False:
        # Plain is_private covers CGNAT-adjacent ranges on newer Pythons; the
        # explicit 100.64/10 check below keeps the floor stable across versions.
        return False
    if getattr(ip, "is_link_local", False) or getattr(ip, "is_multicast", False):
        return False
    if getattr(ip, "is_reserved", False):
        return False
    if getattr(ip, "is_global", True) is False:
        return False
    try:
        import ipaddress

        if ip in ipaddress.ip_network("100.64.0.0/10"):
            return False
        if ip in ipaddress.ip_network("169.254.0.0/16"):
            return False
    except Exception:  # noqa: BLE001 - a failed range check fails closed
        return False
    return True


def _redirect_target_from_response(response: Any) -> str | None:
    """The redirect target visible from inside an httpx response hook.

    ``response.next_request`` is usually ``None`` inside hooks (populated later
    by the follower), so ``Location`` is resolved first and ``next_request`` is
    only a fallback.
    """
    if not getattr(response, "is_redirect", False):
        return None
    location = (getattr(response, "headers", {}) or {}).get("location")
    if location:
        return urljoin(str(getattr(response, "url", "")), str(location))
    next_request = getattr(response, "next_request", None)
    return str(next_request.url) if next_request else None


def _ssrf_response_hook(response: Any) -> None:
    """httpx ``response`` event hook: refuse a redirect to a non-public target.

    httpx fires response hooks per hop before the follower issues the next
    request, so raising here aborts the chain before any private address is
    dialed. The raise is caught by the stage as an ``error`` outcome (a stop
    class), so the ladder ends without trying a browser rung against the
    private address.
    """
    target = _redirect_target_from_response(response)
    if not target:
        return
    if not _is_public_http_target(target):
        try:
            import httpx

            raise httpx.RequestError(
                f"redirect to non-public URL blocked by SSRF guard: {target}",
                request=getattr(response, "request", None),
            )
        except ImportError:
            raise ValueError(f"redirect to non-public URL blocked by SSRF guard: {target}")


def page_client(timeout: float):
    """A page-fetch client that refuses redirect hops to non-public targets.

    Only the ladder's page fetches (robots.txt and the HTTP rung) use this.
    Vendor API clients, SearXNG, the Camofox localhost server and local tiers
    keep the plain ``new_client`` so legitimate loopback/lan targets they run
    against are untouched.
    """
    from .backends._http import new_client

    client = new_client(timeout)
    _ensure_redirect_guard(client)
    return client


def _ensure_redirect_guard(client: Any) -> None:
    """Attach the SSRF response hook to ``client`` (once, best-effort)."""
    try:
        hooks = getattr(client, "event_hooks", None)
        if hooks is None:
            return
        if isinstance(hooks, dict):
            responses = hooks.get("response") or []
            if _ssrf_response_hook not in responses:
                responses = [*responses, _ssrf_response_hook]
                hooks["response"] = responses
                try:
                    client.event_hooks = hooks
                except Exception:  # noqa: BLE001 - some clients hold hooks read-only
                    pass
    except Exception:  # noqa: BLE001 - a faked client must not stop the fetch
        return


def _fetch_robots(origin: str, client: Any) -> tuple[int, str]:
    owns = client is None
    http = client or page_client(10.0)
    try:
        response = http.get(
            f"{origin}/robots.txt",
            headers={"User-Agent": USER_AGENT, "Accept": "text/plain"},
        )
    except Exception:  # noqa: BLE001 - an unreachable origin is not a robots verdict
        return 0, ""
    finally:
        if owns:
            http.close()
    return response.status_code, response.text or ""


def response_policy_block(headers: Mapping[str, str] | None) -> str | None:
    """A rule quoted from ``X-Robots-Tag`` or ``Content-Signal``, or ``None``.

    ``ai-train`` is deliberately not checked: it governs model training, not whether this
    user's extraction request may read the page. ``search=no`` and ``ai-input=no`` are.
    """
    head = _lower_headers(headers)
    tag = head.get("x-robots-tag", "")
    for directive in ("noindex", "noai", "none"):
        if directive in tag.lower():
            return f"X-Robots-Tag: {tag}"
    signal = head.get("content-signal", "")
    for directive in ("search=no", "ai-input=no"):
        if directive in signal.lower():
            return f"Content-Signal: {signal}"
    return None


# ── stages ────────────────────────────────────────────────────────────────────────


@dataclass
class StageOutcome:
    """What one rung saw. ``skipped`` means the engine is not installed, not that it failed."""

    stage: str
    block_class: str
    status: int | None = None
    url: str = ""
    title: str = ""
    content: str = ""
    error: str | None = None
    skipped: bool = False
    reason: str = ""
    elapsed_ms: float = 0.0
    signals: list[str] = field(default_factory=list)
    http_headers: dict[str, str] = field(default_factory=dict)
    cookies: list[dict[str, Any]] = field(default_factory=list)

    def report(self) -> dict[str, Any]:
        return {
            "stage": self.stage,
            "block_class": self.block_class,
            "status": self.status,
            "ms": self.elapsed_ms,
            "skipped": self.skipped,
            "reason": self.reason,
            "signals": list(self.signals),
        }


def _curl_cffi_attempt(
    url: str, *, timeout: float, prefer_markdown: bool = True
) -> StageOutcome | None:
    """Optional TLS-impersonating HTTP fetch via ``curl_cffi`` (no JS, SSRF-guarded).

    Returns ``None`` when ``curl_cffi`` is not installed so callers keep the primary
    ``httpx`` outcome unchanged. Manually validates every redirect hop against
    ``_is_public_http_target`` and refuses policy-blocked responses.
    """
    try:
        from curl_cffi import requests as cffi_requests
    except ImportError:
        return None

    accept = (
        "text/markdown, text/html;q=0.9, application/xhtml+xml;q=0.9, application/xml;q=0.8, */*;q=0.7"
        if prefer_markdown
        else "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8"
    )
    current = url
    headers_req = {"Accept": accept, "Accept-Language": f"{host_locale()},en;q=0.8"}
    try:
        for _ in range(6):
            if not _is_public_http_target(current):
                return StageOutcome(
                    stage="http",
                    block_class="error",
                    url=current,
                    error=f"redirect to non-public URL blocked by SSRF guard: {current}",
                    signals=["http:curl_cffi"],
                )
            response = cffi_requests.get(
                current,
                headers=headers_req,
                impersonate="chrome",
                timeout=timeout,
                allow_redirects=False,
            )
            status = int(getattr(response, "status_code", 0) or 0)
            resp_headers = {str(k).lower(): str(v) for k, v in (response.headers or {}).items()}
            if status in (301, 302, 303, 307, 308):
                loc = resp_headers.get("location", "").strip()
                if not loc:
                    break
                current = urljoin(current, loc)
                continue
            body = response.content or b""
            content_type = resp_headers.get("content-type", "")
            block_class = classify(status, resp_headers, body, content_type)
            sig = list(signals(resp_headers, body))
            sig.append("http:curl_cffi")
            outcome = StageOutcome(
                stage="http",
                block_class=block_class,
                status=status,
                url=str(getattr(response, "url", "") or current),
                http_headers=resp_headers,
                signals=sig,
            )
            if block_class == "ok":
                lowered_ctype = content_type.split(";", 1)[0].strip().lower()
                if lowered_ctype == "application/pdf" or body.startswith(b"%PDF-"):
                    pdf_text = _extract_pdf_text(body)
                    if pdf_text:
                        outcome.content = pdf_text
                        outcome.signals.append("pdf:pdftotext")
                    else:
                        outcome.block_class = "error"
                        outcome.error = "PDF extraction unavailable or returned no readable text"
                elif any(
                    lowered_ctype == token or lowered_ctype.startswith(token)
                    for token in _PASSTHROUGH_CONTENT_TYPES
                ):
                    text = (response.text or "").strip()
                    outcome.content = text
                    outcome.title = _markdown_title(text) if "markdown" in lowered_ctype else ""
                else:
                    outcome.title = page_title(response.text or "")
                    outcome.content = extract_text(body, outcome.url)
                    if (
                        ("html" in lowered_ctype or "xml" in lowered_ctype or not lowered_ctype)
                        and _is_title_only_shell(outcome.content, outcome.title)
                    ):
                        outcome.block_class = "js_required"
                        outcome.signals.append("title_only_shell")
            elif block_class in ("challenge", "forbidden", "auth_required", "payment_required", "rate_limited"):
                outcome.error = f"HTTP {status} classified as {block_class}"
            return outcome
    except Exception:  # noqa: BLE001 - optional TLS retry must never crash http_stage
        return None
    return None


def http_stage(
    url: str,
    *,
    client: Any = None,
    timeout: float = HTTP_TIMEOUT_SECONDS,
    sleep: Callable[[float], None] = time.sleep,
    prefer_markdown: bool = True,
) -> StageOutcome:
    """Stage 1: honest HTTP, optional Markdown negotiation, trafilatura extraction.

    When *client* is not injected and honest ``httpx`` hits a ``challenge`` (with no
    policy disallow header), retries once using ``curl_cffi`` Chrome TLS impersonation.
    Hard stops (401/402/403/404/policy blocks) are never retried.
    """
    started = time.monotonic()
    owns = client is None
    http = client or page_client(timeout)
    _ensure_redirect_guard(http)
    try:
        outcome = _http_attempt(http, url, timeout=timeout, prefer_markdown=prefer_markdown)
        if outcome.block_class == "rate_limited":
            wait = _retry_after(outcome.http_headers)
            if wait is not None and wait <= RETRY_AFTER_CAP_SECONDS:
                sleep(wait)
                outcome = _http_attempt(http, url, timeout=timeout, prefer_markdown=prefer_markdown)
        elif outcome.block_class == "error" and (outcome.status or 0) >= 500:
            outcome = _http_attempt(http, url, timeout=timeout, prefer_markdown=prefer_markdown)
        elif (
            owns
            and outcome.block_class == "challenge"
            and not response_policy_block(outcome.http_headers)
        ):
            tls_outcome = _curl_cffi_attempt(url, timeout=timeout, prefer_markdown=prefer_markdown)
            if tls_outcome is not None and tls_outcome.block_class == "ok":
                outcome = tls_outcome
    except Exception as exc:  # noqa: BLE001 - one URL never raises the batch
        outcome = StageOutcome(
            stage="http", block_class="error", url=url, error=f"http stage failed: {exc}"
        )
    finally:
        if owns:
            http.close()
    outcome.elapsed_ms = round((time.monotonic() - started) * 1000, 1)
    return outcome


_PASSTHROUGH_CONTENT_TYPES: tuple[str, ...] = (
    "text/markdown",
    "text/x-markdown",
    "text/plain",
    "application/json",
)


def _markdown_title(text: str) -> str:
    for line in (text or "").splitlines():
        stripped = line.strip()
        if stripped.startswith("# "):
            return stripped[2:].strip()
    return ""


_COOKIE_BANNER_PHRASES: tuple[str, ...] = (
    "technologies like cookies",
    "consenting to these technologies",
    "we use cookies",
    "accept all cookies",
    "manage consent",
    "cookie preferences",
)

_COMMUNITY_EXTRACT_HOSTS: tuple[str, ...] = (
    "news.ycombinator.com",
    "reddit.com",
    "stackoverflow.com",
    "stackexchange.com",
    "serverfault.com",
    "superuser.com",
    "askubuntu.com",
)


def _is_community_extract_url(url: str) -> bool:
    try:
        host = (urlparse(str(url or "")).hostname or "").strip().lower().rstrip(".")
    except ValueError:
        return False
    if not host:
        return False
    if any(host == d or host.endswith("." + d) for d in _COMMUNITY_EXTRACT_HOSTS):
        return True
    first = host.split(".", 1)[0]
    return first in ("discourse", "discussion", "discussions", "forum", "community")


def _looks_like_cookie_banner(text: str) -> bool:
    clean = (text or "").strip().lower()
    if not clean or len(clean) >= 2500:
        return False
    hits = sum(1 for phrase in _COOKIE_BANNER_PHRASES if phrase in clean)
    return hits >= 1


def _extract_pdf_text(body: bytes, *, timeout: float = PDF_TIMEOUT_SECONDS) -> str:
    """Extract text from PDF bytes via system ``pdftotext`` (no raw ``%PDF-`` output)."""
    if not body or len(body) > PDF_MAX_BYTES:
        return ""
    binary = shutil.which("pdftotext")
    if not binary:
        return ""
    try:
        proc = subprocess.run(
            [binary, "-layout", "-q", "-", "-"],
            input=body,
            capture_output=True,
            timeout=timeout,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return ""
    if proc.returncode != 0 or not proc.stdout:
        return ""
    text = proc.stdout.decode("utf-8", errors="replace").strip()
    if not text or text.startswith("%PDF-"):
        return ""
    return redact_sensitive_text(text)


def _is_title_only_shell(content: str, title: str) -> bool:
    body = (content or "").strip()
    if len(body) >= 80:
        return False
    if not body:
        return True
    lines = [re.sub(r"[\s#\-\|:]+", " ", ln).strip().lower() for ln in body.splitlines() if ln.strip()]
    unique_lines = list(dict.fromkeys(lines))
    norm_body = " ".join(unique_lines).strip()
    norm_title = re.sub(r"[\s#\-\|:]+", " ", (title or "")).strip().lower()
    if norm_title and (
        norm_body == norm_title
        or norm_title.startswith(norm_body)
        or norm_body.replace(norm_title, "").strip() == ""
    ):
        return True
    return False


def _http_attempt(
    http: Any, url: str, *, timeout: float, prefer_markdown: bool = True
) -> StageOutcome:
    accept = (
        "text/markdown, text/html;q=0.9, application/xhtml+xml;q=0.9, application/xml;q=0.8, */*;q=0.7"
        if prefer_markdown
        else "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8"
    )
    headers = {
        "User-Agent": USER_AGENT,
        "Accept": accept,
        "Accept-Language": f"{host_locale()},en;q=0.8",
        "Accept-Encoding": "gzip, deflate",
    }
    try:
        response = http.get(url, headers=headers, timeout=timeout, follow_redirects=True)
    except Exception as exc:  # noqa: BLE001
        return StageOutcome(stage="http", block_class="error", url=url, error=str(exc))

    body = response.content or b""
    content_type = response.headers.get("content-type", "")
    block_class = classify(response.status_code, response.headers, body, content_type)
    final_url = str(response.url)
    outcome = StageOutcome(
        stage="http",
        block_class=block_class,
        status=response.status_code,
        url=final_url,
        http_headers={key.lower(): value for key, value in response.headers.items()},
        cookies=cookie_list(response),
        signals=signals(response.headers, body),
    )
    if block_class == "ok":
        lowered_ctype = content_type.split(";", 1)[0].strip().lower()
        if lowered_ctype == "application/pdf" or body.startswith(b"%PDF-"):
            pdf_text = _extract_pdf_text(body)
            if pdf_text:
                outcome.content = pdf_text
                outcome.signals.append("pdf:pdftotext")
            else:
                outcome.block_class = "error"
                outcome.error = "PDF extraction unavailable or returned no readable text"
        elif any(lowered_ctype == token or lowered_ctype.startswith(token) for token in _PASSTHROUGH_CONTENT_TYPES):
            text = (response.text or "").strip()
            outcome.content = text
            outcome.title = _markdown_title(text) if "markdown" in lowered_ctype else ""
        else:
            outcome.title = page_title(response.text or "")
            outcome.content = extract_text(body, final_url)
            if (
                ("html" in lowered_ctype or "xml" in lowered_ctype or not lowered_ctype)
                and _is_title_only_shell(outcome.content, outcome.title)
            ):
                outcome.block_class = "js_required"
                outcome.signals.append("title_only_shell")
    elif block_class in ("challenge", "forbidden", "auth_required", "payment_required", "rate_limited"):
        outcome.error = f"HTTP {response.status_code} classified as {block_class}"
    return outcome


def playwright_chromium_build() -> str | None:
    """The managed Chromium build Playwright downloaded, or ``None``.

    ``manage.py`` owns the probe because ``hermes sluice-search doctor`` reports the same fact;
    the import is local so ``ladder`` stays importable without the manager's dependencies.
    """
    from .manage import _playwright_chromium_dir

    found = _playwright_chromium_dir()
    return str(found) if found is not None else None


def packaged_chromium_path() -> str:
    """The first Chromium/Chrome binary on ``PATH``, or ``""``.

    ``manage.CHROMIUM_BINARIES`` fixes the order (Chrome before Chromium); the ladder uses
    the same list so doctor's "packaged chromium" line and the chromium rung agree.
    """
    import shutil

    from .manage import CHROMIUM_BINARIES

    for binary in CHROMIUM_BINARIES:
        found = shutil.which(binary)
        if found:
            return found
    return ""


def _preferred_chrome_path() -> str:
    """Return a system Chrome/Chromium binary if installed (cross-platform)."""
    for binary in ("google-chrome", "google-chrome-stable", "chromium", "chromium-browser"):
        found = shutil.which(binary)
        if found:
            return found
    for candidate in (
        "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
        r"C:\Program Files\Google\Chrome\Application\chrome.exe",
        r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
    ):
        if Path(candidate).exists():
            return candidate
    return ""


def _launch_chromium(chromium: Any, args: Sequence[str], executable_path: str | None) -> Any:
    """Launch the full browser with ``--enable-automation`` removed."""
    kwargs: dict[str, Any] = {
        "headless": False,
        "args": list(args),
        "ignore_default_args": ["--enable-automation"],
    }
    if executable_path:
        kwargs["executable_path"] = executable_path
    try:
        return chromium.launch(**kwargs)
    except TypeError:
        kwargs.pop("ignore_default_args", None)
        return chromium.launch(**kwargs)


def _chromium_skipped(url: str, exc: BaseException) -> StageOutcome:
    return StageOutcome(
        stage="chromium",
        block_class="error",
        url=url,
        skipped=True,
        reason=(
            f"Chromium is not installed for Playwright ({exc}); "
            "run `hermes sluice-search install playwright`"
        ),
    )


def _normalize_tab_url(url: str) -> str:
    return str(url or "").split("#", 1)[0].rstrip("/")


def chromium_stage(
    url: str,
    *,
    cookies: Sequence[Mapping[str, Any]] = (),
    timeout: float = CHROMIUM_TIMEOUT_SECONDS,
    locale: str | None = None,
    timezone_id: str | None = None,
    cdp_url: str = "",
    lent_urls: Sequence[str] = (),
    settings: Mapping[str, Any] | None = None,
) -> StageOutcome:
    """Stage 2: real Chromium via optional local CDP attach or Playwright launch.

    ``headless=False`` plus ``--headless=new`` runs the full browser without a display;
    Playwright's own ``headless=True`` launches the shell, which has no ``window.chrome``,
    no plugins and a ``HeadlessChrome`` user agent.
    ``--disable-blink-features=AutomationControlled`` clears ``navigator.webdriver``
    without a detectable JS patch.

    When *cdp_url* is a valid loopback address and responds to ``connect_over_cdp``,
    Sluice opens a fresh page inside the user's running browser (or reads a user-lent
    tab's live DOM without navigating or closing it), attaches the SSRF and domain
    navigation guard on that page only, and closes only the page it opened on exit.
    """
    started = time.monotonic()
    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        return StageOutcome(
            stage="chromium",
            block_class="error",
            url=url,
            skipped=True,
            reason="Playwright is not installed (run `hermes sluice-search install playwright`)",
        )

    browser_locale = normalize_locale(locale) if locale else host_locale()
    zone = timezone_id or host_timezone()
    args = [
        "--headless=new",
        "--disable-blink-features=AutomationControlled",
        f"--lang={browser_locale}",
        "--window-size=1440,900",
    ]
    valid_cdp = ""
    if str(cdp_url or "").strip():
        from .config import normalize_cdp_url

        valid_cdp, _ = normalize_cdp_url(cdp_url)

    try:
        with sync_playwright() as runtime:
            browser = None
            attached_cdp = False
            if valid_cdp and callable(getattr(runtime.chromium, "connect_over_cdp", None)):
                try:
                    browser = runtime.chromium.connect_over_cdp(
                        valid_cdp, timeout=min(int(timeout * 1000), 5_000)
                    )
                    attached_cdp = True
                except Exception:  # noqa: BLE001 - fall back to local launch if CDP unavailable
                    browser = None

            if browser is None:
                # Prefer real installed Google Chrome for authentic Client Hints/TLS;
                # otherwise Playwright's managed build wins over generic Chromium.
                real_chrome = _preferred_chrome_path()
                managed_build = playwright_chromium_build()
                executable_path = (
                    real_chrome
                    or (None if managed_build is not None else packaged_chromium_path())
                    or None
                )
                try:
                    browser = _launch_chromium(runtime.chromium, args, executable_path)
                except Exception as first_exc:  # noqa: BLE001 - missing browser binary
                    if real_chrome and managed_build is not None:
                        fallback: str | None = None
                    elif executable_path is None:
                        fallback = packaged_chromium_path() or ""
                    else:
                        fallback = ""
                    if fallback == "" and not (real_chrome and managed_build is not None):
                        return _chromium_skipped(url, first_exc)
                    try:
                        browser = _launch_chromium(runtime.chromium, args, fallback or None)
                    except Exception as exc:  # noqa: BLE001
                        return _chromium_skipped(url, exc)

            owns_context = True
            context = None
            page = None
            reused_lent_tab = False
            try:
                existing_contexts = list(getattr(browser, "contexts", None) or [])
                if attached_cdp and lent_urls:
                    lent_set = {_normalize_tab_url(u) for u in lent_urls if u}
                    want = _normalize_tab_url(url)
                    if want in lent_set:
                        for ctx in existing_contexts:
                            for candidate_page in list(getattr(ctx, "pages", None) or []):
                                if _normalize_tab_url(getattr(candidate_page, "url", "")) == want:
                                    page = candidate_page
                                    context = ctx
                                    owns_context = False
                                    reused_lent_tab = True
                                    break
                            if reused_lent_tab:
                                break

                if reused_lent_tab and page is not None:
                    html = sanitize_html_for_extract(page.content())
                    page_url = str(getattr(page, "url", "") or url)
                    block_class = classify(200, {"content-type": "text/html"}, html, "text/html")
                    outcome = StageOutcome(
                        stage="chromium",
                        block_class=block_class,
                        status=200,
                        url=page_url,
                        title=page.title(),
                        http_headers={"content-type": "text/html"},
                        signals=["via cdp lent-tab"],
                    )
                    if block_class == "ok":
                        outcome.content = extract_text(html.encode("utf-8"), page_url)
                    outcome.elapsed_ms = round((time.monotonic() - started) * 1000, 1)
                    return outcome

                # Only explicitly lent tabs may use the attached profile.
                context = browser.new_context(
                    locale=browser_locale,
                    timezone_id=zone,
                    viewport={"width": 1440, "height": 900},
                )
                if cookies and not attached_cdp:
                    try:
                        context.add_cookies([dict(cookie) for cookie in cookies])
                    except Exception:  # noqa: BLE001 - a bad cookie must not kill the rung
                        pass
                nav_blocked: dict[str, str | None] = {"target": None, "reason": None}
                seen_navigation = {"done": False}

                def _guard(route: Any, request: Any) -> None:
                    """Abort navigations to non-public or policy-disallowed hosts."""
                    try:
                        is_nav = bool(request.is_navigation_request())
                    except Exception:  # noqa: BLE001 - a faked request is not a navigation
                        is_nav = False
                    target = str(getattr(request, "url", "") or "")
                    if is_nav:
                        if not seen_navigation["done"]:
                            seen_navigation["done"] = True
                            route.continue_()
                            return
                        if target and not _is_public_http_target(target):
                            nav_blocked["target"] = target
                            nav_blocked["reason"] = f"navigation to non-public URL blocked by SSRF guard: {target}"
                            route.abort("blockedbyclient")
                            return
                        if target and settings:
                            from .config import domain_policy_reason

                            pol = domain_policy_reason(target, settings)
                            if pol:
                                nav_blocked["target"] = target
                                nav_blocked["reason"] = pol
                                route.abort("blockedbyclient")
                                return
                    route.continue_()

                page = context.new_page()
                guard_target = page if attached_cdp else context
                try:
                    guard_target.route("**/*", _guard)
                except Exception:  # noqa: BLE001 - a page/context without routing stays unguarded
                    pass
                try:
                    try:
                        response = page.goto(
                            url, wait_until="domcontentloaded", timeout=int(timeout * 1000)
                        )
                    except Exception as goto_exc:
                        if nav_blocked["target"]:
                            return StageOutcome(
                                stage="chromium",
                                block_class="policy_blocked",
                                url=url,
                                error=nav_blocked["reason"]
                                or (
                                    "navigation to non-public URL blocked by SSRF guard: "
                                    f"{nav_blocked['target']}"
                                ),
                            )
                        raise goto_exc
                    try:
                        page.wait_for_load_state("networkidle", timeout=3_000)
                    except Exception:  # noqa: BLE001 - busy pages never reach networkidle
                        pass
                    html = page.content()
                    if _looks_like_js_shell(
                        html[:20_000].lower(), len(html.encode("utf-8", errors="replace"))
                    ):
                        remaining_ms = int((timeout - (time.monotonic() - started)) * 1000)
                        wait_fn = getattr(page, "wait_for_function", None)
                        if callable(wait_fn) and remaining_ms >= 1500:
                            try:
                                wait_fn(
                                    "() => Boolean(document.body && document.body.innerText && document.body.innerText.trim().length > 80)",
                                    timeout=min(4_000, remaining_ms),
                                )
                                html = page.content()
                            except Exception:  # noqa: BLE001 - timeout waiting for hydration
                                pass
                    html = sanitize_html_for_extract(html)
                    status = response.status if response is not None else 0
                    headers = response.all_headers() if response is not None else {}
                    block_class = classify(
                        status, headers, html, headers.get("content-type", "text/html")
                    )
                    stage_signals = signals(headers, html.encode("utf-8", errors="replace"))
                    if attached_cdp and "via cdp" not in stage_signals:
                        stage_signals.append("via cdp")
                    outcome = StageOutcome(
                        stage="chromium",
                        block_class=block_class,
                        status=status,
                        url=page.url,
                        title=page.title(),
                        http_headers={key.lower(): value for key, value in headers.items()},
                        signals=stage_signals,
                    )
                    if block_class == "ok":
                        outcome.content = extract_text(html.encode("utf-8"), page.url)
                    outcome.elapsed_ms = round((time.monotonic() - started) * 1000, 1)
                    return outcome
                finally:
                    if page is not None and not reused_lent_tab:
                        try:
                            page.close()
                        except Exception:  # noqa: BLE001
                            pass
            finally:
                if context is not None and owns_context:
                    try:
                        context.close()
                    except Exception:  # noqa: BLE001
                        pass
                if browser is not None and not attached_cdp:
                    try:
                        browser.close()
                    except Exception:  # noqa: BLE001
                        pass
    except Exception as exc:  # noqa: BLE001 - launching the runtime itself failed
        return StageOutcome(
            stage="chromium", block_class="error", url=url, error=f"chromium failed: {exc}"
        )


def camofox_stage(
    url: str,
    *,
    base_url: str = "http://localhost:9377",
    timeout: float = 30.0,
    user_id: str = "sluice",
    client: Any = None,
) -> StageOutcome:
    """Stage 3: the local Camofox REST server, only when it is healthy.

    Endpoints are the documented ones (``GET /health``, ``POST /tabs``,
    ``GET /tabs/{tabId}/snapshot``, ``DELETE /tabs/{tabId}``). The snapshot is the
    accessibility text the server exposes to agents — the same surface the camofox plugin's
    own browser tools read. A response without a text field is reported as a failure instead
    of being guessed at.
    """
    from .backends._http import new_client

    base = (base_url or "").rstrip("/")
    if not base:
        return StageOutcome(
            stage="camofox", block_class="error", url=url, skipped=True, reason="no Camofox URL"
        )
    owns = client is None
    http = client or new_client(timeout)
    try:
        health = http.get(f"{base}/health", timeout=2.0)
        try:
            healthy = health.status_code < 400 and bool((health.json() or {}).get("ok"))
        except ValueError:
            healthy = False
        if not healthy:
            return StageOutcome(
                stage="camofox",
                block_class="error",
                url=url,
                skipped=True,
                reason=f"Camofox server at {base} is not healthy",
            )
        created = http.post(
            f"{base}/tabs",
            json={"userId": user_id, "sessionKey": "sluice-extract", "url": url},
            timeout=timeout,
        )
        if created.status_code >= 400:
            return StageOutcome(
                stage="camofox",
                block_class="error",
                url=url,
                error=f"Camofox could not open a tab: HTTP {created.status_code}",
            )
        tab_id = _first_str(created.json() or {}, "tabId", "tab_id", "id", "targetId")
        if not tab_id:
            return StageOutcome(
                stage="camofox",
                block_class="error",
                url=url,
                error="Camofox did not return a tab id; cannot read the page",
            )
        try:
            snapshot = http.get(
                f"{base}/tabs/{tab_id}/snapshot", params={"userId": user_id}, timeout=timeout
            )
            if snapshot.status_code >= 400:
                return StageOutcome(
                    stage="camofox",
                    block_class="error",
                    url=url,
                    error=f"Camofox snapshot failed: HTTP {snapshot.status_code}",
                )
            data = snapshot.json() or {}
            text = _first_str(data, "snapshot", "content", "text", "data", "markdown")
            if not text:
                return StageOutcome(
                    stage="camofox",
                    block_class="error",
                    url=url,
                    error="Camofox returned a snapshot with no text field",
                )
            block_class = classify(200, {"content-type": "text/plain"}, text, "text/plain")
            return StageOutcome(
                stage="camofox",
                block_class=block_class,
                status=200,
                url=url,
                title=_first_str(data, "title"),
                content=text if block_class == "ok" else "",
            )
        finally:
            try:
                http.request(
                    "DELETE", f"{base}/tabs/{tab_id}", json={"userId": user_id}, timeout=5.0
                )
            except Exception:  # noqa: BLE001 - closing a tab is best effort
                pass
    except Exception as exc:  # noqa: BLE001
        return StageOutcome(
            stage="camofox",
            block_class="error",
            url=url,
            skipped=True,
            reason=f"Camofox server unavailable: {exc}",
        )
    finally:
        if owns:
            http.close()


# ── the ladder ───────────────────────────────────────────────────────────────────


def fetch(
    url: str,
    *,
    store: Store | None = None,
    settings: Mapping[str, Any] | None = None,
    http_client: Any = None,
    chromium: Callable[..., StageOutcome] | None = None,
    camofox: Callable[..., StageOutcome] | None = None,
    sleep: Callable[[float], None] = time.sleep,
) -> dict[str, Any]:
    """Run one URL through the ladder. Always returns a per-URL item, never raises."""
    settings = dict(settings or {})
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        return _item(
            url=url,
            stage="",
            block_class="error",
            error=f"not an http(s) URL: {url!r}",
            stages=[],
            blocked_by_policy=False,
        )

    client = http_client
    owns_client = False
    if client is None:
        client = page_client(HTTP_TIMEOUT_SECONDS)
        owns_client = True
    _ensure_redirect_guard(client)

    stages: list[dict[str, Any]] = []
    domain = parsed.netloc.lower()
    repo_fast_path = bool(settings.get("repo_fast_path", True))
    cdp_url = str(settings.get("cdp_url") or "").strip()

    from .config import domain_policy_reason

    domain_err = domain_policy_reason(url, settings)
    if domain_err:
        if store is not None:
            store.domain_memory_put(domain, "policy_blocked", None, signals=[domain_err])
        return _item(
            url=url,
            stage="policy",
            block_class="policy_blocked",
            error=domain_err,
            stages=[],
            blocked_by_policy=True,
            content=domain_err,
        )

    try:
        if repo_fast_path:
            from .repo_fetch import fetch_repo_url

            repo_outcome = fetch_repo_url(
                url,
                client=client,
                token=str(settings.get("GITHUB_TOKEN") or ""),
                timeout=HTTP_TIMEOUT_SECONDS,
            )
            if repo_outcome is not None:
                return _item(
                    url=repo_outcome.url or url,
                    stage=repo_outcome.stage,
                    block_class=repo_outcome.block_class,
                    title=repo_outcome.title,
                    content=repo_outcome.content,
                    error=repo_outcome.error,
                    stages=[repo_outcome.report()],
                    blocked_by_policy=False,
                    status=repo_outcome.status,
                )

        allowed, rule = robots_allowed(url, store=store, client=client)
        if not allowed:
            message = f"robots.txt disallows {parsed.path or '/'} for Sluice ({rule})"
            if store is not None:
                store.domain_memory_put(domain, "policy_blocked", None, signals=[rule])
            return _item(
                url=url,
                stage="policy",
                block_class="policy_blocked",
                error=message,
                stages=[],
                blocked_by_policy=True,
                content=message,
            )

        start = _start_stage(store, domain)
        cookies: list[dict[str, Any]] = []
        last_real: StageOutcome | None = None
        last_any: StageOutcome | None = None

        for index in range(start, len(STAGES)):
            stage = STAGES[index]
            started = time.monotonic()
            if stage == "http":
                outcome = http_stage(
                    url, client=client, sleep=sleep, prefer_markdown=repo_fast_path
                )
                if (
                    outcome.block_class == "challenge"
                    and not response_policy_block(outcome.http_headers)
                ):
                    tls_outcome = _curl_cffi_attempt(
                        url, timeout=HTTP_TIMEOUT_SECONDS, prefer_markdown=repo_fast_path
                    )
                    if tls_outcome is not None and tls_outcome.block_class == "ok":
                        outcome = tls_outcome
            elif stage == "chromium":
                chrome_fn = chromium or chromium_stage
                chrome_kwargs: dict[str, Any] = {"cookies": cookies}
                if cdp_url:
                    chrome_kwargs["cdp_url"] = cdp_url
                    if store is not None:
                        lent_rows = store.lent_tabs()
                        if lent_rows:
                            chrome_kwargs["lent_urls"] = [r["url"] for r in lent_rows if r.get("url")]
                if chrome_fn is chromium_stage and (
                    settings.get("allowed_domains") or settings.get("blocked_domains")
                ):
                    chrome_kwargs["settings"] = settings
                outcome = chrome_fn(url, **chrome_kwargs)
            else:
                outcome = (camofox or camofox_stage)(
                    url, base_url=str(settings.get("camofox_url") or "http://localhost:9377")
                )
            outcome.elapsed_ms = outcome.elapsed_ms or round((time.monotonic() - started) * 1000, 1)
            stages.append(outcome.report())
            last_any = outcome

            if outcome.cookies:
                cookies = outcome.cookies
            if outcome.skipped:
                continue
            last_real = outcome

            redir_err = domain_policy_reason(outcome.url or url, settings)
            if redir_err:
                return _item(
                    url=outcome.url or url,
                    stage=outcome.stage,
                    block_class="policy_blocked",
                    error=redir_err,
                    content=redir_err,
                    stages=stages,
                    blocked_by_policy=True,
                    status=outcome.status,
                )

            # A policy header on the response we just read stops the ladder even when the
            # body itself is usable: X-Robots-Tag and Content-Signal are the site's answer.
            policy_rule = response_policy_block(outcome.http_headers)
            if policy_rule:
                if store is not None:
                    store.domain_memory_put(domain, "policy_blocked", None, signals=[policy_rule])
                message = f"{policy_rule} disallows this URL for Sluice"
                return _item(
                    url=url,
                    stage=outcome.stage,
                    block_class="policy_blocked",
                    error=message,
                    content=message,
                    stages=stages,
                    blocked_by_policy=True,
                    status=outcome.status,
                )

            if outcome.block_class == "ok":
                if store is not None:
                    store.domain_memory_put(
                        domain,
                        _first_class(stages),
                        outcome.stage,
                        signals=outcome.signals,
                    )
                return _item(
                    url=outcome.url or url,
                    stage=outcome.stage,
                    block_class="ok",
                    title=outcome.title,
                    content=outcome.content,
                    stages=stages,
                    blocked_by_policy=False,
                    status=outcome.status,
                    cookies=cookies,
                )

            # Stop classes end the ladder; a second browser rung cannot fix a refusal.
            # rate_limited already spent its single Retry-After wait in stage 1.
            if outcome.block_class in STOP_CLASSES or outcome.block_class == "rate_limited":
                break

        final = last_real or last_any
        final_class = final.block_class if final is not None else "error"
        if final is not None and final.skipped:
            final_class = "error"
        if store is not None:
            store.domain_memory_put(
                domain, final_class, None, signals=(final.signals if final else [])
            )
        return _item(
            url=url,
            stage=final.stage if final is not None else "",
            block_class=final_class,
            error=_failure_text(url, final),
            stages=stages,
            blocked_by_policy=False,
            status=final.status if final is not None else None,
            title=final.title if final is not None else "",
        )
    finally:
        if owns_client:
            try:
                client.close()
            except Exception:  # noqa: BLE001
                pass


def fetch_many(
    urls: Iterable[str],
    *,
    store: Store | None = None,
    settings: Mapping[str, Any] | None = None,
    **kwargs: Any,
) -> list[dict[str, Any]]:
    """Per-URL isolation: one bad URL never fails the batch (DESIGN.md:195)."""
    return [fetch(str(url), store=store, settings=settings, **kwargs) for url in urls]


def _curl_cffi_available() -> bool:
    try:
        import curl_cffi  # noqa: F401
        return True
    except ImportError:
        return False


def _start_stage(store: Store | None, domain: str) -> int:
    """Start at the rung that worked before, or at the browser after a challenge (PLAN.md:99-104).

    When ``curl_cffi`` is installed, a remembered ``challenge`` still tries ``http``
    first so Chrome TLS impersonation can resolve TLS-only gates in ~1s without
    launching Chromium.
    """
    if store is None:
        return 0
    memory = store.domain_memory_get(domain)
    if not memory:
        return 0
    worked = memory.get("stage_that_worked")
    if worked in STAGES:
        return STAGES.index(worked)
    if memory.get("block_class") == "challenge" and _curl_cffi_available():
        return 0
    if memory.get("block_class") in CLIMB_CLASSES:
        return STAGES.index("chromium")
    return 0


def _first_class(stages: list[dict[str, Any]]) -> str:
    for stage in stages:
        if not stage.get("skipped") and stage.get("block_class") != "ok":
            return str(stage.get("block_class"))
    return "ok"


def _failure_text(url: str, last: StageOutcome | None) -> str:
    if last is None:
        return f"Sluice could not fetch {url}: no stage produced a response"
    reason = last.error or last.reason or f"final stage {last.stage} reported {last.block_class}"
    return f"{reason} (block class: {last.block_class}, stage: {last.stage})"


def _item(
    *,
    url: str,
    stage: str,
    block_class: str,
    stages: list[dict[str, Any]],
    blocked_by_policy: bool,
    title: str = "",
    content: str = "",
    error: str | None = None,
    status: int | None = None,
    cookies: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """One extract item. The provenance line is the only thing that survives trimming."""
    body = (content or "").strip()
    header = PROVENANCE_PREFIX.format(stage=stage or "none", block_class=block_class)
    rendered = f"{header}\n\n{body}" if body else header
    item: dict[str, Any] = {
        "url": url,
        "title": title,
        "content": rendered,
        "raw_content": body,
        "block_class": block_class,
        "stage": stage,
        "stages": stages,
        "blocked_by_policy": blocked_by_policy,
        "status": status,
    }
    if error:
        item["error"] = error
    if cookies:
        item["cookies"] = cookies
    return item


def cookie_list(response: Any) -> list[dict[str, Any]]:
    cookies: list[dict[str, Any]] = []
    try:
        jar = response.cookies.jar
    except Exception:  # noqa: BLE001
        return cookies
    for cookie in jar:
        name = getattr(cookie, "name", "")
        if not name:
            continue
        cookies.append(
            {
                "name": name,
                "value": getattr(cookie, "value", ""),
                "domain": getattr(cookie, "domain", "") or urlparse(str(response.url)).netloc,
                "path": getattr(cookie, "path", "") or "/",
            }
        )
    return cookies


def _retry_after(headers: Mapping[str, str]) -> float | None:
    from .backends._http import retry_after_seconds

    return retry_after_seconds(headers)


_SENSITIVE_TEXT_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"\bBearer\s+[A-Za-z0-9._~+/=-]{8,}"), "Bearer [REDACTED]"),
    (re.compile(r"\bsk-[A-Za-z0-9_-]{20,}\b"), "[REDACTED]"),
    (re.compile(r"\bghp_[A-Za-z0-9]{20,}\b"), "[REDACTED]"),
    (re.compile(r"\bAKIA[0-9A-Z]{16}\b"), "[REDACTED]"),
)


def redact_sensitive_text(text: str) -> str:
    """Redact common bearer tokens and API-key patterns from extracted output or diagnostics."""
    out = str(text or "")
    for pattern, replacement in _SENSITIVE_TEXT_PATTERNS:
        out = pattern.sub(replacement, out)
    return out


def sanitize_html_for_extract(html: str) -> str:
    """Strip typed form values, textareas, and contenteditable text before extraction."""
    cleaned = str(html or "")
    if not cleaned:
        return ""
    cleaned = re.sub(
        r"(<input\b[^>]*?)\s+value\s*=\s*(?:\"[^\"]*\"|'[^']*'|[^\s>]+)",
        r"\1",
        cleaned,
        flags=re.IGNORECASE,
    )
    cleaned = re.sub(
        r"(<textarea\b[^>]*>).*?(</textarea>)",
        r"\1\2",
        cleaned,
        flags=re.IGNORECASE | re.DOTALL,
    )
    cleaned = re.sub(
        r"(<([a-z0-9]+)\b[^>]*\bcontenteditable(?:\s*=\s*(?:\"true\"|'true'|true))?[^>]*>).*?(</\2>)",
        r"\1\3",
        cleaned,
        flags=re.IGNORECASE | re.DOTALL,
    )
    return cleaned


def signals(headers: Mapping[str, str], body: bytes | str) -> list[str]:
    """Short, human-readable markers for the pane's per-domain block report."""
    head = _lower_headers(headers)
    found: list[str] = []
    for key in (
        "cf-mitigated",
        "x-datadome",
        "x-iinfo",
        "sec-cpt",
        "akamai-grn",
        "x-amzn-waf-action",
        "x-kpsdk-ct",
        "content-signal",
        "x-robots-tag",
    ):
        if head.get(key):
            found.append(f"{key}: {redact_sensitive_text(head[key][:60])}")
    cookie_header = head.get("set-cookie", "")
    for token in _COOKIE_MARKERS:
        if token in cookie_header:
            found.append(f"cookie {token}")
    return found


def page_title(html: str) -> str:
    match = re.search(r"<title[^>]*>(.*?)</title>", html or "", re.IGNORECASE | re.DOTALL)
    return unescape(match.group(1)).strip() if match else ""


def extract_text(body: bytes | str, url: str = "") -> str:
    """trafilatura first; a clean-text fallback for minimal, cookie-gated, or thin pages.

    Returns "" when there is nothing readable, which the ladder treats as a shell page and
    climbs from. Raw PDF bytes are routed through ``_extract_pdf_text`` rather than decoded
    as UTF-8.
    """
    if isinstance(body, bytes) and body.startswith(b"%PDF-"):
        return _extract_pdf_text(body)
    html = body.decode("utf-8", errors="replace") if isinstance(body, bytes) else str(body or "")
    if not html.strip():
        return ""
    if html.lstrip().startswith("%PDF-"):
        return ""
    is_community = _is_community_extract_url(url)
    try:
        from trafilatura import extract as trafilatura_extract

        try:
            text = trafilatura_extract(
                html,
                url=url or None,
                include_comments=is_community,
                include_tables=True,
                favor_recall=True,
                output_format="markdown",
            )
        except TypeError:
            text = trafilatura_extract(
                html,
                url=url or None,
                include_comments=is_community,
                include_tables=True,
                favor_recall=True,
            )
    except Exception:  # noqa: BLE001 - extraction is best effort
        text = None
    cleaned_traf = (text or "").strip()
    if not cleaned_traf:
        return redact_sensitive_text(clean_html(html))

    # Guard against cookie-consent banners, stripped disambiguation lists, and
    # truncated community/forum threads where clean_html preserves real content.
    need_fallback = _looks_like_cookie_banner(cleaned_traf)
    if not need_fallback and ("<li" in html.lower() or is_community):
        fallback = clean_html(html)
        if fallback and len(cleaned_traf) < int(len(fallback) * 0.65):
            if is_community or "<li" in html.lower():
                if not _looks_like_cookie_banner(fallback):
                    return redact_sensitive_text(fallback)
    if need_fallback:
        fallback = clean_html(html)
        if fallback and len(fallback) > len(cleaned_traf):
            return redact_sensitive_text(fallback)
    return redact_sensitive_text(cleaned_traf)


def clean_html(html: str) -> str:
    """Strip tags and scripts, keep block boundaries, collapse whitespace.

    When a single ``<main>`` or ``<article>`` holds >= 80 chars of visible text, scopes
    extraction to that region so nav/footer chrome is omitted.
    """
    scoped = html
    for tag in ("main", "article"):
        matches = re.findall(
            rf"<{tag}\b[^>]*>(.*?)</{tag}>", html, flags=re.IGNORECASE | re.DOTALL
        )
        if len(matches) == 1:
            candidate = _strip_html_blocks(matches[0])
            if len(candidate) >= 80:
                return candidate
    return _strip_html_blocks(scoped)


def _strip_html_blocks(html: str) -> str:
    text = re.sub(
        r"<(script|style|noscript|template)\b.*?</\1>",
        " ",
        html,
        flags=re.IGNORECASE | re.DOTALL,
    )
    text = re.sub(r"<!--.*?-->", " ", text, flags=re.DOTALL)
    text = re.sub(r"</(p|div|li|h[1-6]|tr|section|article)\s*>", "\n", text, flags=re.IGNORECASE)
    text = re.sub(r"<br\s*/?>", "\n", text, flags=re.IGNORECASE)
    text = re.sub(r"<[^>]+>", "", text)
    text = unescape(text)
    lines = [re.sub(r"[ \t]+", " ", line).strip() for line in text.splitlines()]
    return "\n".join(line for line in lines if line).strip()


def _first_str(payload: Mapping[str, Any], *keys: str) -> str:
    for key in keys:
        value = payload.get(key)
        if isinstance(value, str) and value.strip():
            return value
    return ""


#: Playwright passes the tag to ``Emulation.setLocaleOverride``, which rejects ``C`` and
#: ``POSIX``. Both are what ``locale.getlocale()`` reports under ``LANG=C``, ``LC_ALL=C``,
#: ``POSIX`` or ``env -i`` — common in containers, cron and CI.
FALLBACK_LOCALE = "en-US"


def normalize_locale(tag: str | None) -> str:
    """Return one Playwright-acceptable tag, or ``en-US`` for POSIX pseudo-locales.

    Normalizes ``ll_CC.encoding@modifier`` to ``ll-CC`` or ``ll``; ``C``, ``POSIX``,
    ``C.UTF-8``, empty, or malformed tags fall back to ``en-US``.
    """
    raw = str(tag or "").strip()
    if not raw:
        return FALLBACK_LOCALE
    base = raw.split("@", 1)[0].split(".", 1)[0]
    base = base.replace("_", "-")
    parts = base.split("-")
    primary = parts[0]
    if len(primary) < 2 or len(primary) > 3 or not primary.isascii() or not primary.isalpha():
        return FALLBACK_LOCALE
    if len(parts) > 1:
        region = parts[1]
        if (len(region) == 2 and region.isascii() and region.isalpha()) or (len(region) == 3 and region.isdigit()):
            return f"{primary.lower()}-{region.upper() if region.isalpha() else region}"
    return primary.lower()


def host_locale(env: Mapping[str, str] | None = None) -> str:
    """Resolve the host's preferred locale, returning a Playwright-acceptable tag.

    If *env* is provided, resolves purely from *env* (checking ``LC_ALL``,
    ``LC_MESSAGES``, ``LANG`` in order). When omitted, queries ``locale.getlocale()``
    first, falls back to the process environment if unset, and normalizes the tag.
    """
    if env is not None:
        val = env.get("LC_ALL") or env.get("LC_MESSAGES") or env.get("LANG")
        return normalize_locale(val)

    import locale

    try:
        language, _encoding = locale.getlocale()
    except Exception:  # noqa: BLE001
        language = None

    if language is not None:
        return normalize_locale(language)

    import os

    env_val = os.environ.get("LC_ALL") or os.environ.get("LC_MESSAGES") or os.environ.get("LANG")
    return normalize_locale(env_val)


def host_timezone() -> str:
    """IANA zone id from /etc/localtime when it is a zoneinfo symlink, else UTC."""
    import os

    marker = "zoneinfo/"
    path = os.path.realpath("/etc/localtime") if os.path.exists("/etc/localtime") else ""
    if marker in path:
        return path.split(marker, 1)[1]
    return os.environ.get("TZ") or "UTC"
