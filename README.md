# DuCO-Agent

DuCO-Agent is a prototype for coordinating mock health insurance benefits across two employer plans. The intake milestone extracts reviewable evidence from the assessment's four inputs.

## Run the intake demo

From the project root with Python 3.10 or later:

```powershell
python -m duco.intake fixtures --simulate
```

The fixtures contain simulated transcriptions. The run should extract ₹30,000 in PT charges (with its source line), the ₹3,50,000 and ₹1,00,000 surgery lines, the three PT service dates, an MRI with a confirmed ACL tear and a confirmed medial meniscus tear, and the user's transcript. The run still reports `needs_review`, because the invoice and estimate state no billed units, the estimate states no surgery date, and the PT code candidates require provider confirmation. Amounts in the JSON are integers in paise.

## What intake reports

Intake never guesses. Anything unclear is left unresolved with a review reason and the source text it came from.

| Area | Behavior |
| --- | --- |
| Charges | A zero invoice total, a zero-amount estimate line, a malformed amount (`30,,000`, `30,000.123`), a missing amount, or several amounts on one line is not returned as a number. It is listed under `unresolved_lines` (estimate) or flagged (invoice), with the source line. A total ending a sentence (`INR 30,000.`) is read. |
| Billed units | Reported as `stated`, `ambiguous` or `not_stated`, with the source text (`x2`, `2 units`, `units: 3`). A missing value is never defaulted to 1. Units above 1, or text such as `per unit`, flag that the charge may not be the line total. |
| Dates | Each date is tied to the label that governs it: invoice or estimate date, service or surgery date, or due date. The invoice date is never returned as a service date. A date with no label, an unreal date (`2026-13-45`), a two-digit year, a missing year (`4 Nov`) or an ambiguous day/month order (`04/11/2026`) is left unresolved and flagged. `18/11/2026` and `4 Nov 2026` are unambiguous and are read. A range (`2026-11-04 to 2026-11-18`) is reported as one range, never as two dates. `service_dates_status` is `resolved`, `partial` or `unresolved`. |
| MRI | Each ACL and meniscus mention is `confirmed`, `negated`, `uncertain` or `unresolved`, with its source sentence, tear severity (`complete`, `partial`) and meniscus compartment. "No evidence of ACL tear" gives `acl_tear: negated`. A negated ACL finding and a confirmed meniscus tear in the same report are classified independently, including in one sentence ("No evidence of ACL tear, but there is a medial meniscus tear"). When a negation could reach across "and" to a second finding, that second finding is `uncertain`. Contradictions are `conflicting`. Intake does not check the report against the planned procedure. A negated ACL finding next to a CPT 29888 estimate is for the COB handoff to flag. |
| File types | Only PDF, PNG, JPG/JPEG and text are read, and the check ignores case. Another type (for example `.docx`) is rejected with `Unsupported file type '.docx'` and never sent to OCR. A `.docx` or other file that shares an input's name is reported in that input's issues. |

### Handoff to the COB engine

Intake supplies the fields the handoff must pass on explicitly.

