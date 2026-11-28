import os
import sys
import logging
from dotenv import load_dotenv
from telegram import Update
from telegram.ext import ApplicationBuilder, CommandHandler, MessageHandler, ContextTypes, filters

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


async def start_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.message:
        return
    first_name = update.effective_user.first_name if update.effective_user else None
    welcome = (
        f"🏗 Вітаю{', **' + first_name + '**' if first_name else ''}! Я — ваш **Будівельний AI Експерт** (`FireCodeCheckerAgent`).\n\n"
        "Я допомагаю інженерам, архітекторам та проєктантам перевіряти будівельні рішення і знаходити точні вимоги нормативної бази України "
        "(**ДБН В.1.1-7:2016**, **ДБН В.2.5-56:2014**, **ДБН В.2.2-9:2018**, **ДБН В.2.2-15:2019**, **ДБН Б.2.2-12:2019**, **ДСТУ CEN/TS 54-14:2021**, **ДСТУ EN 54-4:2003**).\n\n"
        "💬 **Що я вмію:**\n"
        "1️⃣ **Консультації у довільному форматі:** поставте будь-яке питання (наприклад: _«Яка максимальна відстань евакуації для категорії В?»_), і я відповім за шаблоном із посиланням на конкретний пункт ДБН.\n"
        "2️⃣ **Нормативний аудит приміщення:** надішліть параметри об'єкта для автоматичної перевірки на відповідність ДБН.\n"
        "3️⃣ **Пам'ять діалогу:** я запам'ятовую ваше ім'я та параметри поточного об'єкта — у наступних повідомленнях можна змінювати лише окремі характеристики (наприклад: _«А якщо зменшити відстань до 20м і додати 40 людей?»_).\n\n"
        "📋 **Приклад запиту на аудит:**\n"
        "`Привіт, мене звати Ігор. Перевірити приміщення: Складський комплекс, площа 250 кв.м, категорія В, кількість людей в приміщенні — 30, оздоблення стін — Г1, відстань до виходу — 35м.`\n\n"
        "🛠 **Команди:**\n"
        "• `/start` — привітання та довідка\n"
        "• `/memory` — що бот пам'ятає про вас та поточний об'єкт\n"
        "• `/reset` — очистити пам'ять об'єкта (почати новий об'єкт)\n"
        "• `/dbn` — список нормативних PDF-документів у базі RAG\n"
        "• `/logs` — останні 5 записів перевірок у БД"
    )
    await update.message.reply_text(welcome, parse_mode="Markdown")


async def memory_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Команда /memory — показує збережене ім'я користувача, ключові параметри об'єкта та історію діалогу."""
    if not update.message:
        return
    chat_id = update.message.chat_id
    session = get_user_session(chat_id)
    history = get_chat_history(chat_id, limit=6)
    user_name = session.get("user_name") or "Не вказано"
    ctx = session.get("room_context") or {}

    ctx_lines = [f"  • `{k}`: **{v}**" for k, v in ctx.items() if v is not None]
    ctx_block = "\n".join(ctx_lines) if ctx_lines else "  _(поки немає збереженого об'єкта)_"

    msg = (
        f"🧠 **Пам'ять сесії (chat_id: {chat_id}):**\n"
        f"👤 **Ім'я користувача:** {user_name}\n\n"
        f"🏢 **Ключові елементи поточного запиту:**\n{ctx_block}\n\n"
        f"💬 **Збережених повідомлень у діалозі:** {len(history)}"
    )
    await update.message.reply_text(msg, parse_mode="Markdown")


async def reset_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Команда /reset — очищує збережений контекст приміщення для переходу до нового об'єкта."""
    if not update.message:
        return
    clear_user_session(update.message.chat_id, keep_name=True)
    await update.message.reply_text(
        "🔄 Контекст поточного приміщення очищено (ваше ім'я збережено). Можете надсилати новий об'єкт для перевірки!"
    )


async def dbn_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Команда /dbn — переіндексовує папку data/dbn_docs/ і виводить перелік нормативних документів ДБН у RAG."""
    if not update.message:
        return
    docs = get_rag_engine().reindex()
    lines = ["📚 **Нормативні документи ДБН у базі знань RAG (оновлено):**\n"]
    for idx, d in enumerate(docs, start=1):
        unit = "стор." if d["doc_file"].lower().endswith(".pdf") else "правил"
        lines.append(f"{idx}. **{d['doc_title']}** _({d['rules_count']} {unit})_")
    await update.message.reply_text("\n".join(lines), parse_mode="Markdown")


async def logs_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Команда /logs — виводить останні записи з бази даних у консоль та в чат."""
    if not update.message:
        return
    logs = fetch_recent_logs(limit=5, chat_id_filter=update.message.chat_id)
    stats = fetch_db_summary_stats()
    print(format_logs_for_console(logs, stats=stats), flush=True)

    if not logs:
        await update.message.reply_text("📭 У базі даних ще немає записів для цього чату.")
        return

    lines = ["📊 Останні перевірки з БД SQLite:"]
    for row in logs:
        icon = "🟢" if row["status"] == "PASSED" else "🔴"
        lines.append(
            f"{icon} #{row['log_id']} | {row['room_name']} — {row['status']} "
            f"(порушень: {row['defects_count']}, токенів: {row['tokens_total']})"
        )
    await update.message.reply_text("\n".join(lines))


async def handle_message(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.message or not update.message.text:
        return

    chat_id = update.message.chat_id
    user_text = update.message.text
    first_name = update.effective_user.first_name if update.effective_user else None

    result = agent.handle_conversation(
        chat_id=chat_id,
        message_text=user_text,
        telegram_first_name=first_name,
        print_trace=True,
    )
    if not result["success"]:
        await update.message.reply_text(result["error"])
        return

    if not result.get("delivered_via_api", False):
        try:
            await update.message.reply_text(
                result["formatted_telegram_message"],
                parse_mode="Markdown",
                disable_web_page_preview=True,
            )
        except Exception:
            await update.message.reply_text(
                result["formatted_telegram_message"].replace(r"\_", "_"),
                disable_web_page_preview=True,
            )


def run_telegram_bot() -> None:
    init_db()
    get_rag_engine()
    token = os.getenv("TELEGRAM_BOT_TOKEN", "")
    if not token or token == "YOUR_BOT_TOKEN":
        raise RuntimeError(
            "TELEGRAM_BOT_TOKEN не налаштовано у .env. Вкажіть дійсний токен Telegram-бота."
        )
    app = ApplicationBuilder().token(token).build()
    app.add_handler(CommandHandler("start", start_cmd))
    app.add_handler(CommandHandler("memory", memory_cmd))
    app.add_handler(CommandHandler("reset", reset_cmd))
    app.add_handler(CommandHandler("dbn", dbn_cmd))
    app.add_handler(CommandHandler("logs", logs_cmd))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_message))
    app.run_polling()


if __name__ == "__main__":
    run_telegram_bot()
