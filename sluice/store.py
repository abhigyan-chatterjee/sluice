"""SQLite state and caches in the plugin data directory.

Contract: PLAN.md:56-62. Five tables (``backend_state``, ``usage``, ``cache``,
``domain_memory``, ``jobs``), thread-safe connections, WAL, no ORM, and the cache/circuit
numbers from PLAN.md:18-23 implemented exactly. A sixth internal ``meta`` table holds
maintenance bookkeeping (the last VACUUM time) so the weekly VACUUM rate limit survives a
restart.

Shared state, never a second copy: the router, the fetch ladder, the CLI and the dashboard
API all open one ``Store`` on the same file. Writes are serialized on one connection
guarded by a re-entrant lock; WAL lets readers (the pane polling ``/status``) read while a
search writes.

Numbers, all overridable through ``plugin.yaml config_schema``:

===========================  =======  ============================================
Search cache TTL, general    900 s    PLAN.md:18
Search cache TTL, news       300 s    PLAN.md:18
Extract cache TTL            3600 s   PLAN.md:19
Negative cache (failed URL)  60 s     PLAN.md:19-20
Domain memory TTL            86400 s  PLAN.md:20
Failures that open circuit   3        PLAN.md:20
Circuit open after failures  900 s    PLAN.md:20
Circuit open after quota     3600 s   PLAN.md:20-21
Eviction high-water mark     200 MB   PLAN.md:22 (resolved in REQUIREMENTS.md §2.2)
Eviction low-water mark      150 MB   PLAN.md:22
VACUUM interval              604800 s PLAN.md:23
===========================  =======  ============================================
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import sqlite3
import threading
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable, Mapping

#: Table names fixed by PLAN.md:59. ``meta`` is maintenance bookkeeping, not user state.
TABLES: tuple[str, ...] = ("backend_state", "usage", "cache", "domain_memory", "jobs")

#: Namespaces used by the router and the ladder. Constants stop a typo from silently
#: creating a second cache that never gets a hit.
NS_SEARCH_GENERAL = "search:general"
NS_SEARCH_NEWS = "search:news"
NS_EXTRACT = "extract"
NS_EXTRACT_NEGATIVE = "extract:negative"
NS_ROBOTS = "robots"
NS_SEARXNG_INSTANCES = "searxng:instances"

#: Latency samples kept per backend for the p50 in ``hermes sluice-search status`` and the pane.
LATENCY_SAMPLE_WINDOW = 20
LATENCY_EMA_ALPHA = 0.3

#: Retrieval-quality window (``record_retrieval`` / ``retrieval_stats``). Stats cover only the
#: most recent ``RETRIEVAL_WINDOW_CALLS`` calls per (slot, intent) and only calls from the last
#: ``RETRIEVAL_WINDOW_SECONDS``; readability credits count only while their retrieval event is
#: still in that window. URL attributions live far shorter (``RETRIEVAL_ATTRIBUTION_TTL_SECONDS``)
#: because a read is normally probed soon after the search that surfaced it.
RETRIEVAL_WINDOW_CALLS = 100
RETRIEVAL_WINDOW_SECONDS = 7 * 86400
RETRIEVAL_ATTRIBUTION_TTL_SECONDS = 3600
RETRIEVAL_MAX_URLS_PER_CALL = 50


@dataclass(frozen=True)
class StorePolicy:
    """Defaults overridable through ``plugin.yaml config_schema``."""

    search_ttl_general: int = 1800
    search_ttl_news: int = 300
    extract_ttl: int = 3600
    negative_ttl: int = 60
    negative_ttl_hard: int = 300
    domain_memory_ttl: int = 86400
    circuit_failures: int = 3
    circuit_open_seconds: int = 300
    circuit_quota_seconds: int = 3600
    cache_max_mb: int = 200
    cache_low_water_mb: int = 150
    vacuum_interval_seconds: int = 604800
    usage_retention_days: int = 30

    @classmethod
    def from_settings(cls, settings: Mapping[str, Any] | None) -> "StorePolicy":
        """Build from plugin settings, ignoring absent or non-integer values."""
        settings = settings or {}
        kwargs: dict[str, int] = {}
        for field_name in cls.__dataclass_fields__:
            raw = settings.get(field_name)
            if raw is None or isinstance(raw, bool):
                continue
            try:
                kwargs[field_name] = int(raw)
            except (TypeError, ValueError):
                continue
        return cls(**kwargs)


@dataclass
class BackendState:
    """One backend's persisted health. ``calls``/``failures``/``spend_usd`` come from usage."""

    backend: str
    plan: str = "paid"
    circuit_open_until: float = 0.0
    consecutive_failures: int = 0
    quota_exhausted_until: float = 0.0
    latency_ema_ms: float | None = None
    latency_p50_ms: float | None = None
    latency_samples: list[float] = field(default_factory=list)
    last_error: str | None = None
    last_error_at: float | None = None
    last_ok_at: float | None = None
    calls: int = 0
    failures: int = 0
    spend_usd: float = 0.0

    def as_dict(self) -> dict[str, Any]:
        return {
            "backend": self.backend,
            "plan": self.plan,
            "circuit_open_until": self.circuit_open_until,
            "consecutive_failures": self.consecutive_failures,
            "quota_exhausted_until": self.quota_exhausted_until,
            "latency_ema_ms": self.latency_ema_ms,
            "latency_p50_ms": self.latency_p50_ms,
            "last_error": self.last_error,
            "last_error_at": self.last_error_at,
            "last_ok_at": self.last_ok_at,
            "calls": self.calls,
            "failures": self.failures,
            "spend_usd": self.spend_usd,
        }


_SCHEMA = """
CREATE TABLE IF NOT EXISTS backend_state (
    backend                TEXT PRIMARY KEY,
    plan                   TEXT NOT NULL DEFAULT 'paid',
    circuit_open_until     REAL NOT NULL DEFAULT 0,
    consecutive_failures   INTEGER NOT NULL DEFAULT 0,
    quota_exhausted_until  REAL NOT NULL DEFAULT 0,
    latency_ema_ms         REAL,
    latency_samples        TEXT NOT NULL DEFAULT '[]',
    last_error             TEXT,
    last_error_at          REAL,
    last_ok_at             REAL,
    updated_at             REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS usage (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    backend    TEXT NOT NULL,
    kind       TEXT NOT NULL,
    ok         INTEGER NOT NULL,
    latency_ms REAL,
    cost_usd   REAL NOT NULL DEFAULT 0,
    at         REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS usage_backend_at ON usage(backend, at);
CREATE INDEX IF NOT EXISTS usage_at ON usage(at);

CREATE TABLE IF NOT EXISTS cache (
    namespace   TEXT NOT NULL,
    key         TEXT NOT NULL,
    value       TEXT NOT NULL,
    created_at  REAL NOT NULL,
    last_hit_at REAL NOT NULL,
    hits        INTEGER NOT NULL DEFAULT 0,
    expires_at  REAL NOT NULL,
    PRIMARY KEY (namespace, key)
);
CREATE INDEX IF NOT EXISTS cache_expiry ON cache(expires_at);
CREATE INDEX IF NOT EXISTS cache_lru ON cache(last_hit_at, created_at);

CREATE TABLE IF NOT EXISTS domain_memory (
    domain             TEXT PRIMARY KEY,
    block_class        TEXT NOT NULL,
    stage_that_worked  TEXT,
    signals            TEXT NOT NULL DEFAULT '',
    created_at         REAL NOT NULL,
    updated_at         REAL NOT NULL,
    expires_at         REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS domain_memory_expiry ON domain_memory(expires_at);

CREATE TABLE IF NOT EXISTS jobs (
    id          TEXT PRIMARY KEY,
    kind        TEXT NOT NULL,
    target      TEXT NOT NULL,
    status      TEXT NOT NULL,
    command     TEXT,
    output      TEXT,
    error       TEXT,
    created_at  REAL NOT NULL,
    started_at  REAL,
    finished_at REAL
);
CREATE INDEX IF NOT EXISTS jobs_created ON jobs(created_at);

CREATE TABLE IF NOT EXISTS meta (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS lent_tabs (
    target_id TEXT PRIMARY KEY,
    url       TEXT NOT NULL,
    title     TEXT NOT NULL DEFAULT '',
    lent_at   REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS handoffs (
    id          TEXT PRIMARY KEY,
    url         TEXT NOT NULL,
    domain      TEXT NOT NULL,
    block_class TEXT NOT NULL,
    reason      TEXT NOT NULL DEFAULT '',
    status      TEXT NOT NULL DEFAULT 'pending',
    created_at  REAL NOT NULL,
    resolved_at REAL
);
CREATE INDEX IF NOT EXISTS handoffs_status_at ON handoffs(status, created_at);

-- Retrieval quality: one row per recorded search, per (slot, intent). No query or raw URL
-- is ever stored here; URLs exist only as SHA-256 hashes in the attribution table.
CREATE TABLE IF NOT EXISTS retrieval_events (
    id      INTEGER PRIMARY KEY AUTOINCREMENT,
    slot    TEXT NOT NULL,
    intent  TEXT NOT NULL,
    quality REAL NOT NULL,
    at      REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS retrieval_events_slot_intent ON retrieval_events(slot, intent, id);

-- Short-lived URL -> (slot, intent) attribution. ``credited`` flips to 1 when a readability
-- outcome consumes the attribution, which is what makes duplicate readability records no-ops.
CREATE TABLE IF NOT EXISTS retrieval_attributions (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    url_hash      TEXT NOT NULL,
    slot          TEXT NOT NULL,
    intent        TEXT NOT NULL,
    event_id      INTEGER NOT NULL,
    attributed_at REAL NOT NULL,
    expires_at    REAL NOT NULL,
    credited      INTEGER NOT NULL DEFAULT 0,
    UNIQUE (url_hash, slot, intent)
);
CREATE INDEX IF NOT EXISTS retrieval_attributions_url ON retrieval_attributions(url_hash, expires_at);
CREATE INDEX IF NOT EXISTS retrieval_attributions_expiry ON retrieval_attributions(expires_at);
CREATE INDEX IF NOT EXISTS retrieval_attributions_event ON retrieval_attributions(event_id);

-- One row per credited readability outcome, tied to the retrieval event that surfaced the URL
-- so it leaves the stats window together with that event.
CREATE TABLE IF NOT EXISTS retrieval_credits (
    id       INTEGER PRIMARY KEY AUTOINCREMENT,
    event_id INTEGER NOT NULL,
    slot     TEXT NOT NULL,
    intent   TEXT NOT NULL,
    url_hash TEXT NOT NULL,
    readable INTEGER NOT NULL,
    at       REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS retrieval_credits_slot_intent ON retrieval_credits(slot, intent, at);
CREATE INDEX IF NOT EXISTS retrieval_credits_event ON retrieval_credits(event_id);

-- Continuous learning: provider outcomes, separated from operational health
-- (backend_state/usage). One row per provider call, per (slot, intent). No raw
-- query, URL, or free text is stored -- only slot/intent labels, clamped
-- scores/counts, ok flag, and timestamp.
CREATE TABLE IF NOT EXISTS provider_outcomes (
    id                    INTEGER PRIMARY KEY AUTOINCREMENT,
    slot                  TEXT NOT NULL,
    intent                TEXT NOT NULL,
    relevance             REAL NOT NULL,
    authority             REAL NOT NULL,
    completeness          REAL NOT NULL,
    unique_urls           INTEGER NOT NULL,
    unique_auth_domains   INTEGER NOT NULL,
    overlap_ratio         REAL NOT NULL,
    top_k_contrib         REAL NOT NULL,
    ok                    INTEGER NOT NULL DEFAULT 1,
    at                    REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS provider_outcomes_slot_intent_at ON provider_outcomes(slot, intent, at);

-- Pairwise complementarity: one row per co-run of two slots. slot_a <= slot_b
-- alphabetically at write time so (a, b) and (b, a) are the same pair.
CREATE TABLE IF NOT EXISTS provider_pairs (
    id                INTEGER PRIMARY KEY AUTOINCREMENT,
    slot_a            TEXT NOT NULL,
    slot_b            TEXT NOT NULL,
    intent            TEXT NOT NULL,
    overlap           REAL NOT NULL,
    combined_quality  REAL NOT NULL,
    unique_a          INTEGER NOT NULL,
    unique_b          INTEGER NOT NULL,
    at                REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS provider_pairs_slot_intent_at ON provider_pairs(slot_a, slot_b, intent, at);
"""

