"""Regression tests for the payment-integrity rules.

Decisions encoded here:
  * A repeated member + procedure + overlapping dates under a new claim id is held for
    reconciliation, with no payment or balance change. Different verified service ids
    prove a legitimate repeat.
  * An assumed service date keeps the result a conditional estimate and blocks finalization.
  * Ambiguous plan order holds. No tie-break exists unless the mock policy defines one.
"""

import sys
import unittest
from dataclasses import replace
from datetime import date
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from support import (  # noqa: E402
    R, ClaimLine, Enrollment, LineCoverage, data, final_data, follow_on_claim, mini, request_from_dict, row,
)
from duco.cob import (  # noqa: E402
    CONDITIONAL, FINAL, HOLD, InsurerCallFailed, Ledger, NotFinal, ReconciliationRequired, evaluate,
)
from duco.mock_data import render  # noqa: E402
from duco.insurers import InsurerError, InsurerTimeout, MockInsurerAPI  # noqa: E402


ISSUER = "clinic-billing"


class InsurerPaymentRetryTests(unittest.TestCase):
    def setUp(self):
        self.api = MockInsurerAPI.from_file(Path(__file__).resolve().parents[1] / "fixtures" / "insurer_data.json")
        self.request = request_from_dict(final_data())

    def test_timeout_after_insurer_records_secondary_payment(self):
        ledger = Ledger()
        expected = Ledger()
        expected_result = expected.finalize("claim", self.request)
        line = expected_result.lines[0]
        primary_key = ("claim", line.line_id, line.primary.plan)
        secondary_key = ("claim", line.line_id, line.secondary.plan)
        self.api.inject_fault(
            "payment_recorded", InsurerTimeout("acknowledgment lost"),
            when=lambda args: args[0] == secondary_key,
        )

        with self.assertRaises(InsurerCallFailed):
            ledger.finalize("claim", self.request, insurer=self.api)
        self.assertIn(secondary_key, self.api.recorded_payments())
        secondary_balance_key = (line.member, line.secondary.plan, line.secondary.period_start)
        opening = next(
            (term.deductible_remaining, term.limit_remaining) for term in self.request.terms
            if (term.member, term.plan, term.period_start) == secondary_balance_key
        )
        self.assertEqual(ledger.balances()[secondary_balance_key], opening)
        with self.assertRaises(ReconciliationRequired):
            ledger.finalize("claim", self.request)

        self.assertEqual(ledger.finalize("claim", self.request, insurer=self.api), expected_result)
        self.assertEqual(ledger.balances(), expected.balances())
        ledger.finalize("claim", self.request, insurer=self.api)
        submissions = [args[0] for method, args in self.api.calls if method == "submit_payment"]
        recordings = [args[0] for method, args in self.api.calls if method == "payment_recorded"]
        self.assertEqual(submissions.count(primary_key), 1)
        self.assertEqual(submissions.count(secondary_key), 2)
        self.assertEqual(recordings.count(secondary_key), 1)
        self.assertCountEqual(recordings, self.api.recorded_payments().keys())

    def test_same_key_cannot_change_payment(self):
        evaluation = evaluate(self.request)
        line = evaluation.lines[0]
        leg = line.primary
        key = ("claim", line.line_id, leg.plan)
        self.assertTrue(self.api.submit_payment(key, line.member, leg))
        with self.assertRaises(InsurerError):
            self.api.submit_payment(key, line.member, replace(leg, payment=leg.payment + 1))
        self.assertEqual(self.api.recorded_payments(), {key: (line.member, leg)})


def with_service_ids(d):
    for line in d["lines"]:
        line["service_id"] = "svc-" + line["line_id"]
        line["service_id_source"] = ISSUER
    return d


def only(d, member):
    prefix = member.lower()
    d["lines"] = [l for l in d["lines"] if l["member"] == member]
    d["coverage"] = [c for c in d["coverage"] if c["line_id"].startswith(prefix)]
    return d


