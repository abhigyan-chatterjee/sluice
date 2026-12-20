"""T7 ladder tests: every class, every stop rule, and the robots path.

The classifier cases are files under ``tests/fixtures/blocks/``; the ladder cases run
against ``demo/fixture_server.py`` over real localhost HTTP, so the HTTP rung, the cookie
jar and the retry path are exercised for real rather than mocked.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import types
from pathlib import Path

import httpx
import pytest

from demo.fixture_server import running_server
from sluice.ladder import (
    BLOCK_CLASSES,
    RETRY_AFTER_CAP_SECONDS,
    STAGES,
    StageOutcome,
    chromium_stage,
    classify,
    clean_html,
    extract_text,
    fetch,
    fetch_many,
    host_locale,
    host_timezone,
    parse_robots,
    response_policy_block,
    robots_allowed,
)
from sluice.store import NS_ROBOTS, Store

FIXTURES = Path(__file__).resolve().parent / "fixtures" / "blocks"
REPO_ROOT = Path(__file__).resolve().parents[1]
CASES = json.loads((FIXTURES / "cases.json").read_text(encoding="utf-8"))


def skipped_chromium(url, **kwargs):
    return StageOutcome(
        stage="chromium",
        block_class="error",
        url=url,
        skipped=True,
        reason="test: no browser",
    )


def skipped_camofox(url, **kwargs):
    return StageOutcome(
        stage="camofox",
        block_class="error",
        url=url,
        skipped=True,
        reason="test: no camofox",
    )


def ok_chromium(url, **kwargs):
    return StageOutcome(
        stage="chromium",
        block_class="ok",
        status=200,
        url=url,
        title="from chromium",
        content="rendered text",
        cookies=kwargs.get("cookies", []),
    )


@pytest.fixture()
def store(tmp_path):
    s = Store(tmp_path / "sluice.db")
    try:
        yield s
    finally:
        s.close()


# ── classifier ────────────────────────────────────────────────────────────────────


@pytest.mark.parametrize("case", CASES, ids=[case["name"] for case in CASES])
def test_classifier_cases(case):
    body = (FIXTURES / case["body"]).read_bytes()
    assert (
        classify(case["status"], case["headers"], body, case["content_type"])
        == case["expected"]
    )


def test_every_class_the_classifier_can_produce_is_covered():
    """``policy_blocked`` comes from stage 0, not from the classifier; all others are here."""
    expected = {case["expected"] for case in CASES}
    assert expected == set(BLOCK_CLASSES) - {"policy_blocked"}


def test_cookie_markers_only_count_on_a_block_status():
    body = (
        b"<html><body><article><h1>A real page</h1>"
        + b"<p>This page has substantial prose in it, so it is not a shell.</p>" * 6
        + b"</article></body></html>"
    )
    # __cf_bm is set on successful Cloudflare responses too: diagnostic, not decisive.
    assert classify(200, {"set-cookie": "__cf_bm=1; Path=/"}, body, "text/html") == "ok"
    assert classify(403, {"set-cookie": "__cf_bm=1; Path=/"}, body, "text/html") == "challenge"


def test_plain_403_without_a_marker_is_forbidden():
    assert classify(403, {"server": "nginx"}, "<html>no</html>", "text/html") == "forbidden"


def test_imperva_fixture_is_exactly_83_bytes():
    assert len((FIXTURES / "imperva.html").read_bytes()) == 83


# ── robots parsing ────────────────────────────────────────────────────────────────


ROBOTS = """
User-agent: *
Disallow: /private
Allow: /private/ok
Disallow: /*.pdf$
Crawl-delay: 2
"""


def test_robots_longest_match_wins():
    rules = parse_robots(ROBOTS)
    assert rules.allowed("/private")[0] is False
    assert rules.allowed("/private/ok")[0] is True
    assert rules.crawl_delay == 2


def test_robots_dollar_anchor():
    rules = parse_robots(ROBOTS)
    assert rules.allowed("/docs/file.pdf")[0] is False
    assert rules.allowed("/docs/file.pdf?x=1")[0] is True


def test_robots_allow_wins_a_tie():
    rules = parse_robots("User-agent: *\nDisallow: /a\nAllow: /a\n")
    assert rules.allowed("/a")[0] is True


def test_robots_token_group_shadows_the_wildcard():
    text = (
        "User-agent: *\nDisallow: /\n\n"
        "User-agent: sluice\nDisallow: /only-this\n"
    )
    rules = parse_robots(text)
    assert rules.allowed("/anything")[0] is True
    assert rules.allowed("/only-this")[0] is False


def test_robots_empty_agent_group_means_no_restriction():
    """A named group with no rules must not inherit the wildcard's disallow."""
    rules = parse_robots("User-agent: *\nDisallow: /\n\nUser-agent: Sluice\n")
    assert rules.allowed("/anything")[0] is True


def test_robots_without_our_group_or_wildcard_allows_everything():
    rules = parse_robots("User-agent: googlebot\nDisallow: /\n")
    assert rules.allowed("/x")[0] is True


# ── robots fetch, cache and policy headers ───────────────────────────────────────


def _client(handler) -> httpx.Client:
    return httpx.Client(transport=httpx.MockTransport(handler))


def test_robots_404_means_crawlable(store):
    calls = []

    def handler(request):
        calls.append(str(request.url))
        return httpx.Response(404, text="")

    allowed, rule = robots_allowed(
        "https://example.com/page", store=store, client=_client(handler), now=0
    )
    assert allowed is True and rule == ""
    assert len(calls) == 1


def test_robots_500_means_disallowed(store):
    def handler(request):
        return httpx.Response(503, text="down")

    allowed, rule = robots_allowed(
        "https://example.com/page", store=store, client=_client(handler), now=0
    )
    assert allowed is False
    assert "503" in rule


def test_robots_file_disallow_quotes_the_rule(store):
    def handler(request):
        return httpx.Response(200, text="User-agent: *\nDisallow: /admin\n")

    allowed, rule = robots_allowed(
        "https://example.com/admin/panel", store=store, client=_client(handler), now=0
    )
    assert allowed is False and rule == "/admin"


def test_robots_result_is_cached_for_24_hours(store):
    calls = []

    def handler(request):
        calls.append(str(request.url))
        return httpx.Response(200, text="User-agent: *\nDisallow: /x\n")

    client = _client(handler)
    assert robots_allowed("https://example.com/x", store=store, client=client, now=0)[0] is False
    assert robots_allowed("https://example.com/x", store=store, client=client, now=86_399)[0] is False
    assert len(calls) == 1
    # At exactly 24 h the cached row is expired and the file is fetched again.
    robots_allowed("https://example.com/x", store=store, client=client, now=86_400)
    assert len(calls) == 2
    assert store.cache_get(NS_ROBOTS, "https://example.com", now=86_400) is not None


def test_transport_error_on_robots_is_not_a_policy_verdict(store):
    def handler(request):
        raise httpx.ConnectError("down")

    allowed, rule = robots_allowed(
        "https://example.com/x", store=store, client=_client(handler), now=0
    )
    assert allowed is True and rule == ""


def test_x_robots_tag_noindex_is_a_policy_block():
    rule = response_policy_block({"X-Robots-Tag": "noindex, nofollow"})
    assert rule is not None and "noindex" in rule


def test_content_signal_search_no_is_a_policy_block():
    rule = response_policy_block({"Content-Signal": "search=no, ai-input=no"})
    assert rule is not None and "search=no" in rule


def test_ai_train_no_alone_is_not_a_fetch_block():
    """ai-train governs training; it must not stop a user's extraction request."""
    assert response_policy_block({"Content-Signal": "ai-train=no, search=yes"}) is None


# ── ladder over real localhost HTTP ──────────────────────────────────────────────


def test_ok_page_is_extracted_at_the_http_rung(store):
    with running_server() as base:
        item = fetch(f"{base}/ok", store=store, chromium=skipped_chromium)
    assert item["block_class"] == "ok"
    assert item["stage"] == "http"
    assert item["title"] == "Sluice fixture: OK"
    assert "plain HTML" in item["raw_content"]
    assert item["content"].startswith("[sluice: stage=http status=ok]")
    assert item["blocked_by_policy"] is False


def test_js_shell_climbs_to_chromium(store):
    with running_server() as base:
        item = fetch(f"{base}/js", store=store, chromium=ok_chromium)
    assert item["block_class"] == "ok"
    assert item["stage"] == "chromium"
    assert [stage["stage"] for stage in item["stages"]] == ["http", "chromium"]
    assert item["stages"][0]["block_class"] == "js_required"
    assert item["content"].startswith("[sluice: stage=chromium status=ok]")


def test_cloudflare_challenge_climbs_and_names_the_vendor(store):
    with running_server() as base:
        item = fetch(f"{base}/cf", store=store, chromium=ok_chromium)
    assert item["block_class"] == "ok"
    assert item["stages"][0]["block_class"] == "challenge"
    assert any("cf-mitigated" in signal for signal in item["stages"][0]["signals"])


def test_imperva_200_with_83_bytes_is_a_challenge(store):
    with running_server() as base:
        item = fetch(f"{base}/imperva", store=store, chromium=skipped_chromium, camofox=skipped_camofox)
    assert item["stages"][0]["block_class"] == "challenge"
    assert item["block_class"] == "challenge"
    assert "x-iinfo" in " ".join(item["stages"][0]["signals"])


def test_robots_disallow_returns_blocked_by_policy_with_the_rule(store):
    with running_server() as base:
        item = fetch(f"{base}/private", store=store, chromium=ok_chromium)
    assert item["block_class"] == "policy_blocked"
    assert item["blocked_by_policy"] is True
    assert item["error"] == "robots.txt disallows /private for Sluice (/private)"
    assert item["content"].startswith("[sluice: stage=policy status=policy_blocked]")
    assert item["error"] in item["content"]


def test_a_longer_allow_rule_reopens_the_path(store):
    with running_server() as base:
        item = fetch(f"{base}/private/ok", store=store, chromium=skipped_chromium)
    assert item["block_class"] == "ok"
    assert "allowed private path" in item["raw_content"]


def test_429_is_retried_once_then_succeeds(store):
    with running_server() as base:
        item = fetch(f"{base}/ratelimit-once", store=store, chromium=ok_chromium, sleep=lambda _s: None)
    assert item["block_class"] == "ok"
    assert item["stage"] == "http"


def test_persistent_429_stops_the_ladder_without_climbing(store):
    climbed = []

    def chromium(url, **kwargs):
        climbed.append(url)
        return ok_chromium(url, **kwargs)

    with running_server() as base:
        item = fetch(f"{base}/ratelimit", store=store, chromium=chromium, sleep=lambda _s: None)
    assert item["block_class"] == "rate_limited"
    assert climbed == []
    assert "rate_limited" in item["error"]


def _static_client(routes: dict[str, tuple[int, dict, str]]) -> httpx.Client:
    """A client whose every path is a fixed (status, headers, body) response."""

    def handler(request):
        path = request.url.path
        if path == "/robots.txt":
            return httpx.Response(200, text="User-agent: *\n")
        status, headers, body = routes.get(path, (404, {}, "missing"))
        return httpx.Response(status, headers=headers, text=body)

    return _client(handler)


@pytest.mark.parametrize(
    "status,expected",
    [(401, "auth_required"), (402, "payment_required"), (403, "forbidden")],
)
def test_401_402_403_stop_without_climbing(status, expected):
    climbed = []

    def chromium(url, **kwargs):
        climbed.append(url)
        return ok_chromium(url, **kwargs)

    client = _static_client({"/x": (status, {}, "<html><body>refused</body></html>")})
    item = fetch("https://example.com/x", http_client=client, chromium=chromium)
    assert item["block_class"] == expected
    assert climbed == []
    assert item["error"]


def test_500_stops_after_one_retry():
    calls = []

    def handler(request):
        if request.url.path == "/robots.txt":
            return httpx.Response(200, text="")
        calls.append(request.url.path)
        return httpx.Response(500, text="boom")

    item = fetch("https://example.com/x", http_client=_client(handler))
    assert item["block_class"] == "error"
    assert len(calls) == 2  # the first attempt and the single retry


def test_x_robots_tag_on_the_response_stops_with_blocked_by_policy(store):
    client = _static_client(
        {"/x": (200, {"x-robots-tag": "noindex"}, "<html><body>" + "text " * 200 + "</body></html>")}
    )
    item = fetch("https://example.com/x", store=store, http_client=client)
    assert item["block_class"] == "policy_blocked"
    assert item["blocked_by_policy"] is True
    assert "X-Robots-Tag" in item["error"]


def test_a_skipped_engine_does_not_end_the_ladder(store):
    """Playwright missing must not stop the climb before Camofox."""
    seen = []

    def camofox(url, base_url):
        seen.append(base_url)
        return StageOutcome(stage="camofox", block_class="ok", status=200, url=url, content="cf text")

    with running_server() as base:
        item = fetch(f"{base}/cf", store=store, chromium=skipped_chromium, camofox=camofox)
    assert seen  # camofox was reached
    assert item["stage"] == "camofox" and item["block_class"] == "ok"
    assert item["stages"][1]["skipped"] is True


def test_domain_memory_starts_a_known_challenge_at_the_browser_rung(store):
    with running_server() as base:
        fetch(f"{base}/cf", store=store, chromium=ok_chromium)
        memory = store.domain_memory_get(f"127.0.0.1:{base.rsplit(':', 1)[1]}")
        assert memory is not None
        assert memory["stage_that_worked"] == "chromium"
        assert memory["block_class"] == "challenge"

        second = fetch(f"{base}/cf", store=store, chromium=ok_chromium)
    assert second["stages"][0]["stage"] == "chromium"
    assert "http" not in [stage["stage"] for stage in second["stages"]]


def test_domain_memory_expires_after_24_hours(store):
    store.domain_memory_put("example.com", "challenge", "chromium", now=0)
    assert store.domain_memory_get("example.com", now=86_399) is not None
    assert store.domain_memory_get("example.com", now=86_400) is None


def test_fetch_many_isolates_a_bad_url(store):
    with running_server() as base:
        items = fetch_many(
            ["not-a-url", f"{base}/ok"], store=store, chromium=skipped_chromium
        )
    assert items[0]["block_class"] == "error" and items[0]["error"]
    assert items[1]["block_class"] == "ok"


def test_provenance_line_survives_the_trim_contract(store):
    """_trim_results keeps url/title/content/error/blocked_by_policy — nothing else."""
    with running_server() as base:
        item = fetch(f"{base}/ok", store=store, chromium=skipped_chromium)
    trimmed = {
        "url": item.get("url", ""),
        "title": item.get("title", ""),
        "content": item.get("content", ""),
        "error": item.get("error"),
        "blocked_by_policy": item.get("blocked_by_policy", False),
    }
    assert trimmed["content"].splitlines()[0].startswith("[sluice: stage=")
    assert "status=" in trimmed["content"].splitlines()[0]


# ── extraction helpers ───────────────────────────────────────────────────────────


def test_clean_html_fallback_keeps_text_and_drops_markup():
    text = clean_html(
        "<html><head><style>x{}</style><script>bad()</script></head>"
        "<body><h1>Title</h1><p>First   paragraph.</p><div>Second</div></body></html>"
    )
    assert "Title" in text and "First paragraph." in text
    assert "bad()" not in text and "<" not in text


def test_trafilatura_empty_result_falls_back_to_clean_html():
    text = extract_text(b"<html><body><p>tiny</p></body></html>", "https://example.com")
    assert "tiny" in text


def test_host_locale_and_timezone_are_usable_strings():
    assert isinstance(host_locale(), str) and host_locale()
    assert isinstance(host_timezone(), str) and host_timezone()


# ── chromium rung: packaged fallback when Playwright's own build is absent ─────


class _FakePage:
    url = "https://example.test/page"

    def goto(self, url, wait_until=None, timeout=None):
        return _FakeResponse()

    def wait_for_load_state(self, *args, **kwargs):
        return None

    def content(self):
        body = " ".join(["rendered text from the fixture page"] * 20)
        return f"<html><head><title>Fixture</title></head><body><p>{body}</p></body></html>"

    def title(self):
        return "Fixture"


class _FakeResponse:
    status = 200

    def all_headers(self):
        return {"content-type": "text/html"}


class _FakeContext:
    def add_cookies(self, cookies):
        return None

    def new_page(self):
        return _FakePage()

    def close(self):
        return None


class _FakeBrowser:
    def __init__(self) -> None:
        self.contexts: list[dict] = []

    def new_context(self, **kwargs):
        self.contexts.append(kwargs)
        return _FakeContext()

    def close(self):
        return None


class _FakeChromium:
    """Records every ``launch`` and can fail the first N calls."""

    def __init__(self, failures: int = 0) -> None:
        self.calls: list[dict] = []
        self.browsers: list[_FakeBrowser] = []
        self.failures = failures

    def launch(self, **kwargs):
        self.calls.append(kwargs)
        if len(self.calls) <= self.failures:
            raise RuntimeError("Executable doesn't exist at /home/x/.cache/ms-playwright/chromium-1/chrome")
        browser = _FakeBrowser()
        self.browsers.append(browser)
        return browser


class _FakePlaywright:
    def __init__(self, failures: int = 0) -> None:
        self.chromium = _FakeChromium(failures)

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def _install_fake_playwright(monkeypatch, *, failures: int = 0) -> _FakePlaywright:
    runtime = _FakePlaywright(failures)
    package = types.ModuleType("playwright")
    package.__path__ = []  # type: ignore[attr-defined]
    sync_api = types.ModuleType("playwright.sync_api")
    sync_api.sync_playwright = lambda: runtime  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "playwright", package)
    monkeypatch.setitem(sys.modules, "playwright.sync_api", sync_api)
    return runtime


def test_chromium_stage_passes_packaged_binary_when_playwright_has_no_build(monkeypatch):
    """F3: the ladder must use a Chromium already on PATH instead of skipping the rung."""
    runtime = _install_fake_playwright(monkeypatch)
    monkeypatch.setattr("sluice.ladder._preferred_chrome_path", lambda: "")
    monkeypatch.setattr("sluice.ladder.playwright_chromium_build", lambda: None)
    monkeypatch.setattr("sluice.ladder.packaged_chromium_path", lambda: "/usr/bin/chromium")

    outcome = chromium_stage("https://example.test/page")

    assert outcome.block_class == "ok", outcome.reason or outcome.error
    assert runtime.chromium.calls[0]["executable_path"] == "/usr/bin/chromium"
    assert runtime.chromium.calls[0]["headless"] is False


def test_chromium_stage_prefers_the_managed_build_and_passes_no_executable(monkeypatch):
    runtime = _install_fake_playwright(monkeypatch)
    monkeypatch.setattr("sluice.ladder._preferred_chrome_path", lambda: "")
    monkeypatch.setattr(
        "sluice.ladder.playwright_chromium_build", lambda: "/home/x/.cache/ms-playwright/chromium-1"
    )
    monkeypatch.setattr("sluice.ladder.packaged_chromium_path", lambda: "/usr/bin/chromium")

    outcome = chromium_stage("https://example.test/page")

    assert outcome.block_class == "ok"
    assert "executable_path" not in runtime.chromium.calls[0]


def test_chromium_stage_retries_with_packaged_binary_when_playwright_launch_fails(monkeypatch):
    runtime = _install_fake_playwright(monkeypatch, failures=1)
    monkeypatch.setattr("sluice.ladder._preferred_chrome_path", lambda: "")
    monkeypatch.setattr(
        "sluice.ladder.playwright_chromium_build", lambda: "/home/x/.cache/ms-playwright/chromium-1"
    )
    monkeypatch.setattr("sluice.ladder.packaged_chromium_path", lambda: "/usr/bin/chromium")

    outcome = chromium_stage("https://example.test/page")

    assert outcome.block_class == "ok"
    assert len(runtime.chromium.calls) == 2
    assert "executable_path" not in runtime.chromium.calls[0]
    assert runtime.chromium.calls[1]["executable_path"] == "/usr/bin/chromium"


def test_chromium_stage_prefers_real_chrome_and_falls_back_to_managed_build(monkeypatch):
    runtime = _install_fake_playwright(monkeypatch, failures=1)
    monkeypatch.setattr("sluice.ladder._preferred_chrome_path", lambda: "/opt/google/chrome/google-chrome")
    monkeypatch.setattr(
        "sluice.ladder.playwright_chromium_build", lambda: "/home/x/.cache/ms-playwright/chromium-1"
    )

    outcome = chromium_stage("https://example.test/page")

    assert outcome.block_class == "ok"
    assert len(runtime.chromium.calls) == 2
    assert runtime.chromium.calls[0]["executable_path"] == "/opt/google/chrome/google-chrome"
    assert "executable_path" not in runtime.chromium.calls[1]


@pytest.mark.parametrize(
    "requested,expected",
    [
        ("de_DE.UTF-8@euro", "de-DE"),
        ("de_DE.UTF-8", "de-DE"),
        ("en_US", "en-US"),
        ("C", "en-US"),
        ("C.UTF-8", "en-US"),
        ("POSIX", "en-US"),
        ("not a locale", "en-US"),
    ],
)
def test_chromium_stage_normalizes_an_explicit_locale(monkeypatch, requested, expected):
    """F2: a caller-supplied locale goes through the resolver before ``new_context``.

    Chromium accepts ``locale='C'`` at context creation and rejects it later at
    ``new_page()``, so the assertion is on the value handed to ``new_context`` and to
    ``--lang``, not on a page having loaded.
    """
    runtime = _install_fake_playwright(monkeypatch)
    monkeypatch.setattr(
        "sluice.ladder.playwright_chromium_build", lambda: "/home/x/.cache/ms-playwright/chromium-1"
    )

    outcome = chromium_stage("https://example.test/page", locale=requested)

    assert outcome.block_class == "ok", outcome.reason or outcome.error
    assert runtime.chromium.browsers[0].contexts[0]["locale"] == expected
    assert f"--lang={expected}" in runtime.chromium.calls[0]["args"]


@pytest.mark.parametrize(
    "reported,expected",
    [
        (("C", "UTF-8"), "en-US"),
        (("C", None), "en-US"),
        (("POSIX", None), "en-US"),
        ((None, None), "en-US"),
        (("C.UTF-8", None), "en-US"),
        (("c", None), "en-US"),
        (("en_IN", "UTF-8"), "en-IN"),
        (("en_US", "UTF-8"), "en-US"),
        (("de_DE", "UTF-8"), "de-DE"),
    ],
)
def test_host_locale_never_returns_a_tag_playwright_rejects(monkeypatch, reported, expected):
    """F2: ``locale='C'`` makes ``Emulation.setLocaleOverride`` fail; normalize it."""
    import locale as locale_module

    monkeypatch.delenv("LC_ALL", raising=False)
    monkeypatch.delenv("LC_MESSAGES", raising=False)
    monkeypatch.delenv("LANG", raising=False)
    monkeypatch.setattr(locale_module, "getlocale", lambda: reported)
    assert host_locale() == expected


@pytest.mark.parametrize(
    "env,expected",
    [
        ({"LANG": "C"}, "en-US"),
        ({"LC_ALL": "C.UTF-8"}, "en-US"),
        ({"LANG": "POSIX"}, "en-US"),
        ({"LANG": "de_DE.UTF-8"}, "de-DE"),
        ({"LANG": "de_DE.UTF-8@euro"}, "de-DE"),
        ({"LANG": "de_DE@euro"}, "de-DE"),
        ({"LANG": "fr_FR"}, "fr-FR"),
        ({"LANG": "zh_CN.GBK"}, "zh-CN"),
        ({}, "en-US"),
    ],
)
def test_host_locale_env_injection(env, expected):
    """F2: env-injected host_locale resolves valid BCP-47 tags or falls back to en-US."""
    assert host_locale(env) == expected


@pytest.mark.parametrize(
    "extra_env,expected_lc_ctype",
    [
        ({"LC_ALL": "C.UTF-8", "LANG": "C"}, "C.UTF-8"),
        ({"LANG": "C", "PYTHONCOERCECLOCALE": "0"}, "C"),
    ],
    ids=["lc_all-c-utf8", "lang-c-without-coercion"],
)
def test_chromium_stage_with_c_utf8_locale_against_fixture_server(extra_env, expected_lc_ctype):
    """F2 end to end: Chromium creates a context in a process whose locale really is C.

    ``monkeypatch.setenv`` inside pytest cannot move ``locale.getlocale()``: the
    interpreter already called ``setlocale`` at startup, so an in-process check passes on
    a developer shell with ``en_US`` whatever the resolver does. This runs
    ``chromium_stage`` in a child process started with the C environment and asserts the
    child's own ``LC_CTYPE`` (and that it resolved a Playwright-valid tag) before
    trusting the rendered page.
    """
    from sluice.ladder import packaged_chromium_path, playwright_chromium_build

    if playwright_chromium_build() is None and not packaged_chromium_path():
        pytest.skip("no Chromium build for Playwright and none on PATH")

    script = (
        "import json, locale, sys\n"
        "from sluice.ladder import chromium_stage, host_locale\n"
        "outcome = chromium_stage(sys.argv[1])\n"
        "print('SLUICE_E2E ' + json.dumps({\n"
        "    'lc_ctype': locale.setlocale(locale.LC_CTYPE),\n"
        "    'getlocale': list(locale.getlocale()),\n"
        "    'host_locale': host_locale(),\n"
        "    'stage': outcome.stage,\n"
        "    'block_class': outcome.block_class,\n"
        "    'content': outcome.content or '',\n"
        "    'error': outcome.error,\n"
        "}))\n"
    )
    with running_server() as base:
        env = {name: value for name, value in os.environ.items()}
        for name in ("LC_ALL", "LC_MESSAGES", "LANG", "LC_CTYPE", "LANGUAGE"):
            env.pop(name, None)
        env.update(extra_env)
        env["PYTHONPATH"] = str(REPO_ROOT)
        proc = subprocess.run(
            [sys.executable, "-c", script, f"{base}/js"],
            cwd=str(REPO_ROOT),
            env=env,
            capture_output=True,
            text=True,
            timeout=180,
        )

    assert proc.returncode == 0, f"child failed\nstdout:\n{proc.stdout}\nstderr:\n{proc.stderr}"
    marker = [line for line in proc.stdout.splitlines() if line.startswith("SLUICE_E2E ")]
    assert marker, f"no result marker\nstdout:\n{proc.stdout}\nstderr:\n{proc.stderr}"
    payload = json.loads(marker[-1][len("SLUICE_E2E ") :])
    if payload["lc_ctype"] != expected_lc_ctype:
        # The premise (a real C.UTF-8 process) is unavailable on this platform; the
        # resolver and Chromium checks below would not mean anything here.
        pytest.skip(
            f"platform cannot enter {expected_lc_ctype} (child reports {payload['lc_ctype']!r})"
        )
    assert payload["host_locale"] == "en-US", payload
    assert payload["stage"] == "chromium", payload
    assert payload["block_class"] == "ok", payload.get("error")
    assert "Loaded by script" in payload["content"]


def test_retry_after_cap_is_below_the_router_budget():
    assert RETRY_AFTER_CAP_SECONDS <= 5.0


# ── SSRF redirect-hop guard ────────────────────────────────────────────────


def test_public_target_blocks_every_non_public_class():
    from sluice.ladder import _is_public_http_target

    blocked = [
        "http://127.0.0.1/", "http://localhost/", "http://[::1]/",
        "http://10.1.2.3/", "http://192.168.1.1/", "http://172.16.0.1/",
        "http://0.0.0.0/", "http://100.64.0.1/", "http://169.254.169.254/",
        "http://metadata.google.internal/", "ftp://93.184.216.34/",
    ]
    for url in blocked:
        assert _is_public_http_target(url) is False, url
    assert _is_public_http_target("http://93.184.216.34/") is True


def test_http_redirect_to_private_address_is_blocked_by_the_hook():
    def handler(request: httpx.Request) -> httpx.Response:
        if "/go" in str(request.url):
            return httpx.Response(302, headers={"Location": "http://169.254.169.254/"})
        return httpx.Response(200, text="<h1>ok</h1>")

    client = httpx.Client(transport=httpx.MockTransport(handler), follow_redirects=True)
    from sluice.ladder import http_stage

    outcome = http_stage("http://example.com/go", client=client)
    assert outcome.block_class == "error"
    assert outcome.error and "SSRF guard" in outcome.error


def test_http_redirect_to_public_address_is_followed():
    def handler(request: httpx.Request) -> httpx.Response:
        if "/go" in str(request.url):
            return httpx.Response(302, headers={"Location": "http://93.184.216.34/"})
        return httpx.Response(200, text="<html><head><title>ok</title></head><body>hi</body></html>")

    client = httpx.Client(transport=httpx.MockTransport(handler), follow_redirects=True)
    from sluice.ladder import http_stage

    outcome = http_stage("http://example.com/go", client=client)
    assert outcome.block_class == "ok"


# ── Phase 2: Markdown negotiation, CDP attach, SPA wait ─────────────────────────


def test_http_stage_negotiates_markdown_and_passes_through_text_markdown():
    seen_accept: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen_accept.append(request.headers.get("accept", ""))
        return httpx.Response(
            200,
            headers={"content-type": "text/markdown; charset=utf-8"},
            text="# Markdown Page\n\nDirect markdown body.",
        )

    client = httpx.Client(transport=httpx.MockTransport(handler))
    from sluice.ladder import http_stage

    outcome = http_stage("https://example.com/docs", client=client, prefer_markdown=True)
    assert outcome.block_class == "ok"
    assert seen_accept[0].startswith("text/markdown,")
    assert outcome.title == "Markdown Page"
    assert outcome.content == "# Markdown Page\n\nDirect markdown body."


def test_chromium_stage_cdp_attach_keeps_user_browser_open_and_falls_back(monkeypatch):
    class _CdpPage(_FakePage):
        def __init__(self) -> None:
            self.closed = False
            self.routes: list[str] = []

        def route(self, pattern, fn):
            self.routes.append(pattern)

        def close(self):
            self.closed = True

    class _CdpContext(_FakeContext):
        def __init__(self) -> None:
            self.closed = False
            self.pages: list[_CdpPage] = []

        def new_page(self):
            p = _CdpPage()
            self.pages.append(p)
            return p

        def close(self):
            self.closed = True

    class _CdpBrowser:
        def __init__(self) -> None:
            self.closed = False
            self.contexts = [_CdpContext()]

        def new_context(self, **kwargs):
            self.contexts.append(_CdpContext())
            return self.contexts[-1]

        def close(self):
            self.closed = True

    cdp_browser = _CdpBrowser()
    runtime = _install_fake_playwright(monkeypatch)
    cdp_calls: list[tuple[str, int]] = []

    def connect_over_cdp(url, timeout=5000):
        cdp_calls.append((url, timeout))
        return cdp_browser

    runtime.chromium.connect_over_cdp = connect_over_cdp  # type: ignore[attr-defined]

    outcome = chromium_stage("https://example.test/page", cdp_url="http://127.0.0.1:9222/")
    assert outcome.block_class == "ok"
    assert cdp_calls and cdp_calls[0][0] == "http://127.0.0.1:9222"
    assert "via cdp" in outcome.signals
    assert cdp_browser.closed is False
    assert cdp_browser.contexts[0].closed is False
    assert cdp_browser.contexts[0].pages == []
    assert cdp_browser.contexts[1].closed is True
    assert cdp_browser.contexts[1].pages[0].closed is True
    assert cdp_browser.contexts[1].pages[0].routes == ["**/*"]

    # When CDP fails to connect, fall back cleanly to local Chromium launch.
    monkeypatch.setattr("sluice.ladder.playwright_chromium_build", lambda: "/home/x/.cache/ms-playwright/chromium-1")
    runtime.chromium.connect_over_cdp = lambda *a, **kw: (_ for _ in ()).throw(RuntimeError("conn refused"))  # type: ignore[attr-defined]
    fallback = chromium_stage("https://example.test/page", cdp_url="http://127.0.0.1:9222")
    assert fallback.block_class == "ok"
    assert len(runtime.chromium.calls) == 1
    assert "via cdp" not in fallback.signals


