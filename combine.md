# `combine.py`

## Usage

Combine numbered transaction CSV and JSON Lines batches into one CSV/JSONL
pair.

Accepted input filenames have a positive integer suffix:

```text
transactions1.csv
transactions1.jsonl
transactions2.csv
transactions25.jsonl
```

With no input arguments, the script searches the current directory recursively
and writes `transactions.csv`, `transactions.jsonl`, and
`combine_warnings.jsonl`.

Install the repository environment:

```bash
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements.txt
```

Run the default scan:

```bash
python combine.py
```

Or select inputs and outputs explicitly:

```bash
python combine.py ./exports \
    --csv output/transactions.csv \
    --jsonl output/transactions.jsonl \
    --warnings output/combine_warnings.jsonl
```

## Purpose

`combine.py` consolidates normalized transaction batches produced by
`extract.py`, `convert.py`, or another compatible process. It:

1. discovers files named `transactions<positive integer>.csv` or
   `transactions<positive integer>.jsonl`;
2. processes them in numeric batch order;
3. projects every record onto the repository's transaction schema;
4. reports schema and input-format problems;
5. removes exact duplicate records by default;
6. always writes both a combined CSV and combined JSONL file.

The script preserves the original record order within each input file. When a
CSV and JSONL file have the same suffix, the CSV is processed first. This is
particularly useful when both files represent the same batch: after
normalization, default deduplication retains the CSV copy and discards the
matching JSONL copy.

## Data model

The script uses two data classes:

- `InputFile` stores an input's resolved path, numeric suffix, and format.
  It is immutable because it represents discovered file metadata.
- `CombineWarning` records the input filename, record or line number, and a
  validation message.

Two constants define the target schema:

- `OUTPUT_FIELDS` fixes the 17 output fields and their order;
- `REQUIRED_VALUES` identifies the seven fields expected to be non-empty in a
  normal transaction: source file, both dates, details, amount, signed amount,
  and direction.

Input records are represented as dictionaries after parsing and normalization.

## Overall processing flow

### 1. Parse command-line options

`build_parser()` accepts zero or more matching files, directories, or glob
patterns. With no inputs, the current directory (`.`) is used.

It also configures:

- the combined CSV destination;
- the combined JSONL destination;
- the warning JSONL destination;
- whether exact duplicate records should be retained;
- whether warnings should produce a non-zero exit status.

Unlike the extractor and converter, both transaction output formats are always
written.

### 2. Discover and order numbered inputs

`collect_inputs()` expands each argument as follows:

- an existing file is considered directly;
- a directory is searched recursively for `transactions*.*`;
- anything else is treated as a recursive-capable glob.

Every candidate is then checked by `parse_input_name()`. A file is accepted
only when its basename matches:

```text
transactions[1-9][0-9]*.(csv|jsonl)
```

Matching is case-insensitive. The number must be positive and cannot contain a
leading zero. For example, `transactions1.csv` is accepted, while
`transactions0.csv`, `transactions01.csv`, and `transactions.csv` are ignored.

Configured output and warning paths are removed from the candidates, preventing
a previous combined output from being read as an input.

Duplicate paths are removed and the remaining files are ordered by:

1. numeric suffix;
2. CSV before JSONL for the same suffix;
3. resolved path as a deterministic tie-breaker.

Thus `transactions2.csv` is processed before `transactions10.csv`, regardless
of lexicographic filename ordering.

### 3. Normalize values to one representation

CSV and JSON can represent empty and scalar values differently.
`scalar_to_output()` canonicalizes them:

| Input value | Normalized value |
| --- | --- |
| `null`/`None` | `None` |
| Empty or whitespace-only string | `None` |
| Other string | Trimmed string |
| Boolean | Lowercase `"true"` or `"false"` |
| Number | String form |
| Object or array in a field | Compact, key-sorted JSON string |

`normalize_page()` treats `page` specially. A string containing only digits is
converted to an integer. A null value remains null. Any other value is
preserved in canonical form and later produces a warning.

`normalize_record()` creates a dictionary containing every `OUTPUT_FIELDS`
entry in the configured order. Missing fields become null and fields outside
the schema are omitted.

### 4. Validate schema fields

JSONL objects are checked by `field_warnings()` for:

- missing schema fields, which are filled with null;
- unknown fields, which are omitted;
- empty required values;
- a non-integer, non-null page value.

CSV header differences are reported once per file rather than once per row:

- missing columns are filled with null;
- unknown columns are omitted.

Each CSV row is still checked for empty required values and an invalid page.

Most schema warnings do not reject a record. The normalized record remains in
the combined output so the warning log can be used to decide whether it needs
repair.

### 5. Read CSV inputs

`read_csv_file()` opens each CSV using `utf-8-sig`, accepting ordinary UTF-8
and removing a leading byte-order mark when present.

`csv.DictReader` uses the first line as the header. A file without a readable
header generates a warning and no records.

For every subsequent row:

1. values beyond the number of header columns produce a warning;
2. completely empty rows are ignored;
3. known fields are normalized and projected onto the schema;
4. required values and `page` are validated;
5. the normalized record is retained.

Rows with fewer values than the header receive null values for the absent
columns. They produce a row warning only when a required value is consequently
empty.

### 6. Read JSONL inputs

`read_jsonl_file()` opens each JSON Lines file using `utf-8-sig` and processes
one physical line at a time.

- Blank lines are ignored.
- Invalid JSON produces a warning and that line is skipped.
- A valid JSON value that is not an object produces a warning and is skipped.
- A JSON object is checked for schema differences, normalized, and retained.

This means a valid object can generate warnings and still appear in the output,
whereas malformed JSON and non-object values cannot be converted into records.

