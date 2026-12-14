import csv
import io
import logging
from typing import Dict, Iterator, Tuple

logger = logging.getLogger("vendors.csv_parser")


REQUIRED_COLUMNS = {
    "name",
    "contact_email",
    "industry",
    "country",
}

MAX_ROWS = 5000

class CsvParsingError(Exception):
    pass


def parse_csv(file) -> Iterator[Tuple[int, Dict[str, str]]]:

    logger.info("Starting CSV parsing")

    try:
        content = file.read().decode("utf-8-sig")
    except UnicodeDecodeError:
        logger.error("CSV decoding failed: not UTF-8 encoded")
        raise CsvParsingError("CSV file must be UTF-8 encoded")
    except Exception:
        logger.exception("CSV file could not be read")
        raise CsvParsingError("CSV file could not be read")

    if not content.strip():
        logger.error("CSV file is empty")
        raise CsvParsingError("CSV file is empty")

    if "\x00" in content:
        raise CsvParsingError("CSV file contains invalid (NUL) characters")

    try:
        reader = csv.DictReader(io.StringIO(content, newline=""))
        fieldnames = reader.fieldnames
        records = []
        for record in reader:
            records.append(record)
            if len(records) > MAX_ROWS:
                logger.error(
                    "CSV exceeds maximum row limit",
                    extra={"max_rows": MAX_ROWS},
                )
                raise CsvParsingError(f"CSV file exceeds maximum of {MAX_ROWS} rows")
    except csv.Error as exc:
        logger.warning("CSV could not be parsed: %s", exc)
        raise CsvParsingError(f"CSV file could not be parsed: {exc}")

    if not fieldnames:
        logger.error("CSV has no headers")
        raise CsvParsingError("CSV file must contain headers")

    headers = {h.strip().lower() for h in fieldnames}

    logger.debug(
        "CSV headers detected",
        extra={"headers": sorted(headers)},
    )

    missing_columns = REQUIRED_COLUMNS - headers
    if missing_columns:
        logger.error(
            "CSV missing required columns",
            extra={"missing_columns": sorted(missing_columns)},
        )
        raise CsvParsingError(
            f"Missing required columns: {', '.join(sorted(missing_columns))}"
        )

    logger.info("CSV header validation successful")

    data_rows = 0

    for index, row in enumerate(records, start=2):
        normalized_row = {}

        for key, value in row.items():
            if key is None:
                continue

            normalized_key = key.strip().lower()
            normalized_value = value.strip() if value else ""

            normalized_row[normalized_key] = normalized_value

        if not any(normalized_row.values()):
            logger.debug(
                "Skipping empty CSV row",
                extra={"row_number": index},
            )
            continue

        data_rows += 1
        yield index, normalized_row

    if not data_rows:
        raise CsvParsingError("CSV file contains no data rows")

    logger.info("CSV parsing completed successfully")
