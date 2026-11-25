"""Tests for cross-checking OCR reads, and for reading real PNG, JPG and PDF files.

The cross-check logic needs no OCR engine. The real-file tests need Pillow and Tesseract and are skipped without them.
"""

import importlib.util
import hashlib
import json
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))

from support import FIXTURES, R  # noqa: E402
from duco import intake, synthetic  # noqa: E402
from duco.workflow import Workflow  # noqa: E402

HAS_PILLOW = importlib.util.find_spec("PIL") is not None
HAS_PYPDF = importlib.util.find_spec("pypdf") is not None
HAS_TESSERACT = Path(intake.tesseract_command()).is_file() or bool(shutil.which(intake.tesseract_command()))
REAL = unittest.skipUnless(HAS_PILLOW and HAS_TESSERACT and HAS_PYPDF, "needs Pillow, pypdf and Tesseract")

INVOICE = (FIXTURES / "priya_pt_invoice.png.txt").read_text(encoding="utf-8")
ESTIMATE = (FIXTURES / "surgeon_estimate.jpg.txt").read_text(encoding="utf-8")
MRI = (FIXTURES / "aarav_mri_report.pdf.txt").read_text(encoding="utf-8")
GOOD_DATES = ["2026-11-04", "2026-11-11", "2026-11-18"]


def evidence(role, text):
    issues = []
    ev = {"invoice": intake.invoice_evidence, "estimate": intake.estimate_evidence, "mri": intake.mri_evidence}[role](text, issues)
    ev["patient"] = intake.patient_evidence(text, issues, role)
    return ev


def check(role, primary, enhanced, binary):
    """Cross-check three reads of one document. Returns (evidence kept, issues, agreement)."""
    issues = []
    main = evidence(role, primary)
    alternates = {"enhanced": evidence(role, enhanced) if enhanced.strip() else None,
                  "binary": evidence(role, binary) if binary.strip() else None}
    agreement = intake.cross_check_ocr(role, role, main, alternates, issues)
    return main, issues, agreement


class AgreementTests(unittest.TestCase):
    def test_a_value_is_released_only_when_two_reads_agree_and_none_contradicts(self):
        agree = intake._agreement
        self.assertEqual(agree({"a": 5, "b": 5, "c": 5}), ("agree", 5))
        self.assertEqual(agree({"a": 5, "b": 5, "c": None}), ("agree", 5))
        self.assertEqual(agree({"a": 5, "b": None, "c": None}), ("single", 5))
        self.assertEqual(agree({"a": 5, "b": 6, "c": 5})[0], "conflict")  # two against one is still a conflict
        self.assertEqual(agree({"a": None, "b": None, "c": None}), ("none", None))
        self.assertEqual(agree({"a": (), "b": "", "c": []}), ("none", None))
        self.assertEqual(agree({"a": 5, "b": 6})[0], "conflict")

    def test_zero_is_a_value_not_an_empty_read(self):
        self.assertEqual(intake._agreement({"a": 0, "b": 0, "c": None}), ("agree", 0))
        self.assertEqual(intake._agreement({"a": 0, "b": 1})[0], "conflict")


