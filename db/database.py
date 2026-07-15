"""
database.py
------------
SQLite, for the same reasons as the CLFS project this was built from: the
data is fully structured/relational, and the whole point is to be runnable
by one person with zero server setup.

Unique key: a CLFS row is uniquely identified by (hcpcs_code, modifier,
calendar_year) because CLFS pricing is a single national rate. PFS pricing
is NOT a single national rate -- the same procedure code + modifier is
priced differently in every locality and carrier jurisdiction. So the
unique key here is
(procedure_code, modifier, carrier_number, locality, calendar_year).

Scale: a single PFS National Payment Amount File is ~1,035,000 rows. The
CLFS project's original upsert_records() did one SELECT + one INSERT/UPDATE
per record in a Python loop -- fine for CLFS's much smaller HCPCS-only
grain, but at PFS's carrier/locality grain that's ~2,000,000+ round trips
per file, which would take a very long time. upsert_records() here instead:

  1. Loads all EXISTING rows for this calendar_year into memory once
     (one query), keyed by the same tuple used for comparison.
  2. Classifies every incoming record as NEW / UPDATED / UNCHANGED in
     plain Python (fast, no per-row SQL).
  3. Applies all inserts via one executemany() and all updates via another,
     each inside a single transaction.

This turns "2 million+ queries" into "1 SELECT + 2 executemany() batches",
which is the difference between minutes and hours on a 1M-row file.
"""

import hashlib
import json
import logging
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

from config.settings import DB_PATH

logger = logging.getLogger("pfs.db")

SCHEMA = """
CREATE TABLE IF NOT EXISTS pfs_pricing (
    id                   INTEGER PRIMARY KEY AUTOINCREMENT,
    PROCEDURE_CODE       TEXT NOT NULL,
    PCD_MODIFIER         TEXT NOT NULL DEFAULT '',
    MDCR_CARRIER_ID      TEXT NOT NULL DEFAULT '',
    MDCR_FEE_SCHD_ID     TEXT NOT NULL DEFAULT '',
    PROCEDURE_FEE_YEAR   INTEGER NOT NULL,
    FEE_SCHD_PRICE       REAL,
    POS_FEE_SCHD_PRICE   REAL,
    FEE_SCHD_TYPE_CODE   TEXT,
    source_file          TEXT NOT NULL,
    pricing_variant      TEXT NOT NULL DEFAULT 'nonQP',
    first_seen_at        TEXT NOT NULL,
    last_updated_at      TEXT NOT NULL,
    UNIQUE(PROCEDURE_CODE, PCD_MODIFIER, MDCR_CARRIER_ID, MDCR_FEE_SCHD_ID, PROCEDURE_FEE_YEAR)
);

CREATE TABLE IF NOT EXISTS processed_files (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    file_code       TEXT NOT NULL UNIQUE,
    calendar_year   INTEGER,
    record_count    INTEGER,
    content_hash    TEXT NOT NULL,
    processed_at    TEXT NOT NULL,
    status          TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS change_log (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    file_code       TEXT NOT NULL,
    procedure_code  TEXT NOT NULL,
    modifier        TEXT NOT NULL DEFAULT '',
    carrier_number  TEXT NOT NULL DEFAULT '',
    locality        TEXT NOT NULL DEFAULT '',
    change_type     TEXT NOT NULL,   -- 'NEW' or 'UPDATED'
    old_price       REAL,
    new_price       REAL,
    changed_at      TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_pricing_code_year ON pfs_pricing(PROCEDURE_CODE, PROCEDURE_FEE_YEAR);
CREATE INDEX IF NOT EXISTS idx_pricing_carrier_locality ON pfs_pricing(MDCR_CARRIER_ID, MDCR_FEE_SCHD_ID);
"""

# The fields compared to decide "did this row actually change" -- i.e.
# everything in the record except the identity/key fields.
_COMPARABLE_FIELDS = (
    "non_facility_price", "facility_price", "status_code",
)


@contextmanager
def get_connection():
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    # WAL + NORMAL sync trade a little durability-on-crash for a large write
    # throughput improvement, which matters at ~1M rows per file. This is a
    # deliberate choice for a batch-loaded reporting table, not for data you
    # can't afford to reload from the source zip if the machine crashes
    # mid-write.
    conn.execute("PRAGMA journal_mode = WAL")
    conn.execute("PRAGMA synchronous = NORMAL")
    try:
        yield conn
        conn.commit()
    finally:
        conn.close()


def init_db():
    with get_connection() as conn:
        conn.executescript(SCHEMA)
    logger.info("Database ready at %s", DB_PATH)


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _record_key(r: dict) -> tuple:
    return (r["procedure_code"], r["modifier"], r["carrier_number"], r["locality"])


def compute_content_hash(records: list[dict]) -> str:
    canonical = json.dumps(sorted(records, key=lambda r: _record_key(r)), sort_keys=True)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def is_duplicate_content(content_hash: str) -> bool:
    with get_connection() as conn:
        row = conn.execute(
            "SELECT 1 FROM processed_files WHERE content_hash = ? AND status = 'processed' LIMIT 1",
            (content_hash,),
        ).fetchone()
        return row is not None


