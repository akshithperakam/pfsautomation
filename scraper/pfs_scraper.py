"""
pfs_scraper.py
---------------
Everything that talks to www.cms.gov directly for the Physician Fee
Schedule (PFS) National Payment Amount File. Nothing in this file uses a
third-party proxy or VPN service — CMS.gov is a public federal website and
is fetched directly over HTTPS.

Unlike the CLFS scraper this file replaces, the PFS download flow has
NO AMA license click-through gate — CMS confirmed (see the file's detail
page, e.g. cms.gov/.../national-payment-amount-file/pfrev26a) that the
"Downloads" section links straight to the .zip. So all of the
_accept_ama_license()/_find_accept_form() machinery from the CLFS scraper
is gone here; download_file() just follows the zip link directly.

What's structurally new (and specific to PFS) is that the zip is nested
two levels deep:

    pfrev26a.zip
      "PFREV26A "/                <- note: CMS names this folder with a
        PFREV26AR_QP.zip             trailing space, see _safe_extract_all()
        PFREV26AR_nonQP.zip

Each of those inner zips contains a PDF (record layout / how-to-read-this-
file documentation) and a single fixed-width/delimited .txt data file.

Four jobs:
1. list_available_files()          -> what PFS files exist right now
2. download_file(file_code)        -> get the outer zip onto disk
3. unzip_and_locate_variant_zip()  -> open the outer zip, find the nested
                                        QP or non-QP inner zip
4. unzip_variant_and_locate_data_file() -> open that inner zip and figure
                                        out which extracted file is the
                                        real data file vs. the layout PDF
"""

import re
import shutil
import zipfile
import logging
from pathlib import Path
from urllib.parse import urljoin

import requests
from bs4 import BeautifulSoup

from config.settings import (
    PFS_FILES_LIST_URL,
    CMS_BASE_URL,
    DOWNLOAD_DIR,
    HTTP_HEADERS,
    PRICING_VARIANT,
    REQUEST_TIMEOUT,
)

logger = logging.getLogger("pfs.scraper")


class PFSScraperError(Exception):
    """Raised whenever CMS.gov doesn't respond the way we expect."""


def _session() -> requests.Session:
    s = requests.Session()
    s.headers.update(HTTP_HEADERS)
    return s


# ---------------------------------------------------------------------------
# Windows-safe zip extraction
# ---------------------------------------------------------------------------
def _safe_extract_all(zf: zipfile.ZipFile, target_dir: Path) -> list[Path]:
    """
    A drop-in replacement for zf.extractall() that survives a real-world CMS
    quirk: the outer PFS zip contains a folder literally named "PFREV26A "
    (with a trailing space baked into the zip entry name).

    On Windows, the plain Win32 file APIs silently strip trailing spaces and
    dots from path components. So zf.extractall() creates a directory on
    disk that does NOT match the Path object Python thinks it just created
    (the trailing space is gone on disk, but still present in the string we
    built from the zip's namelist()). Every subsequent operation built from
    that path — like locating the inner zip or making a further
    subdirectory — then fails with a confusing FileNotFoundError, even
    though the file is sitting right there under a very slightly different
    name.

    Fix: extract each entry manually into a path we've sanitized ourselves
    (stripping trailing spaces/dots from every path component before
    creating it), so the path we compute always matches the path that ends
    up on disk — on Windows, macOS, or Linux.
    """
    extracted = []
    for info in zf.infolist():
        if info.is_dir():
            continue
        parts = [p.rstrip(" .") for p in Path(info.filename).parts]
        parts = [p for p in parts if p]  # drop any part that became empty after stripping
        if not parts:
            continue
        dest = target_dir.joinpath(*parts)
        dest.parent.mkdir(parents=True, exist_ok=True)
        with zf.open(info) as src, open(dest, "wb") as dst:
            shutil.copyfileobj(src, dst)
        extracted.append(dest)
    return extracted


