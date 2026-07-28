# HSBC transaction tools

This repository contains three command-line utilities for normalizing and
combining financial transactions in one shared schema:

- [`extract.py`](extract.py) extracts card transactions from HSBC-style PDF
  statements using word coordinates and visual columns.
- [`convert.py`](convert.py) converts simple three-column bank CSV exports into
  the same output layout.
- [`combine.py`](combine.py) validates and combines numbered transaction CSV
  and JSONL batches, removing exact duplicates by default.

All three tools support batch processing and a separate JSON Lines warning log
for records that need review. The extractor and converter create normalized
batches; the combiner consolidates those batches into one CSV/JSONL pair.

For implementation details and pseudocode, see
[`extract.md`](extract.md), [`convert.md`](convert.md), and
[`combine.md`](combine.md).

## Requirements

- Python 3.10 or later
- `pdfplumber` for PDF extraction

The CSV converter and batch combiner otherwise use only the Python standard
library.

## Setup

From the repository root, create a virtual environment and install the
dependency:

```bash
python3 -m venv .venv
source .venv/bin/activate
python -m pip install --upgrade pip
python -m pip install -r requirements.txt
```

On Windows PowerShell, activate the environment with:

```powershell
.\.venv\Scripts\Activate.ps1
```

Run the scripts from the repository root; none of the utilities needs to be
installed as a package.

## Shared output schema

All three tools use compatible transaction records. Important fields include:

| Field | Meaning |
| --- | --- |
| `source_file` | Name of the input PDF or CSV |
| `page` | PDF page number; empty for bank CSV input |
| `statement_date` | Statement date when known |
| `cardholder` | Cardholder/account-holder when known |
| `card_last4` | Last four card or account digits |
| `received_date` | ISO date received or posted |
| `transaction_date` | ISO transaction date |
| `details` | Normalized transaction description |
| `amount` | Unsigned amount with two decimal places |
| `signed_amount` | Positive debit or negative credit |
| `direction` | `debit` or `credit` |
| `currency` | Assigned statement currency |
| `foreign_*` | Optional PDF foreign-exchange metadata |
| `raw_amount` | Amount text from the source |

The repository uses a reporting-oriented sign convention:

- debits are positive;
- credits are negative.

This differs from many bank CSV exports, so `convert.py` deliberately reverses
the source sign when creating `signed_amount`.

## Extract transactions from PDFs

Use `extract.py` for similarly structured HSBC-style card statement PDFs. The
parser expects visual columns for received date, transaction date, details, and
amount.

The input arguments can be individual PDFs, directories searched recursively,
or glob patterns:

```bash
python extract.py ./statements \
    --csv output/card_transactions.csv \
    --jsonl output/card_transactions.jsonl \
    --warnings output/pdf_warnings.jsonl \
    --currency GBP
```

Common options:

| Option | Default | Purpose |
| --- | --- | --- |
| `--csv PATH` | `transactions.csv` | Transaction CSV destination |
| `--jsonl PATH` | Not written | Optional transaction JSONL destination |
| `--warnings PATH` | `parse_warnings.jsonl` | Warning JSONL destination |
| `--currency CODE` | `GBP` | Currency stored on every transaction |
| `--include-full-card` | Off | Include full card numbers in output |
| `--fail-on-warning` | Off | Exit with status 2 when warnings exist |

Pass an empty currency string to leave `currency` unset:

```bash
python extract.py ./statements --currency ""
```

Full card numbers are omitted by default. Use `--include-full-card` only when
the additional sensitive data is required and the output can be stored
appropriately.

See [`extract.md`](extract.md) for the coordinate parsing rules, continuation
line handling, pseudocode, and known limitations.

## Convert bank CSV exports

Use `convert.py` for CSV files whose rows have three fields:

```csv
28/07/2021,CAFFE NERO BIRMINGHAM,-1.35
29/07/2021,SALARY,2500.00
```

The first row may be a recognized header. Descriptions containing commas must
be CSV-quoted:

```csv
date,description,amount
28/07/2021,"CAFE, BIRMINGHAM",-1.35
```

By default, source filenames must use:

```text
XX-XX-XX-YYYYYYYY.csv
```

For example, `12-34-56-12345678.csv` identifies sort code `12-34-56` and
account number `12345678`. Only the account suffix `5678` is placed in
`card_last4`.

Convert one file or a recursively searched directory:

```bash
python convert.py ./bank_csvs \
    --csv output/bank_transactions.csv \
    --jsonl output/bank_transactions.jsonl \
    --warnings output/conversion_warnings.jsonl \
    --currency GBP
```

Common options:

