# ADO — two consolidated tickets

Replaces the 30-ticket breakdown. Dave asked for "one story with a bunch of
bullet points" and Mukund for "one single line item in ADO" — this is that,
split along the only line that matters: **Ticket 1 ships the service, Ticket 2
makes it right.** They run in parallel and have different owners.

---

# TICKET 1 — Deploy the medical necessity API to Azure

**Type:** User Story
**Area:** Transport.net / AI Engineering
**Sprint:** 28 Dec – 8 Jan (1 Jan holiday)
**Owner:** Josh Carter
**Contributors:** Angela Perez, Ruben, Allison, Matthew, Danny, Maddie
**Estimate:** 13 points

## Description

Stand up the medical necessity assessment API in Azure so Transport.net can
call it from order entry. The service is written and runs locally against
Azure AI Foundry; this ticket is everything between that and a production
endpoint Transport.net can integrate with.

Dev is fully provisioned apart from the app service. Production approval is
blocked pending TAC in the first week of January, so the ticket carries dev and
pre-prod to done and holds production behind that gate.

## Acceptance criteria

**Code and repository**
- [ ] Service code pushed to the Transport.net repo — app, prompt construction,
      validation, asset loader, wire contract, level-of-service parsing
- [ ] Batch scoring, golden dataset and sub-category analysis excluded; they
      pull real trip payloads and are evaluation tooling, not deployable code
- [ ] No real payloads, PCR narratives or patient identifiers in any commit;
      `.gitignore` covers the folders they land in
- [ ] `requirements.txt` restricted to what the service imports (pandas,
      openpyxl and ipykernel removed)

**App Service**
- [ ] Linux Python app created in the dev resource group — Linux, not Windows,
      because the runtime is Python
- [ ] Startup command set to `startup.sh` (gunicorn + uvicorn worker, 2
      workers, 180s timeout)
- [ ] App Settings populated from `.env.example`; confirm with Angela that the
      list matches her team's convention
- [ ] `/healthz` returns 200 with engine, prompt and knowledge versions

**Managed identity and access**
- [ ] User-assigned managed identity assigned to the app service
- [ ] `Cognitive Services User` on the Foundry resource — model inference
- [ ] `Storage Blob Data Reader` on the prompts container — read only. The
      identity that serves determinations must not be able to rewrite the
      criteria it serves them against.
- [ ] Confirmed working without any API key present. Key auth is disabled on
      purpose; there are no secrets in the configuration at all.
- [ ] Josh has not configured managed identity before — Angela's team has a
      standard and an open story; pair on this rather than inventing a second
      pattern

**Prompts and reference files from blob**
- [ ] Container created and populated with `system_prompt.md`,
      `epcr_prompt.md`, `med_nec_knowledge.json`, `epcr_fields.json`
- [ ] Service reads them from blob at runtime; the packaged copies remain the
      dev fallback only
- [ ] A configured-but-unreachable container fails startup rather than falling
      back — serving a stale prompt to someone who believes they changed it is
      the failure this prevents
- [ ] Prompt changes in production go through storage with their own approval,
      not through a code release. Developer holds read access only.

**Integration**
- [ ] Transport.net calls the dev endpoint end to end from order entry
- [ ] Twelve-field response contract confirmed with Ruben and Allison:
      `clarifyingQuestion` is the question text alone;
      `medicalNecessityQuestions` is a JSON object keyed `"1"`, `"2"`, `"3"`
      with entry 1 matching the asked question; `vitals` reports only what is
      written in the request
- [ ] Re-evaluation path tested — a prior evaluation with no answer is a
      resubmission, not a re-evaluation
- [ ] Kyle has what he needs to test

**Architecture and compliance**
- [ ] Architecture review with Matthew and Danny
- [ ] Maddie's approval recorded
- [ ] As-built document, including the guardrails section, shared with Stefania
- [ ] Secrets/configuration list handed to Angela — the answer is that there
      are none, and that is worth stating explicitly rather than leaving her to
      discover it

**Production — blocked, do not start**
- [ ] TAC approval (first week of January)
- [ ] Production subscription and resource group
- [ ] Deploy and verify

## Notes

