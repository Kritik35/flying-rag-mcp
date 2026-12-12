"""Exercise public search cache reads with a disposable metadata database."""
import sqlite3
import tempfile
import unittest
from contextlib import ExitStack, closing
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from rag_server import tools
from storage.semantic_cache import CacheHit

class CachedSearchTests(unittest.TestCase):
    def setUp(self):
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        root = Path(self.stack.enter_context(tempfile.TemporaryDirectory()))
        meta = root / "metadata.db"
        with closing(sqlite3.connect(meta)) as con:
            con.executescript("create table files(file_name,source_path,dataset,is_deprecated);")
        self.stack.enter_context(patch.object(tools, "_db_paths", return_value=(root, meta)))
        self.stack.enter_context(patch("storage.metadata_db.get_corpus_generation", return_value="one"))
        self.stack.enter_context(patch("storage.index_manifest.load_manifest", return_value={}))
        self.stack.enter_context(patch("storage.index_manifest.verify_manifest", return_value=("valid",None,None)))
        self.stack.enter_context(patch("embedder.client.get_embeddings", side_effect=lambda texts, **kw: [[1.,0.] for _ in texts]))
        self.stack.enter_context(patch("embedder.colpali.is_enabled", return_value=False))
        self.stack.enter_context(patch("storage.vector_store.search", return_value=[]))
        self.cache = self.stack.enter_context(patch("storage.semantic_cache.SemanticCache")).return_value
        self.cache.lookup_exact.return_value = None
        self.cache.lookup.return_value = CacheHit([{"text":"cached answer for opposite condition"}],1.,0.)

    def test_old_payload_with_only_filename_match_is_marked_partial(self):
        self.cache.lookup_exact.return_value = CacheHit(
            [{"file_name": "AH-111.pdf", "text": "AH-1110"}], 1., 0.)
        answer = tools.search_documents("AH-111", dataset="project", use_cache=True)
        self.assertEqual(answer[0]["unconfirmed_identifiers"], ["AH-111"])

    def test_partial_survives_new_write_and_warm_lookup(self):
        from storage import vector_store
        vector_store.search.return_value = [
            {"text":"AH-1110", "doc_id":"fixture", "chunk_id":"x",
             "file_name":"fixture.xlsx", "score":.99}]
        first = tools.search_documents("AH-111", dataset="project", use_cache=True)
        self.cache.store.assert_called_once()
        saved = self.cache.store.call_args.args[2]
        self.cache.lookup_exact.return_value = CacheHit(saved, 1., 0.)
        warm = tools.search_documents("AH-111", dataset="project", use_cache=True)
        self.assertEqual(first, warm)
        self.assertEqual(warm[0]["unconfirmed_identifiers"], ["AH-111"])

    def test_vector_collision_does_not_answer_a_different_requirement(self):
        result = tools.search_documents("Когда не допускается подпор воздуха?", use_cache=True)
        self.assertFalse(any(r.get("text") == "cached answer for opposite condition" for r in result))
        self.cache.lookup.assert_not_called()

    def test_visual_request_keeps_envelope_when_text_was_cached(self):
        self.cache.lookup_exact.return_value = CacheHit([{"text":"stored text"}],1.,0.)
        result = tools.search_documents("Вентиляция", include_visual=True)
        self.assertIsInstance(result,dict)
        self.assertIn("visual",result)

    def test_debug_cache_does_not_invent_a_correct_grade(self):
        self.cache.lookup_exact.return_value = CacheHit([{"text":"stored text"}],1.,0.)
        result = tools.search_documents("Вентиляция", debug=True)
        self.assertNotEqual(result["debug"]["crag"]["reason"],"cache_hit")

    def test_plain_exact_cache_still_short_circuits(self):
        self.cache.lookup_exact.return_value = CacheHit([{"text":"same"}],1.,0.)
        self.assertEqual(tools.search_documents("Вентиляция", detail="full"),[{"text":"same"}])
        self.assertEqual(tools.search_documents("Вентиляция"),[{"quote":"same"}])