def test_chromium_stage_waits_for_spa_hydration_when_initial_dom_is_shell(monkeypatch):
    class _SpaPage(_FakePage):
        def __init__(self) -> None:
            self.hydrated = False
            self.waited = False

        def wait_for_function(self, expr, timeout=None):
            self.waited = True
            self.hydrated = True

        def content(self):
            if not self.hydrated:
                return "<html><body><div id='root'></div></body></html>"
            return "<html><head><title>SPA</title></head><body><main><p>" + ("Hydrated content " * 15) + "</p></main></body></html>"

        def close(self):
            return None

    class _SpaContext(_FakeContext):
        def new_page(self):
            return _SpaPage()

    class _SpaBrowser(_FakeBrowser):
        def new_context(self, **kwargs):
            self.contexts.append(kwargs)
            return _SpaContext()

    runtime = _install_fake_playwright(monkeypatch)
    runtime.chromium.launch = lambda **kwargs: _SpaBrowser()  # type: ignore[attr-defined]
    monkeypatch.setattr("sluice.ladder.playwright_chromium_build", lambda: "/home/x/.cache/ms-playwright/chromium-1")

    outcome = chromium_stage("https://example.test/spa")
    assert outcome.block_class == "ok"
    assert "Hydrated content" in outcome.content


# ── Browse-inspired features: domain policy, masking, main scope, lent tabs ──


