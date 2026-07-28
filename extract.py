#!/usr/bin/env python3
"""Extract card transactions from similarly structured HSBC-style PDFs.

The parser uses word coordinates instead of plain-text spacing. It expects four
visual columns: received date, transaction date, details, and amount.

Install:
    python -m pip install pdfplumber

Example:
    python extract.py ./statements \
        --csv transactions.csv \
        --jsonl transactions.jsonl \
        --currency GBP
"""

from __future__ import annotations

import argparse
import csv
import json
import re
import sys
from dataclasses import asdict, dataclass, field
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Iterable, Sequence

import pdfplumber

DATE_RE = re.compile(r"^(\d{1,2})\s+([A-Za-z]{3})\s+(\d{2}|\d{4})$")
AMOUNT_RE = re.compile(
    r"^(?P<sign>-)?(?P<amount>\d[\d,]*\.\d{2})(?P<suffix>CR|DR)?$",
    re.IGNORECASE,
)
CARD_RE = re.compile(r"(?<!\d)(\d{4}(?:\s+\d{4}){3})(?!\d)")
FX_RE = re.compile(
    r"^(?P<foreign_amount>\d[\d,]*\.\d{2})\s+"
    r"(?P<foreign_currency>[A-Z]{3})@(?P<exchange_rate>\d+(?:\.\d+)?)$"
)
STATEMENT_DATE_RE = re.compile(
    r"Statement\s+Date\s+(\d{1,2}\s+[A-Za-z]+\s+\d{4})",
    re.IGNORECASE,
)

# Fractions of page width. These tolerate page scaling while keeping the same layout.
COL_RECEIVED_END = 0.185
COL_TRANSACTION_END = 0.315
COL_AMOUNT_START = 0.835


@dataclass
class Line:
    top: float
    bottom: float
    words: list[dict]

    @property
    def text(self) -> str:
        return " ".join(w["text"] for w in sorted(self.words, key=lambda w: w["x0"]))


@dataclass
class Transaction:
    source_file: str
    page: int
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
    full_card_number: str | None = field(default=None, repr=False)


@dataclass
class ParseWarning:
    source_file: str
    page: int
    line: str
    reason: str


def normalize_space(value: str) -> str:
    return re.sub(r"\s+", " ", value).strip()


def group_words_into_lines(words: Sequence[dict], y_tolerance: float = 2.2) -> list[Line]:
    """Group pdfplumber words into visual lines using their top coordinate."""
    lines: list[Line] = []
    for word in sorted(words, key=lambda w: (w["top"], w["x0"])):
        if not lines or abs(word["top"] - lines[-1].top) > y_tolerance:
            lines.append(Line(word["top"], word["bottom"], [word]))
        else:
            line = lines[-1]
            line.words.append(word)
            # Keep a running mean so mixed font sizes still group correctly.
            line.top = sum(w["top"] for w in line.words) / len(line.words)
            line.bottom = max(line.bottom, word["bottom"])
    return lines


def split_columns(line: Line, page_width: float) -> tuple[str, str, str, str]:
    received: list[str] = []
    transacted: list[str] = []
    details: list[str] = []
    amount: list[str] = []

    received_end = page_width * COL_RECEIVED_END
    transaction_end = page_width * COL_TRANSACTION_END
    amount_start = page_width * COL_AMOUNT_START

    for word in sorted(line.words, key=lambda w: w["x0"]):
        x = word["x0"]
        if x < received_end:
            received.append(word["text"])
        elif x < transaction_end:
            transacted.append(word["text"])
        elif x < amount_start:
            details.append(word["text"])
        else:
            amount.append(word["text"])

    return tuple(normalize_space(" ".join(part)) for part in (received, transacted, details, amount))


def parse_statement_date(page_text: str) -> date | None:
    text = page_text or ""
    match = STATEMENT_DATE_RE.search(text)
    if not match:
        # Coordinate-based extraction can place the date on the line above the
        # "Statement Date" label. A four-digit year distinguishes it from rows.
        match = re.search(r"\b(\d{1,2}\s+[A-Za-z]+\s+\d{4})\b", text)
    if not match:
        return None
    try:
        return datetime.strptime(match.group(1), "%d %B %Y").date()
    except ValueError:
        return None


def parse_pdf_date(value: str, statement_date: date | None) -> date | None:
    match = DATE_RE.fullmatch(normalize_space(value))
    if not match:
        return None

    day, month_text, year_text = match.groups()
    try:
        month = datetime.strptime(month_text.title(), "%b").month
    except ValueError:
        return None

    year = int(year_text)
    if len(year_text) == 2:
        if statement_date:
            century = statement_date.year - (statement_date.year % 100)
            year = century + year
            if year > statement_date.year + 1:
                year -= 100
            elif year < statement_date.year - 98:
                year += 100
        else:
            # Matches datetime's conventional 1969/2068 pivot.
            year = 2000 + year if year <= 68 else 1900 + year

    try:
        return date(year, month, int(day))
    except ValueError:
        return None


