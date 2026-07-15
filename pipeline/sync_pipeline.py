"""
sync_pipeline.py
------------------
The orchestration layer. Two entry points:

  process_file(file_code)        -> download+parse+store ONE named file.
                                     Used for manual/testing runs, e.g.
                                     "process PFREV26A".

  run_check_for_new_files()      -> fetch the live PFS National Payment
                                     Amount File list from CMS, compare it
                                     to what's already in processed_files,
                                     and process anything new. This is what
                                     the scheduler calls every N days.

process_file() only ever loads the pricing VARIANT configured in
config.settings.PRICING_VARIANT (default "nonQP") — the QP inner zip in
each download is located but never parsed/stored, per the client
requirement to only track non-QP fees.
"""

import logging
import re

from config.settings import PRICING_VARIANT
from db import database
from notifier import email_notifier
from scraper import pfs_scraper
from parser import pfs_parser

logger = logging.getLogger("pfs.pipeline")


def process_file(file_code: str, detail_url: str | None = None, calendar_year: int | None = None) -> dict:
    """
    Runs the full pipeline for one specific file code, e.g. "PFREV26A".
    If detail_url/calendar_year aren't supplied, they're looked up from the
    live PFS National Payment Amount File listing first.
    """
    file_code = file_code.upper()

    if detail_url is None:
        all_files = pfs_scraper.list_available_files()
        match = next((f for f in all_files if f["file_code"] == file_code), None)
        if match is None:
            raise ValueError(f"{file_code} was not found on the CMS PFS National Payment Amount File page right now.")
        detail_url, calendar_year = match["detail_url"], match["calendar_year"]

    if database.is_file_already_processed(file_code):
        logger.info("%s was already processed previously — re-downloading to check for silent corrections.", file_code)

    try:
        outer_zip_path = pfs_scraper.download_file(file_code, detail_url)
        variant_zip_path = pfs_scraper.unzip_and_locate_variant_zip(outer_zip_path, variant=PRICING_VARIANT)
        data_file, layout_pdf, _all_extracted = pfs_scraper.unzip_variant_and_locate_data_file(variant_zip_path)
        if layout_pdf:
            logger.info("Record-layout PDF for %s: %s", file_code, layout_pdf.name)

        records = pfs_parser.parse_pfs_file(data_file, calendar_year_fallback=calendar_year or _infer_year_from_code(file_code))

        # Every row carries its own calendar year (confirmed from the real
        # record layout — COBOL position 2-5), which is a more reliable
        # source of truth than the listing page or the file-code-guessing
        # fallback, so prefer it once we actually have parsed records.
        if records:
            calendar_year = records[0]["calendar_year"] or calendar_year

        content_hash = database.compute_content_hash(records)
        if database.is_duplicate_content(content_hash):
            database.record_processed_file(
                file_code, calendar_year, len(records), content_hash, status="duplicate_skipped"
            )
            email_notifier.notify_no_update_needed(file_code)
            return {"file_code": file_code, "status": "duplicate", "summary": None}

        year_for_db = calendar_year or _infer_year_from_code(file_code)
        summary = database.upsert_records(file_code, year_for_db, records, pricing_variant=PRICING_VARIANT)
        database.record_processed_file(file_code, calendar_year, len(records), content_hash, status="processed")
        email_notifier.notify_new_data(file_code, summary)
        logger.info("%s processed: %s", file_code, summary)
        return {"file_code": file_code, "status": "processed", "summary": summary}

    except Exception as exc:  # noqa: BLE001 - we want to email *any* failure, then re-raise
        logger.exception("Failed processing %s", file_code)
        email_notifier.notify_error(file_code, exc)
        raise


_YEAR_IN_CODE_RE = re.compile(r"(\d{2})")


def _infer_year_from_code(file_code: str) -> int:
    """'PFREV26A' -> 2026. Fallback for when the listing page didn't give us a year."""
    m = _YEAR_IN_CODE_RE.search(file_code)
    if m:
        return 2000 + int(m.group(1))
    raise ValueError(f"Could not infer calendar year from file code {file_code!r}")


def run_check_for_new_files() -> list[str]:
    """
    Compares the live CMS file listing against processed_files and processes
    anything not yet seen. Returns the list of file_codes that were newly
    processed (successfully or not) in this run.
    """
    logger.info("Checking CMS.gov for new PFS National Payment Amount files...")
    live_files = pfs_scraper.list_available_files()
    newly_found = [f for f in live_files if not database.is_file_already_processed(f["file_code"])]

    processed_now = []
    for f in newly_found:
        try:
            process_file(f["file_code"], detail_url=f["detail_url"], calendar_year=f["calendar_year"])
            processed_now.append(f["file_code"])
        except Exception:
            # process_file() already emailed the error; keep checking the rest.
            continue

    email_notifier.notify_check_complete(processed_now)
    return processed_now
