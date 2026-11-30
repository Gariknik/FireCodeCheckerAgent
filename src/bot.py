import asyncio
import os
import re
import sys
import time
import logging
from typing import Optional
from dotenv import load_dotenv
from telegram import (
    Update,
    BotCommand,
    MenuButtonCommands,
    ReplyKeyboardMarkup,
    KeyboardButton,
)
from telegram.error import BadRequest
from telegram.ext import Application, ApplicationBuilder, CommandHandler, MessageHandler, ContextTypes, filters

from src.agent import FireCodeCheckerAgent
from src.rag import get_rag_engine
from src.database import (
    init_db,
    fetch_recent_logs,
    fetch_db_summary_stats,
    format_logs_for_console,
    get_user_session,
    clear_user_session,
    get_chat_history,
)

load_dotenv()

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8")

logging.basicConfig(level=logging.WARNING)
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("httpcore").setLevel(logging.WARNING)
logging.getLogger("telegram").setLevel(logging.WARNING)

agent = FireCodeCheckerAgent()

FIELD_LABELS_UA = {
    "room_name": "Назва об'єкта",
    "category": "Категорія",
    "area_sqm": "Площа (м²)",
    "height_m": "Висота стелі (м)",
    "occupancy": "Кількість людей",
    "doors_count": "Кількість виходів",
    "door_height_m": "Висота дверей (м)",
    "door_width_m": "Ширина дверей (м)",
    "door_opening": "Відчинення дверей",
    "wall_finish": "Оздоблення стін",
    "evac_distance_m": "Відстань евакуації (м)",
    "sps_installed": "Наявність СПС",
    "aspg_installed": "Наявність АСПГ",
    "fire_distance_m": "Протипожежний розрив (м)",
    "fire_road_width_m": "Ширина пожежного проїзду (м)",
}

BOT_COMMANDS = [
    BotCommand("start", "🏗 Привітання, інструкція та меню"),
    BotCommand("dbn", "📚 Перелік нормативних документів ДБН та ДСТУ в базі RAG"),
    BotCommand("memory", "🧠 Пам'ять діалогу та параметри поточного об'єкта"),
    BotCommand("reset", "🔄 Очистити контекст поточного об'єкта"),
    BotCommand("logs", "📊 Останні результати аудитів із бази SQLite"),
]

BTN_DBN = "📚 База ДБН / ДСТУ"
BTN_MEMORY = "🧠 Пам'ять об'єкта"
BTN_RESET = "🔄 Очистити об'єкт"
BTN_LOGS = "📊 Журнал перевірок"
BTN_HELP = "ℹ️ Інструкція"

MAX_USER_INPUT_LEN = 1500
RATE_LIMIT_SECONDS = 1.2
_USER_LAST_REQUEST_TS: dict[int, float] = {}


def get_main_menu_keyboard() -> ReplyKeyboardMarkup:
    """Повертає зручну постійну панель-меню з основними командами внизу екрана Telegram."""
    keyboard = [
        [KeyboardButton(BTN_DBN), KeyboardButton(BTN_MEMORY)],
        [KeyboardButton(BTN_RESET), KeyboardButton(BTN_LOGS)],
        [KeyboardButton(BTN_HELP)],
    ]
    return ReplyKeyboardMarkup(
        keyboard,
        resize_keyboard=True,
        is_persistent=True,
        input_field_placeholder="Запитайте норму ДБН/ДСТУ або виберіть команду...",
    )


async def setup_bot_commands_menu(app: Application) -> None:
    """Реєструє офіційне спливаюче меню команд Telegram (кнопка 'Меню' / '/' біля поля вводу)."""
    try:
        await app.bot.set_my_commands(BOT_COMMANDS)
        await app.bot.set_chat_menu_button(menu_button=MenuButtonCommands())
    except Exception as exc:
        logging.warning("Не вдалося зареєструвати меню команд Telegram: %s", exc)


