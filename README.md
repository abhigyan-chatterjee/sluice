# Sluice

Sluice is the web layer for Hermes. One plugin serves both native web tools,
`web_search` and `web_extract`, through a single routing provider over thirteen backends, and
manages every engine it can use: a local SearXNG, keyless public endpoints, free-plan keys
and paid keys. Configure it once and every Hermes surface, including cron sessions, gateway
sessions, subagents and the Desktop app, routes the same way without learning a new tool
name.

- **Free first & dual slots.** Routing order is local, keyless, free-plan keys, then paid, with
  simultaneous keyless + keyed slots, draggable custom routing order, per-provider search
  depth/mode selectors, and Gemini Google Search grounding (`gemini-3.5-flash-lite`).
- **ML decision models & re-rankers.** Built-in adaptive provider scoring, optional System-1 ML
  decision models (`gemini`, `openai`, `typesafe`, or local `llama.cpp`) for routing, optional
  parallel fan-out (`search_fanout`, shipped default `1`) with Reciprocal Rank Fusion (RRF),
  and re-ranking whose shipped default is explicit lexical `local`. Modes include `decision`
  (pointwise for the configured decision provider), `gemini_choice` (Gemini Decisions with
  direct document criteria, independent of routing), `gemini` (authority-aware generation
  prompt), and optional local cross-encoder GGUF (`llamacpp`, `Qwen3-Reranker-0.6B-Q8_0-GGUF`).
  For research with a Gemini key, fan-out `3` plus `gemini_choice` is the recommended preset;
  this is a configuration recommendation, not a guarantee of result quality.
- **Local extraction, CDP & handoffs.** `httpx` (`Accept: text/markdown`) plus GitHub REST API
  repo fast path first, real Chromium (Playwright or loopback CDP attach with tab lending)
  second, and Camofox third — with domain guardrails, sensitive form masking, secret
  redaction, and human-in-the-loop `WAIT` handoffs.

```
web_search ──┐
             ├─► SluiceWebSearchProvider ─► Router ─► 13 backends ─► SQLite state
web_extract ─┘                              │   └─► ML Decision / RRF / Re-ranker
                                            └─► Fetch Ladder ─► http │ chromium/CDP │ camofox
```

Requirements: Hermes 0.22.5 or newer (`plugin.yaml`), Python 3.11 or newer.

## Why Sluice

Hermes ships a provider registry and a config key you edit by hand, but no surface to
install, test, monitor or switch backends. Sluice provides that surface, and it serves the
native tools rather than adding a second search API to learn. It keeps per-backend health,
latency, quota and circuit state across restarts, caches searches and extracts, and names
the backend that answered on every row.

## Install

```sh
hermes plugins install sluice-search
hermes plugins enable sluice-search
hermes plugins doctor sluice-search --ci
hermes sluice-search doctor
```

The plugin is named `sluice-search` everywhere (catalog key, manifest name,
install directory, CLI command and provider id) because an unrelated plugin
already owns the `sluice` name in the upstream catalog, and Hermes names the
install folder and the settings key from the manifest name.

`hermes plugins install` asks before installing the plugin's four Python dependencies
(`httpx`, `trafilatura`, `playwright`, `ddgs`). `doctor --ci` exits non-zero on a manifest or
registration error. `hermes sluice-search doctor` prints the twelve-backend inventory: tier, plan,
key state and what is missing.

To route Hermes through Sluice:

```sh
hermes sluice-search setup --apply
```

That runs three `hermes config set` commands and nothing else:

```sh
hermes config set web.search_backend sluice-search
hermes config set web.extract_backend sluice-search
hermes config set web.cache_enabled false
```

Observed:

```
Sluice config route (Sluice never writes config.yaml itself):
hermes config set web.search_backend sluice   [ok]
hermes config set web.extract_backend sluice   [ok]
hermes config set web.cache_enabled false   [ok]

done: Hermes now routes web_search and web_extract through Sluice, outer cache off
```

The outer Hermes cache is turned off so there is exactly one cache with one TTL. Without
`--apply`, `setup` only prints the commands. Sluice never writes `config.yaml` itself and
never patches Hermes core.

Each route is also available on its own as `hermes sluice-search use search [--apply]` and
`hermes sluice-search use extract [--apply]`. The same operations work from a checkout through the
standalone console script:

