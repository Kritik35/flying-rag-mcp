from __future__ import annotations
"""
storage/semantic_cache.py

Semantic answer cache for flying-rag.
Stores verified search results by query embedding similarity.

Thread-safe SQLite access for persistent multiclient MCP:
- Per-call short-lived connection (no cross-thread sharing of Connection objects).
- WAL mode + busy_timeout=30000 + foreign_keys=ON.
- One-time DDL schema initialization per resolved db_path guarded by Lock.
- Serialized write lock for store/hit_count/clear updates under concurrent workers.
"""

import json
import math
import os
import re
import sqlite3
import threading
import time
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

_WS_RE = re.compile(r"\s+")
_DEFAULT_THRESHOLD = float(os.getenv("SEMANTIC_CACHE_THRESHOLD", "0.94"))
_CACHE_ENABLED = os.getenv("SEMANTIC_CACHE_ENABLED", "true").lower() == "true"
_CACHE_MAX_ROWS = int(os.getenv("SEMANTIC_CACHE_MAX_ROWS", "500"))
# Entries older than this are dropped on the next store. The corpus changes
# under them (a bumped corpus generation already stops their use); keeping
# them only grows the database.
_CACHE_TTL_DAYS = float(os.getenv("SEMANTIC_CACHE_TTL_DAYS", "14"))

_SCHEMA_LOCK = threading.Lock()
_WRITE_LOCK = threading.Lock()
_INITIALIZED_DBS: set[str] = set()

_CACHE_DDL = """
CREATE TABLE IF NOT EXISTS search_cache (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    norm_query   TEXT NOT NULL,
    scope_key    TEXT NOT NULL DEFAULT '',
    embedding    TEXT NOT NULL,
    results_json TEXT NOT NULL,
    created_at   REAL NOT NULL,
    hit_count    INTEGER DEFAULT 0,
    last_hit_at  REAL DEFAULT NULL
);
CREATE INDEX IF NOT EXISTS idx_cache_scope
    ON search_cache(scope_key, created_at);
CREATE INDEX IF NOT EXISTS idx_cache_exact
    ON search_cache(scope_key, norm_query, created_at);
"""


@dataclass
class CacheHit:
    results: list[dict]
    similarity: float
    age_seconds: float


def _normalize(q: str) -> str:
    return _WS_RE.sub(" ", q.strip().lower())


def _cosine(a: list[float], b: list[float]) -> float:
    dot = norm_a = norm_b = 0.0
    for x, y in zip(a, b):
        dot += x * y
        norm_a += x * x
        norm_b += y * y
    if norm_a <= 0 or norm_b <= 0:
        return 0.0
    return dot / (math.sqrt(norm_a) * math.sqrt(norm_b))


def reset_schema_cache() -> None:
    """Clear in-process schema initialization tracking (for tests)."""
    with _SCHEMA_LOCK:
        _INITIALIZED_DBS.clear()


