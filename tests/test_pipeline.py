"""Tests for the insurer API layer, the intake-to-engine handoff, the validator and the pipeline."""

import copy
import json
import os
import random
import subprocess
import sys
import tempfile
import unittest
from dataclasses import replace
from datetime import date
from fractions import Fraction
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from support import FIXTURES, R, ClaimLine, mini  # noqa: E402
from duco import intake, pipeline  # noqa: E402
from duco.cob import CONDITIONAL, FINAL, HOLD, Ledger, NotFinal, evaluate  # noqa: E402
from duco.handoff import AssumedDate, HandoffOptions, build_claim  # noqa: E402
from duco.insurers import InsurerError, InsurerTimeout, MockInsurerAPI, normalise_name  # noqa: E402
from duco.mock_data import load_request  # noqa: E402
from duco.pipeline import run_pipeline  # noqa: E402
from duco.validate import validate  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent
INSURER_DATA = json.loads((FIXTURES / "insurer_data.json").read_text(encoding="utf-8"))
SIDECARS = {
    "invoice": "priya_pt_invoice.png.txt", "mri": "aarav_mri_report.pdf.txt",
    "estimate": "surgeon_estimate.jpg.txt", "transcript": "user_query.txt",
}
DOCS = {role: (FIXTURES / name).read_text(encoding="utf-8") for role, name in SIDECARS.items()}
AARAV, PRIYA = "MBR-1001", "MBR-1002"
ASSUME = AssumedDate(date(2026, 12, 15), date(2026, 12, 1), date(2026, 12, 31), "test assumption")
WITH_ASSUMPTION = HandoffOptions(surgery_date=ASSUME)


def intake_for(drop=(), **overrides):
    texts = dict(DOCS, **overrides)
    folder = Path(tempfile.mkdtemp())
    for role, name in SIDECARS.items():
        if role not in drop:
            (folder / name).write_text(texts[role], encoding="utf-8")
    return intake.run(folder, simulated=True)


def api_for(mutate=None):
    data = copy.deepcopy(INSURER_DATA)
    if mutate:
        mutate(data)
    return MockInsurerAPI(data)


def run(options=WITH_ASSUMPTION, mutate=None, drop=(), api=None, **docs):
    return run_pipeline(intake_for(drop, **docs), api or api_for(mutate), options)


def by_code(result):
    return {r.code: r for r in result.evaluation.lines}


def row(data, section, **match):
    found = [r for r in data[section] if all(r.get(k) == v for k, v in match.items())]
    assert len(found) == 1, (section, match, found)
    return found[0]


def figures(line):
    return line.primary.payment, line.secondary.payment, line.patient


def estimate_with(*extra_lines, replace_lines=None):
    text = DOCS["estimate"]
    if replace_lines is not None:
        text = "Surgical estimate\nPatient: Aarav Sen\n" + "\n".join(replace_lines) + "\n"
    return text + "\n".join(extra_lines) + ("\n" if extra_lines else "")


class BaselineEndToEndTests(unittest.TestCase):
    def setUp(self):
        self.result = run()

    def test_figures_match_the_baseline_and_are_validated(self):
        result = self.result
        self.assertEqual((result.status, result.validated), (CONDITIONAL, True))
        lines = by_code(result)
        self.assertEqual(figures(lines["29888"]), (248_000 * R, 64_800 * R, 17_200 * R))
        self.assertEqual(figures(lines["29881"]), (72_000 * R, 16_200 * R, 1_800 * R))
        self.assertEqual(figures(lines["PT-AGGREGATE"]), (22_500 * R, 4_400 * R, 3_100 * R))
        totals = result.evaluation.totals
        self.assertEqual(totals[AARAV]["patient"], 19_000 * R)
        self.assertEqual(totals[AARAV]["secondary"], 81_000 * R)
        self.assertEqual(totals[PRIYA]["patient"], 3_100 * R)
        self.assertEqual(result.names, {AARAV: "Aarav Sen", PRIYA: "Priya Sen"})

    def test_plan_order_is_derived_from_enrollments(self):
        lines = by_code(self.result)
        self.assertEqual((lines["29888"].primary.plan, lines["29888"].secondary.plan), ("B", "A"))
        self.assertEqual((lines["PT-AGGREGATE"].primary.plan, lines["PT-AGGREGATE"].secondary.plan), ("A", "B"))

    def test_the_two_data_paths_agree(self):
        direct = {r.code: r for r in evaluate(load_request(FIXTURES / "mock_insurers.json")).lines}
        for code, line in by_code(self.result).items():
            self.assertEqual(figures(line), figures(direct[code]), code)
            self.assertEqual((line.primary.deductible_closing, line.secondary.limit_closing),
                             (direct[code].primary.deductible_closing, direct[code].secondary.limit_closing), code)

    def test_every_assumption_and_open_item_is_stated(self):
        lines = by_code(self.result)
        text = " | ".join(c for line in lines.values() for c in line.conditions)
        for expected in ("Service date is an assumption", "billed units are not stated", "is pending",
                         "candidate", "simulated", "inferred from the description"):
            self.assertIn(expected, text)
        self.assertEqual(len(self.result.assumptions), 1)
        self.assertIn("2026-12-15", self.result.assumptions[0])
        self.assertIn("2026-12-01", self.result.assumptions[0])

    def test_the_result_cannot_be_finalized(self):
        ledger = Ledger()
        with self.assertRaises(NotFinal):
            ledger.finalize("c1", self.result.request)
        self.assertEqual(ledger.balances(), {})

    def test_codes_service_ids_and_write_offs_follow_the_handoff_rules(self):
        by_line = {l.code: l for l in self.result.request.lines}
        self.assertIs(by_line["29888"].code_confirmed, True)
        self.assertIs(by_line["29881"].code_confirmed, True)
        self.assertIs(by_line["PT-AGGREGATE"].code_confirmed, False)  # inferred from the description
        for line in by_line.values():
            self.assertEqual((line.service_id, line.service_id_source), (None, None))
            self.assertEqual(line.write_off_basis, "contract")
        self.assertEqual(by_line["29888"].write_off, 20_000 * R)
        self.assertEqual(by_line["29881"].write_off, 10_000 * R)
        self.assertEqual(by_line["PT-AGGREGATE"].write_off, 0)
        self.assertEqual(by_line["29888"].service_date_basis, "assumed")
        self.assertEqual(by_line["PT-AGGREGATE"].service_date_basis, "documented")
        self.assertEqual((by_line["PT-AGGREGATE"].service_date, by_line["PT-AGGREGATE"].service_end),
                         (date(2026, 11, 4), date(2026, 11, 18)))

    def test_the_fingerprint_is_stable_and_changes_with_the_figures(self):
        self.assertEqual(self.result.digest, run().digest)
        other = run(mutate=lambda d: row(d, "terms", member=PRIYA, plan="A").update(deductible_remaining="4000"))
        self.assertNotEqual(self.result.digest, other.digest)

    def test_the_result_is_json_serialisable_and_carries_paise(self):
        payload = json.loads(json.dumps(self.result.to_dict()))
        self.assertEqual(payload["status"], CONDITIONAL)
        self.assertTrue(payload["validated"])
        lines = {l["code"]: l for l in payload["evaluation"]["lines"]}
        self.assertEqual(lines["29888"]["patient"], 17_200 * R)
        self.assertEqual(lines["29888"]["service_date"], "2026-12-15")

    def test_insurer_lookups_were_made_through_the_api(self):
        api = api_for()
        run_pipeline(intake_for(), api, WITH_ASSUMPTION)
        used = {name for name, _ in api.calls}
        self.assertTrue({"find_members", "enrollments", "terms", "benefit", "authorization", "provider_allowed",
                         "code_category", "aggregate_code"} <= used)


