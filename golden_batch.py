"""Score the business-reviewed golden dataset.

The regular batch samples trips from the warehouse and asks what the model
says about them. This one is different in one way that matters: every trip in
here has already been judged by the business. The file carries their decision,
their review dates and their notes alongside the payload.

So the question is not "what does the model say". It is "where does the model
disagree with people who know the answer". Everything in this script exists to
make that comparison readable.

    golden_dataset\\
      input\\     med_nec_reviews_<date>.xlsx      the business's reviewed set
      output\\    golden_scored_<stamp>.xlsx       their columns + the model's
                 blob\\<stamp>\\<tripRequestId>.json   full assessment per trip
                 tnet\\<stamp>\\<tripRequestId>.json   what would go on the wire
                 disagreements_<stamp>.csv        the rows worth reading first

batch_process.py is not touched. Everything reusable is imported from it, so
the model sees exactly what the regular batch sends and a fix there lands here
with no second edit.

Run it the same way:

    python -m uvicorn app:app --port 8000        (in med_nec_api, own window)
    python golden_batch.py                       (in batch_processing)

The input file is picked up automatically: the newest .xlsx or .csv in
golden_dataset\\input\\. Pass --input to name one.
"""
from __future__ import annotations

import argparse
import json
import re
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import httpx
import pandas as pd

HERE = Path(__file__).parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parent))

import workbook  # noqa: E402
from batch_process import patient_age, post, _pairs  # noqa: E402
from llm import parse_clinical_data  # noqa: E402
from los_questions import parse_los_questions  # noqa: E402
from response_shape import tnet_response  # noqa: E402

GOLDEN_DIR = HERE / "golden_dataset"
INPUT_DIR = GOLDEN_DIR / "input"
OUTPUT_DIR = GOLDEN_DIR / "output"


# --------------------------------------------------------------------------
# Finding the columns
#
# The review file is maintained by the business, in Excel, by hand. Column
# names drift: a space appears, a column is renamed, someone adds a year to
# the header. Hard-coding the names means the script breaks silently on the
# next version of the file, or worse, picks up the wrong column.
#
# So every column this script needs is found by pattern, the match is printed,
# and anything not found is named. Nothing is guessed from position.
# --------------------------------------------------------------------------

# The payload column is found by content, not by name: the one whose first
# non-empty value parses as a JSON object with tripLegs in it.
PAYLOAD_PATTERNS = ("requestpayload", "payload", "request_payload")
TRIP_PATTERNS = ("triprequestid", "trip_request_id", "tripid", "trip_id")
LOS_PATTERNS = ("losquestions", "los_questions", "losquestion")
TIME_PATTERNS = ("eventtimestamp", "event_timestamp", "load_timestamp",
                 "ordereddate", "requestdatetime", "created")

# The business's own decision. This is the thing being compared against, so it
# is worth a wide net and a loud failure when nothing matches.
DECISION_PATTERNS = (
    "med_nec", "mednec", "med nec", "medical_necessity", "medicalnecessity",
    "meets", "determination", "decision", "outcome", "disposition",
)

# Columns that are review context rather than a decision: dates, who did it,
# why it changed. Carried into the output untouched so a reviewer has their
# own notes beside the model's.
CONTEXT_PATTERNS = (
    "review", "appeal", "denial", "denied", "modified", "submitted",
    "change_med_nec", "criteria_date", "comment", "note", "reason",
    "payer", "insurance", "status", "auditor", "reviewer",
)


def _norm(name: Any) -> str:
    return re.sub(r"[^a-z0-9]", "", str(name).lower())


def find_column(frame: pd.DataFrame, patterns: Tuple[str, ...],
                exclude: Tuple[str, ...] = ()) -> Optional[str]:
    """First column whose normalised name contains any pattern."""
    skip = {_norm(e) for e in exclude}
    for pattern in patterns:
        needle = _norm(pattern)
        for col in frame.columns:
            norm = _norm(col)
            if norm in skip:
                continue
            if needle and needle in norm:
                return col
    return None


