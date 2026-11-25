"""Extract auditable evidence from the four DuCO assessment inputs.

Every value that could reach the COB engine keeps the source text it was read from, and
anything unclear is left unresolved with a review reason instead of being guessed:

* Charges: zero, malformed or ambiguous amounts are not returned as numbers.
* Units: billed units are reported as stated, ambiguous or not stated. They are never assumed.
* Dates: invoice and estimate dates are kept apart from service dates. Unrecognised or
  ambiguous dates (for example 04/11/2026) stay unresolved.
* MRI findings: each ACL or meniscus mention is classified as confirmed, negated, uncertain
  or merely mentioned, so "No evidence of ACL tear" never counts as a tear.
* Files: only PDF, PNG, JPG and text are read. Other types are rejected with a review reason.
* Handoff: every procedure code carries an explicit `code_confirmed` flag. Codes inferred from a
  description are always false. Intake never creates a `service_id`.
"""

import argparse
import glob
import hashlib
import json
import os
import re
import shutil
import subprocess
import tempfile
from datetime import date
from pathlib import Path


DOCUMENTS = {
    "priya_pt_invoice.png": "invoice",
    "aarav_mri_report.pdf": "mri",
    "surgeon_estimate.jpg": "estimate",
    "user_query.txt": "transcript",
}

IMAGE_SUFFIXES = {".png", ".jpg", ".jpeg"}
SUPPORTED_SUFFIXES = IMAGE_SUFFIXES | {".pdf", ".txt"}
WINDOWS_TESSERACT = Path(r"C:\Program Files\Tesseract-OCR\tesseract.exe")


def tesseract_command() -> str:
    """Where to find Tesseract: TESSERACT_CMD, then PATH, then the standard Windows install folder."""
    configured = os.environ.get("TESSERACT_CMD")
    if configured:
        return configured
    return shutil.which("tesseract") or (str(WINDOWS_TESSERACT) if WINDOWS_TESSERACT.is_file() else "tesseract")


class UnsupportedFileType(ValueError):
    """The file type cannot be read, so it needs a supported copy."""


# --------------------------------------------------------------------------
# Amounts
# --------------------------------------------------------------------------

# A rupee amount needs a currency marker. A trailing full stop or comma that ends a sentence is
# allowed, but a separator followed by a digit is not (it would be a malformed or extra-decimal number).
AMOUNT = re.compile(
    r"(?:₹|\bINR\b|\bRs\.?)\s*([0-9][0-9,]*(?:\.[0-9]{1,2})?)(?!\w)(?![.,][0-9])",
    re.I,
)
MONEY_GROUPING = re.compile(
    r"(?:[0-9]+|[0-9]{1,3}(?:,[0-9]{3})+|[0-9]{1,2}(?:,[0-9]{2})+,[0-9]{3})"
)


def amount_paise(raw):
    """Convert '3,50,000.5' to integer paise. Returns None for any malformed amount."""
    rupees, dot, fraction = raw.partition(".")
    if not MONEY_GROUPING.fullmatch(rupees):
        return None
    if dot and not (1 <= len(fraction) <= 2 and fraction.isascii() and fraction.isdigit()):
        return None
    return int(rupees.replace(",", "")) * 100 + int(fraction.ljust(2, "0") or 0)


def amounts_in(text):
    """All currency amounts in text as (source_text, paise or None)."""
    found = []
    for match in AMOUNT.finditer(text):
        raw = match.group(1).rstrip(",")
        found.append((match.group(0).strip(), amount_paise(raw)))
    return found


# --------------------------------------------------------------------------
# Billed units
# --------------------------------------------------------------------------

# At most three digits, and never a piece of a longer number, so a CPT code or an amount such as
# 3,50,000 is never read as a unit count.
_NUMBER = r"(?<![0-9,.])([0-9]{1,3}(?:\.[0-9]+)?)(?![0-9]|,[0-9])"
UNIT_PATTERNS = (
    re.compile(r"(?<![A-Za-z])[x×]\s*" + _NUMBER + r"\b", re.I),
    re.compile(r"\b" + _NUMBER + r"\s*(?:units?|qty)\b", re.I),
    re.compile(r"\b(?:units?|qty|quantity)\s*[:=]?\s*" + _NUMBER + r"\b", re.I),
)
PER_UNIT = re.compile(r"\bper\s+(?:unit|session|visit|hour)\b|/\s*(?:unit|session|visit)\b", re.I)


def units_evidence(text):
    """Billed units as stated in the text. A missing value is never defaulted to 1."""
    mentions, spans = [], []
    for pattern in UNIT_PATTERNS:
        for match in pattern.finditer(text):
            if any(match.start() < end and start < match.end() for start, end in spans):
                continue
            spans.append((match.start(), match.end()))
            mentions.append((match.start(), match.group(0).strip(), match.group(1)))
    mentions.sort()
    sources = [source for _, source, _ in mentions]  # the reviewer sees exactly what the document says
    if not mentions:
        return {"status": "not_stated", "value": None, "mentions": []}
    values = {float(number) for _, _, number in mentions}
    value = next(iter(values))
    if len(values) > 1 or not value.is_integer() or value < 1:
        return {"status": "ambiguous", "value": None, "mentions": sources}
    return {"status": "stated", "value": int(value), "mentions": sources}


# --------------------------------------------------------------------------
# Dates
# --------------------------------------------------------------------------

