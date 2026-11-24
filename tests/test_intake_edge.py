"""Edge-case and exception tests for duco.intake.

PDF tests need pypdf and are skipped when it is not installed (run them with the project's
.venv). OCR is always exercised through a mocked subprocess so no Tesseract install is needed.
"""

import importlib.util
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))

from support import FIXTURES  # noqa: E402
from duco import intake  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent
HAS_PYPDF = importlib.util.find_spec("pypdf") is not None


def invoice(text):
    issues = []
    return intake.invoice_evidence(text, issues), issues


def estimate(text):
    issues = []
    return intake.estimate_evidence(text, issues), issues


def mri(text):
    issues = []
    return intake.mri_evidence(text, issues), issues


def make_pdf(text):
    """A minimal one-page text PDF with a valid cross-reference table."""
    stream = f"BT /F1 12 Tf 72 720 Td ({text}) Tj ET".encode("latin-1")
    objects = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Contents 4 0 R "
        b"/Resources << /Font << /F1 5 0 R >> >> >>",
        b"<< /Length " + str(len(stream)).encode() + b" >>\nstream\n" + stream + b"\nendstream",
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
    ]
    out, offsets = b"%PDF-1.4\n", []
    for number, body in enumerate(objects, 1):
        offsets.append(len(out))
        out += str(number).encode() + b" 0 obj\n" + body + b"\nendobj\n"
    xref = len(out)
    out += b"xref\n0 " + str(len(objects) + 1).encode() + b"\n0000000000 65535 f \n"
    out += b"".join(f"{offset:010d} 00000 n \n".encode() for offset in offsets)
    out += b"trailer\n<< /Size " + str(len(objects) + 1).encode() + b" /Root 1 0 R >>\nstartxref\n"
    out += str(xref).encode() + b"\n%%EOF"
    return out


def scratch_directory(**files):
    folder = Path(tempfile.mkdtemp())
    for name, content in files.items():
        path = folder / name.replace("__", ".")
        path.write_bytes(content if isinstance(content, bytes) else content.encode("utf-8"))
    return folder


def statuses(evidence, structure):
    return [f["status"] for f in evidence["findings"] if f["structure"] == structure]


# --------------------------------------------------------------------------
# Charges
# --------------------------------------------------------------------------

class AmountParsingTests(unittest.TestCase):
    def test_valid_groupings(self):
        cases = {
            "30,000": 3_000_000, "3,50,000": 35_000_000, "0": 0, "1,00,00,000": 1_000_000_000,
            "30,000,000": 3_000_000_000, "30000": 3_000_000, "30,000.5": 3_000_050, "30,000.05": 3_000_005,
            "999": 99_900, "1,000": 100_000,
        }
        for raw, expected in cases.items():
            self.assertEqual(intake.amount_paise(raw), expected, raw)

    def test_invalid_groupings(self):
        for raw in ("30,00", "1,2,3", "", "1,0000", "3,50,0000", "3,50,000,000", ",", "30,,000", ",000", "1,00"):
            self.assertIsNone(intake.amount_paise(raw), raw)

    def test_extra_fraction_digits_are_rejected_not_read_as_paise(self):
        for raw in ("30,000.123", "30,000.", "30,000.1234", "1.001", "30,000.a"):
            self.assertIsNone(intake.amount_paise(raw), raw)

    def test_amounts_in_keeps_the_source_text_and_rejects_nothing_silently(self):
        self.assertEqual(intake.amounts_in("Total INR 30,000."), [("INR 30,000", 3_000_000)])
        self.assertEqual(intake.amounts_in("CPT 1 ₹5 and Rs. 10"), [("₹5", 500), ("Rs. 10", 1000)])
        self.assertEqual(intake.amounts_in("INR 30,,000"), [("INR 30,,000", None)])
        self.assertEqual(intake.amounts_in("no money here"), [])


class InvoiceTotalTests(unittest.TestCase):
    def test_totals_that_are_read(self):
        cases = {
            "Total due: INR 30,000": 3_000_000, "Total: ₹30,000": 3_000_000, "total due: inr 30,000": 3_000_000,
            "Total Rs. 30,000": 3_000_000, "Total Rs 30,000": 3_000_000, "Subtotal: INR 25,000\nTotal due: INR 30,000": 3_000_000,
            "Grand total INR 30,000.00": 3_000_000, "Total\tINR 30,000": 3_000_000, "  Total charges INR 30,000": 3_000_000,
            "Total due: INR 30,000,000": 3_000_000_000, "Total due: INR 3,50,000.50": 35_000_050,
            "TOTAL DUE: INR 30,000\r\n": 3_000_000, "Total due: INR 30,000 only": 3_000_000,
            "Total due: INR 30,000.": 3_000_000, "Total due: INR 30,000, payable on receipt": 3_000_000,
        }
        for text, expected in cases.items():
            self.assertEqual(invoice(text)[0]["total_paise"], expected, text)

    def test_total_followed_by_a_full_stop_is_read(self):
        evidence, issues = invoice("Total due: INR 30,000.")
        self.assertEqual(evidence["total_paise"], 3_000_000)
        self.assertNotIn("Verify the invoice total against the source.", issues)

    def test_totals_that_must_be_reviewed(self):
        for text in ("", "Total due: 30,000", "Total: ₹30,000 (incl GST ₹4,577)", "Total due: INR -30,000",
                     "Total due: INR 3,50,00", "Total due: INR ३०,०००", "Total due: INR 30,000\nTotal due: INR 40,000",
                     "Total due: INR 30,000 or INR 40,000", "Total sessions: 3\nTotal due: INR 30,000", "No totals here",
                     "Total due:", "Total due: INR 30,000x", "Total due: INR 1,2,3", "Total due: INR 30,000.123",
                     "Total due: INR 30,,000"):
            evidence, issues = invoice(text)
            self.assertIsNone(evidence["total_paise"], text)
            self.assertIn("Verify the invoice total against the source.", issues, text)

    def test_zero_total_is_flagged_and_not_returned_as_a_charge(self):
        for text in ("Total due: INR 0", "Total due: INR 0.00", "Total: ₹0", "Grand total Rs. 000"):
            evidence, issues = invoice(text)
            self.assertIsNone(evidence["total_paise"], text)
            self.assertTrue(any("zero" in i for i in issues), text)
            self.assertEqual(evidence["total_source"], text)  # the source text is kept for the reviewer

    def test_the_source_text_of_the_total_is_preserved(self):
        evidence, _ = invoice("Header\n  Total due: INR 30,000.  \nFooter")
        self.assertEqual(evidence["total_source"], "Total due: INR 30,000.")
        self.assertEqual(evidence["total_lines"], ["Total due: INR 30,000."])

    def test_every_candidate_total_line_is_preserved_when_ambiguous(self):
        evidence, _ = invoice("Total sessions: 3\nTotal due: INR 30,000")
        self.assertIsNone(evidence["total_paise"])
        self.assertIsNone(evidence["total_source"])
        self.assertEqual(evidence["total_lines"], ["Total sessions: 3", "Total due: INR 30,000"])

    def test_total_issue_is_absent_when_the_total_is_read(self):
        self.assertNotIn("Verify the invoice total against the source.", invoice("Total due: INR 30,000")[1])


