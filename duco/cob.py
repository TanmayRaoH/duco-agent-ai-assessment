"""Coordination of benefits (COB) for two mock employer health plans.

All money is integer paise. All plan terms, enrollments and coverage come from
the request, so no patient name, plan id or amount appears in the logic.

Result status per line and overall:
  hold                 a required input is missing or contradictory; no numbers.
  conditional_estimate numbers are computed but depend on stated conditions
                       (pending authorization, simulated primary decision,
                       assumed write-off, unconfirmed code, ...).
  final_ready          every input is documented; the claim may be finalized.
"""

from __future__ import annotations

import hashlib
import json
import threading
from dataclasses import asdict, dataclass, field, replace
from datetime import date, timedelta
from fractions import Fraction

HOLD = "hold"
CONDITIONAL = "conditional_estimate"
FINAL = "final_ready"

ROLES = ("employee", "dependent")
KNOWN_ENROLLMENT_STATUS = ("active", "inactive", "terminated")
WRITE_OFF_BASES = ("documented", "contract", "assumed")
DATE_BASES = ("documented", "assumed")


# --------------------------------------------------------------------------
# Input model
# --------------------------------------------------------------------------

@dataclass(frozen=True)
class Enrollment:
    member: str
    plan: str
    role: str  # "employee" or "dependent"
    start: date
    end: date | None = None  # inclusive; None = open ended
    status: str = "active"


@dataclass(frozen=True)
class PlanTerms:
    """Opening balances and terms for one member on one plan in one policy period."""
    member: str
    plan: str
    period_start: date
    period_end: date  # inclusive
    deductible_remaining: int
    share: Fraction  # insurer share after deductible, 0..1
    limit_remaining: int


@dataclass(frozen=True)
class LineCoverage:
    line_id: str
    plan: str
    covered: bool | None  # None = unknown
    allowed: int | None = None


@dataclass(frozen=True)
class Authorization:
    plan: str
    code: str
    required: bool | None  # None = unknown
    status: str | None = None  # approved / pending / denied / unknown


@dataclass(frozen=True)
class Adjudication:
    """An actual primary-insurer decision for a line."""
    payment: int
    deductible_applied: int


@dataclass(frozen=True)
class ClaimLine:
    line_id: str
    member: str
    code: str
    service_date: date
    billed: int
    write_off: int | None  # None = unknown (never treated as zero)
    write_off_basis: str = "documented"
    service_date_basis: str = "documented"
    code_confirmed: bool = True
    service_end: date | None = None  # set when one line spans several dates
    primary_adjudication: Adjudication | None = None
    # Identifier of this service line and the verified system that issued it (for example a clinic
    # billing system or an insurer claim system). Two lines for the same member, code and dates are
    # distinct services only when both carry different ids from the SAME issuer. An id without an
    # issuer, or ids from different issuers, cannot be compared and prove nothing.
    service_id: str | None = None
    service_id_source: str | None = None
    # Evidence from upstream documents and lookups. `hold_reasons` stop the line (a contradiction the
    # engine cannot resolve). `review_conditions` keep the result a conditional estimate (for example
    # billed units that are not stated). Both are shown to the reviewer as written.
    hold_reasons: tuple[str, ...] = ()
    review_conditions: tuple[str, ...] = ()
    # Plausible service dates (first, last) when the service date is an assumption. The line is held
    # unless plan order and the policy period are the same on every day of the window.
    service_window: tuple[date, date] | None = None


@dataclass(frozen=True)
class ClaimRequest:
    lines: tuple[ClaimLine, ...]
    enrollments: tuple[Enrollment, ...]
    terms: tuple[PlanTerms, ...]
    coverage: tuple[LineCoverage, ...]
    authorizations: tuple[Authorization, ...] = ()


# --------------------------------------------------------------------------
# Output model
# --------------------------------------------------------------------------

@dataclass(frozen=True)
class Leg:
    plan: str
    covered: bool
    allowed: int | None
    eligible: int
    deductible_opening: int
    deductible_applied: int
    payment: int
    deductible_closing: int
    limit_opening: int
    limit_closing: int
    source: str  # "calculated" or "adjudicated"
    period_start: date | None = None  # policy period the balances belong to


