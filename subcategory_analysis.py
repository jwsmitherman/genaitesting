"""What clinical reasons actually drive each scored category.

The golden sheet says a trip's Mobility verdict is "Meets" and quotes the
evidence. It does not say *why* — bed confinement, stretcher-only, paralysis,
bariatric, fracture. Four categories is the right grain for a determination and
the wrong grain for understanding the caseload. This fills that in: it reads
the evidence the model already recorded, builds a sub-category taxonomy, labels
every trip against it, and reports which sub-categories are most frequent
inside each main category.

    golden_scored_<stamp>.xlsx          in
    subcategories_<stamp>.xlsx          out
    taxonomy_<stamp>.json               the labels, so they can be reused

HOW IT WORKS, AND WHY IT IS TWO PASSES

Labelling each trip independently produces drift: 280 trips yield 280
phrasings of "bed confined" and nothing can be counted. So the taxonomy is
fixed before anything is labelled.

  Pass 1, discover.  Every trip's evidence, all four categories, goes to the
                     model at once. It returns a closed list of sub-categories
                     per category, each with a definition and inclusion and
                     exclusion rules. Nothing is labelled yet.

  Pass 2, assign.    Each trip is classified against that fixed list. More
                     than one label per category is allowed, because a patient
                     can be both bed confined and on oxygen. Every label must
                     quote the evidence span it rests on.

  Pass 3, report.    Counts, cross-tabs, and the trip-level detail behind them.

Evidence that fits nothing goes to "unclassified" with its text intact, and
the run reports how much. A large unclassified share means the taxonomy is
wrong, not that the trips are odd -- rerun discovery or hand-edit the taxonomy
JSON and pass it back in with --taxonomy.

SEEDED, NOT INVENTED FROM NOTHING

med_nec_knowledge.json already carries 27 concepts, each tagged with an axis.
Those are given to the discovery pass as a starting vocabulary, so a
sub-category that already exists in the knowledge base keeps its name and its
citation instead of being renamed. Sub-categories the evidence forces that are
NOT in the knowledge base are marked `new: true` -- those are the finding,
because they are clinical reasons appearing in real orders that the knowledge
file does not describe.

Two things worth knowing before reading the output:

  - The knowledge file has only two axes, mobility and monitoring. The scoring
    workbook has four categories. altered_mentation and isolation are filed
    under monitoring there but scored as their own categories here. The
    taxonomy sheet marks where a seeded concept was re-axed, because that
    mismatch is real and someone should decide which is right.

  - Frequency is reported against two denominators: trips where that category
    was addressed at all, and all trips in the file. The first answers "among
    patients with a mobility reason, how often is it bed confinement". The
    second answers "how much of the caseload is this". They are different
    questions and the first is usually the one being asked.

RUNNING IT

    python subcategory_analysis.py

Picks up the newest golden_scored_*.xlsx in golden_dataset\\output. Every row
is read; there is no sampling. --taxonomy reuses an agreed taxonomy instead of
discovering a new one, which is what you want once the sub-categories have been
reviewed by someone clinical -- otherwise the labels shift under you between
runs and two reports cannot be compared.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from openpyxl import Workbook, load_workbook
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter

HERE = Path(__file__).parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parent))

# The same .env the service reads, in the same order, before llm is imported.
#
# golden_batch.py does not need this: it posts to the running service, and the
# service loaded these itself at startup. This script calls the model directly,
# so the settings have to be in THIS process. Without it the run reads the
# whole sheet and then dies at the first model call, which is a slow way to
# find out a variable is missing.
try:
    from dotenv import load_dotenv
    for _root in (HERE.parent, HERE):
        load_dotenv(_root / ".env.local", override=False)
        load_dotenv(_root / ".env", override=False)
except ImportError:
    pass

import llm  # noqa: E402

GOLDEN_OUT = HERE / "golden_dataset" / "output"

# The four scored categories, and the column that carries each one's evidence.
CATEGORIES: List[Tuple[str, str, str]] = [
    ("Mobility", "llm_mobility", "llm_mobility_evidence"),
    ("Level of consciousness", "llm_level_of_consciousness",
     "llm_level_of_consciousness_evidence"),
    ("Medical monitoring", "llm_medical_monitoring", "llm_medical_monitoring_evidence"),
    ("Isolation precautions", "llm_isolation_precautions",
     "llm_isolation_precautions_evidence"),
]

# Extra context the model gets per trip. The evidence string alone is often a
# fragment; the summary and the question-and-answer text say what the order
# actually stated, which is what a sub-category has to be read off.
CONTEXT_COLUMNS = ("llm_clinical_summary", "llm_criteria_documented",
                   "llm_questions_and_answers")

ADDRESSED = {"Meets", "May meet", "Does not meet"}
UNCLASSIFIED = "unclassified"

MAX_TOKENS = 8000
DISCOVER_CHUNK = 60      # trips per discovery call
ASSIGN_CHUNK = 12        # trips per assignment call


# --------------------------------------------------------------------------
# Reading the golden sheet
# --------------------------------------------------------------------------

def find_input(given: Optional[str]) -> Path:
    if given:
        p = Path(given)
        if not p.is_file():
            print(f"No such file: {p.resolve()}")
            sys.exit(1)
        return p
    if not GOLDEN_OUT.is_dir():
        print(f"No {GOLDEN_OUT.resolve()}. Run golden_batch.py first, or pass --input.")
        sys.exit(1)
    files = [p for p in GOLDEN_OUT.glob("golden_scored_*.xlsx")
             if not p.name.startswith("~$")]
    if not files:
        print(f"No golden_scored_*.xlsx in {GOLDEN_OUT.resolve()}")
        sys.exit(1)
    return max(files, key=lambda p: p.stat().st_mtime)


def read_golden(path: Path) -> Tuple[List[Dict[str, Any]], List[str]]:
    book = load_workbook(path, data_only=True)
    sheet = book[book.sheetnames[0]]
    rows = list(sheet.iter_rows(min_row=1, max_row=sheet.max_row))
    headers = [("" if c.value is None else str(c.value)) for c in rows[0]]

    missing = [c for _, v, e in CATEGORIES for c in (v, e) if c not in headers]
    if missing:
        print("FAIL   This does not look like a golden_batch output sheet.")
        print(f"       Missing: {', '.join(missing)}")
        print("       Point --input at golden_scored_<stamp>.xlsx.")
        sys.exit(1)

    idx = {h: i for i, h in enumerate(headers)}
    trip_col = next((h for h in ("TripRequestId", "Trip_Number", "Request_ID")
                     if h in idx), None)

    out = []
    for n, row in enumerate(rows[1:], 2):
        values = [c.value for c in row]
        def at(h):
            i = idx.get(h)
            return values[i] if i is not None and i < len(values) else None
        rec = {"row": n,
               "trip": str(at(trip_col) or f"row{n}").strip(),
               "comparison": str(at("llm_comparison") or "").strip(),
               "business": str(at("llm_business_decision_read_as") or "").strip(),
               "model": str(at("llm_meets_medical_necessity") or "").strip()}
        for name, vcol, ecol in CATEGORIES:
            rec[name] = {"verdict": str(at(vcol) or "").strip(),
                         "evidence": str(at(ecol) or "").strip()}
        rec["context"] = {c: str(at(c) or "").strip() for c in CONTEXT_COLUMNS
                          if c in idx}
        out.append(rec)
    return out, headers


# --------------------------------------------------------------------------
# The model
# --------------------------------------------------------------------------

def ask(client, system: str, user: str) -> str:
    """One call with our own system prompt.

    llm.call_model is not reused: it hard-wires the medical necessity
    assessment prompt, which is the wrong instruction for this job.
    """
    kwargs = {
        "model": os.environ["CLAUDE_DEPLOYMENT_NAME"],
        "max_tokens": MAX_TOKENS,
        "system": system,
        "messages": [{"role": "user", "content": user}],
    }
    message = client.messages.create(**kwargs)
    return "".join(b.text for b in message.content
                   if getattr(b, "type", "") == "text")


def parse_json(text: str) -> Any:
    """The model is told to return bare JSON. Fences happen anyway."""
    text = text.strip()
    text = re.sub(r"^```(?:json)?\s*", "", text)
    text = re.sub(r"\s*```$", "", text)
    start = min((i for i in (text.find("{"), text.find("[")) if i >= 0), default=-1)
    if start > 0:
        text = text[start:]
    return json.loads(text)


def seed_concepts() -> Dict[str, List[Dict[str, Any]]]:
    """The knowledge file's own concepts, grouped by the axis it gives them.

    These seed discovery so an existing concept keeps its name rather than
    being reinvented under a synonym. The axis mapping is deliberately loose:
    the knowledge file has two axes and the workbook has four categories, so
    the model is told the mapping is a hint and not a rule.
    """
    try:
        kb = llm.get_knowledge()
    except Exception as exc:
        print(f"  (knowledge file unreadable, discovering without a seed: {exc})")
        return {}
    grouped: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
    for c in kb.get("concepts") or []:
        grouped[str(c.get("axis") or "unaxed")].append(
            {"concept": c.get("concept"), "terms": c.get("terms"),
             "cite": c.get("cite")})
    for c in kb.get("presumed_necessary") or []:
        grouped["presumed_necessary"].append(
            {"concept": c.get("id"), "statement": c.get("statement")})
    return dict(grouped)


# --------------------------------------------------------------------------
# Pass 1: discover the taxonomy
# --------------------------------------------------------------------------

DISCOVER_SYSTEM = """\
You group clinical evidence from non-emergent ambulance transport orders into
sub-categories, so a caseload can be counted and understood.

