# Golden dataset

Trips the business has already reviewed for medical necessity. The regular
batch asks what the model says about a sample of trips. This one asks where
the model disagrees with people who know the answer.

    input\     med_nec_reviews_<date>.xlsx      the reviewed export
    output\    golden_scored_<stamp>.xlsx       their columns beside the model's
               disagreements_<stamp>.csv        only the rows that disagree
               blob\<stamp>\<trip>.json         full assessment + their review
               tnet\<stamp>\<trip>.json         what would go on the wire

## Running it

The service has to be up first, in its own window, from `med_nec_api`:

    python -m uvicorn app:app --port 8000

Then, from `batch_processing`:

    python golden_batch.py

It picks up the newest file in `input\` on its own. Every row is scored; there
is no sampling. `--limit 10` for a quick check, `--dry-run` to see which
columns it found without sending anything.

## Columns

The file is maintained by hand, so column names drift. Nothing is hard-coded
and nothing is read by position. The payload column is found by content — the
one whose values parse as JSON with `tripLegs` in them — and the rest by
pattern. Every match is printed at the top of the run. Read that first.

If the business decision column is not found, the run says so and scores every
trip anyway, with `Comparison` reading "No business decision" throughout. Name
it with `--decision-column` once you know which it is.

A blank decision means nobody reviewed that trip. It is scored but not
compared. Blank is not the same as "does not meet", and counting it as one
would invent disagreements that are not there.

## Reading the output

`Comparison` is the column that matters, and it names the direction:

- **Agree** — the model and the business reached the same answer.
- **Model stricter** — business says it meets, the model does not. A requester
  gets a question on a trip that was fine. The cost is their time.
- **Model looser** — business says it does not meet, the model says it does.
  No question is asked on a trip that needed one. This is the expensive one.
  Read these first.

The four category verdicts, the evidence behind each, the clarifying question,
its reason and its citation are all on the same row, so a disagreement can be
read without opening anything else. The business's own review columns are
carried through unchanged, prefixed `[review]`, at the right-hand end.

## Scoring

Category assignment and category verdicts are `workbook.py`'s own functions,
imported. The golden sheet and the review workbook cannot disagree about what
a verdict means, because they run the same code.

Production payloads log `losQuestions` as null and put the answers in the
`clinicalData` string, so there is usually no second payload here and the
categories come from the keyword patterns. That is the same input the regular
batch works from on the same trips.

## These files hold patient identifiers

The payload goes to the model as it was logged, with nothing stripped, for the
same reason as the regular batch: a golden set scored on a thinner payload
than production sends is not a golden set for production.

So `input\` and `output\` are the same class of folder as `actual_payloads\`.
OneDrive, not a repo.