def by_plan(ledger):
    return {(m, p): v for (m, p, _), v in ledger.balances().items()}


def fail_once(line_id, plan, response=None):
    state = {"armed": True}

    def submit(claim_id, result, leg):
        if state["armed"] and (result.line_id, leg.plan) == (line_id, plan):
            state["armed"] = False
            if response is None:
                raise TimeoutError("insurer timed out")
            return response
    return submit


class DuplicateServiceTests(unittest.TestCase):
    def setUp(self):
        self.ledger = Ledger()
        self.ledger.finalize("c1", request_from_dict(with_service_ids(final_data())))
        self.after_c1 = self.ledger.balances()

    def repeat(self, service_id, date_="2026-12-15", code="29881", source=ISSUER):
        d = follow_on_claim(final_data(), "n1", "10000", "0", "10000", "8000", date_=date_)
        d["lines"][0]["code"] = code
        if service_id is not None:
            d["lines"][0]["service_id"] = service_id
            d["lines"][0]["service_id_source"] = source
        return request_from_dict(d)

    def assertRejected(self, request, claim_id="c2"):
        calls = []
        with self.assertRaises(ReconciliationRequired):
            self.ledger.finalize(claim_id, request, lambda *a: calls.append(a))
        self.assertEqual(calls, [], "no insurer call may be made")
        self.assertEqual(self.ledger.balances(), self.after_c1, "no balance may change")

    def test_repeat_without_a_service_id_is_held_for_reconciliation(self):
        self.assertRejected(self.repeat(None))

    def test_repeat_with_the_same_service_id_is_held(self):
        self.assertRejected(self.repeat("svc-aarav-29881"))

    def test_repeat_with_distinct_service_ids_is_a_legitimate_repeat(self):
        evaluation = self.ledger.finalize("c2", self.repeat("svc-other"))
        self.assertEqual(evaluation.status, FINAL)
        self.assertEqual(by_plan(self.ledger)[("Aarav", "B")], (0, 72_000 * R))

    def test_different_ids_from_different_issuers_prove_nothing(self):
        # "svc-other" (insurer system) and "svc-aarav-29881" (clinic system) cannot be compared.
        self.assertRejected(self.repeat("svc-other", source="insurer-claims"))

    def test_the_same_id_text_from_different_issuers_is_still_not_proof_of_a_separate_service(self):
        self.assertRejected(self.repeat("svc-aarav-29881", source="insurer-claims"))

    def test_ids_are_compared_only_within_the_same_issuer_and_namespace(self):
        self.assertEqual(self.ledger.finalize("c2", self.repeat("svc-other", source=ISSUER)).status, FINAL)

    def test_an_id_without_an_issuer_is_accepted_by_nothing(self):
        d = follow_on_claim(final_data(), "n1", "10000", "0", "10000", "8000")
        d["lines"][0]["service_id"] = "svc-other"
        with self.assertRaisesRegex(ValueError, "together"):
            request_from_dict(d)
        d["lines"][0].pop("service_id")
        d["lines"][0]["service_id_source"] = ISSUER
        with self.assertRaisesRegex(ValueError, "together"):
            request_from_dict(d)

    def test_an_id_with_no_issuer_set_directly_on_the_engine_proves_nothing(self):
        mine = dict(member="M", code="C", start=date(2026, 6, 1), end=date(2026, 6, 1))
        a = dict(mine, service_id="a", service_source=None)
        b = dict(mine, service_id="b", service_source=None)
        self.assertTrue(Ledger._same_service(a, b))
        self.assertTrue(Ledger._same_service(dict(a, service_source="X"), dict(b, service_source=None)))
        self.assertTrue(Ledger._same_service(dict(a, service_source="X"), dict(b, service_source="Y")))
        self.assertFalse(Ledger._same_service(dict(a, service_source="X"), dict(b, service_source="X")))
        self.assertTrue(Ledger._same_service(dict(a, service_source="X"), dict(a, service_source="X")))

    def test_one_side_without_a_service_id_cannot_prove_a_distinct_service(self):
        existing = Ledger()
        d = final_data()  # no service ids at all
        existing.finalize("c1", request_from_dict(d))
        again = self.repeat("svc-other")
        with self.assertRaises(ReconciliationRequired):
            existing.finalize("c2", again)

    def test_different_procedure_on_the_same_day_is_not_a_repeat(self):
        d = follow_on_claim(final_data(), "n1", "10000", "0", "10000", "8000", date_="2026-12-15")
        d["lines"][0]["code"] = "99999"
        d["authorizations"] += [{"plan": "A", "code": "99999", "required": False},
                                {"plan": "B", "code": "99999", "required": False}]
        self.assertEqual(self.ledger.finalize("c2", request_from_dict(d)).status, FINAL)

    def test_same_procedure_on_a_different_day_is_not_a_repeat(self):
        self.assertEqual(self.ledger.finalize("c2", self.repeat(None, date_="2026-12-16")).status, FINAL)

    def test_a_different_member_with_the_same_procedure_and_date_is_not_a_repeat(self):
        d = final_data()
        d["lines"] = [dict(row(d, "lines", line_id="priya-pt"), line_id="p2", code="29881", service_date="2026-12-15",
                           service_end=None, billed="1000", write_off="0",
                           primary_adjudication={"payment": "0", "deductible_applied": "0"})]
        d["coverage"] = [{"line_id": "p2", "plan": "A", "covered": False}, {"line_id": "p2", "plan": "B", "covered": False}]
        d["authorizations"] += []
        evaluation = self.ledger.finalize("c2", request_from_dict(d))
        self.assertEqual(evaluation.lines[0].member, "Priya")

    def test_overlapping_date_ranges_for_the_same_procedure_are_held(self):
        d = final_data()
        d["lines"] = [dict(row(d, "lines", line_id="priya-pt"), line_id="p2", service_date="2026-11-15",
                           service_end="2026-11-25")]
        d["coverage"] = [dict(c, line_id="p2") for c in d["coverage"] if c["line_id"] == "priya-pt"]
        self.assertRejected(request_from_dict(d))

    def test_adjacent_ranges_do_not_overlap(self):
        a = dict(member="M", code="C", start=date(2026, 11, 4), end=date(2026, 11, 18), service_id=None,
                 service_source=None)
        b = dict(a, start=date(2026, 11, 19), end=date(2026, 11, 25))
        c = dict(a, start=date(2026, 11, 18), end=date(2026, 11, 25))
        self.assertFalse(Ledger._same_service(a, b))
        self.assertTrue(Ledger._same_service(a, c))  # sharing one day is an overlap
        self.assertFalse(Ledger._same_service(a, dict(a, member="N")))
        self.assertFalse(Ledger._same_service(a, dict(a, code="D")))

    def test_rejected_claim_is_not_recorded_so_a_corrected_claim_can_use_the_id(self):
        self.assertRejected(self.repeat(None))
        self.assertEqual(self.ledger.finalize("c2", self.repeat("svc-other")).status, FINAL)

    def test_rejection_does_not_disturb_the_original_claim(self):
        self.assertRejected(self.repeat(None))
        self.ledger.finalize("c1", request_from_dict(with_service_ids(final_data())))
        self.assertEqual(self.ledger.balances(), self.after_c1)

    def test_a_claim_that_was_never_finalized_does_not_register_its_services(self):
        ledger = Ledger()
        estimate = data()
        with self.assertRaises(NotFinal):
            ledger.finalize("e1", request_from_dict(estimate))
        self.assertEqual(ledger.finalize("c1", request_from_dict(final_data())).status, FINAL)

    def test_an_incomplete_claim_still_registers_its_services(self):
        ledger = Ledger()
        request = request_from_dict(only(final_data(), "Aarav"))
        with self.assertRaises(InsurerCallFailed):
            ledger.finalize("c1", request, fail_once("aarav-29888", "A"))
        before = ledger.balances()
        with self.assertRaises(ReconciliationRequired):
            ledger.finalize("c2", request_from_dict(only(final_data(), "Aarav")))
        self.assertEqual(ledger.balances(), before)

    def test_duplicate_lines_inside_one_claim_are_held_unless_ids_differ(self):
        def two_lines(id_a, id_b):
            d = final_data()
            first = row(d, "lines", line_id="aarav-29881")
            if id_a is not None:
                first.update(service_id=id_a, service_id_source=ISSUER)
            extra = dict(first, line_id="aarav-29881-b", billed="10000", write_off="0",
                         primary_adjudication={"payment": "8000", "deductible_applied": "0"})
            if id_b is None:
                extra.pop("service_id", None)
                extra.pop("service_id_source", None)
            else:
                extra.update(service_id=id_b, service_id_source=ISSUER)
            d["lines"].append(extra)
            d["coverage"] += [dict(c, line_id="aarav-29881-b", allowed="10000")
                              for c in d["coverage"] if c["line_id"] == "aarav-29881"]
            return request_from_dict(d)

        for ids in ((None, None), ("s", None), ("s", "s")):
            with self.assertRaises(ReconciliationRequired, msg=ids):
                Ledger().finalize("c1", two_lines(*ids))
        self.assertEqual(Ledger().finalize("c1", two_lines("s1", "s2")).status, FINAL)

    def test_estimates_are_not_blocked_by_duplicates(self):
        # evaluate() is a pure estimate and never consults the ledger.
        self.assertEqual(evaluate(request_from_dict(data())).status, CONDITIONAL)


