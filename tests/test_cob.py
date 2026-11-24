import copy
import json
import unittest
from fractions import Fraction
from pathlib import Path

from duco.cob import (
    CONDITIONAL, FINAL, HOLD, InsurerCallFailed, Ledger, NotFinal, ReconciliationRequired,
    evaluate, inr, round_half_up,
)
from duco.mock_data import paise, request_from_dict

FIXTURE = Path(__file__).resolve().parent.parent / "fixtures" / "mock_insurers.json"
BASE = json.loads(FIXTURE.read_text(encoding="utf-8"))
R = 100  # paise per rupee


def build(change=None):
    data = copy.deepcopy(BASE)
    if change:
        change(data)
    return request_from_dict(data)


def run(change=None):
    return {r.line_id: r for r in evaluate(build(change)).lines}


def row(data, section, **match):
    found = [r for r in data[section] if all(r.get(k) == v for k, v in match.items())]
    assert len(found) == 1, (section, match, found)
    return found[0]


def terms(data, member, plan, **values):
    row(data, "terms", member=member, plan=plan).update(values)


def coverage(data, line_id, plan, **values):
    row(data, "coverage", line_id=line_id, plan=plan).update(values)


def figures(result):
    return (
        result.primary.payment // R,
        result.secondary.payment // R if result.secondary else 0,
        result.patient // R,
    )


class BaselineTests(unittest.TestCase):
    def test_line_results_and_closing_balances(self):
        result = run()
        a1, a2, pt = result["aarav-29888"], result["aarav-29881"], result["priya-pt"]
        self.assertEqual((a1.primary.plan, a1.secondary.plan), ("B", "A"))
        self.assertEqual((pt.primary.plan, pt.secondary.plan), ("A", "B"))
        self.assertEqual(figures(a1), (248_000, 64_800, 17_200))
        self.assertEqual(figures(a2), (72_000, 16_200, 1_800))
        self.assertEqual(figures(pt), (22_500, 4_400, 3_100))
        self.assertEqual((a1.primary.deductible_applied, a1.secondary.deductible_applied), (20_000 * R, 10_000 * R))
        self.assertEqual((a2.primary.limit_closing, a2.secondary.limit_closing), (80_000 * R, 19_000 * R))
        self.assertEqual((pt.primary.limit_closing, pt.secondary.limit_closing), (27_500 * R, 5_600 * R))

    def test_totals(self):
        totals = evaluate(build()).totals
        self.assertEqual(totals["Aarav"]["primary"], 320_000 * R)
        self.assertEqual(totals["Aarav"]["secondary"], 81_000 * R)
        self.assertEqual(totals["Aarav"]["patient"], 19_000 * R)
        self.assertEqual(totals["Priya"]["patient"], 3_100 * R)

    def test_baseline_is_conditional_not_final(self):
        evaluation = evaluate(build())
        self.assertEqual(evaluation.status, CONDITIONAL)
        text = " ".join(c for r in evaluation.lines for c in r.conditions)
        self.assertIn("pending", text)
        self.assertIn("simulated", text)
        self.assertIn("candidate", text)
        self.assertIn("Service date is an assumption", text)


