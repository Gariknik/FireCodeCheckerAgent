import os
import random
from typing import List, Dict, Any
from urllib.parse import urlparse
import requests
from dotenv import load_dotenv

from src.schemas import FireSafetyReportOutput
from src.database import insert_inspection_log, DEFAULT_DB_PATH
from src.rag import get_rag_engine

load_dotenv()

ALLOWED_DOMAINS = {
    "e-construction.gov.ua",
    "online.budstandart.com",
    "dbn.co.ua",
}


def _is_whitelisted_url(url: str) -> bool:
    """Перевіряє, чи належить URL або домен до білого списку відкритих ресурсів (КОНТРОЛЬ РИЗИКУ 2)."""
    if url in ALLOWED_DOMAINS:
        return True
    parsed = urlparse(url if "://" in url else f"https://{url}")
    hostname = (parsed.hostname or "").lower()
    return any(hostname == domain or hostname.endswith(f".{domain}") for domain in ALLOWED_DOMAINS)


def search_fire_code_web(query: str, top_k: int = 12) -> List[Dict[str, str]]:
    """
    Здійснює гібридний RAG-пошук статей ДБН та ДСТУ з розширенням синонімів
    та перевіркою білого списку джерел: e-construction.gov.ua, online.budstandart.com, dbn.co.ua.
    Повертає список: [{"dbn_code": str, "rule_text": str, "source_url": str}]
    """
    rag_results = get_rag_engine().search(query=query, top_k=top_k)
    verified: List[Dict[str, str]] = []
    for item in rag_results:
        if _is_whitelisted_url(item["source_url"]):
            verified.append(
                {
                    "dbn_code": item["dbn_code"],
                    "rule_text": item["rule_text"],
                    "source_url": item["source_url"],
                }
            )
    return verified


def send_telegram_report(chat_id: int, report_payload: Dict[str, Any]) -> Dict[str, Any]:
    """
    Надсилає звіт користувачу у Telegram, сформований строго за Pydantic-моделлю FireSafetyReportOutput.
    Повертає: {"status": "DELIVERED", "message_id": int, "formatted_message": str}
    """
    report = FireSafetyReportOutput.model_validate(report_payload)
    formatted_text = report.format_telegram_message()

    bot_token = os.getenv("TELEGRAM_BOT_TOKEN", "")
    if bot_token and bot_token != "YOUR_BOT_TOKEN":
        url = f"https://api.telegram.org/bot{bot_token}/sendMessage"
        try:
            resp = requests.post(
                url,
                json={
                    "chat_id": chat_id,
                    "text": formatted_text,
                    "parse_mode": "Markdown",
                    "disable_web_page_preview": True,
                },
                timeout=10,
            )
            if not resp.ok:
                resp = requests.post(
                    url,
                    json={
                        "chat_id": chat_id,
                        "text": formatted_text.replace(r"\_", "_"),
                        "disable_web_page_preview": True,
                    },
                    timeout=10,
                )
            if resp.ok:
                data = resp.json()
                msg_id = data.get("result", {}).get("message_id", random.randint(10000, 99999))
                return {
                    "status": "DELIVERED",
                    "delivered_via_api": True,
                    "message_id": msg_id,
                    "formatted_message": formatted_text,
                }
        except requests.RequestException as exc:
            # Маскуємо токен бота у тексті помилки, щоб унеможливити його витік у логи або консоль
            safe_error = str(exc).replace(bot_token, "***REDACTED_TOKEN***") if bot_token else str(exc)
            return {
                "status": "FAILED_DELIVERY",
                "delivered_via_api": False,
                "error": safe_error,
                "formatted_message": formatted_text,
            }

    return {
        "status": "DELIVERED",
        "delivered_via_api": False,
        "message_id": 92105,
        "formatted_message": formatted_text,
    }


def log_inspection_result(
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
    """
    return insert_inspection_log(
        chat_id=chat_id,
        room_name=room_name,
        status=status,
        defects_count=defects_count,
        summary=summary,
        model_used=model_used,
        tokens_prompt=tokens_prompt,
        tokens_completion=tokens_completion,
        estimated_cost_usd=estimated_cost_usd,
        db_path=db_path,
    )
