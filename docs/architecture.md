# Architecture

Sluice is one Hermes plugin that serves both native web tools, `web_search` and
`web_extract`, through a single provider. It also owns the state that makes free-first
routing honest: health, latency, quota, circuit and cache. This page describes the module
layout, the two request paths, the Hermes seams the plugin hooks into, and the places a
contributor can extend it.

```
Hermes tool layer
  web_search(query, limit) ─┐
  web_extract(urls, ...)  ──┤
                            ▼
              SluiceWebSearchProvider
                            │
                    ┌───────┴────────┐
                    ▼                ▼
                 Router           Router.extract
              (search path)      (per-URL path)
                    │                │
        ┌───────────┴───┐            ▼
        ▼               ▼        Fetch Ladder
  tier candidates   cache     http → chromium → camofox
        │
        ▼
  sluice/backends/<vendor>.py   (12 adapters, one module each)
        │
        ▼
  sluice/store.py  (SQLite: cache, backend_state, usage, domain_memory, jobs)
```

## Module map

| File | Job |
|---|---|
| `__init__.py` | `register(ctx)`: provider, `hermes sluice-search` command tree, bundled skill. All imports are function-local so the validation probe can import the file without Hermes. |
| `sluice/provider.py` | The single `WebSearchProvider` named `sluice`. Capability flags, availability, lazy router and store construction, failure envelopes. |
| `sluice/config.py` | Runtime view of `plugin.yaml` `config_schema`: defaults, saved settings, credentials, tier normalization, plugin data directory. |
| `sluice/router.py` | Tier policy, candidate ordering, adaptive/ML decision routing, parallel fan-out, budgets, fallback, cache keys, winner metadata. |
| `sluice/ranking.py` | Query intent detection, adaptive provider scoring, System-1 ML decision models (provider routing, pointwise `decision` re-ranking, and direct-criteria `gemini_choice`), RRF fusion, and local/API/cross-encoder result re-rankers with timeout, fallback, and history demotion. |
| `sluice/repo_fetch.py` | Public GitHub REST API fast path for repository, file, directory, and issue/PR URLs. |
| `sluice/llamacpp_install.py` | Prebuilt `llama-server` binary downloader into Sluice's plugin data directory when Hermes/system `llama.cpp` is absent. |
| `sluice/backends/__init__.py` | `BackendSpec` registry, `Backend` base class, mode and tier resolution, `make_backend`, `specs`. |
| `sluice/backends/*.py` | One self-contained HTTP adapter per vendor (13 adapters, including `gemini.py`). No Hermes imports. |
| `sluice/ladder.py` | Nine-class block classifier, robots/domain guardrails, form masking & redaction, and the three-stage fetch ladder (with CDP/lent-tab support). |
| `sluice/store.py` | SQLite store: `backend_state`, `usage`, `cache`, `domain_memory`, `jobs`, `lent_tabs`, `handoffs`, plus internal `meta`. WAL, one connection, re-entrant lock, no ORM. |
| `sluice/manage.py` | Detection, install jobs, and detached process-group management for Playwright, Camofox, CDP browsers, and `llama.cpp`; `hermes config set` route; outer cache clearing. |
| `sluice/cli.py` | The `hermes sluice-search` subcommands (`doctor`, `status`, `setup`, `use`, `test`, `cache`, `install`, `handoffs`, `llamacpp`) and the standalone `sluice` console script. |
| `sluice/api.py` | Dashboard behaviour with no web framework in it: status, probe, test, install, jobs, cache, settings, keys, CDP tabs/lend, handoffs, `llamacpp`, setup. |
| `dashboard/plugin_api.py` | FastAPI wrapper mounted at `/api/plugins/sluice-search/`. Thin handlers around `sluice.api`, each wrapped in `_safe`. |
| `dashboard/manifest.json` | Declares `entry: dist/index.js` and `api: plugin_api.py`; `tab.hidden: true` because the pane is the UI. |
| `dashboard/dist/index.js` | Dashboard loader hook (`registry.register('sluice-search', ...)`); no tab. |
| `desktop/plugin.js` | Desktop page (`SIDEBAR_NAV_AREA` + `ROUTES_AREA` `/sluice`), settings page, three palette commands. Plain ESM, imports only the SDK and React. |
| `skills/sluice-search/SKILL.md` | When the ladder climbs, what the nine classes mean, how to read `doctor`. Registered through `ctx.register_skill`. |
| `demo/fixture_server.py` | Deterministic HTTP targets for the demo and the ladder tests. |
| `docker/searxng/` | Reference SearXNG with `search.formats: [html, json]`, bound to localhost. |

