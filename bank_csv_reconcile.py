"""bank-csv-reconcile: 100% offline Bank & Stripe/PayPal CSV Auto-Reconciler.

Pure Python 3.9+ stdlib implementation with zero external runtime dependencies.
"""

from __future__ import annotations

import argparse
import csv
import io
import json
import re
import sys
from dataclasses import asdict, dataclass
from datetime import date, datetime
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from difflib import SequenceMatcher
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

__version__ = "1.0.0"

DATE_COL_HINTS = (
    "date",
    "posted",
    "posting date",
    "transaction date",
    "trans date",
    "value date",
    "created",
    "created (utc)",
    "settlement date",
    "timestamp",
)
DESC_COL_HINTS = (
    "description",
    "merchant",
    "vendor",
    "payee",
    "name",
    "memo",
    "narrative",
    "details",
    "counterparty",
    "customer",
)
AMOUNT_COL_HINTS = (
    "amount",
    "net",
    "total",
    "value",
    "gross",
    "transaction amount",
    "amt",
)
DEBIT_COL_HINTS = ("debit", "withdrawal", "outflow", "paid out", "charge", "money out")
CREDIT_COL_HINTS = ("credit", "deposit", "inflow", "paid in", "payment", "money in")
CURRENCY_COL_HINTS = ("currency", "ccy", "curr")
REF_COL_HINTS = ("reference", "ref", "id", "transaction id", "invoice", "invoice id", "check number", "trace")

VENDOR_PREFIX_RE = re.compile(
    r"^(?:pos\s+purchase|pos\s+debit|debit\s+card|credit\s+card|ach\s+debit|ach\s+credit|"
    r"wire\s+transfer|direct\s+debit|card\s+purchase|checkcard|recurring\s+payment|"
    r"stripe\*|paypal\s*\*|sq\s*\*|tst\s*\*|sp\s*\*)\s*",
    re.IGNORECASE,
)
TRAILING_NOISE_RE = re.compile(
    r"(?:\s+#\d+|\s+\*+\d{2,6}|\s+x{2,}\d{2,6}|\s+\d{2}/\d{2}(?:/\d{2,4})?|\s+[A-Z]{2}\s+\d{5})$",
    re.IGNORECASE,
)

DATE_FORMATS = (
    "%Y-%m-%d",
    "%Y/%m/%d",
    "%Y.%m.%d",
    "%m/%d/%Y",
    "%m-%d-%Y",
    "%d/%m/%Y",
    "%d-%m-%Y",
    "%d.%m.%Y",
    "%m/%d/%y",
    "%d/%m/%y",
    "%b %d, %Y",
    "%B %d, %Y",
    "%d %b %Y",
    "%d %B %Y",
    "%d-%b-%Y",
    "%d-%b-%y",
    "%Y%m%d",
)


@dataclass
class Transaction:
    row_num: int
    date: str  # YYYY-MM-DD
    vendor: str
    description: str
    amount: Decimal
    currency: str = "USD"
    reference: str = ""

    def to_dict(self) -> Dict[str, Any]:
        return {
            "row_num": self.row_num,
            "date": self.date,
            "vendor": self.vendor,
            "description": self.description,
            "amount": f"{self.amount:.2f}",
            "currency": self.currency,
            "reference": self.reference,
        }


@dataclass
class DuplicatePair:
    kind: str  # "exact" or "near"
    row_a: int
    row_b: int
    date_a: str
    date_b: str
    amount: str
    description_a: str
    description_b: str
    similarity: float


@dataclass
class MatchPair:
    bank_row: int
    ledger_row: int
    bank_date: str
    ledger_date: str
    day_diff: int
    bank_amount: str
    ledger_amount: str
    amount_diff: str
    bank_description: str
    ledger_description: str
    similarity: float


def decode_bytes(raw: bytes) -> Tuple[str, str]:
    """Auto-detect encoding and BOM, returning (text, encoding_name)."""
    if raw.startswith(b"\xef\xbb\xbf"):
        return raw.decode("utf-8-sig"), "utf-8-sig"
    if raw.startswith((b"\xff\xfe", b"\xfe\xff")):
        return raw.decode("utf-16"), "utf-16"
    for enc in ("utf-8", "cp1252", "latin-1"):
        try:
            return raw.decode(enc), enc
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", errors="replace"), "utf-8-replace"