def test_domain_policy_blocks_before_network_and_on_redirect(monkeypatch):
    monkeypatch.setattr("sluice.ladder._is_public_http_target", lambda _u: True)
    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(str(request.url))
        if request.url.host == "allowed.example" and request.url.path == "/robots.txt":
            return httpx.Response(200, text="")
        if request.url.host == "allowed.example":
            return httpx.Response(302, headers={"Location": "https://blocked.example/secret"})
        return httpx.Response(200, text="<html><body><p>secret</p></body></html>")

    client = httpx.Client(transport=httpx.MockTransport(handler), follow_redirects=True)
    pre_blocked = fetch(
        "https://blocked.example/page",
        http_client=client,
        settings={"blocked_domains": "blocked.example"},
    )
    assert pre_blocked["block_class"] == "policy_blocked"
    assert pre_blocked["blocked_by_policy"] is True
    assert calls == []

    redir_blocked = fetch(
        "https://allowed.example/go",
        http_client=client,
        settings={"allowed_domains": "allowed.example", "blocked_domains": "blocked.example"},
    )
    assert redir_blocked["block_class"] == "policy_blocked"
    assert redir_blocked["blocked_by_policy"] is True


def test_sensitive_field_masking_and_main_area_scoping():
    from sluice.ladder import clean_html, redact_sensitive_text, sanitize_html_for_extract

    raw_html = (
        "<html><body><nav>Home Pricing Docs</nav>"
        "<main><p>Primary documentation content that is definitely longer than eighty characters overall.</p></main>"
        "<input type='password' value='supersecret' /><textarea>draft otp 1234</textarea>"
        "<div contenteditable='true'>private note</div>"
        "<footer>Copyright 2026</footer></body></html>"
    )
    sanitized = sanitize_html_for_extract(raw_html)
    assert "supersecret" not in sanitized
    assert "draft otp 1234" not in sanitized
    assert "private note" not in sanitized

    scoped = clean_html(sanitized)
    assert "Primary documentation content" in scoped
    assert "Home Pricing Docs" not in scoped
    assert "Copyright 2026" not in scoped

    masked = redact_sensitive_text("Authorization: Bearer abcdef12345678 and key sk-1234567890abcdefghij1234")
    assert "abcdef12345678" not in masked
    assert "sk-1234567890abcdefghij1234" not in masked
    assert "[REDACTED]" in masked


