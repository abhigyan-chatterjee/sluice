"""Detect, install and configure the browser engines and the backend switch.

Contract: PLAN.md:108-117, DESIGN.md:212-235.

* Detect: the camofox plugin and its server health, Playwright browsers, a Browserbase key,
  packaged Chromium. Detection is read-only: no install, no start, no config write.
* Install: ``playwright install chromium`` and the camofox server through the user's
  container runtime (podman, then docker, then an npm prefix install) as persisted jobs.
  Never automatic — an install only ever starts from an explicit user command or an
  explicit dashboard request.
* Config route: ``hermes config set ...`` with the active profile's environment, a 10 s
  timeout and ``--apply`` opt-in. Sluice never writes ``config.yaml`` itself
  (DESIGN.md:59-64).

The npm fallback installs ``@askjo/camofox-browser`` into a managed directory rather than
starting it: ``npx @askjo/camofox-browser`` is a foreground server, and a job that never
returns would be a lie in the jobs table. ``install_plan()['next']`` carries the exact
command that starts it, and the first start downloads Camoufox (the vendor's own docs say
"hundreds of MB", so Sluice prints that instead of a number it cannot verify).
"""

from __future__ import annotations

import os
import shlex
import shutil
import signal
import subprocess
import sys
import threading
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence

CONFIG_SET_TIMEOUT_SECONDS = 10

#: Env keys child install/config processes may inherit. Provider API keys and
#: every other agent credential stay in the parent; npm, podman/docker, the
#: Playwright installer and ``hermes config set`` need only to launch, find the
#: Hermes home and reach the network.
_CHILD_ENV_KEYS: tuple[str, ...] = (
    "PATH", "HOME", "LANG", "LC_ALL", "LC_CTYPE", "PYTHONPATH",
    "SYSTEMROOT", "TMPDIR", "TEMP", "TMP",
    "XDG_CACHE_HOME", "LLAMA_CACHE",
    "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY",
    "http_proxy", "https_proxy", "all_proxy", "no_proxy",
)

_LLAMACPP_LOCK = threading.Lock()
_LLAMACPP_PROCS: dict[str, subprocess.Popen[Any]] = {}
_CAMOFOX_LOCK = threading.Lock()
_CAMOFOX_PROCS: dict[str, subprocess.Popen[Any]] = {}


def _last_log_error(log_file: Path) -> str:
    """Return the most recent error line from *log_file*, or ``''``."""
    try:
        if not log_file.is_file():
            return ""
        data = log_file.read_bytes()[-4096:].decode("utf-8", errors="replace")
    except OSError:
        return ""
    markers = (" E ", "failed", "error:", "Error:", "EADDRINUSE", "Status: 416")
    for line in reversed(data.splitlines()):
        cleaned = line.strip()
        if cleaned and any(marker in cleaned for marker in markers):
            return cleaned[:220]
    return ""


def _clear_corrupt_hf_partial(model_repo: str) -> None:
    """Remove truncated Hugging Face ``.downloadInProgress`` blobs for *model_repo*."""
    repo = str(model_repo or "").strip()
    if "/" not in repo:
        return
    org, name = repo.split("/", 1)
    if not org or not name:
        return
    hf_home = Path(os.environ.get("HF_HOME") or (Path.home() / ".cache" / "huggingface")).expanduser()
    blobs_dir = hf_home / "hub" / f"models--{org}--{name}" / "blobs"
    try:
        for entry in blobs_dir.glob("*.downloadInProgress"):
            try:
                entry.unlink(missing_ok=True)
            except OSError:
                pass
    except OSError:
        pass


def _minimal_child_env() -> dict[str, str]:
    """Only allowlisted keys from the parent environment."""
    return {key: os.environ[key] for key in _CHILD_ENV_KEYS if key in os.environ}

#: The Hermes-level keys Sluice may switch, and their values (DESIGN.md:65-67, 209-210).
CONFIG_ROUTES: dict[str, str] = {
    "web.search_backend": "sluice-search",
    "web.extract_backend": "sluice-search",
    "web.cache_enabled": "false",
}

#: Install targets ``hermes sluice-search install`` accepts (PLAN.md:123).
INSTALL_TARGETS: tuple[str, ...] = ("playwright", "camofox", "browserbase", "llamacpp")

#: A browser download can be slow; the job timeout is generous but finite.
INSTALL_TIMEOUT_SECONDS = 1800

#: Container the camofox install creates, so ``stop`` can name it without guessing.
CAMOFOX_CONTAINER = "sluice-camofox"
#: Pinned by digest (index digest of the :latest manifest at review time).
CAMOFOX_IMAGE = (
    "ghcr.io/jo-inc/camofox-browser@"
    "sha256:49f8e02f9fb0e191b406845482745efc72f835db06789e3a34e77a6ff1497046"
)
CAMOFOX_NPM_PACKAGE = "@askjo/camofox-browser@1.19.0"

#: Packaged Chromium-family builds Hermes or the OS may ship. ``shutil.which`` decides presence.
CHROMIUM_BINARIES: tuple[str, ...] = (
    "google-chrome",
    "google-chrome-stable",
    "chromium",
    "chromium-browser",
    "chrome",
    "brave-browser",
    "brave",
    "microsoft-edge",
    "microsoft-edge-stable",
    "vivaldi",
    "vivaldi-stable",
    "opera",
    "helium",
)

#: Package managers that can run the camofox server as a detached container, in PLAN order.
CONTAINER_RUNTIMES: tuple[str, ...] = ("podman", "docker")


