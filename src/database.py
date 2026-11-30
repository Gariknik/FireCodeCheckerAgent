import json
import os
import sqlite3
import time
from typing import Dict, Any, List, Optional
from dotenv import load_dotenv
from src.console_style import Style

load_dotenv()

DEFAULT_DB_PATH = os.getenv("DATABASE_PATH", "building_project.db")

CREATE_TABLE_SQL = """
CREATE TABLE IF NOT EXISTS inspection_logs (
    log_id INTEGER PRIMARY KEY AUTOINCREMENT,
    chat_id INTEGER NOT NULL,
    room_name TEXT NOT NULL,
    status TEXT CHECK(status IN ('PASSED', 'FAILED')),
    defects_count INTEGER DEFAULT 0,
    summary TEXT,
    model_used TEXT,
    tokens_prompt INTEGER DEFAULT 0,
    tokens_completion INTEGER DEFAULT 0,
    tokens_total INTEGER DEFAULT 0,
    estimated_cost_usd REAL DEFAULT 0.0,
    timestamp DATETIME DEFAULT CURRENT_TIMESTAMP
);
"""

CREATE_USER_SESSIONS_SQL = """
CREATE TABLE IF NOT EXISTS user_sessions (
    chat_id INTEGER PRIMARY KEY,
    user_name TEXT,
    room_context_json TEXT DEFAULT '{}',
    updated_at DATETIME DEFAULT CURRENT_TIMESTAMP
);
"""

CREATE_CHAT_MESSAGES_SQL = """
CREATE TABLE IF NOT EXISTS chat_messages (
    msg_id INTEGER PRIMARY KEY AUTOINCREMENT,
    chat_id INTEGER NOT NULL,
    role TEXT CHECK(role IN ('user', 'assistant')) NOT NULL,
    content TEXT NOT NULL,
    timestamp DATETIME DEFAULT CURRENT_TIMESTAMP
);
"""

CREATE_INDEXES_SQL = [
    "CREATE INDEX IF NOT EXISTS idx_chat_messages_chat_msg ON chat_messages(chat_id, msg_id DESC);",
    "CREATE INDEX IF NOT EXISTS idx_inspection_logs_chat_id ON inspection_logs(chat_id, log_id DESC);",
    "CREATE INDEX IF NOT EXISTS idx_inspection_logs_status ON inspection_logs(status, log_id DESC);",
]

_INITIALIZED_DBS: set = set()


def init_db(db_path: str = DEFAULT_DB_PATH) -> None:
    """Ініціалізує таблиці, індекси та режим WAL у базі даних SQLite (з кешуванням на час роботи процесу)."""
    abs_key = os.path.abspath(db_path)
    if abs_key in _INITIALIZED_DBS and os.path.exists(db_path):
        return
    conn = sqlite3.connect(db_path, timeout=10.0)
    try:
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA synchronous=NORMAL;")
        with conn:
            conn.execute(CREATE_TABLE_SQL)
            conn.execute(CREATE_USER_SESSIONS_SQL)
            conn.execute(CREATE_CHAT_MESSAGES_SQL)
            for idx_sql in CREATE_INDEXES_SQL:
                conn.execute(idx_sql)
        _INITIALIZED_DBS.add(abs_key)
    finally:
        conn.close()


def get_user_session(chat_id: int, db_path: str = DEFAULT_DB_PATH) -> Dict[str, Any]:
    """Повертає збережений профіль користувача (ім'я та ключові елементи поточного запиту)."""
    init_db(db_path)
    conn = sqlite3.connect(db_path, timeout=10.0)
    conn.row_factory = sqlite3.Row
    try:
        cursor = conn.execute(
            "SELECT chat_id, user_name, room_context_json, updated_at FROM user_sessions WHERE chat_id = ?",
            (chat_id,),
        )
        row = cursor.fetchone()
        if not row:
            return {"chat_id": chat_id, "user_name": None, "room_context": {}}
        try:
            ctx = json.loads(row["room_context_json"] or "{}")
        except json.JSONDecodeError:
            ctx = {}
        return {
            "chat_id": row["chat_id"],
            "user_name": row["user_name"],
            "room_context": ctx,
            "updated_at": row["updated_at"],
        }
    finally:
        conn.close()


