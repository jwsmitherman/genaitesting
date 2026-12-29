# PR #4 — responses to CodeQL and Copilot

Twelve findings. Eleven fixed in code, one tracked as a ticket. Four were
regressions I introduced in the blob-loader commit.

**Before any of this matters: the PR has merge conflicts and the pipelines are
skipped.** See the last section.

---

## The blocking one: `prompts/` is not in the PR

Copilot raised this twice at High, and it is correct — *"the PR contains no
packaged prompt/reference files"*, *"No `prompts/` assets are present in this
change"*.

The four assets are in the source tree and in the package I built, so something
is dropping them between there and the branch. The most likely cause is a
`.gitignore` rule on `dev` matching `*.json` or `*.md` — and `.gitignore` is one
of the four conflicted files, so there is a competing version in play.

Check with:

```bash
git check-ignore -v prompts/system_prompt.md prompts/med_nec_knowledge.json \
                    prompts/epcr_prompt.md  prompts/epcr_fields.json
git ls-files prompts/        # empty output = they are not tracked
```

If a rule is matching, force them in — these four are the source of truth that
gets published to blob, and losing version control on prompt text is worse than
the duplication:

```bash
git add -f prompts/
```

Without them, and with no blob container configured, preflight raises and the
service does not start — so local runs and the first deployment both fail,
exactly as Copilot describes.

I have also made that failure diagnosable instead of a bare traceback. It now
names the directory, what is in it, what was expected, and the
`git check-ignore` command to run:

```
system_prompt.md is neither in blob nor packaged at /app/prompts/system_prompt.md.
  Asset directory: /app/prompts (MISSING)
  Files present: none
  Expected: system_prompt.md, epcr_prompt.md, med_nec_knowledge.json, epcr_fields.json
  Either the prompts/ directory did not reach this checkout -- check
  `git check-ignore -v prompts/system_prompt.md` -- or configure blob with
  MED_NEC_ASSETS_ACCOUNT_URL and MED_NEC_ASSETS_CONTAINER.
```

---

## Fixed

### 1. Clear-text logging of sensitive information — CodeQL High (×7)

**Valid, mine.** Moving the event log to stdout put trip identifiers into App
Service logs and Log Analytics. `sourceSystemTripId` and `olosRequestId` are
record numbers tied to a patient — among HIPAA's 18 identifiers — and that is a
different control boundary from the database.

CodeQL's taint path is partly a false positive: no narrative, name or vitals is
logged, only identifiers and counters. The identifiers alone are the problem,
logged next to `determination`.

`evaluationId` is a UUID we generate and stays raw as the correlation key. The
rest are hashed with a per-deployment salt, so trips can still be grouped
without the ids being stored. `MED_NEC_LOG_IDENTIFIERS=true` restores raw
logging — worth Stefania's sign-off before anyone sets it.

### 2. ePCR response filtered through the TNET contract — Copilot High

**Valid, mine, worse than reported.** I applied `tnet_reply` to all three 200
returns. The ePCR body carries `tripRequestId`, `assessment`,
`documentationGaps`, `epcrMatched`, `fieldsPopulated`, `fieldsOffered` and
`fieldsWithheld` — none are TNET fields, all were dropped.

`fieldsWithheld` is the record that payment method and insurance were kept from
the model. That is the compliance artefact, and it was being discarded.

Matches Copilot's suggested changeset. ePCR now returns its own shape, and the
README says so.

### 3. Wrong trip returned when the key column is missing — Copilot High

**Valid, pre-existing, and the most serious functional finding here.** Ask for a
`tripRequestId`, and if `key_column` was unconfigured or absent from the file,
the `else` branch silently selected row 0 — an assessment for a different
patient that reads as correct.

Now refused with `key_column_not_configured` or `key_column_missing`. I also
went past the suggestion: a duplicate id returns `trip_not_unique` rather than
quietly taking the first match.

### 4. Unbounded caller-controlled delay — Copilot High

**Valid, pre-existing.** `delayMs` was clamped at zero only, so
`delayMs=600000` holds a worker for ten minutes and two requests take the
service down. Ignored now unless `MED_NEC_ALLOW_DELAY` is set, capped at 5 s
when it is.

### 5. Polynomial regex on uncontrolled data — CodeQL High (×2)

**Valid, pre-existing.** `re.sub(r"\s*\([^()]*\)\s*$", ...)` on question text
from the payload. Measured at **1,163 ms of CPU for one 40 KB field**; with two
workers that is a usable denial of service.

Replaced with a scan: 0.01 ms on the same input, verified byte-identical across
16 cases including the nested-parenthesis behaviour `[^()]*` could not match
(`"Nested (a (b) c)"` is still returned unchanged).

### 6. clinicalData replaced instead of merged — Copilot Medium

**Valid, pre-existing, and it affects determination accuracy.** `or`
short-circuits, so any content in the flat `losQuestions` list meant the
`clinicalData` blob — the answers the nurse typed — was never parsed. Both
`extract_pairs`' docstring and `merge_pairs`' ("the clinicalData answer wins")
describe a merge the code was not doing. Verified: 1 pair before, 2 after.