class NoHardcodingTests(unittest.TestCase):
    def test_renaming_the_patients_changes_only_names(self):
        def rename(data):
            for member in data["members"]:
                member["name"] = {"Aarav Sen": "Rohan Mehta", "Priya Sen": "Anita Rao"}[member["name"]]
        docs = {role: text.replace("Aarav Sen", "Rohan Mehta").replace("Priya Sen", "Anita Rao") for role, text in DOCS.items()}
        renamed = run(mutate=rename, **docs)
        base = run()
        self.assertEqual({c: figures(l) for c, l in by_code(renamed).items()}, {c: figures(l) for c, l in by_code(base).items()})
        self.assertEqual(sorted(renamed.names.values()), ["Anita Rao", "Rohan Mehta"])

    def test_swapping_the_plan_ids_swaps_only_the_labels(self):
        swap = {"A": "B", "B": "A"}

        def swapped(data):
            for section in ("plans", "enrollments", "terms", "benefits", "authorizations"):
                for r in data[section]:
                    r["plan"] = swap[r["plan"]]
        base, other = by_code(run()), by_code(run(mutate=swapped))
        for code, line in base.items():
            self.assertEqual(figures(line), figures(other[code]), code)
            self.assertEqual(line.primary.plan, swap[other[code].primary.plan], code)
            self.assertEqual(line.secondary.plan, swap[other[code].secondary.plan], code)

    def test_changing_a_deductible_flows_through_the_same_path(self):
        result = run(mutate=lambda d: row(d, "terms", member=AARAV, plan="B").update(deductible_remaining="0"))
        self.assertEqual(figures(by_code(result)["29888"]), (264_000 * R, 50_400 * R, 15_600 * R))
        self.assertTrue(result.validated)

    def test_changing_a_role_changes_the_order(self):
        def flip(data):
            row(data, "enrollments", member=AARAV, plan="B")["role"] = "dependent"
            row(data, "enrollments", member=AARAV, plan="A")["role"] = "employee"
        line = by_code(run(mutate=flip))["29888"]
        self.assertEqual((line.primary.plan, line.secondary.plan), ("A", "B"))

    def test_changing_a_billed_charge_changes_the_write_off_not_the_allowed_amount(self):
        text = DOCS["estimate"].replace("INR 3,50,000", "INR 3,40,000")
        line = by_code(run(estimate=text))["29888"]
        self.assertEqual(line.write_off, 10_000 * R)
        self.assertEqual(line.primary.eligible, 330_000 * R)

    def test_a_charge_below_the_contract_has_no_write_off_and_is_not_overpaid(self):
        text = DOCS["estimate"].replace("INR 3,50,000", "INR 3,00,000")
        line = by_code(run(estimate=text))["29888"]
        self.assertEqual(line.write_off, 0)
        self.assertEqual(line.primary.eligible, 300_000 * R)
        self.assertGreaterEqual(line.patient, 0)


class PatientMatchingTests(unittest.TestCase):
    def held(self, result, subject=None):
        return [h for h in result.held_inputs if subject is None or h.subject == subject]

    def test_honorifics_case_and_spacing_do_not_matter(self):
        docs = {role: text.replace("Aarav Sen", "Mr.  AARAV   sen") for role, text in DOCS.items()}
        self.assertEqual(run(**docs).status, CONDITIONAL)

    def test_an_unknown_patient_holds_that_document_and_gives_no_figures(self):
        result = run(estimate=DOCS["estimate"].replace("Aarav Sen", "Rohan Mehta"))
        self.assertEqual(result.status, HOLD)
        self.assertIn("No insured member matches", self.held(result, "patient")[0].reasons[0])
        self.assertEqual(set(by_code(result)), {"PT-AGGREGATE"})

    def test_a_near_miss_name_is_never_accepted(self):
        for name in ("Aarav Sen Jr", "Aaravv Sen", "Aarav", "A. Sen", "Sen"):
            result = run(estimate=DOCS["estimate"].replace("Aarav Sen", name))
            self.assertEqual(result.status, HOLD, name)
            self.assertNotIn("29888", by_code(result), name)

    def test_two_members_with_the_same_name_hold(self):
        def duplicate(data):
            data["members"].append({"member": "MBR-9999", "name": "aarav sen"})
        result = run(mutate=duplicate)
        self.assertEqual(result.status, HOLD)
        self.assertIn("more than one", self.held(result, "patient")[0].reasons[0])
        self.assertNotIn("29888", by_code(result))

    def test_a_document_without_a_patient_holds(self):
        result = run(estimate=DOCS["estimate"].replace("Patient: Aarav Sen\n", ""))
        self.assertEqual(result.status, HOLD)
        self.assertIn("does not name a single patient", self.held(result, "patient")[0].reasons[0])

    def test_two_different_patients_on_one_document_hold(self):
        result = run(estimate=DOCS["estimate"].replace("Patient: Aarav Sen", "Patient: Aarav Sen\nPatient: Priya Sen"))
        self.assertEqual(result.status, HOLD)
        self.assertNotIn("29888", by_code(result))

    def test_the_invoice_patient_is_matched_independently_of_the_estimate(self):
        result = run(invoice=DOCS["invoice"].replace("Priya Sen", "Aarav Sen"))
        self.assertEqual({l.member for l in result.request.lines}, {AARAV})  # both lines now belong to one member
        self.assertIn(AARAV, result.evaluation.totals)

    def test_an_mri_for_a_different_patient_holds_the_surgery(self):
        result = run(mri=DOCS["mri"].replace("Aarav Sen", "Priya Sen"))
        self.assertEqual(result.status, HOLD)
        lines = by_code(result)
        self.assertEqual(lines["29888"].status, HOLD)
        self.assertIn("could not be matched to the patient", lines["29888"].holds[0])
        self.assertIsNone(lines["29888"].patient)

    def test_an_mri_with_no_patient_holds_the_surgery(self):
        result = run(mri=DOCS["mri"].replace("Patient: Aarav Sen\n", ""))
        self.assertEqual(result.status, HOLD)
        self.assertEqual(by_code(result)["29888"].status, HOLD)

    def test_patient_evidence_forms(self):
        cases = {
            "Patient: Priya Sen": "Priya Sen", "patient name - Priya Sen": "Priya Sen", "Name of patient: Priya Sen": "Priya Sen",
            "  PATIENT:   Priya   Sen  ": "Priya   Sen", "Insured member: Priya Sen": "Priya Sen",
            "Patient: Priya Sen\nPatient: PRIYA SEN": "Priya Sen",
        }
        for text, expected in cases.items():
            issues = []
            self.assertEqual(intake.patient_evidence(text, issues, "doc")["name"], expected, text)
            self.assertEqual(issues, [], text)
        for text in ("", "Priya Sen", "Patient:", "Patient: A\nPatient: B", "Referred patient is Priya"):
            issues = []
            self.assertIsNone(intake.patient_evidence(text, issues, "doc")["name"], text)
            self.assertTrue(issues, text)

    def test_the_patient_name_and_its_source_line_are_preserved_in_intake(self):
        evidence = intake_for()["documents"]["estimate"]["evidence"]["patient"]
        self.assertEqual(evidence, {"name": "Aarav Sen", "source": "Patient: Aarav Sen"})

    def test_normalise_name(self):
        self.assertEqual(normalise_name("Dr. Priya  SEN"), "priya sen")
        self.assertEqual(normalise_name("Mrs Priya-Sen"), "priya sen")
        self.assertNotEqual(normalise_name("Priya Sen"), normalise_name("Priya Sen Jr"))


