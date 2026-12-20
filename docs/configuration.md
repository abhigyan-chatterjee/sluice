# Configuration

Sluice reads its configuration from one place: the plugin settings Hermes stores under
`plugins.entries.sluice-search.settings`, plus the credential environment variables those settings
name. This page lists every key, its type, its default and what it changes.
`tests/test_config.py` asserts that every non-secret key in `plugin.yaml` has a matching
entry in `sluice/config.py:DEFAULTS` with the same default, so the manifest and the runtime
cannot drift.

## Where settings live and how they resolve

`load_settings()` builds the effective settings in this order:

1. `DEFAULTS` from `sluice/config.py`.
2. Overrides. With a plugin context, one `ctx.get_config(key, default)` call per key.
   Without a context (the `sluice` console script, the dashboard API, tests), the saved
   values under `plugins.entries.sluice-search.settings`.
3. Credentials: the ten `*_API_KEY` names through `get_provider_env()`, or `os.environ`
   when Hermes is not importable.
4. `camofox_url` falls back to `CAMOFOX_URL`, then to `http://localhost:9377`.
5. `searxng_url` falls back to `SEARXNG_URL`. The result is validated once; a rejected
   address is dropped with its reason kept beside it as `searxng_url_error`.
6. `tier_order` is normalized and `keyless_enabled` is coerced to a boolean.

Two coercions are worth knowing because they make a malformed value harmless instead of
fatal:

- `tier_order` keeps only the four known tiers, in the order you wrote them, then appends
  whatever is missing. `paid,free` becomes `paid,free,local,keyless`. An unknown word is
  dropped, never an error.
- `keyless_enabled` accepts a boolean or the strings `1/true/yes/on` and `0/false/no/off`,
  and anything else falls back to the default `true`.

```sh
.venv/bin/python -c "from sluice.config import tier_order; print(tier_order({'tier_order': 'paid,free'}))"
# observed: ['paid', 'free', 'local', 'keyless']
```

## Routing settings

| Key | Type | Default | Effect |
|---|---|---|---|
| `tier_order` | str | `local,keyless,free,paid` | Tier order, cheapest first. Subset of `local`,`keyless`,`free`,`paid`; missing tiers are appended automatically. Read by `config.tier_order()` and used as the first sort key in `Router.candidates()`. |
| `keyless_enabled` | bool | `true` | Allow anonymous public tiers: `ddgs`, and the keyless paths of Exa, Parallel, Firecrawl, Tavily and Keenable. With it off, a backend with no key is `unavailable` and the provider reports `is_keyless_available() == False`. |
| `per_backend_budget_ms` | int | `4500` | Default per-attempt window for one backend in one search. A backend that declares `budget_ms` gets the wider of the two. The window is passed to the adapter as its request timeout, so it bounds the call instead of being measured afterwards. It also caps the `ddgs` child-process wall clock, and it is the floor reserved for the candidates behind a widened attempt. |
| `total_budget_ms` | int | `15000` | Wall-clock budget for one whole search, shared by every attempt. Checked before each candidate. While a candidate is still behind the current one, one `per_backend_budget_ms` window is reserved out of what remains, so one slow backend cannot consume the whole ladder; the last attempt is capped by whatever remains. When it runs out the error names the backend that was skipped. |
| `routing_mode` | str | `auto` | `auto` sorts by tier order, adaptive/ML decision score, and latency; `custom` follows `routing_order`. |
| `routing_order` | str | `""` | Comma-separated provider or slot IDs (e.g. `exa:keyless,gemini:keyed`) used when `routing_mode` is `custom`. |
| `disabled_providers` | str | `""` | Comma-separated provider or slot IDs excluded from search routing. |
| `exa_search_type` | str | `auto` | Exa keyed search mode: `auto`, `fast`, `instant`, `neural`, `keyword`, or `deep`. |
| `parallel_mode` | str | `fast` | Parallel keyed search mode: `fast`, `one-shot`, or `agentic`. |
| `tavily_search_depth` | str | `basic` | Tavily search depth: `ultra-fast`, `fast`, `basic`, or `advanced`. |
| `perplexity_context_size` | str | `low` | Perplexity search context size: `low`, `medium`, or `high`. |
| `gemini_model` | str | `gemini-3.5-flash-lite` | Gemini model used for Google Search grounding. |

