# `extract.py`

## Usage

Extract card transactions from similarly structured HSBC-style PDFs.

The parser uses word coordinates instead of plain-text spacing. It expects four
visual columns: received date, transaction date, details, and amount.

Install:
```bash
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements.txt
```

Example:
```python
python extract.py ./statements \
    --csv transactions.csv \
    --jsonl transactions.jsonl \
    --currency GBP
```

## Purpose

`extract.py` batch-extracts card transactions from HSBC-style PDF statements. It
does not rely on spaces in the PDF's extracted text. Instead, it uses the
coordinates of individual words to reconstruct visual lines and divide each
line into four columns:

1. received date;
2. transaction date;
3. transaction details;
4. amount.

The script writes transactions to CSV, can optionally write them to JSON Lines,
and always writes suspicious or unparseable lines to a warning file.

## Data model

The script uses three data classes:

- `Line` contains words that appear on the same visual line. Its `text`
  property orders the words from left to right.
- `Transaction` contains the normalized transaction fields, source metadata,
  card context, and optional foreign-exchange information.
- `ParseWarning` records the source PDF, page, original line, and reason that a
  line could not be confidently parsed.

The full card number is excluded from normal output. By default, only
`card_last4` is retained. The full number is populated only when
`--include-full-card` is used.

## Overall processing flow

### 1. Parse command-line options

`build_parser()` accepts one or more PDF files, directories, or glob patterns.
It also configures:

- the CSV destination;
- optional transaction JSONL output;
- the warnings JSONL destination;
- the statement currency;
- whether to include full card numbers;
- whether warnings should cause a non-zero exit status.

### 2. Discover input PDFs

`collect_pdfs()` handles each supplied input as follows:

- a PDF file is added directly;
- a directory is searched recursively for `*.pdf`;
- anything else is treated as a glob pattern.

Resolved paths are stored in a set to remove duplicates, then sorted to make
batch processing deterministic.

### 3. Process each PDF independently

`main()` calls `extract_pdf()` for every discovered file. An exception from one
PDF is converted into a warning so that the remaining files can still be
processed.

### 4. Reconstruct each PDF page

For every page, `extract_pdf()` performs two extractions:

- plain page text is used to find the statement date;
- positioned words are used to reconstruct lines and transaction columns.

`group_words_into_lines()` sorts words by vertical position and then horizontal
position. A word joins the current line when its `top` coordinate is within
`2.2` points of that line. The line's vertical position is updated using a
running mean, which helps words with different font sizes remain grouped.

### 5. Find transaction sections and card context

A transaction section begins at a line containing
`YOUR TRANSACTION DETAILS`.

For each section, `find_card_context()` searches up to eight preceding lines for
a 16-digit card number formatted as four groups of four digits. Text before the
number is treated as the cardholder name. If there is no such text, the previous
line may be used, provided it is not a known statement heading.

Cardholder and card number context are carried forward across sections and
pages. This allows later sections to inherit the most recently identified card
when the PDF does not repeat it locally.

The section ends at the next transaction-section title or at the end of the
page. A card-number line, a "no transactions" line, or an interest-summary line
can terminate it earlier.

### 6. Split lines into visual columns

`split_columns()` assigns each word according to its left coordinate (`x0`) as
a fraction of page width:

| Page range | Field |
| --- | --- |
| Before 18.5% | Received date |
| 18.5% to 31.5% | Transaction date |
| 31.5% to 83.5% | Details |
| From 83.5% onward | Amount |

Using page-width fractions makes the parser tolerant of PDFs that use the same
layout at different scales.

### 7. Recognize a transaction row

A line becomes a new transaction only when all three of these parse
successfully:

1. received date;
2. transaction date;
3. amount.

`parse_pdf_date()` accepts dates such as `4 Jan 24` or `4 Jan 2024`.
Two-digit years are placed near the statement year when a statement date is
known. Without a statement date, the function uses the conventional pivot:
`00`-`68` become 2000-2068 and `69`-`99` become 1969-1999. Invalid calendar
dates are rejected.

`parse_amount()` accepts:

- comma-separated or ungrouped values with exactly two decimal places;
- an optional leading minus sign;
- an optional `CR` or `DR` suffix.

A leading minus sign or `CR` marks a credit. Credits receive a negative
`signed_amount`; all other values, including `DR`, receive a positive
`signed_amount`. The unsigned `amount` is always stored as a positive,
two-decimal value.

