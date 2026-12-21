# US 120155 — OLOS > BUSINESS SPIKE > Perform Testing with Production Payloads

Status update for Azure DevOps. Section 1 pastes into **Discussion**. Section 2
is edits to the ticket body — the Description and AC2 assert something that is
no longer true and should be corrected rather than left standing.

---

## 1. Discussion comment

**Status 12/21 — spike substantially complete, scope extended**

### Done

- **AC1** — 1,003 production payloads processed end to end, against a target of
  50. An earlier 50-trip Q1 batch ran first and is superseded by this.
- **AC3** — every trip returns determination, clinical summary, basis,
  confidence, per-question findings, tokens and latency. All present in the
  review workbook and in the full assessment record.
- **AC4** — payload field coverage documented. Key finding: `TripLeg.LosQuestions`
  is null on production payloads; the clinical content arrives as flattened text
  in `clinicalData`. The question tree *does* record answers where present
  (172 ticked boxes, 34 trips with free text, zero template-only across the Q1
  sample), and it does ask about isolation. Separately, the SSMS 65,535-character
  grid cap was silently truncating the largest payloads — longest observed is
  95,027 characters. Extraction now chunks across six columns and reassembles.
- **AC5** — ePCR and RCM joined on `TNET_TripRequestId`. Per-trip comparison of
  the model's determination against the business review is produced, with
  disagreements split by direction.
- **AC6** — failures logged with reason; errored and no-result rows are now
  distinguished, since conflating them blanked the diagnostic columns on exactly
  the rows that mattered.
- **Dependency resolved** — the extracts now cover matching trip ids.

### In flight

- **Sub-category analysis.** The four scored categories are too coarse to act on,
  so each is now broken into the clinical reason behind it (bed confinement,
  stretcher-only, paralysis, oxygen regulation, cardiac monitoring, and so on),
  with frequency and agreement rate per sub-category. The taxonomy is seeded from
  the knowledge file's existing concepts; sub-categories the data forces that the
  knowledge file does not describe are flagged as new.
- **Taxonomy review with Robert G**, then **golden dataset certification with
  Michelle and Kelly**. That is the SME validation this spike was gating.

### Findings for the readiness recommendation (AC7)

- Disagreement is heavily one-directional: the model says meets where the
  business says does not. On bed confinement, 273 of 399 trips carrying that
  evidence. Base rate needs checking before this is read as an error rate —
  Michelle only reviews escalated cases, which enriches the set for business-no.
- Root cause identified on the largest class: the business applies a stricter
  third element of bed confinement — "unable to safely sit and maintain an
  upright position" — than MBPM Ch. 10 §10.2.1 states, which reads "unable to sit
  in a chair or wheelchair." Where an order states all three CMS elements the
  model reads it as meeting. This is a knowledge-base gap, not a reasoning
  failure, and is the open question for the SME session.

---

## 2. Edits to the ticket body

### Description — remove this line

> Payloads are de-identified before any call is made.

De-identification was removed deliberately, after Angela confirmed the
DB-logged payload is identical to what the UI sends. A batch scored on a
thinner payload than production sends is not measuring production.
`deidentify.py` is deleted.

Suggested replacement:

> Payloads are sent exactly as logged, matching what the Transport.net UI
> submits, so the batch measures the same input the live service will receive.
> Handling controls are documented in the findings.

### AC2 — replace

Currently:

> 2. De-identification report shows no unclassified fields and no identifier
>    reaching the model.

Replace with:

> 2. Payloads are sent to the model exactly as logged, matching what the UI
>    submits. Handling controls documented: production payloads excluded from
>    all repositories, identifiers scrubbed from any shared example, only the
>    scored output exposed to the analytics workspace, and payment method and
>    insurance withheld from the model.

Leaving AC2 as written asserts a control that is not in place, on a ticket
compliance may read.

### AC5 — confirm intent before marking done

> 5. ePCR matched on TNET_TripRequestId, scored, agreement rate reported,
>    disagreements listed.

Marked done above on the RCM side. If "scored" meant the ePCR narrative
independently assessed and compared as its own determination — rather than
joined as context — that part may still be open.

---

## Before posting

- Overall agreement rate is not stated above because it has not been computed
  across the full set; only per sub-category. Add it or leave it to AC7.
- The 273/399 bed confinement figure is from the current sub-category run. Check
  it against the sheet before it goes into a ticket.
- Consider whether the sub-category work belongs here or as its own story. It is
  past the original scope of this spike, and splitting it keeps this one closable.
