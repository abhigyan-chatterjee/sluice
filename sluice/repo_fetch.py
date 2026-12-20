"""Sanctioned GitHub repository & file fast path via the public GitHub REST API.

Instead of scraping GitHub's heavy React SPA HTML shell, public repository URLs
(repo roots, ``/blob/``, ``/tree/``, ``/issues/``, ``/pull/``) are resolved through
``https://api.github.com`` with optional ``GITHUB_TOKEN`` bearer authentication.
"""

from __future__ import annotations

import time
from typing import Any
from urllib.parse import quote, unquote, urlparse

from .ladder import StageOutcome, _strip_html_blocks, page_client

GITHUB_API_URL = "https://api.github.com"
GITHUB_API_VERSION = "2022-11-28"
STACKEXCHANGE_API_URL = "https://api.stackexchange.com/2.3"
PUBCHEM_API_URL = "https://pubchem.ncbi.nlm.nih.gov/rest"
MAX_FILE_BYTES = 512 * 1024

_STACKEXCHANGE_HOSTS: dict[str, str] = {
    "stackoverflow.com": "stackoverflow",
    "serverfault.com": "serverfault",
    "superuser.com": "superuser",
    "askubuntu.com": "askubuntu",
    "stackapps.com": "stackapps",
    "mathoverflow.net": "mathoverflow",
}

_NON_REPO_SEGMENTS: frozenset[str] = frozenset(
    {
        "about",
        "account-login",
        "codespaces",
        "collections",
        "contact",
        "copilot",
        "customer-stories",
        "enterprise",
        "events",
        "explore",
        "features",
        "gist",
        "issues",
        "login",
        "logout",
        "marketplace",
        "new",
        "notifications",
        "organizations",
        "orgs",
        "pricing",
        "pulls",
        "search",
        "security",
        "settings",
        "signup",
        "site",
        "solutions",
        "sponsors",
        "topics",
        "trending",
        "users",
    }
)

_MARKDOWN_EXTS: frozenset[str] = frozenset({".md", ".markdown", ".mdx", ".rst", ".txt"})


def parse_github_url(url: str) -> dict[str, Any] | None:
    """Parse supported public GitHub repository URLs into structured API targets."""
    parsed = urlparse(str(url or "").strip())
    if parsed.scheme not in ("http", "https"):
        return None
    host = (parsed.hostname or "").lower()
    if host not in ("github.com", "www.github.com"):
        return None

    segments = [unquote(seg) for seg in parsed.path.split("/") if seg]
    if len(segments) < 2:
        return None
    owner, repo = segments[0], segments[1]
    if owner.lower() in _NON_REPO_SEGMENTS or not owner or not repo:
        return None

    if len(segments) == 2:
        clean_repo = repo[:-4] if repo.endswith(".git") else repo
        if not clean_repo:
            return None
        return {"kind": "repo", "owner": owner, "repo": clean_repo}

    kind = segments[2]
    if kind == "blob" and len(segments) >= 5:
        return {
            "kind": "blob",
            "owner": owner,
            "repo": repo,
            "ref": segments[3],
            "path_segments": segments[4:],
            "path": "/".join(segments[4:]),
        }
    if kind == "tree" and len(segments) >= 4:
        return {
            "kind": "tree",
            "owner": owner,
            "repo": repo,
            "ref": segments[3],
            "path_segments": segments[4:],
            "path": "/".join(segments[4:]),
        }
    if kind in ("issues", "pull") and len(segments) == 4 and segments[3].isdigit():
        return {
            "kind": "issue",
            "owner": owner,
            "repo": repo,
            "issue_kind": kind,
            "number": int(segments[3]),
        }
    return None


def _headers(token: str = "", *, accept: str = "application/vnd.github+json") -> dict[str, str]:
    head = {
        "User-Agent": "Sluice/1.0",
        "Accept": accept,
        "X-GitHub-Api-Version": GITHUB_API_VERSION,
    }
    cleaned = (token or "").strip()
    if cleaned:
        head["Authorization"] = f"Bearer {cleaned}"
    return head


