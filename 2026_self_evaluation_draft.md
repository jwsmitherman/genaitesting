# 2026 Performance Review — Self Evaluation Draft

Josh Smitherman · Review period ending 12/31/2026

Paste each block below into the matching Workday field. Text is written to go in
as-is; square brackets mark the places only you can fill in.

---

## Competencies

### Innovation

*Rating: [yours to set]*

This year I designed and built GMR's AI medical necessity service — an LLM evaluation of
non-emergent ground ambulance transport orders against CMS criteria at order entry, so a
documentation gap gets caught while the requester is still on the form rather than months
later in billing. Where the problem had no known shape, I built the instrumentation to find
it: a batch harness running production payloads end to end, and a golden dataset comparing
the model's determinations against RCM's own reviews. That comparison surfaced something
nobody had articulated — the business applies a stricter bed-confinement standard than the
CMS manual text states, which explains a whole class of disagreements and is now a specific
question to the SMEs rather than a mystery. I also reworked the output twice on feedback,
replacing numeric scores with plain-English categories, because adoption depends on a nurse
understanding the result.

### Communication

*Rating: [yours to set]*

I adapted the same material for very different audiences: a detailed as-built document for
the clinical and business owner, a simplified compliance deck for the programme stakeholder,
API contract documentation for the Transport.net developers, and plain-language framing for
legal review. When three separate design documents described three different behaviours for
what the nurse sees on screen, I read them against each other and produced a one-page
comparison naming the contradictions, so the team could decide rather than discover the
conflict mid-build. I write to be acted on — leading with what changed and what it means, and
flagging disagreements in the material rather than smoothing them over.

### Patient Customer Service

*Rating: [yours to set]*

My work isn't patient-facing, so I treat the clinicians and requesters who use it as the
customer and the patient's experience as what the design has to protect. The service never
tells a nurse a transport "does not meet" or "will be denied" — I built a validator that
rejects that language outright, because that text lands on a clinician's screen mid-shift and
a verdict there is both wrong and unhelpful. When criteria aren't documented, it returns one
specific question about the patient's condition with the governing rule behind it, and asks
once rather than looping, so the requester has a path forward instead of a dead end. The
reason for catching this at order entry is that the patient gets the right level of transport
the first time.

### Ownership

*Rating: [yours to set]*

I own the AI medical necessity service end to end — service, prompts, knowledge base, batch
testing, documentation — and I measure it rather than assert it works. I built the batch
harness and golden dataset so determinations could be checked against RCM's reviews trip by
trip, and I report where the model disagrees, including where it's wrong. I keep a live gap
list in the as-built rather than presenting the work as finished: 25 open items, each with
what's blocking it. When I find my own errors I correct them in writing — I told the team the
order form didn't ask about isolation, found that it does, and corrected it rather than
letting it stand.

### One Team

*Rating: [yours to set]*

This project touches more groups than anything I've worked on: Transport.net development,
product, clinical and business ownership, RCM, compliance, legal and IT architecture. I've
changed the build on their input rather than defending my version — the clarifying question's
structure has been reworked twice, each time because someone closer to the end user was
right. On the golden dataset I deliberately didn't interpret RCM's findings myself; their
notes could be read two ways, and guessing would have baked my assumption into the baseline,
so I set up a line-by-line review with the reviewers who made the original determinations.

### Vigilance

*Rating: [yours to set]*

This system handles PHI and makes assertions that touch billing, so I've treated both as
things to get right before they're convenient. Production payloads stay out of every
repository, identifiers are scrubbed from any example that leaves the environment, only the
scored output table is exposed to the analytics workspace rather than the raw source carrying
patient identifiers, and payment method and insurance are withheld from the model so a
coverage signal cannot influence a clinical determination. I raised the change-control
question for prompts before being asked — a one-line prompt edit can change every
determination in production, and the current versioning doesn't capture it. I engaged
compliance and legal early rather than at approval time.

---

## Supporting Documents — Employee Summary

This year I designed and built GMR's AI medical necessity service, which evaluates
non-emergent ground ambulance transport orders against CMS criteria at the point of order
entry. The problem it solves is timing: a documentation gap that surfaces in billing months
after the transport can't be fixed, while the same gap caught on the order form can be. The
service reads the full order, returns a determination and a clinical summary in plain
English, and where criteria aren't documented it asks the requester one specific question
about the patient's condition with the governing rule behind it.

Much of the year went into proving it rather than building it. I built a batch harness that
runs production payloads end to end, and a golden dataset that compares the model's
determinations against RCM's completed reviews trip by trip, so disagreements can be read and
classified rather than debated. That comparison is what moved the project from a
demonstration to something a clinical team can evaluate — including surfacing that the
business applies a stricter bed-confinement standard than the CMS manual text states, which
accounts for a class of disagreements nobody had identified.

Alongside this I carried the PCIS identity resolution work — the approximate name matching
evaluation, the dedup race condition analysis, and the sponsor identity spike — [plus the
DESR benefits pipeline, the CTI audit scorecard, and the courier invoice audit. Adjust to
match what actually landed in the review period.]

The service is in development with the pilot scoped for MUSC, and the remaining work is more
governance than code: prompt change control, environment promotion, and compliance review.
I've documented what's open rather than deferring it — the as-built carries a live gap list
with what blocks each item and who owns it. [Add a line on what you're targeting in 2027.]

---

## Before you submit

**Ratings.** Not set above — I don't know GMR's scale or how your manager calibrates it.

**Where the evidence is strongest.** Vigilance and Ownership. Put your best detail there.

**Patient Customer Service is the hardest fit** for your role. The draft reframes it around
design decisions that protect the clinician and the patient rather than claiming direct
patient contact, which is the honest version.

**The first half of the year is thin here.** These drafts draw mostly on the medical necessity
work. The PCIS identity resolution work, the DESR benefits pipeline, the CTI audit scorecard
and the courier invoice audit aren't represented, and some belong in Innovation and
Ownership. Add a line or two from earlier in the year.

**Verify the specifics.** Numbers and dates in these drafts (the 25-item gap list, the two
reworks of the clarifying question) came from this year's working notes. Check them against
the record before they go into a performance document.

## Attachments

**Attach the as-built document.** It's the strongest single artifact — architecture, workflow,
payload contracts, and the gap list — and it was produced on request for the clinical and
business owner. The three-document comparison is a good second if you want evidence of the
cross-functional work.

**Do not attach anything carrying real payloads.** The as-built's appendix is fine; those
examples are synthetic and the real trip IDs and facility details were scrubbed. But the
batch review workbooks, the blob records, and anything from `actual_payloads` hold patient
identifiers, and a Workday record is not where those belong.
