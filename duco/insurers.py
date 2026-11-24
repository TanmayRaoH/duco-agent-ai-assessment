"""Mock insurer and provider APIs.

Everything the claim depends on (members, enrollments, balances, benefits, authorization rules,
the provider contract and code categories) comes from a data file, so changing a name, a plan id
or a number needs no code change. The lookups are read-only and safe to retry.

A lookup returns None when the data holds no answer ("unknown"). That is different from a
negative answer (for example `covered: false`) and from an outage, which raises InsurerError.
"""

import json
import threading
from collections import Counter
from dataclasses import dataclass
from pathlib import Path

from .cob import Enrollment, Leg, PlanTerms
from .mock_data import _build, _date, _enrollment, _flag, _optional_paise, _rows, _terms, _text, paise

HONORIFICS = {"mr", "mrs", "ms", "miss", "dr", "shri", "smt", "master"}


def normalise_name(name: str) -> str:
    """Case-fold a person's name, drop punctuation and honorifics, and collapse spaces.

    Matching is exact on this form. There is no fuzzy matching, so a near miss is never
    accepted as the same person.
    """
    words = "".join(c if c.isalnum() or c.isspace() else " " for c in name).casefold().split()
    return " ".join(w for w in words if w not in HONORIFICS)


class InsurerError(Exception):
    """An insurer request failed."""


class InsurerTimeout(InsurerError):
    """An insurer request timed out."""


@dataclass(frozen=True)
class Benefit:
    covered: bool | None
    allowed: int | None
    clinical_requirement: str | None = None


@dataclass(frozen=True)
class AuthorizationRule:
    required: bool | None
    status: str | None


class MockInsurerAPI:
    def __init__(self, data: dict):
        members = _build("members", _rows(data, "members"), lambda r: (_text(r["member"], "member"), _text(r["name"], "name")))
        self._names = dict(members)
        if len(self._names) != len(members):
            raise ValueError("members: duplicate member ids")
        self._enrollments = _build("enrollments", _rows(data, "enrollments"), _enrollment)
        self._terms = _build("terms", _rows(data, "terms"), _terms)
        self._benefits = self._keyed(
            "benefits", data, lambda r: ((_text(r["plan"], "plan"), _text(r["code"], "code")),
                                        Benefit(_flag(r.get("covered"), "covered"), _optional_paise(r.get("allowed")),
                                                _text(r.get("clinical_requirement"), "clinical_requirement", allow_none=True))))
        self._contract = self._keyed(
            "provider_contract", data, lambda r: (_text(r["code"], "code"), paise(r["allowed"])))
        self._authorizations = self._keyed(
            "authorizations", data, lambda r: ((_text(r["plan"], "plan"), _text(r["code"], "code")),
                                              AuthorizationRule(_flag(r.get("required"), "required"), r.get("status"))))
        self._categories = self._keyed(
            "code_categories", data, lambda r: (_text(r["code"], "code"), _text(r["category"], "category")))
        self._aggregate = self._keyed(
            "aggregate_codes", data, lambda r: (_text(r["category"], "category"), _text(r["code"], "code")))
        self._insurers = self._keyed(
            "plans", data, lambda r: (_text(r["plan"], "plan"), _text(r["insurer"], "insurer")))
        self._faults: list = []
        self.calls: list = []
        self._payment_lock = threading.Lock()
        self._payments: dict[tuple[str, str, str], tuple[str, Leg]] = {}

    @staticmethod
    def _keyed(section, data, make):
        pairs = _build(section, _rows(data, section) if section in data else [], make)
        duplicates = [key for key, count in Counter(key for key, _ in pairs).items() if count > 1]
        if duplicates:
            raise ValueError(f"{section}: duplicate entries for {duplicates[0]!r}")
        return dict(pairs)

    @classmethod
    def from_file(cls, path):
        return cls(json.loads(Path(path).read_text(encoding="utf-8-sig")))

    # ---- fault injection for tests ----

    def inject_fault(self, method, error, times=1, when=None):
        """Make the next `times` calls to `method` raise `error`. `when(args)` limits which calls."""
        self._faults.append({"method": method, "error": error, "times": times, "when": when})

    def _call(self, method, *args):
        self.calls.append((method, args))
        for fault in self._faults:
            if fault["method"] == method and fault["times"] > 0 and (fault["when"] is None or fault["when"](args)):
                fault["times"] -= 1
                raise fault["error"]

    # ---- member directory and enrollment ----

    def find_members(self, name):
        """Ids of every member whose normalised name equals the normalised `name`."""
        self._call("find_members", name)
        wanted = normalise_name(name)
        return sorted(member for member, full in self._names.items() if wanted and normalise_name(full) == wanted)

    def member_name(self, member):
        self._call("member_name", member)
        return self._names.get(member)

    def plan_insurer(self, plan):
        """The insurer's name for a plan id, or None when the data does not list it."""
        self._call("plan_insurer", plan)
        return self._insurers.get(plan)

    def enrollments(self, member) -> tuple[Enrollment, ...]:
        self._call("enrollments", member)
        return tuple(e for e in self._enrollments if e.member == member)

    def terms(self, member) -> tuple[PlanTerms, ...]:
        """Opening balances and terms for every plan and policy period of the member."""
        self._call("terms", member)
        return tuple(t for t in self._terms if t.member == member)

    # ---- benefits, contract and authorization ----

    def benefit(self, plan, code):
        self._call("benefit", plan, code)
        return self._benefits.get((plan, code))

    def provider_allowed(self, code):
        """The contracted allowed amount in paise, or None when the contract has no price for the code."""
        self._call("provider_allowed", code)
        return self._contract.get(code)

    def authorization(self, plan, code):
        self._call("authorization", plan, code)
        return self._authorizations.get((plan, code))

    def code_category(self, code):
        self._call("code_category", code)
        return self._categories.get(code)

    def aggregate_code(self, category):
        self._call("aggregate_code", category)
        return self._aggregate.get(category)

    def submit_payment(self, key: tuple[str, str, str], member: str, leg: Leg) -> bool:
        """Record a mock payment once per claim, line and plan, then acknowledge it."""
        if len(key) != 3 or any(not isinstance(part, str) or not part.strip() for part in key) or key[2] != leg.plan:
            raise InsurerError("Invalid payment idempotency key.")
        payload = (member, leg)
        with self._payment_lock:
            self._call("submit_payment", key, member, leg)
            if key in self._payments:
                if self._payments[key] != payload:
                    raise InsurerError("Payment idempotency key was reused with a different payload.")
                return True
            self._payments[key] = payload
            self._call("payment_recorded", key, member, leg)
            return True

    def recorded_payments(self) -> dict[tuple[str, str, str], tuple[str, Leg]]:
        """Return a snapshot of payments recorded by this mock instance."""
        with self._payment_lock:
            return dict(self._payments)
