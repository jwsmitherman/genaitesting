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
# --env is handled here, before argparse, because the settings have to be in
# place before `import llm` runs. A batch tree that does not sit beside the
# service folder will not find the service's .env on its own.
_ENV_SEARCHED = []
def _load_env() -> None:
    try:
        from dotenv import load_dotenv
    except ImportError:
        _ENV_SEARCHED.append("python-dotenv is not installed, so no .env was read")
        return
    roots = []
    for i, a in enumerate(sys.argv):
        if a == "--env" and i + 1 < len(sys.argv):
            roots.append(Path(sys.argv[i + 1]))
        elif a.startswith("--env="):
            roots.append(Path(a.split("=", 1)[1]))
    roots += [HERE.parent, HERE]
    for root in roots:
        if root.is_file():                       # --env pointed at the file
            load_dotenv(root, override=False)
            _ENV_SEARCHED.append(str(root))
            continue
        for name in (".env.local", ".env"):
            path = root / name
            _ENV_SEARCHED.append(str(path))
            if path.is_file():
                load_dotenv(path, override=False)
_load_env()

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

# The comparison values carried over from golden_batch's llm_comparison column.
AGREE = "Agree"
MODEL_STRICTER = "Model stricter"
MODEL_LOOSER = "Model looser"
NO_REVIEW = "No business decision"
NO_MODEL = "No model result"

MAX_TOKENS = 16000        # --max-tokens overrides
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


def read_golden(path: Path) -> Tuple[List[Dict[str, Any]], List[str], List[List[Any]]]:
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
    # The cells themselves, so the second sheet can carry the original values
    # and number formats across rather than restating them as text.
    cells = [list(r)[:len(headers)] for r in rows[1:]]
    return out, headers, cells


# --------------------------------------------------------------------------
# The model
# --------------------------------------------------------------------------

DEBUG_DIR: Optional[Path] = None


def save_raw(tag: str, text: str) -> Optional[Path]:
    """Keep a response that would not parse, so the cause can be read.

    Guessing at a parse failure from the exception alone wastes a run. The
    raw text says whether the reply was cut off mid-string (max tokens), had
    an unescaped quote in it, or was never JSON at all.
    """
    if DEBUG_DIR is None:
        return None
    DEBUG_DIR.mkdir(parents=True, exist_ok=True)
    path = DEBUG_DIR / f"{tag}.txt"
    path.write_text(text, encoding="utf-8")
    return path


def ask(client, system: str, user: str, max_tokens: int = MAX_TOKENS) -> Tuple[str, bool]:
    """One call with our own system prompt.

    llm.call_model is not reused: it hard-wires the medical necessity
    assessment prompt, which is the wrong instruction for this job.

    Returns the text and whether the model stopped because it ran out of
    output budget. That second value is the difference between "the reply was
    cut in half" and "the model wrote bad JSON", which need different fixes.
    """
    kwargs = {
        "model": os.environ["CLAUDE_DEPLOYMENT_NAME"],
        "max_tokens": max_tokens,
        "system": system,
        "messages": [{"role": "user", "content": user}],
    }
    message = client.messages.create(**kwargs)
    text = "".join(b.text for b in message.content
                   if getattr(b, "type", "") == "text")
    truncated = getattr(message, "stop_reason", None) == "max_tokens"
    return text, truncated


