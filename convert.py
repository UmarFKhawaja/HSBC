#!/usr/bin/env python3

"""Convert simple bank CSV exports to the transaction schema used by
extract_transactions.py.

Expected input rows (no header required):
    28/07/2021,CAFFE NERO BIRMING BIRMINGHAM ))),-1.35

Expected filename:
    XX-XX-XX-YYYYYYYY.csv

where XX-XX-XX is the sort code and YYYYYYYY is the account number.

Sign convention:
    Source negative amount -> debit  -> positive signed_amount
    Source positive amount -> credit -> negative signed_amount

This intentionally matches extract_transactions.py, whose signed_amount is
positive for debits and negative for credits.

Examples:
    python convert_bank_csv.py ./bank_csvs --csv transactions.csv

    python convert_bank_csv.py './bank_csvs/**/*.csv' \
        --csv transactions.csv \
        --jsonl transactions.jsonl \
        --warnings conversion_warnings.jsonl \
        --currency GBP
"""

from __future__ import annotations

import argparse
import csv
import glob
import json
import re
import sys
from dataclasses import asdict, dataclass
from datetime import datetime
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Iterable, Sequence

FILENAME_RE = re.compile(
    r"^(?P<sort_code>\d{2}-\d{2}-\d{2})-(?P<account_number>\d{8})\.csv$",
    re.IGNORECASE,
)

OUTPUT_FIELDS = [
    "source_file",
    "page",
    "statement_date",
    "cardholder",
    "card_last4",
    "received_date",
    "transaction_date",
    "details",
    "amount",
    "signed_amount",
    "direction",
    "currency",
    "foreign_amount",
    "foreign_currency",
    "exchange_rate",
    "exchange_rate_source",
    "raw_amount",
]


@dataclass
class Transaction:
    source_file: str
    page: int | None
    statement_date: str | None
    cardholder: str | None
    card_last4: str | None
    received_date: str
    transaction_date: str
    details: str
    amount: str
    signed_amount: str
    direction: str
    currency: str | None
    foreign_amount: str | None = None
    foreign_currency: str | None = None
    exchange_rate: str | None = None
    exchange_rate_source: str | None = None
    raw_amount: str | None = None


@dataclass
class ConversionWarning:
    source_file: str
    row: int
    raw_row: list[str]
    reason: str


def normalize_space(value: str) -> str:
    return re.sub(r"\s+", " ", value).strip()


def parse_filename(path: Path) -> tuple[str, str] | None:
    """Return (sort_code, account_number) from a valid input filename."""
    match = FILENAME_RE.fullmatch(path.name)
    if not match:
        return None
    return match.group("sort_code"), match.group("account_number")


def parse_date(value: str) -> str:
    """Convert DD/MM/YYYY to ISO YYYY-MM-DD."""
    return datetime.strptime(value.strip(), "%d/%m/%Y").date().isoformat()


def parse_source_amount(value: str) -> Decimal:
    """Parse a source amount, tolerating commas, GBP symbols, and whitespace."""
    cleaned = value.strip().replace(",", "").replace("£", "")
    if cleaned.startswith("(") and cleaned.endswith(")"):
        cleaned = f"-{cleaned[1:-1]}"
    amount = Decimal(cleaned)
    if not amount.is_finite():
        raise InvalidOperation("amount is not finite")
    return amount


def convert_amount(source_amount: Decimal) -> tuple[str, str, str]:
    """Return (absolute amount, extractor-style signed amount, direction)."""
    absolute = abs(source_amount)

    if source_amount < 0:
        # A conventional bank export uses negative for money spent. The PDF
        # extractor uses positive signed_amount for debits.
        direction = "debit"
        signed = absolute
    elif source_amount > 0:
        direction = "credit"
        signed = -absolute
    else:
        # Preserve the two-value direction vocabulary from the earlier schema.
        direction = "debit"
        signed = Decimal("0")

    return format(absolute, ".2f"), format(signed, ".2f"), direction


def looks_like_header(row: Sequence[str]) -> bool:
    if not row:
        return False
    first = row[0].strip().lower().replace("_", " ")
    return first in {"date", "transaction date", "posted date"}


def convert_file(
        path: Path,
        *,
        currency: str | None,
        cardholder: str | None,
        statement_date: str | None,
        strict_filename: bool,
) -> tuple[list[Transaction], list[ConversionWarning]]:
    transactions: list[Transaction] = []
    warnings: list[ConversionWarning] = []

    account_details = parse_filename(path)
    if account_details is None:
        message = "Filename does not match XX-XX-XX-YYYYYYYY.csv"
        if strict_filename:
            return [], [ConversionWarning(path.name, 0, [], message)]
        warnings.append(ConversionWarning(path.name, 0, [], message))
        account_number = None
    else:
        _sort_code, account_number = account_details

    # utf-8-sig removes a possible BOM. Errors are reported instead of silently
    # replacing characters because transaction descriptions are financial data.
    try:
        handle = path.open("r", newline="", encoding="utf-8-sig")
    except OSError as exc:
        return [], [ConversionWarning(path.name, 0, [], f"Could not open file: {exc}")]

    with handle:
        reader = csv.reader(handle)
        for row_number, row in enumerate(reader, start=1):
            if not row or not any(cell.strip() for cell in row):
                continue
            if row_number == 1 and looks_like_header(row):
                continue

            if len(row) != 3:
                warnings.append(
                    ConversionWarning(
                        path.name,
                        row_number,
                        list(row),
                        f"Expected exactly 3 columns, found {len(row)}",
                    )
                )
                continue

            raw_date, raw_details, raw_amount = row
            details = normalize_space(raw_details)
            if not details:
                warnings.append(
                    ConversionWarning(path.name, row_number, list(row), "Description is empty")
                )
                continue

            try:
                iso_date = parse_date(raw_date)
            except ValueError:
                warnings.append(
                    ConversionWarning(
                        path.name,
                        row_number,
                        list(row),
                        "Date is not a valid DD/MM/YYYY value",
                    )
                )
                continue

            try:
                source_amount = parse_source_amount(raw_amount)
            except (InvalidOperation, ValueError):
                warnings.append(
                    ConversionWarning(
                        path.name,
                        row_number,
                        list(row),
                        "Amount is not a valid decimal value",
                    )
                )
                continue

            amount, signed_amount, direction = convert_amount(source_amount)
            if source_amount == 0:
                warnings.append(
                    ConversionWarning(
                        path.name,
                        row_number,
                        list(row),
                        "Zero amount was retained and classified as debit",
                    )
                )

            transactions.append(
                Transaction(
                    source_file=path.name,
                    page=None,
                    statement_date=statement_date,
                    cardholder=cardholder,
                    # The target schema has no bank-account field. Put the account
                    # suffix here so records can still be grouped without exposing
                    # the full account number. The full filename remains in source_file.
                    card_last4=account_number[-4:] if account_number else None,
                    received_date=iso_date,
                    transaction_date=iso_date,
                    details=details,
                    amount=amount,
                    signed_amount=signed_amount,
                    direction=direction,
                    currency=currency,
                    raw_amount=raw_amount.strip(),
                )
            )

    return transactions, warnings


