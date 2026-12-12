from __future__ import annotations
import sys
import hashlib
import json
import threading
from pathlib import Path
import yaml
import os

ROOT = Path(__file__).parent.parent
sys.path.insert(0, str(ROOT))

_jobs: dict[str, dict] = {}
_jobs_lock = threading.Lock()


def _is_process_running(pid: int | None) -> bool:
    if not pid:
        return False
    try:
        import psutil
        proc = psutil.Process(int(pid))
        cmdline = " ".join(proc.cmdline()).casefold()
        return "indexer.py" in cmdline
    except ImportError:
        pass
    except Exception:
        return False
    try:
        os.kill(int(pid), 0)
    except OSError:
        return False
    return True


def _read_tail(path: Path, max_chars: int = 20000) -> str:
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""
    return text[-max_chars:]


def _infer_finished_reindex_status(job: dict) -> tuple[str | None, str | None]:
    log_value = job.get("log_path")
    if not log_value:
        return "failed", "reindex process finished without a log_path"

    log_path = Path(log_value)
    err_path = log_path.with_name(log_path.stem + ".err" + log_path.suffix)
    text = _read_tail(log_path) + "\n" + _read_tail(err_path)
    if "[indexer] DONE" not in text:
        if log_path.exists() or err_path.exists():
            return "failed", "reindex process finished without DONE marker"
        return "failed", "reindex process finished without log files"

    done_lines = [line for line in text.splitlines() if "[indexer] DONE" in line]
    last_done = done_lines[-1] if done_lines else ""
    failed = "errors=0" not in last_done
    return ("failed" if failed else "completed"), last_done or None


def _cfg() -> dict:
    from config_loader import require_config
    return require_config()


def _db_paths() -> tuple[Path, Path]:
    cfg = _cfg()
    return (
        ROOT / cfg["storage"]["lancedb_path"],
        ROOT / cfg["storage"]["metadata_db"],
    )


def build_reindex_command(
    python_exe: str,
    indexer_script: str,
    target: Path,
    force: bool = False,
    use_cache: bool = True,
) -> list[str]:
    command = [python_exe, indexer_script]
    if force:
        command.append("--force")
    if not use_cache:
        command.append("--no-cache")
    command.append(str(target))
    return command


def build_search_scope_key(
    dataset: str | None,
    folder_filter: str | None,
    alpha: float,
    model_name: str,
    route: str | None = None,
    corpus_generation: str = "",
    top_k: int | None = None,
    rerank: bool | None = None,
    auto_rerank: bool = True,
    hyde: bool = False,
) -> str:
    parts = [
        model_name,
        f"corpus:{corpus_generation}",
        "retrieval-quality-v12-numeric-evidence",
        route or "",
        dataset or "",
        folder_filter or "",
        str(alpha),
    ]
    if top_k is not None:
        parts.append(f"top_k:{top_k}")
    if rerank is True:
        parts.append("rerank:forced")
    elif rerank is False:
        parts.append("rerank:disabled")
    elif auto_rerank:
        parts.append("auto-rerank")
    if hyde:
        parts.append("hyde:on")
    return "|".join(parts)


def _filter_visual_hits(
    hits: list[dict],
    meta_path: Path,
    dataset: str | None = None,
    folder_filter: str | None = None,
) -> list[dict]:
    filtered = list(hits)
    if folder_filter:
        needle = folder_filter.casefold()
        filtered = [
            h for h in filtered
            if needle in str(h.get("source_path", "")).casefold()
        ]
    if dataset and filtered:
        import sqlite3

        paths = [str(h.get("source_path", "")) for h in filtered if h.get("source_path")]
        if not paths or not meta_path.exists():
            return []
        placeholders = ",".join("?" for _ in paths)
        con = sqlite3.connect(f"file:{meta_path}?mode=ro", uri=True, timeout=10)
        try:
            rows = con.execute(
                f"SELECT source_path FROM files WHERE dataset = ? AND source_path IN ({placeholders})",
                [dataset] + paths,
            ).fetchall()
            allowed = {r[0] for r in rows}
        finally:
            con.close()
        filtered = [h for h in filtered if h.get("source_path") in allowed]
    return filtered


# Deterministic weak-retrieval retry augmentations per route (no LLM).
_RETRY_AUGMENT = {
    "project_ov2": "ОВ2 ПВ ДВ противодымная вентиляция дымоудаление подпор воздуха",
    "normative_fire": "СП 7.13130 противодымная вентиляция дымоудаление подпор вытяжная приточная",
    "normative_hvac": "СП 60.13330 отопление вентиляция кондиционирование воздухообмен микроклимат утилизация теплоты",
}

def auto_rerank_enabled() -> bool:
    cfg = _cfg()
    return bool(cfg.get("retrieval", {}).get("auto_rerank", False))


def blocked_result(
    error_code: str,
    detail: str,
    action: str,
    debug: bool = False,
) -> list[dict] | dict:
    """A retrieval the contour refuses to serve, stated as a result.

    Returning zero hits would be indistinguishable from "nothing matched", so a
    blocked search carries its machine-readable code and the operator action
    that clears it.
    """
    payload = {
        "error": detail,
        "error_code": error_code,
        "status": "blocked",
        "action": action,
    }
    if debug:
        return {"debug": {"status": "blocked", "error_code": error_code,
                          "reason": detail, "action": action},
                "results": []}
    return [payload]


# Answer depth. brief is the default: where the passage is and what it says,
# without the ~1000-token parent context that `text` carries next to a nearly
# identical `child_text`. full returns the result as the search built it.
DETAIL_LEVELS = ("brief", "full")
# 350 characters of Russian norm text are about 160 tokens, so five brief
# results with their file names and paths stay under 1500 tokens.
BRIEF_QUOTE_CHARS = 350
_FULL_ONLY_KEYS = {"text", "child_text", "context_source", "context_chars",
                   "quality", "parent_id", "chunk_id"}


def _brief(item: dict) -> dict:
    if not isinstance(item, dict) or not ({"text", "child_text"} & item.keys()):
        return item
    quote = (item.get("child_text") or item.get("text") or "").strip()
    if len(quote) > BRIEF_QUOTE_CHARS:
        cut = quote[:BRIEF_QUOTE_CHARS]
        space = cut.rfind(" ")
        if space > BRIEF_QUOTE_CHARS // 2:
            cut = cut[:space]
        quote = cut.rstrip(" ,;:") + "…"
    out = {k: v for k, v in item.items() if k not in _FULL_ONLY_KEYS}
    if isinstance(out.get("score"), float):
        out["score"] = round(out["score"], 3)
    out["quote"] = quote
    return out


def shape_results(results, detail: str = "brief"):
    if str(detail or "brief").casefold() == "full" or not isinstance(results, list):
        return results
    return [_brief(item) for item in results]


# What the agent is told about the whole answer, on the first result. The
# grade is the CRAG verdict the search already computes; until now it only
# reached the client with debug=true, so a weak answer looked like a strong
# one. The thresholds behind it (crag.CORRECT_MIN, AMBIGUOUS_MIN) were set on
# the golden set and are worth checking against the baseline measurement.
_MATCH_HINTS = {
    "strong": "",
    "weak": ("The passages only partly match. Read them before quoting; ask again with "
             "the norm designation, clause or exact term, or narrow folder_filter."),
    "partial": ("Part of what was asked was not confirmed in the returned text; see "
                "evidence_status. Quote only what the passages say."),
    "none": ("Nothing in the index matches well. Try other words, check with list_indexed "
             "that the document is indexed, or say that the documents do not cover it."),
}


