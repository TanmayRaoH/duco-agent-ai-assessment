"""Turn intake evidence and insurer lookups into a claim request for the COB engine.

Nothing here decides a payment. The handoff only decides what the engine is told, and it never
fills a gap with a guess:

* A patient is matched to an insured member by exact normalised name. No match, or several, holds.
* Billed amounts, codes and dates are taken from the documents. An unresolved one holds.
* `code_confirmed` is always set explicitly from the intake evidence (inferred codes are false).
* Provider write-offs come from the provider contract, never from the claim itself.
* Billed units that are not stated, and clinical findings that do not support the procedure, are
  passed on as review conditions. Findings that contradict the procedure hold the line.
* A missing service date can be replaced by an explicit assumed date with a plausible-date
  window. The engine holds the line if any day in the window would change plan order or period.
* Anything that cannot become a claim line is a HeldInput. It blocks that member's other lines,
  because their balances would depend on it.
"""

from dataclasses import dataclass, replace
from datetime import date

from .cob import Authorization, ClaimLine, ClaimRequest, LineCoverage
from .insurers import InsurerError, InsurerTimeout

CLINICAL_KEYS = ("acl_tear", "meniscus_tear")
NO_DATES = object()  # the document states no service date at all


@dataclass(frozen=True)
class AssumedDate:
    """A service date supplied by the user, with the range of dates it could plausibly be."""
    day: date
    window_start: date
    window_end: date
    reason: str


@dataclass(frozen=True)
class HandoffOptions:
    surgery_date: AssumedDate | None = None  # used only when the estimate states no surgery date
    attempts: int = 2  # tries per lookup when an insurer times out


@dataclass(frozen=True)
class HeldInput:
    """Something from the documents that could not become a claim line."""
    source: str
    subject: str
    reasons: tuple
    member: str | None = None


@dataclass(frozen=True)
class Handoff:
    request: ClaimRequest
    held_inputs: tuple
    assumptions: tuple
    lookup_failures: tuple
    members: dict  # document role -> member id
    details: dict = None  # line id -> {"description": text, "support": tuple of quoted evidence}
    assumed_dates: tuple = ()  # the AssumedDate values that were used, for the outputs


class _LookupFailed(Exception):
    pass


class _Lookup:
    """Calls the insurer API, repeats a timed-out read, and records every failure."""

    def __init__(self, api, attempts):
        self.api, self.attempts, self.failures = api, max(1, attempts), []

    def __call__(self, label, method, *args):
        last = None
        for _ in range(self.attempts):
            try:
                return getattr(self.api, method)(*args)
            except InsurerTimeout as error:
                last = error
            except InsurerError as error:
                last = error
                break
        reason = f"{label}: {last or 'lookup failed'}"
        self.failures.append(reason)
        raise _LookupFailed(reason)


def _units_condition(label, units):
    status = (units or {}).get("status")
    value = (units or {}).get("value")
    if status == "stated" and value == 1:
        return None
    if status == "stated":
        return f"{label}: {value} units are stated; it is not confirmed whether the charge is per unit or the line total."
    if status == "ambiguous":
        return f"{label}: the billed units are ambiguous in the document."
    return f"{label}: billed units are not stated in the document; none were assumed."


