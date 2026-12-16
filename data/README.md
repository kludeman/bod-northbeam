# Northbeam Services data pack

Three exports from Northbeam's systems, plus the key performance indicator (KPI) definitions to map them to. All data is synthetic.

- `gl_export.csv`: general ledger lines, December 2025 to November 2026 (entry_id, date, account, description, debit, credit)
- `billing_invoices.csv`: invoices from the billing system (invoice_id, customer, invoice_date, amount, status, paid_date)
- `crm_opportunities.csv`: opportunities from the customer relationship management (CRM) system (opp_id, account, stage, amount, close_date, owner, notes)
- `target_kpis.md`: the KPIs the operating partner wants and how each is defined

The exports were pulled on December 5, 2026. They come straight from the source systems, and nobody has cleaned them.