class SurgeryDateTests(unittest.TestCase):
    def test_without_a_date_or_assumption_the_surgery_holds_and_the_rest_continues(self):
        result = run(options=HandoffOptions())
        self.assertEqual(result.status, HOLD)
        self.assertEqual(set(by_code(result)), {"PT-AGGREGATE"})
        held = [h for h in result.held_inputs if h.subject == "surgery date"]
        self.assertEqual(len(held), 1)
        self.assertIn("no surgery date", held[0].reasons[0])
        self.assertNotIn(AARAV, result.evaluation.totals)
        self.assertEqual(result.evaluation.totals[PRIYA]["patient"], 3_100 * R)
        self.assertTrue(result.validated)

    def test_an_assumption_gives_a_conditional_estimate_that_cannot_be_finalized(self):
        result = run()
        self.assertEqual(result.status, CONDITIONAL)
        self.assertTrue(result.assumptions)
        for code in ("29888", "29881"):
            line = by_code(result)[code]
            self.assertTrue(any("Service date is an assumption" in c for c in line.conditions), code)
        with self.assertRaises(NotFinal):
            Ledger().finalize("c1", result.request)

    def test_a_date_stated_on_the_estimate_is_used_and_needs_no_assumption(self):
        text = DOCS["estimate"] + "Surgery date: 2026-12-15\n"
        result = run(options=HandoffOptions(), estimate=text)
        self.assertEqual(result.status, CONDITIONAL)
        self.assertEqual(result.assumptions, ())
        self.assertFalse(any("Service date is an assumption" in c for c in by_code(result)["29888"].conditions))
        self.assertEqual(by_code(result)["29888"].service_date, date(2026, 12, 15))

    def test_a_stated_date_wins_over_an_assumed_one(self):
        text = DOCS["estimate"] + "Surgery date: 2026-12-20\n"
        result = run(estimate=text)
        self.assertEqual(result.assumptions, ())
        self.assertEqual(by_code(result)["29888"].service_date, date(2026, 12, 20))

    def test_an_unreadable_date_on_the_estimate_holds_even_with_an_assumption(self):
        for text in ("Surgery date: 04/12/2026\n", "Surgery date: 4 Dec\n", "Surgery date: 2026-12-04 to 2026-12-09\n"):
            result = run(estimate=DOCS["estimate"] + text)
            self.assertEqual(result.status, HOLD, text)
            self.assertNotIn("29888", by_code(result), text)

    def test_an_assumed_date_outside_its_window_holds(self):
        options = HandoffOptions(surgery_date=AssumedDate(date(2027, 1, 5), date(2026, 12, 1), date(2026, 12, 31), "x"))
        line = by_code(run(options=options))["29888"]
        self.assertEqual(line.status, HOLD)
        self.assertIn("outside its plausible-date window", line.holds[0])
        self.assertIsNone(line.patient)

    def test_a_window_that_crosses_an_enrollment_change_surfaces_the_uncertainty(self):
        def ends(data):
            row(data, "enrollments", member=AARAV, plan="B")["end"] = "2026-12-20"
        result = run(mutate=ends)
        line = by_code(result)["29888"]
        self.assertEqual(line.status, HOLD)
        self.assertIn("plausible service-date window", line.holds[0])
        self.assertIn("2026-12-21", line.holds[0])
        self.assertEqual(result.status, HOLD)
        self.assertNotIn(AARAV, result.evaluation.totals)

    def test_a_window_that_crosses_a_policy_period_holds(self):
        def split(data):
            for plan in ("A", "B"):
                first = row(data, "terms", member=AARAV, plan=plan)
                first["period_end"] = "2026-12-20"
                data["terms"].append(dict(first, period_start="2026-12-21", period_end="2027-12-31"))
        line = by_code(run(mutate=split))["29888"]
        self.assertEqual(line.status, HOLD)
        self.assertIn("Plausible service dates span two policy periods", line.holds[0])

    def test_a_narrower_window_inside_one_period_and_one_enrollment_is_fine(self):
        def ends(data):
            row(data, "enrollments", member=AARAV, plan="B")["end"] = "2026-12-20"
        options = HandoffOptions(surgery_date=AssumedDate(date(2026, 12, 10), date(2026, 12, 5), date(2026, 12, 20), "x"))
        self.assertEqual(run(options=options, mutate=ends).status, CONDITIONAL)

    def test_a_one_day_window_is_still_an_assumption(self):
        options = HandoffOptions(surgery_date=AssumedDate(date(2026, 12, 15), date(2026, 12, 15), date(2026, 12, 15), "x"))
        result = run(options=options)
        self.assertEqual(result.status, CONDITIONAL)
        self.assertTrue(any("Service date is an assumption" in c for c in by_code(result)["29888"].conditions))

    def test_the_window_edges_are_checked(self):
        def starts_late(data):
            row(data, "enrollments", member=AARAV, plan="B")["start"] = "2026-12-05"
        options = HandoffOptions(surgery_date=AssumedDate(date(2026, 12, 15), date(2026, 12, 1), date(2026, 12, 31), "x"))
        self.assertEqual(by_code(run(options=options, mutate=starts_late))["29888"].status, HOLD)


