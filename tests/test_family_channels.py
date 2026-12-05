"""Проверяет семейный вход через общую маршрутизацию и временную SQLite."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import AbstractContextManager
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
import re
from tempfile import TemporaryDirectory
from threading import Barrier
import unittest
from unittest.mock import patch

import aiogram

from compadre_assistant.bootstrap import ChannelMessageProcessor, create_channel_message_processor, create_user_identity_service
from compadre_assistant.capabilities.family.data.sqlite_family_repository import SQLiteFamilyRepository
from compadre_assistant.capabilities.family.domain.invitations import ManageInvitations
from compadre_assistant.capabilities.family.domain.shopping import ManageShopping
from compadre_assistant.core.data.sqlite.connection import connect_database
from compadre_assistant.core.data.sqlite.migration_runner import apply_migrations
from compadre_assistant.core.domain.users.entities import IncomingIdentity
from compadre_assistant.core.presentation.incoming.action_contracts import ActionLayoutLimits, ActionPurpose, ActionScope
from compadre_assistant.core.presentation.incoming.events import IncomingEvent
from compadre_assistant.core.presentation.incoming.menu import HELP_SECTION_ACTION
from compadre_assistant.core.presentation.incoming.ports import CallbackOutcome, IncomingResponse
from compadre_assistant.presentation.telegram.bot import TELEGRAM_ACTION_LAYOUT, _serialize_telegram_inline_keyboard
from compadre_assistant.presentation.vk.bot import VK_ACTION_LAYOUT
from tests.response_assertions import response_text


class FamilyChannelsTest(unittest.TestCase):
    """У семейного членства один профиль и независимые режимы Telegram и VK."""

    def test_expense_model_timeout_is_independent_of_ask(self) -> None:
        """Обычный ввод использует семейный таймаут для SDK и отклоняет некорректную настройку."""
        import os

        profile = {"ASK_BASE_URL": "https://example.invalid", "ASK_MODEL": "test",
                   "ASK_API_KEY": "test", "ASK_TIMEOUT_SECONDS": "7"}
        with self._runtime("family") as processor, patch.dict(os.environ, profile, clear=True), patch(
            "compadre_assistant.capabilities.family.data.expense_recognition.OpenAI",
        ) as sdk:
            self._joined_family(processor)
            for setting, expected in ((None, 120.0), ("88.5", 88.5), ("nan", None)):
                with self.subTest(setting=setting):
                    if setting is not None:
                        os.environ["FAMILY_EXPENSE_TIMEOUT_SECONDS"] = setting
                    home = self._send(processor, self.owner_tg, "/family_expenses")
                    self._choose(processor, self.owner_tg, home, "Добавить расход")
                    sdk.reset_mock()
                    self._send(processor, self.owner_tg, "Такси 450")
                    if expected is None:
                        sdk.assert_not_called()
                    else:
                        sdk.assert_called_once_with(base_url=profile["ASK_BASE_URL"], api_key="test",
                                                    timeout=expected, max_retries=0)

    def test_category_confirmed_in_telegram_reaches_vk_recognition_and_reports(self) -> None:
        """Категория подтверждённого ручного расхода попадает в запрос другой платформы и её сводку."""
        import json
        import os
        from types import SimpleNamespace

        env = {"ASK_BASE_URL": "https://example.invalid", "ASK_API_KEY": "test", "ASK_MODEL": "fixture"}
        with self._runtime("family") as processor, patch.dict(os.environ, env), patch(
                "compadre_assistant.capabilities.family.data.expense_recognition.OpenAI") as sdk:
            self._joined_family(processor)
            tg, vk = self.owner_tg, self.guest
            home = self._send(processor, tg, "/family_expenses")
            add = self._choose(processor, tg, home, "Добавить расход")
            self._choose(processor, tg, add, "Ввести пошагово")
            self._send(processor, tg, "Корм")
            picker = self._send(processor, tg, "100")
            self._choose(processor, tg, picker, "Создать категорию")
            draft = self._send(processor, tg, "Для кота")
            with connect_database(self.database_path) as db:
                self.assertIsNone(db.execute("SELECT id FROM family_expense_categories WHERE name='Для кота'").fetchone())
            self._choose(processor, tg, draft, "Сохранить")
            sdk.assert_not_called()
            call = sdk.return_value.__enter__.return_value.chat.completions.create
            response = json.dumps({"items": [{"product": "Наполнитель", "category": "Для кота", "amount": 44000}]})
            call.return_value = SimpleNamespace(choices=[SimpleNamespace(
                finish_reason="stop", message=SimpleNamespace(content=response))])
            home = self._send(processor, vk, "/family_expenses")
            self._choose(processor, vk, home, "Добавить расход")
            draft = self._send(processor, vk, "Наполнитель 440")
            self.assertIn("Для кота", json.loads(call.call_args.kwargs["messages"][1]["content"]))
            self.assertIn("Для кота", response_text(draft))
            self._choose(processor, vk, draft, "Сохранить")
            for who in (tg, vk):
                home = self._send(processor, who, "/family_expenses")
                self.assertIn("Для кота — 540 ₽", response_text(home))
            call.assert_called_once()

    def test_manage_shared_category_catalog_on_both_channels(self) -> None:
        """Участники листают справочник и разрешают конфликт изменения категории между каналами."""
        from compadre_assistant.presentation.vk.bot import _vk_screen_action_rows

        with self._runtime("family") as processor:
            self._joined_family(processor)

            def choose(who, screen, label):
                return self._choose(processor, who, screen, label)

            def catalog(who):
                home = self._send(processor, who, "/family_expenses")
                return choose(who, home, "Категории")

            def open_category(who, screen, name):
                while True:
                    label = next((a.label for a in screen.suggested_actions if a.label.endswith(". " + name)), None)
                    if label:
                        return choose(who, screen, label)
                    screen = choose(who, screen, "Далее" if who.channel == "vk" else "Далее →")

            tg, vk = self.owner_tg, self.guest
            first = catalog(vk)
            self.assertTrue(first.view_delivery.screen_actions_in_menu)
            middle = choose(vk, first, "Далее")
            rows = _vk_screen_action_rows(middle, max_rows=10)
            self.assertEqual([button["action"]["label"] for button in rows[4]], ["Ранее", "Далее"])
            self.assertEqual(middle.view_delivery.target_message_id, first.view_delivery.target_message_id)
            choose(vk, middle, "Создать категорию")
            created = self._send(processor, vk, "  Для  кота ")
            self.assertIn("Для кота", response_text(created))
            choose(vk, created, "Переименовать")
            self.assertIn("уже есть", response_text(self._send(processor, vk, "продукты")))
            renamed = self._send(processor, vk, "Зоотовары")
            tg_settings = open_category(tg, catalog(tg), "Зоотовары")
            choose(vk, renamed, "Переименовать")
            active = choose(tg, tg_settings, "Скрыть")
            self.assertIn("Прежние расходы", response_text(active))
            self.assertIn("уже изменили", response_text(self._send(processor, vk, "Устарело")))
            hidden = choose(tg, active, "Скрытые")
            restore = open_category(tg, hidden, "Зоотовары")
            empty = choose(tg, restore, "Вернуть")
            self.assertIn("Скрытых категорий пока нет", response_text(empty))
            again = open_category(vk, catalog(vk), "Зоотовары")
            self.assertIn("Доступна для новых трат", response_text(again))
            choose(vk, again, "Переименовать")
            other_card = open_category(tg, catalog(tg), "Зоотовары")
            choose(tg, other_card, "Переименовать")
            self._send(processor, tg, "Для питомцев")
            returned = self._send(processor, vk, "/cancel")
            self.assertIn("Для питомцев", response_text(returned))
            self.assertNotIn("Зоотовары", response_text(returned))
            fallback = open_category(tg, catalog(tg), "Прочее")
            self.assertEqual([a.label for a in fallback.suggested_actions], ["Назад", "Помощь"])
            self._send(processor, self.other, "/family")
            self._send(processor, self.other, "/family_create")
            self._send(processor, self.other, "Другая семья")
            other = catalog(self.other)
            while True:
                self.assertNotIn("Для питомцев", response_text(other))
                if not any(a.label == "Далее →" for a in other.suggested_actions):
                    break
                other = choose(self.other, other, "Далее →")

    def test_pick_category_survives_catalog_change_and_creation_waits_for_save(self) -> None:
        """Оба канала проверяют ID кнопки, скрытое имя и отмену добавления категории с расходом."""
        with self._runtime("family") as processor:
            self._joined_family(processor)
            for who in (self.owner_tg, self.guest):
                with self.subTest(channel=who.channel):
                    choose = lambda screen, label: self._choose(processor, who, screen, label)
                    home = self._send(processor, who, "/family_expenses")
                    choose(choose(home, "Добавить расход"), "Ввести пошагово")
                    self._send(processor, who, "Наполнитель")
                    picker = self._send(processor, who, "440")
                    stale = next(a.command for a in picker.suggested_actions if a.label == "Транспорт")
                    with connect_database(self.database_path) as db, db:
                        db.execute("UPDATE family_expense_categories SET hidden=1,revision=revision+1 "
                                   "WHERE name='Транспорт'")
                    refreshed = choose(picker, "Транспорт")
                    self.assertIn("Категорию скрыли", response_text(refreshed))
                    self.assertNotIn("Транспорт", [a.label for a in refreshed.suggested_actions])
                    self.assertIn("закрыт", response_text(self._send(processor, who, stale)))
                    choose(refreshed, "Создать категорию")
                    self.assertIn("скрыта", response_text(self._send(processor, who, "Транспорт")))
                    review = self._send(processor, who, " Для кота ")
                    self.assertIn("Для кота", response_text(review))
                    choose(review, "Отменить")
                    with connect_database(self.database_path) as db, db:
                        self.assertFalse(db.execute("SELECT 1 FROM family_expense_categories WHERE name='Для кота'").fetchone())
                        db.execute("UPDATE family_expense_categories SET hidden=0,revision=revision+1 "
                                   "WHERE name='Транспорт'")

    def test_catalog_change_during_recognition_preserves_draft_and_allows_correction(self) -> None:
        """Переименование обновляет подпись, скрытие просит выбрать другую категорию без повторного разбора."""
        from compadre_assistant.capabilities.family.domain.expenses import ExpenseItem, ExpensePurchase, ExpenseSource

        def recognize(value, today, categories):
            food, transport = categories[0], categories[2]
            with connect_database(self.database_path) as db, db:
                db.execute("UPDATE family_expense_categories SET name='Еда',name_key='еда',revision=revision+1 "
                           "WHERE id=?", (food.id,))
                db.execute("UPDATE family_expense_categories SET hidden=1,revision=revision+1 WHERE id=?", (transport.id,))
            return ExpensePurchase(today, ExpenseSource.TEXT, (
                ExpenseItem(food.name, "Хлеб", 100, category_id=food.id),
                ExpenseItem(transport.name, "Доставка", 100, category_id=transport.id)))

        with self._runtime("family") as processor, patch("compadre_assistant.bootstrap.ReceiptRecognizer.recognize",
                                                         side_effect=recognize) as model:
            self._joined_family(processor)
            who = self.owner_tg
            home = self._send(processor, who, "/family_expenses")
            self._choose(processor, who, home, "Добавить расход")
            review = self._send(processor, who, "Хлеб и доставка")
            self.assertIn("Еда", response_text(review))
            conflict = self._choose(processor, who, review, "Сохранить")
            self.assertIn("позиции 2", response_text(conflict))
            self._choose(processor, who, conflict, "Создать категорию")
            review = self._send(processor, who, "Доставка")
            self.assertIn("сохранён", response_text(self._choose(processor, who, review, "Сохранить")))
            model.assert_called_once()

    def test_expense_photo_and_text_review_edit_and_commit(self) -> None:
        """Оба канала редактируют многострочный чек и сохраняют одну поправку."""
        from datetime import date
        from queue import Queue
        import aiogram
        from compadre_assistant.capabilities.family.domain.expenses import ExpenseItem, ExpensePurchase, ExpenseSource
        from compadre_assistant.core.presentation.incoming.events import ImageAttachment

        items = tuple(ExpenseItem("Продукты", f"Товар {i}", 10000) for i in range(6))
        items += (ExpenseItem("Подарки", "Открытка", 0), ExpenseItem("Подарки", "Наклейка", 0))
        proposed = ExpensePurchase(date(2026, 11, 23), ExpenseSource.PHOTO, items, "Лента", 68900)
        with self._runtime("family") as processor, patch(
            "compadre_assistant.bootstrap.ReceiptRecognizer.recognize", return_value=proposed,
        ) as recognize:
            self._joined_family(processor)
            for identity in (self.owner_tg, self.guest):
                with self.subTest(channel=identity.channel):
                    home = self._send(processor, identity, "/family_expenses")
                    self._choose(processor, identity, home, "Добавить расход")
                    event = self._event(identity, "Лента")
                    if identity.channel == "telegram":
                        event = replace(event, text="", images=(ImageAttachment(lambda: b"receipt"),))
                    replies = Queue()
                    ack = processor(event, replies.put)
                    ack.after_delivery(True)
                    review = replies.get(timeout=5).response
                    self.assertIn("689 ₽", response_text(review))
                    self.assertIn("7. Открытка", response_text(review))
                    self.assertNotIn("8. Наклейка", response_text(review))
                    self.assertIsNone(review.view_delivery.target_message_id)
                    next_label, previous_label = ("Далее", "Ранее") if identity.channel == "vk" else ("Далее →", "← Ранее")
                    page_two = self._choose(processor, identity, review, next_label)
                    original_id = str(self._message_id)
                    self.assertEqual(page_two.view_delivery.target_message_id, original_id)
                    self.assertIn("Страница 2 из 2", response_text(page_two))
                    self.assertIn("8. Наклейка", response_text(page_two))
                    review = self._choose(processor, identity, page_two, previous_label)
                    self.assertEqual(review.view_delivery.target_message_id, original_id)
                    self.assertIn("Страница 1 из 2", response_text(review))
                    old_save = next(action.command for action in review.suggested_actions if action.label == "Сохранить")
                    edit = self._choose(processor, identity, review, "Исправить")
                    positions = self._choose(processor, identity, edit, "Позиции")
                    if identity.channel == "vk":
                        from compadre_assistant.presentation.vk.bot import _vk_screen_action_rows
                        self.assertTrue(positions.view_delivery.screen_actions_in_menu)
                        self.assertEqual(len(_vk_screen_action_rows(positions, max_rows=10)), 8)
                    more = self._choose(processor, identity, positions, next_label)
                    self.assertEqual(more.view_delivery.target_message_id, original_id)
                    row = self._choose(processor, identity, more, "5. Товар 4")
                    self._choose(processor, identity, row, "Сумма")
                    updated = self._send(processor, identity, "130")
                    self.assertIn("59 ₽", response_text(updated))
                    edit = self._choose(processor, identity, updated, "Исправить")
                    positions = self._choose(processor, identity, edit, "Позиции")
                    self._choose(processor, identity, positions, "Добавить позицию")
                    retry = self._send(processor, identity, " | 10")
                    self.assertIn("Хлеб | 59", response_text(retry))
                    picker = self._send(processor, identity, "Ложка | 0")
                    updated = self._choose(processor, identity, picker, "Продукты")
                    edit = self._choose(processor, identity, updated, "Исправить")
                    positions = self._choose(processor, identity, edit, "Позиции")
                    row = self._choose(processor, identity, positions, "1. Товар 0")
                    picker = self._choose(processor, identity, row, "Категория")
                    self._choose(processor, identity, picker, "Создать категорию")
                    updated = self._send(processor, identity, "Для дома")
                    self.assertIn("Для дома", response_text(updated))
                    self.assertIn("закрыт", response_text(self._send(processor, identity, old_save)))
                    saved = self._choose(processor, identity, updated, "Сохранить")
                    self.assertIn("Расход сохранён.\nЛента — 689 ₽", response_text(saved))
                    if identity.channel == "telegram":
                        keyboard = _serialize_telegram_inline_keyboard(saved, aiogram)
                        self.assertEqual([button.text for row in keyboard.inline_keyboard for button in row], [
                            "Покупки", "Расходы", "Участники", "Пригласить", "Помощь", "Выйти из режима",
                        ])
                    self.assertIn(str(self._message_id), saved.retire_views_after_delivery())
            self.assertEqual([call.args[0] for call in recognize.call_args_list], [b"receipt", "Лента"])
            with connect_database(self.database_path) as conn:
                self.assertEqual(conn.execute("SELECT count(*) FROM family_expenses").fetchone()[0], 2)
                self.assertEqual(conn.execute("SELECT sum(amount) FROM family_expense_items "
                                              "WHERE category_id IS NULL").fetchone()[0], 11800)

    def setUp(self) -> None:
        """Мигрирует временную базу и связывает два канала первого профиля."""
        directory = self.enterContext(TemporaryDirectory())
        self.database_path = Path(directory) / "family.db"
        self.owner_tg = IncomingIdentity("telegram", "101", "101")
        self.owner_vk = IncomingIdentity("vk", "201", "201")
        self.guest = IncomingIdentity("vk", "202", "202")
        self.other = IncomingIdentity("telegram", "102", "102")
        self._message_id = 0
        with connect_database(self.database_path) as connection:
            apply_migrations(connection)
            identities = create_user_identity_service(connection)
            owner = identities.register_with_name(self.owner_tg, display_name="Оля")
            identities.link(code=identities.create_link_code(owner.id, target_channel="vk").code, identity=self.owner_vk)
            identities.register_with_name(self.guest, display_name="Илья")
            identities.register_with_name(self.other, display_name="Аня")

    def test_expense_expiry_mode_membership_and_restart(self) -> None:
        """Срок, перезапуск и смена допуска делают старое подтверждение бесполезным."""
        from datetime import date
        from compadre_assistant.capabilities.family.domain.expenses import ExpenseItem, ExpensePurchase, ExpenseSource
        from compadre_assistant.capabilities.family.presentation.expense_entry import ExpenseEntry

        proposed = ExpensePurchase(date(2026, 11, 23), ExpenseSource.TEXT,
                                   (ExpenseItem("Транспорт", "Такси", 45000),))
        clock = [0]
        original = ExpenseEntry.__init__
        def with_clock(entry, repository, recognizer):
            original(entry, repository, recognizer, lambda: clock[0])
        with patch.object(ExpenseEntry, "__init__", with_clock), self._runtime("family") as processor, patch(
            "compadre_assistant.bootstrap.ReceiptRecognizer.recognize", return_value=proposed,
        ):
            self._joined_family(processor)
            def draft():
                home = self._send(processor, self.guest, "/family_expenses")
                self._choose(processor, self.guest, home, "Добавить расход")
                return self._send(processor, self.guest, "Такси 450")
            def save_command(review):
                self._deliver(review, review.view_delivery.target_message_id or str(self._message_id))
                return next(a.command for a in review.suggested_actions if a.label == "Сохранить")
            review = draft()
            clock[0] += 599
            edit = self._choose(processor, self.guest, review, "Исправить")
            self._choose(processor, self.guest, edit, "Итог чека")
            revised = self._send(processor, self.guest, "500")
            clock[0] += 599
            self.assertIn("сохранён", response_text(self._send(processor, self.guest, save_command(revised))))
            draft()
            self._send(processor, self.guest, "/family_shopping")
            clock[0] += 599
            home = self._send(processor, self.guest, "/family_expenses")
            resumed = self._choose(processor, self.guest, home, "Добавить расход")
            stale = save_command(resumed)
            clock[0] += 1
            self.assertIn("закрыт", response_text(self._send(processor, self.guest, stale)))
            def assert_no_draft(runtime, who):
                home = self._send(runtime, who, "/family_expenses")
                self.assertIn("Расходы семьи", response_text(home))
                prompt = self._choose(runtime, who, home, "Добавить расход")
                self.assertIn("одно фото чека", response_text(prompt))
            assert_no_draft(processor, self.guest)
            draft()
            clock[0] += 599
            home = self._send(processor, self.guest, "/family_expenses")
            clock[0] += 1
            expired = self._choose(processor, self.guest, home, "Добавить расход")
            self.assertIn("одно фото чека", response_text(expired))
            stale = save_command(draft())
            self._rejoin_guest()
            self.assertIn("закрыт", response_text(self._send(processor, self.guest, stale)))
            assert_no_draft(processor, self.guest)
            stale = save_command(draft())
            self._send(processor, self.guest, "/exit")
            self._send(processor, self.guest, "/family")
            self.assertIn("закрыт", response_text(self._send(processor, self.guest, stale)))
            assert_no_draft(processor, self.guest)
            stale = save_command(draft())
        with self._runtime("family") as fresh:
            self.assertIn("закрыт", response_text(self._send(fresh, self.guest, stale)))
            assert_no_draft(fresh, self.guest)
            with connect_database(self.database_path) as conn:
                self.assertEqual(conn.execute("SELECT count(*) FROM family_expenses").fetchone()[0], 1)

    def test_expense_month_belongs_to_the_visit_in_one_chat(self) -> None:
        """Выбранный месяц переживает старую карточку, а новый вход снова учитывает пояс семьи."""
        from datetime import UTC, datetime
        from compadre_assistant.capabilities.family.presentation.expense_entry import ExpenseEntry

        # В UTC ещё ноябрь, в исходном семейном поясе Asia/Omsk уже декабрь.
        now = datetime(2026, 11, 30, 20, tzinfo=UTC)
        age = [0]
        initialize = ExpenseEntry.__init__

        def with_clock(entry, repository, recognizer):
            initialize(entry, repository, recognizer, lambda: age[0])

        with (
            patch.object(ExpenseEntry, "__init__", with_clock),
            patch("compadre_assistant.capabilities.family.presentation.expense_browser.datetime") as browser_clock,
            patch("compadre_assistant.capabilities.family.presentation.expense_entry.datetime", wraps=datetime) as entry_clock,
            self._runtime("family") as processor,
        ):
            browser_clock.now.side_effect = entry_clock.now.side_effect = now.astimezone
            self._joined_family(processor)
            self._send(processor, self.owner_vk, "/family")

            def open_home(who):
                return self._send(processor, who, "/family_expenses")

            def press(who, screen, *labels):
                for label in labels:
                    screen = self._choose(processor, who, screen, label)
                return screen

            tg, vk = self.owner_tg, self.owner_vk
            home = open_home(tg)
            self.assertIn("декабрь 2026", response_text(home))
            history = press(tg, home, "История", "Сменить месяц", "Предыдущий месяц")
            self.assertIn("История · ноябрь 2026", response_text(history))
            home = press(tg, history, "Список", "Назад", "Назад")
            self.assertIn("Расходы семьи · ноябрь 2026", response_text(home))
            chart = press(tg, home, "История", "Диаграмма")
            self.assertIn("ноябрь 2026", response_text(chart))

            age[0] += 601
            self.assertIn("декабрь 2026", response_text(open_home(vk)))
            stale = press(tg, chart, "Назад")
            self.assertIn("закрыт", response_text(stale))
            recovered = open_home(tg)
            self.assertIn("ноябрь 2026", response_text(recovered))
            family = press(tg, recovered, "Назад")
            self.assertIn("декабрь 2026", response_text(press(tg, family, "Расходы")))

    def test_expense_reports_on_both_channels_and_shared_timezone(self) -> None:
        """Оба канала открывают чек из категории и видят общий пояс после смены."""
        from datetime import date
        from compadre_assistant.capabilities.family.domain.expenses import ExpenseItem, ExpensePurchase, ExpenseSource

        from compadre_assistant.core.presentation.incoming.events import ImageAttachment

        proposed = ExpensePurchase(date(2026, 11, 23), ExpenseSource.PHOTO, (
            ExpenseItem("Продукты", "Молоко", 19000), ExpenseItem("Продукты", "Хлеб", 5900),
            ExpenseItem("Питомцы", "Корм", 44000),
            *(ExpenseItem(f"Группа {i}", f"Проба {i}", 0) for i in range(8))), "Лента")
        with self._runtime("family") as processor, patch(
                "compadre_assistant.bootstrap.ReceiptRecognizer.recognize", return_value=proposed):
            self._joined_family(processor)
            def choose(who, response, name):
                return self._choose(processor, who, response, name)
            home = self._send(processor, self.owner_tg, "/family_expenses")
            empty = choose(self.owner_tg, choose(self.owner_tg, home, "История"), "Диаграмма")
            self.assertIsNone(empty.png_image)
            self.assertIn("За этот месяц расходов пока нет.", response_text(empty))
            home = choose(self.owner_tg, choose(self.owner_tg, empty, "Назад"), "Назад")
            choose(self.owner_tg, home, "Добавить расход")
            review = processor(replace(self._event(self.owner_tg, "Фото"), text="",
                                       images=(ImageAttachment(lambda: b"receipt"),)))
            choose(self.owner_tg, review, "Сохранить")
            guest_home = self._send(processor, self.guest, "/family_expenses")
            add = choose(self.guest, guest_home, "Добавить расход")
            choose(self.guest, add, "Ввести пошагово")
            self._send(processor, self.guest, "Такси")
            categories = self._send(processor, self.guest, "450")
            taxi = choose(self.guest, categories, "Транспорт")
            edit = choose(self.guest, taxi, "Исправить")
            choose(self.guest, edit, "Дата")
            taxi = self._send(processor, self.guest, "23.11.2026")
            choose(self.guest, taxi, "Сохранить")
            for who in (self.owner_tg, self.guest):
                home = self._send(processor, who, "/family_expenses")
                periods = choose(who, choose(who, home, "История"), "Сменить месяц")
                choose(who, periods, "Другой месяц")
                home = self._send(processor, who, "11.2026")
                self.assertIn("История · ноябрь 2026", response_text(home))
                chart = choose(who, home, "Диаграмма")
                self.assertTrue(chart.png_image.startswith(b"\x89PNG\r\n\x1a\n"))
                self.assertIn("Всего 1139 ₽", response_text(chart))
                self.assertIn("Продукты — 249 ₽", response_text(chart))
                for index in range(8):
                    self.assertIn(f"Группа {index} — 0 ₽", response_text(chart))
                if who.channel == "telegram":
                    self.assertFalse(chart.view_delivery.screen_actions_in_menu)
                    self.assertIsNone(chart.view_delivery.target_message_id)
                    keyboard = _serialize_telegram_inline_keyboard(chart, aiogram)
                    self.assertEqual([button.text for row in keyboard.inline_keyboard for button in row],
                                     ["По категориям", "Назад", "Помощь"])
                else:
                    self.assertTrue(chart.view_delivery.screen_actions_in_menu)
                    self.assertIsNotNone(chart.view_delivery.target_message_id)
                from_chart = choose(who, chart, "По категориям")
                self.assertIsNone(from_chart.png_image)
                self.assertIn("Категории · ноябрь 2026", response_text(from_chart))
                chart = choose(who, from_chart, "Назад")
                self.assertIsNotNone(chart.png_image)
                home = choose(who, chart, "Назад")
                self.assertIn("ноябрь 2026", response_text(home))
                self.assertIn("Найти товар", [a.label for a in home.suggested_actions])
                groups = choose(who, choose(who, home, "Диаграмма"), "По категориям")
                stale = groups.suggested_actions[0].command
                following, previous = ("Далее", "Ранее") if who.channel == "vk" else ("Далее →", "← Ранее")
                next_page = choose(who, groups, following)
                self.assertIn("Страница 2 из", response_text(next_page))
                self.assertIsNotNone(groups.view_delivery.target_message_id)
                self.assertEqual(next_page.view_delivery.target_message_id, groups.view_delivery.target_message_id)
                if who.channel == "vk":
                    from compadre_assistant.presentation.vk.bot import _vk_screen_action_rows
                    self.assertTrue(next_page.view_delivery.screen_actions_in_menu)
                    rows = _vk_screen_action_rows(next_page, max_rows=10)
                    self.assertEqual([button["action"]["label"] for button in rows[4]], [previous, following])
                self.assertIn("закрыт", response_text(self._send(processor, who, stale)))
                groups = choose(who, next_page, previous)
                products = choose(who, groups, "3. Продукты · 249 ₽")
                self.assertIn("В категории 249 ₽", response_text(products))
                history = choose(who, products, "1. Молоко · 190 ₽")
                self.assertIn("По этой позиции 190 ₽\n\n1. 23 ноября · Лента — 190 ₽", response_text(history))
                self.assertNotIn("Страница", response_text(history))
                card = choose(who, history, "1. 23.11 Лента · 190 ₽")
                self.assertIn("Корм", response_text(card))
                self.assertIn("Всего 689 ₽", response_text(card))
                self.assertEqual(response_text(card).count("\n  "), 7)
                last_page = choose(who, card, following)
                self.assertEqual(response_text(last_page).count("\n  "), 4)
                card = choose(who, last_page, previous)
                self.assertEqual(response_text(choose(who, card, "Назад")), response_text(history))
            home = self._send(processor, self.guest, "/family_expenses")
            zone = choose(self.guest, choose(self.guest, home, "История"), "Часовой пояс семьи")
            choose(self.guest, zone, "Изменить пояс")
            self.assertIn("не найден", response_text(self._send(processor, self.guest, "Wrong/Town")))
            self._send(processor, self.guest, "Europe/Moscow")
            home = self._send(processor, self.owner_tg, "/family_expenses")
            self.assertIn("Europe/Moscow", response_text(choose(self.owner_tg, choose(self.owner_tg, home, "История"), "Часовой пояс семьи")))

    def test_long_month_lists_all_categories_across_summary_and_chart(self) -> None:
        """Оба канала показывают все строки длинного отчёта, а страницы PNG используют общую шкалу."""
        from datetime import date
        from compadre_assistant.capabilities.family.data.sqlite_expenses import SQLiteExpenseRepository
        from compadre_assistant.capabilities.family.domain.expenses import ExpenseAccess, ExpenseItem, ExpensePurchase, ExpenseSource
        from compadre_assistant.capabilities.family.presentation.expense_chart import render_chart
        from compadre_assistant.presentation.telegram.rendering import render_telegram_content
        from compadre_assistant.presentation.vk.rendering import render_vk_content

        items = tuple(ExpenseItem(f"Категория {i} " + "длинное название " * 7, f"Товар {i}", i * 100)
                      for i in range(1, 42))
        total = sum(i.amount for i in items)
        expected = [f"{i.category.rstrip()} — {i.amount // 100} ₽" for i in reversed(items)]
        with self._runtime("family") as processor, patch(
            "compadre_assistant.capabilities.family.presentation.expense_browser.render_chart", wraps=render_chart,
        ) as draw:
            self._joined_family(processor)
            with connect_database(self.database_path) as db:
                member = db.execute("SELECT * FROM family_members ORDER BY app_user_id LIMIT 1").fetchone()
                access = ExpenseAccess(member["family_id"], member["app_user_id"], datetime.fromisoformat(member["joined_at"]))
                SQLiteExpenseRepository(db).save(access, "long-chart", 1, ExpensePurchase(
                    date(2026, 11, 12), ExpenseSource.MANUAL, items,
                ))
            for who in (self.owner_tg, self.guest):
                with self.subTest(channel=who.channel):
                    def press(screen, label):
                        return self._choose(processor, who, screen, label)

                    home = self._send(processor, who, "/family_expenses")
                    press(press(press(home, "История"), "Сменить месяц"), "Другой месяц")
                    history = self._send(processor, who, "11.2026")
                    home = press(history, "Назад")
                    self.assertEqual(response_text(home).splitlines()[3:], expected)
                    render = render_telegram_content if who.channel == "telegram" else render_vk_content
                    chunks = render(home.content)
                    self.assertGreater(len(chunks), 1)
                    self.assertEqual("".join(chunk.text for chunk in chunks), response_text(home))
                    chart = press(press(home, "История"), "Диаграмма")
                    seen = []
                    for page in range(1, 4):
                        lines = response_text(chart).splitlines()
                        self.assertEqual(lines[1], f"Всего {total // 100} ₽")
                        self.assertEqual(lines[-1], f"Страница {page} из 3")
                        self.assertTrue(chart.png_image.startswith(b"\x89PNG"))
                        png_rows = draw.call_args.args[2]
                        self.assertEqual([f"{label} — {amount}" for label, _, amount in png_rows], lines[3:-2])
                        self.assertEqual(draw.call_args.kwargs, {"minimum": 0, "maximum": 4100})
                        seen.extend(lines[3:-2])
                        commands = [a.command for a in chart.bound_actions if " page " in a.command]
                        self.assertEqual(commands, [f"/family_expenses page {p}"
                                                    for p in (page - 1, page + 1) if 1 <= p <= 3])
                        if page < 3:
                            chart = press(chart, "Далее →" if who.channel == "telegram" else "Далее")
                    self.assertEqual(seen, expected)
                    self._deliver(chart, chart.view_delivery.target_message_id or str(self._message_id))
                    chart = self._send(processor, who, "/family_expenses page 2")
                    self.assertIn("Страница 2 из 3", response_text(chart))
                    self.assertIn("История · ноябрь 2026", response_text(press(chart, "Назад")))

    def test_long_receipt_rows_fit_channel_messages(self) -> None:
        """Длинные строки переходят целиком с заголовком группы; обе версии помещаются в канал."""
        from compadre_assistant.capabilities.family.presentation.expense_receipt import receipt_pages
        from compadre_assistant.core.presentation.message_content import text_content
        from compadre_assistant.presentation.telegram.rendering import render_telegram_content
        from compadre_assistant.presentation.vk.rendering import render_vk_content

        header = ["Магазин", "Всего 7 ₽"]
        products = [f"{i}. " + "Чай <&>🍋" * 30 + " — 1 ₽" for i in range(1, 8)]
        for group in (None, "Продукты — 7 ₽"):
            with self.subTest(group=group):
                pages = receipt_pages(header, ((group, product) for product in products))
                self.assertGreater(len(pages), 1)
                visible = []
                for number, page in enumerate(pages, 1):
                    if group:
                        self.assertIn(group, page)
                    visible.extend(line for line in page.splitlines() if line in products)
                    content = text_content(f"{page}\nСтраница {number} из {len(pages)}")
                    self.assertEqual(len(render_telegram_content(content)), 1)
                    self.assertEqual(len(render_vk_content(content)), 1)
                self.assertEqual(visible, products)

    def test_receipt_layout_preserves_order_in_draft_and_groups_saved_items(self) -> None:
        """Два канала показывают оплаченную сумму, фасовку, вес и подтверждённую скидку."""
        from datetime import date
        from decimal import Decimal
        from compadre_assistant.capabilities.family.domain.expenses import ExpenseItem, ExpensePurchase, ExpenseSource

        purchase = ExpensePurchase(date(2026, 11, 23), ExpenseSource.PHOTO, (
            ExpenseItem("Продукты", "Печенье", 7199, Decimal(1), "шт.", 11399, "224 г", 11399),
            ExpenseItem("Дом и быт", "Губки", 11599, Decimal(1), "шт.", 14999, "5 шт."),
            ExpenseItem("Продукты", "Соль", 9999),
            ExpenseItem("Продукты", "Бедро куриное", 26879, Decimal("0.768"), "кг", 34999),
        ), "Магнит", 55676)
        with self._runtime("family") as processor, patch(
            "compadre_assistant.bootstrap.ReceiptRecognizer.recognize", return_value=purchase,
        ):
            self._joined_family(processor)
            for who in (self.owner_tg, self.guest):
                with self.subTest(channel=who.channel):
                    home = self._send(processor, who, "/family_expenses")
                    self._choose(processor, who, home, "Добавить расход")
                    draft = self._send(processor, who, "Чек")
                    text = response_text(draft)
                    self.assertIn("К оплате 556,76 ₽", text)
                    self.assertEqual(text.count("556,76 ₽"), 1)
                    self.assertIn("1. Печенье — 71,99 ₽\nПродукты · упаковка 224 г", text)
                    self.assertIn("До скидки 113,99 ₽ · скидка 42 ₽", text)
                    self.assertIn("2. Губки — 115,99 ₽\nДом и быт · упаковка 5 шт.", text)
                    self.assertIn("Продукты · 768 г × 349,99 ₽/кг", text)
                    self.assertNotIn("149,99", text)
                    self._choose(processor, who, draft, "Сохранить")
                    home = self._send(processor, who, "/family_expenses")
                    period = self._choose(processor, who, self._choose(processor, who, home, "История"), "Сменить месяц")
                    self._choose(processor, who, period, "Другой месяц")
                    home = self._send(processor, who, "11.2026")
                    history = self._choose(processor, who, home, "Список")
                    card = self._choose(processor, who, history, "1. 23.11 Магнит · 556,76 ₽")
                    text = response_text(card)
                    self.assertIn("Всего 556,76 ₽", text)
                    self.assertIn("Продукты — 440,77 ₽\n  Печенье — 71,99 ₽", text)
                    self.assertIn("Дом и быт — 115,99 ₽\n  Губки — 115,99 ₽", text)
                    self.assertLess(text.index("Бедро куриное"), text.index("Дом и быт"))
                    self.assertNotIn("Страница", text)

    def test_reclassify_saved_receipt_from_last_product_history_page(self) -> None:
        """Оба канала переносят одну строку и возвращаются на существующую страницу отчёта."""
        from datetime import date
        from compadre_assistant.capabilities.family.data.sqlite_expenses import SQLiteExpenseRepository
        from compadre_assistant.capabilities.family.domain.expenses import ExpenseAccess, ExpenseItem, ExpensePurchase, ExpenseSource
        from compadre_assistant.capabilities.family.domain.expense_reports import ExpensePeriod

        with self._runtime("family") as processor:
            self._joined_family(processor)
            with connect_database(self.database_path) as db:
                member = db.execute("SELECT * FROM family_members ORDER BY app_user_id LIMIT 1").fetchone()
                access = ExpenseAccess(member["family_id"], member["app_user_id"], datetime.fromisoformat(member["joined_at"]))
                repo = SQLiteExpenseRepository(db)
                for number in range(6):
                    repo.save(access, str(number), 1, ExpensePurchase(date(2026, 11, 23), ExpenseSource.MANUAL,
                              (ExpenseItem("Продукты", "Соль", 100), ExpenseItem("Дом и быт", "Наполнитель", 44000)),
                              f"Магазин {number}", 44110))
            for index, who in enumerate((self.owner_tg, self.guest), 1):
                def choose(screen, label):
                    return self._choose(processor, who, screen, label)
                home = self._send(processor, who, "/family_expenses")
                choose(choose(choose(home, "История"), "Сменить месяц"), "Другой месяц")
                home = self._send(processor, who, "11.2026")
                groups = choose(choose(home, "Диаграмма"), "По категориям")
                products = choose(groups, next(a.label for a in groups.suggested_actions if ". Дом и быт" in a.label))
                history = choose(products, next(a.label for a in products.suggested_actions if ". Наполнитель" in a.label))
                last = choose(history, "Далее" if who.channel == "vk" else "Далее →")
                card = choose(last, next(a.label for a in last.suggested_actions if "Магазин" in a.label))
                positions = choose(card, "Изменить категорию")
                self.assertFalse(any("Без детализации" in a.label for a in positions.suggested_actions))
                categories = choose(positions, "2. Наполнитель")
                more = choose(categories, "Далее" if who.channel == "vk" else "Далее →")
                card = choose(more, next(a.label for a in more.suggested_actions if ". Питомцы" in a.label))
                self.assertIn("Питомцы — 440 ₽", response_text(card))
                self.assertIn("Без детализации — 0,10 ₽", response_text(card))
                returned = choose(card, "Назад")
                self.assertNotIn("Страница", response_text(returned))
                self.assertIn(f"По этой позиции {(6 - index) * 440} ₽", response_text(returned))
                with connect_database(self.database_path) as db:
                    repo = SQLiteExpenseRepository(db)
                    report = repo.summary(access, ExpensePeriod(date(2026, 11, 1), date(2026, 12, 1)))
                    self.assertEqual(report.total, 6 * 44110)
                    self.assertEqual(next(c.amount for c in report.categories if c.name == "Питомцы"), index * 44000)
                    if index == 2:
                        source = next(c for c in repo.categories(access) if c.name == "Дом и быт")
                        repo.rename_category(access, source, "Дом")
                products = choose(returned, "Назад")
                if index == 2:
                    self.assertIn("Дом · ноябрь 2026", response_text(products))
                groups = choose(products, "Назад")
                chart = choose(groups, "Назад")
                self.assertIn(f"Питомцы — {index * 440} ₽", response_text(chart))
                self.assertTrue(chart.png_image.startswith(b"\x89PNG"))

    def test_history_selection_keeps_receipt_when_a_new_purchase_shifts_the_page(self) -> None:
        """На второй странице истории обе формы выбора открывают исходный чек после новой покупки."""
        from datetime import date
        from compadre_assistant.capabilities.family.data.sqlite_expenses import SQLiteExpenseRepository
        from compadre_assistant.capabilities.family.domain.expenses import ExpenseAccess, ExpenseItem, ExpensePurchase, ExpenseSource

        with self._runtime("family") as processor:
            self._joined_family(processor)
            with connect_database(self.database_path) as db:
                member = db.execute("SELECT * FROM family_members ORDER BY app_user_id LIMIT 1").fetchone()
                access = ExpenseAccess(member["family_id"], member["app_user_id"], datetime.fromisoformat(member["joined_at"]))
                repo = SQLiteExpenseRepository(db)
                def save(day):
                    repo.save(access, f"day-{day}", 1, ExpensePurchase(
                        date(2026, 11, day), ExpenseSource.MANUAL, (ExpenseItem("Продукты", f"Товар дня {day}", 100),),
                        f"Магазин {day}",
                    ))
                for day in range(1, 11):
                    save(day)
                for index, who in enumerate((self.owner_tg, self.guest)):
                    home = self._send(processor, who, "/family_expenses")
                    period = self._choose(processor, who, self._choose(processor, who, home, "История"), "Сменить месяц")
                    self._choose(processor, who, period, "Другой месяц")
                    home = self._send(processor, who, "11.2026")
                    history = self._choose(processor, who, home, "Список")
                    next_label = "Далее →" if who.channel == "telegram" else "Далее"
                    second = self._choose(processor, who, history, next_label)
                    source = second.view_delivery.target_message_id
                    self._deliver(second, source)
                    row = next(item for item in second.bound_actions if item.command.startswith("/family_expenses receipt "))
                    number, day = re.match(r"(\d+)\. (\d+)\.", row.label).groups()
                    self.assertEqual(row.command, f"/family_expenses receipt {number}")
                    save(20 + index)
                    if who.channel == "telegram":
                        card = self._send(processor, who, row.command)
                    else:
                        card = processor.select_action(replace(self._event(who, "callback"), callback_message_id=source), row.token)
                    self.assertIn(f"Товар дня {int(day)} — 1 ₽", response_text(card))

    def test_category_continues_on_next_page_and_signed_difference_stays_in_header(self) -> None:
        """Разница и полный итог категории сохраняются на обеих страницах чека."""
        from datetime import date
        from unittest.mock import Mock
        from compadre_assistant.capabilities.family.domain.expenses import ExpenseCard, ExpenseItem, ExpenseSource
        from compadre_assistant.capabilities.family.presentation.expense_browser import ExpenseBrowser, ReportScreen

        repo, access = Mock(), Mock()
        items = (ExpenseItem("Продукты", "Хлеб", 100), ExpenseItem("Дом", "Мыло", 50),
                 *(ExpenseItem("Продукты", f"Товар {i}", 100) for i in range(7)))
        for channel in ("telegram", "vk"):
            browser = ExpenseBrowser.open("Asia/Omsk", channel)
            for difference in (-17, 17):
                card = ExpenseCard(1, 1, date(2026, 11, 23), ExpenseSource.TEXT,
                                   items + (ExpenseItem(None, None, difference),), "Магнит", 850 + difference)
                repo.card.return_value = card
                messages = []
                for page in range(2):
                    browser.navigate(ReportScreen("receipt", purchase=1, page=page))
                    text = response_text(browser.render(repo, access, "token"))
                    self.assertIn("Продукты — 8 ₽", text)
                    self.assertIn("По позициям — 8,50 ₽", text)
                    self.assertIn("Без детализации — " + ("−" if difference < 0 else "") + "0,17 ₽", text)
                    self.assertEqual(text.count("Без детализации"), 1)
                    messages.append(text)
                combined = "\n".join(messages)
                for item in items:
                    self.assertEqual(combined.count(item.product + " —"), 1)

    def test_find_expense_only_after_search_action_in_both_messengers(self) -> None:
        """Находит товары прошлых лет, возвращает страницу результатов и сохраняет месяц в обоих чатах."""
        from datetime import date
        from compadre_assistant.capabilities.family.domain.expenses import ExpenseItem, ExpensePurchase, ExpenseSource

        purchase = ExpensePurchase(date(2026, 11, 3), ExpenseSource.TEXT,
            (ExpenseItem("Продукты", "Молоко", 9500), *(
                ExpenseItem("Продукты", f"Молоко {index}", 12000 + index) for index in range(5))))
        with self._runtime("family") as processor, patch(
                "compadre_assistant.bootstrap.ReceiptRecognizer.recognize", return_value=purchase) as model:
            self._joined_family(processor)
            home = self._send(processor, self.owner_tg, "/family_expenses")
            self._choose(processor, self.owner_tg, home, "Добавить расход")
            draft = self._send(processor, self.owner_tg, "Молоко и сгущёнка")
            self._choose(processor, self.owner_tg, draft, "Сохранить")
            for who in (self.guest, self.owner_tg):
                home = self._send(processor, who, "/family_expenses")
                period = self._choose(processor, who, self._choose(processor, who, home, "История"), "Сменить месяц")
                self._choose(processor, who, period, "Другой месяц")
                home = self._send(processor, who, "05.2024")
                prompt = self._choose(processor, who, home, "Найти товар")
                self.assertIn("Введи название товара или его часть. Поищу по всей истории трат семьи. "
                              "На ввод 10 минут.", response_text(prompt))
                matches = self._send(processor, who, "МОЛОКО")
                self.assertIn("Поиск «МОЛОКО» · за всё время", response_text(matches))
                page = self._choose(processor, who, matches, "Далее" if who.channel == "vk" else "Далее →")
                chosen = self._choose(processor, who, page, "6. Молоко · 95 ₽")
                self.assertIn("По этой позиции 95 ₽", response_text(chosen))
                self.assertIn("3 ноября 2026", response_text(chosen))
                receipt = self._choose(processor, who, chosen, chosen.suggested_actions[0].label)
                self.assertIn("Молоко 4", response_text(receipt))
                purchases = self._choose(processor, who, receipt, "Назад")
                back = self._choose(processor, who, purchases, "Назад")
                self.assertEqual(response_text(page), response_text(back))
                history = self._choose(processor, who, back, "Назад")
                self.assertIn("История · май 2024", response_text(history))
                self._choose(processor, who, history, "Найти товар")
                empty = self._send(processor, who, "кофе")
                self.assertIn("Поиск «кофе»", response_text(empty))
                self.assertIn("В истории трат семьи нет товаров с таким названием.", response_text(empty))
                self.assertNotIn("Страница", response_text(empty))
                history = self._choose(processor, who, empty, "Назад")
                self._choose(processor, who, history, "Найти товар")
                unique = self._send(processor, who, "Молоко 4")
                self.assertIn("Молоко 4 · за всё время", response_text(unique))
                self.assertIn("По этой позиции 120,04 ₽", response_text(unique))
            model.assert_called_once()

    def test_resume_edited_receipt_after_leaving_review_in_both_messengers(self) -> None:
        """Сводка возвращает разобранное фото с правками без второго чтения и распознавания."""
        from datetime import date
        from unittest.mock import Mock
        import aiogram
        from compadre_assistant.capabilities.family.domain.expenses import ExpenseItem, ExpensePurchase, ExpenseSource
        from compadre_assistant.core.presentation.incoming.events import ImageAttachment
        from compadre_assistant.presentation.telegram.bot import _serialize_telegram_inline_keyboard
        from compadre_assistant.presentation.vk.bot import _vk_screen_action_rows

        proposed = ExpensePurchase(date(2026, 11, 23), ExpenseSource.PHOTO,
                                   (ExpenseItem("Продукты", "Хлеб", 5900),))
        with self._runtime("family") as processor, patch(
            "compadre_assistant.bootstrap.ReceiptRecognizer.recognize", return_value=proposed,
        ) as recognize:
            self._joined_family(processor)
            for identity in (self.owner_tg, self.guest):
                with self.subTest(channel=identity.channel):
                    home = self._send(processor, identity, "/family_expenses")
                    self.assertNotIn("Продолжить черновик", [a.label for a in home.bound_actions])
                    self._choose(processor, identity, home, "Добавить расход")
                    read_image = Mock(return_value=b"receipt")
                    photo = replace(self._event(identity, "чек"), text="", images=(ImageAttachment(read_image),))
                    review = processor(photo)
                    edit = self._choose(processor, identity, review, "Исправить")
                    self._choose(processor, identity, edit, "Магазин")
                    updated = self._send(processor, identity, "Пекарня")
                    old_id = str(self._message_id)
                    self._deliver(updated, old_id)
                    old_save = next(a for a in updated.suggested_actions if a.label == "Сохранить")
                    old_button = next(a for a in updated.bound_actions if a.label == "Сохранить")
                    menu = self._send(processor, identity, "Другое сообщение")
                    if identity.channel == "vk":
                        home = self._send(processor, identity, "/family_expenses")
                        self.assertTrue(home.view_delivery.screen_actions_in_menu)
                        rows = _vk_screen_action_rows(home, max_rows=10)
                        labels = [[button["action"]["label"] for button in row] for row in rows[:2]]
                    else:
                        home = self._choose(processor, identity, menu, "Расходы")
                        rows = _serialize_telegram_inline_keyboard(home, aiogram).inline_keyboard
                        labels = [[button.text for button in row] for row in rows[:2]]
                    self.assertEqual(labels, [["Добавить расход"], ["История", "Категории"]])
                    history = self._choose(processor, identity, home, "История")
                    period = self._choose(processor, identity, history, "Сменить месяц")
                    history = self._choose(processor, identity, period, "Предыдущий месяц")
                    home = self._choose(processor, identity, history, "Назад")
                    resumed = self._choose(processor, identity, home, "Добавить расход")
                    self.assertEqual(response_text(resumed), response_text(updated))
                    self.assertIn("закрыт", response_text(self._send(processor, identity, old_save.command)))
                    old_event = replace(self._event(identity, "callback"),
                                        callback_message_id=None if identity.channel == "vk" else old_id)
                    stale = processor.select_action(old_event, old_button.token)
                    self.assertEqual(stale.callback_outcome, CallbackOutcome.STALE_MENU)
                    self.assertEqual(response_text(stale), "")
                    saved = self._choose(processor, identity, resumed, "Сохранить")
                    self.assertIn("сохранён", response_text(saved))
                    save_again = next(a.command for a in resumed.suggested_actions if a.label == "Сохранить")
                    self.assertIn("закрыт", response_text(self._send(processor, identity, save_again)))
                    home = self._send(processor, identity, "/family_expenses")
                    self.assertNotIn("Продолжить черновик", [a.label for a in home.bound_actions])
                    read_image.assert_called_once_with()
            self.assertEqual(recognize.call_count, 2)
            with connect_database(self.database_path) as conn:
                self.assertEqual(conn.execute("SELECT count(*) FROM family_expenses").fetchone()[0], 2)

    def test_stepwise_expense_with_provider_offline(self) -> None:
        """Пошаговый ввод работает из обычного входа и после ошибки LLM."""
        from compadre_assistant.capabilities.family.domain.recognition import ExpenseRecognitionError

        with self._runtime("family") as processor, patch("compadre_assistant.bootstrap.ReceiptRecognizer.recognize",
                                                         side_effect=ExpenseRecognitionError) as failed:
            self._joined_family(processor)
            for identity in (self.owner_tg, self.guest):
                with self.subTest(channel=identity.channel):
                    home = self._send(processor, identity, "/family_expenses")
                    add = self._choose(processor, identity, home, "Добавить расход")
                    if identity.channel == "vk":
                        add = self._send(processor, identity, "Такси 450")
                        self.assertIn("Не удалось", response_text(add))
                    else:
                        self.assertEqual([a.label for a in add.bound_actions].count("Ввести пошагово"), 1)
                    self._choose(processor, identity, add, "Ввести пошагово")
                    amount = self._send(processor, identity, "Такси")
                    self.assertIn("Такси\n\nВведи сумму в рублях", response_text(amount))
                    self.assertIn("450,50", response_text(self._send(processor, identity, "четыре")))
                    groups = self._send(processor, identity, "450,50")
                    other = self._choose(processor, identity, groups, "Далее" if identity.channel == "vk" else "Далее →")
                    self.assertIn("Страница 2 из", response_text(other))
                    groups = self._choose(processor, identity, other, "Ранее" if identity.channel == "vk" else "← Ранее")
                    self.assertIsNotNone(other.view_delivery.target_message_id)
                    self.assertEqual(groups.view_delivery.target_message_id, other.view_delivery.target_message_id)
                    review = self._choose(processor, identity, groups, "Транспорт")
                    self.assertIn("450,50 ₽", response_text(review))
                    self.assertIn("Такси", response_text(review))
                    self._choose(processor, identity, review, "Сохранить")
            failed.assert_called_once()
            with connect_database(self.database_path) as conn:
                self.assertEqual(conn.execute("SELECT sum(amount) FROM family_expense_items").fetchone()[0], 90100)

    def test_resume_reuses_confirmation_after_lost_save_result(self) -> None:
        """Повтор после утраты результата записи передаёт тот же ключ и редакцию в SQLite."""
        from datetime import date
        from compadre_assistant.capabilities.family.data.sqlite_expenses import SQLiteExpenseRepository
        from compadre_assistant.capabilities.family.domain.expenses import (
            ExpenseItem, ExpensePurchase, ExpenseSource, InvalidExpense,
        )

        identity = self.owner_tg
        purchase = ExpensePurchase(date(2026, 11, 23), ExpenseSource.TEXT, (ExpenseItem("Транспорт", "Такси", 45000),))
        save = SQLiteExpenseRepository.save
        def lose_result(repo, access, operation_id, revision, current):
            save(repo, access, operation_id, revision, current)
            raise InvalidExpense("Ответ хранилища потерян")

        with self._runtime("family") as processor, patch(
            "compadre_assistant.bootstrap.ReceiptRecognizer.recognize", return_value=purchase,
        ):
            self._joined_family(processor)
            home = self._send(processor, identity, "/family_expenses")
            self._choose(processor, identity, home, "Добавить расход")
            draft = self._send(processor, identity, "Такси 450")
            with patch.object(SQLiteExpenseRepository, "save", lose_result):
                self._choose(processor, identity, draft, "Сохранить")
            home = self._send(processor, identity, "/family_expenses")
            resumed = self._choose(processor, identity, home, "Добавить расход")
            saved = self._choose(processor, identity, resumed, "Сохранить")
            self.assertIn("сохранён", response_text(saved))
            with connect_database(self.database_path) as conn:
                self.assertEqual(conn.execute("SELECT count(*) FROM family_expenses").fetchone()[0], 1)

    def test_only_completed_new_input_replaces_draft_in_its_own_chat(self) -> None:
        """Ошибка и отмена нового ввода сохраняют чек автора, готовый новый расход заменяет его."""
        from datetime import date
        from compadre_assistant.capabilities.family.domain.expenses import ExpenseItem, ExpensePurchase, ExpenseSource
        from compadre_assistant.capabilities.family.domain.recognition import ExpenseRecognitionError

        identity = self.owner_tg
        initial = ExpensePurchase(date(2026, 11, 23), ExpenseSource.TEXT,
                                  (ExpenseItem("Продукты", "Хлеб", 5900),))
        with self._runtime("family") as processor, patch(
            "compadre_assistant.bootstrap.ReceiptRecognizer.recognize", side_effect=[initial, ExpenseRecognitionError],
        ) as recognize:
            self._joined_family(processor)
            def home(who=identity):
                return self._send(processor, who, "/family_expenses")
            def add():
                return self._choose(processor, identity, home(), "Добавить расход")
            def resume():
                return self._choose(processor, identity, home(), "Добавить расход")

            add()
            original = self._send(processor, identity, "Хлеб 59")
            old_save = next(a.command for a in original.suggested_actions if a.label == "Сохранить")
            self._send(processor, self.owner_vk, "/family")
            for who in (self.owner_vk, self.guest):
                summary = home(who)
                self.assertIn("Расходы семьи", response_text(summary))
                self.assertNotIn("Продолжить черновик", [a.label for a in summary.bound_actions])
                self.assertIn("закрыт", response_text(self._send(processor, who, old_save)))
            self._choose(processor, identity, add(), "Начать новый расход")
            failed = self._send(processor, identity, "Не удалось прочитать")
            self.assertIn("Не удалось", response_text(failed))
            self.assertEqual(response_text(resume()), response_text(original))
            self._choose(processor, identity, self._choose(processor, identity, add(), "Начать новый расход"), "Ввести пошагово")
            self._send(processor, identity, "Такси")
            self._send(processor, identity, "/cancel")
            self.assertEqual(response_text(resume()), response_text(original))
            self._choose(processor, identity, self._choose(processor, identity, add(), "Начать новый расход"), "Ввести пошагово")
            self._send(processor, identity, "Такси")
            groups = self._send(processor, identity, "450")
            replacement = self._choose(processor, identity, groups, "Транспорт")
            resumed = resume()
            self.assertIn("Такси", response_text(resumed))
            self.assertEqual(response_text(resumed), response_text(replacement))
            self.assertIn("закрыт", response_text(self._send(processor, identity, old_save)))
            self._choose(processor, identity, resumed, "Отменить")
            self.assertNotIn("Продолжить черновик", [a.label for a in home().bound_actions])
            self.assertEqual(recognize.call_count, 2)
            with connect_database(self.database_path) as conn:
                self.assertEqual(conn.execute("SELECT count(*) FROM family_expenses").fetchone()[0], 0)

    def test_failed_receipt_returns_one_expenses_action_in_each_channel(self) -> None:
        """Фоновый отказ оставляет один переход к расходам и доступный ручной ввод."""
        from queue import Queue

        import aiogram
        from compadre_assistant.capabilities.family.domain.recognition import ExpenseRecognitionError
        from compadre_assistant.core.presentation.incoming.events import ImageAttachment
        from compadre_assistant.presentation.telegram.bot import _serialize_telegram_inline_keyboard

        with self._runtime("family") as processor, patch(
            "compadre_assistant.bootstrap.ReceiptRecognizer.recognize", side_effect=ExpenseRecognitionError,
        ):
            self._joined_family(processor)
            for identity in (self.owner_tg, self.guest):
                with self.subTest(channel=identity.channel):
                    home = self._send(processor, identity, "/family_expenses")
                    self._choose(processor, identity, home, "Добавить расход")
                    event = replace(self._event(identity, "чек"), text="", images=(ImageAttachment(lambda: b"receipt"),))
                    replies = Queue()
                    ack = processor(event, replies.put)
                    ack.after_delivery(True)
                    failed = replies.get(timeout=5).response
                    self.assertIn("Не удалось", response_text(failed))
                    if identity.channel == "telegram":
                        rows = _serialize_telegram_inline_keyboard(failed, aiogram).inline_keyboard
                        labels = [button.text for row in rows for button in row]
                        self.assertEqual(labels.count("Расходы"), 1)
                        self.assertEqual(labels.count("Ввести пошагово"), 1)
                        opened = self._choose(processor, identity, failed, "Расходы")
                        self.assertIn("Расходы семьи", response_text(opened))
                    else:
                        section = processor.section_actions(event)
                        self.assertEqual([action.label for action in section].count("Расходы"), 1)
                        manual = self._choose(processor, identity, failed, "Ввести пошагово")
                        self.assertIn("название", response_text(manual))

    def _runtime(self, *capabilities: str) -> AbstractContextManager[ChannelMessageProcessor]:
        return create_channel_message_processor(database_path=self.database_path, enabled_capabilities=capabilities)

    def _event(self, identity: IncomingIdentity, text: str) -> IncomingEvent:
        self._message_id += 1
        return IncomingEvent(
            identity.channel, identity.external_chat_id, str(self._message_id), text, identity.external_user_id,
            action_layout=TELEGRAM_ACTION_LAYOUT if identity.channel == "telegram" else VK_ACTION_LAYOUT,
        )

    def _send(self, processor: ChannelMessageProcessor, identity: IncomingIdentity, text: str) -> IncomingResponse:
        return processor(self._event(identity, text))

    def _deliver(self, response: IncomingResponse, message_id: str) -> None:
        self.assertIsNotNone(response.view_delivery)
        self.assertTrue(response.view_delivery.start())
        response.view_delivery.finish(message_id)
        if response.after_delivery:
            response.after_delivery(True)

    def _choose(
        self, processor: ChannelMessageProcessor, identity: IncomingIdentity, response: IncomingResponse, label: str,
    ) -> IncomingResponse:
        event = self._event(identity, "callback")
        if response.view_delivery is not None:
            message_id = response.view_delivery.target_message_id or str(self._message_id)
            self._deliver(response, message_id)
            event = replace(event, callback_message_id=message_id)
        elif response.after_delivery:
            response.after_delivery(True)
        action = next(action for action in response.bound_actions if action.label == label)
        return processor.select_action(event, action.token)

    def _joined_family(self, processor: ChannelMessageProcessor) -> None:
        self._send(processor, self.owner_tg, "/family")
        self._send(processor, self.owner_tg, "/family_create")
        self._send(processor, self.owner_tg, "Дом")
        issued = self._send(processor, self.owner_tg, "/family_invite create")
        code = re.search(r"Код: ([A-Z2-9-]+)", response_text(issued))
        self.assertIsNotNone(code)
        self._send(processor, self.guest, "/family")
        self._send(processor, self.guest, "/family_join")
        self._send(processor, self.guest, code[1])

    def _decision(self, response: IncomingResponse, choice: str = "yes") -> str:
        if response.after_delivery:
            response.after_delivery(True)
        return next(action.command for action in response.actions if action.command.endswith(f" {choice}"))

    def _member_command(
        self, processor: ChannelMessageProcessor, identity: IncomingIdentity, name: str, operation: str,
    ) -> str:
        roster = self._send(processor, identity, "/family_members commands")
        reference = re.search(rf"{re.escape(name)} \([^)]+\) — /family_members ([\w-]+)", response_text(roster))
        self.assertIsNotNone(reference)
        self._deliver(roster, str(self._message_id))
        card = self._send(processor, identity, f"/family_members {reference[1]}")
        self._deliver(card, str(self._message_id))
        return f"/family_{operation} {reference[1]}"

    def _seed_shopping(self, text: str, *, buy: tuple[int, ...] = ()) -> None:
        with connect_database(self.database_path) as connection:
            owner = create_user_identity_service(connection).resolve_without_touch(self.owner_tg)
            self.assertIsNotNone(owner)
            repository = SQLiteFamilyRepository(connection)
            family = repository.find_for_member(owner.id)
            self.assertIsNotNone(family)
            joined_at = next(member.joined_at for member in repository.list_members(owner.id, family.id)
                             if member.app_user_id == owner.id)
            shopping = ManageShopping(repository)
            shopping.add(owner.id, family.id, text, actor_joined_at=joined_at)
            if buy:
                shopping.buy(owner.id, family.id, buy, actor_joined_at=joined_at)

    def _rejoin_guest(self) -> None:
        with connect_database(self.database_path) as connection:
            profiles = create_user_identity_service(connection)
            guest = profiles.resolve_without_touch(self.guest)
            owner = profiles.resolve_without_touch(self.owner_tg)
            repository = SQLiteFamilyRepository(connection)
            family = repository.find_for_member(guest.id)
            actor = next(member for member in repository.list_members(guest.id, family.id)
                         if member.app_user_id == guest.id)
            repository.leave(guest.id, family.id, actor_joined_at=actor.joined_at)
            invitations = ManageInvitations(repository, clock=lambda: actor.joined_at + timedelta(minutes=1))
            invitations.join(guest.id, invitations.issue(owner.id, family.id).code)

    def test_outbound_route_channel_choice_concurrency_retry_and_unknown_result(self) -> None:
        """Смена канала, конкурентный polling и потеря подтверждения учитываются после рестарта."""
        from compadre_assistant.core.presentation.notifications import NotificationRetry
        from compadre_assistant.core.presentation.incoming.events import ReplyAddress

        with self._runtime("family") as first, self._runtime("family") as second:
            self._joined_family(first)
            self._send(first, self.guest, "/family_shopping")
            self._send(first, self.guest, "/add Хлеб")
            self._send(first, self.owner_vk, "/settings")
            self._send(first, self.owner_vk, "/connect")
            self._send(first, self.owner_vk, "/notifications vk")
            at = datetime.now(UTC) + timedelta(minutes=3)
            calls = []

            def delivery(address, response):
                calls.append((address, response))
                self.assertEqual(address, ReplyAddress("vk", self.owner_vk.external_chat_id))
                self.assertIn("Хлеб", response_text(response))

            first.dispatch_notifications("telegram", delivery, now=at)
            self.assertEqual(calls, [])
            with connect_database(self.database_path) as db, db:
                db.execute("UPDATE app_users SET notification_channel = NULL WHERE id = 1")
            second.dispatch_notifications("vk", delivery, now=at)
            self.assertEqual(calls, [])
            self._send(first, self.owner_vk, "/notifications vk")

            def rate_limited(address, response):
                delivery(address, response)
                raise NotificationRetry(30)

            first.dispatch_notifications("vk", rate_limited, now=at)
            second.dispatch_notifications("vk", delivery, now=at + timedelta(seconds=29))
            self.assertEqual(len(calls), 1)
            barrier = Barrier(2)
            def run(processor):
                barrier.wait(timeout=3)
                processor.dispatch_notifications("vk", delivery, now=at + timedelta(seconds=30))
            with ThreadPoolExecutor(max_workers=2) as pool:
                list(pool.map(run, (first, second)))
            self.assertEqual(len(calls), 2)
            self.assertEqual(calls[0][0], calls[1][0])
            self.assertEqual(calls[0][1].content, calls[1][1].content)
            self.assertEqual(
                [a for a in calls[0][1].bound_actions if a.command == "/family shopping"],
                [a for a in calls[1][1].bound_actions if a.command == "/family shopping"],
            )
            self.assertIn("/connect", response_text(self._send(first, self.owner_vk, "/help")))

            self._send(first, self.guest, "/add Хлеб")
            def lost(address, response):
                delivery(address, response)
                raise TimeoutError("Тестовая потеря подтверждения")
            with self.assertLogs("compadre_assistant.capabilities.family.presentation.notifications", level="ERROR"):
                second.dispatch_notifications("vk", lost, now=at)
        with self._runtime("family") as restarted:
            restarted.dispatch_notifications("vk", delivery, now=at + timedelta(days=1))
            self.assertEqual(len(calls), 3)

    def test_channel_notification_serialization_and_stale_membership(self) -> None:
        """Адаптеры отправляют настоящие кнопки; повторное вступление делает старый вход недоступным."""
        import asyncio
        import json
        import aiogram
        from unittest.mock import AsyncMock, Mock
        from compadre_assistant.presentation.telegram.bot import _send_telegram_notification
        from compadre_assistant.presentation.vk.bot import _send_vk_notification, VkApiRejection, VkRateLimitError
        from compadre_assistant.core.presentation.notifications import NotificationDeclined, NotificationRetry

        with self._runtime("family") as processor:
            self._joined_family(processor)
            self._send(processor, self.owner_tg, "/family_shopping")
            self._send(processor, self.owner_tg, "/add Чай")
            due = datetime.now(UTC) + timedelta(minutes=3)
            sent = []
            processor.dispatch_notifications("vk", lambda *args: sent.append(args), now=due)
            address, response = sent[0]
            vk = Mock()
            vk.send_message.return_value = 42
            _send_vk_notification(vk, address, response)
            markup = json.loads(vk.send_message.call_args.kwargs["keyboard"])
            self.assertFalse(markup["inline"])
            key = next(button["action"] for row in markup["buttons"] for button in row
                       if button["action"]["label"] == "Открыть покупки")
            self.assertEqual(key["label"], "Открыть покупки")
            token = json.loads(key["payload"])["token"]
            vk.send_message.side_effect = VkRateLimitError()
            with self.assertRaises(NotificationRetry):
                _send_vk_notification(vk, address, response)
            vk.send_message.side_effect = VkApiRejection()
            with self.assertRaises(NotificationDeclined):
                _send_vk_notification(vk, address, response)
            from compadre_assistant.capabilities.family.presentation.handler import FamilyCapability
            original = FamilyCapability.notification_destination
            def transfer_between_checks(handler, user_id, target, reference):
                command = original(handler, user_id, target, reference)
                self.assertIsNotNone(command)
                with connect_database(self.database_path) as db, db:
                    repository = SQLiteFamilyRepository(db)
                    family_id = repository.create(3, "Другая семья", due).id
                    ManageShopping(repository).add(3, family_id, "Чужой сыр", actor_joined_at=due)
                    db.execute("DELETE FROM family_members WHERE app_user_id = 2")
                    db.execute("INSERT INTO family_members VALUES (?, 2, ?)", (family_id, due.isoformat()))
                return command
            with patch.object(FamilyCapability, "notification_destination", transfer_between_checks):
                stale = processor.select_action(self._event(self.guest, "callback"), token)
                self.assertNotIn("Чужой сыр", response_text(stale))
                self.assertIn("Доступ к семье завершён", response_text(stale))
            with connect_database(self.database_path) as db, db:
                db.execute("DELETE FROM family_members WHERE app_user_id = 2")
                db.execute("INSERT INTO family_members VALUES (1, 2, ?)", (due.isoformat(),))
            self.assertNotIn("Чай", response_text(processor.select_action(self._event(self.guest, "callback"), token)))
            self._send(processor, self.guest, "/family_shopping")
            self._send(processor, self.guest, "/add Чай")
            telegram = AsyncMock()
            outgoing = []
            processor.dispatch_notifications("telegram", lambda addr, msg: outgoing.append((addr, msg)), now=due)
            (telegram_address, telegram_response), = outgoing
            asyncio.run(_send_telegram_notification(telegram, aiogram, telegram_address, telegram_response))
            button = telegram.send_message.call_args.kwargs["reply_markup"].inline_keyboard[0][0]
            telegram.send_message.side_effect = aiogram.exceptions.TelegramRetryAfter(
                method=aiogram.methods.SendMessage(chat_id="1", text="тест"), message="test", retry_after=3,
            )
            with self.assertRaises(NotificationRetry):
                asyncio.run(_send_telegram_notification(telegram, aiogram, telegram_address, telegram_response))
            self.assertEqual(button.text, "Открыть покупки")
            opened = processor.select_action(self._event(self.owner_tg, "callback"), button.callback_data)
            self.assertIn("Чай", response_text(opened))

    def test_delivered_notice_manual_entry_survives_restart_in_its_own_chat(self) -> None:
        """Сводка хранит ручной вход через рестарт лишь на адресе подтверждённой доставки."""
        with self._runtime("family") as first:
            self._joined_family(first)
            self._send(first, self.owner_vk, "/settings")
            self._send(first, self.owner_vk, "/connect")
            self._send(first, self.owner_vk, "/notifications vk")
            self._send(first, self.guest, "/family_shopping")
            self._send(first, self.guest, "/add Клюква")
            self.assertNotIn("/family shopping", response_text(self._send(first, self.owner_vk, "/help")))
            sent = []
            first.dispatch_notifications("vk", lambda address, message: sent.append(message),
                                         now=datetime.now(UTC) + timedelta(minutes=3))
            self.assertEqual(len(sent), 1)
        with self._runtime("family") as restarted:
            self.assertNotIn("/family shopping", response_text(self._send(restarted, self.owner_tg, "/help")))
            self.assertIn("/family shopping", response_text(self._send(restarted, self.owner_vk, "/help")))
            self.assertIn("Клюква", response_text(self._send(restarted, self.owner_vk, "/family shopping")))

    def test_notification_entry_from_settings_and_restarted_processor(self) -> None:
        """Оба личных канала проверяют исходный адрес и открывают обычную страницу покупок."""
        from compadre_assistant.capabilities.family.presentation.notifications import shopping_notification
        from compadre_assistant.capabilities.family.domain.shopping_notifications import ShoppingBatch

        with self._runtime("family") as processor:
            self._joined_family(processor)
            self._send(processor, self.owner_tg, "/family_shopping")
            self._send(processor, self.owner_tg, "/add " + "\n".join(f"Товар {i}" for i in range(1, 21)))
            with connect_database(self.database_path) as connection:
                user = create_user_identity_service(connection).resolve_without_touch(self.owner_tg)
                repository = SQLiteFamilyRepository(connection)
                family = repository.find_for_member(user.id)
                member = next(m for m in repository.list_members(user.id, family.id) if m.app_user_id == user.id)
                items = ManageShopping(repository).list_items(user.id, family.id, actor_joined_at=member.joined_at)
            batch = ShoppingBatch(1, family.id, user.id, member.joined_at)
            tokens = {}
            for identity in (self.owner_tg, self.owner_vk):
                event = self._event(identity, "callback")
                for count in (1, 5, 6, 20):
                    notification = shopping_notification(batch, items[:count], {user.id: "Оля"}, event.reply_address)
                    preview = response_text(notification)
                    self.assertIn("Оля", preview)
                    self.assertEqual(preview.count("Товар "), min(count, 5))
                    self.assertEqual("и ещё" in preview, count > 5)
                    if count > 5:
                        self.assertIn(f"и ещё {count - 5}", preview)
                mixed = shopping_notification(batch, (items[0], replace(items[1], created_by_app_user_id=99,
                    name="Я" * 150)), {user.id: "Оля", 99: "Илья"}, event.reply_address)
                self.assertIn("Оля, Илья", response_text(mixed))
                self.assertIn("Я" * 79 + "…", response_text(mixed))
                tokens[identity.channel] = notification.bound_actions[0].token
                self._send(processor, identity, "/settings")
        with self._runtime("family") as processor:
            for identity in (self.owner_tg, self.owner_vk):
                event = self._event(identity, "callback")
                wrong_channel = "vk" if identity.channel == "telegram" else "telegram"
                rejected = processor.select_action(event, tokens[wrong_channel])
                self.assertNotIn("Товар 1", response_text(rejected))
                opened = processor.select_action(event, tokens[identity.channel])
                self.assertIn("1/2", response_text(opened))
                self.assertIn("10. Товар 10", response_text(opened))
                self.assertIn("/add", response_text(self._send(processor, identity, "/help")))
                page = self._send(processor, identity, "/family_shopping page 2")
                self.assertIn("20. Товар 20", response_text(page))
            rejected = processor.select_action(self._event(self.guest, "callback"), tokens["vk"])
            self.assertNotIn("Товар 1", response_text(rejected))

    def test_shopping_section_is_scoped_to_tab_chat_and_revision(self) -> None:
        """Покупки открываются участнику и меняют каталог только одного чата."""
        with self._runtime("family") as processor:
            self._joined_family(processor)
            self._send(processor, self.owner_vk, "/family")
            home = self._send(processor, self.owner_tg, "/family")
            self.assertIn("/family_members", response_text(self._send(processor, self.owner_tg, "/help")))
            opened = self._choose(processor, self.owner_tg, home, "Покупки")
            self.assertIn("Список покупок пуст", response_text(opened))
            self.assertIsNotNone(opened.view_delivery)
            self._deliver(opened, "1")
            self.assertNotIn("/family_members", response_text(self._send(processor, self.owner_tg, "/help")))
            self.assertIn("/family_members", response_text(self._send(processor, self.owner_vk, "/help")))
            home_action = next(action for action in opened.bound_actions if action.label == "Назад")
            event = replace(self._event(self.owner_tg, "callback"), callback_message_id="1")
            back = processor.select_action(event, home_action.token)
            self.assertIn("Семья «Дом»", response_text(back))
            back.after_delivery(True)
            self.assertIn("/family_members — Участники", response_text(self._send(processor, self.owner_tg, "/help")))
            self._send(processor, self.owner_tg, "/family_shopping")
            self._send(processor, self.owner_tg, "/family")
            self.assertIn("/family_members", response_text(self._send(processor, self.owner_tg, "/help")))
            self.assertIn("Открой список", response_text(self._send(processor, self.owner_tg, "/family_shopping page 2")))

    def test_nested_member_and_invitation_navigation_opens_parent(self) -> None:
        """Возврат из вложенных экранов открывает их родителя в обоих каналах."""
        with self._runtime("family") as processor:
            self._joined_family(processor)
            for identity in (self.owner_tg, self.owner_vk):
                with self.subTest(channel=identity.channel):
                    home = self._send(processor, identity, "/family")
                    self.assertIn("Семья «Дом»", response_text(home).splitlines())
                    self.assertIn("/family_members commands [<page>]", response_text(
                        self._send(processor, identity, "/help"),
                    ))
                    roster = (self._choose(processor, identity, home, "Участники") if identity.channel == "telegram"
                              else self._send(processor, identity, "/family_members"))
                    member = self._choose(processor, identity, roster, "2. Илья")
                    self.assertIn("Илья\nУчастник семьи «Дом».", response_text(member))
                    self.assertIn("Исключить, Передать роль", response_text(member))
                    roster = self._choose(processor, identity, member, "Назад")
                    self.assertIn("Участники семьи «Дом»", response_text(roster))
                    home = self._choose(processor, identity, roster, "Назад")
                    self.assertIn("Семья «Дом»", response_text(home))
                    invitation = (self._choose(processor, identity, home, "Пригласить")
                                  if identity.channel == "telegram"
                                  else self._send(processor, identity, "/family_invite"))
                    self.assertIn("Приглашение в семью «Дом»", response_text(invitation).splitlines())
                    issued = self._choose(processor, identity, invitation, "Создать код")
                    self.assertIn("По коду можно вступить один раз", response_text(issued))
                    self.assertNotIn("/family_invite", response_text(issued))
                    invitation = self._choose(processor, identity, issued, "Назад")
                    self.assertIn("Приглашение в семью «Дом»", response_text(invitation).splitlines())
                    self.assertIn("Семья «Дом»", response_text(self._choose(processor, identity, invitation, "Назад")))

    def test_shopping_pages_preserve_groups_numbers_and_full_titles(self) -> None:
        """На странице остаются номера, а полное длинное название доступно отдельно."""
        with self._runtime("family") as processor:
            self._joined_family(processor)
            long_title = "<пакет>&" * 20
            self._seed_shopping("\n".join([long_title, "Хлеб", *(f"Товар {number}" for number in range(2, 12))]),
                                buy=(2,))
            opened = self._send(processor, self.owner_tg, "/family_shopping")
            first_page = response_text(opened)
            self.assertIn("1/2", first_page)
            self.assertIn("Нужно купить", first_page)
            self.assertNotIn("Куплено", first_page)
            self.assertNotIn("Смотри другие страницы", first_page)
            self.assertIn(f"1. {long_title}", first_page.splitlines())
            self.assertNotIn("/family_shopping item", first_page)
            self.assertEqual(response_text(self._send(processor, self.owner_tg, "/family_shopping item 1")),
                             f"1. {long_title}")
            self._deliver(opened, "4")
            action = next(action for action in opened.bound_actions if action.label == "Следующая страница")
            event = replace(self._event(self.owner_tg, "callback"), callback_message_id="4")
            updated = processor.select_action(event, action.token)
            self.assertIn("2/2", response_text(updated))
            self.assertIn("11. Товар 11\n\nКуплено\n1. Хлеб", response_text(updated))
            self.assertEqual(updated.view_delivery.target_message_id, "4")

    def test_shopping_page_from_previous_family_cannot_read_new_family(self) -> None:
        """При смене семейного членства старый раздел теряет доступ к покупкам."""
        with self._runtime("family") as processor:
            self._joined_family(processor)
            self._send(processor, self.guest, "/family_shopping")
            with connect_database(self.database_path) as connection:
                user = create_user_identity_service(connection).resolve_without_touch(self.guest)
                self.assertIsNotNone(user)
                repository = SQLiteFamilyRepository(connection)
                old = repository.find_for_member(user.id)
                self.assertIsNotNone(old)
                actor = next(member for member in repository.list_members(user.id, old.id) if member.app_user_id == user.id)
                repository.leave(user.id, old.id, actor_joined_at=actor.joined_at)
                joined_at = datetime.now(UTC)
                new = repository.create(user.id, "Новый дом", joined_at)
                ManageShopping(repository).add(user.id, new.id, "Секретный список", actor_joined_at=joined_at)
            stale = self._send(processor, self.guest, "/family_shopping page 1")
            self.assertIn("Доступ к семье завершён", response_text(stale))
            self.assertNotIn("Секретный список", response_text(stale))
            fresh = self._send(processor, self.guest, "/family_shopping")
            self.assertIn("Секретный список", response_text(fresh))

    def test_shopping_text_commands_require_open_section_and_confirmed_page(self) -> None:
        """Ручные команды опираются на показанные позиции в исходном чате."""
        with self._runtime("family") as processor:
            self._joined_family(processor)
            self.assertNotIn("/add",
                          response_text(self._send(processor, self.owner_tg, "/help")))
            self.assertIn("Открой список", response_text(self._send(processor, self.owner_tg, "/add Чай")))
            self._send(processor, self.owner_tg, "/family_shopping")
            help_text = response_text(self._send(processor, self.owner_tg, "/help"))
            for command in ("/add", "/buy", "/delete"):
                self.assertIn(command, help_text)
            direct = self._send(processor, self.owner_tg, "/add Хлеб\n\n Чай ")
            self.assertIn("1. Хлеб\n2. Чай", response_text(direct))
            self.assertIsNone(direct.view_delivery.target_message_id)
            self._deliver(direct, "100")
            self.assertIn("На ввод 10 минут", response_text(self._send(processor, self.owner_tg, "/add")))
            added = self._send(processor, self.owner_tg, "Чай\n\nМолоко, 2 л")
            self.assertIn("3. Чай\n4. Молоко, 2 л", response_text(added))
            self.assertIsNone(added.view_delivery.target_message_id)
            self._deliver(added, "101")
            self._send(processor, self.guest, "/family_shopping")
            for command in ("/buy 2", "/delete 2"):
                self.assertIn("Открой выбор", response_text(self._send(processor, self.guest, command)))
            buying = self._send(processor, self.guest, "/buy")
            self.assertIn("пришли номер товара. На выбор 10 минут.", response_text(buying))
            self._deliver(buying, "102")
            for bad in ("0", "-4", "1,2", "5", "9223372036854775807"):
                with self.subTest(bad=bad):
                    invalid = self._send(processor, self.guest, bad)
                    self.assertIn("Пришли один номер", response_text(invalid))
            read = self._send(processor, self.owner_tg, "/family_shopping")
            self.assertIn("2. Чай", response_text(read))
            self.assertNotIn("Куплено", response_text(read))
            self._deliver(read, "103")
            removed = self._send(processor, self.guest, "2")
            self.assertIn("Нужно купить\n1. Хлеб\n2. Чай\n3. Молоко, 2 л", response_text(removed))
            self._deliver(removed, "102")
            self._deliver(self._send(processor, self.owner_tg, "/delete"), "103")
            self._deliver(self._send(processor, self.owner_tg, "1"), "103")
            read = self._send(processor, self.owner_tg, "/family_shopping")
            self.assertIn("Нужно купить\n1. Чай\n2. Молоко, 2 л\n\nКуплено\n1. Чай", response_text(read))
            cleared = self._send(processor, self.owner_tg, "/family_clear_bought")
            self.assertIn("1. Чай", response_text(cleared))
            self.assertNotIn("Куплено", response_text(cleared))
            self.assertNotIn("Очистить купленное", response_text(cleared))

    def test_shopping_menu_query_reads_the_same_actions_without_executing_input(self) -> None:
        """Запрос раздела сохраняет режим, покупки и даже просроченную запись ожидания."""
        with self._runtime("family") as processor:
            self._joined_family(processor)
            self._seed_shopping("Хлеб")
            for identity in (self.owner_tg, self.owner_vk):
                with self.subTest(channel=identity.channel):
                    self._send(processor, identity, "/family")
                    ordinary = self._send(processor, identity, "/family_shopping")
                    probe = self._event(identity, "/exit")
                    offered = processor.section_actions(probe)
                    self.assertEqual(offered, ordinary.suggested_actions)
                    self.assertEqual([action.label for action in offered], ["Добавить", "Купить", "Удалить", "Назад", "Помощь"])
                    self.assertTrue(all(action.scope is ActionScope.SECTION for action in offered))

                    prompt = self._send(processor, identity, "/add")
                    probe = self._event(identity, "Непринятая покупка")
                    pending = processor._pending_inputs.get(probe.reply_address)
                    self.assertIsNotNone(pending)
                    cancel = processor.section_actions(probe)
                    self.assertEqual(cancel, prompt.suggested_actions)
                    self.assertEqual([action.purpose for action in cancel], [ActionPurpose.CANCEL, ActionPurpose.ACTION])
                    self.assertIs(processor._pending_inputs.get(probe.reply_address), pending)

                    with patch.object(processor._pending_inputs, "_clock", return_value=pending.expires_at):
                        self.assertEqual(processor.section_actions(probe), offered)
                        self.assertIs(processor._pending_inputs.get(probe.reply_address), pending)

                    self._send(processor, identity, "/cancel")
                    final = self._send(processor, identity, "/family_shopping")
                    self.assertIn("1. Хлеб", response_text(final))
                    self.assertNotIn("Непринятая покупка", response_text(final))

    def test_help_keeps_middle_choice_page_deadline_and_original_buttons(self) -> None:
        """Обе формы справки сохраняют среднюю страницу, срок и кнопки выбора."""
        with self._runtime("family") as processor:
            self._joined_family(processor)
            self._seed_shopping("\n".join(f"Товар {number}" for number in range(1, 31)))
            for identity in (self.owner_tg, self.owner_vk):
                with self.subTest(channel=identity.channel):
                    self._send(processor, identity, "/family")
                    self._send(processor, identity, "/family_shopping")
                    ordinary = self._send(processor, identity, "/family_shopping page 2")
                    choice = self._choose(processor, identity, ordinary, "Купить")
                    message_id = choice.view_delivery.target_message_id or "700"
                    self._deliver(choice, message_id)
                    event = replace(self._event(identity, "callback"), callback_message_id=message_id)
                    pending = processor._pending_inputs.get(event.reply_address)
                    help_action = next(action for action in choice.bound_actions if action.label == "Помощь")
                    help_response = processor.select_action(event, help_action.token)
                    self.assertEqual(response_text(help_response), response_text(self._send(processor, identity, "/help")))
                    self.assertIs(processor._pending_inputs.get(event.reply_address), pending)
                    self.assertTrue(help_response.preserve_source_actions)
                    invalid = self._send(processor, identity, "не номер")
                    self.assertNotIn("/cancel", response_text(invalid))
                    self.assertEqual([action.label for action in invalid.bound_actions], ["Назад", "Помощь"])
                    self.assertIs(processor._pending_inputs.get(event.reply_address), pending)
                    back_action = next(action for action in choice.bound_actions if action.label == "Назад")
                    back = processor.select_action(event, back_action.token)
                    self.assertIn("Список покупок · 2/3", response_text(back))
                    self.assertIsNone(processor._pending_inputs.get(event.reply_address))
                    self.assertNotIn("/family", response_text(back))

    def test_old_shopping_add_input_cannot_continue_after_rejoining_same_family(self) -> None:
        """Ожидание не добавляет текст после выхода и повторного вступления в ту же семью."""
        with self._runtime("family") as processor:
            self._joined_family(processor)
            self._send(processor, self.guest, "/family_shopping")
            self._send(processor, self.guest, "/add")
            self._rejoin_guest()
            stale = self._send(processor, self.guest, "Старое ожидание")
            self.assertIn("Доступ к семье завершён", response_text(stale))
            stale = self._send(processor, self.guest, "/add Устаревшая команда")
            self.assertIn("Доступ к семье завершён", response_text(stale))
            self.assertIn("Список покупок пуст", response_text(self._send(processor, self.guest, "/family_shopping")))
            self.assertIn("1. Свежая покупка", response_text(self._send(processor, self.guest, "/add Свежая покупка")))

    def test_previous_membership_buttons_and_target_cannot_be_used_after_failed_reopen(self) -> None:
        """После повторного вступления прежний список недоступен даже при сбое новой отправки."""
        with self._runtime("family") as processor:
            self._joined_family(processor)
            self._seed_shopping("Хлеб")
            self.assertIsNone(self._send(processor, self.guest, "/family_shopping").view_delivery.target_message_id)
            selecting = self._send(processor, self.guest, "/buy")
            self.assertIsNone(selecting.view_delivery.target_message_id)
            self._deliver(selecting, "40")
            old_choice = next(action for action in selecting.bound_actions if action.label == "1. Хлеб")

            self._rejoin_guest()
            before_reopen = self._send(processor, self.guest, "/buy")
            self.assertIn("Доступ к семье завершён", response_text(before_reopen))
            self._send(processor, self.guest, "/family_shopping")
            reopened = self._send(processor, self.guest, "/buy")
            self.assertIsNone(reopened.view_delivery.target_message_id)
            self.assertTrue(reopened.view_delivery.start())
            reopened.view_delivery.finish(None)
            event = replace(self._event(self.guest, "callback"), callback_message_id="40")
            stale = processor.select_action(event, old_choice.token)
            self.assertEqual(stale.callback_outcome, CallbackOutcome.STALE_MENU)
            self.assertEqual(response_text(stale), "")
            self.assertIsNone(stale.view_delivery)

            recovery = self._send(processor, self.guest, "/buy")
            self.assertIn("Не удалось обновить список", response_text(recovery))
            self.assertIsNone(recovery.view_delivery)
            latest = self._send(processor, self.guest, "/family_shopping")
            self.assertIn("Нужно купить\n1. Хлеб", response_text(latest))
            self.assertNotIn("Куплено", response_text(latest))

    def test_concurrent_channel_choices_of_same_item_apply_once(self) -> None:
        """Участники Telegram и VK получают один результат покупки и независимые edit-цели."""
        with self._runtime("family") as processor:
            self._joined_family(processor)
            self._seed_shopping("Хлеб")
            choices = []
            for identity, message_id in ((self.owner_tg, "41"), (self.guest, "42")):
                opened = self._send(processor, identity, "/family_shopping")
                if identity.channel == "telegram":
                    self._deliver(opened, message_id)
                selecting = self._send(processor, identity, "/buy")
                self.assertEqual(selecting.view_delivery.target_message_id,
                                 message_id if identity.channel == "telegram" else None)
                self._deliver(selecting, message_id)
                choice = next(action for action in selecting.bound_actions if action.label == "1. Хлеб")
                event = replace(self._event(identity, "callback"), callback_message_id=message_id)
                choices.append((event, choice.token))

            ready = Barrier(2)

            def choose(choice: tuple[IncomingEvent, str]) -> IncomingResponse:
                ready.wait(timeout=5)
                return processor.select_action(*choice)

            with ThreadPoolExecutor(max_workers=2) as workers:
                results = tuple(workers.map(choose, choices))
            self.assertEqual([result.view_delivery.target_message_id for result in results], ["41", "42"])
            for result in results:
                self.assertIn("В «Нужно купить» пока ничего нет", response_text(result))
            self.assertEqual(sum("№1 уже куплен" in response_text(result) for result in results), 1)

    def test_number_is_unavailable_until_that_page_is_delivered(self) -> None:
        """Ошибки и запоздалые подтверждения доставки не активируют номер другой страницы."""
        with self._runtime("family") as processor:
            self._joined_family(processor)
            self._seed_shopping("Хлеб\nМолоко")
            self._send(processor, self.guest, "/family_shopping")
            buy = self._send(processor, self.guest, "/buy")
            self.assertTrue(buy.view_delivery.start())
            self.assertIn("Список для выбора недоступен", response_text(self._send(processor, self.guest, "1")))

            # Первая публикация ещё идёт, поэтому новое представление не допускается.
            skipped = self._send(processor, self.guest, "/delete")
            self.assertIsNone(skipped.view_delivery)
            buy.view_delivery.finish("100")
            self.assertIn("Список для выбора недоступен", response_text(self._send(processor, self.guest, "1")))

            failed = self._send(processor, self.guest, "/delete")
            self.assertTrue(failed.view_delivery.start())
            failed.view_delivery.finish(None)
            self.assertIn("Список для выбора недоступен", response_text(self._send(processor, self.guest, "1")))
            read = self._send(processor, self.guest, "/family_shopping")
            self.assertIn("Нужно купить\n1. Хлеб\n2. Молоко", response_text(read))
            self.assertNotIn("Куплено", response_text(read))

    def test_position_shift_and_cancel_do_not_apply_a_different_item(self) -> None:
        """Второй чат сдвигает номер, первый должен получить новый список и подтвердить выбор."""
        with self._runtime("family") as processor:
            self._joined_family(processor)
            self._seed_shopping("Хлеб\nМолоко\nСыр")
            self._deliver(self._send(processor, self.owner_tg, "/family_shopping"), "100")
            self._send(processor, self.guest, "/family_shopping")
            self._deliver(self._send(processor, self.owner_tg, "/buy"), "100")
            self._deliver(self._send(processor, self.guest, "/delete"), "101")
            self._deliver(self._send(processor, self.guest, "1"), "101")
            shifted = self._send(processor, self.owner_tg, "2")
            self.assertIn("Нумерация изменилась", response_text(shifted))
            self.assertIn("Нужно купить\n1. Молоко\n2. Сыр", response_text(shifted))
            self._deliver(shifted, "100")
            self.assertIn("Ввод отменён", response_text(self._send(processor, self.owner_tg, "/cancel")))
            self._send(processor, self.owner_tg, "2")
            read = self._send(processor, self.owner_tg, "/family_shopping")
            self.assertIn("1. Молоко\n2. Сыр", response_text(read))
            self.assertNotIn("Куплено", response_text(read))
            self._deliver(read, "102")
            selecting = self._send(processor, self.owner_tg, "/buy")
            self._deliver(selecting, "102")
            back = next(action for action in selecting.bound_actions if action.label == "Назад")
            event = replace(self._event(self.owner_tg, "callback"), callback_message_id="102")
            self._deliver(processor.select_action(event, back.token), "102")
            self._send(processor, self.owner_tg, "1")
            ordinary = self._send(processor, self.owner_tg, "/family_shopping")
            self.assertIn("Нужно купить\n1. Молоко\n2. Сыр", response_text(ordinary))
            self.assertNotIn("Куплено", response_text(ordinary))

    def test_repeated_number_message_is_not_applied_to_next_item(self) -> None:
        """Повтор старого сообщения после обновления не выбирает товар с новым номером."""
        with self._runtime("family") as processor:
            self._joined_family(processor)
            self._seed_shopping("Хлеб\nМолоко\nСыр")
            self._deliver(self._send(processor, self.owner_tg, "/family_shopping"), "100")
            self._deliver(self._send(processor, self.owner_tg, "/buy"), "100")
            message = self._event(self.owner_tg, "1")
            self._deliver(processor(message), "100")
            repeat = processor(message)
            self.assertIn("Это сообщение уже обработано", response_text(repeat))
            self.assertIsNone(repeat.view_delivery)
            self._deliver(self._send(processor, self.owner_tg, "1"), "100")
            ordinary = self._send(processor, self.owner_tg, "/family_shopping")
            self.assertIn("Нужно купить\n1. Сыр\n\nКуплено\n1. Хлеб\n2. Молоко", response_text(ordinary))

    def test_buy_seven_uses_the_delivered_item_for_command_and_button(self) -> None:
        """Текст и кнопка вызывают /buy 7 с тем товаром, который стоял седьмым при доставке."""
        from compadre_assistant.capabilities.family.presentation.handler import FamilyCapability

        received = []
        handle = FamilyCapability.handle

        def observe(capability, context, event):
            if event.text == "/buy 7":
                received.append((event.text, event.action_target.item_number if event.action_target else None))
            return handle(capability, context, event)

        with self._runtime("family") as processor, patch.object(FamilyCapability, "handle", observe):
            self._joined_family(processor)
            self._seed_shopping("\n".join(f"Товар {i}" for i in range(1, 11)))
            self._send(processor, self.owner_tg, "/family_shopping")
            self._send(processor, self.guest, "/family_shopping")
            choice = self._send(processor, self.owner_tg, "/family_shopping buy 2")
            self._deliver(choice, "100")
            self.assertIn("/buy 7 — 7. Товар 7", response_text(self._send(processor, self.owner_tg, "/help")))
            self._deliver(self._send(processor, self.guest, "/delete"), "101")
            self._deliver(self._send(processor, self.guest, "1"), "101")
            message = self._event(self.owner_tg, "/buy 7")
            shifted = processor(message)
            self.assertIn("Нумерация изменилась", response_text(shifted))
            self._deliver(shifted, "100")
            self.assertIn("уже обработано", response_text(processor(message)))
            row = next(item for item in shifted.bound_actions if item.command == "/buy 7")
            self.assertEqual(row.label, "7. Товар 8")
            self._deliver(self._send(processor, self.guest, "1"), "101")
            event = replace(self._event(self.owner_tg, "callback"), callback_message_id="100")
            shifted = processor.select_action(event, row.token)
            self.assertIn("Нумерация изменилась", response_text(shifted))
            self._deliver(shifted, "100")
            self.assertEqual(processor.select_action(event, row.token).callback_outcome, CallbackOutcome.ALREADY_SELECTED)
            self.assertEqual(received, [("/buy 7", 7), ("/buy 7", 8)])
            row = next(item for item in shifted.bound_actions if item.command == "/buy 7")
            with patch.object(processor._pending_inputs, "expired", return_value=True):
                stale = processor.select_action(event, row.token)
                self.assertEqual(stale.callback_outcome, CallbackOutcome.STALE_MENU)
                expired = self._send(processor, self.owner_tg, "/buy 7")
                self.assertIn("Открой выбор", response_text(expired))
            ordinary = self._send(processor, self.owner_tg, "/family_shopping")
            self.assertIn("7. Товар 9", response_text(ordinary))
            self.assertNotIn("Куплено", response_text(ordinary))

    def test_choice_beyond_ten_keeps_the_product_after_another_chat_shifts_numbers(self) -> None:
        """Оба способа выбора требуют пересмотра страницы после сдвига номеров."""
        with self._runtime("family") as processor:
            self._joined_family(processor)
            self._seed_shopping("\n".join(f"Товар {number:02d}" for number in range(1, 14)))
            self._deliver(self._send(processor, self.owner_tg, "/family_shopping"), "100")
            origin = self._send(processor, self.owner_tg, "/family_shopping page 2")
            self._deliver(origin, "100")
            first_action = next(action for action in origin.bound_actions if action.label == "Купить")
            event = replace(self._event(self.owner_tg, "callback"), callback_message_id="100")
            choosing = processor.select_action(event, first_action.token)
            self.assertIn("3/3", response_text(choosing))
            self.assertIn("11. Товар 11", response_text(choosing))
            self._deliver(choosing, "100")

            self._send(processor, self.guest, "/family_shopping")
            self._deliver(self._send(processor, self.guest, "/delete"), "102")
            self._deliver(self._send(processor, self.guest, "1"), "102")
            shifted = self._send(processor, self.owner_tg, "11")
            self.assertIn("Нумерация изменилась", response_text(shifted))
            self.assertIn("11. Товар 12", response_text(shifted))
            self._deliver(shifted, "100")
            chosen = next(action for action in shifted.bound_actions if action.label == "11. Товар 12")
            # Второй чат снова меняет позицию до нажатия старой кнопки.
            self._deliver(self._send(processor, self.guest, "1"), "102")
            after = processor.select_action(event, chosen.token)
            self.assertIn("Нумерация изменилась", response_text(after))
            self._deliver(after, "100")
            self.assertIn("11. Товар 13", response_text(after))
            selected = self._send(processor, self.owner_tg, "/buy 11")
            self._deliver(selected, "100")
            back = next(action for action in selected.bound_actions if action.label == "Назад")
            ordinary = response_text(processor.select_action(event, back.token))
            self.assertIn("Куплено\n1. Товар 13", ordinary)
            self.assertIn("9. Товар 11\n10. Товар 12", ordinary)

    def test_family_is_server_opt_in_and_private_only(self) -> None:
        """Семейный вход недоступен без включения, регистрации и личного чата."""
        with self._runtime() as processor:
            self.assertNotIn("/family", response_text(self._send(processor, self.owner_tg, "/help")))
            self.assertEqual({action.label for action in self._send(processor, self.owner_tg, "/family").bound_actions},
                             {"Настройки", "Помощь"})
        with self._runtime("family") as processor:
            group = IncomingIdentity("telegram", self.owner_tg.external_user_id, "-100101")
            self.assertNotIn("/family", response_text(self._send(processor, group, "/help")))
            self.assertIn("Открой личный чат", response_text(self._send(processor, group, "/family")))
            stranger = IncomingIdentity("telegram", "666", "666")
            response = self._send(processor, stranger, "/family")
            self.assertIn("Создать профиль", {action.label for action in response.bound_actions})
            self.assertIn("/family", response_text(self._send(processor, self.owner_tg, "/help")))
            self.assertIn("Открой раздел", response_text(self._send(processor, self.owner_tg, "/family_create")))

    def test_invitation_joins_distinct_profile_and_membership_follows_linked_profile(self) -> None:
        """Проверяет кнопки и ручные команды на одном хранилище обоих каналов."""
        with self._runtime("family") as processor:
            initial = self._send(processor, self.owner_tg, "/family")
            self.assertIn("Семья", response_text(initial).splitlines())
            self.assertIn("/family_create", response_text(self._send(processor, self.owner_tg, "/help")))
            waiting = self._choose(processor, self.owner_tg, initial, "Создать семью")
            self.assertIn("10 минут", response_text(waiting))
            self.assertIn("Напиши непустое", response_text(self._send(processor, self.owner_tg, " \t ")))
            created = self._send(processor, self.owner_tg, "Дом")
            self.assertIn("Семья «Дом»", response_text(created))

            self.assertIn("Открой раздел", response_text(self._send(processor, self.owner_vk, "/family_invite")))
            self.assertIn("Семья «Дом»", response_text(self._send(processor, self.owner_vk, "/family")))
            invite = self._choose(
                processor, self.owner_tg, self._choose(processor, self.owner_tg, created, "Пригласить"), "Создать код",
            )
            invite_text = response_text(invite)
            self.assertIn("UTC", invite_text)
            code = re.search(r"Код: ([A-Z2-9-]+)", invite_text)
            self.assertIsNotNone(code)

            self._send(processor, self.guest, "/family")
            self._send(processor, self.guest, "/family_join")
            self.assertIn("Код недействителен", response_text(self._send(processor, self.guest, "нет-кода")))
            joined = self._send(processor, self.guest, code[1])
            self.assertIn("Ты вступил в семью.", response_text(joined))
            self.assertIn("Семья «Дом»", response_text(joined))
            guest_invite = self._send(processor, self.guest, "/family_invite create")
            self.assertIn("Код:", response_text(guest_invite))

            self._send(processor, self.other, "/family")
            self._send(processor, self.other, "/family_join")
            self.assertIn("Код уже использован", response_text(self._send(processor, self.other, code[1])))
            self.assertNotIn("Семья «Дом»", response_text(self._send(processor, self.other, "/family")))

    def test_reentering_family_and_cancelling_clears_waiting_input(self) -> None:
        """Отмена и новый вход освобождают чат от прежнего запроса названия."""
        with self._runtime("family") as processor:
            for interrupt in ("/cancel", "/family"):
                with self.subTest(interrupt=interrupt):
                    self._send(processor, self.owner_tg, "/family")
                    waiting = self._send(processor, self.owner_tg, "/family_create")
                    self.assertNotIn("/cancel", response_text(waiting))
                    self.assertEqual([(action.label, action.purpose) for action in waiting.bound_actions],
                                     [("Отмена", ActionPurpose.CANCEL), ("Помощь", ActionPurpose.ACTION)])
                    response = (self._choose(processor, self.owner_tg, waiting, "Отмена") if interrupt == "/cancel"
                                else self._send(processor, self.owner_tg, interrupt))
                    if interrupt == "/cancel":
                        self.assertIn("Ввод отменён", response_text(response))
                        self.assertIn("Вернуться", {action.label for action in response.bound_actions})
                    result = self._send(processor, self.owner_tg, "Лишнее название")
                    self.assertNotIn("Семья «Лишнее название»", response_text(result))
                    self.assertIn("Вступить по коду", {action.label for action in result.bound_actions})

    def test_incorrect_code_does_not_extend_pending_input(self) -> None:
        """После десяти минут код требует заново открыть ожидание."""
        now = datetime(2026, 11, 16, tzinfo=UTC)
        with self._runtime("family") as processor, patch.object(processor._pending_inputs, "_clock", lambda: now):
            self._send(processor, self.guest, "/family")
            self._send(processor, self.guest, "/family_join")
            now += timedelta(minutes=9)
            invalid = self._send(processor, self.guest, "ошибочный код")
            self.assertIn("Код недействителен", response_text(invalid))
            now += timedelta(minutes=1)
            expired = self._send(processor, self.guest, "опоздавший код")
            self.assertIn("Начать заново", {action.label for action in expired.bound_actions})
            self.assertNotIn("Код недействителен", response_text(expired))

    def test_members_actions_use_current_chat_and_names(self) -> None:
        """Участник и владелец видят общий состав, а команда выбора относится к одному чату."""
        with self._runtime("family") as processor:
            self._joined_family(processor)
            home = self._send(processor, self.owner_tg, "/family")
            roster = self._choose(processor, self.owner_tg, home, "Участники")
            text = response_text(roster)
            self.assertIn("Оля (владелец, ты)", text)
            self.assertIn("Илья (участник)", text)
            self.assertNotIn("/family", text)
            manual = self._send(processor, self.owner_tg, "/family_members commands")
            self._deliver(manual, str(self._message_id))
            reference = re.search(r"Илья \(участник\) — (/family_members [\w-]+)", response_text(manual))
            self.assertIsNotNone(reference)
            command = reference[1]

            self._send(processor, self.owner_vk, "/family")
            self.assertIn("Выбор участника устарел", response_text(self._send(processor, self.owner_vk, command)))
            guest_roster = self._send(processor, self.guest, "/family_members")
            self.assertIn("Оля (владелец)", response_text(guest_roster))
            self.assertIn("Илья (участник, ты)", response_text(guest_roster))
            self.assertIn("Илья\nУчастник семьи «Дом»", response_text(self._send(processor, self.owner_tg, command)))

            self._send(processor, self.owner_tg, "/family")
            self.assertIn("Выбор участника устарел", response_text(self._send(processor, self.owner_tg, command)))
            self._send(processor, self.other, "/family")
            other_view = response_text(self._send(processor, self.other, "/family_members"))
            self.assertNotIn("Илья", other_view)

    def test_member_choice_requires_current_message_and_manual_path_survives_without_buttons(self) -> None:
        """Выбор состава действует только после доставки своего сообщения, в том числе при смене страницы."""
        with self._runtime("family") as processor:
            self._joined_family(processor)
            self._send(processor, self.owner_vk, "/family")
            previous = self._send(processor, self.owner_vk, "/family_members")
            choice = next(action for action in previous.bound_actions if action.label == "2. Илья")
            self.assertEqual(choice.purpose, ActionPurpose.SELECTION)
            at_source = replace(self._event(self.owner_vk, "callback"), callback_message_id="40")
            self.assertEqual(processor.select_action(at_source, choice.token).callback_outcome, CallbackOutcome.STALE_MENU)
            self._deliver(previous, "40")
            wrong_message = replace(at_source, callback_message_id="899")
            self.assertIn("больше недоступна", response_text(processor.select_action(wrong_message, choice.token)))
            failed = self._send(processor, self.owner_vk, "/family_members")
            self.assertTrue(failed.view_delivery.start())
            failed.view_delivery.finish(None)
            self.assertIn("Илья\nУчастник семьи", response_text(processor.select_action(at_source, choice.token)))

            previous = self._send(processor, self.owner_vk, "/family_members")
            choice = next(action for action in previous.bound_actions if action.label == "2. Илья")
            self._deliver(previous, "41")
            latest = self._send(processor, self.owner_vk, "/family_members")
            self._deliver(latest, "42")
            stale = processor.select_action(replace(at_source, callback_message_id="41"), choice.token)
            self.assertEqual(stale.callback_outcome, CallbackOutcome.STALE_MENU)
            self.assertEqual(response_text(stale), "")

            no_inline = replace(self._event(self.owner_vk, "/family_members"),
                                action_layout=ActionLayoutLimits())
            fallback = processor(no_inline)
            self.assertNotIn("/family_members", response_text(fallback))
            manual = processor(replace(no_inline, text="/family_members commands"))
            command = re.search(r"Илья \(участник\) — (/family_members [\w-]+)", response_text(manual))
            self.assertIsNotNone(command)
            self._deliver(manual, "42")
            help_text = response_text(processor(replace(no_inline, text="/help")))
            self.assertIn("/family_members 2 — 2. Илья", help_text)
            card = processor(replace(no_inline, text=command[1]))
            self.assertIn("Илья\nУчастник семьи «Дом»", response_text(card))
            self.assertNotIn("/family_remove ", response_text(card))
            self._deliver(card, card.view_delivery.target_message_id or "43")
            help_text = response_text(processor(replace(no_inline, text="/help")))
            self.assertIn("/family_remove 2 — Исключить", help_text)
            self.assertIn("/family_transfer 2 — Передать роль", help_text)

    def test_members_with_equal_names_have_distinct_references(self) -> None:
        """Совпадение имени не подменяет участника в ручной команде."""
        with self._runtime("family") as processor:
            self._joined_family(processor)
            self._send(processor, self.guest, "/settings")
            self._send(processor, self.guest, "/name Оля")
            self._send(processor, self.owner_vk, "/family")
            inline = self._send(processor, self.owner_vk, "/family_members")
            self.assertEqual([action.label for action in inline.bound_actions if action.purpose == ActionPurpose.SELECTION],
                             ["1. Оля", "2. Оля"])
            screen = self._send(processor, self.owner_tg, "/family_members commands")
            self._deliver(screen, str(self._message_id))
            roster = response_text(screen)
            references = re.findall(r"Оля \([^)]+\) — (/family_members [\w-]+)", roster)
            self.assertEqual(len(set(references)), 2)
            self.assertIn("Владелец семьи", response_text(self._send(processor, self.owner_tg, references[0])))
            screen = self._send(processor, self.owner_tg, "/family_members")
            self._deliver(screen, str(self._message_id))
            self.assertIn("Участник семьи", response_text(self._send(processor, self.owner_tg, references[1])))

    def test_invitation_without_inline_keyboard_keeps_exact_manual_paths(self) -> None:
        """Без кнопок в приглашении доступны выдача кода и обе команды возврата."""
        with self._runtime("family") as processor:
            self._joined_family(processor)
            open_invitation = replace(self._event(self.owner_tg, "/family_invite"), action_layout=ActionLayoutLimits())
            invitation = processor(open_invitation)
            self.assertEqual([action.label for action in invitation.bound_actions], ["Создать код", "Назад", "Помощь"])
            self.assertNotIn("/family_invite", response_text(invitation))
            self._deliver(invitation, "42")
            self.assertIn("/family_invite create — Создать код", response_text(processor(replace(open_invitation, text="/help"))))
            issued = processor(replace(open_invitation, text="/family_invite create"))
            self.assertEqual([action.label for action in issued.bound_actions], ["Назад", "Помощь"])
            self.assertIn("Действует до", response_text(issued))
            self.assertNotIn("/family_invite", response_text(issued))

    def test_members_list_paginates_without_losing_text_navigation(self) -> None:
        """Кнопка и ручная команда второй страницы открывают оставшихся участников."""
        with self._runtime("family") as processor:
            self._joined_family(processor)
            with connect_database(self.database_path) as connection:
                profiles = create_user_identity_service(connection)
                owner = profiles.resolve_without_touch(self.owner_tg)
                repository = SQLiteFamilyRepository(connection)
                family = repository.find_for_member(owner.id)
                invitations = ManageInvitations(repository)
                for number in range(301, 310):
                    identity = IncomingIdentity("vk", str(number), str(number))
                    member = profiles.register_with_name(identity, display_name=f"Участник {number}")
                    invitations.join(member.id, invitations.issue(owner.id, family.id).code)
            first = self._send(processor, self.owner_tg, "/family_members")
            self.assertIn("1/2", response_text(first))
            self.assertNotIn("/family_members", response_text(first))
            self.assertNotIn("Участник 309", response_text(first))
            second = self._choose(processor, self.owner_tg, first, "Следующая")
            self.assertIsNotNone(second.view_delivery.target_message_id)
            self.assertIn("Участник 309", response_text(second))
            self.assertNotIn("/family_members", response_text(second))
            manual = self._send(processor, self.owner_tg, "/family_members page 2")
            self.assertEqual(response_text(manual), response_text(second))
            first_commands = self._send(processor, self.owner_tg, "/family_members commands")
            self.assertIn("/family_members commands 2", response_text(first_commands))
            second_commands = self._send(processor, self.owner_tg, "/family_members commands 2")
            self.assertIn("Участник 309", response_text(second_commands))
            self.assertIn("/family_members commands 1", response_text(second_commands))

            self._send(processor, self.owner_vk, "/family")
            first_vk = self._send(processor, self.owner_vk, "/family_members")
            self.assertIn("1/3", response_text(first_vk))
            second_vk = self._choose(processor, self.owner_vk, first_vk, "Следующая")
            self.assertIn("2/3", response_text(second_vk))
            self.assertEqual(
                [(action.label, action.row, action.destination.page) for action in second_vk.bound_actions
                 if action.purpose == ActionPurpose.NAVIGATION],
                [("Предыдущая", 4, 1), ("Следующая", 4, 3), ("Назад", 5, None)],
            )
            self.assertEqual(sum(action.purpose == ActionPurpose.SELECTION for action in second_vk.bound_actions), 4)
            source = second_vk.view_delivery.target_message_id
            self._deliver(second_vk, source)
            first_choice = next(a for a in first_vk.bound_actions if a.command == "/family_members 2")
            stale = processor.select_action(replace(self._event(self.owner_vk, "callback"), callback_message_id=source),
                                            first_choice.token)
            self.assertIn(stale.callback_outcome, (CallbackOutcome.STALE_MENU, CallbackOutcome.ALREADY_SELECTED))
            second_choice = next(a for a in second_vk.bound_actions if a.command == "/family_members 5")
            name = second_choice.label.split(". ", 1)[1]
            card = self._send(processor, self.owner_vk, "/family_members 5")
            self.assertIn(name + "\nУчастник семьи", response_text(card))
            vk_manual = self._send(processor, self.owner_vk, "/family_members commands 2")
            for line in response_text(second_vk).splitlines()[1:]:
                self.assertIn(line, response_text(vk_manual))

    def test_member_confirmation_is_addressed_and_one_use(self) -> None:
        """Решение привязано к профилю, чату, операции, версии и текущему запросу."""
        with self._runtime("family") as processor:
            self._joined_family(processor)
            self._send(processor, self.owner_vk, "/family")
            command = self._member_command(processor, self.owner_tg, "Илья", "remove")
            pending = self._send(processor, self.owner_tg, command)
            self.assertIn("Исключить участника «Илья»", response_text(pending))
            self.assertNotIn("/confirm", response_text(pending))
            approve = self._decision(pending)
            for identity in (self.guest, self.owner_vk):
                with self.subTest(identity=identity):
                    self.assertNotIn(approve, response_text(self._send(processor, identity, "/confirm")))
                    self.assertIn("Подтверждение недоступно", response_text(self._send(processor, identity, approve)))
                    self.assertIn("кнопка больше недоступна", response_text(self._choose(
                        processor, identity, pending, "Исключить",
                    )))
            for invalid in ("/confirm maybe", "/confirm yes 13"):
                self.assertIn("Подтверждение недоступно", response_text(self._send(processor, self.owner_tg, invalid)))

            listed = self._send(processor, self.owner_tg, "/confirm")
            self.assertNotIn(approve, response_text(listed))
            self.assertIn(approve, [action.command for action in listed.actions])
            listed.after_delivery(True)
            help_text = response_text(self._send(processor, self.owner_tg, "/help"))
            self.assertIn("/confirm yes — Исключить", help_text)
            self.assertIn("Илья", response_text(self._send(processor, self.owner_tg, "/family_members")))
            self.assertIn("Действие отменено", response_text(self._send(
                processor, self.owner_tg, self._decision(pending, "no"),
            )))
            self.assertIn("Подтверждение недоступно", response_text(self._send(processor, self.owner_tg, approve)))
            self.assertIn("Илья", response_text(self._send(processor, self.owner_tg, "/family_members")))

            replaced = self._send(processor, self.owner_tg, self._member_command(
                processor, self.owner_tg, "Илья", "remove",
            ))
            pending = self._send(processor, self.owner_tg, self._member_command(
                processor, self.owner_tg, "Илья", "remove",
            ))
            stale = processor.select_action(self._event(self.owner_tg, "callback"), replaced.bound_actions[0].token)
            self.assertNotIn("Участник исключён", response_text(stale))
            member_roster = self._send(processor, self.guest, "/family_members")
            self.assertIn("Участник исключён", response_text(self._choose(
                processor, self.owner_tg, pending, "Исключить",
            )))
            self.assertIn("Подтверждение недоступно", response_text(self._send(
                processor, self.owner_tg, self._decision(pending),
            )))
            stale_selection = self._choose(processor, self.guest, member_roster, "1. Оля")
            self.assertIn("Доступ к семье завершён", response_text(stale_selection))
            self.assertNotIn("Дом", response_text(stale_selection))

    def test_transfer_and_leave_update_both_linked_channels(self) -> None:
        """Прежний владелец выходит после передачи роли, а оба канала видят результат."""
        with self._runtime("family") as processor:
            self._joined_family(processor)
            self._send(processor, self.owner_vk, "/family")
            self.assertIn("Перед выходом передай", response_text(self._send(processor, self.owner_tg, "/family_leave")))
            self.assertIn("только владельцу", response_text(self._send(processor, self.guest, "/family_remove")))

            stale_remove = self._send(processor, self.owner_tg, self._member_command(
                processor, self.owner_tg, "Илья", "remove",
            ))
            transfer = self._send(processor, self.owner_vk, self._member_command(
                processor, self.owner_vk, "Илья", "transfer",
            ))
            self.assertIn("Роль владельца передана", response_text(self._send(
                processor, self.owner_vk, self._decision(transfer),
            )))
            self.assertNotIn(self._decision(stale_remove), response_text(self._send(processor, self.owner_tg, "/confirm")))
            self.assertNotIn("Участник исключён", response_text(self._send(
                processor, self.owner_tg, self._decision(stale_remove),
            )))
            self.assertIn("Илья (владелец", response_text(self._send(processor, self.owner_vk, "/family_members")))

            roster = self._send(processor, self.owner_tg, "/family_members")
            leave = self._choose(processor, self.owner_tg, roster, "Выйти из семьи")
            result = self._choose(processor, self.owner_tg, leave, "Выйти из семьи")
            self.assertIn("Ты вышел из семьи", response_text(result))
            self.assertEqual([action.label for action in result.bound_actions], ["Создать семью", "Вступить по коду", "Выйти из режима", "Помощь"])
            self.assertNotIn("Семья «Дом»", response_text(self._send(processor, self.owner_vk, "/family")))
            self.assertIn("Илья (владелец, ты)", response_text(self._send(processor, self.guest, "/family_members")))

    def test_confirmation_expires_after_ttl_and_mode_change(self) -> None:
        """Команда из прошлой ревизии или истёкшего ожидания ничего не меняет."""
        now = 500.0
        with self._runtime("family") as processor, patch(
            "compadre_assistant.capabilities.family.presentation.confirmations.monotonic", lambda: now,
        ):
            self._joined_family(processor)
            pending = self._send(processor, self.guest, "/family_leave")
            now += 599
            listed = self._send(processor, self.guest, "/confirm")
            self.assertIn(self._decision(pending), [action.command for action in listed.actions])
            help_text = response_text(self._send(processor, self.guest, "/help"))
            self.assertIn("Выйти из семьи", help_text)
            self.assertIn(self._decision(pending), help_text)
            now += 1
            self.assertNotIn(self._decision(pending), response_text(self._send(processor, self.guest, "/help")))
            self.assertNotIn(self._decision(pending), response_text(self._send(processor, self.guest, "/confirm")))
            self.assertIn("Подтверждение недоступно", response_text(self._send(
                processor, self.guest, self._decision(pending),
            )))

            pending = self._send(processor, self.guest, "/family_leave")
            self._send(processor, self.guest, "/exit")
            self._send(processor, self.guest, "/family")
            self.assertNotIn(self._decision(pending), response_text(self._send(processor, self.guest, "/help")))
            self.assertIn("Подтверждение недоступно", response_text(self._send(
                processor, self.guest, self._decision(pending),
            )))
            self.assertIn("Илья", response_text(self._send(processor, self.owner_tg, "/family_members")))

    def test_rejoining_family_invalidates_the_previous_target(self) -> None:
        """Запрос исключения не применяется к новому членству того же профиля."""
        with self._runtime("family") as processor:
            self._joined_family(processor)
            remove = self._send(processor, self.owner_tg, self._member_command(
                processor, self.owner_tg, "Илья", "remove",
            ))
            leave = self._send(processor, self.guest, "/family_leave")
            self._send(processor, self.guest, self._decision(leave))
            issued = self._send(processor, self.owner_tg, "/family_invite create")
            code = re.search(r"Код: ([A-Z2-9-]+)", response_text(issued))
            self.assertIsNotNone(code)
            self._send(processor, self.guest, "/family_join")
            self.assertIn("Ты вступил в семью", response_text(self._send(processor, self.guest, code[1])))
            self.assertNotIn(self._decision(remove), response_text(self._send(processor, self.owner_tg, "/confirm")))
            self.assertIn("недоступн", response_text(self._send(
                processor, self.owner_tg, self._decision(remove),
            )))
            self.assertIn("Илья", response_text(self._send(processor, self.owner_tg, "/family_members")))

    def test_close_rechecks_membership_and_revokes_invitations(self) -> None:
        """Подтверждение закрытия защищает нового участника и затем погашает код."""
        with self._runtime("family") as processor:
            self._send(processor, self.owner_tg, "/family")
            self._send(processor, self.owner_tg, "/family_create")
            self._send(processor, self.owner_tg, "Дом")
            close = self._send(processor, self.owner_tg, "/family_close")
            for guest in (self.guest, self.other):
                issued = self._send(processor, self.owner_tg, "/family_invite create")
                code = re.search(r"Код: ([A-Z2-9-]+)", response_text(issued))
                self.assertIsNotNone(code)
                self._send(processor, guest, "/family")
                self._send(processor, guest, "/family_join")
                if guest == self.guest:
                    self._send(processor, guest, code[1])

            self.assertIn("недоступн", response_text(self._send(
                processor, self.owner_tg, self._decision(close),
            )))
            leave = self._send(processor, self.guest, "/family_leave")
            self._send(processor, self.guest, self._decision(leave))
            roster = self._send(processor, self.owner_tg, "/family_members")
            close = self._choose(processor, self.owner_tg, roster, "Закрыть семью")
            result = self._choose(processor, self.owner_tg, close, "Закрыть семью")
            self.assertIn("Семья закрыта", response_text(result))
            self.assertIn("Создать семью", {action.label for action in result.bound_actions})
            self.assertIn("Код недействителен", response_text(self._send(processor, self.other, code[1])))

    def test_server_disabling_preserves_family_and_invalidates_old_confirmation(self) -> None:
        """Серверное отключение сохраняет данные и старый запрос не переживает сборку."""
        with self._runtime("family") as processor:
            self._joined_family(processor)
            leave = self._send(processor, self.guest, "/family_leave")
        with self._runtime() as processor:
            self.assertEqual({action.label for action in self._send(processor, self.guest, "/family").bound_actions},
                             {"Настройки", "Помощь"})
        with self._runtime("family") as processor:
            self.assertIn("Илья", response_text(self._send(processor, self.owner_tg, "/family_members")))
            self.assertIn("Подтверждение недоступно", response_text(self._send(
                processor, self.guest, self._decision(leave),
            )))
            self.assertIn("Семья «Дом»", response_text(self._send(processor, self.guest, "/family")))