@dataclass(frozen=True)
class LineResult:
    line_id: str
    member: str
    code: str
    service_date: date
    status: str
    billed: int
    write_off: int | None = None
    primary: Leg | None = None
    secondary: Leg | None = None
    patient: int | None = None
    conditions: tuple[str, ...] = ()
    notes: tuple[str, ...] = ()
    holds: tuple[str, ...] = ()


@dataclass(frozen=True)
class Evaluation:
    status: str
    lines: tuple[LineResult, ...]
    closing: dict = field(default_factory=dict)  # (member, plan, period_start) -> (deductible, limit)
    totals: dict = field(default_factory=dict)  # member -> totals, only when no line of the member holds
    holds: tuple = ()  # claim-level hold reasons (for example an empty claim)


# --------------------------------------------------------------------------
# Arithmetic
# --------------------------------------------------------------------------

def round_half_up(value: Fraction) -> int:
    """Round a non-negative fraction to an integer, with ties rounded up."""
    return (2 * value.numerator + value.denominator) // (2 * value.denominator)


def apply_plan(eligible: int, covered: bool, deductible: int, limit: int, share: Fraction):
    """Return (deductible_applied, payment) for one plan.

    Excluded line, zero eligible amount or exhausted limit: nothing applied.
    """
    if not covered or eligible <= 0 or limit <= 0:
        return 0, 0
    applied = min(deductible, eligible)
    payment = round_half_up(Fraction(eligible - applied) * share)
    return applied, min(payment, limit)


def inr(paise: int, symbol: str = "₹") -> str:
    """Format paise as rupees with Indian digit grouping."""
    sign = "-" if paise < 0 else ""
    rupees, rest = divmod(abs(paise), 100)
    digits = str(rupees)
    if len(digits) > 3:
        head, tail = digits[:-3], digits[-3:]
        groups = []
        while len(head) > 2:
            groups.insert(0, head[-2:])
            head = head[:-2]
        if head:
            groups.insert(0, head)
        digits = ",".join(groups + [tail])
    return f"{sign}{symbol}{digits}" + (f".{rest:02d}" if rest else "")


def _is_int(value) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


class _Hold(Exception):
    """Raised inside line evaluation to hold the line with a reason."""


# --------------------------------------------------------------------------
# Order resolution and lookups
# --------------------------------------------------------------------------

def resolve_order(enrollments, member: str, on: date):
    """Return (primary_plan, secondary_plan_or_None) from enrollment records.

    The active employee plan is primary over an active dependent plan.
    """
    own = [e for e in enrollments if e.member == member]
    for e in own:
        if e.status not in KNOWN_ENROLLMENT_STATUS:
            raise _Hold(f"Enrollment status '{e.status}' for {member} on plan {e.plan} is not recognised.")
        if e.role not in ROLES:
            raise _Hold(f"Enrollment role '{e.role}' for {member} on plan {e.plan} is not recognised.")
        if e.end is not None and e.end < e.start:
            raise _Hold(f"Enrollment dates for {member} on plan {e.plan} are inverted.")
    active = [
        e for e in own
        if e.status == "active" and e.start <= on and (e.end is None or on <= e.end)
    ]
    if not active:
        raise _Hold(f"No active enrollment for {member} on {on.isoformat()}.")
    plans = [e.plan for e in active]
    if len(set(plans)) != len(plans):
        raise _Hold(f"Overlapping active enrollments for {member} on one plan on {on.isoformat()}.")
    if len(active) > 2:
        raise _Hold(f"{member} has more than two active plans on {on.isoformat()}; only two-plan COB is supported.")
    if len(active) == 1:
        return active[0].plan, None
    employees = [e for e in active if e.role == "employee"]
    if len(employees) != 1:
        raise _Hold(
            f"Cannot order the plans for {member} on {on.isoformat()}: "
            "exactly one active employee plan is required and no other tie-break is defined."
        )
    other = [e for e in active if e is not employees[0]][0]
    return employees[0].plan, other.plan