- Jennifer Garrett is on PTO until the new year; Gary Higginson is covering
  product questions.
- Josh is building against pre-prod. The dev resource group is ready apart from
  the app service itself.

---

# TICKET 2 — Tune and validate medical necessity determinations

**Type:** User Story
**Area:** Transport.net / AI Engineering
**Sprint:** 28 Dec – 8 Jan, continuing
**Owner:** Josh Carter
**Contributors:** Robert, Michelle Hightop, Kelly, Dave Lyons, Vic
**Estimate:** 13 points

## Description

Improve what the service concludes and prove it against human review. Ticket 1
ships a working endpoint; this ticket is about whether its determinations hold
up — and about the part Dave considers the actual product.

The framing comes straight from the 23 Dec review. Roughly 200 of 1,003
contested trips are already being flipped to yes on appeal through a manual
process. Automating that recovery is worth doing, but Dave was explicit that it
is not the value: *"that's not the real value… how can we switch a no to a
yes"* — catching the trips at order entry, before they are ever denied.

Robert joined ~10 Dec as clinical/RCM SME, bringing 15 years of hospital and
health-system leadership including case management and RCM.

## Acceptance criteria

**The core product question**
- [ ] For each of the three PCS check boxes, the service asks *why* — Dave:
      *"the only question that we need to answer is why can't you sit in a
      wheelchair during transport?"* and *"we need a why on those three"*
- [ ] Baseline measured: a search of column O for "upright" returns ~352 of
      1,003 trips, of which ~290 were still no or blank on appeal. That gap is
      the target.
- [ ] Order-entry capture prioritised over appeal automation

**Fix anchoring**
- [ ] Address the pattern Robert identified: the model anchors on the three PCS
      check boxes matching the CMS standard and overstates what the PCR
      narrative actually supports
- [ ] Target the measured gap — 27% agreement on `bed_confined` against 74% on
      `assist_dependent_transfers`
- [ ] Re-score after the prompt change and compare against the same baseline
- [ ] Review the sub-category taxonomy with Robert: `bed_confined` (399) and
      `assist_dependent_transfers` (279) total 678 of 854 mobility trips, which
      suggests double-counting, since the taxonomy defines assist-dependent as
      applying *without* a bed-confined statement

**Questions back to the nurse**
- [ ] Questions shortened — current ones are too long to be answered at order
      entry
- [ ] **The service never suggests its own answer.** It asks what is missing and
      stops. Compliance was explicit: *"we can't guide a nurse to answer a
      question that we've guided them to."* This is a hard constraint, not a
      tuning preference — the alternative is coaching the record rather than
      documenting the patient.
- [ ] Outstanding questions ordered by how much each would change the
      determination

**Data and scope**
- [ ] Flag ED-origin trips — Dave: *"ED versus everything else… a very
      important distinction"*
- [ ] Vic to pull full-year data back to 2025, widening the sample beyond the
      current 1,003 MUSC / Emory / NYU trips
- [ ] Dave wants "Medicare question 10" in the payload explained — what it
      asks, where it lands, whether the service uses it
- [ ] Payload content relevant to medical necessity extracted to its own field
      (done), vitals extracted to their own field (done)

**Validation**
- [ ] Review cycles with Robert on the re-scored output
- [ ] Michelle and Kelly's RCM review compared against service output
- [ ] Account for the base rate when reading agreement figures: Michelle only
      reviews escalated cases, so "model looser" is structurally
      over-represented. The signal is variation *between* sub-categories, not
      the absolute level — this has misled readings of the numbers already.
- [ ] Agreement tracked per sub-category across prompt versions, which is what
      `promptVersion` on the response is for

**Shared artefacts**
- [ ] One landing spot agreed for scored output, analysis and review
      workbooks — currently scattered
- [ ] Pilot order confirmed: MUSC first, then Emory. NYU is slowed by New York
      State AI rules.

## Notes

- Only the scored table `med_nec_genie` is attached to the Genie space, never
  `temp_tnet_tripmaster` — the raw source carries patient identifiers.
- Payment method and insurance are deliberately withheld from the ePCR model.
- Notebooks operate read-only, no table writes.
- Analysis runs on the full dataset, no sampling.