@dataclass(frozen=True)
class Detection:
    """What is present on this machine. ``None`` means the probe did not run."""

    camofox_plugin: bool | None = None
    camofox_server: bool | None = None
    playwright_chromium: bool | None = None
    browserbase_key: bool | None = None
    packaged_chromium: bool | None = None
    cdp_server: bool | None = None
    llamacpp_binary: bool | None = None
    llamacpp_reranker: bool | None = None
    llamacpp_decision: bool | None = None
    details: Mapping[str, str] = field(default_factory=dict)

    def as_dict(self) -> dict[str, Any]:
        return {
            "camofox_plugin": self.camofox_plugin,
            "camofox_server": self.camofox_server,
            "playwright_chromium": self.playwright_chromium,
            "browserbase_key": self.browserbase_key,
            "packaged_chromium": self.packaged_chromium,
            "cdp_server": self.cdp_server,
            "llamacpp_binary": self.llamacpp_binary,
            "llamacpp_reranker": self.llamacpp_reranker,
            "llamacpp_decision": self.llamacpp_decision,
            "details": dict(self.details),
        }


# ── environment probes ─────────────────────────────────────────────────────────


def hermes_home() -> Path:
    """Hermes' home for the running profile, or ``~/.hermes`` outside Hermes."""
    raw = os.environ.get("HERMES_HOME")
    return Path(raw).expanduser() if raw else Path.home() / ".hermes"


def _plugin_roots(home: Path | None = None) -> list[Path]:
    """Where a plugin directory can live: the active home, then the shared root."""
    roots: list[Path] = []
    for candidate in ((home or hermes_home()) / "plugins", Path.home() / ".hermes" / "plugins"):
        if candidate not in roots:
            roots.append(candidate)
    return roots


def _camofox_plugin_dir(home: Path | None = None) -> Path | None:
    for root in _plugin_roots(home):
        try:
            children = sorted(root.iterdir())
        except OSError:
            continue
        for child in children:
            if not child.is_dir() or "camofox" not in child.name.lower():
                continue
            if (child / "plugin.yaml").exists() or (child / "__init__.py").exists():
                return child
    return None


def _playwright_browsers_path() -> Path:
    override = os.environ.get("PLAYWRIGHT_BROWSERS_PATH")
    return Path(override).expanduser() if override else Path.home() / ".cache" / "ms-playwright"


def _playwright_chromium_dir() -> Path | None:
    """A full Chromium build, not the headless shell the ladder refuses to rely on alone."""
    root = _playwright_browsers_path()
    try:
        children = sorted(root.iterdir())
    except OSError:
        return None
    for child in children:
        if child.is_dir() and child.name.startswith("chromium-"):
            return child
    return None


def _default_http_get_json(url: str, timeout: float) -> Any:
    """GET a JSON payload (dict or list); ``None`` on any non-200 or transport failure."""
    try:
        import httpx
    except ModuleNotFoundError:
        return None
    try:
        with httpx.Client(timeout=timeout) as client:
            response = client.get(url)
        if response.status_code != 200:
            return None
        return response.json()
    except Exception:  # noqa: BLE001 - a health probe must never raise
        return None


def _default_http_get(url: str, timeout: float) -> dict[str, Any] | None:
    """GET a JSON object; ``None`` on any non-200, non-JSON or transport failure."""
    payload = _default_http_get_json(url, timeout)
    return payload if isinstance(payload, dict) else None


def camofox_health(
    url: str,
    *,
    http_get: Callable[[str, float], dict[str, Any] | None] | None = None,
    timeout: float = 2.0,
) -> bool:
    """``GET {url}/health`` reports ``ok: true`` (the camofox-browser contract)."""
    getter = http_get or _default_http_get
    payload = getter(url.rstrip("/") + "/health", timeout)
    if not isinstance(payload, dict):
        return False
    return bool(payload.get("ok"))


_INTERNAL_TAB_SCHEMES: tuple[str, ...] = (
    "chrome://",
    "chrome-extension://",
    "edge://",
    "brave://",
    "vivaldi://",
    "opera://",
    "devtools://",
    "about:",
    "view-source:",
)


def cdp_version(
    url: str,
    *,
    http_get: Callable[[str, float], Any] | None = None,
    timeout: float = 2.0,
) -> dict[str, Any] | None:
    """``GET {url}/json/version`` when a CDP browser answers with version metadata."""
    base = (url or "").rstrip("/")
    if not base:
        return None
    getter = http_get or _default_http_get_json
    payload = getter(base + "/json/version", timeout)
    if not isinstance(payload, dict):
        return None
    if not (payload.get("Browser") or payload.get("webSocketDebuggerUrl")):
        return None
    return payload


def cdp_health(
    url: str,
    *,
    http_get: Callable[[str, float], Any] | None = None,
    timeout: float = 2.0,
) -> bool:
    """``GET {url}/json/version`` reports ``Browser`` or ``webSocketDebuggerUrl``."""
    return cdp_version(url, http_get=http_get, timeout=timeout) is not None


def cdp_list_tabs(
    url: str,
    *,
    http_get: Callable[[str, float], Any] | None = None,
    timeout: float = 2.0,
) -> list[dict[str, str]]:
    """``GET {url}/json/list`` filtered to user http(s) page tabs."""
    base = (url or "").rstrip("/")
    if not base:
        return []
    getter = http_get or _default_http_get_json
    payload = getter(base + "/json/list", timeout)
    if not isinstance(payload, list):
        return []
    tabs: list[dict[str, str]] = []
    for entry in payload:
        if not isinstance(entry, dict):
            continue
        if entry.get("type") != "page":
            continue
        tab_url = str(entry.get("url") or "").strip()
        lowered = tab_url.lower()
        if not (lowered.startswith("http://") or lowered.startswith("https://")):
            continue
        if any(lowered.startswith(scheme) for scheme in _INTERNAL_TAB_SCHEMES):
            continue
        tabs.append(
            {
                "id": str(entry.get("id") or ""),
                "title": str(entry.get("title") or "").strip() or tab_url,
                "url": tab_url,
            }
        )
    return tabs