class SensitivityTests(unittest.TestCase):
    def test_secondary_limit_50000(self):
        result = run(lambda d: terms(d, "Aarav", "A", limit_remaining="50000"))
        self.assertEqual(result["aarav-29888"].secondary.payment, 50_000 * R)
        self.assertEqual(result["aarav-29881"].secondary.payment, 0)
        self.assertEqual(result["aarav-29888"].patient + result["aarav-29881"].patient, 50_000 * R)

    def test_secondary_limit_zero_applies_no_deductible(self):
        result = run(lambda d: terms(d, "Aarav", "A", limit_remaining="0"))
        self.assertEqual(result["aarav-29888"].secondary.deductible_applied, 0)
        self.assertEqual(result["aarav-29888"].patient + result["aarav-29881"].patient, 100_000 * R)

    def test_priya_secondary_allowed_5000(self):
        result = run(lambda d: coverage(d, "priya-pt", "B", allowed="5000"))["priya-pt"]
        self.assertEqual(figures(result), (22_500, 2_400, 5_100))

    def test_priya_secondary_deductible_10000(self):
        pt = run(lambda d: terms(d, "Priya", "B", deductible_remaining="10000"))["priya-pt"]
        self.assertEqual((pt.secondary.deductible_applied, pt.secondary.payment), (7_500 * R, 0))
        self.assertEqual(pt.secondary.deductible_closing, 2_500 * R)
        self.assertEqual(pt.patient, 7_500 * R)

    def test_changing_a_deductible_flows_through_the_same_path(self):
        result = run(lambda d: terms(d, "Aarav", "B", deductible_remaining="0"))
        self.assertEqual(figures(result["aarav-29888"]), (264_000, 50_400, 15_600))
        self.assertEqual(figures(result["aarav-29881"]), (72_000, 16_200, 1_800))

    def test_line_order_follows_service_date_then_supplied_order(self):
        def earlier(d):
            row(d, "lines", line_id="aarav-29881")["service_date"] = "2026-12-14"
        result = run(earlier)
        self.assertEqual(figures(result["aarav-29881"]), (56_000, 21_600, 12_400))
        self.assertEqual(figures(result["aarav-29888"]), (264_000, 59_400, 6_600))
        self.assertEqual(result["aarav-29881"].patient + result["aarav-29888"].patient, 19_000 * R)


class DataDrivenTests(unittest.TestCase):
    def test_renaming_members_and_swapping_plan_ids_changes_only_labels(self):
        names = {"Aarav": "M1", "Priya": "M2"}
        swap = {"A": "B", "B": "A"}

        def rename(d):
            for section in ("enrollments", "terms", "lines"):
                for r in d[section]:
                    r["member"] = names[r["member"]]
            for section in ("enrollments", "terms", "coverage", "authorizations"):
                for r in d[section]:
                    r["plan"] = swap[r["plan"]]

        base, swapped = run(), run(rename)
        for line_id, result in base.items():
            other = swapped[line_id]
            self.assertEqual(figures(result), figures(other))
            self.assertEqual(result.primary.plan, swap[other.primary.plan])
            self.assertEqual(result.secondary.plan, swap[other.secondary.plan])

    def test_role_change_changes_order(self):
        def flip(d):
            row(d, "enrollments", member="Aarav", plan="B")["role"] = "dependent"
            row(d, "enrollments", member="Aarav", plan="A")["role"] = "employee"
        result = run(flip)["aarav-29888"]
        self.assertEqual((result.primary.plan, result.secondary.plan), ("A", "B"))