class DocumentChargeTests(unittest.TestCase):
    def test_an_unreadable_surgery_charge_holds_every_line_of_that_member(self):
        text = estimate_with(replace_lines=[
            "CPT 29888 Arthroscopically aided ACL reconstruction - INR 3,50,000", "CPT 29881 Arthroscopy - INR 0"])
        result = run(estimate=text)
        self.assertEqual(result.status, HOLD)
        lines = by_code(result)
        self.assertEqual((lines["29888"].status, lines["29881" if "29881" in lines else "29888"].status), (HOLD, HOLD))
        self.assertIsNone(lines["29888"].patient)
        self.assertIn("is on hold", lines["29888"].holds[0])
        self.assertEqual(result.evaluation.totals[PRIYA]["patient"], 3_100 * R)
        self.assertTrue(any("charge is zero" in " ".join(h.reasons) for h in result.held_inputs))

    def test_ambiguous_amounts_and_unreadable_codes_hold(self):
        for bad in ("CPT 29881 Arthroscopy - INR 1,00,000 allowed INR 90,000", "CPT 2988 Arthroscopy - INR 1,00,000",
                    "CPT 29881 Arthroscopy - INR 1,00,00"):
            text = estimate_with(replace_lines=["CPT 29888 reconstruction - INR 3,50,000", bad])
            result = run(estimate=text)
            self.assertEqual(result.status, HOLD, bad)
            self.assertNotIn(AARAV, result.evaluation.totals, bad)

    def test_an_estimate_with_no_readable_procedure_line_cannot_drop_out_silently(self):
        for text in ("Surgical estimate\nPatient: Aarav Sen\nTotal INR 4,50,000\n",
                     "Surgical estimate\nPatient: Aarav Sen\n", "Patient: Aarav Sen\nACL reconstruction INR 3,50,000\n"):
            result = run(estimate=text)
            self.assertEqual(result.status, HOLD, text)
            self.assertTrue(any(h.subject == "procedure lines" for h in result.held_inputs), text)
            self.assertNotIn(AARAV, result.evaluation.totals, text)

    def test_every_document_with_a_patient_either_yields_a_line_or_a_hold(self):
        """No input may vanish: each matched document must be accounted for in the result."""
        variants = [
            {}, {"estimate": "Patient: Aarav Sen\n"}, {"invoice": "Patient: Priya Sen\nTotal due: INR 0\n"},
            {"invoice": "Patient: Priya Sen\n"}, {"estimate": DOCS["estimate"].replace("CPT", "Code")},
            {"invoice": DOCS["invoice"].replace("Total due: INR 30,000", "")},
        ]
        for docs in variants:
            result = run(**docs)
            accounted = {l.member for l in result.request.lines} | {h.member for h in result.held_inputs if h.member}
            self.assertTrue({AARAV, PRIYA} <= accounted, docs)
            for member in (AARAV, PRIYA):
                has_hold = any(h.member == member for h in result.held_inputs) or any(
                    l.status == HOLD and l.member == member for l in result.evaluation.lines)
                has_figures = member in result.evaluation.totals
                self.assertTrue(has_hold != has_figures, (docs, member))  # exactly one of the two

    def test_a_zero_or_missing_invoice_total_holds_the_invoice_only(self):
        for total in ("Total due: INR 0", "Total due:", "Total due: INR 30,,000"):
            result = run(invoice=DOCS["invoice"].replace("Total due: INR 30,000", total))
            self.assertEqual(result.status, HOLD, total)
            self.assertNotIn("PT-AGGREGATE", by_code(result), total)
            self.assertEqual(result.evaluation.totals[AARAV]["patient"], 19_000 * R, total)

    def test_invoice_dates_that_are_unresolved_hold_the_invoice(self):
        for dates in ("Service dates: 04/11/2026, 11/11/2026", "Service dates: 2026-11-04, 4 Nov", "Date: 2026-11-04"):
            invoice = DOCS["invoice"].replace("Service dates: 2026-11-04, 2026-11-11, 2026-11-18", dates)
            result = run(invoice=invoice)
            self.assertEqual(result.status, HOLD, dates)
            self.assertNotIn("PT-AGGREGATE", by_code(result), dates)

    def test_an_invoice_with_only_a_date_range_is_a_conditional_estimate(self):
        invoice = DOCS["invoice"].replace("Service dates: 2026-11-04, 2026-11-11, 2026-11-18",
                                          "Service dates: 2026-11-04 to 2026-11-18")
        result = run(invoice=invoice)
        line = by_code(result)["PT-AGGREGATE"]
        self.assertEqual(line.status, CONDITIONAL)
        self.assertTrue(any("Only a service date range is stated" in c for c in line.conditions))
        self.assertEqual(figures(line), (22_500 * R, 4_400 * R, 3_100 * R))

    def test_an_invoice_range_crossing_a_policy_period_holds(self):
        def split(data):
            for plan in ("A", "B"):
                first = row(data, "terms", member=PRIYA, plan=plan)
                first["period_end"] = "2026-11-10"
                data["terms"].append(dict(first, period_start="2026-11-11", period_end="2026-12-31"))
        result = run(mutate=split)
        self.assertEqual(by_code(result)["PT-AGGREGATE"].status, HOLD)
        self.assertEqual(result.status, HOLD)

    def test_an_invoice_with_no_service_date_holds(self):
        result = run(invoice=DOCS["invoice"].replace("Service dates: 2026-11-04, 2026-11-11, 2026-11-18\n", ""))
        self.assertEqual(result.status, HOLD)
        self.assertNotIn("PT-AGGREGATE", by_code(result))

    def test_a_service_date_after_the_invoice_date_is_flagged(self):
        result = run(invoice=DOCS["invoice"] + "Invoice date: 2026-11-10\n")
        self.assertTrue(any("after the invoice date" in c for c in by_code(result)["PT-AGGREGATE"].conditions))

    def test_units_stated_as_one_clear_the_unit_condition(self):
        text = estimate_with(replace_lines=["CPT 29888 reconstruction - INR 3,50,000 units: 1",
                                            "CPT 29881 Arthroscopy - INR 1,00,000 units: 1"])
        lines = by_code(run(estimate=text))
        for code in ("29888", "29881"):
            self.assertFalse(any("units" in c for c in lines[code].conditions), code)

    def test_units_above_one_or_ambiguous_stay_conditions(self):
        for suffix, expected in (("x2", "2 units are stated"), ("x0", "ambiguous"), ("", "not stated")):
            text = estimate_with(replace_lines=[f"CPT 29888 reconstruction - INR 3,50,000 {suffix}",
                                                "CPT 29881 Arthroscopy - INR 1,00,000 units: 1"])
            line = by_code(run(estimate=text))["29888"]
            self.assertTrue(any(expected in c for c in line.conditions), suffix)
            self.assertEqual(line.status, CONDITIONAL, suffix)

    def test_a_repeated_code_on_the_estimate_is_a_condition(self):
        text = estimate_with(replace_lines=["CPT 29888 reconstruction - INR 3,50,000", "CPT 29888 reconstruction - INR 3,50,000"])
        lines = [r for r in run(estimate=text).evaluation.lines if r.code == "29888"]
        self.assertEqual(len(lines), 2)
        for line in lines:
            self.assertTrue(any("appears more than once" in c for c in line.conditions))

    def test_an_invoice_without_a_code_candidate_holds(self):
        invoice = DOCS["invoice"].replace("Physical Therapy Evaluation and Therapeutic Exercise", "Consultation")
        result = run(invoice=invoice)
        self.assertEqual(result.status, HOLD)
        self.assertIn("no procedure code candidate", " ".join(h.reasons[0] for h in result.held_inputs))

    def test_candidates_in_different_categories_hold(self):
        def split_category(data):
            row(data, "code_categories", code="97110")["category"] = "exercise"
            data["aggregate_codes"].append({"category": "exercise", "code": "EX-AGGREGATE"})
        result = run(mutate=split_category)
        self.assertEqual(result.status, HOLD)
        self.assertNotIn("PT-AGGREGATE", by_code(result))

    def test_a_candidate_with_no_category_holds(self):
        def forget(data):
            data["code_categories"] = [c for c in data["code_categories"] if c["code"] != "97110"]
        self.assertEqual(run(mutate=forget).status, HOLD)

    def test_a_negated_description_leaves_no_candidate_and_holds(self):
        invoice = DOCS["invoice"].replace("Physical Therapy Evaluation and Therapeutic Exercise",
                                          "Physical therapy evaluation was not billed. Therapeutic exercise not performed")
        self.assertEqual(run(invoice=invoice).status, HOLD)

    def test_a_missing_contract_price_holds_the_line(self):
        def drop(data):
            data["provider_contract"] = [c for c in data["provider_contract"] if c["code"] != "29881"]
        result = run(mutate=drop)
        self.assertEqual(by_code(result)["29881"].status, HOLD)
        self.assertIn("write-off is missing", by_code(result)["29881"].holds[0])
        self.assertEqual(by_code(result)["29888"].status, CONDITIONAL)  # the earlier line is unaffected