async def safe_reply_text(
    update: Update,
    text: str,
    reply_markup: Optional[ReplyKeyboardMarkup] = None,
) -> None:
    """
    Безпечна відправка повідомлення в Telegram:
    - автоматично розбиває довгі повідомлення (> 3800 символів) на частини за межами речень/рядків,
      щоб уникнути помилки Telegram 'Message is too long' (ліміт 4096 символів);
    - конвертує **текст** у *текст* для Telegram Markdown v1 та має автоматичний fallback на чистий текст.
    """
    if not update.message:
        return

    max_chunk_len = 3800
    if len(text) <= max_chunk_len:
        parts = [text]
    else:
        parts = []
        remaining = text
        while remaining:
            if len(remaining) <= max_chunk_len:
                parts.append(remaining)
                break
            split_pos = remaining.rfind("\n", 0, max_chunk_len)
            if split_pos < max_chunk_len // 2:
                split_pos = remaining.rfind(". ", 0, max_chunk_len)
                if split_pos != -1:
                    split_pos += 1
            if split_pos < max_chunk_len // 2:
                split_pos = remaining.rfind(" ", 0, max_chunk_len)
            if split_pos <= 0:
                split_pos = max_chunk_len
            parts.append(remaining[:split_pos].strip())
            remaining = remaining[split_pos:].strip()

    markup = reply_markup or get_main_menu_keyboard()
    for part in parts:
        if not part:
            continue
        try:
            tg_md_text = re.sub(r"\*\*([^*]+)\*\*", r"*\1*", part)
            await update.message.reply_text(
                tg_md_text,
                parse_mode="Markdown",
                disable_web_page_preview=True,
                reply_markup=markup,
            )
        except BadRequest:
            clean_plain = part.replace(r"\_", "_").replace("**", "")
            await update.message.reply_text(
                clean_plain,
                disable_web_page_preview=True,
                reply_markup=markup,
            )


async def start_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.message:
        return
    first_name = update.effective_user.first_name if update.effective_user else None
    welcome = (
        f"🏗 Вітаю{', *' + first_name + '*' if first_name else ''}! Я — ваш *Будівельний AI Експерт* (`FireCodeCheckerAgent`).\n\n"
        "Я допомагаю інженерам, архітекторам та проєктантам перевіряти будівельні рішення і знаходити точні вимоги нормативної бази України "
        "(*ДБН В.1.1-7:2016*, *ДБН В.2.5-56:2014*, *ДБН В.2.2-9:2018*, *ДБН В.2.2-15:2019*, *ДБН Б.2.2-12:2019*, *ДСТУ CEN/TS 54-14:2021*, *ДСТУ EN 54-4:2003*).\n\n"
        "💬 *Що я вмію:*\n"
        "1️⃣ *Консультації у довільному форматі:* поставте будь-яке питання (наприклад: «Яка максимальна відстань евакуації для категорії В?»), і я відповім за шаблоном із посиланням на конкретний пункт ДБН.\n"
        "2️⃣ *Нормативний аудит приміщення:* надішліть параметри об'єкта для автоматичної перевірки на відповідність ДБН.\n"
        "3️⃣ *Пам'ять діалогу:* я запам'ятовую ваше ім'я та параметри поточного об'єкта — у наступних повідомленнях можна змінювати лише окремі характеристики.\n\n"
        "📋 *Приклад запиту на аудит:*\n"
        "`Перевірити приміщення: Складський комплекс, площа 250 кв.м, категорія В, кількість людей в приміщенні — 30, оздоблення стін — Г1, відстань до виходу — 35м.`\n\n"
        "🛠 *Команди:*\n"
        "• `/start` — привітання та довідка\n"
        "• `/memory` — що бот пам'ятає про вас та поточний об'єкт\n"
        "• `/reset` — очистити пам'ять об'єкта (почати новий об'єкт)\n"
        "• `/dbn` — список нормативних PDF-документів у базі RAG\n"
        "• `/logs` — останні 5 записів перевірок у БД"
    )
    await safe_reply_text(update, welcome)


async def memory_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Команда /memory — показує збережене ім'я користувача, ключові параметри об'єкта та історію діалогу."""
    if not update.message:
        return
    chat_id = update.message.chat_id
    session = get_user_session(chat_id)
    history = get_chat_history(chat_id, limit=6)
    user_name = session.get("user_name") or (update.effective_user.first_name if update.effective_user else None) or "Не вказано"
    ctx = session.get("room_context") or {}

    ctx_lines = []
    for k, v in ctx.items():
        if v is not None:
            label = FIELD_LABELS_UA.get(k, k)
            safe_val = str(v).replace("_", r"\_").replace("*", "")
            ctx_lines.append(f"  • {label}: *{safe_val}*")
    ctx_block = "\n".join(ctx_lines) if ctx_lines else "  (поки немає збереженого об'єкта)"

    safe_user = str(user_name).replace("_", r"\_").replace("*", "")
    msg = (
        f"🧠 *Пам'ять сесії (chat ID: {chat_id}):*\n"
        f"👤 *Ім'я користувача:* {safe_user}\n\n"
        f"🏢 *Ключові елементи поточного запиту:*\n{ctx_block}\n\n"
        f"💬 *Збережених повідомлень у діалозі:* {len(history)}"
    )
    await safe_reply_text(update, msg)


async def reset_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Команда /reset — очищує збережений контекст приміщення для переходу до нового об'єкта."""
    if not update.message:
        return
    clear_user_session(update.message.chat_id, keep_name=True)
    await safe_reply_text(
        update,
        "🔄 Контекст поточного приміщення очищено. Можете ставити нові запитання або надсилати новий об'єкт для перевірки!",
    )


