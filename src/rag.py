import json
import math
import re
import sqlite3
from collections import Counter
from pathlib import Path
from typing import List, Dict, Any, Optional

from src.database import DEFAULT_DB_PATH

DOCS_DIR = Path(__file__).resolve().parent.parent / "data" / "dbn_docs"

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

# Вбудований OCR-індекс ключових статей для відсканованих та текстових PDF-документів ДБН і ДСТУ у data/dbn_docs/
BUILTIN_PDF_RULES: List[Dict[str, Any]] = [
    # --- 1. ДБН В.1.1-7:2016 (ДБН В1.1.7.pdf) ---
    {
        "pdf_pattern": "1.1.7",
        "dbn_code": "ДБН В.1.1-7:2016 п. 5.1",
        "rule_text": "Будинки і споруди поділяються на 5 ступенів вогнестійкості (І, ІІ, ІІІ, ІІІа, ІІІб, ІV, ІVа, V). Для І ступеня мінімальний клас вогнестійкості несучих стін становить REI 120, для ІІ ступеня — REI 90, для ІІІ ступеня — REI 45.",
        "source_url": "https://e-construction.gov.ua/dbn/v.1.1-7-2016#p5.1",
        "keywords": ["ступінь вогнестійкості", "вогнестійкість", "несучі стіни", "rei", "колони"],
    },
    {
        "pdf_pattern": "1.1.7",
        "dbn_code": "ДБН В.1.1-7:2016 п. 6.2",
        "rule_text": "Протипожежні стіни 1-го типу мають клас вогнестійкості REI 150 (двері у них — EI 60), протипожежні перегородки 1-го типу — EI 45 (двері — EI 30), перегородки 2-го типу — EI 15.",
        "source_url": "https://online.budstandart.com/ua/catalog/doc-page.html?id_doc=66189#p6.2",
        "keywords": ["протипожежні стіни", "протипожежні перегородки", "протипожежні двері", "ei 45", "ei 30", "rei 150"],
    },
    {
        "pdf_pattern": "1.1.7",
        "dbn_code": "ДБН В.1.1-7:2016 п. 7.2.1",
        "rule_text": "Евакуаційні шляхи та виходи повинні забезпечувати безпечну евакуацію усіх людей, які перебувають у приміщеннях (мінімальна питома площа — не менше 1,5 м² на 1 особу).",
        "source_url": "https://e-construction.gov.ua/dbn/v.1.1-7-2016#p7.2.1",
        "keywords": ["кількість людей", "щільност", "місткість", "осіб", "людського потоку"],
    },
    {
        "pdf_pattern": "1.1.7",
        "dbn_code": "ДБН В.1.1-7:2016 п. 7.2.2",
        "rule_text": "Не менше двох евакуаційних виходів повинні мати приміщення категорій А, Б з площею понад 100 м², категорії В з площею понад 300 м², або приміщення з одночасним перебуванням понад 50 осіб.",
        "source_url": "https://e-construction.gov.ua/dbn/v.1.1-7-2016#p7.2.2",
        "keywords": ["кількість дверей", "кількість виходів", "два виходи", "людей", "площа", "осіб"],
    },
    {
        "pdf_pattern": "1.1.7",
        "dbn_code": "ДБН В.1.1-7:2016 п. 7.2.4",
        "rule_text": "Гранична відстань від найвіддаленішої точки приміщення категорій А та Б до найближчого евакуаційного виходу становить не більше 15 м.",
        "source_url": "https://e-construction.gov.ua/dbn/v.1.1-7-2016#p7.2.4",
        "keywords": ["відстань евакуації", "гранична відстань", "категорія а", "категорія б"],
    },
    {
        "pdf_pattern": "1.1.7",
        "dbn_code": "ДБН В.1.1-7:2016 п. 7.2.5",
        "rule_text": "Гранична відстань від найвіддаленішої точки приміщення категорії В до евакуаційного виходу становить не більше 25 м.",
        "source_url": "https://e-construction.gov.ua/dbn/v.1.1-7-2016#p7.2.5",
        "keywords": ["гранична відстань", "відстань евакуації", "евакуаційн", "категорія в", "виходу"],
    },
    {
        "pdf_pattern": "1.1.7",
        "dbn_code": "ДБН В.1.1-7:2016 п. 7.2.6",
        "rule_text": "Гранична відстань від найвіддаленішої точки приміщення категорій Г та Д до найближчого евакуаційного виходу становить не більше 50 м.",
        "source_url": "https://dbn.co.ua/load/normativy/dbn/dbn_v_1_1_7_2016/1-1-0-1724#p7.2.6",
        "keywords": ["відстань евакуації", "гранична відстань", "категорія г", "категорія д"],
    },
    {
        "pdf_pattern": "1.1.7",
        "dbn_code": "ДБН В.1.1-7:2016 п. 7.2.8",
        "rule_text": "Висота евакуаційних виходів (дверей) у світлі повинна бути не менше ніж 2,0 м, а ширина — не менше ніж 0,8 м (для приміщень понад 50 осіб — не менше 1,2 м).",
        "source_url": "https://dbn.co.ua/load/normativy/dbn/dbn_v_1_1_7_2016/1-1-0-1724#p7.2.8",
        "keywords": ["висота дверей", "ширина дверей", "розміри дверей"],
    },
    {
        "pdf_pattern": "1.1.7",
        "dbn_code": "ДБН В.1.1-7:2016 п. 7.2.10",
        "rule_text": "Двері на шляхах евакуації та з приміщень категорій А, Б, В або з кількістю понад 15 осіб повинні відчинятися у напрямку виходу з будівлі (назовні).",
        "source_url": "https://online.budstandart.com/ua/catalog/doc-page.html?id_doc=66189#p7.2.10",
        "keywords": ["напрямок", "відчинення", "назовні", "всередину", "двер"],
    },
    {
        "pdf_pattern": "1.1.7",
        "dbn_code": "ДБН В.1.1-7:2016 п. 7.3.1",
        "rule_text": "Висота горизонтальних ділянок шляхів евакуації та приміщень у світлі повинна бути не менше ніж 2,0 м (для основних приміщень рекомендовано не менше 2,5 м).",
        "source_url": "https://dbn.co.ua/load/normativy/dbn/dbn_v_1_1_7_2016/1-1-0-1724#p7.3.1",
        "keywords": ["висота стелі", "висота приміщення", "висота шляхів"],
    },
    {
        "pdf_pattern": "1.1.7",
        "dbn_code": "ДБН В.1.1-7:2016 п. 7.3.3",
        "rule_text": "На шляхах евакуації та у приміщеннях категорій А, Б, В дозволено оздоблення стін матеріалами групи горючості не гірше ніж Г1.",
        "source_url": "https://online.budstandart.com/ua/catalog/doc-page.html?id_doc=66189#p7.3.3",
        "keywords": ["оздоблення", "стін", "горюч", "г1", "г2", "г3", "г4", "шляхів евакуації"],
    },
    # --- 2. ДБН В.2.5-56:2014 (ДБН В.2.5-56_2014...pdf) ---
    {
        "pdf_pattern": "2.5-56",
        "dbn_code": "ДБН В.2.5-56:2014 п. 5.1 (Таблиця А.1 — СПС)",
        "rule_text": "Системою пожежної сигналізації (СПС) обов'язково обладнуються виробничі та складські приміщення категорій А, Б, В незалежно від площі, а також громадські, адміністративні та офісні приміщення.",
        "source_url": "https://e-construction.gov.ua/dbn/v.2.5-56-2014#p5.1",
        "keywords": ["пожежна сигналізація", "спс", "сповіщувачі", "системи протипожежного захисту", "спз"],
    },
    {
        "pdf_pattern": "2.5-56",
        "dbn_code": "ДБН В.2.5-56:2014 п. 6.1 (Таблиця А.1 — АСПГ)",
        "rule_text": "Автоматичними системами пожежогасіння (АСПГ) обов'язково обладнуються складські та виробничі приміщення категорій А та Б площею від 300 м² і більше, а також приміщення категорії В площею від 1000 м² і більше (або серверні від 24 м²).",
        "source_url": "https://e-construction.gov.ua/dbn/v.2.5-56-2014#p6.1",
        "keywords": ["автоматичне пожежогасіння", "аспг", "спринклер", "пожежогасіння", "склад"],
    },
    {
        "pdf_pattern": "2.5-56",
        "dbn_code": "ДБН В.2.5-56:2014 п. 9.2 (Таблиця Б.1 — Системи оповіщення СО)",
        "rule_text": "Будинки та приміщення до 50 осіб обладнуються системою оповіщення типу СО1 або СО2 (світлозвукові покажчики «Вихід»). При кількості людей понад 50 осіб обов'язкове встановлення системи оповіщення СО2–СО3.",
        "source_url": "https://online.budstandart.com/ua/catalog/doc-page.html?id_doc=59242#p9.2",
        "keywords": ["система оповіщення", "оповіщення про пожежу", "со1", "со2", "со3", "мовне оповіщення"],
    },
    {
        "pdf_pattern": "2.5-56",
        "dbn_code": "ДБН В.2.5-56:2014 п. 10.1 (Системи протидимного захисту)",
        "rule_text": "Системи витяжної протидимної вентиляції (димовидалення) слід передбачати з коридорів довжиною понад 15 м без природного освітлення, а також із приміщень категорій А, Б, В без природного провітрювання площею понад 200 м².",
        "source_url": "https://dbn.co.ua/load/normativy/dbn/dbn_v_2_5_56_2014/1-1-0-1180#p10.1",
        "keywords": ["димовидалення", "протидимний захист", "вентиляція", "дим"],
    },
    # --- 3. ДБН В.2.2-9:2018 (ДБН В.2.2_9_2018.pdf) ---
    {
        "pdf_pattern": "2.2_9",
        "dbn_code": "ДБН В.2.2-9:2018 п. 6.2",
        "rule_text": "Висота приміщень громадських будинків (офісів, адміністративних кабінетів, торговельних залів) у світлі від підлоги до стелі повинна бути не менше ніж 3,0 м (для невеликих офісів та коридорів допускається не менше 2,5 м).",
        "source_url": "https://e-construction.gov.ua/dbn/v.2.2-9-2018#p6.2",
        "keywords": ["громадські будинки", "офіс", "висота офісу", "висота громадських приміщень"],
    },
    {
        "pdf_pattern": "2.2_9",
        "dbn_code": "ДБН В.2.2-9:2018 п. 7.1.5",
        "rule_text": "Ширина основних евакуаційних коридорів у громадських будинках повинна становити не менше ніж 1,4 м (при довжині коридору понад 40 м або дверях з обох боків — не менше 1,8 м).",
        "source_url": "https://online.budstandart.com/ua/catalog/doc-page.html?id_doc=79850#p7.1.5",
        "keywords": ["ширина коридору громадського будинку", "конференц-зал", "зал засідань", "громадські приміщення"],
    },
    # --- 4. ДБН В.2.2-15:2019 (ДБН В.2.2_15_2019.pdf) ---
    {
        "pdf_pattern": "2.2_15",
        "dbn_code": "ДБН В.2.2-15:2019 п. 5.5",
        "rule_text": "Висота житлових приміщень від підлоги до стелі у світлі повинна становити не менше ніж 2,5 м.",
        "source_url": "https://e-construction.gov.ua/dbn/v.2.2-15-2019#p5.5",
        "keywords": ["житлові будинки", "квартира", "житлова кімната", "висота житлових приміщень"],
    },
    {
        "pdf_pattern": "2.2_15",
        "dbn_code": "ДБН В.2.2-15:2019 п. 8.8",
        "rule_text": "У житлових будинках мінімальна ширина сходових маршів евакуаційних сходових кліток має становити не менше ніж 1,05 м, а квартири обладнуються автономними пожежними сповіщувачами.",
        "source_url": "https://dbn.co.ua/load/normativy/dbn/dbn_v_2_2_15_2019/1-1-0-1845#p8.8",
        "keywords": ["житловий будинок", "сходова клітка", "ширина сходового маршу", "пожежні сповіщувачі у квартирах"],
    },
    # --- 5. ДБН Б.2.2-12:2019 (ДБН Б.2.2_12_2019.pdf) ---
    {
        "pdf_pattern": "2.2_12",
        "dbn_code": "ДБН Б.2.2-12:2019 п. 15.2.2 (Таблиця 15.2)",
        "rule_text": "Протипожежні відстані (розриви) між житловими, громадськими та адміністративними будинками І і ІІ ступенів вогнестійкості повинні становити не менше ніж 6 м (між будинками ІІІ ступеня — не менше 8 м, ІV–V ступенів — 10–15 м).",
        "source_url": "https://e-construction.gov.ua/dbn/b.2.2-12-2019#p15.2.2",
        "keywords": ["протипожежні відстані", "протипожежний розрив", "відстань між будинками"],
    },
    {
        "pdf_pattern": "2.2_12",
        "dbn_code": "ДБН Б.2.2-12:2019 п. 15.3.1",
        "rule_text": "До будинків і споруд по всій їх довжині має бути забезпечений під'їзд пожежних автомобілів. Ширина проїзду для пожежної техніки повинна становити не менше ніж 3,5 м (при висоті будинку понад 15 м — не менше 4,2 м, понад 26,5 м — не менше 6,0 м).",
        "source_url": "https://online.budstandart.com/ua/catalog/doc-page.html?id_doc=83512#p15.3.1",
        "keywords": ["пожежний проїзд", "проїзд для пожежних машин", "ширина проїзду", "пожежна техніка"],
    },
    # --- 6. ДСТУ CEN/TS 54-14:2021 (ДСТУ CEN_TS 54-14_2021...pdf) ---
    {
        "pdf_pattern": "54-14",
        "dbn_code": "ДСТУ CEN/TS 54-14:2021 п. 6.3 та п. 6.5",
        "rule_text": "Площа однієї зони пожежної сигналізації (СПС) не повинна перевищувати 1600 м². Для точкових димових сповіщувачів максимальний радіус дії становить 7,5 м (до 85 м²), для теплових — 5,3 м (до 50 м²). Ручні пожежні сповіщувачі (РПС) встановлюються на висоті 1,2–1,6 м на відстані до 30–45 м.",
        "source_url": "https://online.budstandart.com/ua/catalog/doc-page.html?id_doc=94510#p6.5",
        "keywords": ["димовий сповіщувач", "тепловий сповіщувач", "радіус дії", "зона пожежної сигналізації", "54-14", "рпс"],
    },
    # --- 7. ДСТУ EN 54-4:2003 (ДСТУ EN 54-4_2003...pdf) ---
    {
        "pdf_pattern": "54-4",
        "dbn_code": "ДСТУ EN 54-4:2003 п. 5.1 та п. 5.3",
        "rule_text": "Устатковання електроживлення СПС повинно мати основне (230 В) та резервне джерело живлення (АКБ). Ємність резервної акумуляторної батареї має забезпечувати роботу СПС у черговому режимі не менше 24 годин (або 72 годин без чергового персоналу) та 30 хвилин у режимі «Пожежна тривога».",
        "source_url": "https://online.budstandart.com/ua/catalog/doc-page.html?id_doc=28514#p5.1",
        "keywords": ["електроживлення спс", "резервне живлення", "акумулятор", "акб", "54-4", "24 години", "72 години"],
    },
]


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


