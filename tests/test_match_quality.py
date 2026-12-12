"""The agent learns how good the whole answer is (plan item 21).

The search already grades itself (CRAG verdict), but the grade reached the
client only with debug=true. Five weak passages looked exactly like five
strong ones.
"""
from __future__ import annotations

import tempfile
import unittest
from contextlib import ExitStack
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from rag_server.tools import match_quality


def _search(verdict_label: str, results: list[dict], debug: bool = False):
    import rag_server.tools as tools
    from rag_server.query_planner import QueryPlan

    class FakeProvider:
        def get_dimension(self):
            return 2

        def get_model_name(self):
            return "fake-model"

    class FakeCache:
        def __init__(self, db_path, corpus_generation=""):
            pass

        def lookup_exact(self, query, scope_key):
            return None

        def store(self, query, embedding, results, scope_key):
            return None

    route = SimpleNamespace(
        route="default", dataset=None, folder_filter=None, inferred_dataset=None,
        inferred_folder_filter=None, reason="test", confidence=0.0, matched_terms=[],
        ambiguous=False, structured=False, structured_label=None,
    )
    decision = SimpleNamespace(apply=False, reason="not_needed")
    verdict = SimpleNamespace(needs_correction=False, label=verdict_label,
                              confidence=0.5, reason="test")
    with tempfile.TemporaryDirectory() as tmp, ExitStack() as stack:
        from storage.metadata_db import init_db
        from storage.index_manifest import build_manifest, write_manifest
        init_db(Path(tmp) / "metadata.db")
        write_manifest(Path(tmp) / "lancedb",
                       build_manifest(model="fake-model", dimension=2, chunker="fixture"))
        for target in [
            patch.object(tools, "_db_paths", return_value=(Path(tmp) / "lancedb", Path(tmp) / "metadata.db")),
            patch.object(tools, "_cfg", return_value={"retrieval": {"auto_rerank": False}}),
            patch("embedder.client._DEFAULT_PROVIDER", FakeProvider()),
            patch("embedder.client.get_embeddings", side_effect=lambda t, is_query=False: [[1.0, 0.0] for _ in t]),
            patch("storage.semantic_cache.SemanticCache", FakeCache),
            patch("rag_server.query_router.route_query", return_value=route),
            patch("rag_server.query_planner.plan_query", return_value=QueryPlan("default", "test", ["q"], False)),
            patch("storage.vector_store.search", return_value=results),
            patch("rag_server.retrieval_quality.apply_retrieval_quality", side_effect=lambda _q, r, **_kw: r),
            patch("rag_server.rerank_policy.decide_rerank", return_value=decision),
            patch("storage.source_focus.concentrate_sources", side_effect=lambda r, **_kw: r),
            patch("rag_server.crag.grade_retrieval", return_value=verdict),
        ]:
            stack.enter_context(target)
        return tools.search_documents("расход воздуха", top_k=2, use_cache=False, debug=debug)


ROWS = [
    {"chunk_id": "c1", "doc_id": "d1", "text": "Расход воздуха 1200 м3/ч", "source_path": "a.pdf", "score": 0.4},
    {"chunk_id": "c2", "doc_id": "d2", "text": "Прочее", "source_path": "b.pdf", "score": 0.3},
]


class MatchQualityTests(unittest.TestCase):
    def test_a_strong_answer_says_so_and_nothing_more(self):
        out = _search("correct", [dict(r) for r in ROWS])
        self.assertEqual(out[0]["match_quality"], "strong")
        self.assertNotIn("match_hint", out[0])
        self.assertNotIn("match_quality", out[1])

    def test_a_weak_answer_says_what_to_do_next(self):
        out = _search("ambiguous", [dict(r) for r in ROWS])
        self.assertEqual(out[0]["match_quality"], "weak")
        self.assertIn("norm designation", out[0]["match_hint"])

    def test_no_real_match_says_none(self):
        out = _search("incorrect", [dict(r) for r in ROWS])
        self.assertEqual(out[0]["match_quality"], "none")
        self.assertIn("list_indexed", out[0]["match_hint"])

    def test_the_debug_trace_carries_the_same_grade(self):
        out = _search("ambiguous", [dict(r) for r in ROWS], debug=True)
        self.assertEqual(out["debug"]["match_quality"], "weak")

    def test_an_unconfirmed_request_is_weak_and_points_at_evidence_status(self):
        quality = match_quality(SimpleNamespace(label="uncertain"), [ROWS[0]])
        self.assertEqual(quality["match_quality"], "weak")
        self.assertIn("evidence_status", quality["match_hint"])

    def test_a_notice_without_any_passage_is_none(self):
        notice = [{"evidence_status": "partial", "unresolved_targets": ["СП 60 · 7.2"], "status": "partial"}]
        self.assertEqual(match_quality(SimpleNamespace(label="uncertain"), notice)["match_quality"], "none")

    def test_no_results_adds_nothing(self):
        self.assertEqual(match_quality(SimpleNamespace(label="incorrect"), []), {})

    def test_search_describes_the_field(self):
        from rag_server.tools import get_tool_definitions
        search = next(t for t in get_tool_definitions() if t["name"] == "search_documents")
        self.assertIn("match_quality", search["description"])


if __name__ == "__main__":
    unittest.main()
