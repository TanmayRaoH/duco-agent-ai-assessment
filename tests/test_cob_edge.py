"""Edge-case, exception and property tests for duco.cob."""

import math
import random
import sys
import threading
import unittest
from dataclasses import replace
from datetime import date
from fractions import Fraction
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from support import (  # noqa: E402
    R, ClaimLine, ClaimRequest, Enrollment, LineCoverage, PlanTerms, Authorization,
    data, final_data, follow_on_claim, lines_of, mini, one, row, request_from_dict,
)
from duco.cob import (  # noqa: E402
    CONDITIONAL, FINAL, HOLD, Adjudication, InsurerCallFailed, Ledger, NotFinal,
    ReconciliationRequired, apply_plan, evaluate, request_digest, round_half_up,
)

NO_AUTH = (Authorization("P", "C1", False), Authorization("S", "C1", False))


def final_kwargs(**kw):
    out = dict(line={"primary_adjudication": Adjudication(80_000, 0)}, auth=NO_AUTH)
    out.update(kw)
    return out


def figures(result):
    return (result.primary.payment, result.secondary.payment if result.secondary else 0, result.patient)


class ArithmeticBoundaryTests(unittest.TestCase):
    def test_default_scenario(self):
        self.assertEqual(figures(one()), (80_000, 16_000, 4_000))

    def test_write_off_equal_to_billed_leaves_nothing_to_pay(self):
        r = one(billed=100_000, write_off=100_000, p={"deductible_remaining": 5_000})
        self.assertEqual((r.primary.eligible, r.primary.payment, r.primary.deductible_applied), (0, 0, 0))
        self.assertEqual((r.secondary.eligible, r.patient), (0, 0))
        self.assertEqual(r.primary.deductible_closing, 5_000)

    def test_both_plans_exclude_the_line(self):
        r = one(pc={"covered": False, "allowed": None}, sc={"covered": False, "allowed": None},
                p={"deductible_remaining": 5_000}, s={"deductible_remaining": 3_000})
        self.assertEqual(figures(r), (0, 0, 100_000))
        self.assertEqual((r.primary.deductible_closing, r.secondary.deductible_closing), (5_000, 3_000))

    def test_covered_line_with_zero_allowed_amount(self):
        r = one(pc={"allowed": 0})
        self.assertEqual((r.primary.eligible, r.primary.payment), (0, 0))
        self.assertEqual(figures(r), (0, 80_000, 20_000))

    def test_zero_share_still_consumes_the_deductible(self):
        r = one(p={"share": Fraction(0), "deductible_remaining": 5_000})
        self.assertEqual((r.primary.deductible_applied, r.primary.payment, r.primary.deductible_closing), (5_000, 0, 0))
        self.assertEqual(figures(r), (0, 80_000, 20_000))

    def test_full_share_leaves_secondary_nothing(self):
        r = one(p={"share": Fraction(1)})
        self.assertEqual(figures(r), (100_000, 0, 0))
        self.assertEqual((r.secondary.eligible, r.secondary.deductible_applied), (0, 0))

    def test_deductible_larger_than_eligible_amount(self):
        r = one(p={"deductible_remaining": 500_000})
        self.assertEqual((r.primary.deductible_applied, r.primary.payment, r.primary.deductible_closing),
                         (100_000, 0, 400_000))
        self.assertEqual(figures(r), (0, 80_000, 20_000))

    def test_single_paise_charge_rounds_a_half_up(self):
        r = one(billed=1, pc={"allowed": 1}, sc={"allowed": 1}, p={"share": Fraction(1, 2)})
        self.assertEqual(figures(r), (1, 0, 0))

    def test_rounding_happens_before_the_cap(self):
        r = one(billed=100, pc={"allowed": 100}, sc={"allowed": 100}, p={"share": Fraction(1, 3)})
        self.assertEqual(figures(r), (33, 54, 13))  # 33.33 -> 33; 67 * 0.8 = 53.6 -> 54

    def test_tie_below_one_paise_rounds_up(self):
        r = one(billed=5, pc={"allowed": 5}, sc={"allowed": 5}, p={"share": Fraction(1, 10)})
        self.assertEqual(r.primary.payment, 1)

    def test_payout_limit_caps_the_payment_but_the_deductible_is_still_used(self):
        r = one(p={"deductible_remaining": 20_000, "share": Fraction(1), "limit_remaining": 30_000})
        self.assertEqual((r.primary.deductible_applied, r.primary.payment, r.primary.limit_closing), (20_000, 30_000, 0))
        self.assertEqual(figures(r), (30_000, 56_000, 14_000))

    def test_exhausted_primary_limit_applies_no_deductible(self):
        r = one(p={"limit_remaining": 0, "deductible_remaining": 5_000})
        self.assertEqual((r.primary.payment, r.primary.deductible_applied, r.primary.deductible_closing), (0, 0, 5_000))
        self.assertEqual(figures(r), (0, 80_000, 20_000))

    def test_secondary_allowed_below_collectible_balance(self):
        r = one(sc={"allowed": 5_000})
        self.assertEqual((r.secondary.eligible, r.secondary.payment, r.patient), (5_000, 4_000, 16_000))

    def test_secondary_deductible_below_collectible_balance(self):
        r = one(s={"deductible_remaining": 5_000})
        self.assertEqual((r.secondary.deductible_applied, r.secondary.payment, r.patient), (5_000, 12_000, 8_000))

    def test_very_large_amounts_stay_exact(self):
        big = 10 ** 15
        r = one(billed=big, pc={"allowed": big}, sc={"allowed": big},
                p={"limit_remaining": 10 ** 17}, s={"limit_remaining": 10 ** 17})
        self.assertEqual(figures(r), (8 * 10 ** 14, 16 * 10 ** 13, 4 * 10 ** 13))

    def test_unusual_share_fractions(self):
        r = one(p={"share": Fraction(1, 7)}, billed=700, pc={"allowed": 700}, sc={"allowed": 700})
        self.assertEqual(r.primary.payment, 100)

    def test_apply_plan_direct(self):
        third = Fraction(1, 3)
        self.assertEqual(apply_plan(100, True, 0, 100, third), (0, 33))
        self.assertEqual(apply_plan(150, True, 0, 1_000, third), (0, 50))
        self.assertEqual(apply_plan(3, True, 0, 10, Fraction(1, 2)), (0, 2))
        self.assertEqual(apply_plan(5, True, 0, 10, Fraction(1, 10)), (0, 1))
        self.assertEqual(apply_plan(100, False, 10, 100, Fraction(1)), (0, 0))
        self.assertEqual(apply_plan(0, True, 10, 100, Fraction(1)), (0, 0))
        self.assertEqual(apply_plan(-5, True, 10, 100, Fraction(1)), (0, 0))
        self.assertEqual(apply_plan(100, True, 10, 0, Fraction(1)), (0, 0))
        self.assertEqual(apply_plan(100, True, 10, -1, Fraction(1)), (0, 0))
        self.assertEqual(apply_plan(100, True, 100, 100, Fraction(1)), (100, 0))

    def test_round_half_up_matches_floor_of_value_plus_half(self):
        for den in range(1, 15):
            for num in range(0, 200):
                value = Fraction(num, den)
                self.assertEqual(round_half_up(value), math.floor(value + Fraction(1, 2)), (num, den))