```sh
.venv/bin/sluice doctor
.venv/bin/sluice test --backend exa --limit 2 "sqlite wal checkpoint"
```

## Minimal configuration

None. The keyless tier is on by default, so Exa's MCP endpoint, Parallel's MCP endpoint,
Firecrawl, Tavily and Keenable answer with no key at all, and `ddgs` runs from a local child
process with no key either. A backend with a key runs keyed; a backend without one runs its
keyless path when keyless tiers are enabled; otherwise it is skipped and the reason is
printed.

API keys are set in **Settings ▸ Plugins**, not through the CLI and not through the pane:
Hermes stores them in the profile's `.env` and Sluice reads presence through
`get_provider_env()`, never writes a value. There is no key input anywhere in the plugin.

The full settings reference, including every default and effect, is in
[`docs/configuration.md`](docs/configuration.md).

## Quick start

Save this as `example.py` at the root of a checkout and run it with the project's
interpreter. It does one keyless search and one extraction against the deterministic fixture
server in `demo/`, so it needs no keys and no configuration. The search needs network; the
extract does not.

```python
"""One keyless search and one extract. No API keys, no config."""

from demo.fixture_server import running_server
from sluice.provider import SluiceWebSearchProvider

if __name__ == "__main__":
    provider = SluiceWebSearchProvider()

    result = provider.search("sqlite wal checkpoint", limit=2)
    print("search success:", result["success"])
    for row in result["data"]["web"]:
        print(f'  {row["position"]}. {row["title"]}  [{row["backend"]}/{row["tier"]}]')
        print(f'     {row["url"]}')

    with running_server() as base:
        for url in (f"{base}/ok", f"{base}/js", f"{base}/private"):
            item = provider.extract([url])[0]
            print(f'{url.rsplit("/", 1)[-1]:>8}: {item["block_class"]} via {item["stage"]}')
            print("          ", (item.get("content") or "").splitlines()[0])
```

```sh
uv venv
uv pip install -e .
.venv/bin/sluice install playwright
.venv/bin/python example.py
```

`sluice install playwright` downloads Playwright's Chromium build. If it is skipped, the
Chromium rung uses a `google-chrome`, `google-chrome-stable`, `chromium`,
`chromium-browser` or `chrome` binary already on `PATH` instead. With neither present, the
`/js` line prints `js: js_required via http` and the other two lines are unchanged. The
output below was reproduced with the normal locale, `LANG=C.UTF-8` and `env -i`.

Output from a run on 5 November 2026:

```
search success: True
  1. Write-Ahead Logging  [exa/keyless]
     https://sqlite.org/wal.html
  2. Checkpoint a database  [exa/keyless]
     https://sqlite.org/c3ref/wal_checkpoint_v2.html
      ok: ok via http
           [sluice: stage=http status=ok]
      js: ok via chromium
           [sluice: stage=chromium status=ok]
 private: policy_blocked via policy
           [sluice: stage=policy status=policy_blocked]
```

The three extract lines show the ladder at work on the fixture pages: `/ok` is read at
the HTTP rung, the JavaScript shell `/js` is read at the Chromium rung, and `/private` never
gets a request because `robots.txt` disallows it. Which keyless backend answers a search
varies with load and latency; every row names it. `ddgs` runs its query in a separate
interpreter that reads one JSON request on stdin and prints one JSON object, so the
`if __name__ == "__main__":` guard in the sample is conventional rather than required.

The same thing through Hermes, once the plugin is installed:

```sh
hermes sluice-search test --backend exa --limit 2 "sqlite wal checkpoint"
```

```
exa (keyless, keyless) answered in 886 ms with 2 result(s)

 1. Write-Ahead Logging
    https://sqlite.org/wal.html
 2. Checkpoint a database
    https://sqlite.org/c3ref/wal_checkpoint_v2.html
```

## Commands

| Command | What it does |
|---|---|
| `hermes sluice-search doctor` | thirteen-backend inventory, free/paid, key state, browser engines, the exact next command per gap |
| `hermes sluice-search status` | circuit, quota, p50/EMA latency, calls, spend, cache size, per-domain block memory |
| `hermes sluice-search setup [--apply]` | print (or run) the three config routes |
| `hermes sluice-search use search\|extract [--apply]` | switch one Hermes backend to Sluice |
| `hermes sluice-search test --backend <id> "query"` | one backend, one query, latency and rows |
| `hermes sluice-search handoffs [--continue\|--dismiss <id>]` | list or resolve human-in-the-loop `WAIT` handoffs |
| `hermes sluice-search llamacpp status\|start\|stop` | inspect, start, or stop local `llama.cpp` reranker/decision servers |
| `hermes sluice-search cache clear` | clear the Sluice SQLite cache **and** Hermes' `cache/web` |
| `hermes sluice-search install playwright\|camofox\|browserbase\|llamacpp` | run an install job; never automatic |