class SemanticCache:
    def __init__(self, db_path: str = "data/metadata.db", corpus_generation: str = "default"):
        self.db_path = db_path
        self.corpus_generation = str(corpus_generation)
        self._enabled = _CACHE_ENABLED
        self._schema_init_calls = 0

    def _scope(self, scope_key: str) -> str:
        return f"corpus:{self.corpus_generation}|{scope_key}"

    def _db_key(self) -> str:
        if self.db_path == ":memory:":
            return ":memory:"
        return str(Path(self.db_path).resolve(strict=False))

    def _ensure_schema(self) -> None:
        db_key = self._db_key()
        if db_key != ":memory:" and db_key in _INITIALIZED_DBS:
            return
        with _SCHEMA_LOCK:
            if db_key != ":memory:" and db_key in _INITIALIZED_DBS:
                return
            Path(self.db_path).parent.mkdir(parents=True, exist_ok=True)
            with closing(sqlite3.connect(self.db_path, timeout=30.0)) as conn:
                conn.execute("PRAGMA journal_mode=WAL")
                conn.execute("PRAGMA busy_timeout=30000")
                conn.execute("PRAGMA foreign_keys=ON")
                conn.executescript(_CACHE_DDL)
                conn.commit()
            self._schema_init_calls += 1
            if db_key != ":memory:":
                _INITIALIZED_DBS.add(db_key)

    def _connect(self) -> sqlite3.Connection:
        self._ensure_schema()
        conn = sqlite3.connect(self.db_path, timeout=30.0)
        conn.execute("PRAGMA busy_timeout=30000")
        conn.execute("PRAGMA foreign_keys=ON")
        return conn

    def _bump_hit(self, row_id: int) -> None:
        with _WRITE_LOCK:
            with closing(self._connect()) as conn, conn:
                conn.execute(
                    "UPDATE search_cache SET hit_count=hit_count+1, last_hit_at=? WHERE id=?",
                    (time.time(), row_id),
                )

    def lookup_exact(
        self,
        query: str,
        scope_key: str = "",
    ) -> Optional[CacheHit]:
        """Fast exact lookup by normalized text without computing embeddings.

        Returns CacheHit with similarity=1.0 if an exact match exists within the scope,
        or None if not found or cache is disabled.
        """
        if not self._enabled or not query:
            return None

        norm = _normalize(query)
        with closing(self._connect()) as conn:
            row = conn.execute(
                """SELECT id, results_json, created_at
                   FROM search_cache
                   WHERE scope_key=? AND norm_query=?
                   ORDER BY created_at DESC LIMIT 1""",
                (self._scope(scope_key), norm),
            ).fetchone()

        if not row:
            return None

        row_id, row_res, row_ts = row
        self._bump_hit(row_id)

        try:
            results = json.loads(row_res)
        except Exception:
            return None

        return CacheHit(results=results, similarity=1.0, age_seconds=time.time() - row_ts)

    def lookup(
        self,
        query: str,
        embedding: list[float],
        threshold: float = _DEFAULT_THRESHOLD,
        scope_key: str = "",
    ) -> Optional[CacheHit]:
        if not self._enabled or not embedding:
            return None

        norm = _normalize(query)
        with closing(self._connect()) as conn:
            rows = conn.execute(
                """SELECT id, norm_query, embedding, results_json, created_at
                   FROM search_cache
                   WHERE scope_key=?
                   ORDER BY created_at DESC LIMIT ?""",
                (self._scope(scope_key), _CACHE_MAX_ROWS),
            ).fetchall()

        best_id = None
        best_sim = 0.0
        best_results = None
        best_age = 0.0

        for row in rows:
            row_id, row_q, row_emb_json, row_res, row_ts = row
            if row_q == norm:
                sim = 1.0
            else:
                try:
                    if not row_emb_json or row_emb_json == "[]":
                        continue
                    row_emb = json.loads(row_emb_json)
                    if not row_emb or len(row_emb) != len(embedding):
                        continue
                    sim = _cosine(embedding, row_emb)
                except Exception:
                    continue

            if sim > best_sim:
                best_sim = sim
                best_id = row_id
                best_results = row_res
                best_age = time.time() - row_ts

        if best_id is None or best_sim < threshold:
            return None

        self._bump_hit(best_id)

        try:
            results = json.loads(best_results)
        except Exception:
            return None

        return CacheHit(results=results, similarity=best_sim, age_seconds=best_age)

    def store(
        self,
        query: str,
        embedding: list[float] | None,
        results: list[dict],
        scope_key: str = "",
    ) -> None:
        if not self._enabled or not results:
            return
        emb_json = json.dumps(embedding, separators=(",", ":")) if embedding else "[]"
        payload_json = json.dumps(results, ensure_ascii=False)
        with _WRITE_LOCK:
            with closing(self._connect()) as conn, conn:
                conn.execute(
                    """INSERT INTO search_cache
                       (norm_query, scope_key, embedding, results_json, created_at)
                       VALUES (?, ?, ?, ?, ?)""",
                    (
                        _normalize(query),
                        self._scope(scope_key),
                        emb_json,
                        payload_json,
                        time.time(),
                    ),
                )
                # The row limit and the age limit were declared and never
                # applied: the live cache had grown to 764 entries, 21 MB,
                # five months old.
                conn.execute("DELETE FROM search_cache WHERE created_at < ?",
                             (time.time() - _CACHE_TTL_DAYS * 86400,))
                conn.execute(
                    """DELETE FROM search_cache WHERE id NOT IN
                       (SELECT id FROM search_cache ORDER BY created_at DESC, id DESC LIMIT ?)""",
                    (max(1, _CACHE_MAX_ROWS),))

    def clear(self, older_than_days: float = 7.0) -> int:
        """Remove cache entries older than N days. Returns count deleted."""
        cutoff = time.time() - older_than_days * 86400
        with _WRITE_LOCK:
            with closing(self._connect()) as conn, conn:
                cur = conn.execute(
                    "DELETE FROM search_cache WHERE created_at < ?", (cutoff,)
                )
                return cur.rowcount

    def stats(self) -> dict:
        try:
            with closing(self._connect()) as conn:
                count = conn.execute("SELECT COUNT(*) FROM search_cache").fetchone()[0]
                hits = conn.execute("SELECT SUM(hit_count) FROM search_cache").fetchone()[0] or 0
                return {"entries": count, "total_hits": hits, "enabled": self._enabled}
        except Exception as e:
            return {"error": str(e)}