- `code_confirmed` is always a boolean. A code stated in a document line (the surgeon's CPT codes) is `true` with `code_origin: stated_in_document`. A code inferred from a description (the PT invoice) is always `false` with `code_origin: inferred_from_description`.
- `service_id` and `service_id_source` are always `null` in intake output. Intake never creates an identifier, and an invoice number or line number printed in a document is not treated as a verified id.
- The engine accepts a `service_id` only together with `service_id_source`, the verified system that issued it. Two lines are proven distinct only when both have an id from the same issuer and the ids differ. Ids from different issuers, or an id with no issuer, prove nothing, and the repeat is held for reconciliation.

## Use input files

Install the Python requirements (`pypdf` reads text PDFs and `Pillow` lets scans be read more than once) into the project environment, and install Tesseract OCR with English language data. Place the four named input files in `inputs/` and run:

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
.\.venv\Scripts\python.exe -m duco.intake inputs
```

Tesseract is found from the `TESSERACT_CMD` environment variable, then `PATH`, then `C:\Program Files\Tesseract-OCR\tesseract.exe`. JSON includes source text and review issues, so keep input files and run output local. The sample amounts are billed charges and the estimate is prospective.

### Scans are read three times

Tesseract's own confidence is not a safe gate. In testing, a misread total (`36,000` for `30,000`) scored 90 while a correct read in the same batch scored 35. A misread date such as `2028-11-11` is still a valid date, so it passes every sanity check.

So each scanned image is read three independent ways: as it is, as an enlarged copy with stretched contrast, and as a black-and-white copy. Each field (patient name, invoice total, service dates, each estimate line, each MRI finding) is released only if at least two reads give it and none contradicts it. A majority is not enough: two matching wrong reads cannot outvote a third that disagrees. A field that fails the check is cleared and flagged, and the rest of the document is still used. If a scan cannot be read a second time (for example Pillow is missing), none of it is used. A text PDF and a text file are read directly and need no cross-check.

Across 48 degraded printed test scans, no wrong value was released. About half of the heavily degraded scans were held for review. Both genuine handwritten billing notes also triggered review because OCR could not reliably transcribe either sample. After visual transcription of one note, the workflow resumed and produced the conditional estimate.

### Real-format demo inputs

```powershell
.\.venv\Scripts\python.exe -m duco.synthetic inputs                    # clean PNG, JPG, text PDF and the message
.\.venv\Scripts\python.exe -m duco.synthetic inputs_noisy --noisy --seed 4   # the same, degraded like a poor scan
```

The output is deterministic, so a seed that fooled one OCR read can be reproduced exactly.

## Verify

### Billing-note demo

Run `python -m duco.synthetic inputs/note-demo --note-template` in the project environment.
The generated invoice has a blank box. Write inside it with a pen tool, save the PNG at its original dimensions,
and run the workflow on `inputs/note-demo`. For a photographed or rescanned form, update the companion
`priya_pt_invoice.note.json` to the new image dimensions (width, height) and the note's interior pixel
coordinates (left, top, right, bottom, excluding the border). The layout must match the actual image position.
Invoices without that layout use the standard full-page OCR path.

The template path reads the note separately and masks its region when extracting printed charges and dates.
An empty white box is a control. Agreement on “Payment pending” permits the existing conditional estimate.
Other text, possible payments and unreadable marks require clinic review before quoting the patient's balance.
The evidence records the source image, region and OCR reads. Tests exercise the workflow with rendered notes
and unreadable strokes. On a user-supplied handwritten “Payment Pending” sample, the OCR reads
were empty. The workflow held the balance until a visual transcription was supplied.

If OCR cannot transcribe a note, a reviewer can read the original and add a `review` object to
`priya_pt_invoice.note.json`. Set `review.text` to the exact transcription, `review.reviewer` to
the reviewer identifier, `review.box` to the reviewed pixel coordinates, and `review.image_sha256`
to the lowercase SHA-256 of the invoice PNG. Resume the workflow to re-evaluate the case.
A review for different pixels or an edited file is rejected. The evidence retains the raw OCR reads.
Only a reviewed “Payment pending” can release this note hold; payments or corrections still need
clinic reconciliation. A reviewed transcription documents what the image says, not insurer authorization.

Run the full suite with the project environment, so the PDF and real-OCR tests run instead of being skipped:

```powershell
.\.venv\Scripts\python.exe -m unittest discover -s tests -v
```

Without `pypdf`, Pillow or Tesseract, the tests that need them are skipped, not failed.

## Run the agent workflow

The workflow runs the whole claim in four named stages, saves its state after each step, and can stop and carry on.

```powershell
# 1. Start. The estimate states no surgery date, so the run pauses and says what it needs.
.\.venv\Scripts\python.exe -m duco.workflow start inputs --out outputs --audio

# 2. Supply the date (and the range of dates it could plausibly be), and resume.
.\.venv\Scripts\python.exe -m duco.workflow resume --surgery-date 2026-12-15 --window 2026-12-01:2026-12-31

# Or look at where it is, or continue with the surgery on hold.
.\.venv\Scripts\python.exe -m duco.workflow status
.\.venv\Scripts\python.exe -m duco.workflow resume --proceed-without-date
```

| Stage | What it does | Can pause for |
| --- | --- | --- |
| `evidence_review` | Reads the four inputs (OCR with cross-checking, PDF text, text) and the user's message. | |
| `insurer_lookup` | Matches patients to members and asks the insurers. Reads only. | the surgery date, or an insurer that cannot be reached |
| `financial_validation` | Runs the COB engine, then recomputes every figure independently. | |
| `output_generation` | Verifies, then writes the response, breakdown, letters, visual and audio. | |

- **A missing surgery date pauses the run.** Nothing is looked up or written while it waits. Give a date with its window to get a conditional estimate, or choose to continue and the surgery stays on hold.
- **An insurer outage pauses the run too.** A timed-out lookup is retried (twice by default). If the insurer is still unreachable the run pauses, no figure is made from partial answers, and any earlier outputs are marked stale. Lookups only read, so resuming is always safe.
- **Resuming re-does only what the new evidence affects.** The scans are not read again unless an input file changed. A new surgery date, a changed insurer data file, or a changed input recomputes the lookup, the figures and the outputs. A run where nothing changed does nothing, and edited or deleted output files are written again.
- **The state is saved atomically** in `.duco_state/` (ignored by git) after every step. A crash part-way is picked up from that stage. A second run cannot use the same state at once, a stale lock from a dead run is cleared, and a corrupt state file is reported and left untouched.
- **Exit codes:** 0 complete, 1 failed, 10 waiting for input, 11 waiting for an insurer, 12 complete with a warning (for example the audio could not be made).

The state folder holds the full text of the documents, so it must stay local.

## Answers to the user's message

The agent reads the message and answers what was asked: which plan pays first, what each person may owe, and which pre-authorization letters are needed. Matching is by phrase, so a paraphrase works ("who covers the bills first", "from our own pocket", "authorization paperwork"). The answers appear in `response.md` and at the start of the audio, in the order asked.

- A request the user declined ("no need for the pre-auth letters") is never acted on: no letters are drafted, and the response says so.
- If the user names an insurer, letters are drafted for that insurer only. A name that matches no insurer is reported.
- If nothing is recognised, all three questions are answered and the response says it could not tell what was asked.
- An answer for a person whose inputs are on hold says why. Every document that could not be used is named in the response and the audio, so none is dropped silently.

## Run the whole claim

```powershell
.\.venv\Scripts\python.exe -m duco.pipeline fixtures --simulate `
  --assume-surgery-date 2026-12-15 --assume-window 2026-12-01:2026-12-31
```

The pipeline reads the four documents, matches each patient to an insured member, asks the mock insurer API for enrollments, balances, benefits, authorization rules and the provider contract, runs the COB engine, and then recomputes every figure independently. The sample run reproduces the baseline: Aarav owes ₹19,000 and Priya owes ₹3,100, as a conditional estimate.

Insurer data lives in `fixtures/insurer_data.json`. Member ids are opaque and plan ids are labels, so renaming a patient, swapping plan ids or changing a deductible in that file changes the result only through the data. Plan order comes from the enrollment roles.

| Rule | Behavior |
| --- | --- |
| Patient matching | A document's patient name is matched to a member by exact name after case, spacing, punctuation and honorifics are ignored. No fuzzy matching. No match, or more than one, holds that document. An MRI whose patient is not the estimate's patient holds the surgery. |
| Charges and codes | Billed amounts come from the documents. A zero, missing or ambiguous charge holds. Procedures are priced from the provider contract, so the write-off is billed minus the contracted amount (never negative). A procedure with no contract price holds. PT candidates inferred from the invoice map to one benefit category and one aggregate code, with `code_confirmed` false. |
| Units | Units that are not stated, ambiguous, or above one become review conditions. They do not stop the estimate, and they keep it from being finalized. |
| Missing surgery date | The estimate states none. With `--assume-surgery-date` and `--assume-window`, the surgery is a conditional estimate marked as an assumption. Without them it holds. The engine checks every day of the window. If plan order or the policy period would change on any of them, the line holds and says which date. A date stated in a document always wins over an assumption. An unreadable date on the document holds. |
| Clinical support | A benefit can require a documented finding (`clinical_requirement` in the data, for example `acl_tear` for CPT 29888). A confirmed finding passes. A negated or contradictory finding holds the procedure. An uncertain, missing or unreadable one is a condition. |
| Held inputs | An input that cannot become a claim line (an unreadable charge, a missing document, an insurer outage) is reported, and it holds all of that member's other lines, because their balances would depend on it. Another member is unaffected. |
| Insurer outages | A timed-out read is retried (two attempts by default). A hard error is not retried. A lookup that still fails leaves coverage unknown, which holds the line. Nothing is assumed. |
| Validation | A second implementation recomputes plan order, eligibility, deductibles, rounding, caps, balances, totals and the status rule from the request. Any difference withholds every figure and reports the problem. Two outputs built from the same result carry the same fingerprint. |

A member with anything on hold shows no figures at all. The other member's figures are still shown, and the overall result is `hold` while anything is on hold. Finalization through the ledger still requires `final_ready`.

## Produce the outputs

```powershell
.\.venv\Scripts\python.exe -m duco.outputs fixtures --simulate `
  --assume-surgery-date 2026-12-15 --assume-window 2026-12-01:2026-12-31 --out outputs
```

Add `--audio` to also speak the briefing into `briefing.wav` with the Windows speech engine. Without it, the script and SSML are still written. If the engine is unavailable the other files are kept and the command exits with an error that names the problem. `outputs/` is ignored by git.

After a run with `--audio`, double-click `outputs\briefing.wav` in File Explorer or run `Invoke-Item .\outputs\briefing.wav` from the repository folder in PowerShell to play it in your default audio player.

| File | Contents |
| --- | --- |
| `response.md` | The answers to the user's message, in the order asked, quoting what was asked, with the documents that could not be used and what the answers depend on. |
| `payment_breakdown.md` | Each person's lines: billed, provider write-off, what each plan pays (first payer first), what you pay, and the reason for the payment order. Assumptions, held inputs and open items are listed. |
| `letters/preauth_<plan>_<member>.txt` | One draft pre-authorization letter per insurer and person, listing the procedures that still need authorization on that plan. It carries that plan's own figures, authorization status and role, quotes the MRI sentence behind each procedure, names the other coverage, and lists open items. The date, sender, surgeon, facility, diagnosis code and policy number are bracketed placeholders. |
| `cost_flow.svg` | Where each rupee of the bill goes: billed, provider write-off, each plan in payment order, and what you pay. A person on hold gets a grey box with the reason and no figures. |
| `briefing_transcript.txt`, `briefing.ssml`, `briefing.wav` | A plain-language briefing. Amounts are spoken in words with lakh and crore grouping. The transcript is the exact spoken text plus the result reference. |
| `manifest.json` | The result reference, status, files with SHA-256 hashes, and the letters that were drafted or not. |

All of these are built from one validated result and carry its fingerprint. Rules that apply to every output:

- Wording follows the status. A conditional estimate is called one in every file, and a held claim says it is on hold. Nothing says "approved", "guaranteed" or "final" unless the data holds an approval. "Not final" is fine.
- A person with anything on hold shows no figures in any output, and gets no letters. Other people's figures are still shown. The household total appears only when nobody is on hold.
- Before anything is written, each output is checked against the result: every written and spoken amount must be one the result holds, and each figure must appear next to the label it belongs to (so swapped amounts are caught). A letter must show only its own plan's payments. The audio must have no brackets, ISO dates or loose digits that a speech engine could misread. Spoken amounts are converted back to numbers and compared. A single failure writes nothing and leaves the previous outputs in place.
- A rerun removes only the files its own manifest lists, never anything else in the folder, and never anything outside it.
- Output is deterministic. The same result produces byte-identical files.

## Run the COB engine

```powershell
python -m duco.mock_data fixtures/mock_insurers.json
```

`duco/cob.py` is a pure integer-paise engine. Enrollments, plan terms, coverage, authorizations and claim lines all come from the data file, so the logic holds no names, plan ids or amounts. Each line returns `hold`, `conditional_estimate` or `final_ready`, with its conditions, deductible and limit closings. The sample file is a conditional estimate because the authorizations are pending, the primary decisions are simulated, the PT code is unconfirmed, and the surgery date is an assumption (no input states one). Finalization through `Ledger.finalize` requires `final_ready`, which needs documented inputs and an adjudicated primary decision for each line.

## Proposed mock COB rules

These terms are assessment fixtures for review. The scenario supplies enrollment roles and billed charges. The allowed amounts, deductibles, coverage rates, limits, and authorization requirements below are invented for the demo.

| Claim | Primary | Secondary | Billed | Contracted allowed |
| --- | --- | --- | ---: | ---: |
| Aarav’s surgery, CPT 29888 | Plan B | Plan A | ₹3,50,000 | ₹3,30,000 |
| Aarav’s surgery, CPT 29881 | Plan B | Plan A | ₹1,00,000 | ₹90,000 |
| Priya’s PT invoice, one aggregate line pending coding confirmation | Plan A | Plan B | ₹30,000 | ₹30,000 |

Both plans recognize the same contracted allowed amount for each line in these fixtures. For the worked claims, the provider writes off the difference between the billed and allowed amounts. The mock insurer APIs supply enrollment roles, effective dates, per-line coverage and allowed amounts, adjudication details, deductible and limit balances, and authorization requirements. The member's own employer plan pays first when both enrollments are active and the roles resolve the order. Conflicting or incomplete enrollment information requires review.

| Member | Plan | Opening deductible remaining | Plan share after deductible | Opening payout limit remaining |
| --- | --- | ---: | ---: | ---: |
| Aarav | B (primary) | ₹20,000 | 80% | ₹4,00,000 |
| Aarav | A (secondary) | ₹10,000 | 90% | ₹1,00,000 |
| Priya | A (primary) | ₹5,000 | 90% | ₹50,000 |
| Priya | B (secondary) | ₹2,000 | 80% | ₹10,000 |

1. Process claim lines in their supplied order. For each covered line with positive remaining payout capacity, apply the plan’s remaining deductible to its eligible amount, apply the plan share to the remainder, and cap payment at the remaining payout limit. Reduce the deductible by the amount applied and the payout limit by the actual payment. An excluded line or a plan with an exhausted payout limit applies zero deductible and pays zero.
2. For the primary plan, the eligible amount is the lesser of the covered allowed amount and billed charges minus the provider write-off, never below zero. This cap prevents a negative patient balance when the write-off exceeds billed minus allowed. A missing write-off is never treated as zero and holds the line. A write-off is `documented`, `contract` or `assumed`, and an assumed write-off keeps the result conditional. For the secondary plan, calculate the collectible balance as billed charges minus the primary payment and any documented provider write-off. Under this mock residual-payment rule, secondary eligibility is the smaller of that balance and the secondary plan's own covered allowed amount. If the primary excludes a line, the secondary may still cover its collectible balance when the secondary policy covers the service. Use the write-off from adjudication or the mock provider contract. Require review when the collectible balance cannot be determined. A zero collectible balance uses no secondary deductible and produces no secondary payment.
3. Use integer paise and round each insurer’s calculated payment to the nearest paise, with half-paise ties rounded up, before applying the payout cap. Per line, billed charges must equal the provider write-off plus both insurer payments and the patient’s final balance. The engine checks this identity, non-negative amounts and the payout and deductible caps on every line, and holds the line if any check fails.
4. Require member eligibility, policy terms, and primary adjudication data for a finalized secondary decision. Missing or contradictory data triggers review. A prospective estimate can use a simulated primary decision and must show its assumptions. Priya’s aggregate line may be estimated under the mock PT benefit, with code and unit confirmation required for a finalized decision.
5. Resolve authorization per plan and procedure from the insurer responses. In the demo fixtures, both insurers require authorization for Aarav’s two surgery codes and neither requires it for the PT benefit. Show the surgery estimate conditional on approval and report the current status as pending. A required authorization that is pending or whose status is unknown holds the affected claim for review before finalization. A confirmed denial requires the insurer's adjudication and any associated patient-liability terms before finalization.
6. Track deductible and payout limit balances by member, plan, and policy period. Apply claims in service-date order and use the supplied line order for ties within a claim. Retain the order recorded by the insurer for claims already adjudicated on the same date. When an earlier claim arrives after a later one has been finalized, flag it for reconciliation before changing balances. Balances open at the start of each policy period and roll forward line by line in service-date order, so a later line sees the closing balances of the earlier one. On policy-period changes, use the opening balances for that period. Split an invoice across periods only when charges can be attributed to the corresponding service dates. An invoice that spans two periods without per-date charges holds. Estimates use a snapshot and leave balances untouched. A held line also holds later lines for the same member, because their balances depend on it. Finalized claims record their result under a stable claim identifier. Two insurers cannot commit together, so each plan's payment is a separate step keyed by claim, line and plan. A step reduces balances once, only after the insurer call succeeds. After a timeout, a retry replays the stored evaluation and finishes only the missing steps. An identical retry returns the recorded result. A changed submission under the same identifier requires reconciliation.
7. Payment-integrity holds. The ledger rejects a claim with `ReconciliationRequired`, with no insurer call and no balance change, when it repeats a service already submitted under another claim identifier. A repeat means the same member and procedure code with overlapping service dates. The same member, procedure and date can be a legitimate repeat, so two lines are distinct only when both carry different `service_id` values issued by the same verified system (`service_id_source`, for example a clinic billing system or an insurer claim system). A missing identifier on either side, an identifier with no issuer, or identifiers from different issuers cannot prove a distinct service. The same check applies to lines inside one claim. A claim is also rejected while an earlier incomplete claim holds the same member, plan and policy-period balances, until that claim is retried to completion or reconciled. An insurer step counts as confirmed only when the call returns `None` or `True`. A raised error or any other response (`False`, a dict, and so on) fails the step and leaves balances untouched. An empty claim holds and cannot be finalized.
8. Service ranges. A line that spans several service dates holds unless the plan order is identical on every day of the range and one policy period covers the whole range. An enrollment that starts, ends or has a gap inside the range holds.
9. Dates and plan order. A missing surgery date may be supplied as an assumed date (`service_date_basis: assumed`) when it is enough to select coverage. The result stays a conditional estimate and cannot be finalized until the date is documented. Plan order holds when it is ambiguous (two employee plans, two dependent plans, overlapping enrollments). No tie-break exists unless the mock policy defines one.

### Input strictness

The JSON loader rejects, with an error naming the section and row, anything that could change a payment if misread. Flags (`covered`, `required`, `code_confirmed`) must be real JSON booleans, so the string `"false"` is an error. Amounts accept plain, lakh or western digit grouping with at most two decimals, and reject exponents, underscores and misplaced separators such as `3,5,0`. Dates must be `YYYY-MM-DD`. Identifiers must be non-empty text. The CLI prints `INR` instead of `₹` when the console encoding cannot show the rupee sign.

### Expected payouts

For Aarav’s first surgery line, Plan B applies ₹20,000 of deductible and pays 80% of ₹3,10,000, or ₹2,48,000. That leaves ₹82,000 on the allowed amount. Plan A applies ₹10,000 of deductible and pays 90% of ₹72,000, or ₹64,800. On the second line, both deductibles are exhausted.

For Priya, Plan A pays 90% of ₹25,000 after its ₹5,000 deductible. Plan B applies its ₹2,000 deductible to the ₹7,500 allowed balance and pays 80% of ₹5,500.

| Line | Billed | Provider write-off | Primary pays | Secondary pays | Patient owes |
| --- | ---: | ---: | ---: | ---: | ---: |
| Aarav, CPT 29888 | ₹3,50,000 | ₹20,000 | ₹2,48,000 | ₹64,800 | ₹17,200 |
| Aarav, CPT 29881 | ₹1,00,000 | ₹10,000 | ₹72,000 | ₹16,200 | ₹1,800 |
| **Aarav total** | **₹4,50,000** | **₹30,000** | **₹3,20,000** | **₹81,000** | **₹19,000** |
| **Priya total** | **₹30,000** | **₹0** | **₹22,500** | **₹4,400** | **₹3,100** |

### Edge cases for implementation tests

| Scenario | Expected result |
| --- | --- |
| Aarav’s secondary payout limit opens at ₹50,000 | Plan A pays ₹50,000 on the first line and ₹0 on the second. Aarav owes ₹50,000 in total. |
| Aarav’s secondary payout limit opens at ₹0 | Plan A pays ₹0 and applies ₹0 deductible. Aarav owes ₹1,00,000. |
| Priya’s secondary deductible opens at ₹10,000 | Plan B applies ₹7,500 and pays ₹0. The remaining deductible is ₹2,500. Priya owes ₹7,500. |
| Priya’s PT is excluded by Plan B | Plan B pays ₹0 and applies ₹0 deductible. Priya owes ₹7,500. |
| Plan B allows only ₹5,000 on Priya’s PT line | Plan B applies its ₹2,000 deductible to ₹5,000 and pays ₹2,400. Priya owes ₹5,100. |
| Plan A excludes Priya’s PT and documents a ₹0 write-off | Plan A pays ₹0. Plan B allows ₹30,000 and its payout reaches the ₹10,000 limit. Priya owes ₹20,000. |
| The primary pays the full collectible amount | The secondary pays ₹0 and applies ₹0 deductible. |
| Billed ₹1,00,000, allowed ₹1,00,000, write-off ₹30,000, primary share 80% | Primary eligibility is ₹70,000 and primary pays ₹56,000. The patient balance is never negative. |
| A write-off is missing | Hold the line and later lines for the member. A missing write-off is not zero. |
| One active enrollment, or the employee plan is inactive on the service date | The active plan is primary and there is no secondary. |
| Overlapping active enrollments on one plan, two employee plans, or no active enrollment | Hold. No tie-break is defined. |
| A PT invoice spans two policy periods without charges per service date | Hold. |
| 90% of an eligible ₹1,000.05 is 90,004.5 paise | Round the tie up to 90,005 paise (₹900.05), then apply the payout cap. |
| The primary insurer succeeds and the secondary call times out | The primary balances change once. A retry finishes only the secondary step. |
| The same member, procedure and date arrives under a new claim identifier | Reject for reconciliation with no payment and no balance change. Different `service_id` values from the same verified issuer on both lines allow it as a legitimate repeat. |
| A new claim uses balances of a claim whose secondary call timed out | Reject until the first claim completes. |
| An insurer call returns `False` or any value other than `None` or `True` | The step fails and balances stay untouched. |
| A claim has no lines | Hold. |
| A service range has an enrollment gap, or spans two policy periods | Hold. |
| A claim is retried after finalization | Return the existing result for an identical submission and leave both balances at their post-claim values. |
| An earlier service date arrives after a later claim was finalized | Flag the claim for reconciliation before updating balances. |
| A claim lacks a required policy term or primary decision | Flag the claim for review and withhold a finalized payout. |
| Required authorization is pending | Keep the payout conditional and hold finalization. |

For implementation, keep the sample people, plans, procedure benefits, and numeric terms in mock insurer data. Test that changing patient names and swapping plan IDs preserves role-based ordering, and that changing a deductible changes the payout through the same calculation path.

### Mock payment submission

The pipeline uses read-only insurer lookups to estimate claims. When a claim is ready to finalize, callers can pass the mock insurer to `Ledger.finalize(claim_id, request, insurer=api)`. The ledger sends the same claim, line, and plan key on every attempt. If an acknowledgment is lost after a payment is recorded, retry with the same ledger, insurer instance, claim ID, and request. The insurer acknowledges the original payment and the ledger updates its balances once. Reusing a key with a changed payment is rejected. Both the ledger and mock insurer keep their records in memory for the lifetime of their instances.

## Remaining milestones

1. Done: the COB engine, ledger and mock data (`duco/cob.py`, `duco/mock_data.py`, `fixtures/mock_insurers.json`), intake without guessing, and the end-to-end pipeline from documents to a validated result (`duco/insurers.py`, `duco/handoff.py`, `duco/validate.py`, `duco/pipeline.py`).
2. Done: the resumable workflow with explicit states (`duco/workflow.py`). It pauses for a missing surgery date or an unreachable insurer, resumes when the input arrives, and re-does only what the new evidence affects.
3. Done: the payment breakdown, response to the user's message, draft letters, cost flow visual and audio briefing (`duco/outputs.py`, `duco/transcript.py`), all built from one validated result and verified against it before they are written.
4. Handwritten billing-note review and resume are documented above. Draft letters retain placeholders for sender and clinic details missing from the inputs. The workflow produces estimates only. The ledger and mock insurer support idempotent payment recording if a future workflow adds finalization.

Use a private GitHub repository and feature branches with semantic commits and pull requests into `main`.