class InvoiceCandidateTests(unittest.TestCase):
    def test_code_confirmation_issue_is_always_raised(self):
        for text in ("", "Total due: INR 30,000", "Physical Therapy Evaluation"):
            self.assertTrue(any("Confirm procedure codes" in i for i in invoice(text)[1]), text)

    def test_procedure_candidates_are_inferred_and_never_confirmed(self):
        evidence, _ = invoice("Physical Therapy Evaluation and Therapeutic Exercise")
        self.assertEqual([c["code"] for c in evidence["procedure_candidates"]], ["97161", "97110"])
        for candidate in evidence["procedure_candidates"]:
            self.assertEqual(candidate["status"], "needs provider confirmation")
            self.assertIs(candidate["code_confirmed"], False)
            self.assertEqual(candidate["code_origin"], "inferred_from_description")
            self.assertEqual((candidate["service_id"], candidate["service_id_source"]), (None, None))
        self.assertEqual([c["code"] for c in invoice("therapeutic exercises x4")[0]["procedure_candidates"]], ["97110"])
        self.assertEqual([c["code"] for c in invoice("PHYSICAL\n  THERAPY   EVALUATION")[0]["procedure_candidates"]], ["97161"])
        self.assertEqual(invoice("Massage")[0]["procedure_candidates"], [])

    def test_negated_service_description_gives_no_code_candidate(self):
        for text in ("No physical therapy evaluation was billed", "Physical therapy evaluation was not performed",
                     "Therapeutic exercise not billed", "Evaluation cancelled: physical therapy evaluation",
                     "Without physical therapy evaluation", "Therapeutic exercise was waived"):
            evidence, issues = invoice(text)
            self.assertEqual(evidence["procedure_candidates"], [], text)
            self.assertTrue(evidence["negated_descriptions"], text)
            self.assertTrue(any("negated" in i for i in issues), text)

    def test_negation_in_another_sentence_does_not_cancel_a_candidate(self):
        evidence, _ = invoice("No balance carried forward. Physical Therapy Evaluation was done.")
        self.assertEqual([c["code"] for c in evidence["procedure_candidates"]], ["97161"])

    def test_one_negated_service_does_not_remove_the_other(self):
        evidence, _ = invoice("Physical Therapy Evaluation. Therapeutic exercise not billed.")
        self.assertEqual([c["code"] for c in evidence["procedure_candidates"]], ["97161"])
        self.assertEqual([n["code"] for n in evidence["negated_descriptions"]], ["97110"])


class UnitTests(unittest.TestCase):
    def test_units_evidence_values(self):
        cases = {
            "": ("not_stated", None), "Therapeutic exercise": ("not_stated", None),
            "x2": ("stated", 2), "x 2": ("stated", 2), "×3": ("stated", 3), "2 units": ("stated", 2), "1 unit": ("stated", 1),
            "units: 4": ("stated", 4), "Qty 5": ("stated", 5), "quantity: 6": ("stated", 6), "x2 and 2 units": ("stated", 2),
            "x0": ("ambiguous", None), "x1.5": ("ambiguous", None), "x2 and 3 units": ("ambiguous", None),
            "2.5 units": ("ambiguous", None),
        }
        for text, (status, value) in cases.items():
            result = intake.units_evidence(text)
            self.assertEqual((result["status"], result["value"]), (status, value), text)

    def test_unit_text_inside_words_or_codes_is_not_units(self):
        for text in ("x-ray", "Hx 3", "CPT 29888", "INR 3,50,000", "extra 5", "Max 10"):
            self.assertEqual(intake.units_evidence(text)["status"], "not_stated", text)

    def test_a_code_or_amount_beside_a_unit_word_is_never_the_unit_count(self):
        for text in ("units: 29888", "qty 350000", "x97161", "Qty: 3,50,000", "29888 units"):
            result = intake.units_evidence(text)
            self.assertNotEqual(result["status"], "stated", text)
            self.assertIsNone(result["value"], text)
        evidence, _ = invoice("Therapeutic exercise 97110 units: 97110\nTotal INR 100")
        self.assertIsNone(evidence["billed_units"]["value"])

    def test_the_source_text_of_the_units_is_preserved(self):
        self.assertEqual(intake.units_evidence("Therapy x3, 3 units")["mentions"], ["x3", "3 units"])

    def test_invoice_without_units_is_flagged_and_never_defaulted(self):
        evidence, issues = invoice("Physical Therapy Evaluation\nTotal due: INR 30,000")
        self.assertEqual(evidence["billed_units"], {"status": "not_stated", "value": None, "mentions": []})
        self.assertTrue(any("units are not stated" in i for i in issues))

    def test_invoice_units_stated_ambiguous(self):
        evidence, _ = invoice("Therapeutic exercise x3\nTotal INR 100")
        self.assertEqual((evidence["billed_units"]["status"], evidence["billed_units"]["value"]), ("stated", 3))
        evidence, issues = invoice("Therapeutic exercise x3 and 4 units\nTotal INR 100")
        self.assertEqual(evidence["billed_units"]["status"], "ambiguous")
        self.assertTrue(any("ambiguous" in i for i in issues))

    def test_billed_units_are_reported_and_never_assumed(self):
        evidence, issues = estimate("CPT 29888 - INR 3,50,000")
        line = evidence["lines"][0]
        self.assertEqual(line["units"]["status"], "not_stated")
        self.assertIsNone(line["units"]["value"])
        self.assertTrue(any("not stated for CPT 29888" in i and "No default" in i for i in issues))

    def test_estimate_units_stated_once_as_one_are_clean(self):
        evidence, issues = estimate("CPT 29888 units: 1 INR 3,50,000")
        self.assertEqual((evidence["lines"][0]["units"]["status"], evidence["lines"][0]["units"]["value"]), ("stated", 1))
        self.assertEqual(evidence["lines"][0]["amount_paise"], 35_000_000)  # the code is not read as units
        self.assertEqual(issues[:0] + [i for i in issues if "unit" in i], [])

    def test_estimate_units_above_one_make_the_amount_basis_ambiguous(self):
        for text in ("CPT 29888 x2 INR 3,50,000", "CPT 29888 2 units INR 3,50,000", "CPT 29888 INR 1,000 per unit"):
            evidence, issues = estimate(text)
            self.assertTrue(any("per unit or the line total" in i or "may be per unit" in i for i in issues), text)
            self.assertEqual(len(evidence["lines"]), 1, text)

    def test_estimate_units_ambiguous_or_invalid(self):
        for text in ("CPT 29888 x0 INR 100", "CPT 29888 x1.5 INR 100", "CPT 29888 x2 and 3 units INR 100"):
            evidence, issues = estimate(text)
            self.assertEqual(evidence["lines"][0]["units"]["status"], "ambiguous", text)
            self.assertIsNone(evidence["lines"][0]["units"]["value"], text)
            self.assertTrue(any("ambiguous or invalid" in i for i in issues), text)

    def test_units_next_to_the_code_are_not_read_from_the_code_or_amount(self):
        evidence, _ = estimate("CPT 29888 INR 350")
        self.assertEqual(evidence["lines"][0]["units"]["status"], "not_stated")


# --------------------------------------------------------------------------
# Estimate lines
# --------------------------------------------------------------------------