def test_chromium_stage_reads_lent_cdp_tab_without_navigating_or_closing(monkeypatch):
    class _LentPage(_FakePage):
        url = "https://app.example.com/dashboard"

        def __init__(self) -> None:
            self.goto_called = False
            self.closed = False

        def goto(self, *args, **kwargs):
            self.goto_called = True
            raise AssertionError("lent tab must not be navigated away")

        def content(self):
            return (
                "<html><head><title>Dashboard</title></head><body>"
                "<main><p>" + ("Signed in dashboard metrics " * 8) + "</p>"
                "<input type='text' value='secret-form-val'></main></body></html>"
            )

        def title(self):
            return "Dashboard"

        def close(self):
            self.closed = True

    class _LentContext(_FakeContext):
        def __init__(self) -> None:
            self.pages = [_LentPage()]
            self.closed = False

        def close(self):
            self.closed = True

    class _LentBrowser:
        def __init__(self) -> None:
            self.contexts = [_LentContext()]
            self.closed = False

        def close(self):
            self.closed = True

    lent_browser = _LentBrowser()
    runtime = _install_fake_playwright(monkeypatch)
    runtime.chromium.connect_over_cdp = lambda url, timeout=5000: lent_browser  # type: ignore[attr-defined]

    outcome = chromium_stage(
        "https://app.example.com/dashboard",
        cdp_url="http://127.0.0.1:9222",
        lent_urls=["https://app.example.com/dashboard"],
    )
    page = lent_browser.contexts[0].pages[0]
    assert outcome.block_class == "ok"
    assert "via cdp lent-tab" in outcome.signals
    assert "Signed in dashboard metrics" in outcome.content
    assert "secret-form-val" not in outcome.content
    assert page.goto_called is False
    assert page.closed is False
    assert lent_browser.contexts[0].closed is False
    assert lent_browser.closed is False