## The two tool contracts

Search returns an envelope, never an exception. The envelope shape:

```json
{"success": true, "data": {"web": [
  {"url": "...", "title": "...", "description": "...", "position": 1,
   "backend": "exa", "tier": "keyless", "cached": false,
   "fallback_used": false, "elapsed_ms": 886.2}
]}}
```

Failure is `{"success": false, "error": "..."}` where the error lists every backend's
reason. An empty query is rejected before routing.

Extract returns one item per URL, and one bad URL never fails the batch. This is a real item
for the `/js` fixture page, which the ladder had to read through Chromium:

```json
{
  "url": "http://127.0.0.1:44431/js",
  "title": "Sluice fixture: JS shell",
  "content": "[sluice: stage=chromium status=ok]\n\nLoaded by script\nThis sentence only exists after JavaScript runs.",
  "raw_content": "Loaded by script\nThis sentence only exists after JavaScript runs.",
  "block_class": "ok",
  "stage": "chromium",
  "stages": [
    {"stage": "http", "block_class": "js_required", "status": 200, "ms": 43.2,
     "skipped": false, "reason": "", "signals": []},
    {"stage": "chromium", "block_class": "ok", "status": 200, "ms": 2800.9,
     "skipped": false, "reason": "", "signals": []}
  ],
  "blocked_by_policy": false,
  "status": 200,
  "backend": "ladder", "tier": "local", "cached": false,
  "fallback_used": false, "elapsed_ms": 3434.5
}
```

The provider boundary is total: no exception crosses `provider.search` or
`provider.extract`, which is what lets cron, gateway and subagent sessions use the native
tools safely.

## Routing feedback and optional page checks

`quality.py` adjusts the existing score within each tier. Keenable gets a first-pass preference,
Brave gets its largest lift on general and news requests, Parallel on documentation, code and
research. DeepSeek gets a penalty for general and research requests. These are initial biases;
they fade as page observations accumulate. A slot's intent-specific search signal measures
result fill and descriptive text, with failed calls scored zero. Its separate read signal uses
actual extractions of attributed URLs. Neither signal verifies factual correctness. Sparse
observations have less influence. Known paid call prices incur a capped penalty. When a decision
provider is active its vote carries 10% in this mode, 60% with `quality_routing` off.
Custom order takes precedence over provider decisions. No tier or circuit is bypassed.

`extraction_probe` is opt-in. After a successful Gemini ranking, the first two candidates can
receive `readability_probe` metadata. A blocked or unreadable leader only swaps with a readable
runner-up. Timeouts, redirects, unsupported types and oversize responses are inconclusive.
The check uses no browser, ignores page instructions, respects robots and response policy,
and does not enqueue handoffs. The original rank score is preserved; `position` is final.

## Search path, ingestion to result

1. Hermes calls `web_search`, which calls `SluiceWebSearchProvider.search`. The provider
   lazily builds one `Router`, and with it one `Store`, per provider instance.
2. `Router.search` coerces the limit, classifies the query as `news`, `docs` or `general`,
   picks the cache namespace and TTL from that class, and builds the cache key from the
   normalized query, limit, freshness and class.
3. Cache lookup. A hit is re-stamped `cached=true`, `elapsed_ms=0`, and is only returned if
   the backend that produced it is still routable; a cached answer from a backend whose key
   was removed or whose circuit is open is treated as a miss.
