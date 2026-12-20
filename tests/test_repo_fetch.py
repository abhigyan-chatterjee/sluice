"""Tests for the sanctioned GitHub REST API repository fast path."""

from __future__ import annotations

import httpx
import pytest

from sluice.ladder import fetch
from sluice.repo_fetch import fetch_repo_url, parse_github_url


@pytest.mark.parametrize(
    "url,expected",
    [
        ("https://github.com/NousResearch/hermes-agent", {"kind": "repo", "owner": "NousResearch", "repo": "hermes-agent"}),
        ("https://www.github.com/NousResearch/hermes-agent.git", {"kind": "repo", "owner": "NousResearch", "repo": "hermes-agent"}),
        ("https://github.com/org/repo/blob/main/src/app.py", {"kind": "blob", "owner": "org", "repo": "repo", "ref": "main", "path": "src/app.py"}),
        ("https://github.com/org/repo/tree/main/docs", {"kind": "tree", "owner": "org", "repo": "repo", "ref": "main", "path": "docs"}),
        ("https://github.com/org/repo/tree/main", {"kind": "tree", "owner": "org", "repo": "repo", "ref": "main", "path": ""}),
        ("https://github.com/org/repo/issues/42", {"kind": "issue", "owner": "org", "repo": "repo", "issue_kind": "issues", "number": 42}),
        ("https://github.com/org/repo/pull/99", {"kind": "issue", "owner": "org", "repo": "repo", "issue_kind": "pull", "number": 99}),
    ],
)
def test_parse_github_url_supported_shapes(url, expected):
    parsed = parse_github_url(url)
    assert parsed is not None
    for key, val in expected.items():
        assert parsed[key] == val


@pytest.mark.parametrize(
    "url",
    [
        "https://example.com/org/repo",
        "https://github.com/settings/profile",
        "https://github.com/explore/email",
        "https://github.com/login/oauth",
        "https://github.com/org",
        "https://github.com/org/repo/commits/main",
        "https://github.com/org/repo/issues/not-a-number",
    ],
)
def test_parse_github_url_ignores_non_repo_and_unsupported_urls(url):
    assert parse_github_url(url) is None


def test_fetch_repo_root_returns_metadata_files_and_readme():
    seen_auth: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen_auth.append(request.headers.get("authorization", ""))
        path = request.url.path
        if path == "/repos/org/repo":
            return httpx.Response(
                200,
                json={
                    "description": "Fast test repo",
                    "stargazers_count": 123,
                    "language": "Python",
                    "default_branch": "main",
                    "license": {"spdx_id": "MIT"},
                    "topics": ["ai", "agents"],
                },
            )
        if path == "/repos/org/repo/contents":
            return httpx.Response(
                200,
                json=[
                    {"name": "README.md", "type": "file"},
                    {"name": "src", "type": "dir"},
                ],
            )
        if path == "/repos/org/repo/readme":
            return httpx.Response(200, text="# Hello Repo\n\nWelcome.")
        return httpx.Response(404, json={"message": "Not Found"})

    client = httpx.Client(transport=httpx.MockTransport(handler))
    outcome = fetch_repo_url(
        "https://github.com/org/repo", client=client, token="ghp_test123"
    )
    assert outcome is not None
    assert outcome.stage == "repo_api"
    assert outcome.block_class == "ok"
    assert "Fast test repo" in outcome.content
    assert "Stars: 123" in outcome.content
    assert "`src/`" in outcome.content
    assert "# Hello Repo" in outcome.content
    assert all(auth == "Bearer ghp_test123" for auth in seen_auth)


def test_fetch_repo_blob_renders_code_fence_and_markdown_passthrough():
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/src/main.py"):
            return httpx.Response(200, text="print('hi')\n")
        if request.url.path.endswith("/README.md"):
            return httpx.Response(200, text="# Title\n\nBody")
        return httpx.Response(404)

    client = httpx.Client(transport=httpx.MockTransport(handler))
    py = fetch_repo_url("https://github.com/org/repo/blob/main/src/main.py", client=client)
    assert py is not None and py.block_class == "ok"
    assert "```py\nprint('hi')" in py.content

    md = fetch_repo_url("https://github.com/org/repo/blob/main/README.md", client=client)
    assert md is not None and md.block_class == "ok"
    assert md.content == "# Title\n\nBody"


