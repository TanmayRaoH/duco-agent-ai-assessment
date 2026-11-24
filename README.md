# DuCO-Agent

DuCO-Agent is a prototype for coordinating mock health insurance benefits across two employer plans. The intake milestone extracts reviewable evidence from the assessment's four inputs.

## Run the intake demo

From the project root with Python 3.10 or later:

```powershell
python -m duco.intake fixtures --simulate
```

The fixtures contain simulated transcriptions. The run should extract ₹30,000 in PT charges, the ₹3,50,000 and ₹1,00,000 surgery lines, two MRI finding mentions, and the user's transcript. The invoice's PT code candidates require provider confirmation. Amounts in the JSON are integers in paise.

## Use input files

Install the Python requirements and make Tesseract OCR with English language data available on PATH. Place the four named input files in `inputs/` and run:

```powershell
python -m pip install -r requirements.txt
python -m duco.intake inputs
```

OCR may miss handwriting or produce ambiguous amounts. The PDF reader extracts embedded text and flags empty output for review. JSON includes source text and review issues, so keep input files and run output local. The sample amounts are billed charges and the estimate is prospective.

## Verify the intake

```powershell
python -m unittest discover -s tests -v
```

File-mode verification used generated PNG and JPG images with printed text, a text-searchable PDF, and the mock transcript. A blank image, blank PDF, missing transcript, and malformed OCR charge were also checked. Handwritten and heavily degraded scans still need verification.

## Remaining milestones

1. Model both insurers with explicit mock terms for allowed charges, deductibles, coinsurance, secondary coordination, benefit limits and prior authorization. Validate payment conservation and claim sequencing.
2. Add agent state transitions for evidence review, tool retries, coverage lookup and financial validation. Halt affected claims when required evidence or policy terms are missing.
3. Generate insurer-specific draft letters, a cost flow visualization and a plain-language audio briefing from the validated results.

Use a private GitHub repository and feature branches with semantic commits and pull requests into `main`.