def llamacpp_health(
    url: str,
    *,
    http_get: Callable[[str, float], Any] | None = None,
    timeout: float = 1.5,
) -> bool:
    """``GET {url}/health`` reports ``status: "ok"`` or ``ok: true``."""
    base = (url or "").rstrip("/")
    if not base:
        return False
    getter = http_get or _default_http_get_json
    payload = getter(base + "/health", timeout)
    if not isinstance(payload, dict):
        return False
    return payload.get("status") == "ok" or bool(payload.get("ok"))


def find_llamacpp_binary(
    *,
    home: Path | None = None,
    which: Callable[[str], str | None] | None = None,
    data_dir: Path | None = None,
) -> tuple[str | None, str]:
    """Locate ``llama-server`` in priority order: Hermes -> system PATH -> Sluice."""
    which = which or shutil.which
    # 1. Hermes' built-in tools directory (~/.hermes/tools/llamacpp-*/llama-server)
    tools_roots = [(home or hermes_home()) / "tools"]
    if home is None:
        default_tools = Path.home() / ".hermes" / "tools"
        if default_tools not in tools_roots:
            tools_roots.append(default_tools)
    for tools_dir in tools_roots:
        try:
            subdirs = sorted(
                (p for p in tools_dir.iterdir() if p.is_dir() and "llamacpp" in p.name.lower()),
                reverse=True,
            )
        except OSError:
            subdirs = []
        for sub in subdirs:
            for name in ("llama-server", "llama-server.exe", "llama"):
                cand = sub / name
                if cand.is_file() and os.access(cand, os.X_OK):
                    return str(cand), "hermes"

    # 2. System PATH
    for name in ("llama-server", "llama"):
        found = which(name)
        if found:
            return found, "system"

    # 3. Sluice's own plugin-data fallback install
    try:
        from .config import plugin_data_dir

        s_dir = Path(data_dir or plugin_data_dir()) / "llamacpp"
    except Exception:  # noqa: BLE001
        s_dir = None
    if s_dir is not None:
        for cand in (
            s_dir / "llama-server",
            s_dir / "llama-server.exe",
            s_dir / "bin" / "llama-server",
            s_dir / "llama",
        ):
            if cand.is_file() and os.access(cand, os.X_OK):
                return str(cand), "sluice"
    return None, ""


def detect(
    *,
    settings: Mapping[str, Any] | None = None,
    home: Path | None = None,
    which: Callable[[str], str | None] | None = None,
    http_get: Callable[[str, float], dict[str, Any] | None] | None = None,
    health_timeout: float = 2.0,
    data_dir: Path | None = None,
) -> Detection:
    """Probe every browser engine without side effects. Injectable for tests."""
    which = which or shutil.which
    details: dict[str, str] = {}

    plugin_dir = _camofox_plugin_dir(home)
    if plugin_dir is not None:
        details["camofox_plugin"] = str(plugin_dir)

    if settings is None:
        from .config import load_settings

        settings = load_settings()
    lcpp_data_dir = data_dir if data_dir is not None else ((home / "plugin-data" / "sluice-search") if home is not None else None)
    url = str(settings.get("camofox_url") or settings.get("CAMOFOX_URL") or "http://localhost:9377")
    details["camofox_url"] = url
    camofox_state = camofox_process_state(
        url,
        home=home,
        data_dir=lcpp_data_dir,
        http_get=http_get,
        timeout=health_timeout,
    )
    server_ok = bool(camofox_state["ready"])
    details["camofox_state"] = str(camofox_state["state"])
    details["camofox_installed"] = "true" if camofox_state["installed"] else "false"
    if camofox_state["pid"] is not None:
        details["camofox_pid"] = str(camofox_state["pid"])
    if camofox_state.get("last_error"):
        details["camofox_error"] = str(camofox_state["last_error"])

    cdp_url = str(settings.get("cdp_url") or "").strip()
    cdp_ok = False
    if cdp_url:
        details["cdp_url"] = cdp_url
        ver = cdp_version(cdp_url, http_get=http_get, timeout=health_timeout)
        cdp_ok = ver is not None
        if ver and ver.get("Browser"):
            details["cdp_browser"] = str(ver["Browser"])

    llama_bin, llama_source = find_llamacpp_binary(home=home, which=which)
    if llama_bin:
        details["llamacpp_binary"] = llama_bin
        details["llamacpp_source"] = llama_source

    rerank_lcpp_url = str(settings.get("reranker_llamacpp_url") or "").strip()
    if rerank_lcpp_url:
        details["reranker_llamacpp_url"] = rerank_lcpp_url
    rerank_probe = bool(rerank_lcpp_url and str(settings.get("reranker_mode") or "local").strip().lower() == "llamacpp")
    rerank_state = llamacpp_process_state(
        "reranker",
        rerank_lcpp_url,
        data_dir=lcpp_data_dir,
        http_get=http_get,
        timeout=health_timeout,
        probe_health=rerank_probe,
    )
    details["llamacpp_reranker_state"] = str(rerank_state["state"])
    if rerank_state["pid"] is not None:
        details["llamacpp_reranker_pid"] = str(rerank_state["pid"])
    if rerank_probe and rerank_state.get("last_error"):
        details["llamacpp_reranker_error"] = str(rerank_state["last_error"])
    rerank_lcpp_ok = bool(rerank_state["ready"])

    dec_local_url = str(settings.get("decision_local_url") or "").strip()
    dec_probe = bool(dec_local_url and str(settings.get("decision_model_provider") or "off").strip().lower() == "llamacpp")
    if dec_probe:
        details["decision_local_url"] = dec_local_url
    dec_state = llamacpp_process_state(
        "decision",
        dec_local_url,
        data_dir=lcpp_data_dir,
        http_get=http_get,
        timeout=health_timeout,
        probe_health=dec_probe,
    )
    details["llamacpp_decision_state"] = str(dec_state["state"])
    if dec_state["pid"] is not None:
        details["llamacpp_decision_pid"] = str(dec_state["pid"])
    if dec_probe and dec_state.get("last_error"):
        details["llamacpp_decision_error"] = str(dec_state["last_error"])
    dec_local_ok = bool(dec_state["ready"])

    playwright_dir = _playwright_chromium_dir()
    if playwright_dir is not None:
        details["playwright_chromium"] = str(playwright_dir)
    details["playwright_browsers_path"] = str(_playwright_browsers_path())

    for binary in CHROMIUM_BINARIES:
        found = which(binary)
        if found:
            details["packaged_chromium"] = found
            break

    browserbase = bool(str(settings.get("BROWSERBASE_API_KEY") or "").strip())

    return Detection(
        camofox_plugin=plugin_dir is not None,
        camofox_server=server_ok,
        playwright_chromium=playwright_dir is not None,
        browserbase_key=browserbase,
        packaged_chromium=bool(details.get("packaged_chromium")),
        cdp_server=cdp_ok,
        llamacpp_binary=llama_bin is not None,
        llamacpp_reranker=rerank_lcpp_ok,
        llamacpp_decision=dec_local_ok,
        details=details,
    )