class EdgeCaseTests(unittest.TestCase):
    def test_primary_eligibility_is_capped_at_billed_less_write_off(self):
        def change(d):
            row(d, "lines", line_id="priya-pt").update(billed="100000", write_off="30000")
            coverage(d, "priya-pt", "A", allowed="100000")
            coverage(d, "priya-pt", "B", allowed="100000")
            terms(d, "Priya", "A", deductible_remaining="0", share_percent="80", limit_remaining="100000")
        pt = run(change)["priya-pt"]
        self.assertEqual(pt.primary.eligible, 70_000 * R)
        self.assertEqual(figures(pt), (56_000, 9_600, 4_400))
        self.assertGreaterEqual(pt.patient, 0)
        self.assertTrue(any("capped" in n for n in pt.notes))

    def test_primary_exclusion_with_known_zero_write_off(self):
        pt = run(lambda d: coverage(d, "priya-pt", "A", covered=False, allowed=None))["priya-pt"]
        self.assertEqual((pt.primary.payment, pt.primary.deductible_applied), (0, 0))
        self.assertEqual(pt.secondary.eligible, 30_000 * R)
        self.assertEqual(pt.secondary.payment, 10_000 * R)  # 22,400 capped by the 10,000 limit
        self.assertEqual(pt.patient, 20_000 * R)

    def test_secondary_exclusion_applies_no_deductible(self):
        pt = run(lambda d: coverage(d, "priya-pt", "B", covered=False, allowed=None))["priya-pt"]
        self.assertEqual((pt.secondary.payment, pt.secondary.deductible_applied), (0, 0))
        self.assertEqual(pt.secondary.deductible_closing, 2_000 * R)
        self.assertEqual(pt.patient, 7_500 * R)

    def test_primary_pays_everything_collectible(self):
        def change(d):
            terms(d, "Priya", "A", deductible_remaining="0", share_percent="100", limit_remaining="50000")
        pt = run(change)["priya-pt"]
        self.assertEqual(pt.primary.payment, 30_000 * R)
        self.assertEqual((pt.secondary.eligible, pt.secondary.deductible_applied, pt.secondary.payment), (0, 0, 0))
        self.assertEqual(pt.patient, 0)

    def test_fractional_paise_round_half_up(self):
        def change(d):
            row(d, "lines", line_id="priya-pt").update(billed="1000.05", write_off="0")
            coverage(d, "priya-pt", "A", allowed="1000.05")
            terms(d, "Priya", "A", deductible_remaining="0", share_percent="90")
        pt = run(change)["priya-pt"]
        self.assertEqual(pt.primary.payment, 90_005)  # 90,004.5 paise rounds up
        self.assertEqual(round_half_up(Fraction(9, 2)), 5)
        self.assertEqual(round_half_up(Fraction(1, 2)), 1)
        self.assertEqual(round_half_up(Fraction(449, 100)), 4)

    def test_unknown_write_off_is_never_zero(self):
        result = run(lambda d: row(d, "lines", line_id="priya-pt").pop("write_off"))
        self.assertEqual(result["priya-pt"].status, HOLD)
        self.assertIsNone(result["priya-pt"].patient)

    def test_contradictory_write_off_holds(self):
        result = run(lambda d: row(d, "lines", line_id="priya-pt").update(write_off="40000"))
        self.assertEqual(result["priya-pt"].status, HOLD)

    def test_assumed_write_off_is_conditional(self):
        result = run(lambda d: row(d, "lines", line_id="priya-pt").update(write_off_basis="assumed"))
        self.assertTrue(any("write-off" in c for c in result["priya-pt"].conditions))

    def test_hold_blocks_later_lines_of_same_member_only(self):
        result = run(lambda d: row(d, "lines", line_id="aarav-29888").pop("write_off"))
        self.assertEqual(result["aarav-29888"].status, HOLD)
        self.assertEqual(result["aarav-29881"].status, HOLD)
        self.assertEqual(result["priya-pt"].status, CONDITIONAL)
        evaluation = evaluate(build(lambda d: row(d, "lines", line_id="aarav-29888").pop("write_off")))
        self.assertEqual(evaluation.status, HOLD)
        self.assertNotIn("Aarav", evaluation.totals)

    def test_missing_primary_coverage_decision_holds(self):
        def change(d):
            d["coverage"] = [c for c in d["coverage"] if not (c["line_id"] == "priya-pt" and c["plan"] == "A")]
        self.assertEqual(run(change)["priya-pt"].status, HOLD)

    def test_unknown_coverage_holds(self):
        result = run(lambda d: coverage(d, "priya-pt", "A", covered=None, allowed=None))
        self.assertEqual(result["priya-pt"].status, HOLD)

    def test_missing_policy_terms_hold(self):
        def change(d):
            d["terms"] = [t for t in d["terms"] if not (t["member"] == "Aarav" and t["plan"] == "A")]
        self.assertEqual(run(change)["aarav-29888"].status, HOLD)


