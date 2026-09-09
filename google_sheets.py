"""
google_sheets.py — write to Google Sheets without append_row().

Spreadsheet layout:
  Плюсы (income)  — columns A–E  (A=Дата, B=Название, C=Тип, D=Страницы, E=Цена)
  Минусы (expense)— columns J–K  (J=Название, K=Сумма, always negative)

Row 1 is the locked header.  All writes start at row 2.

Key rules:
  • Always write to the LAST sheet: spreadsheet.worksheets()[-1]
  • Never use append_row().
  • Row anchor for Плюсы  → len(col_values(B)) + 1   (Fix 4)
  • Row anchor for Минусы → len(col_values(J)) + 1   (Fix 4)
  • Column D (Страницы) accepts int OR "" (empty when price was explicit)
  • After each Плюсы write, center-align A, C, D, E
  • Минусы write also annuls the matching Плюсы row (sets E to "-")  (Fix 5)
"""

import asyncio
import logging

import gspread
from gspread_formatting import CellFormat, format_cell_ranges
from oauth2client.service_account import ServiceAccountCredentials

from config import CREDENTIALS_FILE, SPREADSHEET_ID

logger = logging.getLogger(__name__)

_SCOPE = [
    "https://spreadsheets.google.com/feeds",
    "https://www.googleapis.com/auth/drive",
]


# ──────────────────────────────────────────────
# Connection helper
# ──────────────────────────────────────────────

def _get_worksheet() -> gspread.Worksheet:
    """Authenticate and return the last (most-recently-created) worksheet."""
    creds = ServiceAccountCredentials.from_json_keyfile_name(CREDENTIALS_FILE, _SCOPE)
    client = gspread.authorize(creds)
    return client.open_by_key(SPREADSHEET_ID).worksheets()[-1]


# ──────────────────────────────────────────────
# Row-anchor helpers  (Fix 4)
# ──────────────────────────────────────────────

def _next_plus_row(ws: gspread.Worksheet) -> int:
    """
    Return the next empty row for the Плюсы section.
    Anchored on column B (index 2) — one row past the last non-empty cell.
    """
    return len(ws.col_values(2)) + 1


def _next_minus_row(ws: gspread.Worksheet) -> int:
    """
    Return the next empty row for the Минусы section.
    Anchored on column J (index 10) — one row past the last non-empty cell.
    """
    return len(ws.col_values(10)) + 1


# ──────────────────────────────────────────────
# Name-comparison helper  (Fix 5)
# ──────────────────────────────────────────────

def _normalize_name(s: str) -> str:
    """Collapse all whitespace (spaces, newlines, tabs) to single spaces."""
    return " ".join(s.split())


# ──────────────────────────────────────────────
# Formatting helper
# ──────────────────────────────────────────────

def _center_align_plus_row(ws: gspread.Worksheet, row: int) -> None:
    """Center-align A, C, D, E for a newly written Плюсы row."""
    center = CellFormat(horizontalAlignment="CENTER")
    format_cell_ranges(ws, [
        (f"A{row}", center),
        (f"C{row}", center),
        (f"D{row}", center),
        (f"E{row}", center),
    ])
    logger.debug("Center-aligned row %d  (A/C/D/E)", row)


# ──────────────────────────────────────────────
# Core write functions (sync — run in thread)
# ──────────────────────────────────────────────

def _write_plus_sync(
    date: str,
    name: str,
    work_type: str,
    pages: int | str,   # int from file; "" when price was explicit (col D stays empty)
    price: float,
) -> int:
    """Write one income row to A–E and return the row number."""
    ws = _get_worksheet()
    row = _next_plus_row(ws)                                # Fix 4
    ws.update(f"A{row}:E{row}", [[date, name, work_type, pages, price]],
              value_input_option="USER_ENTERED")
    logger.info("[Плюс] row=%d  date=%s  name=%r  type=%s  pages=%s  price=%g",
                row, date, name, work_type, pages, price)
    _center_align_plus_row(ws, row)
    return row


def _write_minus_sync(name: str, amount: float) -> int:
    """
    Write one expense row to J–K (amount stored as negative) and return the row.

    Annulment logic (Fix 5):
    After writing the Минусы row, search column B for a cell whose value matches
    *name*. If found, overwrite that row's column E (Цена) with "-" to mark the
    corresponding Плюсы order as cancelled.
    """
    ws = _get_worksheet()

    # ── Write Минусы row ────────────────────────────────────────────────────
    row = _next_minus_row(ws)                               # Fix 4
    ws.update(f"J{row}:K{row}", [[name, -abs(amount)]],
              value_input_option="USER_ENTERED")
    logger.info("[Минус] row=%d  name=%r  amount=-%g", row, name, abs(amount))

    # ── Annul matching Плюсы row ────────────────────────────────────────────
    col_b = ws.col_values(2)          # column B; index 0 = row 1 (header)
    norm_name = _normalize_name(name)
    for i, cell in enumerate(col_b):
        if i == 0:                    # never touch header row
            continue
        if cell and _normalize_name(cell) == norm_name:
            match_row = i + 1         # convert 0-based list index → 1-based row
            ws.update(f"E{match_row}", [["-"]], value_input_option="USER_ENTERED")
            logger.info("Annulled Плюсы row %d: E%d set to '-'", match_row, match_row)
            break                     # stop at the first match

    return row


# ──────────────────────────────────────────────
# Public async API
# ──────────────────────────────────────────────

async def write_plus(
    date: str,
    name: str,
    work_type: str,
    pages: int | str,
    price: float,
) -> int:
    """Async wrapper — write an income record to the Плюсы section."""
    return await asyncio.to_thread(_write_plus_sync, date, name, work_type, pages, price)


async def write_minus(name: str, amount: float) -> int:
    """Async wrapper — write an expense record to the Минусы section (+ annul Плюсы)."""
    return await asyncio.to_thread(_write_minus_sync, name, amount)
