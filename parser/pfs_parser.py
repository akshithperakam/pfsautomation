"""
pfs_parser.py
--------------
Turns a downloaded PFS National Payment Amount File data file into a list
of normalized dicts.

CONFIRMED against the real record-layout PDF (PF26PAR.pdf) and a real
PFALL26AR.txt file (1,035,395 rows): this file has NO header row. It is a
plain comma-separated file with every field individually double-quoted,
and the 16 fields always appear in a fixed order (COBOL positions 1-130
in the PDF's "DATA RECORD" section):

    "2026","01112","05","0446T","  ","0008941.10","0000054.39"," ","0",
    "A","2","0000000.00","0000000.00","9","0000000.00","0000000.00"

     0=year 1=carrier 2=locality 3=hcpcs 4=modifier 5=non-facility price
     6=facility price 7=filler(unnamed) 8=pctc indicator 9=status code
     10=multiple surgery indicator 11=therapy reduction (non-facility)
     12=therapy reduction (facility) 13=opps indicator
     14=opps non-facility price 15=opps facility price

There is no header-scanning/sniffing needed (unlike the CLFS parser this
project started from, and unlike the first draft of this file before the
real PDF/sample was available) -- position IS the mapping, always. The
exact position list lives in config/column_map.json for documentation,
but the ordering is treated as a fixed constant here since CMS has
guaranteed it as part of the file's COBOL record layout, not a spelling
that changes year to year the way delimited headers can.
"""

import csv
import json
import logging
from pathlib import Path

from config.settings import COLUMN_MAP_PATH

logger = logging.getLogger("pfs.parser")

with open(COLUMN_MAP_PATH, encoding="utf-8") as f:
    _LAYOUT = json.load(f)

FIELD_ORDER = _LAYOUT["field_order"]
_EXPECTED_FIELD_COUNT = len(FIELD_ORDER)

_MONEY_FIELDS = {
    "non_facility_price", "facility_price",
    "therapy_reduction_non_facility", "therapy_reduction_facility",
    "opps_non_facility_price", "opps_facility_price",
}


class PFSParseError(Exception):
    pass


def _parse_price(raw: str):
    raw = (raw or "").strip()
    if not raw:
        return None
    try:
        value = float(raw)
    except ValueError:
        logger.warning("Unrecognized price value: %r — storing as None", raw)
        return None
    # CMS uses 0000000.00 as "not applicable"/zero rather than leaving the
    # field blank. Keep it as 0.0 rather than silently dropping to None,
    # since 0.0 is itself meaningful for status codes like B/E/X/N where no
    # separate payment is made.
    return round(value, 2)


def _parse_year(raw: str):
    raw = (raw or "").strip()
    try:
        return int(raw)
    except ValueError:
        logger.warning("Unrecognized year value: %r", raw)
        return None


def parse_pfs_file(filepath: Path, calendar_year_fallback: int | None = None) -> list[dict]:
    """
    Parses a PFALL/PFREV *_nonQP.txt (or *_QP.txt) data file into a list of
    normalized dicts, one per (procedure_code, modifier, carrier_number,
    locality, calendar_year) row.
    """
    filepath = Path(filepath)

    records = []
    skipped_bad_rows = 0
    with open(filepath, encoding="utf-8", errors="replace", newline="") as fh:
        reader = csv.reader(fh)
        for row in reader:
            if not row or not any(cell.strip() for cell in row):
                continue

            # A "TRL" trailer record (see PDF: "Trailer Indicator ... Value
            # TRL.") can appear as the last line of some CMS files. It won't
            # have our expected field count / won't have a numeric year in
            # position 0, so filter it out explicitly rather than letting a
            # garbled row silently corrupt the last record.
            if row[0].strip().upper() == "TRL" or (len(row) > 1 and row[1].strip().upper().startswith("TRL")):
                continue

            if len(row) != _EXPECTED_FIELD_COUNT:
                skipped_bad_rows += 1
                continue

            values = dict(zip(FIELD_ORDER, (c.strip() for c in row)))

            code = values["procedure_code"].upper()
            if not code:
                skipped_bad_rows += 1
                continue

            year = _parse_year(values["calendar_year"]) or calendar_year_fallback

            rec = {
                "procedure_code": code,
                "modifier": values["modifier"].upper(),
                "carrier_number": values["carrier_number"],
                "locality": values["locality"],
                "calendar_year": year,
                "status_code": values["status_code"].upper(),
                "pctc_indicator": values["pctc_indicator"],
                "multiple_surgery_indicator": values["multiple_surgery_indicator"],
                "opps_indicator": values["opps_indicator"],
            }
            for field in _MONEY_FIELDS:
                rec[field] = _parse_price(values[field])
            records.append(rec)

    if skipped_bad_rows:
        logger.warning(
            "%s: skipped %d row(s) that didn't match the expected %d-field layout "
            "(or looked like a trailer record).",
            filepath.name, skipped_bad_rows, _EXPECTED_FIELD_COUNT,
        )

    if not records:
        raise PFSParseError(f"Parsed {filepath.name} but found zero valid data rows.")

    logger.info("Parsed %d records from %s", len(records), filepath.name)
    return records