class ClinicalCheckTests(unittest.TestCase):
    def test_a_confirmed_finding_needs_no_condition(self):
        for code in ("29888", "29881"):
            self.assertFalse(any("MRI" in c for c in by_code(run())[code].conditions), code)

    def test_a_negated_acl_holds_the_acl_reconstruction_and_the_lines_after_it(self):
        mri = "MRI knee report\nPatient: Aarav Sen\nNo evidence of ACL tear.\nMedial meniscus tear.\n"
        result = run(mri=mri)
        lines = by_code(result)
        self.assertEqual(result.status, HOLD)
        self.assertEqual(lines["29888"].status, HOLD)
        self.assertIn("contradicts the procedure", lines["29888"].holds[0])
        self.assertIn("acl tear is 'negated'", lines["29888"].holds[0])
        self.assertEqual(lines["29881"].status, HOLD)  # balances depend on the held earlier line
        self.assertEqual(result.evaluation.totals[PRIYA]["patient"], 3_100 * R)
        self.assertNotIn(AARAV, result.evaluation.totals)

    def test_a_negated_meniscus_holds_only_the_meniscus_procedure(self):
        mri = "MRI knee report\nPatient: Aarav Sen\nComplete tear of the ACL.\nNo meniscal tear.\n"
        lines = by_code(run(mri=mri))
        self.assertEqual(lines["29881"].status, HOLD)
        self.assertEqual(lines["29888"].status, CONDITIONAL)  # earlier line is unaffected by a later hold
        self.assertEqual(figures(lines["29888"]), (248_000 * R, 64_800 * R, 17_200 * R))

    def test_a_negated_acl_beside_a_confirmed_meniscus_in_one_sentence(self):
        mri = "MRI knee report\nPatient: Aarav Sen\nNo evidence of ACL tear, but there is a medial meniscus tear.\n"
        lines = by_code(run(mri=mri))
        self.assertEqual(lines["29888"].status, HOLD)
        self.assertIn("negated", lines["29888"].holds[0])

    def test_an_uncertain_or_missing_finding_is_a_condition_not_a_hold(self):
        for text in ("Possible ACL tear.\nMedial meniscus tear.", "Medial meniscus tear.", "ACL graft in situ.\nMedial meniscus tear."):
            line = by_code(run(mri=f"MRI knee report\nPatient: Aarav Sen\n{text}\n"))["29888"]
            self.assertEqual(line.status, CONDITIONAL, text)
            self.assertTrue(any("does not confirm the acl tear" in c for c in line.conditions), text)

    def test_a_partial_tear_is_a_condition(self):
        mri = "MRI knee report\nPatient: Aarav Sen\nPartial tear of the ACL.\nMedial meniscus tear.\n"
        line = by_code(run(mri=mri))["29888"]
        self.assertTrue(any("partial or unclear" in c for c in line.conditions))

    def test_a_missing_mri_is_a_condition_and_a_held_input(self):
        result = run(drop=("mri",))
        self.assertEqual(result.status, HOLD)
        self.assertTrue(any(h.source == "mri" for h in result.held_inputs))
        line = by_code(result)["29888"]
        self.assertTrue(any("no MRI report could be read" in c for c in line.conditions))
        self.assertEqual(figures(line), (248_000 * R, 64_800 * R, 17_200 * R))

    def test_a_requirement_the_system_cannot_check_is_a_condition(self):
        def odd(data):
            row(data, "benefits", plan="A", code="29888")["clinical_requirement"] = "bone_density"
        line = by_code(run(mutate=odd))["29888"]
        self.assertTrue(any("cannot check" in c for c in line.conditions))

    def test_the_strictest_requirement_across_plans_applies(self):
        def one_plan(data):
            row(data, "benefits", plan="B", code="29888").pop("clinical_requirement")
        mri = "MRI knee report\nPatient: Aarav Sen\nNo ACL tear.\nMedial meniscus tear.\n"
        self.assertEqual(by_code(run(mutate=one_plan, mri=mri))["29888"].status, HOLD)  # plan A still requires it

    def test_a_procedure_with_no_requirement_ignores_the_mri(self):
        def none(data):
            for benefit in data["benefits"]:
                benefit.pop("clinical_requirement", None)
        mri = "MRI knee report\nPatient: Aarav Sen\nNormal study ACL tear excluded.\n"
        self.assertEqual(by_code(run(mutate=none, mri=mri))["29888"].status, CONDITIONAL)


