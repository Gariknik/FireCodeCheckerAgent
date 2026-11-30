import asyncio
import os
import tempfile
import unittest
from unittest.mock import patch, MagicMock, AsyncMock
from pydantic import ValidationError
from telegram.error import BadRequest

from src.schemas import BuildingRoomInput, DefectItem, FireSafetyReportOutput
from src.bot import start_cmd, memory_cmd, reset_cmd, dbn_cmd, logs_cmd, handle_message, safe_reply_text
from src.tools import (
    search_fire_code_web,
    send_telegram_report,
    log_inspection_result,
    _is_whitelisted_url,
)
from src.agent import FireCodeCheckerAgent
from src.rag import get_rag_engine
from src.console_style import colorize_react_block
from src.database import (
    init_db,
    insert_inspection_log,
    fetch_recent_logs,
    fetch_db_summary_stats,
    format_logs_for_console,
    get_user_session,
    get_chat_history,
    clear_user_session,
)


class TestFireCodeCheckerAgent(unittest.TestCase):
    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.test_db_path = os.path.join(self.temp_dir.name, "test_agent_memory.db")
        init_db(self.test_db_path)
        self.agent = FireCodeCheckerAgent(db_path=self.test_db_path)
        self.env_patcher = patch.dict(
            os.environ,
            {"TELEGRAM_BOT_TOKEN": "YOUR_BOT_TOKEN", "DISABLE_LIVE_LLM": "1"},
        )
        self.env_patcher.start()

    def tearDown(self) -> None:
        self.env_patcher.stop()
        self.temp_dir.cleanup()

    # -------------------------------------------------------------------------
    # 1. Тести Pydantic-схем (src/schemas.py)
    # -------------------------------------------------------------------------
    def test_building_room_input_validation_and_optional_category(self) -> None:
        valid = BuildingRoomInput(
            room_name="Складський комплекс",
            category="в",
            area_sqm=250.0,
            height_m=3.0,
            occupancy=15,
            doors_count=2,
            door_height_m=2.1,
            door_width_m=0.9,
            door_opening="назовні",
            wall_finish="Г1",
            evac_distance_m=20.0,
            sps_installed=True,
            aspg_installed=False,
            fire_distance_m=8.0,
            fire_road_width_m=4.0,
        )
        self.assertEqual(valid.category, "В")
        self.assertEqual(valid.occupancy, 15)
        self.assertTrue(valid.sps_installed)

        no_cat = BuildingRoomInput(room_name="Офіс 302", area_sqm=40.0, occupancy=20)
        self.assertIsNone(no_cat.category)
        self.assertEqual(no_cat.occupancy, 20)

        latin_cat = BuildingRoomInput(room_name="Цех", category="A", area_sqm=50.0)
        self.assertEqual(latin_cat.category, "А")

        with self.assertRaises(ValidationError):
            BuildingRoomInput(room_name="Тест", category="В", area_sqm=-10.0)

        with self.assertRaises(ValidationError):
            BuildingRoomInput(room_name="Тест", category="Ж", area_sqm=50.0)

        with self.assertRaises(ValidationError):
            BuildingRoomInput(room_name="Тест", area_sqm=50.0, occupancy=-5)

    def test_fire_safety_report_output_formatting_and_markdown_escape(self) -> None:
        passed_report = FireSafetyReportOutput(
            room_name="Серверна",
            status="PASSED",
            defects_count=0,
            summary_text="Норма",
            defects=[],
            verified_sources=["https://dbn.co.ua/load/dbn_v_1_1_7_2016"],
            user_name="Ігор",
        )
        msg_passed = passed_report.format_telegram_message()
        self.assertIn("🟢 РЕЗУЛЬТАТ НОРМАТИВНОГО АУДИТУ", msg_passed)
        self.assertIn("👤 Користувач: Ігор", msg_passed)
        self.assertIn("ВІДПОВІДАЄ НОРМАМ", msg_passed)
        self.assertIn(r"dbn\_v\_1\_1\_7\_2016", msg_passed)

        failed_report = FireSafetyReportOutput(
            room_name="Склад",
            status="FAILED",
            defects_count=1,
            summary_text="Порушення",
            defects=[
                DefectItem(
                    parameter="Відстань евакуації",
                    actual_value="35 м",
                    required_value="не більше 25 м",
                    dbn_code="ДБН В.1.1-7:2016 п. 7.2.5",
                    source_url="https://e-construction.gov.ua/dbn/v.1.1-7-2016#p7.2.5",
                )
            ],
            verified_sources=["https://online.budstandart.com/ua/doc?id_doc=66189"],
        )
        msg_failed = failed_report.format_telegram_message()
        self.assertIn("🔴 РЕЗУЛЬТАТ НОРМАТИВНОГО АУДИТУ", msg_failed)
        self.assertIn("[ДБН В.1.1-7:2016 п. 7.2.5](https://e-construction.gov.ua/dbn/v.1.1-7-2016#p7.2.5)", msg_failed)
        self.assertIn(r"id\_doc=66189", msg_failed)

    # -------------------------------------------------------------------------
    # 2. Тести парсера природної мови (extract_room_input у src/agent.py)
    # -------------------------------------------------------------------------
    def test_extract_room_input_all_parameters_and_variants(self) -> None:
        text1 = (
            "Перевірити приміщення: Конференц-зал, площа 85,5 кв.м, "
            "кількість людей в приміщенні — 55, висота стелі 3,2м, "
            "двері 0,9х2,1м, 2 виходи, назовні, оздоблення стін — Г1, відстань до виходу — 18м"
        )
        room1, _, _ = self.agent.extract_room_input(text1)
        self.assertEqual(room1.room_name, "Конференц-зал")
        self.assertIsNone(room1.category)
        self.assertEqual(room1.area_sqm, 85.5)
        self.assertEqual(room1.occupancy, 55)
        self.assertEqual(room1.height_m, 3.2)
        self.assertEqual(room1.door_width_m, 0.9)
        self.assertEqual(room1.door_height_m, 2.1)
        self.assertEqual(room1.doors_count, 2)
        self.assertEqual(room1.door_opening, "назовні")
        self.assertEqual(room1.wall_finish, "Г1")
        self.assertEqual(room1.evac_distance_m, 18.0)

        text2 = (
            "Об'єкт: Цех пакування, категорія Б, площа 150 м2, 40 осіб, "
            "виходів: 1, ширина дверей 0.75м, висота дверей 1.9м, всередину, Г2, без СПС, пожежний проїзд 3.0м"
        )
        room2, _, _ = self.agent.extract_room_input(text2)
        self.assertEqual(room2.room_name, "Цех пакування")
        self.assertEqual(room2.category, "Б")
        self.assertEqual(room2.occupancy, 40)
        self.assertEqual(room2.doors_count, 1)
        self.assertEqual(room2.door_width_m, 0.75)
        self.assertEqual(room2.door_height_m, 1.9)
        self.assertEqual(room2.door_opening, "всередину")
        self.assertEqual(room2.wall_finish, "Г2")
        self.assertFalse(room2.sps_installed)
        self.assertEqual(room2.fire_road_width_m, 3.0)

    # -------------------------------------------------------------------------
    # 3. Тести мультидокументного RAG-двигуна (src/rag.py) та білого списку (src/tools.py)
    # -------------------------------------------------------------------------
    def test_multi_dbn_rag_engine_indexing_and_retrieval(self) -> None:
        rag = get_rag_engine()
        docs = rag.list_indexed_documents()
        doc_files = {d["doc_file"] for d in docs}
        self.assertIn("ДБН В1.1.7.pdf", doc_files)
        self.assertIn("ДБН В.2.2_9_2018.pdf", doc_files)
        self.assertIn("ДБН В.2.2_15_2019.pdf", doc_files)
        self.assertIn("ДБН Б.2.2_12_2019.pdf", doc_files)
        self.assertTrue(any("2.5-56" in f for f in doc_files))
        self.assertTrue(any("54-14" in f for f in doc_files))
        self.assertTrue(any("54-4" in f for f in doc_files))

        # Пошук по ДБН В.2.5-56:2014 (АСПГ)
        res_aspg = search_fire_code_web("автоматичне пожежогасіння АСПГ склад")
        self.assertTrue(any("В.2.5-56:2014" in r["dbn_code"] for r in res_aspg))

        # Пошук по ДБН В.2.2-9:2018 (Громадські будинки)
        res_pub = search_fire_code_web("ширина коридору громадського будинку")
        self.assertTrue(any("В.2.2-9:2018" in r["dbn_code"] for r in res_pub))

        # Пошук по ДБН В.2.2-15:2019 (Житлові будинки)
        res_res = search_fire_code_web("висота житлових приміщень квартира")
        self.assertTrue(any("В.2.2-15:2019" in r["dbn_code"] for r in res_res))

        # Пошук по ДБН Б.2.2-12:2019 (Пожежний проїзд)
        res_road = search_fire_code_web("ширина проїзду для пожежних машин")
        self.assertTrue(any("Б.2.2-12:2019" in r["dbn_code"] for r in res_road))

    def test_search_fire_code_web_whitelist_and_rephrasing(self) -> None:
        self.assertTrue(_is_whitelisted_url("https://e-construction.gov.ua/dbn"))
        self.assertTrue(_is_whitelisted_url("https://online.budstandart.com/doc"))
        self.assertTrue(_is_whitelisted_url("https://dbn.co.ua/load"))
        self.assertFalse(_is_whitelisted_url("https://fake-fire-norms.com/dbn"))

        res_empty = search_fire_code_web("ДБН В.1.1-7:2016 макс відстань евакуаційного шляху категорія В")
        self.assertEqual(res_empty, [])

        res_found = search_fire_code_web("ДБН В.1.1-7:2016 гранична відстань евакуації категорія В")
        self.assertTrue(len(res_found) >= 1)
        self.assertTrue(any("7.2.5" in r["dbn_code"] for r in res_found))
        for r in res_found:
            self.assertTrue(_is_whitelisted_url(r["source_url"]))

    # -------------------------------------------------------------------------
    # 4. Тести всіх нормативних правил ДБН (evaluate_compliance)
    # -------------------------------------------------------------------------
    def test_evaluate_compliance_evacuation_distances_by_category(self) -> None:
        r_a = BuildingRoomInput(room_name="Цех А", category="А", area_sqm=50.0, evac_distance_m=20.0)
        rep_a, _, _ = self.agent.evaluate_compliance(r_a, [])
        self.assertEqual(rep_a.status, "FAILED")
        self.assertIn("7.2.4", rep_a.defects[0].dbn_code)

        r_v = BuildingRoomInput(room_name="Склад В", category="В", area_sqm=100.0, evac_distance_m=35.0)
        rep_v, _, _ = self.agent.evaluate_compliance(r_v, [])
        self.assertEqual(rep_v.status, "FAILED")
        self.assertIn("7.2.5", rep_v.defects[0].dbn_code)

        r_d_ok = BuildingRoomInput(room_name="Цех Д", category="Д", area_sqm=100.0, evac_distance_m=40.0)
        rep_d_ok, _, _ = self.agent.evaluate_compliance(r_d_ok, [])
        self.assertEqual(rep_d_ok.status, "PASSED")

        r_d_fail = BuildingRoomInput(room_name="Цех Д", category="Д", area_sqm=100.0, evac_distance_m=60.0)
        rep_d_fail, _, _ = self.agent.evaluate_compliance(r_d_fail, [])
        self.assertEqual(rep_d_fail.status, "FAILED")
        self.assertIn("7.2.6", rep_d_fail.defects[0].dbn_code)

    def test_evaluate_compliance_occupancy_doors_walls_height_and_multi_dbn(self) -> None:
        room = BuildingRoomInput(
            room_name="Логістичний зал",
            category="В",
            area_sqm=1200.0,
            height_m=1.9,
            occupancy=900,
            doors_count=1,
            door_width_m=0.9,
            door_height_m=1.85,
            door_opening="всередину",
            wall_finish="Г3",
            sps_installed=False,
            aspg_installed=False,
            fire_distance_m=4.5,
            fire_road_width_m=3.0,
        )
        report, _, _ = self.agent.evaluate_compliance(room, [])
        self.assertEqual(report.status, "FAILED")
        self.assertEqual(report.defects_count, 11)

    # -------------------------------------------------------------------------
    # 5. Тести пам'яті діалогу (Ім'я користувача + збереження та оновлення параметрів)
    # -------------------------------------------------------------------------
    def test_conversational_memory_user_name_and_context_merging(self) -> None:
        chat_id = 777888999

        # Крок 1: Користувач представляється і надсилає склад з порушенням відстані (35м > 25м)
        msg1 = (
            "Привіт, мене звати Ігор. Перевірити приміщення: Складський комплекс, "
            "площа 250 кв.м, категорія В, оздоблення стін — Г1, відстань до виходу — 35м."
        )
        res1 = self.agent.handle_conversation(chat_id=chat_id, message_text=msg1)
        self.assertTrue(res1["success"])
        self.assertEqual(res1["mode"], "INSPECTION")
        self.assertEqual(res1["user_name"], "Ігор")
        self.assertEqual(res1["report"]["status"], "FAILED")

        # Перевіряємо, що ім'я та параметри збереглися в БД сесії
        session = get_user_session(chat_id, db_path=self.test_db_path)
        self.assertEqual(session["user_name"], "Ігор")
        self.assertEqual(session["room_context"]["room_name"], "Складський комплекс")
        self.assertEqual(session["room_context"]["area_sqm"], 250.0)

        # Крок 2: Користувач надсилає уточнення БЕЗ назви приміщення та площі
        msg2 = "А якщо зменшити відстань евакуації до 20м і додати кількість людей — 30 осіб?"
        res2 = self.agent.handle_conversation(chat_id=chat_id, message_text=msg2)
        self.assertTrue(res2["success"])
        self.assertEqual(res2["mode"], "INSPECTION")
        self.assertEqual(res2["report"]["room_name"], "Складський комплекс")
        self.assertEqual(res2["report"]["status"], "PASSED")
        self.assertEqual(res2["input_model"]["occupancy"], 30)
        self.assertEqual(res2["input_model"]["evac_distance_m"], 20.0)
        self.assertIn("👤 Користувач: Ігор", res2["formatted_telegram_message"])

        # Крок 3: Користувач запитує бота, що він пам'ятає
        msg3 = "Як мене звати і яке приміщення ми зараз перевіряємо?"
        res3 = self.agent.handle_conversation(chat_id=chat_id, message_text=msg3)
        self.assertTrue(res3["success"])
        self.assertEqual(res3["mode"], "CONVERSATION")
        self.assertIn("Ігор", res3["formatted_telegram_message"])
        self.assertIn("Складський комплекс", res3["formatted_telegram_message"])

        # Крок 4: Користувач ставить питання по іншому ДБН (RAG Q&A)
        msg4 = "Яка мінімальна ширина пожежного проїзду за ДБН Б.2.2-12?"
        res4 = self.agent.handle_conversation(chat_id=chat_id, message_text=msg4)
        self.assertTrue(res4["success"])
        self.assertEqual(res4["mode"], "CONVERSATION")
        self.assertIn("ДБН Б.2.2-12:2019", res4["formatted_telegram_message"])
        self.assertIn("3,5 м", res4["formatted_telegram_message"])

        # Перевіряємо історію повідомлень переписки в БД
        history = get_chat_history(chat_id, limit=20, db_path=self.test_db_path)
        self.assertEqual(len(history), 8)  # 4 повідомлення user + 4 відповіді assistant

    # -------------------------------------------------------------------------
    # 6. Тести SQLite БД, фільтрації та консольного виводу логів (src/database.py)
    # -------------------------------------------------------------------------
    def test_sqlite_database_logging_filtering_and_console_formatting(self) -> None:
        insert_inspection_log(
            chat_id=111,
            room_name="Кімната 1",
            status="PASSED",
            defects_count=0,
            summary="ОК",
            model_used="openai/gpt-4o-mini",
            tokens_prompt=500,
            tokens_completion=100,
            estimated_cost_usd=0.0002,
            db_path=self.test_db_path,
        )
        insert_inspection_log(
            chat_id=222,
            room_name="Кімната 2",
            status="FAILED",
            defects_count=2,
            summary="Порушення п. 7.2.5",
            model_used="openai/gpt-4o-mini",
            tokens_prompt=800,
            tokens_completion=200,
            estimated_cost_usd=0.0004,
            db_path=self.test_db_path,
        )

        failed_only = fetch_recent_logs(limit=10, status_filter="FAILED", db_path=self.test_db_path)
        self.assertEqual(len(failed_only), 1)
        self.assertEqual(failed_only[0]["room_name"], "Кімната 2")

        chat_111 = fetch_recent_logs(limit=10, chat_id_filter=111, db_path=self.test_db_path)
        self.assertEqual(len(chat_111), 1)
        self.assertEqual(chat_111[0]["status"], "PASSED")

        stats = fetch_db_summary_stats(db_path=self.test_db_path)
        self.assertEqual(stats["total_inspections"], 2)
        self.assertEqual(stats["passed_count"], 1)
        self.assertEqual(stats["failed_count"], 1)
        self.assertEqual(stats["total_tokens"], 1600)

        all_logs = fetch_recent_logs(limit=10, db_path=self.test_db_path)
        console_table = format_logs_for_console(all_logs, stats=stats, as_json=False)
        self.assertIn("ЖУРНАЛ ПЕРЕВІРОК З БАЗИ ДАНИХ SQLite", console_table)
        self.assertIn("Кімната 1", console_table)
        self.assertIn("Кімната 2", console_table)

        console_json = format_logs_for_console(all_logs, stats=stats, as_json=True)
        self.assertIn('"total_inspections": 2', console_json)

    def test_full_react_inspection_passed_failed_and_validation_error(self) -> None:
        msg_fail = (
            "Перевірити приміщення: Складський комплекс, площа 250 кв.м, категорія В, "
            "оздоблення стін — гіпсокартон Г1, відстань до виходу — 35м."
        )
        res_fail = self.agent.run_react_inspection(chat_id=987654321, message_text=msg_fail, use_memory=False)
        self.assertTrue(res_fail["success"])
        self.assertEqual(res_fail["report"]["status"], "FAILED")
        self.assertEqual(res_fail["report"]["defects_count"], 1)

        msg_pass = (
            "Перевірити приміщення: Офіс 302, площа 60 кв.м, кількість людей в приміщенні — 20 осіб, "
            "оздоблення стін — Г1, відстань до виходу — 15м, двері 0.9х2.1м, назовні."
        )
        res_pass = self.agent.run_react_inspection(chat_id=987654322, message_text=msg_pass, use_memory=False)
        self.assertTrue(res_pass["success"])
        self.assertEqual(res_pass["report"]["status"], "PASSED")

        msg_invalid = "Перевірити приміщення без площі"
        res_err = self.agent.run_react_inspection(chat_id=987654323, message_text=msg_invalid, use_memory=False)
        self.assertFalse(res_err["success"])
        self.assertIn("Помилка валідації вхідних даних", res_err["error"])

    # -------------------------------------------------------------------------
    # 7. Додаткові аудиторські тести крайових випадків (Сесії, OCR-чанкінг, LLM RAG, Console Style)
    # -------------------------------------------------------------------------
    def test_switching_to_new_room_resets_previous_room_defects(self) -> None:
        chat_id = 555666777
        # Об'єкт 1 має дефекти: Г3 та без СПС
        res1 = self.agent.handle_conversation(
            chat_id=chat_id,
            message_text="Перевірити приміщення: Цех 1, площа 150 кв.м, категорія Б, оздоблення стін — Г3, без СПС",
        )
        self.assertEqual(res1["report"]["status"], "FAILED")
        self.assertEqual(res1["report"]["defects_count"], 2)

        # Користувач без /reset починає перевіряти ІНШЕ приміщення ("Офіс 205") — старі дефекти Г3 та без СПС не повинні перенестися!
        res2 = self.agent.handle_conversation(
            chat_id=chat_id,
            message_text="Перевірити приміщення: Офіс 205, площа 45 кв.м, відстань до виходу — 10м",
        )
        self.assertEqual(res2["report"]["room_name"], "Офіс 205")
        self.assertEqual(res2["report"]["status"], "PASSED")
        self.assertEqual(res2["report"]["defects_count"], 0)

        # Перевірка /reset (clear_user_session зі збереженням імені)
        self.agent.handle_conversation(chat_id=chat_id, message_text="Привіт, мене звати Олена")
        clear_user_session(chat_id, keep_name=True, db_path=self.test_db_path)
        sess = get_user_session(chat_id, db_path=self.test_db_path)
        self.assertEqual(sess["user_name"], "Олена")
        self.assertEqual(sess["room_context"], {})

    def test_followup_remediation_of_sps_and_aspg_in_dialogue(self) -> None:
        chat_id = 888999000
        # Крок 1: Логістичний склад 1200 м² категорії В без СПС та без АСПГ -> FAILED (2 дефекти)
        res1 = self.agent.handle_conversation(
            chat_id=chat_id,
            message_text="Перевірити приміщення: Термінал Б, площа 1200 кв.м, категорія В, без СПС, без АСПГ",
        )
        self.assertEqual(res1["report"]["status"], "FAILED")
        self.assertEqual(res1["report"]["defects_count"], 2)

        # Крок 2: Уточнення в діалозі "Додай СПС та встановили АСПГ" -> PASSED (0 дефектів)
        res2 = self.agent.handle_conversation(
            chat_id=chat_id,
            message_text="Додай СПС та встановили АСПГ",
        )
        self.assertEqual(res2["report"]["room_name"], "Термінал Б")
        self.assertEqual(res2["report"]["status"], "PASSED")
        self.assertEqual(res2["report"]["defects_count"], 0)

    def test_ocr_rag_retrieval_across_all_7_pdfs_and_llm_answer_generation(self) -> None:
        rag = get_rag_engine()
        # Перевіряємо, що повний OCR-корпус містить понад 1500 чанків з усіх 7 PDF
        self.assertGreater(len(rag.chunks), 1500)

        # Пошук специфічного пункту з OCR-розпізнаних сторінок ДБН В.2.5-56:2014 (кнопки дистанційного пуску в шафах ПКК)
        hits_pkk = search_fire_code_web("кнопки дистанційного пуску пожежних насосів у шафах пожежних кран-комплектів")
        self.assertTrue(len(hits_pkk) > 0)
        self.assertTrue(any("2.5-56" in h["dbn_code"] for h in hits_pkk))

        # Пошук по ДСТУ CEN/TS 54-14:2021 (радіус дії точкових димових сповіщувачів)
        hits_54_14 = search_fire_code_web("максимальний радіус дії точкових димових пожежних сповіщувачів 54-14")
        self.assertTrue(any("54-14" in h["dbn_code"] for h in hits_54_14))

        # Пошук по ДСТУ EN 54-4:2003 (резервне живлення 24 або 72 години)
        hits_54_4 = search_fire_code_web("час роботи від акумуляторної батареї резервне живлення 24 години 72 години 54-4")
        self.assertTrue(any("54-4" in h["dbn_code"] for h in hits_54_4))

        # Перевірка виклику LLM-генерації та реранкінгу у handle_conversation за допомогою mock
        with patch.object(
            self.agent,
            "_generate_llm_rag_answer",
            return_value=("Експертна LLM-відповідь за ДБН В.2.5-56:2014 п. 11.3.1.4", [0, 1]),
        ):
            res_llm = self.agent.handle_conversation(
                chat_id=123321,
                message_text="Де розміщуються кнопки дистанційного пуску пожежних насосів за ДБН В.2.5-56?",
            )
            self.assertEqual(res_llm["mode"], "CONVERSATION")
            self.assertIn("Експертна LLM-відповідь", res_llm["formatted_telegram_message"])

    def test_console_style_colorize_all_react_block_types(self) -> None:
        sample_trace = (
            "Thought: Тестування gemini-3.5-flash-lite та openai/gpt-4o-mini\n"
            "Validation: BuildingRoomInput(room_name='Тест') -> VALID.\n"
            "Validation Error: Помилка площі\n"
            'Action: search_fire_code_web(query="ДБН")\n'
            "Observation: []\n"
            'Observation: [{"dbn_code": "ДБН В.1.1-7:2016 п. 7.2.5", "rule_text": "25 м", "source_url": "https://e-construction.gov.ua"}]\n'
            "Final Answer: Статус: FAILED"
        )
        colored = colorize_react_block(sample_trace)
        self.assertIn("🧠 Thought:", colored)
        self.assertIn("✅ Validation:", colored)
        self.assertIn("❌ Validation Error:", colored)
        self.assertIn("⚡ Action:", colored)
        self.assertIn("🔎 Observation:", colored)
        self.assertIn("🏁 Final Answer:", colored)

    def test_freeform_questions_with_strict_normative_template(self) -> None:
        # 1. Довільне запитання зі згадкою "категорії В" (без збереженого об'єкта) — має відповісти за шаблоном, а не впасти з ValidationError
        q1 = "Яка максимальна відстань евакуації для приміщення категорії В?"
        res1 = self.agent.handle_conversation(chat_id=900100, message_text=q1)
        self.assertTrue(res1["success"])
        self.assertEqual(res1["mode"], "CONVERSATION")
        self.assertIn("📘 **НОРМАТИВНА ДОВІДКА ЗА ДБН / ДСТУ**", res1["formatted_telegram_message"])
        self.assertIn("Пункт 7.2.5 ДБН В.1.1-7:2016", res1["formatted_telegram_message"])

        # 2. Довільне запитання зі згадкою "60 людей"
        q2 = "Скільки потрібно евакуаційних виходів якщо в залі перебуває 60 людей?"
        res2 = self.agent.handle_conversation(chat_id=900101, message_text=q2)
        self.assertTrue(res2["success"])
        self.assertEqual(res2["mode"], "CONVERSATION")
        self.assertIn("Пункт 7.2.2 ДБН В.1.1-7:2016", res2["formatted_telegram_message"])

        # 3. Довільне запитання про кнопки дистанційного пуску пожежних насосів у шафах ПКК
        q3 = "Де розміщуються кнопки дистанційного пуску пожежних насосів у шафах пожежних кран-комплектів?"
        res3 = self.agent.handle_conversation(chat_id=900102, message_text=q3)
        self.assertTrue(res3["success"])
        self.assertEqual(res3["mode"], "CONVERSATION")
        self.assertIn("📘 **НОРМАТИВНА ДОВІДКА ЗА ДБН / ДСТУ**", res3["formatted_telegram_message"])
        self.assertIn("Пункт 11.3.1.4 ДБН В.2.5-56:2014", res3["formatted_telegram_message"])

    def test_all_telegram_bot_commands_and_fallback(self) -> None:
        """Перевіряє працездатність усіх команд Telegram-бота: /start, /memory, /dbn, /logs, /reset та handle_message."""
        async def _run_all_commands() -> None:
            update = MagicMock()
            update.effective_user.first_name = "Ігор"
            update.message.chat_id = 999111222
            update.message.reply_text = AsyncMock()
            context = MagicMock()

            with patch("src.bot.agent", self.agent):
                # 1. /start
                await start_cmd(update, context)
                self.assertTrue(update.message.reply_text.called)
                start_arg = update.message.reply_text.call_args[0][0]
                self.assertIn("Будівельний AI Експерт", start_arg)

                # 2. handle_message (аудит приміщення, щоб заповнити сесію та БД)
                update.message.text = "Перевірити приміщення: Склад_1, площа 250 кв.м, категорія В, відстань до виходу — 35м"
                update.message.reply_text.reset_mock()
                await handle_message(update, context)
                self.assertTrue(update.message.reply_text.called)

                # 3. /memory (із заповненою сесією та спецсимволом '_' у назві Склад_1)
                update.message.reply_text.reset_mock()
                await memory_cmd(update, context)
                self.assertTrue(update.message.reply_text.called)
                mem_arg = update.message.reply_text.call_args[0][0]
                self.assertIn("Пам'ять сесії", mem_arg)

                # 4. /dbn
                update.message.reply_text.reset_mock()
                await dbn_cmd(update, context)
                self.assertTrue(update.message.reply_text.called)
                dbn_arg = update.message.reply_text.call_args[0][0]
                self.assertIn("Нормативні документи ДБН та ДСТУ", dbn_arg)

                # 5. /logs
                update.message.reply_text.reset_mock()
                await logs_cmd(update, context)
                self.assertTrue(update.message.reply_text.called)

                # 6. /reset
                update.message.reply_text.reset_mock()
                await reset_cmd(update, context)
                self.assertTrue(update.message.reply_text.called)
                reset_arg = update.message.reply_text.call_args[0][0]
                self.assertIn("Контекст поточного приміщення очищено", reset_arg)

                # 6б. Перевірка перехоплення команд '\start' та '/dbn' через handle_message
                update.message.reply_text.reset_mock()
                update.message.text = r"\start"
                await handle_message(update, context)
                self.assertIn("Будівельний AI Експерт", update.message.reply_text.call_args[0][0])

                update.message.reply_text.reset_mock()
                update.message.text = "/dbn"
                await handle_message(update, context)
                self.assertIn("Нормативні документи ДБН та ДСТУ", update.message.reply_text.call_args[0][0])

                # 6в. Перевірка кнопок інтерактивного меню (ReplyKeyboardMarkup)
                from src.bot import BTN_DBN, BTN_MEMORY, BTN_RESET, BTN_HELP, setup_bot_commands_menu
                update.message.reply_text.reset_mock()
                update.message.text = BTN_DBN
                await handle_message(update, context)
                self.assertIn("Нормативні документи ДБН та ДСТУ", update.message.reply_text.call_args[0][0])

                update.message.reply_text.reset_mock()
                update.message.text = BTN_MEMORY
                await handle_message(update, context)
                self.assertIn("Пам'ять сесії", update.message.reply_text.call_args[0][0])

                update.message.reply_text.reset_mock()
                update.message.text = BTN_RESET
                await handle_message(update, context)
                self.assertIn("Контекст поточного приміщення очищено", update.message.reply_text.call_args[0][0])

                update.message.reply_text.reset_mock()
                update.message.text = BTN_HELP
                await handle_message(update, context)
                self.assertIn("Будівельний AI Експерт", update.message.reply_text.call_args[0][0])

                mock_app = MagicMock()
                mock_app.bot.set_my_commands = AsyncMock()
                mock_app.bot.set_chat_menu_button = AsyncMock()
                await setup_bot_commands_menu(mock_app)
                self.assertTrue(mock_app.bot.set_my_commands.called)
                self.assertTrue(mock_app.bot.set_chat_menu_button.called)

                # 7. Перевірка fallback у safe_reply_text при BadRequest (збереження '_' в URL!)
                update.message.reply_text.reset_mock()
                update.message.reply_text.side_effect = [BadRequest("Can't parse entities"), None]
                await safe_reply_text(
                    update,
                    "Тест [ДБН](https://e-construction.gov.ua/laws_detail/3080743763845318619) та ?id_doc=68456",
                )
                self.assertEqual(update.message.reply_text.call_count, 2)
                fallback_text = update.message.reply_text.call_args_list[1][0][0]
                self.assertIn("laws_detail", fallback_text)
                self.assertIn("id_doc=68456", fallback_text)

            # Перевіряємо, що фраза з малої літери "я можу запитати?" не перезаписує ім'я на "Можу"
            self.assertIsNone(self.agent.extract_user_name("я можу запитати про норми?"))
            self.assertEqual(self.agent.extract_user_name("Мене звати Ігор"), "Ігор")
            self.assertEqual(self.agent.extract_user_name("Привіт, я Олександр"), "Олександр")

        asyncio.run(_run_all_commands())

    def test_synonym_expansion_and_contextual_followup_query_stitching(self) -> None:
        """Перевіряє розширення побутових термінів синонімами ДБН, семантичне розбиття на чанки та склеювання уточнюючих питань."""
        from src.rag import expand_query_with_dbn_synonyms, get_rag_engine

        rag = get_rag_engine()
        # Жоден чанк у базі не повинен мати код типу 'стор. 40.3' без номера пункту, таблиці, розділу або додатка
        bad_codes = [
            c["dbn_code"]
            for c in rag.chunks
            if "стор." in c["dbn_code"]
            and not any(tag in c["dbn_code"] for tag in ("п.", "Пункт", "Таблиця", "Розділ", "Додаток"))
        ]
        self.assertEqual(bad_codes, [])

        expanded = expand_query_with_dbn_synonyms("Які вимоги до датчиків диму та батареї живлення?")
        self.assertIn("пожежний сповіщувач", expanded)
        self.assertIn("акумуляторна батарея", expanded)

        # Побутовий запит "датчики диму" повинен знаходити норми ДСТУ CEN/TS 54-14:2021 або ДБН В.2.5-56:2014
        hits_colloquial = search_fire_code_web("на якій відстані ставити датчики диму?")
        self.assertTrue(len(hits_colloquial) > 0)
        self.assertTrue(any("54-14" in h["dbn_code"] or "2.5-56" in h["dbn_code"] for h in hits_colloquial))

        # Контекстне склеювання короткого уточнюючого питання з попереднім питанням користувача
        chat_id = 333444555
        self.agent.handle_conversation(
            chat_id=chat_id,
            message_text="Яка гранична відстань евакуації з приміщення за ДБН В.1.1-7:2016?",
        )
        stitched = self.agent._build_contextual_search_query(chat_id, "А для категорії А?")
        self.assertIn("Яка гранична відстань евакуації", stitched)
        self.assertIn("А для категорії А?", stitched)

        res_followup = self.agent.handle_conversation(chat_id=chat_id, message_text="А для категорії А?")
        self.assertTrue(res_followup["success"])
        self.assertEqual(res_followup["mode"], "CONVERSATION")
        self.assertIn("7.2.4", res_followup["formatted_telegram_message"])
        self.assertIn("15 м", res_followup["formatted_telegram_message"])
        # За замовчуванням у блоці джерел НЕ цитується весь пункт у лапках «...»
        self.assertNotIn("«Гранична відстань", res_followup["formatted_telegram_message"])

        # Коли користувач запитує "Що в цьому пункті?", бот повертає розгорнутий зміст пункту
        res_detail = self.agent.handle_conversation(chat_id=chat_id, message_text="Що в цьому пункті?")
        self.assertTrue(res_detail["success"])
        self.assertIn("«Гранична відстань", res_detail["formatted_telegram_message"])


if __name__ == "__main__":
    unittest.main()