class AuthorizationTests(unittest.TestCase):
    def test_denied_authorization_holds(self):
        def change(d):
            row(d, "authorizations", plan="B", code="29888")["status"] = "denied"
        self.assertEqual(run(change)["aarav-29888"].status, HOLD)

    def test_unknown_requirement_is_conditional(self):
        def change(d):
            d["authorizations"] = [a for a in d["authorizations"] if a["code"] != "29881"]
        line = run(change)["aarav-29881"]
        self.assertEqual(line.status, CONDITIONAL)
        self.assertTrue(any("unknown" in c for c in line.conditions))

    def test_approved_authorization_has_no_condition(self):
        def change(d):
            for a in d["authorizations"]:
                if a["required"]:
                    a["status"] = "approved"
        line = run(change)["aarav-29888"]
        self.assertFalse(any("Authorization" in c for c in line.conditions))


class EnrollmentTests(unittest.TestCase):
    def test_single_active_plan_has_no_secondary(self):
        def change(d):
            d["enrollments"] = [e for e in d["enrollments"] if not (e["member"] == "Aarav" and e["plan"] == "A")]
        result = run(change)["aarav-29888"]
        self.assertEqual(result.primary.plan, "B")
        self.assertIsNone(result.secondary)
        self.assertEqual(result.patient, 82_000 * R)

    def test_inactive_employee_plan_makes_dependent_plan_primary(self):
        result = run(lambda d: row(d, "enrollments", member="Aarav", plan="B").update(status="inactive"))
        self.assertEqual(result["aarav-29888"].primary.plan, "A")
        self.assertIsNone(result["aarav-29888"].secondary)

    def test_enrollment_ending_before_service_date_is_inactive(self):
        result = run(lambda d: row(d, "enrollments", member="Aarav", plan="B").update(end="2026-12-01"))
        self.assertEqual(result["aarav-29888"].primary.plan, "A")

    def test_no_enrollment_holds(self):
        def change(d):
            d["enrollments"] = [e for e in d["enrollments"] if e["member"] != "Aarav"]
        self.assertEqual(run(change)["aarav-29888"].status, HOLD)

    def test_overlapping_enrollments_hold(self):
        def change(d):
            d["enrollments"].append({"member": "Aarav", "plan": "B", "role": "employee", "start": "2026-06-01"})
        self.assertEqual(run(change)["aarav-29888"].status, HOLD)

    def test_two_employee_plans_hold_without_tie_break(self):
        result = run(lambda d: row(d, "enrollments", member="Aarav", plan="A").update(role="employee"))
        self.assertEqual(result["aarav-29888"].status, HOLD)

    def test_unknown_role_or_status_holds(self):
        self.assertEqual(
            run(lambda d: row(d, "enrollments", member="Aarav", plan="A").update(role="spouse"))["aarav-29888"].status,
            HOLD,
        )
        self.assertEqual(
            run(lambda d: row(d, "enrollments", member="Aarav", plan="A").update(status="pending"))["aarav-29888"].status,
            HOLD,
        )


class PolicyPeriodTests(unittest.TestCase):
    @staticmethod
    def split_periods(d):
        a = row(d, "terms", member="Priya", plan="A")
        a.update(period_end="2026-11-10")
        d["terms"].append(dict(a, period_start="2026-11-11", period_end="2026-12-31", deductible_remaining="1000"))

    def test_invoice_spanning_two_periods_without_per_date_charges_holds(self):
        result = run(self.split_periods)["priya-pt"]
        self.assertEqual(result.status, HOLD)
        self.assertIn("two policy periods", result.holds[0])

    def test_line_uses_the_balances_of_its_own_period(self):
        def change(d):
            self.split_periods(d)
            row(d, "lines", line_id="priya-pt").update(service_date="2026-11-12", service_end="2026-11-18")
        pt = run(change)["priya-pt"]
        self.assertEqual(pt.primary.deductible_opening, 1_000 * R)
        self.assertEqual(pt.primary.payment, 26_100 * R)

    def test_date_outside_all_periods_holds(self):
        result = run(lambda d: row(d, "lines", line_id="priya-pt").update(service_date="2027-02-01", service_end=None))
        self.assertEqual(result["priya-pt"].status, HOLD)


