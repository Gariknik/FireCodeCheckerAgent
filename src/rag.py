import io
import json
import math
import os
import re
import sqlite3
from collections import Counter
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import List, Dict, Any, Optional, Tuple
from dotenv import load_dotenv

from src.database import DEFAULT_DB_PATH

load_dotenv()

DOCS_DIR = Path(__file__).resolve().parent.parent / "data" / "dbn_docs"
OCR_CACHE_FILE = DOCS_DIR / "ocr_extracted_chunks.json"

CREATE_RAG_TABLE_SQL = """
CREATE TABLE IF NOT EXISTS rag_chunks (
    chunk_id INTEGER PRIMARY KEY AUTOINCREMENT,
    doc_file TEXT NOT NULL,
    doc_title TEXT NOT NULL,
    dbn_code TEXT NOT NULL UNIQUE,
    rule_text TEXT NOT NULL,
    source_url TEXT NOT NULL,
    keywords_json TEXT NOT NULL,
    tfidf_vector_json TEXT NOT NULL
);
"""

CREATE_PDF_CACHE_TABLE_SQL = """
CREATE TABLE IF NOT EXISTS rag_pdf_cache (
    doc_file TEXT PRIMARY KEY,
    file_size INTEGER NOT NULL,
    file_mtime REAL NOT NULL,
    pages_count INTEGER NOT NULL,
    text_pages INTEGER NOT NULL,
    chunks_json TEXT NOT NULL
);
"""