class HoldReasonTests(unittest.TestCase):
    def assertHold(self, request, text):
        result = evaluate(request).lines[0]
        self.assertEqual(result.status, HOLD, result)
        self.assertIn(text, result.holds[0])
        self.assertIsNone(result.primary)
        self.assertIsNone(result.patient)
        self.assertEqual(evaluate(request).closing, {})

    def test_charge_and_write_off_validation(self):
        self.assertHold(mini(billed=0), "positive")
        self.assertHold(mini(billed=-1), "positive")
        self.assertHold(mini(billed=100_000.0), "positive")
        self.assertHold(mini(billed=True), "positive")
        self.assertHold(mini(write_off=None), "missing")
        self.assertHold(mini(write_off=-1), "contradictory")
        self.assertHold(mini(write_off=100_001), "contradictory")
        self.assertHold(mini(write_off=0.0), "contradictory")
        self.assertHold(mini(write_off="0"), "contradictory")
        self.assertHold(mini(line={"write_off_basis": "guess"}), "basis")
        self.assertHold(mini(line={"service_date_basis": "guess"}), "basis")
        self.assertHold(mini(line={"service_end": date(2026, 5, 1)}), "before")

    def test_enrollment_validation(self):
        employee = Enrollment("M", "P", "employee", date(2026, 1, 1))
        dependent = Enrollment("M", "S", "dependent", date(2026, 1, 1))
        self.assertHold(mini(enrollments=[]), "No active enrollment")
        self.assertHold(mini(enrollments=[replace(employee, status="pending"), dependent]), "not recognised")
        self.assertHold(mini(enrollments=[replace(employee, role="spouse"), dependent]), "not recognised")
        self.assertHold(mini(enrollments=[replace(employee, end=date(2025, 1, 1)), dependent]), "inverted")
        self.assertHold(mini(enrollments=[employee, replace(employee, start=date(2026, 3, 1)), dependent]), "Overlapping")
        self.assertHold(mini(enrollments=[employee, dependent, Enrollment("M", "X", "dependent", date(2026, 1, 1))]),
                        "more than two")
        self.assertHold(mini(enrollments=[employee, replace(dependent, role="employee")]), "Cannot order")
        self.assertHold(mini(enrollments=[replace(employee, role="dependent"), dependent]), "Cannot order")

    def test_future_dated_enrollment_is_not_active_yet(self):
        employee = Enrollment("M", "P", "employee", date(2026, 7, 1))
        dependent = Enrollment("M", "S", "dependent", date(2026, 1, 1))
        r = evaluate(mini(enrollments=[employee, dependent])).lines[0]
        self.assertEqual((r.primary.plan, r.secondary), ("S", None))

    def test_terms_validation(self):
        self.assertHold(mini(terms=[]), "No policy terms")
        self.assertHold(mini(p={"deductible_remaining": -1}), "non-negative")
        self.assertHold(mini(p={"limit_remaining": 1.5}), "non-negative")
        self.assertHold(mini(p={"limit_remaining": True}), "non-negative")
        self.assertHold(mini(p={"share": Fraction(3, 2)}), "between 0 and 1")
        self.assertHold(mini(p={"share": Fraction(-1, 2)}), "between 0 and 1")
        self.assertHold(mini(p={"share": 0.8}), "between 0 and 1")
        self.assertHold(mini(s={"period_start": date(2026, 7, 1)}), "No policy terms")
        self.assertHold(mini(p={"period_end": date(2025, 12, 31)}), "No policy terms")
        base = mini()
        overlapping = replace(base, terms=base.terms + (replace(base.terms[0], period_start=date(2026, 5, 1)),))
        self.assertHold(overlapping, "Overlapping policy periods")

    def test_coverage_validation(self):
        good = mini().coverage
        self.assertHold(mini(coverage=[good[0]]), "No coverage decision")
        self.assertHold(mini(coverage=[good[0], good[0], good[1]]), "Conflicting coverage")
        self.assertHold(mini(pc={"covered": None}), "unknown")
        self.assertHold(mini(pc={"allowed": None}), "allowed amount")
        self.assertHold(mini(pc={"allowed": -5}), "allowed amount")
        self.assertHold(mini(pc={"allowed": 10.5}), "allowed amount")
        self.assertHold(mini(sc={"covered": None}), "unknown")

    def test_authorization_validation(self):
        self.assertHold(mini(auth=[Authorization("P", "C1", True, "approved"), Authorization("P", "C1", False)]),
                        "Conflicting authorization")
        self.assertHold(mini(auth=[Authorization("P", "C1", True, "denied")]), "denied")
        self.assertHold(mini(auth=[Authorization("S", "C1", True, "denied")]), "denied")

    def test_adjudication_validation(self):
        self.assertHold(mini(line={"primary_adjudication": Adjudication(-1, 0)}), "non-negative")
        self.assertHold(mini(line={"primary_adjudication": Adjudication(1.5, 0)}), "non-negative")
        self.assertHold(mini(line={"primary_adjudication": Adjudication(100, 0)},
                             pc={"covered": False, "allowed": None}), "excludes")
        self.assertHold(mini(line={"primary_adjudication": Adjudication(0, 2_000)}, p={"deductible_remaining": 1_000}),
                        "contradicts")
        self.assertHold(mini(line={"primary_adjudication": Adjudication(5_001, 0)}, p={"limit_remaining": 5_000}),
                        "contradicts")
        self.assertHold(mini(line={"primary_adjudication": Adjudication(100_001, 0)}), "contradicts")
        self.assertHold(mini(line={"primary_adjudication": Adjudication(99_000, 2_000)},
                             p={"deductible_remaining": 5_000}), "contradicts")

    def test_range_checks(self):
        employee = Enrollment("M", "P", "employee", date(2026, 1, 1), date(2026, 6, 10))
        dependent = Enrollment("M", "S", "dependent", date(2026, 1, 1))
        self.assertHold(mini(enrollments=[employee, dependent], line={"service_end": date(2026, 6, 20)}),
                        "Plan order changes")
        base = mini()
        first = replace(base.terms[0], period_end=date(2026, 6, 15))
        second = replace(base.terms[0], period_start=date(2026, 6, 16))
        request = replace(base, terms=(first, second, base.terms[1]), lines=(replace(base.lines[0], service_end=date(2026, 6, 20)),))
        self.assertHold(request, "two policy periods")

    def test_duplicate_line_ids_are_rejected_loudly(self):
        base = mini()
        with self.assertRaises(ValueError):
            evaluate(replace(base, lines=(base.lines[0], base.lines[0])))

    def test_enrollment_gap_inside_a_service_range_holds(self):
        employee = Enrollment("M", "P", "employee", date(2026, 1, 1), date(2026, 6, 10))
        rejoined = Enrollment("M", "P", "employee", date(2026, 6, 17))
        dependent = Enrollment("M", "S", "dependent", date(2026, 1, 1))
        r = evaluate(mini(enrollments=[employee, rejoined, dependent],
                          line={"service_end": date(2026, 6, 30)})).lines[0]
        self.assertEqual(r.status, HOLD)
        self.assertIn("2026-06-11", r.holds[0])

    def test_empty_request_holds_and_is_never_final_ready(self):
        evaluation = evaluate(ClaimRequest((), (), (), ()))
        self.assertEqual(evaluation.status, HOLD)
        self.assertEqual(evaluation.lines, ())
        self.assertTrue(evaluation.holds)
        self.assertEqual((evaluation.closing, evaluation.totals), ({}, {}))


