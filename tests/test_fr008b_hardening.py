"""Regression checks for quantities, MCP argument routing and multi-source evidence."""
from contextlib import ExitStack, closing
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from rag_server import server, table_query, tools


class QuantityTests(unittest.TestCase):
    def total(self, rows, field="qty"):
        with patch.object(table_query, "_resolve_files", return_value=(["schedule.xlsx"], [])), patch.object(
            table_query, "_rows_for_file", return_value=[{"name": "Кабель", **row} for row in rows]
        ):
            return table_query.sum_table_values("кабель", field=field, op="sum")

    def test_all_zero(self):
        for field in ("amount", "qty"):
            with self.subTest(field=field):
                r = self.total([{field: 0, "unit": "м"}, {field: "0", "unit": "м"}], field)
                self.assertEqual((r.get("total"), r.get("status")), (0, "VERIFIED"))

    def test_zero_with_missing_and_invalid(self):
        r = self.total([{"qty": n, "unit": "м"} for n in [0, None, "?", False]])
        self.assertEqual((r.get("total"), r.get("status")), (0, "PARTIAL"))
        self.assertEqual(r["coverage"]["missing_numeric_cells"], 3)

    def test_no_units(self):
        r = self.total([{"qty": 0}, {"qty": 2, "unit": " "}])
        self.assertNotIn("total", r)
        self.assertEqual(r.get("reason"), "incompatible_or_missing_units")


class ProtocolAlphaTests(unittest.TestCase):
    def test_absence_and_explicit_values(self):
        with patch.object(server, "search_documents", return_value=[]) as search:
            for query in ["TEH-02-02-01", "СП 7.13130", "Как подобрать вентиляцию помещения?"]:
                for value in [None, 0., .25, .7, 1.]:
                    args = {"query": query}
                    if value is not None:
                        args["alpha"] = value
                    server._dispatch("search_documents", args)
                    self.assertEqual(search.call_args.kwargs["alpha"], value)


class MultiSourceTests(unittest.TestCase):
    def setUp(self):
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        root = Path(self.stack.enter_context(tempfile.TemporaryDirectory()))
        meta = root / "meta.db"
        with closing(sqlite3.connect(meta)) as db:
            db.executescript("""
                CREATE TABLE files(file_name, source_path, dataset, is_deprecated);
                CREATE TABLE runtime_state(key, value);
                CREATE TABLE parent_chunks(parent_id, source_path, parent_text);
            """)
            for idx, norm in enumerate(["СП 44.555", "СП 55.666"]):
                src = str(root / (norm + ".pdf"))
                db.execute("INSERT INTO files VALUES (?,?,?,0)", (norm+".pdf",src,"normative"))
                db.execute("INSERT INTO parent_chunks VALUES (?,?,?)",
                           (str(idx),src,"4.1 Проверочная строка источника "+norm+"."))
            db.commit()
        self.stack.enter_context(patch.object(tools,"_db_paths",return_value=(root,meta)))
        for fn, result in [("storage.metadata_db.get_corpus_generation","1"),
                           ("storage.index_manifest.load_manifest",{}),
                           ("storage.index_manifest.verify_manifest",("ok",None,None)),
                           ("embedder.client.get_embeddings",[[1.,0.]]),
                           ("embedder.client._DEFAULT_PROVIDER.get_dimension",2),
                           ("embedder.colpali.is_enabled",False),
                           ("storage.vector_store.search",[])]:
            self.stack.enter_context(patch(fn,return_value=result))

    def search(self, q, **kwargs):
        return tools.search_documents(q, use_cache=False, **kwargs)

    def test_two_verified_passages_from_different_standards(self):
        r = self.search("СП 44.555 пункт 4.1 и СП 55.666 пункт 4.1", debug=True)
        clauses = [h for h in r["results"] if h.get("context_source")=="parent_clause_verified"]
        self.assertEqual([h["parent_id"] for h in clauses], ["0","1"])
        self.assertEqual(len({h["chunk_id"] for h in clauses}), 2)

    def test_partial_result_is_visible_without_debug(self):
        hits = self.search("СП 77.888 пункт 4.1 и СП 55.666 пункт 4.1", detail="full")
        self.assertTrue(hits)
        self.assertEqual(hits[0]["parent_id"],"1")
        self.assertEqual(hits[0].get("evidence_status"),"partial")
        self.assertTrue(any("77.888" in str(ref) for ref in hits[0]["unresolved_targets"]))

    def test_missing_second_clause_does_not_certify_whole_request(self):
        r=self.search("СП 44.555 пункт 4.1 и СП 55.666 пункт 9.2",debug=True)
        self.assertEqual(r["debug"]["status"],"partial")
        self.assertNotEqual(r["debug"]["crag"]["verdict"],"correct")

    def test_top_k_truncation_is_reported(self):
        r=self.search("СП 44.555 пункт 4.1 и СП 55.666 пункт 4.1",top_k=1,debug=True)
        self.assertEqual(len(r["results"]),1)
        self.assertEqual(r["debug"]["status"],"partial")


    def test_clause_before_each_designation(self):
        from rag_server.norm_resolver import parse_all_norm_queries
        for q in ["пункт 4.1 СП 44.555 и пункт 9.2 СП 55.666",
                  "СП 44.555 пункт 4.1 и пункт 9.2 СП 55.666"]:
            with self.subTest(q=q):
                self.assertEqual([r.clause for r in parse_all_norm_queries(q)], ["4.1","9.2"])