def upsert_user_session(
    chat_id: int,
    user_name: Optional[str] = None,
    room_context: Optional[Dict[str, Any]] = None,
    db_path: str = DEFAULT_DB_PATH,
) -> Dict[str, Any]:
    """
    Оновлює або створює сесію користувача: зберігає його ім'я та/або ключові параметри приміщення.
    Нові параметри приміщення зливаються (merge) із уже збереженими в сесії.
    """
    current = get_user_session(chat_id, db_path=db_path)
    final_name = user_name if user_name is not None else current.get("user_name")

    merged_context = dict(current.get("room_context") or {})
    if room_context is not None:
        new_room_name = room_context.get("room_name")
        old_room_name = merged_context.get("room_name")
        # Якщо користувач почав перевірку іншого (нового) приміщення — замінюємо контекст приміщення на новий
        if new_room_name and old_room_name and new_room_name.strip().lower() != old_room_name.strip().lower():
            merged_context = {k: v for k, v in room_context.items() if v is not None}
        else:
            for k, v in room_context.items():
                if v is not None:
                    merged_context[k] = v

    conn = sqlite3.connect(db_path, timeout=10.0)
    try:
        with conn:
            conn.execute(
                """
                INSERT INTO user_sessions (chat_id, user_name, room_context_json, updated_at)
                VALUES (?, ?, ?, CURRENT_TIMESTAMP)
                ON CONFLICT(chat_id) DO UPDATE SET
                    user_name = excluded.user_name,
                    room_context_json = excluded.room_context_json,
                    updated_at = CURRENT_TIMESTAMP
                """,
                (chat_id, final_name, json.dumps(merged_context, ensure_ascii=False)),
            )
    finally:
        conn.close()

    return {"chat_id": chat_id, "user_name": final_name, "room_context": merged_context}


def clear_user_session(chat_id: int, keep_name: bool = True, db_path: str = DEFAULT_DB_PATH) -> None:
    """Очищує збережені параметри приміщення та історію повідомлень користувача (при цьому може залишити ім'я)."""
    current = get_user_session(chat_id, db_path=db_path)
    saved_name = current.get("user_name") if keep_name else None
    conn = sqlite3.connect(db_path, timeout=10.0)
    try:
        with conn:
            conn.execute(
                """
                INSERT INTO user_sessions (chat_id, user_name, room_context_json, updated_at)
                VALUES (?, ?, '{}', CURRENT_TIMESTAMP)
                ON CONFLICT(chat_id) DO UPDATE SET
                    user_name = excluded.user_name,
                    room_context_json = '{}',
                    updated_at = CURRENT_TIMESTAMP
                """,
                (chat_id, saved_name),
            )
            conn.execute("DELETE FROM chat_messages WHERE chat_id = ?", (chat_id,))
    finally:
        conn.close()


def add_chat_message(
    chat_id: int,
    role: str,
    content: str,
    db_path: str = DEFAULT_DB_PATH,
    max_history_per_chat: int = 50,
) -> None:
    """
    Додає повідомлення користувача ('user') або відповідь бота ('assistant') до історії переписки
    та автоматично обрізає старі повідомлення понад останні max_history_per_chat для захисту від розростання БД.
    """
    init_db(db_path)
    safe_content = (content or "")[:8000]
    conn = sqlite3.connect(db_path, timeout=10.0)
    try:
        with conn:
            conn.execute(
                "INSERT INTO chat_messages (chat_id, role, content) VALUES (?, ?, ?)",
                (chat_id, role, safe_content),
            )
            conn.execute(
                """
                DELETE FROM chat_messages
                WHERE chat_id = ?
                  AND msg_id NOT IN (
                      SELECT msg_id FROM chat_messages
                      WHERE chat_id = ?
                      ORDER BY msg_id DESC
                      LIMIT ?
                  )
                """,
                (chat_id, chat_id, max_history_per_chat),
            )
    finally:
        conn.close()