You are given evidence that a medical necessity model recorded under four
scored categories: Mobility, Level of consciousness, Medical monitoring,
Isolation precautions. Your job is to propose the sub-categories that sit
INSIDE each of those four.

A sub-category is the clinical reason the category applied. Under Mobility,
"the patient is bed confined" and "the patient can only be moved by stretcher"
are different reasons and belong in different sub-categories, even though both
score as Mobility.

RULES

Build the list from the evidence in front of you. Do not propose a
sub-category no trip shows, however standard it sounds, and do not leave out
one the evidence repeatedly shows.

You are given the knowledge base's existing concepts as a starting vocabulary.
Where a sub-category you find matches one of those, USE ITS NAME exactly and
set "new": false. Where the evidence shows a reason none of them describes,
propose a new sub-category and set "new": true. Both outcomes are useful; do
not force evidence into an existing concept that does not fit it, and do not
invent a new one where an existing concept already says the same thing.

Sub-categories within a category must be distinguishable. If two of yours
would be applied to the same evidence by a careful reader, merge them. Aim for
the smallest set that covers the evidence: roughly 4 to 12 per category.
Fewer is better than more when it loses nothing.

Each needs an inclusion rule and an exclusion rule a second person could apply
to the same evidence and reach your answer. "Mentions oxygen" is a usable
inclusion rule. "Patient is sick" is not.