class InvariantGridTests(unittest.TestCase):
    def test_no_negative_balance_double_payment_or_cap_breach(self):
        for write_off in ("0", "5000", "20000", "33000"):
            for share in ("0", "50", "80", "100"):
                for deductible in ("0", "15000", "5000000"):
                    for limit in ("0", "100000", "400000"):
                        for sec_allowed in ("0", "100000", "330000"):
                            def change(d):
                                row(d, "lines", line_id="aarav-29888")["write_off"] = write_off
                                terms(d, "Aarav", "B", share_percent=share, deductible_remaining=deductible,
                                      limit_remaining=limit)
                                coverage(d, "aarav-29888", "A", allowed=sec_allowed)
                            r = run(change)["aarav-29888"]
                            label = (write_off, share, deductible, limit, sec_allowed)
                            self.assertNotEqual(r.status, HOLD, label)
                            self.assertEqual(r.billed, r.write_off + r.primary.payment + r.secondary.payment + r.patient, label)
                            self.assertGreaterEqual(r.patient, 0, label)
                            self.assertLessEqual(r.primary.payment, r.primary.limit_opening, label)
                            self.assertLessEqual(r.secondary.payment, r.secondary.limit_opening, label)
                            self.assertLessEqual(r.primary.payment, r.primary.eligible, label)
                            self.assertLessEqual(r.primary.payment + r.secondary.payment + r.write_off, r.billed, label)
                            self.assertGreaterEqual(r.primary.deductible_closing, 0, label)
                            self.assertGreaterEqual(r.secondary.limit_closing, 0, label)


def final_data():
    """Baseline with every input documented, so the claim can be finalized."""
    data = copy.deepcopy(BASE)
    for line in data["lines"]:
        line["write_off_basis"] = "documented"
        line["service_date_basis"] = "documented"
        line["code_confirmed"] = True
    for a in data["authorizations"]:
        if a["required"]:
            a["status"] = "approved"
    adjudications = {
        "aarav-29888": ("248000", "20000"),
        "aarav-29881": ("72000", "0"),
        "priya-pt": ("22500", "5000"),
    }
    for line in data["lines"]:
        payment, deductible = adjudications[line["line_id"]]
        line["primary_adjudication"] = {"payment": payment, "deductible_applied": deductible}
    return data


EXPECTED_CLOSING = {
    ("Aarav", "B"): (0, 80_000 * R), ("Aarav", "A"): (0, 19_000 * R),
    ("Priya", "A"): (0, 27_500 * R), ("Priya", "B"): (0, 5_600 * R),
}


def closing_by_member_plan(ledger):
    return {(m, p): v for (m, p, _), v in ledger.balances().items()}


class AdjudicationTests(unittest.TestCase):
    def test_complete_documented_claim_is_final_ready(self):
        evaluation = evaluate(request_from_dict(final_data()))
        self.assertEqual(evaluation.status, FINAL)
        self.assertEqual(evaluation.totals["Aarav"]["patient"], 19_000 * R)

    def test_contradictory_adjudication_holds(self):
        data = final_data()
        row(data, "lines", line_id="priya-pt")["primary_adjudication"]["payment"] = "99999"
        self.assertEqual({r.line_id: r for r in evaluate(request_from_dict(data)).lines}["priya-pt"].status, HOLD)

    def test_adjudication_differing_from_mock_terms_is_used_and_noted(self):
        data = final_data()
        row(data, "lines", line_id="priya-pt")["primary_adjudication"]["payment"] = "20000"
        pt = {r.line_id: r for r in evaluate(request_from_dict(data)).lines}["priya-pt"]
        self.assertEqual(pt.primary.payment, 20_000 * R)
        self.assertEqual(pt.secondary.eligible, 10_000 * R)
        self.assertTrue(any("differs" in n for n in pt.notes))