def collect_csvs(inputs: Sequence[str], output_paths: Iterable[Path]) -> list[Path]:
    """Expand individual CSVs, directories, and recursive glob patterns."""
    excluded = {path.resolve() for path in output_paths}
    found: set[Path] = set()

    for raw in inputs:
        path = Path(raw)
        if path.is_file() and path.suffix.lower() == ".csv":
            found.add(path.resolve())
        elif path.is_dir():
            found.update(p.resolve() for p in path.rglob("*.csv"))
        else:
            found.update(
                Path(match).resolve()
                for match in glob.glob(raw, recursive=True)
                if match.lower().endswith(".csv")
            )

    return sorted(found - excluded)


def write_csv(path: Path, rows: Sequence[Transaction]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", newline="", encoding="utf-8-sig") as handle:
        writer = csv.DictWriter(handle, fieldnames=OUTPUT_FIELDS)
        writer.writeheader()
        for row in rows:
            data = asdict(row)
            writer.writerow({field: data.get(field) for field in OUTPUT_FIELDS})


def write_jsonl(path: Path, rows: Iterable[object]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8") as handle:
        for row in rows:
            handle.write(json.dumps(asdict(row), ensure_ascii=False) + "\n")


def parse_optional_statement_date(value: str | None) -> str | None:
    if value is None or value == "":
        return None
    try:
        return datetime.strptime(value, "%Y-%m-%d").date().isoformat()
    except ValueError as exc:
        raise argparse.ArgumentTypeError("must use YYYY-MM-DD") from exc


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "inputs",
        nargs="+",
        help="CSV file(s), directory/directories, or glob pattern(s)",
    )
    parser.add_argument("--csv", type=Path, default=Path("transactions.csv"))
    parser.add_argument("--jsonl", type=Path, help="Optional JSON Lines output")
    parser.add_argument(
        "--warnings",
        type=Path,
        default=Path("conversion_warnings.jsonl"),
        help="JSON Lines file for rejected rows and metadata warnings",
    )
    parser.add_argument("--currency", default="GBP", help="Use an empty string to omit")
    parser.add_argument("--cardholder", help="Optional cardholder/account-holder value")
    parser.add_argument(
        "--statement-date",
        type=parse_optional_statement_date,
        help="Optional statement date applied to every row, in YYYY-MM-DD format",
    )
    parser.add_argument(
        "--allow-nonstandard-filenames",
        action="store_true",
        help="Convert files whose names do not match XX-XX-XX-YYYYYYYY.csv",
    )
    parser.add_argument(
        "--fail-on-warning",
        action="store_true",
        help="Exit with status 2 when any warning is produced",
    )
    return parser


def main() -> int:
    args = build_parser().parse_args()

    outputs = [args.csv, args.warnings]
    if args.jsonl:
        outputs.append(args.jsonl)
    csv_files = collect_csvs(args.inputs, outputs)

    if not csv_files:
        print("No input CSV files found.", file=sys.stderr)
        return 1

    all_transactions: list[Transaction] = []
    all_warnings: list[ConversionWarning] = []

    for csv_path in csv_files:
        try:
            transactions, warnings = convert_file(
                csv_path,
                currency=args.currency or None,
                cardholder=args.cardholder,
                statement_date=args.statement_date,
                strict_filename=not args.allow_nonstandard_filenames,
            )
        except Exception as exc:  # one damaged file should not stop the batch
            transactions = []
            warnings = [
                ConversionWarning(
                    csv_path.name,
                    0,
                    [],
                    f"Could not process CSV: {type(exc).__name__}: {exc}",
                )
            ]

        all_transactions.extend(transactions)
        all_warnings.extend(warnings)
        print(
            f"{csv_path.name}: {len(transactions)} transactions, "
            f"{len(warnings)} warnings"
        )

    write_csv(args.csv, all_transactions)
    if args.jsonl:
        write_jsonl(args.jsonl, all_transactions)
    write_jsonl(args.warnings, all_warnings)

    print(f"Wrote {len(all_transactions)} transactions to {args.csv}")
    print(f"Wrote {len(all_warnings)} warnings to {args.warnings}")
    return 2 if args.fail_on_warning and all_warnings else 0


if __name__ == "__main__":
    raise SystemExit(main())