async def dbn_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Команда /dbn — виводить перелік нормативних PDF-документів ДБН та ДСТУ у базі знань RAG."""
    if not update.message:
        return
    docs = get_rag_engine().list_indexed_documents()
    lines = ["📚 *Нормативні документи ДБН та ДСТУ у базі знань RAG:*\n"]
    for idx, d in enumerate(docs, start=1):
        safe_title = d["doc_title"].replace("_", r"\_")
        lines.append(f"{idx}. {safe_title}")
    await safe_reply_text(update, "\n".join(lines))


async def logs_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Команда /logs — виводить останні записи з бази даних у консоль та в чат."""
    if not update.message:
        return
    logs = fetch_recent_logs(limit=5, chat_id_filter=update.message.chat_id)
    stats = fetch_db_summary_stats()
    print(format_logs_for_console(logs, stats=stats), flush=True)

    if not logs:
        await safe_reply_text(update, "📭 У базі даних ще немає записів аудитів для цього чату.")
        return

    lines = ["📊 *Останні перевірки з БД SQLite:*"]
    for row in logs:
        icon = "🟢" if row["status"] == "PASSED" else "🔴"
        safe_room = str(row["room_name"]).replace("_", r"\_").replace("*", "")
        lines.append(
            f"{icon} #{row['log_id']} | {safe_room} — {row['status']} "
            f"(порушень: {row['defects_count']}, токенів: {row['tokens_total']})"
        )
    await safe_reply_text(update, "\n".join(lines))


async def handle_message(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.message or not update.message.text:
        return

    user_text = update.message.text.strip()
    # Перехоплюємо натискання кнопок головного меню або текстові команди (/start, \start, /dbn тощо)
    normalized_cmd = user_text.lower().lstrip("/\\").split()[0] if user_text.startswith(("/", "\\")) else ""
    if normalized_cmd in {"start", "help", "menu"} or user_text == BTN_HELP:
        await start_cmd(update, context)
        return
    if normalized_cmd == "dbn" or user_text == BTN_DBN:
        await dbn_cmd(update, context)
        return
    if normalized_cmd == "memory" or user_text == BTN_MEMORY:
        await memory_cmd(update, context)
        return
    if normalized_cmd == "reset" or user_text == BTN_RESET:
        await reset_cmd(update, context)
        return
    if normalized_cmd == "logs" or user_text == BTN_LOGS:
        await logs_cmd(update, context)
        return

    chat_id = update.message.chat_id
    first_name = update.effective_user.first_name if update.effective_user else None

    if len(user_text) > MAX_USER_INPUT_LEN:
        user_text = user_text[:MAX_USER_INPUT_LEN]

    now_ts = time.monotonic()
    last_ts = _USER_LAST_REQUEST_TS.get(chat_id, 0.0)
    if (
        os.getenv("DISABLE_LIVE_LLM") != "1"
        and now_ts - last_ts < RATE_LIMIT_SECONDS
    ):
        await safe_reply_text(
            update,
            "⏳ Зачекайте, будь ласка, секунду перед наступним запитом.",
        )
        return
    _USER_LAST_REQUEST_TS[chat_id] = now_ts

    result = await asyncio.to_thread(
        agent.handle_conversation,
        chat_id=chat_id,
        message_text=user_text,
        telegram_first_name=first_name,
        print_trace=True,
    )
    if not result["success"]:
        await safe_reply_text(update, result["error"])
        return

    if not result.get("delivered_via_api", False):
        await safe_reply_text(update, result["formatted_telegram_message"])


async def error_handler(update: object, context: ContextTypes.DEFAULT_TYPE) -> None:
    logging.error("Telegram Bot Exception: %s", context.error)


def run_telegram_bot() -> None:
    init_db()
    get_rag_engine()
    token = os.getenv("TELEGRAM_BOT_TOKEN", "")
    if not token or token == "YOUR_BOT_TOKEN":
        raise RuntimeError(
            "TELEGRAM_BOT_TOKEN не налаштовано у .env. Вкажіть дійсний токен Telegram-бота."
        )
    app = (
        ApplicationBuilder()
        .token(token)
        .post_init(setup_bot_commands_menu)
        .build()
    )
    app.add_error_handler(error_handler)
    app.add_handler(CommandHandler(["start", "help", "menu"], start_cmd))
    app.add_handler(CommandHandler("memory", memory_cmd))
    app.add_handler(CommandHandler("reset", reset_cmd))
    app.add_handler(CommandHandler("dbn", dbn_cmd))
    app.add_handler(CommandHandler("logs", logs_cmd))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_message))
    app.run_polling()


if __name__ == "__main__":
    run_telegram_bot()