def find_all_columns(frame: pd.DataFrame, patterns: Tuple[str, ...],
                     exclude: Tuple[str, ...] = ()) -> List[str]:
    skip = {_norm(e) for e in exclude}
    found = []
    for col in frame.columns:
        norm = _norm(col)
        if norm in skip or col in found:
            continue
        if any(_norm(p) in norm for p in patterns if p):
            found.append(col)
    return found


def find_payload_column(frame: pd.DataFrame) -> Optional[str]:
    """The column that actually holds a trip payload.

    Named candidates are tried first, then every column is probed. The test is
    the content: a JSON object with tripLegs in it. A column called
    RequestPayload that holds something else does not pass, which is the point.
    """
    def holds_payload(col) -> bool:
        series = frame[col].dropna().astype(str)
        series = series[series.str.strip().str.startswith("{")]
        if series.empty:
            return False
        try:
            obj = json.loads(series.iloc[0])
        except Exception:
            return False
        return isinstance(obj, dict) and "tripLegs" in obj

    named = [c for c in frame.columns
             if any(_norm(p) in _norm(c) for p in PAYLOAD_PATTERNS)]
    for col in named:
        if holds_payload(col):
            return col
    for col in frame.columns:
        if col not in named and holds_payload(col):
            return col
    return None


# --------------------------------------------------------------------------
# Reading the business's decision
# --------------------------------------------------------------------------

YES = {"y", "yes", "true", "1", "meets", "met", "approved", "approve", "pass",
       "passed", "medically necessary", "necessary", "covered", "paid"}
NO = {"n", "no", "false", "0", "does not meet", "not met", "denied", "deny",
      "fail", "failed", "not medically necessary", "non-covered", "not covered",
      "unpaid"}


def read_decision(value: Any) -> Optional[bool]:
    """The business's call as a boolean, or None when they did not make one.

    None is a real answer here and is kept separate from False. A blank cell
    means nobody reviewed it; it does not mean the trip failed, and scoring it
    as a failure would invent disagreements that are not there.
    """
    if value is None:
        return None
    text = str(value).strip().lower()
    if not text or text in {"nan", "none", "n/a", "na", "-", "#n/a"}:
        return None
    if text in YES:
        return True
    if text in NO:
        return False
    # Substring, for cells with a decision and a comment in them.
    if any(t in text for t in ("does not meet", "not met", "not medically",
                               "denied", "deny")):
        return False
    if any(t in text for t in ("meets", "approved", "medically necessary")):
        return True
    return None


# --------------------------------------------------------------------------
# Loading
# --------------------------------------------------------------------------

def find_input(given: Optional[str]) -> Path:
    if given:
        path = Path(given)
        if not path.is_file():
            print(f"No such file: {path.resolve()}")
            sys.exit(1)
        return path
    INPUT_DIR.mkdir(parents=True, exist_ok=True)
    files = [p for p in INPUT_DIR.iterdir()
             if p.suffix.lower() in {".xlsx", ".xlsm", ".csv"}
             and not p.name.startswith("~$")]
    if not files:
        print(f"No .xlsx or .csv in {INPUT_DIR.resolve()}")
        print("Put the reviewed export there, or pass --input.")
        sys.exit(1)
    return max(files, key=lambda p: p.stat().st_mtime)


def load_frame(path: Path, sheet: Optional[str]) -> pd.DataFrame:
    if path.suffix.lower() == ".csv":
        return pd.read_csv(path, dtype=str, keep_default_na=False)
    # dtype=str keeps trip ids as they are written. Excel turns a long numeric
    # id into 8.4366e+06 given the chance, and the ids then match nothing.
    book = pd.read_excel(path, sheet_name=sheet or 0, dtype=str)
    if isinstance(book, dict):
        book = list(book.values())[0]
    return book.fillna("")


def report_columns(frame: pd.DataFrame, found: Dict[str, Any]) -> None:
    print(f"columns   : {len(frame.columns)}")
    for label, col in found.items():
        if isinstance(col, list):
            shown = ", ".join(str(c) for c in col[:6])
            more = f" (+{len(col) - 6} more)" if len(col) > 6 else ""
            print(f"  {label:<22}: {shown or 'none'}{more}")
        else:
            print(f"  {label:<22}: {col if col else 'NOT FOUND'}")