_MONTH = (
    r"(?:jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|june?|july?|aug(?:ust)?"
    r"|sep(?:t(?:ember)?)?|oct(?:ober)?|nov(?:ember)?|dec(?:ember)?)"
)
_ORDINAL = r"(?:st|nd|rd|th)?"
MONTH_NUMBER = {
    "jan": 1, "feb": 2, "mar": 3, "apr": 4, "may": 5, "jun": 6,
    "jul": 7, "aug": 8, "sep": 9, "oct": 10, "nov": 11, "dec": 12,
}
DATE_TOKEN = re.compile(
    r"(?<![\w/.\-])(?:"
    r"(?P<numeric>\d{1,4}(?:[/.\-]\d{1,4}){2,})"
    rf"|(?P<dmy>\d{{1,2}}{_ORDINAL}[ \t]*[\-,]?[ \t]*{_MONTH}\.?[ \t,\-]*\d{{4}})"
    rf"|(?P<mdy>{_MONTH}\.?[ \t]*\d{{1,2}}{_ORDINAL},?[ \t]*\d{{4}})"
    rf"|(?P<dm>\d{{1,2}}{_ORDINAL}[ \t]+{_MONTH}\.?)"
    rf"|(?P<md>{_MONTH}\.?[ \t]+\d{{1,2}}{_ORDINAL})"
    r")(?!\w)(?!\.\d)",
    re.I,
)
DATE_LABELS = (
    ("document", re.compile(
        r"\b(?:invoice|estimate|quote|quotation|bill(?:ing)?)\s*(?:date|dt)\b"
        r"|\bdate\s+of\s+(?:invoice|estimate|quote|billing)\b"
        r"|\b(?:issue|issued)\s+(?:date|on)\b|\bdate\s+issued\b|\b(?:invoiced|estimated)\s+on\b"
        r"|\binvoice\s+dated\b", re.I)),
    ("service", re.compile(
        r"\b(?:service|session|visit|treatment|appointment|surgery|procedure|operation|admission)\s+dates?\b"
        r"|\bdates?\s+of\s+(?:service|treatment|visit|surgery|procedure|operation|admission)s?\b"
        r"|\bdos\b|\b(?:scheduled|planned)\s+(?:for|on)\b", re.I)),
    ("due", re.compile(r"\bdue\s+(?:date|on|by)\b|\bpayment\s+due\b|\bdate\s+due\b|\bpay\s+by\b", re.I)),
)
_RANGE_JOIN = re.compile(r"\s*(?:to|through|thru|till|until|[-–—])\s*", re.I)
_SEPARATORS = re.compile(r"[\s,;/&:\-–—]*(?:(?:and|to|through|thru|till|until)[\s,;/&:\-–—]*)*", re.I)


def _calendar(year, month, day):
    if not 1900 <= year <= 2100:
        return None, "the year is outside 1900-2100"
    try:
        return date(year, month, day).isoformat(), None
    except ValueError:
        return None, "not a real calendar date"


def _parse_numeric(raw):
    parts = re.split(r"[/.\-]", raw)
    if len(parts) != 3:
        return None, "unrecognised date layout"
    first, second, third = parts
    if len(second) > 2:
        return None, "unrecognised date layout"
    if len(first) == 4:
        if len(third) > 2:
            return None, "unrecognised date layout"
        return _calendar(int(first), int(second), int(third))
    if len(third) != 4:
        return None, "the year does not have four digits"
    x, y, year = int(first), int(second), int(third)
    if x <= 12 and y <= 12 and x != y:
        return None, "ambiguous day/month order (could be day-first or month-first)"
    if x > 12 and y <= 12:
        return _calendar(year, y, x)
    if y > 12 and x <= 12:
        return _calendar(year, x, y)
    if x == y and x <= 12:
        return _calendar(year, x, x)
    return None, "not a real calendar date"


def parse_date_token(match):
    """Return (iso_date, None) or (None, reason) for a DATE_TOKEN match."""
    kind, raw = match.lastgroup, match.group()
    if kind == "numeric":
        return _parse_numeric(raw)
    if kind == "dmy":
        parts = re.match(r"(\d{1,2})\w*[ \t]*[\-,]?[ \t]*([A-Za-z]+)\.?[ \t,\-]*(\d{4})", raw)
        return _calendar(int(parts.group(3)), MONTH_NUMBER[parts.group(2)[:3].lower()], int(parts.group(1)))
    if kind == "mdy":
        parts = re.match(r"([A-Za-z]+)\.?[ \t]*(\d{1,2})\w*,?[ \t]*(\d{4})", raw)
        return _calendar(int(parts.group(3)), MONTH_NUMBER[parts.group(1)[:3].lower()], int(parts.group(2)))
    return None, "no year is given"


def extract_dates(content):
    """Find every date in the text, tag it with the label that governs it and keep its source line.

    Returns (entries, ranges). An entry is {raw, iso, reason, role, source}; `iso` is None when the
    date could not be resolved and `role` is None when no label governs it. A date range such as
    '2026-11-04 to 2026-11-18' is returned once in `ranges` and never as two separate dates.
    """
    entries, ranges = [], []
    pending = None  # role of a label that ended the previous line, e.g. "Service dates:"
    for line in content.splitlines():
        source = line.strip()
        labels = sorted((m.start(), m.end(), role) for role, rx in DATE_LABELS for m in rx.finditer(line))
        tokens = list(DATE_TOKEN.finditer(line))
        dates_only = bool(tokens) and bool(_SEPARATORS.fullmatch(DATE_TOKEN.sub(" ", line)))
        roles = []
        for token in tokens:
            governing = [role for _, end, role in labels if end <= token.start()]
            roles.append(governing[-1] if governing else (pending if dates_only else None))
        index = 0
        while index < len(tokens):
            token, role = tokens[index], roles[index]
            if index + 1 < len(tokens) and roles[index + 1] == role \
                    and _RANGE_JOIN.fullmatch(line[token.end():tokens[index + 1].start()]):
                nxt = tokens[index + 1]
                first, second = parse_date_token(token), parse_date_token(nxt)
                raw = line[token.start():nxt.end()]
                if first[0] and second[0] and first[0] <= second[0]:
                    ranges.append({"raw": raw, "start": first[0], "end": second[0], "role": role, "source": source})
                else:
                    reason = "the range end is before its start" if first[0] and second[0] \
                        else (first[1] or second[1])
                    entries.append({"raw": raw, "iso": None, "reason": reason, "role": role, "source": source})
                index += 2
                continue
            iso, reason = parse_date_token(token)
            entries.append({"raw": token.group(), "iso": iso, "reason": reason, "role": role, "source": source})
            index += 1
        if labels:
            last_end, last_role = labels[-1][1], labels[-1][2]
            pending = last_role if not any(t.start() >= last_end for t in tokens) else None
        elif source and not dates_only:
            pending = None
    return entries, ranges


