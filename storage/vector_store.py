from __future__ import annotations
import sys
import re
from contextlib import closing
import sqlite3
import threading
import yaml
from pathlib import Path
import numpy as np
import pyarrow as pa
from embedder.client import _DEFAULT_PROVIDER
from storage.fts_index import LANGUAGE as FTS_LANGUAGE, maintain_fts_index

def load_config():
    from config_loader import load_config as _load
    return _load()

ROOT = Path(__file__).resolve().parent.parent


def _get_sqlite_path() -> Path:
    """Absolute path to the metadata DB.

    ``storage.metadata_db`` is configured relative to the repository, but an MCP
    server is launched by its client with an arbitrary working directory. A
    CWD-relative path therefore did not exist at runtime, parent hydration
    silently found nothing, and every result fell back to the 150-token child
    chunk instead of its 1000-token parent — the parent-child design switched
    itself off with no error anywhere.
    """
    config = load_config()
    db_str = config.get("storage", {}).get("metadata_db", "data/metadata.db")
    path = Path(db_str)
    return path if path.is_absolute() else (ROOT / path)

_DB_CACHE = {}
_CACHE_LOCK = threading.RLock()


def _normalize_db_key(db_path: Path) -> str:
    """Canonical string key for LanceDB connection cache."""
    return str(Path(db_path).resolve(strict=False))


def close_handles(db_path: Path | None = None) -> int:
    """Release cached LanceDB connection handles safely under cache lock."""
    with _CACHE_LOCK:
        if db_path is None:
            removed = len(_DB_CACHE)
            _DB_CACHE.clear()
            return removed
        key = _normalize_db_key(db_path)
        if key in _DB_CACHE:
            _DB_CACHE.pop(key, None)
            return 1
        return 0


def _get_table(db_path: Path, dim: int | None = None):
    import lancedb
    if dim is None:
        dim = _DEFAULT_PROVIDER.get_dimension()
    db_path = Path(db_path)
    db_path.mkdir(parents=True, exist_ok=True)

    db_key = _normalize_db_key(db_path)
    table_name = f"documents_{dim}"
    with _CACHE_LOCK:
        if db_key not in _DB_CACHE:
            _DB_CACHE[db_key] = lancedb.connect(db_key)
        db = _DB_CACHE[db_key]

    schema = pa.schema([
        pa.field("chunk_id",    pa.string()),
        pa.field("doc_id",      pa.string()),
        pa.field("text",        pa.string()),
        pa.field("vector",      pa.list_(pa.float16(), dim)),
        pa.field("source_path", pa.string()),
        pa.field("file_name",   pa.string()),
        pa.field("format",      pa.string()),
        pa.field("created_at",  pa.string()),
        pa.field("modified_at", pa.string()),
        pa.field("section",     pa.string()),
        pa.field("namespace",   pa.string()),
        pa.field("parent_id",   pa.string()),
    ])

    with _CACHE_LOCK:
        if table_name not in db.table_names():
            return db, db.create_table(table_name, schema=schema)
        # Always open table fresh from the cached connection so multi-component
        # writes (new LanceDB versions) are immediately visible.
        return db, db.open_table(table_name)

def get_chunk_vector(db_path: Path, chunk_id: str, dim: int | None = None) -> list[float] | None:
    try:
        if dim is None:
            dim = _DEFAULT_PROVIDER.get_dimension()
        _, table = _get_table(db_path, dim)
        rows = table.search().where(f"chunk_id = '{chunk_id}'").limit(1).to_list()
        if rows:
            return rows[0]["vector"]
    except Exception:
        pass
    return None

DEFAULT_FUSION = "linear"


def fusion_mode() -> str:
    """How the dense and lexical channels are combined: 'linear' or 'rrf'."""
    try:
        value = (load_config().get("retrieval") or {}).get("fusion", DEFAULT_FUSION)
    except Exception:
        return DEFAULT_FUSION
    return str(value or DEFAULT_FUSION).strip().casefold()