def match_quality(verdict, results: list[dict]) -> dict:
    """`match_quality` and `match_hint` for the first result, or {} for no results."""
    if not results:
        return {}
    label = getattr(verdict, "label", "")
    if label == "correct":
        quality, hint = "strong", _MATCH_HINTS["strong"]
    elif label == "uncertain":
        quality, hint = "weak", _MATCH_HINTS["partial"]
    elif label == "ambiguous":
        quality, hint = "weak", _MATCH_HINTS["weak"]
    else:
        quality, hint = "none", _MATCH_HINTS["none"]
    if not any(r.get("text") or r.get("child_text") for r in results):
        quality, hint = "none", _MATCH_HINTS["none"]
    return {"match_quality": quality, **({"match_hint": hint} if hint else {})}


# How many named norms get their own restricted read, and how deep. The guard
# is one ranked list among the subqueries, so its influence stays bounded.
#
# Off by default, and that is a measurement rather than caution. On the golden
# set the guard is a large win when the cross-encoder is not in play and a loss
# when it is:
#
#     guard off, rerank off   hit@5 0.4545   mrr 0.2576   passed 5/11
#     guard on,  rerank off   hit@5 0.7273   mrr 0.4242   passed 8/11
#     guard off, rerank on    hit@5 0.8182   mrr 0.4621   passed 6/11
#     guard on,  rerank on    hit@5 0.6364   mrr 0.4167   passed 6/11
#
# The guard puts the named document's own passages in the pool; the reranker
# then judges them on their own merit and drops them, because being from the
# right document is not the same as answering the question. Two mechanisms
# solving the same problem, and together they are worse than either alone.
# Useful where the reranker is unavailable — it was returning 500 for an
# unknown length of time before this session.
NAMED_NORM_LIMIT = 3
NAMED_NORM_DEPTH = 12


def fill_to_top_k(focused: list[dict], pool: list[dict], top_k: int) -> list[dict]:
    """Keep the concentrated head, then top up from the pool to `top_k`.

    Source concentration used to run on a list that had already been cut to
    top_k, so it could only remove: 15 of 16 measured queries came back short of
    what was asked. Concentration still decides what leads; the remainder keeps
    retrieval order below it instead of turning into missing results.
    """
    final = list(focused[:top_k])
    if len(final) >= top_k:
        return final
    seen = {c.get("chunk_id") or id(c) for c in final}
    for candidate in pool:
        if len(final) >= top_k:
            break
        marker = candidate.get("chunk_id") or id(candidate)
        if marker in seen:
            continue
        seen.add(marker)
        final.append(candidate)
    return final


def subquery_pool_size(pool_size: int, subquery_count: int) -> int:
    """How deep each subquery reads.

    The budget used to be divided by (subquery_count - 1), so recall per
    subquery fell as the query plan grew richer — backwards, since RRF needs
    each list deep enough to have something to fuse. Subquery reads are
    concurrent and cheap; give each one the full budget.
    """
    return max(24, int(pool_size))


def merge_search_traces(sub_traces: list[dict], subquery_count: int) -> dict:
    """Fold per-subquery store traces into one honest retrieval trace."""
    channels: list[str] = []
    for sub in sub_traces:
        for channel in sub.get("channels", []):
            if channel not in channels:
                channels.append(channel)
    degraded = [s for s in sub_traces if s.get("degraded")]
    # Several subqueries are fused by RRF; a single one keeps whatever the store
    # channel produced.
    if subquery_count > 1:
        fusion, score_kind = "rrf", "rrf"
    elif sub_traces:
        fusion = sub_traces[0].get("fusion", "none")
        score_kind = sub_traces[0].get("score_kind", "unknown")
    else:
        fusion, score_kind = "none", "unknown"
    # Parent hydration is part of retrieval health: serving child chunks where
    # parents exist quietly strips context down to 150 tokens.
    hydrated = sum(s.get("parent_hydration", {}).get("hydrated", 0) for s in sub_traces)
    fell_back = sum(
        s.get("parent_hydration", {}).get("fell_back_to_child", 0) for s in sub_traces
    )
    hydration_errors = [
        s["parent_hydration"]["error"]
        for s in sub_traces
        if s.get("parent_hydration", {}).get("error")
    ]
    has_err = any(s.get("status") == "error" for s in sub_traces)
    all_empty = bool(sub_traces and all(s.get("status") == "empty" for s in sub_traces))
    overall_status = "error" if has_err else ("empty" if all_empty else "ok")
    return {
        "channels": channels,
        "fusion": fusion,
        "score_kind": score_kind,
        "subqueries": subquery_count,
        "degraded": bool(degraded or hydration_errors or fell_back),
        "lexical_match_modes": sorted({s["lexical_match_mode"] for s in sub_traces if s.get("lexical_match_mode")}),
        "degraded_reason": degraded[0].get("degraded_reason", "") if degraded else "",
        "degraded_subqueries": len(degraded),
        "status": overall_status,
        "parent_hydration": {
            "hydrated": hydrated,
            "fell_back_to_child": fell_back,
            "source_mismatch": sum(s.get("parent_hydration", {}).get("source_mismatch", 0) for s in sub_traces),
            "error": hydration_errors[0] if hydration_errors else "",
        },
    }


