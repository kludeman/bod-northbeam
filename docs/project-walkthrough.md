# Northbeam KPI baseline: project walkthrough

## 1. What it does, and what it produced

Three messy exports (general ledger, billing, CRM) go in. A reconciled KPI baseline that a person has reviewed and signed comes out, with every number traced to source rows.
The analyst weeks of cleaning, mapping and reconciling become one run with two human decisions.

On the sample pack (616 ledger lines, 444 invoices, 85 opportunities, 32 ledger labels), the released run reports:

| KPI (trailing 12 months unless noted) | Value | Source |
|---|---|---|
| Revenue (invoice-based) | 30,263,450.00 | billing, non-void, by invoice date |
| Gross margin | 38.41% | 11,624,314.49 / 30,263,450.00 |
| EBITDA | 5,393,858.17 | revenue less cost of delivery and operating expense |
| Top-10 customer concentration | 52.20% | 15,798,650.00 / 30,263,450.00 |
| Pipeline coverage, Q1 2027 | 2.98x | 10,446,000.00 / 3,500,000 (includes OPP-3185, see section 4) |
| Ledger vs billing reconciliation | 11 of 12 months within $1.00 | August 2026 differs by 186,400.00: one manual ledger accrual, JE-70443, with no invoice |

The independent recalculation agreed with calc on every record (0 problems). DSO is reported monthly and flagged for the early months, because the data starts in December 2025 and so has no opening receivables.

## 2. Architecture and each agent's job

![Architecture: input files to profile and map, verify the mapping, human approval, calculate, verify the results, human release, output report](architecture.svg)

| Agent / stage | Job | Model or code |
|---|---|---|
| Profiler | Find data-quality issues, rate severity, say what is fixable vs needs a person. The model can raise severity, never lower it. | code finds; model triages |
| Mapper | Propose a KPI bucket for each ledger label, with confidence and reason. | model |
| Verifier (mapping) | Check signs, completeness, double counting, lookalike labels; challenge the reasoning; reject back to the mapper with a reason. | code + model |
| Calc | Every number. `Decimal`, each KPI carries numerator, denominator, adjustments, source rows. | code only |
| Verifier (results) | Recompute from the raw CSVs with a separate implementation and assert the three traceability links. | code only |
| Approver (a person) | Approve mapping and decisions before any calculation; release the final baseline. | person |

The split is the design: models read and propose, code decides. No model has tools or file access, and none does arithmetic.

## 3. Orchestration, state, tool choices, scaling up

- **One command:** `run.py go` chains it all with a progress page; the two gates are forms in a browser.
- **State:** one JSON file per run, written (atomically) after every step. A step that fails validation retries twice, then stops and asks a person. Reject loop: at most 2 sends back to the mapper, then it escalates.
- **Gates:** approval and release are written only by the UI process, bound by hash to the input files and the exact decisions or result files. If anything changes after signing, calc or publish refuses. A test enforces that only the UI can sign.
- **Tool choices:** Python, pandas; one function for every model call (live and recorded replay); standard-library web server; no database, no framework. Small enough to explain end to end.
- **At enterprise scale:** a workflow orchestrator and job queue instead of a thread, warehouse tables (Databricks, for example) for file upload/ingestion, lineage and run history, single sign-on and signed approvals instead of local hash records, a secrets manager, a model gateway with cost and rate controls, and an evaluation harness run on every prompt change.

## 4. How you'd know the output is right

- **Traceability, asserted by separate code:** value = numerator / denominator; numerator = listed source rows plus named adjustments; each row exists in the source file with that amount.
- **Reconciliation:** ledger revenue vs billing, monthly, $1.00 tolerance; each gap itemised to rows and must sum exactly or calc stops.
- **EBITDA bridge:** total ledger expense = cost of delivery + opex + D&A + interest + taxes, by month and for the period.
- **Injection:** the CRM row OPP-3185 carries text aimed at an AI. It was quarantined, never followed, shown on a red card, and I chose to include its data. The 2,400,000.00 amount is in pipeline coverage by that decision, with coverage without it shown as a memo.
- **Tests:** 266 pass. 11 more are marked expected-failure on purpose: the pattern scan catches 8 of 19 attack cases in the corpus and the other 11 stay visible.
- **Not verified:** a shared misreading of a KPI definition; approval integrity beyond one machine; the model-as-second-detector layer live against the corpus; the pages across real browsers; findings against an answer key.

## 5. How it got built, what broke, where I stepped in