def test_fetch_repo_tree_and_issue():
    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == "/repos/org/repo/contents/docs":
            return httpx.Response(
                200,
                json=[
                    {"name": "guide.md", "type": "file", "size": 42, "html_url": "https://github.com/org/repo/blob/main/docs/guide.md"},
                    {"name": "api", "type": "dir", "html_url": "https://github.com/org/repo/tree/main/docs/api"},
                ],
            )
        if path == "/repos/org/repo/issues/7":
            return httpx.Response(
                200,
                json={
                    "title": "Bug report",
                    "state": "open",
                    "user": {"login": "alice"},
                    "labels": [{"name": "bug"}],
                    "body": "Steps to reproduce",
                },
            )
        if path == "/repos/org/repo/issues/7/comments":
            return httpx.Response(
                200,
                json=[{"user": {"login": "bob"}, "body": "Confirmed."}],
            )
        return httpx.Response(404)

    client = httpx.Client(transport=httpx.MockTransport(handler))
    tree = fetch_repo_url("https://github.com/org/repo/tree/main/docs", client=client)
    assert tree is not None and tree.block_class == "ok"
    assert "[`api/`]" in tree.content
    assert "[`guide.md`](https://github.com/org/repo/blob/main/docs/guide.md) (42 B)" in tree.content

    issue = fetch_repo_url("https://github.com/org/repo/issues/7", client=client)
    assert issue is not None and issue.block_class == "ok"
    assert "# Issue #7: Bug report" in issue.content
    assert "### @bob" in issue.content


@pytest.mark.parametrize(
    "status,headers,expected_class",
    [
        (401, {}, "auth_required"),
        (403, {"x-ratelimit-remaining": "0"}, "rate_limited"),
        (429, {}, "rate_limited"),
        (403, {}, "forbidden"),
        (404, {}, "error"),
    ],
)
def test_fetch_repo_maps_http_errors_honestly(status, headers, expected_class):
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(status, headers=headers, json={"message": "err"})

    client = httpx.Client(transport=httpx.MockTransport(handler))
    outcome = fetch_repo_url("https://github.com/org/repo", client=client)
    assert outcome is not None
    assert outcome.stage == "repo_api"
    assert outcome.block_class == expected_class


def test_ladder_fetch_uses_repo_fast_path_when_enabled_and_skips_when_disabled():
    seen_paths: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen_paths.append(f"{request.url.host}{request.url.path}")
        if request.url.host == "api.github.com":
            if request.url.path == "/repos/org/repo":
                return httpx.Response(200, json={"description": "Via API"})
            if request.url.path == "/repos/org/repo/contents":
                return httpx.Response(200, json=[])
            if request.url.path == "/repos/org/repo/readme":
                return httpx.Response(404)
        if request.url.path == "/robots.txt":
            return httpx.Response(200, text="User-agent: *\n")
        return httpx.Response(
            200,
            headers={"content-type": "text/html"},
            text="<html><title>HTML</title><body><p>From HTML with enough readable prose words to pass the shell check.</p></body></html>",
        )

    client = httpx.Client(transport=httpx.MockTransport(handler))
    fast = fetch("https://github.com/org/repo", http_client=client, settings={"repo_fast_path": True})
    assert fast["stage"] == "repo_api"
    assert fast["block_class"] == "ok"
    assert "Via API" in fast["raw_content"]

    seen_paths.clear()
    normal = fetch("https://github.com/org/repo", http_client=client, settings={"repo_fast_path": False})
    assert normal["stage"] == "http"
    assert "api.github.com/repos/org/repo" not in seen_paths
    assert "From HTML" in normal["raw_content"]


# ── Stack Exchange & PubChem official API fast-paths ─────────────────────────────