def parse_json(text: str) -> Any:
    """Parse the reply, repairing a truncated one rather than losing it.

    A reply cut off mid-object is still mostly good data. Discarding all of it
    because the last entry is incomplete throws away the other forty, which is
    how a discovery pass ends up with nothing usable.

    Three attempts, in order:
      1. as written, minus any code fence
      2. closed off: drop a dangling partial string, then add the brackets
         and braces the nesting is still waiting for
      3. salvage: pull out every complete {...} object and return those
    """
    text = text.strip()
    text = re.sub(r"^```(?:json)?\s*", "", text)
    text = re.sub(r"\s*```\s*$", "", text)
    start = min((i for i in (text.find("{"), text.find("[")) if i >= 0), default=-1)
    if start > 0:
        text = text[start:]

    try:
        return json.loads(text)
    except json.JSONDecodeError:
        pass

    # A trailing comma before a closing bracket is the commonest small defect
    # and does not need the heavier repairs below.
    tidied = re.sub(r",(\s*[}\]])", r"\1", text)
    if tidied != text:
        try:
            return json.loads(tidied)
        except json.JSONDecodeError:
            pass

    # Close whatever is still open. If the cut landed on a half-written key or
    # value, trimming one more fragment and closing again usually lands it.
    for attempt in range(6):
        repaired = _close_json(text, trim=attempt)
        if repaired is None:
            break
        try:
            return json.loads(repaired)
        except json.JSONDecodeError:
            continue

    objects = _salvage_objects(tidied)
    if objects:
        raise TruncatedJSON(objects)
    raise ValueError("no JSON could be recovered")


class TruncatedJSON(Exception):
    """Carries the complete objects salvaged from an incomplete reply."""

    def __init__(self, objects: List[Dict[str, Any]]):
        super().__init__(f"recovered {len(objects)} complete object(s)")
        self.objects = objects


def _close_json(text: str, trim: int = 0) -> Optional[str]:
    """Walk the text and shut whatever is still open at the end.

    `trim` drops that many comma-separated fragments off the tail first, which
    is what gets past a reply cut on a half-written key or value.
    """
    stack: List[str] = []
    in_string = False
    escaped = False
    last_safe = 0
    for i, ch in enumerate(text):
        if in_string:
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == '"':
                in_string = False
                last_safe = i + 1
            continue
        if ch == '"':
            in_string = True
        elif ch in "{[":
            stack.append("}" if ch == "{" else "]")
            last_safe = i + 1
        elif ch in "}]":
            if not stack:
                return None
            stack.pop()
            last_safe = i + 1
        elif ch in ",:":
            last_safe = i + 1
    if not stack:
        return None

    head = text[:last_safe]
    for _ in range(trim):
        cut = max(head.rfind(","), head.rfind("["), head.rfind("{"))
        if cut <= 0:
            return None
        head = head[:cut + (0 if head[cut] == "," else 1)]
    head = head.rstrip().rstrip(",").rstrip()
    # A dangling key, or a key with a colon and no value, cannot be closed.
    head = re.sub(r'(?:,\s*)?"[^"\\]*"\s*:?\s*$', "", head).rstrip().rstrip(",")

    # Recount: trimming may have closed containers the first pass counted.
    stack = []
    in_string = escaped = False
    for ch in head:
        if in_string:
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == '"':
                in_string = False
            continue
        if ch == '"':
            in_string = True
        elif ch in "{[":
            stack.append("}" if ch == "{" else "]")
        elif ch in "}]" and stack:
            stack.pop()
    if in_string:
        return None
    return head + "".join(reversed(stack))


def _salvage_objects(text: str) -> List[Dict[str, Any]]:
    """Every balanced {...} in the text that parses on its own, at any depth.

    Depth matters: the sub-category objects are nested two levels inside the
    reply, so a scan that only looks at the outermost braces finds nothing in
    a reply whose outer object is broken.
    """
    found: List[Dict[str, Any]] = []
    starts: List[int] = []
    in_string = escaped = False
    for i, ch in enumerate(text):
        if in_string:
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == '"':
                in_string = False
            continue
        if ch == '"':
            in_string = True
        elif ch == "{":
            starts.append(i)
        elif ch == "}" and starts:
            start = starts.pop()
            try:
                obj = json.loads(text[start:i + 1])
            except json.JSONDecodeError:
                continue
            if isinstance(obj, dict):
                found.append((start, obj))
    # Outermost first, so a category object is seen before its children and
    # rebuild_from_objects can place them. Children already inside a captured
    # category are dropped, to avoid counting them twice.
    found.sort(key=lambda pair: pair[0])
    out: List[Dict[str, Any]] = []
    for _, obj in found:
        if "category" in obj and "subcategories" in obj:
            out.append(obj)
        elif obj.get("id") and not any(
                any(s is obj or s.get("id") == obj.get("id")
                    for s in c.get("subcategories") or [])
                for c in out if "subcategories" in c):
            out.append(obj)
    return out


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
          "new": true,
          "maps_to_concept": "existing_concept_name or null"
        }
      ]
    }
  ]
}

