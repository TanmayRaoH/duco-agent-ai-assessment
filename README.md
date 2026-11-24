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
2. For the primary plan, use the covered allowed amount as its eligible amount. For the secondary plan, calculate the collectible balance as billed charges minus the primary payment and any documented provider write-off. Under this mock residual-payment rule, secondary eligibility is the smaller of that balance and the secondary plan's own covered allowed amount. If the primary excludes a line, the secondary may still cover its collectible balance when the secondary policy covers the service. Use the write-off from adjudication or the mock provider contract. Require review when the collectible balance cannot be determined. A zero collectible balance uses no secondary deductible and produces no secondary payment.
3. Use integer paise and round each insurer’s calculated payment to the nearest paise, with half-paise ties rounded up, before applying the payout cap. Per line, billed charges must equal the provider write-off plus both insurer payments and the patient’s final balance.
4. Require member eligibility, policy terms, and primary adjudication data for a finalized secondary decision. Missing or contradictory data triggers review. A prospective estimate can use a simulated primary decision and must show its assumptions. Priya’s aggregate line may be estimated under the mock PT benefit, with code and unit confirmation required for a finalized decision.
5. Resolve authorization per plan and procedure from the insurer responses. In the demo fixtures, both insurers require authorization for Aarav’s two surgery codes and neither requires it for the PT benefit. Show the surgery estimate conditional on approval and report the current status as pending. A required authorization that is pending or whose status is unknown holds the affected claim for review before finalization. A confirmed denial requires the insurer's adjudication and any associated patient-liability terms before finalization.
6. Track deductible and payout limit balances by member, plan, and policy period. Apply claims in service-date order and use the supplied line order for ties within a claim. Retain the order recorded by the insurer for claims already adjudicated on the same date. When an earlier claim arrives after a later one has been finalized, flag it for reconciliation before changing balances. On policy-period changes, use the opening balances for that period. Split an invoice across periods only when charges can be attributed to the corresponding service dates. Estimates use a snapshot and leave balances untouched. Finalized claims record their result and balance changes atomically under a stable claim identifier. An identical retry returns the recorded result. A changed submission under the same identifier requires reconciliation.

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
| A claim is retried after finalization | Return the existing result for an identical submission and leave both balances at their post-claim values. |
| An earlier service date arrives after a later claim was finalized | Flag the claim for reconciliation before updating balances. |
| A claim lacks a required policy term or primary decision | Flag the claim for review and withhold a finalized payout. |
| Required authorization is pending | Keep the payout conditional and hold finalization. |

For implementation, keep the sample people, plans, procedure benefits, and numeric terms in mock insurer data. Test that changing patient names and swapping plan IDs preserves role-based ordering, and that changing a deductible changes the payout through the same calculation path.

## Remaining milestones

1. Model both insurers with explicit mock terms for allowed charges, deductibles, coinsurance, secondary coordination, benefit limits and prior authorization. Validate payment conservation and claim sequencing.
2. Add agent state transitions for evidence review, tool retries, coverage lookup and financial validation. Halt affected claims when required evidence or policy terms are missing.
3. Generate insurer-specific draft letters, a cost flow visualization and a plain-language audio briefing from the validated results.

Use a private GitHub repository and feature branches with semantic commits and pull requests into `main`.