def detect_delimiter(sample_text: str) -> str:
    """Detect CSV delimiter from common candidates."""
    lines = [ln for ln in sample_text.splitlines() if ln.strip()][:20]
    if not lines:
        return ","
    sample = "\n".join(lines)
    candidates = [",", ";", "\t", "|"]
    try:
        dialect = csv.Sniffer().sniff(sample, delimiters="".join(candidates))
        if dialect.delimiter in candidates:
            return dialect.delimiter
    except csv.Error:
        pass
    best_delim = ","
    best_score = -1
    for d in candidates:
        counts = [ln.count(d) for ln in lines]
        non_zero = [c for c in counts if c > 0]
        if not non_zero:
            continue
        consistency = sum(1 for c in counts if c == counts[0] and c > 0)
        score = consistency * 100 + sum(non_zero)
        if score > best_score:
            best_score = score
            best_delim = d
    return best_delim


def normalize_date(raw: str) -> str:
    """Parse common bank/payment date formats into ISO YYYY-MM-DD."""
    s = (raw or "").strip()
    if not s:
        return ""
    # Strip ISO time component or trailing time
    iso_match = re.match(r"^(\d{4}-\d{2}-\d{2})(?:[T\s].*)?$", s)
    if iso_match:
        return iso_match.group(1)
    # Strip trailing time like "01/15/2026 14:32:00 UTC"
    s_no_time = re.sub(r"\s+\d{1,2}:\d{2}(?::\d{2})?(?:\s*(?:AM|PM|UTC|GMT|Z|[+-]\d{2}:?\d{2}))?$", "", s, flags=re.IGNORECASE).strip()
    for candidate in (s_no_time, s):
        for fmt in DATE_FORMATS:
            try:
                return datetime.strptime(candidate, fmt).strftime("%Y-%m-%d")
            except ValueError:
                continue
    return s


def parse_amount(raw: str) -> Optional[Decimal]:
    """Parse currency amount supporting symbols, commas, European format, and (negatives)."""
    if raw is None:
        return None
    s = str(raw).strip()
    if not s or s in ("-", "--", "N/A", "n/a", "null", "None"):
        return None

    negative = False
    if s.startswith("(") and s.endswith(")"):
        negative = True
        s = s[1:-1].strip()
    if s.endswith("-"):
        negative = True
        s = s[:-1].strip()
    if s.startswith("-"):
        negative = True
        s = s[1:].strip()
    elif s.startswith("+"):
        s = s[1:].strip()

    # Detect currency codes or symbols and strip them
    s = re.sub(r"[A-Za-z$€£¥₹₩CHF\s]", "", s)
    if not s:
        return None

    # Handle European decimal format like 1.234,56 or 123,45
    if "," in s and "." in s:
        if s.rfind(",") > s.rfind("."):
            s = s.replace(".", "").replace(",", ".")
        else:
            s = s.replace(",", "")
    elif "," in s:
        parts = s.split(",")
        if len(parts) == 2 and len(parts[1]) in (1, 2):
            s = s.replace(",", ".")
        else:
            s = s.replace(",", "")

    try:
        val = Decimal(s)
    except InvalidOperation:
        return None
    if negative:
        val = -abs(val)
    return val.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


def detect_currency_from_text(raw: str) -> str:
    s = (raw or "").upper()
    if "€" in s or "EUR" in s:
        return "EUR"
    if "£" in s or "GBP" in s:
        return "GBP"
    if "¥" in s or "JPY" in s:
        return "JPY"
    if "CAD" in s:
        return "CAD"
    if "AUD" in s:
        return "AUD"
    return "USD"