| Option | Default | Purpose |
| --- | --- | --- |
| `--csv PATH` | `transactions.csv` | Transaction CSV destination |
| `--jsonl PATH` | Not written | Optional transaction JSONL destination |
| `--warnings PATH` | `conversion_warnings.jsonl` | Warning JSONL destination |
| `--currency CODE` | `GBP` | Currency stored on every transaction |
| `--cardholder TEXT` | Empty | Holder value applied to every row |
| `--statement-date DATE` | Empty | ISO `YYYY-MM-DD` date applied to every row |
| `--allow-nonstandard-filenames` | Off | Convert files with other names |
| `--fail-on-warning` | Off | Exit with status 2 when warnings exist |

For example:

```bash
python convert.py './bank_csvs/**/*.csv' \
    --csv output/bank_transactions.csv \
    --cardholder "Example Account" \
    --statement-date 2026-07-28 \
    --currency GBP
```

Quote glob patterns so the script, rather than the shell, can expand recursive
patterns consistently.

See [`convert.md`](convert.md) for validation rules, field mapping, amount-sign
conversion, pseudocode, and known limitations.

## Combine normalized batches

Use `combine.py` to consolidate outputs from the extractor, converter, or any
process that writes the same schema. Input basenames must contain a positive
integer suffix:

```text
transactions1.csv
transactions1.jsonl
transactions2.csv
transactions10.jsonl
```

The suffix controls processing order. Records retain their order within each
file. For the same suffix, CSV is processed before JSONL.

With no arguments, the current directory is searched recursively:

```bash
python combine.py
```

Select a directory or quoted glob and explicit destinations when needed:

```bash
python combine.py ./batches \
    --csv output/transactions.csv \
    --jsonl output/transactions.jsonl \
    --warnings output/combine_warnings.jsonl
```

Common options:

| Option | Default | Purpose |
| --- | --- | --- |
| `--csv PATH` | `transactions.csv` | Combined CSV destination |
| `--jsonl PATH` | `transactions.jsonl` | Combined JSONL destination |
| `--warnings PATH` | `combine_warnings.jsonl` | Validation warning destination |
| `--keep-duplicates` | Off | Retain records identical in every output field |
| `--fail-on-warning` | Off | Exit with status 2 when warnings exist |

The combiner always writes both transaction formats. It normalizes CSV and JSON
representations before comparing records, so the same batch saved as both
formats can be deduplicated. The first exact copy is retained. Duplicate removal
is reported in the terminal but does not count as a warning.

Schema differences are auditable:

- missing fields are filled with null;
- unknown fields are omitted;
- empty required fields and invalid page values are reported;
- malformed JSON and non-object JSONL values are skipped.

Most schema warnings retain the normalized record in the output. Use the
warning log to decide whether those records need repair.

See [`combine.md`](combine.md) for discovery and ordering rules,
normalization, validation, deduplication pseudocode, and known limitations.

### Example end-to-end workflow

Create numbered batches so the combiner can discover and order them:

```bash
python extract.py ./statements \
    --csv batches/transactions1.csv \
    --warnings batches/extract_warnings.jsonl

python convert.py ./bank_csvs \
    --csv batches/transactions2.csv \
    --warnings batches/conversion_warnings.jsonl

python combine.py ./batches \
    --csv output/transactions.csv \
    --jsonl output/transactions.jsonl \
    --warnings output/combine_warnings.jsonl \
    --fail-on-warning
```

The intermediate batches are CSV-only, while the combiner writes the final
dataset in both formats. If both CSV and JSONL copies of an intermediate batch
are retained, default exact deduplication normally leaves one copy of each
normalized record.

Do not direct multiple commands to the same output path sequentially: every
writer opens its destination in write mode and replaces existing content.

## Working with warnings

All three tools separate valid or retained transactions from warnings. A
warning can represent:

- a suspicious PDF line;
- an invalid or skipped source CSV row;
- unexpected filename metadata;
- missing, unknown, or invalid combined-schema values;
- malformed JSONL content;
- a source file that could not be processed.

Warnings do not stop a normal batch. Review every warning JSONL before treating
transaction output as complete. For automated validation, add
`--fail-on-warning`; results are still written, but the process exits with
status `2` when any warning exists.

Exit statuses are:

| Status | Meaning |
| --- | --- |
| `0` | Processing completed without a warning-triggered failure |
| `1` | No matching input files were found |
| `2` | Warnings exist and `--fail-on-warning` was used |

An invalid command-line value, such as a malformed `--statement-date`, is
reported by `argparse` and normally exits with status `2` before processing.

## Data handling

PDF statements, input CSV/JSONL batches, combined transaction outputs, and
warning logs contain financial data. In particular:

- warning logs can include original source rows;
- source filenames can contain a full bank account number;
- `--include-full-card` adds full card numbers to PDF-derived output.
- the combined schema excludes `full_card_number`; an extractor batch that
  contains this field has it omitted and generates a warning.

Keep these files out of source control and store them with access controls
appropriate for financial records.