# ── Extraction quality fixes: PDF, cookie banners, disambig, forums, shells ──


def test_http_stage_extracts_pdf_bytes_via_pdftotext(monkeypatch):
    from sluice import ladder

    monkeypatch.setattr(ladder, "_extract_pdf_text", lambda body, timeout=ladder.PDF_TIMEOUT_SECONDS: "Parsed PDF text about Great Wall.")

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            headers={"content-type": "application/pdf"},
            content=b"%PDF-1.4 binary payload...",
        )

    client = httpx.Client(transport=httpx.MockTransport(handler))
    outcome = ladder.http_stage("https://example.com/report.pdf", client=client)
    assert outcome.block_class == "ok"
    assert "Parsed PDF text" in outcome.content
    assert not outcome.content.startswith("%PDF-")
    assert "pdf:pdftotext" in outcome.signals


def test_http_stage_errors_cleanly_when_pdf_extraction_empty(monkeypatch):
    from sluice import ladder

    monkeypatch.setattr(ladder, "_extract_pdf_text", lambda body, timeout=ladder.PDF_TIMEOUT_SECONDS: "")

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            headers={"content-type": "application/pdf"},
            content=b"%PDF-1.4 unreadable...",
        )

    client = httpx.Client(transport=httpx.MockTransport(handler))
    outcome = ladder.http_stage("https://example.com/scan.pdf", client=client)
    assert outcome.block_class == "error"
    assert "%PDF-" not in outcome.content
    assert "PDF extraction" in (outcome.error or "")