class _Builder:
    def __init__(self, api, options):
        self.api, self.options = api, options
        self.lookup = _Lookup(api, options.attempts)
        self.held: list[HeldInput] = []
        self.assumptions: list[str] = []
        self.assumed: list[AssumedDate] = []
        self.lines: list[ClaimLine] = []
        self.coverage: dict = {}
        self.authorizations: dict = {}
        self._member_data: dict = {}
        self.details: dict = {}
        self.members: dict = {}

    # ---- member and insurer data ----

    def hold(self, source, subject, reasons, member=None):
        self.held.append(HeldInput(source, subject, tuple(reasons), member))

    def member_for(self, role, evidence):
        patient = evidence.get("patient") or {}
        name = patient.get("name")
        if not name:
            if patient.get("source"):  # a name was printed but could not be read reliably
                self.hold(role, "patient", ["The patient name could not be read reliably, so the document cannot be matched to a member."])
            else:
                self.hold(role, "patient", ["The document does not name a single patient, so it cannot be matched to a member."])
            return None
        try:
            ids = self.lookup(f"member lookup for the {role}", "find_members", name)
        except _LookupFailed as failure:
            self.hold(role, "patient", [f"The patient '{name}' could not be matched ({failure})."])
            return None
        if not ids:
            self.hold(role, "patient", [f"No insured member matches the patient name '{name}'."])
            return None
        if len(ids) > 1:
            self.hold(role, "patient", [f"The patient name '{name}' matches more than one insured member."])
            return None
        self.members[role] = ids[0]
        return ids[0]

    def member_data(self, member):
        if member not in self._member_data:
            try:
                enrollments = self.lookup(f"enrollment lookup for {member}", "enrollments", member)
                terms = self.lookup(f"balance lookup for {member}", "terms", member)
                self._member_data[member] = (enrollments, terms)
            except _LookupFailed as failure:
                self._member_data[member] = None
                self.hold("insurer", "enrollment", [f"Enrollment or balances for {member} are unavailable ({failure})."], member)
        return self._member_data[member]

    def write_off(self, code, billed):
        try:
            allowed = self.lookup(f"provider contract lookup for {code}", "provider_allowed", code)
        except _LookupFailed:
            return None
        return None if allowed is None else max(0, billed - allowed)

    def attach_insurer_data(self, line, member_plans):
        """Coverage and authorization rows for every plan the member is enrolled in."""
        requirements = set()
        for plan in member_plans:
            try:
                benefit = self.lookup(f"benefit lookup for plan {plan}, code {line.code}", "benefit", plan, line.code)
            except _LookupFailed:
                benefit = None
            self.coverage[(line.line_id, plan)] = LineCoverage(
                line.line_id, plan, None if benefit is None else benefit.covered, None if benefit is None else benefit.allowed)
            if benefit is not None and benefit.clinical_requirement:
                requirements.add(benefit.clinical_requirement)
            if (plan, line.code) not in self.authorizations:
                try:
                    rule = self.lookup(f"authorization lookup for plan {plan}, code {line.code}", "authorization", plan, line.code)
                except _LookupFailed:
                    rule = None
                self.authorizations[(plan, line.code)] = Authorization(
                    plan, line.code, None if rule is None else rule.required, None if rule is None else rule.status)
        return requirements

    def add(self, line, member, clinical_check=None, description=None):
        """Add a line once the member's enrollment is known. `clinical_check(requirements)` returns
        (hold_reasons, conditions) for the benefit's documented-finding requirements."""
        data = self.member_data(member)
        if data is None:
            return
        enrollments, _ = data
        plans = sorted({e.plan for e in enrollments})
        requirements = self.attach_insurer_data(line, plans)
        support = []
        if clinical_check is not None:
            holds, more, support = clinical_check(requirements)
            line = replace(line, hold_reasons=line.hold_reasons + tuple(holds),
                           review_conditions=line.review_conditions + tuple(more))
        self.details[line.line_id] = {"description": description, "support": tuple(support)}
        self.lines.append(line)


def _document(intake, role):
    return (intake.get("documents") or {}).get(role) or {}


def _service_period(evidence, role, builder, member):
    """(start, end, basis, window, conditions) from a document's dates, or None when it must hold."""
    status = evidence.get("service_dates_status")
    dates, ranges = evidence.get("service_dates") or [], evidence.get("service_ranges") or []
    unresolved = evidence.get("unresolved_dates") or []
    problems = [f"'{u['raw']}' ({u['reason']})" for u in unresolved]
    if problems:
        builder.hold(role, "service dates", ["A date on the document is unresolved: " + "; ".join(problems) + "."], member)
        return None
    if status == "resolved" and dates and not ranges:
        first, last = date.fromisoformat(min(dates)), date.fromisoformat(max(dates))
        return first, (last if last != first else None), "documented", None, []
    if status == "partial" and ranges and not dates and len(ranges) == 1:
        first, last = date.fromisoformat(ranges[0]["start"]), date.fromisoformat(ranges[0]["end"])
        return first, last, "documented", None, ["Only a service date range is stated; the individual dates billed within it are not."]
    if dates or ranges:
        builder.hold(role, "service dates", ["The document states several service dates or ranges that cannot be used together."], member)
        return None
    return NO_DATES