Keep definition, inclusion and exclusion to one short sentence each. Do not
quote the evidence back: describe the rule, do not copy patient text. Plain
ASCII only in every string -- no curly quotes, no line breaks inside a value.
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

Preserve "new" and "maps_to_concept" from whichever draft had them set.

Keep every string to one short sentence, plain ASCII, no line breaks inside a
value.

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


def concept_axis() -> Dict[str, str]:
    """concept name -> the axis the knowledge file files it under."""
    try:
        kb = llm.get_knowledge()
    except Exception:
        return {}
    out = {}
    for c in kb.get("concepts") or []:
        if c.get("concept"):
            out[str(c["concept"])] = str(c.get("axis") or "")
    for c in kb.get("presumed_necessary") or []:
        if c.get("id"):
            out[str(c["id"])] = "presumed_necessary"
    return out


AXIS_FOR_CATEGORY = {
    "Mobility": "mobility",
    "Medical monitoring": "monitoring",
    "Level of consciousness": "monitoring",
    "Isolation precautions": "monitoring",
}


def clean_taxonomy(tax: Dict[str, Any]) -> Dict[str, Any]:
    """Drop what a repaired reply can leave behind.

    Closing off a cut-short reply can yield a sub-category with an id and
    nothing else. An id with no definition cannot be applied consistently by
    the labelling pass or argued with by a reviewer, so it is dropped rather
    than carried as a half-label. Ids are also deduplicated within a category,
    and categories outside the four scored ones are discarded.
    """
    known = {c[0] for c in CATEGORIES}
    out = []
    for cat in tax.get("categories", []):
        name = cat.get("category")
        if name not in known:
            continue
        seen, subs = set(), []
        for sub in cat.get("subcategories") or []:
            sid = str(sub.get("id") or "").strip()
            if not sid or sid in seen:
                continue
            if not str(sub.get("definition") or "").strip() \
                    and not str(sub.get("inclusion") or "").strip():
                continue
            sub["id"] = sid
            sub.setdefault("label", sid.replace("_", " ").capitalize())
            subs.append(sub)
            seen.add(sid)
        if subs:
            out.append({"category": name, "subcategories": subs})
    return {"categories": out}


def annotate_axes(tax: Dict[str, Any]) -> Dict[str, Any]:
    """Fill reaxed_from here rather than asking the model for it.

    The knowledge file has two axes and the workbook scores four categories,
    so a concept can sit under `monitoring` there and be scored as its own
    category here. That is a lookup, not a judgement, so it is computed --
    one less field for the model to emit, and it cannot be got wrong.
    """
    tax = clean_taxonomy(tax)
    axes = concept_axis()
    for cat in tax.get("categories", []):
        want = AXIS_FOR_CATEGORY.get(cat.get("category"))
        for sub in cat.get("subcategories", []):
            concept = sub.get("maps_to_concept")
            had = axes.get(str(concept)) if concept else None
            sub["reaxed_from"] = had if (had and want and had != want) else None
            if concept and concept not in axes:
                # The model named a concept the knowledge file does not have.
                sub["maps_to_concept"] = None
                sub["new"] = True
    return tax


