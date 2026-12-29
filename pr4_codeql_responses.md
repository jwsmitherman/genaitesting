# PR #4 — how to clear the CodeQL alerts

## First: replying does not clear anything

The "Reply…" box posts a comment and leaves the alert open. The failing check
only clears when you click **Dismiss alert** on each one and choose a reason.
Put the text below in the dismissal comment box, not the reply box.

There are only **two** distinct issues. Every thread you see is one or the
other. Match it by the alert title.

---

# TYPE 1 — "Clear-text logging of sensitive information"

**Severity:** High · **How many:** 1 alert (it lists ~7 paths inside it)
**Where:** app.py, the `log.info("MEDNEC_EVAL" ...)` line

### What it's claiming
That patient data gets written to the log in readable form.

### Is it real?
No. Every patient-linked identifier is hashed before it reaches the log, and
the event never contains a name, address, narrative or vitals in the first
place — only identifiers and counters. CodeQL can't tell the hashing happened,
because the data starts at the request and it doesn't recognise the hashing
step as a sanitiser.

### What to do
Click **Dismiss alert** → choose **False positive** → paste:

> Identifiers in this event are hashed before logging, and the event contains
> no names, addresses, narrative or vitals at any point — only identifiers and
> counters. The one value left readable is a UUID the service generates for
> correlation, which is not derived from patient data. CodeQL flags it because
> the event originates from the request and it does not recognise the hashing
> as a sanitiser. The setting that would log identifiers unhashed is off by
> default and is not enabled in any environment.

---

# TYPE 2 — "Information exposure through an exception"

**Severity:** Medium · **How many:** 6 alerts
**Where:** app.py, six places — every line containing `safe_detail(...)`

These are the six. Dismiss each one the same way:

| # | Roughly where | The line shows |
|---|---|---|
| 1 | the shared error responder | `"detail": safe_detail(detail)` |
| 2 | health endpoint | `body["modelImportError"] = safe_detail(...)` |
| 3 | engine probe | `"error": safe_detail(LLM_IMPORT_ERROR)` |
| 4 | engine probe, exception branch | `"error": safe_detail(f"{type(exc)...}")` |
| 5 | criteria endpoint | `return {"error": safe_detail(...)}` |
| 6 | ePCR fields endpoint | `return {"error": safe_detail(...)}` |

### What it's claiming
That an exception's text — stack trace, file paths, internals — gets returned
to whoever called the API.

### Is it real?
No. The exception text goes to the service log against a correlation id, and
only that id is returned. The caller gets something like "Reference
041e301b29d6. The detail is in the service log." CodeQL flags it because an
exception goes into the helper and a string comes back out; it can't tell the
string is a generated id rather than the exception.

### What to do
On each of the six: **Dismiss alert** → **False positive** → paste:

> The exception text is written to the service log against a correlation id,
> and only that id is returned to the caller. No stack trace, file path or
> dependency detail reaches the response — what the caller can act on is in
> the action and hint fields, which we author rather than lift from the
> exception. CodeQL flags it because the exception goes into the helper and a
> string comes back out; it cannot tell that the string is a generated
> reference. The setting that returns detail inline is for integration
> debugging, is off by default, and is not enabled in any environment.

---

## After dismissing

CodeQL should go green. If the check still shows as failing, re-run it from
the Checks tab — it does not always re-evaluate on dismissal alone.

**The merge is still blocked by the four file conflicts**, not by these
alerts. Clearing CodeQL will not start the three skipped pipelines.