def _error_outcome(url: str, status: int, body: str, headers: Any) -> StageOutcome:
    lowered_headers = {str(k).lower(): str(v) for k, v in (headers or {}).items()}
    lowered_body = (body or "").lower()
    if status == 401:
        return StageOutcome(
            stage="repo_api",
            block_class="auth_required",
            status=status,
            url=url,
            error="GitHub API returned HTTP 401 (authentication required)",
            http_headers=lowered_headers,
        )
    if status == 429 or (
        status == 403
        and (
            lowered_headers.get("x-ratelimit-remaining") == "0"
            or "rate limit" in lowered_body
        )
    ):
        return StageOutcome(
            stage="repo_api",
            block_class="rate_limited",
            status=status,
            url=url,
            error=(
                f"GitHub API rate limit reached (HTTP {status}); "
                "set GITHUB_TOKEN for higher limits"
            ),
            http_headers=lowered_headers,
        )
    if status == 403:
        return StageOutcome(
            stage="repo_api",
            block_class="forbidden",
            status=status,
            url=url,
            error="GitHub API returned HTTP 403 (forbidden)",
            http_headers=lowered_headers,
        )
    if status == 404:
        return StageOutcome(
            stage="repo_api",
            block_class="error",
            status=status,
            url=url,
            error="GitHub API returned HTTP 404 (not found or private repository)",
            http_headers=lowered_headers,
        )
    return StageOutcome(
        stage="repo_api",
        block_class="error",
        status=status,
        url=url,
        error=f"GitHub API returned HTTP {status}",
        http_headers=lowered_headers,
    )


def _truncate_text(text: str, limit: int = MAX_FILE_BYTES) -> str:
    raw = text.encode("utf-8", errors="replace")
    if len(raw) <= limit:
        return text
    clipped = raw[:limit].decode("utf-8", errors="ignore")
    return f"{clipped}\n\n... [truncated after {limit} bytes]"


def _encode_path(segments: list[str]) -> str:
    return "/".join(quote(seg, safe="") for seg in segments)


def _code_fence_lang(path: str) -> str:
    if "." not in path.rsplit("/", 1)[-1]:
        return ""
    ext = "." + path.rsplit(".", 1)[-1].lower()
    if ext in _MARKDOWN_EXTS:
        return ""
    return ext.lstrip(".")


def _fetch_repo(
    http: Any, url: str, owner: str, repo: str, token: str, timeout: float
) -> StageOutcome:
    base = f"{GITHUB_API_URL}/repos/{quote(owner)}/{quote(repo)}"
    meta_resp = http.get(base, headers=_headers(token), timeout=timeout, follow_redirects=True)
    if meta_resp.status_code >= 400:
        return _error_outcome(url, meta_resp.status_code, meta_resp.text or "", meta_resp.headers)
    meta = meta_resp.json() if meta_resp.content else {}

    lines = [f"# {owner}/{repo}"]
    if meta.get("description"):
        lines.append(f"\n{meta['description']}")
    details: list[str] = []
    if meta.get("stargazers_count") is not None:
        details.append(f"Stars: {meta['stargazers_count']}")
    if meta.get("language"):
        details.append(f"Language: {meta['language']}")
    if meta.get("default_branch"):
        details.append(f"Default branch: {meta['default_branch']}")
    license_info = meta.get("license")
    if isinstance(license_info, dict) and license_info.get("spdx_id"):
        details.append(f"License: {license_info['spdx_id']}")
    if details:
        lines.append("\n" + " · ".join(details))
    topics = meta.get("topics") or []
    if topics:
        lines.append("Topics: " + ", ".join(str(t) for t in topics))

    try:
        tree_resp = http.get(
            f"{base}/contents", headers=_headers(token), timeout=timeout, follow_redirects=True
        )
        if tree_resp.status_code == 200:
            entries = tree_resp.json()
            if isinstance(entries, list) and entries:
                sorted_entries = sorted(
                    entries,
                    key=lambda e: (0 if e.get("type") == "dir" else 1, str(e.get("name") or "")),
                )
                lines.append("\n## Files\n")
                for entry in sorted_entries[:100]:
                    name = str(entry.get("name") or "")
                    suffix = "/" if entry.get("type") == "dir" else ""
                    lines.append(f"- `{name}{suffix}`")
    except Exception:  # noqa: BLE001 - directory listing is best effort
        pass

    try:
        readme_resp = http.get(
            f"{base}/readme",
            headers=_headers(token, accept="application/vnd.github.raw+json"),
            timeout=timeout,
            follow_redirects=True,
        )
        if readme_resp.status_code == 200 and (readme_resp.text or "").strip():
            lines.append("\n## README\n")
            lines.append(_truncate_text(readme_resp.text.strip()))
    except Exception:  # noqa: BLE001 - README is best effort
        pass

    return StageOutcome(
        stage="repo_api",
        block_class="ok",
        status=200,
        url=url,
        title=f"{owner}/{repo}",
        content="\n".join(lines).strip(),
    )