def missing_steps(
    detection: Detection, *, settings: Mapping[str, Any] | None = None
) -> list[dict[str, str]]:
    """Actionable gaps, each with the exact next command (PLAN.md:111, DESIGN.md:223-225)."""
    steps: list[dict[str, str]] = []
    if not detection.camofox_plugin:
        steps.append(
            {
                "name": "camofox plugin",
                "detail": "the optional camofox plugin is not installed; Sluice works without it",
                "next": "hermes plugins install camofox",
            }
        )
    if not detection.camofox_server:
        steps.append(
            {
                "name": "camofox server",
                "detail": "no camofox server answered /health; the ladder stops at Chromium",
                "next": "hermes sluice-search install camofox",
            }
        )
    if not detection.playwright_chromium:
        steps.append(
            {
                "name": "playwright chromium",
                "detail": "no Playwright Chromium build; the ladder falls back to packaged Chromium",
                "next": "hermes sluice-search install playwright",
            }
        )
    if not detection.browserbase_key:
        steps.append(
            {
                "name": "browserbase key",
                "detail": "BROWSERBASE_API_KEY is not set; Browserbase is optional",
                "next": "set BROWSERBASE_API_KEY in Settings ▸ Plugins",
            }
        )
    return steps


# ── config route ────────────────────────────────────────────────────────────────


def config_command(key: str) -> list[str]:
    """The exact command Sluice prints (and runs only with ``--apply``) for one route."""
    if key not in CONFIG_ROUTES:
        raise KeyError(f"{key!r} is not a Sluice-managed config key; expected one of {sorted(CONFIG_ROUTES)}")
    return ["hermes", "config", "set", key, CONFIG_ROUTES[key]]


def _default_config_runner(
    command: Sequence[str], *, timeout: float
) -> tuple[int, str, str]:
    """Run one ``hermes config set`` with only the allowlisted environment. No retry, no shell."""
    try:
        proc = subprocess.run(
            list(command),
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
            env=_minimal_child_env(),
        )
    except FileNotFoundError:
        return 127, "", "the 'hermes' executable is not on PATH"
    except subprocess.TimeoutExpired:
        return 124, "", f"command timed out after {int(timeout)}s"
    return proc.returncode, proc.stdout or "", proc.stderr or ""


def run_config_set(
    key: str,
    *,
    apply: bool = False,
    runner: Callable[..., tuple[int, str, str]] | None = None,
    timeout: float = CONFIG_SET_TIMEOUT_SECONDS,
) -> dict[str, Any]:
    """Print the route, and run it only when *apply* is explicit."""
    command = config_command(key)
    result: dict[str, Any] = {
        "key": key,
        "value": CONFIG_ROUTES[key],
        "command": command,
        "applied": False,
        "ok": None,
        "returncode": None,
        "output": "",
        "error": None,
    }
    if not apply:
        return result
    run = runner or _default_config_runner
    returncode, stdout, stderr = run(command, timeout=timeout)
    output = "\n".join(part for part in (stdout.strip(), stderr.strip()) if part)
    result.update(
        applied=True,
        ok=returncode == 0,
        returncode=returncode,
        output=output,
        error=None if returncode == 0 else (output or f"command exited {returncode}"),
    )
    return result


def setup_routes(
    *, apply: bool = False, runner: Callable[..., tuple[int, str, str]] | None = None
) -> list[dict[str, Any]]:
    """All three routes in the order DESIGN.md:209-210 states them."""
    return [run_config_set(key, apply=apply, runner=runner) for key in CONFIG_ROUTES]


# ── outer web cache ────────────────────────────────────────────────────────────


def hermes_web_cache_dir(home: Path | None = None) -> Path:
    """Hermes' own ``cache/web`` directory (DESIGN.md:80-82, 209-210)."""
    return (home or hermes_home()) / "cache" / "web"


def clear_outer_web_cache(home: Path | None = None) -> dict[str, Any]:
    """Delete Hermes' outer web cache. Returns counts; never raises."""
    target = hermes_web_cache_dir(home)
    removed = 0
    bytes_freed = 0
    if not target.exists():
        return {"path": str(target), "removed": 0, "bytes": 0, "existed": False}
    for entry in sorted(target.rglob("*"), reverse=True):
        try:
            if entry.is_file() or entry.is_symlink():
                bytes_freed += entry.stat().st_size
                entry.unlink()
                removed += 1
            elif entry.is_dir():
                try:
                    entry.rmdir()
                except OSError:
                    pass
        except OSError:
            continue
    return {"path": str(target), "removed": removed, "bytes": bytes_freed, "existed": True}