# --------------------------------------------------------------------------
# Preparing one row
#
# Deliberately the same shape batch_process.prepare() produces, so workbook.py
# builds from these results with no change. The extra keys this script adds
# are namespaced under "golden" and ignored by the existing workbook code.
# --------------------------------------------------------------------------

def prepare_row(row: pd.Series, cols: Dict[str, Any]) -> Dict[str, Any]:
    trip_id = str(row.get(cols["trip"], "") or "").strip()
    out: Dict[str, Any] = {
        "tripRequestId": trip_id or f"row{row.name}",
        "orderedAt": row.get(cols["time"]) if cols["time"] else None,
        "payloadCount": 1,
        "payloadVariants": 1,
    }

    # Everything the business wrote, carried through untouched. Their review is
    # the reference; nothing here reformats or interprets it.
    review = {str(c): row.get(c) for c in cols["context"]}
    decision_raw = row.get(cols["decision"]) if cols["decision"] else None
    out["golden"] = {
        "decisionColumn": cols["decision"],
        "decisionRaw": decision_raw,
        "decision": read_decision(decision_raw),
        "review": review,
    }

    raw = str(row.get(cols["payload"], "") or "").strip()
    if not raw:
        out["error"] = "no payload in this row"
        return out
    try:
        payload = json.loads(raw)
    except Exception as exc:
        out["error"] = f"payload is not valid JSON: {exc}"[:200]
        return out

    # The payload goes to the model exactly as it was logged. No
    # de-identification, for the same reason as the regular batch: a golden set
    # scored on a thinner payload than production sends is not a golden set for
    # production.
    trip = payload
    leg = (trip.get("tripLegs") or [{}])[0]

    out["patientAge"] = patient_age(leg.get("patientInfo") or {},
                                    out.get("orderedAt"))

    los_raw = str(row.get(cols["los"], "") or "").strip() if cols["los"] else ""
    los_parsed = parse_los_questions(los_raw) if los_raw else parse_los_questions(None)
    if los_raw and not los_parsed["parsed"]:
        out["losQuestionsError"] = ("LosQuestions did not parse. Most likely cut "
                                    "by the 65,535 character grid cap.")
    elif los_raw:
        try:
            leg["losQuestionSet"] = json.loads(los_raw)
        except Exception:
            pass

    out.update({
        "levelOfService": leg.get("levelOfService") or leg.get("losCategory"),
        "pickupCode": leg.get("pickupLocTypeCode"),
        "dropoffCode": leg.get("dropoffLocTypeCode"),
        "tripType": f"{leg.get('pickupLocTypeCode') or '?'} to "
                    f"{leg.get('dropoffLocTypeCode') or '?'}",
        "tripReason": trip.get("tripReason"),
        "facilityPayReason": leg.get("facilityPayReason"),
        "pairs": _pairs(leg, los_parsed),
        "losQuestions": los_parsed,
        "trip": trip,
        "scrubbed": trip,
    })
    return out


# --------------------------------------------------------------------------
# The comparison
# --------------------------------------------------------------------------

AGREE = "Agree"
MODEL_STRICTER = "Model stricter"
MODEL_LOOSER = "Model looser"
NO_REVIEW = "No business decision"
NO_MODEL = "No model result"


def compare(business: Optional[bool], model: Optional[bool]) -> str:
    """Named by direction, because the two kinds of miss are not equal.

    Model stricter: the business says it meets, the model does not. The nurse
    gets a question on a trip that was fine. Friction, and the cost is the
    requester's time.

    Model looser: the business says it does not meet, the model says it does.
    No question is asked on a trip that needed one. That is the expensive one,
    and it is the number to read first.
    """
    if business is None:
        return NO_REVIEW
    if model is None:
        return NO_MODEL
    if business == model:
        return AGREE
    return MODEL_STRICTER if business else MODEL_LOOSER


