"""Score the business-reviewed golden dataset.

The regular batch samples trips from the warehouse and asks what the model
says about them. This one is different in one way that matters: every trip in
here has already been judged by the business. The file carries their decision,
their review notes and their dates alongside the payload.

So the question is not "what does the model say". It is "where does the model
disagree with people who know the answer".

THE OUTPUT IS YOUR FILE WITH COLUMNS ADDED.

Every column of the input is copied through in its original order, with its
original header text and its original cell values and number formats. The 37
LLM columns are appended on the right, each named llm_*. Nothing is renamed,
reordered, reformatted or dropped, so the output opens as the sheet you sent
in with more columns on the end:

    your columns (N)  +  llm_* columns (37)  =  N + 37

The run prints that arithmetic so the total is checkable at a glance.

    golden_dataset\\
      input\\     med_nec_reviews_<date>.xlsx      the reviewed export
      output\\    golden_scored_<stamp>.xlsx       your sheet + llm_* columns
                 disagreements_<stamp>.xlsx       same shape, disagreeing rows
                 blob\\<stamp>\\<trip>.json          full assessment per trip
                 tnet\\<stamp>\\<trip>.json          what would go on the wire

batch_process.py and workbook.py are not touched. Everything reusable is
imported from them, so the model sees exactly what the regular batch sends and
a category verdict here means the same as a category verdict there.

Run:

    python -m uvicorn app:app --port 8000        (in med_nec_api, own window)
    python golden_batch.py                       (in batch_processing)
"""
from __future__ import annotations

import argparse
import json
import re
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from copy import copy
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import httpx
from openpyxl import Workbook, load_workbook
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter

HERE = Path(__file__).parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parent))

import workbook as wb  # noqa: E402
from batch_process import patient_age, post, _pairs  # noqa: E402
from los_questions import parse_los_questions  # noqa: E402
from response_shape import tnet_response  # noqa: E402

GOLDEN_DIR = HERE / "golden_dataset"
INPUT_DIR = GOLDEN_DIR / "input"
OUTPUT_DIR = GOLDEN_DIR / "output"


# ==========================================================================
# The appended columns. Exactly these, in this order, always.
#
# Fixed rather than derived, so the output has the same shape on every run and
# a sheet from this week lines up with one from last week. A column with
# nothing to put in it is written empty; it is not left out.
#
# All 37 are prefixed llm_ so they sort together, never collide with a column
# of yours, and can be deleted in one sweep.
# ==========================================================================

LLM_COLUMNS: List[str] = [
    # The answer, and how it compares with the business's own
    "llm_meets_medical_necessity",
    "llm_determination",
    "llm_confidence",
    "llm_business_decision_read_as",
    "llm_comparison",

    # The four scored categories, each with the evidence behind it
    "llm_mobility",
    "llm_mobility_evidence",
    "llm_level_of_consciousness",
    "llm_level_of_consciousness_evidence",
    "llm_medical_monitoring",
    "llm_medical_monitoring_evidence",
    "llm_isolation_precautions",
    "llm_isolation_precautions_evidence",

    # What would go back to the requester
    "llm_clarifying_question",
    "llm_clarifying_reason",
    "llm_clarifying_citation",

    # The reasoning, and what it rests on
    "llm_clinical_summary",
    "llm_basis",
    "llm_rules_cited",
    "llm_criteria_documented",
    "llm_criteria_documented_count",
    "llm_exclusions_triggered",
    "llm_exclusions_count",

    # What the model was given and what it said about it
    "llm_questions_and_answers",
    "llm_questions_evaluated",
    "llm_findings_returned",
    "llm_form_chars",

    # Attributes read off the payload, not judgements
    "llm_level_of_service",
    "llm_trip_type",
    "llm_modifier_direction",
    "llm_patient_age",

    # Provenance, so a row can be traced back to its call and its blob record
    "llm_evaluation_id",
    "llm_assessed_at_utc",
    "llm_model",
    "llm_total_tokens",
    "llm_processing_ms",

    # Empty on a good row. The reason on a bad one.
    "llm_error",
]

# Columns whose cells get a verdict colour, and the comparison column.
VERDICT_COLUMNS = ("llm_mobility", "llm_level_of_consciousness",
                   "llm_medical_monitoring", "llm_isolation_precautions")

AGREE = "Agree"
MODEL_STRICTER = "Model stricter"
MODEL_LOOSER = "Model looser"
NO_REVIEW = "No business decision"
NO_MODEL = "No model result"