# ── install plans and jobs ─────────────────────────────────────────────────────


def _default_install_runner(command: Sequence[str]) -> tuple[int, str]:
    try:
        proc = subprocess.run(
            list(command),
            capture_output=True,
            text=True,
            timeout=INSTALL_TIMEOUT_SECONDS,
            check=False,
            env=_minimal_child_env(),
        )
    except FileNotFoundError:
        return 127, f"{command[0]} is not on PATH"
    except subprocess.TimeoutExpired:
        return 124, f"install timed out after {INSTALL_TIMEOUT_SECONDS}s"
    return proc.returncode, "\n".join(
        part for part in ((proc.stdout or "").strip(), (proc.stderr or "").strip()) if part
    )


def camofox_package_dir(home: Path | None = None) -> Path:
    override = os.environ.get("SLUICE_CAMOFOX_DIR")
    if override:
        return Path(override).expanduser()
    return (home or hermes_home()) / "plugin-data" / "sluice-search" / "camofox"


def install_plan(
    target: str, *, which: Callable[[str], str | None] | None = None, home: Path | None = None
) -> dict[str, Any]:
    """The commands one install job runs, plus the command that comes after it.

    ``supported: False`` means there is nothing to install on this machine and ``next``
    names the action that does work instead (a key route for Browserbase, or installing a
    runtime for camofox when neither a container runtime nor npm is present).
    """
    if target not in INSTALL_TARGETS:
        raise KeyError(f"unknown install target {target!r}; expected one of {list(INSTALL_TARGETS)}")
    which = which or shutil.which
    if target == "llamacpp":
        existing, source = find_llamacpp_binary(home=home, which=which)
        if existing:
            return {
                "target": target,
                "supported": False,
                "commands": [],
                "next": "hermes sluice-search llamacpp start reranker",
                "note": f"Reusing existing llama.cpp ({source}): {existing}",
            }
        brew = which("brew")
        if brew:
            return {
                "target": target,
                "supported": True,
                "commands": [[brew, "install", "llama.cpp"]],
                "next": "hermes sluice-search llamacpp start reranker",
                "note": "Installs llama.cpp via Homebrew.",
            }
        return {
            "target": target,
            "supported": True,
            "commands": [[sys.executable, "-m", "sluice.llamacpp_install"]],
            "next": "hermes sluice-search llamacpp start reranker",
            "note": "Downloads prebuilt llama.cpp binaries into Sluice's plugin data directory.",
        }

    if target == "playwright":
        return {
            "target": target,
            "supported": True,
            "commands": [[sys.executable, "-m", "playwright", "install", "chromium"]],
            "next": "hermes sluice-search install camofox",
            "note": "Downloads the Chromium build Playwright drives. Explicit action only.",
        }

    if target == "camofox":
        runtime = next((found for name in CONTAINER_RUNTIMES if (found := which(name))), "")
        if runtime:
            return {
                "target": target,
                "supported": True,
                "commands": [
                    [
                        runtime,
                        "run",
                        "-d",
                        "--name",
                        CAMOFOX_CONTAINER,
                        "-p",
                        "9377:9377",
                        "-e",
                        "CAMOFOX_PORT=9377",
                        CAMOFOX_IMAGE,
                    ]
                ],
                "next": "hermes sluice-search doctor",
                "note": "Starts the camofox server in a detached container; the first start downloads Camoufox.",
            }
        npm = which("npm")
        if not npm:
            return {
                "target": target,
                "supported": False,
                "commands": [],
                "next": "install podman, docker or Node.js, then run: hermes sluice-search install camofox",
                "note": "No container runtime and no npm on PATH.",
            }
        prefix = camofox_package_dir(home)
        return {
            "target": target,
            "supported": True,
            "commands": [[npm, "install", "--prefix", str(prefix), CAMOFOX_NPM_PACKAGE]],
            "next": f"npx --yes {CAMOFOX_NPM_PACKAGE}",
            "note": (
                "No container runtime: installs the server package into the Sluice data "
                "directory. Start it with the command above; the first start downloads Camoufox."
            ),
        }

    return {
        "target": "browserbase",
        "supported": False,
        "commands": [],
        "next": "hermes config set browser.cloud_provider browserbase",
        "note": (
            "Browserbase is a hosted browser service: there is nothing to install. Put "
            "BROWSERBASE_API_KEY in Settings ▸ Plugins, then point Hermes at it with the "
            "command above."
        ),
    }


def _run_install_job(
    store: Any,
    job_id: str,
    commands: Sequence[Sequence[str]],
    runner: Callable[[Sequence[str]], tuple[int, str]],
) -> None:
    """Execute the plan inside the job record; failures are recorded, never raised."""
    store.update_job(job_id, status="running")
    outputs: list[str] = []
    for command in commands:
        returncode, output = runner(command)
        outputs.append(f"$ {shlex.join(list(command))}\n{output}".strip())
        if returncode != 0:
            store.update_job(
                job_id,
                status="failed",
                output="\n\n".join(outputs),
                error=f"command exited {returncode}: {shlex.join(list(command))}",
            )
            return
    store.update_job(job_id, status="succeeded", output="\n\n".join(outputs))


