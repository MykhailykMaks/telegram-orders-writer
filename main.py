"""
main.py — Telegram bot for freelance order tracking in Google Sheets.

Two-step FSM flow:
  Step 1 — Admin sends order TEXT (forwarded or typed).
            Bot parses it, saves to FSM, replies:
            "Текст принят. Отправь файл или нажми [Рассчитать без файла]."
  Step 2 — Admin either:
            (a) Sends a .pdf / .docx / .zip  →  bot counts pages, looks up price.
            (b) Presses [📎 Рассчитать без файла]  →  uses explicit price (or 0).
  Step 3 — Bot shows final order card with [✅ В Плюс] / [❌ В Минус].
            On press, writes to Google Sheets and edits the card to show success.
"""

import asyncio
import html
import logging
import os
import shutil
import uuid
from datetime import datetime
from pathlib import Path

from aiogram import Bot, Dispatcher, F
from aiogram.filters import Command
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.types import (
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
)

from config import ADMIN_TG_ID, BOT_TOKEN
from google_sheets import write_minus, write_plus
from utils import (
    ALL_WORK_TYPES,
    PRICE_LIST,
    build_name,
    count_pages_from_file,
    download_file,
    get_base_type,
    get_price,
    map_type_info,
    parse_order,
)

# ──────────────────────────────────────────────
# Logging
# ──────────────────────────────────────────────
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s  %(levelname)-8s  %(name)s  %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)
logger = logging.getLogger(__name__)

# ──────────────────────────────────────────────
# Runtime setup
# ──────────────────────────────────────────────
TMP_ROOT = "tmp"
os.makedirs(TMP_ROOT, exist_ok=True)

_bot = Bot(token=BOT_TOKEN)
storage = MemoryStorage()
dp = Dispatcher(storage=storage)


# ──────────────────────────────────────────────
# FSM states
# ──────────────────────────────────────────────
class OrderStates(StatesGroup):
    waiting_for_file         = State()  # text parsed; awaiting file or no-file button
    waiting_for_confirmation = State()  # all data ready; awaiting write-destination


# ──────────────────────────────────────────────
# UI helpers
# ──────────────────────────────────────────────

def _keyboard_ask_file() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text="📎 Рассчитать без файла", callback_data="no_file"),
    ]])


def _keyboard_write() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text="✅ В Плюс",  callback_data="write_plus"),
        InlineKeyboardButton(text="❌ В Минус", callback_data="write_minus"),
    ]])


def _order_card(
    name: str,
    work_type: str,
    pages: int | str,
    price: float,
    footer: str = "",
) -> str:
    """HTML-formatted order summary card."""
    pages_display = str(pages) if pages != "" else "—"
    lines = [
        "📋 <b>Данные заказа:</b>\n",
        f"<b>Название:</b>\n{html.escape(name)}",
        f"\n<b>Тип:</b>      {html.escape(work_type)}",
        f"<b>Страниц:</b>  {pages_display}",
        f"<b>Цена:</b>     {price:g} руб.",
    ]
    if footer:
        lines.append(f"\n{footer}")
    return "\n".join(lines)


def _get_order_date(message: Message) -> str:
    """Use the forward date when available, otherwise today. Format: DD.MM.YY"""
    if message.forward_origin and hasattr(message.forward_origin, "date"):
        return message.forward_origin.date.strftime("%d.%m.%y")
    return datetime.now().strftime("%d.%m.%y")


# ──────────────────────────────────────────────
# Internal processing helpers
# ──────────────────────────────────────────────

async def _show_final_card(
    target: Message | CallbackQuery,
    state: FSMContext,
    *,
    name: str,
    work_type: str,
    pages: int | str,
    price: float,
) -> None:
    """
    Transition to waiting_for_confirmation, persist final data, then
    send (Message) or edit (CallbackQuery) the confirmation card.
    """
    await state.set_state(OrderStates.waiting_for_confirmation)
    await state.update_data(name=name, work_type=work_type, pages=pages, price=price)

    card = _order_card(name, work_type, pages, price, footer="Куда записать?")
    kb   = _keyboard_write()

    if isinstance(target, CallbackQuery):
        await target.message.edit_text(card, reply_markup=kb, parse_mode="HTML")
        await target.answer()
    else:
        await target.reply(card, reply_markup=kb, parse_mode="HTML")


