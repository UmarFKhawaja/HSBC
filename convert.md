# `convert.py`

## Usage

Convert simple bank CSV exports into the transaction schema produced by
`extract.py`.

The expected input has three columns:

```csv
28/07/2021,CAFFE NERO BIRMINGHAM,-1.35
```

A header is optional. By default, each filename must have this form:

```text
XX-XX-XX-YYYYYYYY.csv
```

Here, `XX-XX-XX` is a sort code and `YYYYYYYY` is an eight-digit account
number.

Install:

```bash
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements.txt
```

Example:

```bash
python convert.py ./bank_csvs \
    --csv transactions.csv \
    --jsonl transactions.jsonl \
    --warnings conversion_warnings.jsonl \
    --currency GBP
```

## Purpose

`convert.py` normalizes simple bank-account CSV exports so that they can be
combined with transactions extracted from PDF card statements by `extract.py`.
It:

1. discovers input CSV files;
2. validates filename metadata and input rows;
3. normalizes dates, descriptions, and amounts;
4. maps each row to the shared transaction schema;
5. writes valid transactions and audit warnings separately.

The source and target systems use opposite amount signs. A conventional bank
export normally represents spending as negative, while this repository's
shared schema represents debits as positive:

| Source amount | Meaning | Output `direction` | Output `signed_amount` |
| --- | --- | --- | --- |
| Negative | Money spent | `debit` | Positive |
| Positive | Money received | `credit` | Negative |
| Zero | No movement | `debit` | Zero, with a warning |

## Data model

The script uses two data classes:

- `Transaction` represents one normalized row in the same column layout used
  by `extract.py`.
- `ConversionWarning` records the source filename, CSV row number, original
  row values, and the reason a row or file needs attention.

`OUTPUT_FIELDS` fixes the CSV column order. Fields that do not apply to a bank
CSV, such as PDF page number and foreign-exchange metadata, are left empty.

## Overall processing flow

### 1. Parse command-line options

`build_parser()` accepts one or more CSV files, directories, or glob patterns.
It also configures:

- the CSV destination;
- optional transaction JSONL output;
- the warnings JSONL destination;
- the currency assigned to every transaction;
- an optional cardholder or account-holder value;
- an optional statement date assigned to every transaction;
- whether nonstandard filenames are allowed;
- whether warnings should produce a non-zero exit status.

`--statement-date` must use ISO `YYYY-MM-DD` format. An empty `--currency`
value is converted to `None`.

### 2. Discover input CSVs

`collect_csvs()` handles each supplied input as follows:

- a CSV file is added directly;
- a directory is searched recursively for `*.csv`;
- anything else is treated as a recursive-capable glob pattern.

Resolved paths are stored in a set to remove duplicates and then sorted for
deterministic processing.

The configured output CSV, JSONL, and warning paths are explicitly removed from
the discovered inputs. This prevents a previous output file from being
converted as though it were a source file when an input directory also contains
the outputs.

### 3. Read account metadata from the filename

`parse_filename()` accepts only filenames matching
`XX-XX-XX-YYYYYYYY.csv`. It extracts the sort code and account number.

The sort code is validated but is not copied to the output schema. The last
four digits of the account number are stored in `card_last4`, allowing records
to be grouped without adding a new account-number field or placing the full
number in a dedicated output column. The complete filename remains available
in `source_file`.

Filename handling depends on the command-line mode:

- by default, a nonstandard filename produces a file-level warning and none of
  that file's rows are converted;
- with `--allow-nonstandard-filenames`, the warning is retained, rows are
  converted, and `card_last4` is left empty.

### 4. Open and iterate through the CSV

The file is opened with `utf-8-sig`, which accepts ordinary UTF-8 and removes a
leading byte-order mark when present. CSV parsing uses Python's standard
`csv.reader`, so quoted descriptions containing commas are handled correctly.

Empty rows are ignored. The first row is also ignored when its first field,
after basic normalization, is one of:

- `date`;
- `transaction date`;
- `posted date`.

All other non-empty rows must contain exactly three columns:

```text
date, description, amount
```

A row with any other column count is rejected with a warning.

### 5. Validate and normalize each row

Each three-column row is checked independently:

1. The description is collapsed to single spaces and must not be empty.
2. The date must be a valid `DD/MM/YYYY` value and is converted to ISO
   `YYYY-MM-DD`.
3. The amount must be a finite decimal value.

`parse_source_amount()` tolerates:

- surrounding whitespace;
- comma digit separators;
- the `£` symbol;
- accounting-style negative values in parentheses, such as `(12.34)`.

Rows with an invalid description, date, or amount are written to the warning
file and are not converted.

### 6. Convert the amount convention

`convert_amount()` takes the absolute source amount for the output `amount`
field and applies the repository's sign convention:

- a negative source amount becomes a debit with positive `signed_amount`;
- a positive source amount becomes a credit with negative `signed_amount`;
- zero is retained as a debit with `0.00` and generates a warning.

Both `amount` and `signed_amount` are formatted with two decimal places. The
original trimmed amount text is retained in `raw_amount`.