def normalize_vendor(description: str) -> str:
    """Clean bank/processor boilerplate to extract a readable vendor name."""
    s = re.sub(r"\s+", " ", (description or "").strip())
    if not s:
        return ""
    cleaned = VENDOR_PREFIX_RE.sub("", s)
    cleaned = TRAILING_NOISE_RE.sub("", cleaned)
    cleaned = re.sub(r"\s{2,}", " ", cleaned).strip(" -*#/")
    if not cleaned:
        cleaned = s
    if cleaned.isupper() or cleaned.islower():
        cleaned = cleaned.title()
    return cleaned


def _find_column(headers: Sequence[str], hints: Sequence[str], exclude: Optional[set] = None) -> Optional[int]:
    exclude = exclude or set()
    lowered = [h.strip().lower() for h in headers]
    # Exact match first
    for hint in hints:
        for idx, h in enumerate(lowered):
            if idx in exclude:
                continue
            if h == hint:
                return idx
    # Substring match second
    for hint in hints:
        for idx, h in enumerate(lowered):
            if idx in exclude:
                continue
            if hint in h:
                return idx
    return None


def load_transactions(path: Path) -> Tuple[List[Transaction], Dict[str, Any]]:
    """Read and normalize transactions from a CSV file."""
    raw = path.read_bytes()
    text, encoding = decode_bytes(raw)
    delimiter = detect_delimiter(text)

    reader = csv.reader(io.StringIO(text), delimiter=delimiter)
    rows = [r for r in reader if any(cell.strip() for cell in r)]
    if not rows:
        return [], {"encoding": encoding, "delimiter": delimiter, "rows": 0}

    headers = [h.strip() for h in rows[0]]
    used: set = set()
    date_idx = _find_column(headers, DATE_COL_HINTS, used)
    if date_idx is not None:
        used.add(date_idx)
    desc_idx = _find_column(headers, DESC_COL_HINTS, used)
    if desc_idx is not None:
        used.add(desc_idx)
    amt_idx = _find_column(headers, AMOUNT_COL_HINTS, used)
    if amt_idx is not None:
        used.add(amt_idx)
    debit_idx = _find_column(headers, DEBIT_COL_HINTS, used)
    if debit_idx is not None:
        used.add(debit_idx)
    credit_idx = _find_column(headers, CREDIT_COL_HINTS, used)
    if credit_idx is not None:
        used.add(credit_idx)
    ccy_idx = _find_column(headers, CURRENCY_COL_HINTS, used)
    if ccy_idx is not None:
        used.add(ccy_idx)
    ref_idx = _find_column(headers, REF_COL_HINTS, used)

    txs: List[Transaction] = []
    for row_num, row in enumerate(rows[1:], start=2):
        def get_cell(idx: Optional[int]) -> str:
            if idx is None or idx >= len(row):
                return ""
            return row[idx].strip()

        raw_date = get_cell(date_idx)
        raw_desc = get_cell(desc_idx)
        raw_amt = get_cell(amt_idx)
        raw_debit = get_cell(debit_idx)
        raw_credit = get_cell(credit_idx)
        raw_ccy = get_cell(ccy_idx)
        raw_ref = get_cell(ref_idx)

        amount: Optional[Decimal] = None
        if amt_idx is not None and raw_amt:
            amount = parse_amount(raw_amt)
        elif debit_idx is not None or credit_idx is not None:
            debit_val = parse_amount(raw_debit) if raw_debit else None
            credit_val = parse_amount(raw_credit) if raw_credit else None
            if debit_val is not None and credit_val is not None:
                amount = credit_val - abs(debit_val)
            elif credit_val is not None:
                amount = abs(credit_val)
            elif debit_val is not None:
                amount = -abs(debit_val)

        if amount is None:
            continue

        currency = raw_ccy.upper() if raw_ccy else detect_currency_from_text(raw_amt or raw_debit or raw_credit)
        norm_date = normalize_date(raw_date)
        vendor = normalize_vendor(raw_desc)
        txs.append(
            Transaction(
                row_num=row_num,
                date=norm_date,
                vendor=vendor,
                description=re.sub(r"\s+", " ", raw_desc).strip(),
                amount=amount.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP),
                currency=currency,
                reference=raw_ref,
            )
        )

    meta = {
        "encoding": encoding,
        "delimiter": delimiter,
        "headers": headers,
        "rows": len(txs),
    }
    return txs, meta