class EstimateEvidenceTests(unittest.TestCase):
    def lines(self, text):
        evidence, issues = estimate(text)
        return [(l["code"], l["amount_paise"]) for l in evidence["lines"]], issues

    def test_formats_that_are_read(self):
        for text in ("CPT 29888 - INR 3,50,000", "CPT 29888 – INR 3,50,000", "CPT29888 INR 3,50,000",
                     "CPT: 29888 INR 3,50,000", "cpt 29888 inr 3,50,000", "CPT #29888 ₹3,50,000",
                     "CPT 29888 Rs. 3,50,000", "CPT 29888 Arthroscopically aided ACL reconstruction - INR 3,50,000",
                     "  CPT 29888 INR 3,50,000  ", "CPT 29888 INR 3,50,000."):
            lines, issues = self.lines(text)
            self.assertEqual(lines, [("29888", 35_000_000)], text)
            self.assertFalse([i for i in issues if "unit" not in i and "surgery date" not in i and "No service date" not in i],
                             (text, issues))

    def test_the_source_line_and_line_number_are_preserved(self):
        evidence, _ = estimate("Header\nCPT 29888 - INR 3,50,000\n")
        self.assertEqual((evidence["lines"][0]["evidence"], evidence["lines"][0]["line"]), ("CPT 29888 - INR 3,50,000", 2))

    def test_two_lines(self):
        lines, _ = self.lines("Header\nCPT 29888 INR 3,50,000\nCPT 29881 INR 1,00,000\nFooter")
        self.assertEqual(lines, [("29888", 35_000_000), ("29881", 10_000_000)])

    def test_lines_that_need_review_are_unresolved_with_their_source(self):
        cases = {
            "CPT 29888 INR 3,50,000 allowed INR 3,30,000": "several amounts", "CPT 2988 - INR 3,50,000": "unreadable",
            "CPT 298881 - INR 3,50,000": "unreadable", "CPT 29888\nINR 3,50,000": "no charge", "CPT 29888": "no charge",
            "CPT codes: see below": "unreadable", "CPT 29888 INR 3,50,00": "malformed", "CPT 29888 3,50,000": "no charge",
            "CPT 29888 INR 0": "zero", "CPT 29888 INR 0.00": "zero", "CPT29888x2 INR 100": "unreadable",
        }
        for text, reason in cases.items():
            evidence, issues = estimate(text)
            self.assertEqual(evidence["lines"], [], text)
            self.assertTrue(evidence["unresolved_lines"], text)
            self.assertIn(reason, evidence["unresolved_lines"][0]["reason"], text)
            self.assertTrue(evidence["unresolved_lines"][0]["source"], text)
            self.assertTrue(issues, text)

    def test_zero_amount_line_is_unresolved_and_flagged(self):
        evidence, issues = estimate("CPT 29888 INR 0")
        self.assertEqual(evidence["lines"], [])
        self.assertEqual(evidence["unresolved_lines"], [{"line": 1, "source": "CPT 29888 INR 0", "reason": "the charge is zero"}])
        self.assertTrue(any("zero" in i and "29888" in i for i in issues))

    def test_a_zero_line_does_not_discard_its_neighbours(self):
        evidence, _ = estimate("CPT 29888 INR 0\nCPT 29881 INR 1,00,000")
        self.assertEqual([l["code"] for l in evidence["lines"]], ["29881"])
        self.assertEqual([u["line"] for u in evidence["unresolved_lines"]], [1])

    def test_text_without_any_line_is_flagged(self):
        for text in ("", "Total INR 4,50,000", "Surgical estimate"):
            lines, issues = self.lines(text)
            self.assertEqual(lines, [], text)
            self.assertIn("Verify procedure codes and itemized charges against the estimate.", issues)

    def test_repeated_codes_are_flagged_and_kept(self):
        lines, issues = self.lines("CPT 29888 INR 1,00,000\nCPT 29888 INR 2,00,000")
        self.assertEqual(len(lines), 2)
        self.assertIn("Verify repeated procedure codes and billed units.", issues)

    def test_a_good_line_beside_a_bad_one_is_flagged_but_kept(self):
        lines, issues = self.lines("CPT 29888 INR 3,50,000\nCPT 2988 INR 1,00,000")
        self.assertEqual(lines, [("29888", 35_000_000)])
        self.assertIn("Verify a procedure line with an unreadable code or ambiguous charge.", issues)

    def test_modifier_text_does_not_break_the_line(self):
        self.assertEqual(self.lines("CPT 29888-LT INR 3,50,000")[0], [("29888", 35_000_000)])

    def test_stated_codes_are_confirmed_and_carry_no_invented_service_id(self):
        evidence, _ = estimate("CPT 29888 INR 3,50,000")
        line = evidence["lines"][0]
        self.assertIs(line["code_confirmed"], True)
        self.assertEqual(line["code_origin"], "stated_in_document")
        self.assertEqual((line["service_id"], line["service_id_source"]), (None, None))


# --------------------------------------------------------------------------
# Dates
# --------------------------------------------------------------------------