COMPARE_FILL = {
    AGREE:          PatternFill("solid", fgColor="C6E0B4"),
    MODEL_STRICTER: PatternFill("solid", fgColor="FFE699"),
    MODEL_LOOSER:   PatternFill("solid", fgColor="F8CBAD"),
    NO_REVIEW:      PatternFill("solid", fgColor="EDEDED"),
    NO_MODEL:       PatternFill("solid", fgColor="EDEDED"),
}

WIDE = {
    "llm_trip_type": 30,
    "llm_clarifying_question": 60, "llm_clarifying_reason": 55,
    "llm_clinical_summary": 60, "llm_basis": 50, "llm_rules_cited": 34,
    "llm_clarifying_citation": 34, "llm_questions_and_answers": 70,
    "llm_criteria_documented": 40, "llm_exclusions_triggered": 40,
}


# ==========================================================================
# Finding the columns
#
# The review file is maintained by hand, in Excel. Column names drift, headers
# repeat, and a block of them appears twice with underscores and again with
# spaces. So nothing is read by position and nothing is hard-coded: every
# column is found by pattern or by content, and every match is printed.
# ==========================================================================

PAYLOAD_PATTERNS = ("requestpayload", "payload")
TRIP_PATTERNS = ("triprequestid", "trip_request_id", "tripnumber", "tripid")
LOS_PATTERNS = ("losquestions", "los_questions")
TIME_PATTERNS = ("eventtimestamp", "dateofservice", "date_of_service",
                 "daterecieved", "datereceived", "created")

# The business's own med nec decision. Ordered best first: an exact-ish
# "Medical Necessity (Yes/No)" beats a loose "med nec" hit, which would
# otherwise land on Change_Med_Nec_Criteria_Date.
DECISION_PATTERNS = (
    "medicalnecessityyesno", "medicalnecessity", "mednecmet", "mednecessity",
    "mednec", "meetsmednec", "determination", "disposition",
)

# A decision column is never a date, a count or a flag about one.
DECISION_EXCLUDE = ("date", "timestamp", "criteria", "change", "modified",
                    "created", "response", "review", "appeal", "denial")


def _norm(name: Any) -> str:
    return re.sub(r"[^a-z0-9]", "", str(name or "").lower())


def find_header(headers: List[str], patterns: Tuple[str, ...],
                forbid: Tuple[str, ...] = (),
                used: Tuple[int, ...] = ()) -> Optional[int]:
    """Index of the first header matching a pattern, best pattern first."""
    for pattern in patterns:
        needle = _norm(pattern)
        for i, h in enumerate(headers):
            if i in used:
                continue
            norm = _norm(h)
            if not needle or needle not in norm:
                continue
            if any(_norm(f) in norm for f in forbid):
                continue
            return i
    return None


def find_payload_header(headers: List[str], rows: List[List[Any]]) -> Optional[int]:
    """The column that actually holds a trip payload.

    Found by content: the first column whose first non-empty value parses as a
    JSON object with tripLegs in it. Named candidates are probed first. A
    column called RequestPayload that holds something else does not pass,
    which is the point.
    """
    def holds_payload(i: int) -> bool:
        for row in rows:
            value = row[i] if i < len(row) else None
            text = str(value or "").strip()
            if not text:
                continue
            if not text.startswith("{"):
                return False
            try:
                obj = json.loads(text)
            except Exception:
                return False
            return isinstance(obj, dict) and "tripLegs" in obj
        return False

    named = [i for i, h in enumerate(headers)
             if any(p in _norm(h) for p in PAYLOAD_PATTERNS)]
    for i in named:
        if holds_payload(i):
            return i
    for i in range(len(headers)):
        if i not in named and holds_payload(i):
            return i
    return None


# ==========================================================================
# Reading the business's decision
# ==========================================================================

YES = {"y", "yes", "true", "1", "meets", "met", "approved", "approve", "pass",
       "passed", "medically necessary", "necessary", "covered", "paid",
       "mn", "yes - mn", "yes-mn"}
NO = {"n", "no", "false", "0", "does not meet", "not met", "denied", "deny",
      "fail", "failed", "not medically necessary", "non-covered",
      "not covered", "unpaid", "no - not mn", "not mn"}