def search_documents(
    query: str,
    folder_filter: str | None = None,
    top_k: int = 5,
    dataset: str | None = None,
    rerank: bool | None = None,
    alpha: float | None = None,
    use_cache: bool = True,
    debug: bool = False,
    include_visual: bool = False,
    use_les_db: bool = False,
    detail: str = "brief",
) -> list[dict] | dict:
    from embedder.client import _DEFAULT_PROVIDER, get_embeddings
    from storage.vector_store import search
    from storage.semantic_cache import SemanticCache
    from storage.metadata_db import get_corpus_generation
    from rag_server.query_planner import fuse_ranked_results, plan_query
    from rag_server.retrieval_quality import apply_retrieval_quality
    from rag_server.rerank_policy import decide_rerank
    from rag_server.named_norms import extract_norm_designations
    from rag_server.query_router import route_query
    from storage.source_focus import concentrate_sources

    if use_les_db:
        from storage.les_qdrant_client import LesQdrantBridge
        from embedder.client import get_embeddings
        bridge = LesQdrantBridge(str(ROOT / "config.yaml"))
        if bridge.enabled:
            emb = get_embeddings([query], is_query=True)[0]
            results = bridge.search(
                query_embedding=emb, 
                top_k=top_k, 
                folder_filter=folder_filter, 
                dataset=dataset
            )
            if debug:
                return {"query": query, "results": results, "bridge_used": True}
            return results
        else:
            print("[tools] Les Qdrant bridge is disabled in config.yaml. Falling back to LanceDB.", file=sys.stderr)

    lance_path, meta_path = _db_paths()
    top_k = max(1, min(top_k, 20))

    import sqlite3
    from rag_server.norm_resolver import get_norm_registry
    try:
        corpus_generation = str(get_corpus_generation(meta_path))
        norm_reg = get_norm_registry(meta_path)
        multi_res = norm_reg.resolve_all(query)
    except (sqlite3.Error, OSError):
        return blocked_result(
            "metadata_unavailable", "Не удалось прочитать реестр документов.",
            "Проверьте доступность базы метаданных.", debug=debug,
        )
    focus_max_docs = max(1, int((_cfg().get("retrieval") or {}).get("focus_max_docs", 3)))
    named_norm_guard = bool((_cfg().get("retrieval") or {}).get("named_norm_guard", False))
    cache = SemanticCache(db_path=str(meta_path), corpus_generation=corpus_generation)
    auto_rerank = auto_rerank_enabled()
    contract_state = {"expected_model": _DEFAULT_PROVIDER.get_model_name(), "status": "not_used"}
    cache_hit = False

    # ── Exact Norm Resolution (ENR) ──────────────────────────────────────────

    if multi_res.overall_status == "norm_not_found":
        absent_names = [r.target.raw_match for r in multi_res.resolutions if r.status == "norm_absent_from_corpus"]
        primary_name = absent_names[0] if absent_names else query
        msg = f"Нормативный документ {', '.join(absent_names)} отсутствует в корпоративном корпусе"
        trace = {
            "status": "norm_not_found",
            "error_code": "norm_absent_from_corpus",
            "target_norm": primary_name,
            "target_norms": absent_names,
            "channels": [],
            "score_kind": "none",
        }
        if debug:
            return {
                "query": query,
                "results": [],
                "status": "norm_not_found",
                "error_code": "norm_absent_from_corpus",
                "target_norm": primary_name,
                "target_norms": absent_names,
                "message": f"{msg} документов.",
                "debug": trace,
                "retrieval_trace": trace,
            }
        return [{
            "status": "norm_not_found",
            "error_code": "norm_absent_from_corpus",
            "target_norm": primary_name,
            "target_norms": absent_names,
            "message": f"{msg} документов.",
            "action": "document_not_in_corpus",
        }]

    if not multi_res.target_source_paths and any(r.status == "edition_unverified" for r in multi_res.resolutions):
        return blocked_result(
            "edition_unverified", "Запрошенная редакция не подтверждена в корпусе.",
            "Уточните редакцию или источник документа.", debug=debug,
        )
    target_source_paths = multi_res.target_source_paths
    primary_norm = multi_res.primary_target
    target_clause = primary_norm.clause if primary_norm else None
    unresolved_norms = [r.target.raw_match for r in multi_res.resolutions if not r.target_source_path]

    try:
        # ── deterministic scope routing (explicit args always win) ──────────
        route = route_query(
            query, explicit_dataset=dataset, explicit_folder_filter=folder_filter
        )
        applied_dataset = route.dataset
        applied_folder = route.folder_filter
        from rag_server import project_evidence
        identifiers, wants_properties = project_evidence.project_request(query, applied_dataset)

        # A question carries meaning and the dense channel judges meaning
        # well; a room or system code carries none, and the embedder answers it
        # with noise that happens to look normative. Measured on the live index:
        # «1.02.11.024 1.02.11.025» returns nothing containing the code at
        # alpha 0.7 and four of five at 0.3. An alpha the caller passed is a
        # decision and is left alone.
        from rag_server.query_shape import lexical_alpha
        effective_alpha = lexical_alpha(
            query, default=0.7 if alpha is None else alpha,
            explicit=alpha is not None,
        )

        try:
            from rag_server.hyde import is_enabled as _hyde_check
            hyde_active = _hyde_check()
        except Exception:
            hyde_active = False

        scope_key = build_search_scope_key(
            applied_dataset, applied_folder, effective_alpha,
            _DEFAULT_PROVIDER.get_model_name(), route=route.route,
            corpus_generation=corpus_generation, top_k=top_k,
            rerank=rerank, auto_rerank=auto_rerank, hyde=hyde_active,
        )

        # Core retrieval, reusable for the weak-retrieval retry.
        def _execute(
            effective_query: str,
            use_hyde: bool = False,
            first_embedding: list[float] | None = None,
        ):
            plan = plan_query(
                effective_query, dataset=applied_dataset, route=route.route
            )
            query_texts = list(plan.queries)
            if target_source_paths and len(query_texts) > 2:
                # Exact norm resolved by ENR: cap extraneous route expansions
                query_texts = query_texts[:2]
            # HyDE (config hyde.enabled): generate a hypothetical answer passage
            # and add it as an extra query vector. Only on the weak-retrieval
            # retry (use_hyde) so normal queries pay no LLM latency.
            if use_hyde:
                try:
                    from rag_server.hyde import is_enabled as _hyde_on, generate_hypothetical
                    if _hyde_on():
                        hypo = generate_hypothetical(effective_query)
                        if hypo:
                            query_texts.append(hypo)
                except Exception as _hyde_err:
                    print(f"[tools] hyde skipped: {_hyde_err}", file=sys.stderr)
            if effective_alpha == 0.0:
                vecs = [None] * len(query_texts)
            else:
                if first_embedding is not None and query_texts and query_texts[0] == effective_query:
                    vecs = [first_embedding]
                    if len(query_texts) > 1:
                        vecs.extend(get_embeddings(query_texts[1:], is_query=True))
                else:
                    vecs = get_embeddings(query_texts, is_query=True)
            pool_size = max(top_k * 8, 30)
            per_query_pool = subquery_pool_size(pool_size, len(query_texts))

            def _one(pair):
                qt, qv = pair
                sub_trace: dict = {}
                rows = search(
                    lance_path, qv, top_k=per_query_pool,
                    folder_filter=applied_folder, query_text=qt,
                    hybrid=True, dataset=applied_dataset, alpha=effective_alpha,
                    trace=sub_trace, meta_path=meta_path,
                )
                return rows, sub_trace

            pairs = list(zip(query_texts, vecs))
            if len(pairs) == 1:
                paired = [_one(pairs[0])]
            else:
                # Subquery searches are independent reads — run them concurrently
                # (each was ~400ms serial; LanceDB handles concurrent reads).
                from concurrent.futures import ThreadPoolExecutor
                with ThreadPoolExecutor(max_workers=min(4, len(pairs))) as ex:
                    paired = list(ex.map(_one, pairs))
            result_lists = [rows for rows, _ in paired]
            sub_traces = [sub for _, sub in paired]

            # Exact guard for a norm the plan names outright. A designation is
            # document identity and the lexical channel reads chunk text, so
            # "СП 484.1311500" retrieved the 93 documents that cite it and not
            # the norm itself — it sat at rank 40 for a query spelling out its
            # number. One extra read restricted to that document puts its own
            # best passages in the pool; fusion still decides where they land.
            # Skipped when the caller scoped the search themselves.
            named = (
                extract_norm_designations(" ".join(query_texts))[:NAMED_NORM_LIMIT]
                if named_norm_guard and not folder_filter
                else []
            )
            if target_source_paths and not folder_filter:
                for tp in target_source_paths:
                    if tp not in named:
                        named.append(tp)
            for designation in named:
                try:
                    guard_vec = vecs[0] if vecs and vecs[0] is not None else None
                    rows = search(
                        lance_path, guard_vec, top_k=NAMED_NORM_DEPTH,
                        folder_filter=designation, query_text=effective_query,
                        hybrid=True, dataset=applied_dataset, alpha=effective_alpha,
                        meta_path=meta_path,
                    )
                except Exception as guard_err:
                    print(f"[tools] named-norm guard skipped for "
                          f"{designation}: {guard_err}", file=sys.stderr)
                    continue
                if rows:
                    result_lists.append(rows)
            named_guard = {"designations": named,
                           "lists": len(result_lists) - len(paired)}
            retrieval_trace = merge_search_traces(sub_traces, len(pairs))
            retrieval_trace["named_norm_guard"] = named_guard
            retrieval_trace["norm_resolutions"] = [
                {
                    "target": r.target.raw_match,
                    "status": r.status,
                    "warning": r.warning,
                    "file_name": Path(r.target_source_path).name if r.target_source_path else None,
                }
                for r in multi_res.resolutions
            ]
            if any(r.status == "edition_unverified" for r in multi_res.resolutions):
                retrieval_trace["edition_status"] = "edition_unverified"
            else:
                retrieval_trace["edition_status"] = "partial" if unresolved_norms else "verified"
            results = (
                result_lists[0]
                if len(result_lists) == 1
                else fuse_ranked_results(
                    result_lists, limit=pool_size,
                    original_weight=2.0 if applied_dataset == "normative" and query_texts[0] == effective_query else 1.0,
                )
            )
            quality_pool = apply_retrieval_quality(
                effective_query, results, dataset=applied_dataset,
                top_k=max(top_k * 4, top_k), max_per_doc=2, evidence_ids=identifiers, evidence_slots=top_k,
                target_source_path=target_source_paths,
                target_clause=target_clause,
            )

            verified_clauses = []
            unresolved = list(unresolved_norms)
            for resolution_index, resolution in enumerate(multi_res.resolutions):
                target = resolution.target
                if not target.clause or not resolution.target_source_path:
                    continue
                matches = norm_reg.extract_clause_from_doc(
                    resolution.target_source_path, target.clause, target.clause_type
                )
                best_c = next((match for match in matches if match.is_header), None)
                if resolution_index == 0:
                    retrieval_trace["target_clause"] = target.clause
                    retrieval_trace["clause_status"] = (
                        best_c.context_status if best_c else
                        matches[0].context_status if matches else "clause_not_found"
                    )
                if best_c:
                    clause_item = {
                        "chunk_id": (f"clause_{best_c.clause_num}" if len(multi_res.resolutions) == 1
                                     else f"clause_{resolution_index}_{best_c.parent_id}_{best_c.clause_num}"),
                        "parent_id": best_c.parent_id,
                        "doc_id": "norm_clause",
                        "text": best_c.text,
                        "child_text": best_c.text[:300],
                        "context_source": "parent_clause_verified",
                        "context_chars": len(best_c.text),
                        "source_path": best_c.source_path,
                        "file_name": best_c.file_name,
                        "section": f"Пункт {best_c.clause_num}",
                        "score": 1.0,
                        "clause_status": best_c.context_status,
                        "amendment_note": best_c.amendment_note,
                        "quality": {
                            "base_score": 1.0,
                            "target_norm_priority": 3,
                            "clause_match_priority": 3,
                            "clause_status": best_c.context_status,
                        }
                    }
                    verified_clauses.append((target, clause_item))
                else:
                    unresolved.append(f"{target.raw_match} · {target.clause}")
            quality_pool[:0] = [item for _, item in verified_clauses]
            evidence_pool = list(quality_pool) if identifiers else []
            decision = decide_rerank(
                explicit_rerank=rerank, auto_enabled=auto_rerank,
                plan=plan, quality_pool=quality_pool, top_k=top_k,
            )
            rerank_trace: dict = {"status": "not_applied", "reason": decision.reason}
            if decision.apply and len(quality_pool) > top_k:
                try:
                    from rag_server.reranker import rerank_sync
                    quality_pool = rerank_sync(
                        effective_query, quality_pool, top_k=top_k, trace=rerank_trace
                    )
                    if rerank_trace.get("status") == "applied":
                        retrieval_trace["score_kind"] = "rerank_logit"
                except Exception as re_err:
                    print(f"[tools] reranker skipped: {re_err}", file=sys.stderr)
                    rerank_trace = {
                        "status": "failed",
                        "reason": f"{type(re_err).__name__}: {re_err}",
                    }
                    quality_pool = quality_pool[:top_k]
            focused = concentrate_sources(
                quality_pool, max_docs=focus_max_docs, min_score=0.30, query=None
            )
            final = fill_to_top_k(focused or quality_pool, quality_pool, top_k)
            final = project_evidence.select_evidence(identifiers, evidence_pool, final, top_k)
            if len(multi_res.resolutions) > 1:
                # Reserve one slot per verified request in caller order, even when
                # concentration or a reranker prefers one of the two documents.
                reserved = [item for _, item in verified_clauses]
                reserved_ids = {item["chunk_id"] for item in reserved}
                extras = [item for item in final if item.get("chunk_id") not in reserved_ids]
                if unresolved_norms:
                    extras = [item for item in extras if item.get("source_path") in target_source_paths]
                final = (reserved + extras)[:top_k]
                unresolved.extend(f"{target.raw_match} · {target.clause}"
                                  for target, _ in verified_clauses[top_k:])
            if unresolved:
                retrieval_trace["unresolved_targets"] = unresolved
            return final, plan, decision, retrieval_trace, rerank_trace

        # ── Embedding contract ──────────────────────────────────────────────
        # Verify the stored index manifest before trusting any retrieval.
        from embedder.contract import EmbeddingContractError
        from storage.index_manifest import load_manifest, verify_manifest

        manifest_status, manifest_code, manifest_detail = verify_manifest(
            load_manifest(lance_path),
            model=_DEFAULT_PROVIDER.get_model_name(),
            dimension=_DEFAULT_PROVIDER.get_dimension(),
        )
        if manifest_code:
            return blocked_result(
                manifest_code, manifest_detail,
                "reindex the corpus with the configured model, or point "
                "storage.lancedb_path at the store this model built",
                debug=debug,
            )

        # Cached text cannot reconstruct visual hits or the original retrieval trace.
        cache_text = use_cache and not (debug or include_visual or rerank is True or unresolved_norms or any(r.target.clause for r in multi_res.resolutions))
        if cache_text:
            from storage.vector_store import ANN_NPROBES, ANN_REFINE_FACTOR
            identity = ["returned-evidence-v3", query, _cfg().get("retrieval") or {}, ANN_NPROBES, ANN_REFINE_FACTOR]
            key_bytes = json.dumps(identity, sort_keys=True, ensure_ascii=False).encode("utf-8")
            scope_key += "|" + hashlib.sha256(key_bytes).hexdigest()
            hit = cache.lookup_exact(query, scope_key=scope_key)
            if hit:
                cached = hit.results[:top_k]
                return shape_results(
                    project_evidence.annotate(cached, project_evidence.notice(identifiers, cached, wants_properties)),
                    detail)

        primary_embedding = None
        if effective_alpha == 0.0:
            # Pure FTS route: bypass all embedding computation
            primary_embedding = None
        else:
            try:
                # Embedding for cache key uses the original query (stable across retries).
                primary_embedding = get_embeddings([query], is_query=True)[0]
                if hasattr(_DEFAULT_PROVIDER, "contract_state"):
                    contract_state = _DEFAULT_PROVIDER.contract_state()
            except EmbeddingContractError as ce:
                return blocked_result(
                    ce.code, ce.detail,
                    "load the configured embedding model in the server, then retry",
                    debug=debug,
                )

        final, plan, rerank_decision, retrieval_info, rerank_info = _execute(
            query, first_embedding=primary_embedding
        )

        # ── CRAG: grade retrieval; correct once if warranted (no LLM) ───────
        from rag_server.crag import grade_retrieval
        verdict = grade_retrieval(query, final, route, top_k)
        crag_corrected = False
        try:
            from rag_server.hyde import is_enabled as _hyde_on
            hyde_on = _hyde_on()
        except Exception:
            hyde_on = False
        if verdict.needs_correction and not retrieval_info.get("unresolved_targets") and (route.route in _RETRY_AUGMENT or hyde_on):
            retry_query = (f"{query} {_RETRY_AUGMENT[route.route]}"
                           if route.route in _RETRY_AUGMENT else query)
            # HyDE fires here (weak retrieval) so good queries stay fast.
            (retry_final, retry_plan, retry_decision,
             retry_retrieval_info, retry_rerank_info) = _execute(retry_query, use_hyde=hyde_on)
            retry_verdict = grade_retrieval(query, retry_final, route, top_k)
            better = (
                retry_verdict.confidence > verdict.confidence
                or (retry_final and not final)
            )
            if project_evidence.prefer_retry(identifiers, final, retry_final, better):
                final, plan, rerank_decision = retry_final, retry_plan, retry_decision
                retrieval_info, rerank_info = retry_retrieval_info, retry_rerank_info
                verdict = retry_verdict
                crag_corrected = True
                print(
                    f"[tools] CRAG correction applied verdict={verdict.label} "
                    f"conf={verdict.confidence:.2f}",
                    file=sys.stderr,
                )

        is_degraded = bool(retrieval_info.get("degraded", False))
        if retrieval_info.get("status") == "error" and not final:
            reason = retrieval_info.get("degraded_reason", "retrieval_failed")
            return blocked_result(
                "fts_error" if reason.startswith("fts_") else "retrieval_backend_error",
                "Поисковый канал не выполнил запрос.",
                "Проверьте состояние поискового сервиса и индекса.",
                debug=debug,
            )

        unresolved = retrieval_info.get("unresolved_targets", [])
        if not unresolved and final and verdict.label == "correct" and applied_dataset == "normative":
            from rag_server.crag import unconfirmed_quantities
            missing = unconfirmed_quantities(query, final)
            if missing:
                from rag_server.crag import CragVerdict
                verdict = CragVerdict("uncertain", 0.0, "quantity_not_confirmed_in_returned_text", False)
                final = [dict(final[0], evidence_status="partial", unconfirmed_quantities=missing), *final[1:]]
                retrieval_info["unconfirmed_quantities"] = missing
        if unresolved:
            from rag_server.crag import CragVerdict
            verdict = CragVerdict("uncertain", 0.0, "requested_evidence_incomplete", False)
            notice = {"evidence_status": "partial", "unresolved_targets": unresolved}
            if final:
                final = [dict(final[0], **notice), *final[1:]]
            elif not debug:
                final = [dict(notice, status="partial")]
        evidence_notice = project_evidence.notice(identifiers, final, wants_properties)
        if evidence_notice:
            from rag_server.crag import CragVerdict
            verdict = CragVerdict("uncertain", 0.0, evidence_notice["evidence_reason"], False)
            final = project_evidence.annotate(final, evidence_notice)
            retrieval_info.update(evidence_notice)
        quality = match_quality(verdict, final)
        if quality and final:
            final = [dict(final[0], **quality), *final[1:]]
        if cache_text and final and not is_degraded and rerank_decision.reason != "forced":
            cache.store(query, None, final, scope_key=scope_key)

        # ── ColPali visual hits (drawings) — kept OUT of the text results list
        # to preserve the result contract; surfaced via include_visual or the
        # dedicated search_drawings tool. debug alone never calls the visual
        # backend: with backend=api that would send the query outside. ─────
        visual_hits: list[dict] = []
        if include_visual:
            try:
                from embedder.colpali import is_enabled as _cp_on, search_visual
                if _cp_on():
                    visual_raw = search_visual(query, top_k=top_k)
                    for h in _filter_visual_hits(
                        visual_raw, meta_path,
                        dataset=applied_dataset, folder_filter=applied_folder,
                    )[:3]:
                        h = dict(h)
                        h["type"] = "drawing"
                        visual_hits.append(h)
            except Exception as _cp_err:
                print(f"[tools] visual search skipped: {_cp_err}", file=sys.stderr)

        if not debug:
            shaped = shape_results(final, detail)
            return {"results": shaped, "visual": visual_hits} if include_visual else shaped

        trace = {
            # A hybrid request served by the dense channel alone is degraded,
            # and the status has to say so — otherwise a broken FTS index and a
            # healthy contour produce identical traces.
            "status": "partial" if evidence_notice or unresolved or retrieval_info.get("unconfirmed_quantities") else ("degraded" if retrieval_info.get("degraded") else "ok"),
            "route": route.route,
            "reason": route.reason,
            "confidence": route.confidence,
            "matched_terms": list(route.matched_terms),
            "inferred_dataset": route.inferred_dataset,
            "inferred_folder_filter": route.inferred_folder_filter,
            "applied_dataset": applied_dataset,
            "applied_folder_filter": applied_folder,
            "ambiguous": route.ambiguous,
            "subqueries": list(plan.queries),
            "retrieval": retrieval_info,
            "clause_status": retrieval_info.get("clause_status"),
            "target_clause": retrieval_info.get("target_clause"),
            "edition_status": retrieval_info.get("edition_status", "verified"),
            "norm_resolutions": retrieval_info.get("norm_resolutions", []),
            "embedding_contract": {
                "expected_model": contract_state.get("expected_model", ""),
                "actual_model": contract_state.get("actual_model", ""),
                "status": contract_state.get("status", "unchecked"),
                "manifest": manifest_status,
            },
            "rerank": {
                # Whether the policy asked for a rerank, kept separate from
                # whether one happened: `applied: true` next to `status: failed`
                # read as a contradiction, and the policy's own reason was
                # overwritten by the failure reason.
                "decision": rerank_decision.apply,
                "decision_reason": rerank_decision.reason,
                **rerank_info,
            },
            "match_quality": (quality or {}).get("match_quality", "none"),
            "crag": {
                "verdict": verdict.label,
                "confidence": verdict.confidence,
                "reason": verdict.reason,
                "corrected": crag_corrected,
            },
            "cache_hit": cache_hit,
        }
        if route.structured:
            trace["structured_hint"] = {
                "tool": "extract_structured_values",
                "suggested_label": route.structured_label,
                "reason": "query matched structured_table terms",
            }
        trace["visual_hits"] = visual_hits
        return {"debug": trace, "results": final, "visual": visual_hits}
    except Exception as e:
        return blocked_result("retrieval_backend_error", "Не удалось выполнить поиск.",
                              "Проверьте локальный журнал сервиса.", debug=debug)