def category_verdicts(result: Dict[str, Any],
                      findings: List[Dict[str, Any]]) -> Dict[str, Dict[str, Any]]:
    """The four scored categories, using workbook.py's own scorer.

    Both steps are workbook.py's: how a finding is assigned to categories, and
    how a category's findings roll up to one verdict. Imported rather than
    reimplemented, so the golden sheet and the review workbook can never
    disagree about what a category verdict is.

    The form's own labels, from the second payload, take precedence over the
    keyword patterns where they exist. On this dataset they mostly do not --
    production payloads log losQuestions as null -- so the keywords carry it,
    which is the same thing the regular batch does with the same input.
    """
    form_categories: Dict[str, List[str]] = {}
    for pair in result.get("pairs") or []:
        if pair.get("categories"):
            key = " ".join(str(pair.get("question") or "").lower().split())
            form_categories[key] = pair["categories"]

    buckets: Dict[str, List[Dict[str, Any]]] = {
        name: [] for name, _ in workbook.SCORE_COLUMNS}
    for f in findings:
        key = " ".join(str(f.get("question") or "").lower().split())
        for name in workbook.categories_for(
                f.get("criterionId"), f.get("question"), f.get("answer"),
                f.get("evidence"), f.get("reason"), form_categories.get(key)):
            if name in buckets:
                buckets[name].append(f)
    return {name: workbook.score_category(buckets[name])
            for name, _ in workbook.SCORE_COLUMNS}


