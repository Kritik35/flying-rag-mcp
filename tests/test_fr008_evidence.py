"""Regression fixtures for normative citations, ranked lists, and table arithmetic."""
from contextlib import closing
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from rag_server import table_query
from rag_server.norm_resolver import NormRegistry, parse_all_norm_queries
from rag_server.query_planner import fuse_ranked_results


class EditionAndClauseTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "meta.db"
        with closing(sqlite3.connect(self.path)) as conn:
            conn.executescript("""
                CREATE TABLE files(file_name, source_path, dataset, is_deprecated);
                CREATE TABLE runtime_state(key,value);
                CREATE TABLE parent_chunks(parent_id,source_path,parent_text);
                INSERT INTO files VALUES ('СП 44.555.docx','example','normative',0);
                INSERT INTO parent_chunks VALUES ('toc','example',
                'Вводный текст.
4.1 Общие положения  .........  12');
            """)
        self.registry = NormRegistry(self.path)

    def test_unknown_edition_does_not_verify_requested_year(self):
        match = self.registry.resolve_all("СП 44.555.2022").resolutions[0]
        self.assertEqual(match.status, "edition_unverified")
        self.assertIsNone(match.target_source_path)

    def test_distinct_editions_survive_parsing(self):
        refs = parse_all_norm_queries("Сравните СП 44.555.2021 и СП 44.555.2022")
        self.assertEqual([r.year for r in refs], ["2021", "2022"])

    def test_distinct_clauses_are_not_copied_from_first_standard(self):
        refs = parse_all_norm_queries("СП 44.555 пункт 4.1 и СП 55.666 пункт 9.2")
        self.assertEqual([r.clause for r in refs], ["4.1", "9.2"])

    def test_toc_after_newline_cannot_be_cited_as_text_of_clause(self):
        hits = self.registry.extract_clause_from_doc("example", "4.1")
        self.assertEqual(len(hits), 1)
        self.assertFalse(hits[0].is_header)
        self.assertEqual(hits[0].context_status, "toc_entry")

    def test_latin_homoglyph_in_standard_prefix(self):
        refs = parse_all_norm_queries("CП 44.555 пункт 4.1")
        self.assertEqual([(r.prefix, r.number) for r in refs], [("СП", "44.555")])


class FusionTests(unittest.TestCase):
    def test_repeating_a_parent_in_one_list_does_not_add_votes(self):
        a = {"parent_id": "a", "score": 0.8}
        b = {"parent_id": "b", "score": 0.8}
        results = fuse_ranked_results([[a,b,b,b]], 5)
        self.assertEqual([r["parent_id"] for r in results], ["a","b"])


class TableTests(unittest.TestCase):
    def result(self, rows, field="qty", op="sum"):
        with patch.object(table_query, "_resolve_files", return_value=(["a.xlsx"], [])), patch.object(table_query, "_rows_for_file", return_value=[{"name":"Кабель",**r} for r in rows]):
            return table_query.sum_table_values("кабель", field=field, op=op)

    def test_mixed_physical_units_do_not_produce_a_total(self):
        r = self.result([{"qty":2,"unit":"м"},{"qty":3,"unit":"шт."}])
        self.assertIsNone(r.get("total"))
        self.assertNotEqual(r.get("status"), "VERIFIED")

    def test_missing_value_precludes_verified_total(self):
        r = self.result([{"qty":2,"unit":"м"},{"qty":"—","unit":"м"}])
        self.assertEqual(r.get("total"), 2)
        self.assertEqual(r.get("status"), "PARTIAL")

    def test_signed_values_with_zero_net_are_numeric(self):
        r = self.result([{"amount":80,"qty":2},{"amount":-80,"qty":3}],"amount")
        self.assertEqual(r.get("total"), 0)
        self.assertEqual(r.get("field"), "amount")

    def test_invalid_numeric_cells_are_not_measurements(self):
        for value in [True, False, float("inf"), float("-inf"), float("nan")]:
            with self.subTest(value=value):
                self.assertIsNone(table_query._as_num(value))