class CrossCheckTests(unittest.TestCase):
    def test_three_agreeing_reads_change_nothing(self):
        ev, issues, agreement = check("invoice", INVOICE, INVOICE, INVOICE)
        self.assertEqual((ev["total_paise"], ev["service_dates"], ev["patient"]["name"]), (3_000_000, GOOD_DATES, "Priya Sen"))
        self.assertEqual((agreement["conflicts"], agreement["unverified"]), ([], []))
        self.assertFalse([i for i in issues if "OCR" in i])

    def test_a_misread_total_that_looks_valid_is_not_released(self):
        wrong = INVOICE.replace("INR 30,000", "INR 36,000")
        ev, issues, agreement = check("invoice", wrong, INVOICE, INVOICE)
        self.assertIsNone(ev["total_paise"])
        self.assertIsNone(ev["total_source"])
        self.assertIn("total", agreement["conflicts"])
        self.assertTrue(any("disagree about the invoice total" in i and "3600000" in i and "3000000" in i for i in issues))

    def test_two_reads_that_agree_do_not_outvote_a_contradicting_third(self):
        wrong = INVOICE.replace("INR 30,000", "INR 36,000")
        for primary, enhanced, binary in ((wrong, wrong, INVOICE), (INVOICE, wrong, wrong), (wrong, INVOICE, wrong)):
            ev, _, agreement = check("invoice", primary, enhanced, binary)
            self.assertIsNone(ev["total_paise"])
            self.assertIn("total", agreement["conflicts"])

    def test_a_misread_date_clears_all_the_service_dates_and_says_so(self):
        wrong = INVOICE.replace("2026-11-11", "2028-11-11")
        ev, issues, agreement = check("invoice", wrong, INVOICE, INVOICE)
        self.assertEqual((ev["service_dates"], ev["service_ranges"], ev["service_dates_status"]), ([], [], "unresolved"))
        self.assertIn("service", agreement["conflicts"])
        self.assertTrue(any("disagree about the service dates" in i for i in issues))
        self.assertTrue(any("OCR reads disagree" in u["raw"] for u in ev["unresolved_dates"]))

    def test_a_field_only_one_read_found_is_unverified_and_cleared(self):
        ev, issues, agreement = check("invoice", INVOICE, "Physical Therapy Invoice\n", "")
        self.assertIsNone(ev["total_paise"])
        self.assertEqual(ev["service_dates"], [])
        self.assertIn("total", agreement["unverified"])
        self.assertIn("service", agreement["unverified"])
        self.assertTrue(any("Only one OCR read" in i for i in issues))

    def test_a_read_that_found_nothing_is_not_a_contradiction(self):
        """One read dropping the dates line must not cancel two reads that agree on them."""
        no_dates = INVOICE.replace("Service dates: 2026-11-04, 2026-11-11, 2026-11-18\n", "")
        ev, issues, agreement = check("invoice", INVOICE, no_dates, INVOICE)
        self.assertEqual(ev["service_dates"], GOOD_DATES)
        self.assertEqual(agreement["conflicts"], [])
        ev, issues, agreement = check("invoice", no_dates, INVOICE, INVOICE)  # the primary read is the one that dropped it
        self.assertEqual(agreement["conflicts"], [])

    def test_a_field_found_by_two_of_three_reads_is_kept(self):
        ev, issues, agreement = check("invoice", INVOICE, INVOICE, "")
        self.assertEqual((ev["total_paise"], ev["service_dates"]), (3_000_000, GOOD_DATES))
        self.assertEqual(agreement["conflicts"], [])

    def test_each_field_is_judged_on_its_own(self):
        wrong = INVOICE.replace("2026-11-11", "2028-11-11")
        ev, _, _ = check("invoice", wrong, wrong.replace("2028-11-11", "2026-11-11"), INVOICE)
        self.assertEqual(ev["total_paise"], 3_000_000)  # the total agreed, so it survives the date conflict
        self.assertEqual(ev["patient"]["name"], "Priya Sen")
        self.assertEqual(ev["service_dates"], [])

    def test_a_patient_name_the_reads_disagree_on_is_not_released(self):
        ev, issues, agreement = check("invoice", INVOICE.replace("Priya Sen", "Priya Sem"), INVOICE, INVOICE)
        self.assertIsNone(ev["patient"]["name"])
        self.assertEqual(ev["patient"]["source"], "Patient: Priya Sem")  # what was printed is still shown
        self.assertIn("patient", agreement["conflicts"])
        self.assertTrue(any("patient name" in i for i in issues))

    def test_names_are_compared_without_case_or_spacing(self):
        ev, _, agreement = check("invoice", INVOICE, INVOICE.replace("Priya Sen", "PRIYA  SEN"), INVOICE)
        self.assertEqual(agreement["conflicts"], [])
        self.assertEqual(ev["patient"]["name"], "Priya Sen")

    def test_an_estimate_line_is_released_only_when_two_reads_give_the_same_amount(self):
        wrong = ESTIMATE.replace("INR 3,50,000", "INR 3,56,000")
        ev, issues, agreement = check("estimate", wrong, ESTIMATE, ESTIMATE)
        self.assertEqual([l["code"] for l in ev["lines"]], ["29881"])
        self.assertEqual([u["reason"] for u in ev["unresolved_lines"]], ["the OCR reads disagree about this line"])
        self.assertTrue(any("disagree about CPT 29888" in i for i in issues))
        self.assertEqual(agreement["conflicts"], ["line 3"])

    def test_a_misread_procedure_code_leaves_the_line_unconfirmed(self):
        wrong = ESTIMATE.replace("CPT 29888", "CPT 29688")
        ev, _, _ = check("estimate", wrong, ESTIMATE, ESTIMATE)
        self.assertEqual([l["code"] for l in ev["lines"]], ["29881"])  # 29688 was found by one read only

    def test_a_line_found_by_one_read_only_is_unresolved(self):
        ev, issues, agreement = check("estimate", ESTIMATE, "Surgical estimate\n", "")
        self.assertEqual(ev["lines"], [])
        self.assertEqual(len(ev["unresolved_lines"]), 2)
        self.assertTrue(any("do not confirm CPT 29888" in i for i in issues))
        self.assertEqual(sorted(agreement["unverified"]), ["line 3", "line 4", "patient"])  # the name was found once, too
        self.assertIsNone(ev["patient"]["name"])

    def test_agreeing_estimate_reads_keep_both_lines(self):
        ev, _, _ = check("estimate", ESTIMATE, ESTIMATE, ESTIMATE)
        self.assertEqual([(l["code"], l["amount_paise"]) for l in ev["lines"]], [("29888", 35_000_000), ("29881", 10_000_000)])

    def test_a_printed_name_that_could_not_be_read_reliably_says_so_when_the_claim_is_built(self):
        """Not 'the document names no patient': a name is there, but it cannot be trusted."""
        from duco.handoff import build_claim
        from duco.insurers import MockInsurerAPI
        result = intake.run(FIXTURES, simulated=True)
        result["documents"]["invoice"]["evidence"]["patient"] = {"name": None, "source": "Patient: Priya Sem"}
        handoff = build_claim(result, MockInsurerAPI.from_file(FIXTURES / "insurer_data.json"))
        reasons = [r for h in handoff.held_inputs if h.source == "invoice" and h.subject == "patient" for r in h.reasons]
        self.assertEqual(reasons, ["The patient name could not be read reliably, so the document cannot be matched to a member."])
        result["documents"]["invoice"]["evidence"]["patient"] = {"name": None, "source": None}
        handoff = build_claim(result, MockInsurerAPI.from_file(FIXTURES / "insurer_data.json"))
        reasons = [r for h in handoff.held_inputs if h.source == "invoice" and h.subject == "patient" for r in h.reasons]
        self.assertEqual(reasons, ["The document does not name a single patient, so it cannot be matched to a member."])

    def test_an_mri_finding_the_reads_disagree_on_becomes_uncertain(self):
        flipped = MRI.replace("Complete tear of the anterior cruciate ligament (ACL).", "No evidence of ACL tear.")
        ev, issues, agreement = check("mri", MRI, flipped, MRI)
        self.assertEqual(ev["acl_tear"], "uncertain")
        self.assertEqual(ev["meniscus_tear"], "confirmed")  # the other finding is unaffected
        self.assertIn("acl", agreement["conflicts"])
        self.assertTrue(any("disagree about the ACL finding" in i for i in issues))

    def test_an_mri_finding_only_one_read_found_is_uncertain(self):
        ev, _, agreement = check("mri", MRI, "MRI knee report\nPatient: Aarav Sen\nMedial meniscus tear.\n", "")
        # the ACL line appears in one read only, but the meniscus line appears in two (the first read and the second)
        self.assertEqual((ev["acl_tear"], ev["meniscus_tear"]), ("uncertain", "confirmed"))
        self.assertIn("acl", agreement["unverified"])
        self.assertNotIn("meniscus", agreement["unverified"] + agreement["conflicts"])

    def test_agreeing_mri_reads_change_nothing(self):
        ev, _, agreement = check("mri", MRI, MRI, MRI)
        self.assertEqual((ev["acl_tear"], ev["meniscus_tear"]), ("confirmed", "confirmed"))
        self.assertEqual((agreement["conflicts"], agreement["unverified"]), ([], []))

    def test_a_procedure_description_not_shown_by_every_read_gives_no_candidate(self):
        other = INVOICE.replace("Physical Therapy Evaluation and Therapeutic Exercise", "Physical Therapy Evaluation")
        ev, issues, agreement = check("invoice", INVOICE, other, other)
        self.assertEqual([c["code"] for c in ev["procedure_candidates"]], ["97161"])
        self.assertIn("candidates", agreement["conflicts"])

    def test_the_cross_check_never_creates_evidence(self):
        ev, _, _ = check("invoice", "", "", "")
        ev2 = evidence("invoice", "")
        self.assertEqual((ev["total_paise"], ev["service_dates"]), (ev2["total_paise"], ev2["service_dates"]))

    def test_a_missing_third_read_leaves_two_that_must_agree(self):
        ev, _, _ = check("invoice", INVOICE, INVOICE, "")
        self.assertEqual(ev["total_paise"], 3_000_000)
        ev, _, _ = check("invoice", INVOICE, "", "")
        self.assertIsNone(ev["total_paise"])