4. `Router.candidates` builds the candidate list: drop backends without the requested
   capability, without a usable access mode, outside `tier_order`, or with an open circuit
   or exhausted quota. Sort in auto mode by tier index, then adaptive score (or query-class preference), then latency EMA,
   then id. The search loop asks for the unfiltered list (`respect_store=False`) so a
   backend the breaker holds back is still counted and reported rather than silently
   disappearing from the ladder.
5. Sequential attempts. Before each one: re-check the circuit, compute the remaining total
   budget, then set the attempt window to
   `max(per_backend_budget_ms, spec.budget_ms)`, clamped to what remains.
   `per_backend_budget_ms` defaults to 2500 ms; a backend that declares no `budget_ms` gets
   that default. A backend with a slower transport may declare a wider window of its own:
   `ddgs` declares 8000 ms because it is a local multi-engine scrape rather than an API
   call, and a live call regularly exceeds the 2500 ms default.
   The `total_budget_ms` default of 8000 ms is shared by the whole ladder, not granted to
   each attempt. While another candidate is still behind this one, one default window is
   reserved out of what is left, so a widened attempt is capped at `total - per_backend`
   and cannot starve the rest of the ladder. With the defaults `ddgs` gets 5500 ms and the
   next candidate keeps its full 2500 ms; raising `total_budget_ms` is how `ddgs` gets its
   whole declared 8000 ms. The resulting timeout is handed to the adapter, so the budget is
   enforced, not measured after the fact.
6. On the first success: stamp every row with `backend`, `tier`, `cached`,
   `fallback_used` and `elapsed_ms`, record health and latency, cache the rows without the
   per-request metadata, and return. `fallback_used` is true when an earlier candidate
   failed or was held back by an open circuit or an exhausted quota window, and the router
   logs one warning naming the winner and the reasons it had to fall back.
7. On failure: record it, including quota classification, and continue. When the list is
   exhausted, append `skip_reasons()` and return one error that names each backend and its
   reason.

Cache writes go through `Store.cache_put`, which also runs eviction. Cache reads update
`last_hit_at` and `hits`, which is what the LRU phase sorts on.

## Ranking and re-ranking

Provider selection and document re-ranking are separate steps, and the configured
decision model touches only the ones each mode says it touches:

1. **Candidates and routing.** `Router.candidates` orders providers by tier and adaptive
   score. `Router.search` then calls `_apply_decision_model` to refine the order within a
   tier when a decision provider is configured. Document ranking happens after retrieval.
2. **Collection and fusion.** `search_fanout` (shipped default `1`) tries candidates
   sequentially; at `2` or `3` it queries that many concurrently and merges the successful
   batches with Reciprocal Rank Fusion (`fuse_results` in `sluice/ranking.py`), producing
   the fusion order. At fan-out `1` there is a single provider's order and nothing fused.
3. **Re-ranking.** The collected rows go through the configured `reranker_mode` (shipped
   default `local`):

   | Mode | Mechanism | Depends on routing / decision config? |
   |---|---|---|
   | `local` | Explicit lexical (BM25-style) scoring. Stays lexical even when decision routing is on; enabling `decision_model_provider` no longer turns `local` into a decision re-ranker. | No |
   | `decision` | Pointwise `noul`: one relevance judgment per document from the configured `decision_model_provider`, rows ordered by those judgments. | Yes — needs a configured decision provider |
   | `gemini_choice` | Gemini Decisions called directly with per-document criteria (URL, title, snippet). Default model `gemini-decision-2`; `decision_model` overrides it only when `decision_model_provider` is `gemini`. | No — independent of routing and of `decision_model_provider` being set |
   | `gemini` | Authority-aware generation prompt asking for a ranking. | No (needs `GEMINI_API_KEY`) |
   | `llamacpp` | Local cross-encoder GGUF (`llama-server --reranking`; Qwen by default). Optional. | No |
   | `cohere` / `jina` / `ollama` | That provider's re-ranker. | No |
   | `off` | Raw order: provider order, or RRF fusion order after fan-out. | No re-ranking attempted |

