"""Run the whole claim: intake evidence, insurer lookups, COB engine, independent validation.

The result is one object. Letters, the cost-flow visual and the audio briefing must all be built
from it, so they cannot disagree. It holds figures only when they have been validated. When any
check fails, every line is withheld and the reasons are reported.
"""

import argparse
import hashlib
import json
import sys
from dataclasses import dataclass, field, fields, is_dataclass, replace
from datetime import date
from fractions import Fraction
from pathlib import Path

from . import intake
from .cob import HOLD, Evaluation, LineResult, evaluate
from .handoff import AssumedDate, HandoffOptions, build_claim
from .insurers import InsurerError, MockInsurerAPI
from .mock_data import console_symbol, render
from .transcript import TranscriptRequest, parse_transcript
from .validate import validate


@dataclass(frozen=True)
class PipelineResult:
    status: str  # hold, conditional_estimate or final_ready
    evaluation: Evaluation
    request: object
    held_inputs: tuple
    assumptions: tuple
    lookup_failures: tuple
    validation_problems: tuple
    intake_status: str
    intake_issues: dict = field(default_factory=dict)
    members: dict = field(default_factory=dict)  # document role -> member id
    names: dict = field(default_factory=dict)  # member id -> full name, for the outputs
    insurers: dict = field(default_factory=dict)  # plan id -> insurer name, for the outputs
    details: dict = field(default_factory=dict)  # line id -> description and quoted clinical support
    assumed_dates: tuple = ()  # AssumedDate values used, so outputs can state them in plain words
    transcript: TranscriptRequest | None = None  # what the user asked, so the outputs answer it

    @property
    def validated(self) -> bool:
        """True when the independent recomputation agreed with the engine on every line."""
        return not self.validation_problems

    def to_dict(self) -> dict:
        return _plain({
            "status": self.status, "validated": self.validated, "intake_status": self.intake_status,
            "held_inputs": self.held_inputs, "assumptions": self.assumptions,
            "lookup_failures": self.lookup_failures, "validation_problems": self.validation_problems,
            "intake_issues": self.intake_issues, "members": self.members, "names": self.names,
            "insurers": self.insurers, "details": self.details, "assumed_dates": self.assumed_dates,
            "transcript": self.transcript, "evaluation": self.evaluation,
        })

    @property
    def digest(self) -> str:
        """A fingerprint of the result. Every output quotes it so mismatched outputs are detectable."""
        return hashlib.sha256(json.dumps(self.to_dict(), sort_keys=True).encode("utf-8")).hexdigest()


