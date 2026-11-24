import unittest

from duco.intake import estimate_evidence, invoice_evidence


class ChargeValidationTests(unittest.TestCase):
    def test_valid_grouping_and_fractional_rupees(self):
        invoice = invoice_evidence("Total due: INR 1,234,567.89", [])
        estimate = estimate_evidence("CPT 29888 - INR 3,50,000.05", [])

        self.assertEqual(invoice["total_paise"], 123_456_789)
        self.assertEqual(estimate["lines"][0]["amount_paise"], 35_000_005)

    def test_malformed_amounts_require_review(self):
        for amount in ("30,00", ",", "30,,000", "30,000.123"):
            with self.subTest(amount=amount):
                invoice_issues = []
                estimate_issues = []
                invoice = invoice_evidence(f"Total due: INR {amount}", invoice_issues)
                estimate = estimate_evidence(f"CPT 29888 - INR {amount}", estimate_issues)

                self.assertIsNone(invoice["total_paise"])
                self.assertIn("Verify the invoice total against the source.", invoice_issues)
                self.assertEqual(estimate["lines"], [])
                self.assertTrue(estimate_issues)

    def test_ambiguous_invoice_totals_require_review(self):
        for text in (
            "Total due: INR 30,000 or INR 40,000",
            "Total due: INR 30,000\nTotal due: illegible",
        ):
            with self.subTest(text=text):
                issues = []
                self.assertIsNone(invoice_evidence(text, issues)["total_paise"])
                self.assertIn("Verify the invoice total against the source.", issues)