def test_extract_text_never_returns_raw_pdf_string():
    from sluice.ladder import extract_text

    assert extract_text("%PDF-1.4\n1 0 obj", "https://example.com/doc.pdf") == ""


def test_extract_text_falls_back_on_cookie_banner(monkeypatch):
    import sys
    import types
    from sluice import ladder

    fake_traf = types.ModuleType("trafilatura")
    fake_traf.extract = lambda *a, **kw: "We use technologies like cookies to store device information. Consenting to these technologies allows us to process data."
    monkeypatch.setitem(sys.modules, "trafilatura", fake_traf)

    html = (
        "<html><body><main><h1>Nobel Prize in Literature 2024</h1>"
        "<p>The Nobel Prize in Literature 2024 was awarded to the South Korean author Han Kang "
        "for her intense poetic prose that confronts historical traumas and exposes the fragility of human life.</p>"
        "</main></body></html>"
    )
    out = ladder.extract_text(html, "https://www.nobelprize.org/prizes/literature/2024/summary/")
    assert "Han Kang" in out


def test_extract_text_falls_back_on_thin_disambiguation_list(monkeypatch):
    import sys
    import types
    from sluice import ladder

    fake_traf = types.ModuleType("trafilatura")
    fake_traf.extract = lambda *a, **kw: "Capital of Georgia may refer to:"
    monkeypatch.setitem(sys.modules, "trafilatura", fake_traf)

    html = (
        "<html><body><main><h1>Capital of Georgia</h1>"
        "<ul><li>In country of Georgia: Tbilisi, present capital</li>"
        "<li>In U.S. state of Georgia: Atlanta, present capital</li></ul></main></body></html>"
    )
    out = ladder.extract_text(html, "https://en.wikipedia.org/wiki/Capital_of_Georgia")
    assert "Tbilisi" in out and "Atlanta" in out