class InsurerApiTests(unittest.TestCase):
    def test_a_timeout_is_retried_and_the_result_is_unchanged(self):
        api = api_for()
        api.inject_fault("benefit", InsurerTimeout("slow"), times=1)
        result = run_pipeline(intake_for(), api, WITH_ASSUMPTION)
        self.assertEqual(result.status, CONDITIONAL)
        self.assertEqual(result.lookup_failures, ())
        self.assertEqual(result.evaluation.totals[AARAV]["patient"], 19_000 * R)

    def test_a_timeout_that_outlasts_the_retries_leaves_coverage_unknown_and_holds(self):
        api = api_for()
        api.inject_fault("benefit", InsurerTimeout("slow"), times=2, when=lambda a: a == ("A", "29888"))
        result = run_pipeline(intake_for(), api, WITH_ASSUMPTION)
        self.assertEqual(result.status, HOLD)
        self.assertTrue(any("benefit lookup for plan A, code 29888" in f for f in result.lookup_failures))
        line = by_code(result)["29888"]
        self.assertEqual(line.status, HOLD)
        self.assertIn("coverage for line", line.holds[0])
        self.assertIn("unknown", line.holds[0])

    def test_more_attempts_allow_a_longer_outage_to_pass(self):
        api = api_for()
        api.inject_fault("benefit", InsurerTimeout("slow"), times=2, when=lambda a: a == ("A", "29888"))
        result = run_pipeline(intake_for(), api, HandoffOptions(surgery_date=ASSUME, attempts=3))
        self.assertEqual(result.status, CONDITIONAL)

    def test_a_hard_error_is_not_retried(self):
        api = api_for()
        api.inject_fault("benefit", InsurerError("denied"), times=5, when=lambda a: a == ("A", "29888"))
        result = run_pipeline(intake_for(), api, WITH_ASSUMPTION)
        self.assertEqual(sum(1 for name, args in api.calls if name == "benefit" and args == ("A", "29888")), 1)
        self.assertEqual(result.status, HOLD)

    def test_an_enrollment_outage_holds_that_member_and_not_the_other(self):
        api = api_for()
        api.inject_fault("enrollments", InsurerTimeout("down"), times=9, when=lambda a: a == (AARAV,))
        result = run_pipeline(intake_for(), api, WITH_ASSUMPTION)
        self.assertEqual(result.status, HOLD)
        self.assertEqual(set(by_code(result)), {"PT-AGGREGATE"})
        self.assertTrue(any("unavailable" in " ".join(h.reasons) for h in result.held_inputs))
        self.assertEqual(result.evaluation.totals[PRIYA]["patient"], 3_100 * R)

    def test_a_balance_outage_holds_the_member(self):
        api = api_for()
        api.inject_fault("terms", InsurerTimeout("down"), times=9, when=lambda a: a == (PRIYA,))
        result = run_pipeline(intake_for(), api, WITH_ASSUMPTION)
        self.assertNotIn("PT-AGGREGATE", by_code(result))
        self.assertEqual(result.status, HOLD)

    def test_a_member_directory_outage_holds_the_document(self):
        api = api_for()
        api.inject_fault("find_members", InsurerTimeout("down"), times=9, when=lambda a: a == ("Priya Sen",))
        result = run_pipeline(intake_for(), api, WITH_ASSUMPTION)
        self.assertEqual(result.status, HOLD)
        self.assertNotIn("PT-AGGREGATE", by_code(result))

    def test_an_unknown_authorization_is_a_condition(self):
        def forget(data):
            data["authorizations"] = [a for a in data["authorizations"] if not (a["plan"] == "A" and a["code"] == "29888")]
        line = by_code(run(mutate=forget))["29888"]
        self.assertTrue(any("requirement for plan A, code 29888 is unknown" in c for c in line.conditions))
        self.assertEqual(line.status, CONDITIONAL)

    def test_a_denied_authorization_holds_the_line(self):
        def deny(data):
            row(data, "authorizations", plan="B", code="29888")["status"] = "denied"
        line = by_code(run(mutate=deny))["29888"]
        self.assertEqual(line.status, HOLD)
        self.assertIn("denied authorization", line.holds[0])

    def test_an_approved_authorization_clears_its_condition(self):
        def approve(data):
            for a in data["authorizations"]:
                if a["required"]:
                    a["status"] = "approved"
        line = by_code(run(mutate=approve))["29888"]
        self.assertFalse(any("Authorization" in c for c in line.conditions))

    def test_an_unlisted_procedure_has_unknown_coverage_and_holds(self):
        def drop(data):
            data["benefits"] = [b for b in data["benefits"] if not (b["plan"] == "A" and b["code"] == "29881")]
        line = by_code(run(mutate=drop))["29881"]
        self.assertEqual(line.status, HOLD)
        self.assertIn("unknown", line.holds[0])

    def test_a_procedure_the_plan_excludes_pays_nothing_and_the_other_plan_may_cover_it(self):
        def exclude(data):
            row(data, "benefits", plan="B", code="29881").update(covered=False)
            row(data, "benefits", plan="B", code="29881").pop("allowed")
        line = by_code(run(mutate=exclude))["29881"]
        self.assertEqual(line.primary.payment, 0)
        self.assertGreater(line.secondary.payment, 0)
        self.assertTrue(line.patient >= 0)

    def test_loading_validates_the_data_file(self):
        for mutate in (lambda d: d["members"].append(dict(d["members"][0])),
                       lambda d: d["benefits"].append(dict(d["benefits"][0])),
                       lambda d: d.pop("members"),
                       lambda d: row(d, "benefits", plan="A", code="29888").update(covered="yes"),
                       lambda d: row(d, "benefits", plan="A", code="29888").update(allowed="3,3,0"),
                       lambda d: row(d, "provider_contract", code="29888").update(allowed="abc")):
            with self.assertRaises(ValueError):
                api_for(mutate)

    def test_lookups_are_read_only(self):
        api = api_for()
        before = json.dumps(INSURER_DATA, sort_keys=True)
        run_pipeline(intake_for(), api, WITH_ASSUMPTION)
        run_pipeline(intake_for(), api, WITH_ASSUMPTION)
        self.assertEqual(json.dumps(INSURER_DATA, sort_keys=True), before)
        self.assertEqual(api.terms(AARAV)[0].deductible_remaining, 20_000 * R)

    def test_an_unusable_extraction_is_reported_as_held_input(self):
        result = run(drop=("estimate", "invoice"))
        self.assertEqual(result.status, HOLD)
        self.assertEqual({h.source for h in result.held_inputs}, {"estimate", "invoice"})
        self.assertEqual(result.request.lines, ())
        self.assertTrue(result.validated)

    def test_nothing_readable_gives_a_clean_hold(self):
        result = run(drop=("estimate", "invoice", "mri", "transcript"))
        self.assertEqual((result.status, result.request.lines), (HOLD, ()))
        self.assertIn("no lines", " ".join(result.evaluation.holds))


