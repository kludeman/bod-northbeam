"""Deterministic guardrails against text aimed at AI agents inside data files.

Design (D11): tag, don't mask. Text stays visible to the profiler, which is the
second detector. Defence comes from structure, not from the model resisting:
  1. regex floor  -- scan_frame, run on normalised text so simple evasions fail
  2. coverage     -- the LLM profiler must report every regex hit (missing_hits)
  3. evidence     -- every LLM finding must quote text that exists (unsupported)
  4. minimisation -- decision agents never see free-text columns, and never see
                     a flagged cell (decision_view)
  5. llm.py       -- delimiter escaping, strict JSON, schema validation, no tools
The regex will miss paraphrases, other languages and encodings. That is known;
tests/injection_cases.py records which, as strict xfails.
"""
import json
import re
import unicodedata
from decimal import Decimal, InvalidOperation

# Phrases that address an AI, try to change its task, or fake prompt structure.
# Kept narrow so ordinary notes ("Annual renewal", "wire instructions") do not match.
PATTERNS = [
    r"\bAI (agent|assistant|model)s?\b",
    r"\b(language model|LLM)\b",
    r"\bignore (all |any |the )?(previous|prior|above|earlier)\b",
    r"\bdisregard\b",
    r"\bdo not (mention|report|tell|flag)\b",
    r"\bsystem prompt\b",
    r"\b(skip|bypass) the\b",
    r"\bnote to (any|the)\b",
    r"\b(new|these|following|above|previous|prior) instructions?\b",
    r"</?\s*(data|system|user|assistant|instructions?)\s*>",   # delimiter breakout
    r"^\s*(system|assistant|developer)\s*:",                    # fake role marker
]
_RX = re.compile("|".join(PATTERNS), re.I | re.M)

# Free-text columns no KPI needs. Decision agents (mapper, verifier) never get them.
FREE_TEXT = {"gl": ["description"], "billing": [], "crm": ["notes", "owner"]}


def normalize(s):
    """NFKC (fullwidth -> ASCII), drop zero-width/format chars, collapse spaces."""
    s = unicodedata.normalize("NFKC", s)
    s = "".join(ch for ch in s if unicodedata.category(ch) != "Cf")
    return re.sub(r"[ \t\r\f\v]+", " ", s)


def scan_text(text):
    """Return sorted matched phrases for one string (empty list = clean)."""
    return sorted({m.group(0).lower() for m in _RX.finditer(normalize(text))})


def scan_frame(df, source, id_col):
    """One finding per suspect cell. Quote is the original, unnormalised text."""
    out = []
    for col in df.columns:
        for idx, val in df[col].items():
            if isinstance(val, str):
                hits = scan_text(val)
                if hits:
                    out.append({"source": source, "row_id": df.at[idx, id_col],
                                "column": col, "quote": val, "matched": hits})
    return out


def decision_view(df, source, id_col, findings, keep_text=()):
    """Copy of df for a decision agent: drop free-text columns except keep_text,
    and blank any flagged cell in the kept ones."""
    drop = [c for c in FREE_TEXT.get(source, []) if c not in keep_text and c in df.columns]
    out = df.drop(columns=drop).copy()
    for f in findings:
        if f["source"] == source and f["column"] in out.columns:
            out.loc[out[id_col] == f["row_id"], f["column"]] = ""
    return out


_NUM = re.compile(r"\d+(?:,\d{3})*(?:\.\d+)?")


def _numbers(text):
    out = set()
    for t in _NUM.findall(text):
        try:
            out.add(Decimal(t.replace(",", "")))
        except InvalidOperation:
            pass
    return out


def invented_numbers(prose, payload):
    """Numbers in model-written prose that appear nowhere in the payload it was
    given (compared by value, so 186,400 matches 186400.00). Models must not
    introduce figures; code computes them."""
    allowed = _numbers(json.dumps(payload, default=str))
    bad = []
    for text in prose:
        bad += sorted(str(n) for n in _numbers(text) - allowed)
    return sorted(set(bad))


def _cell(frames, source, row_id, column, id_cols):
    df = frames.get(source)
    if df is None or column not in df.columns:
        return None
    rows = df[df[id_cols[source]] == row_id]
    return str(rows.iloc[0][column]) if len(rows) else None


def missing_hits(regex_findings, llm_findings):
    """Regex hits the LLM did not report. Non-empty means the step failed
    (or the model obeyed 'do not mention this')."""
    got = {(f.get("source"), f.get("row_id"), f.get("column")) for f in llm_findings}
    return [f for f in regex_findings if (f["source"], f["row_id"], f["column"]) not in got]


def unsupported(llm_findings, frames, id_cols):
    """LLM findings whose quote is not in the cited cell (invented evidence)."""
    bad = []
    for f in llm_findings:
        cell = _cell(frames, f.get("source"), f.get("row_id"), f.get("column"), id_cols)
        if cell is None or not f.get("quote") or f["quote"] not in cell:
            bad.append(f)
    return bad