class IncompleteClaimTests(unittest.TestCase):
    def setUp(self):
        self.ledger = Ledger()
        self.request = request_from_dict(final_data())

    def follow(self):
        return request_from_dict(follow_on_claim(final_data(), "n1", "10000", "0", "10000", "8000"))

    def test_new_claim_cannot_use_balances_of_an_incomplete_claim(self):
        with self.assertRaises(InsurerCallFailed):
            self.ledger.finalize("c1", self.request, fail_once("aarav-29888", "A"))
        partial = self.ledger.balances()
        calls = []
        with self.assertRaises(ReconciliationRequired) as caught:
            self.ledger.finalize("c2", self.follow(), lambda *a: calls.append(a))
        self.assertIn("c1", str(caught.exception))
        self.assertEqual((calls, self.ledger.balances()), ([], partial))

    def test_after_the_first_claim_completes_the_follow_on_sees_its_final_balances(self):
        with self.assertRaises(InsurerCallFailed):
            self.ledger.finalize("c1", self.request, fail_once("aarav-29888", "A"))
        with self.assertRaises(ReconciliationRequired):
            self.ledger.finalize("c2", self.follow())
        self.ledger.finalize("c1", self.request)
        evaluation = self.ledger.finalize("c2", self.follow())
        line = evaluation.lines[0]
        self.assertEqual((line.primary.payment, line.secondary.payment), (800_000, 180_000))
        self.assertEqual(by_plan(self.ledger)[("Aarav", "A")], (0, 17_200 * R))

    def test_a_declined_response_leaves_the_claim_incomplete_and_blocks_follow_ons(self):
        with self.assertRaises(InsurerCallFailed):
            self.ledger.finalize("c1", self.request, fail_once("aarav-29888", "A", response=False))
        with self.assertRaises(ReconciliationRequired):
            self.ledger.finalize("c2", self.follow())
        self.ledger.finalize("c1", self.request)  # insurer now accepts
        self.assertEqual(by_plan(self.ledger)[("Aarav", "A")], (0, 19_000 * R))

    def test_a_claim_for_another_member_is_not_blocked(self):
        with self.assertRaises(InsurerCallFailed):
            self.ledger.finalize("c1", request_from_dict(only(final_data(), "Aarav")), fail_once("aarav-29888", "A"))
        priya = self.ledger.finalize("c2", request_from_dict(only(final_data(), "Priya")))
        self.assertEqual(priya.status, FINAL)
        self.assertEqual(by_plan(self.ledger)[("Priya", "A")], (0, 27_500 * R))

    def test_a_claim_in_another_policy_period_is_not_blocked(self):
        with self.assertRaises(InsurerCallFailed):
            self.ledger.finalize("c1", request_from_dict(only(final_data(), "Aarav")), fail_once("aarav-29888", "A"))
        d = follow_on_claim(final_data(), "n1", "10000", "0", "10000", "8000", date_="2027-02-01")
        d["terms"] = [dict(t, period_start="2027-01-01", period_end="2027-12-31") for t in d["terms"]]
        self.assertEqual(self.ledger.finalize("c2", request_from_dict(d)).status, FINAL)

    def test_retrying_the_incomplete_claim_itself_is_never_blocked(self):
        with self.assertRaises(InsurerCallFailed):
            self.ledger.finalize("c1", self.request, fail_once("aarav-29888", "A"))
        self.assertEqual(self.ledger.finalize("c1", self.request).status, FINAL)

    def test_a_claim_that_keeps_failing_keeps_blocking_without_changing_anything(self):
        def always_fail(*_):
            raise ConnectionError("down")
        with self.assertRaises(InsurerCallFailed):
            self.ledger.finalize("c1", self.request, always_fail)
        before = self.ledger.balances()
        for _ in range(3):
            with self.assertRaises(ReconciliationRequired):
                self.ledger.finalize("c2", self.follow())
        self.assertEqual(self.ledger.balances(), before)