def test_extract_text_enables_comments_on_community_hosts(monkeypatch):
    import sys
    import types
    from sluice import ladder

    seen: list[bool] = []
    fake_traf = types.ModuleType("trafilatura")

    def fake_extract(*a, **kw):
        seen.append(bool(kw.get("include_comments")))
        return "Full forum discussion with real comments " * 6

    fake_traf.extract = fake_extract
    monkeypatch.setitem(sys.modules, "trafilatura", fake_traf)

    ladder.extract_text("<html><body><p>OP</p></body></html>", "https://news.ycombinator.com/item?id=123")
    ladder.extract_text("<html><body><p>Article</p></body></html>", "https://example.org/post")
    assert seen == [True, False]


def test_http_stage_marks_title_only_shell_as_js_required():
    from sluice.ladder import http_stage

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            headers={"content-type": "text/html"},
            text="<html><head><title>A Tour of Go</title></head><body><h1>A Tour of Go</h1><p>A Tour of Go</p></body></html>",
        )

    client = httpx.Client(transport=httpx.MockTransport(handler))
    outcome = http_stage("https://go.dev/tour/concurrency/4", client=client)
    assert outcome.block_class == "js_required"
    assert "title_only_shell" in outcome.signals


def test_http_timeout_is_capped_fast():
    from sluice.ladder import HTTP_TIMEOUT_SECONDS

    assert 15.0 <= HTTP_TIMEOUT_SECONDS <= 20.0


