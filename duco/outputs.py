"""The four outputs of a claim, all built from one validated PipelineResult.

* a payment breakdown (Markdown)
* draft pre-authorization letters, one per insurer and member
* a cost-flow visual (SVG)
* an audio briefing (a script, SSML, and optionally a WAV file)

Every output is rendered from the same `Report`, and every output carries the result's
fingerprint. Before anything is written, `verify_outputs` checks each output against the report:
every amount must be one the report holds, spoken amounts must convert back to the same numbers,
every output must carry the status wording ("conditional estimate", "on hold"), and no output may
claim an approval or a final amount that the data does not support. A single failure writes nothing.

The letters are drafts. They are never sent, and they leave fields the data cannot supply
(surgeon, facility, diagnosis code, policy number) as bracketed placeholders.
"""

import argparse
import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
import textwrap
import wave
import xml.etree.ElementTree as ET
from dataclasses import dataclass, replace
from datetime import date
from decimal import Decimal
from pathlib import Path
from xml.sax.saxutils import escape

from .cob import CONDITIONAL, FINAL, HOLD, inr
from .pipeline import add_arguments, run_from_arguments
from .transcript import ASKS, TranscriptRequest, parse_transcript


class OutputsBlocked(Exception):
    """The result cannot be turned into outputs (for example, its validation failed)."""


class AudioUnavailable(Exception):
    """No speech synthesizer is available on this machine."""


# --------------------------------------------------------------------------
# Spoken amounts (Indian grouping: lakh and crore)
# --------------------------------------------------------------------------

_ONES = ["zero", "one", "two", "three", "four", "five", "six", "seven", "eight", "nine", "ten", "eleven",
         "twelve", "thirteen", "fourteen", "fifteen", "sixteen", "seventeen", "eighteen", "nineteen"]
_TENS = {2: "twenty", 3: "thirty", 4: "forty", 5: "fifty", 6: "sixty", 7: "seventy", 8: "eighty", 9: "ninety"}
_WORD_VALUE = {**{w: i for i, w in enumerate(_ONES)}, **{w: t * 10 for t, w in _TENS.items()}}
_MULTIPLIER = {"thousand": 1_000, "lakh": 100_000, "crore": 10_000_000}
_NUMBER_WORDS = sorted(list(_WORD_VALUE) + ["hundred"] + list(_MULTIPLIER), key=len, reverse=True)
_NUMBER = r"\b(?:%s)(?:[ -](?:%s))*\b" % ("|".join(_NUMBER_WORDS), "|".join(_NUMBER_WORDS))
_SPOKEN_AMOUNT = re.compile(rf"({_NUMBER}) rupees?(?: and ({_NUMBER}) paise)?")


def _below_thousand(n):
    parts = []
    hundreds, rest = divmod(n, 100)
    if hundreds:
        parts.append(f"{_ONES[hundreds]} hundred")
    if rest:
        if rest < 20:
            parts.append(_ONES[rest])
        else:
            tens, ones = divmod(rest, 10)
            parts.append(_TENS[tens] + (f"-{_ONES[ones]}" if ones else ""))
    return " ".join(parts)


def number_in_words(n: int) -> str:
    if n < 0:
        raise ValueError("Amounts to be spoken cannot be negative.")
    if n == 0:
        return "zero"
    crore, rest = divmod(n, 10_000_000)
    lakh, rest = divmod(rest, 100_000)
    thousand, rest = divmod(rest, 1_000)
    parts = []
    if crore:
        parts.append(f"{number_in_words(crore)} crore")
    if lakh:
        parts.append(f"{_below_thousand(lakh)} lakh")
    if thousand:
        parts.append(f"{_below_thousand(thousand)} thousand")
    if rest:
        parts.append(_below_thousand(rest))
    return " ".join(parts)


def rupees_in_words(paise: int) -> str:
    rupees, remainder = divmod(paise, 100)
    text = f"{number_in_words(rupees)} {'rupee' if rupees == 1 else 'rupees'}"
    return text + (f" and {number_in_words(remainder)} paise" if remainder else "")


def words_to_number(words: str) -> int:
    tokens = [t for t in re.split(r"[ -]", words.strip()) if t]
    if "crore" in tokens:  # "one thousand two hundred crore ..." : everything before the last crore is a count of crores
        index = len(tokens) - 1 - tokens[::-1].index("crore")
        rest = " ".join(tokens[index + 1:])
        return words_to_number(" ".join(tokens[:index])) * 10_000_000 + (words_to_number(rest) if rest else 0)
    total = current = 0
    for token in tokens:
        if token == "hundred":
            current = (current or 1) * 100
        elif token in _MULTIPLIER:
            total += (current or 1) * _MULTIPLIER[token]
            current = 0
        else:
            current += _WORD_VALUE[token]
    return total + current


def spoken_amounts(text: str) -> list:
    """Every spoken amount in the text, converted back to paise."""
    return [words_to_number(m.group(1)) * 100 + (words_to_number(m.group(2)) if m.group(2) else 0)
            for m in _SPOKEN_AMOUNT.finditer(text)]


_MONEY = re.compile(r"₹\s?([0-9][0-9,]*(?:\.[0-9]{1,2})?)")


def money_tokens(text: str) -> list:
    """Every written amount (for example ₹3,50,000) converted to paise."""
    found = []
    for match in _MONEY.finditer(text):
        found.append(int(Decimal(match.group(1).replace(",", "")) * 100))
    return found


# --------------------------------------------------------------------------
# The report: the one view every output renders from
# --------------------------------------------------------------------------

@dataclass(frozen=True)
class Share:
    role: str  # "primary" or "secondary"
    plan: str
    label: str
    member_role: str | None  # the member's role on this plan: employee or dependent
    allowed: int | None
    eligible: int
    deductible_applied: int
    payment: int


@dataclass(frozen=True)
class LineView:
    line_id: str
    code: str
    description: str
    service_date: date
    service_end: date | None
    date_basis: str
    window: tuple | None
    billed: int
    write_off: int
    shares: tuple
    patient: int
    status: str
    conditions: tuple
    notes: tuple
    support: tuple
    order_reason: str
    review_conditions: tuple = ()
    simulated: bool = True
    code_confirmed: bool = True


@dataclass(frozen=True)
class MemberView:
    member: str
    name: str
    lines: tuple
    holds: tuple
    totals: dict | None  # None when anything for this member is on hold


@dataclass(frozen=True)
class Report:
    status: str
    headline: str
    fingerprint: str
    members: tuple
    assumptions: tuple
    open_items: tuple
    unassigned_holds: tuple
    household_patient: int | None
    plan_labels: dict
    authorizations: dict  # (plan, code) -> (required, status)
    letters_not_drafted: tuple
    transcript: TranscriptRequest = None  # what the user asked; the outputs answer it
    held_inputs: tuple = ()

    def amounts(self) -> set:
        found = set()
        for member in self.members:
            if member.totals:
                found.update(member.totals.values())
            for line in member.lines:
                found.update((line.billed, line.write_off, line.patient))
                for share in line.shares:
                    found.update(v for v in (share.allowed, share.eligible, share.deductible_applied, share.payment) if v is not None)
            for plan_total in _plan_totals(member).values():
                found.add(plan_total)
        if self.household_patient is not None:
            found.add(self.household_patient)
        return found


