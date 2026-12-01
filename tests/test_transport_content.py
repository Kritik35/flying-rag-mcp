import json
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from rag_server.server import _safe_result
from storage.semantic_cache import SemanticCache


class TransportContentTests(unittest.TestCase):
    def test_passages_preserve_math_units_and_designations(self):
        for text in (
            "L = m / ρ · 3600 = 4.2 / 0.75 м³/ч",
            "Re = V / ν = 6 / (1.2 · 10⁻⁵)",
            "Узел 1.1/1.2; узел 2.1/2.2",
            "Марка/размер: X 20-30/31.4D",
            "ВН/ВН G1/2/M20x1.5",
            "СанПиН 2.2.1/2.1.1.1076 и СП 7.13130",
        ):
            with self.subTest(text=text):
                row = {"text": text, "child_text": text, "rule_text": text}
                self.assertEqual(_safe_result({"status": "partial", "results": [row]})["results"], [row])

    def test_mixed_passage_protects_files_and_credentials(self):
        token = "synthetic-credential"
        for path in (r"X:\Work Files\fixture.log", "/srv/work files/fixture.log",
                     r"\\fixture-host\work files\fixture.log"):
            text = f"Q = 4 / ρ = 2 / 1.2, see {path}, Authorization: Bearer {token}"
            row = _safe_result({"text": text, "debug": {"access_token": token}})
            self.assertEqual(row["text"], "Q = 4 / ρ = 2 / 1.2, see [redacted-path], Authorization: Bearer [redacted-secret]")
            self.assertNotIn(token, json.dumps(row))

    def test_cache_round_trip_preserves_warning_and_content_protection(self):
        with TemporaryDirectory() as tmp:
            cache = SemanticCache(str(Path(tmp) / "fixture.db"))
            warning = {"evidence_status": "partial", "unconfirmed_quantities": ["12 кВт"]}
            cache.store("fixture", [1.0], [
                {"text": "Расход 8 / ρ = 5 / 1.6 м³/с (/work/fixture.log)"}, warning,
            ])
            cached = cache.lookup("fixture", [1.0])
            self.assertIsNotNone(cached)
            self.assertEqual(_safe_result(cached.results), [
                {"text": "Расход 8 / ρ = 5 / 1.6 м³/с ([redacted-path])"}, warning,
            ])

    def test_non_provenance_fields_and_private_directories(self):
        for path in (r"X:\Work Files\private cache", "/srv/private-cache", r"\\fixture-host\cache"):
            with self.subTest(path=path):
                row = _safe_result({"source_path": "visible.pdf", "cache_path": path,
                                    "note": f"cache ({path})"})
                self.assertEqual(row["source_path"], "visible.pdf")
                self.assertEqual(row["cache_path"], "[redacted-path]")
                self.assertEqual(row["note"], "cache ([redacted-path])")

    def test_urls_preserve_public_references_and_hide_credentials(self):
        url = "https://example.test/refs/files/part-1.2.pdf"
        private = "syntheticcredential"
        row = _safe_result({0: "table group", "url": url, "href": f"{url}?token={private}&page=2",
                            "source_path": f"https://u:{private}@example.test/ref"})
        self.assertEqual(row[0], "table group")
        self.assertEqual(row["url"], url)
        self.assertNotIn(private, str(row))
        self.assertIn("page=2", row["href"])

    def test_designations_protect_source_directories(self):
        doc = "СП 7.13130.2020. Требования.pdf"
        data = _safe_result({"designations": ["СанПиН 2.2.1/2.1.1.1076", "X:\\Private\\Norms\\" + doc]})
        self.assertEqual(data["designations"], ["СанПиН 2.2.1/2.1.1.1076", doc])