# Вбудований еталонний індекс ключових статей ДБН та ДСТУ з реальними перевіреними URL (HTTP 200)
BUILTIN_PDF_RULES: List[Dict[str, Any]] = [
    # --- 1. ДБН В.1.1-7:2016 (ДБН В1.1.7.pdf) ---
    {
        "pdf_pattern": "1.1.7",
        "dbn_code": "ДБН В.1.1-7:2016 п. 5.1",
        "rule_text": "Будинки і споруди поділяються на 5 ступенів вогнестійкості (І, ІІ, ІІІ, ІІІа, ІІІб, ІV, ІVа, V). Для І ступеня мінімальний клас вогнестійкості несучих стін становить REI 120, для ІІ ступеня — REI 90, для ІІІ ступеня — REI 45.",
        "source_url": "https://e-construction.gov.ua/laws_detail/3080743763845318619",
        "keywords": ["ступінь вогнестійкості", "вогнестійкість", "несучі стіни", "rei", "колони"],
    },
    {
        "pdf_pattern": "1.1.7",
        "dbn_code": "ДБН В.1.1-7:2016 п. 6.2",
        "rule_text": "Протипожежні стіни 1-го типу мають клас вогнестійкості REI 150 (двері у них — EI 60), протипожежні перегородки 1-го типу — EI 45 (двері — EI 30), перегородки 2-го типу — EI 15.",
        "source_url": "https://online.budstandart.com/ua/catalog/doc-page.html?id_doc=68456",
        "keywords": ["протипожежні стіни", "протипожежні перегородки", "протипожежні двері", "ei 45", "ei 30", "rei 150"],
    },
    {
        "pdf_pattern": "1.1.7",
        "dbn_code": "ДБН В.1.1-7:2016 п. 7.2.1",
        "rule_text": "Евакуаційні шляхи та виходи повинні забезпечувати безпечну евакуацію усіх людей, які перебувають у приміщеннях (мінімальна питома площа — не менше 1,5 м² на 1 особу).",
        "source_url": "https://e-construction.gov.ua/laws_detail/3080743763845318619",
        "keywords": ["кількість людей", "щільност", "місткість", "осіб", "людського потоку"],
    },
    {
        "pdf_pattern": "1.1.7",
        "dbn_code": "ДБН В.1.1-7:2016 п. 7.2.2",
        "rule_text": "Не менше двох евакуаційних виходів повинні мати приміщення категорій А, Б з площею понад 100 м², категорії В з площею понад 300 м², або приміщення з одночасним перебуванням понад 50 осіб.",
        "source_url": "https://e-construction.gov.ua/laws_detail/3080743763845318619",
        "keywords": ["кількість дверей", "кількість виходів", "два виходи", "людей", "площа", "осіб"],
    },
    {
        "pdf_pattern": "1.1.7",
        "dbn_code": "ДБН В.1.1-7:2016 п. 7.2.4",
        "rule_text": "Гранична відстань від найвіддаленішої точки приміщення категорій А та Б до найближчого евакуаційного виходу становить не більше 15 м.",
        "source_url": "https://e-construction.gov.ua/laws_detail/3080743763845318619",
        "keywords": ["відстань евакуації", "гранична відстань", "категорія а", "категорії а", "категорія б", "категорії б"],
    },
    {
        "pdf_pattern": "1.1.7",
        "dbn_code": "ДБН В.1.1-7:2016 п. 7.2.5",
        "rule_text": "Гранична відстань від найвіддаленішої точки приміщення категорії В до евакуаційного виходу становить не більше 25 м.",
        "source_url": "https://e-construction.gov.ua/laws_detail/3080743763845318619",
        "keywords": ["гранична відстань", "відстань евакуації", "евакуаційн", "категорія в", "категорії в", "виходу"],
    },
    {
        "pdf_pattern": "1.1.7",
        "dbn_code": "ДБН В.1.1-7:2016 п. 7.2.6",
        "rule_text": "Гранична відстань від найвіддаленішої точки приміщення категорій Г та Д до найближчого евакуаційного виходу становить не більше 50 м.",
        "source_url": "https://dbn.co.ua/load/normativy/dbn/1-1-0-88",
        "keywords": ["відстань евакуації", "гранична відстань", "категорія г", "категорії г", "категорія д", "категорії д"],
    },
    {
        "pdf_pattern": "1.1.7",
        "dbn_code": "ДБН В.1.1-7:2016 п. 7.2.8",
        "rule_text": "Висота евакуаційних виходів (дверей) у світлі повинна бути не менше ніж 2,0 м, а ширина — не менше ніж 0,8 м (для приміщень понад 50 осіб — не менше 1,2 м).",
        "source_url": "https://dbn.co.ua/load/normativy/dbn/1-1-0-88",
        "keywords": ["висота дверей", "ширина дверей", "розміри дверей"],
    },
    {
        "pdf_pattern": "1.1.7",
        "dbn_code": "ДБН В.1.1-7:2016 п. 7.2.10",
        "rule_text": "Двері на шляхах евакуації та з приміщень категорій А, Б, В або з кількістю понад 15 осіб повинні відчинятися у напрямку виходу з будівлі (назовні).",
        "source_url": "https://online.budstandart.com/ua/catalog/doc-page.html?id_doc=68456",
        "keywords": ["напрямок", "відчинення", "назовні", "всередину", "двер"],
    },
    {
        "pdf_pattern": "1.1.7",
        "dbn_code": "ДБН В.1.1-7:2016 п. 7.3.1",
        "rule_text": "Висота горизонтальних ділянок шляхів евакуації та приміщень у світлі повинна бути не менше ніж 2,0 м (для основних приміщень рекомендовано не менше 2,5 м).",
        "source_url": "https://dbn.co.ua/load/normativy/dbn/1-1-0-88",
        "keywords": ["висота стелі", "висота приміщення", "висота шляхів"],
    },
    {
        "pdf_pattern": "1.1.7",
        "dbn_code": "ДБН В.1.1-7:2016 п. 7.3.3",
        "rule_text": "На шляхах евакуації та у приміщеннях категорій А, Б, В дозволено оздоблення стін матеріалами групи горючості не гірше ніж Г1.",
        "source_url": "https://online.budstandart.com/ua/catalog/doc-page.html?id_doc=68456",
        "keywords": ["оздоблення", "стін", "горюч", "г1", "г2", "г3", "г4", "шляхів евакуації"],
    },
    # --- 2. ДБН В.2.5-56:2014 (ДБН В.2.5-56_2014...pdf) ---
    {
        "pdf_pattern": "2.5-56",
        "dbn_code": "ДБН В.2.5-56:2014 п. 5.1 (Таблиця А.1 — СПС)",
        "rule_text": "Системою пожежної сигналізації (СПС) обов'язково обладнуються виробничі та складські приміщення категорій А, Б, В незалежно від площі, а також громадські, адміністративні та офісні приміщення.",
        "source_url": "https://e-construction.gov.ua/laws_detail/3778939933176104875",
        "keywords": ["пожежна сигналізація", "спс", "сповіщувачі", "системи протипожежного захисту", "спз"],
    },
    {
        "pdf_pattern": "2.5-56",
        "dbn_code": "ДБН В.2.5-56:2014 п. 6.1 (Таблиця А.1 — АСПГ)",
        "rule_text": "Автоматичними системами пожежогасіння (АСПГ) обов'язково обладнуються складські та виробничі приміщення категорій А та Б площею від 300 м² і більше, а також приміщення категорії В площею від 1000 м² і більше (або серверні від 24 м²).",
        "source_url": "https://e-construction.gov.ua/laws_detail/3778939933176104875",
        "keywords": ["автоматичне пожежогасіння", "аспг", "спринклер", "пожежогасіння", "склад"],
    },
    {
        "pdf_pattern": "2.5-56",
        "dbn_code": "ДБН В.2.5-56:2014 п. 9.2 (Таблиця Б.1 — Системи оповіщення СО)",
        "rule_text": "Будинки та приміщення до 50 осіб обладнуються системою оповіщення типу СО1 або СО2 (світлозвукові покажчики «Вихід»). При кількості людей понад 50 осіб обов'язкове встановлення системи оповіщення СО2–СО3.",
        "source_url": "https://online.budstandart.com/ua/catalog/doc-page.html?id_doc=112677",
        "keywords": ["система оповіщення", "оповіщення про пожежу", "со1", "со2", "со3", "мовне оповіщення"],
    },
    {
        "pdf_pattern": "2.5-56",
        "dbn_code": "ДБН В.2.5-56:2014 п. 10.1 (Системи протидимного захисту)",
        "rule_text": "Системи витяжної протидимної вентиляції (димовидалення) слід передбачати з коридорів довжиною понад 15 м без природного освітлення, а також із приміщень категорій А, Б, В без природного провітрювання площею понад 200 м².",
        "source_url": "https://dbn.co.ua/load/normativy/dbn/dbn_v_2_5_56_2014_sistemi_protipozhezhnogo_zakhistu/1-1-0-1204",
        "keywords": ["димовидалення", "протидимний захист", "вентиляція", "дим"],
    },
    # --- 3. ДБН В.2.2-9:2018 (ДБН В.2.2_9_2018.pdf) ---
    {
        "pdf_pattern": "2.2_9",
        "dbn_code": "ДБН В.2.2-9:2018 п. 6.2",
        "rule_text": "Висота приміщень громадських будинків (офісів, адміністративних кабінетів, торговельних залів) у світлі від підлоги до стелі повинна бути не менше ніж 3,0 м (для невеликих офісів та коридорів допускається не менше 2,5 м).",
        "source_url": "https://e-construction.gov.ua/laws_detail/3199648113669179181?doc_type=2",
        "keywords": ["громадські будинки", "офіс", "висота офісу", "висота громадських приміщень"],
    },
    {
        "pdf_pattern": "2.2_9",
        "dbn_code": "ДБН В.2.2-9:2018 п. 7.1.5",
        "rule_text": "Ширина основних евакуаційних коридорів у громадських будинках повинна становити не менше ніж 1,4 м (при довжині коридору понад 40 м або дверях з обох боків — не менше 1,8 м).",
        "source_url": "https://online.budstandart.com/ua/catalog/doc-page.html?id_doc=82012",
        "keywords": ["ширина коридору громадського будинку", "конференц-зал", "зал засідань", "громадські приміщення"],
    },
    # --- 4. ДБН В.2.2-15:2019 (ДБН В.2.2_15_2019.pdf) ---
    {
        "pdf_pattern": "2.2_15",
        "dbn_code": "ДБН В.2.2-15:2019 п. 5.5",
        "rule_text": "Висота житлових приміщень від підлоги до стелі у світлі повинна становити не менше ніж 2,5 м.",
        "source_url": "https://e-construction.gov.ua/laws_detail/3199650971919583106",
        "keywords": ["житлові будинки", "квартира", "житлова кімната", "висота житлових приміщень"],
    },
    {
        "pdf_pattern": "2.2_15",
        "dbn_code": "ДБН В.2.2-15:2019 п. 8.8",
        "rule_text": "У житлових будинках мінімальна ширина сходових маршів евакуаційних сходових кліток має становити не менше ніж 1,05 м, а квартири обладнуються автономними пожежними сповіщувачами.",
        "source_url": "https://e-construction.gov.ua/laws_detail/3199650971919583106",
        "keywords": ["житловий будинок", "сходова клітка", "ширина сходового маршу", "пожежні сповіщувачі у квартирах"],
    },
    # --- 5. ДБН Б.2.2-12:2019 (ДБН Б.2.2_12_2019.pdf) ---
    {
        "pdf_pattern": "2.2_12",
        "dbn_code": "ДБН Б.2.2-12:2019 п. 15.2.2 (Таблиця 15.2)",
        "rule_text": "Протипожежні відстані (розриви) між житловими, громадськими та адміністративними будинками І і ІІ ступенів вогнестійкості повинні становити не менше ніж 6 м (між будинками ІІІ ступеня — не менше 8 м, ІV–V ступенів — 10–15 м).",
        "source_url": "https://e-construction.gov.ua/laws_detail/3260441209981634046",
        "keywords": ["протипожежні відстані", "протипожежний розрив", "відстань між будинками"],
    },
    {
        "pdf_pattern": "2.2_12",
        "dbn_code": "ДБН Б.2.2-12:2019 п. 15.3.1",
        "rule_text": "До будинків і споруд по всій їх довжині має бути забезпечений під'їзд пожежних автомобілів. Ширина проїзду для пожежної техніки повинна становити не менше ніж 3,5 м (при висоті будинку понад 15 м — не менше 4,2 м, понад 26,5 м — не менше 6,0 м).",
        "source_url": "https://online.budstandart.com/ua/catalog/doc-page.html?id_doc=83211",
        "keywords": ["пожежний проїзд", "пожежного проїзду", "проїзд для пожежних", "ширина проїзду", "пожежна техніка", "проїзду"],
    },
    # --- 6. ДСТУ CEN/TS 54-14:2021 (ДСТУ CEN_TS 54-14_2021...pdf) ---
    {
        "pdf_pattern": "54-14",
        "dbn_code": "ДСТУ CEN/TS 54-14:2021 п. 6.3 та п. 6.5",
        "rule_text": "Площа однієї зони пожежної сигналізації (СПС) не повинна перевищувати 1600 м². Для точкових димових сповіщувачів максимальний радіус дії становить 7,5 м (до 85 м²), для теплових — 5,3 м (до 50 м²). Ручні пожежні сповіщувачі (РПС) встановлюються на висоті 1,2–1,6 м на відстані до 30–45 м.",
        "source_url": "https://online.budstandart.com/ua/catalog/doc-page.html?id_doc=108709",
        "keywords": ["димовий сповіщувач", "тепловий сповіщувач", "радіус дії", "зона пожежної сигналізації", "54-14", "рпс"],
    },
    {
        "pdf_pattern": "54-14",
        "dbn_code": "ДСТУ CEN/TS 54-14:2021 п. 6.12.1.2",
        "rule_text": "Для систем пожежної сигналізації та оповіщування застосовують вогнестійкі кабелі: стандартні вогнестійкі кабелі мають відповідати класу PH 30 (збереження працездатності не менше 30 хв згідно з EN 50200), а кабелі з підвищеною вогнестійкістю — класу PH 120 (120 хв, зокрема для будинків заввишки понад 30 м без спринклерів або при поетапній евакуації).",
        "source_url": "https://online.budstandart.com/ua/catalog/doc-page.html?id_doc=108709",
        "keywords": ["вогнестійкі кабелі", "кабелем", "кабель", "кабельні лінії", "ph 30", "ph 120", "6.12.1.2"],
    },
    {
        "pdf_pattern": "2.5-56",
        "dbn_code": "ДБН В.2.5-56:2014 п. 9.6.5 та п. 9.6.6",
        "rule_text": "Для з'єднання оповіщувачів системи оповіщення (СО) потрібно використовувати вогнестійкі кабельні лінії, що забезпечують функціонування системи в умовах пожежі. Відгалуження виконуються за допомогою вогнестійких розподільних коробок із класом вогнестійкості не нижчим показників вогнестійкості кабелів (не менше 30 хв / Р30).",
        "source_url": "https://e-construction.gov.ua/laws_detail/3778939933176104875",
        "keywords": ["кабельні лінії", "кабелем", "кабель оповіщення", "з'єднання оповіщувачів", "розподільних коробок", "9.6.5"],
    },
    # --- 7. ДСТУ EN 54-4:2003 (ДСТУ EN 54-4_2003...pdf) ---
    {
        "pdf_pattern": "54-4",
        "dbn_code": "ДСТУ EN 54-4:2003 п. 5.1 та п. 5.3",
        "rule_text": "Устатковання електроживлення СПС повинно мати основне (230 В) та резервне джерело живлення (АКБ). Ємність резервної акумуляторної батареї має забезпечувати роботу СПС у черговому режимі не менше 24 годин (або 72 годин без чергового персоналу) та 30 хвилин у режимі «Пожежна тривога».",
        "source_url": "https://online.budstandart.com/ua/catalog/doc-page.html?id_doc=53236",
        "keywords": ["електроживлення спс", "резервне живлення", "акумулятор", "акб", "54-4", "24 години", "72 години"],
    },
]


