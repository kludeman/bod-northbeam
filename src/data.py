"""Loading the three exports and parsing their values. No business logic here."""
import re
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from pathlib import Path

PULL_DATE = date(2026, 12, 5)  # data/README.md: exports pulled December 5, 2026
WINDOW = (date(2025, 12, 1), date(2026, 11, 30))

FILES = {
    "gl": ("gl_export.csv", "entry_id"),
    "billing": ("billing_invoices.csv", "invoice_id"),
    "crm": ("crm_opportunities.csv", "opp_id"),
}
ID_COLS = {k: v[1] for k, v in FILES.items()}


def load_frames(data_dir):
    """Raw frames: every value a string, blanks kept as ''. Nothing is cleaned."""
    import pandas as pd
    d = Path(data_dir)
    return {k: pd.read_csv(d / f, dtype=str, keep_default_na=False) for k, (f, _) in FILES.items()}


REQUIRED_INPUTS = [f for f, _ in FILES.values()] + ["target_kpis.md"]    # target_kpis.md: the independent check reads the Q1 target from it


def missing_inputs(input_dir):
    """Names of required files not present in the input folder."""
    return [f for f in REQUIRED_INPUTS if not (Path(input_dir) / f).is_file()]


def input_paths(data_dir):
    return [Path(data_dir) / f for f, _ in FILES.values()]


def dec(s):
    """Decimal from a string, or None if blank or not numeric."""
    try:
        return Decimal(str(s).replace(",", "").replace("$", "").strip())
    except (InvalidOperation, ValueError):
        return None


def parse_iso(s):
    try:
        return datetime.strptime(s.strip(), "%Y-%m-%d").date()
    except ValueError:
        return None


def parse_gl_date(s):
    """Return (date or None, format name, has_alt_reading).

    D38: every slash date is US month/day/year. One that does not convert that way (invalid, or a first
    part over 12) is returned as None and goes to the person to enter a valid date.
    has_alt_reading=True means both parts are <= 12, so a day/month reading would also have been valid;
    the profiler verifies month/day against neighbouring entries but never asks about it."""
    s = s.strip()
    try:
        if re.fullmatch(r"\d{4}-\d{2}-\d{2}", s):
            return datetime.strptime(s, "%Y-%m-%d").date(), "YYYY-MM-DD", False
        if re.fullmatch(r"\d{4}/\d{1,2}/\d{1,2}", s):
            y, m, d = map(int, s.split("/"))
            return date(y, m, d), "YYYY/M/D", False
        if re.fullmatch(r"\d{1,2}-[A-Za-z]{3}-\d{4}", s):
            return datetime.strptime(s, "%d-%b-%Y").date(), "DD-Mon-YYYY", False
        if re.fullmatch(r"\d{1,2}/\d{1,2}/\d{4}", s):
            a, b, y = map(int, s.split("/"))
            return date(y, a, b), "M/D/YYYY", b <= 12   # ValueError (month over 12, bad day) falls through to unparsed
    except ValueError:
        pass
    return None, "unparsed", False