def search_rules(
    query: str,
    subject: str | None = None,
    parameter: str | None = None,
    limit: int = 10,
) -> list[dict]:
    _, meta_path = _db_paths()
    import sqlite3
    if not meta_path.exists():
        return []
    try:
        with sqlite3.connect(meta_path) as conn:
            conn.row_factory = sqlite3.Row
            where = []
            params = []
            if query:
                where.append("(rule_text LIKE ? OR subject LIKE ? OR parameter LIKE ?)")
                q_wild = f"%{query}%"
                params.extend([q_wild, q_wild, q_wild])
            if subject:
                where.append("subject LIKE ?")
                params.append(f"%{subject}%")
            if parameter:
                where.append("parameter LIKE ?")
                params.append(f"%{parameter}%")
            
            sql = "SELECT * FROM engineering_rules"
            if where:
                sql += " WHERE " + " AND ".join(where)
            sql += " LIMIT ?"
            params.append(limit)
            
            cursor = conn.execute(sql, params)
            return [dict(r) for r in cursor.fetchall()]
    except Exception as e:
        return [{"error": str(e)}]


def extract_structured_values(
    label: str,
    source_like: str | None = None,
    limit: int = 500,
    max_rows: int = 50,
) -> dict:
    """Extract label/value pairs from already indexed parent chunks."""
    import sqlite3
    from structured_values.extractor import extract_labeled_values

    _lance_path, meta_path = _db_paths()
    if not meta_path.exists():
        return {"error": f"Metadata DB not found: {meta_path}"}

    limit = max(1, min(int(limit), 5000))
    max_rows = max(1, min(int(max_rows), 500))
    label = str(label or "").strip()
    if not label:
        return {"error": "label is required"}

    # SQLite LIKE is not case-insensitive for Cyrillic, so pre-filter on a few
    # case variants of the label (the Python extractor below casefolds anyway).
    variants = list(dict.fromkeys([label, label.lower(), label.upper(), label.capitalize()]))
    where = ["(" + " OR ".join("parent_text LIKE ?" for _ in variants) + ")"]
    params: list[str | int] = [f"%{v}%" for v in variants]
    if source_like:
        where.append("source_path LIKE ?")
        params.append(f"%{source_like}%")
    params.append(limit)

    sql = f"""
        SELECT source_path, parent_text
        FROM parent_chunks
        WHERE {' AND '.join(where)}
        LIMIT ?
    """

    rows = []
    scanned_chunks = 0
    conn = sqlite3.connect(meta_path)
    try:
        for source_path, parent_text in conn.execute(sql, params).fetchall():
            scanned_chunks += 1
            for item in extract_labeled_values(str(parent_text), labels=[label]):
                rows.append(
                    {
                        "record": item.record,
                        "label": item.label,
                        "value": item.value,
                        "unit": item.unit,
                        "confidence": item.confidence,
                        "evidence": item.evidence,
                        "line_no": item.line_no,
                        "source_path": str(source_path),
                    }
                )
    finally:
        conn.close()

    return {
        "summary": {
            "label": label,
            "source_like": source_like or "",
            "scanned_parent_chunks": scanned_chunks,
            "total_rows": len(rows),
            "returned_rows": min(len(rows), max_rows),
            "note": "Heuristic extraction from indexed parent chunks; verify critical rows against source files.",
        },
        "rows": rows[:max_rows],
    }