def date_evidence(content, issues, document_key, document_name):
    """Document date, service dates and unresolved dates, with every source kept.

    `document_key` is 'invoice_date' or 'estimate_date'. A date with no governing label, or one
    that is unrecognised or ambiguous, is listed under `unresolved_dates` and never used.
    """
    entries, ranges = extract_dates(content)
    unresolved = []
    for entry in entries:
        if entry["iso"] is None:
            unresolved.append({"raw": entry["raw"], "reason": entry["reason"], "source": entry["source"]})
        elif entry["role"] is None:
            unresolved.append({
                "raw": entry["raw"], "source": entry["source"],
                "reason": f"no label says whether it is the {document_name} date, a service date or a due date",
            })
    for item in ranges:
        if item["role"] != "service":
            unresolved.append({
                "raw": item["raw"], "source": item["source"],
                "reason": "a date range that is not labelled as service dates",
            })
    for item in unresolved:
        issues.append(f"A date was left unresolved ('{item['raw']}': {item['reason']}). Verify it against the source.")

    document_dates = list(dict.fromkeys(e["iso"] for e in entries if e["role"] == "document" and e["iso"]))
    document_date = document_dates[0] if len(document_dates) == 1 else None
    if len(document_dates) > 1:
        issues.append(f"Several different {document_name} dates were read ({', '.join(document_dates)}); none was used.")

    service = [e["iso"] for e in entries if e["role"] == "service" and e["iso"]]
    service_dates = list(dict.fromkeys(service))
    if len(service) != len(service_dates):
        issues.append("A service date is listed more than once; confirm whether that means more than one service on that day.")
    service_ranges = [r for r in ranges if r["role"] == "service"]
    if service_ranges:
        issues.append("Service dates are given as a range; the individual dates and units billed within it are not stated.")
    if not service_dates and not service_ranges:
        issues.append(f"No service date was read from the {document_name}.")
    if document_date:
        later = [d for d in service_dates + [r["end"] for r in service_ranges] if d > document_date]
        if later:
            issues.append(f"A service date ({later[0]}) is after the {document_name} date ({document_date}); verify both.")
    # "resolved": every date was read individually. "partial": some dates are unresolved or only a
    # range is given. "unresolved": no service date was read. Only "resolved" is a firm date set.
    if service_dates and not unresolved and not service_ranges:
        status = "resolved"
    elif service_dates or service_ranges:
        status = "partial"
    else:
        status = "unresolved"
    return {
        "service_dates_status": status,
        document_key: document_date,
        f"{document_key}_source": next((e["source"] for e in entries if e["role"] == "document" and e["iso"] == document_date), None)
        if document_date else None,
        "service_dates": service_dates,
        "service_ranges": [{"start": r["start"], "end": r["end"], "source": r["source"]} for r in service_ranges],
        "unresolved_dates": unresolved,
        "date_evidence": entries,
    }


# --------------------------------------------------------------------------
# Invoice
# --------------------------------------------------------------------------

PT_CODES = (
    (r"physical\s+therapy\s+evaluation", "97161"),
    (r"therapeutic\s+exercises?", "97110"),
)
_PROC_NEGATION_BEFORE = re.compile(r"\b(?:no|not|without|never|cancell?ed|declined|waived|excluding|except)\b|n't", re.I)
_PROC_NEGATION_AFTER = re.compile(
    r"\b(?:was|were|is|are|been)?\s*(?:not|never)\s+(?:billed|charged|performed|done|provided|included)\b"
    r"|\bcancell?ed\b|\bdeclined\b|\bwaived\b", re.I)


def _procedure_negated(text, start, end):
    clause_start = max(text.rfind(mark, 0, start) for mark in ".;!?\n") + 1
    clause_end = min((i for i in (text.find(mark, end) for mark in ".;!?\n") if i != -1), default=len(text))
    return bool(_PROC_NEGATION_BEFORE.search(text[clause_start:start]) or _PROC_NEGATION_AFTER.search(text[end:clause_end]))


def invoice_evidence(content, issues):
    total_lines = [
        line.strip() for line in re.findall(
            r"(?im)^[ \t]*(?:grand[ \t]+)?total(?:[ \t]+(?:due|charges))?\b[^\r\n]*", content)
    ]
    total, total_source = None, None
    if len(total_lines) == 1:
        found = amounts_in(total_lines[0])
        if len(found) == 1:
            total_source = total_lines[0]
            total = found[0][1]
    if total == 0:
        issues.append("The invoice total reads as zero; verify the charge against the source.")
        total = None
    elif total is None:
        issues.append("Verify the invoice total against the source.")

    candidates, negated = [], []
    for pattern, code in PT_CODES:
        match = re.search(pattern, content, re.I)
        if not match:
            continue
        if _procedure_negated(content, match.start(), match.end()):
            negated.append({"code": code, "evidence": match.group(), "reason": "the description appears negated"})
            issues.append(f"The description '{match.group()}' appears negated; no code was inferred. Verify what was billed.")
            continue
        candidates.append({
            "code": code, "evidence": match.group(), "status": "needs provider confirmation",
            "code_origin": "inferred_from_description", "code_confirmed": False,
            "service_id": None, "service_id_source": None,
        })

    units = units_evidence(content)
    if units["status"] == "not_stated":
        issues.append("Billed units are not stated on the invoice; confirm them with the clinic.")
    elif units["status"] == "ambiguous":
        issues.append("Billed units on the invoice are ambiguous or invalid; confirm them with the clinic.")
    issues.append("Confirm procedure codes, evaluation complexity and any billed units with the clinic.")

    evidence = {
        "total_paise": total,
        "total_source": total_source,
        "total_lines": total_lines,
        "billed_units": units,
        "procedure_candidates": candidates,
        "negated_descriptions": negated,
    }
    evidence.update(date_evidence(content, issues, "invoice_date", "invoice"))
    return evidence