Every command is unattended-safe: it never prompts, returns non-zero on failure, and prints
the command that comes next.

## Backends

One entry per vendor. A vendor with a key runs keyed; without one it runs its keyless path
when keyless tiers are enabled; otherwise it is skipped.

| Backend | Tier | Search | Extract | Key |
|---|---|---|---|---|
| SearXNG | local | yes | no | none (self-hosted URL) |
| ddgs | keyless | yes | no | none |
| Exa | keyless / free / paid | yes | yes | `EXA_API_KEY` |
| Parallel | keyless / paid | yes | yes | `PARALLEL_API_KEY` |
| Firecrawl | keyless / free / paid | yes | yes | `FIRECRAWL_API_KEY` |
| Tavily | keyless / free / paid | yes | yes | `TAVILY_API_KEY` |
| Keenable | keyless / paid | yes | yes | `KEENABLE_API_KEY` |
| Brave | free / paid | yes | no | `BRAVE_API_KEY` |
| Gemini | free / paid | yes | no | `GEMINI_API_KEY` |
| Perplexity | paid | yes | yes | `PERPLEXITY_API_KEY` |
| DeepSeek | paid | yes | yes | `DEEPSEEK_API_KEY` |
| TinyFish | paid | yes | no | `TINYFISH_API_KEY` |
| xAI | paid | yes | no | `XAI_API_KEY` |

Search-only backends raise `NotImplementedError` from `extract`, and the router never calls
them for extraction: `web_extract` is served by the local Fetch Ladder. Per-vendor plans
(`plan_exa`, `plan_brave`, ...) only change routing order inside the keyed tiers. A free key
is never labelled paid, and a paid backend never jumps a free one.

Each search attempt gets a 4500 ms window by default (`total_budget_ms` = 15000 ms). A backend may declare a wider window
of its own, and `ddgs` does: it is a local multi-engine scrape rather than an API call, and
a live call regularly exceeds the default window, so `ddgs` declares 8000 ms. The wider
window only ever widens that attempt, and the total budget is shared by the whole
ladder: while a candidate is still behind the current one, the router keeps a default 4500 ms
window in reserve for it, so `ddgs` gets its full 8000 ms and the next backend is
still attemptable.

## Network and process disclosures

Sluice makes network calls only when you or a Hermes tool ask it to. The destinations:

- **Search and extract APIs**: the thirteen vendors at their documented hosts:
  `api.exa.ai` and `mcp.exa.ai`, `api.parallel.ai` and `search.parallel.ai`,
  `api.firecrawl.dev`, `api.tavily.com`, `api.keenable.ai`, `api.search.brave.com`,
  `generativelanguage.googleapis.com`, `api.perplexity.ai`, `api.deepseek.com`,
  `api.search.tinyfish.ai`, `api.x.ai`, plus your own SearXNG at the `searxng_url` setting.
  The keyless paths (Exa MCP, Parallel MCP, Firecrawl, Tavily, Keenable public) send no
  credential.
- **Target pages**: extraction fetches the URL you asked for, its `robots.txt`, and, only
  when the ladder climbs, the same URL through Chromium or Camofox. The redirect-hop
  SSRF guard covers the httpx and Chromium rungs; the Camofox rung hands the URL to
  your Camofox server, whose own redirects the guard cannot see. Responses are not
  sent anywhere else.
- **Local servers**: Camofox at `CAMOFOX_URL` (default `http://localhost:9377`), SearXNG
  at `searxng_url` or `SEARXNG_URL`, and an optional loopback Chrome/Chromium-family CDP
  endpoint at `cdp_url` (`127.0.0.1`, `localhost`, or `::1`), if you run them. Health is
  checked with `GET /health`, `GET /search`, `GET /json/version`, and `GET /json/list`
  (to let you explicitly lend open browser tabs to Sluice).