def _plan_totals(member: MemberView) -> dict:
    """Payments by plan, in payment order (shares are stored primary first)."""
    totals = {}
    for line in member.lines:
        for share in line.shares:
            totals[share.plan] = totals.get(share.plan, 0) + share.payment
    return totals


_HEADLINES = {
    CONDITIONAL: "CONDITIONAL ESTIMATE - not final",
    HOLD: "ON HOLD - figures are shown only where every input is resolved",
    FINAL: "ESTIMATE FROM DOCUMENTED INPUTS - review before use",
}


def _article(word):
    return "an" if word[:1].lower() in "aeiou" else "a"


def _enrolment_role(enrollments, member, plan, day):
    for e in enrollments:
        if e.member == member and e.plan == plan and e.status == "active" and e.start <= day \
                and (e.end is None or day <= e.end):
            return e.role
    return None


def _order_reason(name, shares):
    if len(shares) == 1:
        return f"{name} has one active plan, {shares[0].label}, so it pays."
    first, second = shares
    if first.member_role and second.member_role and first.member_role != second.member_role:
        return (f"{name} is {_article(first.member_role)} {first.member_role} on {first.label} and "
                f"{_article(second.member_role)} {second.member_role} on {second.label}, so {first.label} pays first.")
    return f"{first.label} pays first and {second.label} pays second, from the enrollment records."


def build_report(result) -> Report:
    if not result.validated:
        raise OutputsBlocked("The independent validation failed, so no output may be produced: "
                             + "; ".join(result.validation_problems[:3]))
    request, evaluation = result.request, result.evaluation
    claim_lines = {line.line_id: line for line in request.lines}
    labels = {}
    for plan in {e.plan for e in request.enrollments}:
        insurer = result.insurers.get(plan)
        labels[plan] = f"{insurer} (Plan {plan})" if insurer else f"Plan {plan}"

    members = {}
    for r in evaluation.lines:
        members.setdefault(r.member, {"lines": [], "holds": []})
    for held in result.held_inputs:
        if held.member:
            members.setdefault(held.member, {"lines": [], "holds": []})
    for member in result.names:
        members.setdefault(member, {"lines": [], "holds": []})
    names = {m: result.names.get(m) or m for m in members}

    for r in evaluation.lines:
        bucket = members[r.member]
        if r.status == HOLD:
            bucket["holds"].extend(r.holds)
            continue
        claim = claim_lines[r.line_id]
        shares = []
        for role, leg in (("primary", r.primary), ("secondary", r.secondary)):
            if leg is not None:
                shares.append(Share(role, leg.plan, labels.get(leg.plan, f"Plan {leg.plan}"),
                                    _enrolment_role(request.enrollments, r.member, leg.plan, r.service_date),
                                    leg.allowed, leg.eligible, leg.deductible_applied, leg.payment))
        detail = result.details.get(r.line_id, {})
        bucket["lines"].append(LineView(
            line_id=r.line_id, code=r.code, description=detail.get("description") or f"CPT {r.code}",
            service_date=r.service_date, service_end=claim.service_end,
            date_basis=claim.service_date_basis, window=claim.service_window, billed=r.billed,
            write_off=r.write_off, shares=tuple(shares), patient=r.patient, status=r.status,
            conditions=r.conditions, notes=r.notes, support=tuple(detail.get("support", ())),
            order_reason=_order_reason(names[r.member], shares), review_conditions=claim.review_conditions,
            simulated=claim.primary_adjudication is None, code_confirmed=claim.code_confirmed,
        ))
    unassigned = []
    for held in result.held_inputs:
        text = [f"{held.source} / {held.subject}: {reason}" for reason in held.reasons]
        (members[held.member]["holds"] if held.member else unassigned).extend(text)

    views = []
    for member in sorted(members, key=lambda m: (names[m].casefold(), m)):
        bucket = members[member]
        holds = tuple(dict.fromkeys(bucket["holds"]))
        totals = None
        if bucket["lines"] and not holds and member in evaluation.totals:
            totals = dict(evaluation.totals[member])
        # A person with anything on hold is on hold everywhere: no figures, no letters.
        views.append(MemberView(member, names[member], () if holds or not totals else tuple(bucket["lines"]), holds, totals))

    authorizations = {(a.plan, a.code): (a.required, a.status) for a in request.authorizations}
    open_items = _open_items(views, claim_lines, authorizations, labels)
    not_drafted = [f"No letters were drafted for {v.name} because part of the claim is on hold." for v in views if not v.totals]
    household = None
    if views and all(v.totals for v in views) and not result.held_inputs:
        household = sum(v.totals["patient"] for v in views)
    if result.assumed_dates:
        assumptions = tuple(
            f"The surgery date is assumed to be {_fmt_date(a.day)}. It could be anywhere from {_fmt_date(a.window_start)} "
            f"to {_fmt_date(a.window_end)}. Reason given: {a.reason.rstrip('.')}. It must be confirmed before anything is final."
            for a in result.assumed_dates)
    else:
        assumptions = tuple(result.assumptions)
    return Report(
        status=result.status, headline=_HEADLINES[result.status], fingerprint=result.digest, members=tuple(views),
        assumptions=assumptions, open_items=tuple(open_items), unassigned_holds=tuple(unassigned),
        household_patient=household, plan_labels=labels, authorizations=authorizations,
        letters_not_drafted=tuple(not_drafted), transcript=result.transcript or parse_transcript(None),
        held_inputs=tuple(result.held_inputs),
    )


def _open_items(views, claim_lines, authorizations, labels):
    """(kind, text) pairs. The kind is explicit so no output has to guess it from the wording."""
    items = []
    simulated = False
    for view in views:
        for line in view.lines:
            claim = claim_lines[line.line_id]
            if claim.service_date_basis == "assumed":
                items.append(("date", f"{view.name}: the date for CPT {line.code} is assumed to be {_fmt_date(line.service_date)}."))
            if not claim.code_confirmed:
                items.append(("code", f"{view.name}: the procedure code for {line.description} is an unconfirmed candidate and needs clinic confirmation."))
            simulated = simulated or claim.primary_adjudication is None
            for condition in claim.review_conditions:
                items.append(("review", f"{view.name}: {condition}"))
            for share in line.shares:
                required, status = authorizations.get((share.plan, line.code), (None, None))
                if required is None:
                    items.append(("authorization_unknown", f"Whether {share.label} requires authorization for CPT {line.code} is unknown."))
                elif required and status != "approved":
                    items.append(("authorization", f"Pre-authorization for CPT {line.code} at {share.label} is {status or 'not confirmed'}."))
    if simulated:
        items.append(("simulated", "Insurer payments are calculated from plan terms and are not adjudicated decisions."))
    return list(dict.fromkeys(items))


def _fmt_date(day: date) -> str:
    return f"{day.day} {day:%B %Y}"


def _when(line) -> str:
    if line.service_end and line.service_end != line.service_date:
        return f"{_fmt_date(line.service_date)} to {_fmt_date(line.service_end)}"
    text = _fmt_date(line.service_date)
    if line.date_basis == "assumed":
        text += " (ASSUMED, to be confirmed"
        if line.window:
            text += f"; plausible dates {_fmt_date(line.window[0])} to {_fmt_date(line.window[1])}"
        text += ")"
    return text