def _estimate_period(evidence, builder, member):
    result = _service_period(evidence, "estimate", builder, member)
    if result is None:
        return None
    if result is not NO_DATES:
        start, end, basis, window, extra = result
        if end is not None:
            builder.hold("estimate", "service dates", ["The estimate states a date range, not one surgery date."], member)
            return None
        return start, None, basis, window, extra
    assumed = builder.options.surgery_date
    if assumed is None:
        builder.hold("estimate", "surgery date", [
            "The estimate states no surgery date, so no policy period or enrollment can be selected. "
            "Supply an assumed surgery date and the range of plausible dates for a conditional estimate."], member)
        return None
    builder.assumed.append(assumed)
    builder.assumptions.append(
        f"Surgery date assumed as {assumed.day.isoformat()} (plausible {assumed.window_start.isoformat()} to "
        f"{assumed.window_end.isoformat()}): {assumed.reason}. Finalization needs the confirmed date.")
    return assumed.day, None, "assumed", (assumed.window_start, assumed.window_end), []


def _clinical_check(code, requirements, mri, estimate_member, mri_member):
    """(hold_reasons, conditions, support) for a procedure whose benefit needs a documented finding.

    `support` quotes the report sentence behind each confirmed finding, for the pre-authorization letter."""
    holds, conditions, support = [], [], []
    for requirement in sorted(requirements):
        if requirement not in CLINICAL_KEYS:
            conditions.append(f"CPT {code} needs the clinical finding '{requirement}', which this system cannot check.")
            continue
        label = requirement.replace("_", " ")
        if mri is None:
            conditions.append(f"CPT {code} needs a documented {label}, but no MRI report could be read.")
        elif mri_member is None or mri_member != estimate_member:
            holds.append(f"The MRI report could not be matched to the patient on the estimate, so the {label} for CPT {code} is unverified.")
        else:
            status = mri.get(requirement)
            findings = [f for f in mri.get("findings", []) if f["structure"] == requirement.split("_")[0] and f["status"] == "confirmed"]
            if status == "confirmed":
                support.extend(f"MRI report: \"{f['sentence']}\"" for f in findings[:1])
                if any(f["severity"] in ("partial", "ambiguous") for f in findings):
                    conditions.append(f"The MRI describes the {label} as partial or unclear; confirm it supports CPT {code}.")
            elif status in ("negated", "conflicting"):
                holds.append(f"The MRI report contradicts the procedure: {label} is '{status}', but CPT {code} requires it to be confirmed.")
            else:
                conditions.append(f"The MRI does not confirm the {label} that CPT {code} requires (status: {status}).")
    return holds, conditions, support


