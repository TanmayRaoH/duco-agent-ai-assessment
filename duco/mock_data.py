"""Load mock insurer and claim data from JSON and print a COB summary.

The loader is strict. Anything that would change a payment if misread (amounts, booleans,
dates) is rejected with a ValueError that names the offending section and row.
"""

import argparse
import json
import re
import sys
from datetime import date
from decimal import Decimal
from fractions import Fraction
from pathlib import Path

from .cob import (
    Adjudication, Authorization, ClaimLine, ClaimRequest, Enrollment, LineCoverage,
    PlanTerms, evaluate, inr,
)

_INTEGER = r"(?:[0-9]+|[0-9]{1,3}(?:,[0-9]{3})+|[0-9]{1,2}(?:,[0-9]{2})*,[0-9]{3})"
_AMOUNT = re.compile(rf"[+-]?{_INTEGER}(?:\.[0-9]{{1,2}})?")
_ISO_DATE = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}")


def paise(value) -> int:
    """Convert a rupee amount to exact integer paise.

    Accepts integers, floats that are exact to two decimals, and strings such as '3,50,000.50'
    with plain, Indian (lakh) or western digit grouping. Rejects booleans, exponent notation,
    underscores, misplaced separators and more than two decimals.
    """
    if isinstance(value, bool):
        raise ValueError(f"Invalid amount: {value!r}")
    if isinstance(value, int):
        return value * 100
    if isinstance(value, float):
        value = repr(value)
    if not isinstance(value, str):
        raise ValueError(f"Invalid amount: {value!r}")
    text = value.strip()
    if not _AMOUNT.fullmatch(text):
        raise ValueError(f"Invalid amount: {value!r}")
    return int(Decimal(text.replace(",", "")) * 100)


def _optional_paise(value):
    return None if value is None else paise(value)


def _date(value):
    if not isinstance(value, str) or not _ISO_DATE.fullmatch(value):
        raise ValueError(f"Invalid date {value!r}; use YYYY-MM-DD")
    return date.fromisoformat(value)


def _optional_date(value):
    return None if value is None else _date(value)


def _flag(value, name, allow_none=True):
    """Accept only a real JSON true/false (or null). Strings such as "false" are rejected."""
    if isinstance(value, bool) or (allow_none and value is None):
        return value
    raise ValueError(f"{name} must be true{', false or null' if allow_none else ' or false'}, not {value!r}")


def _text(value, name, allow_none=False):
    if isinstance(value, str) and value or (allow_none and value is None):
        return value
    raise ValueError(f"{name} must be a non-empty string, not {value!r}")


def _rows(data, section):
    rows = data.get(section) if isinstance(data, dict) else None
    if not isinstance(rows, list):
        raise ValueError(f"Scenario section '{section}' is missing or is not a list")
    return rows


def _build(section, rows, make):
    built = []
    for index, row in enumerate(rows):
        try:
            built.append(make(row))
        except KeyError as error:
            raise ValueError(f"{section}[{index}] is missing required field {error.args[0]!r}") from error
        except (TypeError, AttributeError) as error:
            raise ValueError(f"{section}[{index}] is malformed: {error}") from error
        except ValueError as error:
            raise ValueError(f"{section}[{index}]: {error}") from error
    return tuple(built)


def _line(row):
    adjudication = row.get("primary_adjudication")
    service_id = _text(row.get("service_id"), "service_id", allow_none=True)
    service_source = _text(row.get("service_id_source"), "service_id_source", allow_none=True)
    if (service_id is None) != (service_source is None):
        raise ValueError(
            "service_id and service_id_source must be supplied together; an id is accepted only "
            "with the verified system that issued it"
        )
    return ClaimLine(
        line_id=_text(row["line_id"], "line_id"), member=_text(row["member"], "member"),
        code=_text(row["code"], "code"), service_date=_date(row["service_date"]),
        billed=paise(row["billed"]), write_off=_optional_paise(row.get("write_off")),
        write_off_basis=row.get("write_off_basis", "documented"),
        service_date_basis=row.get("service_date_basis", "documented"),
        code_confirmed=_flag(row.get("code_confirmed", True), "code_confirmed", allow_none=False),
        service_end=_optional_date(row.get("service_end")),
        primary_adjudication=None if adjudication is None else Adjudication(
            payment=paise(adjudication["payment"]),
            deductible_applied=paise(adjudication["deductible_applied"]),
        ),
        service_id=service_id, service_id_source=service_source,
    )


