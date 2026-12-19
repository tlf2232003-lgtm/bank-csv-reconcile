# bank-csv-reconcile

A 100% offline, zero-dependency Python CLI to normalize, deduplicate, and reconcile bank statement CSVs against Stripe, PayPal, and invoice ledgers.

- **Pure Python 3.9+ stdlib** — no third-party runtime dependencies, no network calls, no data ever leaves your machine.
- **Free Browser Tool**: [Bank & Stripe CSV Reconciler (100% client-side)](https://tlf2232003-lgtm.github.io/dev-finance-tools/bank-csv-reconciler.html)
- **VS Code / Cursor Extension**: [CSV & Ledger Inspector](https://github.com/tlf2232003-lgtm/vscode-csv-ledger-inspector)
- **Pro Toolkit**: [Bank & Stripe/PayPal Auto-Reconciler Pro v1.0](https://soldevtools.sell.app/product/bank-stripe-reconcile-pro-v10) (OFX/QIF import, fee-spread tolerance, recurring anomaly detection, multi-sheet Excel & styled HTML reports, QuickBooks/Xero export)

## Installation

```bash
pip install bank-csv-reconcile
```

## Quick Start

### 1. Normalize a messy bank or payout CSV

Auto-detects encoding, UTF-8 BOM, delimiter (`,`, `;`, tab, `|`), dates (`YYYY-MM-DD`), amounts (currency symbols, commas, European decimals, parentheses negatives, split Debit/Credit columns), and cleans vendor names:

```bash
bank-csv-reconcile normalize bank_statement.csv -o clean.csv
```

### 2. Detect exact and near-duplicate transactions

Flags exact duplicates and near-duplicates (same amount within 1 day + similar description):

```bash
bank-csv-reconcile dedupe bank_statement.csv
bank-csv-reconcile dedupe bank_statement.csv --days 1 --format json
bank-csv-reconcile dedupe bank_statement.csv -o deduplicated.csv
```

### 3. Reconcile two CSVs (Bank vs. Stripe / PayPal / Invoices)

Matches rows within configurable amount tolerance and date window, reporting matched pairs, unmatched bank rows, unmatched ledger rows, and net variance:

```bash
bank-csv-reconcile match bank.csv stripe_payouts.csv --amount-tol 0.05 --days 3
bank-csv-reconcile match bank.csv invoices.csv --amount-tol 0.05 --days 3 --format markdown
bank-csv-reconcile match bank.csv paypal.csv --amount-tol 0.10 --days 5 --format json
```

## Output Formats

All reporting commands (`dedupe`, `match`) support:
- `--format table` (default terminal table)
- `--format json` (machine-readable JSON)
- `--format markdown` (ready for audit logs, PRs, or accounting notes)

## License

MIT License.