# --------------------------------------------------------------------------
# 1. Payment breakdown
# --------------------------------------------------------------------------

def build_breakdown(report: Report) -> str:
    out = ["# Payment breakdown", "", f"**{report.headline}**", "", f"Result reference: `{report.fingerprint}`", ""]
    if report.status == CONDITIONAL:
        out += ["This is a conditional estimate. The figures can change when the items listed below are confirmed. "
                "No claim or request has been submitted.", ""]
    elif report.status == HOLD:
        out += ["This claim is on hold. Figures appear only for people whose inputs are all resolved. "
                "No claim or request has been submitted.", ""]
    if report.assumptions:
        out += ["## Assumptions", ""] + [f"- {a}" for a in report.assumptions] + [""]
    for member in report.members:
        out += [f"## {member.name}", ""]
        if not member.totals:
            out += ["**On hold. No figures are shown for this person.**", ""] + [f"- {h}" for h in member.holds] + [""]
            continue
        for line in member.lines:
            first = line.shares[0]
            second = line.shares[1] if len(line.shares) > 1 else None
            out += [f"### CPT {line.code} - {line.description}", "", f"Date: {_when(line)}", "", line.order_reason, "",
                    "| Billed | Provider write-off | " + f"{first.label} pays" + (f" | {second.label} pays" if second else "") + " | You pay |",
                    "| ---: | ---: | ---: |" + (" ---: |" if second else "") + " ---: |",
                    f"| {inr(line.billed)} | {inr(line.write_off)} | {inr(first.payment)}"
                    + (f" | {inr(second.payment)}" if second else "") + f" | {inr(line.patient)} |", ""]
            out += [f"- {first.label}: eligible {inr(first.eligible)}, deductible applied {inr(first.deductible_applied)}"]
            if second:
                out += [f"- {second.label}: eligible {inr(second.eligible)}, deductible applied {inr(second.deductible_applied)}"]
            out += [""] + [f"- Note: {n}" for n in line.notes] + ([""] if line.notes else [])
        t = member.totals
        out += [f"**{member.name} in total:** billed {inr(t['billed'])}, provider write-off {inr(t['write_off'])}, "
                f"first payers {inr(t['primary'])}, second payers {inr(t['secondary'])}, "
                f"**you pay {inr(t['patient'])}**.", ""]
    if report.household_patient is not None:
        out += [f"## Out of pocket in total", "", f"**{inr(report.household_patient)}** across everyone above (conditional estimate).", ""]
    if report.unassigned_holds:
        out += ["## Inputs on hold", ""] + [f"- {h}" for h in report.unassigned_holds] + [""]
    if report.open_items:
        out += ["## Still to be confirmed", ""] + [f"- {text}" for _, text in report.open_items] + [""]
    if report.letters_not_drafted:
        out += ["## Letters not drafted", ""] + [f"- {n}" for n in report.letters_not_drafted] + [""]
    return "\n".join(out).rstrip() + "\n"


# --------------------------------------------------------------------------
# 2. Draft pre-authorization letters
# --------------------------------------------------------------------------

@dataclass(frozen=True)
class Letter:
    plan: str
    member: str
    filename: str
    text: str
    codes: tuple


def _safe(text):
    return re.sub(r"[^A-Za-z0-9_.-]+", "_", text).strip("_") or "x"


def selected_plans(report: Report):
    """The plans the user wants letters for: all of them, or only the insurers they named.

    Returns (plans, notes). "Both insurers" or no named insurer means all plans. A name that
    matches no plan is reported and ignored, and if nothing matches every plan is used.
    """
    request = report.transcript
    if request is None or request.all_insurers or not request.insurers_named:
        return sorted(report.plan_labels), []
    chosen, notes = set(), []
    for token in request.insurers_named:
        wanted = token.casefold().replace("-", " ").replace("#", " ")
        wanted = " ".join(wanted.split())
        matched = {plan for plan, label in report.plan_labels.items()
                   if wanted == label.split(" (")[0].casefold() or wanted == f"plan {plan}".casefold()}
        if matched:
            chosen |= matched
        else:
            notes.append(f"I could not match '{token}' to either insurer.")
    return (sorted(chosen), notes) if chosen else (sorted(report.plan_labels), notes)


def build_letters(report: Report, plans=None) -> list:
    letters = []
    for plan in sorted(report.plan_labels):
        if plans is not None and plan not in plans:
            continue
        for member in report.members:
            entries = []
            for line in member.lines:
                for share in line.shares:
                    required, status = report.authorizations.get((plan, line.code), (None, None))
                    if share.plan == plan and required is True and status != "approved":
                        entries.append((line, share, status))
            if entries:
                letters.append(_letter(report, plan, member, entries))
    return letters


def _letter_status(entries):
    return CONDITIONAL if any(line.status == CONDITIONAL for line, _, _ in entries) else FINAL


def _letter(report, plan, member, entries):
    label = report.plan_labels[plan]
    roles = {share.member_role for _, share, _ in entries}
    role = next(iter(roles)) if len(roles) == 1 and None not in roles else None
    out = [
        "DRAFT - NOT SUBMITTED",
        _HEADLINES[_letter_status(entries)],
        "Review every item before sending. Fields in [brackets] must be completed by the sender.",
        "",
        f"To: {label}, Pre-authorization team",
        f"Re: Request for pre-authorization - {member.name} (member ID {member.member})",
        "Date: [date of sending]",
        f"Result reference: {report.fingerprint}",
        "",
        "Dear Pre-authorization Team,",
        "",
        f"We ask you to review the planned procedure(s) below for {member.name}"
        + (f", who is covered under your plan as {_article(role)} {role}." if role else ", who is covered under your plan."),
        "",
        "Planned procedures",
    ]
    for number, (line, share, status) in enumerate(entries, 1):
        out += [
            f"{number}. CPT {line.code} - {line.description}",
            f"   Date: {_when(line)}",
            f"   Provider's estimated charge: {inr(line.billed)}",
        ]
        if share.allowed is not None:
            out.append(f"   Allowed amount under your plan: {inr(share.allowed)}")
        out.append(f"   Authorization status in your records: {status or 'not confirmed'}")
        # (the status shown is this plan's own; another plan's status is never mentioned here)
        position = "first" if share.role == "primary" else "second, after the other plan has paid"
        kind = "conditional estimate" if line.status == CONDITIONAL else "estimate"
        out.append(f"   Estimated payment by your plan, paying {position}: {inr(share.payment)} "
                   f"({kind}; this letter does not ask you to pay it)")
    support = [s for line, _, _ in entries for s in line.support]
    out += ["", "Clinical support"]
    out += [f"- {s}" for s in dict.fromkeys(support)] or ["- [No clinical document is attached. Attach the MRI report and surgeon's notes.]"]
    other = []
    for line, _, _ in entries:
        for share in line.shares:
            if share.plan != plan and share.label not in other:
                other.append(share.label)
    out += ["", "Other coverage"]
    out += [f"{member.name} is also covered under " + " and ".join(other)
            + ". " + " ".join(dict.fromkeys(line.order_reason for line, _, _ in entries))] if other else \
        [f"No other active coverage was found for {member.name}."]
    items = []
    for line, _, _ in entries:
        if line.date_basis == "assumed":
            items.append(f"The date for CPT {line.code} is assumed and must be confirmed.")
        if not line.code_confirmed:
            items.append(f"The procedure code for CPT {line.code} is an unconfirmed candidate.")
        items.extend(line.review_conditions)
        if line.simulated:
            items.append("The payment estimates are calculated from plan terms. They are not decisions by any insurer.")
    out += ["", "Items still to be confirmed before this is relied on"] + [f"- {c}" for c in dict.fromkeys(items)]
    out += ["", "Please tell us what further information you need.",
            "[Surgeon's name, facility, diagnosis (ICD-10) code, policy number and contact details to be added by the sender.]",
            "", "Yours sincerely,", "[Sender's name and relationship to the patient]"]
    codes = tuple(line.code for line, _, _ in entries)
    return Letter(plan, member.member, f"preauth_{_safe(plan)}_{_safe(member.member)}.txt", "\n".join(out) + "\n", codes)