def search_drawings(
    query: str,
    top_k: int = 5,
    folder_filter: str | None = None,
    dataset: str | None = None,
) -> dict:
    """Visual (ColPali) search over indexed drawing pages (cross-modal)."""
    try:
        from embedder.colpali import is_enabled, search_visual
        from rag_server.query_router import route_query

        _, meta_path = _db_paths()
        route = route_query(
            query, explicit_dataset=dataset, explicit_folder_filter=folder_filter
        )
        scope = {"dataset": route.dataset, "folder_filter": route.folder_filter}
        if not is_enabled():
            return {"enabled": False,
                    "hint": "ColPali is off — set colpali.enabled in config.yaml",
                    "results": [],
                    "scope": scope}
        raw = search_visual(query, top_k=max(1, min(top_k, 20)))
        filtered = _filter_visual_hits(
            raw, meta_path, dataset=route.dataset, folder_filter=route.folder_filter
        )
        return {"enabled": True, "results": filtered, "scope": scope}
    except Exception as e:
        return {"error": str(e), "results": []}


def sum_table_values(
    subject: str,
    source_like: str | None = None,
    field: str | None = None,
    op: str = "sum",
    dataset: str | None = None,
    max_files: int = 20,
    max_rows: int = 50,
) -> dict:
    """Deterministically sum/count a numeric column over ALL matching table rows
    (re-parses the source xlsx/pdf/docx; never lets the LLM do arithmetic)."""
    from rag_server.table_query import sum_table_values as _impl
    return _impl(subject, source_like=source_like, field=field, op=op,
                 dataset=dataset, max_files=int(max_files), max_rows=int(max_rows))