# --------------------------------------------------------------------------
# Surgeon's estimate
# --------------------------------------------------------------------------

def estimate_evidence(content, issues):
    lines, unresolved = [], []
    for number, raw_line in enumerate(content.splitlines(), 1):
        if not re.search(r"\bCPT(?![A-Za-z])", raw_line, re.I):
            continue
        source = raw_line.strip()
        code = re.search(r"\bCPT\s*[:#]?\s*(\d{5})\b", raw_line, re.I)
        amounts = amounts_in(raw_line)
        if not code:
            reason = "the procedure code is unreadable"
        elif len(amounts) != 1:
            reason = "there is no charge on the line" if not amounts else "several amounts appear on the line, so the charge is ambiguous"
        elif amounts[0][1] is None:
            reason = "the charge is malformed"
        elif amounts[0][1] == 0:
            reason = "the charge is zero"
        else:
            reason = None
        if reason:
            unresolved.append({"line": number, "source": source, "reason": reason})
            if reason == "the charge is zero":
                issues.append(f"The charge for CPT {code[1]} is zero; verify it against the estimate.")
            else:
                issues.append("Verify a procedure line with an unreadable code or ambiguous charge.")
            continue

        units = units_evidence(AMOUNT.sub(" ", re.sub(r"\bCPT\s*[:#]?\s*\d{5}", " ", raw_line, flags=re.I)))
        if units["status"] == "not_stated":
            issues.append(f"Billed units are not stated for CPT {code[1]}; confirm them with the provider. No default was assumed.")
        elif units["status"] == "ambiguous":
            issues.append(f"Billed units for CPT {code[1]} are ambiguous or invalid; confirm them with the provider.")
        elif units["value"] > 1 or PER_UNIT.search(raw_line):
            issues.append(f"Confirm whether the charge for CPT {code[1]} is per unit or the line total.")
        if units["status"] != "stated" and PER_UNIT.search(raw_line):
            issues.append(f"The charge for CPT {code[1]} may be per unit; confirm whether it is the line total.")
        description = re.sub(r"\bCPT\s*[:#]?\s*\d{5}", " ", raw_line, count=1, flags=re.I)
        for pattern in UNIT_PATTERNS:
            description = pattern.sub(" ", description)
        description = " ".join(AMOUNT.sub(" ", description).split()).strip(" -–—:,;.")
        lines.append({
            "code": code[1], "amount_paise": amounts[0][1], "evidence": source, "line": number,
            "description": description or None,
            "units": units, "code_origin": "stated_in_document", "code_confirmed": True,
            "service_id": None, "service_id_source": None,
        })
    if not lines:
        issues.append("Verify procedure codes and itemized charges against the estimate.")
    if len({line["code"] for line in lines}) != len(lines):
        issues.append("Verify repeated procedure codes and billed units.")

    evidence = {"lines": lines, "unresolved_lines": unresolved}
    evidence.update(date_evidence(content, issues, "estimate_date", "estimate"))
    return evidence


# --------------------------------------------------------------------------
# MRI report
# --------------------------------------------------------------------------

_STRUCTURES = (
    ("acl", re.compile(r"\bACL\b|\banterior\s+cruciate(?:\s+ligament)?\b", re.I)),
    ("meniscus", re.compile(r"\bmenisc(?:us|i|al)\b", re.I)),
)
_SENTENCES = re.compile(r"(?<=[.!?])\s+|[\r\n]+")
_CLAUSES = re.compile(r"\b(?:but|however|although|though|whereas|except|while|yet)\b|;", re.I)
_COORDINATORS = re.compile(r"\s*(?:,|/|&|\band\b|\bor\b|\bwith\b|\bplus\b|\balong\s+with\b|\bas\s+well\s+as\b)\s*", re.I)
_COMPARTMENT_PAIR = re.compile(r"\b(medial|lateral)\s*(?:,|/|&|\band\b|\bor\b)\s*(medial|lateral)\b", re.I)
# A negator ("no", "without") can reach across "and" to a second finding. An adjective ("normal",
# "intact") describes only the structure next to it.
_NEGATORS = re.compile(r"\b(?:no|not|without|neither|nor|negative\s+for|free\s+of|absence\s+of)\b", re.I)
_NEGATION_BEFORE = re.compile(
    r"\b(?:no|not|without|neither|nor|negative\s+for|free\s+of|absence\s+of|normal|intact|unremarkable|uninjured)\b", re.I)
_NEGATION_AFTER = re.compile(
    r"\b(?:intact|normal|unremarkable|preserved|uninjured|unaffected|not\s+torn|absent|negative|excluded|ruled\s+out"
    r"|no\s+(?:\w+\s+){0,2}(?:tear|rupture|injury)|not\s+(?:seen|identified|demonstrated|evident|present))\b", re.I)