def _fetch_blob(
    http: Any,
    url: str,
    owner: str,
    repo: str,
    ref: str,
    path_segments: list[str],
    token: str,
    timeout: float,
) -> StageOutcome:
    base = f"{GITHUB_API_URL}/repos/{quote(owner)}/{quote(repo)}/contents"
    # Try exact ref first; if 404 and path has segments, try 1-2 slash-branch shifts (e.g. feat/foo).
    candidates = [(ref, path_segments)]
    for shift in (1, 2):
        if len(path_segments) > shift:
            shifted_ref = "/".join([ref, *path_segments[:shift]])
            candidates.append((shifted_ref, path_segments[shift:]))

    resp = None
    chosen_path = "/".join(path_segments)
    for cand_ref, cand_segments in candidates:
        encoded_path = _encode_path(cand_segments)
        resp = http.get(
            f"{base}/{encoded_path}",
            params={"ref": cand_ref},
            headers=_headers(token, accept="application/vnd.github.raw+json"),
            timeout=timeout,
            follow_redirects=True,
        )
        if resp.status_code != 404:
            chosen_path = "/".join(cand_segments)
            break

    assert resp is not None
    if resp.status_code >= 400:
        return _error_outcome(url, resp.status_code, resp.text or "", resp.headers)

    text = _truncate_text(resp.text or "")
    lang = _code_fence_lang(chosen_path)
    if lang:
        content = f"# {owner}/{repo}: {chosen_path}\n\n```{lang}\n{text}\n```"
    else:
        content = text
    return StageOutcome(
        stage="repo_api",
        block_class="ok",
        status=200,
        url=url,
        title=f"{owner}/{repo}/{chosen_path}",
        content=content.strip(),
    )


def _fetch_tree(
    http: Any,
    url: str,
    owner: str,
    repo: str,
    ref: str,
    path_segments: list[str],
    token: str,
    timeout: float,
) -> StageOutcome:
    base = f"{GITHUB_API_URL}/repos/{quote(owner)}/{quote(repo)}/contents"
    encoded_path = _encode_path(path_segments)
    endpoint = f"{base}/{encoded_path}" if encoded_path else base
    resp = http.get(
        endpoint,
        params={"ref": ref},
        headers=_headers(token),
        timeout=timeout,
        follow_redirects=True,
    )
    if resp.status_code >= 400:
        return _error_outcome(url, resp.status_code, resp.text or "", resp.headers)

    entries = resp.json() if resp.content else []
    if not isinstance(entries, list):
        entries = [entries] if isinstance(entries, dict) else []
    sorted_entries = sorted(
        entries,
        key=lambda e: (0 if e.get("type") == "dir" else 1, str(e.get("name") or "")),
    )
    path_label = "/".join(path_segments) or "/"
    lines = [f"# {owner}/{repo} ({ref}): `{path_label}`\n"]
    for entry in sorted_entries:
        name = str(entry.get("name") or "")
        etype = entry.get("type")
        suffix = "/" if etype == "dir" else ""
        size = entry.get("size")
        size_note = f" ({size} B)" if etype != "dir" and isinstance(size, int) else ""
        html_url = entry.get("html_url") or ""
        if html_url:
            lines.append(f"- [`{name}{suffix}`]({html_url}){size_note}")
        else:
            lines.append(f"- `{name}{suffix}`{size_note}")
    return StageOutcome(
        stage="repo_api",
        block_class="ok",
        status=200,
        url=url,
        title=f"{owner}/{repo}:{path_label}",
        content="\n".join(lines).strip(),
    )