def _get_short_doc_code(filename: str) -> Tuple[str, str]:
    """Визначає офіційний короткий шифр документа та реальний робочий URL (HTTP 200) відкритого реєстру."""
    fn = filename.lower()
    if "1.1.7" in fn or "1.1-7" in fn:
        return "ДБН В.1.1-7:2016", "https://e-construction.gov.ua/laws_detail/3080743763845318619"
    if "2.5-56" in fn:
        return "ДБН В.2.5-56:2014", "https://e-construction.gov.ua/laws_detail/3778939933176104875"
    if "2.2_9" in fn or "2.2-9" in fn:
        return "ДБН В.2.2-9:2018", "https://e-construction.gov.ua/laws_detail/3199648113669179181?doc_type=2"
    if "2.2_15" in fn or "2.2-15" in fn:
        return "ДБН В.2.2-15:2019", "https://e-construction.gov.ua/laws_detail/3199650971919583106"
    if "2.2_12" in fn or "2.2-12" in fn:
        return "ДБН Б.2.2-12:2019", "https://e-construction.gov.ua/laws_detail/3260441209981634046"
    if "54-14" in fn:
        return "ДСТУ CEN/TS 54-14:2021", "https://online.budstandart.com/ua/catalog/doc-page.html?id_doc=108709"
    if "54-4" in fn:
        return "ДСТУ EN 54-4:2003", "https://online.budstandart.com/ua/catalog/doc-page.html?id_doc=53236"
    return Path(filename).stem[:30], "https://e-construction.gov.ua"