def get_table(
    source_like: str,
    section: str | None = None,
    subject: str | None = None,
    group_by: str | None = None,
    max_rows: int = 200,
    dataset: str | None = None,
) -> dict:
    """The parsed table itself: columns, rows, sections, a breakdown by column."""
    from rag_server.table_query import get_table as _impl
    return _impl(source_like, section=section, subject=subject, group_by=group_by,
                 max_rows=int(max_rows), dataset=dataset)


def locate_quote(quote: str, source_path: str = "", file_name: str = "") -> dict:
    """Which page of the source a quote sits on.

    A citation that cannot say where it sits is hard to act on: an engineer
    writing a remark needs the page. The store has no page field and adding one
    means reindexing the whole corpus, so the page is looked up in the document
    itself, on request. Measured on 40 stored chunks: found for all 40, median
    694ms — too slow to attach to every search result, fine as its own call.

    Only documents the index holds can be opened; `file_name` is accepted so a
    caller can name the document the way search reported it.
    """
    from rag_server.locator import locate_quote as _locate
    from storage.metadata_db import _connect

    _lance, meta_path = _db_paths()
    with _connect(meta_path) as conn:
        if source_path:
            rows = conn.execute(
                "SELECT source_path FROM files WHERE source_path = ?",
                (source_path,),
            ).fetchall()
        elif file_name:
            rows = conn.execute(
                "SELECT source_path FROM files WHERE file_name = ?",
                (file_name,),
            ).fetchall()
        else:
            return {"status": "no_document_given", "pages": []}

    allowed = [r[0] for r in rows]
    if not allowed:
        return {"status": "not_indexed", "pages": [],
                "source_path": source_path or file_name}
    # A name can belong to more than one indexed path; answer for each.
    answers = [_locate(path, quote, allowed=allowed) for path in allowed[:3]]
    found = [a for a in answers if a["status"] == "found"]
    return found[0] if found else answers[0]


def graph_neighbors(doc_id: str, top_k: int = 5) -> list[dict]:
    from storage.graph import get_neighbors, get_graph_stats
    _, meta_path = _db_paths()
    try:
        neighbors = get_neighbors(meta_path, doc_id, top_k)
        if not neighbors:
            stats = get_graph_stats(meta_path)
            total_edges = stats.get('edges', 0)
            if total_edges == 0:
                msg = "Graph is empty. Reindex files to build graph."
            else:
                msg = f"No connections for this document (total edges: {total_edges})."
            return [{"info": msg}]
        return neighbors
    except Exception as e:
        return [{"error": str(e)}]


def list_indexed(folder_filter: str | None = None, limit: int = 50,
                 dataset: str | None = None) -> dict:
    from storage.metadata_db import list_files
    _, meta_path = _db_paths()
    try:
        all_files = list_files(meta_path, folder_filter=folder_filter, dataset=dataset)
        total = len(all_files)
        total_chunks = sum(f.get("chunk_count", 0) for f in all_files)
        page = [
            {k: f[k] for k in ("file_name", "format", "chunk_count", "status")}
            for f in all_files[:limit]
        ]
        return {
            "summary": {
                "total_files": total,
                "total_chunks": total_chunks,
                "showing": len(page),
                "filter": folder_filter or "all",
            },
            "files": page,
            "hint": f"Showing first {limit} of {total}." if total > limit else "",
        }
    except Exception as e:
        return {"error": str(e)}


