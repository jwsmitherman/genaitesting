# PR #4 — Copilot comments, one by one

10 comments across your 8 screenshots. These are Copilot review comments, so
**Reply + Resolve conversation** is the right action here (unlike the CodeQL
alerts, which need Dismiss).

**7 of the 10 are real bugs that need a code change.** Those are marked
NEEDS FIX — reply, then commit, then resolve. 3 can be resolved on the reply
alone.

---

## 1 — README.md 109-112 · "Provide local prompt assets or revise the fallback contract" (High)

**What it said:** The README documents `prompts/` as the local fallback, but
the change set contains no `prompts/` files, so with blob unset the service
can't load any asset and startup fails.

**Copilot has the facts right but the conclusion backwards — do not add the
files.** The prompts are deliberately excluded from the repo; blob is the only
source. What was wrong was the README still describing a local fallback, and
the code still permitting one.

> **Reply:**
> The missing `prompts/` files are intentional, not an oversight — the prompt
> and reference files are sourced from blob so that a prompt change is a
> storage change with its own approval rather than a code release, and the
> developer holds read access only in production.
>
> You're right that the documentation and the code disagreed with that. Fixed
> by making blob the required source rather than an optional one: a missing
> container, a missing asset or an unreachable container now all fail at
> startup with a message naming the cause, instead of falling back to files
> that were never meant to be there. The README no longer describes a packaged
> fallback, and `prompts/` is gitignored.

**FIXED** — blob required by default; no packaged fallback

---

## 2 — llm.py 1200-1201 · "Require evidence citations for positive determinations" (High)

**What it said:** The validator only requires a citation when a clarifying
question is present. A positive determination reaches `if not question: reason
= citation = None` and is accepted with the citation cleared, contradicting the
guardrail that every determination carries its citation.

**Partly right — worth saying so rather than just agreeing.** The
`clarifying*` fields are the citation *for the question being asked*, so
nulling them on a positive determination is correct, not a bug. But the real
gap it's pointing at is true: nothing stops a "meets" coming back with an
empty `criteriaDocumented`, i.e. a positive determination resting on nothing.

> **Reply:**
> Half of this is by design and half is a real gap.
>
> `clarifyingReason` and `clarifyingCitation` are the reason and citation for
> the clarifying question specifically. A positive determination has no
> question, so nulling them is correct — the supporting citations for a
> positive determination live in `detail.criteriaDocumented[].citation`, and
> the prompt requires each one to quote its evidence verbatim.
>
> The gap you've found is that the validator never checks that. A "meets" with
> an empty `criteriaDocumented` would pass today. Adding that check: a positive
> determination must carry at least one documented criterion with a citation.

**NEEDS FIX** — validator check on positive determinations

---

## 3 — README.md 161-164 · "Add the missing .env.example setup file" (Medium)

**What it said:** `.env.example` is referenced by the setup command but is not
in the change set, so the documented first step fails.

**Valid** — unlike #1, this file *should* be in the repo. The ignore rule for
`.env` is catching `.env.example`.

> **Reply:**
> Correct — the ignore rule for `.env` is catching `.env.example`, which does
> belong in the repo. Narrowing the rule and adding the file. It now carries
> placeholders for both blob auth options.

**NEEDS FIX** — narrow the gitignore rule, add `.env.example`

---

## 4 — README.md 73-76 · "Clarify that stdout logs omit full audit details" (Medium)

**What it said:** `write_event` emits only selected metadata, not the full
envelope or the detail block. Saying the full record goes to stdout could lead
operators to rely on audit data that isn't recoverable from Log Analytics.

**Valid. My wording was wrong.**

> **Reply:**
> You're right, that sentence is wrong. `write_event` emits selected metadata —
> identifiers, counters, timings — not the envelope and not the detail block
> with the per-question findings and citations. Taking the suggested wording.
> The detail block genuinely is not persisted anywhere today; that gap is
> tracked separately.

**Accept the suggested changeset** (the one-line README edit).

---

## 5 — app.py 204-207 · "Require a stable salt for cross-worker pseudonyms" (Medium)

**What it said:** With `MED_NEC_LOG_SALT` unset, each gunicorn worker generates
its own random salt and every restart generates new ones, so the same trip
can't be grouped across workers or deployments — despite the comment promising
a per-deployment pseudonym.

**Valid, and mine.** Two workers means two salts, so the grouping I claimed
doesn't work.

