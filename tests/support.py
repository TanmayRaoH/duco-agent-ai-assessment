"""Shared builders for the edge-case suites."""

import copy
import json
import os
import sys
from datetime import date
from fractions import Fraction
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from duco.cob import (  # noqa: E402
    Authorization, ClaimLine, ClaimRequest, Enrollment, LineCoverage, PlanTerms, evaluate,
)
from duco.mock_data import request_from_dict  # noqa: E402

R = 100  # paise per rupee
FIXTURES = Path(__file__).resolve().parent.parent / "fixtures"
BASE = json.loads((FIXTURES / "mock_insurers.json").read_text(encoding="utf-8"))


def data():
    return copy.deepcopy(BASE)


def row(d, section, **match):
    found = [r for r in d[section] if all(r.get(k) == v for k, v in match.items())]
    assert len(found) == 1, (section, match, found)
    return found[0]


def lines_of(request_or_data):
    request = request_or_data if isinstance(request_or_data, ClaimRequest) else request_from_dict(request_or_data)
    return {r.line_id: r for r in evaluate(request).lines}


def final_data():
    """Baseline with every input documented so the claim can be finalized."""
    d = data()
    for line in d["lines"]:
        line.update(write_off_basis="documented", service_date_basis="documented", code_confirmed=True)
    for a in d["authorizations"]:
        if a["required"]:
            a["status"] = "approved"
    adjudications = {"aarav-29888": ("248000", "20000"), "aarav-29881": ("72000", "0"), "priya-pt": ("22500", "5000")}
    for line in d["lines"]:
        payment, deductible = adjudications[line["line_id"]]
        line["primary_adjudication"] = {"payment": payment, "deductible_applied": deductible}
    return d


def follow_on_claim(d, line_id, billed, write_off, allowed, payment, deductible_applied="0", date_="2026-12-20"):
    """A small later Aarav claim modelled on the 29881 line."""
    template = row(d, "lines", line_id="aarav-29881")
    d["lines"] = [dict(template, line_id=line_id, billed=billed, write_off=write_off, service_date=date_,
                       primary_adjudication={"payment": payment, "deductible_applied": deductible_applied})]
    d["coverage"] = [dict(c, line_id=line_id, allowed=allowed) for c in d["coverage"] if c["line_id"] == "aarav-29881"]
    return d


# ---- single-line builder with plan P (employee, primary) and plan S (dependent, secondary) ----

PERIOD = (date(2026, 1, 1), date(2026, 12, 31))
SERVICE = date(2026, 6, 1)


def mini(billed=100_000, write_off=0, line=None, p=None, s=None, pc=None, sc=None,
         enrollments=None, auth=(), terms=None, coverage=None, lines=None):
    base = dict(member="M", period_start=PERIOD[0], period_end=PERIOD[1], deductible_remaining=0,
                share=Fraction(4, 5), limit_remaining=10 ** 12)
    line_kw = dict(line_id="L1", member="M", code="C1", service_date=SERVICE, billed=billed, write_off=write_off)
    line_kw.update(line or {})
    return ClaimRequest(
        lines=tuple(lines) if lines is not None else (ClaimLine(**line_kw),),
        enrollments=tuple(enrollments) if enrollments is not None else (
            Enrollment("M", "P", "employee", date(2026, 1, 1)),
            Enrollment("M", "S", "dependent", date(2026, 1, 1)),
        ),
        terms=tuple(terms) if terms is not None else (
            PlanTerms(**dict(base, plan="P", **(p or {}))),
            PlanTerms(**dict(base, plan="S", **(s or {}))),
        ),
        coverage=tuple(coverage) if coverage is not None else (
            LineCoverage("L1", "P", **dict(dict(covered=True, allowed=100_000), **(pc or {}))),
            LineCoverage("L1", "S", **dict(dict(covered=True, allowed=100_000), **(sc or {}))),
        ),
        authorizations=tuple(auth),
    )


def one(**kw):
    return evaluate(mini(**kw)).lines[0]