async def _process_text(message: Message, state: FSMContext) -> None:
    """
    Step 1: parse the order text, apply type mapping, persist to FSM,
    and prompt the admin to send a file (or press the skip button).
    """
    text = (message.text or message.caption or "").strip()
    if not text:
        await message.reply("❌ Сообщение не содержит текста.")
        return

    logger.info("Parsing order text: %r", text[:120])
    await state.clear()

    parsed = parse_order(text, ALL_WORK_TYPES)
    letter: str        = parsed["letter"]
    raw_type_info: str = parsed["raw_type_info"]
    expl_price         = parsed["explicit_price"]
    topic: str         = parsed["topic"]
    date: str          = _get_order_date(message)

    # Apply alias mapping: "Другое, Теоретическая механика" → "Контрольная, Теоретическая механика"
    mapped_type: str = map_type_info(raw_type_info) or "Не определён"
    # Base type is used for the price-list lookup later
    base_type: str   = get_base_type(mapped_type)

    await state.set_state(OrderStates.waiting_for_file)
    await state.update_data(
        letter=letter,
        work_type=mapped_type,   # full mapped type → column C and display
        base_type=base_type,     # key into price_list.json → price lookup
        explicit_price=expl_price,
        topic=topic,
        date=date,
    )

    price_info = f"{int(expl_price)} руб." if expl_price is not None else "не указана"
    await message.reply(
        f"📝 <b>Текст принят.</b>\n\n"
        f"<b>Тип:</b>  {html.escape(mapped_type)}\n"
        f"<b>Тема:</b> {html.escape(topic) if topic else '—'}\n"
        f"<b>Цена (из текста):</b> {price_info}\n\n"
        f"Отправь файл с работой (.pdf / .docx / .xlsx / .pptx / .zip)\n"
        f"или нажми кнопку ниже, если цена уже фиксированная.",
        reply_markup=_keyboard_ask_file(),
        parse_mode="HTML",
    )


async def _process_file(message: Message, state: FSMContext, bot: Bot) -> None:
    """
    Step 2a: download the attached file, count pages (Fix 2 — ZIP sums ALL files),
    look up price in the matrix (Fix 3), build the name, show final card.
    """
    data: dict      = await state.get_data()
    letter: str     = data.get("letter", "")
    work_type: str  = data.get("work_type", "Не определён")   # full mapped type
    base_type: str  = data.get("base_type", "")               # for price lookup
    expl_price      = data.get("explicit_price")
    topic: str      = data.get("topic", "")
    date: str       = data.get("date", datetime.now().strftime("%d.%m.%y"))

    filename = message.document.file_name or "file"
    ext      = Path(filename).suffix.lower()

    if ext not in (".pdf", ".docx", ".xlsx", ".pptx", ".zip"):
        await message.reply(
            f"❌ Неподдерживаемый формат: <b>{html.escape(ext)}</b>. "
            f"Ожидается .pdf, .docx, .xlsx, .pptx или .zip.",
            parse_mode="HTML",
        )
        return

    session_dir = os.path.join(TMP_ROOT, uuid.uuid4().hex)
    os.makedirs(session_dir, exist_ok=True)

    try:
        pages: int | str
        price: float

        if expl_price is not None:
            # Explicit price in text → column D left empty
            pages = ""
            price = expl_price
            logger.info("Explicit price %g — skipping page count", price)
        else:
            tmp_file = os.path.join(session_dir, f"file{ext}")
            await download_file(bot, message.document.file_id, tmp_file)
            pages_int = await count_pages_from_file(tmp_file, ext, session_dir)
            pages = pages_int
            # Unknown type falls back to Контрольная pricing
            price_val = get_price(base_type, pages_int, PRICE_LIST)
            if price_val is None and base_type not in PRICE_LIST:
                price_val = get_price("Контрольная", pages_int, PRICE_LIST)
            price = price_val or 0.0
            logger.info("Pages: %d  price: %g  type: %s", pages_int, price, base_type)

        name = build_name(letter, work_type, topic, expl_price)
        await _show_final_card(
            message, state,
            name=name, work_type=work_type, pages=pages, price=price,
        )

    except Exception as exc:
        logger.error("File processing error: %s", exc, exc_info=True)
        await state.clear()
        await message.reply(
            f"❌ Ошибка при обработке файла:\n<code>{html.escape(str(exc))}</code>",
            parse_mode="HTML",
        )
    finally:
        shutil.rmtree(session_dir, ignore_errors=True)
        logger.debug("Cleaned up session dir: %s", session_dir)


# ──────────────────────────────────────────────
# Handlers — commands
# ──────────────────────────────────────────────