class DateTests(unittest.TestCase):
    def dates(self, text, key="invoice_date", name="invoice"):
        issues = []
        return intake.date_evidence(text, issues, key, name), issues

    def test_service_dates_listed_on_one_line(self):
        evidence, issues = self.dates("Service dates: 2026-11-04, 2026-11-11, 2026-11-18")
        self.assertEqual(evidence["service_dates"], ["2026-11-04", "2026-11-11", "2026-11-18"])
        self.assertEqual((evidence["invoice_date"], evidence["unresolved_dates"], evidence["service_dates_status"]),
                         (None, [], "resolved"))
        self.assertEqual(issues, [])

    def test_invoice_date_is_kept_apart_from_service_dates(self):
        evidence, _ = self.dates("Invoice date: 2026-11-20\nService dates: 2026-11-04, 2026-11-11")
        self.assertEqual(evidence["invoice_date"], "2026-11-20")
        self.assertEqual(evidence["invoice_date_source"], "Invoice date: 2026-11-20")
        self.assertEqual(evidence["service_dates"], ["2026-11-04", "2026-11-11"])

    def test_invoice_and_service_dates_on_the_same_line(self):
        evidence, _ = self.dates("Invoice date: 2026-11-20 Service dates: 2026-11-04")
        self.assertEqual((evidence["invoice_date"], evidence["service_dates"]), ("2026-11-20", ["2026-11-04"]))
        evidence, _ = self.dates("Service dates: 2026-11-04 Invoice date: 2026-11-20")
        self.assertEqual((evidence["invoice_date"], evidence["service_dates"]), ("2026-11-20", ["2026-11-04"]))

    def test_label_on_its_own_line_governs_the_dates_below_it(self):
        evidence, _ = self.dates("Service dates:\n2026-11-04\n2026-11-11")
        self.assertEqual(evidence["service_dates"], ["2026-11-04", "2026-11-11"])

    def test_a_label_does_not_leak_to_unrelated_lines(self):
        evidence, _ = self.dates("Service dates:\nPatient: Priya\n2026-11-04")
        self.assertEqual(evidence["service_dates"], [])
        self.assertEqual([u["raw"] for u in evidence["unresolved_dates"]], ["2026-11-04"])

    def test_invoice_dated_phrases_and_due_dates(self):
        evidence, _ = self.dates("Invoice dated 2026-11-20. Service dates: 2026-11-04.")
        self.assertEqual((evidence["invoice_date"], evidence["service_dates"]), ("2026-11-20", ["2026-11-04"]))
        evidence, _ = self.dates("Due date: 2026-12-01\nService dates: 2026-11-04")
        self.assertEqual(evidence["service_dates"], ["2026-11-04"])  # a due date is neither
        self.assertIsNone(evidence["invoice_date"])

    def test_invoice_date_is_not_mixed_with_service_dates(self):
        evidence, _ = self.dates("Invoice date: 2026-11-20\nService dates: 2026-11-04, 2026-11-11")
        self.assertNotIn("2026-11-20", evidence["service_dates"])

    def test_unlabelled_dates_are_left_unresolved(self):
        evidence, issues = self.dates("Date: 20/11/2026")
        self.assertEqual(evidence["service_dates"], [])
        self.assertIsNone(evidence["invoice_date"])
        self.assertEqual(evidence["unresolved_dates"][0]["raw"], "20/11/2026")
        self.assertEqual(evidence["unresolved_dates"][0]["source"], "Date: 20/11/2026")
        self.assertTrue(any("unresolved" in i for i in issues))
        self.assertEqual(evidence["service_dates_status"], "unresolved")

    def test_unrecognised_and_ambiguous_dates_stay_unresolved(self):
        cases = {
            "Service dates: 04/11/2026": "ambiguous", "Service dates: 4-11-2026": "ambiguous",
            "Service dates: 04/11/26": "four digits", "Service dates: 4 Nov": "no year",
            "Service dates: 2026-13-45": "calendar", "Service dates: 31/02/2026": "calendar",
            "Service dates: 2026-02-30": "calendar", "Service dates: 40/40/2026": "calendar",
            "Service dates: 00/00/2026": "calendar", "Service dates: 2026-11-04-2026": "layout",
            "Service dates: 18/11/1800": "outside", "Service dates: 4.11.2026.5": "layout",
            "Service dates: 2026-1100-04": "layout",
        }
        for text, reason in cases.items():
            evidence, issues = self.dates(text)
            self.assertEqual(evidence["service_dates"], [], text)
            self.assertEqual(len(evidence["unresolved_dates"]), 1, text)
            self.assertIn(reason, evidence["unresolved_dates"][0]["reason"], text)
            self.assertTrue(any("left unresolved" in i for i in issues), text)

    def test_ambiguous_date_does_not_hide_its_neighbour(self):
        evidence, _ = self.dates("Service dates: 04/11/2026, 11/11/2026")
        self.assertEqual(evidence["service_dates"], ["2026-11-11"])  # day equals month, so it is unambiguous
        self.assertEqual([u["raw"] for u in evidence["unresolved_dates"]], ["04/11/2026"])
        self.assertEqual(evidence["service_dates_status"], "partial")

    def test_unambiguous_numeric_and_named_formats(self):
        cases = {
            "Service dates: 18/11/2026": "2026-11-18", "Service dates: 11/18/2026": "2026-11-18",
            "Service dates: 18.11.2026": "2026-11-18", "Service dates: 18-11-2026": "2026-11-18",
            "Service dates: 4 Nov 2026": "2026-11-04", "Service dates: 4th November 2026": "2026-11-04",
            "Service dates: Nov 4, 2026": "2026-11-04", "Service dates: November 4 2026": "2026-11-04",
            "Service dates: 4-Nov-2026": "2026-11-04", "Service dates: 4 Sept 2026": "2026-09-04",
            "Service dates: 2026/11/04": "2026-11-04", "Service dates: 2026-1-5": "2026-01-05",
            "Service dates: 29/02/2028": "2028-02-29",
        }
        for text, iso in cases.items():
            evidence, _ = self.dates(text)
            self.assertEqual(evidence["service_dates"], [iso], text)

    def test_leap_day_that_does_not_exist_is_unresolved(self):
        evidence, _ = self.dates("Service dates: 29/02/2026")
        self.assertEqual(evidence["service_dates"], [])

    def test_ranges_are_one_range_not_two_dates(self):
        for text in ("Service dates: 2026-11-04 to 2026-11-18", "Service dates: 2026-11-04 - 2026-11-18",
                     "Service dates: 2026-11-04 through 2026-11-18", "Service dates: 2026-11-04 – 2026-11-18"):
            evidence, issues = self.dates(text)
            self.assertEqual(evidence["service_dates"], [], text)
            self.assertEqual([(r["start"], r["end"]) for r in evidence["service_ranges"]], [("2026-11-04", "2026-11-18")], text)
            self.assertTrue(any("range" in i for i in issues), text)
            self.assertEqual(evidence["service_dates_status"], "partial", text)

    def test_reversed_range_is_unresolved(self):
        evidence, _ = self.dates("Service dates: 2026-11-18 to 2026-11-04")
        self.assertEqual((evidence["service_dates"], evidence["service_ranges"]), ([], []))
        self.assertIn("before", evidence["unresolved_dates"][0]["reason"])

    def test_a_range_with_an_unreadable_end_is_unresolved(self):
        evidence, _ = self.dates("Service dates: 2026-11-04 to 4 Nov")
        self.assertEqual(evidence["service_ranges"], [])
        self.assertTrue(evidence["unresolved_dates"])

    def test_a_range_that_is_not_a_service_range_is_unresolved(self):
        evidence, _ = self.dates("Invoice date: 2026-11-01 to 2026-11-02")
        self.assertEqual(evidence["service_ranges"], [])
        self.assertTrue(evidence["unresolved_dates"])

    def test_several_different_invoice_dates_are_not_guessed(self):
        evidence, issues = self.dates("Invoice date: 2026-11-20\nInvoice date: 2026-11-21\nService dates: 2026-11-04")
        self.assertIsNone(evidence["invoice_date"])
        self.assertTrue(any("Several different invoice dates" in i for i in issues))

    def test_the_same_invoice_date_twice_is_fine(self):
        evidence, issues = self.dates("Invoice date: 2026-11-20\nInvoice date: 2026-11-20\nService dates: 2026-11-04")
        self.assertEqual(evidence["invoice_date"], "2026-11-20")
        self.assertFalse([i for i in issues if "Several" in i])

    def test_a_repeated_service_date_is_flagged(self):
        evidence, issues = self.dates("Service dates: 2026-11-04, 2026-11-04")
        self.assertEqual(evidence["service_dates"], ["2026-11-04"])
        self.assertTrue(any("more than once" in i for i in issues))

    def test_service_after_the_invoice_date_is_flagged(self):
        _, issues = self.dates("Invoice date: 2026-11-01\nService dates: 2026-11-04")
        self.assertTrue(any("is after the invoice date" in i for i in issues))
        _, issues = self.dates("Invoice date: 2026-11-10\nService dates: 2026-11-04")
        self.assertFalse(any("is after" in i for i in issues))

    def test_no_service_date_is_flagged(self):
        for text in ("", "Total due: INR 30,000", "Service dates: November 2026"):
            evidence, issues = self.dates(text)
            self.assertEqual(evidence["service_dates_status"], "unresolved", text)
            self.assertTrue(any("No service date" in i for i in issues), text)

    def test_identifiers_that_contain_dates_are_not_dates(self):
        evidence, _ = self.dates("INV-2026-11-04\nService dates: 2026-11-04")
        self.assertEqual(evidence["service_dates"], ["2026-11-04"])
        self.assertEqual(evidence["unresolved_dates"], [])

    def test_amounts_are_never_read_as_dates(self):
        evidence, _ = self.dates("Total due: INR 3,50,000.50\nService dates: 2026-11-04")
        self.assertEqual(evidence["unresolved_dates"], [])

    def test_every_date_keeps_its_raw_text_and_source_line(self):
        evidence, _ = self.dates("Invoice date: 2026-11-20\nService dates: 04/11/2026")
        by_raw = {e["raw"]: e for e in evidence["date_evidence"]}
        self.assertEqual(by_raw["2026-11-20"]["source"], "Invoice date: 2026-11-20")
        self.assertEqual((by_raw["04/11/2026"]["iso"], by_raw["04/11/2026"]["role"]), (None, "service"))

    def test_invoice_evidence_uses_the_same_date_rules(self):
        evidence, issues = invoice("Invoice date: 2026-11-20\nService dates: 2026-11-04, 04/11/2026\nTotal due: INR 30,000")
        self.assertEqual((evidence["invoice_date"], evidence["service_dates"]), ("2026-11-20", ["2026-11-04"]))
        self.assertTrue(any("left unresolved" in i for i in issues))

    def test_estimate_has_no_surgery_date_unless_one_is_labelled(self):
        evidence, issues = estimate("CPT 29888 INR 3,50,000")
        self.assertEqual((evidence["service_dates"], evidence["service_dates_status"]), ([], "unresolved"))
        self.assertTrue(any("No service date was read from the estimate" in i for i in issues))
        evidence, _ = estimate("Estimate date: 2026-11-30\nSurgery date: 2026-12-15\nCPT 29888 INR 3,50,000")
        self.assertEqual((evidence["estimate_date"], evidence["service_dates"]), ("2026-11-30", ["2026-12-15"]))
        evidence, _ = estimate("Date of surgery: 15 Dec 2026\nCPT 29888 INR 3,50,000")
        self.assertEqual(evidence["service_dates"], ["2026-12-15"])

    def test_dates_on_a_cpt_line_are_not_trusted_without_a_label(self):
        evidence, _ = estimate("CPT 29888 INR 3,50,000 2026-12-15")
        self.assertEqual(evidence["service_dates"], [])
        self.assertEqual([u["raw"] for u in evidence["unresolved_dates"]], ["2026-12-15"])


