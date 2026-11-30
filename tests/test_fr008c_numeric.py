import unittest
from rag_server.crag import unconfirmed_quantities

class NumericalEvidence(unittest.TestCase):
    def missing(self, query, *passages):
        return unconfirmed_quantities(query, [{"text": text} for text in passages])

    def test_unit_and_number_are_bound(self):
        self.assertEqual(self.missing("длина более 60 м", "60 Па", "пункт 60"), ["60 м"])

    def test_equivalent_units_and_russian_decimal(self):
        self.assertFalse(self.missing("расстояние 1,5 м", "не менее 150 см."))

    def test_two_fractional_alternatives(self):
        self.assertTrue(self.missing("доли 0,5 0,6", "пункт 10.5.2"))
        self.assertFalse(self.missing("доли 0,5 или 0,6", "коэффициент 0.60."))

    def test_codes_and_clauses_do_not_trigger_guard(self):
        self.assertFalse(self.missing("СП 7.13130.2013 пункт 7.14 TEH-02-02-01", "текст"))

    def test_measurement_in_different_passage_counts(self):
        self.assertFalse(self.missing("высота 200 см", "текст", "высота 2 м"))

    def test_area_does_not_confirm_length(self):
        self.assertTrue(self.missing("длина 5 м", "площадь 5 м²"))

    def test_percent_and_flow_are_distinct(self):
        self.assertTrue(self.missing("расход 20 %", "расход 20 м³/ч"))