def is_file_already_processed(file_code: str) -> bool:
    with get_connection() as conn:
        row = conn.execute(
            "SELECT 1 FROM processed_files WHERE file_code = ? AND status = 'processed' LIMIT 1",
            (file_code,),
        ).fetchone()
        return row is not None


def upsert_records(file_code: str, calendar_year: int, records: list[dict], pricing_variant: str = "nonQP") -> dict:
    """
    Bulk inserts new (procedure_code, modifier, carrier_number, locality,
    calendar_year) rows and bulk updates existing ones for that calendar
    year. Returns a summary dict used for the email notification and the
    console/report output. See module docstring for why this is done as
    two executemany() batches instead of a per-record loop.
    """
    now = _now()

    with get_connection() as conn:
        existing_rows = conn.execute(
            """SELECT PROCEDURE_CODE AS procedure_code, PCD_MODIFIER AS modifier,
                      MDCR_CARRIER_ID AS carrier_number, MDCR_FEE_SCHD_ID AS locality,
                      FEE_SCHD_PRICE AS non_facility_price, POS_FEE_SCHD_PRICE AS facility_price,
                      FEE_SCHD_TYPE_CODE AS status_code
               FROM pfs_pricing WHERE PROCEDURE_FEE_YEAR = ?""",
            (calendar_year,),
        ).fetchall()
        existing_by_key = {
            (r["procedure_code"], r["modifier"], r["carrier_number"], r["locality"]): r
            for r in existing_rows
        }

        to_insert = []
        to_update = []
        change_log_rows = []
        unchanged_count = 0

        for rec in records:
            key = _record_key(rec)
            existing = existing_by_key.get(key)

            if existing is None:
                to_insert.append(
                    (
                        rec["procedure_code"], rec["modifier"], rec["carrier_number"], rec["locality"], calendar_year,
                        rec["non_facility_price"], rec["facility_price"], rec["status_code"],
                        file_code, pricing_variant, now, now,
                    )
                )
                change_log_rows.append(
                    (file_code, *key, "NEW", None, rec["non_facility_price"], now)
                )
                continue

            changed = any(existing[f] != rec[f] for f in _COMPARABLE_FIELDS)
            if changed:
                to_update.append(
                    (
                        rec["non_facility_price"], rec["facility_price"], rec["status_code"],
                        file_code, pricing_variant, now,
                        *key, calendar_year,
                    )
                )
                change_log_rows.append(
                    (file_code, *key, "UPDATED", existing["non_facility_price"], rec["non_facility_price"], now)
                )
            else:
                unchanged_count += 1

        if to_insert:
            conn.executemany(
                """INSERT INTO pfs_pricing
                   (PROCEDURE_CODE, PCD_MODIFIER, MDCR_CARRIER_ID, MDCR_FEE_SCHD_ID, PROCEDURE_FEE_YEAR,
                    FEE_SCHD_PRICE, POS_FEE_SCHD_PRICE, FEE_SCHD_TYPE_CODE,
                    source_file, pricing_variant, first_seen_at, last_updated_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                to_insert,
            )
        if to_update:
            conn.executemany(
                """UPDATE pfs_pricing
                   SET FEE_SCHD_PRICE = ?, POS_FEE_SCHD_PRICE = ?, FEE_SCHD_TYPE_CODE = ?,
                       source_file = ?, pricing_variant = ?, last_updated_at = ?
                   WHERE PROCEDURE_CODE = ? AND PCD_MODIFIER = ? AND MDCR_CARRIER_ID = ?
                         AND MDCR_FEE_SCHD_ID = ? AND PROCEDURE_FEE_YEAR = ?""",
                to_update,
            )
        if change_log_rows:
            conn.executemany(
                """INSERT INTO change_log
                   (file_code, procedure_code, modifier, carrier_number, locality,
                    change_type, old_price, new_price, changed_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                change_log_rows,
            )

    return {
        "new": len(to_insert),
        "updated": len(to_update),
        "unchanged": unchanged_count,
        "total": len(records),
    }


def record_processed_file(file_code, calendar_year, record_count, content_hash, status="processed"):
    with get_connection() as conn:
        conn.execute(
            """INSERT INTO processed_files (file_code, calendar_year, record_count, content_hash, processed_at, status)
               VALUES (?, ?, ?, ?, ?, ?)
               ON CONFLICT(file_code) DO UPDATE SET
                   record_count = excluded.record_count,
                   content_hash = excluded.content_hash,
                   processed_at = excluded.processed_at,
                   status = excluded.status""",
            (file_code, calendar_year, record_count, content_hash, _now(), status),
        )


def get_summary() -> dict:
    with get_connection() as conn:
        total_codes = conn.execute("SELECT COUNT(*) FROM pfs_pricing").fetchone()[0]
        by_year = conn.execute(
            "SELECT PROCEDURE_FEE_YEAR AS calendar_year, COUNT(*) AS n "
            "FROM pfs_pricing GROUP BY PROCEDURE_FEE_YEAR ORDER BY PROCEDURE_FEE_YEAR"
        ).fetchall()
        files = conn.execute(
            "SELECT file_code, record_count, processed_at, status FROM processed_files ORDER BY processed_at"
        ).fetchall()
        return {
            "total_codes": total_codes,
            "by_year": [dict(r) for r in by_year],
            "processed_files": [dict(r) for r in files],
        }