def discover(client, trips: List[Dict[str, Any]],
             max_tokens: int = MAX_TOKENS) -> Dict[str, Any]:
    seeds = seed_concepts()
    seed_text = json.dumps(seeds, indent=2) if seeds else "(none available)"

    chunks = [trips[i:i + DISCOVER_CHUNK]
              for i in range(0, len(trips), DISCOVER_CHUNK)]
    print(f"  discovering over {len(trips)} trip(s) in {len(chunks)} chunk(s)"
          f" -- every trip is read, nothing is sampled")

    drafts = []
    truncations = 0
    for n, chunk in enumerate(chunks, 1):
        block = trip_evidence_block(chunk)
        if not block.strip():
            print(f"    [{n}/{len(chunks)}] no evidence in this chunk, skipped")
            continue
        user = (f"EXISTING KNOWLEDGE BASE CONCEPTS (starting vocabulary):\n"
                f"{seed_text}\n\n"
                f"EVIDENCE FROM {len(chunk)} TRIPS:\n\n{block}")

        draft, note, cut = one_draft(client, DISCOVER_SYSTEM, user, max_tokens,
                                     f"discover_{n:02d}")
        if cut:
            truncations += 1
        if draft is None:
            print(f"    [{n}/{len(chunks)}] {note}")
            continue
        drafts.append(draft)
        counts = {c.get("category"): len(c.get("subcategories") or [])
                  for c in draft.get("categories", [])}
        print(f"    [{n}/{len(chunks)}] {counts}{note}")

    if truncations:
        print(f"\n  {truncations} of {len(chunks)} repl(ies) hit the output")
        print(f"  limit of {max_tokens} tokens and were repaired. Raise it with")
        print("  --max-tokens if the taxonomy looks thin at the end of a category.")

    if not drafts:
        print("\nFAIL   Discovery produced nothing usable.")
        if DEBUG_DIR:
            print(f"       The raw replies are in {DEBUG_DIR.resolve()}.")
            print("       Open one: it will show whether the reply was cut off,")
            print("       had bad JSON in it, or was not JSON at all.")
        sys.exit(1)
    if len(drafts) == 1:
        return annotate_axes(drafts[0])

    print("  merging drafts into one taxonomy...")
    merged, note, _ = one_draft(client, MERGE_SYSTEM,
                                "DRAFT LISTS:\n\n" + json.dumps(drafts),
                                max_tokens, "merge")
    if merged is None:
        print(f"  merge failed: {note}")
        print(f"  Falling back to a union of the {len(drafts)} drafts, which may")
        print("  hold near-duplicate sub-categories. Read the Taxonomy sheet.")
        return annotate_axes(union_drafts(drafts))
    return annotate_axes(merged)


def one_draft(client, system: str, user: str, max_tokens: int,
              tag: str) -> Tuple[Optional[Dict[str, Any]], str, bool]:
    """One call, parsed, repaired if cut off, retried once if unusable.

    Returns the object or None, a note for the log, and whether the model ran
    out of output budget.
    """
    try:
        raw, cut = ask(client, system, user, max_tokens)
    except Exception as exc:
        return None, f"call failed: {str(exc)[:120]}", False

    try:
        return parse_json(raw), ("  (cut off, repaired)" if cut else ""), cut
    except TruncatedJSON as salvage:
        rebuilt = rebuild_from_objects(salvage.objects)
        if rebuilt:
            return rebuilt, f"  (salvaged {len(salvage.objects)} object(s))", cut
        first_error = "nothing usable in the reply"
    except Exception as exc:
        first_error = str(exc)[:90]

    # One retry, told plainly what went wrong. A model that produced invalid
    # JSON once usually gets it right when the failure is named.
    save_raw(f"{tag}_attempt1", raw)
    try:
        raw2, cut2 = ask(client, system,
                         user + "\n\nYour previous reply was not valid JSON ("
                         + first_error + "). Return the same content as strict "
                         "JSON: every string on one line, plain ASCII, all "
                         "quotes escaped, nothing after the closing brace. "
                         "Return fewer sub-categories if that is what it takes "
                         "to finish the JSON.", max_tokens)
    except Exception as exc:
        return None, f"retry call failed: {str(exc)[:100]}", cut

    try:
        return parse_json(raw2), "  (retried)", cut or cut2
    except TruncatedJSON as salvage:
        rebuilt = rebuild_from_objects(salvage.objects)
        if rebuilt:
            return rebuilt, f"  (retried, salvaged {len(salvage.objects)})", True
    except Exception:
        pass
    save_raw(f"{tag}_attempt2", raw2)
    return None, f"could not parse after a retry: {first_error}", cut