# --------------------------------------------------------------------------
# 2b. Answers to what the user asked
# --------------------------------------------------------------------------

@dataclass(frozen=True)
class Answer:
    ask: str
    heading: str
    written: tuple  # sentences for response.md, with written amounts
    spoken: tuple  # the same sentences for the audio, with amounts in words
    facts: dict  # the answer as data, so a test can compare it with the engine


def _what(lines) -> str:
    """How a procedure is named in a sentence: the code for a numeric CPT code, else a short description."""
    parts = []
    for line in lines:
        parts.append(f"CPT {line.code}" if line.code.isdigit() else (line.description.split(" (")[0].strip().lower() or f"CPT {line.code}"))
    parts = list(dict.fromkeys(parts))
    return parts[0] if len(parts) == 1 else ", ".join(parts[:-1]) + " and " + parts[-1]


_DOCUMENT_NAMES = {"invoice": "the invoice", "estimate": "the surgeon's estimate", "mri": "the MRI report",
                   "insurer": "the insurer's data", "transcript": "your message"}


def unusable_sentences(report: Report) -> list:
    """Describe every held input, including documents already matched to a patient."""
    out = []
    for held in report.held_inputs:
        name = _DOCUMENT_NAMES.get(held.source, f"the {held.source}")
        if held.source == "invoice" and held.subject == "service dates":
            out.append("I could not use the invoice to verify the service dates. "
                       "Please confirm the dates of the sessions or provide a clearer invoice.")
            continue
        for reason in held.reasons:
            first, _, rest = reason.partition(" ")
            first = first if first.isupper() else first.lower()
            out.append(f"I could not use {name}: {(first + ' ' + rest).strip().rstrip('.')}.")
    return list(dict.fromkeys(out))


def spoken_unusable_sentences(report: Report) -> list:
    """The same notices for the ear: the reason only. Quoted scan text (CPT codes, garbled amounts) is
    useful to read and meaningless to hear, so the quoted part is dropped."""
    out = [re.sub(r":? '[^']*'\.$", ".", sentence) for sentence in unusable_sentences(report)]
    return list(dict.fromkeys(out))


def _hold_reason(member: MemberView, report: Report | None = None) -> str:
    if member.holds:
        if member.holds[0].startswith("invoice / service dates: "):
            return "the service dates on the invoice need confirmation"
        reason = re.sub(r"^[a-z]+ / [^:]+: ", "", member.holds[0])
        return (reason[:1].lower() + reason[1:]).rstrip(".")
    if report is not None and report.unassigned_holds:
        return "some of your documents could not be used"
    return "an input is unresolved"


def _order_groups(member: MemberView) -> dict:
    groups = {}
    for line in member.lines:
        first, second = line.shares[0], (line.shares[1] if len(line.shares) > 1 else None)
        groups.setdefault((first.plan, second.plan if second else None), []).append(line)
    return groups


def order_sentences(report: Report, member: MemberView) -> list:
    if not member.totals:
        return [f"I cannot say who pays first for {member.name} yet, because {_hold_reason(member, report)}."]
    out = []
    for (first_plan, second_plan), lines in _order_groups(member).items():
        first = report.plan_labels.get(first_plan, f"Plan {first_plan}")
        if second_plan:
            second = report.plan_labels.get(second_plan, f"Plan {second_plan}")
            out.append(f"For {member.name}'s {_what(lines)}, {first} pays first and {second} pays second.")
        else:
            out.append(f"For {member.name}'s {_what(lines)}, {first} is the only plan, so it pays.")
    out.extend(dict.fromkeys(line.order_reason for line in member.lines))
    return out


def owe_sentences(report: Report, member: MemberView, fmt) -> list:
    if not member.totals:
        return [f"I cannot give a figure for {member.name} yet, because {_hold_reason(member, report)}."]
    t, plans = member.totals, _plan_totals(member)
    out = [f"{member.name}'s care is billed at {fmt(t['billed'])}. The provider writes off {fmt(t['write_off'])}."]
    out += [f"{report.plan_labels.get(plan, 'Plan ' + plan)} is expected to pay {fmt(paid)}." for plan, paid in plans.items()]
    out.append(f"{member.name} would pay an estimated {fmt(t['patient'])} out of pocket.")
    return out


def household_sentence(report: Report, fmt) -> str:
    if report.household_patient is not None:
        return f"In total, your family would pay an estimated {fmt(report.household_patient)} out of pocket."
    return "I cannot give a total out of pocket amount until everything on hold is resolved."


def _requirement(report: Report, line: LineView, plan: str):
    return report.authorizations.get((plan, line.code), (None, None))


def build_answers(report: Report, needed: list, notes: list) -> list:
    """One answer for each question the user asked, in the order they asked. A question that was
    declined or never asked gets no answer. Every answer is built only from the report."""
    request, answers = report.transcript, []
    for ask in request.asks:
        if ask == "payment_order":
            written, facts = [], {"order": {}, "held": []}
            for member in report.members:
                written += order_sentences(report, member)
                if member.totals:
                    facts["order"][member.member] = [
                        {"codes": [l.code for l in lines], "first": first, "second": second}
                        for (first, second), lines in _order_groups(member).items()]
                else:
                    facts["held"].append(member.member)
            heading = "Who pays first"
        elif ask == "out_of_pocket":
            written = []
            for member in report.members:
                written += owe_sentences(report, member, inr)
            written.append(household_sentence(report, inr))
            facts = {"owe": {m.member: (m.totals["patient"] if m.totals else None) for m in report.members},
                     "household": report.household_patient}
            answers.append(Answer(ask, "What you may owe", tuple(written), tuple(
                s for member in report.members for s in owe_sentences(report, member, rupees_in_words))
                + (household_sentence(report, rupees_in_words),), facts))
            continue
        else:
            written, facts = _letter_sentences(report, needed, notes)
            heading = "Pre-authorization letters"
        answers.append(Answer(ask, heading, tuple(written), tuple(written), facts))
    return answers


