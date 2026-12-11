"""
Standalone indexer - runs as a subprocess.
Incorporates self-healing hash caching, parent chunks, and rules extraction.
"""
from __future__ import annotations
import hashlib
import json
import sys
import time
import argparse
from pathlib import Path

ROOT = Path(__file__).parent
sys.path.insert(0, str(ROOT))


def configure_process_io() -> None:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    if hasattr(sys.stderr, "reconfigure"):
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")


def log(msg: str) -> None:
    print(msg, file=sys.stderr, flush=True)


def _chunk_hash(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def replace_rules_after_complete_extraction(db_path, source_path, chunks, extractor):
    """Preserve old rules unless every chunk has a valid extraction result."""
    from storage.metadata_db import replace_engineering_rules
    pending = []
    for chunk in chunks:
        rules = extractor.extract_rules(
            chunk.text, chunk.doc_id, source_path, chunk.chunk_id,
            raise_on_failure=True,
        )
        pending.extend({**rule, "chunk_id": chunk.chunk_id, "rule_text": chunk.text} for rule in rules)
    replace_engineering_rules(db_path, source_path, pending)
    return len(pending)


def parse_indexer_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Index a file or folder into Flying RAG.")
    parser.add_argument("target", type=Path, help="File or folder to index")
    parser.add_argument("--force", action="store_true", help="Ignore SHA skip and reprocess unchanged files")
    parser.add_argument("--exclude-ext", type=str, nargs="*", help="File extensions to exclude (e.g. .dwg .exe)")
    parser.add_argument(
        "--max-file-mb",
        type=float,
        default=0.0,
        help="Skip files larger than this many MB (0 = no limit). Huge PDFs can "
             "stall the parser for hours; skipping keeps the run moving.",
    )
    parser.add_argument(
        "--no-cache",
        dest="use_cache",
        action="store_false",
        help="Do not reuse cached chunk vectors; recompute all embeddings",
    )
    parser.set_defaults(use_cache=True)
    return parser.parse_args(argv)


def should_skip_file(changed: bool, force: bool) -> bool:
    return (not force) and (not changed)


def get_file_cooldown_sec(cfg: dict) -> float:
    return max(0.0, float(cfg.get("indexing", {}).get("file_cooldown_sec", 0.0)))


def prepare_chunks_for_upsert(
    chunks: list,
    meta_path: Path,
    lance_path: Path,
    embed_fn,
    get_cached_chunk_fn,
    get_chunk_vector_fn,
    use_cache: bool = True,
) -> tuple[list, list, list[tuple]]:
    """Build a full-document upsert payload while reusing cached vectors.

    A cache hit reuses the vector, not the row: the chunk keeps its own id.
    Taking the cached row's id gave identical passages within one document the
    same id, and a document's rows could no longer be replaced in one commit
    keyed on (doc_id, chunk_id).

    A hit counts only when the remembered row still holds the same text: ids
    are positional, so after a replacement the id can point at another
    passage. Every chunk is returned for the cache, hits included, so the
    cache follows the rows this commit writes instead of the ones it replaces.
    """
    from embedder.batcher import EmbeddingResult

    chunks_for_upsert = []
    embeddings_for_upsert = []
    chunks_to_embed = []
    new_cache_items = []

    for c in chunks:
        c_hash = _chunk_hash(c.text)
        cached = get_cached_chunk_fn(meta_path, c_hash) if use_cache else None
        cached_vector = None

        if cached:
            cached_vector = get_chunk_vector_fn(lance_path, cached["vector_id"],
                                                text_hash=c_hash)

        if cached and cached_vector is not None:
            embeddings_for_upsert.append(
                EmbeddingResult(chunk_id=c.chunk_id, embedding=cached_vector)
            )
        else:
            chunks_to_embed.append((c, c_hash))

        chunks_for_upsert.append(c)
        new_cache_items.append((c, c_hash))

    if chunks_to_embed:
        new_embeddings = embed_fn([item[0] for item in chunks_to_embed])
        embeddings_for_upsert.extend(new_embeddings)

    return chunks_for_upsert, embeddings_for_upsert, new_cache_items


prepare_chunks_for_upsert.chunk_hash = _chunk_hash


def _record_without_vectors(lance_path: Path, meta_path: Path, fp: Path, sha: str,
                            status: str, dataset: str) -> None:
    """Record a file that is not searched (a duplicate, an empty scan).

    Any rows of an earlier version are removed in the same way a document is
    replaced, so search never keeps a stale copy of it.
    """
    from datetime import datetime, timezone
    from storage.metadata_db import commit_document, mark_reindexing
    from storage.vector_store import replace_document
    from storage.write_lock import writer_lock

    stat = fp.stat()
    iso = lambda ts: datetime.fromtimestamp(ts, tz=timezone.utc).isoformat()
    doc_id = hashlib.sha256(str(fp).encode()).hexdigest()[:8]
    with writer_lock(lance_path, owner=f"indexer {fp.name}"):
        mark_reindexing(meta_path, str(fp))
        replace_document(lance_path, doc_id, [], [])
        commit_document(meta_path, str(fp), file_name=fp.name, format=fp.suffix.lstrip(".").lower(),
                        sha256=sha, created_at=iso(stat.st_ctime), modified_at=iso(stat.st_mtime),
                        chunk_count=0, status=status, dataset=dataset, parents={}, cache_items=[])


def main() -> None:
    configure_process_io()
    args = parse_indexer_args()

    target = args.target
    if not target.exists():
        log(f"[indexer] ERROR: path not found: {target}")
        sys.exit(1)

    from config_loader import ConfigError, require_config
    try:
        cfg = require_config()
    except (ConfigError, FileNotFoundError) as exc:
        log(f"[indexer] BLOCKED config: {exc}")
        sys.exit(2)

    from config_loader import resolve
    lance_path = resolve(cfg["storage"]["lancedb_path"])
    meta_path  = resolve(cfg["storage"]["metadata_db"])
    meta_path.parent.mkdir(parents=True, exist_ok=True)
    lance_path.mkdir(parents=True, exist_ok=True)

    from parsers.dispatcher import SkipFile, get_parser
    from chunker.semantic import chunk_document
    from embedder.batcher import embed_chunks
    from storage.vector_store import get_chunk_vector
    from storage.metadata_db import (
        init_db, file_changed, update_indexing_progress, get_cached_chunk,
        mark_reindexing, commit_document, find_indexed_twin,
    )
    from storage.vector_store import replace_document
    from storage.write_lock import writer_lock
    from storage.rules_extractor import StructuredRulesExtractor

    init_db(meta_path)

    # Index contract: refuse to append vectors from a second embedding model or
    # a changed chunker into a store built with another one. Dimension alone is
    # not identity — Qwen3-Embedding-0.6B and bge-m3 are both 1024 wide.
    from chunker.semantic import CHUNKER_ID, chunk_params
    from embedder.client import _DEFAULT_PROVIDER
    from embedder.contract import EmbeddingContractError
    from storage.index_manifest import ensure_manifest

    try:
        _DEFAULT_PROVIDER.verify_contract()
    except EmbeddingContractError as ce:
        log(f"[indexer] BLOCKED {ce.code}: {ce.detail}")
        log("[indexer] load the configured model in the embedding server, or "
            "index into a separate store")
        sys.exit(2)

    manifest, manifest_code, manifest_detail = ensure_manifest(
        lance_path,
        model=_DEFAULT_PROVIDER.get_model_name(),
        dimension=_DEFAULT_PROVIDER.get_dimension(),
        chunker=CHUNKER_ID,
        chunk_params=chunk_params(),
    )
    if manifest_code:
        log(f"[indexer] BLOCKED {manifest_code}: {manifest_detail}")
        log("[indexer] rebuild the store, or point storage.lancedb_path at a new one")
        sys.exit(2)
    log(f"[indexer] index contract OK: {manifest.get('model')} "
        f"dim={manifest.get('dimension')} chunker={manifest.get('chunker')}")

    rules_extractor = StructuredRulesExtractor()
    file_cooldown_sec = get_file_cooldown_sec(cfg)

    # Determine dataset by path
    datasets_cfg = cfg.get("datasets", {})
    def detect_dataset(path: Path) -> str:
        path_str = str(path).replace("\\", "/")
        for ds_name, ds_cfg in datasets_cfg.items():
            if ds_name == "default":
                continue
            for p in ds_cfg.get("paths", []):
                if p.replace("\\", "/") in path_str:
                    return ds_name
        return datasets_cfg.get("default", "normative")

    target_dataset = detect_dataset(target)
    log(f"[indexer] dataset={target_dataset}")

    exclude_exts = set(ext.lower() if ext.startswith('.') else f".{ext.lower()}" for ext in args.exclude_ext) if args.exclude_ext else set()
    files = [target] if target.is_file() else sorted(
        f for f in target.rglob("*") if f.is_file() and f.suffix.lower() not in exclude_exts
    )

    # Size gate: huge PDFs can stall the parser (text+table extraction) for hours.
    if args.max_file_mb and args.max_file_mb > 0:
        kept = []
        for f in files:
            try:
                mb = f.stat().st_size / (1024 * 1024)
            except OSError:
                mb = 0.0
            if mb > args.max_file_mb:
                log(f"[indexer] skip oversized ({mb:.0f}MB > {args.max_file_mb:.0f}MB): {f.name[:50]}")
            else:
                kept.append(f)
        files = kept

    log(f"[indexer] target={target} files={len(files)}")
    update_indexing_progress(meta_path, str(target), len(files), 0, "indexing", "")
    total, skipped, errors = 0, 0, []
    skipped_files: list[dict] = []
    t0 = time.time()

    for i, fp in enumerate(files, 1):
        parser = get_parser(fp)
        if parser is None:
            update_indexing_progress(meta_path, str(target), len(files), i, "indexing", fp.name)
            continue
        try:
            sha = hashlib.sha256(fp.read_bytes()).hexdigest()[:16]
            changed = file_changed(meta_path, str(fp), sha)
            if should_skip_file(changed=changed, force=args.force):
                skipped += 1
                log(f"[indexer] [{i}/{len(files)}] skip unchanged: {fp.name[:50]}")
                update_indexing_progress(meta_path, str(target), len(files), i, "indexing", fp.name)
                continue

            twin = None if args.force else find_indexed_twin(meta_path, sha, str(fp))
            if twin:
                # Same bytes already indexed under another path: one document,
                # one entry. Recorded, so the reconcile scan does not queue it
                # again every night.
                _record_without_vectors(lance_path, meta_path, fp, sha, "duplicate",
                                        detect_dataset(fp))
                skipped += 1
                log(f"[indexer] [{i}/{len(files)}] skip duplicate of {Path(twin).name[:40]}: {fp.name[:50]}")
                update_indexing_progress(meta_path, str(target), len(files), i, "indexing", fp.name)
                continue

            try:
                doc = parser(fp)
            except SkipFile as skip:
                # A parser that cannot run (module missing, no converter) or a
                # file it could not read: recorded with zero fragments and the
                # reason, never indexed as an error message.
                _record_without_vectors(lance_path, meta_path, fp, sha, skip.status,
                                        detect_dataset(fp))
                skipped += 1
                skipped_files.append({"file": fp.name, "status": skip.status, "reason": skip.reason})
                log(f"[indexer] [{i}/{len(files)}] SKIPPED {fp.name[:50]}: {skip.reason}")
                log("[indexer] SKIPPED_FILE " + json.dumps(
                    {"file": fp.name, "status": skip.status, "reason": skip.reason},
                    ensure_ascii=False))
                update_indexing_progress(meta_path, str(target), len(files), i, "indexing", fp.name)
                continue
            if not doc or not doc.text.strip():
                _record_without_vectors(lance_path, meta_path, fp, sha, "empty", detect_dataset(fp))
                log(f"[indexer] [{i}/{len(files)}] skip empty: {fp.name[:50]}")
                update_indexing_progress(meta_path, str(target), len(files), i, "indexing", fp.name)
                continue

            # Nothing is written until the document is fully parsed and
            # embedded. Deleting first and writing piece by piece over the
            # hours a file can take left half a document behind whenever the
            # run was killed, slept or lost the embedding server.
            chunks = chunk_document(doc)
            file_dataset = detect_dataset(fp)
            parents: dict[str, str] = {}
            for c in chunks:
                c.metadata["namespace"] = file_dataset
                p_id = c.metadata.get("parent_id")
                p_text = c.metadata.get("parent_text")
                if p_id and p_text:
                    parents[p_id] = p_text

            chunks_for_upsert, embs, new_cache_items = prepare_chunks_for_upsert(
                chunks,
                meta_path,
                lance_path,
                embed_fn=embed_chunks,
                get_cached_chunk_fn=get_cached_chunk,
                get_chunk_vector_fn=get_chunk_vector,
                use_cache=args.use_cache,
            )

            # A scanned file whose pages could not be recovered is indexed,
            # but not "indexed" in the same sense as a complete one — record
            # that, so an incomplete corpus is visible instead of assumed whole.
            ocr_report = (getattr(doc, "extra", None) or {}).get("ocr") or {}
            file_status = "indexed"
            if ocr_report.get("status") == "partial":
                file_status = "indexed_partial_ocr"
                log(f"[indexer] [{i}/{len(files)}] PARTIAL OCR {fp.name[:40]}: "
                    f"pages not recovered: {ocr_report.get('unrecovered_pages')}")
            elif ocr_report.get("status") == "failed":
                file_status = "indexed_ocr_failed"
                log(f"[indexer] [{i}/{len(files)}] OCR FAILED {fp.name[:40]}: "
                    f"{ocr_report.get('error_code', 'unknown')}")

            # Commit: seconds, under the store's writer lock. The file is first
            # flagged as mid-commit, so a crash before the metadata lands makes
            # the next run redo it even when its bytes have not changed.
            doc_id = chunks[0].doc_id if chunks else hashlib.sha256(str(fp).encode()).hexdigest()[:8]
            with writer_lock(lance_path, owner=f"indexer {fp.name}"):
                mark_reindexing(meta_path, str(fp))
                new_n = replace_document(lance_path, doc_id, chunks_for_upsert, embs)
                commit_document(
                    meta_path, str(fp), file_name=fp.name, format=doc.format, sha256=sha,
                    created_at=doc.created_at, modified_at=doc.modified_at,
                    chunk_count=len(chunks), status=file_status, dataset=file_dataset,
                    parents=parents,
                    cache_items=[(h, c.chunk_id, c.metadata.get("parent_id", c.chunk_id))
                                 for c, h in new_cache_items],
                )

            # Extract rules if normative in parallel
            # (skip entirely when disabled — must not delete existing rules)
            if file_dataset == "normative" and getattr(rules_extractor, "enabled", True):
                try:
                    replace_rules_after_complete_extraction(
                        meta_path, str(fp), chunks, rules_extractor
                    )
                except Exception as re_err:
                    log(f"[indexer] Rules extraction failed; preserving existing rules: {re_err}")

            total += len(chunks)
            log(f"[indexer] [{i}/{len(files)}] OK {len(chunks):4d} chunks (new={new_n}) [{file_dataset}]: {fp.name[:50]}")

            # ColPali visual embeddings (dormant unless config colpali.enabled).
            # Isolated store; no-op for old files / non-PDF / missing deps.
            try:
                from embedder.colpali import maybe_index_visual
                pages = maybe_index_visual(fp)
                if pages:
                    log(f"[indexer] [{i}/{len(files)}] colpali: {pages} pages -> visual store")
            except Exception as ce:
                log(f"[indexer] colpali WARN: {ce}")

            # Structured table rows -> Parquet (for deterministic sum_table_values).
            # Enabled by default (config tables.parquet_enabled); no-op for non-tables.
            try:
                from rag_server.table_parquet import maybe_write_for_indexer
                n_tab = maybe_write_for_indexer(str(fp))
                if n_tab:
                    log(f"[indexer] [{i}/{len(files)}] tables: {n_tab} rows -> parquet")
            except Exception as te:
                log(f"[indexer] table parquet WARN: {te}")

            # Semantic graph build
            if len(chunks) > 0:
                try:
                    from storage.graph import add_document_edges, init_graph
                    init_graph(meta_path)
                    doc_id = chunks[0].doc_id
                    edges = add_document_edges(lance_path, meta_path, doc_id, top_k=5)
                    if edges:
                        log(f"[indexer] [{i}/{len(files)}] graph: {edges} edges for {doc_id}")
                except Exception as ge:
                    log(f"[indexer] graph WARN: {ge}")
            
            update_indexing_progress(meta_path, str(target), len(files), i, "indexing", fp.name)
            if file_cooldown_sec > 0:
                time.sleep(file_cooldown_sec)

        except Exception as e:
            errors.append(f"{fp.name}: {e}")
            log(f"[indexer] [{i}/{len(files)}] ERR {fp.name[:40]}: {e}")
            update_indexing_progress(meta_path, str(target), len(files), i, "indexing", fp.name)
            if file_cooldown_sec > 0:
                time.sleep(file_cooldown_sec)

    # Fold the new rows into the indices. A full FTS rebuild here, once per
    # watcher run, is what filled the disk: 70 GB of replaced indices in two
    # days (see storage.vector_store.refresh_indices).
    if total > 0:
        try:
            from storage.vector_store import refresh_indices
            with writer_lock(lance_path, owner="indexer indices"):
                refresh_indices(lance_path)
        except Exception as fe:
            log(f"[indexer] index refresh WARN: {fe}")

    update_indexing_progress(meta_path, str(target), len(files), len(files), "completed", "")
    duration = int(time.time() - t0)
    log(f"[indexer] DONE chunks={total} skipped={skipped} errors={len(errors)} time={duration}s "
        f"unreadable={len(skipped_files)}")


if __name__ == "__main__":
    main()