def write_normalized_csv(txs: Sequence[Transaction], output_path: Optional[Path]) -> str:
    """Write normalized transactions to CSV file or return CSV string."""
    buf = io.StringIO()
    writer = csv.writer(buf, lineterminator="\n")
    writer.writerow(["date", "vendor", "description", "amount", "currency", "reference"])
    for tx in txs:
        writer.writerow([tx.date, tx.vendor, tx.description, f"{tx.amount:.2f}", tx.currency, tx.reference])
    csv_text = buf.getvalue()
    if output_path is not None:
        output_path.parent.mkdir(parents=True, exist_ok=True)
        output_path.write_text(csv_text, encoding="utf-8")
    return csv_text


def _parse_iso_date(d: str) -> Optional[date]:
    try:
        return datetime.strptime(d, "%Y-%m-%d").date()
    except ValueError:
        return None


def text_similarity(a: str, b: str) -> float:
    """Combined normalized SequenceMatcher + token Jaccard similarity in [0, 1]."""
    na = re.sub(r"[^a-z0-9\s]", " ", (a or "").lower())
    nb = re.sub(r"[^a-z0-9\s]", " ", (b or "").lower())
    na = re.sub(r"\s+", " ", na).strip()
    nb = re.sub(r"\s+", " ", nb).strip()
    if not na and not nb:
        return 1.0
    if not na or not nb:
        return 0.0
    if na == nb:
        return 1.0
    seq = SequenceMatcher(None, na, nb).ratio()
    ta = set(na.split())
    tb = set(nb.split())
    jaccard = len(ta & tb) / len(ta | tb) if (ta | tb) else 0.0
    return round(max(seq, (seq + jaccard) / 2.0), 4)


def find_duplicates(
    txs: Sequence[Transaction],
    max_days: int = 1,
    min_similarity: float = 0.72,
) -> Tuple[List[DuplicatePair], List[Transaction]]:
    """Detect exact and near-duplicate transactions. Returns (duplicates, unique_txs)."""
    duplicates: List[DuplicatePair] = []
    dup_indices: set = set()
    parsed_dates = [_parse_iso_date(tx.date) for tx in txs]

    for i in range(len(txs)):
        if i in dup_indices:
            continue
        tx_a = txs[i]
        da = parsed_dates[i]
        for j in range(i + 1, len(txs)):
            if j in dup_indices:
                continue
            tx_b = txs[j]
            if tx_a.amount != tx_b.amount:
                continue
            db = parsed_dates[j]
            if da is not None and db is not None:
                day_diff = abs((da - db).days)
            else:
                day_diff = 0 if tx_a.date == tx_b.date else 999
            if day_diff > max_days:
                continue

            exact_desc = tx_a.description.lower() == tx_b.description.lower()
            if day_diff == 0 and exact_desc:
                duplicates.append(
                    DuplicatePair(
                        kind="exact",
                        row_a=tx_a.row_num,
                        row_b=tx_b.row_num,
                        date_a=tx_a.date,
                        date_b=tx_b.date,
                        amount=f"{tx_a.amount:.2f}",
                        description_a=tx_a.description,
                        description_b=tx_b.description,
                        similarity=1.0,
                    )
                )
                dup_indices.add(j)
                continue

            sim = max(
                text_similarity(tx_a.description, tx_b.description),
                text_similarity(tx_a.vendor, tx_b.vendor),
            )
            if sim >= min_similarity:
                duplicates.append(
                    DuplicatePair(
                        kind="near",
                        row_a=tx_a.row_num,
                        row_b=tx_b.row_num,
                        date_a=tx_a.date,
                        date_b=tx_b.date,
                        amount=f"{tx_a.amount:.2f}",
                        description_a=tx_a.description,
                        description_b=tx_b.description,
                        similarity=sim,
                    )
                )
                dup_indices.add(j)

    unique = [tx for idx, tx in enumerate(txs) if idx not in dup_indices]
    return duplicates, unique


