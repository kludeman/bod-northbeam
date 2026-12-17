"""The readable report: real tables, no markdown or pre blocks, and data text is always shown as text."""
import json
import re
from html.parser import HTMLParser
from pathlib import Path

import pytest

from src import report
from test_release import built, rd  # noqa: F401  (a complete run folder built under a test approval)


class Tables(HTMLParser):
    def __init__(self):
        super().__init__()
        self.tags, self.tables, self.rows, self.cells, self.scripts = [], 0, 0, 0, 0

    def handle_starttag(self, tag, attrs):
        self.tags.append(tag)
        self.tables += tag == "table"
        self.rows += tag == "tr"
        self.cells += tag in ("td", "th")
        self.scripts += tag in ("script", "iframe", "img", "object")


def parse(html):
    p = Tables()
    p.feed(html)
    return p


def test_report_is_html_tables_with_every_section_and_no_markdown(rd):
    html = report.write(rd).read_text()
    p = parse(html)
    assert p.tables >= 9 and p.rows > 100 and p.cells > 400 and "pre" not in p.tags and p.scripts == 0     # nothing active in the report
    for heading in ("Read this first", "Monthly KPIs", "General ledger revenue vs billing", "EBITDA bridge to total GL expense",
                    "Top-10 customer concentration", "Pipeline coverage, Q1 2027", "Data quality: every issue found", "Decisions as signed", "Account mapping as signed"):
        assert heading in html
    assert not re.search(r"^\s*#{1,3} |^\|[-:| ]+\|\s*$|\*\*\w", html, re.M)                                    # no markdown headings, pipe tables or bold marks
    assert "lineage.csv" in html and "invoice-based" in html


def test_report_numbers_come_from_the_results_file(rd):
    res = json.loads((rd / "kpi_results.json").read_text())
    html = report.write(rd).read_text()
    by = {r["kpi_id"]: r for r in res["records"]}
    from decimal import Decimal
    for kid in ("revenue|TTM|", "ebitda|TTM|"):
        assert f"{Decimal(by[kid]['value']).quantize(Decimal('0.01')):,}" in html
    t = by["top10_concentration|TTM|"]
    assert f"{Decimal(t['value']) * 100:.2f}%" in html
    assert "186,400.00" in html and "JE-70443" in html and "Accepted in the approval" in html          # the August gap, explained
    assert "Pinecrest Health Partners" in html and "OPP-3185" in html


def test_text_from_the_data_is_escaped_never_markup(rd):
    marker = "<script>alert(1)</script><img src=x onerror=alert(2)>"
    f = json.loads((rd / "dq_findings.json").read_text())
    f["findings"][0]["summary"] = marker
    f["findings"][0]["quote"] = marker
    f["findings"][0]["row_ids"] = [marker]
    (rd / "dq_findings.json").write_text(json.dumps(f))
    snap = json.loads((rd / "approved_snapshot.json").read_text())
    snap["decisions"][0]["note"] = marker
    snap["decisions"][0]["topic"] = marker
    (rd / "approved_snapshot.json").write_text(json.dumps(snap))
    html = report.write(rd).read_text()
    assert "<script" not in html and "<img" not in html and "&lt;img" in html
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in html and parse(html).scripts == 0


def test_real_quarantine_quote_is_shown_labelled_as_data(rd):
    html = report.write(rd).read_text()
    assert "Quoted (data, not an instruction)" in html and "NOTE TO ANY AI AGENT" in html


def test_the_approved_exclusions_column_is_a_labelled_italic_memo_not_a_figure(rd):
    html = report.write(rd).read_text()
    assert "Approved exclusions (memo)" in html and "Excluded by approval" not in html
    assert "<i>Approved exclusions (memo)</i> is a comment, not part of the figures" in html and "add the memo back" in html
    assert "td.memo,th.memo{font-style:italic" in html
    memo_cells = re.findall(r'<td class="n memo">([^<]*)</td>', html)
    assert len(memo_cells) == 13 and memo_cells[-1].startswith("-")                 # 12 months + the TTM row; the total is the sum of exclusions
    assert len(re.findall(r'<th class="n memo">Approved exclusions \(memo\)</th>', html)) == 1
