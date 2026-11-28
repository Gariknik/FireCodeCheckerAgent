import re
from typing import List, Optional, Tuple
from pydantic import BaseModel, Field, field_validator


def parse_clause_and_doc(raw_dbn_code: str) -> Tuple[str, str]:
    """
    Розділяє рядок коду норми (наприклад, 'ДБН В.1.1-7:2016 п. 7.2.5' або
    'ДБН В.2.5-56:2014 Пункт 11.3.1.4 (стор. 31-45)') на:
    (номер_пункту, назва_документа_ДБН_або_ДСТУ).
    Результат використовується у шаблоні: 'Пункт {clause} {doc_code}'.
    """
    cleaned = re.sub(r"\s*#\d+$", "", raw_dbn_code.strip())
    cleaned = re.sub(r"\s*\(стор\.\s*[\d\-]+\)", "", cleaned).strip()

    m = re.match(
        r"^(ДБН\s+[^\s]+|ДСТУ(?:\s+CEN/TS|\s+EN)?\s+[^\s]+)\s+(?:п\.|пункт|Пункт|Таблиця|таблиця|Розділ)?\s*(.+)$",
        cleaned,
        flags=re.IGNORECASE,
    )
    if m:
        doc_code = m.group(1).strip()
        clause = m.group(2).strip()
        clause = re.sub(r"^(?:п\.|пункт)\s*", "", clause, flags=re.IGNORECASE).strip()
        return clause, doc_code

    return "загальний", cleaned


class BuildingRoomInput(BaseModel):
    room_name: str = Field(min_length=1, description="Назва приміщення або об'єкта")
    category: Optional[str] = Field(default=None, description="Категорія вибухопожежної небезпеки (А, Б, В, Г, Д)")
    area_sqm: float = Field(gt=0, description="Площа приміщення в м²")
    height_m: Optional[float] = Field(default=None, gt=0, description="Висота стелі в м")
    occupancy: Optional[int] = Field(default=None, ge=0, description="Кількість людей в приміщенні")
    doors_count: Optional[int] = Field(default=None, ge=0, description="Кількість дверей")
    door_height_m: Optional[float] = Field(default=None, gt=0, description="Висота дверей у м")
    door_width_m: Optional[float] = Field(default=None, gt=0, description="Ширина дверей у м")
    door_opening: Optional[str] = Field(default=None, description="Напрямок відчинення дверей (назовні/всередину)")
    wall_finish: Optional[str] = Field(default=None, description="Матеріал оздоблення стін або група горючості (Г1-Г4)")
    evac_distance_m: Optional[float] = Field(default=None, ge=0, description="Фактична відстань евакуації в м")
    sps_installed: Optional[bool] = Field(default=None, description="Наявність системи пожежної сигналізації (СПС) за ДБН В.2.5-56:2014")
    aspg_installed: Optional[bool] = Field(default=None, description="Наявність автоматичної системи пожежогасіння (АСПГ) за ДБН В.2.5-56:2014")
    fire_distance_m: Optional[float] = Field(default=None, ge=0, description="Протипожежна відстань (розрив) між будинками в м за ДБН Б.2.2-12:2019")
    fire_road_width_m: Optional[float] = Field(default=None, gt=0, description="Ширина пожежного проїзду в м за ДБН Б.2.2-12:2019")

    @field_validator("category")
    @classmethod
    def validate_category(cls, v: Optional[str]) -> Optional[str]:
        if v is None:
            return None
        cat_map = {"A": "А", "B": "Б", "V": "В", "G": "Г", "D": "Д"}
        cleaned = cat_map.get(v.strip().upper(), v.strip().upper())
        if cleaned not in {"А", "Б", "В", "Г", "Д"}:
            raise ValueError("Категорія має бути однією з: А, Б, В, Г, Д")
        return cleaned


class DefectItem(BaseModel):
    parameter: str = Field(description="Параметр, у якому виявлено відхилення")
    actual_value: str = Field(description="Фактичне значення з опису приміщення")
    required_value: str = Field(description="Нормативна вимога ДБН")
    dbn_code: str = Field(description="Код пункту ДБН")
    source_url: str = Field(description="Посилання на відкрите джерело ДБН")