def _find_terms(terms, member, plan, on):
    found = [t for t in terms if t.member == member and t.plan == plan and t.period_start <= on <= t.period_end]
    if not found:
        raise _Hold(f"No policy terms for {member} on plan {plan} covering {on.isoformat()}.")
    if len(found) > 1:
        raise _Hold(f"Overlapping policy periods for {member} on plan {plan} on {on.isoformat()}.")
    t = found[0]
    if not (_is_int(t.deductible_remaining) and _is_int(t.limit_remaining)
            and t.deductible_remaining >= 0 and t.limit_remaining >= 0):
        raise _Hold(f"Balances for {member} on plan {plan} must be non-negative integer paise.")
    if not isinstance(t.share, Fraction) or not (0 <= t.share <= 1):
        raise _Hold(f"Insurer share for {member} on plan {plan} must be between 0 and 1.")
    return (member, plan, t.period_start), t


def _check_enrollment_range(enrollments, member, start, end, expected, what="service range", include_start=False):
    """Hold unless the plan order is identical on every day of start..end.

    Order can only change on an enrollment's first day or the day after its last day,
    so those boundary dates inside the range, plus the last day, are enough to check.
    `include_start` also checks the first day (for a window around an assumed date).
    """
    probes = {end} | ({start} if include_start else set())
    for e in enrollments:
        if e.member != member:
            continue
        for boundary in (e.start, e.end + timedelta(days=1) if e.end is not None else None):
            if boundary is not None and start < boundary <= end:
                probes.add(boundary)
    for day in sorted(probes):
        try:
            actual = resolve_order(enrollments, member, day)
        except _Hold as hold:
            raise _Hold(
                f"Enrollment changes within the {what} ({day.isoformat()}): {hold} "
                + ("Charges per service date are required." if what == "service range" else "The estimate depends on the date.")
            ) from None
        if actual != expected:
            raise _Hold(
                f"Plan order changes within the {what} ({day.isoformat()}); "
                + ("charges per service date are required." if what == "service range"
                   else "the estimate depends on the date, so no figure is given until it is confirmed.")
            )


def _check_terms_range(terms, member, plan, start, end, key, what="service dates"):
    """Hold unless one policy period covers the whole of start..end."""
    for day in (start, end):  # no terms on either end day, or a different period, is a hold
        day_key, _ = _find_terms(terms, member, plan, day)
        if day_key != key:
            raise _Hold(
                f"{what.capitalize()} span two policy periods on plan {plan}; "
                + ("charges per service date are required to split the invoice." if what == "service dates"
                   else "the estimate depends on the date, so no figure is given until it is confirmed.")
            )
    for t in terms:
        if t.member == member and t.plan == plan and (member, plan, t.period_start) != key \
                and t.period_start <= end and t.period_end >= start:
            raise _Hold(
                f"{what.capitalize()} span two policy periods on plan {plan}; "
                + ("charges per service date are required to split the invoice." if what == "service dates"
                   else "the estimate depends on the date, so no figure is given until it is confirmed.")
            )


def _find_coverage(coverage, line_id, plan):
    found = [c for c in coverage if c.line_id == line_id and c.plan == plan]
    if not found:
        raise _Hold(f"No coverage decision from plan {plan} for line {line_id}.")
    if len(found) > 1:
        raise _Hold(f"Conflicting coverage decisions from plan {plan} for line {line_id}.")
    c = found[0]
    if c.covered is None:
        raise _Hold(f"Plan {plan} coverage for line {line_id} is unknown.")
    if c.covered and not (_is_int(c.allowed) and c.allowed >= 0):
        raise _Hold(f"Plan {plan} allowed amount for line {line_id} is missing or invalid.")
    return c


def _authorization_condition(authorizations, plan, code):
    found = [a for a in authorizations if a.plan == plan and a.code == code]
    if len(found) > 1:
        raise _Hold(f"Conflicting authorization records for plan {plan}, code {code}.")
    if not found or found[0].required is None:
        return f"Authorization requirement for plan {plan}, code {code} is unknown."
    a = found[0]
    if not a.required:
        return None
    if a.status == "approved":
        return None
    if a.status == "denied":
        raise _Hold(
            f"Plan {plan} denied authorization for code {code}; "
            "the insurer's adjudication and patient-liability terms are required."
        )
    return f"Authorization for plan {plan}, code {code} is {a.status or 'unknown'}; the payout is conditional on approval."


def _leg(plan, covered, allowed, eligible, ded_open, ded_applied, payment, limit_open, source, period_start):
    return Leg(
        plan=plan, covered=covered, allowed=allowed, eligible=eligible,
        deductible_opening=ded_open, deductible_applied=ded_applied, payment=payment,
        deductible_closing=ded_open - ded_applied, limit_opening=limit_open,
        limit_closing=limit_open - payment, source=source, period_start=period_start,
    )


