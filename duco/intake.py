"""Extract auditable evidence from the four DuCO assessment inputs."""

import argparse
import json
import re
import subprocess
from pathlib import Path


DOCUMENTS = {
    "priya_pt_invoice.png": "invoice",
    "aarav_mri_report.pdf": "mri",
    "surgeon_estimate.jpg": "estimate",
    "user_query.txt": "transcript",
}

AMOUNT = (
    r"(?:₹|\bINR\b|\bRs\.?)\s*"
    r"([0-9,]+(?:\.[0-9]{1,2})?)(?![\w.,])"
)
MONEY_GROUPING = re.compile(
    r"(?:[0-9]+|[0-9]{1,3}(?:,[0-9]{3})+|[0-9]{1,2}(?:,[0-9]{2})+,[0-9]{3})"
)


def extract(path):
    if not path.is_file():
        raise FileNotFoundError(path.name)
    if path.suffix == ".txt":
        return path.read_text(encoding="utf-8-sig"), "text"
    if path.suffix == ".pdf":
        from pypdf import PdfReader
        from pypdf.errors import PdfReadError

        try:
            pages = [page.extract_text() or "" for page in PdfReader(path).pages]
        except PdfReadError as error:
            raise ValueError("Unreadable PDF") from error
        return "\n\n".join(pages), "pdf text"
    result = subprocess.run(
        ["tesseract", str(path.resolve()), "stdout", "-l", "eng"],
        check=True, capture_output=True, encoding="utf-8", timeout=45,
    )
    if not result.stdout.strip():
        result = subprocess.run(
            ["tesseract", str(path.resolve()), "stdout", "-l", "eng", "--psm", "11"],
            check=True, capture_output=True, encoding="utf-8", timeout=45,
        )
    return result.stdout, "OCR"


def amount_paise(raw):
    rupees, _, fraction = raw.partition(".")
    if not MONEY_GROUPING.fullmatch(rupees):
        return None
    return int(rupees.replace(",", "")) * 100 + int(fraction.ljust(2, "0"))


def invoice_evidence(content, issues):
    total_lines = re.findall(
        r"(?im)^[ \t]*(?:grand[ \t]+)?total(?:[ \t]+(?:due|charges))?\b[^\r\n]*",
        content,
    )
    totals = re.findall(AMOUNT, total_lines[0], re.I) if len(total_lines) == 1 else []
    total = amount_paise(totals[0]) if len(totals) == 1 else None
    if total is None:
        issues.append("Verify the invoice total against the source.")
    candidates = []
    for pattern, code in (
        (r"physical\s+therapy\s+evaluation", "97161"),
        (r"therapeutic\s+exercises?", "97110"),
    ):
        match = re.search(pattern, content, re.I)
        if match:
            candidates.append({"code": code, "evidence": match.group(), "status": "needs provider confirmation"})
    issues.append("Confirm procedure codes, evaluation complexity and any billed units with the clinic.")
    return {
        "total_paise": total,
        "procedure_candidates": candidates,
        "date_strings": re.findall(r"\b(?:\d{4}-\d{2}-\d{2}|\d{1,2}/\d{1,2}/\d{4})\b", content),
    }


def estimate_evidence(content, issues):
    lines = []
    for line in content.splitlines():
        code = re.search(r"\bCPT\s*[:#]?\s*(\d{5})\b", line, re.I)
        amounts = re.findall(AMOUNT, line, re.I)
        amount = amount_paise(amounts[0]) if len(amounts) == 1 else None
        if code and amount is not None:
            lines.append({"code": code[1], "amount_paise": amount, "evidence": line.strip()})
        elif code or re.search(r"\bCPT\b", line, re.I):
            issues.append("Verify a procedure line with an unreadable code or ambiguous charge.")
    if not lines:
        issues.append("Verify procedure codes and itemized charges against the estimate.")
    if len({line["code"] for line in lines}) != len(lines):
        issues.append("Verify repeated procedure codes and billed units.")
    return {"lines": lines}


def run(directory, simulated=False):
    documents = {}
    for name, role in DOCUMENTS.items():
        issues = []
        try:
            path = directory / name
            if simulated and path.suffix != ".txt":
                content = Path(f"{path}.txt").read_text(encoding="utf-8-sig")
                method = "simulated transcription"
            else:
                content, method = extract(path)
        except (OSError, ValueError, ImportError, RuntimeError, subprocess.SubprocessError) as error:
            documents[role] = {"source": name, "issues": [f"Extraction failed ({type(error).__name__}). Check the input and extractor."]}
            continue

        evidence = {}
        if not content.strip():
            issues.append("No readable text was extracted. Supply a legible or text-searchable copy.")
        elif role == "invoice":
            evidence = invoice_evidence(content, issues)
        elif role == "estimate":
            evidence = estimate_evidence(content, issues)
        elif role == "mri":
            evidence["finding_mentions"] = [
                line.strip() for line in content.splitlines()
                if re.search(r"\b(?:ACL|anterior cruciate ligament|menisc\w*)\b", line, re.I)
            ]
            if not evidence["finding_mentions"]:
                issues.append("Verify the MRI impression against the report.")
        documents[role] = {"source": name, "method": method, "text": content, "evidence": evidence, "issues": issues}
    status = "needs_review" if any(document["issues"] for document in documents.values()) else "extracted"
    return {"mode": "simulation" if simulated else "files", "status": status, "documents": documents}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path)
    parser.add_argument("--simulate", action="store_true", help="Read explicit mock transcriptions.")
    args = parser.parse_args()
    print(json.dumps(run(args.directory, args.simulate), indent=2))


if __name__ == "__main__":
    main()
