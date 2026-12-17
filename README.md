# Northbeam KPI baseline

Give it three exports from a company (general ledger, billing, CRM). It gives back a KPI baseline that a person has reviewed and signed,
where every number can be followed back to the rows it came from.

Language models read the files and make proposals. **Code does all the math.** A person makes the judgement calls, twice: once before
anything is calculated, once before the baseline is released.

## Try it

```
Clone the repository: 
git clone --depth 1 https://github.com/kludeman/bod-northbeam.git

Set it up:
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
cp .env.example .env  # add ANTHROPIC_API_KEY and LLM_MODEL (a model ID). .env is never committed.
cp data/*.csv data/target_kpis.md input/   # the files to process go in input/ (here, the sample pack)

Run it:
.venv/bin/python -I run.py go
```

That one command starts a run and opens a progress page in your browser. From there:

1. **It reads and proposes on its own** (usually under a minute): checks the data for problems, proposes where each ledger account belongs, and double-checks the proposal.
2. **You review and approve.** The page opens a form with every question that needs a person, a recommendation where there is one, and the evidence.
3. **It calculates and re-checks every number** with a second, separate piece of code. You then see the results and press Release.
4. **It publishes the baseline** to `output/baseline/` and shows the report. The command exits by itself once the report is on screen.

**Each run adds a folder and replaces the baseline.** Every `go` creates a new `output/runs/run-<date>-<time>/` (kept, never overwritten) and, once you release it,
replaces everything in `output/baseline/` with that run's files. Old runs stay in `output/runs/` for the record. Delete the ones you don't need.

Handy to know:
- Always run Python as `.venv/bin/python -I` (the `-I` ignores stray environment settings).
- (ROUGH TEST ONLY) No API key? `LLM_MODE=replay .venv/bin/python -I run.py go` plays back recorded model replies from `fixtures/`. It works only on the sample pack the replies were recorded against: other files or edited prompts have no recorded reply and stop with "no recorded response".
- Port busy? Add `--port 8800`. Don't want the browser opened? Add `--no-open`.
- Something odd? Start with `ANTHROPIC_LOG=info` to see each model call.
- Each `go` starts a new run. To go step by step instead, see `propose`, `ui` and `resume` at the top of `run.py`.
- Tests: `.venv/bin/python -I -m pytest` (266 pass; 11 are marked "expected failure" on purpose, see below).

## What you get

`output/baseline/` holds the latest released baseline: exact copies of the files in the run that was released, plus `FROM_RUN.txt` naming that run. Nothing else is added.
`output/baseline-submitted/` is a frozen copy of the baseline that was submitted. `go` never touches it, so a new run cannot overwrite it.
Each run's own folder (`output/runs/<run>/`) also holds its working files, including `dq_report.md`, a plain-text copy of the data-quality findings written at the first step.

| File | What it is |
|---|---|
| `report.html` | **Start here.** The readable report: monthly KPIs, ledger-vs-billing reconciliation, EBITDA bridge, customer concentration, pipeline coverage, every data issue found, and the decisions and mapping as signed. |
| `kpi_results.json` | Every KPI value, exact, with its numerator, denominator and adjustments. |
| `lineage.csv` | One line per source row used, saying which number it fed and in what role. |
| `approved_snapshot.json`, `approval_record.json` | What the person decided, who signed and when. |
| `verify_calc_report.json` | The second, independent recalculation and whether it agreed. |
| `release_record.json` | The release signature and a fingerprint of the exact files released. |
| `dq_findings.json`, `mapping_proposal.json` | The data-quality findings and the proposed account mapping. |

## How it works

Each run is a short series of stages, with its state saved to disk after every step. A step that fails retries twice, then stops and asks a person.

```
PROFILE -> MAP -> VERIFY_MAP -> [you approve] -> CALC -> VERIFY_RESULTS -> [you release] -> DONE
             ^---- sent back with a reason (max 2 times, then it asks you) ----|
```