def get_chat_history(
    chat_id: int,
    limit: int = 10,
    db_path: str = DEFAULT_DB_PATH,
) -> List[Dict[str, Any]]:
    """Повертає останні повідомлення переписки з конкретним користувачем у хронологічному порядку."""
    init_db(db_path)
    conn = sqlite3.connect(db_path, timeout=10.0)
    conn.row_factory = sqlite3.Row
    try:
        cursor = conn.execute(
            """
            SELECT msg_id, chat_id, role, content, timestamp
            FROM chat_messages
            WHERE chat_id = ?
            ORDER BY msg_id DESC
            LIMIT ?
            """,
            (chat_id, limit),
        )
        rows = [dict(row) for row in cursor.fetchall()]
        rows.reverse()
        return rows
    finally:
        conn.close()


def insert_inspection_log(
    chat_id: int,
    room_name: str,
    status: str,
    defects_count: int,
    summary: str,
    model_used: str,
    tokens_prompt: int,
    tokens_completion: int,
    estimated_cost_usd: float,
    db_path: str = DEFAULT_DB_PATH,
) -> Dict[str, Any]:
    """
    Зберігає лог аудиту та витрати токенів у БД SQLite building_project.db.
    Реалізує контроль РИЗИКУ 3: timeout=10.0 та retry loop до 3 спроб.
    """
    init_db(db_path)
    tokens_total = tokens_prompt + tokens_completion
    max_retries = 3

    for attempt in range(1, max_retries + 1):
        conn = sqlite3.connect(db_path, timeout=10.0)
        try:
            with conn:
                cursor = conn.execute(
                    """
                    INSERT INTO inspection_logs (
                        chat_id, room_name, status, defects_count, summary,
                        model_used, tokens_prompt, tokens_completion,
                        tokens_total, estimated_cost_usd
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        chat_id,
                        room_name,
                        status,
                        defects_count,
                        summary,
                        model_used,
                        tokens_prompt,
                        tokens_completion,
                        tokens_total,
                        round(estimated_cost_usd, 6),
                    ),
                )
                log_id = cursor.lastrowid
            return {"log_id": log_id, "status": "SUCCESS"}
        except sqlite3.OperationalError as exc:
            if attempt == max_retries:
                return {"log_id": -1, "status": "ERROR", "error": str(exc)}
            time.sleep(0.5 * attempt)
        finally:
            conn.close()

    return {"log_id": -1, "status": "ERROR"}


def fetch_recent_logs(
    limit: int = 10,
    status_filter: Optional[str] = None,
    chat_id_filter: Optional[int] = None,
    db_path: str = DEFAULT_DB_PATH,
) -> List[Dict[str, Any]]:
    """Повертає записи з таблиці inspection_logs із підтримкою фільтрації за статусом та chat_id."""
    init_db(db_path)
    conn = sqlite3.connect(db_path, timeout=10.0)
    conn.row_factory = sqlite3.Row

    clauses: List[str] = []
    params: List[Any] = []

    if status_filter:
        clauses.append("status = ?")
        params.append(status_filter.upper())
    if chat_id_filter is not None:
        clauses.append("chat_id = ?")
        params.append(chat_id_filter)

    where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    query = f"SELECT * FROM inspection_logs {where_sql} ORDER BY log_id DESC LIMIT ?"
    params.append(limit)

    try:
        cursor = conn.execute(query, tuple(params))
        return [dict(row) for row in cursor.fetchall()]
    finally:
        conn.close()


def fetch_db_summary_stats(db_path: str = DEFAULT_DB_PATH) -> Dict[str, Any]:
    """Повертає загальну статистику перевірок та витрат токенів у БД SQLite."""
    init_db(db_path)
    conn = sqlite3.connect(db_path, timeout=10.0)
    conn.row_factory = sqlite3.Row
    try:
        cursor = conn.execute(
            """
            SELECT
                COUNT(*) AS total_inspections,
                SUM(CASE WHEN status = 'PASSED' THEN 1 ELSE 0 END) AS passed_count,
                SUM(CASE WHEN status = 'FAILED' THEN 1 ELSE 0 END) AS failed_count,
                COALESCE(SUM(tokens_total), 0) AS total_tokens,
                ROUND(COALESCE(SUM(estimated_cost_usd), 0.0), 6) AS total_cost_usd
            FROM inspection_logs
            """
        )
        row = cursor.fetchone()
        return dict(row) if row else {}
    finally:
        conn.close()


def format_logs_for_console(
    logs: List[Dict[str, Any]],
    stats: Optional[Dict[str, Any]] = None,
    as_json: bool = False,
) -> str:
    """Формує наглядне табличне або JSON представлення логів БД для виводу в консоль."""
    if as_json:
        return json.dumps({"stats": stats, "logs": logs}, ensure_ascii=False, indent=2)

    lines: List[str] = []
    sep = f"{Style.BOLD}{Style.BLUE}{'=' * 114}{Style.RESET}"
    sub_sep = f"{Style.GRAY}{'-' * 114}{Style.RESET}"
    lines.append(sep)
    lines.append(f"{Style.BOLD}{Style.CYAN}📊 ЖУРНАЛ ПЕРЕВІРОК З БАЗИ ДАНИХ SQLite (inspection_logs){Style.RESET}")
    lines.append(sep)

    if stats:
        lines.append(
            f"{Style.BOLD}Всього перевірок:{Style.RESET} {Style.BOLD}{Style.WHITE}{stats.get('total_inspections', 0)}{Style.RESET} | "
            f"{Style.BOLD}{Style.GREEN}🟢 PASSED: {stats.get('passed_count') or 0}{Style.RESET} | "
            f"{Style.BOLD}{Style.RED}🔴 FAILED: {stats.get('failed_count') or 0}{Style.RESET} | "
            f"{Style.BOLD}Токенів загалом:{Style.RESET} {Style.CYAN}{stats.get('total_tokens', 0)}{Style.RESET} | "
            f"{Style.BOLD}Витрати:{Style.RESET} {Style.YELLOW}${stats.get('total_cost_usd', 0.0):.6f}{Style.RESET}"
        )
        lines.append(sub_sep)

    if not logs:
        lines.append(f"{Style.YELLOW}Записів за вказаними критеріями не знайдено.{Style.RESET}")
        return "\n".join(lines)

    header = (
        f"{Style.BOLD}{Style.WHITE}"
        f"{'ID':<4} | {'Час (UTC)':<19} | {'Chat ID':<10} | {'Статус':<6} | {'Деф.':<4} | {'Токени':<6} | {'Вартість $':<10} | {'Приміщення'}"
        f"{Style.RESET}"
    )
    lines.append(header)
    lines.append(sub_sep)

    for row in logs:
        raw_status = row["status"]
        if raw_status == "PASSED":
            status_col = f"{Style.BOLD}{Style.GREEN}{'PASSED':<6}{Style.RESET}"
        else:
            status_col = f"{Style.BOLD}{Style.RED}{'FAILED':<6}{Style.RESET}"

        lines.append(
            f"{Style.BOLD}{row['log_id']:<4}{Style.RESET} | "
            f"{Style.GRAY}{str(row['timestamp']):<19}{Style.RESET} | "
            f"{Style.CYAN}{row['chat_id']:<10}{Style.RESET} | "
            f"{status_col} | "
            f"{row['defects_count']:<4} | "
            f"{Style.CYAN}{row['tokens_total']:<6}{Style.RESET} | "
            f"{Style.YELLOW}${row['estimated_cost_usd']:<9.6f}{Style.RESET} | "
            f"{Style.BOLD}{Style.WHITE}{row['room_name']}{Style.RESET}"
        )
        if row.get("summary"):
            short_sum = row["summary"] if len(row["summary"]) <= 95 else row["summary"][:92] + "..."
            lines.append(f"     {Style.GRAY}└─ Підсумок: {short_sum}{Style.RESET}")

    lines.append(sep)
    return "\n".join(lines)