_UNCERTAIN = re.compile(
    r"\b(?:possible|possibly|probable|probably|likely|suspected|suspicious|questionable|equivocal|indeterminate|"
    r"query|queried|may|might|could|cannot|can't|not\s+excluded|differential|consider|versus|vs|limited|"
    r"not\s+(?:well\s+)?(?:visuali[sz]ed|assessed|evaluated)|no\s+(?:definite|convincing|obvious|clear))\b|\?", re.I)
_TEAR_WORD = re.compile(r"\b(?:tears?|torn|ruptur\w*|disrupt\w*|avuls\w*|discontinuity|sprain\w*|injur\w*)\b", re.I)
_COMPLETE = re.compile(r"\b(?:complete|full[- ]thickness|total|ruptur\w*|disrupt\w*)\b", re.I)
_PARTIAL = re.compile(r"\b(?:partial|incomplete|low[- ]grade|interstitial|grade\s*(?:i|ii|1|2)|sprain\w*|mucoid)\b", re.I)


def _segment_status(segment, start, inherited_negation):
    """Classify what a short segment says about one structure that begins at `start`."""
    if _UNCERTAIN.search(segment):
        return "uncertain", None
    before_cue = bool(_NEGATION_BEFORE.search(segment[:start]))
    if before_cue or _NEGATION_AFTER.search(segment[start:]):
        return "negated", "before" if _NEGATORS.search(segment[:start]) else "local"
    if inherited_negation:
        return "uncertain", "the negation of the previous finding may extend to this one"
    if _TEAR_WORD.search(segment):
        return "confirmed", None
    return "mentioned", None


def _severity(segment):
    complete, partial = bool(_COMPLETE.search(segment)), bool(_PARTIAL.search(segment))
    if complete and partial:
        return "ambiguous"
    return "complete" if complete else "partial" if partial else "unspecified"


def _compartments(segment):
    names = [name for name in ("medial", "lateral") if re.search(rf"(?<![A-Za-z]){name}", segment, re.I)]
    if re.search(r"\bboth\s+menisc", segment, re.I):
        names = ["medial", "lateral"]
    return names


def _overlap(first, second):
    return not first or not second or bool(set(first) & set(second))


def _summarise(findings):
    if not findings:
        return "not_mentioned"
    confirmed = [f for f in findings if f["status"] == "confirmed"]
    others = [f for f in findings if f["status"] in ("negated", "uncertain")]
    if confirmed:
        if any(_overlap(c["compartments"], o["compartments"]) for c in confirmed for o in others):
            return "conflicting"
        return "confirmed"
    if any(f["status"] == "uncertain" for f in findings):
        return "uncertain"
    if any(f["status"] == "negated" for f in findings):
        return "negated"
    return "unresolved"


def mri_evidence(content, issues):
    """Classify each ACL and meniscus mention. A negated finding is never a confirmed tear.

    The text is split into sentences, contrastive clauses ('but', 'however') and coordinated
    segments, so a negation applies only to the structure it governs. When a negation could
    reach across 'and' to a second finding, that second finding is marked uncertain.
    """
    text = _COMPARTMENT_PAIR.sub(lambda m: f"{m.group(1)}_{m.group(2)}", content)
    findings = []
    for sentence in _SENTENCES.split(text):
        for clause in _CLAUSES.split(sentence):
            inherited = False
            for segment in _COORDINATORS.split(clause):
                if not segment.strip():
                    continue
                present = [(name, rx.search(segment)) for name, rx in _STRUCTURES if rx.search(segment)]
                own_cue = bool(_NEGATION_BEFORE.search(segment) or _NEGATION_AFTER.search(segment))
                carry = False
                for name, match in present:
                    status, detail = _segment_status(segment, match.start(), inherited and not own_cue)
                    carry = carry or detail == "before"
                    findings.append({
                        "structure": name, "status": status,
                        "severity": _severity(segment) if status == "confirmed" else None,
                        "compartments": _compartments(segment) if name == "meniscus" else [],
                        "source": segment.strip().replace("_", " and "), "sentence": sentence.strip().replace("_", " and "),
                        "reason": detail if status == "uncertain" and detail and detail != "before" else None,
                    })
                if present:
                    inherited = carry or (inherited and not own_cue)
    summary = {}
    for name, label in (("acl", "acl_tear"), ("meniscus", "meniscus_tear")):
        mine = [f for f in findings if f["structure"] == name]
        summary[label] = _summarise(mine)
        for f in mine:
            if f["status"] in ("uncertain", "mentioned") and summary[label] != "confirmed":
                issues.append(
                    f"The {name.upper() if name == 'acl' else name} finding is not clear ({f['status']}): '{f['source']}'. Verify it against the report.")
        if summary[label] == "conflicting":
            issues.append(f"The report contradicts itself about the {name.upper() if name == 'acl' else name}; verify it against the report.")
        confirmed = [f for f in mine if f["status"] == "confirmed"]
        if summary[label] == "confirmed" and any(f["severity"] in ("partial", "ambiguous") for f in confirmed):
            issues.append(f"The {name.upper() if name == 'acl' else name} tear is described as partial or unclear; confirm it supports the planned procedure.")
    if not findings:
        issues.append("Verify the MRI impression against the report.")
    confirmed_meniscus = [f for f in findings if f["structure"] == "meniscus" and f["status"] == "confirmed"]
    compartments = sorted({c for f in confirmed_meniscus for c in (f["compartments"] or ["unspecified"])})
    return {
        "findings": findings,
        "acl_tear": summary["acl_tear"],
        "meniscus_tear": summary["meniscus_tear"],
        "meniscus_compartments": compartments if summary["meniscus_tear"] == "confirmed" else [],
    }


# --------------------------------------------------------------------------
# Patient
# --------------------------------------------------------------------------

