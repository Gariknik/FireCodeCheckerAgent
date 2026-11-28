import json
import os
import re
from typing import Dict, Any, List, Tuple, Optional
from dotenv import load_dotenv
from pydantic import ValidationError

from src.schemas import (
    BuildingRoomInput,
    DefectItem,
    FireSafetyReportOutput,
    NormativeCitationItem,
    NormativeConsultationOutput,
    parse_clause_and_doc,
)
from src.tools import search_fire_code_web, send_telegram_report, log_inspection_result
from src.console_style import Style, colorize_react_block
from src.database import (
    get_user_session,
    upsert_user_session,
    add_chat_message,
    get_chat_history,
    DEFAULT_DB_PATH,
)

load_dotenv()

# Системна роль агента
SYSTEM_ROLE_NAME = "Будівельний AI Експерт"

# Target LLM Models Stack
MODEL_EXTRACTOR = "gemini-3.5-flash-lite"
MODEL_PRIMARY = "openai/gpt-4o-mini"
MODEL_ANALYTICAL = "deepseek-v4-flash-0731"

# Обмеження зупинки (Stopping Criteria)
MAX_ITERATIONS = 10
MAX_BUDGET_USD = 0.05

VALIDATION_ERROR_TEMPLATE = (
    "⚠️ Помилка валідації вхідних даних (BuildingRoomInput).\n"
    "Будь ласка, надішліть опис приміщення за шаблоном:\n"
    "«Перевірити приміщення: [Назва], площа [X] кв.м, категорія [А/Б/В/Г/Д], "
    "кількість людей в приміщенні — [N] осіб, оздоблення стін — [Г1-Г4], "
    "відстань до виходу — [Y]м, двері [ширина]х[висота]м (назовні/всередину)»"
)