### 7. Isolate file-level failures

`main()` selects the appropriate reader for each `InputFile`. An unexpected
exception is converted into a file-level warning, and processing continues with
the next input file.

Rows and warnings are accumulated in input order. Per-file record and warning
counts are printed.

### 8. Remove exact duplicates

Unless `--keep-duplicates` is used, `remove_duplicates()` builds a key from all
17 normalized output fields.

The first record with a particular key is kept; later records whose values are
identical in every output field are removed. Relative order of retained records
does not change.

Duplicate removal:

- happens after all files have been read and normalized;
- works across both CSV and JSONL sources;
- does not treat partial similarity as a duplicate;
- reports only a total removed count on standard output, not a warning.

With `--keep-duplicates`, this step is skipped entirely.

### 9. Write results and select an exit status

The script always writes:

- a UTF-8-with-BOM CSV using `OUTPUT_FIELDS` as its header;
- a UTF-8 JSONL file with the same fields;
- a UTF-8 warning JSONL file containing `CombineWarning` objects.

Parent directories are created automatically. All destinations are opened in
write mode, so existing files at those paths are replaced.

The process exits with:

- `0` after a normal combine run;
- `1` if no matching numbered transaction inputs were found;
- `2` if `--fail-on-warning` was supplied and validation warnings exist.

Removed duplicates do not count as warnings and therefore do not trigger exit
status `2`.

## Detailed pseudocode

```text
FUNCTION main:
    args = parse command-line arguments

    input_files = collect inputs from:
        explicit files, directories, or globs
        current directory when no inputs were given
    exclude configured output and warning paths

    IF input_files is empty:
        print error
        RETURN 1

    all_rows = empty list
    all_warnings = empty list

    FOR each input file in numeric/format/path order:
        TRY:
            IF input format is CSV:
                rows, warnings = read_csv_file(path)
            ELSE:
                rows, warnings = read_jsonl_file(path)
        CATCH any unexpected processing error:
            rows = empty list
            warnings = one file-level warning

        append rows to all_rows
        append warnings to all_warnings
        print per-file counts

    duplicate_count = 0

    IF keep-duplicates is not enabled:
        all_rows, duplicate_count = remove exact duplicates from all_rows

    write all_rows to combined CSV
    write all_rows to combined JSONL
    write all_warnings to warning JSONL
    print output, duplicate, and warning counts

    IF fail-on-warning is enabled AND warnings exist:
        RETURN 2
    RETURN 0
```

```text
FUNCTION collect_inputs(raw_inputs, excluded_paths):
    candidates = empty set

    FOR each input argument, or "." when there are none:
        IF argument is an existing file:
            add its resolved path
        ELSE IF argument is a directory:
            recursively add paths matching transactions*.*
        ELSE:
            expand argument as a recursive glob
            add matching files

    remove excluded output paths from candidates
    inputs = empty list

    FOR each candidate:
        IF basename matches transactions<positive integer>.csv/jsonl:
            create InputFile(path, numeric suffix, format)
            append it to inputs

    SORT inputs by:
        numeric suffix ascending
        CSV before JSONL
        resolved path

    RETURN inputs
```

```text
FUNCTION read_csv_file(path):
    rows = empty list
    warnings = empty list

    TRY to open CSV as UTF-8 with optional byte-order mark:
        IF opening fails:
            RETURN no rows and an open-file warning

    create dictionary reader using first line as header

    IF no header exists:
        RETURN no rows and a missing-header warning

    compare header with output schema:
        warn once about missing fields
        warn once about unknown fields

    FOR each remaining CSV line:
        IF values extend beyond the header:
            add warning

        discard values that have no header key

        IF every known value is empty:
            CONTINUE

        normalized = project known values onto complete output schema
        warn if required values are empty
        warn if page is neither null nor an integer
        append normalized record

    RETURN rows, warnings
```

```text
FUNCTION read_jsonl_file(path):
    rows = empty list
    warnings = empty list

    TRY to open JSONL as UTF-8 with optional byte-order mark:
        IF opening fails:
            RETURN no rows and an open-file warning

    FOR each physical line:
        IF line is blank:
            CONTINUE

        TRY to decode JSON:
            IF invalid:
                add warning
                CONTINUE

        IF decoded value is not an object:
            add warning
            CONTINUE

        warn about:
            missing and unknown schema fields
            empty required values
            invalid page value

        append normalized schema projection

    RETURN rows, warnings
```

```text
FUNCTION remove_duplicates(rows):
    unique_rows = empty list
    seen_keys = empty set
    duplicate_count = 0

    FOR each row in input order:
        key = tuple of all output field values

        IF key has already been seen:
            increment duplicate_count
            CONTINUE

        add key to seen_keys
        append row to unique_rows

    RETURN unique_rows, duplicate_count
```

## Important assumptions and limitations

- Input basenames must follow the numbered `transactionsN.csv` or
  `transactionsN.jsonl` convention. Matching content in any other filename is
  ignored without a warning.
- The numeric suffix controls batch order; transaction dates are not used for
  sorting.
- Input order within each file is preserved.
- Schema normalization validates field presence and the type of `page`, but it
  does not validate date formats, decimal syntax, currency codes, direction
  vocabulary, or consistency between amount and direction.
- Records with missing fields, unknown fields, empty required values, or an
  invalid page are normally retained after normalization.
- Invalid JSON lines and non-object JSON values are skipped.
- Exact deduplication compares all output fields. Records describing the same
  real transaction but differing in any field are both retained.
- Unknown fields, including an extractor's optional `full_card_number`, are
  omitted from combined output and produce validation warnings.
- Outputs replace existing destination files.
- Warning files and combined records contain financial metadata and should be
  protected like the original statements.