class ConditionTests(unittest.TestCase):
    def conditions(self, **kw):
        return " | ".join(one(**kw).conditions)

    def test_fully_documented_line_is_final_ready(self):
        r = one(**final_kwargs())
        self.assertEqual((r.status, r.conditions, r.notes), (FINAL, (), ()))

    def test_simulated_primary_is_conditional(self):
        r = one(auth=NO_AUTH)
        self.assertEqual(r.status, CONDITIONAL)
        self.assertIn("simulated", " ".join(r.conditions))

    def test_authorization_states(self):
        self.assertEqual(one(**final_kwargs(auth=[Authorization("P", "C1", True, "approved"),
                                                  Authorization("S", "C1", True, "approved")])).status, FINAL)
        for status, text in (("pending", "pending"), (None, "unknown"), ("unknown", "unknown"), ("Approved", "Approved")):
            r = one(**final_kwargs(auth=[Authorization("P", "C1", True, status), Authorization("S", "C1", False)]))
            self.assertEqual(r.status, CONDITIONAL, status)
            self.assertIn(text, " ".join(r.conditions), status)
        r = one(**final_kwargs(auth=[Authorization("P", "C1", None), Authorization("S", "C1", False)]))
        self.assertIn("unknown", " ".join(r.conditions))

    def test_missing_authorization_record_is_unresolved(self):
        r = one(**final_kwargs(auth=[]))
        self.assertEqual(r.status, CONDITIONAL)
        self.assertEqual(len(r.conditions), 2)  # one per covered plan

    def test_pending_secondary_authorization_alone_is_conditional(self):
        r = one(**final_kwargs(auth=[Authorization("P", "C1", False), Authorization("S", "C1", True, "pending")]))
        self.assertEqual(r.status, CONDITIONAL)
        self.assertIn("plan S", " ".join(r.conditions))

    def test_excluded_plan_needs_no_authorization(self):
        r = one(**final_kwargs(auth=[Authorization("P", "C1", False)], sc={"covered": False, "allowed": None}))
        self.assertEqual(r.status, FINAL)

    def test_authorization_is_matched_by_plan_and_code(self):
        r = one(**final_kwargs(auth=[Authorization("P", "OTHER", False), Authorization("S", "C1", False)]))
        self.assertEqual(r.status, CONDITIONAL)

    def test_assumption_flags(self):
        self.assertIn("write-off", self.conditions(**final_kwargs(line={"write_off_basis": "assumed",
                                                                         "primary_adjudication": Adjudication(80_000, 0)})))
        for basis in ("documented", "contract"):
            self.assertEqual(one(**final_kwargs(line={"write_off_basis": basis,
                                                      "primary_adjudication": Adjudication(80_000, 0)})).status, FINAL)
        self.assertIn("Service date", self.conditions(**final_kwargs(line={"service_date_basis": "assumed",
                                                                           "primary_adjudication": Adjudication(80_000, 0)})))
        self.assertIn("candidate", self.conditions(**final_kwargs(line={"code_confirmed": False,
                                                                        "primary_adjudication": Adjudication(80_000, 0)})))

    def test_adjudication_matching_calculation_has_no_note(self):
        self.assertEqual(one(**final_kwargs()).notes, ())

    def test_adjudication_that_pays_nothing_is_respected(self):
        r = one(**final_kwargs(line={"primary_adjudication": Adjudication(0, 0)}))
        self.assertEqual(figures(r), (0, 80_000, 20_000))
        self.assertTrue(any("differs" in n for n in r.notes))
        self.assertEqual(r.primary.source, "adjudicated")

    def test_conditions_are_not_duplicated(self):
        r = one(auth=[Authorization("P", "C1", True, "pending"), Authorization("S", "C1", True, "pending")])
        self.assertEqual(len(r.conditions), len(set(r.conditions)))