def start_install_job(
    store: Any,
    target: str,
    *,
    wait: bool = False,
    runner: Callable[[Sequence[str]], tuple[int, str]] | None = None,
    which: Callable[[str], str | None] | None = None,
    home: Path | None = None,
) -> dict[str, Any]:
    """Create a persisted job, then run the plan (inline with *wait*, else in a thread).

    The row is written before any work starts, so a crash or restart leaves evidence and
    ``Store.recover_stale_jobs`` marks it failed on the next open instead of losing it.
    """
    plan = install_plan(target, which=which, home=home)
    if not plan["supported"]:
        return {
            "started": False,
            "target": target,
            "job": None,
            "commands": [],
            "note": plan["note"],
            "next": plan["next"],
        }
    try:
        recent = store.list_jobs(limit=20)
    except Exception:  # noqa: BLE001
        recent = []
    existing = next(
        (
            j
            for j in recent
            if j.get("kind") == "install"
            and j.get("target") == target
            and j.get("status") in ("queued", "running")
        ),
        None,
    )
    if existing is not None:
        return {
            "started": False,
            "already_running": True,
            "target": target,
            "job": existing,
            "commands": [list(command) for command in plan["commands"]],
            "note": f"{target} install is already running.",
            "next": plan["next"],
        }
    command_line = " && ".join(shlex.join(list(command)) for command in plan["commands"])
    job_id = store.create_job("install", target, command=command_line, status="queued")
    run = runner or _default_install_runner
    if wait:
        _run_install_job(store, job_id, plan["commands"], run)
    else:
        thread = threading.Thread(
            target=_run_install_job,
            args=(store, job_id, plan["commands"], run),
            name=f"sluice-install-{job_id}",
            daemon=True,
        )
        thread.start()
    return {
        "started": True,
        "target": target,
        "job": store.get_job(job_id),
        "commands": [list(command) for command in plan["commands"]],
        "note": plan["note"],
        "next": plan["next"],
    }


def camofox_npm_entry(home: Path | None = None) -> Path | None:
    """Return the npm-installed ``camofox-browser.js`` entrypoint if present."""
    entry = camofox_package_dir(home) / "node_modules" / "@askjo" / "camofox-browser" / "bin" / "camofox-browser.js"
    return entry if entry.is_file() else None


def camofox_process_state(
    url: str = "http://localhost:9377",
    *,
    home: Path | None = None,
    data_dir: Path | None = None,
    http_get: Callable[[str, float], Any] | None = None,
    timeout: float = 1.5,
) -> dict[str, Any]:
    """Return ``ready`` / ``starting`` / ``stopped`` state for Camofox."""
    from .config import plugin_data_dir

    root = Path(data_dir or plugin_data_dir())
    pid_file = root / "camofox.pid"
    log_file = root / "camofox.log"

    tracked = _CAMOFOX_PROCS.get("camofox")
    if tracked is not None and tracked.poll() is not None:
        _CAMOFOX_PROCS.pop("camofox", None)
        tracked = None

    pid: int | None = None
    if pid_file.is_file():
        try:
            pid = int(pid_file.read_text(encoding="utf-8").strip())
        except (ValueError, OSError):
            pid_file.unlink(missing_ok=True)
            pid = None
    if pid is None and tracked is not None:
        pid = tracked.pid

    if pid is not None and not _pid_is_alive(pid):
        pid_file.unlink(missing_ok=True)
        pid = None

    ready = camofox_health(url, http_get=http_get, timeout=timeout)
    installed = camofox_npm_entry(home) is not None
    state = "ready" if ready else ("starting" if pid is not None else "stopped")
    last_error = "" if (ready or pid is not None) else _last_log_error(log_file)
    return {
        "state": state,
        "running": ready or (pid is not None),
        "ready": ready,
        "installed": installed,
        "pid": pid,
        "last_error": last_error,
    }


def start_camofox(
    settings: Mapping[str, Any] | None = None,
    *,
    home: Path | None = None,
    data_dir: Path | None = None,
    which: Callable[[str], str | None] | None = None,
) -> dict[str, Any]:
    """Start the npm-installed Camofox server as a detached loopback process."""
    from urllib.parse import urlsplit
    from .config import plugin_data_dir

    cfg = settings or {}
    url = str(cfg.get("camofox_url") or cfg.get("CAMOFOX_URL") or "http://127.0.0.1:9377").strip()
    root = Path(data_dir or plugin_data_dir())
    root.mkdir(parents=True, exist_ok=True)
    pid_file = root / "camofox.pid"
    log_file = root / "camofox.log"

    with _CAMOFOX_LOCK:
        state = camofox_process_state(url, home=home, data_dir=root)
        if state["running"]:
            return {
                "ok": True,
                "already_running": True,
                "state": state["state"],
                "pid": state["pid"],
                "url": url,
                "log": str(log_file),
            }

        entry = camofox_npm_entry(home)
        node = (which or shutil.which)("node")
        if entry is None or not node:
            return {
                "ok": False,
                "error": "camofox npm package or node not found; click Install Camofox first",
            }

        port = urlsplit(url).port or 9377
        child_env = _minimal_child_env()
        child_env["CAMOFOX_PORT"] = str(port)
        child_env["CAMOFOX_BIND_HOST"] = "127.0.0.1"

        with log_file.open("wb") as log_fh:
            proc = subprocess.Popen(
                [node, str(entry)],
                cwd=str(camofox_package_dir(home)),
                stdout=log_fh,
                stderr=subprocess.STDOUT,
                start_new_session=True,
                env=child_env,
            )
        _CAMOFOX_PROCS["camofox"] = proc
        pid_file.write_text(str(proc.pid), encoding="utf-8")
        return {
            "ok": True,
            "already_running": False,
            "state": "starting",
            "pid": proc.pid,
            "url": url,
            "log": str(log_file),
        }