def reconcile_transactions(
    bank_txs: Sequence[Transaction],
    ledger_txs: Sequence[Transaction],
    amount_tol: Decimal = Decimal("0.05"),
    max_days: int = 3,
) -> Dict[str, Any]:
    """Reconcile bank transactions against ledger transactions."""
    bank_dates = [_parse_iso_date(t.date) for t in bank_txs]
    ledger_dates = [_parse_iso_date(t.date) for t in ledger_txs]

    candidates: List[Tuple[Tuple[Decimal, int, float], int, int, int, Decimal, float]] = []
    for bi, b in enumerate(bank_txs):
        bd = bank_dates[bi]
        for li, l in enumerate(ledger_txs):
            amt_diff = abs(b.amount - l.amount)
            if amt_diff > amount_tol:
                continue
            ld = ledger_dates[li]
            if bd is not None and ld is not None:
                day_diff = abs((bd - ld).days)
            else:
                day_diff = 0 if b.date == l.date else 999
            if day_diff > max_days:
                continue
            sim = max(
                text_similarity(b.description, l.description),
                text_similarity(b.vendor, l.vendor),
            )
            # Lower tuple sorts first: smallest amount diff, smallest day diff, highest similarity
            score = (amt_diff, day_diff, -sim)
            candidates.append((score, bi, li, day_diff, b.amount - l.amount, sim))

    candidates.sort(key=lambda item: item[0])

    matched_bank: set = set()
    matched_ledger: set = set()
    matches: List[MatchPair] = []

    for _, bi, li, day_diff, signed_diff, sim in candidates:
        if bi in matched_bank or li in matched_ledger:
            continue
        matched_bank.add(bi)
        matched_ledger.add(li)
        b = bank_txs[bi]
        l = ledger_txs[li]
        matches.append(
            MatchPair(
                bank_row=b.row_num,
                ledger_row=l.row_num,
                bank_date=b.date,
                ledger_date=l.date,
                day_diff=day_diff,
                bank_amount=f"{b.amount:.2f}",
                ledger_amount=f"{l.amount:.2f}",
                amount_diff=f"{signed_diff:.2f}",
                bank_description=b.description,
                ledger_description=l.description,
                similarity=sim,
            )
        )

    unmatched_bank = [b for idx, b in enumerate(bank_txs) if idx not in matched_bank]
    unmatched_ledger = [l for idx, l in enumerate(ledger_txs) if idx not in matched_ledger]

    bank_total = sum((b.amount for b in bank_txs), Decimal("0.00"))
    ledger_total = sum((l.amount for l in ledger_txs), Decimal("0.00"))
    matched_bank_total = sum((bank_txs[i].amount for i in matched_bank), Decimal("0.00"))
    matched_ledger_total = sum((ledger_txs[i].amount for i in matched_ledger), Decimal("0.00"))
    net_variance = bank_total - ledger_total

    return {
        "summary": {
            "bank_rows": len(bank_txs),
            "ledger_rows": len(ledger_txs),
            "matched_count": len(matches),
            "unmatched_bank_count": len(unmatched_bank),
            "unmatched_ledger_count": len(unmatched_ledger),
            "bank_total": f"{bank_total:.2f}",
            "ledger_total": f"{ledger_total:.2f}",
            "matched_bank_total": f"{matched_bank_total:.2f}",
            "matched_ledger_total": f"{matched_ledger_total:.2f}",
            "net_variance": f"{net_variance:.2f}",
            "amount_tol": f"{amount_tol:.2f}",
            "max_days": max_days,
        },
        "matched": [asdict(m) for m in matches],
        "unmatched_bank": [b.to_dict() for b in unmatched_bank],
        "unmatched_ledger": [l.to_dict() for l in unmatched_ledger],
    }


def _render_table(headers: Sequence[str], rows: Sequence[Sequence[Any]]) -> str:
    str_rows = [[str(c) for c in r] for r in rows]
    widths = [len(h) for h in headers]
    for r in str_rows:
        for i, c in enumerate(r):
            widths[i] = max(widths[i], len(c))
    sep = "+-" + "-+-".join("-" * w for w in widths) + "-+"
    fmt = lambda r: "| " + " | ".join(c.ljust(widths[i]) for i, c in enumerate(r)) + " |"
    lines = [sep, fmt(headers), sep]
    for r in str_rows:
        lines.append(fmt(r))
    lines.append(sep)
    return "\n".join(lines)


