"""Independent validation of an engine result.

This module recomputes every line with its own integer arithmetic and its own reading of the
enrollment and balance data. It does not call the engine's calculation, so a defect in the
engine shows up here as a mismatch instead of being repeated. An empty list means every
check passed. Any problem makes the pipeline withhold all figures.
"""

from .cob import CONDITIONAL, FINAL, HOLD


def _active_plans(enrollments, member, day):
    active = [e for e in enrollments if e.member == member and e.status == "active"
              and e.start <= day and (e.end is None or day <= e.end)]
    employee = [e.plan for e in active if e.role == "employee"]
    dependent = [e.plan for e in active if e.role == "dependent"]
    if len(active) == 1:
        return active[0].plan, None
    if len(active) == 2 and len(employee) == 1 and len(dependent) == 1:
        return employee[0], dependent[0]
    return None, None


def _pay(eligible, covered, deductible, limit, share):
    """(deductible applied, payment) with half-up rounding on exact integers."""
    if not covered or eligible <= 0 or limit <= 0:
        return 0, 0
    applied = min(deductible, eligible)
    numerator, denominator = share.numerator, share.denominator
    payment = (2 * (eligible - applied) * numerator + denominator) // (2 * denominator)
    return applied, min(payment, limit)


def _terms_for(terms, member, plan, day):
    rows = [t for t in terms if t.member == member and t.plan == plan and t.period_start <= day <= t.period_end]
    return rows[0] if len(rows) == 1 else None


def _allowed(request, line_id, plan):
    rows = [c for c in request.coverage if c.line_id == line_id and c.plan == plan]
    return rows[0] if len(rows) == 1 else None


def _authorization_clear(request, plan, code):
    rows = [a for a in request.authorizations if a.plan == plan and a.code == code]
    return len(rows) == 1 and rows[0].required is not None and (rows[0].required is False or rows[0].status == "approved")