class LedgerTests(unittest.TestCase):
    def test_estimate_cannot_be_finalized(self):
        ledger = Ledger()
        with self.assertRaises(NotFinal):
            ledger.finalize("c1", build())
        self.assertEqual(ledger.balances(), {})

    def test_finalize_records_balances_once_and_identical_retry_is_a_no_op(self):
        ledger, request = Ledger(), request_from_dict(final_data())
        first = ledger.finalize("c1", request)
        after_first = ledger.balances()
        self.assertEqual(closing_by_member_plan(ledger), EXPECTED_CLOSING)
        self.assertIs(ledger.finalize("c1", request), first)
        self.assertEqual(ledger.balances(), after_first)

    def test_changed_payload_under_same_claim_id_requires_reconciliation(self):
        ledger = Ledger()
        ledger.finalize("c1", request_from_dict(final_data()))
        changed = final_data()
        row(changed, "lines", line_id="priya-pt")["billed"] = "31000"
        with self.assertRaises(ReconciliationRequired):
            ledger.finalize("c1", request_from_dict(changed))
        self.assertEqual(closing_by_member_plan(ledger), EXPECTED_CLOSING)

    def test_claim_dated_before_a_finalized_claim_requires_reconciliation(self):
        ledger = Ledger()
        ledger.finalize("c1", request_from_dict(final_data()))
        late = final_data()
        late["lines"] = [dict(row(late, "lines", line_id="aarav-29881"), line_id="late", service_date="2026-12-01")]
        late["coverage"] = [dict(c, line_id="late") for c in late["coverage"] if c["line_id"] == "aarav-29881"]
        with self.assertRaises(ReconciliationRequired):
            ledger.finalize("c2", request_from_dict(late))
        self.assertEqual(closing_by_member_plan(ledger), EXPECTED_CLOSING)

    def test_retry_after_secondary_timeout_updates_each_balance_once(self):
        ledger, request = Ledger(), request_from_dict(final_data())
        succeeded, state = [], {"failed": False}

        def submit(claim_id, result, leg):
            if result.line_id == "aarav-29888" and leg.plan == "A" and not state["failed"]:
                state["failed"] = True
                raise TimeoutError("insurer 1 timed out")
            succeeded.append((result.line_id, leg.plan))

        with self.assertRaises(InsurerCallFailed):
            ledger.finalize("c1", request, submit)
        partial = closing_by_member_plan(ledger)
        self.assertEqual(partial[("Aarav", "B")], (0, 152_000 * R))  # primary applied once
        self.assertEqual(partial[("Aarav", "A")], (10_000 * R, 100_000 * R))  # secondary untouched

        ledger.finalize("c1", request, submit)
        ledger.finalize("c1", request, submit)  # a further retry does nothing
        self.assertEqual(closing_by_member_plan(ledger), EXPECTED_CLOSING)
        self.assertEqual(len(succeeded), len(set(succeeded)))
        self.assertEqual(len(succeeded), 6)  # three lines, a primary and a secondary leg each


class FormattingTests(unittest.TestCase):
    def test_paise_parsing(self):
        self.assertEqual(paise("3,50,000"), 35_000_000)
        self.assertEqual(paise("1000.05"), 100_005)
        with self.assertRaises(ValueError):
            paise("1.005")
        with self.assertRaises(ValueError):
            paise("abc")

    def test_inr_format(self):
        self.assertEqual(inr(35_000_000), "₹3,50,000")
        self.assertEqual(inr(5), "₹0.05")
        self.assertEqual(inr(12_345_678_900), "₹12,34,56,789")


if __name__ == "__main__":
    unittest.main()