def _enrollment(row):
    return Enrollment(
        _text(row["member"], "member"), _text(row["plan"], "plan"), row["role"], _date(row["start"]),
        _optional_date(row.get("end")), row.get("status", "active"),
    )


def _terms(row):
    try:
        share = Fraction(str(row["share_percent"]).strip()) / 100
    except (ValueError, ZeroDivisionError) as error:
        raise ValueError(f"share_percent {row['share_percent']!r} is not a number") from error
    return PlanTerms(
        _text(row["member"], "member"), _text(row["plan"], "plan"), _date(row["period_start"]),
        _date(row["period_end"]), paise(row["deductible_remaining"]), share, paise(row["limit_remaining"]),
    )


def _coverage(row):
    return LineCoverage(
        _text(row["line_id"], "line_id"), _text(row["plan"], "plan"),
        _flag(row.get("covered"), "covered"), _optional_paise(row.get("allowed")),
    )


def _authorization(row):
    return Authorization(
        _text(row["plan"], "plan"), _text(row["code"], "code"),
        _flag(row.get("required"), "required"), row.get("status"),
    )


def request_from_dict(data: dict) -> ClaimRequest:
    return ClaimRequest(
        lines=_build("lines", _rows(data, "lines"), _line),
        enrollments=_build("enrollments", _rows(data, "enrollments"), _enrollment),
        terms=_build("terms", _rows(data, "terms"), _terms),
        coverage=_build("coverage", _rows(data, "coverage"), _coverage),
        authorizations=_build(
            "authorizations", _rows(data, "authorizations") if "authorizations" in data else [], _authorization,
        ),
    )


def load_request(path) -> ClaimRequest:
    return request_from_dict(json.loads(Path(path).read_text(encoding="utf-8-sig")))


def render(evaluation, symbol="₹") -> str:
    def money(value):
        return inr(value, symbol)

    out = [f"Overall status: {evaluation.status}"]
    out.extend(f"HOLD: {hold}" for hold in evaluation.holds)
    for r in evaluation.lines:
        out.append(f"\n{r.line_id} ({r.member}, {r.code}) [{r.status}]")
        for hold in r.holds:
            out.append(f"  HOLD: {hold}")
        if r.status == "hold":
            continue
        out.append(f"  billed {money(r.billed)}, write-off {money(r.write_off)}")
        for label, leg in (("primary", r.primary), ("secondary", r.secondary)):
            if leg is None:
                continue
            out.append(
                f"  {label} plan {leg.plan}: eligible {money(leg.eligible)}, deductible applied "
                f"{money(leg.deductible_applied)} (closing {money(leg.deductible_closing)}), pays "
                f"{money(leg.payment)} (closing limit {money(leg.limit_closing)})"
            )
        out.append(f"  patient owes {money(r.patient)}")
        out.extend(f"  condition: {c}" for c in r.conditions)
        out.extend(f"  note: {n}" for n in r.notes)
    for member, t in sorted(evaluation.totals.items()):
        out.append(
            f"\n{member} total: write-off {money(t['write_off'])}, primary {money(t['primary'])}, "
            f"secondary {money(t['secondary'])}, patient {money(t['patient'])}"
        )
    return "\n".join(out)


def console_symbol(stream) -> str:
    """The rupee sign when the output encoding can carry it, else the plain-text 'INR '."""
    try:
        "₹".encode(getattr(stream, "encoding", None) or "ascii")
    except (UnicodeEncodeError, LookupError):
        return "INR "
    return "₹"


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("path", type=Path, help="JSON file with mock insurer and claim data")
    args = parser.parse_args()
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(errors="backslashreplace")  # never crash on an unencodable name
    try:
        request = load_request(args.path)
    except (OSError, ValueError) as error:  # JSONDecodeError is a ValueError
        parser.exit(1, f"error: {error}\n")
    print(render(evaluate(request), console_symbol(sys.stdout)))


if __name__ == "__main__":
    main()