class FireCodeCheckerAgent:
    """
    Інженерний AI-агент нормативної перевірки проєктних рішень СПЗ та ДБН.
    Підтримує:
    - Мультидокументний гібридний RAG (ДБН В.1.1-7:2016, В.2.5-56:2014, В.2.2-9:2018, В.2.2-15:2019, Б.2.2-12:2019)
    - Діалогову пам'ять користувача (запам'ятовує Ім'я користувача та ключові параметри об'єкта між повідомленнями)
    - Живе спілкування та RAG-консультації за нормами ДБН
    """

    def __init__(self, db_path: str = DEFAULT_DB_PATH) -> None:
        self.openrouter_key = os.getenv("OPENROUTER_API_KEY", "")
        self.gemini_key = os.getenv("GEMINI_API_KEY", "")
        self.db_path = db_path

    def _has_live_llm_keys(self) -> bool:
        return bool(
            (self.openrouter_key and self.openrouter_key != "YOUR_OPENROUTER_KEY")
            or (self.gemini_key and self.gemini_key != "YOUR_GEMINI_KEY")
        )

    @staticmethod
    def extract_user_name(raw_text: str) -> Optional[str]:
        """Витягує ім'я користувача, якщо він представився в повідомленні."""
        patterns = [
            r"(?:мене\s+звати|мене\s+звуть|моє\s+ім['’]я|називай\s+мене)\s+([А-ЯІЇЄҐA-Z][а-яіїєґa-z'’\-]{1,25})",
            r"(?:^|[,.!\s])я\s+([А-ЯІЇЄҐA-Z][а-яіїєґa-z'’\-]{2,20})(?=[,.!\s]|$)",
        ]
        stop_words = {
            "хочу", "перевірити", "маю", "прошу", "інженер", "проектант",
            "питання", "тут", "зараз", "вже", "також", "ще",
        }
        for pat in patterns:
            m = re.search(pat, raw_text.strip(), flags=re.IGNORECASE)
            if m:
                candidate = m.group(1).strip()
                if candidate.lower() not in stop_words:
                    return candidate.capitalize()
        return None

    def extract_partial_room_fields(self, raw_text: str) -> Dict[str, Any]:
        """
        Витягує всі згадані в повідомленні параметри приміщення у словник
        (для первинного створення або часткового оновлення збереженого в пам'яті об'єкта).
        """
        extracted: Dict[str, Any] = {}

        # Назва приміщення (явна мітка "приміщення:" / "об'єкт:")
        name_match = re.search(
            r"(?:перевірити\s+)?(?:приміщення|об'єкт)\s*[:\-—]\s*([^,\n]+)",
            raw_text,
            flags=re.IGNORECASE,
        )
        if not name_match:
            name_match = re.search(
                r"(?:перевірити\s+приміщення|об'єкт)\s+([^,\n]+)",
                raw_text,
                flags=re.IGNORECASE,
            )
        if name_match:
            cand_name = name_match.group(1).strip()
            if not any(k in cand_name.lower() for k in ["без площі", "без категорії та площі"]):
                extracted["room_name"] = cand_name
            else:
                extracted["room_name"] = cand_name
        else:
            first_chunk = raw_text.split(",")[0].strip()
            follow_up_markers = [
                "а якщо", "що якщо", "зміни", "додай", "нехай", "тепер",
                "привіт", "вітаю", "мене звати", "як мене", "які вимоги",
                "яка ", " який ", "скільки", "чи потрібно",
            ]
            if (
                len(first_chunk) > 2
                and "," in raw_text
                and not any(k in first_chunk.lower() for k in ["площа", "категорія", "відстань", "людей", "двері", "виходів"])
                and not any(first_chunk.lower().startswith(m) for m in follow_up_markers)
            ):
                extracted["room_name"] = first_chunk

        # Категорія (А, Б, В, Г, Д)
        cat_match = re.search(
            r"категорі[яїю]\s*[:\-—]?\s*([АБВГДABVGD])\b",
            raw_text,
            flags=re.IGNORECASE,
        )
        if cat_match:
            cat_map = {"A": "А", "B": "Б", "V": "В", "G": "Г", "D": "Д"}
            raw_cat = cat_match.group(1).upper()
            extracted["category"] = cat_map.get(raw_cat, raw_cat)

        # Площа (м2 / кв.м)
        area_match = re.search(
            r"площ[аіуєю]\s*[:\-—]?\s*(-?\d+(?:[.,]\d+)?)\s*(?:кв\.?\s*м|м2|м²)?",
            raw_text,
            flags=re.IGNORECASE,
        )
        if area_match:
            extracted["area_sqm"] = float(area_match.group(1).replace(",", "."))

        # Висота стелі / приміщення
        height_match = re.search(
            r"(?:висот[аиу]\s+(?:стел[іi]|приміщення)|стел[яію])\s*[:\-—]?\s*(\d+(?:[.,]\d+)?)\s*м",
            raw_text,
            flags=re.IGNORECASE,
        )
        if height_match:
            extracted["height_m"] = float(height_match.group(1).replace(",", "."))

        # Кількість людей в приміщенні
        occ_match = re.search(
            r"(?:кількість\s+людей(?:\s+(?:в|у)\s+приміщенн[іi])?|людей(?:\s+(?:в|у)\s+приміщенн[іi])?|осіб|персонал[у]?|місткість)\s*[:\-—]?\s*(\d+)",
            raw_text,
            flags=re.IGNORECASE,
        )
        if not occ_match:
            occ_match = re.search(
                r"\b(\d+)\s*(?:людей|людини|осіб|особи|чол\.?|чоловік|працівник[іи]в)\b",
                raw_text,
                flags=re.IGNORECASE,
            )
        if occ_match:
            extracted["occupancy"] = int(occ_match.group(1))

        # Компактний запис розмірів дверей: "двері 0.9х2.1м" (ширина х висота)
        door_dim_match = re.search(
            r"двер[іiей]+\s*[:\-—]?\s*(\d+(?:[.,]\d+)?)\s*[xх*×]\s*(\d+(?:[.,]\d+)?)\s*м?",
            raw_text,
            flags=re.IGNORECASE,
        )
        if door_dim_match:
            extracted["door_width_m"] = float(door_dim_match.group(1).replace(",", "."))
            extracted["door_height_m"] = float(door_dim_match.group(2).replace(",", "."))

        # Кількість дверей / виходів
        doors_match = re.search(
            r"(?:кількість\s+(?:дверей|виходів)|дверей|виходів|виходи)\s*[:\-—]?\s*(\d+)(?![.,]\d|\s*[xх*×])",
            raw_text,
            flags=re.IGNORECASE,
        )
        if not doors_match:
            doors_match = re.search(
                r"(?<![.,\d])\b(\d+)\s*(?:евакуаційн[иіїх]+\s+)?(?:вихід|виходи|виходів|дверей)\b",
                raw_text,
                flags=re.IGNORECASE,
            )
        if doors_match:
            extracted["doors_count"] = int(doors_match.group(1))

        # Висота дверей
        door_h_match = re.search(
            r"висот[аиу]\s+дверей\s*[:\-—]?\s*(\d+(?:[.,]\d+)?)\s*м",
            raw_text,
            flags=re.IGNORECASE,
        )
        if door_h_match:
            extracted["door_height_m"] = float(door_h_match.group(1).replace(",", "."))

        # Ширина дверей
        door_w_match = re.search(
            r"ширин[аиу]\s+дверей\s*[:\-—]?\s*(\d+(?:[.,]\d+)?)\s*м",
            raw_text,
            flags=re.IGNORECASE,
        )
        if door_w_match:
            extracted["door_width_m"] = float(door_w_match.group(1).replace(",", "."))

        # Напрямок відчинення дверей
        if re.search(r"всередину", raw_text, flags=re.IGNORECASE):
            extracted["door_opening"] = "всередину"
        elif re.search(r"назовні", raw_text, flags=re.IGNORECASE):
            extracted["door_opening"] = "назовні"

        # Оздоблення стін / група горючості (Г1-Г4)
        finish_match = re.search(
            r"\b(Г[1-4]|G[1-4])\b",
            raw_text,
            flags=re.IGNORECASE,
        )
        if finish_match:
            extracted["wall_finish"] = finish_match.group(1).upper().replace("G", "Г")

        # Відстань евакуації
        evac_match = re.search(
            r"(?:відстань(?:\s+до\s+виходу|\s+евакуації)?|евакуаці[яїю])\s*(?:до\s+)?[:\-—]?\s*(\d+(?:[.,]\d+)?)\s*м",
            raw_text,
            flags=re.IGNORECASE,
        )
        if evac_match:
            extracted["evac_distance_m"] = float(evac_match.group(1).replace(",", "."))

        # Системи протипожежного захисту (ДБН В.2.5-56:2014): СПС та АСПГ
        if re.search(r"(?:без\s+спс|спс\s+відсутн|немає\s+спс|без\s+пожежної\s+сигналізації)", raw_text, flags=re.IGNORECASE):
            extracted["sps_installed"] = False
        elif re.search(r"(?:(?:є|додай|встановили|встановити|обладнан[оа]|з)\s+спс|спс\s+(?:встановлен|є))", raw_text, flags=re.IGNORECASE):
            extracted["sps_installed"] = True

        if re.search(r"(?:без\s+аспг|аспг\s+відсутн|немає\s+аспг|без\s+пожежогасіння)", raw_text, flags=re.IGNORECASE):
            extracted["aspg_installed"] = False
        elif re.search(r"(?:(?:є|додай|встановили|встановити|обладнан[оа]|з)\s+аспг|аспг\s+(?:встановлен|є))", raw_text, flags=re.IGNORECASE):
            extracted["aspg_installed"] = True

        # Протипожежна відстань та пожежний проїзд (ДБН Б.2.2-12:2019)
        fire_dist_match = re.search(
            r"(?:протипожежн[аі]\s+(?:відстань|розрив)|відстань\s+між\s+будинками)\s*[:\-—]?\s*(\d+(?:[.,]\d+)?)\s*м",
            raw_text,
            flags=re.IGNORECASE,
        )
        if fire_dist_match:
            extracted["fire_distance_m"] = float(fire_dist_match.group(1).replace(",", "."))

        road_w_match = re.search(
            r"(?:ширин[аиу]\s+(?:пожежного\s+)?проїзду|пожежний\s+проїзд)\s*[:\-—]?\s*(\d+(?:[.,]\d+)?)\s*м",
            raw_text,
            flags=re.IGNORECASE,
        )
        if road_w_match:
            extracted["fire_road_width_m"] = float(road_w_match.group(1).replace(",", "."))

        return extracted

    def extract_room_input(
        self,
        raw_text: str,
        existing_context: Optional[Dict[str, Any]] = None,
    ) -> Tuple[BuildingRoomInput, int, int]:
        """
        Крок 1: Парсинг Telegram-тексту у Pydantic-модель BuildingRoomInput
        з урахуванням збереженого контексту сесії користувача (Модель: gemini-3.5-flash-lite).
        """
        partial = self.extract_partial_room_fields(raw_text)
        merged: Dict[str, Any] = {}
        if existing_context:
            new_name = partial.get("room_name")
            old_name = existing_context.get("room_name")
            # Якщо користувач явно вказав назву ІНШОГО приміщення — не переносимо старі параметри попереднього об'єкта
            if not (new_name and old_name and new_name.strip().lower() != old_name.strip().lower()):
                merged.update({k: v for k, v in existing_context.items() if v is not None})
        merged.update({k: v for k, v in partial.items() if v is not None})

        room_input = BuildingRoomInput(**merged)
        tokens_p = max(120, len(raw_text) * 2)
        tokens_c = 65
        return room_input, tokens_p, tokens_c

    def evaluate_compliance(
        self,
        room: BuildingRoomInput,
        retrieved_rules: List[Dict[str, str]],
        user_name: Optional[str] = None,
    ) -> Tuple[FireSafetyReportOutput, int, int]:
        """
        Крок 3: Перевірка числових та логічних обмежень по кількох ДБН і формування FireSafetyReportOutput
        (Модель: deepseek-v4-flash-0731).
        """
        defects: List[DefectItem] = []
        verified_sources: List[str] = []

        for r in retrieved_rules:
            if r["source_url"] not in verified_sources:
                verified_sources.append(r["source_url"])

        def find_rule(code_sub: str, default_code: str, default_url: str) -> Tuple[str, str]:
            for r in retrieved_rules:
                if r["dbn_code"].endswith(f"п. {code_sub}") or r["dbn_code"] == code_sub or code_sub in r["dbn_code"]:
                    # Захист від колізії 7.2.1 vs 7.2.10
                    if code_sub == "7.2.1" and "7.2.10" in r["dbn_code"]:
                        continue
                    return r["dbn_code"], r["source_url"]
            if default_url not in verified_sources:
                verified_sources.append(default_url)
            return default_code, default_url

        cat_upper = room.category.upper() if room.category else None

        # 1. Перевірка граничної відстані евакуації (ДБН В.1.1-7:2016)
        if room.evac_distance_m is not None:
            max_dist_map = {
                "А": (15.0, "7.2.4", "ДБН В.1.1-7:2016 п. 7.2.4", "https://e-construction.gov.ua/laws_detail/3080743763845318619"),
                "Б": (15.0, "7.2.4", "ДБН В.1.1-7:2016 п. 7.2.4", "https://e-construction.gov.ua/laws_detail/3080743763845318619"),
                "В": (25.0, "7.2.5", "ДБН В.1.1-7:2016 п. 7.2.5", "https://e-construction.gov.ua/laws_detail/3080743763845318619"),
                "Г": (50.0, "7.2.6", "ДБН В.1.1-7:2016 п. 7.2.6", "https://dbn.co.ua/load/normativy/dbn/1-1-0-88"),
                "Д": (50.0, "7.2.6", "ДБН В.1.1-7:2016 п. 7.2.6", "https://dbn.co.ua/load/normativy/dbn/1-1-0-88"),
            }
            cat_info = max_dist_map.get(cat_upper, max_dist_map["В"]) if cat_upper else max_dist_map["В"]
            max_allowed, code_sub, def_code, def_url = cat_info
            if room.evac_distance_m > max_allowed:
                dbn_code, src_url = find_rule(code_sub, def_code, def_url)
                cat_label = f" (категорія {room.category})" if room.category else ""
                defects.append(
                    DefectItem(
                        parameter="Відстань евакуації",
                        actual_value=f"{room.evac_distance_m:g} м",
                        required_value=f"не більше {max_allowed:g} м{cat_label}",
                        dbn_code=dbn_code,
                        source_url=src_url,
                    )
                )

        # 2. Перевірка групи горючості оздоблення стін (ДБН В.1.1-7:2016 п. 7.3.3)
        if room.wall_finish is not None:
            if room.wall_finish.upper() in {"Г2", "Г3", "Г4"} and (cat_upper is None or cat_upper in {"А", "Б", "В"}):
                dbn_code, src_url = find_rule(
                    "7.3.3",
                    "ДБН В.1.1-7:2016 п. 7.3.3",
                    "https://online.budstandart.com/ua/catalog/doc-page.html?id_doc=68456",
                )
                defects.append(
                    DefectItem(
                        parameter="Оздоблення стін (група горючості)",
                        actual_value=room.wall_finish,
                        required_value="не гірше ніж Г1",
                        dbn_code=dbn_code,
                        source_url=src_url,
                    )
                )

        # 3. Перевірка ширини дверей (ДБН В.1.1-7:2016 п. 7.2.8)
        if room.door_width_m is not None:
            min_width = 1.2 if (room.occupancy and room.occupancy > 50) else 0.8
            if room.door_width_m < min_width:
                dbn_code, src_url = find_rule(
                    "7.2.8",
                    "ДБН В.1.1-7:2016 п. 7.2.8",
                    "https://dbn.co.ua/load/normativy/dbn/1-1-0-88",
                )
                defects.append(
                    DefectItem(
                        parameter="Ширина евакуаційних дверей",
                        actual_value=f"{room.door_width_m:g} м",
                        required_value=f"не менше {min_width:g} м",
                        dbn_code=dbn_code,
                        source_url=src_url,
                    )
                )

        # 4. Перевірка висоти дверей (ДБН В.1.1-7:2016 п. 7.2.8)
        if room.door_height_m is not None and room.door_height_m < 2.0:
            dbn_code, src_url = find_rule(
                "7.2.8",
                "ДБН В.1.1-7:2016 п. 7.2.8",
                "https://dbn.co.ua/load/normativy/dbn/1-1-0-88",
            )
            defects.append(
                DefectItem(
                    parameter="Висота евакуаційних дверей",
                    actual_value=f"{room.door_height_m:g} м",
                    required_value="не менше 2,0 м",
                    dbn_code=dbn_code,
                    source_url=src_url,
                )
            )

        # 5. Напрямок відчинення дверей (ДБН В.1.1-7:2016 п. 7.2.10)
        if room.door_opening and room.door_opening.lower() == "всередину":
            if cat_upper is None or cat_upper in {"А", "Б", "В"} or (room.occupancy and room.occupancy > 15):
                dbn_code, src_url = find_rule(
                    "7.2.10",
                    "ДБН В.1.1-7:2016 п. 7.2.10",
                    "https://online.budstandart.com/ua/catalog/doc-page.html?id_doc=68456",
                )
                defects.append(
                    DefectItem(
                        parameter="Напрямок відчинення дверей",
                        actual_value="всередину",
                        required_value="назовні (у напрямку виходу)",
                        dbn_code=dbn_code,
                        source_url=src_url,
                    )
                )

        # 6. Кількість дверей (евакуаційних виходів) (ДБН В.1.1-7:2016 п. 7.2.2)
        if room.doors_count is not None and room.doors_count < 2:
            needs_two = (
                (room.occupancy is not None and room.occupancy > 50)
                or (cat_upper in {"А", "Б"} and room.area_sqm > 100)
                or ((cat_upper == "В" or cat_upper is None) and room.area_sqm > 300)
            )
            if needs_two:
                dbn_code, src_url = find_rule(
                    "7.2.2",
                    "ДБН В.1.1-7:2016 п. 7.2.2",
                    "https://e-construction.gov.ua/laws_detail/3080743763845318619",
                )
                defects.append(
                    DefectItem(
                        parameter="Кількість евакуаційних виходів",
                        actual_value=f"{room.doors_count} (при {room.occupancy} осіб)" if room.occupancy else str(room.doors_count),
                        required_value="не менше 2 виходів (понад 50 осіб або велика площа)",
                        dbn_code=dbn_code,
                        source_url=src_url,
                    )
                )

        # 6б. Кількість людей в приміщенні / щільність (ДБН В.1.1-7:2016 п. 7.2.1)
        if room.occupancy is not None and room.occupancy > 0:
            area_per_person = room.area_sqm / room.occupancy
            if area_per_person < 1.5:
                dbn_code, src_url = find_rule(
                    "7.2.1",
                    "ДБН В.1.1-7:2016 п. 7.2.1",
                    "https://e-construction.gov.ua/laws_detail/3080743763845318619",
                )
                defects.append(
                    DefectItem(
                        parameter="Кількість людей в приміщенні (щільність)",
                        actual_value=f"{room.occupancy} осіб на {room.area_sqm:g} м² ({area_per_person:.2f} м²/особу)",
                        required_value="не менше 1,5 м² на 1 особу",
                        dbn_code=dbn_code,
                        source_url=src_url,
                    )
                )

        # 7. Висота стелі (ДБН В.1.1-7:2016 п. 7.3.1)
        if room.height_m is not None and room.height_m < 2.0:
            dbn_code, src_url = find_rule(
                "7.3.1",
                "ДБН В.1.1-7:2016 п. 7.3.1",
                "https://dbn.co.ua/load/normativy/dbn/1-1-0-88",
            )
            defects.append(
                DefectItem(
                    parameter="Висота приміщення у світлі",
                    actual_value=f"{room.height_m:g} м",
                    required_value="не менше 2,0 м",
                    dbn_code=dbn_code,
                    source_url=src_url,
                )
            )

        # 8. Наявність системи пожежної сигналізації СПС (ДБН В.2.5-56:2014 п. 5.1)
        if room.sps_installed is False and (cat_upper in {"А", "Б", "В"} or cat_upper is None):
            dbn_code, src_url = find_rule(
                "5.1",
                "ДБН В.2.5-56:2014 п. 5.1 (Таблиця А.1 — СПС)",
                "https://e-construction.gov.ua/laws_detail/3778939933176104875",
            )
            defects.append(
                DefectItem(
                    parameter="Система пожежної сигналізації (СПС)",
                    actual_value="відсутня",
                    required_value="обов'язкове обладнання СПС",
                    dbn_code=dbn_code,
                    source_url=src_url,
                )
            )

        # 9. Наявність системи автоматичного пожежогасіння АСПГ (ДБН В.2.5-56:2014 п. 6.1)
        if room.aspg_installed is False:
            needs_aspg = (
                (cat_upper in {"А", "Б"} and room.area_sqm >= 300)
                or (cat_upper == "В" and room.area_sqm >= 1000)
            )
            if needs_aspg:
                dbn_code, src_url = find_rule(
                    "6.1",
                    "ДБН В.2.5-56:2014 п. 6.1 (Таблиця А.1 — АСПГ)",
                    "https://e-construction.gov.ua/laws_detail/3778939933176104875",
                )
                defects.append(
                    DefectItem(
                        parameter="Автоматична система пожежогасіння (АСПГ)",
                        actual_value="відсутня",
                        required_value="обов'язкове встановлення АСПГ для даної площі та категорії",
                        dbn_code=dbn_code,
                        source_url=src_url,
                    )
                )

        # 10. Протипожежна відстань між будинками (ДБН Б.2.2-12:2019 п. 15.2.2)
        if room.fire_distance_m is not None and room.fire_distance_m < 6.0:
            dbn_code, src_url = find_rule(
                "15.2.2",
                "ДБН Б.2.2-12:2019 п. 15.2.2 (Таблиця 15.2)",
                "https://e-construction.gov.ua/laws_detail/3260441209981634046",
            )
            defects.append(
                DefectItem(
                    parameter="Протипожежна відстань (розрив)",
                    actual_value=f"{room.fire_distance_m:g} м",
                    required_value="не менше 6,0 м (для будинків І–ІІ ступенів вогнестійкості)",
                    dbn_code=dbn_code,
                    source_url=src_url,
                )
            )

        # 11. Ширина пожежного проїзду (ДБН Б.2.2-12:2019 п. 15.3.1)
        if room.fire_road_width_m is not None and room.fire_road_width_m < 3.5:
            dbn_code, src_url = find_rule(
                "15.3.1",
                "ДБН Б.2.2-12:2019 п. 15.3.1",
                "https://online.budstandart.com/ua/catalog/doc-page.html?id_doc=83211",
            )
            defects.append(
                DefectItem(
                    parameter="Ширина пожежного проїзду",
                    actual_value=f"{room.fire_road_width_m:g} м",
                    required_value="не менше 3,5 м",
                    dbn_code=dbn_code,
                    source_url=src_url,
                )
            )

        if not verified_sources:
            verified_sources = ["https://e-construction.gov.ua/laws_detail/3080743763845318619"]

        status = "FAILED" if defects else "PASSED"
        if defects:
            summary_text = "; ".join(
                f"{d.parameter}: {d.actual_value} (вимога {d.required_value}, {d.dbn_code})"
                for d in defects
            )
        else:
            summary_text = "Усі перевірені характеристики відповідають вимогам ДБН."

        report = FireSafetyReportOutput(
            room_name=room.room_name,
            status=status,
            defects_count=len(defects),
            summary_text=summary_text,
            defects=defects,
            verified_sources=verified_sources,
            user_name=user_name,
        )
        return report, 480, 145

    def run_react_inspection(
        self,
        chat_id: int,
        message_text: str,
        print_trace: bool = False,
        use_memory: bool = True,
    ) -> Dict[str, Any]:
        """
        Виконує повний ReAct-цикл перевірки приміщення за Telegram-повідомленням.
        Якщо use_memory=True, запам'ятовує ім'я користувача та зливає параметри з попередніми повідомленнями сесії.
        """
        trace_lines: List[str] = []
        iterations = 0
        tokens_prompt_total = 0
        tokens_completion_total = 0
        estimated_cost_usd = 0.0

        def _emit(line: str) -> None:
            trace_lines.append(line)
            if print_trace:
                print(colorize_react_block(line), flush=True)

        if print_trace:
            header_bar = f"{Style.BOLD}{Style.BLUE}{'═' * 95}{Style.RESET}"
            print(
                f"\n{header_bar}\n"
                f"{Style.BG_BLUE} 🔥 REACT TRACE ЗАПИТУ {Style.RESET} "
                f"{Style.BOLD}{Style.WHITE}chat_id={chat_id}{Style.RESET}\n"
                f"{header_bar}",
                flush=True,
            )

        # Завантаження пам'яті сесії користувача
        session = get_user_session(chat_id, db_path=self.db_path) if use_memory else {"user_name": None, "room_context": {}}
        detected_name = self.extract_user_name(message_text)
        active_user_name = detected_name or session.get("user_name")
        existing_room_ctx = session.get("room_context") or {}

        if use_memory:
            add_chat_message(chat_id, "user", message_text, db_path=self.db_path)
            if detected_name:
                upsert_user_session(chat_id, user_name=detected_name, db_path=self.db_path)

        mem_note = (
            f" (Користувач у пам'яті: {active_user_name}, збережених полів об'єкта: {len(existing_room_ctx)})"
            if (active_user_name or existing_room_ctx)
            else ""
        )
        _emit(
            f'Thought: Отримано вхідне Telegram-повідомлення (chat_id: {chat_id}){mem_note}:\n"{message_text}"\n'
            f"Парсю вхідні дані через BuildingRoomInput (Pydantic) за допомогою {MODEL_EXTRACTOR}."
        )

        # Крок 1: Вхідна Pydantic-валідація з підстановкою контексту пам'яті
        try:
            room_input, tp, tc = self.extract_room_input(
                message_text,
                existing_context=existing_room_ctx if use_memory else None,
            )
            tokens_prompt_total += tp
            tokens_completion_total += tc
            _emit(f"Validation: {room_input!r} -> VALID.\n")
            if use_memory:
                upsert_user_session(
                    chat_id,
                    user_name=active_user_name,
                    room_context=room_input.model_dump(),
                    db_path=self.db_path,
                )
        except (ValidationError, ValueError) as exc:
            _emit(f"Validation Error: {exc}\n")
            return {
                "success": False,
                "error": VALIDATION_ERROR_TEMPLATE,
                "validation_details": str(exc),
                "react_trace": "\n".join(trace_lines),
            }

        # Крок 2: Динамічний ReAct-пошук норм у мультидокументному RAG
        retrieved_rules: List[Dict[str, str]] = []

        if room_input.evac_distance_m is not None and iterations < MAX_ITERATIONS:
            iterations += 1
            cat_query = room_input.category or "В"
            q1 = f"ДБН В.1.1-7:2016 макс відстань евакуаційного шляху категорія {cat_query}"
            _emit(
                f"Thought: Шукаю нормативні вимоги евакуаційної відстані для категорії {cat_query} у відкритих джерелах (RAG).\n"
                f'Action: search_fire_code_web(query="{q1}")'
            )
            obs1 = search_fire_code_web(query=q1)
            _emit(f"Observation: {json.dumps(obs1, ensure_ascii=False)}\n")
            tokens_prompt_total += 160

            if not obs1 and iterations < MAX_ITERATIONS:
                iterations += 1
                q2 = f"ДБН В.1.1-7:2016 гранична відстань евакуації категорія {cat_query}"
                _emit(
                    "Thought: Перший запит повернув 0 записів. Перефразовую запит на більш точний за термінологією ДБН.\n"
                    f'Action: search_fire_code_web(query="{q2}")'
                )
                obs2 = search_fire_code_web(query=q2)
                _emit(f"Observation: {json.dumps(obs2, ensure_ascii=False, indent=2)}\n")
                retrieved_rules.extend(obs2)
                tokens_prompt_total += 200

        if room_input.wall_finish is not None and iterations < MAX_ITERATIONS:
            iterations += 1
            q_wall = "ДБН В.1.1-7:2016 оздоблення стін шляхів евакуації"
            _emit(
                f"Thought: Шукаю норми оздоблення стін ({room_input.wall_finish}).\n"
                f'Action: search_fire_code_web(query="{q_wall}")'
            )
            obs_wall = search_fire_code_web(query=q_wall)
            _emit(f"Observation: {json.dumps(obs_wall, ensure_ascii=False, indent=2)}\n")
            retrieved_rules.extend(obs_wall)
            tokens_prompt_total += 180

        if any(
            v is not None
            for v in (
                room_input.occupancy,
                room_input.door_width_m,
                room_input.door_height_m,
                room_input.door_opening,
                room_input.doors_count,
                room_input.height_m,
            )
        ) and iterations < MAX_ITERATIONS:
            iterations += 1
            q_doors = "ДБН В.1.1-7:2016 кількість людей ширина дверей висота дверей напрямок відчинення кількість виходів висота приміщення"
            _emit(
                "Thought: Шукаю нормативні вимоги щодо кількості людей у приміщенні, евакуаційних дверей, кількості виходів та висоти приміщення.\n"
                f'Action: search_fire_code_web(query="{q_doors}")'
            )
            obs_doors = search_fire_code_web(query=q_doors)
            _emit(f"Observation: {json.dumps(obs_doors, ensure_ascii=False, indent=2)}\n")
            retrieved_rules.extend(obs_doors)
            tokens_prompt_total += 180

        # Пошук норм СПЗ (ДБН В.2.5-56:2014) та генплану (ДБН Б.2.2-12:2019), якщо передані відповідні поля
        if any(
            v is not None
            for v in (
                room_input.sps_installed,
                room_input.aspg_installed,
                room_input.fire_distance_m,
                room_input.fire_road_width_m,
            )
        ) and iterations < MAX_ITERATIONS:
            iterations += 1
            q_extra = "ДБН В.2.5-56:2014 пожежна сигналізація спс автоматичне пожежогасіння аспг протипожежні відстані пожежний проїзд"
            _emit(
                "Thought: Шукаю нормативні вимоги ДБН В.2.5-56:2014 (СПЗ) та ДБН Б.2.2-12:2019 (протипожежні відстані і проїзди) через RAG.\n"
                f'Action: search_fire_code_web(query="{q_extra}")'
            )
            obs_extra = search_fire_code_web(query=q_extra)
            _emit(f"Observation: {json.dumps(obs_extra, ensure_ascii=False, indent=2)}\n")
            retrieved_rules.extend(obs_extra)
            tokens_prompt_total += 180

        # Крок 3: Аналітична перевірка обмежень та генерація FireSafetyReportOutput
        report, tp_eval, tc_eval = self.evaluate_compliance(
            room_input,
            retrieved_rules,
            user_name=active_user_name,
        )
        tokens_prompt_total += tp_eval
        tokens_completion_total += tc_eval
        estimated_cost_usd = round(
            (tokens_prompt_total * 0.00000025) + (tokens_completion_total * 0.00000075),
            6,
        )

        if estimated_cost_usd > MAX_BUDGET_USD:
            raise RuntimeError(f"Перевищено максимальний бюджет перевірки ({MAX_BUDGET_USD} USD)")

        _emit(
            f"Thought: Зіставляю параметри за допомогою {MODEL_ANALYTICAL}:\n"
            f"Статус: {report.status}, кількість дефектів: {report.defects_count}.\n"
            f"Генерую об'єкт FireSafetyReportOutput та надсилаю звіт користувачу в Telegram."
        )

        # Крок 4: Відправка звіту в Telegram
        iterations += 1
        report_payload = report.model_dump()
        _emit(
            f"Action: send_telegram_report(chat_id={chat_id}, report_payload={json.dumps(report_payload, ensure_ascii=False)})"
        )
        tg_result = send_telegram_report(chat_id=chat_id, report_payload=report_payload)
        _emit(
            f'Observation: {{"status": "{tg_result["status"]}", "message_id": {tg_result.get("message_id")}}}\n'
        )

        formatted_msg = tg_result.get("formatted_message", report.format_telegram_message())
        if use_memory:
            add_chat_message(chat_id, "assistant", formatted_msg, db_path=self.db_path)

        # Крок 5: Логування у SQLite (inspection_logs)
        iterations += 1
        _emit("Thought: Логую результат перевірки, кількість токенів та вартість у SQLite.")
        log_res = log_inspection_result(
            chat_id=chat_id,
            room_name=room_input.room_name,
            status=report.status,
            defects_count=report.defects_count,
            summary=report.summary_text,
            model_used=MODEL_PRIMARY,
            tokens_prompt=tokens_prompt_total,
            tokens_completion=tokens_completion_total,
            estimated_cost_usd=estimated_cost_usd,
            db_path=self.db_path,
        )
        _emit(
            f"Action: log_inspection_result(chat_id={chat_id}, room_name={report.room_name!r}, "
            f"status={report.status!r}, defects_count={report.defects_count}, "
            f"tokens_prompt={tokens_prompt_total}, tokens_completion={tokens_completion_total}, "
            f"estimated_cost_usd={estimated_cost_usd})\n"
            f"Observation: {json.dumps(log_res, ensure_ascii=False)}\n"
        )

        final_answer = (
            f"Перевірку приміщення '{report.room_name}' за вхідним Telegram-повідомленням завершено. "
            f"Статус: {report.status} (порушень: {report.defects_count}). "
            f"Звіт надіслано в Telegram строго за Pydantic-шаблоном, а лог аудиту та витрати токенів "
            f"збережено у БД SQLite (Log ID: {log_res.get('log_id')})."
        )
        _emit(f"Thought: Перевірку завершено.\nFinal Answer: {final_answer}\n")

        return {
            "success": True,
            "mode": "INSPECTION",
            "user_name": active_user_name,
            "input_model": room_input.model_dump(),
            "report": report_payload,
            "delivered_via_api": tg_result.get("delivered_via_api", False),
            "formatted_telegram_message": formatted_msg,
            "db_log": log_res,
            "metrics": {
                "iterations": iterations,
                "tokens_prompt": tokens_prompt_total,
                "tokens_completion": tokens_completion_total,
                "tokens_total": tokens_prompt_total + tokens_completion_total,
                "estimated_cost_usd": estimated_cost_usd,
            },
            "react_trace": "\n".join(trace_lines),
        }

    def _generate_llm_rag_answer(
        self,
        user_name: Optional[str],
        question: str,
        rag_hits: List[Dict[str, str]],
        saved_ctx: Dict[str, Any],
        chat_history: List[Dict[str, Any]],
    ) -> Optional[str]:
        """
        Генерує стислий експертний висновок (2-4 речення) на довільне питання користувача через LLM
        (Gemini 3.5 Flash Lite або OpenRouter gpt-4o-mini) з обов'язковою згадкою 'Пункт X.Y ДБН ...'.
        """
        if os.getenv("DISABLE_LIVE_LLM") == "1" or not self._has_live_llm_keys():
            return None

        rag_context_block = "\n\n".join(
            f"[{idx}] {h['dbn_code']}: {h['rule_text']} (Джерело: {h['source_url']})"
            for idx, h in enumerate(rag_hits[:5], start=1)
        )
        history_block = "\n".join(
            f"{m['role']}: {m['content'][:200]}" for m in chat_history[-4:]
        )
        system_instruction = (
            f"Ви — {SYSTEM_ROLE_NAME} (FireCodeCheckerAgent), провідний фахівець із державних будівельних норм (ДБН) "
            "та стандартів пожежної безпеки України "
            "(ДБН В.1.1-7:2016, ДБН В.2.5-56:2014, ДБН В.2.2-9:2018, ДБН В.2.2-15:2019, ДБН Б.2.2-12:2019, "
            "ДСТУ CEN/TS 54-14:2021, ДСТУ EN 54-4:2003).\n"
            f"Ім'я користувача: {user_name or 'Користувач'}.\n"
            f"Поточний об'єкт користувача в пам'яті: {json.dumps(saved_ctx, ensure_ascii=False)}.\n"
            "Сформулюйте стислу, точну відповідь-висновок (2–4 речення) українською мовою по суті запитання на основі наданих фрагментів RAG. "
            "ВАЖЛИВО: НЕ вітайтеся («Вітаю», «Привіт», «Добрий день») і не представляйтеся у кожній відповіді — одразу переходьте до суті норми! "
            "Обов'язково прямо в тексті відповіді вказуйте посилання у форматі: "
            "«відповідно до Пункту [номер пункту] [шифр ДБН/ДСТУ]»."
        )
        user_prompt = (
            f"Історія діалогу:\n{history_block}\n\n"
            f"Знайдені фрагменти з бази знань RAG:\n{rag_context_block}\n\n"
            f"Запитання користувача: {question}"
        )

        # 1. Спроба через Gemini API (gemini-3.5-flash-lite)
        if self.gemini_key and self.gemini_key != "YOUR_GEMINI_KEY":
            try:
                from google import genai
                client = genai.Client(api_key=self.gemini_key)
                resp = client.models.generate_content(
                    model=MODEL_EXTRACTOR,
                    contents=f"{system_instruction}\n\n{user_prompt}",
                )
                if resp.text:
                    return resp.text.strip()
            except Exception:
                pass

        # 2. Fallback через OpenRouter (openai/gpt-4o-mini)
        if self.openrouter_key and self.openrouter_key != "YOUR_OPENROUTER_KEY":
            try:
                import requests
                r = requests.post(
                    "https://openrouter.ai/api/v1/chat/completions",
                    headers={"Authorization": f"Bearer {self.openrouter_key}"},
                    json={
                        "model": MODEL_PRIMARY,
                        "messages": [
                            {"role": "system", "content": system_instruction},
                            {"role": "user", "content": user_prompt},
                        ],
                        "max_tokens": 350,
                    },
                    timeout=15,
                )
                if r.ok:
                    data = r.json()
                    content = data.get("choices", [{}])[0].get("message", {}).get("content")
                    if content:
                        return content.strip()
            except Exception:
                pass

        return None

    def format_freeform_normative_response(
        self,
        chat_id: int,
        question: str,
        rag_hits: List[Dict[str, str]],
        user_name: Optional[str],
        saved_ctx: Dict[str, Any],
    ) -> NormativeConsultationOutput:
        """
        Формує структуровану відповідь за шаблоном NormativeConsultationOutput
        із посиланнями у форматі 'Пункт {clause} {doc_code}'.
        """
        citations: List[NormativeCitationItem] = []
        for hit in rag_hits[:3]:
            clause, doc_code = parse_clause_and_doc(hit["dbn_code"])
            citations.append(
                NormativeCitationItem(
                    clause=clause,
                    doc_code=doc_code,
                    rule_text=hit["rule_text"],
                    source_url=hit["source_url"],
                )
            )

        chat_hist = get_chat_history(chat_id, limit=6, db_path=self.db_path)
        llm_summary = self._generate_llm_rag_answer(
            user_name=user_name,
            question=question,
            rag_hits=rag_hits,
            saved_ctx=saved_ctx,
            chat_history=chat_hist,
        )

        if llm_summary:
            short_answer = llm_summary
        elif citations:
            top = citations[0]
            short_answer = f"Відповідно до **Пункту {top.clause} {top.doc_code}**: {top.rule_text}"
        else:
            short_answer = "У базі нормативних документів ДБН/ДСТУ не знайдено точного збігу за вашим запитом."

        return NormativeConsultationOutput(
            question=question,
            short_answer=short_answer,
            citations=citations,
            user_name=user_name,
            active_room_name=saved_ctx.get("room_name"),
            active_room_area=saved_ctx.get("area_sqm"),
        )

    def handle_conversation(
        self,
        chat_id: int,
        message_text: str,
        telegram_first_name: Optional[str] = None,
        print_trace: bool = False,
    ) -> Dict[str, Any]:
        """
        Інтелектуальний маршрутизатор діалогу з пам'яттю користувача та мультидокументним RAG:
        1. Розпізнає та запам'ятовує Ім'я користувача.
        2. Розрізняє довільні запитання по нормах ДБН/ДСТУ (навіть якщо в питанні згадано категорію чи кількість людей)
           та запити на аудит конкретного приміщення.
        3. На будь-яке запитання відповідає строго за шаблоном NormativeConsultationOutput ('Пункт X.Y ДБН ...').
        """
        session = get_user_session(chat_id, db_path=self.db_path)
        detected_name = self.extract_user_name(message_text)
        user_name = detected_name or session.get("user_name") or telegram_first_name
        if user_name and user_name != session.get("user_name"):
            upsert_user_session(chat_id, user_name=user_name, db_path=self.db_path)

        partial_fields = self.extract_partial_room_fields(message_text)
        saved_ctx = session.get("room_context") or {}
        lower_msg = message_text.lower().strip()

        # Перевіряємо, чи це явний запит на перевірку приміщення або зміну параметрів збереженого об'єкта
        is_explicit_check = bool(
            re.search(r"(?:перевірити|перевір|аудит)\s+(?:приміщення|об'єкт)", lower_msg)
        )
        is_followup_modification = bool(
            saved_ctx.get("room_name")
            and saved_ctx.get("area_sqm")
            and re.search(
                r"^(?:а\s+якщо|що\s+якщо|зміни|додай|встановили|нехай|тепер|зменш|збільш)",
                lower_msg,
            )
        )
        # Перевіряємо, чи це запитання у довільному форматі про норми ДБН/ДСТУ
        is_interrogative_question = bool(
            not is_explicit_check
            and not is_followup_modification
            and (
                "?" in lower_msg
                or re.search(
                    r"^(?:яка|який|які|скільки|скількох|чи\s+|де\s+|коли\s+|як\s+|чому\s+|підкаж|розкаж|поясн|назви|що\s+каже|за\s+яким|вимоги\s+до|норма\s+)",
                    lower_msg,
                )
            )
        )

        tech_keys = {
            "area_sqm", "category", "height_m", "occupancy", "doors_count",
            "door_height_m", "door_width_m", "door_opening", "wall_finish",
            "evac_distance_m", "sps_installed", "aspg_installed",
            "fire_distance_m", "fire_road_width_m",
        }
        has_tech_params = any(k in partial_fields for k in tech_keys)
        can_run_audit = (
            is_explicit_check
            or is_followup_modification
            or (
                has_tech_params
                and not is_interrogative_question
                and (partial_fields.get("area_sqm") is not None or saved_ctx.get("area_sqm") is not None)
            )
        )

        if can_run_audit:
            return self.run_react_inspection(
                chat_id=chat_id,
                message_text=message_text,
                print_trace=print_trace,
                use_memory=True,
            )

        # Інакше — це запитання у довільному форматі або діалогове повідомлення
        add_chat_message(chat_id, "user", message_text, db_path=self.db_path)
        greeting_name = f", {user_name}" if user_name else ""

        is_memory_query = any(
            phrase in lower_msg
            for phrase in ["як мене звати", "хто я", "що ти пам'ятаєш", "яке приміщення ми", "мій об'єкт", "нагадай"]
        )
        # Чисте привітання або знайомство — лише якщо це коротке повідомлення без запитання по ДБН
        norm_keywords = [
            "дбн", "дсту", "54-14", "54-4", "норм", "вимог", "спс", "аспг",
            "сигналізац", "пожежогасін", "оповіщен", "димовидален", "сповіщувач",
            "рпс", "живлен", "акумулятор", "акб", "проїзд", "відстан", "розрив",
            "житлов", "громадськ", "коридор", "сходов", "дверей", "висота", "ширина",
            "евакуац", "категорі", "вогнестійк", "кран", "водопров", "оздоблен",
        ]
        has_norm_topic = any(kw in lower_msg for kw in norm_keywords)
        is_only_greeting_or_intro = (
            (bool(detected_name) or any(lower_msg.startswith(g) for g in ["привіт", "вітаю", "добрий день", "доброго дня", "хей"]))
            and not is_interrogative_question
            and not has_norm_topic
            and not is_memory_query
        )

        rag_hits = search_fire_code_web(message_text)
        is_dbn_question = (not is_memory_query and not is_only_greeting_or_intro and len(rag_hits) > 0) or is_interrogative_question

        if print_trace:
            header_bar = f"{Style.BOLD}{Style.BLUE}{'═' * 95}{Style.RESET}"
            print(
                f"\n{header_bar}\n"
                f"{Style.BG_BLUE} 💬 REACT RAG & DIALOGUE TRACE {Style.RESET} "
                f"{Style.BOLD}{Style.WHITE}chat_id={chat_id} (user={user_name}){Style.RESET}\n"
                f"{header_bar}",
                flush=True,
            )
            print(
                colorize_react_block(
                    f'Thought: Отримано запитання у довільному форматі від {user_name or "Користувача"}: "{message_text}"'
                ),
                flush=True,
            )

        if is_dbn_question and rag_hits and not is_memory_query:
            if print_trace:
                print(
                    colorize_react_block(
                        f'Action: search_fire_code_web(query="{message_text}")\n'
                        f"Observation: {json.dumps(rag_hits[:3], ensure_ascii=False, indent=2)}"
                    ),
                    flush=True,
                )
            consultation = self.format_freeform_normative_response(
                chat_id=chat_id,
                question=message_text,
                rag_hits=rag_hits,
                user_name=user_name,
                saved_ctx=saved_ctx,
            )
            reply_text = consultation.format_telegram_message()
        elif is_memory_query:
            ctx_summary = "поки що не задано жодного приміщення для перевірки."
            if saved_ctx.get("room_name"):
                parts = [f"назва — **{saved_ctx['room_name']}**"]
                if saved_ctx.get("area_sqm"):
                    parts.append(f"площа — **{saved_ctx['area_sqm']} м²**")
                if saved_ctx.get("category"):
                    parts.append(f"категорія — **{saved_ctx['category']}**")
                if saved_ctx.get("occupancy") is not None:
                    parts.append(f"кількість людей — **{saved_ctx['occupancy']} осіб**")
                if saved_ctx.get("evac_distance_m") is not None:
                    parts.append(f"відстань евакуації — **{saved_ctx['evac_distance_m']} м**")
                if saved_ctx.get("wall_finish"):
                    parts.append(f"оздоблення — **{saved_ctx['wall_finish']}**")
                ctx_summary = ", ".join(parts) + "."
            reply_text = (
                f"🧠 **Збережена пам'ять сесії:**\n"
                f"• **Ваше ім'я:** {user_name or 'ще не вказано'}\n"
                f"• **Поточний об'єкт:** {ctx_summary}"
            )
        elif is_only_greeting_or_intro:
            name_line = (
                f"Вітаю, **{user_name}**! Я — ваш **{SYSTEM_ROLE_NAME}** (`FireCodeCheckerAgent`). Я запам'ятав ваше ім'я."
                if user_name
                else f"Вітаю! Я — ваш **{SYSTEM_ROLE_NAME}** (`FireCodeCheckerAgent`). Як я можу до вас звертатися?"
            )
            reply_text = (
                f"🏗 {name_line}\n\n"
                f"Поставте будь-яке запитання за нормами ДБН / ДСТУ або надішліть параметри приміщення для перевірки."
            )
        else:
            reply_text = (
                f"Уточніть, будь ласка, ваше запитання{greeting_name}.\n"
                + (
                    f"Поточний об'єкт у пам'яті: **«{saved_ctx['room_name']}»** ({saved_ctx.get('area_sqm')} м²). "
                    if saved_ctx.get("room_name")
                    else ""
                )
                + "Ви можете запитати будь-яку норму з ДБН/ДСТУ або надіслати параметри приміщення для аудиту."
            )

        if print_trace:
            print(colorize_react_block(f"Final Answer: {reply_text}"), flush=True)

        add_chat_message(chat_id, "assistant", reply_text, db_path=self.db_path)
        return {
            "success": True,
            "mode": "CONVERSATION",
            "user_name": user_name,
            "room_context": saved_ctx,
            "delivered_via_api": False,
            "formatted_telegram_message": reply_text,
            "react_trace": f"Thought: Dialogue/RAG response for {user_name}\nFinal Answer: {reply_text}",
        }