def build_fusion_reranker(mode: str, alpha: float):
    """(reranker, fusion name, score kind) for the requested mode.

    Linear combination adds a cosine similarity to a BM25 score — two
    quantities on different scales, blended by a weight tuned against one
    corpus. RRF uses only the rank a result took in each channel, which is the
    part that carries meaning across both.

    The score kind travels with it: retrieval thresholds are read against that
    field, so an RRF score must not arrive labelled as a linear combination.
    """
    from lancedb.rerankers import LinearCombinationReranker, RRFReranker

    if str(mode or "").strip().casefold() == "rrf":
        return RRFReranker(), "rrf", "rrf"
    return (LinearCombinationReranker(weight=alpha),
            "linear_combination", "linear_combination")


def ensure_fts_index(db_path: Path, dim: int | None = None, *, mode: str = "create") -> bool:
    """Writer entry point used after ingestion and by explicit maintenance."""
    if dim is None:
        dim = _DEFAULT_PROVIDER.get_dimension()
    maintain_fts_index(db_path, dim, mode=mode)
    return True


def upsert_chunks(db_path: Path, chunks: list, embeddings: list, dim: int | None = None) -> int:
    if not chunks:
        return 0
    if dim is None:
        if embeddings:
            dim = len(embeddings[0].embedding)
        else:
            dim = _DEFAULT_PROVIDER.get_dimension()
            
    _, table = _get_table(db_path, dim)
    doc_ids = list({c.doc_id for c in chunks})
    for did in doc_ids:
        try:
            table.delete(f"doc_id = '{did}'")
        except Exception:
            pass
            
    emb_map = {e.chunk_id: e.embedding for e in embeddings}
    records = []
    for chunk in chunks:
        emb = emb_map.get(chunk.chunk_id)
        if emb is None:
            continue
        records.append({
            "chunk_id":    chunk.chunk_id,
            "doc_id":      chunk.doc_id,
            "text":        chunk.text,
            "vector":      np.array(emb, dtype=np.float16).tolist(),
            "source_path": chunk.metadata.get("source_path", ""),
            "file_name":   chunk.metadata.get("file_name", ""),
            "format":      chunk.metadata.get("format", ""),
            "created_at":  chunk.metadata.get("created_at", ""),
            "modified_at": chunk.metadata.get("modified_at", ""),
            "section":     chunk.metadata.get("section", ""),
            "namespace":   chunk.metadata.get("namespace", ""),
            "parent_id":   chunk.metadata.get("parent_id", chunk.chunk_id),
        })
    if records:
        table.add(records)
    return len(records)

# ── ANN index tuning ──────────────────────────────────────────────────────────
# IVF_PQ index on documents_1024 (num_partitions=1024, num_sub_vectors=64).
# Measured recall@20 vs exact flat scan on 10 RU engineering queries:
#   nprobes=60 refine=80 → ~94% recall @ ~101ms/q  (flat scan was ~700ms/q).
# Without these params LanceDB defaults give ~56% recall — must be set explicitly.
ANN_NPROBES = 60
ANN_REFINE_FACTOR = 80
MAX_CONTEXT_CHARS = 6000


def _apply_ann_params(query):
    """Apply nprobes/refine_factor when the table has a vector ANN index.

    Safe no-op on builders/versions that don't expose these methods (e.g. a
    store that was never indexed yet), so search keeps working pre-index.
    """
    try:
        query = query.nprobes(ANN_NPROBES)
    except Exception:
        pass
    try:
        query = query.refine_factor(ANN_REFINE_FACTOR)
    except Exception:
        pass
    return query