4. **Fusion-aware blending (Gemini choice only).** `reranker_rrf_weight` (default `25`,
   `0..100`) blends the RRF fusion order into a successful `gemini_choice` ranking. It is
   consulted only by `gemini_choice`, and only when fusion actually produced an order: at
   `search_fanout: 1` (or with a single successful batch) there is no fusion, so there is
   no blend and the weight has no effect. For weight fraction `w`, the score before history is
   `(1 - w) * probability / max_probability + w * rrf_score / max_rrf_score`.
   The router applies the requested result limit after scoring the full returned pool.
5. **History demotion.** With `reranker_history` on (default `true`), a successful
   `gemini_choice` or `gemini` re-rank demotes domains already known to be inaccessible.
   Unresolved challenges, JavaScript requirements and rate limits reduce the score by 25%;
   policy, access, authentication and payment blocks reduce it by 40%. A working extraction
   stage or expired record removes the penalty. Other modes and fallbacks skip this step.
   A cache hit rechecks blocks, keeps per-row provenance and reports zero ranking time.
   A failed model ranking is never cached as a successful one.

**Failure behavior.** A model re-ranking attempt is bounded by `reranker_timeout_ms`
(default `1500`, range `100..10000`). If the requested mode cannot be applied — missing
credential, `decision` with the provider `off`, an unreachable loopback server, an
HTTP/transport error, an unusable response, or the timeout expiring — the search still
succeeds and the rows keep an order chosen by `reranker_fallback`: `rrf` (default)
preserves the pre-rerank order (fusion order when fan-out fused, otherwise provider
order); `local` applies the explicit lexical re-ranker instead.

**Metadata.** Each row reports the ranking outcome separately from the search-backend
outcome: `reranker_requested` (configured mode), `reranker` (effective mode that produced
the order), `reranker_fallback_reason` (present only on a re-ranker fallback), and
`reranker_elapsed_ms` (time in the re-ranking step). `fallback_used` is unrelated: it
means an earlier *search backend* candidate failed or was held back, not that the
re-ranker fell back.

**Migration note.** Installs that relied on `reranker_mode: local` together with a
configured `decision_model_provider` to get decision-model document ranking now get the
lexical re-ranker under `local`; set `reranker_mode: decision` to keep decision-model
ranking explicitly. The shipped defaults (`local`, fan-out `1`) need no change. For
research with a Gemini key, fan-out `3` plus `gemini_choice` is the recommended preset —
a configuration recommendation, with no claim about accuracy, latency, or cost. Qwen via
`llamacpp` remains optional and is used only in that mode.

## Extract path, ingestion to result

Extraction is local only. The router never calls a vendor extract endpoint; those adapters
exist for `hermes sluice-search test --backend <id>` and for probes.

1. `Router.extract` loops the URLs and calls `_extract_one` per URL.
2. Cache lookup in `extract` and `extract:negative`, keyed by URL and format. A negative hit
   returns the cached failure.
3. `sluice.ladder.fetch`: reject non-HTTP schemes, then check policy. Robots is fetched once
   per origin and cached 24 h; a disallow returns `blocked_by_policy` with the rule quoted,
   and no page request is made.
4. The start rung comes from `domain_memory`: the stage that worked last time, or Chromium
   when the domain previously challenged.
5. Stage 1, `http`: `httpx` with `User-Agent: Sluice/1.0`, no browser-only headers,
   trafilatura for text, a clean-text fallback when trafilatura refuses. A 429 honours
   `Retry-After` and retries once if the wait is at most 5 s; a 5xx retries once.
6. Stage 2, `chromium`: the full Chromium build through Playwright, launched
   `headless=False` with `--headless=new` so it is the real browser and not the headless
   shell, `--disable-blink-features=AutomationControlled`, host locale and timezone, cookies
   carried from stage 1, 15 s cap. Playwright's managed build is used when present; when it
   is absent, a Chromium/Chrome already on `PATH` is passed as `executable_path`. The locale
   is normalized before it reaches `new_context`: `C`, `POSIX`, `C.UTF-8`, an empty or a
   malformed tag becomes `en-US`, and `ll_CC.encoding@modifier` becomes `ll-CC`, because
   Chromium rejects a POSIX pseudo-locale at `new_page()` with
   `Emulation.setLocaleOverride: Invalid locale name`.