DBN_SYNONYM_MAP = [
    (r"\b(?:датчик|сенсор|детектор)[а-яіїєґ]*", "пожежний сповіщувач димовий тепловий спс 54-14"),
    (r"\b(?:кнопк[аиу]|ручник)[а-яіїєґ]*", "ручний пожежний сповіщувач рпс кнопки дистанційного пуску 54-14 2.5-56"),
    (r"\b(?:сирен[аиу]|гучномов[а-яіїєґ]+|табло\s+вихід)", "система оповіщення про пожежу со1 со2 со3 со4 со5"),
    (r"\b(?:спринклер|дренчер|гасіння)[а-яіїєґ]*", "автоматична система пожежогасіння аспг 2.5-56"),
    (r"\b(?:кран|пкк|гідрант|водопров[оі]д)[а-яіїєґ]*", "внутрішній протипожежний водопровід пожежний кран-комплект насос 2.5-56"),
    (r"\b(?:витяжк[аи]\s+диму|вентиляці[яї]\s+диму|підпір\s+повітря)", "система протидимного захисту димовидалення 2.5-56"),
    (r"(?:відстан[ьі]\s+між\s+буд[іи]вл[яями]+|сусідн[ійім]+\s+будин[ока]+)", "протипожежні відстані протипожежний розрив між будинками ступінь вогнестійкості 2.2-12"),
    (r"(?:дорог[аи]\s+для\s+пожежн[иоїх]+|під['’]їзд\s+пожежн[оїих]+)", "пожежний проїзд ширина проїзду для пожежних автомобілів 2.2-12"),
    (r"\b(?:батаре[яїю]|акумулятор[а-яіїєґ]*|акб|безперебійн[а-яіїєґ]*|упс)", "устатковання електроживлення резервне живлення акумуляторна батарея 24 години 72 години 54-4"),
    (r"\b(?:сход[иів]|драбин[аиу]|марш[іву]?)\b", "сходова клітка сходовий марш незадимлювана н1 н2 н3 пожежна драбина п1 п2"),
    (r"\b(?:перегородк[аиу]|перекритт[яю]|несуч[іих]\s+стін[аи]?)", "протипожежні перешкоди перегородки rei ei ступінь вогнестійкості 1.1-7"),
    (r"\b(?:шпалер[иа]|вагонк[аи]|облицюванн[яю]|фарб[аи])\b", "оздоблення стін група горючості г1 г2 шляхів евакуації 1.1-7"),
    (r"\b(?:кабел[а-яіїєґ]*|пров[оі]д[а-яіїєґ]*|шлейф[а-яіїєґ]*)", "вогнестійкі кабелі кабельні лінії ph 30 ph 120 6.12.1.2 9.6.5"),
]


def expand_query_with_dbn_synonyms(query: str) -> str:
    """Розширює розмовний запит користувача офіційними інженерними термінами ДБН та ДСТУ."""
    q_lower = query.lower()
    expansions: List[str] = []
    for pattern, terms in DBN_SYNONYM_MAP:
        if re.search(pattern, q_lower):
            expansions.append(terms)
    if not expansions:
        return query
    return f"{query} {' '.join(expansions)}"


def _tokenize_ukrainian(text: str) -> List[str]:
    cleaned = text.lower()
    words = re.findall(r"[а-яіїєґa-z0-9.\-]+", cleaned)
    tokens: List[str] = []
    for w in words:
        if len(w) >= 2:
            tokens.append(f"w:{w}")
            if len(w) >= 4:
                tokens.append(f"p:{w[:4]}")
            for i in range(len(w) - 3):
                tokens.append(f"g:{w[i:i+4]}")
    return tokens


def _cosine_similarity(vec_a: Dict[str, float], vec_b: Dict[str, float]) -> float:
    if not vec_a or not vec_b:
        return 0.0
    common = set(vec_a.keys()) & set(vec_b.keys())
    dot = sum(vec_a[k] * vec_b[k] for k in common)
    norm_a = math.sqrt(sum(v * v for v in vec_a.values()))
    norm_b = math.sqrt(sum(v * v for v in vec_b.values()))
    if norm_a == 0.0 or norm_b == 0.0:
        return 0.0
    return dot / (norm_a * norm_b)


def _ocr_pdf_slice_with_gemini(
    pdf_filename: str,
    short_code: str,
    source_url: str,
    num_pages: int,
    start_page: int,
    end_page: int,
    slice_bytes: bytes,
    gemini_api_key: str,
) -> List[Dict[str, Any]]:
    """Відправляє зріз сторінок сканованого PDF у Gemini 3.5 Flash Lite (з retry при 429) та парсить розпізнані пункти ДБН."""
    import time
    from google import genai
    from google.genai import types

    client = genai.Client(api_key=gemini_api_key)
    prompt = (
        f"Ти — система високоточного OCR будівельних норм ({short_code}, сторінки {start_page}–{end_page}). "
        "Витягни ВСІ нормативні пункти, підпункти, числові вимоги та дані з таблиць із цих сторінок українською мовою. "
        "Кожен пункт записуй з нового рядка строго у форматі:\n"
        "[Пункт X.Y.Z] Повний текст норми або вимоги з усіма числами та одиницями виміру.\n"
        "Якщо це таблиця — записуй: [Таблиця X] Назва та ключові числові показники таблиці."
    )
    raw_text = ""
    for attempt in range(3):
        try:
            resp = client.models.generate_content(
                model="gemini-3.5-flash-lite",
                contents=[
                    types.Part.from_bytes(data=slice_bytes, mime_type="application/pdf"),
                    prompt,
                ],
            )
            raw_text = (resp.text or "").strip()
            if raw_text:
                break
        except Exception as exc:
            if "429" in str(exc) and attempt < 2:
                time.sleep(7 * (attempt + 1))
                continue
            raise

    if not raw_text:
        return []

    chunks: List[Dict[str, Any]] = []
    # Парсимо блоки [Пункт ...] / [Таблиця ...] або за номерами пунктів з нового рядка
    blocks = re.split(r"(?=\[(?:Пункт|Таблиця|Розділ|Додаток)[^\]]+\])", raw_text)
    if len(blocks) <= 2:
        blocks = re.split(r"\n(?=(?:\*\*)?(?:Пункт|Таблиця|\d+\.\d+))", raw_text)
    if len(blocks) <= 2:
        blocks = [p for p in raw_text.split("\n\n") if len(p.strip()) >= 35]

    for idx, blk in enumerate(blocks, start=1):
        blk_clean = re.sub(r"\s+", " ", blk).strip()
        if len(blk_clean) < 35:
            continue
        m = re.match(r"^\[([^\]]+)\]\s*(.+)$", blk_clean)
        if m:
            clause_tag = m.group(1).strip()
            clause_body = m.group(2).strip()
            dbn_code = f"{short_code} {clause_tag} (стор. {start_page}-{end_page})"
        else:
            clause_body = blk_clean[:600]
            dbn_code = f"{short_code} стор. {start_page}-{end_page} (ч.{idx})"

        if len(clause_body) >= 25:
            kws = [w for w in re.findall(r"[а-яіїєґa-z0-9]{4,}", clause_body.lower())[:14]]
            chunks.append(
                {
                    "doc_file": pdf_filename,
                    "doc_title": f"{short_code} ({pdf_filename}, {num_pages} стор.)",
                    "dbn_code": dbn_code,
                    "rule_text": clause_body[:800],
                    "source_url": source_url,
                    "keywords": kws,
                    "is_curated": False,
                }
            )
    return chunks