def build_search_result(
    row: dict,
    parent_text: str | None = None,
    max_context_chars: int = MAX_CONTEXT_CHARS,
) -> dict:
    child_text = row.get("text") or ""
    context_text = parent_text or child_text
    context_source = "parent" if parent_text else "child"
    if max_context_chars > 0 and len(context_text) > max_context_chars:
        context_text = context_text[:max_context_chars]
        if context_source == "parent":
            context_source = "parent_truncated"
        else:
            context_source = "child_truncated"

    raw_score = row.get("_score") or row.get("score")
    raw_dist  = row.get("_distance")
    raw_rel   = row.get("_relevance_score")
    if raw_score is not None:
        score = float(raw_score)
    elif raw_dist is not None:
        score = max(0.0, 1.0 - float(raw_dist))
    elif raw_rel is not None:
        score = float(raw_rel)
    else:
        score = 0.0

    p_id = row.get("parent_id")
    return {
        "chunk_id":       row["chunk_id"],
        "parent_id":      p_id or row["chunk_id"],
        "doc_id":         row["doc_id"],
        "text":           context_text,
        "child_text":     child_text,
        "context_source": context_source,
        "context_chars":  len(context_text),
        "source_path":    row["source_path"],
        "file_name":      row["file_name"],
        "section":        row["section"],
        "score":          round(score, 4),
    }