def read_decision(value: Any) -> Optional[bool]:
    """The business's call as a boolean, or None when they did not make one.

    None is a real answer and stays separate from False. A blank cell means
    nobody reviewed that trip; it does not mean the trip failed, and scoring it
    as a failure would invent disagreements that are not there.
    """
    if value is None:
        return None
    text = " ".join(str(value).strip().lower().split())
    if not text or text in {"nan", "none", "n/a", "na", "-", "#n/a", "tbd"}:
        return None
    if text in YES:
        return True
    if text in NO:
        return False
    if any(t in text for t in ("does not meet", "not met", "not medically",
                               "denied", "deny", "non-covered")):
        return False
    if any(t in text for t in ("meets", "approved", "medically necessary")):
        return True
    return None


def compare(business: Optional[bool], model: Optional[bool]) -> str:
    """Named by direction, because the two kinds of miss are not equal.

    Model stricter: the business says it meets, the model does not. A requester
    gets a question on a trip that was fine. The cost is their time.

    Model looser: the business says it does not meet, the model says it does.
    No question is asked on a trip that needed one. That is the expensive one.
    """
    if business is None:
        return NO_REVIEW
    if model is None:
        return NO_MODEL
    if business == model:
        return AGREE
    return MODEL_STRICTER if business else MODEL_LOOSER


# ==========================================================================
# Loading
# ==========================================================================

def find_input(given: Optional[str]) -> Path:
    if given:
        path = Path(given)
        if not path.is_file():
            print(f"No such file: {path.resolve()}")
            sys.exit(1)
        return path
    INPUT_DIR.mkdir(parents=True, exist_ok=True)
    files = [p for p in INPUT_DIR.iterdir()
             if p.suffix.lower() in {".xlsx", ".xlsm"}
             and not p.name.startswith("~$")]
    if not files:
        print(f"No .xlsx in {INPUT_DIR.resolve()}")
        print("Put the reviewed export there, or pass --input.")
        sys.exit(1)
    return max(files, key=lambda p: p.stat().st_mtime)


def pick_sheet(book, given: Optional[str]) -> Any:
    """The named sheet, or the one that holds the payloads.

    These workbooks carry a Sheet1 with a column list pasted into it. Taking
    the first sheet would score that. So the sheet with the most rows that has
    a payload-shaped column wins, and the choice is printed.
    """
    if given:
        if given not in book.sheetnames:
            print(f"No sheet named {given!r}. Sheets: {', '.join(book.sheetnames)}")
            sys.exit(1)
        return book[given]
    best, best_rows = None, -1
    for name in book.sheetnames:
        sheet = book[name]
        if sheet.max_row < 2:
            continue
        headers = [c.value for c in sheet[1]]
        probe = [[c.value for c in row] for row in
                 sheet.iter_rows(min_row=2, max_row=min(sheet.max_row, 6))]
        if find_payload_header(headers, probe) is not None and sheet.max_row > best_rows:
            best, best_rows = sheet, sheet.max_row
    return best or book[book.sheetnames[0]]


def read_sheet(sheet, formulas=None) -> Tuple[List[str], List[List[Any]], List[List[Any]]]:
    """Header text, cell values, and the cells themselves.

    The cell objects are kept so the output can carry each value's original
    number format across. A date that displays as 06/18/2026 in your file
    displays the same in the output; it is not turned into a string or a
    serial number on the way through.

    `formulas` is the same sheet read a second time without data_only. A
    formula column is read here as the value Excel last calculated and stored.
    If the file was written by a tool rather than saved from Excel, there is no
    stored value and the cell reads empty -- so the formula text is used
    instead, and the column carries something rather than silently blanking.
    """
    rows = list(sheet.iter_rows(min_row=1, max_row=sheet.max_row))
    headers = [c.value for c in rows[0]]
    # Trailing all-empty header cells: Excel pads. Drop them, but only from
    # the end, so no real column is lost.
    while headers and (headers[-1] is None or str(headers[-1]).strip() == ""):
        headers.pop()
    width = len(headers)
    cells = [list(r)[:width] for r in rows[1:]]
    values = [[c.value for c in r] for r in cells]

    if formulas is not None:
        raw = list(formulas.iter_rows(min_row=2, max_row=formulas.max_row))
        for i, row in enumerate(values):
            if i >= len(raw):
                break
            source = list(raw[i])[:width]
            for j, value in enumerate(row):
                if value is None and j < len(source):
                    other = source[j].value
                    if isinstance(other, str) and other.startswith("="):
                        row[j] = other
    # A blank header in the middle of the sheet stays blank. str(None) would
    # write the word "None" into your header row, which is not what is there.
    return ["" if h is None else str(h) for h in headers], values, cells