def stop_camofox(
    *,
    which: Callable[[str], str | None] | None = None,
    runner: Callable[[Sequence[str]], tuple[int, str]] | None = None,
    data_dir: Path | None = None,
) -> dict[str, Any]:
    """Stop the managed npm Camofox process if running, else stop the container."""
    from .config import plugin_data_dir

    root = Path(data_dir or plugin_data_dir())
    pid_file = root / "camofox.pid"

    with _CAMOFOX_LOCK:
        proc = _CAMOFOX_PROCS.pop("camofox", None)
        pid: int | None = None
        if pid_file.is_file():
            try:
                pid = int(pid_file.read_text(encoding="utf-8").strip())
            except (ValueError, OSError):
                pid_file.unlink(missing_ok=True)
        if pid is None and proc is not None:
            pid = proc.pid
        if pid is not None:
            try:
                os.killpg(pid, signal.SIGTERM)
            except ProcessLookupError:
                pass
            except PermissionError:
                try:
                    os.kill(pid, signal.SIGTERM)
                except ProcessLookupError:
                    pass
            if proc is not None:
                try:
                    proc.wait(timeout=1.0)
                except subprocess.TimeoutExpired:
                    pass
            pid_file.unlink(missing_ok=True)
            return {"stopped": True, "runtime": "npm", "pid": pid, "error": None}

    which = which or shutil.which
    runtime = next((found for name in CONTAINER_RUNTIMES if (found := which(name))), "")
    if not runtime:
        return {
            "stopped": False,
            "runtime": "",
            "error": "no container runtime (podman or docker) on PATH; stop the server yourself",
        }
    command = [runtime, "stop", CAMOFOX_CONTAINER]
    run = runner or _default_install_runner
    returncode, output = run(command)
    return {
        "stopped": returncode == 0,
        "runtime": runtime,
        "command": command,
        "output": output,
        "error": None if returncode == 0 else output or f"command exited {returncode}",
    }


def render_detection(detection: Detection) -> str:
    """One-line-per-engine summary for ``hermes sluice-search doctor``."""
    def mark(value: bool | None) -> str:
        return "yes" if value else ("no" if value is False else "unknown")

    lines = [
        f"camofox plugin:       {mark(detection.camofox_plugin)}",
        f"camofox server:       {mark(detection.camofox_server)}"
        + (f"  ({detection.details.get('camofox_url')})" if detection.details.get("camofox_url") else ""),
        f"playwright chromium:  {mark(detection.playwright_chromium)}",
        f"packaged chromium:    {mark(detection.packaged_chromium)}"
        + (f"  ({detection.details['packaged_chromium']})" if detection.details.get("packaged_chromium") else ""),
        f"browserbase key:      {mark(detection.browserbase_key)}",
    ]
    if detection.details.get("cdp_url"):
        browser_label = detection.details.get("cdp_browser")
        suffix = f" · {browser_label}" if browser_label else ""
        lines.append(
            f"cdp browser:          {mark(detection.cdp_server)}  ({detection.details['cdp_url']}{suffix})"
        )
    if detection.llamacpp_binary is not None:
        src = detection.details.get("llamacpp_source") or ""
        path = detection.details.get("llamacpp_binary") or ""
        extra = f"  ({src}: {path})" if src and path else ""
        lines.append(f"llama.cpp binary:     {mark(detection.llamacpp_binary)}{extra}")
    return "\n".join(lines)


def llamacpp_start_command(
    kind: str,
    settings: Mapping[str, Any],
    *,
    binary: str | None = None,
) -> list[str]:
    """Build the command to start a loopback ``llama.cpp`` reranker or decision server."""
    if kind not in ("reranker", "decision"):
        raise ValueError(f"unknown llamacpp server kind {kind!r}; expected reranker or decision")
    bin_path = binary
    if not bin_path:
        bin_path, _ = find_llamacpp_binary()
    if not bin_path:
        raise FileNotFoundError("no llama.cpp binary found; run `hermes sluice-search install llamacpp`")

    from urllib.parse import urlsplit

    if kind == "reranker":
        url = str(settings.get("reranker_llamacpp_url") or "http://127.0.0.1:9932")
        model = str(settings.get("reranker_llamacpp_model") or "ggml-org/Qwen3-Reranker-0.6B-Q8_0-GGUF").strip()
        port = urlsplit(url).port or 9932
        return [bin_path, "-hf", model, "--reranking", "--host", "127.0.0.1", "--port", str(port)]

    url = str(settings.get("decision_local_url") or "http://127.0.0.1:9931")
    model = str(settings.get("decision_model") or "LiquidAI/d1-2B-GGUF").strip()
    port = urlsplit(url).port or 9931
    sibling_llama = Path(bin_path).parent / "llama"
    if sibling_llama.is_file() and os.access(sibling_llama, os.X_OK):
        return [str(sibling_llama), "serve", "-hf", model, "--host", "127.0.0.1", "--port", str(port)]
    return [bin_path, "-hf", model, "--host", "127.0.0.1", "--port", str(port)]


def _pid_is_alive(pid: int) -> bool:
    """Return True if *pid* is running and not a defunct/zombie process."""
    if pid <= 0:
        return False
    for kind, proc in list(_LLAMACPP_PROCS.items()):
        if proc.pid == pid:
            if proc.poll() is not None:
                _LLAMACPP_PROCS.pop(kind, None)
                return False
            return True
    stat_path = Path(f"/proc/{pid}/stat")
    try:
        stat_text = stat_path.read_text(encoding="utf-8", errors="replace")
        rparen = stat_text.rfind(")")
        if rparen != -1:
            rest = stat_text[rparen + 1 :].lstrip()
            if rest and rest[0] in ("Z", "X"):
                return False
    except OSError:
        pass
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


def _llamacpp_url_for_kind(kind: str, settings: Mapping[str, Any]) -> str:
    if kind == "reranker":
        return str(settings.get("reranker_llamacpp_url") or "http://127.0.0.1:9932").strip()
    if kind == "decision":
        return str(settings.get("decision_local_url") or "http://127.0.0.1:9931").strip()
    raise ValueError(f"unknown llamacpp server kind {kind!r}; expected reranker or decision")