def parse_amount(value: str) -> tuple[Decimal, str, bool] | None:
    compact = normalize_space(value).replace(" ", "")
    match = AMOUNT_RE.fullmatch(compact)
    if not match:
        return None

    try:
        amount = Decimal(match.group("amount").replace(",", ""))
    except InvalidOperation:
        return None

    suffix = (match.group("suffix") or "").upper()
    is_credit = bool(match.group("sign")) or suffix == "CR"
    signed = -amount if is_credit else amount
    return amount, format(signed, ".2f"), is_credit


def find_card_context(lines: Sequence[Line], title_index: int) -> tuple[str | None, str | None]:
    """Find the nearest card number and cardholder above a transaction section."""
    lower_bound = max(0, title_index - 8)
    for idx in range(title_index - 1, lower_bound - 1, -1):
        text = normalize_space(lines[idx].text)
        match = CARD_RE.search(text)
        if not match:
            continue

        full_card = re.sub(r"\s+", "", match.group(1))
        before = normalize_space(text[: match.start()])
        before = re.sub(r"\bCard\s+number\b", "", before, flags=re.IGNORECASE).strip(" :-")

        cardholder = before or None
        if not cardholder and idx > 0:
            previous = normalize_space(lines[idx - 1].text)
            if not re.search(r"Statement Date|Sheet number|Card number", previous, re.IGNORECASE):
                cardholder = previous or None
        return cardholder, full_card

    return None, None


def is_section_title(text: str) -> bool:
    return "YOUR TRANSACTION DETAILS" in text.upper()


def is_header_or_terminator(text: str) -> bool:
    upper = text.upper()
    if upper in {"AMOUNT", "DETAILS", "RECEIVED BY US", "TRANSACTION DATE"}:
        return True
    return any(
        marker in upper
        for marker in (
            "RECEIVED BY US",
            "TRANSACTION DATE",
            "NO TRANSACTIONS FOR THIS ACCOUNT",
            "SUMMARY OF INTEREST",
            "NO INTEREST CHARGED",
            "ESTIMATED INTEREST",
            "YOUR VISA CARD STATEMENT",
        )
    )


def extract_pdf(
    pdf_path: Path,
    currency: str | None,
    include_full_card: bool,
) -> tuple[list[Transaction], list[ParseWarning]]:
    transactions: list[Transaction] = []
    warnings: list[ParseWarning] = []

    current_cardholder: str | None = None
    current_card: str | None = None
    statement_date: date | None = None

    with pdfplumber.open(pdf_path) as pdf:
        for page_number, page in enumerate(pdf.pages, start=1):
            page_text = page.extract_text(x_tolerance=1.5, y_tolerance=2) or ""
            statement_date = parse_statement_date(page_text) or statement_date

            words = page.extract_words(
                x_tolerance=1.5,
                y_tolerance=2,
                keep_blank_chars=False,
                use_text_flow=False,
            )
            lines = group_words_into_lines(words)
            title_indices = [i for i, line in enumerate(lines) if is_section_title(line.text)]

            for section_number, title_index in enumerate(title_indices):
                found_holder, found_card = find_card_context(lines, title_index)
                current_cardholder = found_holder or current_cardholder
                current_card = found_card or current_card

                next_title = (
                    title_indices[section_number + 1]
                    if section_number + 1 < len(title_indices)
                    else len(lines)
                )

                current_transaction: Transaction | None = None

                for line in lines[title_index + 1 : next_title]:
                    raw_line = normalize_space(line.text)
                    if not raw_line:
                        continue

                    if CARD_RE.search(raw_line) or re.fullmatch(r"Card number", raw_line, re.IGNORECASE):
                        break
                    if is_header_or_terminator(raw_line):
                        if "NO TRANSACTIONS" in raw_line.upper() or "SUMMARY OF INTEREST" in raw_line.upper():
                            break
                        continue

                    received_text, transacted_text, details_text, amount_text = split_columns(
                        line, page.width
                    )
                    received_date = parse_pdf_date(received_text, statement_date)
                    transaction_date = parse_pdf_date(transacted_text, statement_date)
                    parsed_amount = parse_amount(amount_text)

                    if received_date and transaction_date and parsed_amount:
                        amount, signed_amount, is_credit = parsed_amount
                        current_transaction = Transaction(
                            source_file=pdf_path.name,
                            page=page_number,
                            statement_date=statement_date.isoformat() if statement_date else None,
                            cardholder=current_cardholder,
                            card_last4=current_card[-4:] if current_card else None,
                            received_date=received_date.isoformat(),
                            transaction_date=transaction_date.isoformat(),
                            details=details_text,
                            amount=format(amount, ".2f"),
                            signed_amount=signed_amount,
                            direction="credit" if is_credit else "debit",
                            currency=currency,
                            raw_amount=amount_text,
                            full_card_number=current_card if include_full_card else None,
                        )
                        transactions.append(current_transaction)
                        continue

                    # Continuation lines belong to the previous transaction. Foreign-currency
                    # details are parsed into separate fields; ordinary wraps extend details.
                    continuation = details_text or raw_line
                    fx_match = FX_RE.fullmatch(continuation)
                    if current_transaction and fx_match:
                        current_transaction.foreign_amount = fx_match.group("foreign_amount").replace(",", "")
                        current_transaction.foreign_currency = fx_match.group("foreign_currency")
                        current_transaction.exchange_rate = fx_match.group("exchange_rate")
                        continue

                    if current_transaction and continuation.upper() == "VISA EXCHANGE RATE":
                        current_transaction.exchange_rate_source = "Visa"
                        continue

                    if current_transaction and details_text and not amount_text:
                        current_transaction.details = normalize_space(
                            f"{current_transaction.details} {details_text}"
                        )
                        continue

                    # Flag lines that occupy transaction columns but did not parse. This is
                    # intentionally conservative, so batch runs can be audited.
                    if (received_text or transacted_text or amount_text) and not is_header_or_terminator(raw_line):
                        warnings.append(
                            ParseWarning(
                                source_file=pdf_path.name,
                                page=page_number,
                                line=raw_line,
                                reason="Line used transaction columns but did not match two dates plus an amount",
                            )
                        )

    return transactions, warnings