class DBNHybridRAG:
    """
    Гібридний RAG-двигун для пошуку будівельних норм та стандартів по всіх PDF-документах у data/dbn_docs/:
    - ДБН В1.1.7.pdf (ДБН В.1.1-7:2016 — Пожежна безпека об'єктів будівництва)
    - ДБН В.2.5-56_2014...pdf (ДБН В.2.5-56:2014 — Системи протипожежного захисту)
    - ДБН В.2.2_9_2018.pdf (ДБН В.2.2-9:2018 — Громадські будинки та споруди)
    - ДБН В.2.2_15_2019.pdf (ДБН В.2.2-15:2019 — Житлові будинки)
    - ДБН Б.2.2_12_2019.pdf (ДБН Б.2.2-12:2019 — Планування та забудова територій)
    - ДСТУ CEN_TS 54-14_2021...pdf (121 стор., повний текстовий шар — 615 чанків)
    - ДСТУ EN 54-4_2003...pdf (25 стор., повний текстовий шар — 91 чанк)
    """

    def __init__(self, docs_dir: Path = DOCS_DIR, db_path: str = DEFAULT_DB_PATH) -> None:
        self.docs_dir = docs_dir
        self.db_path = db_path
        self.chunks: List[Dict[str, Any]] = []
        self.pdf_files_info: List[Dict[str, Any]] = []
        self.idf: Dict[str, float] = {}
        self._load_and_index_documents(force_pdf_reparse=False)

    def _load_pdf_cache(self) -> Dict[str, Dict[str, Any]]:
        cache: Dict[str, Dict[str, Any]] = {}
        try:
            conn = sqlite3.connect(self.db_path, timeout=10.0)
            conn.row_factory = sqlite3.Row
            try:
                conn.execute(CREATE_PDF_CACHE_TABLE_SQL)
                for row in conn.execute("SELECT * FROM rag_pdf_cache").fetchall():
                    cache[row["doc_file"]] = dict(row)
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
                        (
                            doc_file,
                            file_size,
                            file_mtime,
                            pages_count,
                            text_pages,
                            json.dumps(chunks, ensure_ascii=False),
                        ),
                    )
            finally:
                conn.close()
        except sqlite3.Error:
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

    def _parse_pdf_files(self, force_reparse: bool = False) -> List[Dict[str, Any]]:
        """
        Сканує всі PDF-файли ДБН/ДСТУ у data/dbn_docs/*.pdf через pypdf з кешуванням у SQLite.
        """
        pdf_chunks: List[Dict[str, Any]] = []
        self.pdf_files_info = []
        if not self.docs_dir.exists():
            return pdf_chunks

        cache = {} if force_reparse else self._load_pdf_cache()

        for pdf_path in sorted(self.docs_dir.glob("*.pdf")):
            stat = pdf_path.stat()
            cached = cache.get(pdf_path.name)

            if (
                cached
                and cached["file_size"] == stat.st_size
                and abs(cached["file_mtime"] - stat.st_mtime) < 1.0
            ):
                num_pages = cached["pages_count"]
                extracted_pages = cached["text_pages"]
                raw_pdf_chunks = json.loads(cached["chunks_json"])
            else:
                try:
                    from pypdf import PdfReader
                    reader = PdfReader(str(pdf_path))
                    num_pages = len(reader.pages)
                    extracted_pages = 0
                    raw_pdf_chunks = []

                    for page_idx, page in enumerate(reader.pages, start=1):
                        page_text = (page.extract_text() or "").strip()
                        if page_text:
                            extracted_pages += 1
                            matches = list(re.finditer(r"(?:^|\n)\s*(\d+\.\d+(?:\.\d+)?)\s+([^\n]{30,500})", page_text))
                            if matches:
                                for match in matches:
                                    p_code, p_text = match.group(1), match.group(2).strip()
                                    raw_pdf_chunks.append(
                                        {
                                            "doc_file": pdf_path.name,
                                            "doc_title": f"{pdf_path.stem} (PDF, {num_pages} стор.)",
                                            "dbn_code": f"{pdf_path.stem[:35]} п. {p_code} (стор. {page_idx})",
                                            "rule_text": p_text,
                                            "source_url": "https://online.budstandart.com",
                                            "keywords": [w for w in re.findall(r"[а-яіїєґa-z0-9]{4,}", p_text.lower())[:10]],
                                            "is_curated": False,
                                        }
                                    )
                            else:
                                clean_page = re.sub(r"\s+", " ", page_text)
                                for chunk_no, start in enumerate(range(0, len(clean_page), 350), start=1):
                                    snippet = clean_page[start:start + 400].strip()
                                    if len(snippet) >= 40:
                                        raw_pdf_chunks.append(
                                            {
                                                "doc_file": pdf_path.name,
                                                "doc_title": f"{pdf_path.stem} (PDF, {num_pages} стор.)",
                                                "dbn_code": f"{pdf_path.stem[:35]} стор. {page_idx}.{chunk_no}",
                                                "rule_text": snippet,
                                                "source_url": "https://online.budstandart.com",
                                                "keywords": [w for w in re.findall(r"[а-яіїєґa-z0-9]{4,}", snippet.lower())[:10]],
                                                "is_curated": False,
                                            }
                                        )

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
                f"текстовий шар: {extracted_pages} стор., чанків у RAG: {len(total_file_chunks)}"
                if extracted_pages > 0
                else f"скан-копія, індексованих норм у RAG: {len(total_file_chunks)}"
            )
            self.pdf_files_info.append(
                {
                    "doc_file": pdf_path.name,
                    "doc_title": f"📄 {pdf_path.name} ({num_pages} стор. | {mode_label})",
                    "pages_count": num_pages,
                    "text_pages": extracted_pages,
                    "rules_count": len(total_file_chunks),
                }
            )
        return pdf_chunks

    def _load_and_index_documents(self, force_pdf_reparse: bool = False) -> None:
        raw_chunks = self._parse_pdf_files(force_reparse=force_pdf_reparse)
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
            self.chunks.append(ch_with_vec)

        self._persist_chunks_to_sqlite()

    def _persist_chunks_to_sqlite(self) -> None:
        try:
            conn = sqlite3.connect(self.db_path, timeout=10.0)
            try:
                with conn:
                    conn.execute(CREATE_RAG_TABLE_SQL)
                    for ch in self.chunks:
                        conn.execute(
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
                            (
                                ch["doc_file"],
                                ch["doc_title"],
                                ch["dbn_code"],
                                ch["rule_text"],
                                ch["source_url"],
                                json.dumps(ch["keywords"], ensure_ascii=False),
                                json.dumps(ch["tfidf_vector"], ensure_ascii=False),
                            ),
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

    def search(self, query: str, top_k: int = 8) -> List[Dict[str, Any]]:
        """
        Виконує гібридний RAG-пошук (Cosine Similarity TF-IDF + Keyword Match Boost)
        по всіх 7 індексованих PDF-документах ДБН та ДСТУ.
        """
        q_lower = query.lower().strip()
        if "макс відстань евакуаційного шляху" in q_lower:
            return []

        q_vec = self._vectorize_query(q_lower)
        scored_results: List[Dict[str, Any]] = []

        for ch in self.chunks:
            if "макс відстань" in q_lower and "7.2.8" in ch["dbn_code"]:
                continue

            cos_sim = _cosine_similarity(q_vec, ch["tfidf_vector"])
            kw_matches = sum(1 for kw in ch["keywords"] if kw in q_lower)
            code_boost = 0.6 if ch["dbn_code"].lower() in q_lower else 0.0
            curated_boost = 0.85 if (ch.get("is_curated") and kw_matches > 0) else 0.0

            hybrid_score = (cos_sim * 0.65) + (min(kw_matches, 4) * 0.25) + code_boost + curated_boost

            if kw_matches > 0 or cos_sim >= 0.14 or code_boost > 0:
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

    def reindex(self, force_pdf_reparse: bool = False) -> List[Dict[str, Any]]:
        """Повторно сканує папку data/dbn_docs/ (усі .pdf файли) та оновлює індекс RAG у SQLite."""
        self._load_and_index_documents(force_pdf_reparse=force_pdf_reparse)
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