def _letter_sentences(report: Report, needed: list, notes: list):
    request, out = report.transcript, []
    selected = set(selected_plans(report)[0])
    declined = "preauth_letters" in request.declined
    facts = {"needed": [{"plan": l.plan, "member": l.member, "codes": list(l.codes)} for l in needed],
             "declined": declined, "no_letter_needed": [], "held": []}
    if declined:
        out.append("You said you do not need the pre-authorization letters, so I did not draft any.")
    members = {m.member: m for m in report.members}
    if needed:
        out.append(f"{number_in_words(len(needed)).capitalize()} pre-authorization "
                   f"{'letter is' if len(needed) == 1 else 'letters are'} needed{' (not drafted)' if declined else ''}.")
        groups = {}
        for letter in needed:
            groups.setdefault((letter.member, letter.codes), []).append(letter)
        for (member_id, codes), letters in groups.items():
            member = members[member_id]
            lines = [l for l in member.lines if l.code in codes]
            labels = " and for ".join(report.plan_labels[l.plan] for l in sorted(letters, key=lambda l: l.plan))
            out.append(f"For {member.name}'s {_what(lines)}, a letter is needed for {labels}.")
    for member in report.members:
        if not member.totals:
            out.append(f"I cannot say which letters {member.name} needs yet, because {_hold_reason(member, report)}.")
            facts["held"].append(member.member)
            continue
        for line in member.lines:
            states = [(share, *_requirement(report, line, share.plan)) for share in line.shares if share.plan in selected]
            if any(l.member == member.member and line.code in l.codes for l in needed):
                continue  # a letter is needed, and the sentence above already says so
            if states and all(required is False for _, required, _ in states):
                out.append(f"{member.name}'s {_what([line])} needs no pre-authorization.")
                facts["no_letter_needed"].append({"member": member.member, "code": line.code})
            for share, required, status in states:
                if required is None:
                    out.append(f"I could not tell whether {share.label} requires pre-authorization for {member.name}'s {_what([line])}.")
                elif required and status == "approved":
                    out.append(f"Pre-authorization for {member.name}'s {_what([line])} is already approved at {share.label}, so no letter is needed there.")
    if not needed and not any(m.totals is None for m in report.members) and not facts["no_letter_needed"] \
            and not any("could not tell" in s or "already approved" in s for s in out):
        out.append("No pre-authorization letters are needed.")
    out.extend(notes)
    if needed and not declined:
        out.append(f"I prepared {number_in_words(len(needed))} draft {'letter' if len(needed) == 1 else 'letters'}. "
                   "Please read them before you send anything.")
    return out, facts


def build_response(report: Report, answers: list) -> str:
    request = report.transcript
    out = ["# Response to your message", "", f"**{report.headline}**", "", f"Result reference: `{report.fingerprint}`", ""]
    if report.status == CONDITIONAL:
        out += ["Everything below is a conditional estimate. Nothing has been sent to any insurer.", ""]
    elif report.status == HOLD:
        out += ["This claim is on hold. Figures appear only for people whose inputs are all resolved. "
                "Nothing has been sent to any insurer.", ""]
    out += [f"> {request.evidence[ask]}" for ask in request.asks if ask in request.evidence] or []
    out += [""] if request.evidence else []
    out += [f"_{issue}_" for issue in request.issues] + ([""] if request.issues else [])
    for ask in request.declined:
        out += [f"You said you do not need: {ask.replace('_', ' ')}. I left it out.", ""]
    for answer in answers:
        out += [f"## {answer.heading}", ""] + [f"- {line}" for line in answer.written] + [""]
    unusable = unusable_sentences(report)
    if unusable:
        out += ["## Documents I could not use", ""] + [f"- {line}" for line in unusable] + [""]
    dependencies = list(report.assumptions)
    if request.wants("preauth_letters"):
        selected = set(selected_plans(report)[0])
        for member in report.members:
            pending = {}
            for line in member.lines:
                plans = tuple(sorted(share.plan for share in line.shares if share.plan in selected
                                     and _requirement(report, line, share.plan) == (True, "pending")))
                if plans:
                    pending.setdefault(plans, []).append(line)
            for plans, lines in pending.items():
                labels = " and ".join(report.plan_labels[plan] for plan in plans)
                dependencies.append(f"Pre-authorization for {member.name}'s {_what(lines)} is still pending with {labels}.")
    if dependencies:
        out += ["## What this depends on", ""] + [f"- {a}" for a in dependencies] + [""]
    return "\n".join(out).rstrip() + "\n"


# --------------------------------------------------------------------------
# 3. Cost-flow visual
# --------------------------------------------------------------------------

_PALETTE = ["#1a73e8", "#188038", "#e37400", "#9334e6", "#00838f"]
_STATUS_COLOUR = {CONDITIONAL: "#fff4cc", HOLD: "#fde0dc", FINAL: "#d9f2e0"}


def _flow_segments(member: MemberView, labels: dict) -> list:
    """(label, colour, paise) for the write-off, each plan and the patient. They sum to the billed total."""
    t = member.totals
    segments = [("Provider write-off", "#9aa0a6", t["write_off"])]
    plans = _plan_totals(member)  # in payment order: whoever pays first on the earliest line comes first
    for index, plan in enumerate(plans):
        segments.append((f"{labels.get(plan, 'Plan ' + plan)} pays", _PALETTE[index % len(_PALETTE)], plans[plan]))
    segments.append(("You pay", "#d93025", t["patient"]))
    return segments


