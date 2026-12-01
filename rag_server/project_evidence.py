"""Preserve requested project designations in the passages delivered to clients."""
from __future__ import annotations

import re
from functools import lru_cache

from rag_server.named_norms import without_norm_designations
from rag_server.query_shape import exact_hits, exact_tokens


def _normalize(text):
    return text.replace("‑", "-").replace("‐", "-")


def project_request(query, dataset):
    # A norm number and its clause belong to the norm resolver. Mixed requests
    # can still name an independent equipment code.
    residual = without_norm_designations(_normalize(query))
    residual = re.sub(r"[?!:]", " ", residual)
    residual = re.sub(r"\b(?:пункт(?:а|е)?|п\.)\s*\d+(?:\.\d+)*", " ", residual, flags=re.I)
    ids = list(dict.fromkeys(exact_tokens(residual)))
    if not ids:
        return [], False
    for code in ids:
        residual = re.sub(re.escape(code), " ", residual, flags=re.I)
    navigation = {"и", "или", "найди", "найти", "покажи", "для", "по", "в", "где",
                  "шифр", "марка", "система", "системы", "обозначение", "чертеж", "чертёж"}
    words = set(re.findall(r"[^\W\d_]+", residual.casefold()))
    return ids, bool(words - navigation)


def _matches(ids, row):
    text = _normalize(str(row.get("text") or ""))
    return {code for code in ids if exact_hits([code], text)}


def _covered(ids, rows):
    return set().union(*(_matches(ids, row) for row in rows)) if ids else set()


def select_evidence(ids, pool, ranked, top_k):
    if not ids:
        return ranked
    # Greedy set coverage, retaining evidence order for ties. One passage can
    # corroborate multiple designations. Restore pool order after selection.
    choices = [(i, _matches(ids, row)) for i, row in enumerate(pool)]
    missing = set(ids)
    selected = set()
    while missing and len(selected) < top_k and choices:
        index, matched = max(choices, key=lambda pair: len(pair[1] & missing))
        if not (matched & missing):
            break
        selected.add(index)
        missing -= matched
    available = frozenset().union(*(matches for _, matches in choices))
    if missing & available:
        # A largest-first choice is sometimes suboptimal. In an ambiguous
        # pool explore alternatives for the rarest remaining designation.
        # Bound work for untrusted long queries; the final guard reports gaps.
        steps = 0

        @lru_cache(maxsize=512)
        def cover(rest, slots):
            nonlocal steps
            if not rest:
                return ()
            steps += 1
            if not slots or steps > 2048:
                return None
            rarest = min(sorted(rest), key=lambda code: sum(code in m for _, m in choices))
            for i, matches in choices:
                if rarest in matches:
                    others = cover(rest - matches, slots - 1)
                    if others is not None:
                        return (i, *others)
            return None

        alternate = cover(available, top_k)
        if alternate is not None:
            selected = set(alternate)
    witnesses = [pool[i] for i in sorted(selected)]
    seen = {row.get("chunk_id") or id(row) for row in witnesses}
    return (witnesses + [row for row in ranked if (row.get("chunk_id") or id(row)) not in seen])[:top_k]


def prefer_retry(ids, initial, retry, better_score):
    before = _covered(ids, initial)
    after = _covered(ids, retry)
    if before - after:
        return False
    return bool(after - before) or better_score


def notice(ids, results, properties_requested):
    if not ids:
        return {}
    covered = _covered(ids, results)
    missing = [code for code in ids if code not in covered]
    if missing:
        return {"evidence_status": "partial", "evidence_reason": "project_identifier_not_in_returned_text",
                "unconfirmed_identifiers": missing}
    if properties_requested:
        # Retrieval proves identity. A field/value link needs independent
        # validation even if a number occurs elsewhere in the same table.
        return {"evidence_status": "partial", "evidence_reason": "project_properties_not_verified"}
    return {}


def annotate(rows, detail):
    if not detail:
        return rows
    if not rows:
        return [dict(detail, status="partial")]
    return [dict(rows[0], **detail), *rows[1:]]