# ==========================================================================
# Preparing one row
# ==========================================================================

def prepare_row(values: List[Any], idx: Dict[str, Optional[int]],
                row_no: int) -> Dict[str, Any]:
    def at(key: str) -> Any:
        i = idx.get(key)
        return values[i] if i is not None and i < len(values) else None

    trip_id = str(at("trip") or "").strip()
    out: Dict[str, Any] = {
        "rowNumber": row_no,
        "tripRequestId": trip_id or f"row{row_no}",
        "orderedAt": at("time"),
        "payloadCount": 1,
        "payloadVariants": 1,
        "golden": {"decisionRaw": at("decision"),
                   "decision": read_decision(at("decision"))},
    }

    raw = str(at("payload") or "").strip()
    if not raw:
        out["error"] = "no payload in this row"
        return out
    try:
        payload = json.loads(raw)
    except Exception as exc:
        out["error"] = f"payload is not valid JSON: {exc}"[:200]
        return out

    # The payload goes to the model as it was logged, with nothing stripped,
    # for the same reason as the regular batch: a golden set scored on a
    # thinner payload than production sends is not a golden set for production.
    trip = payload
    leg = (trip.get("tripLegs") or [{}])[0]
    out["patientAge"] = patient_age(leg.get("patientInfo") or {}, out["orderedAt"])

    los_raw = str(at("los") or "").strip()
    los_parsed = parse_los_questions(los_raw or None)
    if los_raw and not los_parsed["parsed"]:
        out["losQuestionsError"] = ("LosQuestions did not parse. Most likely "
                                    "cut by the 65,535 character grid cap.")
    elif los_raw:
        try:
            leg["losQuestionSet"] = json.loads(los_raw)
        except Exception:
            pass

    out.update({
        "levelOfService": leg.get("levelOfService") or leg.get("losCategory"),
        "pickupCode": leg.get("pickupLocTypeCode"),
        "dropoffCode": leg.get("dropoffLocTypeCode"),
        "tripReason": trip.get("tripReason"),
        "facilityPayReason": leg.get("facilityPayReason"),
        "pairs": _pairs(leg, los_parsed),
        "losQuestions": los_parsed,
        "trip": trip,
        "scrubbed": trip,
    })
    return out


# ==========================================================================
# The appended values
# ==========================================================================

def category_verdicts(result: Dict[str, Any],
                      findings: List[Dict[str, Any]]) -> Dict[str, Dict[str, Any]]:
    """The four scored categories, using workbook.py's own two steps.

    How a finding is assigned to categories, and how a category's findings roll
    up to one verdict, are both workbook.py's. Imported rather than
    reimplemented, so this sheet and the review workbook can never disagree
    about what a verdict means.
    """
    form_categories: Dict[str, List[str]] = {}
    for pair in result.get("pairs") or []:
        if pair.get("categories"):
            key = " ".join(str(pair.get("question") or "").lower().split())
            form_categories[key] = pair["categories"]

    buckets: Dict[str, List[Dict[str, Any]]] = {n: [] for n, _ in wb.SCORE_COLUMNS}
    for f in findings:
        key = " ".join(str(f.get("question") or "").lower().split())
        for name in wb.categories_for(
                f.get("criterionId"), f.get("question"), f.get("answer"),
                f.get("evidence"), f.get("reason"), form_categories.get(key)):
            if name in buckets:
                buckets[name].append(f)
    return {n: wb.score_category(buckets[n]) for n, _ in wb.SCORE_COLUMNS}


def _listing(entries: List[Dict[str, Any]], *keys: str, limit: int = 6) -> str:
    out = []
    for e in entries[:limit]:
        parts = [str(e.get(k)) for k in keys if e.get(k)]
        if parts:
            out.append(" — ".join(parts))
    if len(entries) > limit:
        out.append(f"(+{len(entries) - limit} more)")
    return "\n".join(out)


