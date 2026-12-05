"""Проверяет общий список через обработчики Telegram и VK с локальными fake API."""

import asyncio
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from functools import partial
from html import unescape
from io import BytesIO
from itertools import count
import json
import logging
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch
from urllib.parse import parse_qs
from zoneinfo import ZoneInfo

import httpx

from compadre_assistant.bootstrap import (
    ChannelMessageProcessor, create_channel_message_processor, create_user_identity_service,
)
from compadre_assistant.capabilities.family.data.sqlite_expenses import SQLiteExpenseRepository
from compadre_assistant.capabilities.family.data.sqlite_family_repository import SQLiteFamilyRepository
from compadre_assistant.capabilities.family.domain.expenses import ExpenseAccess, ExpenseItem, ExpensePurchase, ExpenseSource
from compadre_assistant.capabilities.family.domain.invitations import ManageInvitations
from compadre_assistant.capabilities.family.domain.recognition import ExpenseRecognitionError
from compadre_assistant.capabilities.family.domain.shopping import ManageShopping, ShoppingItem, ShoppingItemStatus
from compadre_assistant.capabilities.family.presentation.handler import FamilyCapability
from compadre_assistant.capabilities.family.presentation.shopping import (
    ShoppingSection, choice_page_for_list, selection_page_size, shopping_list, shopping_page, shopping_section_actions,
)
from compadre_assistant.core.data.sqlite.connection import connect_database
from compadre_assistant.core.data.sqlite.migration_runner import apply_migrations
from compadre_assistant.core.domain.users.entities import IncomingIdentity
from compadre_assistant.core.presentation.incoming.action_contracts import (
    ActionLayoutLimits, ActionPurpose, ActionScope, ScreenDestination,
)
from compadre_assistant.core.presentation.incoming.action_selection import ResponseActionStore
from compadre_assistant.core.presentation.incoming.events import IncomingEvent, ReplyAddress
from compadre_assistant.presentation.telegram.bot import (
    _create_telegram_menu_update_handler, _register_handlers, safe_send_telegram_reply,
)
from compadre_assistant.presentation.vk.bot import (
    VkApiClient, VkTransientError, _create_vk_menu_update_handler, _handle_update, _safe_send_vk_message,
)
from tests.response_assertions import response_text
from tests.test_telegram_bot import FakeAiogram


_EXPENSE_HOME_COMMANDS = {
    "Добавить расход": "/family_expenses add",
    "История": "/family_expenses history menu",
    "Категории": "/family_expenses categories",
    "Назад": "/family_expenses family",
    "Помощь": "/help",
}
_EXPENSE_HISTORY_COMMANDS = {
    "Список": "/family_expenses history",
    "Диаграмма": "/family_expenses chart",
    "Сменить месяц": "/family_expenses period",
    "Найти товар": "/family_expenses search",
    "Часовой пояс семьи": "/family_expenses timezone",
    "Назад": "/family_expenses back",
    "Помощь": "/help",
}
_SHOPPING_TEXT_DUPLICATES = (
    "/add", "/buy", "/delete", "/family_clear_bought", "/family_shopping page", "/family_shopping home",
    "/family_shopping item",
)
_SELECTION_TEXT_DUPLICATES = (
    "Например", "/cancel", "/family_shopping buy", "/family_shopping delete", "/family_shopping back",
    "/family_shopping item",
)
_TITLE_AT_PREVIEW_LIMIT = "А" * 90
_TITLE_OVER_PREVIEW_LIMIT = "Б" * 90 + "Я"
_PREVIEW_LINES = [f"1. {_TITLE_AT_PREVIEW_LIMIT}", f"2. {_TITLE_OVER_PREVIEW_LIMIT}"]


def _runtime(test: unittest.TestCase, channel: str, user_id: int) -> tuple[ChannelMessageProcessor, Path]:
    database = Path(test.enterContext(TemporaryDirectory(prefix="family-shopping-channel-"))) / "app.db"
    with connect_database(database) as connection:
        apply_migrations(connection)
        create_user_identity_service(connection).register_with_name(
            IncomingIdentity(channel, str(user_id), str(user_id)), display_name="Лена",
        )
    processor = test.enterContext(create_channel_message_processor(database_path=database, enabled_capabilities=("family",)))
    return processor, database


def _seed_long_bought(database: Path, channel: str, user_id: str) -> tuple[str, ...]:
    """Добавляет покупки на две страницы и длинный купленный блок."""
    names = tuple(f"Купленный товар {index:02d} " + "Ж<&" * 22 for index in range(1, 45))
    pending = tuple(f"Нужный товар {index:02d}" for index in range(1, 12))
    with connect_database(database) as connection:
        user = create_user_identity_service(connection).resolve_without_touch(IncomingIdentity(channel, user_id, user_id))
        repository = SQLiteFamilyRepository(connection)
        family = repository.find_for_member(user.id)
        actor = next(member for member in repository.list_members(user.id, family.id) if member.app_user_id == user.id)
        shopping = ManageShopping(repository)
        shopping.add(user.id, family.id, "\n".join((*pending, *names)), actor_joined_at=actor.joined_at)
        shopping.buy(user.id, family.id, tuple(range(12, 12 + len(names))), actor_joined_at=actor.joined_at)
    return names


def _seed_receipt_pages(database: Path) -> None:
    """Готовит три страницы чеков одной семьи с одинаковыми магазинами и итогом."""
    with connect_database(database) as db:
        member = db.execute("SELECT * FROM family_members").fetchone()
        access = ExpenseAccess(member["family_id"], member["app_user_id"], datetime.fromisoformat(member["joined_at"]))
        repo = SQLiteExpenseRepository(db)
        month = datetime.now(ZoneInfo(repo.timezone(access))).date()
        for day in range(1, 13):
            repo.save(access, f"receipt-{day}", 1, ExpensePurchase(
                month.replace(day=day), ExpenseSource.MANUAL,
                (ExpenseItem("Продукты", f"Товар дня {day}", 10000),), "Магнит",
            ))


def _help_command(text: str, label: str) -> str:
    """Читает команду по подписи действия в доставленном тексте помощи."""
    lines = unescape(text.replace("<code>", "").replace("</code>", "")).splitlines()
    return next(line.split(" — ")[0] for line in lines if line.endswith(" — " + label))


class ShoppingPageTest(unittest.TestCase):
    """Проверяет логические страницы, общие для Telegram и VK."""

    def test_item_counts_and_groups_on_each_page(self) -> None:
        """Только «Нужно купить» задаёт размер и число страниц."""
        variants = ((5, 8, (5,)), (10, 3, (10,)), (13, 8, (10, 3)), (20, 4, (10, 10)),
                    (23, 0, (10, 10, 3)), (0, 6, (0,)), (0, 0, (0,)))
        now = datetime.now(UTC)
        section = ShoppingSection(1, 1, now)
        for needed, bought, counts in variants:
            with self.subTest(needed=needed, bought=bought):
                items = tuple(
                    ShoppingItem(number, f"{prefix}{number:02d}", status, 1, now, None, None)
                    for first, end, prefix, status in (
                        (1, needed + 1, "Нужный-", ShoppingItemStatus.NEEDED),
                        (needed + 1, needed + bought + 1, "Купленный-", ShoppingItemStatus.BOUGHT),
                    )
                    for number in range(first, end)
                )
                for page, count_items in enumerate(counts, 1):
                    content = response_text(shopping_list(items, section.ordinary_view(items, page)))
                    self.assertEqual(content.count(". Нужный-"), count_items)
                    if count_items:
                        first = (page - 1) * 10 + 1
                        self.assertIn(f"{first}. Нужный-{first:02d}", content)
                    if len(counts) == 1:
                        self.assertNotIn(" · 1/", content)
                    else:
                        self.assertIn(f" · {page}/{len(counts)}", content)
                    if bought and page == len(counts):
                        self.assertIn(f"Куплено\n1. Купленный-{needed + 1:02d}", content)
                        self.assertEqual(content.count(". Купленный-"), bought)
                    else:
                        self.assertNotIn("Куплено", content)
                    self.assertNotIn("Смотри другие страницы", content)
                    if not needed:
                        self.assertIn("Нужно купить\nСписок пуст." if bought else "Список покупок пуст.", content)

    def test_unknown_items_keep_separate_numbering_on_last_page(self) -> None:
        """Неизвестный статус сохраняет собственную группу и не занимает место покупок."""
        now = datetime.now(UTC)
        section = ShoppingSection(1, 1, now)
        items = tuple(
            ShoppingItem(number, f"Товар {number}", ShoppingItemStatus.NEEDED, 1, now, None, None)
            for number in range(1, 12)
        ) + (ShoppingItem(12, "Другой товар", ShoppingItemStatus.UNKNOWN, 1, now, None, None),)
        self.assertNotIn("с неизвестным состоянием", response_text(shopping_list(items, section.ordinary_view(items, 1))))
        final = response_text(shopping_list(items, section.ordinary_view(items, 2)))
        self.assertIn("11. Товар 11\n\nПокупки с неизвестным состоянием\n1. Другой товар", final)
        self.assertNotIn("Куплено", final)

    def test_section_actions_describe_availability_and_navigation(self) -> None:
        """Обычный список описывает доступные действия по статусам и фактической странице."""
        now = datetime.now(UTC)
        section = ShoppingSection(1, 1, now)
        empty = shopping_section_actions(section.ordinary_view((), 1))
        self.assertEqual([action.label for action in empty], ["Добавить", "Назад"])
        self.assertEqual(empty[-1].destination, ScreenDestination("family-home"))
        bought = ShoppingItem(22, "Куплено", ShoppingItemStatus.BOUGHT, 1, now, None, None)
        bought_only = shopping_section_actions(section.ordinary_view((bought,), 1))
        self.assertEqual([action.label for action in bought_only], ["Добавить", "Очистить купленное", "Назад"])
        needed = tuple(
            ShoppingItem(number, f"Товар {number}", ShoppingItemStatus.NEEDED, 1, now, None, None)
            for number in range(1, 22)
        )
        actions = shopping_section_actions(section.ordinary_view(needed + (bought,), 2))
        self.assertTrue(all(action.scope is ActionScope.SECTION for action in actions))
        self.assertEqual([action.label for action in actions], [
            "Добавить", "Купить", "Удалить", "Очистить купленное", "Предыдущая страница", "Следующая страница", "Назад",
        ])
        self.assertEqual(actions[1].command, "/buy")
        self.assertIs(actions[1].purpose, ActionPurpose.NAVIGATION)
        self.assertEqual(actions[4].destination, ScreenDestination("shopping-list", 1))
        self.assertEqual(actions[5].destination, ScreenDestination("shopping-list", 3))

    def test_selection_capacity_preserves_positions_and_text_fallback(self) -> None:
        """Размер зависит от обоих ограничений, а отсутствие кнопок допускает ручной номер."""
        now = datetime.now(UTC)
        items = tuple(
            ShoppingItem(2 * number, f"Товар {number}", ShoppingItemStatus.NEEDED, 1, now, None, None)
            for number in range(1, 14)
        )
        variants = (
            (ActionLayoutLimits(100, 100, 8, 64), 5, 3, (11, 12, 13)),
            (ActionLayoutLimits(30, 6, 5, 40), 4, 3, (9, 10, 11, 12)),
            (ActionLayoutLimits(6, 6, 5, 40), 3, 4, (10, 11, 12)),
            (ActionLayoutLimits(), 5, 3, (11, 12, 13)),
        )
        for layout, expected_size, expected_page, numbers in variants:
            with self.subTest(layout=layout):
                size = selection_page_size(layout)
                self.assertEqual(size, expected_size)
                page = shopping_page(items, choice_page_for_list(2, size), selection_size=size)
                self.assertEqual(page.number, expected_page)
                self.assertEqual(tuple((position, item.number) for position, item in page.visible),
                                 tuple((number, 2 * number) for number in numbers))