def reindex_path(path: str, force: bool = False, use_cache: bool = True) -> dict:
    import subprocess
    import uuid
    from storage.metadata_db import create_reindex_job

    denied = {"status": "error", "message": "Path is not allowed."}
    target = Path(path)
    if not target.exists():
        return denied
    target = target.resolve()

    watched_folders = _cfg().get("watched_folders")
    if not isinstance(watched_folders, list):
        return denied
    watched_roots = []
    for folder in watched_folders:
        if not isinstance(folder, (str, os.PathLike)):
            return denied
        root = Path(folder)
        # Недоступный корень (например, отключённый сетевой диск) не должен
        # блокировать остальные: пропускаем его, а не отклоняем весь запрос.
        if not root.is_absolute() or not root.exists() or not root.is_dir():
            continue
        watched_roots.append(root.resolve())
    if not any(target.is_relative_to(root) for root in watched_roots):
        return denied

    job_id = uuid.uuid4().hex[:8]
    indexer = ROOT / "indexer.py"
    _lance_path, meta_path = _db_paths()
    log_dir = ROOT / "storage"
    log_dir.mkdir(parents=True, exist_ok=True)
    log_path = log_dir / f"reindex_{job_id}.log"
    err_path = log_dir / f"reindex_{job_id}.err.log"
    env = os.environ.copy()
    env["NO_PROXY"] = "*"
    env["no_proxy"] = "*"
    env["PYTHONIOENCODING"] = "utf-8"

    CREATE_NO_WINDOW = 0x08000000
    stdout_handle = log_path.open("w", encoding="utf-8", errors="replace")
    stderr_handle = err_path.open("w", encoding="utf-8", errors="replace")
    try:
        proc = subprocess.Popen(
            build_reindex_command(sys.executable, str(indexer), target, force=force, use_cache=use_cache),
            stdin=subprocess.DEVNULL,  # never the server's JSON-RPC channel
            stderr=stderr_handle,
            stdout=stdout_handle,
            creationflags=CREATE_NO_WINDOW,
            cwd=str(ROOT),
            env=env,
        )
    finally:
        stdout_handle.close()
        stderr_handle.close()
    create_reindex_job(meta_path, job_id, str(target), proc.pid, force, use_cache, str(log_path))
    print(f"[reindex] job={job_id} pid={proc.pid} path={target}", file=sys.stderr)

    return {
        "status": "started",
        "job_id": job_id,
        "pid": proc.pid,
        "path": str(target),
        "force": force,
        "use_cache": use_cache,
        "log_path": str(log_path),
        "err_path": str(err_path),
        "message": "Indexing started in background.",
    }


def reindex_status(job_id: str | None = None, limit: int = 20) -> dict:
    from storage.metadata_db import get_reindex_job, list_reindex_jobs, update_reindex_job

    _lance_path, meta_path = _db_paths()
    def reconcile(job: dict | None) -> dict | None:
        if not job or job.get("status") != "started":
            return job
        if _is_process_running(job.get("pid")):
            return job
        status, detail = _infer_finished_reindex_status(job)
        if status is None:
            return job
        update_reindex_job(meta_path, job["job_id"], status, error=detail)
        return get_reindex_job(meta_path, job["job_id"])

    try:
        if job_id:
            job = get_reindex_job(meta_path, job_id)
            job = reconcile(job)
            return {"job": job} if job else {"error": f"Unknown job_id: {job_id}"}
        jobs = [reconcile(job) for job in list_reindex_jobs(meta_path, limit=limit)]
        return {"jobs": [job for job in jobs if job is not None]}
    except Exception as e:
        return {"error": str(e)}


# Tools an agent that only reads does not need. Reindexing changes the store;
# graph_neighbors and search_rules overlap with search_documents and confuse
# the choice. They are listed only with mcp.tool_set: full. In the persistent
# service an admin token may still call them.
ADMIN_TOOLS = frozenset({"reindex_path", "reindex_status", "graph_neighbors", "search_rules"})
TOOL_SETS = ("reader", "full")
_TOOL_SET_WARNED = False


def configured_tool_set(cfg: dict | None = None) -> str:
    """mcp.tool_set from config.yaml: reader (default) or full."""
    global _TOOL_SET_WARNED
    if cfg is None:
        from config_loader import load_config
        cfg = load_config()
    value = str(((cfg or {}).get("mcp") or {}).get("tool_set", "reader")).strip().casefold()
    if value in TOOL_SETS:
        return value
    if not _TOOL_SET_WARNED:
        print(f"[tools] unknown mcp.tool_set {value!r}; using reader", file=sys.stderr)
        _TOOL_SET_WARNED = True
    return "reader"


def tool_listed(name: str, tool_set: str | None = None) -> bool:
    tool_set = tool_set or configured_tool_set()
    return tool_set == "full" or name not in ADMIN_TOOLS


def enabled_tool_definitions(tool_set: str | None = None) -> list[dict]:
    tool_set = tool_set or configured_tool_set()
    return [d for d in get_tool_definitions() if tool_listed(d["name"], tool_set)]