class EmptyAndConditionalTests(unittest.TestCase):
    def test_empty_claim_is_reported_as_a_hold_with_a_reason(self):
        text = render(evaluate(replace(mini(), lines=())))
        self.assertIn("Overall status: hold", text)
        self.assertIn("HOLD: The claim has no lines", text)

    def test_assumed_service_date_gives_a_conditional_estimate_that_cannot_be_finalized(self):
        d = final_data()
        row(d, "lines", line_id="aarav-29888")["service_date_basis"] = "assumed"
        evaluation = evaluate(request_from_dict(d))
        self.assertEqual(evaluation.status, CONDITIONAL)
        flagged = next(r for r in evaluation.lines if r.line_id == "aarav-29888")
        self.assertIn("Service date is an assumption", " ".join(flagged.conditions))
        ledger = Ledger()
        with self.assertRaises(NotFinal):
            ledger.finalize("c1", request_from_dict(d))
        self.assertEqual(ledger.balances(), {})

    def test_confirming_the_date_makes_the_same_claim_final(self):
        d = final_data()
        row(d, "lines", line_id="aarav-29888")["service_date_basis"] = "documented"
        self.assertEqual(Ledger().finalize("c1", request_from_dict(d)).status, FINAL)

    def test_ambiguous_plan_order_holds_with_no_invented_tie_break(self):
        # Both plans employee, then both plans dependent.
        for roles in (("employee", "employee"), ("dependent", "dependent")):
            d = final_data()
            row(d, "enrollments", member="Aarav", plan="B")["role"] = roles[0]
            row(d, "enrollments", member="Aarav", plan="A")["role"] = roles[1]
            evaluation = evaluate(request_from_dict(d))
            aarav = [r for r in evaluation.lines if r.member == "Aarav"]
            self.assertTrue(all(r.status == HOLD for r in aarav), roles)
            self.assertIn("no other tie-break", aarav[0].holds[0])
            with self.assertRaises(NotFinal):
                Ledger().finalize("c1", request_from_dict(d))