class RunIntegrationTests(unittest.TestCase):
    """intake.run with a mocked OCR engine, so the wiring is tested without Tesseract."""

    def folder(self):
        folder = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, folder, True)
        for name in ("priya_pt_invoice.png", "surgeon_estimate.jpg"):
            (folder / name).write_bytes(b"not really an image")
        (folder / "aarav_mri_report.pdf.txt").write_text(MRI, encoding="utf-8")
        (folder / "user_query.txt").write_text("Which plan pays first?", encoding="utf-8")
        return folder

    def patched(self, reads):
        """Primary read from `extract`, the other two from `ocr_alternates`."""
        def fake_extract(path):
            if path.suffix == ".txt":
                return path.read_text(encoding="utf-8"), "text"
            if path.suffix == ".pdf":
                return MRI, "pdf text"  # a text PDF is read directly
            return reads[path.name][0], "OCR"
        return (mock.patch.object(intake, "extract", fake_extract),
                mock.patch.object(intake, "ocr_alternates", lambda path: dict(zip(("enhanced", "binary"), reads[path.name][1:]))))

    def test_the_wiring_cross_checks_every_scanned_document(self):
        reads = {"priya_pt_invoice.png": (INVOICE.replace("2026-11-11", "2028-11-11"), INVOICE, INVOICE),
                 "surgeon_estimate.jpg": (ESTIMATE, ESTIMATE, ESTIMATE)}
        a, b = self.patched(reads)
        with a, b:
            result = intake.run(self.folder(), simulated=False)
        invoice = result["documents"]["invoice"]
        self.assertEqual(invoice["evidence"]["service_dates"], [])
        self.assertEqual(invoice["ocr_agreement"]["conflicts"], ["service"])
        self.assertEqual(sorted(invoice["ocr_reads"]), ["binary", "default", "enhanced"])
        self.assertEqual(len(result["documents"]["estimate"]["evidence"]["lines"]), 2)
        self.assertIsNone(result["documents"]["mri"].get("ocr_agreement"))  # text read directly: nothing to cross-check
        self.assertEqual(result["status"], "needs_review")

    def test_text_and_pdf_inputs_are_never_cross_checked(self):
        result = intake.run(FIXTURES, simulated=True)
        for document in result["documents"].values():
            self.assertNotIn("ocr_agreement", document)

    def test_a_scan_that_cannot_be_read_a_second_time_is_not_used_at_all(self):
        def fail(path):
            raise ImportError("No module named 'PIL'")
        a, _ = self.patched({"priya_pt_invoice.png": (INVOICE,) * 3, "surgeon_estimate.jpg": (ESTIMATE,) * 3})
        with a, mock.patch.object(intake, "ocr_alternates", fail):
            result = intake.run(self.folder(), simulated=False)
        for role in ("invoice", "estimate"):
            document = result["documents"][role]
            self.assertNotIn("evidence", document)
            self.assertIn("could not be cross-checked", document["issues"][0])
            self.assertIn("Install Pillow", document["issues"][0])

    def test_an_ocr_engine_error_on_the_extra_reads_also_discards_the_scan(self):
        import subprocess
        a, _ = self.patched({"priya_pt_invoice.png": (INVOICE,) * 3, "surgeon_estimate.jpg": (ESTIMATE,) * 3})
        with a, mock.patch.object(intake, "ocr_alternates", mock.Mock(side_effect=subprocess.TimeoutExpired("tesseract", 45))):
            result = intake.run(self.folder(), simulated=False)
        self.assertNotIn("evidence", result["documents"]["invoice"])
        self.assertIn("TimeoutExpired", result["documents"]["invoice"]["issues"][0])

    def test_a_blank_scan_is_reported_not_cross_checked(self):
        a, b = self.patched({"priya_pt_invoice.png": ("", "", ""), "surgeon_estimate.jpg": ("  ", "", "")})
        with a, b:
            result = intake.run(self.folder(), simulated=False)
        self.assertIn("No readable text", result["documents"]["invoice"]["issues"][0])
        self.assertNotIn("ocr_agreement", result["documents"]["invoice"])

    def test_the_tesseract_location_can_be_configured(self):
        with mock.patch.dict("os.environ", {"TESSERACT_CMD": r"D:\tools\tesseract.exe"}):
            self.assertEqual(intake.tesseract_command(), r"D:\tools\tesseract.exe")
        with mock.patch.dict("os.environ", {}, clear=False) as env:
            env.pop("TESSERACT_CMD", None)
            with mock.patch.object(intake.shutil, "which", return_value=r"C:\bin\tesseract.exe"):
                self.assertEqual(intake.tesseract_command(), r"C:\bin\tesseract.exe")