When a row is recognized, the transaction receives the current statement/card
context and becomes the current transaction to which following continuation
lines may belong.

### 8. Handle continuation lines

Lines that are not complete transaction rows are checked in this order:

1. A details value matching `<amount> <currency>@<rate>` populates
   `foreign_amount`, `foreign_currency`, and `exchange_rate`.
2. `VISA EXCHANGE RATE` sets `exchange_rate_source` to `Visa`.
3. Text occupying the details column, with no amount, is appended to the
   current transaction's details.
4. A line that occupies a date or amount column but still did not parse is
   recorded as a warning.

The first three cases require a previously parsed current transaction.

### 9. Write results and select an exit status

The CSV writer creates parent directories, writes a header, and emits all
transactions. It uses UTF-8 with a byte-order mark (`utf-8-sig`) for spreadsheet
compatibility.

The optional transaction file and the warning file use JSON Lines: one JSON
object per line.

The process exits with:

- `0` after a normal batch run;
- `1` if no PDFs were found;
- `2` if `--fail-on-warning` was supplied and at least one warning exists.

## Detailed pseudocode

```text
FUNCTION main:
    args = parse command-line arguments
    pdfs = collect all unique PDFs from files, directories, and globs

    IF pdfs is empty:
        print error
        RETURN 1

    all_transactions = empty list
    all_warnings = empty list

    FOR each pdf in sorted pdfs:
        TRY:
            transactions, warnings = extract_pdf(
                pdf,
                currency,
                include_full_card
            )
        CATCH any processing error:
            add file-level warning
            CONTINUE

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
FUNCTION extract_pdf(pdf_path, currency, include_full_card):
    transactions = empty list
    warnings = empty list

    current_cardholder = none
    current_card = none
    statement_date = none

    OPEN PDF:
        FOR each page, numbered from 1:
            page_text = extract plain text
            parsed_statement_date = find statement date in page_text

            IF parsed_statement_date exists:
                statement_date = parsed_statement_date

            words = extract positioned words
            lines = group words into visual lines
            section_starts = indexes of transaction-section titles

            FOR each transaction section:
                cardholder, card = search up to eight lines above title

                IF cardholder was found:
                    current_cardholder = cardholder
                IF card was found:
                    current_card = card

                section_end = next section title, otherwise end of page
                current_transaction = none

                FOR each line between section title and section_end:
                    raw_line = normalize whitespace

                    IF line is empty:
                        CONTINUE

                    IF line contains a card number or is the "Card number" label:
                        BREAK

                    IF line is a heading or terminator:
                        IF line says no transactions or begins interest summary:
                            BREAK
                        CONTINUE

                    received, transacted, details, amount_text =
                        split line by horizontal position

                    received_date = parse received
                    transaction_date = parse transacted
                    parsed_amount = parse amount_text

                    IF both dates and amount are valid:
                        create Transaction using:
                            source file and page
                            statement date
                            current cardholder and card last four digits
                            normalized dates
                            details
                            unsigned and signed amounts
                            credit/debit direction
                            currency
                            raw amount
                            full card only when explicitly requested

                        append transaction
                        current_transaction = transaction
                        CONTINUE

                    continuation = details if present, otherwise raw_line

                    IF current_transaction exists
                       AND continuation is foreign amount/currency/rate:
                        set foreign-exchange fields
                        CONTINUE

                    IF current_transaction exists
                       AND continuation is "VISA EXCHANGE RATE":
                        set exchange-rate source to Visa
                        CONTINUE

                    IF current_transaction exists
                       AND details exists
                       AND amount column is empty:
                        append details to current transaction description
                        CONTINUE

                    IF any date or amount column was occupied:
                        add parse warning for this line

    RETURN transactions, warnings
```

## Important assumptions and limitations

- The statement must preserve the expected four-column visual layout.
- Transaction section titles and other headings must resemble the hard-coded
  HSBC wording.
- Transaction dates use English three-letter month names.
- A normal transaction must contain both dates and its amount on one visual
  line.
- Foreign-exchange metadata is recognized only in the exact form
  `123.45 USD@1.2345`.
- Statement-date detection first looks for `Statement Date ...`; its fallback
  uses the first plausible full date in the extracted page text.
- Warning generation is deliberately conservative: it identifies suspicious
  lines for audit but does not stop the batch unless `--fail-on-warning` is set.
