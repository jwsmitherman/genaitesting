# PR #4 — CodeQL replies

## Clear-text logging of sensitive information (High) — dismiss

The flag is gone, so the path no longer runs through a bypass. It now runs
through the real hashing step, and what it is pointing at is the
`meetsMedicalNecessity` value — a true/false.

> **Dismiss alert → False positive → paste:**
>
> Every patient-linked identifier in this event is hashed before it is logged,
> with no bypass. What CodeQL is tracking to the log is the
> `meetsMedicalNecessity` value, which is a true/false, and the determination
> label beside it. Neither identifies anyone: the trip and request identifiers
> they sit next to are hashed with a per-deployment salt, so a log line cannot
> be tied back to a patient or a trip without that salt.
>
> The event has never contained a name, address, narrative or vital sign. What
> it holds is identifiers, which are hashed, and counters, which are what the
> latency and agreement monitoring reads.
>
> CodeQL flags it because the field name looks medical and the value reaches
> the log unchanged; the hashing step only rewrites the identifier fields,
> which is the intent.
>
> The earlier version of this alert was correct and was fixed in this branch —
> there was a setting that returned the event unhashed, and the path ran
> straight through it. That setting has been removed.

---

## Information exposure through an exception (Medium ×6) — dismiss

> **Dismiss alert → False positive → paste:**
>
> The exception text is written to the service log against a correlation id
> and only that id is returned to the caller. No stack trace, file path or
> dependency detail reaches the response — what the caller can act on is in
> the action and hint fields, which we author rather than lift from the
> exception. CodeQL flags it because the exception goes into the helper and a
> string comes back out; it cannot tell the string is a generated reference.
>
> The setting that returns detail inline is for integration debugging, is off
> by default, and is not enabled in any environment.

---

Worth noting in the PR when you dismiss: the High was a real finding on the
previous commit and was fixed, not dismissed. The dismissal applies only to
the version after the bypass was removed.