# search_documents still takes alpha, use_cache and debug: the evaluation
# scripts and the operator use them. They are left out of the schema because
# an agent that sees a knob turns it at random, and none of them changes what
# the agent gets as an answer.
def get_tool_definitions() -> list[dict]:
    return [
        {
            "name": "search_documents",
            "description": ("Find passages in the indexed documents (ГОСТ, СП, СНиП, проектная "
                            "документация, спецификации, IFC) that answer a question in words: "
                            "'какой расход воздуха', 'требования к огнезадерживающим клапанам', "
                            "'СП 60.13330 п. 7.2'. Searches by meaning and by exact words at "
                            "once and leans to exact words when the query names a norm "
                            "designation or a code; a named clause of a norm comes back first "
                            "with section 'Пункт N'. Each result: file_name, source_path, section, quote "
                            "(the passage that matched), score; detail: full adds text (the "
                            "surrounding context). "
                            "The first result carries match_quality: strong, weak or none, "
                            "with match_hint saying what to do next when it is not strong. "
                            "It may also carry evidence_status: partial with "
                            "unresolved_targets or unconfirmed_quantities: the norm, clause or "
                            "number you asked for was not confirmed in the returned text, so do "
                            "not quote it as found. Results have no page: for a citation with a "
                            "page call locate_quote with the passage. For totals over a table use "
                            "sum_table_values, for a whole table get_table, for drawings "
                            "search_drawings. An empty list means nothing matched; a result with "
                            "error_code and action means the search did not run."),
            "inputSchema": {
                "type": "object",
                "properties": {
                    "query":         {"type": "string",  "description": "The question in plain words, with any norm designation, clause or sheet code as written, e.g. 'СП 7.13130.2013 п. 6.10 скорость в воздуховоде'"},
                    "folder_filter": {"type": "string",  "description": "Optional: part of a folder path or project name to search only there, e.g. '4БА'. Inferred from the query when omitted"},
                    "top_k":         {"type": "number",  "description": "How many results (1-20, default 5)"},
                    "dataset":       {"type": "string",  "description": "Optional: one dataset, e.g. 'normative' for norms only. Inferred from the query when omitted"},
                    "rerank":        {
                        "type": ["boolean", "null"],
                        "description": "Enable LLM reranking: true=force, false=off, null/omitted=auto by config",
                    },
                    "include_visual": {"type": "boolean", "description": "Also return ColPali drawing hits as {results, visual} (optional, default false)"},
                    "detail":        {"type": "string", "enum": ["brief", "full"], "description": "brief (default): where each passage is and a quote of the matched passage. full: also the surrounding context (text) and internal fields; use it when the quote alone is not enough to answer"},
                    "use_les_db":    {"type": "boolean", "description": "Query the external Les Qdrant DB instead of the local LanceDB (optional, default false)"},
                },
                "required": ["query"],
            },
        },
        {
            "name": "search_rules",
            "description": ("Look up numeric requirements already extracted from the norms as "
                            "rows: subject, parameter, operator, value, unit, condition, "
                            "rule_text and source_path. Use for a limit or threshold: 'не более "
                            "какой скорости', 'минимальное расстояние', 'предел огнестойкости'. "
                            "query is matched as one substring of rule_text, subject or "
                            "parameter, so pass one or two words, not a sentence. It only knows rules the extractor has seen, so an empty list does "
                            "not mean the norm has no such requirement: then ask "
                            "search_documents, which reads the text itself."),
            "inputSchema": {
                "type": "object",
                "properties": {
                    "query":     {"type": "string", "description": "One or two words found as-is in the rule, e.g. 'скорость'"},
                    "subject":   {"type": "string", "description": "Optional: what the rule is about, part of a word, e.g. 'воздуховод'"},
                    "parameter": {"type": "string", "description": "Optional: the measured quantity, part of a word, e.g. 'скорость'"},
                    "limit":     {"type": "number", "description": "Max results (optional, default 10)"},
                },
                "required": ["query"],
            },
        },
        {
            "name": "list_indexed",
            "description": ("List what is indexed: file_name, format, chunk_count and status "
                            "per file, with totals in summary. Use to check that a document is "
                            "in the index before saying it holds nothing, to find the exact "
                            "file name for source_like or locate_quote, or to see what a folder "
                            "or dataset contains. A file with status other than indexed, or "
                            "chunk_count 0, cannot be found by search."),
            "inputSchema": {
                "type": "object",
                "properties": {
                    "folder_filter": {"type": "string", "description": "Optional: part of a folder path or project name, e.g. '4БА'"},
                    "limit":         {"type": "number", "description": "How many files to list (default 50); summary.total_files is the real count"},
                    "dataset":       {"type": "string", "description": "Optional: one dataset, e.g. 'normative'"},
                },
            },
        },
        {
            "name": "locate_quote",
            "description": ("Find the page numbers of a passage in its source PDF, for a "
                            "citation like 'СП 7.13130.2013, п. 6.10, с. 12'. Pass a sentence "
                            "or two of child_text from a search_documents result and that result's "
                            "file_name or source_path. status: found (pages listed), not_found "
                            "(the text was not found on any page; try a shorter piece), "
                            "not_indexed (no such document in the index), unsupported_format "
                            "(not a PDF: spreadsheets and Word files have no pages). Each call "
                            "opens the PDF (median about 0.7 s), so call it only for passages "
                            "you will cite."),
            "inputSchema": {
                "type": "object",
                "properties": {
                    "quote":       {"type": "string", "description": "Text to locate (a sentence or two is enough)"},
                    "source_path": {"type": "string", "description": "Full path as reported by search (optional if file_name given)"},
                    "file_name":   {"type": "string", "description": "File name as reported by search (optional if source_path given)"},
                },
                "required": ["quote"],
            },
        },
        {
            "name": "graph_neighbors",
            "description": ("List documents whose content is close to a given document: "
                            "doc_id, similarity and file_name. Use to find the other sheets, "
                            "volumes or norms that go with a document you already found, e.g. "
                            "the specification for a drawing. Pass doc_id from a search "
                            "result. This does not search by words; for that use "
                            "search_documents."),
            "inputSchema": {
                "type": "object",
                "properties": {
                    "doc_id": {"type": "string", "description": "doc_id of a search result"},
                    "top_k":  {"type": "number",  "description": "How many related documents (default 5)"},
                },
                "required": ["doc_id"],
            },
        },
        {
            "name": "extract_structured_values",
            "description": ("Read every value given for one parameter label across indexed "
                            "technical sheets and vertical tables (label in one cell, value "
                            "next to it): 'Потеря давления', 'Параметр настройки', 'Расход "
                            "воздуха'. Returns one row per occurrence: record, label, value, unit, "
                            "confidence, evidence (the line it came from) and source_path, so "
                            "values from different equipment stay separate. Use when the label is known "
                            "and you need all its values; for a total over a table column use "
                            "sum_table_values."),
            "inputSchema": {
                "type": "object",
                "properties": {
                    "label": {"type": "string", "description": "Parameter label to extract, e.g. Параметр настройки or Потеря давления"},
                    "source_like": {"type": "string", "description": "Optional source_path substring filter"},
                    "limit": {"type": "number", "description": "Max parent chunks to scan (optional, default 500)"},
                    "max_rows": {"type": "number", "description": "Max extracted rows to return (optional, default 50)"},
                },
                "required": ["label"],
            },
        },
        {
            "name": "search_drawings",
            "description": ("Find drawing pages (чертежи, схемы, планы) by what is drawn on "
                            "them, from page images rather than extracted text: 'схема "
                            "приточной установки', 'план вентиляции 3 этажа'. Use when the "
                            "answer is in a drawing that search_documents cannot read. Returns "
                            "enabled, results (page hits with their source) and scope. With "
                            "enabled: false the visual index is turned off on this server and "
                            "hint says how; fall back to search_documents."),
            "inputSchema": {
                "type": "object",
                "properties": {
                    "query": {"type": "string", "description": "What to find on the drawings"},
                    "top_k": {"type": "number", "description": "Number of pages (optional, default 5)"},
                    "folder_filter": {"type": "string", "description": "Optional source_path substring filter; auto-routed when omitted"},
                    "dataset": {"type": "string", "description": "Optional dataset filter; auto-routed when omitted"},
                },
                "required": ["query"],
            },
        },
        {
            "name": "sum_table_values",
            "description": ("Deterministically SUM or COUNT a numeric column over ALL rows of a "
                            "table (smeta/spec/ВОР). Re-parses the source xlsx/pdf/docx and computes "
                            "in Python — verified totals, no LLM arithmetic. Use for 'сколько/итого/"
                            "сумма/объём/площадь/количество'. To see the table first, or count "
                            "rows per type, use get_table."),
            "inputSchema": {
                "type": "object",
                "properties": {
                    "subject": {"type": "string", "description": "What to count, e.g. 'кабель 3х1,5' or 'площадь венткамер'"},
                    "source_like": {"type": "string", "description": "Optional source_path substring to target one file"},
                    "field": {"type": "string", "description": "Optional column: qty|amount|amount_mat|amount_work|price (auto if omitted)"},
                    "op": {"type": "string", "description": "sum (default) | count"},
                    "dataset": {"type": "string", "description": "Optional dataset filter"},
                },
                "required": ["subject"],
            },
        },
        {
            "name": "get_table",
            "description": ("Return a parsed table as it is: column names, all rows, the sections "
                            "found, and — with group_by — how many rows carry each value of a "
                            "column, counted in Python. Use when the subject is not known yet: "
                            "'что на листе', 'из чего состоит раздел', 'разбей по типу'. For a "
                            "total of a known subject use sum_table_values."),
            "inputSchema": {
                "type": "object",
                "properties": {
                    "source_like": {"type": "string", "description": "Part of the file name, e.g. 'ОВ3-С-00-10.02'"},
                    "section": {"type": "string", "description": "Optional: keep only rows under a section whose title contains this"},
                    "subject": {"type": "string", "description": "Optional: keep only rows matching these words"},
                    "group_by": {"type": "string", "description": "Optional: part of a column header, e.g. 'тип' or 'марка' — returns a count per distinct value"},
                    "max_rows": {"type": "number", "description": "How many rows to return (default 200); total_rows always reports the real count"},
                    "dataset": {"type": "string", "description": "Optional dataset filter"},
                },
                "required": ["source_like"],
            },
        },
        {
            "name": "reindex_path",
            "description": "Reindex a file or directory in background.",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "Absolute path to file/directory"},
                    "force": {"type": "boolean", "description": "Ignore SHA skip (optional)"},
                    "use_cache": {"type": "boolean", "description": "Reuse cached chunk vectors (optional, default true)"},
                },
                "required": ["path"],
            },
        },
        {
            "name": "reindex_status",
            "description": "Get recent reindex jobs or one job by id.",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "job_id": {"type": "string", "description": "Job id (optional)"},
                    "limit": {"type": "number", "description": "Number of recent jobs (optional, default 20)"},
                },
            },
        },
    ]