| Stage | Done by | Job |
|---|---|---|
| PROFILE | code, then a model (`prompts/profiler.md`) | Code finds the issues. The model can raise how serious one is, never lower it. |
| MAP | a model (`prompts/mapper.md`) | Proposes a KPI bucket for each ledger account label, with confidence and a reason. |
| VERIFY_MAP | code, then a model (`prompts/verifier.md`) | Code checks signs, completeness and double counting. The model challenges the reasoning. A reject goes back to MAP. |
| Approve | you | Questions with a clear answer are pre-filled. Questions without one are blank and block approval. |
| CALC | code only | Does the math (`Decimal`, never floats). |
| VERIFY_RESULTS | code only | A separate implementation recomputes everything from the CSVs and compares. |
| Release | you | You sign a fingerprint of the exact result files. |

## Why you can trust a number

- **Models never calculate.** Their replies are checked against a schema, and any figure in their wording must already exist in the data they were given.
- **Every number traces to rows.** Value = numerator / denominator, the numerator = listed source rows plus named adjustments, and each row is checked to exist in the file with that amount. The independent code asserts all of it.
- **Ledger revenue is reconciled to billing every month** ($1.00 tolerance). Each gap is itemised to rows and must add up exactly, or the run stops.
- **Instructions hidden in the data are never followed.** Text aimed at an AI is tagged and quarantined, and the report lists it with its row ID. In the approval form it gets a red card at the top: include the row's data (only the text is ignored) or suppress the whole row. The models have no tools and no file access.
- **Nothing is calculated before you approve, and the pipeline cannot approve for you.** Only the approval page writes the signature records, and a test enforces it. If anything changes afterwards, calculation or publishing refuses to continue.

## Choices made for you to check

Revenue is invoice-based (billing invoice date, voids excluded), not recognition-based. Ledger dates are read as US month/day/year. DSO (days sales outstanding) is
flagged for early months where the data has no opening receivables. Pipeline coverage lists which stages are in and out. Duplicate postings, customer name merges and account
name matches are decisions you make. Every decision and its reason is in `docs/decisions.md`, along with what was deliberately left for another week.

## What is verified and what is not

Verified: 266 tests, including numbers worked out by hand on a small dataset, tampering with results and lineage, signing, and the two pages driven end to end against a real
server. On the sample data the independent recalculation agrees with calc on every record. A test also runs the whole `go` chain from start to published report.

Not verified, or limits:
- **A shared misreading of a KPI definition is not caught.** The checker uses the same definitions as calc. Only a person can judge those.
- **Approval is local.** Someone with file access on the same machine could forge a record. Hashes, names and times make that visible, not impossible. At enterprise scale this is single sign-on and signed approvals.
- **Injection defence is layered, not complete.** The pattern scan catches 8 of the 19 attack cases in `tests/injection_cases.py`. The other 11 are recorded as expected failures so they stay visible. The other layers are meant to cover them, but the model-as-second-detector layer has not been run live against that set.
- **The model sometimes raises extra, unnecessary questions** (for example, a void-and-reissued invoice that is already handled correctly). They are harmless to answer and are on the next-week list.
- **No model review of the calculated results.** Numbers are checked by code only.
- **The pages were tested with a scripted browser stand-in, not across real browsers.**
- The data-quality findings were checked against the data as I found it, not against an answer key.
- The pull date (2026-12-05) and the 12-month window are fixed for this sample pack, so another company's files would need those changed.
- **Only sample-sized data has been run** (about 1,100 source rows). The profiling step sends all distinct free text to the model in one call, so a very large ledger would need that step split up.

## The second acquisition

Reusable as is: the profiler checks, the guardrails, the approval and release gates, the calculation and its independent check. What it would learn is an approved-mapping
library (account label to KPI bucket, customer aliases, CRM names), so the next mapping arrives pre-filled and the person only reviews what is new. Details and the rest of the
backlog are in `docs/decisions.md` under "Another week".

## Where things are

`src/` code (`llm.py` is the only place a model is called) · `prompts/` every prompt the agents run on · `tests/` · `fixtures/` recorded model replies for replay ·
`docs/decisions.md` every decision with its reason · `docs/llm_sessions/` exports of the AI build sessions · `input/` the files to process (not committed) ·
`data/` the sample pack the tests use · `output/` the latest baseline and run history.