class PropagationTests(unittest.TestCase):
    def test_hold_only_blocks_later_lines_of_the_same_member(self):
        d = final_data()
        row(d, "lines", line_id="aarav-29881")["service_date"] = "2026-12-14"
        row(d, "lines", line_id="aarav-29888").pop("write_off")
        result = lines_of(d)
        self.assertEqual(result["aarav-29881"].status, FINAL)
        self.assertEqual(result["aarav-29888"].status, HOLD)
        self.assertEqual(result["priya-pt"].status, FINAL)

    def test_blocked_line_names_the_reason(self):
        d = final_data()
        row(d, "lines", line_id="aarav-29888").pop("write_off")
        self.assertIn("earlier line", lines_of(d)["aarav-29881"].holds[0])

    def test_blocking_follows_date_order_not_list_order(self):
        d = final_data()
        row(d, "lines", line_id="aarav-29881")["service_date"] = "2026-12-14"
        row(d, "lines", line_id="aarav-29881").pop("write_off")
        d["lines"].reverse()
        result = lines_of(d)
        self.assertEqual((result["aarav-29881"].status, result["aarav-29888"].status), (HOLD, HOLD))

    def test_estimated_line_makes_later_lines_of_that_member_conditional(self):
        d = final_data()
        row(d, "lines", line_id="aarav-29888")["code_confirmed"] = False
        result = lines_of(d)
        self.assertEqual(result["aarav-29888"].status, CONDITIONAL)
        self.assertEqual(result["aarav-29881"].status, CONDITIONAL)
        self.assertIn("earlier estimated", " ".join(result["aarav-29881"].conditions))
        self.assertEqual(result["priya-pt"].status, FINAL)

    def test_estimated_line_does_not_taint_an_earlier_line(self):
        d = final_data()
        row(d, "lines", line_id="aarav-29881")["service_date"] = "2026-12-14"
        row(d, "lines", line_id="aarav-29888")["code_confirmed"] = False
        result = lines_of(d)
        self.assertEqual(result["aarav-29881"].status, FINAL)
        self.assertEqual(result["aarav-29888"].status, CONDITIONAL)

    def test_same_date_lines_keep_supplied_order(self):
        d = data()
        forward = lines_of(d)
        d["lines"][0], d["lines"][1] = d["lines"][1], d["lines"][0]
        reverse = lines_of(d)
        self.assertEqual((forward["aarav-29888"].primary.payment, forward["aarav-29881"].primary.payment),
                         (248_000 * R, 72_000 * R))
        self.assertEqual((reverse["aarav-29881"].primary.payment, reverse["aarav-29888"].primary.payment),
                         (56_000 * R, 264_000 * R))
        self.assertEqual(sum(r.patient for k, r in forward.items() if k != "priya-pt"),
                         sum(r.patient for k, r in reverse.items() if k != "priya-pt"))

    def test_three_lines_share_a_binding_limit_in_order(self):
        base = mini()
        lines = tuple(ClaimLine(f"L{i}", "M", "C1", SERVICE_DAYS[i], 100_000, 0) for i in range(3))
        coverage = tuple(
            LineCoverage(f"L{i}", plan, True, 100_000) for i in range(3) for plan in ("P", "S")
        )
        terms = (replace(base.terms[0], limit_remaining=120_000), base.terms[1])
        results = evaluate(replace(base, lines=lines, coverage=coverage, terms=terms)).lines
        self.assertEqual([r.primary.payment for r in results], [80_000, 40_000, 0])
        self.assertEqual([r.primary.limit_closing for r in results], [40_000, 0, 0])
        for r in results:
            self.assertEqual(r.billed, r.primary.payment + r.secondary.payment + r.patient)

    def test_members_are_independent(self):
        base = lines_of(data())
        d = data()
        row(d, "terms", member="Priya", plan="A")["limit_remaining"] = "1"
        changed = lines_of(d)
        self.assertEqual(base["aarav-29888"], changed["aarav-29888"])
        self.assertNotEqual(base["priya-pt"], changed["priya-pt"])

    def test_member_names_and_plan_ids_may_be_arbitrary_text(self):
        names = {"Aarav": "Ünï Çodé 1", "Priya": "名前 2"}
        plans = {"A": "Plan Ω/1", "B": "plan b (2)"}
        d = data()
        for section in ("enrollments", "terms", "lines"):
            for r in d[section]:
                r["member"] = names[r["member"]]
        for section in ("enrollments", "terms", "coverage", "authorizations"):
            for r in d[section]:
                r["plan"] = plans[r["plan"]]
        base, renamed = lines_of(data()), lines_of(d)
        for line_id, r in base.items():
            self.assertEqual((r.primary.payment, r.secondary.payment, r.patient),
                             (renamed[line_id].primary.payment, renamed[line_id].secondary.payment, renamed[line_id].patient))

    def test_two_members_on_the_same_plans_keep_separate_accumulators(self):
        d = data()
        # Priya is also a plan-B employee with her own deductible; Aarav's balances must not move.
        before = lines_of(d)["aarav-29888"]
        row(d, "terms", member="Priya", plan="B")["deductible_remaining"] = "99999"
        self.assertEqual(lines_of(d)["aarav-29888"], before)


SERVICE_DAYS = [date(2026, 6, 1), date(2026, 6, 2), date(2026, 6, 3)]