# --------------------------------------------------------------------------
# MRI
# --------------------------------------------------------------------------

class MriEvidenceTests(unittest.TestCase):
    def test_fixture_report(self):
        evidence, issues = mri((FIXTURES / "aarav_mri_report.pdf.txt").read_text(encoding="utf-8"))
        self.assertEqual((evidence["acl_tear"], evidence["meniscus_tear"]), ("confirmed", "confirmed"))
        self.assertEqual(evidence["meniscus_compartments"], ["medial"])
        acl = next(f for f in evidence["findings"] if f["structure"] == "acl")
        self.assertEqual((acl["status"], acl["severity"]), ("confirmed", "complete"))
        self.assertEqual(len(evidence["findings"]), 2)  # "(ACL)" after the full name is one finding, not two
        self.assertEqual(issues, [])

    def test_a_negated_acl_finding_is_not_a_confirmed_tear(self):
        for text in ("No evidence of ACL tear.", "There is no tear of the ACL", "ACL: no tear", "ACL - normal",
                     "The anterior cruciate ligament is intact.", "ACL is not torn.", "Negative for ACL tear.",
                     "ACL tear excluded.", "Without ACL tear.", "ACL tear not seen.", "Normal ACL.", "No ACL injury seen."):
            evidence, issues = mri(text)
            self.assertEqual(evidence["acl_tear"], "negated", text)
            self.assertEqual(statuses(evidence, "acl"), ["negated"], text)
            self.assertNotIn("confirmed", statuses(evidence, "acl"), text)
            self.assertEqual(issues, [], text)

    def test_negated_acl_and_confirmed_meniscus_do_not_affect_each_other(self):
        reports = (
            "No evidence of ACL tear. Medial meniscus tear.",
            "No evidence of ACL tear.\nComplete tear of the medial meniscus.",
            "No evidence of ACL tear, but there is a complete medial meniscus tear.",
            "No ACL tear; medial meniscus tear.",
            "The ACL is intact. There is a medial meniscus tear.",
            "ACL intact and medial meniscus tear.",
            "ACL intact, medial meniscus tear.",
            "Normal ACL and complete medial meniscus tear.",
            "Findings negative for ACL tear; medial meniscus tear present.",
            "Impression:\n1. No ACL tear.\n2. Tear of the medial meniscus.",
        )
        for text in reports:
            evidence, issues = mri(text)
            self.assertEqual(evidence["acl_tear"], "negated", text)
            self.assertEqual(evidence["meniscus_tear"], "confirmed", text)
            self.assertEqual(evidence["meniscus_compartments"], ["medial"], text)
            self.assertEqual(issues, [], text)

    def test_confirmed_acl_and_negated_meniscus_do_not_affect_each_other(self):
        for text in ("Complete ACL tear. No meniscal tear.", "Complete tear of the ACL and no meniscal tear",
                     "Complete ACL tear with no meniscus tear.", "Menisci are intact. ACL is torn.",
                     "ACL tear without meniscus tear", "Complete tear of the ACL; the menisci are intact."):
            evidence, issues = mri(text)
            self.assertEqual((evidence["acl_tear"], evidence["meniscus_tear"]), ("confirmed", "negated"), text)
            self.assertEqual(evidence["meniscus_compartments"], [], text)

    def test_both_negated_and_both_confirmed(self):
        for text in ("No ACL tear and no meniscal tear.", "Neither the ACL nor the meniscus is torn.",
                     "ACL intact. Menisci intact."):
            evidence, _ = mri(text)
            self.assertEqual((evidence["acl_tear"], evidence["meniscus_tear"]), ("negated", "negated"), text)
        for text in ("Complete ACL tear and medial meniscus tear.", "Complete tear of the ACL, medial meniscus tear.",
                     "Complete ACL tear with medial meniscus tear."):
            evidence, _ = mri(text)
            self.assertEqual((evidence["acl_tear"], evidence["meniscus_tear"]), ("confirmed", "confirmed"), text)

    def test_negation_that_may_extend_across_and_marks_the_second_finding_uncertain(self):
        for text in ("No evidence of ACL tear and medial meniscus tear.", "No ACL or meniscus tear."):
            evidence, issues = mri(text)
            self.assertEqual(evidence["acl_tear"], "negated", text)
            self.assertEqual(evidence["meniscus_tear"], "uncertain", text)
            self.assertNotEqual(evidence["meniscus_tear"], "confirmed", text)
            self.assertTrue(issues, text)

    def test_a_negation_in_an_earlier_sentence_does_not_reach_a_later_finding(self):
        evidence, _ = mri("No fracture. No effusion. Complete ACL tear.")
        self.assertEqual(evidence["acl_tear"], "confirmed")
        evidence, _ = mri("No fracture, complete ACL tear.")
        self.assertEqual(evidence["acl_tear"], "confirmed")

    def test_uncertain_findings_are_never_confirmed(self):
        for text in ("ACL tear cannot be excluded.", "Possible ACL tear.", "Suspected ACL tear.", "No definite ACL tear.",
                     "ACL not visualized.", "Probable partial tear of the ACL?", "ACL tear is equivocal.",
                     "Cannot rule out ACL tear."):
            evidence, issues = mri(text)
            self.assertEqual(evidence["acl_tear"], "uncertain", text)
            self.assertTrue(issues, text)

    def test_an_uncertain_finding_does_not_affect_a_confirmed_one_in_another_compartment(self):
        evidence, _ = mri("Medial meniscus tear. Possible lateral meniscus tear.")
        self.assertEqual(evidence["meniscus_tear"], "confirmed")
        self.assertEqual(evidence["meniscus_compartments"], ["medial"])

    def test_a_mention_without_an_assertion_is_unresolved(self):
        for text in ("ACL graft in situ.", "Status post ACL reconstruction.", "ACL"):
            evidence, issues = mri(text)
            self.assertEqual(evidence["acl_tear"], "unresolved", text)
            self.assertTrue(issues, text)

    def test_partial_or_sprain_is_flagged_even_when_confirmed(self):
        for text, severity in (("Partial tear of the ACL.", "partial"), ("ACL sprain.", "partial"),
                               ("Low-grade ACL tear.", "partial"), ("Complete ACL tear.", "complete"),
                               ("ACL tear.", "unspecified"), ("Complete (partial) tear of the ACL.", "ambiguous")):
            evidence, issues = mri(text)
            self.assertEqual(evidence["acl_tear"], "confirmed", text)
            self.assertEqual(evidence["findings"][0]["severity"], severity, text)
            self.assertEqual(bool(issues), severity in ("partial", "ambiguous"), text)

    def test_meniscus_compartments(self):
        cases = {
            "Medial meniscus tear.": ["medial"], "Lateral meniscus tear.": ["lateral"],
            "Medial and lateral meniscus tears.": ["lateral", "medial"], "Medial or lateral meniscus tear.": ["lateral", "medial"],
            "Both menisci torn.": ["lateral", "medial"], "Meniscus tear.": ["unspecified"],
            "Meniscal tear.": ["unspecified"],
        }
        for text, expected in cases.items():
            evidence, _ = mri(text)
            self.assertEqual(evidence["meniscus_tear"], "confirmed", text)
            self.assertEqual(evidence["meniscus_compartments"], expected, text)

    def test_negated_lateral_with_confirmed_medial_is_not_a_conflict(self):
        evidence, issues = mri("No lateral meniscus tear. Medial meniscus tear.")
        self.assertEqual(evidence["meniscus_tear"], "confirmed")
        self.assertEqual(evidence["meniscus_compartments"], ["medial"])
        self.assertEqual(issues, [])

    def test_contradictions_are_reported_not_resolved(self):
        for text in ("No ACL tear. Complete tear of the anterior cruciate ligament.",
                     "Complete ACL tear. ACL is intact.", "No meniscus tear. Medial meniscus tear."):
            evidence, issues = mri(text)
            self.assertIn("conflicting", (evidence["acl_tear"], evidence["meniscus_tear"]), text)
            self.assertTrue(any("contradicts" in i for i in issues), text)

    def test_other_ligaments_are_not_acl(self):
        for text in ("Posterior cruciate ligament intact.", "Medial collateral ligament tear.", "PCL tear."):
            evidence, issues = mri(text)
            self.assertEqual((evidence["acl_tear"], evidence["meniscus_tear"]), ("not_mentioned", "not_mentioned"), text)
            self.assertIn("Verify the MRI impression against the report.", issues, text)

    def test_vocabulary_and_word_boundaries(self):
        for text in ("acl tear", "ANTERIOR CRUCIATE LIGAMENT tear", "anterior cruciate tear"):
            self.assertEqual(mri(text)[0]["acl_tear"], "confirmed", text)
        for text in ("Medial meniscus tear", "menisci torn", "meniscal tear"):
            self.assertEqual(mri(text)[0]["meniscus_tear"], "confirmed", text)
        self.assertEqual(mri("Vaclav tear")[0]["findings"], [])
        self.assertEqual(mri("Meniscectomy tear")[0]["findings"], [])

    def test_no_mention_is_flagged(self):
        for text in ("Normal study.", "", "   \n", "Bone marrow edema only"):
            evidence, issues = mri(text)
            self.assertEqual(evidence["findings"], [], text)
            self.assertTrue(issues, text)

    def test_every_finding_keeps_its_source_text(self):
        evidence, _ = mri("No evidence of ACL tear, but there is a complete medial meniscus tear.")
        by_structure = {f["structure"]: f for f in evidence["findings"]}
        self.assertIn("No evidence of ACL tear", by_structure["acl"]["source"])
        self.assertIn("complete medial meniscus tear", by_structure["meniscus"]["source"])
        self.assertIn("but there is", by_structure["meniscus"]["sentence"])

    def test_a_confirmed_tear_requires_a_tear_word(self):
        self.assertEqual(mri("Medial meniscus signal change.")[0]["meniscus_tear"], "unresolved")

    def test_fixture_run_keeps_one_finding_per_structure(self):
        evidence = intake.run(FIXTURES, simulated=True)["documents"]["mri"]["evidence"]
        self.assertEqual([(f["structure"], f["status"]) for f in evidence["findings"]],
                         [("acl", "confirmed"), ("meniscus", "confirmed")])