def build_svg(report: Report) -> str:
    width, margin = 900, 30
    bar = width - 2 * margin
    parts, y = [], 100
    summary = [f"{report.headline}. Result reference {report.fingerprint}."]
    for member in report.members:
        if not member.totals:
            reasons = " ".join(member.holds) or "An input is unresolved."
            wrapped = textwrap.wrap(reasons, 105)[:3]
            parts.append(f'<rect x="{margin}" y="{y}" width="{bar}" height="{60 + 18 * len(wrapped)}" fill="#eceff1" stroke="#90a4ae"/>')
            parts.append(f'<text x="{margin + 12}" y="{y + 26}" font-size="16" font-weight="bold">{escape(member.name)}: on hold, no figures are shown</text>')
            for i, row in enumerate(wrapped):
                parts.append(f'<text x="{margin + 12}" y="{y + 50 + 18 * i}" font-size="12">{escape(row)}</text>')
            summary.append(f"{member.name} is on hold.")
            y += 90 + 18 * len(wrapped)
            continue
        total = member.totals["billed"]
        segments = _flow_segments(member, report.plan_labels)
        order = " ".join(dict.fromkeys(line.order_reason for line in member.lines))
        parts.append(f'<text x="{margin}" y="{y + 18}" font-size="18" font-weight="bold">{escape(member.name)}: billed {escape(inr(total))}</text>')
        parts.append(f'<text x="{margin}" y="{y + 38}" font-size="12">{escape(order)}</text>')
        top, bottom = y + 52, y + 122
        parts.append(f'<rect x="{margin}" y="{top}" width="{bar}" height="32" fill="#37474f"/>')
        parts.append(f'<text x="{margin + 10}" y="{top + 21}" font-size="14" fill="#ffffff">Billed {escape(inr(total))}</text>')
        running, edges = 0, []
        for label, colour, amount in segments:
            left = margin + round(bar * running / total)
            running += amount
            edges.append((label, colour, amount, left, margin + round(bar * running / total)))
        for label, colour, amount, left, right in edges:
            if amount == 0:
                continue
            parts.append(f'<polygon points="{left},{top + 32} {right},{top + 32} {right},{bottom} {left},{bottom}" fill="{colour}" fill-opacity="0.28"/>')
            parts.append(f'<rect x="{left}" y="{bottom}" width="{right - left}" height="32" fill="{colour}"/>')
            if right - left >= 95:
                parts.append(f'<text x="{left + 6}" y="{bottom + 21}" font-size="13" fill="#ffffff">{escape(inr(amount))}</text>')
        legend = bottom + 58
        for i, (label, colour, amount) in enumerate(segments):
            parts.append(f'<rect x="{margin}" y="{legend + 20 * i - 11}" width="12" height="12" fill="{colour}"/>')
            parts.append(f'<text x="{margin + 20}" y="{legend + 20 * i}" font-size="13">{escape(label)}: {escape(inr(amount))}</text>')
        summary.append(f"{member.name}: " + ", ".join(f"{label} {inr(amount)}" for label, _, amount in segments) + f", billed {inr(total)}.")
        y = legend + 20 * len(segments) + 24
    if report.household_patient is not None:
        parts.append(f'<text x="{margin}" y="{y + 10}" font-size="16" font-weight="bold">Out of pocket in total: {escape(inr(report.household_patient))}</text>')
        summary.append(f"Out of pocket in total: {inr(report.household_patient)}.")
        y += 40
    height = y + 50
    head = (f'<rect x="0" y="0" width="{width}" height="70" fill="{_STATUS_COLOUR[report.status]}"/>'
            f'<text x="{margin}" y="32" font-size="20" font-weight="bold">{escape(report.headline)}</text>'
            f'<text x="{margin}" y="56" font-size="12">Where each rupee of the bill goes. Nothing has been submitted to any insurer.</text>')
    foot = (f'<text x="{margin}" y="{height - 16}" font-size="11" fill="#455a64">Result reference: {escape(report.fingerprint)}</text>')
    return (
        f'<?xml version="1.0" encoding="UTF-8"?>\n'
        f'<svg xmlns="http://www.w3.org/2000/svg" width="{width}" height="{height}" viewBox="0 0 {width} {height}" '
        f'font-family="Segoe UI, Arial, sans-serif" role="img">\n'
        f'<title>{escape(report.headline)}</title>\n<desc>{escape(" ".join(summary))}</desc>\n'
        f'<rect width="{width}" height="{height}" fill="#ffffff"/>\n{head}\n' + "\n".join(parts) + f"\n{foot}\n</svg>\n"
    )


# --------------------------------------------------------------------------
# 4. Audio briefing
# --------------------------------------------------------------------------

_DATE_PHRASE = (r"\b\d{1,2} (?:January|February|March|April|May|June|July|August|September|October|November|December) \d{4}\b")


def speakable(text: str) -> str:
    """Make a sentence easy to hear: no brackets, no digit strings, no ISO dates."""
    text = re.sub(r" \((Plan [^)]+)\)", r", \1", text)
    text = re.sub(r"\s*\(([^)]*)\)", r", \1", text)
    text = re.sub(r"\b(\d{4})-(\d{2})-(\d{2})\b",
                  lambda m: _fmt_date(date(int(m.group(1)), int(m.group(2)), int(m.group(3)))), text)
    text = re.sub(r"\bCPT (\d{5})\b", lambda m: "C P T " + " ".join(m.group(1)), text)
    # Spoken dates stay as "15 December 2026", which speech engines read correctly. Short numbers become
    # words, and longer digit runs (codes, ids) are spoken one digit at a time.
    def words(piece):
        piece = re.sub(r"(?<![A-Za-z0-9])\d{1,3}(?![A-Za-z0-9])", lambda m: number_in_words(int(m.group(0))), piece)
        return re.sub(r"(?<![A-Za-z])\d{4,}", lambda m: " ".join(number_in_words(int(d)) for d in m.group(0)), piece)

    pieces = re.split(rf"({_DATE_PHRASE})", text)
    return "".join(piece if index % 2 else words(piece) for index, piece in enumerate(pieces))


def build_audio_script(report: Report, letters: list, answers: list | None = None, drafted: bool = True) -> str:
    """The spoken briefing: the status, then the answers in the order they were asked, then what is still open."""
    s = []
    request = report.transcript
    if report.status == CONDITIONAL:
        s.append("This is a conditional estimate. It is not final, and nothing has been sent to either insurer.")
    elif report.status == HOLD:
        s.append("This claim is on hold. I can only give figures where every input is resolved, and nothing has been sent to either insurer.")
    else:
        s.append("This estimate uses documented inputs. Please review it before relying on it. Nothing has been sent to either insurer.")
    s.extend(request.issues)
    for ask in request.declined:
        s.append(f"You said you do not need the {ask.replace('_', ' ').replace('preauth letters', 'pre-authorization letters')}, so I left that out.")
    for answer in answers or []:
        s.extend(answer.spoken)
    s.extend(spoken_unusable_sentences(report))
    s.extend(report.assumptions)
    kinds = [kind for kind, _ in report.open_items]
    pending = kinds.count("authorization")
    if pending:
        s.append(f"{number_in_words(pending).capitalize()} pre-authorization "
                 f"{'request is' if pending == 1 else 'requests are'} not yet confirmed by the insurers.")
    if "authorization_unknown" in kinds:
        s.append("For some procedures, I could not tell whether an insurer requires pre-authorization.")
    if "code" in kinds:
        s.append("The physical therapy procedure code is only a candidate and needs the clinic to confirm it.")
    if "simulated" in kinds:
        s.append("The insurer payments are calculated from the plan terms. They are not decisions from the insurers.")
    if "review" in kinds:
        s.append("Other details flagged during review, such as billed units that the documents do not state, also need confirming. "
                 "They are listed in the written breakdown.")
    if letters and "preauth_letters" not in request.asks and drafted:
        names = " and ".join(sorted({report.plan_labels[l.plan] for l in letters}))
        s.append(f"I also prepared {number_in_words(len(letters))} draft pre-authorization {'letter' if len(letters) == 1 else 'letters'}, for {names}.")
    s.append("Please read the written breakdown before you rely on any figure." if not letters or not drafted
             else "Please read the written breakdown and the draft letters before you send anything.")
    return "\n".join(speakable(sentence) for sentence in s) + "\n"


def build_ssml(script: str, fingerprint: str) -> str:
    sentences = "\n".join(f"  <s>{escape(line)}</s>\n  <break time=\"500ms\"/>" for line in script.splitlines() if line.strip())
    return f'<?xml version="1.0" encoding="UTF-8"?>\n<speak version="1.0" xml:lang="en-IN" xmlns="http://www.w3.org/2001/10/synthesis">\n  <!-- Result reference: {fingerprint} -->\n{sentences}\n</speak>\n'