def llm_values(r: Dict[str, Any]) -> Dict[str, Any]:
    """The 37 appended cells for one row. Every key in LLM_COLUMNS, always."""
    order = (r.get("order") or {}).get("body") or {}
    od = order.get("detail") or {}
    meta = order.get("meta") or {}
    usage = od.get("usage") or {}
    findings = od.get("questionFindings") or []
    clar = od.get("clarification") or {}
    golden = r.get("golden") or {}

    model_meets = order.get("meetsMedicalNecessity")
    business = golden.get("decision")

    # Blank and "Not addressed" are different answers, and workbook.py already
    # draws the line here: a call that never came back has nothing to show, so
    # its category cells stay empty and the reason goes in llm_error. A call
    # that came back with no findings is a thin order, and that reads
    # "Not addressed" -- which is what score_category([]) returns.
    errored = bool(r.get("error") or (r.get("order") or {}).get("error"))
    if errored:
        v = {n: {"verdict": None, "evidence": ""} for n, _ in wb.SCORE_COLUMNS}
    else:
        v = category_verdicts(r, findings)

    error = r.get("error") or (r.get("order") or {}).get("error") or ""
    if r.get("losQuestionsError"):
        error = (error + " | " if error else "") + r["losQuestionsError"]

    return {
        "llm_meets_medical_necessity": wb.yes_no(model_meets),
        "llm_determination": wb.determination_cell(od),
        "llm_confidence": od.get("confidence"),
        "llm_business_decision_read_as": wb.yes_no(business),
        "llm_comparison": compare(business, model_meets),

        "llm_mobility": v["Mobility"]["verdict"],
        "llm_mobility_evidence": v["Mobility"]["evidence"],
        "llm_level_of_consciousness": v["Level of consciousness"]["verdict"],
        "llm_level_of_consciousness_evidence": v["Level of consciousness"]["evidence"],
        "llm_medical_monitoring": v["Medical monitoring"]["verdict"],
        "llm_medical_monitoring_evidence": v["Medical monitoring"]["evidence"],
        "llm_isolation_precautions": v["Isolation precautions"]["verdict"],
        "llm_isolation_precautions_evidence": v["Isolation precautions"]["evidence"],

        "llm_clarifying_question": order.get("clarifyingQuestion"),
        "llm_clarifying_reason": clar.get("reason"),
        "llm_clarifying_citation": clar.get("citation"),

        "llm_clinical_summary": order.get("clinicalSummary"),
        "llm_basis": od.get("basis"),
        "llm_rules_cited": wb.rules_cited(od),
        "llm_criteria_documented": _listing(
            od.get("criteriaDocumented") or [], "criterionId", "evidence"),
        "llm_criteria_documented_count": len(od.get("criteriaDocumented") or []),
        "llm_exclusions_triggered": _listing(
            od.get("exclusionsTriggered") or [], "exclusionId", "statement"),
        "llm_exclusions_count": len(od.get("exclusionsTriggered") or []),

        "llm_questions_and_answers": wb.qa_cell(r, findings),
        "llm_questions_evaluated": len(r.get("pairs") or []),
        "llm_findings_returned": len(findings),
        "llm_form_chars": len(wb.form_cell(r.get("scrubbed") or {})),

        "llm_level_of_service": r.get("levelOfService"),
        # The words, not the code pair. Mod_1 and Mod_2 in your own columns
        # already carry the codes, so repeating them here adds nothing.
        "llm_trip_type": wb.trip_type_description(
            r.get("pickupCode"), r.get("dropoffCode")),
        "llm_modifier_direction": wb.modifier_direction(
            r.get("pickupCode"), r.get("dropoffCode")),
        "llm_patient_age": r.get("patientAge"),

        "llm_evaluation_id": order.get("evaluationId"),
        "llm_assessed_at_utc": order.get("assessedAtUtc"),
        "llm_model": usage.get("model") or meta.get("model"),
        "llm_total_tokens": meta.get("totalTokens"),
        "llm_processing_ms": meta.get("processingMs") or (r.get("order") or {}).get("ms"),
        "llm_error": error,
    }


# ==========================================================================
# Writing
# ==========================================================================