def validate(request, evaluation):
    """Return a list of problems. Empty means the evaluation is consistent with the request."""
    problems = []
    if not request.lines:
        return [] if evaluation.status == HOLD and not evaluation.lines else ["An empty claim must be a hold."]
    lines = {line.line_id: line for line in request.lines}
    if {r.line_id for r in evaluation.lines} != set(lines):
        return ["The evaluation does not cover exactly the lines of the request."]
    previous = None
    for r in evaluation.lines:
        if previous is not None and r.service_date < previous:
            problems.append(f"{r.line_id}: lines are not in service-date order.")
        previous = r.service_date

    state = {}
    totals = {}
    for r in evaluation.lines:
        line, tag = lines[r.line_id], r.line_id
        if r.status == HOLD:
            if r.primary or r.secondary or r.patient is not None or not r.holds:
                problems.append(f"{tag}: a held line must carry a reason and no figures.")
            continue
        if r.status not in (CONDITIONAL, FINAL):
            problems.append(f"{tag}: unknown status {r.status}.")
            continue
        if line.hold_reasons:
            problems.append(f"{tag}: a line with upstream hold reasons produced figures.")
            continue

        primary_plan, secondary_plan = _active_plans(request.enrollments, line.member, line.service_date)
        if primary_plan is None or r.primary is None or r.primary.plan != primary_plan \
                or (r.secondary.plan if r.secondary else None) != secondary_plan:
            problems.append(f"{tag}: plan order does not follow the enrollment records (expected {primary_plan} then {secondary_plan}).")
            continue
        if None in (line.write_off, line.billed) or r.write_off != line.write_off or r.billed != line.billed:
            problems.append(f"{tag}: billed or write-off differs from the request.")
            continue
        available = line.billed - line.write_off

        def opening(plan):
            terms = _terms_for(request.terms, line.member, plan, line.service_date)
            if terms is None:
                return None, None
            key = (line.member, plan, terms.period_start)
            ded, limit = state.get(key, (terms.deductible_remaining, terms.limit_remaining))
            return key, (terms, ded, limit)

        pkey, popen = opening(primary_plan)
        pcov = _allowed(request, line.line_id, primary_plan)
        if popen is None or pcov is None or pcov.covered is None:
            problems.append(f"{tag}: primary terms or coverage are missing.")
            continue
        terms, ded, limit = popen
        eligible = min(pcov.allowed, available) if pcov.covered else 0
        if line.primary_adjudication is None:
            applied, pay = _pay(eligible, pcov.covered, ded, limit, terms.share)
        else:
            applied, pay = line.primary_adjudication.deductible_applied, line.primary_adjudication.payment
            if applied > min(ded, eligible) or pay > min(limit, eligible - applied):
                problems.append(f"{tag}: the primary adjudication exceeds the balances.")
                continue
        legs = [("primary", r.primary, (eligible, ded, limit, applied, pay), pkey)]
        state[pkey] = (ded - applied, limit - pay)
        collectible = available - pay
        spay = 0
        if secondary_plan:
            skey, sopen = opening(secondary_plan)
            scov = _allowed(request, line.line_id, secondary_plan)
            if sopen is None or scov is None or scov.covered is None:
                problems.append(f"{tag}: secondary terms or coverage are missing.")
                continue
            sterms, sded, slimit = sopen
            seligible = min(scov.allowed, collectible) if scov.covered else 0
            sapplied, spay = _pay(seligible, scov.covered, sded, slimit, sterms.share)
            legs.append(("secondary", r.secondary, (seligible, sded, slimit, sapplied, spay), skey))
            state[skey] = (sded - sapplied, slimit - spay)
        patient = collectible - spay

        for name, leg, (el, d0, l0, da, pm), _ in legs:
            actual = (leg.eligible, leg.deductible_opening, leg.limit_opening, leg.deductible_applied, leg.payment,
                      leg.deductible_closing, leg.limit_closing)
            expected = (el, d0, l0, da, pm, d0 - da, l0 - pm)
            if actual != expected:
                problems.append(f"{tag}: the {name} leg differs from the independent calculation ({actual} != {expected}).")
        if r.patient != patient:
            problems.append(f"{tag}: the patient balance is {r.patient}, the independent calculation gives {patient}.")
        if min(pay, spay, patient, line.write_off) < 0 or line.billed != line.write_off + pay + spay + patient:
            problems.append(f"{tag}: the line does not reconcile or has a negative amount.")

        # Status must follow the evidence, not the other way round.
        needs_review = (
            line.write_off_basis == "assumed" or line.service_date_basis == "assumed" or not line.code_confirmed
            or bool(line.review_conditions) or line.primary_adjudication is None
            or any(not _authorization_clear(request, leg.plan, line.code) for _, leg, _, _ in legs if leg.covered)
        )
        if r.status == FINAL and needs_review:
            problems.append(f"{tag}: marked final although an assumption, unconfirmed code, simulated decision or pending authorization remains.")
        if r.status == CONDITIONAL and not r.conditions:
            problems.append(f"{tag}: marked conditional with no stated condition.")
        total = totals.setdefault(line.member, [0, 0, 0, 0, 0])
        for index, value in enumerate((line.billed, line.write_off, pay, spay, patient)):
            total[index] += value

    held_members = {r.member for r in evaluation.lines if r.status == HOLD}
    for member, (billed, write_off, pay, spay, patient) in totals.items():
        reported = evaluation.totals.get(member)
        expected = {"billed": billed, "write_off": write_off, "primary": pay, "secondary": spay, "patient": patient}
        if member in held_members:
            if reported is not None:
                problems.append(f"{member}: totals were reported although a line is on hold.")
        elif reported != expected:
            problems.append(f"{member}: totals {reported} differ from the independent sum {expected}.")
    if evaluation.status != HOLD and evaluation.closing != {k: tuple(v) for k, v in state.items()}:
        problems.append("Closing balances differ from the independent roll-forward.")
    statuses = {r.status for r in evaluation.lines}
    expected_status = HOLD if HOLD in statuses else CONDITIONAL if CONDITIONAL in statuses else FINAL
    if evaluation.status != expected_status:
        problems.append(f"The overall status is {evaluation.status}, expected {expected_status}.")
    return problems