**Worth raising with Robert.** Narrative answers going missing from the model
input is a plausible contributor to the anchoring pattern he identified — the
model leaning on the PCS checkboxes may partly be because the typed answers
were not reaching it.

### 7. Knowledge asset missing from the ePCR prompt cache key — Copilot Medium

**Valid, mine.** `build_epcr_prompt()` renders from the knowledge file, but I
keyed its cache on the ePCR prompt and field map only. A criteria change
published to blob rebuilt the system prompt and left the ePCR prompt on the old
criteria until restart — the exact drift the version keying exists to prevent.
Matches the suggested changeset.

### 8. pandas imported but not a dependency — Copilot Medium

**Valid, mine.** I removed pandas from `requirements.txt` as batch-only, but the
ePCR CSV branch imports it, so every CSV request would have returned 422
`unparseable_csv` in the deployed service.

Rewritten on `csv.DictReader` rather than adding pandas back — reading one row
needs nothing heavier, and it keeps a ~45 MB dependency and its patch surface
out of the image.

### 9. Clarifying reason and citation not returned as top-level fields — Copilot Medium

**Valid, pre-existing — and I got this one wrong in my first pass.** I said it
was already true and guessed it was about the ePCR response. It was neither. I
should have checked the path instead of speculating.

The empty-order branch returns early and bypasses `validate()`, so it has to
satisfy the contract itself. It did not: it composed the reason, the citation
and the question into a single `clarifyingQuestion` string and returned no
top-level `clarifyingReason` or `clarifyingCitation` at all — reintroducing
exactly the composed question the separate fields were added to replace.

Now returns the question alone, both fields populated, and an indexed
`medicalNecessityQuestions` entry. Verified end to end.

### 10. Information exposure through an exception — CodeQL Medium (×7)

**Valid, pre-existing.** Exception strings carry file paths, configuration and
dependency internals, and Transport.net cannot act on any of it — the actionable
part is already in `action` and `hint`, which are strings we author.

Detail is logged with a correlation id and the id is returned, so the caller has
something exact to quote. `MED_NEC_VERBOSE_ERRORS=true` restores it inline for
integration. Most shared one code path, so one change closes several alerts.

### 11. Two stale claims in `response_shape.py` — Copilot Low (×2)

Both valid, both mine.

- The docstring said **"Seven fields, and nothing else"** while `TNET_FIELDS`
  held twelve. Corrected, with the note that eleven appear on a first
  submission and `priorEvaluationId` makes twelve on a re-evaluation.
- It claimed the detail block **"is written to blob, where it can be queried
  and reproduced"**. That was never true of this service — there is no blob
  write path. Corrected to describe what actually happens, and to say plainly
  that the detail block is not persisted.

---

## Tracked, not fixed here

### 12. Persist assessment details needed for audit and reproduction — Medium

**Agreed, and the documentation claiming otherwise is now corrected (#11).**

The `detail` block is correctly withheld from Transport.net and is what an
auditor would need to reconstruct a determination. Retaining it needs a store,
a retention period and a PHI classification with Stefania — none of which should
be improvised in this PR. **Raising it against Ticket 1 rather than closing it.**

---

## Merge conflicts — the actual blocker

Four files conflict with `dev`: `.gitignore`, `README.md`, `requirements.txt`,
`startup.sh`. All three deployment pipelines are skipped because of it
(`build-release`, `docker`, `hclappscan`).

That `dev` already has `requirements.txt`, `startup.sh` and a Docker pipeline
matters: **these need merging, not overwriting.**

- `requirements.txt` — take the union. Mine drops pandas/openpyxl/ipykernel and
  adds `azure-storage-blob` and `gunicorn`; whatever `dev` pins for the Docker
  build has to survive.
- `startup.sh` — if the Docker pipeline already defines the entrypoint, theirs
  wins and mine should go. Two competing start commands is worse than either.
- `.gitignore` — merge both, then re-check `prompts/` is not caught by a rule
  from either side. This is the likely cause of the missing assets above.
- `README.md` — straightforward content merge.

Worth a word with Angela before resolving: if her team's Docker pipeline is the
deployment path, `startup.sh` and the App Service startup-command approach in
my README are the wrong shape and should be dropped in favour of theirs.

---

## New settings

| Setting | Default | Set it when |
|---|---|---|
| `MED_NEC_REQUIRE_BLOB` | off | Production — fail startup on packaged prompts |
| `MED_NEC_LOG_IDENTIFIERS` | off | Never without compliance sign-off |
| `MED_NEC_LOG_SALT` | random per boot | Pin it to correlate across restarts |
| `MED_NEC_VERBOSE_ERRORS` | off | Integration debugging only |
| `MED_NEC_ALLOW_DELAY` | off | Timeout testing only (capped at 5 s) |