def write_sheet(path: Path, headers: List[str], cells: List[List[Any]],
                values: List[List[Any]], appended: List[Dict[str, Any]],
                names: List[str], keep: Optional[List[int]] = None,
                title: str = "Golden") -> None:
    """Your sheet, copied cell for cell, with the llm_ columns on the end.

    Values and number formats are carried across from the source cells, so
    dates stay dates and the sheet opens looking like the one that went in.
    Headers are written as the original text, including repeats: no renaming,
    no .1 suffixes, no reordering.
    """
    out = Workbook()
    sheet = out.active
    sheet.title = title

    for i, h in enumerate(headers, 1):
        sheet.cell(row=1, column=i, value=h)
    for j, name in enumerate(names, len(headers) + 1):
        sheet.cell(row=1, column=j, value=name)

    rows = range(len(cells)) if keep is None else keep
    for out_row, src in enumerate(rows, 2):
        row_values = values[src]
        for i, cell in enumerate(cells[src], 1):
            value = row_values[i - 1] if i - 1 < len(row_values) else cell.value
            new = sheet.cell(row=out_row, column=i, value=value)
            if cell.number_format and cell.number_format != "General":
                new.number_format = cell.number_format
        extra = appended[src]
        for j, name in enumerate(LLM_COLUMNS, len(headers) + 1):
            value = extra.get(name)
            if isinstance(value, (dict, list)):
                value = json.dumps(value)
            sheet.cell(row=out_row, column=j, value=value)

    _format(sheet, headers, names)
    out.save(path)


def _format(sheet, headers: List[str], names: List[str]) -> None:
    """Light touch: the original columns are left alone.

    Only the appended block is styled, so a column of yours keeps whatever
    width and look it had. The header row is banded in two colours to show
    where your columns stop and the model's start.
    """
    yours = PatternFill("solid", fgColor="44546A")
    mine = PatternFill("solid", fgColor="1F3864")
    head_font = Font(color="FFFFFF", bold=True, size=10)

    for i in range(1, len(headers) + len(names) + 1):
        cell = sheet.cell(row=1, column=i)
        cell.fill = yours if i <= len(headers) else mine
        cell.font = head_font
        cell.alignment = Alignment(vertical="center", wrap_text=True)
    sheet.row_dimensions[1].height = 32
    sheet.freeze_panes = sheet.cell(row=2, column=1)

    # Keyed by the canonical name, not the written one, so a suffixed column
    # still gets its width and its colour.
    index = {name: len(headers) + 1 + k for k, name in enumerate(LLM_COLUMNS)}
    for name, col in index.items():
        letter = get_column_letter(col)
        if name in WIDE:
            width = WIDE[name]
        elif name.endswith("_evidence"):
            width = 40
        else:
            width = max(14, min(26, len(name) + 3))
        sheet.column_dimensions[letter].width = width
        for row in range(2, sheet.max_row + 1):
            sheet.cell(row=row, column=col).alignment = Alignment(
                vertical="top", wrap_text=True)

    for name in VERDICT_COLUMNS:
        col = index[name]
        for row in range(2, sheet.max_row + 1):
            cell = sheet.cell(row=row, column=col)
            fill = wb.VERDICT_FILL.get(cell.value)
            if fill:
                cell.fill = fill
    col = index["llm_comparison"]
    for row in range(2, sheet.max_row + 1):
        cell = sheet.cell(row=row, column=col)
        fill = COMPARE_FILL.get(cell.value)
        if fill:
            cell.fill = fill


def write_json(results: List[Dict[str, Any]], stamp: str) -> Tuple[Path, Path]:
    blob_dir = OUTPUT_DIR / "blob" / stamp
    tnet_dir = OUTPUT_DIR / "tnet" / stamp
    blob_dir.mkdir(parents=True, exist_ok=True)
    tnet_dir.mkdir(parents=True, exist_ok=True)

    for r in results:
        trip_id = str(r.get("tripRequestId") or "unknown")
        order = r.get("order") or {}
        body = order.get("body")
        if not isinstance(body, dict):
            (blob_dir / f"{trip_id}.json").write_text(json.dumps({
                "tripRequestId": trip_id,
                "error": order.get("error") or r.get("error") or "no response body",
                "goldenReview": r.get("golden"),
            }, indent=2, default=str), encoding="utf-8")
            continue

        (tnet_dir / f"{trip_id}.json").write_text(
            json.dumps(tnet_response(body), indent=2), encoding="utf-8")

        kept = dict(body)
        kept["tripRequestId"] = trip_id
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
    return blob_dir, tnet_dir


def report(appended: List[Dict[str, Any]]) -> None:
    counts: Dict[str, int] = {}
    for a in appended:
        counts[a["llm_comparison"]] = counts.get(a["llm_comparison"], 0) + 1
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
        print("  There, no question is asked on a trip the business says needed")
        print("  one. Model stricter costs a requester a question they did not")
        print("  need; model looser costs the determination.")

    silent = [a for a in appended
              if a["llm_meets_medical_necessity"] == "no"
              and not str(a["llm_clarifying_question"] or "").strip()]
    if silent:
        print(f"\n  CHECK  {len(silent)} trip(s) do not meet and carry no")
        print("         clarifying question. Every not-met is supposed to ask.")

    uncited = [a for a in appended
               if str(a["llm_clarifying_question"] or "").strip()
               and not str(a["llm_clarifying_citation"] or "").strip()]
    if uncited:
        print(f"\n  CHECK  {len(uncited)} question(s) carry no citation.")