- **Public GitHub REST API**: `api.github.com` is queried when `repo_fast_path` is enabled
  (default `true`) for public `github.com` repository, file (`/blob/`), directory (`/tree/`),
  and issue/PR URLs, optionally using `GITHUB_TOKEN` for higher rate limits.
- **Guardrails, masking & handoffs**: `allowed_domains` and `blocked_domains` are checked
  before network requests and across redirects. Extracted HTML strips form input values,
  textareas, and contenteditable regions and redacts bearer/API tokens. When `handoffs_enabled`
  is on, `auth_required`, `payment_required`, and `challenge` stops queue a `WAIT` card in
  Sluice Desktop (and `hermes sluice-search handoffs`) so you can finish the step yourself
  and click **Continue**.
- **Opt-in vendor extract fallback**: disabled by default (`vendor_extract_fallback: false`).
  When enabled in Settings ▸ Sluice, local `js_required` or transport failures can fall back
  to enabled provider extract APIs in your routing order (never overriding policy, auth,
  paywall, forbidden, rate-limit, or challenge stops).
- **Search quality feedback**: `quality_routing` uses provider performance by intent and
  page readability in adaptive routing. `extraction_probe` (off by default) optionally
  checks the top two Gemini-ranked links via HTTP before returning them. See
  [routing feedback](docs/architecture.md#routing-feedback-and-optional-page-checks).
- **Adaptive decision model & result re-ranker**: `adaptive_routing` (default `true`) scores
  providers within each tier by query intent, rolling reliability, latency EMA, and result
  quality; `decision_model_provider` optionally calls a System-1 ML Decision Model
  (`gemini` `gemini-decision-2`, `openrouter` `typesafe/jev-latest` covering 20+ AA Decision
  Index v2.1 models via one key, `fastino` `fastino/GLiDE`, `nace` `drex-max-v2`, `subq`
  `subq-snap-1.3`, `liquid` `d1.3-ultra`, `perplexity` `pplx-decider-latest`, `nvidia`
  `nvidia/nemotron-3.5-decision-8b`, `typesafe` `jev-latest`, `openai` `gpt-6-luna`, loopback
  `llamacpp` `/v1/systemone`, or `custom` via `decision_model_base_url` +
  `decision_model_format` and optional `CUSTOM_DECISION_API_KEY`) for routing and, in pointwise
  `noul`/`predicate` form, for `reranker_mode: decision`;
  `search_fanout` (shipped default `1`, up to `3`) enables concurrent multi-provider RRF
  fusion. `reranker_mode` also ships as `local` (default): explicit lexical re-ranking even
  when decision routing is on, while `off` preserves raw order. `gemini_choice` uses Gemini
  Decisions with direct document criteria (URL, title, snippet), independent of routing, via
  `GEMINI_API_KEY`; its default model is `gemini-decision-2`, and `decision_model` overrides
  it only when `decision_model_provider` is `gemini`. `gemini` instead uses an authority-aware
  generation prompt. Other modes remain `llamacpp` (local cross-encoder GGUF via
  `llama-server --reranking` from `huggingface.co`, reusing Hermes' or system `llama.cpp` when
  present or installing on explicit `install llamacpp`; Qwen stays optional), `cohere`
  (`api.cohere.com` via `COHERE_API_KEY`), `jina` (`api.jina.ai` via `JINA_API_KEY`), or
  loopback `ollama` (`reranker_ollama_url`). A model re-ranking attempt is bounded by
  `reranker_timeout_ms` (default `1500`, range `100..10000`); on failure
  `reranker_fallback` chooses `rrf` (default: preserve fusion, or provider order when there
  was no fusion) or `local`. Rows carry `reranker_requested`, effective `reranker`,
  `reranker_fallback_reason` when a fallback happens, and `reranker_elapsed_ms`, separate
  from search-backend `fallback_used`. See [`docs/configuration.md`](docs/configuration.md)
  for all ranking keys, migration notes, and failure behavior.

Local processes and binary use:

- **Playwright Chromium** is launched headless by the ladder, one browser per fetch, with a
  15 s cap. `hermes sluice-search install playwright` runs `python -m playwright install chromium`,
  which downloads the browser build. Nothing is installed otherwise.
- **Camofox** is a Node server you run yourself. `hermes sluice-search install camofox` either
  starts the container `sluice-camofox` from `ghcr.io/jo-inc/camofox-browser@sha256:49f8…` (podman
  first, then docker) or, with no container runtime, installs `@askjo/camofox-browser@1.19.0` into
  the plugin data directory so **Start Camofox** / **Stop Camofox** in the Engines drawer can
  run it as a detached loopback process. The first start downloads Camoufox (the vendor calls it
  "hundreds of MB"). With a container runtime, Stop runs `podman|docker stop sluice-camofox`.
- **llama.cpp** (`llama-server`): `hermes sluice-search install llamacpp` reuses Hermes'
  built-in `llama.cpp` or a system `llama-server` on `PATH` when present, or downloads SHA-256 verified
  prebuilt binaries from llama.cpp `b13171` into the plugin data directory (`python -m sluice.llamacpp_install`). Explicit
  **Start Reranker** / **Start Decision** (or `hermes sluice-search llamacpp start`) runs
  `llama-server` bound strictly to `127.0.0.1` and fetches the configured GGUF model from
  `huggingface.co` on first start.
- **Packaged Chromium** (`google-chrome`, `chromium`, ...) is detected by the doctor and
  never launched by Sluice unless configured via loopback `cdp_url`.

Shell commands Sluice may run, always from an explicit user action:

```sh
python -m playwright install chromium
podman|docker run -d --name sluice-camofox -p 9377:9377 -e CAMOFOX_PORT=9377 ghcr.io/jo-inc/camofox-browser@sha256:49f8e02f9fb0e191b406845482745efc72f835db06789e3a34e77a6ff1497046
podman|docker stop sluice-camofox
npm install --prefix <plugin data dir>/camofox @askjo/camofox-browser@1.19.0
python -m sluice.llamacpp_install
llama-server -hf <gguf-repo> --reranking --host 127.0.0.1 --port 9932
hermes config set web.search_backend sluice-search      # only with --apply
hermes config set web.extract_backend sluice-search     # only with --apply
hermes config set web.cache_enabled false        # only with --apply
```

## Data and credentials

The SQLite store lives in the plugin data directory, `ctx.plugin_data_dir()`, normally
`~/.hermes/plugin-data/sluice/sluice.db`, or `~/.hermes/plugins/sluice-search/data` outside a
Hermes context. It holds:

- the search and extract cache, with TTLs (search 1800 s general and 300 s news, extract
  3600 s, failed URL 60 s transient / 300 s hard) and LRU eviction down to a low-water mark when the file passes
  200 MB;
- backend state: circuit breakers (3 consecutive failures, 5 min; one quota error, 60 min),
  quota windows, latency EMA and p50 samples;
- usage rows (backend, kind, ok, latency, cost, time), per-domain block memory for 24 h,
  lent CDP tabs, and pending `WAIT` handoffs;
- install job records.

No credential is ever written to that store. Keys live in the profile `.env` through Hermes
and are read through `get_provider_env()`, or `os.environ` outside Hermes; the pane and the
API expose presence and the env var name only.

The dashboard API is mounted at `/api/plugins/sluice-search/` and speaks JSON only. The Desktop UI
polls `/status` every 5 s while visible and holds no secret.

## Documentation

- [`docs/configuration.md`](docs/configuration.md): every setting, environment variable,
  default and effect.
- [`docs/architecture.md`](docs/architecture.md): module map, the search and extract data
  paths, the Hermes seams, and the extension points.
- [`docs/development.md`](docs/development.md): dev environment, tests, the fixture server,
  local SearXNG, validation, release.
- `DESIGN.md` and `REQUIREMENTS.md`: the design and the requirements behind the
  implementation.
- `references/endpoints.md`: request and response shapes for all twelve vendors.

## Scope for 1.1

Not in this release:

- TLS impersonation profiles.
- Deep research / multi-turn report synthesis.
- A web dashboard that is not the Desktop pane.
- The `openai-native` search backend.
- Automatic SearXNG deployment. The compose file is a reference; nothing starts it for you.
- CAPTCHA solving, paywall or login circumvention.
- Per-call backend pinning in `web_search(query, limit)` or `web_extract(urls, char_limit)`.

## Development

```sh
uv venv
uv pip install -e ".[dev]"
.venv/bin/pytest -q
```

Live vendor calls are opt-in with `SLUICE_LIVE_TESTS=1`. The fixture server for the demo is
`python demo/fixture_server.py --port 8765`. The full loop is in
[`docs/development.md`](docs/development.md).

## License

MIT. See `LICENSE`.
