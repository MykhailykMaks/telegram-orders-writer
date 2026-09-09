import asyncio
import io
import json
import logging
import os
import re
import zipfile
from pathlib import Path
from typing import Optional

from aiogram import Bot
from docx import Document
from pypdf import PdfReader

logger = logging.getLogger(__name__)

# ──────────────────────────────────────────────
# Price list & work-type registry
# ──────────────────────────────────────────────
_PRICE_LIST_PATH = Path(__file__).parent / "price_list.json"
with open(_PRICE_LIST_PATH, encoding="utf-8") as _f:
    PRICE_LIST: dict = json.load(_f)

WORK_TYPES: list[str] = list(PRICE_LIST.keys())

# Aliases — detected in text then replaced before price lookup / column write.
WORK_TYPE_ALIASES: dict[str, str] = {
    "Другое":                    "Контрольная",
    "Самостоятельная работа":    "Контрольная",
    "Ответ на билеты":           "Контрольная",
    "Решение задач":             "Задачи",
    "Отчёт по практике":         "Отчет по практике",
    "Перевод с иностранного языка": "Перевод",
    "Перевод с ин языка":        "Перевод",
    "Бизнес-план":               "Бизнес план",
    "Микро Экономика":           "Экономика",
    "Макро Экономика":           "Экономика",
}

# Full detection list used for the fallback (unstructured) text parser.
ALL_WORK_TYPES: list[str] = WORK_TYPES + list(WORK_TYPE_ALIASES.keys())


# ──────────────────────────────────────────────
# Type-info helpers  (Fix 1)
# ──────────────────────────────────────────────

def map_type_info(raw_type_info: str) -> str:
    """
    Apply alias mapping to the full type-info string extracted from the message.

    Replaces the alias keyword at the *start* of raw_type_info while keeping any
    trailing suffix (discipline name, etc.).

    Examples:
        "Другое, Теоретическая механика"  →  "Контрольная, Теоретическая механика"
        "Самостоятельная работа"          →  "Контрольная"
        "Диплом"                          →  "Диплом"  (no alias match)
        ""                                →  ""
    """
    result = raw_type_info.strip()
    for alias, canonical in WORK_TYPE_ALIASES.items():
        if result.lower().startswith(alias.lower()):
            suffix = result[len(alias):]      # e.g. ", Теоретическая механика"
            return (canonical + suffix).strip()
    return result


def get_base_type(mapped_type: str) -> str:
    """
    Extract the canonical price-list key from a mapped_type string.
    Everything before the first comma is the base type.

    Example: "Контрольная, Теоретическая механика" → "Контрольная"
    """
    return mapped_type.split(",")[0].strip()


# ──────────────────────────────────────────────
# Name builder  (Fix 1)
# ──────────────────────────────────────────────

def build_name(
    letter: str,
    mapped_type: str,
    topic: str,
    explicit_price: Optional[float],
) -> str:
    """
    Build the Название string for column B.

    Template:  {letter}{mapped_type} {price}
               📖 Тема: {topic}

    Rules:
    • No space between letter and mapped_type.
    • Price is appended only when explicit (not None).
    • Second line (📖 Тема:) added only when topic is non-empty.

    Example:
        letter="Т", mapped_type="Контрольная, Теоретическая механика",
        topic="Выполнение контрольной работы", explicit_price=150
        →  "ТКонтрольная, Теоретическая механика 150\\n📖 Тема: Выполнение контрольной работы"
    """
    first_line = f"{letter}{mapped_type}"
    if explicit_price is not None:
        p: int | float = (
            int(explicit_price)
            if explicit_price == int(explicit_price)
            else explicit_price
        )
        first_line += f" {p}"

    if topic:
        return f"{first_line}\n📖 Тема: {topic}"
    return first_line


# ──────────────────────────────────────────────
# Text parsing  (Fix 1 — label-based + fallback)
# ──────────────────────────────────────────────