def main() -> int:
    p = argparse.ArgumentParser(description="Score the golden dataset.")
    p.add_argument("--input", default=None,
                   help="defaults to the newest .xlsx in golden_dataset\\input")
    p.add_argument("--sheet", default=None,
                   help="defaults to the sheet that holds the payloads")
    p.add_argument("--decision-column", default=None,
                   help="exact header of the business's med nec column")
    p.add_argument("--payload-column", default=None)
    p.add_argument("--trip-column", default=None)
    p.add_argument("--base", default="http://127.0.0.1:8000")
    p.add_argument("--limit", type=int, default=0,
                   help="first N rows. 0 is every row, which is the default.")
    p.add_argument("--workers", type=int, default=2)
    p.add_argument("--timeout", type=float, default=300.0)
    p.add_argument("--dry-run", action="store_true",
                   help="report the columns; send nothing to the model")
    args = p.parse_args()

    path = find_input(args.input)
    book = load_workbook(path, data_only=True)
    sheet = pick_sheet(book, args.sheet)
    # The same sheet again with formulas intact, so a formula column that has
    # no stored value is not written out blank.
    formula_book = load_workbook(path, data_only=False)
    headers, values, cells = read_sheet(sheet, formula_book[sheet.title])

    # A column of yours named exactly like one of the appended ones would give
    # the output two columns with the same header and no way to tell them
    # apart. Yours keeps its name; the appended one is suffixed.
    clash = [n for n in LLM_COLUMNS if n in headers]
    appended_names = list(LLM_COLUMNS)
    if clash:
        appended_names = [n + "_scored" if n in clash else n for n in LLM_COLUMNS]

    print(f"input     : {path.name}")
    print(f"sheet     : {sheet.title}"
          + ("" if args.sheet else f"   (of {', '.join(book.sheetnames)})"))
    print(f"rows      : {len(values)}")
    print(f"columns   : {len(headers)}")

    def named(given: Optional[str]) -> Optional[int]:
        if not given:
            return None
        for i, h in enumerate(headers):
            if str(h).strip() == given.strip():
                return i
        print(f"\nFAIL   No column named {given!r} on sheet {sheet.title!r}.")
        sys.exit(1)

    i_payload = named(args.payload_column)
    if i_payload is None:
        i_payload = find_payload_header(headers, values)
    i_trip = named(args.trip_column) or find_header(headers, TRIP_PATTERNS)
    i_decision = named(args.decision_column)
    if i_decision is None:
        i_decision = find_header(headers, DECISION_PATTERNS, DECISION_EXCLUDE)
    i_los = find_header(headers, LOS_PATTERNS,
                        used=tuple(x for x in (i_payload,) if x is not None))
    i_time = find_header(headers, TIME_PATTERNS)

    idx = {"payload": i_payload, "trip": i_trip, "decision": i_decision,
           "los": i_los, "time": i_time}
    for label, key in (("payload", "payload"), ("trip id", "trip"),
                       ("business decision", "decision"),
                       ("LosQuestions", "los"), ("timestamp", "time")):
        i = idx[key]
        print(f"  {label:<20}: "
              + (f"{headers[i]}  (column {get_column_letter(i + 1)})"
                 if i is not None else "NOT FOUND"))

    if i_payload is None:
        print("\nFAIL   No column on this sheet holds a trip payload.")
        print("       Looked for a JSON object with tripLegs in it, in every")
        print("       column. Name it with --payload-column if it is there.")
        return 1
    if i_trip is None:
        print("\nFAIL   No trip id column. Name one with --trip-column.")
        return 1

    if i_decision is None:
        print("\nCHECK  No business decision column matched.")
        print("       Every trip is still scored, but llm_comparison will read")
        print("       'No business decision' on every row.")
        print("       Name it with --decision-column.")
    else:
        read = [read_decision(v[i_decision] if i_decision < len(v) else None)
                for v in values]
        yes, no = read.count(True), read.count(False)
        print(f"\n  {headers[i_decision]}: {yes} meets, {no} does not meet, "
              f"{read.count(None)} blank or unreadable")
        if not yes and not no:
            print("     CHECK  Nothing in that column reads as a decision.")
            samples = [v[i_decision] for v in values[:5] if i_decision < len(v)]
            print("            Sample values: "
                  + ", ".join(repr(s) for s in samples))
        if read.count(None):
            print("     Blank rows are scored but not compared. A blank means")
            print("     nobody reviewed it, not that the trip failed.")

    if args.limit:
        values, cells = values[:args.limit], cells[:args.limit]
        print(f"\n  limited to the first {len(values)} row(s)")

    if clash:
        print(f"\n  CHECK  {len(clash)} of your columns are named like appended ones:")
        print(f"         {', '.join(clash)}")
        print("         Yours keep their names; the appended ones get _scored.")

    print(f"\n  output will be {len(headers)} of your columns "
          f"+ {len(LLM_COLUMNS)} llm_ columns = "
          f"{len(headers) + len(LLM_COLUMNS)} total")

    print("\nreading payloads...")
    prepared = [prepare_row(v, idx, n) for n, v in enumerate(values, 2)]
    broken = [r for r in prepared if r.get("error")]
    print(f"  ready           : {len(prepared) - len(broken)}")
    print(f"  unreadable      : {len(broken)}")
    for r in broken[:5]:
        print(f"     row {r['rowNumber']} ({r['tripRequestId']}): {r['error']}")

    parsed = [r for r in prepared if (r.get("losQuestions") or {}).get("parsed")]
    if parsed:
        ticked = sum(r["losQuestions"]["counts"]["answered"] for r in parsed)
        print(f"  LosQuestions    : {len(parsed)} trip(s), {ticked} ticked box(es)")
    else:
        print("  LosQuestions    : none in this export. Trips are assessed on")
        print("                    the request payload alone, which is what the")
        print("                    logged production payloads carry.")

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
    by_row = {r["rowNumber"]: r for r in prepared}
    started = time.perf_counter()

    def work(prep):
        prep = dict(prep)
        prep["order"] = post(client, "/v1/medical-necessity/evaluate",
                             prep["scrubbed"])
        return prep

    with ThreadPoolExecutor(max_workers=args.workers) as pool:
        for n, full in enumerate(pool.map(work, sendable), 1):
            by_row[full["rowNumber"]] = full
            order = (full.get("order") or {}).get("body") or {}
            state = ((order.get("detail") or {}).get("determination")
                     or (full.get("order") or {}).get("error") or "")
            mark = compare((full.get("golden") or {}).get("decision"),
                           order.get("meetsMedicalNecessity"))
            flag = "  <-- " + mark if mark in (MODEL_STRICTER, MODEL_LOOSER) else ""
            print(f"  [{n}/{len(sendable)}] {full['tripRequestId']:<12} "
                  f"{str(state)[:24]:<24} "
                  f"{(full.get('order') or {}).get('ms', 0):>6} ms{flag}")

    results = [by_row[n] for n in sorted(by_row)]
    print(f"\nelapsed   : {time.perf_counter() - started:.1f}s")

    appended = [llm_values(r) for r in results]
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    OUTPUT_DIR.mkdir(parents=True, exist_ok=True)

    full_path = OUTPUT_DIR / f"golden_scored_{stamp}.xlsx"
    write_sheet(full_path, headers, cells, values, appended, appended_names,
                title=sheet.title[:31])

    disagree = [i for i, a in enumerate(appended)
                if a["llm_comparison"] in (MODEL_STRICTER, MODEL_LOOSER)]
    disagree_path = OUTPUT_DIR / f"disagreements_{stamp}.xlsx"
    write_sheet(disagree_path, headers, cells, values, appended, appended_names,
                keep=disagree, title="Disagreements")

    blob_dir, tnet_dir = write_json(results, stamp)

    print(f"\nsheet     : {full_path.resolve()}")
    print(f"            {len(headers)} + {len(LLM_COLUMNS)} = "
          f"{len(headers) + len(LLM_COLUMNS)} columns, {len(results)} rows")
    print(f"disagree  : {disagree_path.resolve()}   ({len(disagree)} row(s))")
    print(f"blob      : {blob_dir.resolve()}")
    print(f"tnet      : {tnet_dir.resolve()}")
    report(appended)

    print("\n  These files carry patient identifiers. OneDrive, not a repo.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