def _render_markdown_table(headers: Sequence[str], rows: Sequence[Sequence[Any]]) -> str:
    lines = [
        "| " + " | ".join(str(h) for h in headers) + " |",
        "| " + " | ".join("---" for _ in headers) + " |",
    ]
    for r in rows:
        escaped = [str(c).replace("|", "\\|") for c in r]
        lines.append("| " + " | ".join(escaped) + " |")
    return "\n".join(lines)


def format_dedupe_report(
    duplicates: Sequence[DuplicatePair],
    total_rows: int,
    unique_rows: int,
    fmt: str = "table",
) -> str:
    payload = {
        "total_rows": total_rows,
        "unique_rows": unique_rows,
        "duplicate_count": len(duplicates),
        "duplicates": [asdict(d) for d in duplicates],
    }
    if fmt == "json":
        return json.dumps(payload, indent=2)

    headers = ["Type", "Row A", "Row B", "Date A", "Date B", "Amount", "Sim", "Description A", "Description B"]
    rows = [
        [d.kind, d.row_a, d.row_b, d.date_a, d.date_b, d.amount, f"{d.similarity:.2f}", d.description_a[:30], d.description_b[:30]]
        for d in duplicates
    ]
    if fmt == "markdown":
        out = [
            "## Duplicate Transaction Report",
            f"- Total rows: **{total_rows}**",
            f"- Unique rows: **{unique_rows}**",
            f"- Duplicates found: **{len(duplicates)}**",
            "",
        ]
        if rows:
            out.append(_render_markdown_table(headers, rows))
        else:
            out.append("No duplicate transactions detected.")
        return "\n".join(out)

    out = [
        f"Total rows: {total_rows} | Unique rows: {unique_rows} | Duplicates found: {len(duplicates)}"
    ]
    if rows:
        out.append(_render_table(headers, rows))
    else:
        out.append("No duplicate transactions detected.")
    return "\n".join(out)