_PATIENT_LINE = re.compile(
    r"(?im)^[ \t]*(?:patient(?:[ \t]+name)?|name[ \t]+of[ \t]+patient|insured(?:[ \t]+member)?)"
    r"[ \t]*[:\-–][ \t]*(.+?)[ \t]*$"
)


def patient_evidence(content, issues, document_name):
    """The patient named on a document, with the source line. Several different names, or none,
    leave the patient unresolved so a document is never matched to a member by guesswork."""
    found = [(m.group(1).strip(), m.group(0).strip()) for m in _PATIENT_LINE.finditer(content)]
    names = list(dict.fromkeys(" ".join(name.casefold().split()) for name, _ in found))
    if not found:
        issues.append(f"No patient name was read from the {document_name}; it cannot be matched to an insured member.")
        return {"name": None, "source": None}
    if len(names) > 1:
        issues.append(f"Several different patient names were read from the {document_name}; none was used.")
        return {"name": None, "source": [source for _, source in found]}
    return {"name": found[0][0], "source": found[0][1]}


# --------------------------------------------------------------------------
# Cross-checking OCR
# --------------------------------------------------------------------------
#
# Tesseract's own confidence is not a safe gate: a misread total can carry a confidence of 90
# while a correct read in the same batch scores 35. What does work is independent reads. The
# image is read as it is, as an enlarged and contrast-stretched copy, and as a black-and-white
# copy. A value is released only when at least two reads give it and none contradicts it.
# Anything else is left unresolved and flagged, so a plausible misread (30,000 read as 36,000,
# 2026-11-11 read as 2028-11-11) is never passed on silently.

OCR_READS = ("default", "enhanced", "binary")


def _empty(value):
    """A read that found nothing says nothing: it is neither agreement nor contradiction."""
    if value is None or value == "":
        return True
    if isinstance(value, (tuple, list, set, dict)):
        return all(_empty(item) for item in (value.values() if isinstance(value, dict) else value))
    return False


def _agreement(reads: dict):
    """('agree', value) | ('conflict', reads) | ('single', value) | ('none', None) over the non-empty reads."""
    present = {name: value for name, value in reads.items() if not _empty(value)}
    distinct = set(present.values())
    if not present:
        return "none", None
    if len(distinct) > 1:
        return "conflict", present
    return ("agree" if len(present) >= 2 else "single"), next(iter(distinct))


def _facts(role, evidence):
    patient = " ".join(((evidence.get("patient") or {}).get("name") or "").casefold().split())
    if role == "invoice":
        return {
            "patient": patient, "total": evidence.get("total_paise"),
            "service": (tuple(evidence.get("service_dates") or ()),
                        tuple((r["start"], r["end"]) for r in evidence.get("service_ranges") or ())),
            "invoice_date": evidence.get("invoice_date"),
            "candidates": tuple(sorted(c["code"] for c in evidence.get("procedure_candidates") or ())),
        }
    if role == "estimate":
        return {
            "patient": patient, "lines": {l["code"]: l["amount_paise"] for l in evidence.get("lines") or ()},
            "service": (tuple(evidence.get("service_dates") or ()),
                        tuple((r["start"], r["end"]) for r in evidence.get("service_ranges") or ())),
        }
    return {"patient": patient, "acl": evidence.get("acl_tear"), "meniscus": evidence.get("meniscus_tear")}


def _describe(reads):
    return ", ".join(f"{name}: {value!r}" for name, value in reads.items())


def cross_check_ocr(role, name, evidence, alternates, issues):
    """Compare the evidence from the primary OCR read with the evidence from the other reads.

    `alternates` maps a read name to the evidence built from that read (None if it read nothing).
    Fields without agreement are cleared in `evidence` and flagged in `issues`.
    Returns {"reads": [...], "conflicts": [...], "unverified": [...]}.
    """
    reads = {"default": _facts(role, evidence)}
    reads.update({n: _facts(role, e) for n, e in alternates.items() if e})
    conflicts, unverified = [], []

    def check(field, label):
        status, value = _agreement({n: facts.get(field) for n, facts in reads.items()})
        if status == "conflict":
            conflicts.append(field)
            issues.append(f"The OCR reads of the {name} disagree about the {label} ({_describe(value)}); it was left unresolved.")
        elif status == "single":
            unverified.append(field)
            issues.append(f"Only one OCR read of the {name} found the {label}; it was left unresolved because it is unverified.")
        return status

    if (evidence.get("patient") or {}).get("name") and check("patient", "patient name") != "agree":
        evidence["patient"] = {"name": None, "source": evidence["patient"].get("source")}

    if role in ("invoice", "estimate"):
        if _facts(role, evidence)["service"] != ((), ()) and check("service", "service dates") != "agree":
            evidence.update(service_dates=[], service_ranges=[], service_dates_status="unresolved")
            evidence["unresolved_dates"] = list(evidence.get("unresolved_dates") or []) + [{
                "raw": "(OCR reads disagree)", "source": "scan",
                "reason": "the OCR reads of the service dates disagree or are unverified",
            }]
    if role == "invoice":
        if evidence.get("total_paise") is not None and check("total", "invoice total") != "agree":
            evidence["total_paise"], evidence["total_source"] = None, None
        if evidence.get("invoice_date") and check("invoice_date", "invoice date") != "agree":
            evidence["invoice_date"] = None
        sets = [set(facts["candidates"]) for facts in reads.values() if facts.get("candidates") is not None]
        common = set.intersection(*sets) if sets else set()
        kept = [c for c in evidence.get("procedure_candidates") or [] if c["code"] in common]
        if len(kept) != len(evidence.get("procedure_candidates") or []):
            conflicts.append("candidates")
            issues.append(f"The OCR reads of the {name} do not all show the same procedure description; only agreed descriptions were used.")
            evidence["procedure_candidates"] = kept
    elif role == "estimate":
        lines, unresolved = [], list(evidence.get("unresolved_lines") or [])
        for line in evidence.get("lines") or []:
            seen = [facts["lines"].get(line["code"]) for facts in reads.values()]
            confirmed = sum(1 for amount in seen if amount == line["amount_paise"])
            contradicted = any(amount is not None and amount != line["amount_paise"] for amount in seen)
            if confirmed >= 2 and not contradicted:
                lines.append(line)
                continue
            (conflicts if contradicted else unverified).append(f"line {line['line']}")
            unresolved.append({"line": line["line"], "source": line["evidence"],
                               "reason": "the OCR reads disagree about this line" if contradicted
                               else "only one OCR read found this line"})
            issues.append(f"The OCR reads of the {name} {'disagree about' if contradicted else 'do not confirm'} "
                          f"CPT {line['code']}; the line was left unresolved.")
        evidence["lines"], evidence["unresolved_lines"] = lines, unresolved
    elif role == "mri":
        for field, key, label in (("acl", "acl_tear", "ACL finding"), ("meniscus", "meniscus_tear", "meniscus finding")):
            reads_for = {n: (facts[field] if facts[field] != "not_mentioned" else None) for n, facts in reads.items()}
            status, value = _agreement(reads_for)
            if evidence.get(key) not in (None, "not_mentioned") and status != "agree":
                evidence[key] = "uncertain"
                (conflicts if status == "conflict" else unverified).append(field)
                issues.append(f"The OCR reads of the {name} {'disagree about' if status == 'conflict' else 'do not confirm'} "
                              f"the {label}; it is treated as uncertain.")
    return {"reads": list(reads), "conflicts": conflicts, "unverified": unverified}