def synthesize_wav(script: str, path: Path, runner=subprocess.run) -> Path:
    """Speak the script into a WAV file with the Windows speech engine. Raises AudioUnavailable otherwise."""
    if sys.platform != "win32":
        raise AudioUnavailable("WAV synthesis uses the Windows speech engine, which is not available on this system.")
    with tempfile.TemporaryDirectory() as folder:
        source = Path(folder) / "script.txt"
        source.write_text(script, encoding="utf-8")
        command = ("Add-Type -AssemblyName System.Speech; $text = Get-Content -Raw -Encoding UTF8 -LiteralPath $env:DUCO_TTS_IN; "
                   "$speaker = New-Object System.Speech.Synthesis.SpeechSynthesizer; "
                   "$speaker.SetOutputToWaveFile($env:DUCO_TTS_OUT); $speaker.Speak($text); $speaker.Dispose()")
        env = dict(os.environ, DUCO_TTS_IN=str(source), DUCO_TTS_OUT=str(path))
        try:
            runner(["powershell", "-NoProfile", "-NonInteractive", "-Command", command], env=env, check=True,
                   capture_output=True, timeout=180)
        except (OSError, subprocess.SubprocessError) as error:
            raise AudioUnavailable(f"The speech engine failed ({type(error).__name__}).") from error
    if not path.is_file() or path.stat().st_size < 1000:
        raise AudioUnavailable("The speech engine produced no audio.")
    return path


def wav_seconds(path: Path) -> float:
    with wave.open(str(path), "rb") as handle:
        return handle.getnframes() / float(handle.getframerate())


# --------------------------------------------------------------------------
# Verification
# --------------------------------------------------------------------------

_UNSUPPORTED_CLAIMS = re.compile(
    r"\bapproved\b|\bguarantee[ds]?\b|\bfinal(?!i[sz])\b|\bconfirmed coverage\b|\bwill be paid\b|\bwill pay\b", re.I)
# Phrases that deny finality are fine; anything else that says "final" is a claim.
_ALLOWED_PHRASES = (
    r"\b(?:not|never)\s+final\b",
    r"\bbefore\s+(?:this|it|that|anything|everything)\s+(?:is|are|becomes)\s+final\b",
    r"\buntil\s+(?:it\s+is\s+)?final\b",
    r"\bnothing\s+(?:here\s+)?is\s+final\b",
)


def _claims(text: str, report: Report) -> list:
    """Wording that would claim an approval or a final amount the data does not support."""
    cleaned = text
    for phrase in _ALLOWED_PHRASES:
        cleaned = re.sub(phrase, " ", cleaned, flags=re.I)
    found = [m.group(0) for m in _UNSUPPORTED_CLAIMS.finditer(cleaned)]
    if report.status == FINAL:  # a documented result may say "final" only in the headline wording
        found = [f for f in found if f.lower() != "final"]
    if any(status == "approved" for _, status in report.authorizations.values()):
        found = [f for f in found if f.lower() != "approved"]
    return found


def _labelled_figures(report: Report, outputs: dict) -> list:
    """(output name, exact text) pairs that must appear: each figure next to the label it belongs to.

    Checking only that an amount exists somewhere in the result cannot catch two valid amounts swapped,
    so each figure is checked together with its label.
    """
    required = []
    for member in report.members:
        if not member.totals:
            continue
        t = member.totals
        required.append(("svg", escape(f"{member.name}: billed {inr(t['billed'])}")))
        for label, _, amount in _flow_segments(member, report.plan_labels):
            required.append(("svg", escape(f"{label}: {inr(amount)}")))
            if label == "You pay":
                required.append(("breakdown", f"**you pay {inr(amount)}**"))
        for line in member.lines:
            cells = [inr(line.billed), inr(line.write_off)] + [inr(s.payment) for s in line.shares] + [inr(line.patient)]
            required.append(("breakdown", "| " + " | ".join(cells) + " |"))
    if report.household_patient is not None:
        required.append(("svg", escape(f"Out of pocket in total: {inr(report.household_patient)}")))
        required.append(("breakdown", f"**{inr(report.household_patient)}** across everyone above"))
    # Each question that was asked must be answered, in the response and in the audio, as the report states it.
    request = report.transcript
    for member in report.members:
        if request.wants("out_of_pocket"):
            for sentence in owe_sentences(report, member, inr):
                required.append(("response", sentence))
            for sentence in owe_sentences(report, member, rupees_in_words):
                required.append(("audio", speakable(sentence)))
        if request.wants("payment_order"):
            for sentence in order_sentences(report, member):
                required.append(("response", sentence))
                required.append(("audio", speakable(sentence)))
    if request.wants("out_of_pocket"):
        required.append(("response", household_sentence(report, inr)))
        required.append(("audio", speakable(household_sentence(report, rupees_in_words))))
    # A document that could not be used must be named in the response and in the audio, never dropped quietly.
    for sentence in unusable_sentences(report):
        required.append(("response", sentence))
    for sentence in spoken_unusable_sentences(report):
        required.append(("audio", speakable(sentence)))
    for letter in outputs["letters"]:
        member = next(m for m in report.members if m.member == letter.member)
        expected_payments = []
        for line in member.lines:
            if line.code not in letter.codes:
                continue
            for share in line.shares:
                if share.plan == letter.plan:
                    required.append((f"letter {letter.filename}", f"Provider's estimated charge: {inr(line.billed)}"))
                    expected_payments.append(share.payment)
                    if share.allowed is not None:
                        required.append((f"letter {letter.filename}", f"Allowed amount under your plan: {inr(share.allowed)}"))
        # The payment lines of a letter must be this plan's payments, in order, and nobody else's.
        required.append((f"letter {letter.filename}", ("PAYMENTS", expected_payments)))
    return required