class TelegramFamilyShoppingTest(unittest.IsolatedAsyncioTestCase):
    """Проверяет выбор из последнего списка через Telegram Bot API."""

    async def asyncSetUp(self) -> None:
        """Подключает настоящие обработчики к fake Bot API."""
        self.processor, self.database = _runtime(self, "telegram", 101)
        self.chat = SimpleNamespace(id=101)
        self.author = SimpleNamespace(id=101)
        self.updates = count(200)
        self.messages = count(100)
        self.last_sent = 0
        self.bot = SimpleNamespace(
            send_message=AsyncMock(side_effect=self._send_message),
            edit_message_text=AsyncMock(side_effect=lambda **kwargs: SimpleNamespace(message_id=kwargs["message_id"])),
            edit_message_reply_markup=AsyncMock(),
            set_my_commands=AsyncMock(),
        )
        self.logger = logging.getLogger("test.family.telegram")
        aiogram = FakeAiogram()
        publish_menu = _create_telegram_menu_update_handler(
            self.bot, loop=asyncio.get_running_loop(), aiogram=__import__("aiogram"), logger=self.logger,
        )
        _register_handlers(
            aiogram.dispatcher, aiogram, incoming_message_processor=self.processor,
            logger=self.logger, menu_update_handler=publish_menu,
        )
        self.router = aiogram.dispatcher.included_router

    def _menu(self) -> set[str]:
        published = self.bot.set_my_commands.await_args.kwargs
        self.assertEqual(published["scope"].chat_id, self.chat.id)
        return {f"/{item.command}" for item in published["commands"]}

    def _send_message(self, **_) -> SimpleNamespace:
        self.last_sent = next(self.messages)
        return SimpleNamespace(message_id=self.last_sent)

    async def _send(self, text: str) -> None:
        async def answer(value, **kwargs):
            return await self.bot.send_message(chat_id=self.chat.id, text=value, **kwargs)

        await self.router.handler(SimpleNamespace(
            chat=self.chat, message_id=next(self.updates), from_user=self.author,
            text=text, bot=self.bot, answer=answer,
        ))

    async def _press(self, token: str, message_id: int, *, notice: str | None = None) -> None:
        callback = SimpleNamespace(
            id=str(next(self.updates)), from_user=self.author, bot=self.bot, data=token,
            message=SimpleNamespace(chat=self.chat, message_id=message_id), answer=AsyncMock(),
        )
        await self.router.callback_handler(callback)
        callback.answer.assert_awaited_once_with(**({"text": notice} if notice else {}))

    @staticmethod
    def _actions(api_call) -> dict[str, str]:
        keyboard = api_call.kwargs["reply_markup"].inline_keyboard
        return {button.text: button.callback_data for row in keyboard for button in row}

    async def _open(self) -> None:
        await self._send("/family")
        await self._send("/family_create")
        await self._send("Дом")
        self.assertFalse({"/add", "/buy", "/delete"} & self._menu())
        await self._send("/family_shopping")
        self.assertEqual(self._menu(), {"/help"})

    async def test_receipt_history_by_text_and_button(self) -> None:
        """В Telegram даты и номера из сообщения однозначно открывают одинаковые чеки."""
        await self._open()
        await self._send("/family_expenses")
        for screen, call, next_label in (
            (_EXPENSE_HOME_COMMANDS, self.bot.send_message, "История"),
            (_EXPENSE_HISTORY_COMMANDS, self.bot.edit_message_text, "Список"),
        ):
            self.assertEqual(list(self._actions(call.await_args)), list(screen))
            await self._send("/help")
            help_text = self.bot.send_message.await_args.kwargs["text"]
            self.assertEqual({label: _help_command(help_text, label) for label in screen}, screen)
            await self._send(_help_command(help_text, next_label))
        self.assertIn("За этот месяц покупок нет.", self.bot.edit_message_text.await_args.kwargs["text"])
        _seed_receipt_pages(self.database)
        await self._send("/family_expenses")
        card_id = self.last_sent
        await self._send("/help")
        await self._send(_help_command(self.bot.send_message.await_args.kwargs["text"], "История"))
        await self._send("/help")
        await self._send(_help_command(self.bot.send_message.await_args.kwargs["text"], "Список"))
        for page, number in enumerate((1, 6, 11), 1):
            displayed = self.bot.edit_message_text.await_args
            text = displayed.kwargs["text"]
            day = 13 - number
            self.assertIn("Семья «Дом»", text)
            self.assertIn("Всего 1200 ₽", text)
            for visible in range(number, min(number + 5, 13)):
                row = next(line for line in text.splitlines() if line.startswith(f"{visible}. {13 - visible} "))
                self.assertIn("Магнит — 100 ₽", row)
            self.assertIn(f"Страница {page} из 3", text)
            await self._send("/help")
            help_text = self.bot.send_message.await_args.kwargs["text"]
            self.assertIn(f"/family_expenses receipt {number}</code>", help_text)
            self.assertEqual("Далее →" in help_text, page < 3)
            await self._send(f"/family_expenses receipt {number}")
            receipt = self.bot.edit_message_text.await_args
            self.assertIn(f"Товар дня {day} — 100 ₽", receipt.kwargs["text"])
            await self._send("/help")
            await self._send(_help_command(self.bot.send_message.await_args.kwargs["text"], "Назад"))
            restored = self.bot.edit_message_text.await_args
            self.assertEqual(restored.kwargs["text"], text)
            option = next(token for label, token in self._actions(restored).items() if label.startswith(f"{number}. "))
            await self._press(option, card_id)
            self.assertEqual(self.bot.edit_message_text.await_args.kwargs["text"], receipt.kwargs["text"])
            await self._press(self._actions(self.bot.edit_message_text.await_args)["Назад"], card_id)
            self.assertEqual(self.bot.edit_message_text.await_args.kwargs["text"], text)
            if page < 3:
                await self._send("/help")
                await self._send(_help_command(self.bot.send_message.await_args.kwargs["text"], "Далее →"))

    async def test_expense_cancel_returns_to_the_original_review_page(self) -> None:
        """Возвращает из отменённого поля к редактированию чека и прежней странице."""
        receipt = ExpensePurchase(date(2026, 11, 24), ExpenseSource.TEXT, tuple(
            ExpenseItem("Продукты", f"Товар {number}", 10000) for number in range(1, 9)
        ))
        self.enterContext(patch("compadre_assistant.bootstrap.ReceiptRecognizer.recognize", return_value=receipt))
        ready = asyncio.Event()

        def send_message(**kwargs):
            message = self._send_message(**kwargs)
            if "Страница 1 из 2" in kwargs["text"]:
                ready.set()
            return message

        self.bot.send_message.side_effect = send_message
        await self._send("/family")
        await self._send("/family_create")
        await self._send("Дом")
        await self._send("/family_expenses")
        await self._press(self._actions(self.bot.send_message.await_args)["Добавить расход"], self.last_sent)
        await self._send("Чек из восьми позиций")
        await asyncio.wait_for(ready.wait(), timeout=5)
        review_id = self.last_sent
        await self._press(self._actions(self.bot.send_message.await_args)["Далее →"], review_id)
        page = self.bot.edit_message_text.await_args
        self.assertIn("Страница 2 из 2", page.kwargs["text"])
        await self._press(self._actions(page)["Исправить"], review_id)
        edit = self.bot.edit_message_text.await_args
        await self._press(self._actions(edit)["Дата"], review_id)
        await self._press(self._actions(self.bot.send_message.await_args)["Отмена"], self.last_sent)
        notice = self.bot.send_message.await_args
        self.assertIn("Ввод отменён", notice.kwargs["text"])
        await self._press(self._actions(notice)["Вернуться"], self.last_sent)
        returned = self.bot.send_message.await_args
        self.assertEqual(returned.kwargs["text"], edit.kwargs["text"])
        await self._press(self._actions(returned)["Назад"], self.last_sent)
        self.assertEqual(self.bot.edit_message_text.await_args.kwargs["text"], page.kwargs["text"])

    async def test_menu_help_without_text_duplicates_preserves_pending_add(self) -> None:
        """Telegram публикует /help, а вызов справки сохраняет ожидание ввода."""
        await self._open()
        title = "длинное название " * 6
        await self._send("/add " + "\n".join([title, *(f"Товар {index}" for index in range(2, 12))]))
        ordinary = self.bot.send_message.await_args
        ordinary_id = self.last_sent
        for duplicate in _SHOPPING_TEXT_DUPLICATES:
            self.assertNotIn(duplicate, ordinary.kwargs["text"])
        controls = self._actions(ordinary)
        self.assertEqual(list(controls), ["Добавить", "Купить", "Удалить", "Следующая страница", "Назад", "Помощь"])

        await self._press(controls["Купить"], ordinary_id)
        selection = self.bot.edit_message_text.await_args
        self.assertIn("пришли номер товара", selection.kwargs["text"])
        for duplicate in _SELECTION_TEXT_DUPLICATES:
            self.assertNotIn(duplicate, selection.kwargs["text"])
        self.assertIn("Следующая страница", self._actions(selection))
        await self._press(self._actions(selection)["Назад"], ordinary_id)
        controls = self._actions(self.bot.edit_message_text.await_args)

        await self._send("/help")
        help_text = unescape(self.bot.send_message.await_args.kwargs["text"])
        for label in controls:
            self.assertIn(" — " + label, help_text)
        await self._press(controls["Добавить"], ordinary_id)
        self.assertEqual(self._menu(), {"/help"})
        await self._send("/help")
        self.assertIn("Ожидается", self.bot.send_message.await_args.kwargs["text"])
        self.assertEqual(self._menu(), {"/help"})
        await self._send("Морковь")
        self.assertIn("/help", self._menu())
        await self._send("/family_shopping page 2")
        self.assertIn("12. Морковь", self.bot.edit_message_text.await_args.kwargs["text"])

    async def test_long_titles_in_list_and_selection(self) -> None:
        """Telegram показывает полное название в тексте и сохраняет выбор товара кнопкой."""
        await self._open()
        await self._send(f"/add {_TITLE_AT_PREVIEW_LIMIT}\n{_TITLE_OVER_PREVIEW_LIMIT}")
        ordinary = self.bot.send_message.await_args
        active_list = self.last_sent
        self.assertEqual(ordinary.kwargs["text"].splitlines()[3:], _PREVIEW_LINES)
        actions = self._actions(ordinary)
        self.assertEqual(list(actions), ["Добавить", "Купить", "Удалить", "Назад", "Помощь"])

        await self._press(actions["Купить"], active_list)
        choice = self.bot.edit_message_text.await_args
        self.assertEqual(choice.kwargs["text"].splitlines()[3:5], _PREVIEW_LINES)
        buy = self._actions(choice)
        first, second, back, cancel, help_label = buy
        self.assertEqual(back, "Назад")
        self.assertTrue(first.startswith("1. "))
        self.assertTrue(second.startswith("2. "))
        await self._press(buy[second], active_list)
        await self._press(self._actions(self.bot.edit_message_text.await_args)["Назад"], active_list)

        ordinary = self.bot.edit_message_text.await_args
        self.assertIn(f"Куплено\n1. {_TITLE_OVER_PREVIEW_LIMIT}", ordinary.kwargs["text"])
        await self._press(self._actions(ordinary)["Удалить"], active_list)
        delete = self._actions(self.bot.edit_message_text.await_args)
        await self._press(delete[first], active_list)
        await self._press(self._actions(self.bot.edit_message_text.await_args)["Назад"], active_list)
        self.assertNotIn(_TITLE_AT_PREVIEW_LIMIT, self.bot.edit_message_text.await_args.kwargs["text"])

    async def test_inline_shopping_commands_reflect_items_and_cancel_add(self) -> None:
        """Покупки доступны кнопками, а отмена пошагового ввода сохраняет список."""
        await self._open()
        empty_list = self.last_sent
        empty_controls = self._actions(self.bot.send_message.await_args)
        self.assertEqual(list(empty_controls), ["Добавить", "Назад", "Помощь"])
        await self._press(empty_controls["Добавить"], empty_list)
        self.assertIn("На ввод 10 минут", self.bot.send_message.await_args.kwargs["text"])
        self.assertNotIn("/cancel", self.bot.send_message.await_args.kwargs["text"])
        prompt_controls = self._actions(self.bot.send_message.await_args)
        await self._press(prompt_controls["Отмена"], self.last_sent)
        self.assertIn("Ввод отменён", self.bot.send_message.await_args.kwargs["text"])

        await self._send("/add Хлеб")
        active_list = self.last_sent
        controls = self._actions(self.bot.send_message.await_args)
        self.assertEqual(list(controls), ["Добавить", "Купить", "Удалить", "Назад", "Помощь"])
        await self._press(controls["Удалить"], active_list)
        delete_pick = self.bot.edit_message_text.await_args
        self.assertEqual(delete_pick.kwargs["message_id"], active_list)
        self.assertIn("Выбери, что удалить", delete_pick.kwargs["text"])
        await self._press(self._actions(delete_pick)["Назад"], active_list)
        await self._press(self._actions(self.bot.edit_message_text.await_args)["Купить"], active_list)
        buy_pick = self.bot.edit_message_text.await_args
        self.assertEqual(buy_pick.kwargs["message_id"], active_list)
        await self._press(self._actions(buy_pick)["1. Хлеб"], active_list)
        await self._press(self._actions(self.bot.edit_message_text.await_args)["Назад"], active_list)
        self.assertEqual(list(self._actions(self.bot.edit_message_text.await_args)),
                         ["Добавить", "Очистить купленное", "Назад", "Помощь"])

    async def test_choice_back_delete_and_clear_edit_the_newest_list(self) -> None:
        """Покупка и удаление, возврат и очистка меняют текст и кнопки одного сообщения."""
        await self._open()
        older_list = self.last_sent
        await self._send("/add")
        prompt_id = self.last_sent
        await self._send("Хлеб\nМолоко, 2 л\nЯблоки")
        active_list = self.last_sent
        self.assertNotEqual(older_list, active_list)
        sent = self.bot.send_message.await_count

        await self._send("/buy")
        first_edit = self.bot.edit_message_text.await_args
        self.assertEqual(first_edit.kwargs["message_id"], active_list)
        self.assertEqual(self.bot.send_message.await_count, sent)
        self.assertIn("пришли номер товара", first_edit.kwargs["text"])
        buying = self._actions(first_edit)
        self.assertEqual(list(buying), ["1. Хлеб", "2. Молоко, 2 л", "3. Яблоки", "Назад", "Отмена", "Помощь"])
        await self._press(buying["1. Хлеб"], older_list)
        self.bot.edit_message_text.assert_awaited_once()

        await self._press(buying["1. Хлеб"], active_list)
        bought = self.bot.edit_message_text.await_args
        self.assertNotIn("Куплено", bought.kwargs["text"])
        self.assertEqual(list(self._actions(bought)), ["1. Молоко, 2 л", "2. Яблоки", "Назад", "Отмена", "Помощь"])
        rejection_count = self.bot.send_message.await_count
        await self._press(buying["2. Молоко, 2 л"], active_list, notice="Действие уже выбрано")
        self.assertEqual(self.bot.edit_message_text.await_count, 2)
        self.assertEqual(self.bot.send_message.await_count, rejection_count)
        await self._press(self._actions(bought)["Назад"], active_list)

        await self._send("/delete")
        deleting = self._actions(self.bot.edit_message_text.await_args)
        self.assertEqual(list(deleting), ["1. Молоко, 2 л", "2. Яблоки", "Назад", "Отмена", "Помощь"])
        await self._press(deleting["2. Яблоки"], active_list)
        deleted = self.bot.edit_message_text.await_args
        self.assertNotIn("Яблоки", deleted.kwargs["text"])
        await self._press(self._actions(deleted)["Назад"], active_list)
        ordinary = self._actions(self.bot.edit_message_text.await_args)
        await self._press(ordinary["Очистить купленное"], active_list)
        cleared = self.bot.edit_message_text.await_args
        self.assertIn("1. Молоко, 2 л", cleared.kwargs["text"])
        self.assertNotIn("Куплено", cleared.kwargs["text"])
        self.assertNotIn("Очистить купленное", self._actions(cleared))
        self.assertTrue(all(call.kwargs["message_id"] == active_list
                            for call in self.bot.edit_message_text.await_args_list))
        self.assertEqual([call.kwargs["message_id"] for call in self.bot.edit_message_reply_markup.await_args_list],
                         [older_list, prompt_id])

    async def test_add_cancel_and_mode_switch_remove_only_previous_keyboard(self) -> None:
        """Отмена даёт путь к списку, а смена режима снимает отслеживаемые кнопки."""
        await self._open()
        await self._send("/add Хлеб\nМолоко")
        active_list = self.last_sent
        await self._send("/buy")
        old_buy = self._actions(self.bot.edit_message_text.await_args)["1. Хлеб"]
        self.bot.edit_message_reply_markup.reset_mock()
        await self._send("/add")
        prompt_id = self.last_sent
        cancel = self._actions(self.bot.send_message.await_args)["Отмена"]
        self.bot.edit_message_reply_markup.assert_awaited_once_with(chat_id=101, message_id=active_list, reply_markup=None)
        await self._press(old_buy, active_list, notice="Это меню уже устарело")
        self.assertNotIn("/family_shopping", self.bot.send_message.await_args.kwargs["text"])
        self.assertEqual(self.bot.edit_message_reply_markup.await_count, 1)
        await self._press(cancel, prompt_id)
        self.assertIn("Ввод отменён", self.bot.send_message.await_args.kwargs["text"])
        self.assertNotIn("/family_shopping", self.bot.send_message.await_args.kwargs["text"])
        self.assertEqual(self.bot.edit_message_reply_markup.await_args.kwargs["message_id"], prompt_id)

        await self._send("/family_shopping")
        reopened = self.last_sent
        refreshed_buy = self._actions(self.bot.send_message.await_args)["Купить"]
        text = self.bot.send_message.await_args.kwargs["text"]
        self.assertIn("1. Хлеб", text)
        self.assertNotIn("Куплено", text)
        await self._send("/settings")
        self.assertEqual(self.bot.edit_message_reply_markup.await_args.kwargs["message_id"], reopened)
        await self._press(refreshed_buy, reopened, notice="Это меню уже устарело")
        self.assertIn("Профиль", self._actions(self.bot.send_message.await_args))
        self.assertEqual(self.bot.edit_message_reply_markup.await_count, 3)

    async def test_failed_replacement_defers_removal_and_failed_cleanup_preserves_new_list(self) -> None:
        """Сбой отправки сохраняет старую клавиатуру, а сбой cleanup не отменяет новый список."""
        await self._open()
        old_id = self.last_sent
        old_button = self._actions(self.bot.send_message.await_args)["Добавить"]
        self.bot.send_message.side_effect = RuntimeError("fake send rejection")
        with self.assertLogs(self.logger, level="ERROR"):
            await self._send("/add Хлеб")
        self.bot.edit_message_reply_markup.assert_not_awaited()

        self.bot.send_message.side_effect = self._send_message
        self.bot.edit_message_reply_markup.side_effect = RuntimeError("fake cleanup rejection")
        with self.assertLogs(self.logger, level="ERROR"):
            await self._send("/family_shopping")
        current_id = self.last_sent
        self.assertIn("1. Хлеб", self.bot.send_message.await_args.kwargs["text"])
        buy = self._actions(self.bot.send_message.await_args)["Купить"]
        self.bot.edit_message_reply_markup.assert_awaited_once_with(chat_id=101, message_id=old_id, reply_markup=None)
        await self._press(old_button, old_id, notice="Это меню уже устарело")
        await self._press(buy, current_id)
        self.assertEqual(self.bot.edit_message_text.await_args.kwargs["message_id"], current_id)
        self.assertEqual(self.bot.edit_message_reply_markup.await_count, 1)

    async def test_failed_edit_requires_reopen_and_preserves_manual_path(self) -> None:
        """Неудавшийся edit не повторяет покупку, после переоткрытия работают номера."""
        await self._open()
        await self._send("/add Хлеб\nМолоко")
        active_list = self.last_sent
        await self._send("/buy")
        choice = self._actions(self.bot.edit_message_text.await_args)["1. Хлеб"]
        self.bot.edit_message_text.side_effect = RuntimeError("fake edit rejection")
        buy_items = SQLiteFamilyRepository.buy_items
        with patch.object(SQLiteFamilyRepository, "buy_items", autospec=True, side_effect=buy_items) as write:
            with self.assertLogs(self.logger, level="ERROR"):
                await self._press(choice, active_list)
            self.assertNotIn("/family_shopping", self.bot.send_message.await_args.kwargs["text"])
            self.assertEqual(set(self._actions(self.bot.send_message.await_args)), {"Покупки", "Помощь"})
            await self._send("1")
            self.assertIn("Список для выбора недоступен", self.bot.send_message.await_args.kwargs["text"])
            await self._press(choice, active_list, notice="Действие уже выбрано")
            await self._send("/delete")
            self.assertIn("Не удалось обновить список", self.bot.send_message.await_args.kwargs["text"])
            self.assertEqual(self.bot.edit_message_text.await_count, 2)
            write.assert_called_once()
        await self._send("/family_shopping")
        self.assertIn("Куплено\n1. Хлеб", self.bot.send_message.await_args.kwargs["text"])
        self.bot.edit_message_text.side_effect = lambda **kwargs: SimpleNamespace(message_id=kwargs["message_id"])
        await self._send("/buy")
        await self._send("1")
        await self._send("/family_shopping")
        result = self.bot.send_message.await_args.kwargs["text"]
        self.assertIn("Куплено\n1. Хлеб\n2. Молоко", result)

    async def test_shopping_without_inline_keyboard_keeps_text_commands(self) -> None:
        """Список и ручные операции доступны при отключённых inline-кнопках."""
        with patch("compadre_assistant.presentation.telegram.bot.TELEGRAM_INLINE_ACTIONS_ENABLED", False):
            await self._open()
            await self._send("/add")
            self.assertNotIn("/cancel", self.bot.send_message.await_args.kwargs["text"])
            self.assertNotIn("reply_markup", self.bot.send_message.await_args.kwargs)
            await self._send("/cancel")
            self.assertIn("Ввод отменён", self.bot.send_message.await_args.kwargs["text"])
            await self._send("/add Хлеб\nМолоко")
            self.assertNotIn("reply_markup", self.bot.send_message.await_args.kwargs)
            await self._send("/buy")
            text = self.bot.edit_message_text.await_args.kwargs["text"]
            self.assertIn("1. Хлеб\n2. Молоко", text)
            await self._send("/help")
            self.assertIn("/buy 2", self.bot.send_message.await_args.kwargs["text"])
            await self._send("/buy 2")
            await self._send("/delete")
            await self._send("/delete 1")
            self.assertNotIn("Хлеб", self.bot.edit_message_text.await_args.kwargs["text"])
            await self._send("/family_clear_bought")
            self.assertIn("Список покупок пуст", self.bot.send_message.await_args.kwargs["text"])

    async def test_long_page_has_navigation_on_last_message_and_short_replacement_is_sent(self) -> None:
        """Переход на длинную страницу переносит кнопки после доставки всего HTML."""
        await self._open()
        title = "<&" * 40 + " финиш"
        await self._send("/add " + "\n".join([*(f"Товар {index}" for index in range(1, 11)), title]))
        short_id = self.last_sent
        next_page = self._actions(self.bot.send_message.await_args)["Следующая страница"]
        self.bot.send_message.reset_mock()
        self.bot.edit_message_reply_markup.reset_mock()
        with patch(
            "compadre_assistant.presentation.telegram.bot.safe_send_telegram_reply",
            partial(safe_send_telegram_reply, limit=250),
        ):
            await self._press(next_page, short_id)
        chunks = [call.kwargs for call in self.bot.send_message.await_args_list]
        self.assertGreater(len(chunks), 1)
        self.assertTrue(all(len(chunk["text"].encode("utf-16-le")) // 2 <= 250 for chunk in chunks))
        joined = "".join(unescape(chunk["text"]) for chunk in chunks)
        self.assertIn(f"11. {title}", joined)
        self.assertTrue(all("reply_markup" not in chunk for chunk in chunks[:-1]))
        previous = self._actions(self.bot.send_message.await_args)["Предыдущая страница"]
        long_id = self.last_sent
        self.bot.edit_message_reply_markup.assert_awaited_once_with(
            chat_id=101, message_id=short_id, reply_markup=None,
        )
        self.bot.edit_message_text.assert_not_awaited()

        await self._press(previous, long_id)
        new_id = self.last_sent
        self.assertNotEqual(long_id, new_id)
        self.assertIn("1/2", self.bot.send_message.await_args.kwargs["text"])
        self.bot.edit_message_text.assert_not_awaited()
        self.assertEqual(self.bot.edit_message_reply_markup.await_args.kwargs["message_id"], long_id)
        await self._press(self._actions(self.bot.send_message.await_args)["Купить"], new_id)
        self.assertEqual(self.bot.edit_message_text.await_args.kwargs["message_id"], new_id)

    async def test_partial_long_replacement_preserves_previous_keyboard(self) -> None:
        """При отказе части новый ID не подтверждается и прежние кнопки не снимаются."""
        await self._open()
        await self._send("/add " + "\n".join([*(f"Товар {index}" for index in range(1, 11)), "<" * 79]))
        previous_id = self.last_sent
        next_page = self._actions(self.bot.send_message.await_args)["Следующая страница"]
        self.bot.edit_message_reply_markup.reset_mock()
        self.bot.send_message.reset_mock()
        self.bot.send_message.side_effect = [
            SimpleNamespace(message_id=9001), RuntimeError("fake second part rejection"),
            SimpleNamespace(message_id=9002),
        ]
        with (
            patch("compadre_assistant.presentation.telegram.bot.safe_send_telegram_reply",
                  partial(safe_send_telegram_reply, limit=250)),
            self.assertLogs(self.logger, level="ERROR"),
        ):
            await self._press(next_page, previous_id)
        self.bot.edit_message_reply_markup.assert_not_awaited()
        self.bot.edit_message_text.assert_not_awaited()
        self.assertIn("Не удалось обновить список", self.bot.send_message.await_args.kwargs["text"])
        self.assertTrue(all("reply_markup" not in call.kwargs for call in self.bot.send_message.await_args_list[:-1]))
        self.assertIn("Помощь", self._actions(self.bot.send_message.await_args))
        self.bot.send_message.side_effect = self._send_message
        await self._send("/buy")
        self.assertEqual(self.bot.edit_message_text.await_args.kwargs["message_id"], previous_id)

    async def test_entire_bought_group_stays_on_last_logical_telegram_page(self) -> None:
        """Большой купленный блок доставляется частями последней страницы."""
        await self._open()
        bought = _seed_long_bought(self.database, "telegram", "101")
        await self._send("/family_shopping")
        self.assertNotIn("Куплено", self.bot.send_message.await_args.kwargs["text"])
        current_id = self.last_sent
        next_page = self._actions(self.bot.send_message.await_args)["Следующая страница"]
        self.bot.send_message.reset_mock()
        await self._press(next_page, current_id)
        chunks = [call.kwargs for call in self.bot.send_message.await_args_list]
        self.assertGreater(len(chunks), 1)
        joined = "".join(unescape(chunk["text"]) for chunk in chunks)
        self.assertIn("Список покупок · 2/2\n\nНужно купить\n11. Нужный товар 11\n\nКуплено", joined)
        for position, name in enumerate(bought, 1):
            self.assertIn(f"{position}. {name}", joined)
        self.assertIn("Предыдущая страница", self._actions(self.bot.send_message.await_args))


class VkFamilyShoppingTest(unittest.TestCase):
    """Проверяет нижнее меню, inline-клавиатуру и один cmid через VK Long Poll."""

    def setUp(self) -> None:
        """Настраивает VK-клиент с ответами локального обработчика HTTP."""
        self.processor, self.database = _runtime(self, "vk", 201)
        self.client = VkApiClient(token="fake-vk-token")
        self.logger = logging.getLogger("test.family.vk")
        self.menu = _create_vk_menu_update_handler(self.client, logger=self.logger)
        self.updates = count(100)
        self.messages = count(42)
        self.calls: list[tuple[str, dict[str, str]]] = []
        self.last_cmid = 0
        self.sent_messages: dict[int, dict[str, str | int]] = {}
        self.delivered_menu: dict[str, str | None] | None = None
        self.reject_edits: set[int] = set()
        self.confirm_sends = True
        self.reject_photo_edits = False
        self.confirm_photo_edits = True
        self.enterContext(patch("compadre_assistant.presentation.vk.bot.urlopen", side_effect=self._fake_api))

    def _fake_api(self, request, *, timeout):
        method = request.full_url.rsplit("/", 1)[-1]
        params = {key: value[0] for key, value in parse_qs(request.data.decode(), keep_blank_values=True).items()}
        self.calls.append((method, params))
        if method == "messages.send":
            if not self.confirm_sends:
                return BytesIO(b'{"response":null}')
            self.last_cmid = next(self.messages)
            message_id = 9000 + self.last_cmid
            self.sent_messages[self.last_cmid] = {"id": message_id, "text": params["message"]}
            if "peer_ids" in params:
                response = [{"peer_id": 201, "message_id": message_id, "conversation_message_id": self.last_cmid}]
            else:
                response = message_id
        elif method == "messages.getByConversationMessageId":
            response = {"items": [self.sent_messages[int(params["conversation_message_ids"])]]}
        elif method == "messages.edit":
            cmid = int(params["cmid"])
            if cmid in self.reject_edits:
                return BytesIO(json.dumps({"error": {"error_code": 909, "error_msg": "Cannot edit"}}).encode())
            if params.get("attachment"):
                if self.reject_photo_edits:
                    return BytesIO(b'{"error":{"error_code":100,"error_msg":"Invalid attachment"}}')
                if not self.confirm_photo_edits:
                    return BytesIO(b'{"response":null}')
            self.sent_messages[cmid]["text"] = params["message"]
            if "attachment" in params:
                self.sent_messages[cmid]["attachment"] = params["attachment"]
            response = 1
        elif method == "messages.sendMessageEventAnswer":
            response = 1
        elif method == "photos.getMessagesUploadServer":
            response = {"upload_url": "https://upload.example/chart"}
        elif method == "photos.saveMessagesPhoto":
            response = [{"owner_id": -2, "id": 3, "access_key": "key"}]
        else:
            self.fail(f"Неожиданный метод VK API {method}")
        if method in {"messages.send", "messages.edit"} and (serialized := params.get("keyboard")):
            keyboard = json.loads(serialized)
            if not keyboard["inline"]:
                self.delivered_menu = {button["action"]["label"]: button["action"].get("payload")
                                       for row in keyboard["buttons"] for button in row}
        return BytesIO(json.dumps({"response": response}).encode())

    def _handle(self, update: dict) -> None:
        _handle_update(
            update, incoming_message_processor=self.processor, client=self.client,
            logger=self.logger, menu_update_handler=self.menu,
        )

    def _send(self, text: str, *, payload: str | dict | None = None, peer_id: int = 201,
              attachments: list[dict] | None = None) -> None:
        self._handle({"type": "message_new", "object": {"message": {
            "peer_id": peer_id, "from_id": 201, "id": next(self.updates), "text": text, "payload": payload,
            "attachments": attachments,
        }}})

    def _press(self, token: str, cmid: int | None, *, peer_id: int = 201, user_id: int = 201,
               event_id: str | None = None) -> None:
        event = {
            "peer_id": peer_id, "user_id": user_id, "event_id": event_id or str(next(self.updates)),
            "payload": {"token": token},
        }
        if cmid is not None:
            event["conversation_message_id"] = cmid
        self._handle({"type": "message_event", "object": event})

    def _latest_edit(self) -> dict[str, str]:
        return next(params for method, params in reversed(self.calls) if method == "messages.edit")

    def _notice(self, token: str, notice: str, cmid: int | None = None) -> None:
        """Проверяет единственную подсказку VK без публикации или правки сообщения."""
        before = len(self.calls)
        self._press(token, cmid)
        (method, params), = self.calls[before:]
        self.assertEqual(method, "messages.sendMessageEventAnswer")
        self.assertEqual(json.loads(params["event_data"]), {"type": "show_snackbar", "text": notice})

    def _visible_menu(self) -> dict[str, str | None]:
        if self.delivered_menu is None:
            self.fail("Нижнее меню VK не было опубликовано")
        return self.delivered_menu

    def _menu_press(self, label: str) -> None:
        payload = self._visible_menu()[label]
        data = json.loads(payload) if payload else {}
        if "token" in data:
            self._press(data["token"], None)
        else:
            self._send(label, payload=payload)

    def _single_reply(self, action, text: str, *, labels: list[str] | None = None) -> dict[str, str]:
        previous = len(self.calls)
        action()
        sent = [params for method, params in self.calls[previous:] if method == "messages.send"]
        self.assertEqual(len(sent), 1, self.calls[previous:])
        self.assertIn(text, sent[0]["message"])
        if labels is not None:
            self.assertFalse(json.loads(sent[0]["keyboard"])["inline"])
            self.assertEqual(list(self._visible_menu()), labels)
        return sent[0]

    def _actions(self, params: dict[str, str]) -> dict[str, str]:
        keyboard = json.loads(params["keyboard"])
        self.assertTrue(keyboard["inline"])
        self.assertLessEqual(len(keyboard["buttons"]), 6)
        buttons = [button["action"] for row in keyboard["buttons"] for button in row]
        self.assertTrue(all(len(button["label"]) <= 40 for button in buttons))
        return {button["label"]: json.loads(button["payload"])["token"] for button in buttons}

    def _expense_menu_edit(self, label: str, cmid: int, text: str) -> dict[str, str]:
        before = len(self.calls)
        self._menu_press(label)
        self.assertEqual([method for method, _ in self.calls[before:]],
                         ["messages.sendMessageEventAnswer", "messages.edit"])
        edit = self._latest_edit()
        self.assertEqual(edit["cmid"], str(cmid))
        self.assertIn(text, edit["message"])
        self.assertFalse(json.loads(edit["keyboard"])["inline"])
        return edit

    def _open_month_with_chart_data(self) -> int:
        self._send("/family")
        self._send("/family_create")
        self._send("Дом")
        self._menu_press("Расходы")
        with connect_database(self.database) as db:
            member = db.execute("SELECT * FROM family_members").fetchone()
            access = ExpenseAccess(member["family_id"], member["app_user_id"], datetime.fromisoformat(member["joined_at"]))
            SQLiteExpenseRepository(db).save(access, "chart-data", 1, ExpensePurchase(
                date(2026, 11, 12), ExpenseSource.MANUAL, (ExpenseItem("Продукты", "Молоко", 10000),), "Магазин",
            ))
        self._menu_press("История")
        self._menu_press("Сменить месяц")
        self._menu_press("Другой месяц")
        self._send("11.2026")
        return self.last_cmid

    def _check_chart_menu(self) -> None:
        menu = self._visible_menu()
        self.assertEqual(list(menu), ["По категориям", "Назад", "Помощь"])
        self.assertTrue(all(set(json.loads(payload)) == {"token"} for payload in menu.values()))

    def test_receipt_history_by_text_and_menu(self) -> None:
        """VK сохраняет в тексте итоги и номера трёх страниц при обоих способах выбора."""
        self._send("/family")
        self._send("/family_create")
        self._send("Дом")
        self._send("/family_expenses")
        for screen, next_label in ((_EXPENSE_HOME_COMMANDS, "История"), (_EXPENSE_HISTORY_COMMANDS, "Список")):
            self.assertEqual(list(self._visible_menu()), list(screen))
            self._send("/help")
            help_text = self.sent_messages[self.last_cmid]["text"]
            self.assertEqual({label: _help_command(help_text, label) for label in screen}, screen)
            self._menu_press(next_label)
        self.assertIn("За этот месяц покупок нет.", self._latest_edit()["message"])
        _seed_receipt_pages(self.database)
        self._send("/family_expenses")

        def by_help(label):
            self._send("/help")
            self._send(_help_command(self.sent_messages[self.last_cmid]["text"], label))

        by_help("История")
        by_help("Список")
        for page, number in enumerate((1, 5, 9), 1):
            shown = self._latest_edit()["message"]
            day = 13 - number
            self.assertIn("Семья «Дом»", shown)
            self.assertIn("Всего 1200 ₽", shown)
            for visible in range(number, min(number + 4, 13)):
                row = next(line for line in shown.splitlines() if line.startswith(f"{visible}. {13 - visible} "))
                self.assertIn("Магнит — 100 ₽", row)
            self.assertIn(f"Страница {page} из 3", shown)
            self._send("/help")
            help_text = self.sent_messages[self.last_cmid]["text"]
            self.assertIn(f"/family_expenses receipt {number} — ", help_text)
            self.assertEqual(" — Далее" in help_text, page < 3)
            self._send(f"/family_expenses receipt {number}")
            receipt = self._latest_edit()["message"]
            self.assertIn(f"Товар дня {day} — 100 ₽", receipt)
            by_help("Назад")
            self.assertEqual(self._latest_edit()["message"], shown)
            self._menu_press(next(label for label in self._visible_menu() if label.startswith(f"{number}. ")))
            self.assertEqual(self._latest_edit()["message"], receipt)
            self._menu_press("Назад")
            self.assertEqual(self._latest_edit()["message"], shown)
            if page < 3:
                by_help("Далее")

    def test_expense_empty_chart_keeps_menu_and_skips_upload(self) -> None:
        """В пустом месяце меню диаграммы открывает категории и возвращает к сводке."""
        self._send("/family")
        self._send("/family_create")
        self._send("Дом")
        self._menu_press("Расходы")
        cmid = self.last_cmid
        self._menu_press("История")
        empty = self._expense_menu_edit("Диаграмма", cmid, "За этот месяц расходов пока нет.")
        self.assertEqual(empty["attachment"], "")
        self._check_chart_menu()
        self._expense_menu_edit("По категориям", cmid, "За этот месяц покупок нет.")
        self._expense_menu_edit("Назад", cmid, "За этот месяц расходов пока нет.")
        self._check_chart_menu()
        self._expense_menu_edit("Назад", cmid, "История")
        self.assertIn("Список", self._visible_menu())

    def test_expense_chart_edits_attachment_and_clears_it_on_returns(self) -> None:
        """PNG, суммы и меню приходят одной редакцией и сбрасываются при переходе."""
        cmid = self._open_month_with_chart_data()
        with patch("compadre_assistant.presentation.vk.bot.httpx.post") as upload:
            upload.return_value.json.return_value = {"server": 1, "photo": "saved", "hash": "hash"}
            for action in ("Диаграмма", "Назад"):
                before = len(self.calls)
                self._menu_press(action)
                self.assertEqual([method for method, _ in self.calls[before:]], [
                    "messages.sendMessageEventAnswer", "photos.getMessagesUploadServer",
                    "photos.saveMessagesPhoto", "messages.edit",
                ])
                png = upload.call_args.kwargs["files"]["photo"][1]
                self.assertTrue(png.startswith(b"\x89PNG\r\n\x1a\n"))
                chart = self._latest_edit()
                self.assertEqual(chart["cmid"], str(cmid))
                self.assertIn("Всего 100 ₽\n\nПродукты — 100 ₽", chart["message"])
                self.assertEqual(self.sent_messages[cmid]["attachment"], "photo-2_3_key")
                self._check_chart_menu()
                if action == "Диаграмма":
                    groups = self._expense_menu_edit("По категориям", cmid, "Продукты — 100 ₽")
                    self.assertEqual(groups["attachment"], "")
                    self.assertEqual(self.sent_messages[cmid]["attachment"], "")
        summary = self._expense_menu_edit("Назад", cmid, "История · ноябрь 2026")
        self.assertEqual(summary["attachment"], "")
        self.assertEqual(self.sent_messages[cmid]["attachment"], "")

    def test_expense_chart_keeps_text_and_menu_on_build_or_upload_failure(self) -> None:
        """При сбое построения и загрузки сохраняются суммы и доступный путь к категориям."""
        cmid = self._open_month_with_chart_data()
        with patch("compadre_assistant.capabilities.family.presentation.expense_browser.render_chart",
                   side_effect=OSError("fake render failure")):
            broken = self._expense_menu_edit("Диаграмма", cmid, "Не удалось построить изображение.")
        self.assertIn("Всего 100 ₽", broken["message"])
        self._check_chart_menu()
        self._expense_menu_edit("Назад", cmid, "История")

        before = len(self.calls)
        with (
            patch("compadre_assistant.presentation.vk.bot.httpx.post", side_effect=httpx.TransportError("fake upload")),
            self.assertLogs(self.logger, level="WARNING"),
        ):
            self._menu_press("Диаграмма")
        self.assertEqual([method for method, _ in self.calls[before:]], [
            "messages.sendMessageEventAnswer", "photos.getMessagesUploadServer", "messages.edit",
        ])
        edit = self._latest_edit()
        self.assertEqual(edit["cmid"], str(cmid))
        self.assertEqual(edit["attachment"], "")
        self.assertIn("Всего 100 ₽", edit["message"])
        self.assertIn("Изображение не удалось доставить.", edit["message"])
        self._check_chart_menu()
        self._expense_menu_edit("По категориям", cmid, "Продукты — 100 ₽")

    def test_expense_chart_retries_without_image_only_on_definite_edit_rejection(self) -> None:
        """Явный отказ допускает повтор редакции, неопределённый исход не дублирует диаграмму."""
        cmid = self._open_month_with_chart_data()
        with patch("compadre_assistant.presentation.vk.bot.httpx.post") as upload:
            upload.return_value.json.return_value = {"server": 1, "photo": "saved", "hash": "hash"}
            before = len(self.calls)
            self.reject_photo_edits = True
            with self.assertLogs(self.logger, level="WARNING"):
                self._menu_press("Диаграмма")
            self.assertEqual([method for method, _ in self.calls[before:]], [
                "messages.sendMessageEventAnswer", "photos.getMessagesUploadServer",
                "photos.saveMessagesPhoto", "messages.edit", "messages.edit",
            ])
            first, fallback = (params for method, params in self.calls[before:] if method == "messages.edit")
            self.assertEqual(first["cmid"], fallback["cmid"])
            self.assertEqual(fallback["cmid"], str(cmid))
            self.assertEqual((first["attachment"], fallback["attachment"]), ("photo-2_3_key", ""))
            self.assertIn("Изображение не удалось доставить.", fallback["message"])
            self._check_chart_menu()
            self._expense_menu_edit("Назад", cmid, "История")

            before = len(self.calls)
            self.reject_photo_edits = False
            self.confirm_photo_edits = False
            with self.assertLogs(self.logger, level="ERROR"):
                self._menu_press("Диаграмма")
        self.assertEqual([method for method, _ in self.calls[before:]], [
            "messages.sendMessageEventAnswer", "photos.getMessagesUploadServer",
            "photos.saveMessagesPhoto", "messages.edit", "messages.send",
        ])
        retry_notice = self.calls[-1][1]
        self.assertNotIn("attachment", retry_notice)
        self.assertIn("Не удалось обновить экран.", retry_notice["message"])
        self.assertEqual(list(self._visible_menu()), ["Расходы", "Помощь"])
        self._single_reply(lambda: self._menu_press("Расходы"), "Расходы семьи")
        self.assertIn("Добавить расход", self._visible_menu())

    def test_deleted_expense_card_recovers_input_and_rejects_previous_page_selection(self) -> None:
        """После отказа редактирования одна кнопка восстанавливает раздел и закрывает прежний ввод."""
        self._send("/family")
        self._send("/family_create")
        self._send("Дом")
        self._menu_press("Расходы")
        cmid = self.last_cmid
        self._expense_menu_edit("Категории", cmid, "Страница 1 из")
        old_selection = json.loads(next(value for label, value in self._visible_menu().items()
                                        if label.startswith("1. ")))["token"]
        self._expense_menu_edit("Далее", cmid, "Страница 2 из")
        self.reject_edits.add(cmid)
        with self.assertLogs(self.logger, level="ERROR"):
            self._single_reply(lambda: self._menu_press("Создать категорию"), "Не удалось обновить экран.",
                               labels=["Расходы", "Помощь"])
        self._single_reply(lambda: self._menu_press("Расходы"), "Расходы семьи")
        self.assertIsNone(self.processor._pending_inputs.get(ReplyAddress("vk", "201")))
        self._menu_press("Категории")
        self._menu_press("Далее")
        current = self._visible_menu().copy()
        self._notice(old_selection, "Действие уже выбрано")
        self.assertEqual(self._visible_menu(), current)
        self.assertTrue(any(label.startswith("5. ") for label in current))
        self._single_reply(lambda: self._send("/family_expenses category 1"), "Этот экран уже закрыт.",
                           labels=["Расходы", "Помощь"])
        self._single_reply(lambda: self._menu_press("Расходы"), "Расходы семьи")

    def test_lost_edit_response_after_category_change_keeps_one_mutation_and_one_recovery(self) -> None:
        """Потеря квитанции применённой редакции не повторяет запись и оставляет вход в расходы."""
        self._send("/family")
        self._send("/family_create")
        self._send("Дом")
        self._menu_press("Расходы")
        self._menu_press("Категории")
        self._menu_press(next(label for label in self._visible_menu() if label.endswith(". Транспорт")))
        with connect_database(self.database) as db:
            revision = db.execute("SELECT revision FROM family_expense_categories WHERE name='Транспорт'").fetchone()[0]
        old = json.loads(self._visible_menu()["Скрыть"])["token"]
        edit = self.client.edit_message

        def lose_receipt(**params):
            edit(**params)
            raise VkTransientError("Квитанция потеряна после редактирования")

        with patch.object(self.client, "edit_message", side_effect=lose_receipt) as calls, self.assertLogs(self.logger):
            self._single_reply(lambda: self._menu_press("Скрыть"), "Не удалось обновить экран.",
                               labels=["Расходы", "Помощь"])
            calls.assert_called_once()
        self._menu_press("Расходы")
        self._notice(old, "Действие уже выбрано")
        with connect_database(self.database) as db:
            result = db.execute("SELECT hidden, revision FROM family_expense_categories WHERE name='Транспорт'").fetchone()
            self.assertEqual(tuple(result), (1, revision + 1))

    def test_expense_menu_entry_rejects_replay_and_checks_current_family_and_mode(self) -> None:
        """Семейная кнопка действует один раз и только в исходном личном чате с доступом."""
        self._send("/family")
        self._send("/family_create")
        family = self._single_reply(lambda: self._send("Дом"), "Семья «Дом»")
        rows = json.loads(family["keyboard"])["buttons"]
        keyboard = {button["action"]["label"]: button["action"]["type"] for row in rows for button in row}
        self.assertEqual(keyboard, dict.fromkeys(
            ("Покупки", "Расходы", "Участники", "Пригласить", "Помощь", "Выйти из режима"), "callback"))
        payload = json.loads(self._visible_menu()["Расходы"])
        self.assertEqual(set(payload), {"token"})
        first = payload["token"]
        self._send("/help")
        self.assertEqual(json.loads(self._visible_menu()["Расходы"])["token"], first)

        def rejected(action):
            before = len(self.calls)
            action()
            replies = [params["message"] for method, params in self.calls[before:] if method == "messages.send"]
            self.assertTrue(any("больше недоступна" in reply or "кнопка меню устарела" in reply for reply in replies))
            self.assertFalse(any("Расходы семьи" in reply for reply in replies))

        rejected(lambda: self._press(first, None, peer_id=202, user_id=202))
        rejected(lambda: self._press(first, None, user_id=202))
        rejected(lambda: self._send("Расходы", payload={"menu": True}))
        before = len(self.calls)
        self._single_reply(lambda: self._press(first, None), "Расходы семьи")
        self.assertEqual([method for method, _ in self.calls[before:]],
                         ["messages.sendMessageEventAnswer", "messages.send"])
        report_cmid = self.last_cmid
        self._notice(first, "Действие уже выбрано")
        self._expense_menu_edit("Назад", report_cmid, "Семья «Дом»")
        second = json.loads(self._visible_menu()["Расходы"])["token"]
        self.assertNotEqual(first, second)
        self._notice(first, "Действие уже выбрано")

        # Прямая команда меняет режим, пока прежняя публикация остаётся в VK.
        self.processor(IncomingEvent("vk", "201", "exit-mode", "/exit", "201"))
        self._notice(second, "Это меню уже устарело")
        self._send("/family")
        last = json.loads(self._visible_menu()["Расходы"])["token"]
        self.assertNotEqual(last, second)
        with connect_database(self.database) as db:
            member = db.execute("SELECT * FROM family_members").fetchone()
            SQLiteFamilyRepository(db).close(member["app_user_id"], member["family_id"],
                                             actor_joined_at=datetime.fromisoformat(member["joined_at"]))
        self._notice(last, "Это меню уже устарело")

    def test_screen_entry_keeps_callbacks_when_section_supports_text(self) -> None:
        """Доставленный экран сохраняет адресное нажатие при текстовом каталоге раздела."""
        section_actions = FamilyCapability.section_actions

        def text_menu(capability, *args):
            return tuple(replace(action, callback_in_menu=False) for action in section_actions(capability, *args))

        with patch.object(FamilyCapability, "section_actions", text_menu):
            self._send("/family")
            self._send("/family_create")
            self._send("Дом")
            token = json.loads(self._visible_menu()["Расходы"])["token"]
        self._send("/help")
        self.assertEqual(json.loads(self._visible_menu()["Расходы"]), {"token": token})

    def test_expense_help_restores_page_and_preserves_input_until_its_deadline(self) -> None:
        """VK возвращает исходную страницу и принимает значение из справки в прежний срок."""
        now = datetime(2026, 11, 27, tzinfo=UTC)
        self.processor._pending_inputs._clock = lambda: now
        self._send("/family")
        self._send("/family_create")
        self._send("Дом")
        self._menu_press("Расходы")
        cmid = self.last_cmid
        self._expense_menu_edit("Категории", cmid, "Категории семьи")
        page = self._expense_menu_edit("Далее", cmid, "Страница 2 из")
        menu = self._visible_menu()
        help_reply = self._single_reply(lambda: self._menu_press("Помощь"), "/family_expenses category 5")
        self.assertIn("5. ", page["message"])
        self.assertIn("Создать категорию", help_reply["message"])
        self.assertEqual(self._visible_menu(), menu)
        self._expense_menu_edit("Создать категорию", cmid, "Введи название новой категории")
        address = ReplyAddress("vk", "201")
        pending = self.processor._pending_inputs.get(address)
        now += timedelta(minutes=8)
        self._single_reply(lambda: self._send("/help"), "Введи название новой категории")
        self.assertEqual(self.processor._pending_inputs.get(address), pending)
        self._menu_press("Помощь")
        self._single_reply(lambda: self._send("/help"), "/cancel")
        self._single_reply(lambda: self._send("Без детализации"), "используется для разницы чека",
                           labels=["Отмена", "Помощь"])
        self.assertEqual(self.processor._pending_inputs.get(address), pending)
        self._menu_press("Помощь")
        self._single_reply(lambda: self._send("Хобби"), "Хобби")
        self.assertIsNone(self.processor._pending_inputs.get(address))
        self._send("/help")
        self._single_reply(lambda: self._send("/family_expenses"), "Расходы семьи")

    def test_expired_expense_input_retries_with_the_same_menu_callback(self) -> None:
        """Подтверждённый повтор уведомления возвращает действующую кнопку расходов."""
        now = datetime(2026, 11, 27, tzinfo=UTC)
        self.processor._pending_inputs._clock = lambda: now
        self._send("/family")
        self._send("/family_create")
        self._send("Дом")
        self._menu_press("Расходы")
        self._menu_press("Добавить расход")
        self._menu_press("Помощь")
        self.assertEqual(list(self._visible_menu()), ["Ввести пошагово", "Отмена", "Помощь"])
        now += timedelta(minutes=11)
        attempts = []

        def notify(request_id, answer, update):
            attempts.append((request_id, update.callback_tokens))
            return len(attempts) > 1 and self.menu.send_expiry(request_id, answer, update)

        self.processor.reconcile_menus(self.menu, notify_expiry=notify)
        self._single_reply(lambda: self.processor.reconcile_menus(self.menu, notify_expiry=notify),
                           "Срок ожидания ввода истёк.")
        self.assertEqual(len(attempts), 2)
        self.assertEqual(attempts[0], attempts[1])
        self.processor.reconcile_menus(self.menu, notify_expiry=notify)
        self.assertEqual(len(attempts), 2)
        self._single_reply(lambda: self._menu_press("Расходы"), "Расходы семьи")

    def test_expense_report_menu_updates_one_card_and_returns_to_family(self) -> None:
        """Вход из меню семьи, период и поиск сохраняют карточку и исходную страницу."""
        self._send("/family")
        self._send("/family_create")
        self._send("Дом")
        home_actions = list(_EXPENSE_HOME_COMMANDS)
        history_actions = list(_EXPENSE_HISTORY_COMMANDS)
        self._single_reply(lambda: self._menu_press("Расходы"), "За этот месяц расходов пока нет.", labels=home_actions)
        self.assertTrue(all("token" in json.loads(payload) for payload in self._visible_menu().values()))
        cmid = self.last_cmid
        self._expense_menu_edit("История", cmid, "История ·")
        self.assertEqual(list(self._visible_menu()), history_actions)
        self._expense_menu_edit("Диаграмма", cmid, "За этот месяц расходов пока нет.")
        self._expense_menu_edit("По категориям", cmid, "За этот месяц покупок нет.")
        self.assertEqual(list(self._visible_menu()), ["Назад", "Помощь"])
        self._expense_menu_edit("Назад", cmid, "За этот месяц расходов пока нет.")

        self._expense_menu_edit("Назад", cmid, "История ·")
        shop = "Магазин с длинным одинаковым названием в отдельных покупках"
        with connect_database(self.database) as db:
            member = db.execute("SELECT * FROM family_members").fetchone()
            access = ExpenseAccess(member["family_id"], member["app_user_id"], datetime.fromisoformat(member["joined_at"]))
            repo = SQLiteExpenseRepository(db)
            for day in range(1, 10):
                items = (ExpenseItem("Продукты", "Молоко", 10000),)
                if day == 1:
                    items += (ExpenseItem("Продукты", "Молоко сгущённое", 15000),)
                repo.save(access, f"report-{day}", 1, ExpensePurchase(
                    date(2026, 11, day), ExpenseSource.MANUAL, items, f"{shop} {day}",
                ))

        self._expense_menu_edit("Сменить месяц", cmid, "Период отчёта")
        self._expense_menu_edit("Другой месяц", cmid, "Введи месяц и год цифрами")
        self.assertEqual(list(self._visible_menu()), ["Отмена", "Помощь"])
        self._single_reply(lambda: self._send("11.2026"), "История · ноябрь 2026",
                           labels=history_actions)
        self.assertGreater(self.last_cmid, cmid)
        cmid = self.last_cmid
        self._expense_menu_edit("Список", cmid, "Страница 1 из 3")
        self.assertNotIn("Ранее", self._visible_menu())
        second = self._expense_menu_edit("Далее", cmid, "Страница 2 из 3")
        self.assertIn(f"{shop} 5 — 100 ₽", second["message"])
        rows = json.loads(second["keyboard"])["buttons"]
        self.assertEqual([button["action"]["label"] for button in rows[4]], ["Ранее", "Далее"])
        self._expense_menu_edit("Далее", cmid, "Страница 3 из 3")
        self.assertNotIn("Далее", self._visible_menu())
        self._expense_menu_edit("Ранее", cmid, "Страница 2 из 3")
        receipt = next(label for label in self._visible_menu() if label.startswith("5. 05.11 "))
        self.assertTrue(receipt.endswith(" · 100 ₽"))
        self.assertLessEqual(len(receipt), 40)
        self._expense_menu_edit(receipt, cmid, f"{shop} 5 · 5 ноября 2026\nВсего 100 ₽")
        back = self._expense_menu_edit("Назад", cmid, "Страница 2 из 3")
        self.assertEqual(back["message"], second["message"])
        self._expense_menu_edit("Назад", cmid, "История · ноябрь 2026")

        for query, result in (("кофе", "В истории трат семьи нет товаров с таким названием."),
                              ("сгущённое", "По этой позиции 150 ₽"),
                              ("молоко", "По найденным товарам 1050 ₽")):
            self._expense_menu_edit("Найти товар", cmid, "Введи название товара")
            self._single_reply(lambda: self._send(query), result)
            self.assertGreater(self.last_cmid, cmid)
            cmid = self.last_cmid
            if query == "молоко":
                item = next(label for label in self._visible_menu() if label.endswith("Молоко · 900 ₽"))
                self._expense_menu_edit(item, cmid, "По этой позиции 900 ₽")
                self._expense_menu_edit("Назад", cmid, result)
            self._expense_menu_edit("Назад", cmid, "История · ноябрь 2026")
        self._expense_menu_edit("Назад", cmid, "Расходы семьи")
        self._expense_menu_edit("Назад", cmid, "Семья «Дом»")
        self.assertEqual(list(self._visible_menu()), [
            "Покупки", "Расходы", "Участники", "Пригласить", "Помощь", "Выйти из режима",
        ])
        self._single_reply(lambda: self._menu_press("Расходы"), "Расходы семьи")

    def test_expense_report_prompt_keeps_navigation_after_invalid_input_and_cancel(self) -> None:
        """Ошибочный пояс и отмена сохраняют путь в отчёт, новый пояс виден в настройке."""
        self._send("/family")
        self._send("/family_create")
        self._send("Дом")
        self._menu_press("Расходы")
        cmid = self.last_cmid
        self._menu_press("История")
        self._expense_menu_edit("Часовой пояс семьи", cmid, "Часовой пояс семьи")
        self._expense_menu_edit("Изменить пояс", cmid, "Введи часовой пояс IANA")
        self._single_reply(lambda: self._send("Wrong/Town"), "Пояс не найден.", labels=["Отмена", "Помощь"])
        self._single_reply(lambda: self._menu_press("Отмена"), "Ввод отменён.", labels=["Вернуться", "Помощь"])
        self.assertIn("token", json.loads(self._visible_menu()["Вернуться"]))
        before = len(self.calls)
        self._single_reply(lambda: self._menu_press("Вернуться"), "Часовой пояс семьи",
                           labels=["Изменить пояс", "Назад", "Помощь"])
        self.assertEqual([method for method, _ in self.calls[before:]],
                         ["messages.sendMessageEventAnswer", "messages.send"])
        cmid = self.last_cmid
        self._expense_menu_edit("Изменить пояс", cmid, "Введи часовой пояс IANA")
        self._single_reply(lambda: self._send("Europe/Moscow"), "История")
        self.assertGreater(self.last_cmid, cmid)
        self._expense_menu_edit("Часовой пояс семьи", self.last_cmid, "Europe/Moscow")
        for buttons, expected in ((("Сменить месяц", "Другой месяц"), "Период отчёта"),
                                  (("Найти товар",), "История")):
            self._send("/family_expenses")
            self._menu_press("История")
            for button in buttons:
                self._menu_press(button)
            self._menu_press("Отмена")
            self.assertIn("token", json.loads(self._visible_menu()["Вернуться"]))
            before = len(self.calls)
            self._single_reply(lambda: self._menu_press("Вернуться"), expected)
            self.assertEqual([method for method, _ in self.calls[before:]],
                             ["messages.sendMessageEventAnswer", "messages.send"])

    def test_expense_category_catalog_uses_menu_and_restores_parent_page(self) -> None:
        """Каталог сохраняет страницы, различает длинные имена и защищает системную категорию."""
        self._send("/family")
        self._send("/family_create")
        self._send("Дом")
        common = "Длинное название семейной категории, общее начало"
        first, second = f"{common} один", f"{common} два"
        with connect_database(self.database) as db:
            member = db.execute("SELECT * FROM family_members").fetchone()
            access = ExpenseAccess(member["family_id"], member["app_user_id"], datetime.fromisoformat(member["joined_at"]))
            repo = SQLiteExpenseRepository(db)
            for name in ("Узоры", first, second, "Назад"):
                repo.create_category(access, name)

        self._menu_press("Расходы")
        cmid = self.last_cmid
        self._expense_menu_edit("Категории", cmid, "Страница 1 из 4")
        for page in (2, 3, 4):
            catalog = self._expense_menu_edit("Далее", cmid, f"Страница {page} из 4")
        self.assertIn(f"13. {first}\n14. {second}\n15. Назад", catalog["message"])
        numbered = list(self._visible_menu())[:3]
        self.assertEqual(numbered[0][4:], numbered[1][4:])
        self.assertTrue(all(len(label) <= 40 for label in numbered))
        self.assertEqual(numbered[2], "15. Назад")
        self._expense_menu_edit(numbered[1], cmid, f"{second}\nДоступна для новых трат.")
        self._expense_menu_edit("Скрыть", cmid, f"«{second}» скрыта. Прежние расходы остались в отчётах.")
        self._expense_menu_edit("Создать категорию", cmid, "Введи название новой категории.")
        self._single_reply(lambda: self._send(second), "Категория уже есть в скрытых.",
                           labels=["Отмена", "Помощь"])
        self._single_reply(lambda: self._menu_press("Отмена"), "Ввод отменён.", labels=["Вернуться", "Помощь"])
        self._single_reply(lambda: self._menu_press("Вернуться"), "Страница 4 из 4")
        cmid = self.last_cmid
        self._expense_menu_edit("Скрытые", cmid, f"1. {second}")
        selected = next(label for label in self._visible_menu() if label.startswith("1. "))
        self._expense_menu_edit(selected, cmid, "Скрыта из списка для новых трат.")
        self._expense_menu_edit("Переименовать", cmid, "Введи новое название. Оно появится и в прошлых чеках.")
        self._single_reply(lambda: self._send("продукты"), "В семье уже есть категория с таким названием.",
                           labels=["Отмена", "Помощь"])
        self._single_reply(lambda: self._send("Зоомагазин"), "Зоомагазин\nСкрыта из списка для новых трат.",
                           labels=["Переименовать", "Вернуть", "Назад", "Помощь"])
        cmid = self.last_cmid
        self._expense_menu_edit("Вернуть", cmid, "Скрытых категорий пока нет.")
        self.assertEqual(list(self._visible_menu()), ["Назад", "Помощь"])
        self._expense_menu_edit("Назад", cmid, "Страница 4 из 4")
        self._expense_menu_edit("Создать категорию", cmid, "Введи название новой категории.")
        self._single_reply(lambda: self._send("  зоомагазин  "), "Зоомагазин\nДоступна для новых трат.")
        cmid = self.last_cmid
        self._expense_menu_edit("Назад", cmid, "Страница 4 из 4")
        self._expense_menu_edit("Ранее", cmid, "Страница 3 из 4")
        self._expense_menu_edit("11. Прочее", cmid, "Бот выбирает эту категорию, если не может определить другую.")
        self.assertEqual(list(self._visible_menu()), ["Назад", "Помощь"])
        self._expense_menu_edit("Назад", cmid, "Страница 3 из 4")
        self._expense_menu_edit("Назад", cmid, "Расходы семьи")

    def test_saved_expense_category_menu_checks_concurrent_line_and_category_changes(self) -> None:
        """По чеку сохраняется только выбранная строка с актуальной категорией."""
        self._send("/family")
        self._send("/family_create")
        self._send("Дом")
        product = "Длинное название сохранённой позиции, одинаковое начало"
        with connect_database(self.database) as db:
            member = db.execute("SELECT * FROM family_members").fetchone()
            access = ExpenseAccess(member["family_id"], member["app_user_id"], datetime.fromisoformat(member["joined_at"]))
            guest = create_user_identity_service(db).register_with_name(IncomingIdentity("telegram", "301", "301"),
                                                                        display_name="Участник")
            invites = ManageInvitations(SQLiteFamilyRepository(db))
            invites.join(guest.id, invites.issue(access.app_user_id, access.family_id).code)
            joined_at = db.execute("SELECT joined_at FROM family_members WHERE app_user_id=?", (guest.id,)).fetchone()[0]
            guest_access = ExpenseAccess(access.family_id, guest.id, datetime.fromisoformat(joined_at))
            repo = SQLiteExpenseRepository(db)
            categories = {category.name: category for category in repo.categories(access)}
            repo.set_category_hidden(access, categories["Кафе и доставка еды"], True)
            items = tuple(ExpenseItem("Продукты", f"Товар {i}", 10000) for i in range(1, 5))
            items += (ExpenseItem("Продукты", f"{product} один", 10000),
                      ExpenseItem("Продукты", f"{product} два", 10000))
            purchase = repo.save(access, "saved-for-edit", 1, ExpensePurchase(
                date(2026, 11, 23), ExpenseSource.PHOTO, items, "Сохранённый чек", 70000,
            ))

        self._menu_press("Расходы")
        cmid = self.last_cmid
        self._menu_press("История")
        self._expense_menu_edit("Сменить месяц", cmid, "Период отчёта")
        self._expense_menu_edit("Другой месяц", cmid, "Введи месяц и год цифрами")
        self._single_reply(lambda: self._send("11.2026"), "История · ноябрь 2026")
        cmid = self.last_cmid
        self._expense_menu_edit("Список", cmid, "История покупок · ноябрь 2026")
        self._expense_menu_edit("1. 23.11 Сохранённый чек · 700 ₽", cmid, "Итог чека — 700 ₽")
        self._expense_menu_edit("Изменить категорию", cmid, "Страница 1 из 2")
        positions = self._expense_menu_edit("Далее", cmid, "Страница 2 из 2")
        self.assertIn(f"5. {product} один — 100 ₽", positions["message"])
        self.assertIn(f"6. {product} два — 100 ₽", positions["message"])
        numbered = list(self._visible_menu())[:2]
        self.assertEqual(numbered[0][3:], numbered[1][3:])
        self._expense_menu_edit(numbered[0], cmid, f"5. {product} один")
        self.assertFalse(any("Кафе и доставка еды" in label for label in self._visible_menu()))
        self._expense_menu_edit("Назад", cmid, "Страница 2 из 2")
        self._expense_menu_edit(numbered[0], cmid, "Выбери новую категорию.")

        with connect_database(self.database) as db:
            repo = SQLiteExpenseRepository(db)
            before = repo.card(access, purchase)
            repo.set_item_category(guest_access, before.items[4].saved_line, categories["Досуг"])
        conflict = self._expense_menu_edit("2. Транспорт", cmid, "Позиция уже изменилась.")
        self.assertIn("Досуг — 100 ₽", conflict["message"])
        self.assertIn("Итог чека — 700 ₽", conflict["message"])
        self._expense_menu_edit("Изменить категорию", cmid, "Выбери позицию")
        self._expense_menu_edit("Далее", cmid, "Страница 2 из 2")
        self._expense_menu_edit(numbered[0], cmid, "Выбери новую категорию.")
        with connect_database(self.database) as db:
            SQLiteExpenseRepository(db).rename_category(guest_access, categories["Транспорт"], "Дорога")
        self._expense_menu_edit("2. Транспорт", cmid, "Категория недоступна. Выбери другую.")
        saved = self._expense_menu_edit("2. Дорога", cmid, "Категория позиции сохранена.")
        self.assertIn("Дорога — 100 ₽", saved["message"])
        self.assertIn("Итог чека — 700 ₽", saved["message"])
        self._expense_menu_edit("Назад", cmid, "История покупок · ноябрь 2026")
        with connect_database(self.database) as db:
            after = SQLiteExpenseRepository(db).card(access, purchase)
            self.assertEqual(after.receipt_total, before.receipt_total)
            self.assertEqual(after.items[:4] + after.items[5:], before.items[:4] + before.items[5:])
            self.assertEqual(after.items[4].category, "Дорога")
            self.assertEqual(after.items[4].saved_line.revision, before.items[4].saved_line.revision + 2)

    def test_expense_entry_offers_stepwise_input_in_bottom_menu(self) -> None:
        """Кнопки меняют текущую карточку, а ответ на ручной ввод приходит ниже значения."""
        self._send("/family")
        self._send("/family_create")
        self._send("Дом")
        self._menu_press("Расходы")
        self._expense_menu_edit("Добавить расход", self.last_cmid, "одно фото чека")
        self._single_reply(lambda: self._menu_press("Отмена"), "Ввод отменён")
        self._single_reply(lambda: self._menu_press("Расходы"), "Расходы семьи")
        cmid = self.last_cmid
        self._expense_menu_edit("Добавить расход", cmid, "одно фото чека")
        self.assertEqual(list(self._visible_menu()), ["Ввести пошагово", "Отмена", "Помощь"])
        token = json.loads(self._visible_menu()["Ввести пошагово"])["token"]
        self._expense_menu_edit("Ввести пошагово", cmid, "название покупки")
        self.assertEqual(list(self._visible_menu()), ["Отмена", "Помощь"])
        self._notice(token, "Действие уже выбрано")
        self._single_reply(lambda: self._send(" "), "Введи название до 256 символов.")
        self._single_reply(lambda: self._send("Такси"), "сумму в рублях", labels=["Отмена", "Помощь"])
        self.assertGreater(self.last_cmid, cmid)
        address = ReplyAddress("vk", "201")
        waiting = self.processor._pending_inputs.get(address)
        self._single_reply(lambda: self._send("много"), "Введи сумму в рублях")
        self.assertEqual(self.processor._pending_inputs.get(address), waiting)
        self._single_reply(lambda: self._send("450"), "Выбери категорию")
        category_id = self.last_cmid
        self._expense_menu_edit("Далее", category_id, "Страница 2 из")
        self._expense_menu_edit("Ранее", category_id, "Страница 1 из")
        self._expense_menu_edit("Создать категорию", category_id, "Семья увидит её после сохранения расхода")
        self._single_reply(lambda: self._send("Без детализации"), "используется для разницы чека")
        self._single_reply(lambda: self._menu_press("Отмена"), "Ввод отменён", labels=["Вернуться", "Помощь"])
        self.assertIn("token", json.loads(self._visible_menu()["Вернуться"]))
        self._single_reply(lambda: self._menu_press("Вернуться"), "Выбери категорию")
        category_id = self.last_cmid
        with connect_database(self.database) as db, db:
            db.execute("UPDATE family_expense_categories SET hidden=1, revision=revision+1 WHERE name='Транспорт'")
        self._expense_menu_edit("Транспорт", category_id, "Категорию скрыли. Выбери другую.")
        self.assertNotIn("Транспорт", self._visible_menu())
        self._expense_menu_edit("Дом и быт", category_id, "Такси — 450 ₽")
        self.assertEqual(list(self._visible_menu()), ["Сохранить", "Исправить", "Отменить", "Начать новый расход", "Помощь"])
        old_save = json.loads(self._visible_menu()["Сохранить"])["token"]
        with connect_database(self.database) as db, db:
            db.execute("UPDATE family_expense_categories SET hidden=1, revision=revision+1 WHERE name='Дом и быт'")
        self._expense_menu_edit("Сохранить", category_id, "Категория позиции 1 недоступна")
        self.assertNotIn("Дом и быт", self._visible_menu())
        self._press(old_save, None)
        with connect_database(self.database) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM family_expenses").fetchone()[0], 0)
        self._expense_menu_edit("Продукты", category_id, "Такси — 450 ₽")
        self._menu_press("Сохранить")
        with connect_database(self.database) as db:
            self.assertEqual(db.execute("SELECT c.name, i.amount FROM family_expense_items i JOIN "
                                        "family_expense_categories c ON c.id=i.category_id").fetchone()[:],
                             ("Продукты", 45000))

    def test_late_expense_recognition_keeps_shopping_menu_and_only_offers_current_draft(self) -> None:
        """Уход в покупки освобождает чат, а отмена и новый расход исключают старый результат."""
        self._send("/family")
        self._send("/family_create")
        self._send("Дом")
        started, release, finished = Event(), Event(), Event()
        now = 0
        entry = self.processor._registry.by_id("family")._expense_entry
        self.enterContext(patch.object(entry, "_clock", lambda: now))
        purchase = ExpensePurchase(date(2026, 11, 24), ExpenseSource.TEXT, (ExpenseItem("Продукты", "Хлеб", 10000),))
        fail = False

        def recognize(*args):
            started.set()
            if not release.wait(5):
                raise RuntimeError("Тест не освободил распознаватель")
            if fail:
                raise ExpenseRecognitionError
            return purchase

        run = self.processor._deferred_actions._run

        def run_and_signal(*args):
            try:
                run(*args)
            finally:
                finished.set()

        self.enterContext(patch("compadre_assistant.bootstrap.ReceiptRecognizer.recognize", side_effect=recognize))
        self.enterContext(patch.object(self.processor._deferred_actions, "_run", side_effect=run_and_signal))
        for scenario in ("cancel", "new", "error", "late"):
            with self.subTest(scenario=scenario):
                started.clear()
                release.clear()
                finished.clear()
                fail = scenario == "error"
                self._send("/family_expenses")
                self._menu_press("Добавить расход")
                self._send("Хлеб 100")
                self.assertTrue(started.wait(5))
                if scenario == "cancel":
                    cancel = json.loads(self._visible_menu()["Отмена"])["token"]
                    before = len(self.calls)
                    self._single_reply(lambda: self._menu_press("Отмена"), "Обработка отменена")
                    self.assertEqual([method for method, _ in self.calls[before:]],
                                     ["messages.sendMessageEventAnswer", "messages.send"])
                    self._notice(cancel, "Действие уже выбрано")
                self._send("/family_shopping")
                self.assertIn("Добавить", self._visible_menu())
                if scenario == "new":
                    self._send("/family_expenses")
                    self._menu_press("Добавить расход")
                if scenario == "late":
                    self._menu_press("Добавить")
                    now += 601
                menu = self._visible_menu().copy()
                before = len(self.calls)
                release.set()
                self.assertTrue(finished.wait(5))
                self.assertEqual(self._visible_menu(), menu)
                self.assertFalse(self.calls[before:])
                if scenario == "late":
                    hint = self._single_reply(lambda: self._send("/help"), "/cancel")
                    self.assertNotIn("Сохранить", hint["message"])
                    self._send("Овсянка")
                    self.assertTrue(any("Овсянка" in str(call) for call in self.calls[before:]))
                    now += 599
                self._send("/family_expenses")
                self._menu_press("Добавить расход")
                self.assertEqual("Сохранить" in self._visible_menu(), scenario == "late")
        self._send("/family_expenses")
        hint = self._single_reply(lambda: self._send("/help"), "Добавить расход")
        self._send(_help_command(hint["message"], "Добавить расход"))
        self.assertIn("Сохранить", self._visible_menu())
        now += 1
        self._send("/family_expenses")
        self.assertNotIn("Продолжить черновик", self._visible_menu())

    def test_expense_photo_input_retries_extra_attachment_and_recovers_from_recognition_error(self) -> None:
        """Лишние фото не запускают разбор, а одно фото даёт результат и новое меню."""
        self._send("/family")
        self._send("/family_create")
        self._send("Дом")
        self._menu_press("Расходы")
        self._expense_menu_edit("Добавить расход", self.last_cmid, "одно фото чека")
        photo = {"type": "photo", "photo": {"sizes": [
            {"url": "https://photo.userapi.com/receipt.jpg", "width": 100, "height": 200},
        ]}}
        recognize = self.enterContext(patch("compadre_assistant.bootstrap.ReceiptRecognizer.recognize",
                                            side_effect=ExpenseRecognitionError))
        loader = self.enterContext(patch("compadre_assistant.presentation.vk.photos._download", return_value=b"receipt"))
        self._single_reply(lambda: self._send("", attachments=[photo, photo]), "Пришли одно фото или текст.",
                           labels=["Ввести пошагово", "Отмена", "Помощь"])
        recognize.assert_not_called()
        loader.assert_not_called()

        ready = Event()
        deliver = self.processor.deliver_response_menu

        def notify(*args, **kwargs):
            result = deliver(*args, **kwargs)
            if "Расходы" in self._visible_menu() and "Ввести пошагово" in self._visible_menu():
                ready.set()
            return result

        self.enterContext(patch.object(self.processor, "deliver_response_menu", side_effect=notify))
        before = len(self.calls)
        self._send("", attachments=[photo])
        self.assertTrue(ready.wait(5))
        self.assertEqual(recognize.call_args.args[0], b"receipt")
        sent = [params["message"] for method, params in self.calls[before:] if method == "messages.send"]
        self.assertEqual(len(sent), 2)
        self.assertEqual(sent[0], "Разбираю расход.")
        self.assertTrue(sent[1].startswith("Не удалось разобрать расход."))
        self.assertEqual(list(self._visible_menu()), ["Ввести пошагово", "Расходы", "Помощь"])
        self._expense_menu_edit("Ввести пошагово", self.last_cmid, "название покупки")

    def test_expense_review_uses_versioned_bottom_menu(self) -> None:
        """Фоновый чек и меню приходят вместе; старая кнопка не сохраняет новый чек."""
        receipts = [ExpensePurchase(date(2026, 11, 24), ExpenseSource.TEXT,
                    tuple(ExpenseItem("Продукты", f"Товар {index}", 10000) for index in range(size)))
                    for size in (8, 15)]
        self.enterContext(patch("compadre_assistant.bootstrap.ReceiptRecognizer.recognize", side_effect=receipts))
        ready = Event()
        deliver = self.processor.deliver_response_menu

        def notify(*args, **kwargs):
            result = deliver(*args, **kwargs)
            if "Сохранить" in (self.delivered_menu or {}):
                ready.set()
            return result

        self.enterContext(patch.object(self.processor, "deliver_response_menu", side_effect=notify))
        self._send("/family")
        self._send("/family_create")
        self._send("Дом")
        for attempt in range(2):
            self._menu_press("Расходы")
            self._menu_press("Добавить расход")
            before = len(self.calls)
            ready.clear()
            self._send("Магазин")
            self.assertTrue(ready.wait(5))
            sent = [p for m, p in self.calls[before:] if m == "messages.send"]
            self.assertEqual(len(sent), 2)  # Статус распознавания и сам чек.
            pages = attempt + 2
            self.assertIn(f"Страница 1 из {pages}", sent[-1]["message"])
            self.assertFalse(json.loads(sent[-1]["keyboard"])["inline"])
            base_menu = {"Сохранить", "Исправить", "Отменить", "Начать новый расход", "Помощь"}
            self.assertEqual(set(self._visible_menu()), base_menu | {"Далее"})
            cmid = self.last_cmid
            route = [("Далее", i) for i in range(2, pages + 1)] + [("Ранее", i) for i in reversed(range(1, pages))]
            for button, page in route:
                before = len(self.calls)
                self._menu_press(button)
                self.assertEqual([m for m, _ in self.calls[before:]], ["messages.sendMessageEventAnswer", "messages.edit"])
                self.assertEqual(self.last_cmid, cmid)
                self.assertEqual(self._latest_edit()["cmid"], str(cmid))
                self.assertIn(f"Страница {page} из {pages}", self.sent_messages[cmid]["text"])
                self.assertIn(f"Товар {(page - 1) * 7}", self.sent_messages[cmid]["text"])
                nav = (["Ранее"] if page > 1 else []) + (["Далее"] if page < pages else [])
                self.assertEqual(set(self._visible_menu()), base_menu | set(nav))
                first_row = json.loads(self._latest_edit()["keyboard"])["buttons"][0]
                self.assertEqual([item["action"]["label"] for item in first_row], nav)
            if attempt == 0:
                old_save = json.loads(self._visible_menu()["Сохранить"])["token"]
                self._expense_menu_edit("Исправить", cmid, "Что исправить?")
                self.assertNotIn("Отменить", self._visible_menu())
                self._expense_menu_edit("Назад", cmid, "Страница 1 из 2")
                self._single_reply(lambda: self._menu_press("Отменить"), "Ввод расхода отменён")
            else:
                self._notice(old_save, "Действие уже выбрано", 0)
                self._single_reply(lambda: self._menu_press("Сохранить"), "Расход сохранён")
            self.assertIn("Расходы", self._visible_menu())
            self.assertNotIn("Сохранить", self._visible_menu())
            with connect_database(self.database) as conn:
                self.assertEqual(conn.execute("SELECT count(*) FROM family_expenses").fetchone()[0], attempt)

    def test_expense_correction_keeps_parent_and_review_page(self) -> None:
        """Исправления меняют карточку по кнопке и сохраняют страницу после текста."""
        prefix = "Длинное название покупки " * 5
        first, second = prefix + "один", prefix + "два"
        items = (ExpenseItem("Продукты", first, 10000, amount_before_discount=12500),
                 ExpenseItem("Продукты", second, 10000),
                 *(ExpenseItem("Продукты", f"Товар {index}", 10000) for index in range(3, 8)),
                 ExpenseItem("Продукты", None, 10000))
        receipt = ExpensePurchase(date(2026, 11, 24), ExpenseSource.TEXT, items, "Магазин", 85000)
        self.enterContext(patch("compadre_assistant.bootstrap.ReceiptRecognizer.recognize", return_value=receipt))
        ready = Event()
        deliver = self.processor.deliver_response_menu

        def notify(*args, **kwargs):
            result = deliver(*args, **kwargs)
            if "Сохранить" in self._visible_menu():
                ready.set()
            return result

        self.enterContext(patch.object(self.processor, "deliver_response_menu", side_effect=notify))
        self._send("/family")
        self._send("/family_create")
        self._send("Дом")
        self._menu_press("Расходы")
        self._menu_press("Добавить расход")
        self._send("Покупки на 850 рублей")
        self.assertTrue(ready.wait(5))

        cmid = self.last_cmid
        self.assertIn("До скидки 125 ₽ · скидка 25 ₽", self.sent_messages[cmid]["text"])
        self._expense_menu_edit("Далее", cmid, "8. Без детализации — 100 ₽")
        stale_save = json.loads(self._visible_menu()["Сохранить"])["token"]
        self._expense_menu_edit("Исправить", cmid, "Что исправить?")
        self.assertEqual(list(self._visible_menu()), ["Позиции", "Дата", "Магазин", "Итог чека", "Назад", "Помощь"])
        self._notice(stale_save, "Действие уже выбрано")
        listing = self._expense_menu_edit("Позиции", cmid, f"1. {first} — 100 ₽")
        self.assertIn(f"2. {second} — 100 ₽", listing["message"])
        first_button, second_button = list(self._visible_menu())[:2]
        self.assertEqual(first_button[3:], second_button[3:])
        self._expense_menu_edit("Далее", cmid, "Страница 2 из 2")
        self._expense_menu_edit("8. Без детализации", cmid, "8. Без детализации — 100 ₽")
        self._expense_menu_edit("Категория", cmid, "Выбери категорию.")
        self._expense_menu_edit("Назад", cmid, "8. Без детализации — 100 ₽")
        self._expense_menu_edit("Назад", cmid, "Страница 2 из 2")
        self._expense_menu_edit("Назад", cmid, "Что исправить?")
        self._expense_menu_edit("Назад", cmid, "Страница 2 из 2")

        self._expense_menu_edit("Исправить", cmid, "Что исправить?")
        self._expense_menu_edit("Позиции", cmid, "Страница 1 из 2")
        self._expense_menu_edit("Далее", cmid, "Страница 2 из 2")
        self._expense_menu_edit("8. Без детализации", cmid, "8. Без детализации")
        self._expense_menu_edit("Название", cmid, "Введи новое название позиции")
        reply = self._single_reply(lambda: self._send("Чай"), "8. Чай — 100 ₽")
        self.assertIn("Страница 2 из 2", reply["message"])
        self.assertGreater(self.last_cmid, cmid)

        cmid = self.last_cmid
        self._expense_menu_edit("Исправить", cmid, "Что исправить?")
        self._expense_menu_edit("Позиции", cmid, "Страница 1 из 2")
        original_row = self._expense_menu_edit(first_button, cmid, "До скидки 125 ₽ · скидка 25 ₽")
        self._expense_menu_edit("Сумма", cmid, "Введи сумму за всю позицию")
        self._single_reply(lambda: self._send("-1"), "Введи сумму за всю позицию")
        self._single_reply(lambda: self._menu_press("Отмена"), "Ввод отменён", labels=["Вернуться", "Помощь"])
        self.assertIn("token", json.loads(self._visible_menu()["Вернуться"]))
        before = len(self.calls)
        returned = self._single_reply(lambda: self._menu_press("Вернуться"), f"1. {first} — 100 ₽")
        self.assertEqual([method for method, _ in self.calls[before:]],
                         ["messages.sendMessageEventAnswer", "messages.send"])
        self.assertEqual(returned["message"], original_row["message"])
        cmid = self.last_cmid
        self._expense_menu_edit("Сумма", cmid, "Введи сумму за всю позицию")
        self._single_reply(lambda: self._send("112"), "Страница 2 из 2")
        self._expense_menu_edit("Ранее", self.last_cmid, f"1. {first} — 112 ₽")
        self.assertNotIn("До скидки", self.sent_messages[self.last_cmid]["text"])
        self._expense_menu_edit("Далее", self.last_cmid, "Страница 2 из 2")

        for label, prompt, value, expected in (
            ("Дата", "Введи дату покупки", "23.11.2026", "23 ноября 2026"),
            ("Магазин", "Введи магазин", "Пекарня", "Пекарня · 23 ноября 2026"),
            ("Итог чека", "Введи итог к оплате", "600", "Без детализации — −212 ₽\nИтог чека — 600 ₽"),
        ):
            cmid = self.last_cmid
            self._expense_menu_edit("Исправить", cmid, "Что исправить?")
            self._expense_menu_edit(label, cmid, prompt)
            reply = self._single_reply(lambda: self._send(value), expected)
            self.assertIn("Страница 2 из 2", reply["message"])
            self.assertGreater(self.last_cmid, cmid)

        cmid = self.last_cmid
        self._expense_menu_edit("Исправить", cmid, "Что исправить?")
        self._expense_menu_edit("Позиции", cmid, "Страница 1 из 2")
        self._expense_menu_edit("Далее", cmid, "Страница 2 из 2")
        self._expense_menu_edit("Добавить позицию", cmid, "Хлеб | 59")
        extra = "Я" * 256
        self._single_reply(lambda: self._send(f"{extra} | 59"), f"{extra} — 59 ₽")
        cmid = self.last_cmid
        added = self._expense_menu_edit("Продукты", cmid, f"9. {extra} — 59 ₽")
        self.assertIn("Страница 2 из 2", added["message"])

        for label in ("8. Чай", "8. " + extra[:24]):
            self._expense_menu_edit("Исправить", cmid, "Что исправить?")
            self._expense_menu_edit("Позиции", cmid, "Страница 1 из")
            self._expense_menu_edit("Далее", cmid, "Страница 2 из")
            self._expense_menu_edit(label, cmid, "8. ")
            self._expense_menu_edit("Удалить позицию", cmid, "Пекарня · 23 ноября 2026")
        self.assertIn("7. Товар 7", self.sent_messages[cmid]["text"])
        self.assertNotIn("Страница", self.sent_messages[cmid]["text"])

    def test_expense_cannot_delete_its_only_position(self) -> None:
        """После отказа удалить последнюю строку «Назад» открывает целый чек."""
        self._send("/family")
        self._send("/family_create")
        self._send("Дом")
        self._menu_press("Расходы")
        self._menu_press("Добавить расход")
        self._menu_press("Ввести пошагово")
        self._send("Хлеб")
        self._send("59")
        self._menu_press("Продукты")
        cmid = self.last_cmid
        self._expense_menu_edit("Исправить", cmid, "Что исправить?")
        self._expense_menu_edit("Позиции", cmid, "1. Хлеб — 59 ₽")
        self._expense_menu_edit("1. Хлеб", cmid, "1. Хлеб — 59 ₽")
        self._expense_menu_edit("Удалить позицию", cmid, "В расходе должна остаться хотя бы одна позиция.")
        self.assertEqual(list(self._visible_menu()), ["Назад", "Помощь"])
        self._expense_menu_edit("Назад", cmid, "1. Хлеб — 59 ₽")

    def test_expense_completion_returns_family_menu_and_saves_only_confirmed_total(self) -> None:
        """Повтор нажатия и события не сохраняет ни новую, ни старую редакцию второй раз."""
        home = ["Покупки", "Расходы", "Участники", "Пригласить", "Помощь", "Выйти из режима"]
        self._send("/family")
        self._send("/family_create")
        self._send("Дом")

        def pick_category():
            self._menu_press("Расходы")
            self._menu_press("Добавить расход")
            self._menu_press("Ввести пошагово")
            self._send("Такси")
            self._send("450")

        pick_category()
        self._single_reply(lambda: self._menu_press("Отменить"), "Ввод расхода отменён.", labels=home)
        pick_category()
        self._menu_press("Транспорт")
        cancelled_save = json.loads(self._visible_menu()["Сохранить"])["token"]
        self._single_reply(lambda: self._menu_press("Отменить"), "Ввод расхода отменён.", labels=home)
        self._notice(cancelled_save, "Действие уже выбрано")

        pick_category()
        self._menu_press("Транспорт")
        stale = json.loads(self._visible_menu()["Сохранить"])["token"]
        self._expense_menu_edit("Исправить", self.last_cmid, "Что исправить?")
        self._expense_menu_edit("Итог чека", self.last_cmid, "Введи итог к оплате")
        self._single_reply(lambda: self._send("501,23"), "Итог чека — 501,23 ₽")
        token = json.loads(self._visible_menu()["Сохранить"])["token"]
        self._notice(stale, "Действие уже выбрано")
        self._single_reply(lambda: self._press(token, None, peer_id=202, user_id=202), "больше недоступна")
        self._single_reply(lambda: self._press(token, None, user_id=202), "больше недоступна")
        with connect_database(self.database) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM family_expenses").fetchone()[0], 0)
        self._single_reply(lambda: self._press(token, None, event_id="save-receipt"),
                           "Расход сохранён.\nТакси — 501,23 ₽", labels=home)
        before = len(self.calls)
        self._press(token, None, event_id="save-receipt")
        self.assertEqual(len(self.calls), before)
        self._notice(token, "Действие уже выбрано")
        self.assertEqual(list(self._visible_menu()), home)
        with connect_database(self.database) as db:
            purchase, = db.execute("SELECT receipt_total, author_id FROM family_expenses").fetchall()
            actor, = db.execute("SELECT app_user_id FROM family_members").fetchall()
            self.assertEqual(purchase[:], (50123, actor[0]))
            self.assertEqual([row[0] for row in db.execute(
                "SELECT amount FROM family_expense_items ORDER BY position",
            )], [45000, 5123])

    def test_stepwise_expense_sends_family_menu_after_ack_response_or_error(self) -> None:
        """Коммит виден при запросе ACK, сообщение ждёт ответа и доходит при ошибке VK."""
        self._send("/family")
        self._send("/family_create")
        self._send("Дом")
        for index, ack_error in enumerate((False, True), start=1):
            with self.subTest(ack_error=ack_error):
                for label in ("Расходы", "Добавить расход", "Ввести пошагово"):
                    self._menu_press(label)
                self._send("Такси")
                self._send("160")
                self._menu_press("Транспорт")
                token = json.loads(self._visible_menu()["Сохранить"])["token"]
                event_id = f"stepwise-save-{index}"
                entered_ack, release_ack = Event(), Event()
                before = len(self.calls)

                def observe_api(request, *, timeout):
                    response = self._fake_api(request, timeout=timeout)
                    if request.full_url.endswith("/messages.sendMessageEventAnswer"):
                        entered_ack.set()
                        if not release_ack.wait(5):
                            self.fail("Тест не разрешил завершить ACK")
                        if ack_error:
                            return BytesIO(b'{"error":{"error_code":100,"error_msg":"Invalid event"}}')
                    return response

                with (patch("compadre_assistant.presentation.vk.bot.urlopen", side_effect=observe_api),
                      ThreadPoolExecutor(1) as executor, self.assertNoLogs(self.logger, level="ERROR")):
                    save = executor.submit(self._press, token, None, event_id=event_id)
                    try:
                        self.assertTrue(entered_ack.wait(5))
                        with connect_database(self.database) as db:
                            self.assertEqual([row[0] for row in db.execute(
                                "SELECT amount FROM family_expense_items",
                            )], [16000] * index)
                        (method, ack), = self.calls[before:]
                        self.assertEqual(method, "messages.sendMessageEventAnswer")
                        self.assertEqual((ack["event_id"], ack["user_id"], ack["peer_id"]), (event_id, "201", "201"))
                        self.assertNotIn("event_data", ack)
                    finally:
                        release_ack.set()
                    save.result(timeout=5)

                self.assertEqual([method for method, _ in self.calls[before:]],
                                 ["messages.sendMessageEventAnswer", "messages.send"])
                self.assertIn("Расход сохранён.\nТакси — 160 ₽", self.calls[-1][1]["message"])
                self.assertEqual(list(self._visible_menu()),
                                 ["Покупки", "Расходы", "Участники", "Пригласить", "Помощь", "Выйти из режима"])
                before = len(self.calls)
                self._press(token, None, event_id=event_id)
                self.assertEqual(len(self.calls), before)
                self._notice(token, "Действие уже выбрано")
                with connect_database(self.database) as db:
                    self.assertEqual(db.execute("SELECT count(*) FROM family_expenses").fetchone()[0], index)

    def test_expense_save_refuses_when_family_access_ends_during_action(self) -> None:
        """Потеря членства после чтения списка блокирует запись и оставляет вход в семью."""
        self._send("/family")
        self._send("/family_create")
        self._send("Дом")
        self._menu_press("Расходы")
        self._menu_press("Добавить расход")
        self._menu_press("Ввести пошагово")
        self._send("Такси")
        self._send("450")
        self._menu_press("Транспорт")
        token = json.loads(self._visible_menu()["Сохранить"])["token"]
        save = SQLiteExpenseRepository.save

        def end_membership_then_save(repo, access, operation_id, revision, purchase):
            with connect_database(self.database) as db:
                SQLiteFamilyRepository(db).close(access.app_user_id, access.family_id, actor_joined_at=access.joined_at)
            return save(repo, access, operation_id, revision, purchase)

        with patch.object(SQLiteExpenseRepository, "save", end_membership_then_save):
            self._single_reply(lambda: self._press(token, None), "Доступ к семье завершён.", labels=["Семья"])
        with connect_database(self.database) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM family_expenses").fetchone()[0], 0)
        self._single_reply(lambda: self._menu_press("Семья"), "Семья")
        self.assertIn("Создать семью", self._visible_menu())

    def test_long_titles_in_list_and_selection(self) -> None:
        """VK показывает полное название в тексте и сохраняет выбор товара кнопкой."""
        self._send("/family")
        self._send("/family_create")
        self._send("Дом")
        self._menu_press("Покупки")
        ordinary = self._single_reply(
            lambda: self._send(f"/add {_TITLE_AT_PREVIEW_LIMIT}\n{_TITLE_OVER_PREVIEW_LIMIT}"),
            "Список покупок", labels=["Добавить", "Купить", "Удалить", "Назад", "Помощь"],
        )
        self.assertEqual(ordinary["message"].splitlines()[3:], _PREVIEW_LINES)

        choice = self._single_reply(lambda: self._menu_press("Купить"), "Выбери, что купил")
        self.assertEqual(choice["message"].splitlines()[3:5], _PREVIEW_LINES)
        buy = self._visible_menu()
        first, second, back, cancel, help_label = buy
        self.assertEqual(back, "Назад")
        self.assertTrue(first.startswith("1. "))
        self.assertTrue(second.startswith("2. "))
        self._menu_press(second)
        self._menu_press("Назад")
        self.assertIn(f"Куплено\n1. {_TITLE_OVER_PREVIEW_LIMIT}", self.sent_messages[self.last_cmid]["text"])
        self._menu_press("Удалить")
        self._menu_press(first)
        self._menu_press("Назад")
        self.assertNotIn(_TITLE_AT_PREVIEW_LIMIT, self.sent_messages[self.last_cmid]["text"])

    def test_long_ordinary_page_reaches_vk_with_menu_on_last_message(self) -> None:
        """Все части списка доходят, а нижнее меню прикрепляется к последней."""
        self._send("/family")
        self._send("/family_create")
        self._send("Дом")
        self._menu_press("Покупки")
        items = ["<" * 80, "Яблоки 🍎", "Молоко", "Рис"]
        self._send("/add " + "\n".join(items))
        self._send("/family_shopping home")
        boundary = len(self.calls)
        with patch(
            "compadre_assistant.presentation.vk.bot._safe_send_vk_message",
            partial(_safe_send_vk_message, limit=100),
        ):
            self._menu_press("Покупки")
        sent = [params for method, params in self.calls[boundary:] if method == "messages.send"]
        self.assertGreater(len(sent), 1)
        self.assertTrue(all(len(part["message"].encode("utf-16-le")) // 2 <= 100 for part in sent))
        joined = "".join(part["message"] for part in sent)
        for position, item in enumerate(items, 1):
            self.assertIn(f"{position}. {item}", joined)
        self.assertTrue(all("keyboard" not in part for part in sent[:-1]))
        self.assertEqual(list(self._visible_menu()), ["Добавить", "Купить", "Удалить", "Назад", "Помощь"])
        self.assertIn("keyboard", sent[-1])

    def test_entire_bought_group_stays_on_last_logical_vk_page(self) -> None:
        """Большой купленный блок не добавляет страниц и сохраняет меню VK."""
        self._send("/family")
        self._send("/family_create")
        self._send("Дом")
        bought = _seed_long_bought(self.database, "vk", "201")
        first = self._single_reply(lambda: self._menu_press("Покупки"), "1/2")
        self.assertNotIn("Куплено", first["message"])
        boundary = len(self.calls)
        self._menu_press("Следующая страница")
        sent = [params for method, params in self.calls[boundary:] if method == "messages.send"]
        self.assertGreater(len(sent), 1)
        joined = "".join(part["message"] for part in sent)
        self.assertIn("Список покупок · 2/2\n\nНужно купить\n11. Нужный товар 11\n\nКуплено", joined)
        for position, name in enumerate(bought, 1):
            self.assertIn(f"{position}. {name}", joined)
        self.assertTrue(all("keyboard" not in part for part in sent[:-1]))
        self.assertIn("keyboard", sent[-1])
        menu = self._visible_menu()
        self.assertIn("Предыдущая страница", menu)
        self.assertNotIn("Следующая страница", menu)

    def test_paginated_selection_clear_and_text_command_use_vk_cmid(self) -> None:
        """Страницы и выбор длинных названий помещаются в клавиатуру одного сообщения."""
        self._send("/family")
        self._send("/family_create")
        self._send("Дом")
        self._menu_press("Покупки")
        self._send("/add " + "\n".join([">" * 110, *(f"Товар {number}" for number in range(2, 13))]))
        self._menu_press("Следующая страница")
        self.assertIn("11. Товар 11", self._latest_edit()["message"])
        self._menu_press("Купить")
        self.assertIn("3/3", self.sent_messages[self.last_cmid]["text"])
        self.assertIn("11. Товар 11", self._visible_menu())
        self._menu_press("Предыдущая страница")
        page = self._latest_edit()
        self.assertFalse(json.loads(page["keyboard"])["inline"])
        for n in range(5, 9):
            self.assertIn(f"{n}. Товар {n}", page["message"].splitlines())
            self.assertIn(f"{n}. Товар {n}", self._visible_menu())
        self.assertIn("Помощь", self._visible_menu())
        self._send("/buy 8")
        self.assertNotIn("8. Товар 8", self._latest_edit()["message"].splitlines())
        self._menu_press("Назад")
        self.assertIn("Куплено\n1. Товар 8", self.sent_messages[self.last_cmid]["text"])
        self._menu_press("Очистить купленное")
        self.assertNotIn("Очистить купленное", self._visible_menu())
        self._menu_press("Удалить")
        self._menu_press("Предыдущая страница")
        self._menu_press("Предыдущая страница")
        self.assertIn("1. " + ">" * 110, self._latest_edit()["message"].splitlines())
        self._menu_press("2. Товар 2")
        self.assertNotIn("2. Товар 2", self._latest_edit()["message"].splitlines())

    def test_all_back_paths_return_to_origin_before_leaving_shopping(self) -> None:
        """Кнопка и ручное действие возвращают на ту же страницу списка."""
        self._send("/family")
        self._send("/family_create")
        self._send("Дом")
        self._menu_press("Покупки")
        self._send("/add " + "\n".join(f"Товар {number}" for number in range(1, 13)))
        self._menu_press("Следующая страница")
        for typed in (False, True):
            with self.subTest(typed=typed):
                self._menu_press("Купить")
                self.assertIn("11. Товар 11", self.sent_messages[self.last_cmid]["text"].splitlines())
                help_reply = self._single_reply(lambda: self._send("/help"), "/buy 11")
                if typed:
                    back = next(line.split(" — ")[0] for line in help_reply["message"].splitlines()
                                if line.endswith(" — Назад"))
                    self._send(back)
                else:
                    self._menu_press("Назад")
                self.assertIn("Список покупок · 2/2", self.sent_messages[self.last_cmid]["text"])
        self._menu_press("Назад")
        self.assertIn("Семья «Дом»", self.sent_messages[self.last_cmid]["text"])

    def test_shopping_without_inline_keyboard_keeps_text_commands(self) -> None:
        """При отключённых кнопках пользователь проходит выбор из текста и справки."""
        with patch("compadre_assistant.presentation.vk.bot.VK_INLINE_ACTIONS_ENABLED", False):
            self._send("/family")
            self._send("/family_create")
            self._send("Дом")
            self._send("/family_shopping")
            self._single_reply(lambda: self._send("/add Хлеб\nМолоко"), "1. Хлеб\n2. Молоко")
            self._send("/buy")
            self.assertIn("2. Молоко", self.sent_messages[self.last_cmid]["text"].splitlines())
            self.assertFalse(self._visible_menu())
            self._single_reply(lambda: self._send("/help"), "/buy 2")
            self._send("/buy 2")
            self.assertIn("1. Хлеб", self._latest_edit()["message"].splitlines())
            self._send("/family_shopping back")
            self.assertIn("Куплено\n1. Молоко", self.sent_messages[self.last_cmid]["text"])

    def test_family_menu_and_pending_add_use_one_reply(self) -> None:
        """Карточка, участники, приглашение, покупки, подтверждение и отмена не дублируют ответы."""
        no_family = ["Создать семью", "Вступить по коду", "Выйти из режима", "Помощь"]
        home = ["Покупки", "Расходы", "Участники", "Пригласить", "Помощь", "Выйти из режима"]
        shopping = ["Добавить", "Назад", "Помощь"]
        self._single_reply(lambda: self._send("/family"), "Семья", labels=no_family)
        self._single_reply(lambda: self._menu_press("Создать семью"), "Пришли название семьи", labels=["Отмена", "Помощь"])
        self._single_reply(lambda: self._send("Дом"), "Семья «Дом»", labels=home)
        roster = self._single_reply(lambda: self._menu_press("Участники"), "Участники семьи «Дом»")
        self.assertFalse(json.loads(roster["keyboard"])["inline"])
        self.assertIn("Закрыть семью", self._visible_menu())
        self._menu_press("Назад")
        invitation = self._single_reply(lambda: self._menu_press("Пригласить"), "Приглашение в семью «Дом»")
        self.assertFalse(json.loads(invitation["keyboard"])["inline"])
        self.assertEqual(list(self._visible_menu()), ["Создать код", "Назад", "Помощь"])
        self._menu_press("Назад")
        self._single_reply(lambda: self._menu_press("Покупки"), "Список покупок пуст", labels=shopping)
        empty = self._single_reply(lambda: self._send("/buy"), "В «Нужно купить» пока ничего нет.")
        self.assertNotIn("/add", empty["message"])
        self.assertEqual(list(self._visible_menu()), ["Назад", "Помощь"])
        self._menu_press("Назад")
        self._single_reply(lambda: self._menu_press("Добавить"), "Напиши, что купить", labels=["Отмена", "Помощь"])
        self._single_reply(lambda: self._menu_press("Отмена"), "Ввод отменён", labels=shopping)
        self._single_reply(lambda: self._menu_press("Назад"), "Семья «Дом»", labels=home)
        confirmation = self._single_reply(lambda: self._send("/family_close"), "Подтверждение действует")
        self.assertFalse(json.loads(confirmation["keyboard"])["inline"])
        self.assertEqual(list(self._visible_menu()), ["Закрыть семью", "Отменить", "Помощь"])
        self._single_reply(lambda: self._menu_press("Отменить"), "Действие отменено")
        self._single_reply(lambda: self._menu_press("Выйти из режима"), "Режим этого чата завершён")
        self._single_reply(lambda: self._send("/family"), "Семья «Дом»", labels=home)

    def test_shopping_to_invitation_and_members_replaces_bottom_menu(self) -> None:
        """VK публикует содержательный экран и все его действия в единственном сообщении."""
        self._send("/family")
        self._send("/family_create")
        self._send("Дом")
        for command, title, inline_labels in (
            ("/family_invite", "Приглашение в семью «Дом»", ["Создать код", "Назад"]),
            ("/family_members", "Участники семьи «Дом»", ["1. Лена", "Закрыть семью", "Назад"]),
        ):
            with self.subTest(command=command):
                self._send("/family_shopping")
                self.assertEqual(list(self._visible_menu()), ["Добавить", "Назад", "Помощь"])
                previous = len(self.calls)
                self._send(command)
                sent = [params for method, params in self.calls[previous:] if method == "messages.send"]
                self.assertEqual(len(sent), 1)
                self.assertIn(title, sent[0]["message"])
                self.assertFalse(json.loads(sent[0]["keyboard"])["inline"])
                self.assertEqual(list(self._visible_menu()), [*inline_labels, "Помощь"])
                if command == "/family_invite":
                    self._single_reply(lambda: self._menu_press("Создать код"), "Код:")
                else:
                    self._single_reply(lambda: self._menu_press("1. Лена"), "Владелец семьи «Дом».")

    def test_join_retry_and_cancel_keep_the_same_waiting_input_path(self) -> None:
        """Отмена по кнопке VK завершает ввод кода и возвращает начальное меню семьи."""
        no_family = ["Создать семью", "Вступить по коду", "Выйти из режима", "Помощь"]
        self._single_reply(lambda: self._send("/family"), "Семья", labels=no_family)
        self._single_reply(lambda: self._menu_press("Вступить по коду"), "На ввод 10 минут", labels=["Отмена", "Помощь"])
        self._single_reply(lambda: self._send("недействительный код"), "Для отмены нажми")
        self.assertEqual(list(self._visible_menu()), ["Отмена", "Помощь"])
        self._single_reply(lambda: self._menu_press("Отмена"), "Ввод отменён", labels=no_family)
        self._single_reply(lambda: self._send("другой текст"), "Семья")

    def test_family_menu_help_and_typed_help_preserve_shopping_context(self) -> None:
        """Кнопка VK открывает справку из семьи, а ручная команда не отменяет выбор."""
        self._send("/family")
        no_family_help = self._single_reply(lambda: self._send("/help"), "Доступные команды этого экрана")
        self.assertNotIn("/add", no_family_help["message"])
        self.assertIn("Помощь", self._visible_menu())

        self._send("/family_create")
        self._send("Дом")
        home_menu = self._visible_menu()
        home_help = self._single_reply(lambda: self._menu_press("Помощь"), " — Покупки")
        self.assertNotIn("/add", home_help["message"])
        self.assertEqual(self._visible_menu(), home_menu)
        self._single_reply(lambda: self._send("/add Хлеб"), "Открой список")
        self._single_reply(lambda: self._menu_press("Покупки"), "Список покупок пуст")

        title = "длинное название " * 6
        added = self._single_reply(
            lambda: self._send("/add " + "\n".join(["Молоко", title, *(f"Товар {i}" for i in range(3, 12))])),
            "Список покупок · 1/2",
        )
        for duplicate in _SHOPPING_TEXT_DUPLICATES:
            self.assertNotIn(duplicate, added["message"])
        shopping_menu = self._visible_menu()
        self.assertEqual(list(shopping_menu), ["Добавить", "Купить", "Удалить", "Следующая страница", "Назад", "Помощь"])
        help_from_list = self._single_reply(lambda: self._send("/help"), "Доступные команды этого экрана")
        for label in shopping_menu:
            self.assertIn(" — " + label, help_from_list["message"])
        self.assertEqual(self._visible_menu(), shopping_menu)

        self._single_reply(lambda: self._menu_press("Купить"), "пришли номер товара")
        selection_cmid = self.last_cmid
        selection_menu = self._visible_menu()
        self._single_reply(lambda: self._send("/help"), "/buy 1")
        self.assertEqual(self._visible_menu(), selection_menu)
        self._send("1")
        edited = self._latest_edit()
        self.assertEqual(edited["cmid"], str(selection_cmid))
        self.assertNotIn("Молоко", edited["message"])
        final_page = self._single_reply(lambda: self._send("/family_shopping page 2"), "Куплено\n1. Молоко")
        for duplicate in _SHOPPING_TEXT_DUPLICATES:
            self.assertNotIn(duplicate, final_page["message"])
        self.assertIn("Очистить купленное", self._visible_menu())

    def test_marked_labels_are_exact_private_and_never_become_pending_input(self) -> None:
        """Меню принимает только точный актуальный ярлык и игнорирует команды из payload."""
        self._send("/family")
        self._send("/family_create")
        self._send("Дом")
        marker = '{"menu":true}'
        self._single_reply(lambda: self._send("Покупки", payload=marker, peer_id=2_000_000_001), "кнопка меню устарела")
        self._menu_press("Покупки")
        self._menu_press("Добавить")
        for label in ("Покупки", "Отмена ", "/exit"):
            self._single_reply(lambda: self._send(label, payload=marker), "кнопка меню устарела")
        self._send("Отмена", payload={"command": "/exit"})
        saved = self._single_reply(lambda: self._send("/family_shopping"), "1. Отмена")
        self.assertNotIn("Покупки\n", saved["message"])
        self.assertNotIn("2.", saved["message"])

    def test_back_and_expiry_invalidate_choice_without_changing_items(self) -> None:
        """Возврат и истечение срока исключают выбор товара прежней кнопкой."""
        self._send("/family")
        self._send("/family_create")
        self._send("Дом")
        self._menu_press("Покупки")
        now = [0.0]
        self.processor._response_actions = ResponseActionStore(ttl_seconds=10, clock=lambda: now[0])
        self._send("/add Хлеб\nМолоко")
        self._menu_press("Купить")
        first = json.loads(self._visible_menu()["1. Хлеб"])["token"]
        self._menu_press("Назад")
        self._notice(first, "Действие уже выбрано")
        self._menu_press("Удалить")
        delete = json.loads(self._visible_menu()["2. Молоко"])["token"]
        now[0] = 11
        self._single_reply(lambda: self._press(delete, None), "больше недоступна")
        self._send("/family_shopping")
        self.assertIn("1. Хлеб\n2. Молоко", self.sent_messages[self.last_cmid]["text"])

    def test_failed_replacement_and_restart_leave_items_available(self) -> None:
        """Сбой нового ответа и неизвестная после перезапуска кнопка сохраняют товары."""
        self._send("/family")
        self._send("/family_create")
        self._send("Дом")
        self._send("/family_shopping")
        self._send("/add Молоко\nХлеб")
        self._menu_press("Удалить")
        original_menu = self._visible_menu()
        stale = json.loads(original_menu["2. Хлеб"])["token"]
        self.confirm_sends = False
        self._single_reply(lambda: self._send("/add"), "Напиши, что купить")
        self.assertEqual(self._visible_menu(), original_menu)
        self.confirm_sends = True
        self.processor = self.enterContext(create_channel_message_processor(
            database_path=self.database, enabled_capabilities=("family",),
        ))
        before = len(self.calls)
        self._press(stale, None)
        replies = [params["message"] for method, params in self.calls[before:] if method == "messages.send"]
        self.assertTrue(any("больше недоступна" in text for text in replies))
        self._send("/family_shopping")
        self.assertIn("1. Молоко\n2. Хлеб", self.sent_messages[self.last_cmid]["text"])

    def test_expense_chart_retries_empty_photo_with_fresh_upload_url(self) -> None:
        """Пустая загрузка не попадает в save; успешная повторная идёт в ту же карточку."""
        cmid = self._open_month_with_chart_data()
        before = len(self.calls)
        photo = '[{"name":"Фото с \'кавычками\'"}]'
        upload_urls = iter(("https://upload.example/first", "https://upload.example/second"))

        def respond(request, *, timeout):
            result = self._fake_api(request, timeout=timeout)
            if request.full_url.endswith("/photos.getMessagesUploadServer"):
                return BytesIO(json.dumps({"response": {"upload_url": next(upload_urls)}}).encode())
            return result

        with (patch("compadre_assistant.presentation.vk.bot.urlopen", side_effect=respond),
              patch("compadre_assistant.presentation.vk.bot.httpx.post") as upload):
            upload.return_value.json.side_effect = [
                {"photo": "", "server": 1, "hash": "first"},
                {"photo": photo, "server": 2, "hash": "second"},
            ]
            self._menu_press("Диаграмма")

        self.assertEqual([call.args[0] for call in upload.call_args_list],
                         ["https://upload.example/first", "https://upload.example/second"])
        self.assertEqual(upload.call_args_list[0].kwargs["files"], upload.call_args_list[1].kwargs["files"])
        calls = self.calls[before:]
        self.assertEqual([method for method, _ in calls], [
            "messages.sendMessageEventAnswer", "photos.getMessagesUploadServer",
            "photos.getMessagesUploadServer", "photos.saveMessagesPhoto", "messages.edit",
        ])
        saved = calls[3][1]
        self.assertEqual((saved["photo"], saved["server"], saved["hash"]), (photo, "2", "second"))
        self.assertEqual(self.sent_messages[cmid]["attachment"], "photo-2_3_key")
        self._check_chart_menu()

    def test_expense_chart_uses_text_fallback_after_two_empty_uploads(self) -> None:
        """Повтор ограничен, суммы и меню доступны после исчерпания попыток."""
        cmid = self._open_month_with_chart_data()
        before = len(self.calls)
        with (patch("compadre_assistant.presentation.vk.bot.httpx.post") as upload,
              self.assertLogs(self.logger, level="WARNING")):
            upload.return_value.json.side_effect = [
                {"photo": "", "server": 1, "hash": "first"},
                {"photo": "[]", "server": 2, "hash": "second"},
            ]
            self._menu_press("Диаграмма")
        self.assertEqual([method for method, _ in self.calls[before:]], [
            "messages.sendMessageEventAnswer", "photos.getMessagesUploadServer",
            "photos.getMessagesUploadServer", "messages.edit",
        ])
        self.assertEqual(upload.call_count, 2)
        self.assertEqual(self._latest_edit()["cmid"], str(cmid))
        self.assertEqual(self._latest_edit()["attachment"], "")
        self.assertIn("Всего 100 ₽", self.sent_messages[cmid]["text"])
        self.assertIn("Изображение не удалось доставить.", self.sent_messages[cmid]["text"])
        self._check_chart_menu()