# --------------------------------------------------------------------------
# Line evaluation
# --------------------------------------------------------------------------

def _evaluate_line(line: ClaimLine, req: ClaimRequest, state: dict, estimated_members: set):
    conditions: list[str] = []
    notes: list[str] = []

    if not _is_int(line.billed) or line.billed <= 0:
        raise _Hold("Billed charge must be a positive integer number of paise.")
    if line.write_off is None:
        raise _Hold("Provider write-off is missing; a missing write-off is not treated as zero.")
    if not _is_int(line.write_off) or not 0 <= line.write_off <= line.billed:
        raise _Hold("Provider write-off is contradictory (negative or above billed charges).")
    if line.write_off_basis not in WRITE_OFF_BASES:
        raise _Hold(f"Write-off basis '{line.write_off_basis}' is not recognised.")
    if line.service_date_basis not in DATE_BASES:
        raise _Hold(f"Service date basis '{line.service_date_basis}' is not recognised.")
    if line.service_end is not None and line.service_end < line.service_date:
        raise _Hold("Service end date is before the service date.")
    if not isinstance(line.hold_reasons, tuple) or not isinstance(line.review_conditions, tuple) \
            or not all(isinstance(t, str) and t for t in line.hold_reasons + line.review_conditions):
        raise _Hold("Upstream hold reasons and review conditions must be non-empty text.")
    if line.hold_reasons:
        raise _Hold(" ".join(line.hold_reasons))
    if line.service_window is not None:
        if line.service_date_basis != "assumed":
            raise _Hold("A date window applies only to an assumed service date.")
        if line.service_end not in (None, line.service_date):
            raise _Hold("A date window cannot be combined with a service range.")
        if not (isinstance(line.service_window, tuple) and len(line.service_window) == 2
                and line.service_window[0] <= line.service_date <= line.service_window[1]):
            raise _Hold("The assumed service date is outside its plausible-date window.")

    if line.write_off_basis == "assumed":
        conditions.append("Provider write-off is an assumption, not a documented amount.")
    if line.service_date_basis == "assumed":
        conditions.append("Service date is an assumption; policy period and enrollment depend on it.")
    if not line.code_confirmed:
        conditions.append(f"Procedure code {line.code} is a candidate awaiting clinic confirmation.")
    conditions.extend(line.review_conditions)
    if line.member in estimated_members:
        conditions.append("Depends on earlier estimated lines for this member.")

    primary, secondary = resolve_order(req.enrollments, line.member, line.service_date)
    ranged = line.service_end not in (None, line.service_date)
    if ranged:
        _check_enrollment_range(req.enrollments, line.member, line.service_date, line.service_end, (primary, secondary))
    if line.service_window is not None:
        window_start, window_end = line.service_window
        _check_enrollment_range(req.enrollments, line.member, window_start, window_end, (primary, secondary),
                                what="plausible service-date window", include_start=True)

    plans = [primary] + ([secondary] if secondary else [])
    info = {}
    for plan in plans:
        key, terms = _find_terms(req.terms, line.member, plan, line.service_date)
        if ranged:
            _check_terms_range(req.terms, line.member, plan, line.service_date, line.service_end, key)
        if line.service_window is not None:
            _check_terms_range(req.terms, line.member, plan, *line.service_window, key,
                               what="plausible service dates")
        coverage = _find_coverage(req.coverage, line.line_id, plan)
        info[plan] = (key, terms, coverage)
        if coverage.covered:
            message = _authorization_condition(req.authorizations, plan, line.code)
            if message:
                conditions.append(message)

    available = line.billed - line.write_off
    new_state = {}

    # Primary
    pkey, pterms, pcov = info[primary]
    pded, plimit = state.setdefault(pkey, [pterms.deductible_remaining, pterms.limit_remaining])
    if pcov.covered:
        peligible = min(pcov.allowed, available)
        if pcov.allowed > available:
            notes.append("Primary eligible amount capped at billed charges less write-off.")
    else:
        peligible = 0
    adjudication = line.primary_adjudication
    if adjudication is None:
        pap, ppay = apply_plan(peligible, pcov.covered, pded, plimit, pterms.share)
        psource = "calculated"
        conditions.append("Primary decision is simulated from mock plan terms, not an adjudicated result.")
    else:
        pap, ppay = adjudication.deductible_applied, adjudication.payment
        if not (_is_int(pap) and _is_int(ppay) and pap >= 0 and ppay >= 0):
            raise _Hold("Primary adjudication amounts must be non-negative integer paise.")
        if not pcov.covered and (pap or ppay):
            raise _Hold("Primary adjudication pays on a line the primary coverage decision excludes.")
        if pap > min(pded, peligible) or ppay > min(plimit, peligible - pap):
            raise _Hold("Primary adjudication contradicts the coverage decision or remaining balances.")
        psource = "adjudicated"
        calc = apply_plan(peligible, pcov.covered, pded, plimit, pterms.share)
        if calc != (pap, ppay):
            notes.append("Primary adjudication differs from the mock-terms calculation; the adjudication is used.")
    primary_leg = _leg(primary, pcov.covered, pcov.allowed, peligible, pded, pap, ppay, plimit,
                       psource, pterms.period_start)
    new_state[pkey] = [primary_leg.deductible_closing, primary_leg.limit_closing]

    collectible = available - ppay
    if collectible < 0:
        raise _Hold("Primary payment exceeds billed charges less write-off.")

    # Secondary
    secondary_leg = None
    spay = 0
    if secondary:
        skey, sterms, scov = info[secondary]
        sded, slimit = state.setdefault(skey, [sterms.deductible_remaining, sterms.limit_remaining])
        seligible = min(scov.allowed, collectible) if scov.covered else 0
        sap, spay = apply_plan(seligible, scov.covered, sded, slimit, sterms.share)
        secondary_leg = _leg(secondary, scov.covered, scov.allowed, seligible, sded, sap, spay, slimit,
                             "calculated", sterms.period_start)
        new_state[skey] = [secondary_leg.deductible_closing, secondary_leg.limit_closing]

    patient = collectible - spay

    # Independent invariants. A failure here is an engine defect, so hold rather than report.
    legs = [primary_leg] + ([secondary_leg] if secondary_leg else [])
    for leg in legs:
        if min(leg.eligible, leg.deductible_applied, leg.payment, leg.deductible_closing, leg.limit_closing) < 0:
            raise _Hold("Internal check failed: negative amount or exceeded cap.")
        if leg.payment > leg.limit_opening or leg.deductible_applied > leg.deductible_opening:
            raise _Hold("Internal check failed: payment exceeds the applicable cap.")
    if patient < 0 or line.billed != line.write_off + ppay + spay + patient:
        raise _Hold("Internal check failed: line does not reconcile.")

    state.update(new_state)
    status = CONDITIONAL if conditions else FINAL
    if conditions:
        estimated_members.add(line.member)
    return LineResult(
        line_id=line.line_id, member=line.member, code=line.code, service_date=line.service_date,
        status=status, billed=line.billed, write_off=line.write_off, primary=primary_leg,
        secondary=secondary_leg, patient=patient, conditions=tuple(dict.fromkeys(conditions)),
        notes=tuple(notes),
    )