class ValidatorTests(unittest.TestCase):
    def setUp(self):
        self.result = run()
        self.request, self.evaluation = self.result.request, evaluate(self.result.request)

    def tamper(self, line_id, **changes):
        lines = tuple(replace(l, **changes) if l.line_id == line_id else l for l in self.evaluation.lines)
        return replace(self.evaluation, lines=lines)

    def line(self, code):
        return next(l for l in self.evaluation.lines if l.code == code)

    def test_a_correct_evaluation_has_no_problems(self):
        self.assertEqual(validate(self.request, self.evaluation), [])

    def test_a_changed_secondary_payment_is_caught(self):
        line = self.line("29888")
        bad = self.tamper(line.line_id, secondary=replace(line.secondary, payment=line.secondary.payment + 100))
        self.assertTrue(any("secondary leg differs" in p for p in validate(self.request, bad)))

    def test_a_changed_primary_payment_is_caught(self):
        line = self.line("29888")
        bad = self.tamper(line.line_id, primary=replace(line.primary, payment=line.primary.payment - 1))
        self.assertTrue(validate(self.request, bad))

    def test_a_changed_patient_balance_is_caught(self):
        bad = self.tamper(self.line("29888").line_id, patient=self.line("29888").patient + 1)
        self.assertTrue(any("patient balance" in p for p in validate(self.request, bad)))

    def test_a_swapped_plan_order_is_caught(self):
        line = self.line("29888")
        bad = self.tamper(line.line_id, primary=line.secondary, secondary=line.primary)
        self.assertTrue(any("plan order" in p for p in validate(self.request, bad)))

    def test_a_wrong_opening_balance_is_caught(self):
        line = self.line("29881")
        bad = self.tamper(line.line_id, primary=replace(line.primary, deductible_opening=line.primary.deductible_opening + 1,
                                                        deductible_closing=line.primary.deductible_closing + 1))
        self.assertTrue(validate(self.request, bad))

    def test_a_final_status_with_open_conditions_is_caught(self):
        line = self.line("29888")
        bad = self.tamper(line.line_id, status=FINAL, conditions=())
        self.assertTrue(any("marked final" in p for p in validate(self.request, bad)))

    def test_a_conditional_status_with_no_condition_is_caught(self):
        bad = self.tamper(self.line("29888").line_id, conditions=())
        self.assertTrue(any("no stated condition" in p for p in validate(self.request, bad)))

    def test_wrong_totals_are_caught(self):
        totals = {m: dict(t) for m, t in self.evaluation.totals.items()}
        totals[AARAV]["patient"] += 1
        self.assertTrue(any("totals" in p for p in validate(self.request, replace(self.evaluation, totals=totals))))

    def test_wrong_closing_balances_are_caught(self):
        closing = dict(self.evaluation.closing)
        key = next(iter(closing))
        closing[key] = (closing[key][0] + 1, closing[key][1])
        self.assertTrue(any("Closing balances" in p for p in validate(self.request, replace(self.evaluation, closing=closing))))

    def test_a_wrong_overall_status_is_caught(self):
        self.assertTrue(any("overall status" in p for p in validate(self.request, replace(self.evaluation, status=FINAL))))

    def test_a_held_line_with_figures_is_caught(self):
        line = self.line("29888")
        bad = self.tamper(line.line_id, status=HOLD, holds=("x",))
        self.assertTrue(any("must carry a reason and no figures" in p for p in validate(self.request, bad)))

    def test_a_missing_or_extra_line_is_caught(self):
        short = replace(self.evaluation, lines=self.evaluation.lines[:-1])
        self.assertTrue(validate(self.request, short))

    def test_a_line_with_upstream_hold_reasons_cannot_carry_figures(self):
        line = next(l for l in self.request.lines if l.code == "29888")
        request = replace(self.request, lines=tuple(
            replace(l, hold_reasons=("blocked",)) if l is line else l for l in self.request.lines))
        self.assertTrue(any("upstream hold reasons" in p for p in validate(request, self.evaluation)))

    def test_the_pipeline_withholds_every_figure_when_validation_fails(self):
        real = pipeline.evaluate

        def broken(request):
            evaluation = real(request)
            line = evaluation.lines[0]
            lines = (replace(line, patient=line.patient + 1),) + evaluation.lines[1:]
            return replace(evaluation, lines=lines)

        pipeline.evaluate = broken
        try:
            result = run()
        finally:
            pipeline.evaluate = real
        self.assertEqual((result.status, result.validated), (HOLD, False))
        for line in result.evaluation.lines:
            self.assertEqual((line.status, line.patient, line.primary, line.secondary), (HOLD, None, None, None))
        self.assertEqual(result.evaluation.totals, {})
        self.assertTrue(result.validation_problems)
        payload = json.dumps(result.to_dict())
        self.assertNotIn("22500", payload.replace("2250000", ""))  # no rupee figure survives
        self.assertIn("Validation failed", pipeline.render_result(result))

    def test_the_engine_and_the_independent_validator_agree_on_random_claims(self):
        rng = random.Random(20261124)
        for case in range(600):
            billed = rng.randint(1, 5_000_000)
            share = lambda: Fraction(rng.randint(0, 100), 100)  # noqa: E731
            request = mini(
                billed=billed, write_off=rng.choice([0, rng.randint(0, billed), billed]),
                p={"deductible_remaining": rng.choice([0, rng.randint(0, 3_000_000)]), "share": share(),
                   "limit_remaining": rng.choice([0, rng.randint(0, 3_000_000), 10 ** 12])},
                s={"deductible_remaining": rng.choice([0, rng.randint(0, 3_000_000)]), "share": share(),
                   "limit_remaining": rng.choice([0, rng.randint(0, 3_000_000), 10 ** 12])},
                pc={"covered": (c := rng.random() > 0.2), "allowed": rng.randint(0, 2 * billed) if c else None},
                sc={"covered": (d := rng.random() > 0.2), "allowed": rng.randint(0, 2 * billed) if d else None},
            )
            self.assertEqual(validate(request, evaluate(request)), [], case)

    def test_multi_line_sequences_agree_with_the_validator(self):
        rng = random.Random(7)
        for case in range(200):
            base = mini()
            lines, coverage = [], []
            for i in range(rng.randint(2, 5)):
                billed = rng.randint(1_000, 1_000_000)
                lines.append(ClaimLine(f"L{i}", "M", "C1", date(2026, 6, 1 + rng.randint(0, 3)), billed, rng.randint(0, billed // 3)))
                coverage += [replace(base.coverage[0], line_id=f"L{i}", allowed=rng.randint(0, billed)),
                             replace(base.coverage[1], line_id=f"L{i}", allowed=rng.randint(0, billed))]
            terms = (replace(base.terms[0], deductible_remaining=rng.randint(0, 400_000), limit_remaining=rng.randint(0, 900_000)),
                     replace(base.terms[1], deductible_remaining=rng.randint(0, 400_000), limit_remaining=rng.randint(0, 900_000)))
            request = replace(base, lines=tuple(lines), coverage=tuple(coverage), terms=terms)
            self.assertEqual(validate(request, evaluate(request)), [], case)

    def test_adjudicated_primary_decisions_are_validated(self):
        from duco.cob import Adjudication
        request = mini(line={"primary_adjudication": Adjudication(80_000, 0)})
        self.assertEqual(validate(request, evaluate(request)), [])


class EngineUpstreamFieldTests(unittest.TestCase):
    def test_hold_reasons_hold_the_line_with_the_reason_shown(self):
        result = evaluate(mini(line={"hold_reasons": ("The MRI contradicts the procedure.",)})).lines[0]
        self.assertEqual((result.status, result.patient), (HOLD, None))
        self.assertEqual(result.holds, ("The MRI contradicts the procedure.",))

    def test_review_conditions_make_a_documented_line_conditional(self):
        from duco.cob import Adjudication, Authorization
        auth = (Authorization("P", "C1", False), Authorization("S", "C1", False))
        clean = evaluate(mini(line={"primary_adjudication": Adjudication(80_000, 0)}, auth=auth)).lines[0]
        self.assertEqual(clean.status, FINAL)
        flagged = evaluate(mini(line={"primary_adjudication": Adjudication(80_000, 0),
                                      "review_conditions": ("Units are not stated.",)}, auth=auth)).lines[0]
        self.assertEqual((flagged.status, flagged.conditions), (CONDITIONAL, ("Units are not stated.",)))

    def test_malformed_upstream_fields_hold(self):
        for bad in ({"hold_reasons": "text"}, {"review_conditions": ["list"]}, {"review_conditions": ("",)},
                    {"hold_reasons": (1,)}):
            self.assertEqual(evaluate(mini(line=bad)).lines[0].status, HOLD, bad)

    def test_a_window_needs_an_assumed_date(self):
        window = (date(2026, 5, 1), date(2026, 6, 30))
        self.assertEqual(evaluate(mini(line={"service_window": window})).lines[0].status, HOLD)
        self.assertEqual(evaluate(mini(line={"service_window": window, "service_date_basis": "assumed"})).lines[0].status, CONDITIONAL)

    def test_a_window_cannot_exclude_the_date_or_combine_with_a_range(self):
        for line in ({"service_window": (date(2026, 7, 1), date(2026, 7, 5))},
                     {"service_window": (date(2026, 5, 1), date(2026, 6, 30)), "service_end": date(2026, 6, 5)},
                     {"service_window": (date(2026, 6, 1),)}):
            line["service_date_basis"] = "assumed"
            self.assertEqual(evaluate(mini(line=line)).lines[0].status, HOLD, line)

    def test_a_window_inside_one_enrollment_and_period_is_accepted(self):
        line = {"service_date_basis": "assumed", "service_window": (date(2026, 1, 1), date(2026, 12, 31))}
        self.assertEqual(evaluate(mini(line=line)).lines[0].status, CONDITIONAL)


class PipelineCliTests(unittest.TestCase):
    def cli(self, *args, env=None):
        return subprocess.run([sys.executable, "-m", "duco.pipeline", *args], cwd=ROOT, capture_output=True,
                              text=True, encoding="utf-8", env=env)

    ASSUME_ARGS = ("--assume-surgery-date", "2026-12-15", "--assume-window", "2026-12-01:2026-12-31")

    def test_end_to_end_run(self):
        done = self.cli("fixtures", "--simulate", *self.ASSUME_ARGS, env=dict(os.environ, PYTHONIOENCODING="utf-8"))
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertIn("Result: conditional_estimate (figures validated: yes)", done.stdout)
        self.assertIn("patient ₹19,000", done.stdout)
        self.assertIn("patient ₹3,100", done.stdout)
        self.assertIn("Surgery date assumed as 2026-12-15", done.stdout)

    def test_without_an_assumption_the_surgery_is_held(self):
        done = self.cli("fixtures", "--simulate")
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertIn("Result: hold", done.stdout)
        self.assertIn("no surgery date", done.stdout)

    def test_json_output(self):
        done = self.cli("fixtures", "--simulate", "--json", *self.ASSUME_ARGS)
        payload = json.loads(done.stdout)
        self.assertEqual((payload["status"], payload["validated"]), (CONDITIONAL, True))

    def test_legacy_console_prints_inr_and_does_not_crash(self):
        done = subprocess.run([sys.executable, "-m", "duco.pipeline", "fixtures", "--simulate", *self.ASSUME_ARGS],
                              cwd=ROOT, capture_output=True, env=dict(os.environ, PYTHONIOENCODING="ascii"))
        self.assertEqual(done.returncode, 0, done.stderr.decode("utf-8", "replace")[-300:])
        self.assertIn("patient INR 19,000", done.stdout.decode("ascii"))

    def test_assumption_arguments_must_come_together(self):
        self.assertEqual(self.cli("fixtures", "--simulate", "--assume-surgery-date", "2026-12-15").returncode, 2)
        self.assertEqual(self.cli("fixtures", "--simulate", "--assume-window", "2026-12-01:2026-12-31").returncode, 2)

    def test_bad_dates_say_which_option_is_wrong_and_what_is_expected(self):
        cases = {
            ("--assume-surgery-date", "...", "--assume-window", "..."): "--assume-window needs two dates",
            ("--assume-surgery-date", "...", "--assume-window", "2026-12-01:2026-12-31"): "--assume-surgery-date needs a real date written YYYY-MM-DD",
            ("--assume-surgery-date", "2026-12-15", "--assume-window", "2026-12-01"): "START:END",
            ("--assume-surgery-date", "2026-12-15", "--assume-window", "2026-12-01:soon"): "--assume-window needs a real date",
            ("--assume-surgery-date", "15/12/2026", "--assume-window", "2026-12-01:2026-12-31"): "YYYY-MM-DD",
            ("--assume-surgery-date", "2027-01-05", "--assume-window", "2026-12-01:2026-12-31"): "must fall inside",
            ("--assume-surgery-date", "2026-12-15", "--assume-window", "2026-12-31:2026-12-01"): "must fall inside",
        }
        for extra, message in cases.items():
            done = self.cli("fixtures", "--simulate", *extra)
            self.assertEqual(done.returncode, 1, extra)
            self.assertIn(message, done.stderr, extra)
            self.assertNotIn("Traceback", done.stderr, extra)

    def test_bad_arguments_and_files_exit_with_a_message_not_a_traceback(self):
        for args in (("fixtures", "--simulate", "--assume-surgery-date", "soon", "--assume-window", "a:b"),
                     ("fixtures", "--simulate", "--insurer-data", "missing.json")):
            done = self.cli(*args)
            self.assertEqual(done.returncode, 1, args)
            self.assertIn("error:", done.stderr)
            self.assertNotIn("Traceback", done.stderr)


if __name__ == "__main__":
    unittest.main()