@unittest.skipUnless(HAS_PILLOW, "needs Pillow")
class SyntheticInputTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.root, True)

    def read(self, folder):
        return {p.name: p.read_bytes() for p in sorted(Path(folder).iterdir())}

    def test_the_same_arguments_give_the_same_bytes(self):
        synthetic.write_inputs(self.root / "a", synthetic.MODERATE, 4)
        synthetic.write_inputs(self.root / "b", synthetic.MODERATE, 4)
        self.assertEqual(self.read(self.root / "a"), self.read(self.root / "b"))

    def test_a_different_seed_gives_different_noise(self):
        synthetic.write_inputs(self.root / "a", synthetic.MODERATE, 4)
        synthetic.write_inputs(self.root / "b", synthetic.MODERATE, 5)
        a, b = self.read(self.root / "a"), self.read(self.root / "b")
        self.assertNotEqual(a["priya_pt_invoice.png"], b["priya_pt_invoice.png"])
        self.assertEqual(a["aarav_mri_report.pdf"], b["aarav_mri_report.pdf"])  # only the images are degraded

    def test_the_files_are_real_images_a_text_pdf_and_the_message(self):
        synthetic.write_inputs(self.root, None)
        from PIL import Image
        with Image.open(self.root / "priya_pt_invoice.png") as png, Image.open(self.root / "surgeon_estimate.jpg") as jpg:
            self.assertEqual((png.format, jpg.format), ("PNG", "JPEG"))
        self.assertTrue((self.root / "aarav_mri_report.pdf").read_bytes().startswith(b"%PDF-"))
        self.assertEqual((self.root / "user_query.txt").read_text(encoding="utf-8"), (FIXTURES / "user_query.txt").read_text(encoding="utf-8"))

    @unittest.skipUnless(importlib.util.find_spec("pypdf"), "needs pypdf")
    def test_the_pdf_has_selectable_text(self):
        synthetic.write_inputs(self.root, None)
        text, method = intake.extract(self.root / "aarav_mri_report.pdf")
        self.assertEqual(method, "pdf text")
        self.assertIn("Complete tear of the anterior cruciate ligament (ACL).", text)
        self.assertIn("Patient: Aarav Sen", text)

    def test_degrading_makes_the_image_smaller_and_different(self):
        clean = synthetic.render_text_image(INVOICE)
        worse = synthetic.degrade(clean, 1, **synthetic.SEVERE)
        self.assertNotEqual(clean.tobytes(), worse.tobytes())
        self.assertLess(worse.width * worse.height, clean.width * clean.height * 2)

    def test_special_characters_in_pdf_text_are_escaped(self):
        data = synthetic.text_pdf(["Total (due) \\ INR 30,000"])
        self.assertIn(b"\\(due\\)", data)
        self.assertTrue(data.startswith(b"%PDF-1.4"))

    def test_the_command_line_writes_the_files(self):
        import subprocess
        done = subprocess.run([sys.executable, "-m", "duco.synthetic", str(self.root / "cli"), "--noisy", "--seed", "4"],
                              cwd=Path(__file__).resolve().parent.parent, capture_output=True, text=True)
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(len(done.stdout.split()), 4)
        self.assertTrue((self.root / "cli" / "priya_pt_invoice.png").is_file())