class PolicyPeriodTests(unittest.TestCase):
    def test_period_boundaries_are_inclusive(self):
        for day in (date(2026, 1, 1), date(2026, 12, 31)):
            self.assertEqual(one(line={"service_date": day}).status, CONDITIONAL, day)
        for day in (date(2025, 12, 31), date(2027, 1, 1)):
            self.assertEqual(one(line={"service_date": day}).status, HOLD, day)

    def test_range_ending_on_the_last_day_is_one_period(self):
        r = one(line={"service_date": date(2026, 12, 1), "service_end": date(2026, 12, 31)})
        self.assertEqual(r.status, CONDITIONAL)

    def test_single_day_range_is_a_single_date(self):
        r = one(line={"service_end": SERVICE_DAYS[0]})
        self.assertEqual(r.status, CONDITIONAL)

    def test_second_period_uses_its_own_opening_balances_and_key(self):
        base = mini()
        p1 = replace(base.terms[0], period_end=date(2026, 5, 31), deductible_remaining=50_000)
        p2 = replace(base.terms[0], period_start=date(2026, 6, 1), deductible_remaining=1_000)
        evaluation = evaluate(replace(base, terms=(p1, p2, base.terms[1])))
        r = evaluation.lines[0]
        self.assertEqual((r.primary.deductible_opening, r.primary.period_start), (1_000, date(2026, 6, 1)))
        self.assertIn(("M", "P", date(2026, 6, 1)), evaluation.closing)
        self.assertNotIn(("M", "P", date(2026, 1, 1)), evaluation.closing)

    def test_lines_in_different_periods_do_not_share_balances(self):
        base = mini()
        p1 = replace(base.terms[0], period_end=date(2026, 5, 31), deductible_remaining=10_000, share=Fraction(1))
        p2 = replace(base.terms[0], period_start=date(2026, 6, 1), deductible_remaining=10_000, share=Fraction(1))
        lines = (ClaimLine("L1", "M", "C1", date(2026, 5, 20), 100_000, 0), ClaimLine("L2", "M", "C1", date(2026, 6, 3), 100_000, 0))
        coverage = tuple(LineCoverage(i, plan, True, 100_000) for i in ("L1", "L2") for plan in ("P", "S"))
        results = evaluate(replace(base, lines=lines, coverage=coverage, terms=(p1, p2, base.terms[1]))).lines
        self.assertEqual([r.primary.deductible_applied for r in results], [10_000, 10_000])


class AggregationTests(unittest.TestCase):
    def test_overall_status_precedence(self):
        self.assertEqual(evaluate(request_from_dict(final_data())).status, FINAL)
        self.assertEqual(evaluate(request_from_dict(data())).status, CONDITIONAL)
        d = data()
        row(d, "lines", line_id="priya-pt").pop("write_off")
        self.assertEqual(evaluate(request_from_dict(d)).status, HOLD)

    def test_held_member_has_no_totals_and_a_hold_clears_closing_balances(self):
        d = data()
        row(d, "lines", line_id="aarav-29888").pop("write_off")
        evaluation = evaluate(request_from_dict(d))
        self.assertNotIn("Aarav", evaluation.totals)
        self.assertIn("Priya", evaluation.totals)
        self.assertEqual(evaluation.closing, {})

    def test_totals_equal_the_sum_of_lines(self):
        evaluation = evaluate(request_from_dict(data()))
        for member, t in evaluation.totals.items():
            mine = [r for r in evaluation.lines if r.member == member]
            self.assertEqual(t["billed"], t["write_off"] + t["primary"] + t["secondary"] + t["patient"])
            self.assertEqual(t["patient"], sum(r.patient for r in mine))

    def test_evaluate_is_pure_and_deterministic(self):
        request = request_from_dict(data())
        digest = request_digest(request)
        first, second = evaluate(request), evaluate(request)
        self.assertEqual(first, second)
        self.assertEqual(digest, request_digest(request))

    def test_results_are_in_service_date_order(self):
        evaluation = evaluate(request_from_dict(data()))
        dates = [r.service_date for r in evaluation.lines]
        self.assertEqual(dates, sorted(dates))

    def test_list_order_does_not_matter_when_dates_differ(self):
        d = data()
        row(d, "lines", line_id="aarav-29881")["service_date"] = "2026-12-16"
        forward = lines_of(d)
        d["lines"].reverse()
        self.assertEqual(forward, lines_of(d))

    def test_closing_balances_equal_opening_minus_applied(self):
        evaluation = evaluate(request_from_dict(data()))
        by_key = {}
        for r in evaluation.lines:
            for leg in (r.primary, r.secondary):
                key = (r.member, leg.plan, leg.period_start)
                ded, limit = by_key.get(key, (leg.deductible_opening, leg.limit_opening))
                by_key[key] = (ded - leg.deductible_applied, limit - leg.payment)
        self.assertEqual(by_key, evaluation.closing)


def oracle(billed, write_off, allowed_p, allowed_s, cov_p, cov_s, p, s):
    """Independent integer implementation of the README rules."""
    def plan(eligible, covered, ded, limit, num, den):
        if not covered or eligible <= 0 or limit <= 0:
            return 0, 0
        applied = min(ded, eligible)
        pay = (2 * (eligible - applied) * num + den) // (2 * den)
        return applied, min(pay, limit)

    available = billed - write_off
    elig_p = min(allowed_p, available) if cov_p else 0
    ap, pp = plan(elig_p, cov_p, *p)
    collectible = available - pp
    elig_s = min(allowed_s, collectible) if cov_s else 0
    as_, ps = plan(elig_s, cov_s, *s)
    return elig_p, ap, pp, collectible, elig_s, as_, ps, collectible - ps