def _plain(value):
    if is_dataclass(value) and not isinstance(value, type):
        return {f.name: _plain(getattr(value, f.name)) for f in fields(value)}
    if isinstance(value, dict):
        return {("/".join(str(p) for p in k) if isinstance(k, tuple) else str(k)): _plain(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_plain(v) for v in value]
    if isinstance(value, date):
        return value.isoformat()
    if isinstance(value, Fraction):
        return str(value)
    return value


def _withhold(evaluation, reasons):
    """Replace every line with a hold so no unvalidated figure can leave the pipeline."""
    lines = tuple(
        LineResult(line_id=r.line_id, member=r.member, code=r.code, service_date=r.service_date, status=HOLD,
                   billed=r.billed, holds=("Withheld: the independent validation failed.",) + tuple(reasons[:3]))
        for r in evaluation.lines
    )
    return Evaluation(status=HOLD, lines=lines, holds=("Validation failed; no figures are released.",))


def lookup_stage(intake_result: dict, api, options: HandoffOptions | None = None):
    """Stage 2: match patients and ask the insurers. Reads only, so repeating it is always safe."""
    return build_claim(intake_result, api, options)


def read_transcript(intake_result: dict) -> TranscriptRequest:
    """What the user asked, from the transcript document. An unreadable transcript is a defaulted request."""
    document = (intake_result.get("documents") or {}).get("transcript") or {}
    request = parse_transcript(document.get("text"))
    if not document.get("text"):
        request = replace(request, issues=request.issues + ("The user's message could not be read.",))
    return request


def run_pipeline(intake_result: dict, api, options: HandoffOptions | None = None) -> PipelineResult:
    return validation_stage(lookup_stage(intake_result, api, options), intake_result, api)


def validation_stage(handoff, intake_result: dict, api) -> PipelineResult:
    """Stage 3: run the COB engine, then check every figure with an independent calculation."""
    evaluation = evaluate(handoff.request)
    problems = tuple(validate(handoff.request, evaluation))
    if problems:
        evaluation = _withhold(evaluation, problems)
    status = HOLD if (problems or handoff.held_inputs or evaluation.status == HOLD) else evaluation.status
    issues = {role: list(doc.get("issues", [])) for role, doc in (intake_result.get("documents") or {}).items()}
    names = {}
    known = {line.member for line in handoff.request.lines} | {h.member for h in handoff.held_inputs if h.member} \
        | set(handoff.members.values())
    for member in sorted(known):  # everyone the claim touches, including people whose input is on hold
        try:
            names[member] = api.member_name(member)
        except InsurerError:
            names[member] = None
    insurers = {}
    for plan in sorted({e.plan for e in handoff.request.enrollments}):
        try:
            insurers[plan] = api.plan_insurer(plan)
        except InsurerError:
            insurers[plan] = None
    return PipelineResult(
        status=status, evaluation=evaluation, request=handoff.request, held_inputs=handoff.held_inputs,
        assumptions=handoff.assumptions, lookup_failures=handoff.lookup_failures, validation_problems=problems,
        intake_status=intake_result.get("status", "needs_review"), intake_issues=issues, members=handoff.members,
        names=names, insurers=insurers, details=handoff.details or {}, assumed_dates=handoff.assumed_dates,
        transcript=read_transcript(intake_result),
    )


def render_result(result: PipelineResult, symbol: str = "₹") -> str:
    out = [f"Result: {result.status} (figures validated: {'yes' if result.validated else 'NO'})"]
    if result.assumptions:
        out += ["", "Assumptions:"] + [f"  - {a}" for a in result.assumptions]
    if result.held_inputs:
        out += ["", "Inputs on hold:"]
        for held in result.held_inputs:
            out += [f"  - {held.source} / {held.subject}: {reason}" for reason in held.reasons]
    if result.lookup_failures:
        out += ["", "Insurer lookup failures:"] + [f"  - {f}" for f in result.lookup_failures]
    if result.validation_problems:
        out += ["", "Validation problems:"] + [f"  - {p}" for p in result.validation_problems]
    out += ["", render(result.evaluation, symbol), "", f"Result fingerprint: {result.digest[:16]}"]
    return "\n".join(out)


def _parse_day(text, option):
    try:
        return date.fromisoformat(text)
    except (TypeError, ValueError):
        raise ValueError(f"{option} needs a real date written YYYY-MM-DD (for example 2026-12-15), not {text!r}") from None


def _parse_window(text):
    start, separator, end = text.partition(":")
    if not separator:
        raise ValueError(f"--assume-window needs two dates written START:END (for example 2026-12-01:2026-12-31), not {text!r}")
    return _parse_day(start, "--assume-window"), _parse_day(end, "--assume-window")


def add_arguments(parser):
    """The arguments shared by every command that runs the claim."""
    parser.add_argument("directory", type=Path, help="folder with the four input documents")
    parser.add_argument("--simulate", action="store_true", help="read the explicit mock transcriptions")
    parser.add_argument("--insurer-data", type=Path, default=Path("fixtures/insurer_data.json"))
    parser.add_argument("--assume-surgery-date", metavar="YYYY-MM-DD")
    parser.add_argument("--assume-window", metavar="START:END", help="plausible surgery dates, YYYY-MM-DD:YYYY-MM-DD")
    parser.add_argument("--assume-reason", default="supplied by the user, not confirmed by any document")


def run_from_arguments(parser, args):
    """Run the claim from parsed arguments. Bad input exits with a message, never a traceback."""
    if bool(args.assume_surgery_date) != bool(args.assume_window):
        parser.error("--assume-surgery-date and --assume-window must be given together")
    options = HandoffOptions()
    try:
        if args.assume_surgery_date:
            start, end = _parse_window(args.assume_window)
            day = _parse_day(args.assume_surgery_date, "--assume-surgery-date")
            if not start <= day <= end:
                raise ValueError(f"--assume-surgery-date {day.isoformat()} must fall inside --assume-window "
                                 f"{start.isoformat()}:{end.isoformat()}")
            options = HandoffOptions(surgery_date=AssumedDate(day, start, end, args.assume_reason))
        api = MockInsurerAPI.from_file(args.insurer_data)
    except (OSError, ValueError) as error:
        parser.exit(1, f"error: {error}\n")
    return run_pipeline(intake.run(args.directory, args.simulate), api, options)


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    add_arguments(parser)
    parser.add_argument("--json", action="store_true", help="print the result as JSON")
    args = parser.parse_args()
    result = run_from_arguments(parser, args)
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(errors="backslashreplace")
    print(json.dumps(result.to_dict(), indent=2) if args.json else render_result(result, console_symbol(sys.stdout)))


if __name__ == "__main__":
    main()