> **Reply:**
> Correct — with two workers the same trip hashes two different ways, so the
> comment promising a per-deployment pseudonym is wrong as written. Making the
> salt required when identifier hashing is active, so it's a deliberate
> deployment setting rather than a per-process accident, and correcting the
> comment.

**NEEDS FIX** — require an explicit salt rather than defaulting to random

---

## 6 — app.py 743-746 · "Include clarifyingQuestion in the ePCR response" (Medium)

**What it said:** `validate_epcr()` returns `clarifyingQuestion`, but the ePCR
response body never copies it, so the endpoint always drops the crew-facing
question even when the model supplies one.

**Valid.**

> **Reply:**
> Confirmed — the field is produced and then dropped. Taking the suggested
> change.

**Accept the suggested changeset.**

---

## 7 — llm.py 1079-1082 · "Preserve zero-valued vitals" (Medium)

**What it said:** `entry.get("value") or ""` treats numeric zero as missing, so
valid vitals such as `painScore: 0` are dropped from the response.

**Valid, and clinically it matters** — a pain score of 0 is a finding, not a
blank.

> **Reply:**
> Confirmed, and worth fixing beyond the type bug: a pain score of 0 or a
> GCS component of 0 is a real measurement, and dropping it makes the record
> look like nothing was assessed. Taking the suggested change.

**Accept the suggested changeset.**

---

## 8 — llm.py 1130-1132 · "Reject non-string clarifying questions" (Medium)

**What it said:** The validator only normalises blank strings. Any other truthy
JSON type — an object or a list — is accepted as `clarifyingQuestion` and
returned, violating the documented string-or-null contract.

**Valid.** The validator exists to stop exactly this reaching Transport.net.

> **Reply:**
> Correct — the validator's whole job is to keep malformed model output off the
> wire, and a non-string question walks straight through. Taking the suggested
> change.

**Accept the suggested changeset.**

---

## 9 — llm.py 1290-1293 · "Handle empty orders through reevaluation logic" (Medium)

**What it said:** The hard-coded empty-order return runs before `clarification`
is considered, so `/reevaluate` on an order with no extracted pairs ignores the
requester's answer and asks the same question again.

**Valid, and it's a loop the design explicitly rules out** — the requester is
meant to be asked once.

> **Reply:**
> Correct. This branch runs before the clarification argument is looked at, so
> a re-evaluation on an order with no pairs discards the answer and re-asks —
> the loop the ask-once rule exists to prevent. Taking the suggested guard so
> an answered order routes through the normal path.

**Accept the suggested changeset.**

---

## 10 — startup.sh 7-10 · "Limit concurrent synchronous model calls" (Medium)

**What it said:** The handlers call the synchronous Anthropic client from
regular `def` FastAPI endpoints, so Starlette runs them in a thread pool —
`UvicornWorker` does not make them async. Each worker can issue many
simultaneous Foundry calls, not the event-loop concurrency the sizing comment
assumes, which can exhaust model quota or memory.

**Valid, and my comment is the thing that's wrong.** Confirmed the handlers are
`def`, not `async def`.

> **Reply:**
> You're right and the rationale in that comment is wrong. The handlers are
> `def`, so Starlette runs them in its thread pool and each worker can have
> many Foundry calls in flight — concurrency is bounded by the thread pool, not
> by the event loop. Adding an explicit concurrency limit and correcting the
> comment.
>
> Worth flagging for Angela: this interacts with the Foundry TPM limits
> (80K on the sonnet deployment). An unbounded thread pool across two workers
> can exceed that under load, which would surface as throttling rather than as
> an error we handle.

**NEEDS FIX** — explicit concurrency cap

---

## Summary

| # | File | Action |
|---|---|---|
| 1 | README / prompts | Done: blob now required, no fallback |
| 2 | llm.py validator | Fix: require a cited criterion on "meets" |
| 3 | README / .env.example | Fix: narrow gitignore, add the file |
| 4 | README stdout wording | Accept suggestion |
| 5 | app.py log salt | Fix: require explicit salt |
| 6 | app.py ePCR | Accept suggestion |
| 7 | llm.py vitals | Accept suggestion |
| 8 | llm.py validator | Accept suggestion |
| 9 | llm.py empty order | Accept suggestion |
| 10 | startup.sh | Fix: concurrency cap |

Five are one-click "Commit suggestion". #1 is done. The remaining four (#2,
#5, #10, and the gitignore half of #3) I can write — say the word.