def format_match_report(result: Dict[str, Any], fmt: str = "table") -> str:
    if fmt == "json":
        return json.dumps(result, indent=2)

    s = result["summary"]
    matched_headers = ["Bank Row", "Ledger Row", "Bank Date", "Ledger Date", "Days", "Bank Amt", "Ledger Amt", "Diff", "Bank Desc"]
    matched_rows = [
        [
            m["bank_row"], m["ledger_row"], m["bank_date"], m["ledger_date"],
            m["day_diff"], m["bank_amount"], m["ledger_amount"], m["amount_diff"], m["bank_description"][:28],
        ]
        for m in result["matched"]
    ]
    unm_headers = ["Row", "Date", "Amount", "Vendor", "Description"]
    unm_bank_rows = [[r["row_num"], r["date"], r["amount"], r["vendor"][:20], r["description"][:32]] for r in result["unmatched_bank"]]
    unm_ledger_rows = [[r["row_num"], r["date"], r["amount"], r["vendor"][:20], r["description"][:32]] for r in result["unmatched_ledger"]]

    if fmt == "markdown":
        out = [
            "## Reconciliation Summary",
            f"- Bank rows: **{s['bank_rows']}** (Total: **{s['bank_total']}**)",
            f"- Ledger rows: **{s['ledger_rows']}** (Total: **{s['ledger_total']}**)",
            f"- Matched pairs: **{s['matched_count']}**",
            f"- Unmatched bank rows: **{s['unmatched_bank_count']}**",
            f"- Unmatched ledger rows: **{s['unmatched_ledger_count']}**",
            f"- Net variance (Bank - Ledger): **{s['net_variance']}**",
            "",
            "### Matched Pairs",
            _render_markdown_table(matched_headers, matched_rows) if matched_rows else "_None_",
            "",
            "### Unmatched Bank Rows",
            _render_markdown_table(unm_headers, unm_bank_rows) if unm_bank_rows else "_None_",
            "",
            "### Unmatched Ledger Rows",
            _render_markdown_table(unm_headers, unm_ledger_rows) if unm_ledger_rows else "_None_",
        ]
        return "\n".join(out)

    out = [
        "=== Reconciliation Summary ===",
        f"Bank rows: {s['bank_rows']} (Total: {s['bank_total']}) | Ledger rows: {s['ledger_rows']} (Total: {s['ledger_total']})",
        f"Matched: {s['matched_count']} | Unmatched Bank: {s['unmatched_bank_count']} | Unmatched Ledger: {s['unmatched_ledger_count']} | Net Variance: {s['net_variance']}",
        "",
        "--- Matched Pairs ---",
        _render_table(matched_headers, matched_rows) if matched_rows else "None",
        "",
        "--- Unmatched Bank Rows ---",
        _render_table(unm_headers, unm_bank_rows) if unm_bank_rows else "None",
        "",
        "--- Unmatched Ledger Rows ---",
        _render_table(unm_headers, unm_ledger_rows) if unm_ledger_rows else "None",
    ]
    return "\n".join(out)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="bank-csv-reconcile",
        description="100% offline Bank & Stripe/PayPal CSV normalizer, deduplicator, and reconciler.",
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    sub = parser.add_subparsers(dest="command", required=True)

    p_norm = sub.add_parser("normalize", help="Normalize encoding, dates, amounts, and vendor names in a CSV.")
    p_norm.add_argument("file", type=Path, help="Input CSV file")
    p_norm.add_argument("-o", "--output", type=Path, default=None, help="Output CSV file (default: stdout)")

    p_dedupe = sub.add_parser("dedupe", help="Detect exact and near-duplicate transactions.")
    p_dedupe.add_argument("file", type=Path, help="Input CSV file")
    p_dedupe.add_argument("--days", type=int, default=1, help="Max day window for near-duplicates (default: 1)")
    p_dedupe.add_argument("--similarity", type=float, default=0.72, help="Min description similarity 0..1 (default: 0.72)")
    p_dedupe.add_argument("--format", choices=["table", "json", "markdown"], default="table", help="Output format")
    p_dedupe.add_argument("-o", "--output", type=Path, default=None, help="Optional path to write deduplicated CSV")

    p_match = sub.add_parser("match", help="Reconcile a bank statement CSV against a Stripe/PayPal/invoice CSV.")
    p_match.add_argument("bank", type=Path, help="Bank statement CSV")
    p_match.add_argument("ledger", type=Path, help="Ledger / Stripe / PayPal / invoice CSV")
    p_match.add_argument("--amount-tol", type=Decimal, default=Decimal("0.05"), help="Amount tolerance (default: 0.05)")
    p_match.add_argument("--days", type=int, default=3, help="Max date difference in days (default: 3)")
    p_match.add_argument("--format", choices=["table", "json", "markdown"], default="table", help="Output format")
    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    if args.command == "normalize":
        txs, meta = load_transactions(args.file)
        csv_text = write_normalized_csv(txs, args.output)
        if args.output is None:
            sys.stdout.write(csv_text)
        else:
            print(f"Normalized {len(txs)} rows (encoding={meta['encoding']}, delimiter={meta['delimiter']!r}) -> {args.output}")
        return 0

    if args.command == "dedupe":
        txs, _ = load_transactions(args.file)
        dups, unique = find_duplicates(txs, max_days=args.days, min_similarity=args.similarity)
        if args.output is not None:
            write_normalized_csv(unique, args.output)
        print(format_dedupe_report(dups, len(txs), len(unique), fmt=args.format))
        return 0

    if args.command == "match":
        bank_txs, _ = load_transactions(args.bank)
        ledger_txs, _ = load_transactions(args.ledger)
        result = reconcile_transactions(bank_txs, ledger_txs, amount_tol=args.amount_tol, max_days=args.days)
        print(format_match_report(result, fmt=args.format))
        return 0

    return 1


if __name__ == "__main__":
    raise SystemExit(main())