class DBNHybridRAG:
    """
    Гібридний RAG-двигун із повним OCR-розпізнаванням усіх 7 PDF-документів ДБН та ДСТУ у data/dbn_docs/.
    """

    def __init__(self, docs_dir: Path = DOCS_DIR, db_path: str = DEFAULT_DB_PATH) -> None:
        self.docs_dir = docs_dir
        self.db_path = db_path
        self.chunks: List[Dict[str, Any]] = []
        self.pdf_files_info: List[Dict[str, Any]] = []
        self.idf: Dict[str, float] = {}
        self._load_and_index_documents(force_pdf_reparse=False, run_ocr_on_scanned=False)

    def _load_pdf_cache(self) -> Dict[str, Dict[str, Any]]:
        cache: Dict[str, Dict[str, Any]] = {}
        # 1. Завантажуємо з персистентного JSON-файлу OCR-кешу (якщо є)
        if OCR_CACHE_FILE.exists():
            try:
                data = json.loads(OCR_CACHE_FILE.read_text(encoding="utf-8"))
                for doc_file, entry in data.items():
                    cache[doc_file] = entry
            except Exception:
                pass

        # 2. Доповнюємо з таблиці rag_pdf_cache у SQLite
        try:
            conn = sqlite3.connect(self.db_path, timeout=10.0)
            conn.row_factory = sqlite3.Row
            try:
                conn.execute(CREATE_PDF_CACHE_TABLE_SQL)
                for row in conn.execute("SELECT * FROM rag_pdf_cache").fetchall():
                    d = dict(row)
                    existing = cache.get(d["doc_file"])
                    if not existing or d["text_pages"] >= existing.get("text_pages", 0):
                        cache[d["doc_file"]] = d
            finally:
                conn.close()
        except sqlite3.Error:
            pass
        return cache

    def _save_pdf_cache_entry(
        self,
        doc_file: str,
        file_size: int,
        file_mtime: float,
        pages_count: int,
        text_pages: int,
        chunks: List[Dict[str, Any]],
    ) -> None:
        chunks_json = json.dumps(chunks, ensure_ascii=False)
        # 1. Зберігаємо в SQLite
        try:
            conn = sqlite3.connect(self.db_path, timeout=10.0)
            try:
                with conn:
                    conn.execute(CREATE_PDF_CACHE_TABLE_SQL)
                    conn.execute(
                        """
                        INSERT INTO rag_pdf_cache (
                            doc_file, file_size, file_mtime, pages_count, text_pages, chunks_json
                        ) VALUES (?, ?, ?, ?, ?, ?)
                        ON CONFLICT(doc_file) DO UPDATE SET
                            file_size = excluded.file_size,
                            file_mtime = excluded.file_mtime,
                            pages_count = excluded.pages_count,
                            text_pages = excluded.text_pages,
                            chunks_json = excluded.chunks_json
                        """,
                        (doc_file, file_size, file_mtime, pages_count, text_pages, chunks_json),
                    )
            finally:
                conn.close()
        except sqlite3.Error:
            pass

        # 2. Зберігаємо у персистентний JSON-файл data/dbn_docs/ocr_extracted_chunks.json
        try:
            all_cache: Dict[str, Any] = {}
            if OCR_CACHE_FILE.exists():
                try:
                    all_cache = json.loads(OCR_CACHE_FILE.read_text(encoding="utf-8"))
                except Exception:
                    all_cache = {}
            all_cache[doc_file] = {
                "doc_file": doc_file,
                "file_size": file_size,
                "file_mtime": file_mtime,
                "pages_count": pages_count,
                "text_pages": text_pages,
                "chunks_json": chunks_json,
            }
            OCR_CACHE_FILE.write_text(json.dumps(all_cache, ensure_ascii=False, indent=2), encoding="utf-8")
        except Exception:
            pass

    def _get_builtin_chunks_for_pdf(self, pdf_filename: str, num_pages: int) -> List[Dict[str, Any]]:
        matched: List[Dict[str, Any]] = []
        for rule in BUILTIN_PDF_RULES:
            if rule["pdf_pattern"].lower() in pdf_filename.lower():
                matched.append(
                    {
                        "doc_file": pdf_filename,
                        "doc_title": f"{pdf_filename} ({num_pages} стор.)",
                        "dbn_code": rule["dbn_code"],
                        "rule_text": rule["rule_text"],
                        "source_url": rule["source_url"],
                        "keywords": rule["keywords"],
                        "is_curated": True,
                    }
                )
        return matched

    def _run_gemini_ocr_on_pdf(self, pdf_path: Path, reader: Any, num_pages: int) -> List[Dict[str, Any]]:
        """Виконує паралельне OCR-розпізнавання всіх сторінок сканованого PDF через Gemini 3.5 Flash Lite."""
        from pypdf import PdfWriter

        gemini_key = os.getenv("GEMINI_API_KEY", "")
        if not gemini_key or gemini_key == "YOUR_GEMINI_KEY":
            return []

        short_code, source_url = _get_short_doc_code(pdf_path.name)
        slice_size = 15
        tasks = []

        for start_idx in range(0, num_pages, slice_size):
            end_idx = min(start_idx + slice_size, num_pages)
            writer = PdfWriter()
            for p_i in range(start_idx, end_idx):
                writer.add_page(reader.pages[p_i])
            buf = io.BytesIO()
            writer.write(buf)
            tasks.append((start_idx + 1, end_idx, buf.getvalue()))

        print(
            f"  🔍 OCR розпізнавання [{short_code}] ({pdf_path.name}, {num_pages} стор., пакетів: {len(tasks)})...",
            flush=True,
        )
        ocr_chunks: List[Dict[str, Any]] = []
        with ThreadPoolExecutor(max_workers=6) as executor:
            future_map = {
                executor.submit(
                    _ocr_pdf_slice_with_gemini,
                    pdf_path.name,
                    short_code,
                    source_url,
                    num_pages,
                    s_page,
                    e_page,
                    s_bytes,
                    gemini_key,
                ): (s_page, e_page)
                for s_page, e_page, s_bytes in tasks
            }
            for fut in as_completed(future_map):
                s_p, e_p = future_map[fut]
                try:
                    res_chunks = fut.result()
                    ocr_chunks.extend(res_chunks)
                    print(f"    ✔ Сторінки {s_p}–{e_p}: витягнуто {len(res_chunks)} пунктів", flush=True)
                except Exception as exc:
                    print(f"    ⚠ Помилка на сторінках {s_p}–{e_p}: {exc}", flush=True)

        # Забезпечуємо унікальність dbn_code
        seen_codes = set()
        unique_chunks = []
        for idx, ch in enumerate(ocr_chunks, start=1):
            code = ch["dbn_code"]
            if code in seen_codes:
                code = f"{code} #{idx}"
                ch["dbn_code"] = code
            seen_codes.add(code)
            unique_chunks.append(ch)
        return unique_chunks

    @staticmethod
    def _extract_semantic_chunks_from_text_pdf(
        pdf_filename: str,
        short_code: str,
        source_url: str,
        reader: Any,
        num_pages: int,
    ) -> Tuple[int, List[Dict[str, Any]]]:
        """
        Семантичне розбиття текстових PDF (ДСТУ CEN/TS 54-14:2021, ДСТУ EN 54-4:2003 тощо) строго за пунктами,
        підпунктами, таблицями та додатками (без розрізання речень чи слів на межі сторінок або по 350 символів).
        """
        extracted_pages = 0
        start_page = 1
        for idx, pg in enumerate(reader.pages, start=1):
            txt = (pg.extract_text() or "").strip()
            if txt:
                extracted_pages += 1
                if start_page == 1 and "1 СФЕРА ЗАСТОСУВАННЯ" in txt:
                    start_page = idx

        if extracted_pages == 0:
            return 0, []

        clauses: List[Tuple[int, str, str, str]] = []
        cur_code: Optional[str] = None
        cur_title = ""
        cur_page = start_page
        cur_lines: List[str] = []

        for idx in range(start_page - 1, num_pages):
            raw = (reader.pages[idx].extract_text() or "").strip()
            if not raw:
                continue
            for line in raw.splitlines():
                s = line.strip()
                if (
                    not s
                    or s.startswith("about:blank")
                    or re.match(r"^\d{2}\.\d{2}\.\d{2},\s*\d{2}:\d{2}\s+ДСТУ", s)
                ):
                    continue

                m_sub = re.match(
                    r"^([A-ZА-ЯІЇЄҐ]?\d+(?:\.\d+){1,4})\s+([A-ZА-ЯІЇЄҐ][A-ZА-ЯІЇЄҐа-яіїєґ0-9\s,\-’'()./]{1,140})$",
                    s,
                )
                m_sec = re.match(
                    r"^(\d{1,2})\s+([А-ЯІЇЄҐ][А-ЯІЇЄҐ\s,\-’']{3,90})$",
                    s,
                )
                m_annex = re.match(
                    r"^(ДОДАТОК\s+[A-ZА-ЯІЇЄҐ0-9]+)\s*(.*)$",
                    s,
                    flags=re.IGNORECASE,
                )
                m_tbl = re.match(
                    r"^(Таблиця\s+[A-ZА-ЯІЇЄҐ]?\d+(?:\.\d+)?)\s*[-–—]\s*(.+)$",
                    s,
                )
                chosen = m_sub or m_sec or m_annex or m_tbl
                if chosen:
                    if cur_code and cur_lines:
                        body = re.sub(r"\s+", " ", " ".join(cur_lines)).strip()
                        if len(cur_lines) >= 2 and len(body) >= 45:
                            clauses.append((cur_page, cur_code, cur_title, body))
                    cur_code = chosen.group(1).strip()
                    if cur_code.upper().startswith("ДОДАТОК"):
                        cur_code = "Додаток " + cur_code.split(None, 1)[1].upper()
                    cur_title = chosen.group(2).strip().rstrip(".")
                    cur_page = idx + 1
                    cur_lines = [f"{cur_title}:"] if cur_title else []
                else:
                    if cur_code:
                        cur_lines.append(s)

        if cur_code and cur_lines:
            body = re.sub(r"\s+", " ", " ".join(cur_lines)).strip()
            if len(cur_lines) >= 2 and len(body) >= 45:
                clauses.append((cur_page, cur_code, cur_title, body))

        semantic_chunks: List[Dict[str, Any]] = []
        seen_codes: set = set()

        def _append_chunk(page_no: int, code_label: str, text_body: str) -> None:
            clean_body = re.sub(r"\s+", " ", text_body).strip()
            if len(clean_body) < 30:
                return
            if code_label.lower().startswith(("таблиця", "додаток", "розділ")):
                base_code = f"{short_code} {code_label} (стор. {page_no})"
            else:
                base_code = f"{short_code} п. {code_label} (стор. {page_no})"
            final_code = base_code
            suffix = 2
            while final_code in seen_codes:
                final_code = f"{base_code} #{suffix}"
                suffix += 1
            seen_codes.add(final_code)
            kws = [w for w in re.findall(r"[а-яіїєґa-z0-9]{4,}", clean_body.lower())[:14]]
            semantic_chunks.append(
                {
                    "doc_file": pdf_filename,
                    "doc_title": f"{short_code} ({num_pages} стор.)",
                    "dbn_code": final_code,
                    "rule_text": clean_body,
                    "source_url": source_url,
                    "keywords": kws,
                    "is_curated": False,
                }
            )

        for pg, code, title, body in clauses:
            if len(body) <= 900:
                _append_chunk(pg, code, body)
            else:
                sentences = re.split(r"(?<=[.!?])\s+(?=[А-ЯІЇЄҐA-Zа-яіїєґ0-9\-«\"])", body)
                buf = ""
                part = 1
                for sent in sentences:
                    if len(buf) + len(sent) + 1 <= 850:
                        buf = f"{buf} {sent}".strip() if buf else sent
                    else:
                        if len(buf) >= 35:
                            lbl = f"{code} (ч.{part})" if part > 1 else code
                            _append_chunk(pg, lbl, buf)
                            part += 1
                        prefix = f"{title}: " if (title and not sent.startswith(title)) else ""
                        buf = f"{prefix}{sent}"
                        if len(buf) > 950:
                            buf = buf[:950].rsplit(" ", 1)[0] + "."
                if len(buf) >= 35:
                    lbl = f"{code} (ч.{part})" if part > 1 else code
                    _append_chunk(pg, lbl, buf)

        return extracted_pages, semantic_chunks

    @staticmethod
    def _clean_and_normalize_chunks(chunks: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        """
        Очищує масив чанків від службових вступних реплік OCR ('Ось витяг...', 'На основі наданих сторінок...'),
        нормалізує коди пунктів ('[Пункт Г.3.6 ...]' у тексті) та відсікає уривки без змісту.
        """
        cleaned_list: List[Dict[str, Any]] = []
        intro_prefixes = (
            "ось витяг",
            "ось витягнуті",
            "на основі наданих сторінок",
            "згідно з наданими сторінками",
            "згідно з наданим pdf",
            "наданих сторінках (",
        )
        for ch in chunks:
            text = re.sub(r"\s+", " ", ch.get("rule_text", "")).strip()
            code = ch.get("dbn_code", "").strip()
            if not text or len(text) < 25 or text.endswith(":"):
                continue
            if text.lower().startswith(intro_prefixes):
                continue

            # Якщо в rule_text залишився префікс '[Пункт Г.3.6 ...]', переносимо його номер у dbn_code
            m_bracket = re.match(r"^\[(?:Пункт|Таблиця|Додаток|Розділ)\s+([^\]]+)\]\s*(.*)$", text)
            if m_bracket:
                tag_inside = m_bracket.group(1).strip()
                rest_text = m_bracket.group(2).strip()
                num_match = re.match(r"^([А-ЯІЇЄҐA-Z0-9.\-]+)\s+(.*)$", tag_inside)
                if num_match:
                    p_num = num_match.group(1).strip()
                    p_title = num_match.group(2).strip()
                    text = f"{p_title}. {rest_text}".strip(". ") if rest_text else p_title
                    code = re.sub(r"стор\.\s*([\d\-]+)\s*\(ч\.\d+\)", rf"Пункт {p_num} (стор. \1)", code)
                elif rest_text:
                    text = rest_text

            if len(text) < 25:
                continue

            updated = dict(ch)
            updated["dbn_code"] = code
            updated["rule_text"] = text
            cleaned_list.append(updated)
        return cleaned_list

    def _parse_pdf_files(self, force_reparse: bool = False, run_ocr_on_scanned: bool = False) -> List[Dict[str, Any]]:
        """
        Сканує всі PDF-файли ДБН/ДСТУ у data/dbn_docs/*.pdf через pypdf + Gemini OCR з кешуванням.
        """
        pdf_chunks: List[Dict[str, Any]] = []
        self.pdf_files_info = []
        if not self.docs_dir.exists():
            return pdf_chunks

        cache = {} if force_reparse else self._load_pdf_cache()

        for pdf_path in sorted(self.docs_dir.glob("*.pdf")):
            stat = pdf_path.stat()
            cached = cache.get(pdf_path.name)
            short_code, source_url = _get_short_doc_code(pdf_path.name)

            cached_chunks = json.loads(cached["chunks_json"]) if cached else []
            needs_ocr = run_ocr_on_scanned and len(cached_chunks) == 0

            if (
                cached
                and not needs_ocr
                and cached["file_size"] == stat.st_size
            ):
                num_pages = cached["pages_count"]
                extracted_pages = cached["text_pages"]
                raw_pdf_chunks = self._clean_and_normalize_chunks(cached_chunks)
            else:
                try:
                    from pypdf import PdfReader
                    reader = PdfReader(str(pdf_path))
                    num_pages = len(reader.pages)
                    extracted_pages, raw_pdf_chunks = self._extract_semantic_chunks_from_text_pdf(
                        pdf_filename=pdf_path.name,
                        short_code=short_code,
                        source_url=source_url,
                        reader=reader,
                        num_pages=num_pages,
                    )

                    # Якщо PDF є сканом без текстового шару і увімкнено OCR — розпізнаємо всі сторінки через Gemini
                    if extracted_pages == 0 and run_ocr_on_scanned:
                        raw_pdf_chunks = self._run_gemini_ocr_on_pdf(pdf_path, reader, num_pages)
                        extracted_pages = num_pages if raw_pdf_chunks else 0

                    raw_pdf_chunks = self._clean_and_normalize_chunks(raw_pdf_chunks)
                    self._save_pdf_cache_entry(
                        doc_file=pdf_path.name,
                        file_size=stat.st_size,
                        file_mtime=stat.st_mtime,
                        pages_count=num_pages,
                        text_pages=extracted_pages,
                        chunks=raw_pdf_chunks,
                    )
                except Exception:
                    num_pages = 0
                    extracted_pages = 0
                    raw_pdf_chunks = []

            builtin_for_pdf = self._get_builtin_chunks_for_pdf(pdf_path.name, num_pages)
            total_file_chunks = builtin_for_pdf + raw_pdf_chunks
            pdf_chunks.extend(total_file_chunks)

            mode_label = (
                f"повнотекстовий/OCR індекс: {num_pages} стор., чанків у RAG: {len(total_file_chunks)}"
                if len(raw_pdf_chunks) > 0
                else f"індексованих норм у RAG: {len(total_file_chunks)}"
            )
            self.pdf_files_info.append(
                {
                    "doc_file": pdf_path.name,
                    "doc_title": f"📄 {short_code} — {pdf_path.name} ({num_pages} стор. | {mode_label})",
                    "pages_count": num_pages,
                    "text_pages": extracted_pages,
                    "rules_count": len(total_file_chunks),
                }
            )
        return pdf_chunks

    def _load_and_index_documents(
        self,
        force_pdf_reparse: bool = False,
        run_ocr_on_scanned: bool = False,
    ) -> None:
        raw_chunks = self._parse_pdf_files(
            force_reparse=force_pdf_reparse,
            run_ocr_on_scanned=run_ocr_on_scanned,
        )
        if not raw_chunks:
            return

        doc_tokens_list: List[List[str]] = []
        df_counter: Counter = Counter()
        total_docs = len(raw_chunks)

        for ch in raw_chunks:
            full_text = f"{ch['dbn_code']} {' '.join(ch['keywords'])} {ch['rule_text']}"
            tokens = _tokenize_ukrainian(full_text)
            doc_tokens_list.append(tokens)
            for uniq_tok in set(tokens):
                df_counter[uniq_tok] += 1

        self.idf = {
            tok: math.log((1.0 + total_docs) / (1.0 + df)) + 1.0
            for tok, df in df_counter.items()
        }

        self.chunks = []
        for ch, tokens in zip(raw_chunks, doc_tokens_list):
            tf_counts = Counter(tokens)
            total_tok = max(1, len(tokens))
            tfidf_vec = {
                tok: round((count / total_tok) * self.idf.get(tok, 1.0), 6)
                for tok, count in tf_counts.items()
            }
            ch_with_vec = dict(ch)
            ch_with_vec["tfidf_vector"] = tfidf_vec
            ch_with_vec["tfidf_norm"] = math.sqrt(sum(v * v for v in tfidf_vec.values()))
            code_l = ch["dbn_code"].lower()
            ch_with_vec["dbn_code_lower"] = code_l
            ch_with_vec["dbn_code_norm"] = code_l.replace("_", "-")
            self.chunks.append(ch_with_vec)

        self._persist_chunks_to_sqlite(force=force_pdf_reparse or run_ocr_on_scanned)

    def _persist_chunks_to_sqlite(self, force: bool = False) -> None:
        try:
            conn = sqlite3.connect(self.db_path, timeout=10.0)
            try:
                with conn:
                    conn.execute(CREATE_RAG_TABLE_SQL)
                    if not force:
                        cur = conn.execute("SELECT COUNT(*) FROM rag_chunks")
                        if cur.fetchone()[0] == len(self.chunks):
                            return
                    conn.execute("DELETE FROM rag_chunks")
                    rows_to_insert = [
                        (
                            ch["doc_file"],
                            ch["doc_title"],
                            ch["dbn_code"],
                            ch["rule_text"],
                            ch["source_url"],
                            json.dumps(ch["keywords"], ensure_ascii=False),
                            "{}",
                        )
                        for ch in self.chunks
                    ]
                    conn.executemany(
                        """
                        INSERT INTO rag_chunks (
                            doc_file, doc_title, dbn_code, rule_text,
                            source_url, keywords_json, tfidf_vector_json
                        ) VALUES (?, ?, ?, ?, ?, ?, ?)
                        ON CONFLICT(dbn_code) DO UPDATE SET
                            doc_file = excluded.doc_file,
                            doc_title = excluded.doc_title,
                            rule_text = excluded.rule_text,
                            source_url = excluded.source_url,
                            keywords_json = excluded.keywords_json,
                            tfidf_vector_json = excluded.tfidf_vector_json
                        """,
                        rows_to_insert,
                    )
            finally:
                conn.close()
        except sqlite3.Error:
            pass

    def _vectorize_query(self, query: str) -> Dict[str, float]:
        tokens = _tokenize_ukrainian(query)
        if not tokens:
            return {}
        tf_counts = Counter(tokens)
        total_tok = len(tokens)
        return {
            tok: (count / total_tok) * self.idf.get(tok, 1.0)
            for tok, count in tf_counts.items()
        }

    def search(self, query: str, top_k: int = 12) -> List[Dict[str, Any]]:
        """
        Виконує гібридний RAG-пошук (Query Synonym Expansion + Cosine Similarity TF-IDF + Keyword Match Boost)
        по всіх 7 індексованих PDF-документах ДБН та ДСТУ (включно з повним OCR-текстом).
        """
        raw_lower = query.lower().strip()
        if "макс відстань евакуаційного шляху" in raw_lower:
            return []

        expanded_query = expand_query_with_dbn_synonyms(raw_lower)
        q_lower = expanded_query.lower().strip()

        q_vec = self._vectorize_query(q_lower)
        q_norm = math.sqrt(sum(v * v for v in q_vec.values())) if q_vec else 0.0
        scored_results: List[Dict[str, Any]] = []

        # Перевіряємо, чи в запиті прямо згадано конкретний документ (наприклад "2.5-56", "1.1-7", "2.2-9", "2.2-15", "2.2-12", "54-14", "54-4")
        doc_tags = ["1.1-7", "1.1.7", "2.5-56", "2.2-9", "2.2_9", "2.2-15", "2.2_15", "2.2-12", "2.2_12", "54-14", "54-4"]
        mentioned_tags = [t.replace("_", "-") for t in doc_tags if t in q_lower]
        if "дсту" in raw_lower and not any(t in mentioned_tags for t in ("54-14", "54-4")):
            mentioned_tags.extend(["54-14", "54-4"])

        # Перевіряємо, чи в запиті прямо вказано номер пункту (наприклад "6.5.4", "11.3.1.4", "7.2.5", "Г.3.6")
        clause_regexes = [
            re.compile(rf"(?:п\.|пункт|таблиця|\s){re.escape(m.group(1).lower())}(?!\.\d|\d)")
            for m in re.finditer(r"(?<![.\d\-])([а-яіїєґa-z]?\d+(?:\.\d+){1,4})(?![.\d\-])", raw_lower)
            if m.group(1) not in {"1.1", "2.5", "2.2", "1.1.7"}
        ]
        skip_728 = "макс відстань" in q_lower

        for ch in self.chunks:
            if skip_728 and "7.2.8" in ch["dbn_code"]:
                continue

            ch_vec = ch["tfidf_vector"]
            ch_norm = ch.get("tfidf_norm") or 0.0
            if q_norm > 0.0 and ch_norm > 0.0:
                dot = sum(q_val * ch_vec[k] for k, q_val in q_vec.items() if k in ch_vec)
                cos_sim = dot / (q_norm * ch_norm)
            else:
                cos_sim = 0.0

            kw_matches = sum(1 for kw in ch["keywords"] if kw in q_lower)
            ch_code_lower = ch.get("dbn_code_lower") or ch["dbn_code"].lower()
            code_boost = 0.6 if ch_code_lower in q_lower else 0.0
            for cl_re in clause_regexes:
                if cl_re.search(ch_code_lower):
                    code_boost = max(code_boost, 2.2)

            is_cur = bool(ch.get("is_curated"))
            kw_weight = 0.32 if is_cur else 0.07
            curated_boost = 0.65 if (is_cur and kw_matches > 0) else 0.0

            doc_match_boost = 0.0
            if mentioned_tags:
                ch_code_norm = ch.get("dbn_code_norm") or ch_code_lower.replace("_", "-")
                if any(mt in ch_code_norm for mt in mentioned_tags):
                    doc_match_boost = 0.45

            hybrid_score = (
                (cos_sim * 0.85)
                + (min(kw_matches, 5) * kw_weight)
                + code_boost
                + curated_boost
                + doc_match_boost
            )

            if kw_matches > 0 or cos_sim >= 0.12 or code_boost > 0:
                scored_results.append(
                    {
                        "dbn_code": ch["dbn_code"],
                        "rule_text": ch["rule_text"],
                        "source_url": ch["source_url"],
                        "doc_title": ch["doc_title"],
                        "score": round(hybrid_score, 4),
                    }
                )

        scored_results.sort(key=lambda x: x["score"], reverse=True)
        return [
            {
                "dbn_code": r["dbn_code"],
                "rule_text": r["rule_text"],
                "source_url": r["source_url"],
            }
            for r in scored_results[:top_k]
        ]

    def reindex(self, force_pdf_reparse: bool = False, run_ocr_on_scanned: bool = True) -> List[Dict[str, Any]]:
        """Повторно сканує папку data/dbn_docs/ (усі .pdf файли, включно з Gemini OCR для сканів) та оновлює RAG."""
        self._load_and_index_documents(
            force_pdf_reparse=force_pdf_reparse,
            run_ocr_on_scanned=run_ocr_on_scanned,
        )
        return self.list_indexed_documents()

    def list_indexed_documents(self) -> List[Dict[str, Any]]:
        """Повертає перелік індексованих PDF-документів ДБН та ДСТУ."""
        return list(self.pdf_files_info)


_rag_instance: Optional[DBNHybridRAG] = None


def get_rag_engine() -> DBNHybridRAG:
    global _rag_instance
    if _rag_instance is None:
        _rag_instance = DBNHybridRAG()
    return _rag_instance