# --------------------------------------------------------------------------
# Files
# --------------------------------------------------------------------------

class ExtractTests(unittest.TestCase):
    def test_text_file_with_a_byte_order_mark(self):
        folder = scratch_directory(note__txt=b"\xef\xbb\xbfhello \xe2\x82\xb9")
        self.assertEqual(intake.extract(folder / "note.txt"), ("hello ₹", "text"))

    def test_missing_file(self):
        with self.assertRaises(FileNotFoundError):
            intake.extract(Path(tempfile.gettempdir()) / "does-not-exist.png")

    def test_a_directory_is_not_a_file(self):
        with self.assertRaises(FileNotFoundError):
            intake.extract(Path(tempfile.mkdtemp()))

    def test_unsupported_file_types_are_rejected_before_ocr(self):
        for name in ("report__docx", "report__doc", "report__xlsx", "report__gif", "report__webp", "report__heic",
                     "report__rtf", "report__zip", "report", "report__png__exe", "report__txt__docx"):
            folder = scratch_directory(**{name: b"PK"})
            target = next(folder.iterdir())
            with mock.patch.object(intake.subprocess, "run", return_value=SimpleNamespace(stdout="junk")) as run:
                with self.assertRaises(intake.UnsupportedFileType, msg=name) as caught:
                    intake.extract(target)
            run.assert_not_called()
            self.assertIn("Unsupported file type", str(caught.exception))
            self.assertIn(target.name, str(caught.exception))
            self.assertNotIn(str(folder), str(caught.exception))  # the name is shown, not the full path

    def test_unsupported_type_error_is_a_value_error(self):
        self.assertTrue(issubclass(intake.UnsupportedFileType, ValueError))

    def test_file_type_check_ignores_case(self):
        folder = scratch_directory(SCAN__PNG=b"\x89PNG", NOTE__TXT=b"hi")
        with mock.patch.object(intake.subprocess, "run", return_value=SimpleNamespace(stdout="read")) as run:
            self.assertEqual(intake.extract(folder / "SCAN.PNG"), ("read", "OCR"))
            self.assertEqual(intake.extract(folder / "NOTE.TXT"), ("hi", "text"))
        run.assert_called_once()

    def test_ocr_success_uses_tesseract_with_a_timeout(self):
        folder = scratch_directory(scan__png=b"\x89PNG")
        with mock.patch.object(intake.subprocess, "run", return_value=SimpleNamespace(stdout="Total due: INR 30,000")) as run:
            self.assertEqual(intake.extract(folder / "scan.png"), ("Total due: INR 30,000", "OCR"))
        run.assert_called_once()
        args, kwargs = run.call_args
        self.assertEqual(args[0][0], intake.tesseract_command())
        self.assertEqual(kwargs["timeout"], 45)
        self.assertTrue(kwargs["check"])
        self.assertIsInstance(args[0], list)  # never a shell string

    def test_ocr_is_used_for_png_jpg_and_jpeg(self):
        for name in ("a__png", "a__jpg", "a__jpeg"):
            folder = scratch_directory(**{name: b"x"})
            with mock.patch.object(intake.subprocess, "run", return_value=SimpleNamespace(stdout="t")) as run:
                self.assertEqual(intake.extract(next(folder.iterdir())), ("t", "OCR"), name)
            run.assert_called_once()

    def test_ocr_retries_with_sparse_text_mode_when_empty(self):
        folder = scratch_directory(scan__png=b"\x89PNG")
        replies = [SimpleNamespace(stdout="  \n"), SimpleNamespace(stdout="found")]
        with mock.patch.object(intake.subprocess, "run", side_effect=replies) as run:
            self.assertEqual(intake.extract(folder / "scan.png"), ("found", "OCR"))
        self.assertEqual(run.call_count, 2)
        self.assertEqual(run.call_args_list[1].args[0][-2:], ["--psm", "11"])

    def test_ocr_empty_twice_returns_empty_text(self):
        folder = scratch_directory(scan__png=b"\x89PNG")
        with mock.patch.object(intake.subprocess, "run", return_value=SimpleNamespace(stdout="")):
            self.assertEqual(intake.extract(folder / "scan.png"), ("", "OCR"))

    def test_path_with_spaces_and_dashes_is_passed_as_one_argument(self):
        folder = Path(tempfile.mkdtemp()) / "my scans"
        folder.mkdir()
        target = folder / "-scan one.png"
        target.write_bytes(b"x")
        with mock.patch.object(intake.subprocess, "run", return_value=SimpleNamespace(stdout="t")) as run:
            intake.extract(target)
        argument = run.call_args.args[0][1]
        self.assertEqual(argument, str(target.resolve()))
        self.assertTrue(Path(argument).is_absolute())

    @unittest.skipUnless(HAS_PYPDF, "pypdf not installed")
    def test_pdf_with_embedded_text(self):
        folder = scratch_directory(report__pdf=make_pdf("Complete tear of the ACL"))
        text, method = intake.extract(folder / "report.pdf")
        self.assertIn("Complete tear of the ACL", text)
        self.assertEqual(method, "pdf text")

    @unittest.skipUnless(HAS_PYPDF, "pypdf not installed")
    def test_pdf_suffix_is_matched_case_insensitively(self):
        folder = scratch_directory(REPORT__PDF=make_pdf("Complete tear of the ACL"))
        with mock.patch.object(intake.subprocess, "run") as run:
            text, method = intake.extract(folder / "REPORT.PDF")
        run.assert_not_called()  # an upper-case .PDF must never be sent to OCR
        self.assertEqual(method, "pdf text")
        self.assertIn("ACL", text)

    @unittest.skipUnless(HAS_PYPDF, "pypdf not installed")
    def test_pdf_text_flows_into_mri_evidence(self):
        folder = scratch_directory(report__pdf=make_pdf("No evidence of ACL tear. Medial meniscus tear."))
        text, _ = intake.extract(folder / "report.pdf")
        evidence, _ = mri(text)
        self.assertEqual((evidence["acl_tear"], evidence["meniscus_tear"]), ("negated", "confirmed"))

    @unittest.skipUnless(HAS_PYPDF, "pypdf not installed")
    def test_blank_pdf_returns_empty_text(self):
        from pypdf import PdfWriter
        writer = PdfWriter()
        writer.add_blank_page(width=100, height=100)
        folder = Path(tempfile.mkdtemp())
        with open(folder / "blank.pdf", "wb") as handle:
            writer.write(handle)
        self.assertEqual(intake.extract(folder / "blank.pdf")[0].strip(), "")

    @unittest.skipUnless(HAS_PYPDF, "pypdf not installed")
    def test_corrupt_and_empty_pdfs_raise_value_error(self):
        for content in (b"not a pdf", b"", b"%PDF-1.4\n garbage"):
            folder = scratch_directory(bad__pdf=content)
            with self.assertRaises(ValueError, msg=content):
                intake.extract(folder / "bad.pdf")

    @unittest.skipUnless(HAS_PYPDF, "pypdf not installed")
    def test_encrypted_pdf_is_reported_not_crashed(self):
        from pypdf import PdfWriter
        writer = PdfWriter()
        writer.add_blank_page(width=100, height=100)
        writer.encrypt("secret")
        folder = Path(tempfile.mkdtemp())
        with open(folder / "locked.pdf", "wb") as handle:
            writer.write(handle)
        issues = intake.run(folder, simulated=False)["documents"]["mri"]["issues"]
        self.assertTrue(issues)