def _fetch_issue(
    http: Any,
    url: str,
    owner: str,
    repo: str,
    number: int,
    token: str,
    timeout: float,
) -> StageOutcome:
    base = f"{GITHUB_API_URL}/repos/{quote(owner)}/{quote(repo)}/issues/{number}"
    resp = http.get(base, headers=_headers(token), timeout=timeout, follow_redirects=True)
    if resp.status_code >= 400:
        return _error_outcome(url, resp.status_code, resp.text or "", resp.headers)
    issue = resp.json() if resp.content else {}
    title = str(issue.get("title") or f"#{number}")
    author = (issue.get("user") or {}).get("login") or "unknown"
    state = issue.get("state") or "unknown"
    labels = [str(lbl.get("name")) for lbl in (issue.get("labels") or []) if isinstance(lbl, dict) and lbl.get("name")]
    kind_label = "PR" if issue.get("pull_request") else "Issue"

    lines = [f"# {kind_label} #{number}: {title}"]
    meta_parts = [f"State: {state}", f"Author: @{author}"]
    if labels:
        meta_parts.append("Labels: " + ", ".join(labels))
    lines.append("\n" + " · ".join(meta_parts))
    if issue.get("body"):
        lines.append("\n" + _truncate_text(str(issue["body"]).strip()))

    try:
        comments_resp = http.get(
            f"{base}/comments",
            params={"per_page": 30},
            headers=_headers(token),
            timeout=timeout,
            follow_redirects=True,
        )
        if comments_resp.status_code == 200:
            comments = comments_resp.json()
            if isinstance(comments, list) and comments:
                lines.append("\n## Comments\n")
                for comment in comments:
                    c_author = ((comment.get("user") or {}).get("login")) or "unknown"
                    c_body = str(comment.get("body") or "").strip()
                    if c_body:
                        lines.append(f"### @{c_author}\n\n{c_body}\n")
    except Exception:  # noqa: BLE001 - comments are best effort
        pass

    return StageOutcome(
        stage="repo_api",
        block_class="ok",
        status=200,
        url=url,
        title=f"{owner}/{repo} #{number}: {title}",
        content="\n".join(lines).strip(),
    )


def parse_stackexchange_url(url: str) -> dict[str, Any] | None:
    """Parse public Stack Exchange question URLs into API targets."""
    parsed = urlparse(str(url or "").strip())
    if parsed.scheme not in ("http", "https"):
        return None
    host = (parsed.hostname or "").lower().removeprefix("www.")
    site = _STACKEXCHANGE_HOSTS.get(host)
    if site is None and host.endswith(".stackexchange.com"):
        sub = host[: -len(".stackexchange.com")]
        if sub and "." not in sub and sub not in ("meta", "data", "api", "chat", "area51"):
            site = sub
    if not site:
        return None
    segments = [seg for seg in parsed.path.split("/") if seg]
    if len(segments) >= 2 and segments[0] in ("questions", "q") and segments[1].isdigit():
        return {"kind": "stackexchange", "site": site, "question_id": int(segments[1])}
    return None


def parse_pubchem_url(url: str) -> dict[str, Any] | None:
    """Parse public PubChem element and compound URLs into PUG REST API targets."""
    parsed = urlparse(str(url or "").strip())
    if parsed.scheme not in ("http", "https"):
        return None
    host = (parsed.hostname or "").lower().removeprefix("www.")
    if host != "pubchem.ncbi.nlm.nih.gov":
        return None
    segments = [unquote(seg).strip() for seg in parsed.path.split("/") if seg]
    if len(segments) >= 2 and segments[0].lower() == "element":
        return {"kind": "pubchem_element", "identifier": segments[1]}
    if len(segments) >= 2 and segments[0].lower() == "compound":
        ident = segments[1]
        by = "cid" if ident.isdigit() else "name"
        return {"kind": "pubchem_compound", "by": by, "identifier": ident}
    return None


def _clean_se_html(html_text: str) -> str:
    return _strip_html_blocks(str(html_text or "")).strip()