A sub-category is a clinical reason, never a verdict. Do not propose
"meets criteria" or "insufficient documentation".

OUTPUT valid JSON only, no prose, no code fences:
{
  "categories": [
    {
      "category": "Mobility",
      "subcategories": [
        {
          "id": "snake_case_id",
          "label": "Short human label",
          "definition": "One sentence: what clinical situation this is.",
          "inclusion": "What in the evidence puts a trip here.",
          "exclusion": "What looks similar but belongs elsewhere, and where.",
          "example_evidence": "A short verbatim quote from the evidence given.",
          "new": true,
          "maps_to_concept": "existing_concept_name or null",
          "reaxed_from": "the knowledge file axis, if it differs from this category, else null"
        }
      ]
    }
  ]
}
"""

MERGE_SYSTEM = """\
You reconcile several draft sub-category lists into one.

The same evidence set was read in chunks and each chunk produced its own list.
Merge them into a single taxonomy per category.

Where two drafts describe the same clinical reason under different names, keep
ONE, preferring the name that matches an existing knowledge base concept, and
preferring the clearer definition. Where a sub-category appears in only one
draft, keep it: it is rare, not wrong. Keep the total per category to roughly
4 to 12 by merging overlaps, never by dropping a real distinction.

Preserve "new", "maps_to_concept" and "reaxed_from" from whichever draft had
them set.