def test_http_stage_uses_curl_cffi_fallback_only_on_challenge(monkeypatch):
    from sluice import ladder

    seen: list[str] = []

    def fake_cffi(url, *, timeout, prefer_markdown=True):
        seen.append(url)
        return ladder.StageOutcome(
            stage="http",
            block_class="ok",
            status=200,
            url=url,
            content="Recovered content via curl_cffi.",
            signals=["http:curl_cffi"],
        )

    monkeypatch.setattr(ladder, "_curl_cffi_attempt", fake_cffi)
    monkeypatch.setattr(
        ladder,
        "_http_attempt",
        lambda http, url, **kw: ladder.StageOutcome(stage="http", block_class="challenge", status=200, url=url),
    )
    outcome = ladder.http_stage("https://example.com/gated")
    assert outcome.block_class == "ok"
    assert "http:curl_cffi" in outcome.signals
    assert seen == ["https://example.com/gated"]

    # Hard stop (403 forbidden) must NEVER invoke curl_cffi.
    seen.clear()
    monkeypatch.setattr(
        ladder,
        "_http_attempt",
        lambda http, url, **kw: ladder.StageOutcome(stage="http", block_class="forbidden", status=403, url=url),
    )
    outcome_403 = ladder.http_stage("https://example.com/secret")
    assert outcome_403.block_class == "forbidden"
    assert seen == []


def test_curl_cffi_blocks_redirect_to_private_host(monkeypatch):
    import sys
    import types
    from sluice import ladder

    fake_req = types.ModuleType("curl_cffi.requests")

    class _Resp:
        status_code = 302
        headers = {"location": "http://169.254.169.254/latest/meta-data/"}
        content = b""
        text = ""
        url = "https://example.com/bounce"

    fake_req.get = lambda *a, **kw: _Resp()
    fake_pkg = types.ModuleType("curl_cffi")
    fake_pkg.requests = fake_req
    monkeypatch.setitem(sys.modules, "curl_cffi", fake_pkg)
    monkeypatch.setitem(sys.modules, "curl_cffi.requests", fake_req)

    outcome = ladder._curl_cffi_attempt("https://example.com/bounce", timeout=5.0)
    assert outcome is not None
    assert outcome.block_class == "error"
    assert "SSRF guard" in (outcome.error or "")


def test_fetch_retries_with_curl_cffi_on_http_challenge(monkeypatch):
    from sluice import ladder

    seen: list[str] = []

    monkeypatch.setattr(ladder, "robots_allowed", lambda url, **kw: (True, ""))
    monkeypatch.setattr(
        ladder,
        "http_stage",
        lambda url, **kw: ladder.StageOutcome(stage="http", block_class="challenge", status=403, url=url),
    )

    def fake_cffi(url, *, timeout, prefer_markdown=True):
        seen.append(url)
        return ladder.StageOutcome(
            stage="http",
            block_class="ok",
            status=200,
            url=url,
            content="Full Britannica text via curl_cffi.",
            signals=["http:curl_cffi"],
        )

    monkeypatch.setattr(ladder, "_curl_cffi_attempt", fake_cffi)
    item = ladder.fetch("https://www.britannica.com/topic/Berlin-Wall", settings={"handoffs_enabled": False})
    assert item["block_class"] == "ok"
    assert "Full Britannica text" in item["content"]
    assert seen == ["https://www.britannica.com/topic/Berlin-Wall"]


def test_launch_chromium_strips_enable_automation():
    from sluice.ladder import _launch_chromium

    captured: list[dict] = []

    class _FakeChromium:
        def launch(self, **kwargs):
            captured.append(kwargs)
            return object()

    _launch_chromium(_FakeChromium(), ["--headless=new"], "/home/abhi/.local/bin/google-chrome")
    assert captured[0]["ignore_default_args"] == ["--enable-automation"]
    assert captured[0]["executable_path"] == "/home/abhi/.local/bin/google-chrome"


def test_classify_ignores_noscript_banner_inside_full_static_article():
    from sluice import ladder

    # Mirrors medlineplus.gov: a harmless <noscript> banner next to real prose.
    prose = " ".join(["Human cells normally contain forty-six chromosomes arranged in pairs."] * 15)
    html = (
        f"<html><body><noscript><span>To use sharing features, please enable JavaScript.</span>"
        f"</noscript><main><p>{prose}</p></main></body></html>"
    ).encode()
    assert ladder.classify(200, {"content-type": "text/html"}, html, "text/html") == "ok"


def test_classify_still_flags_thin_js_shell():
    from sluice import ladder

    html = b"<html><body><noscript>Please enable JavaScript to continue.</noscript><div id='root'></div></body></html>"
    assert ladder.classify(200, {"content-type": "text/html"}, html, "text/html") == "js_required"


def test_preferred_chrome_path_without_chrome_on_path(monkeypatch):
    from sluice import ladder

    monkeypatch.setattr(ladder.shutil, "which", lambda _name: None)
    monkeypatch.setattr(ladder.Path, "exists", lambda _self: False)
    assert ladder._preferred_chrome_path() == ""
