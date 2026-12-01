import unittest

from rag_server import project_evidence as evidence


def hit(i, text, score=.9, filename="sheet"):
    return dict(chunk_id=str(i), doc_id=str(i), text=text, file_name=filename, score=score)


class ProjectEvidenceTests(unittest.TestCase):
    def test_select_textual_evidence_even_below_focus_threshold(self):
        target = hit(0, "Описание AX-123.", .09)
        distractors = [hit(i, "AX-1230", .99) for i in range(1, 5)]
        result = evidence.select_evidence(["AX-123"], [target] + distractors, distractors, 3)
        self.assertEqual(result, [target] + distractors[:2])

    def test_coverage_exceeds_three_documents_and_reports_an_omission(self):
        ids = ["AH-" + str(i) for i in range(111, 116)]
        pool = [hit(i, text, .10) for i, text in enumerate(ids)]
        chosen = evidence.select_evidence(ids, pool, [], 4)
        self.assertEqual(chosen, pool[:4])
        self.assertEqual(evidence.notice(ids, chosen, False)["unconfirmed_identifiers"], ids[4:])

    def test_joint_coverage_when_space_is_limited(self):
        ids = ["AH-111", "AH-112"]
        pool = [hit(1, ids[0]), hit(2, " и ".join(ids))]
        self.assertEqual(evidence.select_evidence(ids, pool, [], 1), pool[1:])

    def test_final_text_only_and_cache_recheck(self):
        ids = ["AH-111"]
        wrong = [hit(1, "AH-1110 и AH-111.2", filename="AH-111.pdf")]
        detail = evidence.notice(ids, wrong, False)
        legacy = evidence.annotate(wrong, detail)
        self.assertEqual(legacy[0]["evidence_status"], "partial")
        self.assertEqual(evidence.annotate(legacy, evidence.notice(ids, legacy, False)), legacy)
        self.assertFalse(evidence.notice(ids, [hit(2, "(ah-111).")], False))

    def test_retry_cannot_trade_an_identifier_for_score(self):
        ids = ["AH-111", "AH-112"]
        self.assertFalse(evidence.prefer_retry(ids, [hit(1, ids[0])], [hit(2,ids[1])], True))
        self.assertTrue(evidence.prefer_retry(ids, [], [hit(2,ids[1])], False))

    def test_semantics_and_properties(self):
        self.assertEqual(evidence.project_request("Как выбрать расход воздуха?", "project"), ([], False))
        self.assertEqual(evidence.project_request("СП 7.13130 пункт 7.2", "normative"), ([],False))
        ids, properties = evidence.project_request("AH-111 мощность кВт", "project")
        self.assertEqual(ids, ["AH-111"])
        self.assertTrue(properties)
        self.assertTrue(evidence.notice(ids,[hit(1, "AH-111")],properties))
        self.assertEqual(evidence.project_request("AH-111", None), (ids,False))


    def test_norm_citation_and_typographic_hyphen_in_project_query(self):
        ids, _ = evidence.project_request("СП7.13130 и AX‑123?", "project")
        self.assertEqual(ids, ["AX-123"])
        self.assertEqual(evidence.project_request("AX-123", "normative")[0], ids)
        self.assertFalse(evidence.notice(ids, [hit(1, "AX‑123.")], False))

    def test_feasible_cover_even_when_largest_witness_overlaps(self):
        ids = ["AH-" + str(i) for i in range(111, 117)]
        pool = [hit(1, " ".join(ids[:4])),
                hit(2, " ".join([ids[0], ids[1], ids[4]])),
                hit(3, " ".join([ids[2], ids[3], ids[5]]))]
        self.assertEqual(evidence.select_evidence(ids, pool, [], 2), pool[1:])

    def test_constraint_rank_survives_document_focus(self):
        from storage.source_focus import concentrate_sources
        rule = dict(hit(1, "specific rule", .28), quality={"constraint_priority": 1})
        noise = [hit(i, "general rule", .99) for i in range(2, 6)]
        self.assertIn(rule, concentrate_sources([rule, *noise], max_docs=3))