# ---------------------------------------------------------------------------
# 1. Discover which files exist
# ---------------------------------------------------------------------------
def list_available_files() -> list[dict]:
    """
    Fetches the PFS National Payment Amount File page and returns one dict
    per row, e.g.:

        {
            "file_code": "PFREV26A",
            "calendar_year": 2026,
            "detail_url": "https://www.cms.gov/.../national-payment-amount-file/pfrev26a",
        }

    Unlike the CLFS Files page, this table only has two columns (File Name,
    Year) — there's no description cell to scrape here. The table is the
    authoritative "what's new" source that run_check_for_new_files() diffs
    against the DB.
    """
    resp = _session().get(PFS_FILES_LIST_URL, timeout=REQUEST_TIMEOUT)
    resp.raise_for_status()
    soup = BeautifulSoup(resp.text, "html.parser")

    files = []
    link_pattern = re.compile(r"/national-payment-amount-file/[a-z0-9]+$", re.I)
    for row in soup.find_all("tr"):
        link = row.find("a", href=link_pattern)
        if not link:
            # Legacy rows (2023 and earlier) sometimes point at a totally
            # different URL shape. Fall back to "any link whose visible
            # text looks like a PFS file code" so older rows aren't
            # silently dropped.
            candidate = row.find("a", string=re.compile(r"^[A-Za-z0-9_.]{5,}$"))
            link = candidate
        if not link:
            continue

        file_code = link.get_text(strip=True).upper().replace(".ZIP", "")
        cells = row.find_all("td")
        year_text = cells[-1].get_text(" ", strip=True) if cells else ""
        year_match = re.search(r"\b(20\d{2})\b", year_text) or re.search(r"\b(20\d{2})\b", file_code)

        files.append(
            {
                "file_code": file_code,
                "calendar_year": int(year_match.group(1)) if year_match else None,
                "detail_url": urljoin(CMS_BASE_URL, link["href"]),
            }
        )

    if not files:
        raise PFSScraperError(
            "No file rows were found on the PFS National Payment Amount File page. "
            "CMS may have changed the page layout — open the page in a browser and "
            "check whether the table structure still matches what this scraper expects."
        )
    return files


# ---------------------------------------------------------------------------
# 2. Download one file — NO license gate for PFS
# ---------------------------------------------------------------------------
def _find_zip_link(detail_page_html: str) -> str:
    """
    The PFS detail page (confirmed live, July 2026) has a "## Downloads"
    section with a direct link straight to the zip, e.g.:

        <a href="https://www.cms.gov/files/zip/pfrev26a-updated-12-29-2025.zip">
            PFREV26A - Updated 12/29/2025
        </a>

    There is no AMA/CPT license click-through in front of PFS files (unlike
    CLFS) — CMS confirmed this directly on the file's own page, so we just
    grab the first .zip link on the page.
    """
    soup = BeautifulSoup(detail_page_html, "html.parser")
    link = soup.find("a", href=re.compile(r"\.zip($|\?)", re.I))
    if not link:
        raise PFSScraperError("Could not find a .zip download link on the file's detail page.")
    return urljoin(CMS_BASE_URL, link["href"])


def download_file(file_code: str, detail_url: str) -> Path:
    """
    Downloads the outer zip for one PFS file (e.g. "PFREV26A") into
    DOWNLOAD_DIR/<file_code>/<file_code>.zip and returns that path.
    """
    session = _session()
    detail_resp = session.get(detail_url, timeout=REQUEST_TIMEOUT)
    detail_resp.raise_for_status()

    zip_link = _find_zip_link(detail_resp.text)
    logger.info("Resolved download link for %s: %s", file_code, zip_link)

    resp = session.get(zip_link, timeout=REQUEST_TIMEOUT)
    resp.raise_for_status()

    if "zip" not in resp.headers.get("Content-Type", "") and resp.content[:2] != b"PK":
        raise PFSScraperError(
            f"Response for {file_code} doesn't look like a zip file "
            f"(Content-Type={resp.headers.get('Content-Type')!r}). "
            "CMS may have changed how this file is served — inspect the page manually."
        )

    out_dir = DOWNLOAD_DIR / file_code
    out_dir.mkdir(parents=True, exist_ok=True)
    zip_path = out_dir / f"{file_code}.zip"
    zip_path.write_bytes(resp.content)
    logger.info("Saved %s (%d bytes)", zip_path, len(resp.content))
    return zip_path