def build_claim(intake: dict, api, options: HandoffOptions | None = None) -> Handoff:
    builder = _Builder(api, options or HandoffOptions())

    unreadable = set()
    for role in ("invoice", "estimate", "mri"):
        document = _document(intake, role)
        if not document.get("evidence"):
            unreadable.add(role)
            builder.hold(role, "document", document.get("issues") or ["The document is missing."])

    mri_evidence = None if "mri" in unreadable else _document(intake, "mri")["evidence"]
    mri_member = None if "mri" in unreadable else builder.member_for("mri", mri_evidence)

    # ---- the surgeon's estimate ----
    if "estimate" not in unreadable:
        evidence = _document(intake, "estimate")["evidence"]
        member = builder.member_for("estimate", evidence)
        for item in evidence.get("unresolved_lines", []):
            builder.hold("estimate", f"line {item['line']}", [f"{item['reason'][:1].upper() + item['reason'][1:]}: '{item['source']}'."], member)
        if not evidence.get("lines") and not evidence.get("unresolved_lines"):
            # Without this, a surgery estimate with no readable procedure line would silently drop out of the result.
            builder.hold("estimate", "procedure lines", [
                "The estimate contains no readable procedure line (CPT code with a charge), so the surgery cannot be priced."], member)
        if member and evidence.get("lines"):
            period = _estimate_period(evidence, builder, member)
            codes = [l["code"] for l in evidence["lines"]]
            if period is not None:
                start, _, basis, window, extra = period
                for item in evidence["lines"]:
                    billed = item["amount_paise"]
                    conditions = list(extra)
                    unit = _units_condition(f"CPT {item['code']}", item.get("units"))
                    if unit:
                        conditions.append(unit)
                    if codes.count(item["code"]) > 1:
                        conditions.append(f"CPT {item['code']} appears more than once on the estimate; confirm they are separate services.")
                    line = ClaimLine(
                        line_id=f"estimate-L{item['line']}-{item['code']}", member=member, code=item["code"],
                        service_date=start, billed=billed, write_off=builder.write_off(item["code"], billed),
                        write_off_basis="contract", service_date_basis=basis, code_confirmed=item["code_confirmed"],
                        review_conditions=tuple(conditions), service_window=window,
                    )
                    builder.add(line, member, lambda reqs, code=item["code"]: _clinical_check(
                        code, reqs, mri_evidence, member, mri_member),
                        description=item.get("description") or f"CPT {item['code']}")

    # ---- the physical therapy invoice ----
    if "invoice" not in unreadable:
        evidence = _document(intake, "invoice")["evidence"]
        member = builder.member_for("invoice", evidence)
        if member:
            _invoice_line(evidence, member, builder)

    # A held input leaves the member's balances unresolved, so none of that member's lines may show numbers.
    blocked = {h.member: h for h in builder.held if h.member}
    for index, line in enumerate(builder.lines):
        if line.member in blocked and not line.hold_reasons:
            held = blocked[line.member]
            builder.lines[index] = replace(line, hold_reasons=(
                f"Another input for this member is on hold ({held.source}: {held.subject}), so balances are unresolved.",))

    members = sorted({line.member for line in builder.lines})
    enrollments, terms = [], []
    for member in members:
        data = builder.member_data(member)
        if data:
            enrollments.extend(data[0])
            terms.extend(data[1])
    request = ClaimRequest(
        lines=tuple(builder.lines), enrollments=tuple(enrollments), terms=tuple(terms),
        coverage=tuple(builder.coverage.values()), authorizations=tuple(builder.authorizations.values()),
    )
    return Handoff(request, tuple(builder.held), tuple(builder.assumptions), tuple(builder.lookup.failures),
                   dict(builder.members), dict(builder.details), tuple(builder.assumed))


def _invoice_line(evidence, member, builder):
    if evidence.get("billing_note", {}).get("status") == "needs_review":
        builder.hold("invoice", "billing note", [
            "The billing note needs clinic confirmation before the remaining patient balance can be estimated."
        ], member)
        return
    billed = evidence.get("total_paise")
    if billed is None:
        builder.hold("invoice", "total", ["The invoice total is unresolved, zero or ambiguous; no charge can be passed on."], member)
        return
    period = _service_period(evidence, "invoice", builder, member)
    if period is None:
        return
    if period is NO_DATES:
        builder.hold("invoice", "service dates", ["The invoice states no service date, so no policy period can be selected."], member)
        return
    start, end, basis, window, conditions = period
    conditions = list(conditions)

    candidates = evidence.get("procedure_candidates") or []
    try:
        categories = {builder.lookup("code category lookup", "code_category", c["code"]) for c in candidates}
        category = next(iter(categories)) if len(categories) == 1 else None
        code = builder.lookup("aggregate code lookup", "aggregate_code", category) if category else None
    except _LookupFailed:
        code = None
    if not candidates or code is None:
        builder.hold("invoice", "procedure", [
            "The invoice description gives no procedure code candidate that maps to one benefit category, "
            "so the charge cannot be priced against a benefit."], member)
        return
    unit = _units_condition("Invoice", evidence.get("billed_units"))
    if unit:
        conditions.append(unit)
    conditions.append(
        "Candidate codes " + ", ".join(c["code"] for c in candidates) + " were inferred from the description and await clinic confirmation.")
    invoice_date = evidence.get("invoice_date")
    last_service = (end or start).isoformat()
    if invoice_date and last_service > invoice_date:
        conditions.append("A service date is after the invoice date.")
    confirmed = all(c.get("code_confirmed") is True for c in candidates)  # inferred candidates are never true
    line = ClaimLine(
        line_id="invoice-aggregate", member=member, code=code, service_date=start, billed=billed,
        write_off=builder.write_off(code, billed), write_off_basis="contract", service_date_basis=basis,
        code_confirmed=confirmed, service_end=end, review_conditions=tuple(conditions), service_window=window,
    )
    builder.add(line, member, description="Physical therapy (one invoice covering all sessions)")