def parse_order(text: str, all_work_types: list[str]) -> dict:
    """
    Parse a structured order message into discrete fields.

    Primary format (uses labeled lines):
        Заказ Т 150
        📝 Тип работы: Другое, Теоретическая механика
        📖 Тема: Выполнение контрольной работы

    Fallback (for free-form text without labels): keyword detection.

    Returns:
        letter        – group identifier  (e.g. "Т", "М", "Ю")
        raw_type_info – type string before mapping  (e.g. "Другое, Теоретическая механика")
        explicit_price– numeric price from first line; None if absent
        topic         – task description from the 📖 Тема: line (or last content line)
    """
    lines = [ln.strip() for ln in text.strip().splitlines() if ln.strip()]
    if not lines:
        return {"letter": "", "raw_type_info": "", "explicit_price": None, "topic": ""}

    # ── First line: "Заказ {letter} [{price}]" ──────────────────────────────
    first_line = lines[0]
    clean = re.sub(r'^\s*заказ\s+', '', first_line, flags=re.IGNORECASE).strip()

    price_match = re.search(
        r'(?<!\d)(\d{2,6})(?:[.,]\d{1,2})?(?:\s*(?:руб\.?|р\.?))?\s*$',
        clean,
    )
    explicit_price: Optional[float] = None
    if price_match:
        explicit_price = float(price_match.group(1))
        clean = clean[: price_match.start()].strip()

    tokens = clean.split()
    letter = tokens[0].strip(".,;:!?") if tokens else ""

    # ── Labeled lines (primary path) ────────────────────────────────────────
    raw_type_info = ""
    topic = ""

    for line in lines[1:]:
        # "📝 Тип работы: Другое, Теоретическая механика"
        m = re.search(r'тип\s+работы\s*:\s*(.+)', line, flags=re.IGNORECASE)
        if m:
            raw_type_info = m.group(1).strip()
            continue
        # "📖 Тема: Выполнение контрольной работы"
        m = re.search(r'тема\s*:\s*(.+)', line, flags=re.IGNORECASE)
        if m:
            topic = m.group(1).strip()
            continue

    # ── Fallback: keyword detection (no labels found) ────────────────────────
    if not raw_type_info:
        text_lower = text.lower()
        for wt in sorted(all_work_types, key=len, reverse=True):
            if wt.lower() in text_lower:
                raw_type_info = wt
                break

    # ── Fallback: topic from last non-system content line ────────────────────
    if not topic:
        content = []
        for i, line in enumerate(lines):
            if i == 0:
                continue
            if re.search(r'тип\s+работы|тема\s*:', line, flags=re.IGNORECASE):
                continue
            if raw_type_info and line.lower().strip() == raw_type_info.lower().strip():
                continue
            if re.fullmatch(r'\d+(?:[.,]\d{1,2})?(?:\s*(?:руб\.?|р\.?))?', line.strip()):
                continue
            content.append(line)
        topic = content[-1] if content else ""

    return {
        "letter": letter,
        "raw_type_info": raw_type_info,
        "explicit_price": explicit_price,
        "topic": topic,
    }


# ──────────────────────────────────────────────
# File download
# ──────────────────────────────────────────────

async def download_file(bot: Bot, file_id: str, destination: str) -> None:
    """Download a Telegram file to *destination* on disk."""
    logger.info("Downloading file_id=%s → %s", file_id, destination)
    await bot.download(file_id, destination=destination)


# ──────────────────────────────────────────────
# Page counters (sync — run inside asyncio.to_thread)
# ──────────────────────────────────────────────

def _count_pdf_pages(path: str) -> int:
    reader = PdfReader(path)
    return len(reader.pages)


def _count_docx_pages(path: str) -> int:
    """
    Count pages in a DOCX file.

    Priority order:
    1. Word COM automation — opens the real Word app (100 % accurate, renders content).
       Works when Microsoft Word is installed on Windows.
    2. docProps/app.xml <Pages> tag — fast but written at save-time; may be stale or
       wrong (e.g. Word for macOS often writes 1 regardless of actual count).
    3. Explicit page-break elements in document.xml — lower-bound estimate.
    """
    # 1. Word COM (most accurate)
    try:
        import win32com.client
        word = win32com.client.Dispatch("Word.Application")
        word.Visible = False
        word.DisplayAlerts = False
        doc = word.Documents.Open(os.path.abspath(path), ReadOnly=True)
        pages = doc.ComputeStatistics(2)   # wdStatisticPages = 2
        doc.Close(False)
        word.Quit()
        logger.debug("DOCX pages via Word COM: %d  (%s)", pages, path)
        return pages
    except Exception as exc:
        logger.warning("Word COM page count failed, falling back: %s", exc)

    # 2. app.xml metadata
    try:
        with zipfile.ZipFile(path, "r") as z:
            if "docProps/app.xml" in z.namelist():
                content = z.read("docProps/app.xml").decode("utf-8", errors="replace")
                m = re.search(r"<Pages>(\d+)</Pages>", content)
                if m:
                    pages = int(m.group(1))
                    logger.debug("DOCX pages from app.xml: %d  (%s)", pages, path)
                    return pages
    except Exception as exc:
        logger.warning("Could not read app.xml from DOCX: %s", exc)

    # 3. Explicit page-break elements
    try:
        doc = Document(path)
        wml = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
        count = 1
        for para in doc.paragraphs:
            for run in para.runs:
                for br in run._element.findall(f"{{{wml}}}br"):
                    if br.get(f"{{{wml}}}type") == "page":
                        count += 1
        logger.debug("DOCX pages from page-breaks: %d  (%s)", count, path)
        return count
    except Exception as exc:
        logger.error("Error counting DOCX pages: %s", exc)
        return 1