@REAL
class RealScanTests(unittest.TestCase):
    def test_marked_note_is_separate_from_the_billed_total(self):
        from datetime import date
        from PIL import Image, ImageDraw
        from duco.handoff import AssumedDate, HandoffOptions
        from duco.insurers import MockInsurerAPI
        from duco.pipeline import run_pipeline
        from duco.outputs import build_outputs

        folder = self.root / "billing-note-template"
        synthetic.write_inputs(folder, note_template=True)
        path = folder / "priya_pt_invoice.png"
        layout = folder / "priya_pt_invoice.note.json"
        box = json.loads(layout.read_text())["box"]
        with Image.open(path) as original:
            blank = original.copy()
        for note, status in (("", "blank"), ("Payment pending", "payment_pending"),
                             ("INR 5,000 received", "needs_review"), ("scribble", "needs_review")):
            with self.subTest(note=note):
                image = blank.copy()
                draw = ImageDraw.Draw(image)
                x, y = box[0] + 12, box[1] + 12
                if note == "scribble":
                    draw.line([(x, y+20), (x+11, y), (x+18, y+29), (x+25, y+5)], fill=0, width=3)
                elif note:
                    draw.text((x, y), note, font=synthetic._font(36), fill=0)
                image.save(path)
                evidence = intake.run(folder)
                invoice = evidence["documents"]["invoice"]["evidence"]
                self.assertEqual(invoice["total_paise"], 3_000_000)
                self.assertEqual(invoice["billing_note"]["status"], status)
                options = HandoffOptions(surgery_date=AssumedDate(date(2026,12,15), date(2026,12,1), date(2026,12,31), "test"))
                result = run_pipeline(evidence, MockInsurerAPI.from_file(FIXTURES / "insurer_data.json"), options)
                _, outputs = build_outputs(result)
                self.assertIn("₹19,000", outputs["response"])
                if status == "needs_review":
                    self.assertIn("billing note", outputs["response"])
                    self.assertNotIn("₹3,100", outputs["response"])
                    self.assertEqual(result.status, "hold")
                else:
                    self.assertIn("₹3,100", outputs["response"])
        spec = json.loads(layout.read_text())
        review = {"box": box, "image_sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
                  "reviewer": "fixture reviewer", "text": "Payment Pending"}
        spec["review"] = review
        for transcription, expected in (("Payment Pending", "payment_pending"), ("INR 5,000 received", "needs_review")):
            review["text"] = transcription
            layout.write_text(json.dumps(spec))
            note = intake.run(folder)["documents"]["invoice"]["evidence"]["billing_note"]
            self.assertEqual((note["status"], note["origin"], note["text"]), (expected, "reviewed_transcription", transcription))
        review["image_sha256"] = "0" * 64
        layout.write_text(json.dumps(spec))
        self.assertNotIn("evidence", intake.run(folder)["documents"]["invoice"])
        layout.write_text("{}")
        invoice = intake.run(folder)["documents"]["invoice"]
        self.assertNotIn("evidence", invoice)
        self.assertIn("coordinates", invoice["issues"][0])

    """Real Tesseract on real PNG, JPG and PDF files."""

    @classmethod
    def setUpClass(cls):
        cls.root = Path(tempfile.mkdtemp())
        cls.clean = cls.root / "clean"
        synthetic.write_inputs(cls.clean, None)
        cls.clean_result = intake.run(cls.clean, simulated=False)

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.root, ignore_errors=True)

    def test_clean_scans_are_read_correctly_and_every_read_agrees(self):
        documents = self.clean_result["documents"]
        invoice, estimate = documents["invoice"], documents["estimate"]
        self.assertEqual(invoice["method"], "OCR")
        self.assertEqual((invoice["evidence"]["total_paise"], invoice["evidence"]["service_dates"], invoice["evidence"]["patient"]["name"]),
                         (3_000_000, GOOD_DATES, "Priya Sen"))
        self.assertEqual([(l["code"], l["amount_paise"]) for l in estimate["evidence"]["lines"]],
                         [("29888", 35_000_000), ("29881", 10_000_000)])
        self.assertEqual(estimate["evidence"]["patient"]["name"], "Aarav Sen")
        for document in (invoice, estimate):
            self.assertEqual((document["ocr_agreement"]["conflicts"], document["ocr_agreement"]["unverified"]), ([], []))
            self.assertEqual(len(document["ocr_reads"]), 3)

    def test_the_pdf_is_read_as_text_and_the_message_as_text(self):
        documents = self.clean_result["documents"]
        self.assertEqual((documents["mri"]["method"], documents["transcript"]["method"]), ("pdf text", "text"))
        self.assertEqual((documents["mri"]["evidence"]["acl_tear"], documents["mri"]["evidence"]["meniscus_tear"]), ("confirmed", "confirmed"))

    def test_the_only_review_items_for_clean_scans_are_the_genuine_ones(self):
        issues = " | ".join(i for d in self.clean_result["documents"].values() for i in d["issues"])
        self.assertIn("units are not stated", issues)
        self.assertIn("No service date was read from the estimate", issues)
        self.assertNotIn("OCR reads", issues)
        self.assertNotIn("unverified", issues)

    def test_clean_scans_give_the_same_evidence_as_the_text_fixtures(self):
        simulated = intake.run(FIXTURES, simulated=True)["documents"]
        for role in ("invoice", "estimate", "mri"):
            real, ref = self.clean_result["documents"][role]["evidence"], simulated[role]["evidence"]
            if role == "invoice":
                self.assertEqual((real["total_paise"], real["service_dates"]), (ref["total_paise"], ref["service_dates"]))
            elif role == "estimate":
                self.assertEqual([(l["code"], l["amount_paise"]) for l in real["lines"]], [(l["code"], l["amount_paise"]) for l in ref["lines"]])
            else:
                self.assertEqual((real["acl_tear"], real["meniscus_tear"]), (ref["acl_tear"], ref["meniscus_tear"]))

    def test_a_degraded_scan_never_releases_a_wrong_value(self):
        """The seeds are ones where a single OCR read gets a date, total, code or name wrong."""
        for name, settings, seed in (("MODERATE", synthetic.MODERATE, 4), ("MODERATE", synthetic.MODERATE, 24),
                                     ("MILD", synthetic.MILD, 23), ("MODERATE", synthetic.MODERATE, 11)):
            folder = self.root / f"{name}_{seed}"
            synthetic.write_inputs(folder, settings, seed)
            documents = intake.run(folder, simulated=False)["documents"]
            invoice = documents["invoice"].get("evidence") or {}
            self.assertIn(invoice.get("total_paise"), (None, 3_000_000), (name, seed))
            self.assertTrue(set(invoice.get("service_dates", [])) <= set(GOOD_DATES), (name, seed, invoice.get("service_dates")))
            self.assertIn((invoice.get("patient") or {}).get("name"), (None, "Priya Sen"), (name, seed))
            estimate = documents["estimate"].get("evidence") or {}
            for line in estimate.get("lines", []):
                self.assertIn((line["code"], line["amount_paise"]), (("29888", 35_000_000), ("29881", 10_000_000)), (name, seed))
            self.assertIn((estimate.get("patient") or {}).get("name"), (None, "Aarav Sen"), (name, seed))

    def test_a_scan_where_one_read_is_wrong_is_flagged_not_trusted(self):
        folder = self.root / "caught"
        synthetic.write_inputs(folder, synthetic.MODERATE, 4)
        invoice = intake.run(folder, simulated=False)["documents"]["invoice"]
        self.assertTrue(invoice["ocr_agreement"]["conflicts"] or invoice["ocr_agreement"]["unverified"])
        self.assertEqual(invoice["evidence"]["service_dates"], [])
        self.assertTrue(any("OCR read" in i for i in invoice["issues"]))

    def test_the_full_workflow_on_a_noisy_scan_holds_and_names_what_it_could_not_use(self):
        folder = self.root / "noisy"
        synthetic.write_inputs(folder, synthetic.MODERATE, 4)
        out = self.root / "noisy_out"
        flow = Workflow(self.root / "noisy_state", synthesizer=lambda s, p: (p.write_bytes(b"x" * 2000), p)[1])
        from datetime import date
        from duco.handoff import AssumedDate
        from duco.workflow import Supply
        status = flow.start(folder, insurer_data=FIXTURES / "insurer_data.json", out=out,
                            supply=Supply(surgery_date=AssumedDate(date(2026, 12, 15), date(2026, 12, 1), date(2026, 12, 31), "test")))
        self.assertEqual((status.status, status.result_status), ("complete", "hold"))
        response = (out / "response.md").read_text(encoding="utf-8")
        self.assertIn("## Documents I could not use", response)
        self.assertIn("I could not use the invoice", response)
        self.assertIn("ON HOLD", response)
        for text in (out / "payment_breakdown.md", out / "response.md", out / "briefing_transcript.txt"):
            body = text.read_text(encoding="utf-8")
            for wrong in ("₹36,000", "₹4,00,000", "2028-11"):
                self.assertNotIn(wrong, body, text.name)
        self.assertFalse(list((out / "letters").glob("preauth_*")))

    def test_the_full_workflow_on_clean_scans_matches_the_text_baseline(self):
        out = self.root / "clean_out"
        flow = Workflow(self.root / "clean_state", synthesizer=lambda s, p: (p.write_bytes(b"x" * 2000), p)[1])
        from datetime import date
        from duco.handoff import AssumedDate
        from duco.workflow import Supply
        status = flow.start(self.clean, insurer_data=FIXTURES / "insurer_data.json", out=out,
                            supply=Supply(surgery_date=AssumedDate(date(2026, 12, 15), date(2026, 12, 1), date(2026, 12, 31), "test")))
        self.assertEqual((status.status, status.result_status), ("complete", "conditional_estimate"))
        breakdown = (out / "payment_breakdown.md").read_text(encoding="utf-8")
        self.assertIn("**you pay ₹19,000**", breakdown)
        self.assertIn("**you pay ₹3,100**", breakdown)
        self.assertEqual(len(list((out / "letters").glob("preauth_*"))), 2)

    def test_a_png_that_is_not_an_image_is_reported_not_trusted(self):
        folder = self.root / "broken"
        synthetic.write_inputs(folder, None)
        (folder / "priya_pt_invoice.png").write_bytes(b"this is not a png")
        invoice = intake.run(folder, simulated=False)["documents"]["invoice"]
        self.assertNotIn("evidence", invoice)
        self.assertTrue(invoice["issues"])


if __name__ == "__main__":
    unittest.main()