def verify_outputs(report: Report, outputs: dict) -> list:
    """Check every output against the report. An empty list means every check passed."""
    problems = []
    allowed = report.amounts()
    corpus = {"breakdown": outputs["breakdown"], "svg": outputs["svg"], "audio": outputs["audio"],
              "response": outputs["response"], **{f"letter {l.filename}": l.text for l in outputs["letters"]}}
    for name, text in _labelled_figures(report, outputs):
        if isinstance(text, tuple):
            found = [money_tokens(line)[0] for line in corpus[name].splitlines()
                     if line.lstrip().startswith("Estimated payment by your plan") and money_tokens(line)]
            if found != text[1]:
                problems.append(f"{name}: its payment lines {found} are not this plan's validated payments {text[1]}.")
        elif text not in corpus[name]:
            problems.append(f"{name}: missing '{text}' as the validated result states it.")
    texts = {"breakdown": outputs["breakdown"], "svg": outputs["svg"], "response": outputs["response"],
             **{f"letter {l.filename}": l.text for l in outputs["letters"]}}
    wording = {"breakdown": outputs["breakdown"], "svg": outputs["svg"], "audio": outputs["audio"],
               "response": outputs["response"], **{f"letter {l.filename}": l.text for l in outputs["letters"]}}
    for name, text in texts.items():
        stray = [m for m in money_tokens(text) if m not in allowed]
        if stray:
            problems.append(f"{name}: amounts not in the validated result: {stray[:3]}")
        if report.fingerprint not in text:
            problems.append(f"{name}: does not carry the result reference.")
    if report.fingerprint not in outputs["transcript"]:
        problems.append("transcript: does not carry the result reference.")
    stray = [m for m in spoken_amounts(outputs["audio"]) if m not in allowed]
    if stray:
        problems.append(f"audio: spoken amounts not in the validated result: {stray[:3]}")
    needed = {CONDITIONAL: "conditional estimate", HOLD: "on hold"}.get(report.status)
    letter_conditional = {f"letter {l.filename}": "conditional estimate" in l.text.lower() for l in outputs["letters"]}
    for name, text in wording.items():
        if needed and name not in letter_conditional and needed not in text.lower():
            problems.append(f"{name}: does not say '{needed}'.")
        for claim in _claims(text, report):
            problems.append(f"{name}: makes an unsupported claim ('{claim}').")
    for letter in outputs["letters"]:
        has_conditions = "Items still to be confirmed" in letter.text and "- " in letter.text.split("Items still to be confirmed")[1]
        if has_conditions and not letter_conditional[f"letter {letter.filename}"]:
            problems.append(f"letter {letter.filename}: lists open items but does not say 'conditional estimate'.")
    audio = outputs["audio"]
    if re.search(r"[()]|\d{4}-\d{2}-\d{2}", audio) or re.search(r"(?<![A-Za-z0-9])\d+(?![A-Za-z0-9])", re.sub(_DATE_PHRASE, "", audio)):
        problems.append("audio: contains brackets, ISO dates or loose digits that a speech engine may misread.")
    for member in report.members:
        if not member.totals:
            for name in ("breakdown", "svg", "audio"):
                if member.name not in wording[name]:
                    problems.append(f"{name}: does not mention {member.name}, who is on hold.")
            continue
        patient = member.totals["patient"]
        for name in ("breakdown", "svg") + (("response",) if report.transcript.wants("out_of_pocket") else ()):
            if patient not in money_tokens(texts[name]):
                problems.append(f"{name}: missing {member.name}'s out-of-pocket amount.")
        if report.transcript.wants("out_of_pocket") and patient not in spoken_amounts(outputs["audio"]):
            problems.append(f"audio: missing {member.name}'s out-of-pocket amount.")
        if sum(a for _, _, a in _flow_segments(member, report.plan_labels)) != member.totals["billed"]:
            problems.append(f"{member.name}: the flow segments do not add up to the billed amount.")
    for letter in outputs["letters"]:
        if "DRAFT" not in letter.text:
            problems.append(f"letter {letter.filename}: is not marked as a draft.")
        for code in letter.codes:
            if f"CPT {code}" not in letter.text:
                problems.append(f"letter {letter.filename}: missing CPT {code}.")
    try:
        ET.fromstring(outputs["svg"].encode("utf-8"))
    except ET.ParseError as error:
        problems.append(f"svg: is not valid XML ({error}).")
    try:
        ET.fromstring(outputs["ssml"].encode("utf-8"))
    except ET.ParseError as error:
        problems.append(f"ssml: is not valid XML ({error}).")
    return problems


# --------------------------------------------------------------------------
# Writing
# --------------------------------------------------------------------------

def build_outputs(result) -> tuple:
    report = build_report(result)
    plans, notes = selected_plans(report)
    needed = build_letters(report, plans)
    declined = "preauth_letters" in report.transcript.declined
    letters = [] if declined else needed  # a letter is never drafted when the user said they do not want one
    if declined:
        report = replace(report, letters_not_drafted=report.letters_not_drafted
                         + ("You said you do not need the pre-authorization letters, so none were drafted.",))
    answers = build_answers(report, needed, notes)
    script = build_audio_script(report, letters, answers, drafted=not declined)
    outputs = {
        "breakdown": build_breakdown(report), "letters": letters, "svg": build_svg(report), "audio": script,
        "transcript": script + f"\n[Result reference: {report.fingerprint}]\n", "ssml": build_ssml(script, report.fingerprint),
        "response": build_response(report, answers), "answers": answers, "letters_needed": needed,
    }
    problems = verify_outputs(report, outputs)
    if problems:
        raise OutputsBlocked("The outputs failed verification and were not written: " + "; ".join(problems[:5]))
    return report, outputs


def _remove_previous(directory: Path):
    """Delete only what an earlier run recorded in its manifest, so a stale letter never sits beside new figures."""
    manifest = directory / "manifest.json"
    if not manifest.is_file():
        return
    try:
        recorded = json.loads(manifest.read_text(encoding="utf-8"))["files"]
    except (OSError, ValueError, KeyError, TypeError):
        recorded = {}
    root = directory.resolve()
    for name in list(recorded) + ["manifest.json"]:
        target = (directory / name).resolve()
        if root in target.parents and target.is_file():
            target.unlink()


def write_outputs(result, directory: Path, audio: bool = False, synthesizer=None) -> dict:
    synthesizer = synthesizer or synthesize_wav  # looked up at call time so it can be replaced
    report, outputs = build_outputs(result)
    directory = Path(directory)
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "letters").mkdir(exist_ok=True)
    _remove_previous(directory)
    files = {
        "response.md": outputs["response"], "payment_breakdown.md": outputs["breakdown"], "cost_flow.svg": outputs["svg"],
        "briefing_transcript.txt": outputs["transcript"], "briefing.ssml": outputs["ssml"],
        **{f"letters/{l.filename}": l.text for l in outputs["letters"]},
    }
    written = {}
    for name, text in files.items():
        path = directory / name
        path.write_text(text, encoding="utf-8", newline="\n")
        written[name] = {"sha256": hashlib.sha256(path.read_bytes()).hexdigest(), "bytes": path.stat().st_size}
    audio_note = None
    if audio:
        try:
            wav = synthesizer(outputs["audio"], directory / "briefing.wav")
            written["briefing.wav"] = {"sha256": hashlib.sha256(Path(wav).read_bytes()).hexdigest(), "bytes": Path(wav).stat().st_size}
        except AudioUnavailable as error:
            audio_note = str(error)
    manifest = {
        "fingerprint": report.fingerprint, "status": report.status, "headline": report.headline,
        "asks": list(report.transcript.asks), "declined": list(report.transcript.declined),
        "letters": [{"plan": l.plan, "member": l.member, "file": f"letters/{l.filename}", "codes": list(l.codes)} for l in outputs["letters"]],
        "letters_not_drafted": list(report.letters_not_drafted), "audio_error": audio_note, "files": written,
    }
    (directory / "manifest.json").write_text(json.dumps(manifest, indent=2, sort_keys=True), encoding="utf-8", newline="\n")
    return manifest


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    add_arguments(parser)
    parser.add_argument("--out", type=Path, default=Path("outputs"), help="folder for the outputs (default: outputs)")
    parser.add_argument("--audio", action="store_true", help="also synthesize briefing.wav with the Windows speech engine")
    args = parser.parse_args()
    result = run_from_arguments(parser, args)
    try:
        manifest = write_outputs(result, args.out, audio=args.audio)
    except OutputsBlocked as error:
        parser.exit(1, f"error: {error}\n")
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(errors="backslashreplace")
    print(f"{manifest['headline']}\nResult reference: {manifest['fingerprint']}\nWrote to {args.out}:")
    for name in sorted(manifest["files"]):
        print(f"  {name}")
    if manifest["letters_not_drafted"]:
        print("Letters not drafted:\n" + "\n".join(f"  {n}" for n in manifest["letters_not_drafted"]))
    if manifest["audio_error"]:
        parser.exit(1, f"error: briefing.wav was not created: {manifest['audio_error']}\n")


if __name__ == "__main__":
    main()
