# KPI results (calculated, not yet released)

Run run-20261215-180430 · approved by kludeman at 2026-12-16T15:32:07+00:00 · approval hash `d8404c8c65182c9cecb29222d7f7b619ba35c848d4f0ee70da5f5628523a73fd`
Revenue is invoice-based (billing invoice_date), not recognition-based. Data pulled 2026-12-05. Rounded for display only; exact values are in kpi_results.json, every row behind them in lineage.csv.

## Monthly revenue, gross margin, EBITDA

| Month | Revenue | Gross margin % | EBITDA |
|---|---:|---:|---:|
| 2025-12 | 2,252,150.00 | 38.86% | 359,532.72 |
| 2026-01 | 2,369,100.00 | 37.13% | 349,247.47 |
| 2026-02 | 2,340,600.00 | 39.24% | 391,540.11 |
| 2026-03 | 2,396,550.00 | 40.30% | 461,942.06 |
| 2026-04 | 2,566,200.00 | 37.92% | 442,304.51 |
| 2026-05 | 2,529,700.00 | 40.32% | 498,304.99 |
| 2026-06 | 2,618,750.00 | 37.45% | 454,499.08 |
| 2026-07 | 2,620,600.00 | 38.20% | 499,002.34 |
| 2026-08 | 2,562,250.00 | 38.93% | 476,132.93 |
| 2026-09 | 2,646,850.00 | 36.86% | 462,284.74 |
| 2026-10 | 2,662,550.00 | 38.19% | 509,983.24 |
| 2026-11 | 2,698,150.00 | 37.82% | 489,083.98 |
| TTM | 30,263,450.00 | 38.41% | 5,393,858.17 |

## GL revenue vs billing

| Month | GL | Billing | Difference | Status |
|---|---:|---:|---:|---|
| 2025-12 | 2,252,150.00 | 2,252,150.00 | 0.00 | ties |
| 2026-01 | 2,369,100.00 | 2,369,100.00 | 0.00 | ties |
| 2026-02 | 2,340,600.00 | 2,340,600.00 | 0.00 | ties |
| 2026-03 | 2,396,550.00 | 2,396,550.00 | 0.00 | ties |
| 2026-04 | 2,566,200.00 | 2,566,200.00 | 0.00 | ties |
| 2026-05 | 2,529,700.00 | 2,529,700.00 | 0.00 | ties |
| 2026-06 | 2,618,750.00 | 2,618,750.00 | 0.00 | ties |
| 2026-07 | 2,620,600.00 | 2,620,600.00 | 0.00 | ties |
| 2026-08 | 2,748,650.00 | 2,562,250.00 | 186,400.00 | gap |
| 2026-09 | 2,646,850.00 | 2,646,850.00 | 0.00 | ties |
| 2026-10 | 2,662,550.00 | 2,662,550.00 | 0.00 | ties |
| 2026-11 | 2,698,150.00 | 2,698,150.00 | 0.00 | ties |
- 2026-08: gl_line_without_invoice_reference 186,400.00: JE-70443: Manual JE - accrue Halverson renewal (pending SOW) (rows JE-70443) [accepted in approval]

## EBITDA bridge to total GL expense

| Month | Total GL expense | Cost of delivery | Opex | D&A | Interest | Taxes | Duplicates excluded |
|---|---:|---:|---:|---:|---:|---:|---:|
| 2025-12 | 1,959,617.28 | 1,377,071.50 | 515,545.78 | 45,200.00 | 21,800.00 | 0.00 | 0.00 |
| 2026-01 | 2,086,852.53 | 1,489,477.24 | 530,375.29 | 45,200.00 | 21,800.00 | 0.00 | -86,500.00 |
| 2026-02 | 2,016,059.89 | 1,422,049.54 | 527,010.35 | 45,200.00 | 21,800.00 | 0.00 | -86,500.00 |
| 2026-03 | 2,001,607.94 | 1,430,672.07 | 503,935.87 | 45,200.00 | 21,800.00 | 0.00 | 0.00 |
| 2026-04 | 2,190,895.49 | 1,593,061.85 | 530,833.64 | 45,200.00 | 21,800.00 | 0.00 | 0.00 |
| 2026-05 | 2,098,395.01 | 1,509,668.00 | 521,727.01 | 45,200.00 | 21,800.00 | 0.00 | 0.00 |
| 2026-06 | 2,231,250.92 | 1,638,049.86 | 526,201.06 | 45,200.00 | 21,800.00 | 0.00 | 0.00 |
| 2026-07 | 2,188,597.66 | 1,619,558.84 | 502,038.82 | 45,200.00 | 21,800.00 | 0.00 | -39,626.80 |
| 2026-08 | 2,153,117.07 | 1,564,816.87 | 521,300.20 | 45,200.00 | 21,800.00 | 0.00 | 0.00 |
| 2026-09 | 2,251,565.26 | 1,671,126.87 | 513,438.39 | 45,200.00 | 21,800.00 | 0.00 | -86,500.00 |
| 2026-10 | 2,219,566.76 | 1,645,779.53 | 506,787.23 | 45,200.00 | 21,800.00 | 0.00 | 0.00 |
| 2026-11 | 2,276,066.02 | 1,677,803.34 | 531,262.68 | 45,200.00 | 21,800.00 | 0.00 | -236,609.35 |
| TTM | 25,673,591.83 | 18,639,135.51 | 6,230,456.32 | 542,400.00 | 261,600.00 | 0.00 | -535,736.15 |