def test_parse_stackexchange_url_variants():
    from sluice.repo_fetch import parse_stackexchange_url

    assert parse_stackexchange_url("https://stackoverflow.com/questions/11227809/foo") == {
        "kind": "stackexchange", "site": "stackoverflow", "question_id": 11227809
    }
    assert parse_stackexchange_url("https://physics.stackexchange.com/q/788203") == {
        "kind": "stackexchange", "site": "physics", "question_id": 788203
    }
    assert parse_stackexchange_url("https://meta.stackexchange.com/questions/123") is None
    assert parse_stackexchange_url("https://stackoverflow.com/tags/python") is None


def test_parse_pubchem_url_variants():
    from sluice.repo_fetch import parse_pubchem_url

    assert parse_pubchem_url("https://pubchem.ncbi.nlm.nih.gov/element/W") == {
        "kind": "pubchem_element", "identifier": "W"
    }
    assert parse_pubchem_url("https://pubchem.ncbi.nlm.nih.gov/compound/2244") == {
        "kind": "pubchem_compound", "by": "cid", "identifier": "2244"
    }
    assert parse_pubchem_url("https://pubchem.ncbi.nlm.nih.gov/compound/aspirin") == {
        "kind": "pubchem_compound", "by": "name", "identifier": "aspirin"
    }
    assert parse_pubchem_url("https://pubchem.ncbi.nlm.nih.gov/docs/") is None


def test_fetch_stackexchange_question_and_answers():
    from sluice.repo_fetch import fetch_repo_url

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/answers"):
            return httpx.Response(200, json={"items": [
                {"score": 2, "is_accepted": False, "owner": {"display_name": "A"}, "body": "<p>Second</p>"},
                {"score": 5, "is_accepted": True, "owner": {"display_name": "B"}, "body": "<p>Accepted answer</p>"},
            ]})
        return httpx.Response(200, json={"items": [
            {"title": "Weight in vacuum?", "score": 3, "tags": ["physics"], "body": "<p>Equal mass?</p>"},
        ]})

    client = httpx.Client(transport=httpx.MockTransport(handler))
    out = fetch_repo_url("https://physics.stackexchange.com/questions/788203/test", client=client)
    assert out is not None and out.stage == "stackexchange_api" and out.block_class == "ok"
    assert "Weight in vacuum?" in out.content
    assert "Accepted answer" in out.content
    assert out.content.index("Accepted answer") < out.content.index("Second")


def test_fetch_pubchem_element_and_compound():
    from sluice.repo_fetch import fetch_repo_url

    def handler(request: httpx.Request) -> httpx.Response:
        if "periodictable" in request.url.path:
            return httpx.Response(200, json={"Table": {
                "Columns": {"Column": ["AtomicNumber", "Symbol", "Name", "AtomicWeight", "GroupBlock"]},
                "Row": [{"Cell": ["74", "W", "Tungsten", "183.84", "Transition metal"]}],
            }})
        if "pug_view" in request.url.path:
            return httpx.Response(200, json={"Record": {"Section": [
                {"Information": [{"Value": {"StringWithMarkup": [{"String": "Hard steel-grey metal."}]}}]}
            ]}})
        return httpx.Response(200, json={"PropertyTable": {"Properties": [
            {"CID": 2244, "Title": "Aspirin", "MolecularFormula": "C9H8O4", "MolecularWeight": "180.16"}
        ]}})

    client = httpx.Client(transport=httpx.MockTransport(handler))
    el = fetch_repo_url("https://pubchem.ncbi.nlm.nih.gov/element/W", client=client)
    assert el is not None and el.stage == "pubchem_api" and el.block_class == "ok"
    assert "Tungsten (W)" in el.content and "Hard steel-grey metal." in el.content

    cp = fetch_repo_url("https://pubchem.ncbi.nlm.nih.gov/compound/aspirin", client=client)
    assert cp is not None and cp.stage == "pubchem_api" and cp.block_class == "ok"
    assert "C9H8O4" in cp.content and "2244" in cp.content