OUTPUT the same JSON shape you were given, valid JSON only, no prose and no
code fences.
"""


def trip_evidence_block(trips: List[Dict[str, Any]]) -> str:
    parts = []
    for t in trips:
        lines = [f"TRIP {t['trip']}"]
        for name, _, _ in CATEGORIES:
            cell = t[name]
            if cell["verdict"] in ADDRESSED and cell["evidence"]:
                lines.append(f"  [{name}] {cell['verdict']}: {cell['evidence']}")
        summary = t["context"].get("llm_clinical_summary")
        if summary:
            lines.append(f"  [summary] {summary}")
        if len(lines) > 1:
            parts.append("\n".join(lines))
    return "\n\n".join(parts)


def discover(client, trips: List[Dict[str, Any]]) -> Dict[str, Any]:
    seeds = seed_concepts()
    seed_text = json.dumps(seeds, indent=2) if seeds else "(none available)"

    chunks = [trips[i:i + DISCOVER_CHUNK]
              for i in range(0, len(trips), DISCOVER_CHUNK)]
    print(f"  discovering over {len(trips)} trip(s) in {len(chunks)} chunk(s)"
          f" -- every trip is read, nothing is sampled")

    drafts = []
    for n, chunk in enumerate(chunks, 1):
        block = trip_evidence_block(chunk)
        if not block.strip():
            print(f"    [{n}/{len(chunks)}] no evidence in this chunk, skipped")
            continue
        user = (f"EXISTING KNOWLEDGE BASE CONCEPTS (starting vocabulary):\n"
                f"{seed_text}\n\n"
                f"EVIDENCE FROM {len(chunk)} TRIPS:\n\n{block}")
        raw = ask(client, DISCOVER_SYSTEM, user)
        try:
            drafts.append(parse_json(raw))
            counts = {c["category"]: len(c.get("subcategories") or [])
                      for c in drafts[-1].get("categories", [])}
            print(f"    [{n}/{len(chunks)}] {counts}")
        except Exception as exc:
            print(f"    [{n}/{len(chunks)}] could not parse: {exc}")

    if not drafts:
        print("FAIL   Discovery produced nothing usable.")
        sys.exit(1)
    if len(drafts) == 1:
        return drafts[0]

    print("  merging drafts into one taxonomy...")
    raw = ask(client, MERGE_SYSTEM,
              "DRAFT LISTS:\n\n" + json.dumps(drafts, indent=2))
    try:
        return parse_json(raw)
    except Exception as exc:
        print(f"  merge failed ({exc}); using the first draft, which covers"
              f" only the first {DISCOVER_CHUNK} trips.")
        print("  CHECK  Review the taxonomy before trusting the counts.")
        return drafts[0]


# --------------------------------------------------------------------------
# Pass 2: assign trips to the fixed taxonomy
# --------------------------------------------------------------------------

ASSIGN_SYSTEM = """\
You label clinical evidence against a FIXED taxonomy. You do not invent,
rename, merge or extend sub-categories. Use only the ids you are given.

For each trip and each category where evidence is present, return every
sub-category id that applies. More than one is normal: a patient can be bed
confined and on continuous oxygen, and both belong.

Each label must quote the span of the evidence text it rests on, verbatim. If
you cannot quote it, do not assign it.

If evidence is present under a category but no sub-category fits it, return the
id "unclassified" and quote the evidence. Do this rather than stretching a
sub-category past its stated inclusion rule. Unclassified is a useful answer;
a wrong label is not.

