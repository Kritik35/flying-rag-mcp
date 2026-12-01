import unittest

from rag_server.query_planner import plan_query
from rag_server.retrieval_quality import apply_retrieval_quality


def row(key, text, score, child=None):
    return {"chunk_id": key, "file_name": key + ".pdf", "text": text,
            "child_text": child or text, "score": score}


class NormativeQueryConstraintsTest(unittest.TestCase):
    def test_expansions_preserve_subject_and_exemption(self):
        plan = plan_query("Когда можно не делать контроль расхода воды?",
                          dataset="normative", route="normative_hvac")
        self.assertIn("Когда можно не делать контроль расхода воды?", plan.queries)
        for subquery in plan.queries:
            self.assertIn("расхода воды", subquery)
            self.assertRegex(subquery, r"можно не|допускается не|не распространяют")

    def test_exemption_and_subject_must_belong_to_same_rule(self):
        query = "Когда можно не делать контроль расхода воды?"
        rows = [
            row("requirement", "Контроль расхода воды должен выполняться постоянно.", .99),
            row("other", "Контроль расхода воды требуется.\n4.2 Проверку насоса допускается не проводить.", .98),
            row("forbidden", "Контроль расхода воды не допускается не проводить.", .97),
            row("list", "4.1 Требования предыдущего пункта не распространяются:\n"
                        "а) на участки с отдельным прибором контроля расхода воды.", .59),
        ]
        ranked = apply_retrieval_quality(query, rows, dataset="normative")
        self.assertEqual(ranked[0]["chunk_id"], "list")

    def test_positive_question_does_not_promote_exceptions(self):
        rows = [row("requirement", "Контроль расхода воды следует предусматривать.", .9),
                row("exception", "Контроль расхода воды допускается не предусматривать.", .5)]
        ranked = apply_retrieval_quality("Когда требуется контроль расхода воды?",
                                         rows, dataset="normative")
        self.assertEqual(ranked[0]["chunk_id"], "requirement")

    def test_quantitative_topic_survives_three_distinct_distractors(self):
        query = "предельная температура рабочей жидкости 1,2 1,5"
        rows = [
            row("formula", "Предельная температура рабочей жидкости от 1,2 до 1,5.", .85),
            row("other", "Предельная температура стенки. Рабочей зоной называют участок.", .8),
            row("ambient", "Тип жидкости указан в таблице. Температура воздуха составляет 1,5.", .79),
            row("definition", "Здесь предельная температура рабочей жидкости определяется расчетом.", .48),
        ]
        ranked = apply_retrieval_quality(query, rows, dataset="normative")
        self.assertEqual([r["chunk_id"] for r in ranked[:2]], ["formula", "definition"])

    def test_two_norm_designations_do_not_form_a_numeric_range(self):
        rows = [row("requirement", "Насос должен обеспечивать расчетный расход.", .91),
                row("definition", "Расчетный расход насоса приведен для справки.", .20)]
        ranked = apply_retrieval_quality("Расчетный расход насоса СП 10.01 СП 20.02",
                                         rows, dataset="normative")
        self.assertEqual(ranked[0]["chunk_id"], "requirement")

    def test_current_sheet_can_supply_three_separate_required_witnesses(self):
        codes = ["AX-111", "AX-222", "AX-333"]
        rows = [dict(row(code, "Общая шапка. " * 22 + code, .30),
                     file_name="drawing-1.11-02.pdf") for code in codes]
        rows += [dict(row("old", " ".join(codes), 1.0), file_name="drawing-1.11-01.pdf"),
                 dict(row("other", "Без обозначения", .99), file_name="AX-111.pdf")]
        ranked = apply_retrieval_quality(" ".join(codes), rows, dataset="project",
                                         top_k=3, max_per_doc=2, evidence_ids=codes)
        self.assertEqual({r["chunk_id"] for r in ranked}, set(codes))