class SiblingFileTests(unittest.TestCase):
    def test_an_unsupported_copy_of_an_input_gets_a_clear_review_reason(self):
        folder = scratch_directory(priya_pt_invoice__docx=b"PK", user_query__txt="hi")
        document = intake.run(folder, simulated=False)["documents"]["invoice"]
        reasons = [i for i in document["issues"] if "Unsupported file type '.docx'" in i]
        self.assertEqual(len(reasons), 1)
        self.assertIn("priya_pt_invoice.docx", reasons[0])
        self.assertIn("priya_pt_invoice.png", reasons[0])
        self.assertIn("Extraction failed", document["issues"][0])  # the missing PNG is reported too

    def test_every_unsupported_sibling_is_reported_separately(self):
        folder = scratch_directory(aarav_mri_report__docx=b"PK", aarav_mri_report__rtf=b"{", user_query__txt="hi")
        issues = intake.run(folder, simulated=False)["documents"]["mri"]["issues"]
        self.assertTrue(any("'.docx'" in i for i in issues))
        self.assertTrue(any("'.rtf'" in i for i in issues))

    def test_an_unsupported_sibling_does_not_stop_a_valid_input_being_read(self):
        folder = scratch_directory(user_query__txt="Please help", user_query__docx=b"PK")
        document = intake.run(folder, simulated=False)["documents"]["transcript"]
        self.assertEqual(document["text"], "Please help")
        self.assertEqual(document["method"], "text")
        self.assertTrue(any("'.docx'" in i for i in document["issues"]))

    def test_a_supported_but_unread_sibling_is_flagged_as_ignored(self):
        folder = scratch_directory(priya_pt_invoice__png=b"x", priya_pt_invoice__jpg=b"y", user_query__txt="hi")
        with mock.patch.object(intake.subprocess, "run", return_value=SimpleNamespace(stdout="Total INR 100")):
            issues = intake.run(folder, simulated=False)["documents"]["invoice"]["issues"]
        self.assertTrue(any("priya_pt_invoice.jpg" in i and "not read" in i for i in issues))

    def test_the_simulation_sidecar_is_not_reported_as_a_stray_file(self):
        result = intake.run(FIXTURES, simulated=True)
        for document in result["documents"].values():
            self.assertFalse([i for i in document["issues"] if "Unsupported" in i or "Another file" in i])

    def test_a_directory_with_unrelated_files_is_not_noisy(self):
        folder = scratch_directory(notes__docx=b"PK", user_query__txt="hi")
        for document in intake.run(folder, simulated=False)["documents"].values():
            self.assertFalse([i for i in document["issues"] if "notes" in i])

    def test_run_reports_an_unsupported_expected_file(self):
        with mock.patch.dict(intake.DOCUMENTS, {"scope.docx": "scope"}, clear=False):
            folder = scratch_directory(scope__docx=b"PK")
            document = intake.run(folder, simulated=False)["documents"]["scope"]
        self.assertEqual(len(document["issues"]), 1)
        self.assertIn("Unsupported file type '.docx'", document["issues"][0])
        self.assertNotIn("evidence", document)


# --------------------------------------------------------------------------
# Whole run
# --------------------------------------------------------------------------