# ---------------------------------------------------------------------------
# 3. Open the OUTER zip and find the QP / non-QP inner zip
# ---------------------------------------------------------------------------
def unzip_and_locate_variant_zip(zip_path: Path, variant: str = PRICING_VARIANT) -> Path:
    """
    Extracts the outer zip (e.g. pfrev26a.zip) and returns the path to the
    nested inner zip matching the requested variant ("QP" or "nonQP").

    Outer zip layout (confirmed from a real download, July 2026):

        "PFREV26A "/                (trailing space — see _safe_extract_all)
            PFREV26AR_QP.zip
            PFREV26AR_nonQP.zip

    We match on "nonqp"/"qp" case-insensitively in the inner zip's filename
    rather than assuming an exact name, since the "R" suffix and exact
    prefix vary by file code (PFREV26AR_nonQP.zip vs a differently-numbered
    revision in another quarter).
    """
    extract_dir = zip_path.parent / "extracted"
    extract_dir.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(zip_path) as zf:
        extracted = _safe_extract_all(zf, extract_dir)

    inner_zips = [p for p in extracted if p.suffix.lower() == ".zip"]
    if not inner_zips:
        raise PFSScraperError(
            f"Expected a nested QP/nonQP zip inside {zip_path.name} but found none. "
            f"Contents: {[p.name for p in extracted]}"
        )

    if variant.lower() == "nonqp":
        # Check "nonqp" BEFORE "qp" — a naive `"qp" in name.lower()` check would
        # also match "nonqp" and always return the wrong file.
        match = next((p for p in inner_zips if "nonqp" in p.name.lower()), None)
    else:
        match = next(
            (p for p in inner_zips if "qp" in p.name.lower() and "nonqp" not in p.name.lower()),
            None,
        )

    if not match:
        raise PFSScraperError(
            f"Could not find a '{variant}' inner zip inside {zip_path.name}. "
            f"Inner zips found: {[p.name for p in inner_zips]}"
        )
    return match


# ---------------------------------------------------------------------------
# 4. Open the INNER (variant) zip and find the data file vs. the layout PDF
# ---------------------------------------------------------------------------
DATA_EXTENSIONS = (".txt", ".csv")


def unzip_variant_and_locate_data_file(inner_zip_path: Path) -> tuple[Path, Path | None, list[Path]]:
    """
    Extracts the QP/non-QP inner zip and returns
    (data_file_path, layout_pdf_path_or_None, all_extracted_paths).

    Each inner zip has been confirmed to contain exactly one .pdf (the
    record-layout / how-to-read-this-file documentation, e.g. PF26PAR.pdf)
    and one .txt data file (e.g. PFALL26AR.txt), so the split is simple:
    the .pdf is the layout doc, the largest remaining .txt/.csv is the data.
    """
    extract_dir = inner_zip_path.parent / f"extracted_{inner_zip_path.stem.rstrip(' .')}"
    extract_dir.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(inner_zip_path) as zf:
        extracted = _safe_extract_all(zf, extract_dir)

    pdf_candidates = [p for p in extracted if p.suffix.lower() == ".pdf"]
    layout_pdf = max(pdf_candidates, key=lambda p: p.stat().st_size) if pdf_candidates else None

    data_candidates = [p for p in extracted if p.suffix.lower() in DATA_EXTENSIONS]
    if not data_candidates:
        raise PFSScraperError(
            f"No TXT/CSV data file found inside {inner_zip_path.name}. Contents: {[p.name for p in extracted]}"
        )
    data_file = max(data_candidates, key=lambda p: p.stat().st_size)
    return data_file, layout_pdf, extracted