# --------------------------------------------------------------------------
# Files
# --------------------------------------------------------------------------

def extract(path):
    if not path.is_file():
        raise FileNotFoundError(path.name)
    suffix = path.suffix.lower()
    if suffix not in SUPPORTED_SUFFIXES:
        raise UnsupportedFileType(
            f"Unsupported file type '{path.suffix}' ({path.name}). Supply a PDF, PNG, JPG or text copy."
        )
    if suffix == ".txt":
        return path.read_text(encoding="utf-8-sig"), "text"
    if suffix == ".pdf":
        from pypdf import PdfReader
        from pypdf.errors import PdfReadError

        try:
            pages = [page.extract_text() or "" for page in PdfReader(path).pages]
        except PdfReadError as error:
            raise ValueError("Unreadable PDF") from error
        return "\n\n".join(pages), "pdf text"
    command = tesseract_command()
    result = subprocess.run(
        [command, str(path.resolve()), "stdout", "-l", "eng"],
        check=True, capture_output=True, encoding="utf-8", timeout=45,
    )
    if not result.stdout.strip():
        result = subprocess.run(
            [command, str(path.resolve()), "stdout", "-l", "eng", "--psm", "11"],
            check=True, capture_output=True, encoding="utf-8", timeout=45,
        )
    return result.stdout, "OCR"


def ocr_alternates(path):
    """Two more independent OCR reads of an image: enlarged with stretched contrast, and black and white.

    Needs Pillow. Raises ImportError when it is missing, so a scan is never accepted on a single read.
    """
    from PIL import Image, ImageOps

    command = tesseract_command()
    reads = {}
    with Image.open(path) as source:
        gray = ImageOps.autocontrast(ImageOps.grayscale(source).resize((source.width * 2, source.height * 2), Image.LANCZOS))
    with tempfile.TemporaryDirectory() as folder:
        for name, image, extra in (
            ("enhanced", gray, []),
            ("binary", gray.point(lambda value: 255 if value > 150 else 0), ["--psm", "6"]),
        ):
            target = Path(folder) / f"{name}.png"
            image.save(target)
            done = subprocess.run([command, str(target), "stdout", "-l", "eng", *extra],
                                  check=True, capture_output=True, encoding="utf-8", timeout=45)
            reads[name] = done.stdout
    return reads


def sibling_issues(directory, name):
    """Review reasons for other files that share an input's name but cannot be (or were not) read."""
    ignored = {name, name + ".txt"}
    if name == "priya_pt_invoice.png":
        ignored.add("priya_pt_invoice.note.json")
    found = []
    try:
        candidates = sorted(directory.glob(glob.escape(Path(name).stem) + ".*"))
    except OSError:
        return found
    for path in candidates:
        if path.name in ignored or not path.is_file():
            continue
        if path.suffix.lower() in SUPPORTED_SUFFIXES:
            found.append(f"Another file ({path.name}) matches this input but was not read; only {name} is used.")
        else:
            found.append(
                f"Unsupported file type '{path.suffix}' ({path.name}). Supply a PDF, PNG, JPG or text copy named {name}."
            )
    return found