def evaluate(request: ClaimRequest) -> Evaluation:
    """Evaluate all lines in service-date order (supplied order breaks ties).

    A held line blocks later lines of the same member, because their balances
    would depend on the held result. Nothing is written anywhere.
    """
    ids = [line.line_id for line in request.lines]
    if len(set(ids)) != len(ids):
        raise ValueError("Duplicate line_id values in the request.")
    if not request.lines:
        return Evaluation(status=HOLD, lines=(), holds=("The claim has no lines, so there is nothing to evaluate.",))
    order = sorted(range(len(request.lines)), key=lambda i: (request.lines[i].service_date, i))
    state: dict = {}
    estimated_members: set = set()
    blocked: set = set()
    results = []
    for index in order:
        line = request.lines[index]
        try:
            if line.member in blocked:
                raise _Hold("An earlier line for this member is on hold, so balances are unresolved.")
            results.append(_evaluate_line(line, request, state, estimated_members))
        except _Hold as hold:
            blocked.add(line.member)
            results.append(LineResult(
                line_id=line.line_id, member=line.member, code=line.code,
                service_date=line.service_date, status=HOLD, billed=line.billed,
                holds=(str(hold),),
            ))

    statuses = {r.status for r in results}
    overall = HOLD if HOLD in statuses else CONDITIONAL if CONDITIONAL in statuses else FINAL
    totals = {}
    for member in {r.member for r in results}:
        mine = [r for r in results if r.member == member]
        if any(r.status == HOLD for r in mine):
            continue
        totals[member] = {
            "billed": sum(r.billed for r in mine),
            "write_off": sum(r.write_off for r in mine),
            "primary": sum(r.primary.payment for r in mine),
            "secondary": sum(r.secondary.payment if r.secondary else 0 for r in mine),
            "patient": sum(r.patient for r in mine),
        }
    closing = {key: tuple(value) for key, value in state.items()} if overall != HOLD else {}
    return Evaluation(status=overall, lines=tuple(results), closing=closing, totals=totals)