class FireSafetyReportOutput(BaseModel):
    room_name: str
    status: str = Field(pattern="^(PASSED|FAILED)$")
    defects_count: int = Field(ge=0)
    summary_text: str
    defects: List[DefectItem] = Field(default_factory=list)
    verified_sources: List[str] = Field(default_factory=list)
    user_name: Optional[str] = Field(default=None, description="Ім'я користувача з пам'яті діалогу")

    def format_telegram_message(self) -> str:
        """Формує повідомлення для Telegram строго за шаблонами System Prompt."""
        def _safe_md_source(url: str) -> str:
            return url.replace("_", r"\_")

        user_greeting = f"👤 Користувач: {self.user_name}\n" if self.user_name else ""

        if self.status == "PASSED":
            sources_list = [_safe_md_source(s) for s in self.verified_sources]
            sources_str = ", ".join(sources_list) if sources_list else "e-construction.gov.ua"
            return (
                f"🟢 РЕЗУЛЬТАТ НОРМАТИВНОГО АУДИТУ ДБН В.1.1-7:2016\n"
                f"{user_greeting}"
                f"Приміщення: {self.room_name}\n"
                f"Статус: ВІДПОВІДАЄ НОРМАМ\n\n"
                f"ℹ️ Усі перевірені характеристики відповідають вимогам ДБН.\n\n"
                f"🔗 Джерело: {sources_str}"
            )
        else:
            defects_lines = []
            for idx, d in enumerate(self.defects, start=1):
                clause, doc_code = parse_clause_and_doc(d.dbn_code)
                defects_lines.append(
                    f"{idx}. {d.parameter}: Фактично {d.actual_value} (Вимога: {d.required_value}).\n"
                    f"   Норма: Пункт {clause} {doc_code}\n"
                    f"   Посилання: [{d.dbn_code}]({d.source_url})"
                )
            defects_block = "\n".join(defects_lines)
            sources_block = "\n".join(f"- {_safe_md_source(src)}" for src in self.verified_sources)
            return (
                f"🔴 РЕЗУЛЬТАТ НОРМАТИВНОГО АУДИТУ ДБН В.1.1-7:2016\n"
                f"{user_greeting}"
                f"Приміщення: {self.room_name}\n"
                f"Статус: ВИЯВЛЕНО ВІДХИЛЕННЯ ({self.defects_count})\n\n"
                f"❌ Перелік порушень:\n"
                f"{defects_block}\n\n"
                f"🔗 Перевірені джерела:\n"
                f"{sources_block}"
            )


class NormativeCitationItem(BaseModel):
    clause: str = Field(description="Номер пункту (наприклад, 7.2.5 або 11.3.1.4)")
    doc_code: str = Field(description="Шифр документа (наприклад, ДБН В.1.1-7:2016 або ДБН В.2.5-56:2014)")
    rule_text: str = Field(description="Зміст нормативної вимоги")
    source_url: str = Field(description="Перевірене посилання на документ")


class NormativeConsultationOutput(BaseModel):
    """Сувора Pydantic-схема шаблонної відповіді на довільне запитання користувача за нормами ДБН/ДСТУ."""
    question: str
    short_answer: str
    citations: List[NormativeCitationItem] = Field(default_factory=list)
    user_name: Optional[str] = None
    active_room_name: Optional[str] = None
    active_room_area: Optional[float] = None

    def format_telegram_message(self) -> str:
        """
        Формує відповідь на довільне запитання строго за шаблоном із посиланням на норми:
        'Пункт {clause} {doc_code}'.
        """
        def _escape_md_body(text: str) -> str:
            # Екрануємо спецсимволи Markdown всередині цитат OCR, щоб формули типу M_min або *примітка* не ламали парсер Telegram
            return text.replace("_", r"\_").replace("*", "")

        user_line = f"👤 Користувач: {self.user_name}\n" if self.user_name else ""
        citations_lines = []
        for idx, c in enumerate(self.citations, start=1):
            safe_rule = _escape_md_body(c.rule_text)
            citations_lines.append(
                f"{idx}. **Пункт {c.clause} {c.doc_code}**:\n"
                f"   «{safe_rule}»\n"
                f"   🔗 Посилання: [Пункт {c.clause} {c.doc_code}]({c.source_url})"
            )
        citations_block = "\n\n".join(citations_lines)

        room_footer = ""
        if self.active_room_name:
            area_str = f" (площа {self.active_room_area:g} м²)" if self.active_room_area else ""
            safe_room = _escape_md_body(self.active_room_name)
            room_footer = (
                f"\n\n💡 _Об'єкт у пам'яті діалогу: «{safe_room}»{area_str}._"
            )

        safe_q = _escape_md_body(self.question)
        return (
            f"📘 **НОРМАТИВНА ДОВІДКА ЗА ДБН / ДСТУ**\n"
            f"{user_line}"
            f"❓ **Запитання:** _{safe_q}_\n\n"
            f"✅ **Відповідь:**\n{self.short_answer}\n\n"
            f"📑 **Нормативні посилання:**\n"
            f"{citations_block}"
            f"{room_footer}"
        )