The global default is a 4500 ms window per attempt and a 15000 ms budget per search. A
backend may declare a wider window of its own, and `ddgs` does: it runs a local multi-engine
scrape rather than an API call, and a live call regularly exceeds the 4500 ms default. A
declared window only widens that one attempt, and the router keeps a default window in
reserve for whatever is behind it.

## Ranking, ML decision models, and re-ranker settings

The shipped defaults are unchanged: `reranker_mode` is `local` and `search_fanout` is `1`.
For research queries with a Gemini key, the recommended preset is `search_fanout: 3` with
`reranker_mode: gemini_choice`. That is a configuration recommendation only; it makes no
claim about accuracy, latency, or cost, which depend on the backends and models in use.

| Key | Type | Default | Effect |
|---|---|---|---|
| `quality_routing` | bool | `true` | In adaptive auto routing, adjust within tiers using per-slot intent history, observed page readability, small cost penalties and provider priors. Disable for the previous adaptive formula. |
| `extraction_probe` | bool | `false` | After successful `gemini_choice` or `gemini` ranking, check up to two public links by HTTP, including robots checks. Contacts result sites during search. No browser or vendor extraction. Adds up to 1.5 s of waiting within the remaining budget. |
| `adaptive_routing` | bool | `true` | Score providers within each tier by query intent, rolling reliability, latency EMA, and result quality. This orders *providers*; it is not the result re-ranker. |
| `search_fanout` | int | `1` | Top providers to query (`1` = sequential free-first, `2` or `3` = parallel with RRF fusion of the successful batches). Fan-out creates the fusion order that `reranker_fallback: rrf` preserves and that `reranker_rrf_weight` can blend into `gemini_choice`; at `1` there is a single provider order and no fusion to preserve or blend. |
| `decision_model_provider` | str | `off` | Optional System-1 ML decision model for provider routing and for `reranker_mode: decision`: `off`, `gemini` (`gemini-decision-2`), `openrouter` (`typesafe/jev-latest`, 20+ models via one key), `fastino` (`fastino/GLiDE`), `nace` (`drex-max-v2`), `subq` (`subq-snap-1.3`), `liquid` (`d1.3-ultra`), `perplexity` (`pplx-decider-latest`), `nvidia` (`nvidia/nemotron-3.5-decision-8b`), `typesafe` (`jev-latest`), `openai` (`gpt-6-luna`), loopback `llamacpp` (`/v1/systemone`), or `custom` (`decision_model_base_url`). `gemini_choice` does not require this to be set. |
| `decision_model` | str | `""` | Optional model override for the configured decision provider. For `reranker_mode: gemini_choice` it is used **only** when `decision_model_provider` is `gemini`; otherwise `gemini_choice` uses its default `gemini-decision-2`. |
| `decision_model_base_url` | str | `""` | Full endpoint URL (ending in `/systemone` or `/decisions`) or base URL used when `decision_model_provider` is `custom` (e.g. Salesforce Koa, Bison, Baseten, Cloudflare Workers AI, Foundry, LiteLLM, Router, TrueFoundry, Ollama, or self-hosted servers). Optional credential: `CUSTOM_DECISION_API_KEY`. |
| `decision_model_format` | str | `auto` | Wire dialect for `custom` decision endpoints: `auto` (detects `/decisions` vs `/systemone` from the URL), `systemone` (`state` + `questions` map), or `openai` (`input` + `questions` list). |
| `decision_local_url` | str | `http://127.0.0.1:9931` | Loopback URL for a local `llama.cpp` or Transformers `/v1/systemone` decision server. |
| `reranker_mode` | str | `local` | Result ranking engine. `local` = explicit lexical re-ranking, even when decision routing is enabled; `decision` = pointwise `noul` scoring by the configured decision provider; `gemini_choice` = Gemini Decisions direct document criteria (URL, title, snippet), independent of routing; `gemini` = authority-aware generation prompt; `llamacpp` = local cross-encoder GGUF (Qwen, optional); `cohere`, `jina`, or `ollama` = those model re-rankers; `off` = raw order (provider or fused order, unchanged). |
| `reranker_timeout_ms` | int | `1500` | Time bound, in milliseconds, for a model re-ranking attempt. Valid range `100..10000`; values outside it are clamped, and an unparsable value keeps the default. |
| `reranker_fallback` | str | `rrf` | What happens when the requested re-ranker cannot be applied: `rrf` preserves the existing order (the RRF fusion order when fan-out fused several providers, otherwise the provider's order); `local` applies the local lexical re-ranker instead. An unrecognized value falls back to `rrf`. |
| `reranker_rrf_weight` | int | `25` | Blend weight (`0..100`, clamped to that range) toward the RRF fusion order, used only by `gemini_choice` and only when fusion produced an RRF order to blend with. With no fusion (`search_fanout: 1`, or a single successful batch) there is nothing to blend, so the weight has no effect. Ignored by every other mode. |
| `reranker_history` | bool | `true` | When on, a *successful* `gemini_choice` or `gemini` re-rank demotes domains already known to be inaccessible. It does not change `local`, `decision`, `off`, or a fallen-back result. |
| `reranker_model` | str | `""` | Optional model override for the `gemini`, `cohere`, `jina`, or `ollama` re-rankers. It does not select the `gemini_choice` model; that is `gemini-decision-2` unless `decision_model` applies under the rule above. |
| `reranker_ollama_url` | str | `http://127.0.0.1:11434` | Loopback Ollama base URL when `reranker_mode` is `ollama`. |
| `reranker_llamacpp_url` | str | `http://127.0.0.1:9932` | Loopback URL for `llama-server --reranking` (`/v1/rerank`). |
| `reranker_llamacpp_model` | str | `ggml-org/Qwen3-Reranker-0.6B-Q8_0-GGUF` | Hugging Face GGUF repo for local cross-encoder re-ranking. Qwen remains optional: it is used only when `reranker_mode` is `llamacpp`. |

### Ranking modes

| `reranker_mode` | What orders the rows |
|---|---|
| `local` (default) | Explicit lexical (BM25-style) scoring of the candidate rows. It stays lexical even when `decision_model_provider` is set: decision routing may still order providers, but it no longer turns `local` into a decision re-ranker. |
| `decision` | Pointwise `noul` questions to the configured `decision_model_provider` (`gemini`, `openai`, `typesafe`, or loopback `llamacpp`): one relevance judgment per document, then rows are ordered by those judgments. With the provider `off` there is nothing to call, so the fallback below applies. |
| `gemini_choice` | Gemini Decisions, called directly with per-document criteria built from each row's URL, title, and snippet. Independent of routing: it does not need `decision_model_provider` set, and provider routing (adaptive or decision) does not change how documents are presented. Default model `gemini-decision-2`; `decision_model` overrides it only when `decision_model_provider` is `gemini`. Needs `GEMINI_API_KEY`. When RRF fusion ran, `reranker_rrf_weight` blends the fusion order into this ranking. |
| `gemini` | A Gemini generation prompt that asks for a ranking, written to be authority-aware. Distinct from `gemini_choice`: this is the generation API, not the Decisions API. Needs `GEMINI_API_KEY`; `reranker_model` (or `gemini_model`) selects the generation model as before. |
| `llamacpp` | Local cross-encoder GGUF served by `llama-server --reranking` (default Qwen3-Reranker). Optional and local; no key is involved. |
| `cohere` / `jina` / `ollama` | That provider's re-ranker, using `reranker_model` where applicable. |
| `off` | Raw order: the provider's order at fan-out `1`, or the RRF fusion order after fan-out. No re-ranking is attempted. |

### Migration from the previous `local` behavior

No migration is needed to keep the shipped defaults: `reranker_mode: local` with
`search_fanout: 1` behaves as a self-contained lexical/local setup with no model call for
re-ranking. Two deliberate behavior changes matter if you configured more than the defaults:

- **`local` no longer borrows the decision model.** Previously, `reranker_mode: local`
  combined with a configured `decision_model_provider` used that decision model to re-rank
  results. Now `local` is always the explicit lexical re-ranker, even with decision
  routing on. To keep the old behavior — decision-model re-ranking of documents — set
  `reranker_mode: decision` explicitly.
- **`gemini` and the new `gemini_choice` are different modes.** `gemini` keeps the
  authority-aware generation prompt. `gemini_choice` is the Decisions-based mode described
  above; switching to it does not require changing `decision_model_provider`, and setting
  `decision_model_provider: gemini` only affects its model when `decision_model` is also set.

Qwen/`llamacpp` setups are unaffected: `reranker_mode: llamacpp` still works as before and
remains entirely optional.

### Result metadata

Every search row carries the ranking outcome separately from the search-backend
outcome:

| Field | Meaning |
|---|---|
| `reranker_requested` | The normalized `reranker_mode` that was configured for this search. |
| `reranker` | The re-ranker that actually produced the returned order. Equal to `reranker_requested` on success; different after a fallback. |
| `reranker_fallback_reason` | Present only when the requested re-ranker could not be applied and `reranker_fallback` was used; names why (for example a missing key, a timeout, or a provider error). Absent on a successful re-rank. |
| `reranker_elapsed_ms` | Milliseconds spent in the re-ranking step for this search. |
| `fallback_used` | Unchanged, and not a re-ranker field: it reports that an earlier *search backend* candidate failed or was held back, so a later backend answered. A re-ranker fallback does not set it, and a backend fallback does not imply a re-ranker fallback. |

### Failure behavior

A re-ranker failure never fails the search. If the requested mode cannot be applied —
no credential or provider configured for it, `decision` with `decision_model_provider: off`,
a loopback server that is unreachable, an HTTP/transport error, an unusable response, or
the `reranker_timeout_ms` bound (`100..10000`, default `1500`) expiring — Sluice returns
the rows anyway, ordered by `reranker_fallback`:

- `rrf` (default): keep the order that already existed — RRF fusion order when fan-out
  fused multiple providers, otherwise the single provider's order.
- `local`: apply the explicit lexical `local` re-ranker.

In that case `reranker` names the effective ordering (the preserved order or `local`),
`reranker_requested` still shows the configured mode, `reranker_fallback_reason` says why
the fallback happened, and the search rows themselves are otherwise unchanged. History
demotion (`reranker_history`) is applied only after a *successful* `gemini_choice` or
`gemini` re-rank, so a fallback result gets no history demotion from the re-ranker.

## Extraction, CDP, guardrails, and handoffs

| Key | Type | Default | Effect |
|---|---|---|---|
| `repo_fast_path` | bool | `true` | Use the GitHub REST API for public `github.com` repos/files/issues and negotiate `Accept: text/markdown`. |
| `cdp_url` | str | `""` | Optional loopback Chrome DevTools Protocol URL (e.g. `http://127.0.0.1:9222`) for Stage 2 attachment and tab lending. |
| `vendor_extract_fallback` | bool | `false` | Fall back to enabled vendor extract APIs on `js_required` or `error` (never overrides policy/auth/paywall/challenge/rate-limit stops). |
| `allowed_domains` | str | `""` | Optional comma-separated hostnames or wildcards (`*.python.org`) restricting extraction. |
| `blocked_domains` | str | `""` | Comma-separated hostnames or wildcards always refused before network requests. |
| `handoffs_enabled` | bool | `true` | Queue a `WAIT` card in Sluice Desktop when extraction hits login, payment, or a bot challenge. |

## Cache and circuit settings

| Key | Type | Default | Effect |
|---|---|---|---|
| `search_ttl_general` | int (s) | `1800` | TTL for cached searches whose query class is `general` or `docs` (namespace `search:general`). |
| `search_ttl_news` | int (s) | `300` | TTL for queries classified `news` (namespace `search:news`). Classification is a word-list check in `sluice/router.py`; it never leaves the machine. |
| `extract_ttl` | int (s) | `3600` | TTL per cached URL and format (namespace `extract`). |
| `negative_ttl` | int (s) | `60` | TTL for a transient failed URL (namespace `extract:negative`), so a dead link is not re-fetched on every call. |
| `negative_ttl_hard` | int (s) | `300` | TTL for hard failures (`401`, `402`, `403`, `404`, `policy_blocked`). |
| `domain_memory_ttl` | int (s) | `86400` | How long `domain_memory` remembers the block class and the stage that worked for a domain. |
| `circuit_failures` | int | `3` | Consecutive failures that open a backend circuit. |
| `circuit_open_seconds` | int (s) | `300` | Open duration after `circuit_failures` consecutive failures. |
| `circuit_quota_seconds` | int (s) | `3600` | Open duration after one quota or credit error. A quota failure sets both `quota_exhausted_until` and `circuit_open_until`. |
| `cache_max_mb` | int (MB) | `200` | Size cap for `sluice.db`. `cache_put()` calls `maybe_evict()` after every write. |
| `usage_retention_days` | int (days) | `30` | Days of per-call usage history kept in SQLite before pruning. |

A success resets the failure count and both breakers. A circuit is per backend id,
persisted, and survives a restart.

### Cache eviction and circuit policy

The store applies two policies that bound disk use and how long a dead backend stays out.

**Cache eviction.** Trigger at `cache_max_mb` (default 200 MB), delete expired cache and
domain-memory rows first, then delete least-recently-hit cache rows until the live payload
falls to `cache_low_water_mb` (default 150 MB), then checkpoint the WAL. `VACUUM`, the only
operation that returns pages to the filesystem, runs at most once per
`vacuum_interval_seconds` (default 604800) and only when the file is still over the cap.

**Circuit.** `circuit_open_seconds` (900) after `circuit_failures` (3) consecutive
failures, and `circuit_quota_seconds` (3600) after one quota or credit error, with no
exponential backoff. A success resets both.

## Local backend settings

| Key | Type | Default | Effect |
|---|---|---|---|
| `searxng_url` | str | `""` | Base URL of a running SearXNG whose `settings.yml` has `search.formats: [html, json]`. When empty, `SEARXNG_URL` is read; when both are empty the SearXNG backend is skipped entirely. |
| `camofox_url` | str | `http://localhost:9377` | Not in `plugin.yaml`. Address of the Camofox REST server used by the third ladder rung. Falls back to `CAMOFOX_URL`, then the default. |

SearXNG can be configured either way. The `searxng_url` plugin setting wins when both are
set; `SEARXNG_URL` is the fallback, the same shape as `CAMOFOX_URL`. The CLI hint and
`docker/searxng/docker-compose.yml` name the environment variable, and both paths reach the
same backend.

The value is validated once, in `sluice/config.py`, whichever source it came from:

* it must be an absolute `http` or `https` URL with a host, so `localhost:8080` is refused
  with the reason rather than handed to httpx later;
* the host must be one httpx can encode (IDNA) and the whole address at most 2048 characters,
  so a zero-width space, an emoji or a megabyte-long path is refused here with the same named
  reason instead of raising `httpx.InvalidURL` out of the adapter boundary;
* trailing slashes are removed, so the adapter's `base + "/search"` never doubles one and
  `http://127.0.0.1:8080/` and `http://127.0.0.1:8080` are the same instance;
* a path prefix is kept (`https://example.com/searxng/` becomes `https://example.com/searxng`);
* a query or a fragment is refused, because neither belongs on a base address.

A refused address is dropped and its reason kept in the settings view as
`searxng_url_error`. The backend is then not routed to, `hermes sluice-search doctor` prints the
reason on its own line, and the SearXNG row's `missing` text carries it to the desktop pane.
Nothing reports "not set" for an address the user did set.

```sh
hermes config set plugins.entries.sluice-search.settings.searxng_url http://127.0.0.1:8080
hermes config get plugins.entries.sluice-search.settings.searxng_url
# observed: http://127.0.0.1:8080
hermes sluice-search doctor
# observed (excerpt from the twelve-row table):
# searxng      local    paid  n/a      ready
# ddgs         keyless  paid  keyless  ready
SEARXNG_URL=localhost:8080 .venv/bin/sluice doctor
# observed:
# SEARXNG_URL: SEARXNG_URL must be a full URL including the scheme, for example
# http://127.0.0.1:8888 (got 'localhost:8080'): a bare host and port cannot be routed.
```

## Per-backend plan settings

One key per keyed vendor: `plan_<vendor>`. Values are `free` or `paid`; anything else falls
back to the vendor's default. The plan only changes routing order inside the keyed tiers. It
never labels a keyless call as paid, and it never promotes a paid backend above a free one.

| Key | Default | Key | Default |
|---|---|---|---|
| `plan_exa` | `free` | `plan_brave` | `free` |
| `plan_parallel` | `paid` | `plan_perplexity` | `paid` |
| `plan_firecrawl` | `free` | `plan_deepseek` | `paid` |
| `plan_tavily` | `free` | `plan_tinyfish` | `paid` |
| `plan_keenable` | `paid` | `plan_xai` | `paid` |

Vendors with a published free allowance default to `free` (`FREE_PLAN_VENDORS` in
`sluice/config.py`). Everything else defaults to `paid`. `searxng` and `ddgs` have no plan
key because neither takes a credential.

The plan is only consulted when a key is present. A vendor with no key runs its keyless
path and is labelled `keyless` whatever its plan says.

## Credential settings

Secrets are declared in the manifest as `type: secret` with an `env:` name. Hermes writes
them through its credential route (Settings ▸ Plugins) into the profile `.env`; Sluice reads
presence and value through `get_provider_env()` and never writes a key. Outside Hermes the
same names are read from `os.environ`.

| Setting / env var | Vendor | Keyless path without it |
|---|---|---|
| `EXA_API_KEY` | Exa | yes, the Exa MCP endpoint |
| `PARALLEL_API_KEY` | Parallel | yes, the Parallel MCP endpoint |
| `FIRECRAWL_API_KEY` | Firecrawl | yes, public endpoint |
| `TAVILY_API_KEY` | Tavily | yes, public endpoint |
| `KEENABLE_API_KEY` | Keenable | yes, public endpoint |
| `BRAVE_API_KEY` | Brave Search | no; Brave needs a key. `BRAVE_SEARCH_API_KEY` is a different key and is not accepted |
| `GEMINI_API_KEY` | Google Gemini | no; used for Google Search grounding (`gemini-3.5-flash-lite`), Gemini Decision routing and pointwise `decision` re-ranking (`gemini-decision-2`), the `gemini_choice` Decisions re-ranker, and the authority-aware `gemini` generation re-ranker |
| `PERPLEXITY_API_KEY` | Perplexity | no |
| `XAI_API_KEY` | xAI | no |
| `DEEPSEEK_API_KEY` | DeepSeek | no |
| `TINYFISH_API_KEY` | TinyFish | no |

`BROWSERBASE_API_KEY` is read for detection only (`sluice/manage.py`); it is not a Sluice
backend and does not appear in the manifest.

## Settings the code reads but the manifest does not declare

These are honoured when present under `plugins.entries.sluice-search.settings`, but they have no
field in Settings ▸ Plugins and `POST /settings` refuses them (only `EDITABLE_KEYS` and
`plan_*` are writable there), so a config-file edit is the route.

| Key | Default | Where it is read |
|---|---|---|
| `cache_low_water_mb` | `150` | `sluice/store.py`, through `StorePolicy.from_settings` |
| `vacuum_interval_seconds` | `604800` | `sluice/store.py` |
| `FIRECRAWL_API_URL` | `https://api.firecrawl.dev` | `sluice/backends/firecrawl.py` |
| `TAVILY_BASE_URL` | `https://api.tavily.com` | `sluice/backends/tavily.py` |
| `KEENABLE_API_URL` | `https://api.keenable.ai` | `sluice/backends/keenable.py` |
| `PERPLEXITY_BASE_URL` | `https://api.perplexity.ai` | `sluice/backends/perplexity.py` |
| `DEEPSEEK_BASE_URL` | `https://api.deepseek.com` | `sluice/backends/deepseek.py` |
| `XAI_BASE_URL` | `https://api.x.ai/v1` | `sluice/backends/xai.py` |

## Environment variables

| Variable | Read by | Effect |
|---|---|---|
| `EXA_API_KEY`, `PARALLEL_API_KEY`, `FIRECRAWL_API_KEY`, `TAVILY_API_KEY`, `KEENABLE_API_KEY`, `BRAVE_API_KEY`, `PERPLEXITY_API_KEY`, `XAI_API_KEY`, `DEEPSEEK_API_KEY`, `TINYFISH_API_KEY` | `sluice/config.py`, `sluice/provider.py` | Credentials when Hermes is not importable, and the fallback path in a Hermes session. |
| `CAMOFOX_URL` | `sluice/config.py` | Camofox server address when `camofox_url` is empty. |
| `BROWSERBASE_API_KEY` | `sluice/manage.py` | Presence only, for the doctor and pane "Browserbase" row. |
| `SLUICE_DATA_DIR` | `sluice/store.py` | Data directory override when Hermes' `plugin_data_dir()` is not importable (standalone installs and tests). Ignored when Hermes is present. |
| `HERMES_HOME` | `sluice/manage.py` | Hermes home used to find `cache/web`, `plugin-data/sluice-search/camofox` and installed plugins. |
| `PLAYWRIGHT_BROWSERS_PATH` | `sluice/manage.py` | Where detection looks for the Playwright Chromium build. |
| `SLUICE_CAMOFOX_DIR` | `sluice/manage.py` | Install directory for the npm fallback of the Camofox server. |
| `SLUICE_LIVE_TESTS` | `tests/test_backends.py` | Test switch only, never read by the plugin at runtime. `1` opts into the live vendor calls. |
| `SEARXNG_URL` | `sluice/config.py` | SearXNG base URL when the `searxng_url` setting is empty. An explicit setting always wins. Validated like the setting: a full http(s) URL, trailing slashes stripped, and a malformed value dropped with its reason. |

## Hermes-level keys Sluice depends on

These are Hermes keys, not plugin settings. Sluice never writes them; `hermes sluice-search setup`
prints the commands and runs them only with `--apply` (`sluice/manage.py`).

| Key | Value Sluice sets | Why |
|---|---|---|
| `web.search_backend` | `sluice-search` | Makes the native `web_search` tool use the Sluice provider. Until this is set, installing the plugin changes nothing. |
| `web.extract_backend` | `sluice-search` | Same for `web_extract`. |
| `web.cache_enabled` | `false` | Turns off Hermes' outer `cache/web` layer so exactly one tier-aware cache and one TTL govern. `hermes sluice-search cache clear` clears both layers anyway. |

Two wrapper keys shape what the model sees but belong to Hermes, not Sluice:
`web.extract_char_limit` (applied by the wrapper to the returned extract text) and
`web.cache_ttl_minutes` (the outer cache, 20 minutes by default, disabled by the route
above).

## Changing settings

Three routes, all writing the same `plugins.entries.sluice-search.settings` map:

1. Settings ▸ Plugins in Hermes, which renders `plugin.yaml`'s `config_schema`.
2. The Desktop pane's settings page, which posts to `/api/plugins/sluice-search/settings`. The route
   writes each key through `PluginContext.set_config()`, the documented plugin API, which is
   the same writer Settings ▸ Plugins uses, so the CLI, the pane and the plugin cannot
   disagree on where a setting lives. It refuses unknown keys, every secret, and a value
   whose type does not match the manifest:
   `{"ok": false, "error": "'cache_max_mb' should be int (got str)"}`.
3. `hermes config set plugins.entries.sluice-search.settings.<key> <value>`.

`POST /settings` accepts only `EDITABLE_KEYS` plus `plan_<vendor>` (`sluice/api.py`). The
observed validation results:

```python
from sluice.api import save_settings_payload
save_settings_payload({"nope": 1}, writer=lambda v: v)
# observed: {'ok': False, 'error': 'not editable through Sluice: nope'}
save_settings_payload({"EXA_API_KEY": "sk-x"}, writer=lambda v: v)
# observed: {'ok': False, 'error': 'not editable through Sluice: EXA_API_KEY'}
save_settings_payload({"cache_max_mb": 300, "plan_exa": "paid"}, writer=lambda v: sorted(v))
# observed: {'ok': True, 'written': ['cache_max_mb', 'plan_exa']}
save_settings_payload({"cache_max_mb": "300"}, writer=lambda v: sorted(v))
# observed: {'ok': False, 'error': "'cache_max_mb' should be int (got str)"}
```

The pane route only writes inside a Hermes process that has loaded the plugin, because that
is where the context comes from. Without one it says so instead of failing later:
`{"ok": false, "error": "no Hermes plugin context in this process: enable Sluice with
'hermes plugins' and restart Hermes, then save from Settings ▸ Plugins"}`.

A `hermes sluice-search` subcommand reads the settings fresh on every invocation, so a change is
visible there at once. Inside a long-lived Hermes process the provider builds its settings
and router once, so a change applies after that provider is rebuilt, which in practice means
a Hermes or gateway restart.

## Directory-plugin loading

Hermes imports this repository as the directory plugin `hermes_plugins.sluice`. That
namespace exists only in the parent process, so the `ddgs` query runs in a `subprocess`
`-c` script that takes one JSON request on stdin and prints one JSON object. A
`multiprocessing` spawn would try to import `hermes_plugins` in the child and fail. The
script puts the repository root first on `PYTHONPATH`, so it imports `search_row` from the
same copy of Sluice that started it.

`SEARXNG_URL` and the `searxng_url` setting are both read; the plugin setting wins when both
are set (`sluice/config.py`).

Regression coverage:
`tests/test_backends.py::test_ddgs_search_works_under_the_hermes_plugins_loader`,
`tests/test_backends.py::test_ddgs_router_search_works_under_the_hermes_plugins_loader`,
`tests/test_backends.py::test_ddgs_failure_is_not_silent_and_surfaces_in_store_and_desktop_status`,
`tests/test_config.py::test_searxng_url_env_configures_searxng_when_the_setting_is_unset`,
and `tests/test_public_surface.py` (no private Hermes import; settings write through
`ctx.set_config`).