7. Stage 3, `camofox`: only when `GET /health` reports `ok`, opens a tab, reads the snapshot
   text, closes the tab.
8. After every response with headers, `X-Robots-Tag` and `Content-Signal` are checked. A
   refusal stops the ladder as `policy_blocked` even if the body was readable.
9. Stop rules: `forbidden`, `auth_required`, `payment_required`, `policy_blocked` and
   `error` stop; `rate_limited` stops after its single retry; `challenge` and `js_required`
   climb. A CAPTCHA is never solved and the identity is never changed.
10. The item is assembled by `_item` with one provenance line at the top of `content`,
    `[sluice: stage=<stage> status=<class>]`, because Hermes trims extract items down to
    `url`, `title`, `content`, `error` and `blocked_by_policy`
    (`tools/web_tools_truncate._trim_results`). Domain memory and the positive or negative
    cache row are written, then the router stamps `backend=ladder`, `tier=local` and
    `elapsed_ms`.

## The nine block classes

`BLOCK_CLASSES` in `sluice/ladder.py`, classified by `classify()` from status, vendor
headers, cookies, body markers and body size. Vendor markers are checked before status
codes because status alone lies: Cloudflare challenges arrive as 2xx or 403, Imperva answers
200 with an 83-byte body, AWS WAF uses 202/405, Kasada 429 and Fastly 406.

| Class | Meaning | Ladder |
|---|---|---|
| `ok` | readable page | stops, returns content |
| `js_required` | shell page, content injected by script | climbs |
| `rate_limited` | 429, or 503 with `Retry-After` | one `Retry-After` retry in stage 1, then stops |
| `challenge` | Cloudflare, Akamai, DataDome, Imperva, Kasada, Fastly, AWS WAF or HUMAN marker | climbs |
| `forbidden` | plain 403 with no challenge marker | stops |
| `auth_required` | 401 | stops |
| `payment_required` | 402, or a `crawler-price` header | stops |
| `policy_blocked` | robots.txt, `X-Robots-Tag` or `Content-Signal` refuses | stops, rule quoted, `blocked_by_policy: true` |
| `error` | transport, parse or 5xx failure | stops |

A domain that challenged is remembered for 24 h, so the next fetch on that origin starts at
Chromium instead of repeating the HTTP rung.

## State

`sluice/store.py` owns one SQLite file, `sluice.db`, in the plugin data directory
(`ctx.plugin_data_dir()`, normally `~/.hermes/plugin-data/sluice-search/sluice.db`).

| Table | Holds | Written by |
|---|---|---|
| `cache` | namespaced JSON values with `expires_at`, `last_hit_at`, `hits` | `cache_put`, read and touched by `cache_get` |
| `backend_state` | per-backend plan, circuit and quota windows, consecutive failures, latency EMA and the last 20 samples, last error and last success | `record_success`, `record_failure`, `set_plan` |
| `usage` | one row per call: backend, kind, ok, latency, cost, timestamp | `_record_usage` |
| `domain_memory` | domain, block class, stage that worked, signals, expiry | `domain_memory_put` |
| `jobs` | install jobs: kind, target, status, command, output, error, timestamps | `create_job`, `update_job` |
| `meta` | maintenance bookkeeping, currently the last VACUUM time | `_set_meta` |

Connections are opened with `check_same_thread=False`, WAL journalling and a 15 s busy
timeout; every public method takes a re-entrant lock. A job left `queued` or `running` by a
dead process is marked failed on the next open (`recover_stale_jobs`).

### Cache eviction and circuit policy