class RunTests(unittest.TestCase):
    def test_simulation_never_calls_ocr(self):
        with mock.patch.object(intake.subprocess, "run") as run:
            result = intake.run(FIXTURES, simulated=True)
        run.assert_not_called()
        self.assertEqual(result["mode"], "simulation")

    def test_fixture_run(self):
        result = intake.run(FIXTURES, simulated=True)
        documents = result["documents"]
        self.assertEqual(result["status"], "needs_review")
        invoice_evidence = documents["invoice"]["evidence"]
        self.assertEqual(invoice_evidence["total_paise"], 3_000_000)
        self.assertEqual(invoice_evidence["total_source"], "Total due: INR 30,000")
        self.assertEqual(invoice_evidence["service_dates"], ["2026-11-04", "2026-11-11", "2026-11-18"])
        self.assertIsNone(invoice_evidence["invoice_date"])
        self.assertEqual(invoice_evidence["service_dates_status"], "resolved")
        self.assertEqual([l["amount_paise"] for l in documents["estimate"]["evidence"]["lines"]], [35_000_000, 10_000_000])
        self.assertEqual(documents["estimate"]["evidence"]["service_dates_status"], "unresolved")
        self.assertEqual(documents["mri"]["evidence"]["acl_tear"], "confirmed")
        self.assertEqual(documents["mri"]["evidence"]["meniscus_tear"], "confirmed")
        self.assertEqual(documents["transcript"]["method"], "text")
        self.assertEqual(documents["estimate"]["method"], "simulated transcription")
        self.assertEqual(documents["mri"]["issues"], [])
        self.assertEqual(documents["transcript"]["issues"], [])

    def test_fixture_review_reasons_cover_units_codes_and_the_missing_surgery_date(self):
        documents = intake.run(FIXTURES, simulated=True)["documents"]
        estimate_issues = " | ".join(documents["estimate"]["issues"])
        self.assertIn("Billed units are not stated for CPT 29888", estimate_issues)
        self.assertIn("Billed units are not stated for CPT 29881", estimate_issues)
        self.assertIn("No service date was read from the estimate", estimate_issues)
        invoice_issues = " | ".join(documents["invoice"]["issues"])
        self.assertIn("Billed units are not stated on the invoice", invoice_issues)
        self.assertIn("Confirm procedure codes", invoice_issues)

    def test_estimate_total_matches_the_scenario_billed_charges(self):
        scenario = json.loads((FIXTURES / "mock_insurers.json").read_text(encoding="utf-8"))
        extracted = intake.run(FIXTURES, simulated=True)["documents"]
        billed = {l["code"]: l["billed"] for l in scenario["lines"]}
        for line in extracted["estimate"]["evidence"]["lines"]:
            self.assertEqual(line["amount_paise"], int(billed[line["code"]]) * 100)
        self.assertEqual(extracted["invoice"]["evidence"]["total_paise"], int(billed["PT-AGGREGATE"]) * 100)

    def test_missing_directory_marks_every_document_failed(self):
        for simulated in (True, False):
            result = intake.run(Path(tempfile.gettempdir()) / "no-such-folder-xyz", simulated)
            self.assertEqual(result["status"], "needs_review")
            for document in result["documents"].values():
                self.assertIn("Extraction failed", document["issues"][0])
                self.assertNotIn("evidence", document)

    def test_missing_sidecar_in_simulation_is_reported(self):
        folder = scratch_directory(user_query__txt="hi")
        documents = intake.run(folder, simulated=True)["documents"]
        self.assertIn("Extraction failed", documents["mri"]["issues"][0])
        self.assertEqual(documents["transcript"]["issues"], [])

    def test_extraction_failures_do_not_leak_paths_or_text(self):
        folder = scratch_directory(user_query__txt=b"\xff\xfe\x00bad")
        issue = intake.run(folder, simulated=False)["documents"]["transcript"]["issues"][0]
        self.assertIn("UnicodeDecodeError", issue)
        self.assertNotIn(str(folder), issue)

    def test_blank_documents_are_flagged_for_every_role(self):
        folder = scratch_directory(aarav_mri_report__pdf__txt="  ", priya_pt_invoice__png__txt="\n",
                                   surgeon_estimate__jpg__txt="", user_query__txt=" ")
        result = intake.run(folder, simulated=True)
        for role, document in result["documents"].items():
            self.assertIn("No readable text", document["issues"][0], role)

    def test_ocr_errors_are_reported_per_document(self):
        folder = scratch_directory(priya_pt_invoice__png=b"x", surgeon_estimate__jpg=b"x", user_query__txt="hi")
        for error in (subprocess.CalledProcessError(1, "tesseract"), subprocess.TimeoutExpired("tesseract", 45),
                      FileNotFoundError("tesseract"), PermissionError("denied")):
            with mock.patch.object(intake.subprocess, "run", side_effect=error):
                documents = intake.run(folder, simulated=False)["documents"]
            self.assertIn("Extraction failed", documents["invoice"]["issues"][0], type(error).__name__)
            self.assertIn("Extraction failed", documents["estimate"]["issues"][0], type(error).__name__)
            self.assertEqual(documents["transcript"]["issues"], [])

    def test_output_is_json_serialisable(self):
        json.dumps(intake.run(FIXTURES, simulated=True))

    def test_source_text_is_included_in_the_output(self):
        # Documented behaviour: the JSON carries source text, so it must stay local.
        document = intake.run(FIXTURES, simulated=True)["documents"]["invoice"]
        self.assertIn("Priya Sen", document["text"])


class HandoffContractTests(unittest.TestCase):
    """What the COB handoff in the next step can rely on."""

    def evidence(self):
        return intake.run(FIXTURES, simulated=True)["documents"]

    def test_every_code_carries_an_explicit_boolean_confirmation(self):
        documents = self.evidence()
        entries = documents["invoice"]["evidence"]["procedure_candidates"] + documents["estimate"]["evidence"]["lines"]
        self.assertEqual(len(entries), 4)
        for entry in entries:
            self.assertIn("code_confirmed", entry)
            self.assertIsInstance(entry["code_confirmed"], bool)
            self.assertIn(entry["code_origin"], ("stated_in_document", "inferred_from_description"))

    def test_inferred_codes_are_never_confirmed(self):
        for candidate in self.evidence()["invoice"]["evidence"]["procedure_candidates"]:
            self.assertEqual(candidate["code_origin"], "inferred_from_description")
            self.assertIs(candidate["code_confirmed"], False)

    def test_codes_stated_in_the_estimate_are_marked_as_stated(self):
        for line in self.evidence()["estimate"]["evidence"]["lines"]:
            self.assertEqual((line["code_origin"], line["code_confirmed"]), ("stated_in_document", True))

    def test_confirmation_always_matches_the_origin(self):
        documents = self.evidence()
        entries = documents["invoice"]["evidence"]["procedure_candidates"] + documents["estimate"]["evidence"]["lines"]
        for entry in entries:
            self.assertEqual(entry["code_confirmed"], entry["code_origin"] == "stated_in_document")

    def test_intake_never_invents_a_service_id_or_issuer(self):
        documents = self.evidence()
        entries = documents["invoice"]["evidence"]["procedure_candidates"] + documents["estimate"]["evidence"]["lines"]
        for entry in entries:
            self.assertEqual((entry["service_id"], entry["service_id_source"]), (None, None))
        serialised = json.dumps(documents)
        self.assertNotIn('"service_id": "', serialised)

    def test_a_printed_invoice_number_is_not_turned_into_a_service_id(self):
        evidence, _ = invoice("Invoice No: INV-1042\nLine 1: Physical Therapy Evaluation\nTotal INR 100")
        self.assertEqual(evidence["procedure_candidates"][0]["service_id"], None)
        evidence, _ = estimate("Estimate No: EST-77\nCPT 29888 INR 3,50,000")
        self.assertEqual(evidence["lines"][0]["service_id"], None)

    def test_unresolved_items_are_never_in_the_usable_lists(self):
        evidence, _ = estimate("CPT 29888 INR 0\nCPT 29881 INR 1,00,000 and INR 90,000")
        self.assertEqual(evidence["lines"], [])
        self.assertEqual(len(evidence["unresolved_lines"]), 2)
        evidence, _ = invoice("Service dates: 04/11/2026\nTotal due: INR 0")
        self.assertEqual((evidence["service_dates"], evidence["total_paise"]), ([], None))


class CliTests(unittest.TestCase):
    def run_cli(self, *args):
        return subprocess.run([sys.executable, "-m", "duco.intake", *args], cwd=ROOT, capture_output=True,
                              text=True, encoding="utf-8")

    def test_simulated_run_prints_valid_json(self):
        done = self.run_cli("fixtures", "--simulate")
        self.assertEqual(done.returncode, 0, done.stderr)
        payload = json.loads(done.stdout)
        self.assertEqual(payload["documents"]["invoice"]["evidence"]["total_paise"], 3_000_000)

    def test_output_is_ascii_safe_for_legacy_consoles(self):
        done = subprocess.run([sys.executable, "-m", "duco.intake", "fixtures", "--simulate"], cwd=ROOT, capture_output=True)
        self.assertEqual(done.returncode, 0)
        done.stdout.decode("ascii")

    def test_missing_argument_exits_with_usage_error(self):
        self.assertEqual(self.run_cli().returncode, 2)

    def test_unknown_directory_still_returns_a_report(self):
        done = self.run_cli("no-such-dir")
        self.assertEqual(done.returncode, 0)
        self.assertEqual(json.loads(done.stdout)["status"], "needs_review")


if __name__ == "__main__":
    unittest.main()