Return nothing for a category with no evidence.

OUTPUT valid JSON only, no prose and no code fences:
{
  "trips": [
    {
      "trip": "<trip id exactly as given>",
      "labels": [
        {"category": "Mobility", "subcategory": "bed_confined", "quote": "verbatim span"}
      ]
    }
  ]
}
"""


def taxonomy_for_prompt(tax: Dict[str, Any]) -> str:
    lines = []
    for cat in tax.get("categories", []):
        lines.append(f"CATEGORY: {cat['category']}")
        for s in cat.get("subcategories", []):
            lines.append(f"  id: {s['id']}")
            lines.append(f"    label      : {s.get('label')}")
            lines.append(f"    definition : {s.get('definition')}")
            lines.append(f"    include    : {s.get('inclusion')}")
            lines.append(f"    exclude    : {s.get('exclusion')}")
        lines.append("")
    return "\n".join(lines)


def valid_ids(tax: Dict[str, Any]) -> Dict[str, set]:
    out = {}
    for cat in tax.get("categories", []):
        out[cat["category"]] = {s["id"] for s in cat.get("subcategories", [])}
        out[cat["category"]].add(UNCLASSIFIED)
    return out


def assign(client, trips: List[Dict[str, Any]], tax: Dict[str, Any],
           workers: int = 4) -> Dict[str, List[Dict[str, str]]]:
    tax_text = taxonomy_for_prompt(tax)
    allowed = valid_ids(tax)
    labels: Dict[str, List[Dict[str, str]]] = defaultdict(list)

    with_evidence = [t for t in trips
                     if any(t[n]["verdict"] in ADDRESSED and t[n]["evidence"]
                            for n, _, _ in CATEGORIES)]
    chunks = [with_evidence[i:i + ASSIGN_CHUNK]
              for i in range(0, len(with_evidence), ASSIGN_CHUNK)]
    print(f"  labelling {len(with_evidence)} trip(s) with evidence,"
          f" {len(chunks)} chunk(s)")

    dropped = Counter()

    def label_chunk(chunk):
        user = (f"TAXONOMY (use only these ids):\n\n{tax_text}\n\n"
                f"TRIPS TO LABEL:\n\n{trip_evidence_block(chunk)}")
        try:
            return parse_json(ask(client, ASSIGN_SYSTEM, user)), None
        except Exception as exc:
            return None, exc

    # Labelling is chunk-independent, so it parallelises cleanly. Discovery
    # does not: every chunk has to be seen before the taxonomy is settled.
    with ThreadPoolExecutor(max_workers=max(1, workers)) as pool:
        results = list(pool.map(label_chunk, chunks))

    for n, (data, exc) in enumerate(results, 1):
        if data is None:
            print(f"    [{n}/{len(chunks)}] could not parse, skipped: {exc}")
            continue
        got = 0
        for entry in data.get("trips", []):
            trip = str(entry.get("trip") or "").strip()
            for lab in entry.get("labels", []):
                cat, sub = lab.get("category"), lab.get("subcategory")
                # The taxonomy is fixed. A label outside it is dropped rather
                # than counted, and the run reports how many, because silently
                # accepting invented ids is how a taxonomy stops meaning
                # anything.
                if cat not in allowed or sub not in allowed[cat]:
                    dropped[f"{cat}/{sub}"] += 1
                    continue
                labels[trip].append({"category": cat, "subcategory": sub,
                                     "quote": str(lab.get("quote") or "")})
                got += 1
        print(f"    [{n}/{len(chunks)}] {got} label(s)")

    if dropped:
        print(f"\n  CHECK  {sum(dropped.values())} label(s) dropped as outside"
              f" the taxonomy:")
        for k, v in dropped.most_common(8):
            print(f"           {v:>4}  {k}")
    return labels


# --------------------------------------------------------------------------
# Pass 3: the report
# --------------------------------------------------------------------------

HEAD = PatternFill("solid", fgColor="1F3864")
HEAD_FONT = Font(color="FFFFFF", bold=True, size=10)
NEW_FILL = PatternFill("solid", fgColor="FFE699")


def _style(sheet, widths: List[int]) -> None:
    for c in sheet[1]:
        c.fill, c.font = HEAD, HEAD_FONT
        c.alignment = Alignment(vertical="center", wrap_text=True)
    sheet.row_dimensions[1].height = 30
    sheet.freeze_panes = "A2"
    for i, w in enumerate(widths, 1):
        sheet.column_dimensions[get_column_letter(i)].width = w
    for row in range(2, sheet.max_row + 1):
        for i in range(1, len(widths) + 1):
            sheet.cell(row=row, column=i).alignment = Alignment(
                vertical="top", wrap_text=True)


def build_report(path: Path, trips: List[Dict[str, Any]], tax: Dict[str, Any],
                 labels: Dict[str, List[Dict[str, str]]]) -> Dict[str, Any]:
    meta = {}
    for cat in tax.get("categories", []):
        for s in cat.get("subcategories", []):
            meta[(cat["category"], s["id"])] = s

    # Trips are counted once per sub-category even if the model quoted it
    # twice, and the denominator is trips where that category was addressed:
    # "among patients with a mobility reason, how often is it bed confinement"
    # is the question being asked, not "how often across everything".
    addressed = Counter()
    for t in trips:
        for name, _, _ in CATEGORIES:
            if t[name]["verdict"] in ADDRESSED and t[name]["evidence"]:
                addressed[name] += 1

    counts: Dict[Tuple[str, str], set] = defaultdict(set)
    by_comparison: Dict[Tuple[str, str, str], set] = defaultdict(set)
    for t in trips:
        for lab in labels.get(t["trip"], []):
            key = (lab["category"], lab["subcategory"])
            counts[key].add(t["trip"])
            by_comparison[(lab["category"], lab["subcategory"],
                           t["comparison"] or "—")].add(t["trip"])

    book = Workbook()

    # 1. Frequency -- the answer to the question
    sheet = book.active
    sheet.title = "Frequency"
    sheet.append(["Category", "Sub-category", "Label", "Trips",
                  "% of category", "% of all trips", "New?", "Definition"])
    total = len(trips)
    ordered = sorted(counts.items(),
                     key=lambda kv: ([c[0] for c in CATEGORIES].index(kv[0][0]),
                                     -len(kv[1])))
    for (cat, sub), trip_set in ordered:
        s = meta.get((cat, sub), {})
        denom = addressed.get(cat, 0)
        row = [cat, sub, s.get("label") or ("(not in taxonomy)" if sub == UNCLASSIFIED
                                            else sub),
               len(trip_set),
               round(100 * len(trip_set) / denom, 1) if denom else None,
               round(100 * len(trip_set) / total, 1) if total else None,
               "new" if s.get("new") else "", s.get("definition") or ""]
        sheet.append(row)
        if s.get("new"):
            sheet.cell(row=sheet.max_row, column=7).fill = NEW_FILL
    _style(sheet, [22, 26, 26, 9, 13, 14, 8, 60])

    # 2. Taxonomy -- so a reviewer can argue with the labels
    sheet = book.create_sheet("Taxonomy")
    sheet.append(["Category", "Sub-category", "Label", "Definition",
                  "Include when", "Exclude when", "New?", "Maps to concept",
                  "Re-axed from", "Example evidence"])
    for cat in tax.get("categories", []):
        for s in cat.get("subcategories", []):
            sheet.append([cat["category"], s.get("id"), s.get("label"),
                          s.get("definition"), s.get("inclusion"),
                          s.get("exclusion"), "new" if s.get("new") else "",
                          s.get("maps_to_concept") or "",
                          s.get("reaxed_from") or "",
                          s.get("example_evidence") or ""])
            if s.get("new"):
                sheet.cell(row=sheet.max_row, column=7).fill = NEW_FILL
    _style(sheet, [20, 24, 24, 48, 40, 40, 8, 22, 16, 44])

    # 3. Against the business review -- which reasons drive disagreement
    sheet = book.create_sheet("By comparison")
    sheet.append(["Category", "Sub-category", "Agree", "Model stricter",
                  "Model looser", "No business decision", "Total",
                  "Disagree %"])
    for (cat, sub), trip_set in ordered:
        agree = len(by_comparison.get((cat, sub, "Agree"), set()))
        strict = len(by_comparison.get((cat, sub, "Model stricter"), set()))
        loose = len(by_comparison.get((cat, sub, "Model looser"), set()))
        none = len(by_comparison.get((cat, sub, "No business decision"), set()))
        judged = agree + strict + loose
        sheet.append([cat, sub, agree, strict, loose, none, len(trip_set),
                      round(100 * (strict + loose) / judged, 1) if judged else None])
    _style(sheet, [22, 26, 9, 15, 14, 19, 9, 12])

    # 4. Trip labels -- traceability back to the evidence
    sheet = book.create_sheet("Trip labels")
    sheet.append(["Trip", "Category", "Sub-category", "Quoted evidence",
                  "Category verdict", "Comparison"])
    for t in trips:
        for lab in labels.get(t["trip"], []):
            sheet.append([t["trip"], lab["category"], lab["subcategory"],
                          lab["quote"], t[lab["category"]]["verdict"],
                          t["comparison"]])
    _style(sheet, [14, 20, 24, 60, 16, 20])

    # 5. Unclassified -- the taxonomy's own error report
    sheet = book.create_sheet("Unclassified")
    sheet.append(["Trip", "Category", "Evidence that fit nothing"])
    for t in trips:
        for lab in labels.get(t["trip"], []):
            if lab["subcategory"] == UNCLASSIFIED:
                sheet.append([t["trip"], lab["category"],
                              lab["quote"] or t[lab["category"]]["evidence"]])
    _style(sheet, [14, 20, 80])

    book.save(path)

    unclassified = sum(len(v) for (c, s), v in counts.items() if s == UNCLASSIFIED)
    labelled = sum(len(v) for v in counts.values())
    return {"addressed": addressed, "counts": counts, "ordered": ordered,
            "unclassified": unclassified, "labelled": labelled}


def report(stats: Dict[str, Any], trips: List[Dict[str, Any]]) -> None:
    print("\n" + "=" * 70)
    print("MOST FREQUENT SUB-CATEGORY IN EACH CATEGORY")
    print("=" * 70)
    for name, _, _ in CATEGORIES:
        rows = [(s, v) for (c, s), v in stats["ordered"] if c == name]
        denom = stats["addressed"].get(name, 0)
        print(f"\n  {name}   ({denom} trip(s) with evidence)")
        if not rows:
            print("    nothing labelled")
            continue
        for sub, trip_set in rows[:6]:
            pct = f"{100 * len(trip_set) / denom:.0f}%" if denom else "—"
            flag = "   <-- fit no sub-category" if sub == UNCLASSIFIED else ""
            print(f"    {len(trip_set):>4}  {pct:>5}  {sub}{flag}")
        if len(rows) > 6:
            print(f"    ... {len(rows) - 6} more in the sheet")

    if stats["labelled"]:
        share = 100 * stats["unclassified"] / stats["labelled"]
        print(f"\n  Unclassified: {stats['unclassified']} of {stats['labelled']}"
              f" label(s), {share:.0f}%")
        if share > 15:
            print("  CHECK  Over 15% fit nothing. The taxonomy is missing")
            print("         something real. Read the Unclassified sheet, add")
            print("         what it shows to taxonomy_<stamp>.json, and rerun")
            print("         with --taxonomy to relabel without rediscovering.")


def main() -> int:
    p = argparse.ArgumentParser(description="Sub-category analysis of golden results.")
    p.add_argument("--input", default=None,
                   help="defaults to the newest golden_scored_*.xlsx")
    p.add_argument("--taxonomy", default=None,
                   help="reuse an agreed taxonomy JSON instead of discovering one")
    p.add_argument("--workers", type=int, default=4,
                   help="parallel labelling calls in pass 2 (default 4)")
    p.add_argument("--discover-only", action="store_true",
                   help="write the taxonomy and stop, for review before labelling")
    args = p.parse_args()

    # Checked before the sheet is read, so a missing setting costs a second
    # rather than a full pass over the file.
    missing = [v for v in ("CLAUDE_BASE_URL", "CLAUDE_DEPLOYMENT_NAME")
               if not os.environ.get(v, "").strip()]
    if missing:
        print(f"FAIL   {' and '.join(missing)} not set.")
        print(f"       Looked for .env.local and .env in:")
        print(f"         {HERE.parent.resolve()}")
        print(f"         {HERE.resolve()}")
        print("       The service reads the same files. Either put the script's")
        print("       folder beside them, or set the variables in this shell:")
        print('         $env:CLAUDE_BASE_URL="https://<resource>/anthropic"')
        print('         $env:CLAUDE_DEPLOYMENT_NAME="<deployment>"')
        print('         $env:AZURE_CLIENT_ID="<managed identity client id>"')
        return 1

    path = find_input(args.input)
    trips, _ = read_golden(path)
    print(f"input     : {path.name}")
    print(f"trips     : {len(trips)}")
    for name, _, _ in CATEGORIES:
        n = sum(1 for t in trips if t[name]["verdict"] in ADDRESSED and t[name]["evidence"])
        print(f"  {name:<24}: {n} with evidence")

    try:
        client = llm.get_client()
    except Exception as exc:
        print(f"\nFAIL   cannot reach the model: {exc}")
        print("       CLAUDE_BASE_URL, CLAUDE_DEPLOYMENT_NAME and AZURE_CLIENT_ID")
        print("       need to be set, the same as for the service.")
        return 1

    GOLDEN_OUT.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    started = time.perf_counter()

    if args.taxonomy:
        tax = json.loads(Path(args.taxonomy).read_text(encoding="utf-8"))
        print(f"\ntaxonomy  : reusing {Path(args.taxonomy).name}")
        tax_path = Path(args.taxonomy)
    else:
        print("\nPASS 1  discovering sub-categories")
        tax = discover(client, trips)
        tax_path = GOLDEN_OUT / f"taxonomy_{stamp}.json"
        tax_path.write_text(json.dumps(tax, indent=2), encoding="utf-8")
        print(f"  written: {tax_path.resolve()}")

    total_subs = sum(len(c.get("subcategories") or [])
                     for c in tax.get("categories", []))
    new_subs = sum(1 for c in tax.get("categories", [])
                   for s in c.get("subcategories", []) if s.get("new"))
    print(f"  {total_subs} sub-categor(ies), {new_subs} not in the knowledge file")

    if args.discover_only:
        print("\nDiscovery only. Review the taxonomy, then rerun with")
        print(f"  --taxonomy {tax_path.name}")
        return 0

    print("\nPASS 2  labelling trips")
    labels = assign(client, trips, tax, args.workers)

    print("\nPASS 3  building the report")
    out = GOLDEN_OUT / f"subcategories_{stamp}.xlsx"
    stats = build_report(out, trips, tax, labels)

    print(f"\nelapsed   : {time.perf_counter() - started:.1f}s")
    print(f"report    : {out.resolve()}")
    print(f"taxonomy  : {tax_path.resolve()}")
    report(stats, trips)

    print("\n  Sheets: Frequency (the counts), Taxonomy (the definitions, to")
    print("  argue with), By comparison (which reasons drive disagreement),")
    print("  Trip labels (traceability), Unclassified (what fit nothing).")
    print("\n  Once the taxonomy has been reviewed by someone clinical, rerun")
    print("  with --taxonomy so the labels stay fixed between runs. Two reports")
    print("  built on two different taxonomies cannot be compared.")
    print("\n  These files carry patient identifiers. OneDrive, not a repo.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
