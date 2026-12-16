# Northbeam KPI baseline

Three raw exports (general ledger, billing, CRM) go in. A reconciled KPI baseline that a person has signed comes out, with
every number traced to source rows. Language models read and propose. Code computes every number. A person approves twice.

## Run it

```
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
cp .env.example .env            # set ANTHROPIC_API_KEY and LLM_MODEL (a model ID). Never commit .env.
cp data/*.csv data/target_kpis.md input/                # put the files to process in input/ (here: the sample pack). See input/README.md
.venv/bin/python -I run.py propose                      # profile, map, verify the mapping; stops at the human gate
.venv/bin/python -I run.py ui output/runs/<run>         # open http://127.0.0.1:8765/ , review, press Approve
.venv/bin/python -I run.py resume output/runs/<run>     # calc + independent check; stops at the release gate
                                                        # open http://127.0.0.1:8765/release , review, press Release
.venv/bin/python -I run.py resume output/runs/<run>     # publishes output/baseline/
```
Always use `python -I`. Replay mode needs no key: `LLM_MODE=replay` plays back the recorded model replies in `fixtures/`.
Tests: `.venv/bin/python -I -m pytest` (232 pass, 11 expected failures that document known gaps in the injection regex).

## The flow

```
PROFILE -> MAP -> VERIFY_MAP -> [human: approve mapping + decisions] -> CALC -> VERIFY_RESULTS -> [human: release] -> DONE
              ^------ reject (max 2, then escalate) ------|
```
State is a JSON file per run (`output/runs/<run>/state.json`) written after every step. Each step returns a validated verdict;
a failure retries twice, then escalates to the human. Nothing is calculated until the approval record exists, and calc refuses to
read anything but the hashed approval snapshot.

| Stage | Who | What it does |
|---|---|---|
| PROFILE | code + LLM (`prompts/profiler.md`) | Deterministic checks find the issues. The model triages severity and can only raise it. |
| MAP | LLM (`prompts/mapper.md`) | Proposes a KPI bucket per GL account label, with confidence and rationale. |
| VERIFY_MAP | code + LLM (`prompts/verifier.md`) | Code checks sign, completeness, double counting, lookalike labels. The model challenges rationale. A reject goes back to MAP with the reason. |
| APPROVE_MAPPING | person, in the UI | Decisions with a recommendation are pre-filled. Anything without a clear answer is blank and blocks approval. |
| CALC | code only (`src/calc.py`) | Decimal arithmetic. Each KPI carries numerator, denominator, adjustments and source rows. |
| VERIFY_RESULTS | code only (`src/verify_calc.py`) | A separate implementation recomputes from the CSVs and asserts value = num/den, num = rows + adjustments, every row exists in the source with that amount. |
| APPROVE_RELEASE | person, in the UI | Signs a hash of the exact result files. The pipeline then publishes `output/baseline/`. |

## Guardrails

- **Models never do arithmetic.** Model replies are JSON validated against a schema; prose may not contain figures that are not in the payload.
- **Data is data.** Text in the files that addresses an AI is tagged and quarantined with its row ID, never followed, and reported in `dq_report.md`.
  The model sees data in delimiters, with no tools and no file access, and single-object JSON replies only. Layers and known gaps: decisions D6, D11, D13.
- **Approvals cannot be written by the pipeline.** Only the UI process writes `approval_record.json` and `release_record.json`; a test enforces that only `ui.py`
  calls `approve()` and `release()`. Each record holds a sha256 over the signed content, the signer, the time and the input-file hashes. If any of it changes, calc or publish refuses.
- **Reconciliation:** GL revenue vs billing by month at a $1.00 tolerance. Every difference is itemised to rows and must sum exactly or calc stops.
- **EBITDA bridge:** total GL expense = cost of delivery + opex + D&A + interest + taxes, asserted by month and for the period.

## What you get

`output/` holds the committed output of the submitted run (`run-20261215-180430`, run on the sample pack in `data/`, approved and released by a person). A new run writes a new folder under `output/runs/`; only `output/baseline/` and `output/runs/` are tracked by git. `output/baseline/` (hash-verified): `kpi_summary.md` (readable), `kpi_results.json` (exact values), `lineage.csv` (one row per source row used,
with its role), `verify_calc_report.json`, `release_record.json`, `approved_snapshot.json` and `approval_record.json` (every decision and mapping, as signed),
`dq_report.md` and `dq_findings.json` (every issue, severity, what was fixed automatically, what needed a person), `mapping_proposal.json`.
Full run history including the signed decisions is in `output/runs/<run>/`.

## Definitions chosen (all in `docs/decisions.md`)

Revenue is invoice-based (billing `invoice_date`, non-void), not recognition-based (D29). All GL slash dates are US month/day/year (D38).
DSO is reported once if paid dates were entered, otherwise both ways with a human-chosen headline (D31, D39). Early DSO months are flagged
`partial_history` from the computed payment lag (D32, D47). Pipeline coverage lists included and excluded stages explicitly (D33).
Customer name merges and duplicate GL entries are human decisions with a recommendation (D40, D41).

Input folder: `input/` must hold `gl_export.csv`, `billing_invoices.csv`, `crm_opportunities.csv` and `target_kpis.md`; `propose` stops with a clear message if any is missing.
The pull date (2026-12-05) and the 12-month window are constants in `src/data.py` for this data pack; a different company's files would need those changed (not parameterised yet).

## What is verified and what is not

Verified: 232 tests, including hand-computed numbers on a small dataset, tampering with results and lineage, signing and hash binding, and the approval and
release pages driven by their real scripts against a live server. On the real data the independent recompute agrees with calc on every record.

Not verified, or limits:
- **A shared misreading of a KPI definition is not caught.** The checker encodes the same definitions as calc; only a person can judge them.
- **Approval integrity is local.** A process with file access on the same machine could forge a record. The hash, name and time make that visible, not impossible. The enterprise answer is SSO and signed approvals.
- **Injection defence is layered, not complete.** The regex layer catches 8 of the 19 attack cases in `tests/injection_cases.py`; the other 11 are recorded as expected failures (the other layers are meant to cover them). The model-as-second-detector layer has not been run live against that corpus.
- **No LLM review of the calculated results.** Numbers are checked by code only.
- **The pages were checked through a DOM shim, not by eye.**
- The profiler's data-quality findings were validated against the data I found, not against an answer key.

## Second acquisition and next steps

What is reusable: the profiler checks, the guardrails, the approval and release gates, calc and its independent check. What it would learn: an approved-mapping library
(label to bucket, customer aliases, CRM name map) that pre-fills the next mapping, so the human only reviews what is new. Listed with other deferrals under
"Another week" in `docs/decisions.md`.

## Layout

`src/` code (`llm.py` is the only model call site) · `prompts/` every prompt the agents run on · `tests/` · `fixtures/` recorded model replies for replay ·
`docs/decisions.md` every decision with its reason · `output/` the committed run and released baseline · `input/` the files to process (gitignored) · `data/` the sample pack the tests use.