def _separate_invoice_note(invoice, layout, folder):
    """Crop the declared note region and mask it for all printed-field OCR passes."""
    from PIL import Image, ImageDraw

    spec = json.loads(layout.read_text(encoding="utf-8-sig"))
    with Image.open(invoice) as source:
        if not isinstance(spec, dict) or spec.get("image_size") != list(source.size):
            raise ValueError("The note layout does not match the invoice dimensions.")
        box = spec.get("box")
        if not isinstance(box, list) or len(box) != 4 or any(type(v) is not int for v in box):
            raise ValueError("Invalid billing note region.")
        left, top, right, bottom = box
        if not (0 <= left < right <= source.width and 0 <= top < bottom <= source.height):
            raise ValueError("Billing note region outside invoice.")
        page = source.convert("RGB")
        crop = page.crop(box)
    ImageDraw.Draw(page).rectangle((left, top, right - 1, bottom - 1), fill="white")
    page_path = folder / invoice.name
    page.save(page_path)
    note = {"box": box, "source": invoice.name, "status": "needs_review", "reads": {}}
    # Only a uniformly white crop proves the generated control is empty.
    if crop.getextrema() == ((255, 255),) * 3:
        note["status"] = "blank"
    else:
        crop_path = folder / "billing-note.png"
        crop.save(crop_path)
        raw, _ = extract(crop_path)
        reads = {"default": raw, **ocr_alternates(crop_path)}
        note["reads"] = reads
        normalized = {key: " ".join(text.casefold().split()).rstrip(".") for key, text in reads.items()}
        agreement, value = _agreement(normalized)
        if agreement == "agree":
            note["text"] = next(reads[k].strip() for k in reads if normalized[k] == value)
            if value == "payment pending":
                note["status"] = "payment_pending"
    if "review" in spec:
        review = spec["review"]
        if not isinstance(review, dict) or review.get("box") != box or review.get("image_sha256") != hashlib.sha256(invoice.read_bytes()).hexdigest():
            raise ValueError("The note review does not match this image and region.")
        if not all(isinstance(review.get(k), str) and review[k].strip() for k in ("text", "reviewer")):
            raise ValueError("A note review requires a transcription and reviewer.")
        if note["status"] == "blank":
            raise ValueError("The reviewed region contains no writing.")
        note.update(text=review["text"].strip(), reviewer=review["reviewer"].strip(),
                    origin="reviewed_transcription", image_sha256=review["image_sha256"])
        note["status"] = ("payment_pending" if " ".join(note["text"].casefold().split()).rstrip(".") == "payment pending"
                          else "needs_review")
    return page_path, note


def run(directory, simulated=False):
    layout = directory / "priya_pt_invoice.note.json"
    if simulated or not layout.is_file():
        return _run(directory, simulated)
    with tempfile.TemporaryDirectory() as folder:
        try:
            path, note = _separate_invoice_note(directory / "priya_pt_invoice.png", layout, Path(folder))
        except (OSError, ValueError, ImportError, subprocess.SubprocessError):
            path, note = None, {"status": "needs_review", "source": "priya_pt_invoice.png"}
        return _run(directory, simulated, path, note)


def _run(directory, simulated, invoice_path=None, note=None):
    documents = {}
    for name, role in DOCUMENTS.items():
        issues = []
        siblings = sibling_issues(directory, name)
        if role == "invoice" and note is not None and invoice_path is None:
            documents[role] = {"source": name, "issues": [
                "The billing-note region could not be checked. Verify its coordinates and supply a legible invoice."
            ] + siblings}
            continue
        try:
            path = invoice_path if role == "invoice" and invoice_path else directory / name
            if simulated and path.suffix != ".txt":
                content = Path(f"{path}.txt").read_text(encoding="utf-8-sig")
                method = "simulated transcription"
            else:
                content, method = extract(path)
        except UnsupportedFileType as error:
            documents[role] = {"source": name, "issues": [str(error)] + siblings}
            continue
        except (OSError, ValueError, ImportError, RuntimeError, subprocess.SubprocessError) as error:
            documents[role] = {
                "source": name,
                "issues": [f"Extraction failed ({type(error).__name__}). Check the input and extractor."] + siblings,
            }
            continue

        label = {"invoice": "invoice", "estimate": "estimate", "mri": "MRI report"}.get(role)
        evidence = {}
        if not content.strip():
            issues.append("No readable text was extracted. Supply a legible or text-searchable copy.")
        elif role == "invoice":
            evidence = invoice_evidence(content, issues)
        elif role == "estimate":
            evidence = estimate_evidence(content, issues)
        elif role == "mri":
            evidence = mri_evidence(content, issues)
        if evidence:
            evidence["patient"] = patient_evidence(content, issues, label)

        agreement, reads = None, None
        if evidence and method == "OCR":
            try:
                reads = ocr_alternates(path)
            except (OSError, ValueError, ImportError, RuntimeError, subprocess.SubprocessError) as error:
                hint = " Install Pillow so scans can be read more than once." if isinstance(error, ImportError) else ""
                documents[role] = {
                    "source": name,
                    "issues": [f"The scan could not be cross-checked ({type(error).__name__}), so none of it was used.{hint}"] + siblings,
                }
                continue
            builder = {"invoice": invoice_evidence, "estimate": estimate_evidence, "mri": mri_evidence}[role]
            alternates = {}
            for read_name, text in reads.items():
                if text.strip():
                    alternate = builder(text, [])
                    alternate["patient"] = patient_evidence(text, [], label)
                    alternates[read_name] = alternate
                else:
                    alternates[read_name] = None
            agreement = cross_check_ocr(role, label, evidence, alternates, issues)
        if role == "invoice" and note is not None:
            evidence["billing_note"] = note
            if note["status"] == "needs_review":
                issues.append("Verify the handwritten billing note and any payment or adjustment with the clinic.")
        issues.extend(siblings)
        documents[role] = {"source": name, "method": method, "text": content, "evidence": evidence, "issues": issues}
        if agreement is not None:
            documents[role]["ocr_agreement"] = agreement
            documents[role]["ocr_reads"] = {"default": content, **reads}
    status = "needs_review" if any(document["issues"] for document in documents.values()) else "extracted"
    return {"mode": "simulation" if simulated else "files", "status": status, "documents": documents}


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("directory", type=Path)
    parser.add_argument("--simulate", action="store_true", help="Read explicit mock transcriptions.")
    args = parser.parse_args()
    print(json.dumps(run(args.directory, args.simulate), indent=2))


if __name__ == "__main__":
    main()