def _fetch_stackexchange(
    http: Any, url: str, site: str, question_id: int, timeout: float
) -> StageOutcome:
    head = {"User-Agent": "Sluice/1.0", "Accept": "application/json"}
    q_resp = http.get(
        f"{STACKEXCHANGE_API_URL}/questions/{question_id}",
        params={"site": site, "filter": "withbody"},
        headers=head,
        timeout=timeout,
        follow_redirects=True,
    )
    if q_resp.status_code >= 400:
        return StageOutcome(
            stage="stackexchange_api",
            block_class="rate_limited" if q_resp.status_code == 429 else "error",
            status=q_resp.status_code,
            url=url,
            error=f"Stack Exchange API returned HTTP {q_resp.status_code}",
        )
    q_items = (q_resp.json() if q_resp.content else {}).get("items") or []
    if not q_items:
        return StageOutcome(
            stage="stackexchange_api",
            block_class="error",
            status=404,
            url=url,
            error="Stack Exchange question not found",
        )
    q = q_items[0]
    title = _clean_se_html(str(q.get("title") or f"Question {question_id}"))
    tags = [str(t) for t in (q.get("tags") or [])]
    lines = [f"# {title}"]
    meta = [f"Site: {site}", f"Score: {q.get('score', 0)}"]
    if tags:
        meta.append("Tags: " + ", ".join(tags))
    lines.append("\n" + " · ".join(meta))
    q_body = _clean_se_html(str(q.get("body") or ""))
    if q_body:
        lines.append("\n## Question\n\n" + q_body)

    try:
        a_resp = http.get(
            f"{STACKEXCHANGE_API_URL}/questions/{question_id}/answers",
            params={"site": site, "filter": "withbody", "order": "desc", "sort": "votes", "pagesize": 5},
            headers=head,
            timeout=timeout,
            follow_redirects=True,
        )
        if a_resp.status_code == 200:
            answers = (a_resp.json() if a_resp.content else {}).get("items") or []
            if answers:
                answers.sort(key=lambda a: (0 if a.get("is_accepted") else 1, -int(a.get("score") or 0)))
                lines.append("\n## Answers")
                for ans in answers:
                    badge = " (accepted)" if ans.get("is_accepted") else ""
                    author = ((ans.get("owner") or {}).get("display_name")) or "unknown"
                    a_body = _clean_se_html(str(ans.get("body") or ""))
                    if a_body:
                        lines.append(f"\n### Answer by {author} (score: {ans.get('score', 0)}){badge}\n\n{a_body}")
    except Exception:  # noqa: BLE001 - answers are best effort
        pass

    return StageOutcome(
        stage="stackexchange_api",
        block_class="ok",
        status=200,
        url=url,
        title=title,
        content=_truncate_text("\n".join(lines).strip()),
    )


def _fetch_pubchem_element(http: Any, url: str, identifier: str, timeout: float) -> StageOutcome:
    head = {"User-Agent": "Sluice/1.0", "Accept": "application/json"}
    resp = http.get(
        f"{PUBCHEM_API_URL}/pug/periodictable/JSON",
        headers=head,
        timeout=timeout,
        follow_redirects=True,
    )
    if resp.status_code >= 400:
        return StageOutcome(
            stage="pubchem_api",
            block_class="error",
            status=resp.status_code,
            url=url,
            error=f"PubChem API returned HTTP {resp.status_code}",
        )
    table = ((resp.json() if resp.content else {}).get("Table")) or {}
    cols = ((table.get("Columns") or {}).get("Column")) or []
    needle = identifier.strip().lower()
    matched: dict[str, str] | None = None
    for row in table.get("Row") or []:
        cells = row.get("Cell") or []
        entry = {str(k): str(v) for k, v in zip(cols, cells)}
        if needle in (
            entry.get("Symbol", "").lower(),
            entry.get("Name", "").lower(),
            entry.get("AtomicNumber", "").lower(),
        ):
            matched = entry
            break
    if not matched:
        return StageOutcome(
            stage="pubchem_api",
            block_class="error",
            status=404,
            url=url,
            error=f"PubChem element not found: {identifier}",
        )

    name = matched.get("Name") or identifier
    symbol = matched.get("Symbol") or ""
    z = matched.get("AtomicNumber") or ""
    lines = [f"# {name} ({symbol}) — Element {z}"]
    if matched.get("GroupBlock"):
        lines.append(f"\n{name} is a chemical element with symbol {symbol} and atomic number {z} ({matched['GroupBlock']}).")

    # Best-effort NIH PubChem PUG-View description.
    if z.isdigit():
        try:
            d_resp = http.get(
                f"{PUBCHEM_API_URL}/pug_view/data/element/{z}/JSON",
                params={"heading": "Description"},
                headers=head,
                timeout=timeout,
                follow_redirects=True,
            )
            if d_resp.status_code == 200 and d_resp.content:
                sections = ((d_resp.json().get("Record") or {}).get("Section")) or []
                for sec in sections:
                    for info in sec.get("Information") or []:
                        swm = ((info.get("Value") or {}).get("StringWithMarkup")) or []
                        for item in swm:
                            txt = str(item.get("String") or "").strip()
                            if txt:
                                lines.append("\n" + txt)
                                break
        except Exception:  # noqa: BLE001 - description is best effort
            pass

    lines.append("\n## Properties")
    for k in (
        "AtomicWeight",
        "StandardState",
        "ElectronConfiguration",
        "Electronegativity",
        "MeltingPoint",
        "BoilingPoint",
        "Density",
        "YearDiscovered",
    ):
        val = matched.get(k)
        if val:
            lines.append(f"- {k}: {val}")

    return StageOutcome(
        stage="pubchem_api",
        block_class="ok",
        status=200,
        url=url,
        title=f"{name} | {symbol} (Element) - PubChem",
        content="\n".join(lines).strip(),
    )