def collect_pdfs(inputs: Sequence[str]) -> list[Path]:
    found: set[Path] = set()
    for raw in inputs:
        path = Path(raw)
        if path.is_file() and path.suffix.lower() == ".pdf":
            found.add(path.resolve())
        elif path.is_dir():
            found.update(p.resolve() for p in path.rglob("*.pdf"))
        else:
            # pathlib does not expand absolute globs, so split on the first wildcard.
            import glob

            found.update(Path(p).resolve() for p in glob.glob(raw, recursive=True) if p.lower().endswith(".pdf"))
    return sorted(found)


def write_csv(path: Path, rows: Sequence[Transaction], include_full_card: bool) -> None:
    fieldnames = [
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
    if include_full_card:
        fieldnames.insert(5, "full_card_number")

    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", newline="", encoding="utf-8-sig") as handle:
        writer = csv.DictWriter(handle, fieldnames=fieldnames)
        writer.writeheader()
        for row in rows:
            data = asdict(row)
            if not include_full_card:
                data.pop("full_card_number", None)
            writer.writerow({key: data.get(key) for key in fieldnames})


def write_jsonl(path: Path, rows: Iterable[object]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8") as handle:
        for row in rows:
            handle.write(json.dumps(asdict(row), ensure_ascii=False) + "\n")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("inputs", nargs="+", help="PDF file(s), directory/directories, or glob(s)")
    parser.add_argument("--csv", type=Path, default=Path("transactions.csv"))
    parser.add_argument("--jsonl", type=Path, help="Optional JSON Lines output")
    parser.add_argument("--warnings", type=Path, default=Path("parse_warnings.jsonl"))
    parser.add_argument("--currency", default="GBP", help="Statement currency; use an empty string to omit")
    parser.add_argument(
        "--include-full-card",
        action="store_true",
        help="Include the full card number. Default output keeps only the last four digits.",
    )
    parser.add_argument(
        "--fail-on-warning",
        action="store_true",
        help="Exit with status 2 when any suspicious line is found.",
    )
    return parser


def main() -> int:
    args = build_parser().parse_args()
    pdfs = collect_pdfs(args.inputs)
    if not pdfs:
        print("No PDF files found.", file=sys.stderr)
        return 1

    all_transactions: list[Transaction] = []
    all_warnings: list[ParseWarning] = []
    for pdf_path in pdfs:
        try:
            transactions, warnings = extract_pdf(
                pdf_path,
                currency=args.currency or None,
                include_full_card=args.include_full_card,
            )
        except Exception as exc:  # one bad PDF should not kill the entire batch
            all_warnings.append(
                ParseWarning(pdf_path.name, 0, "", f"Could not process PDF: {exc}")
            )
            continue

        all_transactions.extend(transactions)
        all_warnings.extend(warnings)
        print(f"{pdf_path.name}: {len(transactions)} transactions, {len(warnings)} warnings")

    write_csv(args.csv, all_transactions, args.include_full_card)
    if args.jsonl:
        write_jsonl(args.jsonl, all_transactions)
    write_jsonl(args.warnings, all_warnings)

    print(f"Wrote {len(all_transactions)} transactions to {args.csv}")
    print(f"Wrote {len(all_warnings)} warnings to {args.warnings}")
    return 2 if args.fail_on_warning and all_warnings else 0


if __name__ == "__main__":
    raise SystemExit(main())