@dp.message(Command("start"), F.from_user.id == ADMIN_TG_ID)
async def cmd_start(message: Message) -> None:
    await message.answer(
        "✅ <b>Бот учёта фриланс-заказов запущен.</b>\n\n"
        "<b>Как пользоваться:</b>\n"
        "  1. Перешли или напиши текст заказа\n"
        "  2. Отправь файл (.pdf / .docx / .xlsx / .pptx / .zip) <i>или</i> нажми «Рассчитать без файла»\n"
        "  3. Выбери: <b>В Плюс</b> или <b>В Минус</b>",
        parse_mode="HTML",
    )


# ──────────────────────────────────────────────
# Handlers — messages
# ──────────────────────────────────────────────

@dp.message(OrderStates.waiting_for_file, F.document, F.from_user.id == ADMIN_TG_ID)
async def handle_file_upload(message: Message, state: FSMContext, bot: Bot) -> None:
    """Step 2a — admin sends a document while in waiting_for_file state."""
    await _process_file(message, state, bot)


@dp.message(F.from_user.id == ADMIN_TG_ID)
async def handle_admin_message(message: Message, state: FSMContext, bot: Bot) -> None:
    """
    Catch-all for admin messages.
    • Has text → Step 1 (parse/restart).
    • In waiting_for_file, no text → remind to send file or press button.
    • Otherwise → prompt to send text.
    """
    text          = (message.text or message.caption or "").strip()
    current_state = await state.get_state()

    if text:
        await _process_text(message, state)
        return

    if current_state == OrderStates.waiting_for_file.state:
        await message.reply(
            "📎 Отправь файл (.pdf / .docx / .xlsx / .pptx / .zip) "
            "или нажми кнопку «Рассчитать без файла»."
        )
    else:
        await message.reply("❌ Отправьте текст заказа.")


# ──────────────────────────────────────────────
# Handlers — callbacks
# ──────────────────────────────────────────────

@dp.callback_query(
    F.data == "no_file",
    F.from_user.id == ADMIN_TG_ID,
    OrderStates.waiting_for_file,
)
async def handle_no_file(callback: CallbackQuery, state: FSMContext) -> None:
    """
    Step 2b — admin skips the file upload.
    • Explicit price in text  →  use it, leave column D empty ("").
    • No explicit price       →  price = 0, pages = 0.
    """
    data: dict     = await state.get_data()
    letter: str    = data.get("letter", "")
    work_type: str = data.get("work_type", "Не определён")
    expl_price     = data.get("explicit_price")
    topic: str     = data.get("topic", "")

    pages: int | str = "" if expl_price is not None else 0
    price: float     = expl_price if expl_price is not None else 0.0

    name = build_name(letter, work_type, topic, expl_price)
    await _show_final_card(
        callback, state,
        name=name, work_type=work_type, pages=pages, price=price,
    )


@dp.callback_query(
    F.data.in_({"write_plus", "write_minus"}),
    F.from_user.id == ADMIN_TG_ID,
    OrderStates.waiting_for_confirmation,
)
async def handle_write_callback(callback: CallbackQuery, state: FSMContext) -> None:
    """Step 3 — write to Google Sheets, edit the card to show success."""
    data = await state.get_data()
    if not data:
        await callback.answer("❌ Данные устарели. Отправьте заказ заново.", show_alert=True)
        await callback.message.edit_reply_markup(reply_markup=None)
        return

    name: str      = data["name"]
    work_type: str = data["work_type"]
    pages          = data["pages"]          # int or ""
    price: float   = data["price"]
    date: str      = data.get("date", datetime.now().strftime("%d.%m.%y"))
    col_c_type: str = get_base_type(work_type)  # column C: base type only (before comma)

    await callback.answer("⏳ Записываю в таблицу…")

    try:
        if callback.data == "write_plus":
            row    = await write_plus(date, name, col_c_type, pages, price)
            result = f"✅ Записано в <b>Плюсы</b> (строка {row})!"
        else:
            row    = await write_minus(name, price)
            result = f"✅ Записано в <b>Минусы</b> (строка {row}, −{price:g} руб.)!"

        logger.info(
            "Sheets OK: %s  row=%d  name=%r  price=%g  date=%s",
            callback.data, row, name, price, date,
        )
        await callback.message.edit_text(
            _order_card(name, work_type, pages, price, footer=result),
            parse_mode="HTML",
        )
        await state.clear()

    except Exception as exc:
        logger.error("Sheets write error: %s", exc, exc_info=True)
        await callback.answer(f"❌ Ошибка записи:\n{exc}", show_alert=True)


# ──────────────────────────────────────────────
# Entry point
# ──────────────────────────────────────────────

async def main() -> None:
    logger.info("Bot starting (admin_id=%d)…", ADMIN_TG_ID)
    await dp.start_polling(_bot, allowed_updates=["message", "callback_query"])


if __name__ == "__main__":
    asyncio.run(main())