class ServiceRangeTests(unittest.TestCase):
    EMPLOYEE_START = date(2026, 1, 1)

    def enrollments(self, employee_end=None, dependent_start=date(2026, 1, 1)):
        return [Enrollment("M", "P", "employee", self.EMPLOYEE_START, employee_end),
                Enrollment("M", "S", "dependent", dependent_start)]

    def result(self, **kw):
        end = kw.pop("end", date(2026, 6, 20))
        return evaluate(mini(line={"service_end": end}, **kw)).lines[0]

    def test_secondary_plan_starting_inside_the_range_holds(self):
        r = self.result(enrollments=self.enrollments(dependent_start=date(2026, 6, 10)))
        self.assertEqual(r.status, HOLD)
        self.assertIn("2026-06-10", r.holds[0])

    def test_employee_plan_ending_inside_the_range_holds(self):
        r = self.result(enrollments=self.enrollments(employee_end=date(2026, 6, 19)))
        self.assertEqual(r.status, HOLD)

    def test_employee_plan_ending_on_the_last_day_of_the_range_is_fine(self):
        r = self.result(enrollments=self.enrollments(employee_end=date(2026, 6, 20)))
        self.assertEqual(r.status, CONDITIONAL)

    def test_secondary_plan_ending_on_the_last_day_of_the_range_is_fine(self):
        enrollments = [Enrollment("M", "P", "employee", self.EMPLOYEE_START),
                       Enrollment("M", "S", "dependent", self.EMPLOYEE_START, date(2026, 6, 20))]
        self.assertEqual(self.result(enrollments=enrollments).status, CONDITIONAL)

    def test_secondary_plan_ending_inside_the_range_holds(self):
        enrollments = [Enrollment("M", "P", "employee", self.EMPLOYEE_START),
                       Enrollment("M", "S", "dependent", self.EMPLOYEE_START, date(2026, 6, 10))]
        self.assertEqual(self.result(enrollments=enrollments).status, HOLD)

    def test_an_enrollment_ending_after_the_range_is_fine(self):
        self.assertEqual(self.result(enrollments=self.enrollments(employee_end=date(2026, 6, 21))).status, CONDITIONAL)

    def test_other_members_enrollments_do_not_matter(self):
        enrollments = self.enrollments() + [Enrollment("N", "P", "dependent", date(2026, 6, 10))]
        self.assertEqual(self.result(enrollments=enrollments).status, CONDITIONAL)

    def terms_in_three_periods(self, gap=False):
        base = mini()
        p1 = replace(base.terms[0], period_end=date(2026, 6, 10))
        p2 = replace(base.terms[0], period_start=date(2026, 6, 11), period_end=date(2026, 6, 15))
        p3 = replace(base.terms[0], period_start=date(2026, 6, 20 if gap else 16), period_end=date(2026, 12, 31))
        return (p1, p2, p3, base.terms[1])

    def test_range_spanning_three_policy_periods_holds(self):
        r = self.result(terms=self.terms_in_three_periods(), end=date(2026, 6, 25))
        self.assertEqual(r.status, HOLD)
        self.assertIn("two policy periods", r.holds[0])

    def test_range_with_a_gap_between_policy_periods_holds(self):
        r = self.result(terms=self.terms_in_three_periods(gap=True), end=date(2026, 6, 25))
        self.assertEqual(r.status, HOLD)

    def test_range_whose_last_day_has_no_policy_terms_holds(self):
        base = mini()
        short = (replace(base.terms[0], period_end=date(2026, 6, 10)), base.terms[1])
        self.assertEqual(self.result(terms=short, end=date(2026, 6, 25)).status, HOLD)

    def test_range_inside_one_period_ignores_periods_elsewhere(self):
        base = mini()
        other = replace(base.terms[0], period_start=date(2027, 1, 1), period_end=date(2027, 12, 31))
        self.assertEqual(self.result(terms=base.terms + (other,)).status, CONDITIONAL)


if __name__ == "__main__":
    unittest.main()
