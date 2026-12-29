# PR #4 — CodeQL replies

## Clear-text logging of sensitive information (High)

> Every patient-linked identifier is hashed before it reaches the log. The
> event carries only identifiers and counters — no narrative, name, address or
> vitals at any point — and the one identifier left in the clear is a UUID the
> service generates for correlation, which is not derived from patient data.
>
> CodeQL flags this because the event originates from the request and it does
> not recognise the hashing step as a sanitiser.
>
> This holds on the default configuration. There is a setting that would log
> identifiers unhashed, but it is off by default, documented as needing
> compliance sign-off, and is not set in any environment.
>
> Dismissing as a false positive.

## Information exposure through an exception (Medium ×4)

> The exception text is written to the service log against a correlation id,
> and only that id is returned to the caller. No stack trace, file path or
> dependency detail reaches the response. What the caller can act on is in the
> action and hint fields, which we author rather than lift from the exception.
>
> CodeQL flags this because the exception goes into the helper and a string
> comes back out; it cannot tell that the string is a generated reference
> rather than the exception itself.
>
> This holds on the default configuration. There is a setting that returns the
> detail inline for integration debugging, but it is off by default and not
> set in any environment.
>
> Dismissing as a false positive.
