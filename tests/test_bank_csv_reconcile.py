import json
from decimal import Decimal
from pathlib import Path

import pytest

import bank_csv_reconcile as bcr


def test_decode_bytes_bom_and_latin1():
    text, enc = bcr.decode_bytes(b"\xef\xbb\xbfDate,Amount\n2026-01-01,10.00\n")
    assert enc == "utf-8-sig"
    assert text.startswith("Date,Amount")

    text2, enc2 = bcr.decode_bytes("Caf\xe9,12.50".encode("latin-1"))
    assert enc2 in ("cp1252", "latin-1")
    assert "Caf" in text2


def test_detect_delimiter_variants():
    assert bcr.detect_delimiter("Date;Desc;Amount\n2026-01-01;Coffee;4.50\n") == ";"
    assert bcr.detect_delimiter("Date\tDesc\tAmount\n2026-01-01\tCoffee\t4.50\n") == "\t"
    assert bcr.detect_delimiter("Date|Desc|Amount\n2026-01-01|Coffee|4.50\n") == "|"
    assert bcr.detect_delimiter("Date,Desc,Amount\n2026-01-01,Coffee,4.50\n") == ","


@pytest.mark.parametrize(
    "raw,expected",
    [
        ("2026-01-15", "2026-01-15"),
        ("2026-01-15T14:22:00Z", "2026-01-15"),
        ("01/15/2026", "2026-01-15"),
        ("15/01/2026", "2026-01-15"),
        ("Jan 15, 2026", "2026-01-15"),
        ("15-Jan-2026", "2026-01-15"),
        ("2026/01/15", "2026-01-15"),
    ],
)
def test_normalize_date(raw, expected):
    assert bcr.normalize_date(raw) == expected


@pytest.mark.parametrize(
    "raw,expected",
    [
        ("$1,234.56", Decimal("1234.56")),
        ("($89.90)", Decimal("-89.90")),
        ("120.50-", Decimal("-120.50")),
        ("€1.234,56", Decimal("1234.56")),
        ("USD 45.00", Decimal("45.00")),
        ("-19.99", Decimal("-19.99")),
        ("0", Decimal("0.00")),
    ],
)
def test_parse_amount(raw, expected):
    assert bcr.parse_amount(raw) == expected


def test_normalize_vendor():
    assert bcr.normalize_vendor("POS PURCHASE ACME COFFEE #1234") == "Acme Coffee"
    assert bcr.normalize_vendor("STRIPE* SAAS SUBSCRIPTION") == "Saas Subscription"
    assert bcr.normalize_vendor("PAYPAL *HOSTING INC") == "Hosting Inc"


def test_load_transactions_split_debit_credit(tmp_path: Path):
    p = tmp_path / "split.csv"
    p.write_text(
        "Transaction Date;Payee;Debit;Credit\n"
        "01/10/2026;Office Depot;$42.10;\n"
        "01/11/2026;Stripe Payout;;$500.00\n",
        encoding="utf-8",
    )
    txs, meta = bcr.load_transactions(p)
    assert meta["delimiter"] == ";"
    assert len(txs) == 2
    assert txs[0].date == "2026-01-10"
    assert txs[0].amount == Decimal("-42.10")
    assert txs[1].date == "2026-01-11"
    assert txs[1].amount == Decimal("500.00")


def test_find_duplicates_exact_and_near(tmp_path: Path):
    p = tmp_path / "dups.csv"
    p.write_text(
        "Date,Description,Amount\n"
        "2026-02-01,AWS Cloud Services,-120.00\n"
        "2026-02-01,AWS Cloud Services,-120.00\n"
        "2026-02-02,POS PURCHASE AWS CLOUD SERVICES #99,-120.00\n"
        "2026-02-05,Client Retainer,1500.00\n",
        encoding="utf-8",
    )
    txs, _ = bcr.load_transactions(p)
    dups, unique = bcr.find_duplicates(txs, max_days=1)
    assert len(dups) == 2
    kinds = {d.kind for d in dups}
    assert kinds == {"exact", "near"}
    assert len(unique) == 2


def test_reconcile_transactions_with_tolerance_and_days(tmp_path: Path):
    bank = tmp_path / "bank.csv"
    ledger = tmp_path / "ledger.csv"
    bank.write_text(
        "Date,Description,Amount\n"
        "2026-03-03,STRIPE PAYOUT,970.50\n"
        "2026-03-04,PAYPAL TRANSFER,250.00\n"
        "2026-03-06,WIRE FEE,-25.00\n",
        encoding="utf-8",
    )
    ledger.write_text(
        "Created,Customer,Net\n"
        "2026-03-01,Stripe Settlement,970.52\n"
        "2026-03-04,PayPal Payout,250.00\n"
        "2026-03-07,Invoice 1042,400.00\n",
        encoding="utf-8",
    )
    b_txs, _ = bcr.load_transactions(bank)
    l_txs, _ = bcr.load_transactions(ledger)
    res = bcr.reconcile_transactions(b_txs, l_txs, amount_tol=Decimal("0.05"), max_days=3)
    s = res["summary"]
    assert s["matched_count"] == 2
    assert s["unmatched_bank_count"] == 1
    assert s["unmatched_ledger_count"] == 1
    assert s["bank_total"] == "1195.50"
    assert s["ledger_total"] == "1620.52"
    assert s["net_variance"] == "-425.02"


def test_cli_normalize_dedupe_match(tmp_path: Path, capsys):
    bank = tmp_path / "bank.csv"
    ledger = tmp_path / "ledger.csv"
    out_clean = tmp_path / "clean.csv"
    bank.write_text(
        "Date,Description,Amount\n"
        "03/01/2026,Acme Inc,($50.00)\n"
        "03/01/2026,Acme Inc,($50.00)\n",
        encoding="utf-8",
    )
    ledger.write_text(
        "Date,Description,Amount\n"
        "2026-03-02,Acme Inc,-50.00\n",
        encoding="utf-8",
    )

    assert bcr.main(["normalize", str(bank), "-o", str(out_clean)]) == 0
    assert out_clean.exists()
    assert "2026-03-01,Acme Inc,Acme Inc,-50.00,USD," in out_clean.read_text(encoding="utf-8")

    capsys.readouterr()
    assert bcr.main(["dedupe", str(bank), "--format", "json"]) == 0
    dedupe_out = json.loads(capsys.readouterr().out)
    assert dedupe_out["duplicate_count"] == 1

    assert bcr.main(["match", str(bank), str(ledger), "--amount-tol", "0.05", "--days", "3", "--format", "markdown"]) == 0
    md_out = capsys.readouterr().out
    assert "## Reconciliation Summary" in md_out
    assert "Matched pairs: **1**" in md_out