### 7. Build the shared transaction record

For every valid row, `convert_file()` creates a `Transaction` with:

- `source_file` set to the CSV filename;
- `page` set to `None`, because the input is not a PDF;
- `statement_date` and `cardholder` copied from optional command-line values;
- `card_last4` taken from the filename when available;
- both `received_date` and `transaction_date` set to the source row's date;
- normalized details and converted amount fields;
- the configured currency;
- foreign-exchange fields left empty.

Using the same date for both date fields preserves compatibility with the PDF
extractor schema even though the simple CSV source provides only one date.

### 8. Process files independently

`main()` calls `convert_file()` for each discovered CSV. Unexpected failure in
one file is converted into a file-level warning so that the remaining files can
still be processed.

Valid transactions and warnings from every file are accumulated into separate
lists, and per-file counts are printed.

### 9. Write results and select an exit status

The CSV writer creates parent directories, writes the shared schema header, and
emits all valid transactions. It uses `utf-8-sig` for spreadsheet
compatibility.

The optional transaction output and the warning output use JSON Lines: one JSON
object per line. The warnings file is written even when there are no warnings.

The process exits with:

- `0` after a normal batch run;
- `1` if no input CSV files were found;
- `2` if `--fail-on-warning` was supplied and at least one warning exists.

Warnings do not otherwise prevent valid rows from being written.

## Detailed pseudocode

```text
FUNCTION main:
    args = parse command-line arguments
    output_paths = configured CSV, warnings, and optional JSONL paths
    csv_files = collect unique input CSVs, excluding output_paths

    IF csv_files is empty:
        print error
        RETURN 1

    all_transactions = empty list
    all_warnings = empty list

    FOR each CSV in sorted csv_files:
        TRY:
            transactions, warnings = convert_file(
                CSV,
                currency,
                cardholder,
                statement_date,
                strict_filename = NOT allow_nonstandard_filenames
            )
        CATCH any unexpected processing error:
            transactions = empty list
            warnings = one file-level warning

        append transactions to all_transactions
        append warnings to all_warnings
        print per-file counts

    write all_transactions to CSV

    IF a transaction JSONL path was supplied:
        write all_transactions to JSONL

    write all_warnings to warning JSONL
    print total counts

    IF fail-on-warning is enabled AND warnings exist:
        RETURN 2
    RETURN 0
```

```text
FUNCTION convert_file(path, currency, cardholder, statement_date,
                      strict_filename):
    transactions = empty list
    warnings = empty list

    account_details = parse sort code and account number from filename

    IF filename is invalid:
        add filename warning

        IF strict_filename:
            RETURN no transactions and the warning

        account_number = none
    ELSE:
        account_number = parsed account number

    TRY to open CSV as UTF-8 with optional byte-order mark:
        IF opening fails:
            RETURN no transactions and an open-file warning

    FOR each CSV row, numbered from 1:
        IF row is empty:
            CONTINUE

        IF row is the recognized first-row header:
            CONTINUE

        IF row does not contain exactly three columns:
            add column-count warning
            CONTINUE

        raw_date, raw_details, raw_amount = row
        details = normalize whitespace in raw_details

        IF details is empty:
            add description warning
            CONTINUE

        TRY to parse raw_date as DD/MM/YYYY:
            IF invalid:
                add date warning
                CONTINUE

        TRY to parse raw_amount as a finite Decimal:
            IF invalid:
                add amount warning
                CONTINUE

        amount, signed_amount, direction = convert amount convention

        IF source amount is zero:
            add warning, but retain the row

        transaction = shared Transaction containing:
            source filename
            no PDF page
            optional statement date and cardholder
            account number's last four digits, when available
            source date for both date fields
            normalized description
            absolute amount
            inverted signed amount and direction
            configured currency
            no foreign-exchange metadata
            original amount text

        append transaction

    RETURN transactions, warnings
```

```text
FUNCTION convert_amount(source_amount):
    absolute = absolute value of source_amount

    IF source_amount is negative:
        direction = debit
        signed_amount = positive absolute
    ELSE IF source_amount is positive:
        direction = credit
        signed_amount = negative absolute
    ELSE:
        direction = debit
        signed_amount = zero

    RETURN absolute and signed amounts formatted to two decimal places,
           plus direction
```

## Important assumptions and limitations

- Input rows must contain exactly a date, description, and amount.
- Dates must use `DD/MM/YYYY`; no automatic locale or alternate-format
  detection is attempted.
- Only a small set of first-column names is recognized as a header, and the
  header is skipped only when it is the first physical row.
- Standard filenames must contain a six-digit sort code and eight-digit
  account number in the exact documented layout.
- The target schema has no dedicated bank-account or sort-code fields.
  Consequently, only the account-number suffix is mapped to `card_last4`; the
  sort code is not emitted.
- A single source date is copied to both target date fields.
- Currency, cardholder, and statement date are file-independent command-line
  values applied uniformly to every converted row in the run.
- No foreign-exchange information can be derived from the three-column source
  format.
- Warning files may include sensitive original row data and should be protected
  like the source statements.