# --------------------------------------------------------------------------
# Ledger: idempotent finalization and retries
# --------------------------------------------------------------------------

class ReconciliationRequired(Exception):
    """A changed payload, a repeated service, an overlapping incomplete claim, or a late claim."""


class NotFinal(Exception):
    """The claim is not final_ready, so it cannot be finalized."""

    def __init__(self, evaluation: Evaluation):
        super().__init__(f"Claim status is {evaluation.status}; it cannot be finalized.")
        self.evaluation = evaluation


class InsurerCallFailed(Exception):
    """An insurer call failed or timed out; retry with the same claim id."""


def request_digest(request: ClaimRequest) -> str:
    payload = json.dumps(asdict(request), default=str, sort_keys=True)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


class Ledger:
    """Mock of the system that owns deductible and payout-limit balances.

    Balances are tracked by (member, plan, policy period). Each plan's payment
    is a separate step keyed by (claim_id, line_id, plan). A step is recorded
    and its balances reduced only after the insurer call succeeds, and never
    twice. A retry after a timeout replays the stored evaluation instead of
    recomputing from balances the first leg already reduced.
    """

    def __init__(self):
        self._lock = threading.RLock()
        self._balances: dict = {}
        self._claims: dict = {}
        self._latest: dict = {}
        self._services: list = []  # every service accepted by a started claim, complete or not

    def balances(self) -> dict:
        with self._lock:
            return {key: tuple(value) for key, value in self._balances.items()}

    def finalize(self, claim_id: str, request: ClaimRequest, submit=None, *, insurer=None) -> Evaluation:
        """Finalize a claim. `submit(claim_id, line_result, leg)` calls the insurer.

        Pass `insurer` to submit each step with its idempotency key. An incomplete
        claim must resume against the same mock insurer instance.
        `submit` confirms a step by returning None or True. Raising, or returning anything
        else (False, a dict, ...), counts as a failed call and leaves balances untouched.
        A claim is rejected with ReconciliationRequired, with no balance or payment change, when:
          - its payload differs from an earlier submission under the same claim id;
          - it repeats a service (same member, code and overlapping dates) already submitted,
            unless both lines carry different service identifiers;
          - it uses the member, plan and period balances of a claim that has not completed;
          - a line is dated before an already finalized claim for the member.
        """
        if submit is not None and insurer is not None:
            raise ValueError("Pass either submit or insurer.")
        digest = request_digest(request)
        with self._lock:
            record = self._claims.get(claim_id)
            if record is None:
                record = self._start(claim_id, request, digest)
                record["insurer"] = insurer
            elif record["digest"] != digest:
                raise ReconciliationRequired(
                    f"Claim {claim_id} was resubmitted with a different payload."
                )
            if not record["complete"]:
                if record["insurer"] is not insurer:
                    raise ReconciliationRequired("Resume the claim with its original insurer.")
                self._run_steps(claim_id, record, submit, insurer)
            return record["evaluation"]

    @staticmethod
    def _service(claim_id, line):
        return {
            "claim_id": claim_id, "line_id": line.line_id, "member": line.member, "code": line.code,
            "start": line.service_date, "end": line.service_end or line.service_date,
            "service_id": line.service_id, "service_source": line.service_id_source,
        }

    @staticmethod
    def _same_service(a, b):
        """Same member and code, overlapping dates, and not proven distinct by their service ids.

        Ids prove two services are separate only when both have an id and an issuer, the issuer
        is the same system, and the ids differ. Anything else cannot support that conclusion.
        """
        if a["member"] != b["member"] or a["code"] != b["code"]:
            return False
        if a["start"] > b["end"] or b["start"] > a["end"]:
            return False
        proven_distinct = (
            a["service_id"] is not None and b["service_id"] is not None
            and a["service_source"] is not None and a["service_source"] == b["service_source"]
            and a["service_id"] != b["service_id"]
        )
        return not proven_distinct

    def _check_duplicates(self, claim_id, request):
        services = [self._service(claim_id, line) for line in request.lines]
        for i, a in enumerate(services):
            for b in services[i + 1:]:
                if self._same_service(a, b):
                    raise ReconciliationRequired(
                        f"Lines {a['line_id']} and {b['line_id']} are the same service for {a['member']} "
                        f"(code {a['code']}, overlapping dates) and carry no distinct service identifiers."
                    )
            for earlier in self._services:
                if self._same_service(a, earlier):
                    raise ReconciliationRequired(
                        f"Line {a['line_id']} repeats a service already submitted under claim "
                        f"{earlier['claim_id']} (code {a['code']}, overlapping dates) without a distinct "
                        "service identifier. Nothing was paid or recorded; reconcile first."
                    )
        return services

    def _check_incomplete_claims(self, request):
        members = {line.member for line in request.lines}
        wanted = {(t.member, t.plan, t.period_start) for t in request.terms if t.member in members}
        for other_id, other in self._claims.items():
            if other["complete"]:
                continue
            shared = wanted & other["keys"]
            if shared:
                raise ReconciliationRequired(
                    f"Claim {other_id} is incomplete and uses the same member, plan and policy-period "
                    "balances. Finish or reconcile it before submitting another claim against them."
                )

    def _start(self, claim_id, request, digest):
        services = self._check_duplicates(claim_id, request)
        self._check_incomplete_claims(request)
        for line in request.lines:
            latest = self._latest.get(line.member)
            if latest is not None and line.service_date < latest:
                raise ReconciliationRequired(
                    f"Line {line.line_id} is dated before an already finalized claim for {line.member}."
                )
        seeded = []
        for t in request.terms:
            key = (t.member, t.plan, t.period_start)
            ded, limit = self._balances.get(key, [t.deductible_remaining, t.limit_remaining])
            seeded.append(replace(t, deductible_remaining=ded, limit_remaining=limit))
        evaluation = evaluate(replace(request, terms=tuple(seeded)))
        if evaluation.status != FINAL:
            raise NotFinal(evaluation)
        for t in request.terms:
            self._balances.setdefault(
                (t.member, t.plan, t.period_start), [t.deductible_remaining, t.limit_remaining]
            )
        for line in request.lines:
            self._latest[line.member] = max(self._latest.get(line.member, line.service_date), line.service_date)
        record = {
            "digest": digest, "evaluation": evaluation, "done": set(), "complete": False,
            "keys": set(evaluation.closing),
        }
        self._claims[claim_id] = record
        self._services.extend(services)
        return record

    def _run_steps(self, claim_id, record, submit, insurer):
        for result in record["evaluation"].lines:
            for leg in (result.primary, result.secondary):
                if leg is None or not (leg.payment or leg.deductible_applied):
                    continue
                step = (claim_id, result.line_id, leg.plan)
                if step in record["done"]:
                    continue
                key = (result.member, leg.plan, leg.period_start)
                ded, limit = self._balances[key]
                if leg.deductible_applied > ded or leg.payment > limit:
                    raise ReconciliationRequired(
                        f"Balances for {key} cannot absorb step {step}; reconciliation required."
                    )
                if insurer is not None or submit is not None:
                    try:
                        if insurer is not None:
                            response = insurer.submit_payment(step, result.member, leg)
                        else:
                            response = submit(claim_id, result, leg)
                    except Exception as error:
                        raise InsurerCallFailed(
                            f"Plan {leg.plan} call failed for line {result.line_id}: {error}"
                        ) from error
                    if response is not True and (insurer is not None or response is not None):
                        raise InsurerCallFailed(
                            f"Plan {leg.plan} did not confirm line {result.line_id} (response: {response!r})."
                        )
                self._balances[key] = [ded - leg.deductible_applied, limit - leg.payment]
                record["done"].add(step)
        record["complete"] = True
