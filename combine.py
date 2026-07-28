#!/usr/bin/env python3
"""Combine numbered transaction CSV and JSONL files into one pair of outputs.

Accepted input filenames:
    transactions1.csv
    transactions2.csv
    transactions1.jsonl
    transactions25.jsonl

Only positive integer suffixes are accepted. The default invocation scans the
current directory recursively and writes:

    transactions.csv
    transactions.jsonl

Rows are kept in numeric file order and in their original within-file order.
Exact duplicate records are removed by default, which is useful when the same
batch exists in both CSV and JSONL form.

Examples:
    python combine.py
    python combine.py ./exports
    python combine.py './exports/transactions*.csv' './more/*.jsonl'
    python combine.py ./exports --keep-duplicates
"""

from __future__ import annotations

import argparse
import csv
import glob
import json
import re
import sys
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Iterable, Iterator, Mapping, Sequence


INPUT_NAME_RE = re.compile(
    r"^transactions(?P<number>[1-9]\d*)\.(?P<format>csv|jsonl)$",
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

# These fields should be present and non-empty in normal extractor output.
REQUIRED_VALUES = {
    "source_file",
    "received_date",
    "transaction_date",
    "details",
    "amount",
    "signed_amount",
    "direction",
}


@dataclass(frozen=True)
class InputFile:
    path: Path
    number: int
    format: str


@dataclass
class CombineWarning:
    input_file: str
    record: int
    reason: str


def parse_input_name(path: Path) -> InputFile | None:
    """Return numbered-file metadata, or None for a non-matching filename."""
    match = INPUT_NAME_RE.fullmatch(path.name)
    if not match:
        return None
    return InputFile(
        path=path.resolve(),
        number=int(match.group("number")),
        format=match.group("format").lower(),
    )


def collect_inputs(raw_inputs: Sequence[str], excluded: Iterable[Path]) -> list[InputFile]:
    """Expand files, directories, and recursive globs, then sort numerically."""
    excluded_paths = {path.resolve() for path in excluded}
    candidates: set[Path] = set()

    for raw in raw_inputs or ["."]:
        path = Path(raw)
        if path.is_file():
            candidates.add(path.resolve())
        elif path.is_dir():
            candidates.update(item.resolve() for item in path.rglob("transactions*.*"))
        else:
            candidates.update(
                Path(match).resolve()
                for match in glob.glob(raw, recursive=True)
                if Path(match).is_file()
            )

    inputs: list[InputFile] = []
    for path in candidates - excluded_paths:
        parsed = parse_input_name(path)
        if parsed is not None:
            inputs.append(parsed)

    # CSV comes before JSONL for the same numeric suffix. Deduplication then keeps
    # the CSV copy if both files contain the same record.
    format_order = {"csv": 0, "jsonl": 1}
    return sorted(
        inputs,
        key=lambda item: (item.number, format_order[item.format], str(item.path)),
    )


def scalar_to_output(value: Any) -> str | int | None:
    """Normalize CSV and JSON representations into one canonical value."""
    if value is None:
        return None
    if isinstance(value, str):
        stripped = value.strip()
        return stripped if stripped else None
    if isinstance(value, bool):
        return str(value).lower()
    if isinstance(value, (int, float)):
        return str(value)
    # Valid extractor output is scalar. Preserve unexpected structured values as
    # compact JSON rather than losing their content.
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def normalize_page(value: Any) -> int | str | None:
    """Keep page as an integer where possible, matching extractor JSONL output."""
    normalized = scalar_to_output(value)
    if normalized is None:
        return None
    if isinstance(normalized, int):
        return normalized
    text = str(normalized)
    if re.fullmatch(r"\d+", text):
        return int(text)
    return text


def normalize_record(mapping: Mapping[str, Any]) -> dict[str, Any]:
    """Project an input object onto the transaction schema."""
    record: dict[str, Any] = {}
    for field in OUTPUT_FIELDS:
        value = mapping.get(field)
        record[field] = normalize_page(value) if field == "page" else scalar_to_output(value)
    return record


def field_warnings(
    mapping: Mapping[str, Any], input_file: str, record_number: int
) -> list[CombineWarning]:
    warnings: list[CombineWarning] = []

    missing_fields = [field for field in OUTPUT_FIELDS if field not in mapping]
    if missing_fields:
        warnings.append(
            CombineWarning(
                input_file,
                record_number,
                "Missing schema fields, filled with null: " + ", ".join(missing_fields),
            )
        )

    unknown_fields = sorted(
        str(field) for field in mapping.keys() if field is not None and field not in OUTPUT_FIELDS
    )
    if unknown_fields:
        warnings.append(
            CombineWarning(
                input_file,
                record_number,
                "Unknown fields were omitted: " + ", ".join(unknown_fields),
            )
        )

    normalized = normalize_record(mapping)
    empty_required = sorted(
        field for field in REQUIRED_VALUES if normalized.get(field) in (None, "")
    )
    if empty_required:
        warnings.append(
            CombineWarning(
                input_file,
                record_number,
                "Required values are empty: " + ", ".join(empty_required),
            )
        )

    if normalized["page"] is not None and not isinstance(normalized["page"], int):
        warnings.append(
            CombineWarning(
                input_file,
                record_number,
                f"Page is not an integer: {normalized['page']!r}",
            )
        )

    return warnings


def read_csv_file(path: Path) -> tuple[list[dict[str, Any]], list[CombineWarning]]:
    rows: list[dict[str, Any]] = []
    warnings: list[CombineWarning] = []

    try:
        handle = path.open("r", newline="", encoding="utf-8-sig")
    except OSError as exc:
        return [], [CombineWarning(path.name, 0, f"Could not open CSV: {exc}")]

    with handle:
        reader = csv.DictReader(handle)
        if reader.fieldnames is None:
            return [], [CombineWarning(path.name, 1, "CSV has no header")]

        # Report header-level differences once rather than repeating them for
        # every row. Individual required-value checks still happen per row.
        header = [name for name in reader.fieldnames if name is not None]
        missing = [field for field in OUTPUT_FIELDS if field not in header]
        unknown = [field for field in header if field not in OUTPUT_FIELDS]
        if missing:
            warnings.append(
                CombineWarning(
                    path.name,
                    1,
                    "CSV header is missing fields, filled with null: " + ", ".join(missing),
                )
            )
        if unknown:
            warnings.append(
                CombineWarning(
                    path.name,
                    1,
                    "CSV header has fields that were omitted: " + ", ".join(unknown),
                )
            )

        for line_number, raw in enumerate(reader, start=2):
            if raw.get(None):
                warnings.append(
                    CombineWarning(
                        path.name,
                        line_number,
                        "CSV row contains more values than the header",
                    )
                )

            mapping = {key: value for key, value in raw.items() if key is not None}
            if not any(value and value.strip() for value in mapping.values()):
                continue

            normalized = normalize_record(mapping)
            empty_required = sorted(
                field for field in REQUIRED_VALUES if normalized.get(field) in (None, "")
            )
            if empty_required:
                warnings.append(
                    CombineWarning(
                        path.name,
                        line_number,
                        "Required values are empty: " + ", ".join(empty_required),
                    )
                )
            if normalized["page"] is not None and not isinstance(normalized["page"], int):
                warnings.append(
                    CombineWarning(
                        path.name,
                        line_number,
                        f"Page is not an integer: {normalized['page']!r}",
                    )
                )
            rows.append(normalized)

    return rows, warnings


def read_jsonl_file(path: Path) -> tuple[list[dict[str, Any]], list[CombineWarning]]:
    rows: list[dict[str, Any]] = []
    warnings: list[CombineWarning] = []

    try:
        handle = path.open("r", encoding="utf-8-sig")
    except OSError as exc:
        return [], [CombineWarning(path.name, 0, f"Could not open JSONL: {exc}")]

    with handle:
        for line_number, line in enumerate(handle, start=1):
            stripped = line.strip()
            if not stripped:
                continue
            try:
                value = json.loads(stripped)
            except json.JSONDecodeError as exc:
                warnings.append(
                    CombineWarning(
                        path.name,
                        line_number,
                        f"Invalid JSON: {exc.msg} at column {exc.colno}",
                    )
                )
                continue

            if not isinstance(value, dict):
                warnings.append(
                    CombineWarning(path.name, line_number, "JSONL value is not an object")
                )
                continue

            warnings.extend(field_warnings(value, path.name, line_number))
            rows.append(normalize_record(value))

    return rows, warnings


def record_key(record: Mapping[str, Any]) -> tuple[Any, ...]:
    """Return a hashable key covering every output field."""
    return tuple(record.get(field) for field in OUTPUT_FIELDS)


def remove_duplicates(rows: Iterable[dict[str, Any]]) -> tuple[list[dict[str, Any]], int]:
    unique: list[dict[str, Any]] = []
    seen: set[tuple[Any, ...]] = set()
    duplicate_count = 0

    for row in rows:
        key = record_key(row)
        if key in seen:
            duplicate_count += 1
            continue
        seen.add(key)
        unique.append(row)

    return unique, duplicate_count


def write_csv(path: Path, rows: Iterable[Mapping[str, Any]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", newline="", encoding="utf-8-sig") as handle:
        writer = csv.DictWriter(handle, fieldnames=OUTPUT_FIELDS)
        writer.writeheader()
        for row in rows:
            writer.writerow({field: row.get(field) for field in OUTPUT_FIELDS})


def write_jsonl(path: Path, rows: Iterable[Mapping[str, Any]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8") as handle:
        for row in rows:
            output = {field: row.get(field) for field in OUTPUT_FIELDS}
            handle.write(json.dumps(output, ensure_ascii=False) + "\n")


def write_warnings(path: Path, warnings: Iterable[CombineWarning]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8") as handle:
        for warning in warnings:
            handle.write(json.dumps(asdict(warning), ensure_ascii=False) + "\n")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "inputs",
        nargs="*",
        help=(
            "Matching files, directories, or glob patterns. "
            "Defaults to the current directory."
        ),
    )
    parser.add_argument(
        "--csv",
        type=Path,
        default=Path("transactions.csv"),
        help="Combined CSV output (default: transactions.csv)",
    )
    parser.add_argument(
        "--jsonl",
        type=Path,
        default=Path("transactions.jsonl"),
        help="Combined JSONL output (default: transactions.jsonl)",
    )
    parser.add_argument(
        "--warnings",
        type=Path,
        default=Path("combine_warnings.jsonl"),
        help="Validation warnings output (default: combine_warnings.jsonl)",
    )
    parser.add_argument(
        "--keep-duplicates",
        action="store_true",
        help="Retain exact duplicate records instead of removing them",
    )
    parser.add_argument(
        "--fail-on-warning",
        action="store_true",
        help="Exit with status 2 if any validation warning is generated",
    )
    return parser


def main() -> int:
    args = build_parser().parse_args()
    input_files = collect_inputs(
        args.inputs,
        excluded=[args.csv, args.jsonl, args.warnings],
    )

    if not input_files:
        print(
            "No files matching transactions<positive integer>.csv or "
            "transactions<positive integer>.jsonl were found.",
            file=sys.stderr,
        )
        return 1

    all_rows: list[dict[str, Any]] = []
    all_warnings: list[CombineWarning] = []

    for input_file in input_files:
        try:
            if input_file.format == "csv":
                rows, warnings = read_csv_file(input_file.path)
            else:
                rows, warnings = read_jsonl_file(input_file.path)
        except Exception as exc:  # one damaged file should not stop the batch
            rows = []
            warnings = [
                CombineWarning(
                    input_file.path.name,
                    0,
                    f"Could not process file: {type(exc).__name__}: {exc}",
                )
            ]

        all_rows.extend(rows)
        all_warnings.extend(warnings)
        print(
            f"{input_file.path.name}: {len(rows)} records, "
            f"{len(warnings)} warnings"
        )

    duplicate_count = 0
    if not args.keep_duplicates:
        all_rows, duplicate_count = remove_duplicates(all_rows)

    write_csv(args.csv, all_rows)
    write_jsonl(args.jsonl, all_rows)
    write_warnings(args.warnings, all_warnings)

    print(f"Wrote {len(all_rows)} records to {args.csv}")
    print(f"Wrote {len(all_rows)} records to {args.jsonl}")
    if duplicate_count:
        print(f"Removed {duplicate_count} exact duplicate records")
    print(f"Wrote {len(all_warnings)} warnings to {args.warnings}")

    return 2 if args.fail_on_warning and all_warnings else 0


if __name__ == "__main__":
    raise SystemExit(main())