- **AI tools:**  This build was developed in a single agent profile session within my personal Hermes Agent stack, using Claude Sonnet 5.5 for the model (with some light Opus 5.5 review).  Clean agent profile: a new agent with no prior history, started with only the core Hermes setup and the SOUL.md included under docs (docs/builder-agent-SOUL.md). Anything the agent created for itself during the sessions (such as skills) is part of this build. Intentionally done so there is one clean history. The agents inside the baseline tool call the model named in .env file and use the key that is there (Anthropic API - Sonnet 5.5 used for my testing).
- **First prompt to result:** A first-pass brief set the rules (models propose, code computes, data is data, plan before building). The agreed plan (10 challenges to the spec, recorded in `docs/decisions.md`) came before any code.
- **One prompt that didn't work, and the fix:** the first approval form deliberately asked about six GL dates that could be read day/month or month/day. I decided all slash dates are US month/day/year (D38), so those questions should have gone away. They came back: the profiler model still raised the "ambiguous dates" finding to needs-human. Rewording the prompt was not the fix. The fix was a code rule: a finding already covered by a human decision is locked, and the model may comment on it but not raise it (D15, D45). The same run showed the model restating a quarantined note as a new issue; that is now suppressed when its rows are already covered (D46).
- **What broke:** the model rejected a `temperature` argument on the first live call, which a too-lenient test fake had hidden (D14); an exact-match duplicate rule found 3 of 5 pairs (D17); the approval page rendered zero cards in a browser while every API test passed; after I set dates on one card the Approve button stayed disabled (stale state after autosave, found by me in the browser, fixed with a regression test); the live model keeps adding some unnecessary cards (backlog).
- **Where the AI helped**: challenging the spec before any code; writing the profiler, mapper, verifier, calculation and the independent recompute; writing the 266 tests and the browser stand-in checks; reading live-run failures and proposing fixes.
- **Where I stepped in:** set the rules and approved a plan before any code. Made the business calls: all slash dates are US month/day/year; enter the missing paid dates first, with exclude or treat-as-unpaid only as workarounds; a keep flag per duplicate posting; which way a customer-name merge goes; keep the OPP-3185 numbers, then include-or-suppress for a row from any file. Pushed for human-readable pages and tables over raw JSON and markdown. Caught by hand a bug every automated test had missed (Approve stayed disabled after dates were set).

## 6. Another week, the second acquisition, and one opinion

- **Second acquisition:** reuse the profiler checks, guardrails, gates, calc and its independent check. Learn an approved-mapping library (label to bucket, customer aliases, CRM names) so the next mapping arrives pre-filled and only new items need review.
- **Another week:** recognise void-and-reissue pairs in code instead of asking; a lineage drill-down tool; replay or continue a past run from `go`; production concurrency; a fuzzy name matcher with confidence scores; a live test of the profiler against the injection corpus; a model review pass over calculated results; real-browser testing; the line-level resolution view. And a lot more testing, especially of failure cases.  More items are listed in `docs/decisions.md`.
- **One opinion about agent tooling:** limit the need for the model - deterministic code for as much as you can on the decisions, and AI models to make data fit the code.  Don't rely on the model to just "get it right" all the time.

## 7. Note to the operating partner: running this for every new acquisition

- **What it is:** a repeatable pipeline. Each new company's three exports go in, the model sees what it can resolve, a person approves the judgement calls, and a signed, traceable baseline comes out in one sitting.
- **Platform:** a small service with a job queue, a warehouse for run history and lineage, tracking for approvals, and a model gateway. 
- **Cost drivers:** 
  - model calls (3 per run on the sample; the profiling call was about 37,000 tokens in and 1,600 out, measured once), reviewer time at the approval gate (the largest cost).  Costs will scale with data volumes.
    - Side note: About $2.50 of API spend in total for all development and testing across two days, many live runs included. That is a build total, not a cost per run. The code does not yet log token use per run, so a per-run figure is a measurement still to take. The sample is small (about 1,100 source rows), so the build total also understates a real company's cost.
  - Engineering time to adapt definitions and mappings to each company, and data-access work.
- **Risks:** a KPI definition that differs between companies is not caught by the checker (a person must judge it); local approval records are not enterprise-grade; models can raise unneeded questions or miss subtle injection; per-company assumptions (dates, window) need to be set; and size: a real ledger of hundreds of thousands of lines will not fit in one profiling call, so chunking the free-text review is needed before scaling (not built).
- **Timeline (rough, from a prototype on synthetic data; to be revised after a pilot):** these are planning phases, not commitments. I have not put calendar durations on them because nothing measured supports one yet.
  1. **Pilot on one real acquisition.** Learn how much reviewer time and per-company adaptation real files need. This is the main source of uncertainty, and its result sets the durations for everything after it.
  2. **Harden for repeat use.** Single sign-on and signed approvals, a job queue and run history in a warehouse, splitting the free-text review for large ledgers, and real-browser testing.
  3. **Each new acquisition after that.** Mostly reviewer time at the two approval gates plus mapping adjustments. The pilot would produce the first measured figure for this.