class PropertyTests(unittest.TestCase):
    def test_random_single_lines_match_an_independent_oracle_and_every_invariant(self):
        rng = random.Random(20260101)
        for case in range(3000):
            billed = rng.randint(1, 10_000_000)
            write_off = rng.choice([0, rng.randint(0, billed), billed])
            allowed_p, allowed_s = (rng.randint(0, 2 * billed) for _ in range(2))
            cov_p, cov_s = (rng.random() > 0.15 for _ in range(2))
            den_p, den_s = rng.choice([100, 7, 3, 1000]), rng.choice([100, 7, 3, 1000])
            share_p, share_s = Fraction(rng.randint(0, den_p), den_p), Fraction(rng.randint(0, den_s), den_s)
            ded_p, ded_s = (rng.choice([0, rng.randint(0, 10_000_000)]) for _ in range(2))
            lim_p, lim_s = (rng.choice([0, rng.randint(0, 10_000_000), 10 ** 12]) for _ in range(2))
            r = one(billed=billed, write_off=write_off,
                    pc={"covered": cov_p, "allowed": allowed_p if cov_p else None},
                    sc={"covered": cov_s, "allowed": allowed_s if cov_s else None},
                    p={"deductible_remaining": ded_p, "share": share_p, "limit_remaining": lim_p},
                    s={"deductible_remaining": ded_s, "share": share_s, "limit_remaining": lim_s})
            label = (case, billed, write_off, allowed_p, allowed_s, cov_p, cov_s, share_p, share_s, ded_p, ded_s, lim_p, lim_s)
            self.assertEqual(r.status, CONDITIONAL, label)
            expected = oracle(billed, write_off, allowed_p, allowed_s, cov_p, cov_s,
                              (ded_p, lim_p, share_p.numerator, share_p.denominator),
                              (ded_s, lim_s, share_s.numerator, share_s.denominator))
            actual = (r.primary.eligible, r.primary.deductible_applied, r.primary.payment,
                      billed - write_off - r.primary.payment, r.secondary.eligible,
                      r.secondary.deductible_applied, r.secondary.payment, r.patient)
            self.assertEqual(actual, expected, label)
            # Conservation and sign checks.
            self.assertEqual(billed, write_off + r.primary.payment + r.secondary.payment + r.patient, label)
            self.assertGreaterEqual(r.patient, 0, label)
            self.assertLessEqual(r.primary.payment + r.secondary.payment, billed - write_off, label)
            self.assertLessEqual(r.primary.payment, lim_p, label)
            self.assertLessEqual(r.secondary.payment, lim_s, label)
            self.assertLessEqual(r.secondary.eligible, billed - write_off - r.primary.payment, label)
            for leg, covered in ((r.primary, cov_p), (r.secondary, cov_s)):
                self.assertGreaterEqual(leg.deductible_closing, 0, label)
                self.assertGreaterEqual(leg.limit_closing, 0, label)
                if not covered or leg.eligible == 0 or leg.limit_opening == 0:
                    self.assertEqual((leg.payment, leg.deductible_applied), (0, 0), label)

    def test_random_sequences_conserve_balances_across_lines(self):
        rng = random.Random(77)
        for case in range(300):
            n = rng.randint(2, 5)
            base = mini()
            lines, coverage = [], []
            for i in range(n):
                billed = rng.randint(1_000, 1_000_000)
                lines.append(ClaimLine(f"L{i}", "M", "C1", date(2026, 6, 1), billed, rng.randint(0, billed // 3)))
                for plan in ("P", "S"):
                    coverage.append(LineCoverage(f"L{i}", plan, True, rng.randint(0, billed)))
            ded_p, ded_s = rng.randint(0, 500_000), rng.randint(0, 500_000)
            lim_p, lim_s = rng.randint(0, 1_000_000), rng.randint(0, 1_000_000)
            terms = (replace(base.terms[0], deductible_remaining=ded_p, limit_remaining=lim_p),
                     replace(base.terms[1], deductible_remaining=ded_s, limit_remaining=lim_s))
            evaluation = evaluate(replace(base, lines=tuple(lines), coverage=tuple(coverage), terms=terms))
            self.assertEqual(evaluation.status, CONDITIONAL, case)
            self.assertEqual(sum(r.primary.deductible_applied for r in evaluation.lines), ded_p - evaluation.closing[("M", "P", date(2026, 1, 1))][0])
            self.assertEqual(sum(r.secondary.payment for r in evaluation.lines), lim_s - evaluation.closing[("M", "S", date(2026, 1, 1))][1])
            self.assertLessEqual(sum(r.primary.payment for r in evaluation.lines), lim_p)
            self.assertLessEqual(sum(r.secondary.payment for r in evaluation.lines), lim_s)
            self.assertLessEqual(sum(r.primary.deductible_applied for r in evaluation.lines), ded_p)
            for r in evaluation.lines:
                self.assertEqual(r.billed, r.write_off + r.primary.payment + r.secondary.payment + r.patient)
                self.assertGreaterEqual(r.patient, 0)


class LedgerEdgeTests(unittest.TestCase):
    def setUp(self):
        self.ledger = Ledger()
        self.request = request_from_dict(final_data())

    @staticmethod
    def by_plan(ledger):
        return {(m, p): v for (m, p, _), v in ledger.balances().items()}

    def test_not_final_leaves_no_trace(self):
        with self.assertRaises(NotFinal) as caught:
            self.ledger.finalize("c1", request_from_dict(data()))
        self.assertEqual(caught.exception.evaluation.status, CONDITIONAL)
        self.assertEqual(self.ledger.balances(), {})
        # The same id can still be used once the claim is complete.
        self.ledger.finalize("c1", self.request)

    def test_hold_is_reported_as_not_final(self):
        d = final_data()
        row(d, "lines", line_id="priya-pt").pop("write_off")
        with self.assertRaises(NotFinal) as caught:
            self.ledger.finalize("c1", request_from_dict(d))
        self.assertEqual(caught.exception.evaluation.status, HOLD)

    def test_closing_balances_match_the_evaluation(self):
        evaluation = self.ledger.finalize("c1", self.request)
        self.assertEqual(self.ledger.balances(), evaluation.closing)

    def test_returned_balances_are_a_copy(self):
        self.ledger.finalize("c1", self.request)
        snapshot = self.ledger.balances()
        snapshot.clear()
        self.assertEqual(len(self.ledger.balances()), 4)

    def test_calls_follow_service_date_order_and_primary_before_secondary(self):
        calls = []
        self.ledger.finalize("c1", self.request, lambda c, r, leg: calls.append((r.line_id, leg.plan)))
        self.assertEqual(calls, [("priya-pt", "A"), ("priya-pt", "B"), ("aarav-29888", "B"),
                                 ("aarav-29888", "A"), ("aarav-29881", "B"), ("aarav-29881", "A")])

    def test_legs_that_change_nothing_are_not_submitted(self):
        d = final_data()
        row(d, "coverage", line_id="priya-pt", plan="B").update(covered=False, allowed=None)
        calls = []
        self.ledger.finalize("c1", request_from_dict(d), lambda c, r, leg: calls.append((r.line_id, leg.plan)))
        self.assertNotIn(("priya-pt", "B"), calls)
        self.assertEqual(self.by_plan(self.ledger)[("Priya", "B")], (2_000 * R, 10_000 * R))

    def test_failure_on_the_very_first_call_changes_nothing_and_retry_completes(self):
        state = {"calls": []}

        def submit(claim_id, result, leg):
            state["calls"].append((result.line_id, leg.plan))
            if len(state["calls"]) == 1:
                raise ConnectionError("down")

        with self.assertRaises(InsurerCallFailed):
            self.ledger.finalize("c1", self.request, submit)
        self.assertEqual(self.by_plan(self.ledger)[("Priya", "A")], (5_000 * R, 50_000 * R))
        self.ledger.finalize("c1", self.request, submit)
        self.assertEqual(self.by_plan(self.ledger)[("Priya", "A")], (0, 27_500 * R))
        self.assertEqual(state["calls"].count(("priya-pt", "A")), 2)  # failed once, applied once

    def test_insurer_always_failing_keeps_balances_untouched(self):
        def submit(*_):
            raise TimeoutError("always")
        for _ in range(3):
            with self.assertRaises(InsurerCallFailed):
                self.ledger.finalize("c1", self.request, submit)
        self.assertEqual(self.by_plan(self.ledger)[("Aarav", "B")], (20_000 * R, 400_000 * R))

    def test_retry_replays_the_same_arguments_so_the_insurer_can_deduplicate(self):
        seen, failed = [], {"done": False}

        def submit(claim_id, result, leg):
            key = (claim_id, result.line_id, leg.plan, leg.payment, leg.deductible_applied)
            seen.append(key)
            if result.line_id == "aarav-29881" and leg.plan == "A" and not failed["done"]:
                failed["done"] = True
                raise TimeoutError()

        with self.assertRaises(InsurerCallFailed):
            self.ledger.finalize("c1", self.request, submit)
        self.ledger.finalize("c1", self.request, submit)
        attempts = [k for k in seen if k[1:3] == ("aarav-29881", "A")]
        self.assertEqual(len(attempts), 2)
        self.assertEqual(attempts[0], attempts[1])

    def test_base_exceptions_propagate_and_do_not_corrupt_state(self):
        class Boom(BaseException):
            pass

        state = {"armed": True}

        def submit(claim_id, result, leg):
            if state["armed"] and (result.line_id, leg.plan) == ("aarav-29888", "A"):
                state["armed"] = False
                raise Boom()

        with self.assertRaises(Boom):
            self.ledger.finalize("c1", self.request, submit)
        self.assertEqual(self.by_plan(self.ledger)[("Aarav", "A")], (10_000 * R, 100_000 * R))
        self.ledger.finalize("c1", self.request, submit)
        self.assertEqual(self.by_plan(self.ledger)[("Aarav", "A")], (0, 19_000 * R))

    def test_changed_payload_after_a_partial_failure_is_rejected_and_state_is_kept(self):
        def submit(claim_id, result, leg):
            if (result.line_id, leg.plan) == ("aarav-29888", "A"):
                raise TimeoutError()

        with self.assertRaises(InsurerCallFailed):
            self.ledger.finalize("c1", self.request, submit)
        before = self.ledger.balances()
        changed = final_data()
        row(changed, "lines", line_id="aarav-29881")["billed"] = "100001"
        with self.assertRaises(ReconciliationRequired):
            self.ledger.finalize("c1", request_from_dict(changed))
        self.assertEqual(self.ledger.balances(), before)

    def test_follow_on_claim_uses_ledger_balances_not_the_stale_snapshot(self):
        self.ledger.finalize("c1", self.request)
        follow = follow_on_claim(final_data(), "n1", "10000", "0", "10000", "8000")
        evaluation = self.ledger.finalize("c2", request_from_dict(follow))
        r = evaluation.lines[0]
        self.assertEqual((r.primary.deductible_opening, r.secondary.deductible_opening), (0, 0))
        self.assertEqual((r.primary.payment, r.secondary.payment, r.patient), (800_000, 180_000, 20_000))
        self.assertEqual(self.by_plan(self.ledger)[("Aarav", "B")], (0, 72_000 * R))
        self.assertEqual(self.by_plan(self.ledger)[("Aarav", "A")], (0, 17_200 * R))

    def test_follow_on_claim_that_drains_the_limits(self):
        self.ledger.finalize("c1", self.request)
        follow = follow_on_claim(final_data(), "n1", "100000", "0", "100000", "80000")
        r = self.ledger.finalize("c2", request_from_dict(follow)).lines[0]
        self.assertEqual((r.primary.payment, r.secondary.payment, r.patient), (8_000_000, 1_800_000, 200_000))
        self.assertEqual(self.by_plan(self.ledger)[("Aarav", "B")][1], 0)

    def test_follow_on_claim_above_the_remaining_limit_is_rejected_untouched(self):
        self.ledger.finalize("c1", self.request)
        before = self.ledger.balances()
        follow = follow_on_claim(final_data(), "n1", "100000", "0", "100000", "90000")
        with self.assertRaises(NotFinal):
            self.ledger.finalize("c2", request_from_dict(follow))
        self.assertEqual(self.ledger.balances(), before)

    def test_claim_on_the_same_date_is_allowed_for_a_different_procedure(self):
        self.ledger.finalize("c1", self.request)
        follow = follow_on_claim(final_data(), "n1", "10000", "0", "10000", "8000", date_="2026-12-15")
        follow["lines"][0]["code"] = "99999"
        follow["authorizations"].append({"plan": "A", "code": "99999", "required": False})
        follow["authorizations"].append({"plan": "B", "code": "99999", "required": False})
        self.ledger.finalize("c2", request_from_dict(follow))

    def test_claim_before_a_finalized_date_needs_reconciliation(self):
        self.ledger.finalize("c1", self.request)
        before = self.ledger.balances()
        late = follow_on_claim(final_data(), "n1", "10000", "0", "10000", "8000", date_="2026-12-14")
        with self.assertRaises(ReconciliationRequired):
            self.ledger.finalize("c2", request_from_dict(late))
        self.assertEqual(self.ledger.balances(), before)

    def test_late_check_is_per_member(self):
        self.ledger.finalize("c1", self.request)  # Priya Nov 4, Aarav Dec 15
        d = final_data()
        d["lines"] = [dict(row(d, "lines", line_id="priya-pt"), line_id="p2", service_date="2026-11-20", service_end=None,
                           billed="1000", write_off="0",
                           primary_adjudication={"payment": "0", "deductible_applied": "0"})]
        d["coverage"] = [dict(c, line_id="p2", allowed="1000") for c in d["coverage"] if c["line_id"] == "priya-pt"]
        # Priya's own latest date is Nov 4, so Nov 20 is fine even though Aarav has Dec 15.
        # A zero-deductible, zero-limit adjudication is contradictory here (limit 27,500 remains and the
        # primary would pay 900), so this documents that the late check did not trigger.
        try:
            self.ledger.finalize("c3", request_from_dict(d))
        except ReconciliationRequired:
            self.fail("late-claim check must be per member")
        except NotFinal:
            pass

    def test_identical_retry_from_separately_built_objects_is_a_no_op(self):
        first = self.ledger.finalize("c1", self.request)
        again = self.ledger.finalize("c1", request_from_dict(final_data()))
        self.assertIs(first, again)

    def test_equal_fractions_produce_equal_digests(self):
        base = request_from_dict(final_data())
        other = replace(base, terms=tuple(replace(t, share=Fraction(t.share.numerator * 3, t.share.denominator * 3))
                                          for t in base.terms))
        self.assertEqual(request_digest(base), request_digest(other))

    def test_any_field_change_changes_the_digest(self):
        base = request_digest(self.request)
        variants = []
        d = final_data(); row(d, "lines", line_id="priya-pt")["billed"] = "30001"; variants.append(d)
        d = final_data(); row(d, "terms", member="Priya", plan="A")["limit_remaining"] = "49999"; variants.append(d)
        d = final_data(); row(d, "enrollments", member="Priya", plan="A")["role"] = "dependent"; variants.append(d)
        d = final_data(); row(d, "coverage", line_id="priya-pt", plan="A")["allowed"] = "29999"; variants.append(d)
        d = final_data(); row(d, "authorizations", plan="A", code="29888")["status"] = "pending"; variants.append(d)
        d = final_data(); row(d, "lines", line_id="priya-pt")["primary_adjudication"]["payment"] = "22501"; variants.append(d)
        for variant in variants:
            self.assertNotEqual(base, request_digest(request_from_dict(variant)))

    def test_reordering_lines_is_treated_as_a_changed_payload(self):
        self.ledger.finalize("c1", self.request)
        d = final_data()
        d["lines"].reverse()
        with self.assertRaises(ReconciliationRequired):
            self.ledger.finalize("c1", request_from_dict(d))

    def test_concurrent_identical_finalizations_apply_each_step_once(self):
        calls = []
        errors = []

        def work():
            try:
                self.ledger.finalize("c1", self.request, lambda c, r, leg: calls.append((r.line_id, leg.plan)))
            except Exception as error:  # pragma: no cover
                errors.append(error)

        threads = [threading.Thread(target=work) for _ in range(12)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(errors, [])
        self.assertEqual(len(calls), 6)
        self.assertEqual(len(set(calls)), 6)
        self.assertEqual(self.ledger.balances(), evaluate(self.request).closing)

    def test_concurrent_claims_for_different_members_do_not_lose_updates(self):
        d1, d2 = final_data(), final_data()
        d1["lines"] = [x for x in d1["lines"] if x["member"] == "Aarav"]
        d1["coverage"] = [c for c in d1["coverage"] if c["line_id"].startswith("aarav")]
        d2["lines"] = [x for x in d2["lines"] if x["member"] == "Priya"]
        d2["coverage"] = [c for c in d2["coverage"] if c["line_id"].startswith("priya")]
        threads = [threading.Thread(target=self.ledger.finalize, args=(cid, request_from_dict(d)))
                   for cid, d in (("a", d1), ("p", d2))]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(self.ledger.balances(), evaluate(self.request).closing)

    def test_insurer_returning_none_is_accepted(self):
        self.ledger.finalize("c1", self.request, lambda *_: None)
        self.assertEqual(self.by_plan(self.ledger)[("Priya", "A")], (0, 27_500 * R))

    def test_empty_claim_cannot_be_finalized(self):
        with self.assertRaises(NotFinal) as caught:
            Ledger().finalize("empty", ClaimRequest((), (), (), ()))
        self.assertEqual(caught.exception.evaluation.status, HOLD)

    def test_same_service_under_a_new_claim_id_is_rejected_and_pays_nothing(self):
        self.ledger.finalize("c1", self.request)
        before = self.ledger.balances()
        d = final_data()
        d["lines"] = [x for x in d["lines"] if x["line_id"] == "aarav-29881"]
        d["coverage"] = [c for c in d["coverage"] if c["line_id"] == "aarav-29881"]
        calls = []
        with self.assertRaises(ReconciliationRequired):
            self.ledger.finalize("c2", request_from_dict(d), lambda *a: calls.append(a))
        self.assertEqual((calls, self.ledger.balances()), ([], before))

    def test_declined_insurer_response_must_not_update_balances(self):
        for response in (False, 0, "", "ok", {"status": "declined"}, [], 1):
            ledger = Ledger()
            with self.assertRaises(InsurerCallFailed, msg=repr(response)):
                ledger.finalize("c1", self.request, lambda *_: response)
            self.assertEqual(self.by_plan(ledger)[("Priya", "A")], (5_000 * R, 50_000 * R), repr(response))

    def test_an_explicit_true_confirms_the_step(self):
        self.ledger.finalize("c1", self.request, lambda *_: True)
        self.assertEqual(self.by_plan(self.ledger)[("Priya", "A")], (0, 27_500 * R))


if __name__ == "__main__":
    unittest.main()