def _fetch_pubchem_compound(
    http: Any, url: str, by: str, identifier: str, timeout: float
) -> StageOutcome:
    head = {"User-Agent": "Sluice/1.0", "Accept": "application/json"}
    props = "Title,MolecularFormula,MolecularWeight,IUPACName"
    resp = http.get(
        f"{PUBCHEM_API_URL}/pug/compound/{by}/{quote(identifier, safe='')}/property/{props}/JSON",
        headers=head,
        timeout=timeout,
        follow_redirects=True,
    )
    if resp.status_code >= 400:
        return StageOutcome(
            stage="pubchem_api",
            block_class="error",
            status=resp.status_code,
            url=url,
            error=f"PubChem compound API returned HTTP {resp.status_code}",
        )
    items = (((resp.json() if resp.content else {}).get("PropertyTable")) or {}).get("Properties") or []
    if not items:
        return StageOutcome(
            stage="pubchem_api",
            block_class="error",
            status=404,
            url=url,
            error=f"PubChem compound not found: {identifier}",
        )
    p = items[0]
    title = str(p.get("Title") or identifier)
    lines = [f"# {title}"]
    for k in ("CID", "MolecularFormula", "MolecularWeight", "IUPACName"):
        if p.get(k) is not None:
            lines.append(f"- {k}: {p[k]}")
    return StageOutcome(
        stage="pubchem_api",
        block_class="ok",
        status=200,
        url=url,
        title=f"{title} - PubChem",
        content="\n".join(lines).strip(),
    )


def fetch_repo_url(
    url: str,
    *,
    client: Any = None,
    token: str = "",
    timeout: float = 15.0,
) -> StageOutcome | None:
    """Resolve supported public API URLs (GitHub, Stack Exchange, PubChem).

    Returns ``None`` if *url* has no sanctioned API fast-path, letting the normal
    HTTP/Chromium ladder handle it.
    """
    target = parse_github_url(url) or parse_stackexchange_url(url) or parse_pubchem_url(url)
    if target is None:
        return None

    started = time.monotonic()
    owns = client is None
    http = client or page_client(timeout)
    stage_name = "repo_api"
    try:
        kind = target["kind"]
        if kind == "stackexchange":
            stage_name = "stackexchange_api"
            outcome = _fetch_stackexchange(http, url, target["site"], target["question_id"], timeout)
        elif kind == "pubchem_element":
            stage_name = "pubchem_api"
            outcome = _fetch_pubchem_element(http, url, target["identifier"], timeout)
        elif kind == "pubchem_compound":
            stage_name = "pubchem_api"
            outcome = _fetch_pubchem_compound(http, url, target["by"], target["identifier"], timeout)
        elif kind == "repo":
            outcome = _fetch_repo(http, url, target["owner"], target["repo"], token, timeout)
        elif kind == "blob":
            outcome = _fetch_blob(
                http, url, target["owner"], target["repo"], target["ref"], target["path_segments"], token, timeout
            )
        elif kind == "tree":
            outcome = _fetch_tree(
                http, url, target["owner"], target["repo"], target["ref"], target["path_segments"], token, timeout
            )
        else:
            outcome = _fetch_issue(http, url, target["owner"], target["repo"], target["number"], token, timeout)
    except Exception as exc:  # noqa: BLE001 - never raise out of a fetch stage
        outcome = StageOutcome(
            stage=stage_name,
            block_class="error",
            url=url,
            error=f"{stage_name} request failed: {exc}",
        )
    finally:
        if owns:
            try:
                http.close()
            except Exception:  # noqa: BLE001
                pass
    outcome.elapsed_ms = round((time.monotonic() - started) * 1000, 1)
    return outcome
