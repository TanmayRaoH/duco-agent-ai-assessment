"""Understand what the user asked for in their (voice-to-text) message.

The agent answers three kinds of question:

    payment_order   which plan or insurer pays first
    out_of_pocket   how much the patients will have to pay themselves
    preauth_letters which pre-authorization letters are needed

Matching is by meaning-bearing phrases, not exact wording, so a paraphrase works. A request that
is negated ("we don't need the letters") is recorded as declined and never acted on. If nothing
is recognised the agent does not guess: it answers all three and says that it could not tell what
was asked. Each recognised ask keeps the sentence it came from.
"""

import re
from dataclasses import dataclass

ASKS = ("payment_order", "out_of_pocket", "preauth_letters")

_PATTERNS = {
    "payment_order": [
        r"\b(?:pays?|paying|paid|goes|comes|covers?|covering|applies|applying)\s+(?:(?:the|our|my|us|me|them)\s+(?:\w+\s+)?)?first\b",
        r"\bfirst\s+(?:to\s+)?(?:pay|cover)\b",
        r"\bwho\s+(?:pays?|covers?|goes|comes)\b[^.?!]*\b(?:first|before)\b",
        r"\b(?:primary|secondary)\s+(?:insurer|insurance|plan|payer|payor|coverage|policy|company|carrier)\b",
        r"\b(?:insurer|insurance|plan|payer|payor|coverage|policy|company|carrier)s?\b[^.?!]*\b(?:primary|secondary)\b",
        r"\bwhich\s+(?:plan|insurer|insurance|policy|company|carrier)\b[^.?!]*\b(?:first|primary|before|after|pays?)\b",
        r"\border\s+of\s+(?:payment|coverage|benefits?|claims|insurers?|plans?)\b",
        r"\bcoordinat\w+\s+(?:of\s+)?benefits?\b",
        r"\bwhose\s+(?:plan|insurance|policy)\s+(?:pays?|goes|comes)\b",
    ],
    "out_of_pocket": [
        r"\bout[- ]of[- ]pocket\b",
        r"\b(?:our|my|her|his|their)\s+own\s+pockets?\b",
        r"\bhow\s+much\b[^.?!]*\b(?:pay|owe|cost|spend|bill|charged?|left)\b",
        r"\bwhat\s+(?:will|would|do|shall|are|is)\s+(?:we|i|she|he|they|the\s+\w+)\b[^.?!]*\b(?:owe|pay|cost)\b",
        r"\b(?:left|remaining|rest)\s+(?:for\s+(?:us|me)\s+)?to\s+pay\b",
        r"\b(?:our|my)\s+share\b",
        r"\bpay\s+(?:ourselves|myself|it\s+ourselves)\b",
        r"\b(?:patient|family)\s+(?:share|responsibility|balance|portion)\b",
        r"\bwhat\s+(?:we|i)\s+(?:will\s+)?owe\b",
        r"\bbalance\s+(?:due|we\s+owe|we\s+pay)\b",
    ],
    "preauth_letters": [
        r"\b(?:pre|prior)[- ]?authori[sz]\w*",
        r"\bpre[- ]?auths?\b",
        r"\bauthori[sz]ation\b[^.?!]*\b(?:letters?|requests?|forms?|paperwork|applications?|documents?)\b",
        r"\b(?:letters?|requests?|forms?|paperwork|applications?)\b[^.?!]*\bauthori[sz]ation\b",
        r"\bletters?\b[^.?!]*\b(?:insurers?|insurance|insurance\s+compan\w+)\b",
        r"\b(?:insurers?|insurance)\b[^.?!]*\bletters?\b",
    ],
}
_COMPILED = {ask: [re.compile(p, re.I) for p in patterns] for ask, patterns in _PATTERNS.items()}

# A request is declined when a negator comes before it in the same clause.
_NEGATORS = re.compile(
    r"\b(?:don'?t|do\s+not|doesn'?t|does\s+not|didn'?t|did\s+not|won'?t|will\s+not|no\s+need|not\s+needed|"
    r"not\s+need|need\s+no|needn'?t|never|without|skip|no\s+longer|not\s+yet|not\s+now|later|"
    r"don'?t\s+want|do\s+not\s+want|can\s+wait|leave\s+out)\b", re.I)
_SENTENCES = re.compile(r"(?<=[.!?])\s+|[\r\n]+|;")
_CLAUSES = re.compile(r"\b(?:but|however|although|though|except|and\s+also|also)\b|,", re.I)
_BOTH = re.compile(r"\b(?:both|each|every|all(?:\s+of)?(?:\s+the)?)\s+(?:the\s+)?(?:two\s+)?(?:insurers?|insurances?|insurance\s+compan\w+|plans?|policies|carriers?)\b", re.I)
_NAMED = re.compile(r"\b(?:insurer|plan)\s*[-#]?\s*([A-Za-z0-9]+)\b", re.I)


@dataclass(frozen=True)
class TranscriptRequest:
    asks: tuple  # recognised questions, in the order they were asked
    declined: tuple  # recognised but explicitly not wanted
    evidence: dict  # ask -> the sentence it came from
    insurers_named: tuple  # for example ("Insurer1", "Plan A"), as written
    all_insurers: bool  # "both insurers", "each plan"
    defaulted: bool  # nothing recognised, so every question is answered
    issues: tuple

    def wants(self, ask: str) -> bool:
        return ask in self.asks


def parse_transcript(text) -> TranscriptRequest:
    """Work out what was asked. Never raises, whatever the text."""
    text = text if isinstance(text, str) else ""
    asks, declined, evidence = [], [], {}
    insurers = []
    all_insurers = False
    for sentence in _SENTENCES.split(text):
        sentence = sentence.strip()
        if not sentence:
            continue
        if _BOTH.search(sentence):
            all_insurers = True
        for match in _NAMED.finditer(sentence):
            token = match.group(0).strip()
            word = match.group(1)
            # "Insurer1", "Plan A": a number, or one capital letter. Not "insurers", "plan to", "plans".
            if re.fullmatch(r"[A-Za-z]?\d+|[A-Z]", word):
                insurers.append(re.sub(r"\s+", " ", token))
        for ask, patterns in _COMPILED.items():
            hit = next((m for m in (p.search(sentence) for p in patterns) if m), None)
            if hit is None:
                continue
            clause_start = max((m.end() for m in _CLAUSES.finditer(sentence[:hit.start()])), default=0)
            negated = bool(_NEGATORS.search(sentence[clause_start:hit.start()])) or bool(
                re.search(r"\b(?:not|no)\s+(?:be\s+)?(?:needed|necessary|required)\b", sentence[hit.end():hit.end() + 40], re.I))
            if negated:
                if ask not in declined and ask not in asks:
                    declined.append(ask)
                    evidence.setdefault(ask, sentence)
            elif ask not in asks:
                asks.append(ask)
                evidence[ask] = sentence
                if ask in declined:
                    declined.remove(ask)
    issues = []
    defaulted = not asks and not declined
    if defaulted:
        asks = list(ASKS)
        issues.append("I could not tell which question was asked, so every question is answered below.")
    return TranscriptRequest(
        asks=tuple(asks), declined=tuple(declined), evidence=evidence,
        insurers_named=tuple(dict.fromkeys(insurers)), all_insurers=all_insurers, defaulted=defaulted,
        issues=tuple(issues),
    )