**Cache eviction.** Trigger at `cache_max_mb` (default 200 MB), delete expired cache and
domain-memory rows first, then delete least-recently-hit cache rows until the live payload
falls to `cache_low_water_mb` (default 150 MB), then checkpoint the WAL (`maybe_evict`).
`VACUUM`, the only operation that returns pages to the filesystem, runs at most once per
`vacuum_interval_seconds` (default 604800) and only when the file is still over the cap.

**Circuit.** `circuit_open_seconds` (900) after `circuit_failures` (3) consecutive
failures, and `circuit_quota_seconds` (3600) after one quota or credit error, with no
exponential backoff. A success resets both.

## Where Hermes hooks in

| Seam | Used at | What it does |
|---|---|---|
| `__init__.py:register` | plugin entry point | Registers the provider, the CLI command tree and the bundled skill. Raises a named `RuntimeError` on a Hermes without `ctx.register_web_search_provider`. |
| `SluiceWebSearchProvider` | `sluice/provider.py` | The `WebSearchProvider` subclass. `supports_search` and `supports_extract` both true; `is_available` true with any key or a SearXNG URL; `is_keyless_available` true while the keyless tier is enabled; `get_setup_schema` advertises no env prompt because keys live in Settings. |
| `ctx.get_config` | `sluice/config.py:load_settings` | Reads each setting with its manifest default as the fallback, so an unset key keeps the default instead of becoming `None`. |
| `agent.web_search_provider.get_provider_env` | `sluice/config.py`, `sluice/provider.py` | Config-aware, profile-scope-aware credential lookup. Wrapped so an unscoped secret or a broken config read is treated as absent instead of raising. |
| `tools/web_tools_truncate._trim_results` | worked around in `sluice/ladder.py` | The wrapper strips every extract key except `url`, `title`, `content`, `error`, `blocked_by_policy`. Sluice puts the block class and final stage in one header line at the top of `content`; the full chain stays in `stages` for the pane and the API. Search rows are not trimmed, so `backend` and `tier` survive as extra row keys. |
| `tools/web_result_cache` | `sluice/manage.py`, `sluice/cli.py` | Hermes' outer cache (20 minutes by default). `setup --apply` turns it off so one tier-aware cache governs; `cache clear` clears `cache/web` as well as the SQLite cache. |
| `dashboard/manifest.json` | whole file | Declares `api: plugin_api.py` (Hermes rejects an API path outside `dashboard/`) and `entry: dist/index.js` for the loader. `tab.hidden: true`: the pane is the UI. |
| `dashboard/plugin_api.py` | `/api/plugins/sluice-search/` | Routes: `GET /status`, `POST /probe`, `POST /test`, `POST /install`, `GET /jobs/{id}`, `POST /cache/clear`, `GET/POST /settings`, `POST /setup`, `POST /keys`. Every handler is wrapped in `_safe`, so a failure is a JSON body, not a 500. |
| `desktop/plugin.js` | default export `{id, name, register(ctx)}` | `SIDEBAR_NAV_AREA` + `ROUTES_AREA` (`/sluice`) for the control page; `ctx.registerSettingsPage` for the settings page; three commands under `PALETTE_AREA`. Polls `/status` every 5 s while visible (`POLL_MS`) and holds no secret, no `eval`, no DOM markup queries. |
| `ctx.register_cli_command` | `__init__.py` | Registers `sluice` with `setup_fn`/`handler_fn`, which is how `hermes sluice-search <command>` reaches `sluice/cli.py`. |
| `ctx.register_skill` | `__init__.py` | Registers `skills/sluice/SKILL.md` when the host supports it. Optional: a missing skill file must not stop the provider from loading. |

## Extension points

### Add a backend adapter

1. Create `sluice/backends/<id>.py` with a module-level `SPEC = BackendSpec(...)` and a
   `<Stem>Backend(Backend)` class (`sluice/backends/__init__.py`). Set `capabilities` to
   `("search",)`, `("extract",)` or both, and return the shared `success()`/`failure()`
   envelopes from `sluice/backends/_http.py`. Do not raise across the adapter boundary.
2. Add the module name to `BACKEND_MODULES` (`sluice/backends/__init__.py`) and add the id
   to `_class_stem`, which maps id to class name.