def search(
    db_path: Path,
    query_embedding: list[float] | None = None,
    top_k: int = 5,
    folder_filter: str | None = None,
    query_text: str | None = None,
    hybrid: bool = True,
    dataset: str | None = None,
    alpha: float = 0.7,
    trace: dict | None = None,
    meta_path: Path | None = None,
) -> list[dict]:
    """Search the store. When ``trace`` is given it is filled with what actually ran.

    Routing rules:
      - alpha == 0.0: Pure FTS search via LanceDB/Tantivy. No embeddings or vector search.
                      Does NOT fallback to vector search if FTS fails (strictly reports degradation).
      - alpha == 1.0 or not (hybrid and query_text): Pure dense vector search (skips FTS).
      - 0.0 < alpha < 1.0 (hybrid): Combined dense vector + FTS with reranker.
    """
    dim = len(query_embedding) if query_embedding is not None else None
    _, table = _get_table(db_path, dim)
    vec = np.array(query_embedding, dtype=np.float16).tolist() if query_embedding is not None else None
    rows = []
    
    def _build_where() -> str | None:
        parts = []
        if folder_filter:
            safe = folder_filter.replace("'", "''")
            if ((":\\" in folder_filter or ":/" in folder_filter or folder_filter.startswith(("\\", "/")))
                and any(folder_filter.lower().endswith(ext) for ext in [".pdf", ".docx", ".doc", ".xlsx", ".xls", ".txt", ".dwg"])):
                parts.append(f"source_path = '{safe}'")
            else:
                parts.append(f"source_path LIKE '%{safe}%'")
        if dataset:
            safe_ds = dataset.replace("'", "''")
            _path_patterns = {
                "normative": ["Downloaded_GOSTs", "Parsing", "НТД"],
                "project":   ["#_Work", "ПД_PDF"],
            }
            patterns = _path_patterns.get(dataset, [])
            ns_conditions = [f"namespace = '{safe_ds}'"]
            for p in patterns:
                safe_p = p.replace("'", "''")
                ns_conditions.append(f"source_path LIKE '%{safe_p}%'")
            parts.append("(" + " OR ".join(ns_conditions) + ")")
        return " AND ".join(parts) if parts else None
    
    hybrid_requested = bool(hybrid and query_text and 0.0 < alpha < 1.0)
    channels: list[str] = []
    fusion = "none"
    score_kind = "unknown"
    degraded_reason = ""

    lexical_mode = None
    if alpha < 1 and query_text and re.search(r'"[^"]+"', query_text):
        indexes = table.list_indices()
        if any(index.name == "text_idx" and index.index_type == "FTS"
               and (index.index_details or {}).get("with_position") is False for index in indexes):
            query_text = re.sub(r'"([^"]+)"', r"\1", query_text)
            lexical_mode = "terms_without_positions"
            if trace is not None:
                trace["lexical_match_mode"] = lexical_mode

    # ROUTE 1: Pure FTS (alpha == 0.0)
    if alpha == 0.0:
        if not query_text:
            degraded_reason = "fts_query_text_required"
        else:
            try:
                q = table.search(query_text, query_type="fts").limit(top_k * 4)
                where = _build_where()
                if where:
                    q = q.where(where, prefilter=True)
                rows = q.to_list()
                if rows:
                    channels = ["fts"]
                    fusion = "none"
                    score_kind = "bm25"
                else:
                    degraded_reason = "fts_returned_empty"
            except Exception as e:
                degraded_reason = f"fts_failed: {type(e).__name__}: {e}"
                print(f"[vector_store] pure fts search failed: {e}", file=sys.stderr)
                rows = []

        # Strict requirement: on alpha == 0.0, never fall back to random vector search
        is_real_failure = bool(degraded_reason and degraded_reason != "fts_returned_empty")
        if trace is not None:
            trace["channels"] = list(channels)
            trace["fusion"] = fusion
            trace["score_kind"] = score_kind
            trace["hybrid_requested"] = False
            trace["degraded"] = is_real_failure
            trace["degraded_reason"] = degraded_reason
            trace["status"] = "error" if is_real_failure else ("empty" if not rows else "ok")

        if not rows:
            return []

    # ROUTE 2: Pure Dense Vector Search (alpha == 1.0 or not hybrid)
    elif alpha >= 1.0 or not (hybrid and query_text):
        if vec is None:
            degraded_reason = "dense_query_embedding_required"
            if trace is not None:
                trace["channels"] = []
                trace["fusion"] = "none"
                trace["score_kind"] = "unknown"
                trace["hybrid_requested"] = False
                trace["degraded"] = True
                trace["degraded_reason"] = degraded_reason
                trace["status"] = "error"
            return []

        try:
            q = table.search(vec, vector_column_name="vector").limit(top_k * 4)
            q = _apply_ann_params(q)
            where = _build_where()
            if where:
                q = q.where(where, prefilter=True)
            rows = q.to_list()
            if rows:
                channels = ["dense"]
                fusion = "none"
                score_kind = "dense_similarity"
            else:
                degraded_reason = "dense_returned_empty"
        except Exception as e:
            degraded_reason = f"dense_failed: {type(e).__name__}: {e}"
            print(f"[vector_store] pure dense search failed: {e}", file=sys.stderr)
            rows = []

        if trace is not None:
            trace["channels"] = list(channels)
            trace["fusion"] = fusion
            trace["score_kind"] = score_kind
            trace["hybrid_requested"] = False
            trace["degraded"] = bool(degraded_reason and degraded_reason != "dense_returned_empty")
            trace["status"] = "error" if trace["degraded"] else ("ok" if rows else "empty")
            trace["degraded_reason"] = degraded_reason

    # ROUTE 3: Hybrid Search (0.0 < alpha < 1.0)
    else:
        if vec is None:
            degraded_reason = "hybrid_query_embedding_required"
            if trace is not None:
                trace["channels"] = []
                trace["fusion"] = "none"
                trace["score_kind"] = "unknown"
                trace["hybrid_requested"] = True
                trace["degraded"] = True
                trace["degraded_reason"] = degraded_reason
                trace["status"] = "error"
            return []

        try:
            reranker, fusion_name, fusion_score_kind = build_fusion_reranker(
                fusion_mode(), alpha
            )
            q = (
                table.search(query_type="hybrid")
                .vector(vec)
                .text(query_text)
                .limit(top_k * 4)
                .rerank(reranker=reranker)
            )
            q = _apply_ann_params(q)
            where = _build_where()
            if where:
                q = q.where(where, prefilter=True)
            rows = q.to_list()
            if rows:
                channels = ["dense", "fts"]
                fusion = fusion_name
                score_kind = fusion_score_kind
            else:
                degraded_reason = "hybrid_returned_empty"
        except Exception as e:
            degraded_reason = f"hybrid_failed: {type(e).__name__}: {e}"
            print(f"[vector_store] hybrid fallback to vector: {e}", file=sys.stderr)
            rows = []

        # Fallback to dense if hybrid failed
        if not rows and vec is not None:
            try:
                q = table.search(vec, vector_column_name="vector").limit(top_k * 4)
                q = _apply_ann_params(q)
                where = _build_where()
                if where:
                    q = q.where(where, prefilter=True)
                rows = q.to_list()
                channels = ["dense"]
                fusion = "none"
                score_kind = "dense_similarity"
            except Exception as e:
                degraded_reason = f"dense_fallback_failed: {e}"

        if trace is not None:
            trace["channels"] = list(channels)
            trace["fusion"] = fusion
            trace["score_kind"] = score_kind
            trace["hybrid_requested"] = True
            trace["degraded"] = bool(degraded_reason)
            trace["status"] = "error" if degraded_reason.startswith("dense_fallback_failed") else ("ok" if rows else "empty")
            trace["degraded_reason"] = degraded_reason

    seen_parents = set()
    deduped_rows = []
    for r in rows:
        p_id = r.get("parent_id") or r.get("chunk_id")
        if p_id not in seen_parents:
            seen_parents.add(p_id)
            deduped_rows.append(r)
    
    # The caller knows the authoritative metadata path; fall back to config only
    # when it did not pass one.
    sqlite_path = Path(meta_path) if meta_path else _get_sqlite_path()
    parent_texts = {}
    hydration_error = ""
    if sqlite_path.exists():
        try:
            with closing(sqlite3.connect(sqlite_path.resolve().as_uri() + "?mode=ro", uri=True)) as conn:
                p_ids = [r.get("parent_id") for r in deduped_rows[:top_k] if r.get("parent_id")]
                if p_ids:
                    placeholders = ",".join("?" for _ in p_ids)
                    cursor = conn.execute(
                        f"SELECT parent_id, source_path, parent_text FROM parent_chunks WHERE parent_id IN ({placeholders})",
                        p_ids
                    )
                    parent_texts = {row[0]: (row[1], row[2]) for row in cursor.fetchall()}
        except Exception as e:
            hydration_error = type(e).__name__
            print(f"[vector_store] Error fetching parents from SQLite: {e}", file=sys.stderr)
    else:
        hydration_error = "metadata_db_missing"

    out = []
    source_mismatch = 0
    for r in deduped_rows[:top_k]:
        parent = parent_texts.get(r.get("parent_id"))
        if parent and parent[0] != r.get("source_path"):
            source_mismatch += 1
            parent = None
        hit = build_search_result(r, parent_text=parent[1] if parent else None)
        if lexical_mode:
            hit["lexical_match_mode"] = lexical_mode
        out.append(hit)

    if trace is not None:
        # Serving a child chunk where a parent exists is a real loss of context,
        # so it belongs in the trace rather than only in stderr.
        hydrated = sum(1 for item in out if item["context_source"].startswith("parent"))
        trace["parent_hydration"] = {
            "requested": len(out),
            "hydrated": hydrated,
            "source_mismatch": source_mismatch,
            "fell_back_to_child": len(out) - hydrated,
            "error": hydration_error,
        }
    return out

def delete_doc(db_path: Path, doc_id: str, dim: int | None = None) -> None:
    if dim is None:
        dim = _DEFAULT_PROVIDER.get_dimension()
    _, table = _get_table(db_path, dim)
    table.delete(f"doc_id = '{doc_id}'")

def delete_source(db_path: Path, source_path: str, dim: int | None = None) -> int:
    if dim is None:
        dim = _DEFAULT_PROVIDER.get_dimension()
    _, table = _get_table(db_path, dim)
    safe = source_path.replace("'", "''")
    table.delete(f"source_path = '{safe}'")
    return 1

def count_chunks(db_path: Path, dim: int | None = None) -> int:
    try:
        if dim is None:
            dim = _DEFAULT_PROVIDER.get_dimension()
        _, table = _get_table(db_path, dim)
        return table.count_rows()
    except Exception:
        return 0
