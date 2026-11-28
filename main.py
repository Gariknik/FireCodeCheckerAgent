import argparse
import os
import sys
import json
from typing import Optional

from src.agent import FireCodeCheckerAgent
from src.console_style import Style, colorize_react_block
from src.rag import get_rag_engine
from src.database import (
    init_db,
    fetch_recent_logs,
    fetch_db_summary_stats,
    format_logs_for_console,
    clear_user_session,
)

# Налаштування UTF-8 для консолі Windows
if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8")


def show_logs_in_console(
    limit: int = 10,
    status_filter: Optional[str] = None,
    chat_id_filter: Optional[int] = None,
    as_json: bool = False,
) -> None:
    """Отримує та виводить логи перевірок із БД SQLite у консоль."""
    logs = fetch_recent_logs(
        limit=limit,
        status_filter=status_filter,
        chat_id_filter=chat_id_filter,
    )
    stats = fetch_db_summary_stats()
    print(format_logs_for_console(logs=logs, stats=stats, as_json=as_json))


def run_demo_scenarios() -> None:
    """Запускає набір демонстраційних сценаріїв: аудит ДБН, діалогова пам'ять та мультидокументний RAG."""
    os.environ["TELEGRAM_BOT_TOKEN"] = "YOUR_BOT_TOKEN"
    init_db()
    rag = get_rag_engine()
    agent = FireCodeCheckerAgent()

    print(f"{Style.BOLD}{Style.CYAN}📚 Індексовані документи ДБН у гібридному RAG:{Style.RESET}")
    for doc in rag.list_indexed_documents():
        print(f"  • {Style.BOLD}{doc['doc_title']}{Style.RESET} ({doc['rules_count']} правил)")
    print()

    # Очищуємо тестову сесію перед демонстрацією багатоходового діалогу
    clear_user_session(987654321, keep_name=False)

    scenarios = [
        (
            987654321,
            "Привіт, мене звати Ігор. Перевірити приміщення: Складський комплекс, площа 250 кв.м, категорія В, оздоблення стін — гіпсокартон Г1, відстань до виходу — 35м.",
            "СЦЕНАРІЙ 1 (Знайомство + FAILED аудит: бот запам'ятовує ім'я 'Ігор' та параметри складу)",
        ),
        (
            987654321,
            "А якщо зменшити відстань евакуації до 20м і додати кількість людей в приміщенні — 30 осіб?",
            "СЦЕНАРІЙ 2 (Пам'ять діалогу: уточнення параметрів того ж складу без повторення назви та площі -> PASSED)",
        ),
        (
            987654321,
            "Як мене звати і який об'єкт ми зараз перевіряємо?",
            "СЦЕНАРІЙ 3 (Перевірка пам'яті діалогу: бот називає ім'я користувача та всі збережені параметри)",
        ),
        (
            987654321,
            "Які вимоги до автоматичного пожежогасіння АСПГ за ДБН В.2.5-56 та ширини пожежного проїзду за ДБН Б.2.2-12?",
            "СЦЕНАРІЙ 4 (RAG-консультація по декількох нормативних документах ДБН у діалозі)",
        ),
        (
            987654324,
            "Перевірити приміщення: Конференц-зал, площа 70 кв.м, кількість людей в приміщенні — 60 осіб, 1 вихід, двері 0.9х2.0м, всередину, відстань до виходу — 20м.",
            "СЦЕНАРІЙ 5 (FAILED — порушення норм для >50 людей: щільність, ширина дверей <1.2м, 1 вихід, двері всередину)",
        ),
        (
            987654325,
            "Перевірити приміщення: Логістичний термінал, площа 1200 кв.м, категорія В, без СПС, без АСПГ, протипожежна відстань 4м, пожежний проїзд 3.0м.",
            "СЦЕНАРІЙ 6 (FAILED — мультидокументний аудит за ДБН В.2.5-56:2014 та ДБН Б.2.2-12:2019)",
        ),
    ]

    for chat_id, msg, title in scenarios:
        print(f"{Style.BOLD}{Style.BLUE}{'=' * 95}{Style.RESET}")
        print(f"{Style.BG_BLUE} ▶ {title} {Style.RESET}")
        print(f"{Style.BOLD}{Style.BLUE}{'=' * 95}{Style.RESET}")
        res = agent.handle_conversation(chat_id=chat_id, message_text=msg)
        print(f"\n{Style.BOLD}{Style.MAGENTA}─── ReAct Trace ───{Style.RESET}")
        print(colorize_react_block(res["react_trace"]))

        if res["success"]:
            print(f"\n{Style.BOLD}{Style.CYAN}─── Відповідь у Telegram ───{Style.RESET}")
            print(res["formatted_telegram_message"])
        else:
            print("\n--- Повідомлення користувачу (ValidationError Control) ---")
            print(res["error"])
        print()

    show_logs_in_console(limit=6)


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="FireCodeCheckerAgent — інженерний AI-агент аудиту норм ДБН з RAG та пам'яттю діалогу"
    )
    parser.add_argument(
        "--bot",
        action="store_true",
        help="Запустити Telegram-бота у режимі polling (під час запитів виводить у консоль тільки ReAct Trace)",
    )
    parser.add_argument(
        "--query",
        type=str,
        default=None,
        help="Виконати перевірку одного запиту і вивести у консоль тільки ReAct Trace",
    )
    parser.add_argument(
        "--reindex",
        action="store_true",
        help="Пересканувати папку data/dbn_docs/ (усі .pdf та .md файли) та оновити RAG-індекс у SQLite",
    )
    parser.add_argument(
        "--logs",
        action="store_true",
        help="Вивести у консоль журнал перевірок та статистику з бази даних SQLite",
    )
    parser.add_argument(
        "--limit",
        type=int,
        default=15,
        help="Кількість останніх записів для виводу з БД (за замовчуванням: 15)",
    )
    parser.add_argument(
        "--status",
        choices=["PASSED", "FAILED", "passed", "failed"],
        default=None,
        help="Фільтр логів за статусом перевірки (PASSED або FAILED)",
    )
    parser.add_argument(
        "--chat-id",
        type=int,
        default=None,
        help="Фільтр логів за конкретним Telegram chat_id",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Вивести логи з БД у форматі JSON замість таблиці",
    )
    return parser.parse_args()


if __name__ == "__main__":
    args = parse_args()
    if args.bot:
        from src.bot import run_telegram_bot
        run_telegram_bot()
    elif args.query:
        os.environ["TELEGRAM_BOT_TOKEN"] = "YOUR_BOT_TOKEN"
        init_db()
        FireCodeCheckerAgent().handle_conversation(
            chat_id=987654321,
            message_text=args.query,
            print_trace=True,
        )
    elif args.reindex:
        init_db()
        docs = get_rag_engine().reindex()
        print(f"{Style.BOLD}{Style.GREEN}✅ RAG-індекс успішно оновлено! Знайдено документів: {len(docs)}{Style.RESET}")
        for idx, d in enumerate(docs, start=1):
            unit = "стор." if d["doc_file"].lower().endswith(".pdf") else "правил"
            print(f"  {idx}. {Style.BOLD}{d['doc_title']}{Style.RESET} ({d['rules_count']} {unit})")
    elif args.logs:
        show_logs_in_console(
            limit=args.limit,
            status_filter=args.status,
            chat_id_filter=args.chat_id,
            as_json=args.json,
        )
    else:
        run_demo_scenarios()