3. If the vendor takes a key, declare it as a `type: secret` field with `env:` in
   `plugin.yaml`, add the env name to `sluice/config.py:SECRET_ENVS` and to
   `sluice/provider.py:SECRET_ENVS`.
4. If it has a published free allowance, add it to `FREE_PLAN_VENDORS`
   (`sluice/config.py`) so `plan_<id>` defaults to `free`.
5. Tests that move with the change: `tests/test_scaffold.py` asserts twelve vendors and the
   tier counts (local 1, keyless 6, free 4, paid 10), `tests/test_scaffold.py` also asserts
   exactly ten `type: secret` fields, `tests/test_config.py` asserts manifest defaults match
   `DEFAULTS`, and adapter behaviour belongs in `tests/test_backends.py`.

`hermes sluice-search doctor`, the pane and `/status` all read `specs()`, so a registered adapter
appears in every surface without further wiring.

### Extend the ladder

- Add or reorder rungs in `STAGES` (`sluice/ladder.py`) and implement the stage function
  with the `StageOutcome` shape.
- Adjust which classes stop or climb in `STOP_CLASSES` and `CLIMB_CLASSES`.
- Add classifier signals in `_has_challenge_marker` and fixtures under
  `tests/fixtures/blocks/`; `tests/test_ladder.py` covers every class and stop rule.

### Extend the API or the CLI

- API: add a payload function to `sluice/api.py` that never raises and never returns a
  secret, then a route in `dashboard/plugin_api.py` wrapped in `_safe`. The pane reaches it
  with `ctx.rest('/path')`.
- CLI: add a subparser in `sluice/cli.py:_add_subcommands` and its handler in `_HANDLERS`,
  then extend the parametrized command list in `tests/test_scaffold.py`.
- Settings: add the key to `plugin.yaml config_schema` and to `config.DEFAULTS`
  (`tests/test_config.py` fails if they drift), and add it to `sluice/api.py:EDITABLE_KEYS`
  only if the pane may write it.

## Scope for 1.0

Not in this release:

- Racing fan-out beyond the configured `search_fanout` (max `3`, shipped default `1`) with
  its RRF fusion. Routing is sequential unless fan-out is raised.
- Per-domain routing rules set by the user. `domain_memory` is automatic, not configurable.
- TLS impersonation profiles. The HTTP rung identifies itself honestly as `Sluice/1.0`.
- Answer synthesis and deep research mode.
- A web dashboard that is not the Desktop pane. `dashboard/dist/index.js` registers no tab.
- The `openai-native` backend. It is a chat-completions feature, not a search endpoint.
- A custom CDP browser provider. Camoufox speaks Juggler, not CDP, so Sluice integrates the
  Camofox REST server instead.
- Automatic SearXNG deployment. `docker/searxng/` is a reference compose file; nothing
  starts it for you.
- CAPTCHA solving, paywall or login circumvention.
- Per-call backend pinning in `web_search(query, limit)` or `web_extract(urls, char_limit)`.
  The native signatures have no slot for it; pinning is `hermes sluice-search test --backend <id>`.

## Directory-plugin namespace

Hermes imports this repository as `hermes_plugins.sluice`, and that package name exists only
in the parent process. The `ddgs` rung therefore runs its query in a `subprocess` `-c` script
(JSON request on stdin, one JSON object on stdout) with the repository root first on
`PYTHONPATH`; a `multiprocessing` spawn would fail in the child trying to import
`hermes_plugins`.

`SEARXNG_URL` is read as a fallback for the `searxng_url` setting; an explicit plugin setting
wins. Either value is validated once in `sluice/config.py` (absolute http/https URL with a
host, trailing slashes removed, path prefix kept) and a rejected address is dropped with its
reason kept beside it, so no surface reports "not set" for an address the user did set.

Settings writes go through `ctx.set_config()` (`sluice/hostctx.py`, `sluice/api.py`), the
documented plugin API, so the module imports no private Hermes core path, which is what
`hermes plugins validate` reports as clean.
