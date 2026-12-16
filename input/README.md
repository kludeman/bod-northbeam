# input/

Put the files to process here. The pipeline reads this folder by default (`run.py propose`).

Required, with exactly these names:
- `gl_export.csv` (entry_id, date, account, description, debit, credit)
- `billing_invoices.csv` (invoice_id, customer, invoice_date, amount, status, paid_date)
- `crm_opportunities.csv` (opp_id, account, stage, amount, close_date, owner, notes)
- `target_kpis.md` (the KPI definitions and the Q1 2027 target; the independent check reads the target from it)

Everything here except this file is gitignored, so company data is never committed.
To try the sample pack: `cp data/*.csv data/target_kpis.md input/` (from the repo root).