def rebuild_from_objects(objects: List[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    """Turn salvaged objects back into a taxonomy.

    A cut-off reply still contains whole sub-category objects. Each one knows
    its own fields but not which category it was under, so it is placed by the
    category object that preceded it, which is the order they were written in.
    """
    categories: List[Dict[str, Any]] = []
    for obj in objects:
        if "category" in obj and "subcategories" in obj:
            subs = [s for s in obj.get("subcategories") or []
                    if isinstance(s, dict) and s.get("id")]
            categories.append({"category": obj["category"], "subcategories": subs})
        elif obj.get("id") and ("definition" in obj or "inclusion" in obj):
            if not categories:
                continue
            if obj["id"] not in {s.get("id") for s in categories[-1]["subcategories"]}:
                categories[-1]["subcategories"].append(obj)
    categories = [c for c in categories if c["subcategories"]]
    return {"categories": categories} if categories else None


def union_drafts(drafts: List[Dict[str, Any]]) -> Dict[str, Any]:
    """Every draft's sub-categories, deduplicated by id. The merge's fallback."""
    merged: Dict[str, Dict[str, Any]] = {}
    for draft in drafts:
        for cat in draft.get("categories", []):
            name = cat.get("category")
            if not name:
                continue
            merged.setdefault(name, {"category": name, "subcategories": []})
            have = {s.get("id") for s in merged[name]["subcategories"]}
            for sub in cat.get("subcategories", []):
                if sub.get("id") and sub["id"] not in have:
                    merged[name]["subcategories"].append(sub)
                    have.add(sub["id"])
    order = [c[0] for c in CATEGORIES]
    return {"categories": sorted(merged.values(),
                                 key=lambda c: order.index(c["category"])
                                 if c["category"] in order else 99)}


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
           workers: int = 4,
           max_tokens: int = MAX_TOKENS) -> Dict[str, List[Dict[str, str]]]:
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

    def label_chunk(n_chunk):
        n, chunk = n_chunk
        user = (f"TAXONOMY (use only these ids):\n\n{tax_text}\n\n"
                f"TRIPS TO LABEL:\n\n{trip_evidence_block(chunk)}")
        data, note, _ = one_draft(client, ASSIGN_SYSTEM, user, max_tokens,
                                  f"assign_{n:03d}")
        return data, note

    # Labelling is chunk-independent, so it parallelises cleanly. Discovery
    # does not: every chunk has to be seen before the taxonomy is settled.
    with ThreadPoolExecutor(max_workers=max(1, workers)) as pool:
        results = list(pool.map(label_chunk, list(enumerate(chunks, 1))))

    for n, (data, note) in enumerate(results, 1):
        if data is None:
            print(f"    [{n}/{len(chunks)}] skipped: {note}")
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
        print(f"    [{n}/{len(chunks)}] {got} label(s){note}")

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
HEAD_SOURCE = PatternFill("solid", fgColor="44546A")
HEAD_FONT = Font(color="FFFFFF", bold=True, size=10)

# Columns appended to the source sheet, one per scored category plus two.
CATEGORY_COLUMN = [
    ("Mobility", "sub_mobility"),
    ("Level of consciousness", "sub_level_of_consciousness"),
    ("Medical monitoring", "sub_medical_monitoring"),
    ("Isolation precautions", "sub_isolation_precautions"),
]
APPENDED = [c for _, c in CATEGORY_COLUMN] + ["sub_count",
                                              "sub_unclassified_evidence"]


def build_report(path: Path, trips: List[Dict[str, Any]], headers: List[str],
                 cells: List[List[Any]], tax: Dict[str, Any],
                 labels: Dict[str, List[Dict[str, str]]]) -> Dict[str, Any]:
    """Two sheets.

    By comparison            one row per sub-category: how often it appears
                             and how often the model and the business differ
                             on the trips carrying it.

    Trips with sub-categories the source sheet, unchanged, with the labels
                             joined onto each row.

    The taxonomy's definitions are on the first sheet and the full definitions
    stay in taxonomy_<stamp>.json, so nothing is lost by not giving them a
    sheet of their own. The evidence that fit no sub-category is on the trip's
    own row, where it can be read against the rest of that trip.
    """
    meta = {}
    for cat in tax.get("categories", []):
        for s_ in cat.get("subcategories", []):
            meta[(cat["category"], s_["id"])] = s_

    addressed = Counter()
    for t in trips:
        for name, _, _ in CATEGORIES:
            if t[name]["verdict"] in ADDRESSED and t[name]["evidence"]:
                addressed[name] += 1

    # A trip counts once per sub-category however many times it was quoted.
    counts: Dict[Tuple[str, str], set] = defaultdict(set)
    by_comparison: Dict[Tuple[str, str, str], set] = defaultdict(set)
    for t in trips:
        for lab in labels.get(t["trip"], []):
            key = (lab["category"], lab["subcategory"])
            counts[key].add(t["trip"])
            by_comparison[(key[0], key[1], t["comparison"] or "-")].add(t["trip"])

    order = [c[0] for c in CATEGORIES]
    ordered = sorted(counts.items(),
                     key=lambda kv: (order.index(kv[0][0]), -len(kv[1])))

    book = Workbook()

    # ---- sheet 1
    sheet = book.active
    sheet.title = "By comparison"
    sheet.append(["Category", "Sub-category", "Agree",
                  "Biz Said Meets, AI Said No it Doesn't",
                  "Biz Said Does not Meet, AI Said Yes it Does",
                  "Total", "Agree %", "Definition"])
    undecided_total = 0
    for (cat, sub), trip_set in ordered:
        agree = len(by_comparison.get((cat, sub, AGREE), set()))
        stricter = len(by_comparison.get((cat, sub, MODEL_STRICTER), set()))
        looser = len(by_comparison.get((cat, sub, MODEL_LOOSER), set()))
        undecided_total += len(by_comparison.get((cat, sub, NO_REVIEW), set()))
        total = len(trip_set)
        sheet.append([cat, sub, agree, stricter, looser, total,
                      (agree / total) if total else None,
                      (meta.get((cat, sub)) or {}).get("definition")
                      or ("(not in taxonomy)" if sub == UNCLASSIFIED else "")])
        sheet.cell(row=sheet.max_row, column=7).number_format = "0.00%"

    for c in sheet[1]:
        c.fill, c.font = HEAD, HEAD_FONT
        c.alignment = Alignment(vertical="center", wrap_text=True)
    sheet.row_dimensions[1].height = 46
    sheet.freeze_panes = "C2"
    for i, w in enumerate([22, 30, 9, 20, 22, 9, 11, 58], 1):
        sheet.column_dimensions[get_column_letter(i)].width = w
    for r in range(2, sheet.max_row + 1):
        for i in range(1, 9):
            sheet.cell(row=r, column=i).alignment = Alignment(
                vertical="top", wrap_text=True)

    # ---- sheet 2
    sheet = book.create_sheet("Trips with sub-categories")
    width = len(headers)
    # A column of ours named like one of theirs would give two columns with
    # the same header; theirs keeps the name.
    clash = [c for c in APPENDED if c in headers]
    appended = [c + "_scored" if c in clash else c for c in APPENDED]

    for i, h in enumerate(headers, 1):
        sheet.cell(row=1, column=i, value=h)
    for j, name in enumerate(appended, width + 1):
        sheet.cell(row=1, column=j, value=name)

    per_trip: Dict[str, Dict[str, List[str]]] = {}
    unfit: Dict[str, List[str]] = {}
    for t in trips:
        for lab in labels.get(t["trip"], []):
            bucket = per_trip.setdefault(t["trip"], {}).setdefault(
                lab["category"], [])
            if lab["subcategory"] not in bucket:
                bucket.append(lab["subcategory"])
            if lab["subcategory"] == UNCLASSIFIED:
                text = lab.get("quote") or t[lab["category"]]["evidence"]
                if text:
                    unfit.setdefault(t["trip"], []).append(
                        f"[{lab['category']}] {text}")

    labelled = 0
    for out_row, (t, row_cells) in enumerate(zip(trips, cells), 2):
        for i, cell in enumerate(row_cells, 1):
            new = sheet.cell(row=out_row, column=i, value=cell.value)
            if cell.number_format and cell.number_format != "General":
                new.number_format = cell.number_format
        mine = per_trip.get(t["trip"], {})
        total = 0
        for k, (cat, _) in enumerate(CATEGORY_COLUMN):
            subs = mine.get(cat) or []
            total += len(subs)
            sheet.cell(row=out_row, column=width + 1 + k,
                       value="; ".join(subs) if subs else None)
        sheet.cell(row=out_row, column=width + 1 + len(CATEGORY_COLUMN),
                   value=total or None)
        notes = unfit.get(t["trip"]) or []
        sheet.cell(row=out_row, column=width + 2 + len(CATEGORY_COLUMN),
                   value="\n".join(notes) if notes else None)
        labelled += total

    for i in range(1, width + len(appended) + 1):
        c = sheet.cell(row=1, column=i)
        c.fill = HEAD_SOURCE if i <= width else HEAD
        c.font = HEAD_FONT
        c.alignment = Alignment(vertical="center", wrap_text=True)
    sheet.row_dimensions[1].height = 32
    sheet.freeze_panes = sheet.cell(row=2, column=1)
    for k, name in enumerate(appended):
        col = width + 1 + k
        sheet.column_dimensions[get_column_letter(col)].width = \
            70 if name.startswith("sub_unclassified") else 30
        for r in range(2, sheet.max_row + 1):
            sheet.cell(row=r, column=col).alignment = Alignment(
                vertical="top", wrap_text=True)

    book.save(path)

    unclassified = sum(len(v) for (c, s_), v in counts.items()
                       if s_ == UNCLASSIFIED)
    return {"addressed": addressed, "counts": counts, "ordered": ordered,
            "unclassified": unclassified, "labelled": labelled,
            "undecided": undecided_total, "unfit_trips": len(unfit),
            "columns": width + len(appended)}


def report(stats: Dict[str, Any], trips: List[Dict[str, Any]]) -> None:
    print("\n" + "=" * 70)
    print("MOST FREQUENT SUB-CATEGORY IN EACH CATEGORY")
    print("=" * 70)
    for name, _, _ in CATEGORIES:
        rows = [(s_, v) for (c, s_), v in stats["ordered"] if c == name]
        denom = stats["addressed"].get(name, 0)
        print(f"\n  {name}   ({denom} trip(s) with evidence)")
        if not rows:
            print("    nothing labelled")
            continue
        for sub, trip_set in rows[:6]:
            pct = f"{100 * len(trip_set) / denom:.0f}%" if denom else "-"
            flag = "   <-- fit no sub-category" if sub == UNCLASSIFIED else ""
            print(f"    {len(trip_set):>5}  {pct:>5}  {sub}{flag}")
        if len(rows) > 6:
            print(f"    ... {len(rows) - 6} more on the sheet")
        if denom:
            total = sum(len(v) for _, v in rows)
            print(f"    {total} label(s) over {denom} trip(s)"
                  f" = {total / denom:.2f} per trip")

    print("\n  A trip can carry more than one sub-category in a category, so")
    print("  the percentages above are of trips with evidence in that category")
    print("  and do not add to 100.")

    if stats["labelled"]:
        share = 100 * stats["unclassified"] / stats["labelled"]
        print(f"\n  Unclassified: {stats['unclassified']} of {stats['labelled']}"
              f" label(s), {share:.0f}%, across {stats['unfit_trips']} trip(s).")
        print("  Their evidence is in sub_unclassified_evidence on sheet two.")
        if share > 15:
            print("  CHECK  Over 15% fit nothing. The taxonomy is missing")
            print("         something real. Read that column, add what it shows")
            print(f"         to the taxonomy JSON, and rerun with --taxonomy")
            print("         to relabel without rediscovering.")

    if stats.get("undecided"):
        print(f"\n  NOTE   {stats['undecided']} label(s) sit on trips with no")
        print("         business decision. They are in Total and in Agree %'s")
        print("         denominator, so Agree % reads low on any sub-category")
        print("         where that number is large.")


def main() -> int:
    p = argparse.ArgumentParser(description="Sub-category analysis of golden results.")
    p.add_argument("--input", default=None,
                   help="defaults to the newest golden_scored_*.xlsx")
    p.add_argument("--taxonomy", default=None,
                   help="reuse an agreed taxonomy JSON instead of discovering one")
    p.add_argument("--env", default=None,
                   help="folder (or file) holding the service's .env, when the "
                        "batch tree does not sit beside the service")
    p.add_argument("--max-tokens", type=int, default=MAX_TOKENS,
                   help=f"model output budget per call (default {MAX_TOKENS})")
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
        print("       Looked at:")
        for entry in _ENV_SEARCHED:
            mark = "  <-- found" if Path(entry).is_file() else ""
            print(f"         {entry}{mark}")
        print("       If the service's .env is somewhere else, point at it:")
        print("         --env ..\\med_nec_api")
        print("       or set the variables in this shell:")
        print('         $env:CLAUDE_BASE_URL="https://<resource>/anthropic"')
        print('         $env:CLAUDE_DEPLOYMENT_NAME="<deployment>"')
        print('         $env:AZURE_CLIENT_ID="<managed identity client id>"')
        return 1

    path = find_input(args.input)
    trips, headers, cells = read_golden(path)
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
    global DEBUG_DIR
    DEBUG_DIR = GOLDEN_OUT / "debug" / stamp
    started = time.perf_counter()

    if args.taxonomy:
        tax = annotate_axes(json.loads(
            Path(args.taxonomy).read_text(encoding="utf-8")))
        print(f"\ntaxonomy  : reusing {Path(args.taxonomy).name}")
        tax_path = Path(args.taxonomy)
    else:
        print("\nPASS 1  discovering sub-categories")
        tax = discover(client, trips, args.max_tokens)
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
    labels = assign(client, trips, tax, args.workers, args.max_tokens)

    print("\nPASS 3  building the report")
    out = GOLDEN_OUT / f"subcategories_{stamp}.xlsx"
    stats = build_report(out, trips, headers, cells, tax, labels)

    print(f"\nelapsed   : {time.perf_counter() - started:.1f}s")
    print(f"report    : {out.resolve()}")
    print(f"taxonomy  : {tax_path.resolve()}")
    report(stats, trips)

    print(f"\n  Two sheets. 'By comparison' is one row per sub-category:")
    print("  how often it appears and where the model and the business differ.")
    print(f"  'Trips with sub-categories' is your source sheet, "
          f"{stats['columns']} columns,")
    print("  with the labels joined onto each row.")
    print(f"\n  The full definitions are in {tax_path.name}, so the taxonomy")
    print("  can be edited there and fed back with --taxonomy.")
    print("\n  Once the taxonomy has been reviewed by someone clinical, rerun")
    print("  with --taxonomy so the labels stay fixed between runs. Two reports")
    print("  built on two different taxonomies cannot be compared.")
    print("\n  These files carry patient identifiers. OneDrive, not a repo.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