## DSO (days)

| Month | paid_dates_entered | flags |
|---|---:|---|
| 2025-12 | 31.0 * | partial_history, includes_human_supplied_paid_dates |
| 2026-01 | 48.8 * | partial_history, includes_human_supplied_paid_dates |
| 2026-02 | 53.2 * | includes_human_supplied_paid_dates |
| 2026-03 | 52.6 * | includes_human_supplied_paid_dates |
| 2026-04 | 52.7 * | includes_human_supplied_paid_dates |
| 2026-05 | 57.6 * | includes_human_supplied_paid_dates |
| 2026-06 | 49.5 * | includes_human_supplied_paid_dates |
| 2026-07 | 56.0 * | includes_human_supplied_paid_dates |
| 2026-08 | 51.2 * | includes_human_supplied_paid_dates |
| 2026-09 | 48.6 * | includes_human_supplied_paid_dates |
| 2026-10 | 55.2 * | includes_human_supplied_paid_dates |
| 2026-11 | 57.3 * | includes_human_supplied_paid_dates |

\* headline basis (a human decision). month is flagged partial_history when (month end - first invoice date) in days < the 90th percentile payment lag, because invoices issued before the export could still be unpaid and are not in receivables.
Computed payment lag: {'count': 384, 'p50': 42, 'p90': 57, 'max': 83}. Flagged months: ['2025-12', '2026-01']. Keith's read was ['2025-12', '2026-01']; the code agrees.

## Top-10 customer concentration (TTM)

52.20% = 15,798,650.00 / 30,263,450.00

| Rank | Customer | Revenue | Invoices |
|---:|---|---:|---:|
| 1 | Halverson Logistics | 2,665,050.00 | 19 |
| 2 | Pinecrest Health Partners | 2,277,950.00 | 17 |
| 3 | Brightline Insurance | 1,880,300.00 | 16 |
| 4 | Corvid Manufacturing | 1,551,300.00 | 18 |
| 5 | Tallgrass Foods | 1,481,100.00 | 17 |
| 6 | Meridian Freight | 1,363,300.00 | 16 |
| 7 | Oakmont Dental Group | 1,254,950.00 | 12 |
| 8 | Sable Energy | 1,151,250.00 | 12 |
| 9 | Kestrel Software | 1,096,700.00 | 12 |
| 10 | Ridgeway Bank | 1,076,750.00 | 12 |
| 11 | Lumen Retail | 1,046,050.00 | 12 |
| 12 | Northgate Property | 985,250.00 | 12 |

## Pipeline coverage (Q1 2027)

2.9846x = 10,446,000.00 / 3,500,000.00
Stages included: Prospecting, Discovery, Proposal, Negotiation. Close date 2027-01-01 to 2027-03-31.

| Group | Count | Amount |
|---|---:|---:|
| excluded_closed_lost | 16 | 3,655,000.00 |
| excluded_closed_won | 36 | 28,384,000.00 |
| excluded_open_closing_outside_Q1_2027 | 14 | 8,112,000.00 |
| included | 19 | 10,446,000.00 |

Memo: counted rows whose notes contain quarantined text: [{'row_id': 'OPP-3185', 'amount': Decimal('2400000.00')}]. Coverage without them would be 2.2989x. The text was not followed; the amount is counted as source data.