_JOB_STATUSES = frozenset({"queued", "running", "succeeded", "failed"})
_JOB_TEXT_FIELDS = frozenset({"status", "output", "error"})


class Store:
    """Thread-safe SQLite store. Every public method takes the lock; no ORM in between."""

    def __init__(
        self,
        path: str | os.PathLike[str],
        policy: StorePolicy | None = None,
        *,
        max_bytes: int | None = None,
        low_water_bytes: int | None = None,
    ) -> None:
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.policy = policy or StorePolicy()
        self._max_bytes = int(
            max_bytes if max_bytes is not None else self.policy.cache_max_mb * 1024 * 1024
        )
        low = (
            low_water_bytes
            if low_water_bytes is not None
            else self.policy.cache_low_water_mb * 1024 * 1024
        )
        # A low-water mark above the cap would make one write delete an unbounded number of
        # rows; clamp it so the band always points downward.
        self._low_water_bytes = max(0, min(int(low), self._max_bytes))
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(
            str(self.path), check_same_thread=False, timeout=15, isolation_level=None
        )
        self._conn.row_factory = sqlite3.Row
        with self._lock:
            self._conn.execute("PRAGMA journal_mode=WAL")
            self._conn.execute("PRAGMA synchronous=NORMAL")
            self._conn.execute("PRAGMA busy_timeout=15000")
            self._conn.executescript(_SCHEMA)
            cols = {row[1] for row in self._conn.execute("PRAGMA table_info(usage)").fetchall()}
            if "quality_score" not in cols:
                self._conn.execute("ALTER TABLE usage ADD COLUMN quality_score REAL")

    # ── lifecycle ───────────────────────────────────────────────────────────────────

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    def __enter__(self) -> "Store":
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    def table_names(self) -> list[str]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' ORDER BY name"
            ).fetchall()
        return [row["name"] for row in rows]

    # ── internals ───────────────────────────────────────────────────────────────────

    def _execute(self, sql: str, params: Iterable[Any] = ()) -> sqlite3.Cursor:
        with self._lock:
            return self._conn.execute(sql, tuple(params))

    def _db_size_bytes(self) -> int:
        total = 0
        for suffix in ("", "-wal", "-shm"):
            try:
                total += os.path.getsize(str(self.path) + suffix)
            except OSError:
                continue
        return total

    def _payload_bytes(self) -> int:
        """Approximate live payload; the SQLite file itself does not shrink on DELETE."""
        with self._lock:
            cache = self._conn.execute(
                "SELECT COALESCE(SUM(LENGTH(value)), 0) AS n FROM cache"
            ).fetchone()["n"]
            jobs = self._conn.execute(
                "SELECT COALESCE(SUM(LENGTH(COALESCE(output, ''))), 0) AS n FROM jobs"
            ).fetchone()["n"]
            memory = self._conn.execute(
                "SELECT COALESCE(SUM(LENGTH(signals)), 0) AS n FROM domain_memory"
            ).fetchone()["n"]
        return int(cache) + int(jobs) + int(memory)

    def _get_meta(self, key: str) -> str | None:
        row = self._execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
        return row["value"] if row else None

    def _set_meta(self, key: str, value: str) -> None:
        self._execute(
            "INSERT INTO meta(key, value) VALUES (?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (key, value),
        )

    # ── cache ───────────────────────────────────────────────────────────────────────

    def cache_put(
        self,
        namespace: str,
        key: str,
        value: Mapping[str, Any] | list[Any],
        ttl: float,
        *,
        now: float | None = None,
    ) -> None:
        """Store one JSON value; triggers eviction when the file is over the cap."""
        stamp = time.time() if now is None else float(now)
        blob = json.dumps(value, ensure_ascii=False, separators=(",", ":"))
        with self._lock:
            self._execute(
                "INSERT INTO cache(namespace, key, value, created_at, last_hit_at, hits, expires_at) "
                "VALUES (?, ?, ?, ?, ?, 0, ?) "
                "ON CONFLICT(namespace, key) DO UPDATE SET "
                "value = excluded.value, expires_at = excluded.expires_at, "
                "created_at = excluded.created_at, last_hit_at = excluded.last_hit_at, hits = 0",
                (namespace, key, blob, stamp, stamp, stamp + max(0.0, float(ttl))),
            )
            self.maybe_evict(now=stamp)

    def cache_get(
        self, namespace: str, key: str, *, now: float | None = None
    ) -> dict[str, Any] | None:
        """Return a live cached value, or None. A hit updates ``last_hit_at`` and ``hits``."""
        stamp = time.time() if now is None else float(now)
        with self._lock:
            row = self._execute(
                "SELECT value, expires_at FROM cache WHERE namespace = ? AND key = ?",
                (namespace, key),
            ).fetchone()
            if row is None:
                return None
            if float(row["expires_at"]) <= stamp:
                self._execute(
                    "DELETE FROM cache WHERE namespace = ? AND key = ?", (namespace, key)
                )
                return None
            self._execute(
                "UPDATE cache SET last_hit_at = ?, hits = hits + 1 WHERE namespace = ? AND key = ?",
                (stamp, namespace, key),
            )
        try:
            decoded = json.loads(row["value"])
        except (TypeError, ValueError):
            return None
        return decoded if isinstance(decoded, dict) else {"value": decoded}

    def cache_clear(self, namespace: str | None = None) -> int:
        with self._lock:
            if namespace is None:
                cur = self._execute("DELETE FROM cache")
            else:
                cur = self._execute("DELETE FROM cache WHERE namespace = ?", (namespace,))
            return int(cur.rowcount or 0)

    def cache_count(self, namespace: str | None = None) -> int:
        with self._lock:
            if namespace is None:
                row = self._execute("SELECT COUNT(*) AS n FROM cache").fetchone()
            else:
                row = self._execute(
                    "SELECT COUNT(*) AS n FROM cache WHERE namespace = ?", (namespace,)
                ).fetchone()
        return int(row["n"])

    def cache_stats(self) -> dict[str, Any]:
        with self._lock:
            rows = self._execute(
                "SELECT namespace, COUNT(*) AS rows, "
                "COALESCE(SUM(LENGTH(value)), 0) AS payload, "
                "MIN(created_at) AS oldest, MAX(last_hit_at) AS newest "
                "FROM cache GROUP BY namespace ORDER BY namespace"
            ).fetchall()
            now = time.time()
            live = self._execute(
                "SELECT COUNT(*) AS n FROM cache WHERE expires_at > ?", (now,)
            ).fetchone()["n"]
        return {
            "size_bytes": self._db_size_bytes(),
            "max_bytes": self._max_bytes,
            "low_water_bytes": self._low_water_bytes,
            "rows": sum(int(r["rows"]) for r in rows),
            "live_rows": int(live),
            "namespaces": {
                r["namespace"]: {
                    "rows": int(r["rows"]),
                    "payload_bytes": int(r["payload"]),
                    "oldest": r["oldest"],
                    "newest_hit": r["newest"],
                }
                for r in rows
            },
        }

    # ── eviction ────────────────────────────────────────────────────────────────────

    def maybe_evict(self, *, now: float | None = None) -> dict[str, Any]:
        """Evict when the store is over the cap: expired rows first, then LRU to low water.

        The trigger is the on-disk size (the plan's cap is a file size). SQLite does not
        return deleted pages to the filesystem on its own, so the LRU phase walks the
        payload down to the low-water mark and then checkpoints. VACUUM, the only thing
        that shrinks the file, runs at most once per ``vacuum_interval_seconds``.
        """
        stamp = time.time() if now is None else float(now)
        last_prune = self._get_meta("last_usage_prune_at")
        if last_prune is None or stamp - float(last_prune) >= 86400:
            self.prune_usage(now=stamp)
        size = self._db_size_bytes()
        report: dict[str, Any] = {
            "triggered": False,
            "size_bytes": size,
            "max_bytes": self._max_bytes,
            "expired_deleted": 0,
            "lru_deleted": 0,
            "vacuumed": False,
        }
        if size <= self._max_bytes:
            return report

        report["triggered"] = True
        with self._lock:
            expired = self._execute("DELETE FROM cache WHERE expires_at <= ?", (stamp,))
            report["expired_deleted"] = int(expired.rowcount or 0)
            expired_memory = self._execute(
                "DELETE FROM domain_memory WHERE expires_at <= ?", (stamp,)
            )
            report["expired_deleted"] += int(expired_memory.rowcount or 0)

            deleted = 0
            payload = self._payload_bytes()
            if payload > self._low_water_bytes:
                rows = self._execute(
                    "SELECT namespace, key, LENGTH(value) AS n FROM cache "
                    "ORDER BY last_hit_at ASC, created_at ASC, rowid ASC"
                ).fetchall()
                doomed: list[tuple[str, str]] = []
                for row in rows:
                    if payload <= self._low_water_bytes:
                        break
                    doomed.append((row["namespace"], row["key"]))
                    payload -= int(row["n"])
                if doomed:
                    self._conn.executemany(
                        "DELETE FROM cache WHERE namespace = ? AND key = ?", doomed
                    )
                    deleted = len(doomed)
            report["lru_deleted"] = deleted
            self._execute("PRAGMA wal_checkpoint(TRUNCATE)")

            last_vacuum = self._get_meta("last_vacuum_at")
            due = (
                last_vacuum is None
                or stamp - float(last_vacuum) >= self.policy.vacuum_interval_seconds
            )
            if due and self._db_size_bytes() > self._max_bytes:
                self._conn.execute("VACUUM")
                self._set_meta("last_vacuum_at", str(stamp))
                report["vacuumed"] = True

        report["size_bytes"] = self._db_size_bytes()
        report["payload_bytes"] = self._payload_bytes()
        return report

    # ── backend state, circuit and latency ──────────────────────────────────────────

    def _row_to_state(self, row: sqlite3.Row | None, backend: str) -> BackendState:
        if row is None:
            return BackendState(backend=backend)
        try:
            decoded = json.loads(row["latency_samples"] or "[]")
            samples = [float(x) for x in decoded][-LATENCY_SAMPLE_WINDOW:]
        except (TypeError, ValueError):
            samples = []
        return BackendState(
            backend=backend,
            plan=row["plan"] or "paid",
            circuit_open_until=float(row["circuit_open_until"] or 0),
            consecutive_failures=int(row["consecutive_failures"] or 0),
            quota_exhausted_until=float(row["quota_exhausted_until"] or 0),
            latency_ema_ms=row["latency_ema_ms"],
            latency_p50_ms=_p50(samples),
            latency_samples=samples,
            last_error=row["last_error"],
            last_error_at=row["last_error_at"],
            last_ok_at=row["last_ok_at"],
        )

    def backend_state(self, backend: str) -> BackendState:
        with self._lock:
            row = self._execute(
                "SELECT * FROM backend_state WHERE backend = ?", (backend,)
            ).fetchone()
            state = self._row_to_state(row, backend)
            usage = self._execute(
                "SELECT COUNT(*) AS calls, "
                "COALESCE(SUM(CASE WHEN ok = 0 THEN 1 ELSE 0 END), 0) AS failures, "
                "COALESCE(SUM(cost_usd), 0) AS spend FROM usage WHERE backend = ?",
                (backend,),
            ).fetchone()
        state.calls = int(usage["calls"])
        state.failures = int(usage["failures"])
        state.spend_usd = round(float(usage["spend"]), 6)
        return state

    def all_backend_states(self) -> list[BackendState]:
        with self._lock:
            rows = self._execute("SELECT backend FROM backend_state ORDER BY backend").fetchall()
        return [self.backend_state(row["backend"]) for row in rows]

    def _ensure_state(self, backend: str, *, now: float) -> None:
        self._execute(
            "INSERT INTO backend_state(backend, updated_at) VALUES (?, ?) "
            "ON CONFLICT(backend) DO NOTHING",
            (backend, now),
        )

    def set_plan(self, backend: str, plan: str, *, now: float | None = None) -> None:
        if plan not in ("free", "paid"):
            raise ValueError(f"plan must be 'free' or 'paid', got {plan!r}")
        stamp = time.time() if now is None else float(now)
        with self._lock:
            self._ensure_state(backend, now=stamp)
            self._execute(
                "UPDATE backend_state SET plan = ?, updated_at = ? WHERE backend = ?",
                (plan, stamp, backend),
            )

    def get_plan(self, backend: str, default: str = "paid") -> str:
        with self._lock:
            row = self._execute(
                "SELECT plan FROM backend_state WHERE backend = ?", (backend,)
            ).fetchone()
        return (row["plan"] if row else default) or default

    def is_available(self, backend: str, *, now: float | None = None) -> bool:
        """Both breakers closed: circuit not open and the quota window not exhausted."""
        stamp = time.time() if now is None else float(now)
        state = self.backend_state(backend)
        return state.circuit_open_until <= stamp and state.quota_exhausted_until <= stamp

    def circuit_reason(self, backend: str, *, now: float | None = None) -> str:
        """Human-readable reason a backend is skipped, or ``""`` when it is available."""
        stamp = time.time() if now is None else float(now)
        state = self.backend_state(backend)
        if state.quota_exhausted_until > stamp:
            return f"quota exhausted for another {int(state.quota_exhausted_until - stamp)}s"
        if state.circuit_open_until > stamp:
            return f"circuit open for another {int(state.circuit_open_until - stamp)}s"
        return ""

    def record_success(
        self,
        backend: str,
        *,
        latency_ms: float | None = None,
        kind: str = "search",
        cost_usd: float = 0.0,
        quality_score: float | None = None,
        now: float | None = None,
    ) -> BackendState:
        """A success resets the failure count and both breakers (PLAN.md:21)."""
        stamp = time.time() if now is None else float(now)
        with self._lock:
            self._ensure_state(backend, now=stamp)
            row = self._execute(
                "SELECT latency_ema_ms, latency_samples FROM backend_state WHERE backend = ?",
                (backend,),
            ).fetchone()
            samples: list[float] = []
            try:
                samples = [
                    float(x)
                    for x in json.loads((row["latency_samples"] if row else "") or "[]")
                ]
            except (TypeError, ValueError):
                samples = []
            ema = row["latency_ema_ms"] if row else None
            if latency_ms is not None:
                value = max(0.0, float(latency_ms))
                samples.append(value)
                samples = samples[-LATENCY_SAMPLE_WINDOW:]
                ema = (
                    value
                    if ema is None
                    else (LATENCY_EMA_ALPHA * value + (1 - LATENCY_EMA_ALPHA) * float(ema))
                )
            self._execute(
                "UPDATE backend_state SET consecutive_failures = 0, circuit_open_until = 0, "
                "quota_exhausted_until = 0, latency_ema_ms = ?, latency_samples = ?, "
                "last_ok_at = ?, updated_at = ? WHERE backend = ?",
                (ema, json.dumps(samples), stamp, stamp, backend),
            )
            self._record_usage(
                backend, kind, True, latency_ms, cost_usd, stamp, quality_score=quality_score
            )
        return self.backend_state(backend)

    def record_failure(
        self,
        backend: str,
        *,
        error: str,
        quota: bool = False,
        latency_ms: float | None = None,
        kind: str = "search",
        now: float | None = None,
    ) -> BackendState:
        """Record a failure. A quota error opens the circuit for an hour on its own."""
        stamp = time.time() if now is None else float(now)
        with self._lock:
            self._ensure_state(backend, now=stamp)
            row = self._execute(
                "SELECT consecutive_failures FROM backend_state WHERE backend = ?", (backend,)
            ).fetchone()
            failures = int((row["consecutive_failures"] if row else 0) or 0) + 1
            circuit_until = 0.0
            quota_until = 0.0
            if quota:
                quota_until = stamp + self.policy.circuit_quota_seconds
                circuit_until = quota_until
            elif failures >= self.policy.circuit_failures:
                circuit_until = stamp + self.policy.circuit_open_seconds
            self._execute(
                "UPDATE backend_state SET consecutive_failures = ?, circuit_open_until = ?, "
                "quota_exhausted_until = ?, last_error = ?, last_error_at = ?, updated_at = ? "
                "WHERE backend = ?",
                (failures, circuit_until, quota_until, error[:2000], stamp, stamp, backend),
            )
            self._record_usage(backend, kind, False, latency_ms, 0.0, stamp)
        return self.backend_state(backend)

    def note_quota(
        self, backend: str, *, seconds: int | None = None, now: float | None = None
    ) -> None:
        """Open just the quota window (the pane can do this by hand after a plan change)."""
        stamp = time.time() if now is None else float(now)
        until = stamp + (seconds if seconds is not None else self.policy.circuit_quota_seconds)
        with self._lock:
            self._ensure_state(backend, now=stamp)
            self._execute(
                "UPDATE backend_state SET quota_exhausted_until = ?, updated_at = ? WHERE backend = ?",
                (until, stamp, backend),
            )

    def reset_backend(self, backend: str, *, now: float | None = None) -> None:
        """Clear circuit/quota breakers and last error for one backend or slot."""
        stamp = time.time() if now is None else float(now)
        with self._lock:
            self._ensure_state(backend, now=stamp)
            self._execute(
                "UPDATE backend_state SET consecutive_failures = 0, circuit_open_until = 0, "
                "quota_exhausted_until = 0, last_error = NULL, last_error_at = NULL, updated_at = ? "
                "WHERE backend = ?",
                (stamp, backend),
            )

    def _record_usage(
        self,
        backend: str,
        kind: str,
        ok: bool,
        latency_ms: float | None,
        cost_usd: float,
        stamp: float,
        *,
        quality_score: float | None = None,
    ) -> None:
        self._execute(
            "INSERT INTO usage(backend, kind, ok, latency_ms, cost_usd, at, quality_score) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            (backend, kind, 1 if ok else 0, latency_ms, float(cost_usd), stamp, quality_score),
        )

    def recent_backend_stats(
        self,
        backend: str,
        *,
        window_seconds: float = 7 * 86400,
        now: float | None = None,
    ) -> dict[str, Any]:
        """Rolling search reliability and average result quality for *backend*."""
        stamp = time.time() if now is None else float(now)
        cutoff = stamp - max(0.0, float(window_seconds))
        with self._lock:
            row = self._execute(
                "SELECT COUNT(*) AS calls, "
                "COALESCE(SUM(CASE WHEN ok = 1 THEN 1 ELSE 0 END), 0) AS ok_calls, "
                "AVG(CASE WHEN ok = 1 AND quality_score IS NOT NULL THEN quality_score END) AS avg_q "
                "FROM usage WHERE backend = ? AND kind = 'search' AND at >= ?",
                (backend, cutoff),
            ).fetchone()
        return {
            "calls": int(row["calls"] or 0),
            "ok": int(row["ok_calls"] or 0),
            "avg_quality": float(row["avg_q"]) if row["avg_q"] is not None else None,
        }

    def prune_usage(self, *, now: float | None = None) -> int:
        """Delete usage rows older than ``usage_retention_days`` and stamp ``last_usage_prune_at``."""
        stamp = time.time() if now is None else float(now)
        days = max(1, int(self.policy.usage_retention_days))
        cutoff = stamp - days * 86400
        with self._lock:
            cursor = self._execute("DELETE FROM usage WHERE at < ?", (cutoff,))
            self._set_meta("last_usage_prune_at", str(stamp))
            return int(cursor.rowcount or 0)

    # ── retrieval quality (per-slot, per-intent) ────────────────────────────────────
    #
    # Semantics, stated once here because the router depends on them:
    # * ``record_retrieval`` always counts as one call for (slot, intent) -- including a
    #   failure recorded as ``quality=0.0`` with no URLs -- and attributes each URL to
    #   (slot, intent) for ``RETRIEVAL_ATTRIBUTION_TTL_SECONDS`` via its SHA-256 hash.
    # * ``record_readability`` consumes the URL's live attributions exactly once: it credits
    #   (one read, plus one readable when true) every slot attributed under the *latest*
    #   intent for that URL, and marks all live attributions for the URL consumed, so
    #   duplicate readability records -- even with the opposite outcome -- change nothing.
    #   Re-attributing the URL in a later retrieval re-arms it. Unknown or expired URLs are
    #   a no-op. The first readability outcome wins.
    # * ``retrieval_stats`` is a bounded recent window: the latest
    #   ``RETRIEVAL_WINDOW_CALLS`` events for (slot, intent) within
    #   ``RETRIEVAL_WINDOW_SECONDS``. Reads/readable count only credits whose retrieval
    #   event is still in that window. ``avg_quality`` is ``None`` when there are no calls
    #   (mirroring ``recent_backend_stats``), so callers can fall back to a neutral prior.
    # * No raw query or URL is stored: slot/intent are the only labels, URLs only as hashes.
    #   Intent is normalised to stripped lowercase; slot is stripped but case-preserved.

    @staticmethod
    def _retrieval_slot(value: Any) -> str:
        if not isinstance(value, str) or not value.strip():
            raise ValueError("slot must be a non-empty string")
        return value.strip()

    @staticmethod
    def _retrieval_intent(value: Any) -> str:
        if not isinstance(value, str) or not value.strip():
            raise ValueError("intent must be a non-empty string")
        return value.strip().lower()

    @staticmethod
    def _retrieval_quality(value: Any) -> float:
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise ValueError("quality must be a number in 0..1")
        score = float(value)
        if not math.isfinite(score):
            raise ValueError("quality must be finite")
        # Telemetry must never break routing on an out-of-range score: clamp, don't crash.
        return max(0.0, min(1.0, score))

    @staticmethod
    def _url_hash(url: str) -> str:
        return hashlib.sha256(url.strip().encode("utf-8")).hexdigest()

    @classmethod
    def _retrieval_url_hashes(cls, urls: Iterable[Any]) -> list[str]:
        if isinstance(urls, (str, bytes)) or urls is None:
            raise TypeError("urls must be an iterable of URL strings, not a single string")
        hashes: list[str] = []
        seen: set[str] = set()
        for url in urls:
            if not isinstance(url, str) or not url.strip():
                continue
            digest = cls._url_hash(url)
            if digest in seen:
                continue
            seen.add(digest)
            hashes.append(digest)
            if len(hashes) >= RETRIEVAL_MAX_URLS_PER_CALL:
                break
        return hashes

    def _prune_retrieval_window(self, slot: str, intent: str, stamp: float) -> None:
        """Physically drop this (slot, intent)'s events outside the bounded window.

        Caller must hold the lock and (for writes) a transaction. Credits and attributions
        tied to a dropped event go with it, keeping storage proportional to the window.
        """
        cutoff = stamp - RETRIEVAL_WINDOW_SECONDS
        rows = self._execute(
            "SELECT id FROM retrieval_events WHERE slot = ? AND intent = ? AND at >= ? "
            "ORDER BY id DESC",
            (slot, intent, cutoff),
        ).fetchall()
        keep = {int(row["id"]) for row in rows[:RETRIEVAL_WINDOW_CALLS]}
        doomed_rows = [
            int(row["id"])
            for row in self._execute(
                "SELECT id FROM retrieval_events WHERE slot = ? AND intent = ? ORDER BY id ASC",
                (slot, intent),
            ).fetchall()
            if int(row["id"]) not in keep
        ]
        if not doomed_rows:
            return
        doomed = [(event_id,) for event_id in doomed_rows]
        with self._lock:
            self._conn.executemany("DELETE FROM retrieval_credits WHERE event_id = ?", doomed)
            self._conn.executemany(
                "DELETE FROM retrieval_attributions WHERE event_id = ?", doomed
            )
            self._conn.executemany("DELETE FROM retrieval_events WHERE id = ?", doomed)

    def record_retrieval(
        self,
        slot: str,
        intent: str,
        quality: float,
        urls: list[str],
        *,
        now: float | None = None,
    ) -> None:
        """Record one search for *slot* under *intent* with result *quality* in 0..1.

        Counts as a call even when *quality* is 0.0 and *urls* is empty (a failure).
        Each URL (at most ``RETRIEVAL_MAX_URLS_PER_CALL`` unique ones) is attributed to
        (slot, intent) for ``RETRIEVAL_ATTRIBUTION_TTL_SECONDS`` by SHA-256 hash only.
        Finite out-of-range quality is clamped to 0..1; NaN/inf/non-numeric quality and
        empty slot/intent raise ``ValueError``.
        """
        clean_slot = self._retrieval_slot(slot)
        clean_intent = self._retrieval_intent(intent)
        score = self._retrieval_quality(quality)
        hashes = self._retrieval_url_hashes(urls)
        stamp = time.time() if now is None else float(now)
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                self._execute(
                    "DELETE FROM retrieval_attributions WHERE expires_at <= ?", (stamp,)
                )
                cursor = self._execute(
                    "INSERT INTO retrieval_events(slot, intent, quality, at) VALUES (?, ?, ?, ?)",
                    (clean_slot, clean_intent, score, stamp),
                )
                event_id = int(cursor.lastrowid)
                expires = stamp + RETRIEVAL_ATTRIBUTION_TTL_SECONDS
                for digest in hashes:
                    self._execute(
                        "INSERT INTO retrieval_attributions"
                        "(url_hash, slot, intent, event_id, attributed_at, expires_at, credited) "
                        "VALUES (?, ?, ?, ?, ?, ?, 0) "
                        "ON CONFLICT(url_hash, slot, intent) DO UPDATE SET "
                        "event_id = excluded.event_id, attributed_at = excluded.attributed_at, "
                        "expires_at = excluded.expires_at, credited = 0",
                        (digest, clean_slot, clean_intent, event_id, stamp, expires),
                    )
                self._prune_retrieval_window(clean_slot, clean_intent, stamp)
                self._conn.execute("COMMIT")
            except BaseException:
                self._conn.execute("ROLLBACK")
                raise

    def record_readability(
        self, url: str, readable: bool, *, now: float | None = None
    ) -> None:
        """Credit the slots attributed to *url* with one readability outcome, exactly once.

        All slots attributed under the URL's latest intent (most recent live attribution,
        insertion order breaking ties) get one read -- plus one readable when *readable* --
        and every live attribution for the URL is consumed, so duplicates are idempotent
        and the first outcome wins. Unknown or expired URLs are a no-op; a later retrieval
        re-attributing the URL re-arms it. *readable* must be a bool.
        """
        if not isinstance(readable, bool):
            raise TypeError("readable must be a bool")
        if not isinstance(url, str) or not url.strip():
            raise ValueError("url must be a non-empty string")
        digest = self._url_hash(url)
        stamp = time.time() if now is None else float(now)
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                self._execute(
                    "DELETE FROM retrieval_attributions WHERE url_hash = ? AND expires_at <= ?",
                    (digest, stamp),
                )
                rows = self._execute(
                    "SELECT id, slot, intent, event_id, attributed_at FROM retrieval_attributions "
                    "WHERE url_hash = ? AND credited = 0 ORDER BY attributed_at ASC, event_id ASC",
                    (digest,),
                ).fetchall()
                if rows:
                    latest = rows[-1]
                    latest_intent = str(latest["intent"])
                    for row in rows:
                        if str(row["intent"]) == latest_intent:
                            self._execute(
                                "INSERT INTO retrieval_credits"
                                "(event_id, slot, intent, url_hash, readable, at) "
                                "VALUES (?, ?, ?, ?, ?, ?)",
                                (
                                    int(row["event_id"]),
                                    str(row["slot"]),
                                    str(row["intent"]),
                                    digest,
                                    1 if readable else 0,
                                    stamp,
                                ),
                            )
                        self._execute(
                            "UPDATE retrieval_attributions SET credited = 1 WHERE id = ?",
                            (int(row["id"]),),
                        )
                self._conn.execute("COMMIT")
            except BaseException:
                self._conn.execute("ROLLBACK")
                raise

    def retrieval_stats(
        self, slot: str, intent: str, *, now: float | None = None
    ) -> dict[str, Any]:
        """Bounded recent-window stats for (slot, intent).

        Returns ``{"calls", "avg_quality", "reads", "readable"}`` where *calls* is the
        number of retrievals in the window, *avg_quality* their mean quality (``None``
        when no calls), *reads* the credited readability outcomes tied to events still
        in the window, and *readable* how many of those reads were readable. Unknown or
        empty slot/intent yields the zero dict rather than raising.
        """
        if (
            not isinstance(slot, str)
            or not slot.strip()
            or not isinstance(intent, str)
            or not intent.strip()
        ):
            return {"calls": 0, "avg_quality": None, "reads": 0, "readable": 0}
        clean_slot = slot.strip()
        clean_intent = intent.strip().lower()
        stamp = time.time() if now is None else float(now)
        cutoff = stamp - RETRIEVAL_WINDOW_SECONDS
        window_sql = (
            "SELECT id, quality FROM retrieval_events "
            "WHERE slot = ? AND intent = ? AND at >= ? ORDER BY id DESC LIMIT ?"
        )
        params: tuple[Any, ...] = (clean_slot, clean_intent, cutoff, RETRIEVAL_WINDOW_CALLS)
        with self._lock:
            events = self._conn.execute(
                f"SELECT COUNT(*) AS calls, AVG(quality) AS avg_q FROM ({window_sql})", params
            ).fetchone()
            credits = self._conn.execute(
                "SELECT COUNT(*) AS reads, COALESCE(SUM(readable), 0) AS readable "
                "FROM retrieval_credits WHERE slot = ? AND intent = ? "
                f"AND event_id IN (SELECT id FROM ({window_sql}))",
                (clean_slot, clean_intent) + params,
            ).fetchone()
        avg = events["avg_q"]
        return {
            "calls": int(events["calls"] or 0),
            "avg_quality": float(avg) if avg is not None else None,
            "reads": int(credits["reads"] or 0),
            "readable": int(credits["readable"] or 0),
        }

    # ── continuous learning: provider outcomes & pairwise complementarity ──────────
    #
    # Semantics, stated once here:
    # * ``provider_outcomes`` is retrieval-quality learning, SEPARATE from operational
    #   health (``backend_state``/``usage`` circuit breakers). ``ok`` records that the
    #   provider call itself succeeded; the Beta posterior below (for Thompson sampling
    #   of retrieval quality) is computed over ok rows only -- a failed call neither
    #   earns reward nor counts against beta. Low reward on a successful call does
    #   count against beta.
    # * Both new tables keep only slot/intent, clamped scores/counts, and timestamps --
    #   never a raw query or raw URL.
    # * Bounded storage: like ``retrieval_events``, writes prune the affected
    #   (slot, intent) / (slot_a, slot_b, intent) group to the latest
    #   ``RETRIEVAL_WINDOW_CALLS`` rows within ``RETRIEVAL_WINDOW_SECONDS`` of the
    #   write stamp; stats apply the same window, so ageing-out without a new write
    #   also works. Slot is stripped/case-preserved, intent stripped/lowercased,
    #   exactly as in the retrieval-quality section above.
    # * ``provider_pairs`` is always stored canonically (slot_a <= slot_b), so
    #   recording/reading (a, b) and (b, a) address the same rows.

    @staticmethod
    def _clamped01(value: Any, name: str) -> float:
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise ValueError(f"{name} must be a number in 0..1")
        score = float(value)
        if not math.isfinite(score):
            raise ValueError(f"{name} must be finite")
        return max(0.0, min(1.0, score))

    @staticmethod
    def _nonnegative_int(value: Any, name: str) -> int:
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise ValueError(f"{name} must be a non-negative integer")
        if isinstance(value, float) and not math.isfinite(value):
            raise ValueError(f"{name} must be finite")
        return max(0, int(value))

    def _prune_provider_outcomes(self, slot: str, intent: str, stamp: float) -> None:
        """Drop (slot, intent) outcome rows outside the bounded window.

        Caller must hold the lock and (for writes) a transaction.
        """
        cutoff = stamp - RETRIEVAL_WINDOW_SECONDS
        rows = self._execute(
            "SELECT id FROM provider_outcomes WHERE slot = ? AND intent = ? AND at >= ? "
            "ORDER BY id DESC",
            (slot, intent, cutoff),
        ).fetchall()
        keep = {int(row["id"]) for row in rows[:RETRIEVAL_WINDOW_CALLS]}
        doomed = [
            (int(row["id"]),)
            for row in self._execute(
                "SELECT id FROM provider_outcomes WHERE slot = ? AND intent = ? ORDER BY id ASC",
                (slot, intent),
            ).fetchall()
            if int(row["id"]) not in keep
        ]
        if doomed:
            with self._lock:
                self._conn.executemany("DELETE FROM provider_outcomes WHERE id = ?", doomed)

    def _prune_provider_pairs(self, slot_a: str, slot_b: str, intent: str, stamp: float) -> None:
        """Drop (slot_a, slot_b, intent) pair rows outside the bounded window.

        Caller must hold the lock and (for writes) a transaction. Slots must
        already be in canonical (slot_a <= slot_b) order.
        """
        cutoff = stamp - RETRIEVAL_WINDOW_SECONDS
        rows = self._execute(
            "SELECT id FROM provider_pairs "
            "WHERE slot_a = ? AND slot_b = ? AND intent = ? AND at >= ? ORDER BY id DESC",
            (slot_a, slot_b, intent, cutoff),
        ).fetchall()
        keep = {int(row["id"]) for row in rows[:RETRIEVAL_WINDOW_CALLS]}
        doomed = [
            (int(row["id"]),)
            for row in self._execute(
                "SELECT id FROM provider_pairs "
                "WHERE slot_a = ? AND slot_b = ? AND intent = ? ORDER BY id ASC",
                (slot_a, slot_b, intent),
            ).fetchall()
            if int(row["id"]) not in keep
        ]
        if doomed:
            with self._lock:
                self._conn.executemany("DELETE FROM provider_pairs WHERE id = ?", doomed)

    def record_provider_outcome(
        self,
        slot: str,
        intent: str,
        *,
        relevance: float,
        authority: float,
        completeness: float,
        unique_urls: int = 0,
        unique_auth_domains: int = 0,
        overlap_ratio: float = 0.0,
        top_k_contrib: float = 0.0,
        ok: bool = True,
        now: float | None = None,
    ) -> None:
        """Record one provider outcome for (slot, intent) for continuous learning.

        Float scores are clamped to 0..1, counts to >= 0; non-numeric/non-finite
        values and empty slot/intent raise ``ValueError``. ``ok`` is the call's own
        success flag, stored separately from its scores (see ``learning_stats``).
        The (slot, intent) group is pruned to ``RETRIEVAL_WINDOW_CALLS`` /
        ``RETRIEVAL_WINDOW_SECONDS``.
        """
        clean_slot = self._retrieval_slot(slot)
        clean_intent = self._retrieval_intent(intent)
        rel = self._clamped01(relevance, "relevance")
        auth = self._clamped01(authority, "authority")
        comp = self._clamped01(completeness, "completeness")
        ov = self._clamped01(overlap_ratio, "overlap_ratio")
        topk = self._clamped01(top_k_contrib, "top_k_contrib")
        n_urls = self._nonnegative_int(unique_urls, "unique_urls")
        n_auth = self._nonnegative_int(unique_auth_domains, "unique_auth_domains")
        stamp = time.time() if now is None else float(now)
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                self._execute(
                    "INSERT INTO provider_outcomes"
                    "(slot, intent, relevance, authority, completeness, unique_urls, "
                    "unique_auth_domains, overlap_ratio, top_k_contrib, ok, at) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        clean_slot,
                        clean_intent,
                        rel,
                        auth,
                        comp,
                        n_urls,
                        n_auth,
                        ov,
                        topk,
                        1 if ok else 0,
                        stamp,
                    ),
                )
                self._prune_provider_outcomes(clean_slot, clean_intent, stamp)
                self._conn.execute("COMMIT")
            except BaseException:
                self._conn.execute("ROLLBACK")
                raise

    def record_pair_complementarity(
        self,
        slot_a: str,
        slot_b: str,
        intent: str,
        *,
        overlap: float,
        combined_quality: float,
        unique_a: int = 0,
        unique_b: int = 0,
        now: float | None = None,
    ) -> None:
        """Record one co-run of two slots under *intent*.

        A pair of identical slots is ignored (no row, no error beyond the usual
        non-empty slot/intent validation). Otherwise the pair is stored
        canonically: slot_a <= slot_b alphabetically, swapping ``unique_a`` /
        ``unique_b`` along with the slots when the caller passed them reversed.
        Floats are clamped to 0..1, counts to >= 0. The (slot_a, slot_b, intent)
        group is pruned to ``RETRIEVAL_WINDOW_CALLS`` / ``RETRIEVAL_WINDOW_SECONDS``.
        """
        clean_a = self._retrieval_slot(slot_a)
        clean_b = self._retrieval_slot(slot_b)
        clean_intent = self._retrieval_intent(intent)
        if clean_a == clean_b:
            return
        ov = self._clamped01(overlap, "overlap")
        cq = self._clamped01(combined_quality, "combined_quality")
        ua = self._nonnegative_int(unique_a, "unique_a")
        ub = self._nonnegative_int(unique_b, "unique_b")
        if clean_a > clean_b:
            clean_a, clean_b = clean_b, clean_a
            ua, ub = ub, ua
        stamp = time.time() if now is None else float(now)
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                self._execute(
                    "INSERT INTO provider_pairs"
                    "(slot_a, slot_b, intent, overlap, combined_quality, unique_a, unique_b, at) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                    (clean_a, clean_b, clean_intent, ov, cq, ua, ub, stamp),
                )
                self._prune_provider_pairs(clean_a, clean_b, clean_intent, stamp)
                self._conn.execute("COMMIT")
            except BaseException:
                self._conn.execute("ROLLBACK")
                raise

    def learning_stats(
        self, slot: str, intent: str, *, now: float | None = None
    ) -> dict[str, Any]:
        """Retrieval stats plus bounded-window provider-outcome aggregates.

        ``calls``/``avg_quality``/``reads``/``readable`` come from
        ``retrieval_stats``; the ``outcome_*``/``avg_*`` fields aggregate the
        latest ``RETRIEVAL_WINDOW_CALLS`` outcome rows for (slot, intent) within
        ``RETRIEVAL_WINDOW_SECONDS`` (averages are ``None`` when there are none).
        ``alpha``/``beta`` are the Beta posterior for retrieval quality (Thompson
        sampling), SEPARATE from operational health, over ok rows only:
        ``reward = 0.45*relevance + 0.30*authority + 0.25*completeness``,
        ``alpha = round(1 + sum_reward, 4)``,
        ``beta = round(1 + max(0, ok_calls - sum_reward), 4)``.
        Unknown/empty slot/intent yields the zero dict (alpha = beta = 1.0).
        """
        zero: dict[str, Any] = {
            "calls": 0,
            "avg_quality": None,
            "reads": 0,
            "readable": 0,
            "outcome_calls": 0,
            "ok_calls": 0,
            "avg_relevance": None,
            "avg_authority": None,
            "avg_completeness": None,
            "avg_unique_urls": None,
            "avg_unique_auth_domains": None,
            "avg_overlap": None,
            "avg_top_k_contrib": None,
            "alpha": 1.0,
            "beta": 1.0,
        }
        if (
            not isinstance(slot, str)
            or not slot.strip()
            or not isinstance(intent, str)
            or not intent.strip()
        ):
            return dict(zero)
        clean_slot = slot.strip()
        clean_intent = intent.strip().lower()
        stamp = time.time() if now is None else float(now)
        retrieval = self.retrieval_stats(clean_slot, clean_intent, now=stamp)
        cutoff = stamp - RETRIEVAL_WINDOW_SECONDS
        window_sql = (
            "SELECT relevance, authority, completeness, unique_urls, unique_auth_domains, "
            "overlap_ratio, top_k_contrib, ok FROM provider_outcomes "
            "WHERE slot = ? AND intent = ? AND at >= ? ORDER BY id DESC LIMIT ?"
        )
        params: tuple[Any, ...] = (clean_slot, clean_intent, cutoff, RETRIEVAL_WINDOW_CALLS)
        with self._lock:
            row = self._conn.execute(
                "SELECT COUNT(*) AS outcome_calls, COALESCE(SUM(ok), 0) AS ok_calls, "
                "AVG(relevance) AS avg_relevance, AVG(authority) AS avg_authority, "
                "AVG(completeness) AS avg_completeness, AVG(unique_urls) AS avg_unique_urls, "
                "AVG(unique_auth_domains) AS avg_unique_auth_domains, "
                "AVG(overlap_ratio) AS avg_overlap, AVG(top_k_contrib) AS avg_top_k_contrib, "
                "COALESCE(SUM(CASE WHEN ok = 1 THEN "
                "0.45 * relevance + 0.30 * authority + 0.25 * completeness ELSE 0.0 END), 0.0) "
                f"AS reward_sum FROM ({window_sql})",
                params,
            ).fetchone()

        def _avg(key: str) -> float | None:
            value = row[key]
            return float(value) if value is not None else None

        ok_calls = int(row["ok_calls"] or 0)
        reward_sum = float(row["reward_sum"] or 0.0) if ok_calls else 0.0
        return {
            "calls": int(retrieval["calls"]),
            "avg_quality": retrieval["avg_quality"],
            "reads": int(retrieval["reads"]),
            "readable": int(retrieval["readable"]),
            "outcome_calls": int(row["outcome_calls"] or 0),
            "ok_calls": ok_calls,
            "avg_relevance": _avg("avg_relevance"),
            "avg_authority": _avg("avg_authority"),
            "avg_completeness": _avg("avg_completeness"),
            "avg_unique_urls": _avg("avg_unique_urls"),
            "avg_unique_auth_domains": _avg("avg_unique_auth_domains"),
            "avg_overlap": _avg("avg_overlap"),
            "avg_top_k_contrib": _avg("avg_top_k_contrib"),
            "alpha": round(1.0 + reward_sum, 4),
            "beta": round(1.0 + max(0.0, ok_calls - reward_sum), 4),
        }

    def pair_stats(
        self,
        slot_a: str,
        slot_b: str,
        intent: str | None = None,
        *,
        now: float | None = None,
    ) -> dict[str, Any]:
        """Bounded-window complementarity stats for a (canonicalised) slot pair.

        Returns ``slot_a``/``slot_b`` in canonical order, the normalised
        *intent* (``None`` when unfiltered, aggregating across intents), plus
        ``co_runs``, ``avg_overlap``, ``complementarity``
        (``round(1 - avg_overlap, 4)``, ``None`` when no co-runs),
        ``avg_combined_quality``, and total ``unique_a``/``unique_b``. The
        window is the latest ``RETRIEVAL_WINDOW_CALLS`` rows per (pair, intent)
        within ``RETRIEVAL_WINDOW_SECONDS``. Empty/identical slots (or an empty
        intent) yield the zero dict rather than raising.
        """
        ret_a: Any = slot_a.strip() if isinstance(slot_a, str) else slot_a
        ret_b: Any = slot_b.strip() if isinstance(slot_b, str) else slot_b
        ret_intent: Any = (
            None
            if intent is None
            else (intent.strip().lower() if isinstance(intent, str) else intent)
        )
        if isinstance(ret_a, str) and isinstance(ret_b, str) and ret_a and ret_b and ret_a > ret_b:
            ret_a, ret_b = ret_b, ret_a
        zero: dict[str, Any] = {
            "slot_a": ret_a,
            "slot_b": ret_b,
            "intent": ret_intent,
            "co_runs": 0,
            "avg_overlap": None,
            "complementarity": None,
            "avg_combined_quality": None,
            "unique_a": 0,
            "unique_b": 0,
        }
        if (
            not isinstance(ret_a, str)
            or not ret_a
            or not isinstance(ret_b, str)
            or not ret_b
            or ret_a == ret_b
            or (intent is not None and (not isinstance(ret_intent, str) or not ret_intent))
        ):
            return dict(zero)
        clean_a, clean_b = ret_a, ret_b  # already canonical (sorted above)
        stamp = time.time() if now is None else float(now)
        cutoff = stamp - RETRIEVAL_WINDOW_SECONDS
        where = "slot_a = ? AND slot_b = ? AND at >= ?"
        params: list[Any] = [clean_a, clean_b, cutoff]
        if ret_intent is not None:
            where += " AND intent = ?"
            params.append(ret_intent)
        params.append(RETRIEVAL_WINDOW_CALLS)
        window_sql = (
            "SELECT overlap, combined_quality, unique_a, unique_b FROM ("
            "SELECT *, ROW_NUMBER() OVER (PARTITION BY slot_a, slot_b, intent "
            f"ORDER BY id DESC) AS rn FROM provider_pairs WHERE {where}"
            ") WHERE rn <= ?"
        )
        with self._lock:
            row = self._conn.execute(
                "SELECT COUNT(*) AS co_runs, AVG(overlap) AS avg_overlap, "
                "AVG(combined_quality) AS avg_combined_quality, "
                "COALESCE(SUM(unique_a), 0) AS unique_a, "
                f"COALESCE(SUM(unique_b), 0) AS unique_b FROM ({window_sql})",
                tuple(params),
            ).fetchone()
        co_runs = int(row["co_runs"] or 0)
        avg_overlap = float(row["avg_overlap"]) if row["avg_overlap"] is not None else None
        return {
            "slot_a": clean_a,
            "slot_b": clean_b,
            "intent": ret_intent,
            "co_runs": co_runs,
            "avg_overlap": avg_overlap,
            "complementarity": round(1.0 - avg_overlap, 4) if avg_overlap is not None else None,
            "avg_combined_quality": (
                float(row["avg_combined_quality"]) if row["avg_combined_quality"] is not None else None
            ),
            "unique_a": int(row["unique_a"] or 0),
            "unique_b": int(row["unique_b"] or 0),
        }

    def complementarity_summary(
        self, *, intent: str | None = None, now: float | None = None
    ) -> dict[str, Any]:
        """Per-provider and per-pair learning summary, optionally for one intent.

        ``providers`` is one dict per slot seen in provider outcomes or in
        retrieval events (within the window), sorted by slot. With
        ``intent=None`` outcome rows are pooled across intents (each intent
        contributing its own bounded window) and reads/readable sum the
        per-intent ``retrieval_stats``; with an intent, everything is filtered
        to it.        ``calls``/``ok_calls`` count total and successful outcome rows, ``avg_*``
        average over ``ok = 1`` rows only (``None`` when none) so operational
        failures never distort displayed retrieval quality, ``readability_rate`` is
        readable/reads (``None`` when no reads), and ``quality_score`` is
        ``0.45*avg_relevance + 0.30*avg_authority + 0.25*avg_completeness``
        when ``ok_calls > 0``, else ``None``.

        ``pairs`` groups co-runs by canonical pair (pooled across intents when
        ``intent=None``, with ``intent=None`` in the dict). Each pair dict has
        ``score = avg_combined_quality * (0.6 + 0.4 * complementarity)``.
        ``recommended_combos`` is the top 5 pairs by descending score.
        An empty/invalid intent yields empty lists.
        """
        if intent is not None and (not isinstance(intent, str) or not intent.strip()):
            return {"providers": [], "pairs": [], "recommended_combos": []}
        clean_intent = intent.strip().lower() if intent is not None else None
        stamp = time.time() if now is None else float(now)
        cutoff = stamp - RETRIEVAL_WINDOW_SECONDS

        outcome_where = "at >= ?"
        outcome_params: list[Any] = [cutoff]
        if clean_intent is not None:
            outcome_where += " AND intent = ?"
            outcome_params.append(clean_intent)
        outcome_params.append(RETRIEVAL_WINDOW_CALLS)
        pair_params: list[Any] = [cutoff]
        if clean_intent is not None:
            pair_params.append(clean_intent)
        pair_params.append(RETRIEVAL_WINDOW_CALLS)
        with self._lock:
            outcome_rows = self._conn.execute(
                "SELECT * FROM (SELECT *, ROW_NUMBER() OVER (PARTITION BY slot, intent "
                f"ORDER BY id DESC) AS rn FROM provider_outcomes WHERE {outcome_where}) "
                "WHERE rn <= ? ORDER BY slot ASC",
                tuple(outcome_params),
            ).fetchall()
            pair_rows = self._conn.execute(
                "SELECT * FROM (SELECT *, ROW_NUMBER() OVER ("
                "PARTITION BY slot_a, slot_b, intent ORDER BY id DESC) AS rn "
                f"FROM provider_pairs WHERE {outcome_where}) WHERE rn <= ? "
                "ORDER BY slot_a ASC, slot_b ASC",
                tuple(pair_params),
            ).fetchall()
            if clean_intent is not None:
                combo_rows = self._conn.execute(
                    "SELECT DISTINCT slot, intent FROM retrieval_events WHERE intent = ?",
                    (clean_intent,),
                ).fetchall()
            else:
                combo_rows = self._conn.execute(
                    "SELECT DISTINCT slot, intent FROM retrieval_events"
                ).fetchall()

        # Reads/readable per slot: sum the per-(slot, intent) retrieval windows.
        retrieval_by_slot: dict[str, dict[str, int]] = {}
        for combo in combo_rows:
            stats = self.retrieval_stats(str(combo["slot"]), str(combo["intent"]), now=stamp)
            if stats["calls"] == 0 and stats["reads"] == 0:
                continue
            acc = retrieval_by_slot.setdefault(str(combo["slot"]), {"reads": 0, "readable": 0})
            acc["reads"] += int(stats["reads"])
            acc["readable"] += int(stats["readable"])

        outcomes_by_slot: dict[str, list[Any]] = {}
        for row in outcome_rows:
            outcomes_by_slot.setdefault(str(row["slot"]), []).append(row)

        providers: list[dict[str, Any]] = []
        for slot in sorted(set(outcomes_by_slot) | set(retrieval_by_slot)):
            rows = outcomes_by_slot.get(slot, [])
            calls = len(rows)
            ok_rows = [r for r in rows if int(r["ok"])]
            ok_calls = len(ok_rows)

            def _mean(key: str, _rows: list[Any] = ok_rows, _ok: int = ok_calls) -> float | None:
                if _ok == 0:
                    return None
                return sum(float(r[key]) for r in _rows) / _ok

            avg_rel = _mean("relevance")
            avg_auth = _mean("authority")
            avg_comp = _mean("completeness")
            retr = retrieval_by_slot.get(slot, {"reads": 0, "readable": 0})
            reads = int(retr["reads"])
            readable = int(retr["readable"])
            providers.append(
                {
                    "slot": slot,
                    "calls": calls,
                    "ok_calls": ok_calls,
                    "avg_relevance": avg_rel,
                    "avg_authority": avg_auth,
                    "avg_completeness": avg_comp,
                    "avg_unique_urls": _mean("unique_urls"),
                    "avg_unique_auth_domains": _mean("unique_auth_domains"),
                    "avg_overlap": _mean("overlap_ratio"),
                    "avg_top_k_contrib": _mean("top_k_contrib"),
                    "readability_rate": (readable / reads) if reads > 0 else None,
                    "quality_score": (
                        None
                        if ok_calls == 0
                        else (
                            0.55 * min(1.0, max(0.0, float(_mean("top_k_contrib") or 0.0) * 1.8))
                            + 0.25 * float(avg_auth)
                            + 0.15 * float(avg_rel)
                            + 0.05 * float(avg_comp)
                        )
                    ),
                    "reads": reads,
                    "readable": readable,
                }
            )

        pair_groups: dict[tuple[str, str, str | None], list[Any]] = {}
        for row in pair_rows:
            key = (str(row["slot_a"]), str(row["slot_b"]), clean_intent)
            pair_groups.setdefault(key, []).append(row)

        pairs: list[dict[str, Any]] = []
        for (slot_a, slot_b, grp_intent), rows in sorted(
            pair_groups.items(), key=lambda item: (item[0][0], item[0][1], item[0][2] or "")
        ):
            co_runs = len(rows)
            avg_overlap = sum(float(r["overlap"]) for r in rows) / co_runs
            avg_combined = sum(float(r["combined_quality"]) for r in rows) / co_runs
            complementarity = round(1.0 - avg_overlap, 4)
            pairs.append(
                {
                    "slot_a": slot_a,
                    "slot_b": slot_b,
                    "intent": grp_intent,
                    "co_runs": co_runs,
                    "avg_overlap": avg_overlap,
                    "complementarity": complementarity,
                    "avg_combined_quality": avg_combined,
                    "unique_a": sum(int(r["unique_a"]) for r in rows),
                    "unique_b": sum(int(r["unique_b"]) for r in rows),
                    "score": avg_combined * (0.6 + 0.4 * complementarity),
                }
            )
        recommended = [
            dict(pair)
            for pair in sorted(
                pairs,
                key=lambda p: (-float(p["score"]), p["slot_a"], p["slot_b"], p["intent"] or ""),
            )[:5]
        ]
        return {"providers": providers, "pairs": pairs, "recommended_combos": recommended}

    # ── usage ───────────────────────────────────────────────────────────────────────

    def usage_summary(self, *, since: float | None = None) -> dict[str, dict[str, Any]]:
        sql = (
            "SELECT backend, COUNT(*) AS calls, "
            "COALESCE(SUM(ok), 0) AS ok, "
            "COALESCE(SUM(CASE WHEN ok = 0 THEN 1 ELSE 0 END), 0) AS failures, "
            "COALESCE(SUM(cost_usd), 0) AS spend, "
            "AVG(latency_ms) AS mean_latency "
            "FROM usage"
        )
        params: tuple[Any, ...] = ()
        if since is not None:
            sql += " WHERE at >= ?"
            params = (float(since),)
        sql += " GROUP BY backend ORDER BY backend"
        with self._lock:
            rows = self._execute(sql, params).fetchall()
        return {
            row["backend"]: {
                "calls": int(row["calls"]),
                "ok": int(row["ok"]),
                "failures": int(row["failures"]),
                "spend_usd": round(float(row["spend"]), 6),
                "mean_latency_ms": (
                    None if row["mean_latency"] is None else round(float(row["mean_latency"]), 1)
                ),
            }
            for row in rows
        }

    def total_spend(self) -> float:
        with self._lock:
            row = self._execute("SELECT COALESCE(SUM(cost_usd), 0) AS s FROM usage").fetchone()
        return round(float(row["s"]), 6)

    # ── domain memory ───────────────────────────────────────────────────────────────

    def domain_memory_get(
        self, domain: str, *, now: float | None = None
    ) -> dict[str, Any] | None:
        stamp = time.time() if now is None else float(now)
        with self._lock:
            row = self._execute(
                "SELECT * FROM domain_memory WHERE domain = ?", (domain,)
            ).fetchone()
            if row is None:
                return None
            if float(row["expires_at"]) <= stamp:
                self._execute("DELETE FROM domain_memory WHERE domain = ?", (domain,))
                return None
        return {
            "domain": row["domain"],
            "block_class": row["block_class"],
            "stage_that_worked": row["stage_that_worked"],
            "signals": [s for s in (row["signals"] or "").split(",") if s],
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
            "expires_at": row["expires_at"],
        }

    def domain_memory_put(
        self,
        domain: str,
        block_class: str,
        stage_that_worked: str | None,
        *,
        signals: Iterable[str] = (),
        now: float | None = None,
    ) -> None:
        stamp = time.time() if now is None else float(now)
        expires = stamp + self.policy.domain_memory_ttl
        joined = ",".join(str(s) for s in signals if s)
        with self._lock:
            self._execute(
                "INSERT INTO domain_memory(domain, block_class, stage_that_worked, signals, "
                "created_at, updated_at, expires_at) VALUES (?, ?, ?, ?, ?, ?, ?) "
                "ON CONFLICT(domain) DO UPDATE SET block_class = excluded.block_class, "
                "stage_that_worked = excluded.stage_that_worked, signals = excluded.signals, "
                "updated_at = excluded.updated_at, expires_at = excluded.expires_at",
                (domain, block_class, stage_that_worked, joined, stamp, stamp, expires),
            )

    def domain_memory_all(self, *, now: float | None = None) -> list[dict[str, Any]]:
        stamp = time.time() if now is None else float(now)
        with self._lock:
            rows = self._execute(
                "SELECT domain FROM domain_memory WHERE expires_at > ? ORDER BY updated_at DESC",
                (stamp,),
            ).fetchall()
        return [entry for row in rows if (entry := self.domain_memory_get(row["domain"], now=stamp))]

    def domain_memory_delete(self, domain: str) -> bool:
        with self._lock:
            cur = self._execute("DELETE FROM domain_memory WHERE domain = ?", (domain,))
            return bool(cur.rowcount)

    def cache_delete_extract_url(self, url: str) -> int:
        """Remove negative extract cache entries for *url* so it can be retried."""
        deleted = 0
        with self._lock:
            rows = self._execute(
                "SELECT key, value FROM cache WHERE namespace = ?",
                (NS_EXTRACT_NEGATIVE,),
            ).fetchall()
            for row in rows:
                try:
                    payload = json.loads(row["value"])
                except (TypeError, ValueError):
                    continue
                item = payload.get("item") if isinstance(payload, dict) else None
                if isinstance(item, dict) and item.get("url") == url:
                    cur = self._execute(
                        "DELETE FROM cache WHERE namespace = ? AND key = ?",
                        (NS_EXTRACT_NEGATIVE, row["key"]),
                    )
                    deleted += int(cur.rowcount or 0)
        return deleted

    # ── lent tabs ─────────────────────────────────────────────────────────────────

    def lend_tab(
        self, target_id: str, url: str, title: str = "", *, now: float | None = None
    ) -> dict[str, Any]:
        stamp = time.time() if now is None else float(now)
        with self._lock:
            self._execute(
                "INSERT INTO lent_tabs(target_id, url, title, lent_at) VALUES (?, ?, ?, ?) "
                "ON CONFLICT(target_id) DO UPDATE SET url = excluded.url, "
                "title = excluded.title, lent_at = excluded.lent_at",
                (target_id, url, title, stamp),
            )
        return {"target_id": target_id, "url": url, "title": title, "lent_at": stamp}

    def unlend_tab(self, target_id: str) -> bool:
        with self._lock:
            cur = self._execute("DELETE FROM lent_tabs WHERE target_id = ?", (target_id,))
            return bool(cur.rowcount)

    def lent_tabs(self) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._execute(
                "SELECT target_id, url, title, lent_at FROM lent_tabs ORDER BY lent_at DESC"
            ).fetchall()
        return [dict(row) for row in rows]

    # ── handoffs ──────────────────────────────────────────────────────────────────

    def create_handoff(
        self,
        url: str,
        domain: str,
        block_class: str,
        reason: str = "",
        *,
        now: float | None = None,
    ) -> dict[str, Any]:
        stamp = time.time() if now is None else float(now)
        with self._lock:
            existing = self._execute(
                "SELECT id FROM handoffs WHERE url = ? AND status = 'pending'",
                (url,),
            ).fetchone()
            if existing is not None:
                hid = str(existing["id"])
                self._execute(
                    "UPDATE handoffs SET domain = ?, block_class = ?, reason = ?, created_at = ? "
                    "WHERE id = ?",
                    (domain, block_class, reason, stamp, hid),
                )
            else:
                hid = uuid.uuid4().hex[:12]
                self._execute(
                    "INSERT INTO handoffs(id, url, domain, block_class, reason, status, created_at) "
                    "VALUES (?, ?, ?, ?, ?, 'pending', ?)",
                    (hid, url, domain, block_class, reason, stamp),
                )
            row = self._execute("SELECT * FROM handoffs WHERE id = ?", (hid,)).fetchone()
        return dict(row)

    def list_handoffs(
        self, status: str | None = "pending", limit: int = 20
    ) -> list[dict[str, Any]]:
        with self._lock:
            if status is None:
                rows = self._execute(
                    "SELECT * FROM handoffs ORDER BY created_at DESC LIMIT ?",
                    (int(limit),),
                ).fetchall()
            else:
                rows = self._execute(
                    "SELECT * FROM handoffs WHERE status = ? ORDER BY created_at DESC LIMIT ?",
                    (status, int(limit)),
                ).fetchall()
        return [dict(row) for row in rows]

    def get_handoff(self, handoff_id: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._execute(
                "SELECT * FROM handoffs WHERE id = ?", (handoff_id,)
            ).fetchone()
        return dict(row) if row else None

    def resolve_handoff(
        self,
        handoff_id: str,
        *,
        action: str = "continue",
        now: float | None = None,
    ) -> dict[str, Any] | None:
        if action not in ("continue", "dismiss"):
            raise ValueError(f"action must be 'continue' or 'dismiss', got {action!r}")
        stamp = time.time() if now is None else float(now)
        new_status = "resolved" if action == "continue" else "dismissed"
        with self._lock:
            row = self._execute(
                "SELECT * FROM handoffs WHERE id = ?", (handoff_id,)
            ).fetchone()
            if row is None:
                return None
            self._execute(
                "UPDATE handoffs SET status = ?, resolved_at = ? WHERE id = ?",
                (new_status, stamp, handoff_id),
            )
            if action == "continue":
                self.domain_memory_delete(str(row["domain"]))
                self.cache_delete_extract_url(str(row["url"]))
            updated = self._execute(
                "SELECT * FROM handoffs WHERE id = ?", (handoff_id,)
            ).fetchone()
        return dict(updated) if updated else None

    # ── jobs ────────────────────────────────────────────────────────────────────────

    def create_job(
        self,
        kind: str,
        target: str,
        *,
        command: str | None = None,
        status: str = "queued",
        now: float | None = None,
    ) -> str:
        if status not in _JOB_STATUSES:
            raise ValueError(f"unknown job status {status!r}")
        stamp = time.time() if now is None else float(now)
        job_id = uuid.uuid4().hex[:16]
        with self._lock:
            self._execute(
                "INSERT INTO jobs(id, kind, target, status, command, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (job_id, kind, target, status, command, stamp),
            )
        return job_id

    def update_job(self, job_id: str, *, now: float | None = None, **fields: Any) -> None:
        unknown = set(fields) - _JOB_TEXT_FIELDS
        if unknown:
            raise ValueError(f"unknown job field(s): {', '.join(sorted(unknown))}")
        stamp = time.time() if now is None else float(now)
        if "status" in fields and fields["status"] not in _JOB_STATUSES:
            raise ValueError(f"unknown job status {fields['status']!r}")
        assignments = ", ".join(f"{key} = ?" for key in fields)
        params: list[Any] = list(fields.values())
        extra = ""
        if fields.get("status") == "running":
            extra = ", started_at = ?"
            params.append(stamp)
        if fields.get("status") in ("succeeded", "failed"):
            extra = ", finished_at = ?"
            params.append(stamp)
        params.append(job_id)
        with self._lock:
            self._execute(f"UPDATE jobs SET {assignments}{extra} WHERE id = ?", params)

    def get_job(self, job_id: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone()
        return dict(row) if row else None

    def list_jobs(self, limit: int = 20) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._execute(
                "SELECT * FROM jobs ORDER BY created_at DESC LIMIT ?", (int(limit),)
            ).fetchall()
        return [dict(row) for row in rows]

    def recover_stale_jobs(self, *, now: float | None = None) -> int:
        """Mark jobs left ``queued``/``running`` by a dead process as failed on next open."""
        stamp = time.time() if now is None else float(now)
        with self._lock:
            cur = self._execute(
                "UPDATE jobs SET status = 'failed', finished_at = ?, "
                "error = COALESCE(error, 'interrupted: the process exited while this job ran') "
                "WHERE status IN ('queued', 'running')",
                (stamp,),
            )
            return int(cur.rowcount or 0)


def _p50(samples: list[float]) -> float | None:
    if not samples:
        return None
    ordered = sorted(samples)
    mid = len(ordered) // 2
    if len(ordered) % 2:
        return round(ordered[mid], 1)
    return round((ordered[mid - 1] + ordered[mid]) / 2, 1)


def default_data_dir() -> Path:
    """Where the store lives when no Hermes context supplies a data directory.

    Hermes' own convention is ``<hermes home>/plugin-data/<name>/``
    (``plugins.plugin_storage.plugin_data_dir``); the ``~/.hermes/plugins/sluice-search/data``
    path is the standalone fallback from the build plan.
    """
    try:
        from plugins.plugin_storage import plugin_data_dir

        return Path(plugin_data_dir("sluice-search"))
    except Exception:  # noqa: BLE001 - standalone install without Hermes
        override = os.environ.get("SLUICE_DATA_DIR")
        if override:
            return Path(override).expanduser()
        return Path.home() / ".hermes" / "plugins" / "sluice-search" / "data"


def open_store(
    data_dir: str | os.PathLike[str] | None = None,
    *,
    settings: Mapping[str, Any] | None = None,
    path: str | os.PathLike[str] | None = None,
    max_bytes: int | None = None,
    low_water_bytes: int | None = None,
) -> Store:
    """Open (and migrate) the SQLite store. ``path`` wins over ``data_dir`` for tests."""
    policy = StorePolicy.from_settings(settings)
    db_path = Path(path) if path is not None else Path(data_dir or default_data_dir()) / "sluice.db"
    return Store(db_path, policy, max_bytes=max_bytes, low_water_bytes=low_water_bytes)
