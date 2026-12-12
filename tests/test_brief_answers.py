"""Plan item 22: brief answers by default, full answers on request."""
import asyncio
import json
import os
import unittest
from unittest.mock import patch

from rag_server import tools

NORM = (
    "7.2 Системы противодымной вентиляции следует предусматривать для удаления "
    "продуктов горения при пожаре из коридоров и холлов жилых, общественных и "
    "многофункциональных зданий высотой более 28 м, а также из помещений с "
    "постоянным пребыванием людей. Расход удаляемого воздуха определяют расчетом "
    "с учетом площади очага пожара, геометрических характеристик помещения и "
    "температуры газов. "
)


def full_result(i: int) -> dict:
    return {
        "chunk_id": f"chunk-{i}-0001",
        "parent_id": f"parent-{i}",
        "doc_id": f"8f2c1a9e4b7d{i}",
        "file_name": "СП 7.13130.2013 Отопление, вентиляция и кондиционирование. "
                     "Требования пожарной безопасности.pdf",
        "source_path": "D:/Проекты/Нормы/СП/СП 7.13130.2013 Отопление, вентиляция "
                       "и кондиционирование.pdf",
        "section": "Пункт 7.2",
        "text": NORM * 12,
        "child_text": NORM * 3,
        "context_source": "parent",
        "context_chars": len(NORM * 12),
        "quality": {"ocr": False},
        "score": 0.873145,
    }


class BriefShapeTests(unittest.TestCase):
    def test_brief_keeps_the_citation_and_a_quote(self):
        out = tools.shape_results([full_result(1)])[0]
        self.assertEqual(out["file_name"], full_result(1)["file_name"])
        self.assertEqual(out["source_path"], full_result(1)["source_path"])
        self.assertEqual(out["section"], "Пункт 7.2")
        self.assertEqual(out["doc_id"], "8f2c1a9e4b7d1")
        self.assertEqual(out["score"], 0.873)
        self.assertTrue(out["quote"].startswith("7.2 Системы противодымной"))
        self.assertLessEqual(len(out["quote"]), tools.BRIEF_QUOTE_CHARS + 1)
        self.assertTrue(out["quote"].endswith("…"))
        for key in ("text", "child_text", "context_source", "context_chars",
                    "quality", "parent_id", "chunk_id"):
            self.assertNotIn(key, out)

    def test_the_quote_is_the_matched_passage_not_the_parent_context(self):
        item = dict(full_result(1), child_text="короткий пункт", text="другой длинный текст")
        self.assertEqual(tools.shape_results([item])[0]["quote"], "короткий пункт")

    def test_without_a_child_passage_the_quote_comes_from_text(self):
        item = dict(full_result(1), child_text="", text="текст родителя")
        self.assertEqual(tools.shape_results([item])[0]["quote"], "текст родителя")

    def test_annotations_survive(self):
        item = dict(full_result(1), match_quality="weak", match_hint="hint",
                    evidence_status="partial", unresolved_targets=["СП 1.1"],
                    clause_status="verified")
        out = tools.shape_results([item])[0]
        for key in ("match_quality", "match_hint", "evidence_status",
                    "unresolved_targets", "clause_status"):
            self.assertEqual(out[key], item[key])

    def test_full_returns_the_result_unchanged(self):
        items = [full_result(1)]
        self.assertIs(tools.shape_results(items, "full"), items)
        self.assertIs(tools.shape_results(items, "FULL"), items)

    def test_error_and_non_list_answers_are_untouched(self):
        blocked = [{"error": "x", "error_code": "norm_not_found", "status": "blocked"}]
        self.assertEqual(tools.shape_results(blocked), blocked)
        debug = {"debug": {}, "results": []}
        self.assertIs(tools.shape_results(debug), debug)

    def test_five_brief_results_fit_the_stage_one_budget(self):
        try:
            import tiktoken
            enc = tiktoken.get_encoding("cl100k_base")
        except Exception as exc:  # no vocabulary on this machine
            self.skipTest(f"tiktoken vocabulary unavailable: {exc}")
        results = [full_result(i) for i in range(5)]
        results[0].update(match_quality="strong")
        brief = json.dumps(tools.shape_results(results), ensure_ascii=False, separators=(",", ":"))
        full = json.dumps(results, ensure_ascii=False, indent=2)
        self.assertLessEqual(len(enc.encode(brief)), 1500)
        self.assertGreater(len(enc.encode(full)), 3 * len(enc.encode(brief)))


class SchemaAndDispatchTests(unittest.TestCase):
    def test_schema_offers_brief_and_full(self):
        schema = next(d for d in tools.get_tool_definitions()
                      if d["name"] == "search_documents")["inputSchema"]
        self.assertEqual(schema["properties"]["detail"]["enum"], ["brief", "full"])
        self.assertNotIn("detail", schema.get("required", []))

    def test_dispatch_passes_detail_and_defaults_to_brief(self):
        from rag_server import server
        with patch.object(server, "search_documents", return_value=[]) as search:
            server._dispatch("search_documents", {"query": "вентиляция"})
            self.assertEqual(search.call_args.kwargs["detail"], "brief")
            server._dispatch("search_documents", {"query": "вентиляция", "detail": "full"})
            self.assertEqual(search.call_args.kwargs["detail"], "full")

    def test_v1_and_v2_answers_are_compact_json(self):
        from rag_server import server
        result = [{"file_name": "a.pdf", "quote": "текст"}]

        async def fake_execute(name, arguments):
            return result

        with patch.object(server, "_execute_call_tool", side_effect=fake_execute):
            text = asyncio.run(server.handle_call_tool("search_documents", {"query": "q"}))[0].text
        self.assertEqual(text, json.dumps(result, ensure_ascii=False, separators=(",", ":")))
        self.assertNotIn("\n", text)


if __name__ == "__main__":
    unittest.main()