def llamacpp_process_state(
    kind: str,
    url: str = "",
    *,
    data_dir: Path | None = None,
    http_get: Callable[[str, float], Any] | None = None,
    timeout: float = 1.5,
    probe_health: bool = False,
) -> dict[str, Any]:
    """Return ``ready`` / ``starting`` / ``stopped`` state for a managed ``llama.cpp`` server."""
    if kind not in ("reranker", "decision"):
        raise ValueError(f"unknown llamacpp server kind {kind!r}; expected reranker or decision")
    from .config import plugin_data_dir

    root = Path(data_dir or plugin_data_dir())
    pid_file = root / f"llamacpp-{kind}.pid"

    tracked = _LLAMACPP_PROCS.get(kind)
    if tracked is not None and tracked.poll() is not None:
        _LLAMACPP_PROCS.pop(kind, None)
        tracked = None

    pid: int | None = None
    if pid_file.is_file():
        try:
            pid = int(pid_file.read_text(encoding="utf-8").strip())
        except (ValueError, OSError):
            pid_file.unlink(missing_ok=True)
            pid = None
    if pid is None and tracked is not None:
        pid = tracked.pid

    if pid is not None and not _pid_is_alive(pid):
        pid_file.unlink(missing_ok=True)
        pid = None

    ready = False
    if url and (pid is not None or probe_health):
        ready = llamacpp_health(url, http_get=http_get, timeout=timeout)

    last_error = "" if (ready or pid is not None) else _last_log_error(root / f"llamacpp-{kind}.log")
    if ready:
        return {"state": "ready", "running": True, "ready": True, "pid": pid, "last_error": ""}
    if pid is not None:
        return {"state": "starting", "running": True, "ready": False, "pid": pid, "last_error": ""}
    return {"state": "stopped", "running": False, "ready": False, "pid": None, "last_error": last_error}


def start_llamacpp_server(
    kind: str,
    settings: Mapping[str, Any],
    *,
    data_dir: Path | None = None,
) -> dict[str, Any]:
    """Start a detached local ``llama.cpp`` server (reranker or decision) on loopback."""
    url = _llamacpp_url_for_kind(kind, settings)
    from .config import plugin_data_dir

    root = Path(data_dir or plugin_data_dir())
    root.mkdir(parents=True, exist_ok=True)
    pid_file = root / f"llamacpp-{kind}.pid"
    log_file = root / f"llamacpp-{kind}.log"

    with _LLAMACPP_LOCK:
        state = llamacpp_process_state(kind, url, data_dir=root, probe_health=True)
        if state["running"]:
            return {
                "ok": True,
                "already_running": True,
                "kind": kind,
                "pid": state["pid"],
                "state": state["state"],
                "url": url,
                "log": str(log_file),
            }

        try:
            if log_file.is_file() and "Status: 416" in log_file.read_bytes()[-8192:].decode("utf-8", errors="replace"):
                model_repo = (
                    str(settings.get("reranker_llamacpp_model") or "ggml-org/Qwen3-Reranker-0.6B-Q8_0-GGUF").strip()
                    if kind == "reranker"
                    else str(settings.get("decision_model") or "LiquidAI/d1-2B-GGUF").strip()
                )
                _clear_corrupt_hf_partial(model_repo)
        except OSError:
            pass

        cmd = llamacpp_start_command(kind, settings)
        child_env = _minimal_child_env()
        if os.environ.get("HF_TOKEN"):
            child_env["HF_TOKEN"] = os.environ["HF_TOKEN"]

        with log_file.open("wb") as log_fh:
            proc = subprocess.Popen(
                cmd,
                stdout=log_fh,
                stderr=subprocess.STDOUT,
                start_new_session=True,
                env=child_env,
            )
        _LLAMACPP_PROCS[kind] = proc
        pid_file.write_text(str(proc.pid), encoding="utf-8")
        return {
            "ok": True,
            "already_running": False,
            "kind": kind,
            "pid": proc.pid,
            "state": "starting",
            "command": cmd,
            "url": url,
            "log": str(log_file),
        }


def stop_llamacpp_server(kind: str, *, data_dir: Path | None = None) -> dict[str, Any]:
    """Stop a previously started ``llama.cpp`` server and its process group."""
    if kind not in ("reranker", "decision"):
        return {"ok": False, "stopped": False, "error": f"unknown llamacpp server kind {kind!r}"}
    from .config import plugin_data_dir

    root = Path(data_dir or plugin_data_dir())
    pid_file = root / f"llamacpp-{kind}.pid"

    with _LLAMACPP_LOCK:
        proc = _LLAMACPP_PROCS.pop(kind, None)
        pid: int | None = None
        if pid_file.is_file():
            try:
                pid = int(pid_file.read_text(encoding="utf-8").strip())
            except (ValueError, OSError) as exc:
                pid_file.unlink(missing_ok=True)
                if proc is None:
                    return {"ok": False, "stopped": False, "error": f"invalid PID file: {exc}"}
        if pid is None and proc is not None:
            pid = proc.pid
        if pid is None:
            return {"ok": False, "stopped": False, "error": f"no running {kind} server"}

        note: str | None = None
        try:
            os.killpg(pid, signal.SIGTERM)
        except ProcessLookupError:
            note = "already exited"
        except PermissionError:
            try:
                os.kill(pid, signal.SIGTERM)
            except ProcessLookupError:
                note = "already exited"
            except OSError as exc:
                return {"ok": False, "stopped": False, "error": str(exc)}
        except OSError as exc:
            return {"ok": False, "stopped": False, "error": str(exc)}

        if proc is not None:
            try:
                proc.wait(timeout=1.0)
            except subprocess.TimeoutExpired:
                pass
        pid_file.unlink(missing_ok=True)
        out: dict[str, Any] = {"ok": True, "stopped": True, "kind": kind, "pid": pid}
        if note:
            out["note"] = note
        return out

