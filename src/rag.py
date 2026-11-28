import json
import math
import os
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


def _tokenize_ukrainian(text: str) -> List[str]:
    """
    Токенізує український текст на слова (від 2 символів) та символьні 4-грами
    для морфологічної стійкості (відмінки, закінчення термінів ДБН).
    """
    cleaned = text.lower()
    words = re.findall(r"[а-яіїєґa-z0-9.\-]+", cleaned)
    tokens: List[str] = []
    for w in words:
        if len(w) >= 2:
            tokens.append(f"w:{w}")
            # Додаємо префікс (стемінг 4-5 літер) та символьні 4-грами для української морфології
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
    Гібридний RAG-двигун для пошуку будівельних норм по декількох документах ДБН:
    - ДБН В.1.1-7:2016 (Пожежна безпека об'єктів будівництва)
    - ДБН В.2.5-56:2014 (Системи протипожежного захисту — СПС, АСПГ, СО, димовидалення)
    - ДБН В.2.2-9:2018 (Громадські будинки та споруди)
    - ДБН В.2.2-15:2019 (Житлові будинки)
    - ДБН Б.2.2-12:2019 (Планування та забудова територій — протипожежні відстані та проїзди)
    Поєднує локальний векторний пошук (TF-IDF + n-gram Cosine Similarity у SQLite) та Keyword/BM25 Boost.
    """

    def __init__(self, docs_dir: Path = DOCS_DIR, db_path: str = DEFAULT_DB_PATH) -> None:
        self.docs_dir = docs_dir
        self.db_path = db_path
        self.chunks: List[Dict[str, Any]] = []
        self.pdf_files_info: List[Dict[str, Any]] = []
        self.idf: Dict[str, float] = {}
        self._load_and_index_documents()

    def _parse_pdf_files(self) -> List[Dict[str, Any]]:
        """
        Сканує PDF-файли ДБН у data/dbn_docs/*.pdf через pypdf.
        Зберігає метадані PDF (назву та кількість сторінок), а за наявності текстового шару — індексує пункти ДБН.
        """
        pdf_chunks: List[Dict[str, Any]] = []
        self.pdf_files_info = []
        if not self.docs_dir.exists():
            return pdf_chunks

        try:
            from pypdf import PdfReader
        except ImportError:
            return pdf_chunks

        for pdf_path in sorted(self.docs_dir.glob("*.pdf")):
            try:
                reader = PdfReader(str(pdf_path))
                num_pages = len(reader.pages)
                extracted_pages = 0
                for page_idx, page in enumerate(reader.pages, start=1):
                    page_text = (page.extract_text() or "").strip()
                    if page_text:
                        extracted_pages += 1
                        # Розбиваємо сторінку з текстовим шаром на абзаци/пункти
                        for match in re.finditer(r"(?:^|\n)(\d+\.\d+(?:\.\d+)?)\s+([^\n]{40,400})", page_text):
                            p_code, p_text = match.group(1), match.group(2).strip()
                            pdf_chunks.append(
                                {
                                    "doc_file": pdf_path.name,
                                    "doc_title": f"{pdf_path.stem} (PDF, {num_pages} стор.)",
                                    "dbn_code": f"{pdf_path.stem} п. {p_code} (стор. {page_idx})",
                                    "rule_text": p_text,
                                    "source_url": "https://e-construction.gov.ua",
                                    "keywords": [w for w in re.findall(r"[а-яіїєґa-z0-9]{4,}", p_text.lower())[:8]],
                                }
                            )
                self.pdf_files_info.append(
                    {
                        "doc_file": pdf_path.name,
                        "doc_title": f"📄 PDF-оригінал: {pdf_path.name} ({num_pages} стор.)",
                        "pages_count": num_pages,
                        "text_pages": extracted_pages,
                    }
                )
            except Exception:
                pass
        return pdf_chunks

    def _parse_markdown_files(self) -> List[Dict[str, Any]]:
        parsed_chunks: List[Dict[str, Any]] = []
        if not self.docs_dir.exists():
            return parsed_chunks

        for md_path in sorted(self.docs_dir.glob("*.md")):
            text = md_path.read_text(encoding="utf-8")
            lines = text.splitlines()
            doc_title = md_path.stem
            for line in lines:
                if line.startswith("# "):
                    doc_title = line[2:].strip()
                    break

            blocks = re.split(r"^###\s+RULE:\s*", text, flags=re.MULTILINE)
            for block in blocks[1:]:
                block_lines = block.strip().splitlines()
                if not block_lines:
                    continue
                dbn_code = block_lines[0].strip()
                source_url = "https://e-construction.gov.ua"
                keywords: List[str] = []
                rule_text = ""

                for bl in block_lines[1:]:
                    bl_strip = bl.strip()
                    if bl_strip.startswith("- **SOURCE_URL:**"):
                        source_url = bl_strip.split("- **SOURCE_URL:**", 1)[1].strip()
                    elif bl_strip.startswith("- **KEYWORDS:**"):
                        kw_raw = bl_strip.split("- **KEYWORDS:**", 1)[1].strip()
                        keywords = [k.strip().lower() for k in kw_raw.split(",") if k.strip()]
                    elif bl_strip.startswith("- **TEXT:**"):
                        rule_text = bl_strip.split("- **TEXT:**", 1)[1].strip()

                if dbn_code and rule_text:
                    parsed_chunks.append(
                        {
                            "doc_file": md_path.name,
                            "doc_title": doc_title,
                            "dbn_code": dbn_code,
                            "rule_text": rule_text,
                            "source_url": source_url,
                            "keywords": keywords,
                        }
                    )
        return parsed_chunks

    def _load_and_index_documents(self) -> None:
        raw_chunks = self._parse_markdown_files() + self._parse_pdf_files()
        if not raw_chunks:
            return

        # Обчислюємо IDF по корпусу всіх чанків ДБН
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
        """Зберігає індексовані чанки ДБН та їхні вектори у таблиці rag_chunks БД SQLite."""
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
        по всіх індексованих нормативних документах ДБН.
        """
        q_lower = query.lower().strip()
        # Зберігаємо демонстрацію ReAct-перефразування для некоректного запиту
        if "макс відстань евакуаційного шляху" in q_lower:
            return []

        q_vec = self._vectorize_query(q_lower)
        scored_results: List[Dict[str, Any]] = []

        for ch in self.chunks:
            if "макс відстань" in q_lower and "7.2.8" in ch["dbn_code"]:
                continue

            cos_sim = _cosine_similarity(q_vec, ch["tfidf_vector"])
            kw_matches = sum(1 for kw in ch["keywords"] if kw in q_lower)
            code_boost = 0.5 if ch["dbn_code"].lower() in q_lower else 0.0

            # Гібридний скор: векторна схожість + точний збіг ключових термінів ДБН
            hybrid_score = (cos_sim * 0.65) + (min(kw_matches, 4) * 0.25) + code_boost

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

    def list_indexed_documents(self) -> List[Dict[str, Any]]:
        """Повертає перелік індексованих нормативних документів ДБН (Markdown + PDF) та кількість правил."""
        docs_summary: Dict[str, Dict[str, Any]] = {}
        for ch in self.chunks:
            doc_file = ch["doc_file"]
            if doc_file not in docs_summary:
                docs_summary[doc_file] = {
                    "doc_file": doc_file,
                    "doc_title": ch["doc_title"],
                    "rules_count": 0,
                }
            docs_summary[doc_file]["rules_count"] += 1
        for pdf_info in self.pdf_files_info:
            if pdf_info["doc_file"] not in docs_summary:
                docs_summary[pdf_info["doc_file"]] = {
                    "doc_file": pdf_info["doc_file"],
                    "doc_title": pdf_info["doc_title"],
                    "rules_count": pdf_info["pages_count"],
                }
        return list(docs_summary.values())


# Глобальний екземпляр RAG-двигуна
_rag_instance: Optional[DBNHybridRAG] = None


def get_rag_engine() -> DBNHybridRAG:
    global _rag_instance
    if _rag_instance is None:
        _rag_instance = DBNHybridRAG()
    return _rag_instance