def golden_rows(results: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """One row per trip: the business's columns first, then the model's."""
    rows = []
    for r in results:
        order = (r.get("order") or {}).get("body") or {}
        od = order.get("detail") or {}
        findings = od.get("questionFindings") or []
        golden = r.get("golden") or {}

        model_meets = order.get("meetsMedicalNecessity")
        business = golden.get("decision")
        verdicts = category_verdicts(r, findings)

        row: Dict[str, Any] = {
            "Trip request id": r.get("tripRequestId"),
            "Business decision": golden.get("decisionRaw"),
            "Business meets": workbook.yes_no(business),
            "Model meets": workbook.yes_no(model_meets),
            "Comparison": compare(business, model_meets),
            "Model determination": workbook.determination_cell(od),
            "Confidence": od.get("confidence"),
        }

        for name, _ in workbook.SCORE_COLUMNS:
            row[name] = verdicts[name]["verdict"]
        for name, _ in workbook.SCORE_COLUMNS:
            row[f"{name} — evidence"] = verdicts[name]["evidence"]

        row.update({
            "Clarifying question": order.get("clarifyingQuestion"),
            "Clarifying reason": (od.get("clarification") or {}).get("reason"),
            "Citation": (od.get("clarification") or {}).get("citation"),
            "Rules cited": workbook.rules_cited(od),
            "Clinical summary": order.get("clinicalSummary"),
            "Basis": od.get("basis"),
            "Level of service": r.get("levelOfService"),
            "Trip type": workbook.trip_type_description(
                r.get("pickupCode"), r.get("dropoffCode")),
            "Modifier direction": workbook.modifier_direction(
                r.get("pickupCode"), r.get("dropoffCode")),
            "Patient age": r.get("patientAge"),
            "Questions evaluated": len(r.get("pairs") or []),
            "Findings returned": len(findings),
            "Error": r.get("error") or (r.get("order") or {}).get("error"),
        })

        # The business's own review columns last, so the sheet reads
        # left-to-right as decision, model, then their working notes.
        for key, value in (golden.get("review") or {}).items():
            row[f"[review] {key}"] = value
        rows.append(row)
    return rows


def write_outputs(results: List[Dict[str, Any]], stamp: str) -> Dict[str, Any]:
    OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
    blob_dir = OUTPUT_DIR / "blob" / stamp
    tnet_dir = OUTPUT_DIR / "tnet" / stamp
    blob_dir.mkdir(parents=True, exist_ok=True)
    tnet_dir.mkdir(parents=True, exist_ok=True)

    rows = golden_rows(results)
    frame = pd.DataFrame(rows)
    sheet_path = OUTPUT_DIR / f"golden_scored_{stamp}.xlsx"
    with pd.ExcelWriter(sheet_path, engine="openpyxl") as writer:
        frame.to_excel(writer, sheet_name="Golden", index=False)
        _format(writer.book["Golden"], frame)

    # The rows to read first. A reviewer should not have to filter the sheet to
    # find the cases the run exists to surface.
    disagreements = frame[frame["Comparison"].isin([MODEL_STRICTER, MODEL_LOOSER])]
    disagree_path = OUTPUT_DIR / f"disagreements_{stamp}.csv"
    disagreements.to_csv(disagree_path, index=False)

    for r in results:
        trip_id = str(r.get("tripRequestId") or "unknown")
        order = r.get("order") or {}
        body = order.get("body")
        if not isinstance(body, dict):
            (blob_dir / f"{trip_id}.json").write_text(json.dumps({
                "tripRequestId": trip_id,
                "error": order.get("error") or r.get("error") or "no response body",
                "golden": r.get("golden"),
            }, indent=2, default=str), encoding="utf-8")
            continue

        (tnet_dir / f"{trip_id}.json").write_text(
            json.dumps(tnet_response(body), indent=2), encoding="utf-8")

        kept = dict(body)
        kept["tripRequestId"] = trip_id
        # The business's judgement travels with the assessment. Separated from
        # it, because a blob record is the model's output and their review is
        # not part of it; together in one file, because the pair is the point.
        kept["goldenReview"] = r.get("golden")
        kept["promptCapture"] = {
            "captured": False,
            "reason": ("The service does not write the assembled prompt yet. "
                       "Gap 21; blocked on the blob writer."),
            "promptChars": ((body.get("detail") or {}).get("usage") or {}).get("promptChars"),
            "knowledgeVersion": (body.get("meta") or {}).get("knowledgeVersion"),
            "engineVersion": (body.get("meta") or {}).get("engineVersion"),
        }
        (blob_dir / f"{trip_id}.json").write_text(
            json.dumps(kept, indent=2, default=str), encoding="utf-8")

    return {"sheet": sheet_path, "disagreements": disagree_path,
            "blob": blob_dir, "tnet": tnet_dir, "frame": frame}


def _format(sheet, frame: pd.DataFrame) -> None:
    from openpyxl.styles import Alignment, Font, PatternFill
    from openpyxl.utils import get_column_letter

    header_fill = PatternFill("solid", fgColor="1F3864")
    header_font = Font(color="FFFFFF", bold=True, size=10)
    for cell in sheet[1]:
        cell.fill = header_fill
        cell.font = header_font
        cell.alignment = Alignment(vertical="center", wrap_text=True)
    sheet.row_dimensions[1].height = 34
    sheet.freeze_panes = "B2"

    compare_fill = {
        AGREE:          PatternFill("solid", fgColor="C6E0B4"),
        MODEL_STRICTER: PatternFill("solid", fgColor="FFE699"),
        MODEL_LOOSER:   PatternFill("solid", fgColor="F8CBAD"),
        NO_REVIEW:      PatternFill("solid", fgColor="EDEDED"),
        NO_MODEL:       PatternFill("solid", fgColor="EDEDED"),
    }
    wide = {"Clarifying question": 60, "Clarifying reason": 55,
            "Clinical summary": 60, "Basis": 50, "Rules cited": 34,
            "Citation": 34}

    for i, name in enumerate(frame.columns, 1):
        letter = get_column_letter(i)
        if name in wide:
            width = wide[name]
        elif name.endswith("— evidence"):
            width = 42
        elif name.startswith("[review] "):
            width = 18
        else:
            width = max(12, min(26, len(str(name)) + 4))
        sheet.column_dimensions[letter].width = width

        if name in dict(workbook.SCORE_COLUMNS):
            for row in range(2, len(frame) + 2):
                cell = sheet.cell(row=row, column=i)
                fill = workbook.VERDICT_FILL.get(cell.value)
                if fill:
                    cell.fill = fill
        if name == "Comparison":
            for row in range(2, len(frame) + 2):
                cell = sheet.cell(row=row, column=i)
                fill = compare_fill.get(cell.value)
                if fill:
                    cell.fill = fill

    for row in range(2, len(frame) + 2):
        sheet.row_dimensions[row].height = 54
        for i in range(1, len(frame.columns) + 1):
            sheet.cell(row=row, column=i).alignment = Alignment(
                vertical="top", wrap_text=True)


def report(frame: pd.DataFrame) -> None:
    counts = frame["Comparison"].value_counts().to_dict()
    judged = sum(counts.get(k, 0) for k in (AGREE, MODEL_STRICTER, MODEL_LOOSER))

    print("\n" + "=" * 66)
    print("AGAINST THE BUSINESS REVIEW")
    print("=" * 66)
    if not judged:
        print("  No trip has both a business decision and a model result.")
        print("  Check which column was read as the decision, above.")
        return

    agree = counts.get(AGREE, 0)
    print(f"  Trips with both          : {judged}")
    print(f"  Agree                    : {agree}  ({agree / judged:.0%})")
    print(f"  Model stricter           : {counts.get(MODEL_STRICTER, 0)}"
          f"   business says meets, model does not")
    print(f"  Model looser             : {counts.get(MODEL_LOOSER, 0)}"
          f"   business says no, model says meets")
    if counts.get(NO_REVIEW):
        print(f"  No business decision     : {counts[NO_REVIEW]}  (not counted)")
    if counts.get(NO_MODEL):
        print(f"  No model result          : {counts[NO_MODEL]}  (not counted)")

    looser = counts.get(MODEL_LOOSER, 0)
    if looser:
        print(f"\n  The {looser} 'model looser' row(s) are the ones to read first.")
        print("  On those, no question is asked on a trip the business says")
        print("  needed one. Model stricter costs a requester a question they")
        print("  did not need; model looser costs the determination.")

    missing_q = frame[(frame["Model meets"] == "No")
                      & (frame["Clarifying question"].isna()
                         | (frame["Clarifying question"].astype(str).str.strip() == ""))]
    if len(missing_q):
        print(f"\n  CHECK  {len(missing_q)} trip(s) do not meet and carry no")
        print("         clarifying question. Every not-met is supposed to ask.")

    no_citation = frame[(frame["Clarifying question"].astype(str).str.strip() != "")
                        & (frame["Clarifying question"].notna())
                        & (frame["Citation"].isna()
                           | (frame["Citation"].astype(str).str.strip() == ""))]
    if len(no_citation):
        print(f"\n  CHECK  {len(no_citation)} question(s) carry no citation.")


def main() -> int:
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("--input", default=None,
                   help="defaults to the newest file in golden_dataset\\input\\")
    p.add_argument("--sheet", default=None, help="sheet name, if not the first")
    p.add_argument("--decision-column", default=None,
                   help="the business's med nec column, if it is not found")
    p.add_argument("--payload-column", default=None)
    p.add_argument("--trip-column", default=None)
    p.add_argument("--base", default="http://127.0.0.1:8000")
    p.add_argument("--limit", type=int, default=0,
                   help="first N rows. 0 is every row, which is the default.")
    p.add_argument("--workers", type=int, default=2)
    p.add_argument("--timeout", type=float, default=300.0)
    p.add_argument("--dry-run", action="store_true",
                   help="read and report the columns; send nothing to the model")
    args = p.parse_args()

    path = find_input(args.input)
    frame = load_frame(path, args.sheet)
    print(f"input     : {path.name}")
    print(f"rows      : {len(frame)}")

    payload_col = args.payload_column or find_payload_column(frame)
    trip_col = args.trip_column or find_column(frame, TRIP_PATTERNS)
    decision_col = args.decision_column or find_column(
        frame, DECISION_PATTERNS, exclude=(payload_col or "", trip_col or ""))
    los_col = find_column(frame, LOS_PATTERNS, exclude=(payload_col or "",))
    time_col = find_column(frame, TIME_PATTERNS)
    context_cols = find_all_columns(
        frame, CONTEXT_PATTERNS,
        exclude=tuple(c for c in (payload_col, trip_col, decision_col,
                                  los_col, time_col) if c))

    cols = {"payload": payload_col, "trip": trip_col, "decision": decision_col,
            "los": los_col, "time": time_col, "context": context_cols}
    report_columns(frame, {
        "payload": payload_col, "trip id": trip_col,
        "business decision": decision_col, "LosQuestions": los_col,
        "timestamp": time_col, "review context": context_cols,
    })

    if not payload_col:
        print("\nFAIL   No column in this file holds a trip payload.")
        print("       Looked for a JSON object with tripLegs in it, in every")
        print("       column. Name one with --payload-column if it is there.")
        return 1
    if not trip_col:
        print("\nFAIL   No trip id column. Name one with --trip-column.")
        return 1

    if not decision_col:
        print("\nCHECK  No business decision column matched.")
        print("       The run will still score every trip, but there is nothing")
        print("       to compare against and the Comparison column will read")
        print("       'No business decision' on every row.")
        print("       Name it with --decision-column once you know which it is.")
        print(f"       Columns in this file: "
              f"{', '.join(str(c) for c in frame.columns[:25])}")
    else:
        decided = frame[decision_col].map(read_decision)
        yes, no = int((decided == True).sum()), int((decided == False).sum())
        blank = int(decided.isna().sum())
        print(f"\n  {decision_col}: {yes} meets, {no} does not meet, "
              f"{blank} blank or unreadable")
        if not yes and not no:
            print("     CHECK  Nothing in that column reads as a decision.")
            print("            Sample values: "
                  + ", ".join(repr(v) for v in frame[decision_col].head(5)))
        if blank:
            print("     Blank rows are scored but not compared. A blank means")
            print("     nobody reviewed it, not that the trip failed.")

    if args.limit:
        frame = frame.head(args.limit)
        print(f"\n  limited to the first {len(frame)} row(s)")

    print("\nreading payloads...")
    prepared = [prepare_row(frame.iloc[i], cols) for i in range(len(frame))]
    broken = [r for r in prepared if r.get("error")]
    print(f"  ready           : {len(prepared) - len(broken)}")
    print(f"  unreadable      : {len(broken)}")
    for r in broken[:5]:
        print(f"     {r['tripRequestId']}: {r['error']}")

    los_parsed = [r for r in prepared
                  if (r.get("losQuestions") or {}).get("parsed")]
    if los_parsed:
        ticked = sum(r["losQuestions"]["counts"]["answered"] for r in los_parsed)
        print(f"  LosQuestions    : {len(los_parsed)} trip(s), {ticked} ticked box(es)")
    else:
        print("  LosQuestions    : none in this export. Trips are assessed on")
        print("                    the request payload alone, which is what the")
        print("                    logged production payloads carry.")

    results = prepared
    if args.dry_run:
        print("\nDry run. Columns read, nothing sent.")
        return 0

    sendable = [r for r in prepared if not r.get("error")]
    print(f"\nsending {len(sendable)} trip(s) to {args.base}")
    try:
        health = httpx.get(f"{args.base}/healthz", timeout=10).json()
        print(f"service   : {health.get('status')}  engine {health.get('engineVersion')}")
    except Exception as exc:
        print(f"\nFAIL   the service is not running at {args.base}")
        print(f"       {type(exc).__name__}: {exc}")
        print("       Start it first, in its own window, from med_nec_api:")
        print("           python -m uvicorn app:app --port 8000")
        return 1

    client = httpx.Client(base_url=args.base, timeout=args.timeout)
    index = {r["tripRequestId"]: r for r in prepared}
    started = time.perf_counter()

    def work(prep):
        prep = dict(prep)
        prep["order"] = post(client, "/v1/medical-necessity/evaluate",
                             prep["scrubbed"])
        return prep

    with ThreadPoolExecutor(max_workers=args.workers) as pool:
        for i, full in enumerate(pool.map(work, sendable), 1):
            index[full["tripRequestId"]] = full
            order = (full.get("order") or {}).get("body") or {}
            state = ((order.get("detail") or {}).get("determination")
                     or (full.get("order") or {}).get("error") or "")
            business = (full.get("golden") or {}).get("decision")
            mark = compare(business, order.get("meetsMedicalNecessity"))
            flag = "  <-- " + mark if mark in (MODEL_STRICTER, MODEL_LOOSER) else ""
            print(f"  [{i}/{len(sendable)}] {full['tripRequestId']:<12} "
                  f"{str(state)[:24]:<24} "
                  f"{(full.get('order') or {}).get('ms', 0):>6} ms{flag}")
    results = list(index.values())
    print(f"\nelapsed   : {time.perf_counter() - started:.1f}s")

    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    out = write_outputs(results, stamp)
    print(f"\nsheet     : {out['sheet'].resolve()}")
    print(f"disagree  : {out['disagreements'].resolve()}")
    print(f"blob      : {out['blob'].resolve()}")
    print(f"tnet      : {out['tnet'].resolve()}")
    report(out["frame"])

    print("\n  These files carry patient identifiers. OneDrive, not a repo.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