def _count_docx_pages_buf(buf: io.BytesIO) -> int:
    """
    Count pages in a DOCX supplied as a BytesIO buffer.
    Writes to a temp file so Word COM can open it, then cleans up.
    """
    import tempfile
    tmp_path: Optional[str] = None
    try:
        with tempfile.NamedTemporaryFile(suffix=".docx", delete=False) as tmp:
            tmp.write(buf.getvalue())
            tmp_path = tmp.name
        return _count_docx_pages(tmp_path)
    except Exception as exc:
        logger.warning("DOCX buf page count failed: %s", exc)
        return 1
    finally:
        if tmp_path:
            try:
                os.unlink(tmp_path)
            except Exception:
                pass


def _count_xlsx_sheets(path: str) -> int:
    """Count the number of visible worksheets in an Excel (.xlsx) file."""
    import openpyxl
    wb = openpyxl.load_workbook(path, read_only=True, data_only=True)
    count = len(wb.sheetnames)
    wb.close()
    logger.debug("XLSX sheets: %d  (%s)", count, path)
    return count


def _count_xlsx_sheets_buf(buf: io.BytesIO) -> int:
    """Count worksheets from a BytesIO buffer."""
    import openpyxl
    wb = openpyxl.load_workbook(buf, read_only=True, data_only=True)
    count = len(wb.sheetnames)
    wb.close()
    return count


def _count_pptx_slides(path: str) -> int:
    """Count the number of slides in a PowerPoint (.pptx) file."""
    from pptx import Presentation
    prs = Presentation(path)
    count = len(prs.slides)
    logger.debug("PPTX slides: %d  (%s)", count, path)
    return count


def _count_pptx_slides_buf(buf: io.BytesIO) -> int:
    """Count slides from a BytesIO buffer."""
    from pptx import Presentation
    prs = Presentation(buf)
    return len(prs.slides)


def _count_zip_pages(path: str, extract_dir: str) -> int:
    """
    Count pages/sheets/slides across ALL files in the ZIP.

    Rules:
    • .pdf  → count PDF pages
    • .docx → count pages via Word COM (falls back to app.xml / page-breaks)
    • .xlsx → count worksheets
    • .pptx → count slides
    • Any other file (.m, .py, image, drawing, CAD, etc.) → counts as 1
    • macOS metadata (__MACOSX), hidden files (.*), directories → skipped entirely
    """
    total = 0
    with zipfile.ZipFile(path, "r") as zf:
        for member in zf.namelist():
            # Skip macOS metadata, hidden files, directory entries
            if member.startswith("__MACOSX"):
                continue
            basename = os.path.basename(member)
            if not basename or basename.startswith("."):
                continue
            if member.endswith("/"):
                continue

            ext = Path(member).suffix.lower()
            try:
                if ext in (".pdf", ".docx", ".xlsx", ".pptx"):
                    data = zf.read(member)
                    buf = io.BytesIO(data)
                    if ext == ".pdf":
                        count = len(PdfReader(buf).pages)
                    elif ext == ".xlsx":
                        count = _count_xlsx_sheets_buf(buf)
                    elif ext == ".pptx":
                        count = _count_pptx_slides_buf(buf)
                    else:  # .docx — writes temp file for Word COM
                        count = _count_docx_pages_buf(buf)
                else:
                    # Non-document file (script, image, drawing, etc.) → 1
                    count = 1

                total += count
                logger.debug("ZIP member %r  ext=%r  count=%d", member, ext, count)
            except Exception as exc:
                logger.warning("ZIP member %r failed (%s), counting as 1", member, exc)
                total += 1

    logger.info("ZIP total: %d pages  (%s)", total, path)
    return total


async def count_pages_from_file(path: str, ext: str, extract_dir: str) -> int:
    """Async wrapper — dispatch to the correct sync page counter."""
    def _sync() -> int:
        if ext == ".pdf":
            return _count_pdf_pages(path)
        if ext == ".docx":
            return _count_docx_pages(path)
        if ext == ".xlsx":
            return _count_xlsx_sheets(path)
        if ext == ".pptx":
            return _count_pptx_slides(path)
        if ext == ".zip":
            return _count_zip_pages(path, extract_dir)
        return 0

    pages = await asyncio.to_thread(_sync)
    logger.info("Counted %d pages/sheets/slides in %s", pages, path)
    return pages


# ──────────────────────────────────────────────
# Price lookup  (Fix 3 — matrix, skip pages ≤ 0)
# ──────────────────────────────────────────────

def get_price(work_type: str, pages: int, price_list: dict) -> Optional[float]:
    """
    Matrix lookup: find price for *work_type* (row) at *pages* count (column).

    Returns None when:
    • pages ≤ 0  — skip lookup for fixed-price / zero-page orders
    • work_type not in price_list
    • no matching page range found
    """
    if pages <= 0:                              # Fix 3: skip matrix when pages unknown
        return None
    if work_type not in price_list:
        logger.warning("Work type %r not in price list", work_type)
        return None

    for range_str, price in price_list[work_type].items():
        range_str = range_str.strip()
        if range_str.endswith("+"):
            if pages >= int(range_str[:-1]):
                return float(price)
        elif "-" in range_str:
            lo, hi = range_str.split("-", 1)
            if int(lo) <= pages <= int(hi):
                return float(price)

    return None
