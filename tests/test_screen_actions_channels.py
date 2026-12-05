"""Один владелец экрана проходит настоящие входы и обе проекции каналов."""

import asyncio
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from itertools import count
import json
import logging
import re
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock, patch

import aiogram

from tests.ask_memory_helpers import MemoryAskRepository
from compadre_assistant.bootstrap import ChannelMessageProcessor, create_channel_message_processor, create_user_identity_service
from compadre_assistant.capabilities.family.bootstrap import create_family_capability
from compadre_assistant.capabilities.ai.domain.errors import AiModelError
from compadre_assistant.capabilities.ai.domain.ocr import OcrResult
from compadre_assistant.capabilities.ai.domain.use_cases.extract_image_text import ExtractImageText
from compadre_assistant.capabilities.ai.data.sqlite_memory import SQLiteAskMemoryRepository
from compadre_assistant.capabilities.ai.domain.use_cases.ask_question import AskQuestion
from compadre_assistant.capabilities.ai.presentation.handler import AiCapability
from compadre_assistant.capabilities.admin.domain.cost_report import CostSourceError, CostStatistics, GetGatewayCostReport
from compadre_assistant.capabilities.admin.presentation.handler import AdminCapability
from compadre_assistant.capabilities.obsidian.data.configuration.config import ObsidianConfig
from compadre_assistant.capabilities.obsidian.domain.pending import PendingOrigin
from compadre_assistant.capabilities.obsidian.domain.reviews.confirmation import ObsidianConfirmationResult, ObsidianConfirmationStatus
from compadre_assistant.capabilities.obsidian.domain.vaults.github_models import GitHubGatewayError
from compadre_assistant.capabilities.obsidian.domain.vaults.vault_selection import GitHubAccountNotConnectedError, VaultSelectionStatus
from compadre_assistant.capabilities.obsidian.presentation.processing import ObsidianMessageHandler
from compadre_assistant.core.data.sqlite.capability_preference_repository import SQLiteUserCapabilityPreferenceRepository
from compadre_assistant.core.data.sqlite.connection import connect_database
from compadre_assistant.core.data.sqlite.migration_runner import apply_migrations
from compadre_assistant.core.domain.capability_preferences import UserCapabilityPreference
from compadre_assistant.core.domain.users.entities import IncomingIdentity
from compadre_assistant.core.presentation.incoming.action_contracts import (
    ActionPurpose, ActionScope, ScreenDestination, SectionMenuDelivery,
)
from compadre_assistant.core.presentation.incoming.events import ReplyAddress
from compadre_assistant.core.presentation.incoming.menu import HELP_SECTION_ACTION
from compadre_assistant.core.presentation.incoming.ports import (
    CapabilityCommand, CapabilityHelp, CapabilityResult, ConfirmationQueryResult, HelpSection,
    IncomingResponse, PendingConfirmationQueryPort, ReplyAction, ResponseView, SectionActionsQueryPort,
)
from compadre_assistant.core.presentation.message_content import text_content
from compadre_assistant.presentation.telegram.bot import (
    _create_telegram_menu_update_handler, _register_handlers, _send_telegram_notification,
)
from compadre_assistant.presentation.vk.bot import VkBotError, _create_vk_menu_update_handler, _handle_update, _send_vk_notification
from tests.test_incoming_boundary import FakeCapability
from tests.test_telegram_bot import FakeAiogram
from tests.test_vk_screen_actions import ProjectionClient
from tests.test_process_incoming_message import (
    FakeArticleUrlUseCase, FakeAnalysisUseCase, FakeVaultSelectionManager, FakeVaultSyncManager,
    FakeGitHubConnectionStarter, _test_vault, _proposal,
)


class NeutralScreenCapability(FakeCapability, SectionActionsQueryPort, PendingConfirmationQueryPort):
    """Описывает меню, страницы и выбор без ветвлений по названиям каналов."""

    def __init__(self):
        """Регистрирует команды и отдельные снимки доставленного выбора."""
        super().__init__("screens", "/screens")
        self._descriptor = replace(self.descriptor, help=CapabilityHelp((HelpSection(
            "Примеры", tuple(CapabilityCommand(command, (), "тестовый шаг")
                             for command in ("/objects", "/page", "/pick", "/menu", "/note")),
        ),)))
        self.items = [(f"id-{number}", f"Объект {number}") for number in range(1, 10)]
        self.delivered = {}
        self.selected = []
        self.pages = []
        self.section = (ReplyAction("Открыть выбор", "/objects", scope=ActionScope.SECTION),
                        ReplyAction("Показать текст", "/note", scope=ActionScope.SECTION), HELP_SECTION_ACTION)

    def section_actions(self, app_user, address, mode_revision, pending):
        """Возвращает тот же неизменяемый набор, что основной экран."""
        return self.section

    def list_pending_confirmations(self, context, origin):
        """Подтверждает отсутствие адресных подтверждений в тестовом сценарии."""
        return ConfirmationQueryResult("complete")

    def enter(self, context, event, arguments):
        """Открывает меню после штатного допуска ядром."""
        return self._menu()

    def _menu(self):
        """Собирает основной экран из единого описания раздела."""
        return CapabilityResult(IncomingResponse(
            text_content("Раздел примеров. Выбор: /objects. Текст: /note."),
            suggested_actions=self.section, close_managed_views=True,
        ))

    def handle(self, context, event):
        """Обрабатывает ручную команду, кнопку или номер одним маршрутом."""
        key = (context.app_user.id, event.reply_address, context.mode_revision)
        command, _, argument = event.text.partition(" ")
        if command == "/pick" and isinstance(event.action_target, str):
            argument = event.action_target
        if command == "/menu":
            return self._menu()
        if command == "/note":
            return CapabilityResult(IncomingResponse(text_content("Обычный результат без действий.")))
        if command in {"/objects", "/page"}:
            capacity = context.action_layout.selection_capacity(reserved_rows=2, reserved_buttons=2)
            size = min(6, capacity) if capacity else 6
            page = max(1, min(int(argument or "1"), (len(self.items) + size - 1) // size or 1))
            start = (page - 1) * size
            shown = tuple((index + 1, *item) for index, item in enumerate(self.items) if start <= index < start + size)
            self.pages.append((event.reply_address, page, size, shown))
            actions = [ReplyAction(f"{number}. {label}", f"/pick {identifier}", row=row,
                                   purpose=ActionPurpose.SELECTION)
                       for row, (number, identifier, label) in enumerate(shown)]
            if start + size < len(self.items):
                actions.append(ReplyAction("Дальше", f"/page {page + 1}", row=len(shown),
                                           purpose=ActionPurpose.NAVIGATION,
                                           destination=ScreenDestination("objects", page + 1)))
            actions.append(ReplyAction("Назад", "/menu", row=len(shown) + 1,
                                       purpose=ActionPurpose.NAVIGATION, destination=ScreenDestination("menu")))
            content = "\n".join(f"{number}. {label}" for number, _, label in shown)
            content += "\nВведи номер из этой страницы. Вернуться: /menu."
            return CapabilityResult(IncomingResponse(
                text_content(content), suggested_actions=(*actions, HELP_SECTION_ACTION),
                view=ResponseView("objects", update=command == "/page",
                                  unavailable=text_content("Открой /objects заново."),
                                  on_delivered=lambda: self.delivered.__setitem__(key, shown), cleanup_previous=True),
                command_menu_delivery=SectionMenuDelivery.PRESERVE,
            ))
        if command.isdecimal():
            number = int(command)
            shown = self.delivered.get(key, ())
            match = next((identifier for visible, identifier, _ in shown if visible == number), None)
            if match is None or number > len(self.items) or self.items[number - 1][0] != match:
                return CapabilityResult(IncomingResponse(text_content("Список изменился. Открой /objects.")))
            argument = match
        elif command != "/pick":
            return CapabilityResult(IncomingResponse(text_content("Открой /objects.")))
        if argument not in {identifier for identifier, _ in self.items}:
            return CapabilityResult(IncomingResponse(text_content("Объект недоступен. Открой /objects.")))
        self.selected.append((event.reply_address, argument))
        self.items = [item for item in self.items if item[0] != argument]
        self.delivered.pop(key, None)
        return CapabilityResult(IncomingResponse(text_content(f"Выбран {argument}. Открыть /objects."),
                                                 close_managed_views=True))


class ObservedVkClient(ProjectionClient):
    """Сохраняет фактический текст send/edit по ID сообщения."""

    def __init__(self):
        """Готовит журнал текста для сравнения обоих каналов."""
        super().__init__()
        self.texts = {}
        self.peer_ids = {}
        self.notices = []
        self.operations = []

    def answer_message_event(self, *, event_id, user_id, peer_id, notice=None):
        """Запоминает единственный ответ канала и текст подсказки."""
        super().answer_message_event(event_id=event_id, user_id=user_id, peer_id=peer_id)
        self.notices.append(notice)
        self.operations.append("ack")

    def send_message(self, **kwargs):
        """Запоминает текст подтверждённой публикации."""
        self.operations.append("send")
        message_id = super().send_message(**kwargs)
        self.texts[message_id] = kwargs["text"]
        self.peer_ids[message_id] = kwargs["peer_id"]
        return message_id

    def edit_message(self, **kwargs):
        """Запоминает текст подтверждённого редактирования."""
        self.operations.append("edit")
        super().edit_message(**kwargs)
        self.texts[kwargs["conversation_message_id"]] = kwargs["text"]
        self.peer_ids[kwargs["conversation_message_id"]] = kwargs["peer_id"]


class ScreenActionsChannelsTest(unittest.IsolatedAsyncioTestCase):
    """Проверяет одинаковый сценарий через Telegram SDK и VK Long Poll."""

    async def asyncSetUp(self):
        """Создаёт два независимых чата на актуальной временной схеме."""
        self.path = Path(self.enterContext(TemporaryDirectory(prefix="screen-actions-channels-"))) / "app.db"
        with connect_database(self.path) as connection:
            apply_migrations(connection)
            service = create_user_identity_service(connection)
            for channel in ("telegram", "vk"):
                for chat in ("1001", "1002"):
                    service.register_with_name(IncomingIdentity(channel, chat, chat), display_name="Тест")
        self.owner = NeutralScreenCapability()
        self.open_channels({"telegram": "https://t.me/example_chat_bot", "vk": "https://vk.com/write-731"})

    def open_channels(self, dialogs, *, capabilities=None, profile_access=None, processors=None):
        """Подключает два локальных клиента к процессору с публичными адресами установки."""
        if processors is None:
            self.processor = ChannelMessageProcessor(database_path=self.path, capabilities=capabilities or (self.owner,),
                                                    messenger_dialogs=dialogs, profile_access=profile_access)
            self.addCleanup(self.processor.close_deferred_actions)
            telegram_processor = self.processor
        else:
            telegram_processor, self.processor = processors
        self.logger = logging.getLogger("test.screen-actions.channels")
        self.ids = count(42)
        self.clicks = count(1)
        self.telegram = []
        self.telegram_operations = []
        self.telegram_cleared = []
        self.menus = []

        async def send(**kwargs):
            self.telegram_operations.append("send")
            message_id = next(self.ids)
            self.telegram.append((message_id, kwargs))
            return SimpleNamespace(message_id=message_id)

        async def edit(**kwargs):
            self.telegram_operations.append("edit")
            self.telegram.append((kwargs["message_id"], kwargs))
            return SimpleNamespace(message_id=kwargs["message_id"])

        async def clear(**kwargs):
            self.telegram_cleared.append(kwargs["message_id"])

        async def acknowledge(**_kwargs):
            self.telegram_operations.append("ack")

        self.bot = SimpleNamespace(send_message=AsyncMock(side_effect=send),
                                   edit_message_text=AsyncMock(side_effect=edit),
                                   set_my_commands=AsyncMock(return_value=True),
                                   edit_message_reply_markup=AsyncMock(side_effect=clear))
        self.telegram_acknowledge = acknowledge
        publish = _create_telegram_menu_update_handler(self.bot, loop=asyncio.get_running_loop(),
                                                       aiogram=aiogram, logger=self.logger)

        def menu_update(update):
            accepted = publish(update)
            if accepted:
                self.menus.append(update)
            return accepted

        sdk = FakeAiogram()
        _register_handlers(sdk.dispatcher, sdk, incoming_message_processor=telegram_processor,
                           logger=self.logger, menu_update_handler=menu_update)
        self.router = sdk.dispatcher.included_router
        self.vk = ObservedVkClient()
        self.vk_menu = _create_vk_menu_update_handler(self.vk, logger=self.logger)

    async def send(self, channel, text, *, chat="1001", menu=False, author=None, message_id=None):
        """Передаёт сообщение реальному входному обработчику нужного канала."""
        message_id = next(self.ids) if message_id is None else message_id
        author = author or chat
        if channel == "telegram":
            async def answer(value, **kwargs):
                return await self.bot.send_message(chat_id=int(chat), text=value, **kwargs)

            await self.router.handler(SimpleNamespace(
                chat=SimpleNamespace(id=int(chat)), from_user=SimpleNamespace(id=int(author)),
                message_id=message_id, text=text, bot=self.bot, answer=answer,
            ))
        else:
            _handle_update({"type": "message_new", "object": {"message": {
                "peer_id": int(chat), "from_id": int(author), "id": message_id, "text": text,
                "payload": '{"menu":true}' if menu else None,
            }}}, incoming_message_processor=self.processor, client=self.vk, logger=self.logger,
                menu_update_handler=self.vk_menu)

    async def press(self, channel, token, message_id, *, chat="1001", author=None, event_id=None):
        """Передаёт callback с независимыми адресом и ID исходного сообщения."""
        author = author or chat
        event_id = event_id or str(next(self.clicks))
        if channel == "telegram":
            callback = SimpleNamespace(
                id=event_id, data=token, from_user=SimpleNamespace(id=int(author)),
                message=SimpleNamespace(chat=SimpleNamespace(id=int(chat)), message_id=message_id),
                bot=self.bot, answer=AsyncMock(side_effect=self.telegram_acknowledge),
            )
            await self.router.callback_handler(callback)
            return [call.kwargs.get("text") for call in callback.answer.await_args_list]
        else:
            before = len(self.vk.notices)
            _handle_update({"type": "message_event", "object": {
                "peer_id": int(chat), "user_id": int(author), "event_id": event_id,
                "conversation_message_id": message_id, "payload": {"token": token},
            }}, incoming_message_processor=self.processor, client=self.vk, logger=self.logger,
                menu_update_handler=self.vk_menu)
            return self.vk.notices[before:]

    def last(self, channel):
        """Возвращает последний текст, inline-кнопки и ID для сравнения каналов."""
        if channel == "telegram":
            message_id, kwargs = self.telegram[-1]
            keyboard = kwargs.get("reply_markup")
            actions = [(button.text, button.callback_data or button.url)
                       for row in keyboard.inline_keyboard for button in row] if keyboard else []
            return kwargs["text"], actions, message_id
        event = next(item for item in reversed(self.vk.events) if item[0] in {"send", "edit"})
        text = self.vk.texts[event[1]]
        keyboard = event[2]
        actions = ([(button["action"]["label"], button["action"].get("link") or json.loads(button["action"]["payload"])["token"])
                    for row in keyboard["buttons"] for button in row]
                   if keyboard is not None and keyboard["inline"] else [])
        return text, actions, event[1]

    def bottom(self, chat=None):
        """Читает последнюю доставленную нижнюю клавиатуру VK."""
        keyboard = next(k for _, message_id, k in reversed(self.vk.events)
                        if k and not k["inline"] and (chat is None or str(self.vk.peer_ids[message_id]) == chat))
        return {button["action"]["label"]: button["action"] for row in keyboard["buttons"] for button in row}

    async def choose_section(self, channel, label, chat, *, author=None):
        """Нажимает реально показанное действие раздела по правилам канала."""
        if channel == "vk":
            action = self.bottom(chat)[label]
            if action["type"] == "callback":
                await self.press(channel, json.loads(action["payload"])["token"], 0, chat=chat, author=author)
            else:
                await self.send(channel, label, chat=chat, menu=True, author=author)
        else:
            # Справка оставляет клавиатуру на исходном сообщении.
            message_id, kwargs = next((mid, kw) for mid, kw in reversed(self.telegram)
                                      if kw.get("reply_markup") and mid not in self.telegram_cleared
                                      and str(kw.get("chat_id")) == chat)
            actions = {b.text: b.callback_data for row in kwargs["reply_markup"].inline_keyboard for b in row}
            await self.press(channel, actions[label], message_id, chat=chat, author=author)

    def inline_action(self, channel, label):
        """Читает кнопку на последнем ответе с inline-клавиатурой в канале."""
        if channel == "telegram":
            _, actions, message_id = self.last(channel)
            return dict(actions)[label], message_id
        _, message_id, keyboard = next(event for event in reversed(self.vk.events)
                                       if event[2] and any(b["action"]["label"] == label
                                                           for row in event[2]["buttons"] for b in row))
        actions = {button["action"]["label"]: button["action"] for row in keyboard["buttons"] for button in row}
        action = actions[label]
        return action.get("link") or json.loads(action["payload"])["token"], message_id if keyboard["inline"] else 0

    async def test_admin_timezone_help_retry_cancel_expiry_and_access_in_both_channels(self):
        """Отчёт проходит ввод IANA, справку и возврат с повторной проверкой допуска."""
        for channel in ("telegram", "vk"):
            with self.subTest(channel=channel):
                with connect_database(self.path) as connection:
                    owner = create_user_identity_service(connection).find_known_private_chat(channel, "1001")[0]
                allowed = {owner.id}
                reader = Mock()
                reader.read_period.return_value = CostStatistics(Decimal("0.10"))
                reader.read_request_count.return_value = 2
                report = GetGatewayCostReport(reader, currency="RUB", count_reader=reader,
                                              clock=lambda: datetime(2026, 1, 2, 18, tzinfo=UTC))
                self.open_channels({}, capabilities=(AdminCapability(report),), profile_access={"admin": allowed.__contains__})
                now = datetime.now(UTC)
                self.processor._pending_inputs._clock = lambda: now
                address = ReplyAddress(channel, "1001")

                async def choose(label):
                    await self.choose_section(channel, label, "1001")

                def report_text():
                    """Находит отчёт перед техническим сообщением обновления нижнего меню VK."""
                    values = list(self.vk.texts.values()) if channel == "vk" else [entry[1]["text"] for entry in self.telegram]
                    return next(text for text in reversed(values) if "Расходы ИИ по статистике" in text)

                def latest_text():
                    """Читает содержательный ответ перед уведомлением нижнего меню."""
                    values = list(self.vk.texts.values()) if channel == "vk" else [entry[1]["text"] for entry in self.telegram]
                    return next(text for text in reversed(values) if text not in {"Что сделать дальше?", "Выбери действие."})

                await self.send(channel, "/start")
                await choose("Администрирование")
                self.assertNotRegex(latest_text(), r"/(?:admin|llm_costs|llm_timezone|exit)\b")
                await choose("Показать расходы ИИ")
                await self.press(channel, *self.inline_action(channel, "Текущий месяц"))
                self.assertNotIn("Сегодня —", report_text())
                await choose("Часовой пояс")
                pending = self.processor._pending_inputs.get(address)
                self.assertEqual(pending.external_user_id, "1001")
                await choose("Помощь")
                help_text = latest_text()
                self.assertIn("/llm_timezone", help_text)
                self.assertNotIn("/llm_costs", help_text)
                await self.send(channel, "/help")
                self.assertEqual(help_text, latest_text())
                self.assertIs(pending, self.processor._pending_inputs.get(address))
                reader.reset_mock()
                for value in ("неизвестно", "Europe/Moscow DAY", " "):
                    await self.send(channel, value)
                    self.assertIn("Ожидание продолжается", latest_text())
                    self.assertNotIn("/llm_", latest_text())
                    self.assertIs(pending, self.processor._pending_inputs.get(address))
                reader.read_period.assert_not_called()
                await self.send(channel, "Europe/Moscow")
                self.assertIsNone(self.processor._pending_inputs.get(address))
                self.assertIn("Europe/Moscow", report_text())
                self.assertNotIn("Сегодня —", report_text())
                self.assertEqual(reader.read_period.call_count, 1)
                monthly_report = report_text()
                await choose("Часовой пояс")
                reader.reset_mock()
                await choose("Отмена")
                self.assertEqual(latest_text(), monthly_report)
                reader.read_period.assert_not_called()
                reader.read_request_count.assert_not_called()
                await choose("Назад")
                self.assertIn("Сегодня —", report_text())
                self.assertIn("Europe/Moscow", report_text())
                summary_report = report_text()
                labels = set(self.bottom("1001") if channel == "vk" else dict(self.last(channel)[1]))
                self.assertEqual(labels, {"Сегодня", "Текущий месяц", "Текущий год", "Часовой пояс", "Назад", "Помощь"})
                reader.reset_mock()
                await choose("Назад")
                self.assertIn("Меню администрирования", latest_text())
                reader.read_period.assert_not_called()
                await choose("Показать расходы ИИ")
                self.assertEqual(report_text(), summary_report)
                await self.send(channel, "/admin_menu")
                self.assertIn("Меню администрирования", latest_text())
                await choose("Показать расходы ИИ")
                await choose("Часовой пояс")
                reader.reset_mock()
                await choose("Отмена")
                self.assertIsNone(self.processor._pending_inputs.get(address))
                self.assertEqual(latest_text(), summary_report)
                reader.read_period.assert_not_called()
                reader.read_request_count.assert_not_called()
                await choose("Часовой пояс")
                pending = self.processor._pending_inputs.get(address)
                now = pending.expires_at + timedelta(seconds=1)
                reader.reset_mock()
                await self.send(channel, "Asia/Tokyo")
                self.assertIn("Срок ожидания ввода истёк", latest_text())
                reader.read_period.assert_not_called()
                if channel == "telegram":
                    await self.press(channel, *self.inline_action(channel, "Начать заново"))
                else:
                    await choose("Часовой пояс")
                self.assertNotEqual(pending.request_id, self.processor._pending_inputs.get(address).request_id)
                await self.send(channel, "Asia/Tokyo")
                self.assertIn("Asia/Tokyo", report_text())
                self.assertIn("Сегодня —", report_text())
                await choose("Часовой пояс")
                reader.reset_mock()
                allowed.clear()
                await self.send(channel, "/cancel")
                self.assertNotIn("Timeweb", latest_text())
                reader.read_period.assert_not_called()
                allowed.add(owner.id)
                await self.send(channel, "/admin")
                await choose("Часовой пояс")
                allowed.clear()
                await self.send(channel, "Europe/Moscow")
                self.assertIsNone(self.processor._pending_inputs.get(address))
                self.assertIn("нет доступа", latest_text())
                reader.read_period.assert_not_called()
                for command in ("/admin", "/llm_timezone", "/llm_costs"):
                    await self.send(channel, command, chat="1002")
                    self.assertIn("нет доступа", latest_text())
                await self.send(channel, "/help", chat="1002")
                self.assertNotIn("/llm_timezone", latest_text())
                allowed.add(owner.id)
                group = "-1001" if channel == "telegram" else "2000000101"
                for command in ("/admin", "/llm_timezone", "/llm_costs"):
                    await self.send(channel, command, chat=group, author="1001")
                    self.assertIn("Открой личный чат", latest_text())
                self.assertIsNone(self.processor._pending_inputs.get(ReplyAddress(channel, group)))
                reader.read_period.assert_not_called()

    async def test_ai_and_admin_typed_arguments_with_keyboards_hidden(self):
        """Без клавиатуры справка даёт синтаксис вопроса, период и пояс доставленного отчёта."""
        from html import unescape

        for channel, flag in (("telegram", "TELEGRAM_INLINE_ACTIONS_ENABLED"), ("vk", "VK_INLINE_ACTIONS_ENABLED")):
            with self.subTest(channel=channel), patch(f"compadre_assistant.presentation.{channel}.bot.{flag}", False):
                model = Mock()
                model.answer.return_value = "Ответ с /ask в тексте"
                reader = Mock()
                reader.read_period.return_value = CostStatistics(Decimal("3.50"))
                report = GetGatewayCostReport(reader, currency="RUB", clock=lambda: datetime(2026, 1, 2, tzinfo=UTC))
                self.open_channels({}, capabilities=(AiCapability(AskQuestion(model=model, memory=MemoryAskRepository()), Mock()),
                                                     AdminCapability(report)), profile_access={"admin": lambda _: True})
                await self.send(channel, "/ai")
                await self.send(channel, "/help")
                self.assertIn("/ask <question>", unescape(self.last(channel)[0]))
                await self.send(channel, "/ask Где чек?")
                async with asyncio.timeout(5):
                    while "Ответ с /ask в тексте" not in self.last(channel)[0]:
                        await asyncio.sleep(0.01)
                self.assertEqual(model.answer.call_args.kwargs["question"], "Где чек?")
                await self.send(channel, "/admin")
                await self.send(channel, "/help")
                self.assertIn("/llm_costs <DAY|MONTH|YEAR> <timezone>", unescape(self.last(channel)[0]))
                await self.send(channel, "/llm_costs MONTH Europe/Moscow")
                self.assertIn("Текущий месяц", self.last(channel)[0])
                await self.send(channel, "/help")
                self.assertIn("/llm_costs YEAR Europe/Moscow", self.last(channel)[0])
                await self.send(channel, "/llm_costs YEAR Europe/Moscow")
                self.assertIn("Текущий год", self.last(channel)[0])
                self.assertNotIn("Текущий месяц —", self.last(channel)[0])

    async def test_admin_report_failure_and_unconfigured_source_keep_navigation(self):
        """Отмена из меню и после ошибки источника даёт один ответ с меню без запроса статистики."""
        for channel in ("telegram", "vk"):
            for configured in (True, False):
                with self.subTest(channel=channel, configured=configured):
                    reader = Mock()
                    reader.read_period.side_effect = CostSourceError("private-detail")
                    report = Mock(wraps=GetGatewayCostReport(
                        reader if configured else None, currency="RUB" if configured else None,
                        clock=lambda: datetime(2026, 1, 2, 20, tzinfo=UTC),
                    ))
                    self.open_channels({}, capabilities=(AdminCapability(report),), profile_access={"admin": lambda _: True})
                    await self.send(channel, "/admin")

                    async def check_cancel(expected_labels):
                        """Проверяет фактические отправки и кнопки, принятые адаптером."""
                        await self.choose_section(channel, "Часовой пояс", "1001")
                        self.assertIn("Europe/Moscow", self.last(channel)[0])
                        report.execute.reset_mock()
                        if channel == "telegram":
                            before = len(self.telegram)
                        else:
                            before = len(self.vk.events)
                        await self.choose_section(channel, "Отмена", "1001")
                        if channel == "telegram":
                            sent = [kwargs["text"] for _, kwargs in self.telegram[before:]]
                            labels = {label for label, _ in self.last(channel)[1]}
                        else:
                            sent = [self.vk.texts[message_id] for kind, message_id, _ in self.vk.events[before:]
                                    if kind == "send"]
                            labels = set(self.bottom("1001"))
                            self.assertEqual(self.last(channel)[1], [])
                        self.assertEqual(sent, ["Ввод отменён."])
                        self.assertEqual(labels, expected_labels)
                        self.assertIsNone(self.processor._pending_inputs.get(ReplyAddress(channel, "1001")))
                        report.execute.assert_not_called()

                    await check_cancel({"Показать расходы ИИ", "Часовой пояс", "Помощь", "Выйти из режима"})
                    await self.choose_section(channel, "Показать расходы ИИ", "1001")
                    status = "временно недоступна" if configured else "не настроена"
                    self.assertIn(status, self.last(channel)[0])
                    self.assertNotIn("/llm_", self.last(channel)[0])
                    self.assertNotIn("private-detail", self.last(channel)[0])
                    await check_cancel({"Назад", "Часовой пояс", "Помощь"})
                    await self.choose_section(channel, "Помощь", "1001")
                    self.assertIn("/admin_menu", self.last(channel)[0])

    def enable_obsidian(self, channel):
        """Включает тестовую возможность для обоих зарегистрированных профилей."""
        with connect_database(self.path) as connection:
            service = create_user_identity_service(connection)
            users = [service.resolve_without_touch(IncomingIdentity(channel, chat, chat)) for chat in ("1001", "1002")]
            for user in users:
                SQLiteUserCapabilityPreferenceRepository(connection).upsert(UserCapabilityPreference(user.id, "obsidian", True))
        return users[0]

    async def test_obsidian_vault_article_and_reanalysis_actions_in_both_channels(self):
        """Хранилище и статьи продолжаются кнопками в личном чате и группе."""
        for channel, chat in (("telegram", "1001"), ("vk", "1001"),
                              ("telegram", "-1001"), ("vk", "2000000101")):
            with self.subTest(channel=channel, chat=chat):
                user = self.enable_obsidian(channel)
                selection, sync = FakeVaultSelectionManager(), FakeVaultSyncManager()
                articles, analysis = FakeArticleUrlUseCase(), FakeAnalysisUseCase()
                confirmations = Mock()
                confirmations.list_pending.return_value = ()
                confirmations.get_active_for_article.return_value = None
                handler = ObsidianMessageHandler(
                    article_url_use_case=articles, article_analysis_use_case=analysis,
                    vault_selection_manager=selection, vault_sync_manager=sync,
                    obsidian_confirmation_service=confirmations, github_connection_starter=FakeGitHubConnectionStarter(),
                )
                self.open_channels({}, capabilities=(handler,))
                private = chat == "1001"

                async def choose(label):
                    if private or channel == "telegram":
                        await self.choose_section(channel, label, chat, author="1001")
                    else:
                        await self.press(channel, *self.inline_action(channel, label), chat=chat, author="1001")

                async def send(text):
                    await self.send(channel, text, chat=chat, author="1001")

                await send("/start")
                await choose("Статьи в Obsidian")
                await choose("Помощь")
                self.assertNotIn("/vault_sync", self.last(channel)[0])
                await send("https://github.com/owner/repository vault/path")
                self.assertEqual(selection.calls[-1], (user.id, "https://github.com/owner/repository", "vault/path"))
                self.assertNotIn("/vault", self.last(channel)[0])
                await choose("Проверить состояние")
                await choose("Помощь")
                self.assertIn("/vault_sync", self.last(channel)[0])
                await choose("Синхронизировать")
                sync.sync = Mock(side_effect=GitHubGatewayError("offline"))
                await choose("Синхронизировать")
                self.assertIn("Не удалось", self.last(channel)[0])
                self.assertNotIn("/vault_sync", self.last(channel)[0])
                sync.sync = FakeVaultSyncManager().sync
                await choose("Синхронизировать")
                await send("https://example.com/article скопированный пример /confirm yes")
                self.assertIn("Новый анализ", self.last(channel)[0])
                self.assertEqual(len(analysis.commands), 1)
                confirmations.confirm.assert_not_called()
                await choose("Повторить анализ")
                pending = self.processor._pending_inputs.get(ReplyAddress(channel, chat))
                self.assertEqual(pending.external_user_id, "1001")
                await choose("Помощь")
                help_text = self.last(channel)[0]
                self.assertIn("/reanalyze", help_text)
                self.assertNotIn("/vault_sync", help_text)
                await send("/help")
                self.assertEqual(help_text, self.last(channel)[0])
                self.assertIs(pending, self.processor._pending_inputs.get(ReplyAddress(channel, chat)))
                if not private:
                    for text in ("/obsidian", "/reanalyze", "7", "/cancel"):
                        await self.send(channel, text, chat=chat, author="1002")
                        self.assertIs(pending, self.processor._pending_inputs.get(ReplyAddress(channel, chat)))
                await send("не число")
                self.assertNotIn("/cancel", self.last(channel)[0])
                await send("7")
                self.assertEqual(len(analysis.commands), 2)
                selection.status = VaultSelectionStatus.REPLACEMENT_CONFIRMATION_REQUIRED
                select = selection.select

                def request_replacement(**kwargs):
                    """Возвращает созданное тестовым менеджером адресное ожидание."""
                    result = select(**kwargs)
                    return replace(result, confirmation=selection.get_pending(kwargs["app_user_id"], kwargs["origin"]))

                selection.select = request_replacement
                await send("https://github.com/owner/other")
                cancel_token, replacement_message = self.inline_action(channel, "Сохранить подключение")
                await choose("Помощь")
                self.assertIn("Подтвердить замену", self.last(channel)[0])
                self.assertNotIn("/confirm obsidian", self.last(channel)[0])
                await self.press(channel, cancel_token, replacement_message, chat=chat, author="1001")
                self.assertIn("Замена отменена", self.last(channel)[0])
                await send("https://github.com/owner/other")
                await self.press(channel, *self.inline_action(channel, "Подтвердить замену"), chat=chat, author="1001")
                self.assertIn("Хранилище заменено", self.last(channel)[0])
                await choose("Отключить хранилище")
                token, message_id = self.inline_action(channel, "Подтвердить отключение")
                if not private:
                    await self.press(channel, token, message_id, chat=chat, author="1002")
                    self.assertIsNotNone(selection.selected)
                await send("/help")
                self.assertIn("Подтвердить отключение", self.last(channel)[0])
                self.assertNotIn("/confirm obsidian", self.last(channel)[0])
                await self.press(channel, token, message_id, chat=chat, author="1001")
                self.assertIsNone(selection.selected)
                await choose("Помощь")
                self.assertNotIn("/reanalyze", self.last(channel)[0])

    async def test_obsidian_authorization_links_and_failed_snapshot_remain_recoverable(self):
        """Код GitHub и ссылки работают рядом со справкой, неполный список допускает перечитывание."""
        for channel, chat in (("telegram", "1001"), ("vk", "1001"),
                              ("telegram", "-1001"), ("vk", "2000000101")):
            with self.subTest(channel=channel, chat=chat):
                self.enable_obsidian(channel)
                starter = FakeGitHubConnectionStarter()
                selection = FakeVaultSelectionManager(error=GitHubAccountNotConnectedError())
                service = Mock()
                service.list_pending.side_effect = RuntimeError("temporarily unavailable")
                handler = ObsidianMessageHandler(article_url_use_case=FakeArticleUrlUseCase(),
                                                 vault_selection_manager=selection, github_connection_starter=starter,
                                                 obsidian_confirmation_service=service)
                self.open_channels({}, capabilities=(handler,))

                async def choose(label):
                    if chat == "1001" or channel == "telegram":
                        await self.choose_section(channel, label, chat, author="1001")
                    else:
                        await self.press(channel, *self.inline_action(channel, label), chat=chat, author="1001")

                with self.assertLogs("compadre_assistant", level="ERROR"):
                    await self.send(channel, "/start", chat=chat, author="1001")
                    await choose("Статьи в Obsidian")
                    await choose("Подтверждения")
                    self.assertIn("Не удалось получить полный список", self.last(channel)[0])
                    await choose("Подтверждения")
                    self.assertIn("Не удалось получить полный список", self.last(channel)[0])
                service.list_pending.side_effect = None
                service.list_pending.return_value = ()
                await self.send(channel, "https://github.com/owner/repository vault/path", chat=chat, author="1001")
                self.assertEqual(self.inline_action(channel, "Авторизовать GitHub")[0], "https://github.com/login/device")
                texts = "\n".join(self.vk.texts.values()) if channel == "vk" else self.last(channel)[0]
                self.assertIn("ABCD-EFGH", texts)
                self.assertNotIn("device-secret", texts)
                await choose("Помощь")
                self.assertNotIn("/vault_sync", self.last(channel)[0])

    async def test_obsidian_registered_owner_continues_input_on_open_connection(self):
        """Реальный реестр передаёт помощь и отложенный ручной ввод владельцу на валидном соединении."""
        user = self.enable_obsidian("vk")
        analysis = FakeAnalysisUseCase()
        selection = FakeVaultSelectionManager(selected=_test_vault(user.id))
        checked_connections = []

        def entry(connection, **_options):
            articles = FakeArticleUrlUseCase()
            saved = articles.get_saved_for_user

            def read_article(article_id, app_user_id):
                connection.execute("SELECT 1")
                checked_connections.append(connection)
                return saved(article_id, app_user_id)

            articles.get_saved_for_user = read_article
            return ObsidianMessageHandler(article_url_use_case=articles, article_analysis_use_case=analysis,
                                          vault_selection_manager=selection)

        processor = self.enterContext(create_channel_message_processor(database_path=self.path,
                                                                      obsidian_config=ObsidianConfig()))
        self.open_channels({}, processors=(processor, processor))
        with patch("compadre_assistant.capabilities.obsidian.bootstrap.create_obsidian_entry", side_effect=entry):
            await self.send("vk", "/obsidian")
            await self.send("vk", "/help")
            self.assertIn("/reanalyze", self.last("vk")[0])
            await self.send("vk", "/reanalyze")
            await self.send("vk", "/help")
            self.assertIn("/cancel", self.last("vk")[0])
            await self.send("vk", "7")
        self.assertEqual([command.article_id for command in analysis.commands], [7])
        self.assertGreaterEqual(len(set(checked_connections)), 2)

    async def test_obsidian_link_and_two_note_decisions_without_buttons(self):
        """Связывает ручную ссылку с текущим кодом, а ручное решение с выбранной заметкой."""
        from compadre_assistant.capabilities.obsidian.domain.reviews.entities import ObsidianProposalAction

        for channel, flag in (("telegram", "TELEGRAM_INLINE_ACTIONS_ENABLED"), ("vk", "VK_INLINE_ACTIONS_ENABLED")):
            with self.subTest(channel=channel), patch(f"compadre_assistant.presentation.{channel}.bot.{flag}", False):
                user = self.enable_obsidian(channel)
                starter = FakeGitHubConnectionStarter()
                start = starter.start
                current = []
                def begin(*args, **kwargs):
                    current.append(start(*args, **kwargs))
                    return current[-1]
                starter.start = Mock(side_effect=begin)
                starter.get_pending = lambda *_: current[-1] if current else None
                service = Mock()
                service.list_pending.return_value = ()
                handler = ObsidianMessageHandler(article_url_use_case=FakeArticleUrlUseCase(),
                    vault_selection_manager=FakeVaultSelectionManager(error=GitHubAccountNotConnectedError()),
                    github_connection_starter=starter, obsidian_confirmation_service=service)
                self.open_channels({}, capabilities=(handler,))
                await self.send(channel, "/obsidian")
                await self.send(channel, "https://github.com/owner/repository")
                self.assertIn("ABCD-EFGH", self.last(channel)[0])
                await self.send(channel, "/help")
                command = re.search(r"(/vault_status authorize)(?:</code>)? — Авторизовать GitHub", self.last(channel)[0])[1]
                await self.send(channel, command)
                self.assertIn("https://github.com/login/device", self.last(channel)[0])
                current.clear()
                await self.send(channel, command)
                self.assertIn("повтори запрос ссылки", self.last(channel)[0])
                self.assertNotIn("https://github.com/", self.last(channel)[0])
                await self.send(channel, "/help")
                self.assertNotIn("Авторизовать GitHub", self.last(channel)[0])
                starter.start.assert_called_once()

                first = replace(_proposal(), origin=PendingOrigin(channel, "1001"), app_user_id=user.id,
                                action=ObsidianProposalAction.UPDATE, target_path="Дом/Заметка.md",
                                target_blob_sha="previous", proposed_markdown="Обновлённый текст.")
                second = replace(first, id=93, article_id=17, version=4, target_path="Работа/Заметка.md")
                service.list_pending.return_value = (first, second)
                service.confirm.return_value = ObsidianConfirmationResult(ObsidianConfirmationStatus.APPLIED, second)
                await self.send(channel, "/confirm")
                self.assertIn("1. Обновить заметку «Дом/Заметка.md»", self.last(channel)[0])
                self.assertIn("2. Обновить заметку «Работа/Заметка.md»", self.last(channel)[0])
                await self.send(channel, "/help")
                help_text = self.last(channel)[0]
                self.assertNotIn("/confirm obsidian", help_text)
                self.assertIn("Работа/Заметка.md", help_text)
                choice = re.search(r"(/confirm yes 2)(?:</code>)? — 2\. Принять предложение", help_text)[1]
                await self.send(channel, choice, chat="1002")
                service.confirm.assert_not_called()
                await self.send(channel, choice)
                self.assertEqual(service.confirm.call_args.kwargs["proposal_id"], second.id)
                self.assertEqual(service.confirm.call_args.kwargs["version"], second.version)

    async def test_many_confirmations_keep_pages_and_exact_decisions_in_both_channels(self):
        """Проходит длинный список командами и кнопками, проверяя выбранный объект."""
        from compadre_assistant.capabilities.obsidian.domain.reviews.entities import ObsidianProposalAction

        for channel in ("vk", "telegram"):
            with self.subTest(channel=channel):
                user = self.enable_obsidian(channel)
                proposals = tuple(replace(_proposal(), id=n, article_id=n, app_user_id=user.id,
                    action=ObsidianProposalAction.UPDATE, origin=PendingOrigin(channel, "1001"),
                    target_path=f"Записи/Заметка-{n}.md", target_blob_sha="old", proposed_markdown="Обновление")
                    for n in range(1, 31))
                service = Mock()
                service.list_pending.return_value = proposals
                service.confirm.return_value = ObsidianConfirmationResult(ObsidianConfirmationStatus.APPLIED, proposals[-1])
                handler = ObsidianMessageHandler(article_url_use_case=FakeArticleUrlUseCase(),
                                                  vault_selection_manager=FakeVaultSelectionManager(),
                                                  obsidian_confirmation_service=service)
                self.open_channels({}, capabilities=(handler,))
                await self.send(channel, "/obsidian")
                await self.choose_section(channel, "Подтверждения", "1001")
                seen = []
                page = 1
                while True:
                    content, inline, _ = self.last(channel)
                    labels = list(self.bottom()) if channel == "vk" else [label for label, _ in inline]
                    self.assertIn(f"Страница {page} из ", content)
                    numbers = [int(n) for n in re.findall(r"Заметка-(\d+)\.md", content)]
                    self.assertTrue(numbers)
                    self.assertIn("Помощь", labels)
                    if page == 1:
                        self.assertNotIn("Ранее", labels)
                    await self.send(channel, "/help")
                    help_text = self.last(channel)[0]
                    for n in numbers:
                        self.assertIn(f"{n}. Принять предложение", help_text)
                        self.assertTrue(any(label.startswith(f"{n}. Принять предложение") for label in labels))
                    seen.extend(numbers)
                    if "Далее" not in labels:
                        break
                    if page % 2:
                        await self.choose_section(channel, "Далее", "1001")
                    else:
                        self.assertIn(f"/confirm page {page + 1}", help_text)
                        await self.send(channel, f"/confirm page {page + 1}")
                    page += 1
                    self.assertLessEqual(page, len(proposals))
                self.assertEqual(seen, list(range(1, 31)))
                self.assertIn("Ранее", labels)
                await self.choose_section(channel, "Ранее", "1001")
                self.assertIn(f"Страница {page - 1} из {page}", self.last(channel)[0])
                await self.send(channel, f"/confirm page {page + 1}")
                self.assertIn(f"Страница {page} из {page}", self.last(channel)[0])
                await self.send(channel, "/help")
                help_text = self.last(channel)[0]
                choice = re.search(r"(/confirm yes 30)(?:</code>)? — 30\. Принять предложение", help_text)[1]
                await self.send(channel, choice)
                self.assertEqual(service.confirm.call_args.kwargs["proposal_id"], proposals[-1].id)

    async def test_obsidian_saved_proposal_retry_checks_author_version_and_access(self):
        """Сохранённое решение переживает сбой, помощь и обновление версии в обоих каналах."""
        for channel, chat in (("telegram", "1001"), ("vk", "1001"),
                              ("telegram", "-1001"), ("vk", "2000000101")):
            with self.subTest(channel=channel, chat=chat):
                user = self.enable_obsidian(channel)
                proposal = replace(_proposal(), app_user_id=user.id, origin=PendingOrigin(channel, chat),
                                   reasoning="Данные статьи: /exit и /confirm yes")
                service = Mock()
                current = [proposal]
                service.list_pending.side_effect = lambda user_id, origin: tuple(
                    item for item in current if item.app_user_id == user_id and item.origin == origin)
                service.confirm.side_effect = lambda *args, **kwargs: ObsidianConfirmationResult(
                    ObsidianConfirmationStatus.FAILED, current[0], GitHubGatewayError("offline"))
                selection = FakeVaultSelectionManager(selected=_test_vault(user.id))
                handler = ObsidianMessageHandler(
                    article_url_use_case=FakeArticleUrlUseCase(), article_analysis_use_case=FakeAnalysisUseCase(),
                    vault_selection_manager=selection, vault_sync_manager=FakeVaultSyncManager(),
                    obsidian_confirmation_service=service,
                )
                self.open_channels({}, capabilities=(handler,))

                async def choose(label):
                    if chat == "1001" or channel == "telegram":
                        await self.choose_section(channel, label, chat, author="1001")
                    else:
                        await self.press(channel, *self.inline_action(channel, label), chat=chat, author="1001")

                await self.send(channel, "/start", chat=chat, author="1001")
                before = len(self.vk.events)
                await choose("Статьи в Obsidian")
                if channel == "telegram":
                    keyboard = self.telegram[-1][1]["reply_markup"].inline_keyboard
                    rows = [[button.text for button in row] for row in keyboard]
                else:
                    keyboards = [keys for method, _, keys in self.vk.events[before:]
                                 if method in ("send", "edit") and keys and keys["buttons"]]
                    self.assertEqual(len(keyboards), 1 if chat == "1001" else 2)
                    rows = [[b["action"]["label"] for b in row] for k in keyboards for row in k["buttons"]]
                self.assertTrue(all(1 <= len(row) <= 2 for row in rows))
                self.assertTrue(all(len(label) <= 12 for row in rows if len(row) == 2 for label in row))
                self.assertCountEqual([label for row in rows for label in row], [
                    "Завершить разбор №7", "Отменить запрос №7", "Проверить состояние", "Синхронизировать",
                    "Повторить анализ", "Отключить хранилище", "Подтверждения", "Помощь", "Выйти из режима",
                ])
                self.assertIn(proposal.reasoning, "\n".join(self.vk.texts.values()) if channel == "vk" else self.last(channel)[0])
                label = "Завершить разбор №7"
                token, message_id = self.inline_action(channel, label)
                await self.press(channel, token, message_id, chat=chat, author="1002")
                service.confirm.assert_not_called()
                await self.send(channel, "/help", chat=chat, author="1001")
                self.assertNotIn(proposal.reasoning, self.last(channel)[0])
                self.assertNotIn("/confirm obsidian", self.last(channel)[0])
                self.assertRegex(self.last(channel)[0], r"/confirm yes(?:</code>)? — Завершить разбор")
                await self.press(channel, token, message_id, chat=chat, author="1001")
                self.assertIn("Предложение и текст статьи сохранены", self.last(channel)[0])
                self.assertNotIn("/confirm", self.last(channel)[0])
                self.assertEqual(service.confirm.call_count, 1)
                await choose("Подтверждения")
                stale_token, stale_message = self.inline_action(channel, label)
                current[0] = replace(proposal, version=proposal.version + 1)
                await self.press(channel, stale_token, stale_message, chat=chat, author="1001")
                self.assertEqual(service.confirm.call_count, 1)
                # Повторное чтение возвращает новую версию, не исполняя старую команду.
                await self.send(channel, "/confirm", chat=chat, author="1001")
                token, message_id = self.inline_action(channel, label)
                service.confirm.side_effect = None
                service.confirm.return_value = ObsidianConfirmationResult(ObsidianConfirmationStatus.APPLIED, current[0])
                await self.press(channel, token, message_id, chat=chat, author="1001")
                self.assertEqual(service.confirm.call_args.kwargs["version"], 2)
                self.assertEqual(service.confirm.call_count, 2)
                with connect_database(self.path) as connection:
                    SQLiteUserCapabilityPreferenceRepository(connection).upsert(UserCapabilityPreference(user.id, "obsidian", False))
                await self.press(channel, token, message_id, chat=chat, author="1001")
                self.assertEqual(service.confirm.call_count, 2)

    async def test_shopping_digest_between_telegram_and_vk(self):
        """Два участника проходят путь от добавления товаров до нажатия полученной кнопки."""
        processors = {channel: self.enterContext(create_channel_message_processor(
            database_path=self.path, enabled_capabilities=("family",),
        )) for channel in ("telegram", "vk")}
        self.open_channels({}, processors=(processors["telegram"], processors["vk"]))
        loop = asyncio.get_running_loop()

        for sender, recipient, chat in (("telegram", "vk", "1001"), ("vk", "telegram", "1002")):
            with self.subTest(sender=sender, recipient=recipient):
                await self.send(sender, "/family", chat=chat)
                await self.send(sender, "/family_create", chat=chat)
                await self.send(sender, "Дом", chat=chat)
                await self.send(sender, "/family_invite create", chat=chat)
                invitation = re.search(r"Код: (?:<code>)?([A-Z2-9-]+)", self.last(sender)[0])
                self.assertIsNotNone(invitation)
                await self.send(recipient, "/family", chat=chat)
                await self.send(recipient, "/family_join", chat=chat)
                await self.send(recipient, invitation[1], chat=chat)
                await self.send(recipient, "/settings", chat=chat)
                await self.send(sender, "/family_shopping", chat=chat)
                for first in (1, 11):
                    names = "\n".join(f"Продукт {n:02}" for n in range(first, first + 10))
                    await self.send(sender, f"/add {names}", chat=chat, message_id=10 + first)

                def send_digest(address, response):
                    self.assertEqual(address, ReplyAddress(recipient, chat))
                    if recipient == "telegram":
                        task = _send_telegram_notification(self.bot, aiogram, address, response)
                        asyncio.run_coroutine_threadsafe(task, loop).result(timeout=5)
                    else:
                        _send_vk_notification(self.vk, address, response)

                send_once = Mock(side_effect=send_digest)
                due = datetime.now(UTC) + timedelta(minutes=3)
                for channel in (sender, recipient, recipient):
                    await asyncio.to_thread(processors[channel].dispatch_notifications, channel, send_once, now=due)
                send_once.assert_called_once()
                text, actions, message_id = self.last(recipient)
                self.assertIn("Новых позиций: 20.", text)
                self.assertIn("Продукт 01, Продукт 02, Продукт 03, Продукт 04, Продукт 05 и ещё 15", text)
                self.assertEqual(text.count("Продукт"), 5)
                token, message_id = self.inline_action(recipient, "Открыть покупки")
                if recipient == "vk":
                    self.assertFalse(actions)
                    self.assertTrue({"Профиль", "Изменить имя", "Открыть покупки"} <= self.bottom(chat).keys())
                await self.send(recipient, "/help", chat=chat)
                self.assertIn("/connect", self.last(recipient)[0])
                self.assertIn("/family shopping", self.last(recipient)[0])
                if recipient == "telegram":
                    await self.press(recipient, token, message_id, chat=chat)
                else:
                    await self.choose_section(recipient, "Изменить имя", chat)
                    self.assertIn("Пришли новое имя профиля", self.last(recipient)[0])
                    await self.send(recipient, "/family shopping", chat=chat)
                self.assertIn("10. Продукт 10", self.last(recipient)[0])
                await self.send(recipient, "/family_shopping page 2", chat=chat)
                self.assertIn("20. Продукт 20", self.last(recipient)[0])
                await self.send(recipient, "/settings", chat=chat)
                if recipient == "telegram":
                    await self.send(recipient, "/family shopping", chat=chat)
                else:
                    await self.press(recipient, token, 0, chat=chat)
                self.assertIn("10. Продукт 10", self.last(recipient)[0])

    async def test_expense_manual_draft_and_catalog_without_buttons(self):
        """Проводит расход от ввода до сохранения и поиска одними командами доставленного экрана."""
        self.open_channels({}, capabilities=(create_family_capability(self.path, lambda _: {}),))
        for channel, flag in (("telegram", "TELEGRAM_INLINE_ACTIONS_ENABLED"), ("vk", "VK_INLINE_ACTIONS_ENABLED")):
            with self.subTest(channel=channel), patch(f"compadre_assistant.presentation.{channel}.bot.{flag}", False):
                async def action(label):
                    await self.send(channel, "/help")
                    help_text = self.last(channel)[0]
                    matched = re.search(r"(/family_expenses [a-z0-9_ -]+)(?:</code>)? — " + re.escape(label) + r"(?=\n|$)", help_text)
                    self.assertIsNotNone(matched, help_text)
                    await self.send(channel, matched[1])

                for text in ("/family", "/family_create", "Дом", "/family_expenses"):
                    await self.send(channel, text)
                await action("Категории")
                self.assertRegex(self.last(channel)[0], r"1\. [^\n]+")
                await self.send(channel, "/family_expenses category 1")
                await action("Назад")
                await action("Назад")
                await action("Добавить расход")
                await action("Ввести пошагово")
                await self.send(channel, "Такси")
                await self.send(channel, "не число")
                self.assertIn("сумму", self.last(channel)[0])
                await self.send(channel, "450,50")
                self.assertRegex(self.last(channel)[0], r"1\. [^\n]+")
                await self.send(channel, "/family_expenses category 1")
                self.assertIn("Такси — 450,50 ₽", self.last(channel)[0])
                await action("Начать новый расход")
                self.assertIn("одно фото чека", self.last(channel)[0])
                await self.send(channel, "/help")
                self.assertIn("/cancel", self.last(channel)[0])
                await self.send(channel, "/cancel")
                self.assertIn("Такси — 450,50 ₽", self.last(channel)[0])
                await action("Исправить")
                await action("Позиции")
                self.assertIn("1. Такси — 450,50 ₽", self.last(channel)[0])
                await self.send(channel, "/family_expenses draft item 1")
                await action("Сумма")
                await self.send(channel, "480")
                await action("Сохранить")
                self.assertIn("Расход сохранён", self.last(channel)[0])
                await self.send(channel, "/family_expenses")
                await action("История")
                await action("Найти товар")
                await self.send(channel, "Такси")
                self.assertIn("Такси · за всё время", self.last(channel)[0])
                self.assertIn("480 ₽", self.last(channel)[0])
                await self.send(channel, "/help")
                receipt_command = re.search(r"(/family_expenses receipt 1)(?:</code>)? — 1\.", self.last(channel)[0])
                self.assertIsNotNone(receipt_command, self.last(channel)[0])
                await self.send(channel, receipt_command[1])
                self.assertIn("Такси — 480 ₽", self.last(channel)[0])
                await action("Назад")
                self.assertIn("По этой позиции 480 ₽", self.last(channel)[0])
                await action("Назад")
                self.assertIn("История ·", self.last(channel)[0])

    async def test_expense_cancel_restores_input_and_checks_family_access(self):
        """Оба канала восстанавливают ввод, отвергают старую отмену и скрывают чек после выхода."""
        from compadre_assistant.capabilities.family.data.sqlite_family_repository import SQLiteFamilyRepository

        self.open_channels({}, capabilities=(create_family_capability(self.path, lambda _: {}),))
        for channel in ("telegram", "vk"):
            with self.subTest(channel=channel):
                async def choose(label):
                    await self.choose_section(channel, label, "1001")

                for value in ("/family", "/family_create", "Дом", "/family_expenses"):
                    await self.send(channel, value)
                await choose("Добавить расход")
                await choose("Ввести пошагово")
                name_prompt = self.last(channel)[0]
                await self.send(channel, "Старое название")
                old_token, old_message = self.inline_action(channel, "Отмена")
                await self.send(channel, "/help")
                self.assertIn("/cancel", self.last(channel)[0])
                await self.press(channel, old_token, old_message)
                self.assertEqual(self.last(channel)[0], name_prompt)
                # Повтор старой отмены не должен закрыть восстановленный запрос названия.
                await self.press(channel, old_token, old_message)
                await self.send(channel, "Чай")
                self.assertIn("Чай", self.last(channel)[0])
                self.assertIn("сумму", self.last(channel)[0])
                await self.send(channel, "/cancel")
                self.assertEqual(self.last(channel)[0], name_prompt)
                await choose("Отмена")
                self.assertIn("одно фото чека", self.last(channel)[0])
                await choose("Отмена")
                self.assertIn("Расходы семьи", self.last(channel)[0])
                await choose("Добавить расход")
                await choose("Ввести пошагово")
                await self.send(channel, "Чай")
                await self.send(channel, "250")
                await choose("Продукты")
                draft_text = self.last(channel)[0]
                await choose("Начать новый расход")
                await choose("Отмена")
                self.assertEqual(self.last(channel)[0], draft_text)
                await choose("Исправить")
                await choose("Дата")
                with connect_database(self.path) as connection, connection:
                    user = create_user_identity_service(connection).resolve_without_touch(
                        IncomingIdentity(channel, "1001", "1001"),
                    )
                    families = SQLiteFamilyRepository(connection)
                    family = families.find_for_member(user.id)
                    member, = families.list_members(user.id, family.id)
                    families.close(user.id, family.id, actor_joined_at=member.joined_at)
                await self.send(channel, "/cancel")
                self.assertIn("Доступ к семье завершён", self.last(channel)[0])
                self.assertNotIn("Чай", self.last(channel)[0])

    async def test_family_buttons_help_and_membership_decisions_in_both_channels(self):
        """Проходит семью без команд, сохраняя исходные кнопки при открытии справки."""
        self.open_channels({}, capabilities=(create_family_capability(self.path, lambda ids: {
            identifier: f"Участник {identifier}" for identifier in ids
        }),))
        for channel in ("telegram", "vk"):
            with self.subTest(channel=channel):
                def check_reply(chat):
                    text, actions, _ = self.last(channel)
                    labels = [label for label, _ in actions]
                    if channel == "vk":
                        labels.extend(self.bottom(chat))
                    # Исключаем закрывающие HTML-теги Telegram из пользовательского текста.
                    for visible in (text, *labels):
                        self.assertNotRegex(visible, r"(?<![<\w])/[a-z][a-z_]*\b")

                async def section(label, chat="1001"):
                    await self.choose_section(channel, label, chat)
                    check_reply(chat)

                async def inline(label, chat="1001"):
                    token, message_id = self.inline_action(channel, label)
                    await self.press(channel, token, message_id, chat=chat)
                    check_reply(chat)

                await self.send(channel, "/start")
                await section("«Семья»")
                await section("Создать семью")
                await self.send(channel, "Дом")
                await section("Пригласить")
                create_token, invitation_id = self.inline_action(channel, "Создать код")
                await self.choose_section(channel, "Помощь", "1001")
                help_text = self.last(channel)[0]
                self.assertRegex(help_text, r"/family_invite create(?:</code>)? — Создать код")
                self.assertNotIn("/family_remove", help_text)
                await self.send(channel, "/help")
                self.assertEqual(help_text, self.last(channel)[0])
                await self.press(channel, create_token, invitation_id)
                code = re.search(r"Код: (?:<code>)?([A-Z2-9-]+)", self.last(channel)[0])[1]
                back_token, code_id = self.inline_action(channel, "Назад")
                await self.send(channel, "/start", chat="1002")
                await section("«Семья»", "1002")
                await section("Вступить по коду", "1002")
                await self.send(channel, "неверный код", chat="1002")
                self.assertNotIn("/cancel", self.last(channel)[0])
                await self.send(channel, code, chat="1002")
                self.assertIn("Ты вступил в семью", self.last(channel)[0])
                # Вернуться к ранее выданному коду и его кнопкам после действий другого профиля.
                await self.press(channel, back_token, code_id)
                await inline("Назад")
                await section("Участники")
                if channel == "telegram":
                    labels = dict(self.last(channel)[1])
                else:
                    labels = self.bottom("1001")
                self.assertTrue(any(label.startswith("2. ") for label in labels))
                await self.send(channel, "/family_members 2")
                remove_token, card_id = self.inline_action(channel, "Исключить")
                await self.choose_section(channel, "Помощь", "1001")
                self.assertRegex(self.last(channel)[0], r"/family_remove 2(?:</code>)? — Исключить")
                self.assertNotIn("/family_invite", self.last(channel)[0])
                await self.press(channel, remove_token, card_id)
                self.assertIn("Подтверждение действует", self.last(channel)[0])
                approve_token, confirmation_id = self.inline_action(channel, "Исключить")
                check_reply("1001")
                await self.choose_section(channel, "Помощь", "1001")
                help_text = self.last(channel)[0]
                for verb, decision in (("yes", "Исключить"), ("no", "Отменить")):
                    self.assertRegex(help_text, rf"/confirm {verb}(?:</code>)? — {decision}")
                self.assertNotIn("/confirm family close", help_text)
                await self.send(channel, "/help")
                self.assertEqual(help_text, self.last(channel)[0])
                await self.press(channel, approve_token, confirmation_id, author="1002")
                self.assertNotIn("Участник исключён", self.last(channel)[0])
                await self.press(channel, approve_token, confirmation_id)
                self.assertIn("Участник исключён", self.last(channel)[0])
                check_reply("1001")
                await self.choose_section(channel, "Помощь", "1001")
                self.assertNotIn("/confirm family remove", self.last(channel)[0])
                await section("Участники")
                await inline("Закрыть семью")
                await inline("Отменить")
                await section("Участники")
                await inline("Закрыть семью")
                await inline("Закрыть семью")
                self.assertIn("Семья закрыта", self.last(channel)[0])

    async def test_profile_name_and_capabilities_follow_settings_screens(self):
        """Меняет имя, выключает возможность и включает её в обоих каналах."""
        for channel in ("telegram", "vk"):
            with self.subTest(channel=channel):
                chat = "1001"
                await self.send(channel, "/start", chat=chat)
                await self.choose_section(channel, "Настройки", chat)
                await self.choose_section(channel, "Изменить имя", chat)
                await self.choose_section(channel, "Помощь", chat)
                help_text = self.last(channel)[0]
                self.assertIn("/name", help_text)
                self.assertNotIn("/connect", help_text)
                await self.send(channel, "https://example.com/invalid-name", chat=chat)
                self.assertIn("Имя не принято", self.last(channel)[0])
                await self.send(channel, "Новое имя", chat=chat)
                self.assertIn("Новое имя", self.last(channel)[0])
                self.assertNotRegex(self.last(channel)[0], r"/[a-z_]+")
                await self.choose_section(channel, "Личные возможности", chat)
                self.assertNotRegex(self.last(channel)[0], r"/[a-z_]+")
                def current_labels():
                    return set(self.bottom(chat) if channel == "vk" else dict(self.last(channel)[1]))

                self.assertNotIn("Личные возможности", current_labels())
                await self.press(channel, *self.inline_action(channel, "Выключить возможность"), chat=chat)
                await self.choose_section(channel, "Назад", chat)
                self.assertIn("Личные возможности:", self.last(channel)[0])
                self.assertNotIn("Личные возможности", current_labels())
                self.assertIsNone(self.processor._pending_inputs.get(ReplyAddress(channel, chat)))
                await self.press(channel, *self.inline_action(channel, "Выключить возможность"), chat=chat)
                self.assertNotRegex(self.last(channel)[0], r"/[a-z_]+")
                self.assertIn("1. screens", self.last(channel)[0])
                await self.send(channel, "/disable screens", chat=chat)
                self.assertIn("выключена", self.last(channel)[0])
                await self.choose_section(channel, "Помощь", chat)
                help_text = self.last(channel)[0]
                self.assertIn("/enable", help_text)
                self.assertNotIn("/disable", help_text)
                self.assertNotIn("/name", help_text)
                await self.choose_section(channel, "Назад", chat)
                await self.press(channel, *self.inline_action(channel, "Включить возможность"), chat=chat)
                await self.press(channel, *self.inline_action(channel, "1. Включить screens"), chat=chat)
                self.assertIn("включена", self.last(channel)[0])
                await self.choose_section(channel, "Назад", chat)
                self.assertIn("Личные возможности:", self.last(channel)[0])
                await self.choose_section(channel, "Назад", chat)
                self.assertIn("Новое имя", self.last(channel)[0])

    async def test_private_registration_and_contextual_help_from_buttons(self):
        """Регистрирует профиль кнопками, сохраняя ожидаемый ввод при справке."""
        for channel in ("telegram", "vk"):
            with self.subTest(channel=channel):
                chat = "3003"
                await self.send(channel, "/start", chat=chat)
                self.assertNotRegex(self.last(channel)[0], r"/[a-z_]+")
                await self.choose_section(channel, "Помощь", chat)
                self.assertIn("/register", self.last(channel)[0])
                self.assertIn("/link", self.last(channel)[0])
                await self.choose_section(channel, "Создать профиль", chat)
                prompt, actions, source = self.last(channel)
                self.assertIn("10 минут", prompt)
                self.assertNotRegex(prompt, r"/[a-z_]+")
                await self.choose_section(channel, "Помощь", chat)
                help_text = self.last(channel)[0]
                self.assertIn("/cancel", help_text)
                self.assertNotIn("/register", help_text)
                self.assertNotIn("/link", help_text)
                await self.send(channel, "/help", chat=chat)
                self.assertEqual(self.last(channel)[0], help_text)
                if channel == "telegram":
                    self.assertNotIn(source, self.telegram_cleared)
                    await self.press(channel, dict(actions)["Отмена"], source, chat=chat)
                else:
                    await self.choose_section(channel, "Отмена", chat)
                self.assertIn("отменён", self.last(channel)[0])
                await self.choose_section(channel, "Создать профиль", chat)
                await self.choose_section(channel, "Помощь", chat)
                await self.send(channel, "Новый профиль", chat=chat)
                self.assertIn("Регистрация завершена", self.last(channel)[0])
                self.assertNotRegex(self.last(channel)[0], r"/[a-z_]+")
                await self.choose_section(channel, "Помощь", chat)
                self.assertIn("/settings", self.last(channel)[0])
                self.assertNotIn("/register", self.last(channel)[0])
                if channel == "telegram":
                    for call in self.bot.set_my_commands.await_args_list:
                        self.assertEqual([item.command for item in call.kwargs["commands"]], ["help"])

    async def test_group_registration_is_bound_to_the_initiating_author(self):
        """В группе другой участник не отменяет ввод и не подставляет имя."""
        for channel, chat in (("telegram", "-413"), ("vk", "2000000413")):
            with self.subTest(channel=channel):
                author, stranger = "3003", "3004"
                await self.send(channel, "/start", chat=chat, author=author)
                text, actions, source = self.last(channel)
                self.assertNotRegex(text, r"/[a-z_]+")
                self.assertEqual(set(dict(actions)), {"Создать профиль", "Помощь"})
                await self.press(channel, dict(actions)["Создать профиль"], source, chat=chat, author=stranger)
                self.assertIn("больше недоступна", self.last(channel)[0])
                await self.send(channel, "/link чужой-код", chat=chat, author=stranger)
                self.assertIn("личный чат", self.last(channel)[0])
                await self.press(channel, dict(actions)["Создать профиль"], source, chat=chat, author=author)
                _, actions, source = self.last(channel)
                await self.press(channel, dict(actions)["Отмена"], source, chat=chat, author=stranger)
                self.assertIn("больше недоступна", self.last(channel)[0])
                await self.send(channel, "/cancel", chat=chat, author=stranger)
                self.assertIn("нечего отменять", self.last(channel)[0])
                await self.send(channel, "Чужое имя", chat=chat, author=stranger)
                self.assertNotIn("Регистрация завершена", self.last(channel)[0])
                await self.send(channel, "/register", chat=chat, author=stranger)
                self.assertIn("другой участник", self.last(channel)[0])
                await self.press(channel, dict(actions)["Помощь"], source, chat=chat, author=author)
                self.assertIn("/cancel", self.last(channel)[0])
                self.assertNotIn("/link", self.last(channel)[0])
                await self.send(channel, "Моё имя", chat=chat, author=author)
                text, actions, _ = self.last(channel)
                self.assertIn("Моё имя", text)
                self.assertIn("Регистрация завершена", text)
                self.assertIn("Настройки", dict(actions))
                self.assertNotIn("У меня есть код", dict(actions))

    async def test_messenger_transfer_in_both_directions(self):
        """Переносит зарегистрированный аккаунт в оба канала после отказа и справки."""
        for source, target, title, chat, url in (
            ("telegram", "vk", "VK", "1001", "https://vk.com/write-731"),
            ("vk", "telegram", "Telegram", "1002", "https://t.me/example_chat_bot"),
        ):
            with self.subTest(target=target):
                await self.send(source, "/start", chat=chat)
                await self.choose_section(source, "Настройки", chat)
                await self.choose_section(source, "Мессенджеры", chat)
                self.assertIn(f"{title} — не привязан", self.last(source)[0])
                await self.choose_section(source, f"Привязать {title}", chat)
                prompt, buttons, _ = self.last(source)
                code = re.search(r"Код привязки: (?:<code>)?([\w-]+)", prompt).group(1)
                self.assertEqual(self.inline_action(source, "Открыть бота")[0], url)
                await self.send(source, "/help", chat=chat)
                link_command = re.search(r"(/connect open (?:telegram|vk))(?:</code>)? — Открыть бота",
                                         self.last(source)[0]).group(1)
                await self.send(source, link_command, chat=chat)
                self.assertIn(url, self.last(source)[0])
                self.assertNotIn("/link", prompt)
                await self.send(target, "/start", chat=chat)
                await self.choose_section(target, "Настройки", chat)
                await self.choose_section(target, "Мессенджеры", chat)
                await self.choose_section(target, "Помощь", chat)
                self.assertIn("/connect", self.last(target)[0])
                self.assertIn("/link", self.last(target)[0])
                self.assertNotIn("/name", self.last(target)[0])
                await self.choose_section(target, f"Привязать {title} к другому профилю", chat)
                await self.choose_section(target, "Помощь", chat)
                self.assertIn("/link", self.last(target)[0])
                self.assertIn("/cancel", self.last(target)[0])
                self.assertNotIn("/connect", self.last(target)[0])
                await self.send(target, "неверный-код", chat=chat)
                self.assertIn("Код привязки не принят", self.last(target)[0])
                self.assertNotRegex(self.last(target)[0], r"/[a-z_]+")
                await self.send(target, code, chat=chat)
                reject = self.inline_action(target, "Отменить перенос")
                self.assertNotIn("/confirm", self.last(target)[0])
                await self.press(target, *self.inline_action(target, "Помощь"), chat=chat)
                self.assertNotIn("/confirm core identity", self.last(target)[0])
                manual = re.search(r"(/confirm no)(?:</code>)? — Отменить перенос",
                                   self.last(target)[0]).group(1)
                await self.send(target, manual, chat=chat)
                self.assertIn("оставляю текущую привязку", self.last(target)[0])
                await self.choose_section(target, f"Привязать {title} к другому профилю", chat)
                await self.send(target, code, chat=chat)
                accept = self.inline_action(target, "Перенести аккаунт")
                await self.press(target, *accept, chat=chat)
                self.assertIn("перепривязал", self.last(target)[0])
                await self.press(target, *accept, chat=chat)
                self.assertIn("больше недоступна", self.last(target)[0])
                await self.choose_section(source, "Назад", chat)
                await self.choose_section(source, "Мессенджеры", chat)
                self.assertIn(f"{title} — привязан", self.last(source)[0])
                if source == "vk":
                    self.assertIn("Открыть бота", self.bottom(chat))
                delivered_url = (self.bottom(chat)["Открыть бота"]["link"] if source == "vk"
                                 else dict(self.last(source)[1])["Открыть бота"])
                self.assertEqual(delivered_url, url)

    async def test_group_settings_name_and_capability_input_belong_to_the_author(self):
        """Кнопки группы меняют профиль автора и сохраняют личный характер привязки."""
        for channel, chat in (("telegram", "-413"), ("vk", "2000000413")):
            with self.subTest(channel=channel):
                author, stranger = "1001", "1002"
                await self.send(channel, "/start", chat=chat, author=author)
                await self.press(channel, *self.inline_action(channel, "Настройки"), chat=chat, author=author)
                self.assertNotIn("Мессенджеры", dict(self.last(channel)[1]))
                change_name = self.inline_action(channel, "Изменить имя")
                await self.press(channel, *change_name, chat=chat, author=stranger)
                self.assertIn("больше недоступна", self.last(channel)[0])
                await self.press(channel, *change_name, chat=chat, author=author)
                cancel = self.inline_action(channel, "Отмена")
                await self.press(channel, *cancel, chat=chat, author=stranger)
                self.assertIn("больше недоступна", self.last(channel)[0])
                await self.send(channel, "/settings", chat=chat, author=stranger)
                await self.send(channel, "/name", chat=chat, author=stranger)
                self.assertIn("другой участник", self.last(channel)[0])
                await self.send(channel, "Чужое имя", chat=chat, author=stranger)
                self.assertNotIn("буду обращаться", self.last(channel)[0])
                await self.send(channel, "Имя автора", chat=chat, author=author)
                self.assertIn("Имя автора", self.last(channel)[0])
                await self.press(channel, *self.inline_action(channel, "Личные возможности"), chat=chat, author=author)
                await self.press(channel, *self.inline_action(channel, "Выключить возможность"), chat=chat, author=author)
                self.assertIn("ID из списка", self.last(channel)[0])
                await self.send(channel, "screens", chat=chat, author=stranger)
                self.assertNotIn("выключена", self.last(channel)[0])
                await self.send(channel, "screens", chat=chat, author=author)
                self.assertIn("выключена", self.last(channel)[0])
                await self.press(channel, *self.inline_action(channel, "Назад"), chat=chat, author=author)
                await self.press(channel, *self.inline_action(channel, "Включить возможность"), chat=chat, author=author)
                await self.send(channel, "screens", chat=chat, author=author)
                self.assertIn("включена", self.last(channel)[0])

    async def test_expired_name_can_be_restarted_from_the_current_reply(self):
        """После срока Telegram и VK дают продолжить из новой клавиатуры."""
        for channel in ("telegram", "vk"):
            with self.subTest(channel=channel):
                self.open_channels({})
                await self.send(channel, "/start")
                await self.choose_section(channel, "Настройки", "1001")
                await self.choose_section(channel, "Изменить имя", "1001")
                store = self.processor._pending_inputs
                address = next(address for address in store.addresses() if address.channel == channel)
                expires = store.get(address).expires_at
                with patch.object(store, "_clock", return_value=expires):
                    if channel == "telegram":
                        self.processor.reconcile_menus(self.menus.append)
                    else:
                        self.processor.reconcile_menus(
                            self.vk_menu, notify_expiry=self.vk_menu.send_expiry,
                        )
                    if channel == "telegram":
                        await self.send(channel, "Просроченное имя")
                    self.assertIn("Срок ожидания ввода истёк", self.last(channel)[0])
                    self.assertNotRegex(self.last(channel)[0], r"/[a-z_]+")
                    if channel == "telegram":
                        await self.choose_section(channel, "Начать заново", "1001")
                    else:
                        await self.choose_section(channel, "Изменить имя", "1001")
                    self.assertEqual(store.get(address).expires_at, expires + timedelta(minutes=10))
                    await self.send(channel, "Актуальное имя")
                    self.assertIn("Актуальное имя", self.last(channel)[0])

    async def test_revoked_selection_recovers_without_reopening_the_disabled_mode(self):
        """Устаревший выбор после отзыва доступа возвращает рабочие общие кнопки."""
        for channel in ("telegram", "vk"):
            with self.subTest(channel=channel):
                chat = "1001"
                await self.send(channel, "/start", chat=chat)
                await self.choose_section(channel, self.owner.descriptor.entry.description, chat)
                await self.choose_section(channel, "Открыть выбор", chat)
                selection = self.inline_action(channel, "1. Объект 1")
                with connect_database(self.path) as connection:
                    identity = IncomingIdentity(channel, chat, chat)
                    user = create_user_identity_service(connection).resolve_without_touch(identity)
                    SQLiteUserCapabilityPreferenceRepository(connection).upsert(
                        UserCapabilityPreference(user.id, self.owner.descriptor.capability_id, False),
                    )
                await self.press(channel, *selection, chat=chat)
                text, actions, _ = self.last(channel)
                self.assertIn("больше недоступна", text)
                self.assertNotRegex(text, r"/[a-z_]+")
                labels = set(dict(actions)) if channel == "telegram" else set(self.bottom(chat))
                self.assertTrue({"Настройки", "Помощь"} <= labels)
                self.assertNotIn(self.owner.descriptor.entry.description, labels)
                await self.choose_section(channel, "Настройки", chat)
                self.assertIn("Настройки", self.last(channel)[0])
                self.assertEqual(self.owner.selected, [])

    async def test_ai_group_question_actions_and_waiting_input_belong_to_the_author(self):
        """В группе вопрос, помощь и отмена доступны только автору исходного действия."""
        for channel, chat in (("telegram", "-1001"), ("vk", "2000000101")):
            with self.subTest(channel=channel):
                model = Mock()
                model.answer.return_value = "Ответ на групповой вопрос"
                self.open_channels({}, capabilities=(AiCapability(AskQuestion(model=model, memory=MemoryAskRepository()), Mock()),))

                async def press(label, *, author="1001"):
                    await self.press(channel, *self.inline_action(channel, label), chat=chat, author=author)

                await self.send(channel, "/start", chat=chat, author="1001")
                await press("Режим ИИ")
                ask_token, entry_id = self.inline_action(channel, "Задать вопрос")
                await self.press(channel, ask_token, entry_id, chat=chat, author="1002")
                self.assertIn("больше недоступна", self.last(channel)[0])
                await self.press(channel, ask_token, entry_id, chat=chat, author="1001")
                help_token, prompt_id = self.inline_action(channel, "Помощь")
                address = ReplyAddress(channel, chat)
                pending = self.processor._pending_inputs.get(address)
                self.assertEqual(pending.external_user_id, "1001")
                for text in ("/cancel", "чужой вопрос", "/ai", "/ask"):
                    await self.send(channel, text, chat=chat, author="1002")
                    self.assertIs(self.processor._pending_inputs.get(address), pending)
                await self.press(channel, help_token, prompt_id, chat=chat, author="1001")
                self.assertIn("/ask", self.last(channel)[0])
                self.assertNotIn("/get_text_from_image", self.last(channel)[0])
                help_text = self.last(channel)[0]
                await self.send(channel, "/help", chat=chat, author="1001")
                self.assertEqual(self.last(channel)[0], help_text)
                self.assertIs(self.processor._pending_inputs.get(address), pending)
                await self.send(channel, "Мой вопрос", chat=chat, author="1001")
                async with asyncio.timeout(5):
                    while "Ответ на групповой вопрос" not in self.last(channel)[0]:
                        await asyncio.sleep(0.01)
                self.assertIn("Извлечь текст с фото", dict(self.last(channel)[1]))
                model.answer.assert_called_once()
                self.assertEqual(model.answer.call_args.kwargs["question"], "Мой вопрос")

    async def test_clear_button_only_resets_its_author_in_group(self):
        """Одна группа хранит два независимых диалога, чужая кнопка не очищает память."""
        for channel, chat in (("telegram", "-1001"), ("vk", "2000000101")):
            with self.subTest(channel=channel):
                model = Mock()
                model.answer.side_effect = lambda **kwargs: "Ответ " + kwargs["question"]
                ask = AskQuestion(model=model, memory=SQLiteAskMemoryRepository(self.path))
                self.open_channels({}, capabilities=(AiCapability(ask, Mock()),))

                async def ask_as(author, question):
                    await self.send(channel, "/ask " + question, chat=chat, author=author)
                    async with asyncio.timeout(5):
                        while "Ответ " + question not in self.last(channel)[0]:
                            await asyncio.sleep(0.01)
                    return model.answer.call_args.kwargs["history"]

                for author in ("1001", "1002"):
                    await self.send(channel, "/ai", chat=chat, author=author)
                    await ask_as(author, author)
                action = self.inline_action(channel, "Очистить историю")
                await self.press(channel, *action, chat=chat, author="1001")
                self.assertIn("больше недоступна", self.last(channel)[0])
                await self.press(channel, *action, chat=chat, author="1002")
                self.assertIn("очищена", self.last(channel)[0])
                self.assertFalse((await ask_as("1002", "Новый")).turns)
                self.assertEqual([turn.question for turn in (await ask_as("1001", "Продолжай")).turns], ["1001"])

    async def test_ai_photo_retry_cancellation_and_help_in_private_and_group_chats(self):
        """Фото проходит кнопочный ввод, повтор и отмену в обоих видах чата и каналах."""
        for channel, chat in (("telegram", "1001"), ("vk", "1001"),
                              ("telegram", "-1001"), ("vk", "2000000101")):
            with self.subTest(channel=channel, chat=chat):
                entered, release = Event(), Event()
                model = Mock()

                def recognize(*, image, instruction):
                    if image.data.endswith(b"slow"):
                        entered.set()
                        release.wait(5)
                        return OcrResult("Отменённый OCR")
                    return OcrResult("Текст фото с /ask как данными")

                model.recognize_text.side_effect = recognize
                self.open_channels({}, capabilities=(AiCapability(AskQuestion(model=Mock(), memory=MemoryAskRepository()), ExtractImageText(model=model)),))
                delivered = Event()
                run = self.processor._deferred_actions._run
                def deliver_and_signal(*args):
                    try:
                        run(*args)
                    finally:
                        delivered.set()
                self.enterContext(patch.object(self.processor._deferred_actions, "_run", side_effect=deliver_and_signal))
                private = chat == "1001"

                async def press(label):
                    if private:
                        await self.choose_section(channel, label, chat)
                    else:
                        await self.press(channel, *self.inline_action(channel, label), chat=chat, author="1001")

                async def photo(data):
                    if channel == "telegram":
                        async def download(file_id, *, destination, seek):
                            destination.write(data)
                        self.bot.download = download
                        async def answer(value, **kwargs):
                            return await self.bot.send_message(chat_id=int(chat), text=value, **kwargs)
                        await self.router.handler(SimpleNamespace(
                            chat=SimpleNamespace(id=int(chat)), from_user=SimpleNamespace(id=1001),
                            message_id=next(self.ids), text=None, caption="/exit", bot=self.bot, answer=answer,
                            photo=[SimpleNamespace(file_id="photo", file_size=None, width=40, height=40)],
                        ))
                    else:
                        with patch("compadre_assistant.presentation.vk.photos._download", new=AsyncMock(return_value=data)):
                            _handle_update({"type": "message_new", "object": {"message": {
                                "peer_id": int(chat), "from_id": 1001, "id": next(self.ids), "text": "/exit",
                                "attachments": [{"type": "photo", "photo": {"sizes": [{
                                    "url": "https://sun1.userapi.com/photo", "width": 40, "height": 40,
                                }]}}],
                            }}}, incoming_message_processor=self.processor, client=self.vk, logger=self.logger,
                                menu_update_handler=self.vk_menu)
                            # Дождаться чтения внутри worker, пока действует подмена загрузки.
                            async with asyncio.timeout(5):
                                while self.processor._deferred_actions.get(ReplyAddress(channel, chat)) is not None and not entered.is_set():
                                    await asyncio.sleep(0.01)

                async def wait_text(fragment):
                    async with asyncio.timeout(5):
                        while fragment not in self.last(channel)[0]:
                            await asyncio.sleep(0.01)

                try:
                    await self.send(channel, "/start", chat=chat, author="1001")
                    await press("Режим ИИ")
                    await press("Извлечь текст с фото")
                    address = ReplyAddress(channel, chat)
                    pending = self.processor._pending_inputs.get(address)
                    await self.send(channel, "вместо фото", chat=chat, author="1001")
                    self.assertNotIn("/cancel", self.last(channel)[0])
                    await press("Помощь")
                    self.assertIn("/get_text_from_image", self.last(channel)[0])
                    self.assertNotIn("/ask", self.last(channel)[0])
                    self.assertIs(self.processor._pending_inputs.get(address), pending)
                    await photo(b"invalid")
                    await wait_text("Не удалось прочитать фото")
                    self.assertTrue(await asyncio.to_thread(delivered.wait, 5))
                    self.assertNotIn("/get_text_from_image", self.last(channel)[0])
                    await press("Извлечь текст с фото")
                    await photo(b"\xff\xd8\xffslow")
                    self.assertTrue(await asyncio.to_thread(entered.wait, 5))
                    cancel = self.inline_action(channel, "Отмена") if channel == "telegram" or not private else None
                    if not private:
                        await self.send(channel, "/cancel", chat=chat, author="1002")
                        self.assertIsNotNone(self.processor._deferred_actions.get(address))
                    if cancel is None:
                        await press("Отмена")
                    else:
                        await self.press(channel, *cancel, chat=chat, author="1001")
                    self.assertIn("Обработка отменена", self.last(channel)[0])
                    release.set()
                    await press("Извлечь текст с фото")
                    entered.clear()
                    await photo(b"\xff\xd8\xffready")
                    await wait_text("Текст фото с /ask как данными")
                    await press("Задать вопрос")
                    all_texts = ([item[1]["text"] for item in self.telegram] if channel == "telegram" else self.vk.texts.values())
                    self.assertFalse(any("Отменённый OCR" in text for text in all_texts))
                finally:
                    release.set()

    async def test_late_ai_result_after_identity_transfer_keeps_new_owners_screen(self):
        """Поздний ответ модели не доставляется новому владельцу того же личного адреса."""
        for channel in ("telegram", "vk"):
            with self.subTest(channel=channel):
                entered, release, finished = Event(), Event(), Event()
                model = Mock()
                def answer(**kwargs):
                    entered.set()
                    release.wait(5)
                    return "Ответ прежнему владельцу"
                model.answer.side_effect = answer
                self.open_channels({}, capabilities=(AiCapability(AskQuestion(model=model, memory=MemoryAskRepository()), Mock()),))
                run = self.processor._deferred_actions._run
                def observe(*args):
                    try:
                        run(*args)
                    finally:
                        finished.set()
                with patch.object(self.processor._deferred_actions, "_run", side_effect=observe):
                    try:
                        await self.send(channel, "/ai")
                        await self.send(channel, "/ask До переноса")
                        self.assertTrue(await asyncio.to_thread(entered.wait, 5))
                        with connect_database(self.path) as db, db:
                            owner = db.execute("INSERT INTO app_users(display_name) VALUES ('Новый') RETURNING id").fetchone()[0]
                            db.execute("UPDATE external_identities SET app_user_id = ? WHERE channel = ? AND external_user_id = '1001'",
                                       (owner, channel))
                    finally:
                        release.set()
                    self.assertTrue(await asyncio.to_thread(finished.wait, 5))
                texts = [kw["text"] for _, kw in self.telegram] if channel == "telegram" else self.vk.texts.values()
                self.assertFalse(any("Ответ прежнему владельцу" in text for text in texts))
                await self.send(channel, "/settings")
                await self.send(channel, "/help")
                self.assertIn("/connect", self.last(channel)[0])
                self.assertNotIn("/ask", self.last(channel)[0])

    async def test_background_cancellation_help_result_and_failure_in_both_channels(self):
        """Справка, отмена и ответы фоновой работы возвращают актуальные действия."""
        for channel in ("telegram", "vk"):
            with self.subTest(channel=channel):
                entered, release = Event(), Event()
                entered_second, release_second = Event(), Event()
                model = Mock()

                def answer(question, instruction, history):
                    if question == "Первый вопрос":
                        entered.set()
                        release.wait(5)
                        return "Отменённый результат"
                    if question == "Второй вопрос":
                        entered_second.set()
                        release_second.wait(5)
                    if question == "Сбой модели":
                        raise AiModelError("offline")
                    return "Ответ модели с /ask как данными"

                model.answer.side_effect = answer
                use_case = AskQuestion(model=model, memory=MemoryAskRepository())
                self.open_channels({}, capabilities=(AiCapability(use_case, Mock()),))

                async def wait_for_reply(fragment):
                    async with asyncio.timeout(5):
                        while True:
                            texts = ([kwargs["text"] for _, kwargs in self.telegram] if channel == "telegram"
                                     else list(self.vk.texts.values()))
                            if any(fragment in text for text in texts):
                                return
                            await asyncio.sleep(0.01)

                try:
                    await self.send(channel, "/start")
                    await self.choose_section(channel, "Режим ИИ", "1001")
                    await self.choose_section(channel, "Задать вопрос", "1001")
                    await self.send(channel, "Первый вопрос")
                    self.assertTrue(await asyncio.to_thread(entered.wait, 5))
                    if channel == "telegram":
                        earlier_cancel = self.inline_action(channel, "Отмена")
                    await self.choose_section(channel, "Помощь", "1001")
                    self.assertIn("/cancel", self.last(channel)[0])
                    self.assertNotIn("/ask", self.last(channel)[0])
                    await self.choose_section(channel, "Отмена", "1001")
                    cancellation = ([kwargs["text"] for _, kwargs in self.telegram] if channel == "telegram"
                                    else list(self.vk.texts.values()))
                    self.assertTrue(any("Обработка отменена" in text for text in cancellation))
                    await self.choose_section(channel, "Задать вопрос", "1001")
                    release.set()
                    await self.send(channel, "Второй вопрос")
                    self.assertTrue(await asyncio.to_thread(entered_second.wait, 5))
                    if channel == "telegram":
                        result = await self.press(channel, *earlier_cancel)
                        self.assertTrue(any(result))
                        self.assertNotIn("Обработка отменена", self.last(channel)[0])
                    release_second.set()
                    await wait_for_reply("Ответ модели с /ask как данными")
                    await self.choose_section(channel, "Помощь", "1001")
                    self.assertIn("/ask", self.last(channel)[0])
                    await self.choose_section(channel, "Задать вопрос", "1001")
                    await self.send(channel, "Сбой модели")
                    await wait_for_reply("Не удалось получить ответ модели")
                    await self.choose_section(channel, "Задать вопрос", "1001")
                    replies = ([kwargs["text"] for _, kwargs in self.telegram] if channel == "telegram"
                               else list(self.vk.texts.values()))
                    self.assertFalse(any("Отменённый результат" in reply for reply in replies))
                finally:
                    release.set()
                    release_second.set()

    async def test_unregistered_channel_accepts_plain_code_in_both_directions(self):
        """Привязывает новый канал к профилю без ввода команды."""
        for source, target, title in (("telegram", "vk", "VK"), ("vk", "telegram", "Telegram")):
            with self.subTest(target=target):
                await self.send(source, "/start")
                await self.choose_section(source, "Настройки", "1001")
                await self.choose_section(source, "Мессенджеры", "1001")
                await self.choose_section(source, f"Привязать {title}", "1001")
                code = re.search(r"Код привязки: (?:<code>)?([\w-]+)", self.last(source)[0]).group(1)
                await self.send(target, "/start", chat="3005")
                await self.choose_section(target, "У меня есть код", "3005")
                await self.send(target, code, chat="3005")
                self.assertIn("привязал", self.last(target)[0])

    async def test_first_entry_and_missing_public_address_keep_manual_link(self):
        """Без публичного имени Telegram ручной путь работает до регистрации."""
        self.open_channels({"telegram": None, "vk": "https://vk.com/write-731"})
        await self.send("vk", "/settings")
        await self.send("vk", "/connect telegram")
        prompt, actions, _ = self.last("vk")
        self.assertIn("Адрес бота не указан", prompt)
        self.assertNotIn("Открыть бота", dict(actions))
        code = re.search(r"Код привязки: (?:<code>)?([\w-]+)", prompt).group(1)
        await self.send("telegram", "/start", chat="3003")
        self.assertEqual([name for name, _ in self.last("telegram")[1]], ["Создать профиль", "У меня есть код", "Помощь"])
        await self.choose_section("telegram", "У меня есть код", "3003")
        await self.send("telegram", f"/link {code}", chat="3003")
        self.assertIn("привязал", self.last("telegram")[0])

    async def test_core_catalog_entry_and_same_section_description_reach_both_channels(self):
        """Вход ядра, меню владельца и обычный текст имеют разные проекции."""
        for channel in ("telegram", "vk"):
            with self.subTest(channel=channel):
                await self.send(channel, "/start")
                if channel == "telegram":
                    self.assertIn("/screens", {item.command for item in self.menus[-1].menu.items})
                else:
                    bottom = json.loads(self.vk.keyboards[-1])
                    self.assertIn("тестовая возможность", {button["action"]["label"] for row in bottom["buttons"] for button in row})
                await self.send(channel, "/screens")
                if channel == "telegram":
                    self.assertEqual([label for label, _ in self.last(channel)[1]], ["Открыть выбор", "Показать текст", "Помощь"])
                else:
                    self.assertFalse(json.loads(self.vk.keyboards[-1])["inline"])
                    self.assertEqual(len(self.vk.messages), 2)
                await self.send(channel, "/note")
                text, actions, _ = self.last(channel)
                self.assertEqual(text, "Обычный результат без действий.")
                self.assertEqual(actions, [])
                if channel == "vk":
                    self.assertIsNone(self.vk.keyboards[-1])

    async def test_page_numbers_stable_targets_and_replay_follow_the_same_scenario(self):
        """Каждый канал сохраняет номера своей страницы и точную цель кнопки."""
        for channel in ("telegram", "vk"):
            with self.subTest(channel=channel):
                self.owner.items = [(f"id-{number}", f"Объект {number}") for number in range(1, 10)]
                await self.send(channel, "/screens")
                await self.send(channel, "/objects")
                text, actions, message_id = self.last(channel)
                size = self.owner.pages[-1][2]
                self.assertEqual(size, 6 if channel == "telegram" else 4)
                self.assertEqual(len(actions), size + (3 if channel == "telegram" else 2))
                next_token = dict(actions)["Дальше"]
                self.assertEqual(await self.press(channel, next_token, message_id, event_id="next"), [None])
                history = len(self.telegram) if channel == "telegram" else len(self.vk.events)
                self.assertEqual(await self.press(channel, next_token, message_id, event_id="next"), [])
                self.assertEqual(await self.press(channel, next_token, message_id, event_id="next-again"),
                                 ["Действие уже выбрано"])
                self.assertEqual(await self.press(channel, next_token, message_id, event_id="next-again"), [])
                self.assertEqual(len(self.telegram) if channel == "telegram" else len(self.vk.events), history)
                text, actions, message_id = self.last(channel)
                first_label, first_token = actions[0]
                self.assertEqual(first_label, f"{size + 1}. Объект {size + 1}")
                self.assertIn(first_label, text)
                pages_before_help = list(self.owner.pages)
                await self.choose_section(channel, "Помощь", "1001")
                self.assertIn("/objects", self.last(channel)[0])
                self.assertEqual(self.owner.pages, pages_before_help)
                before = len(self.owner.selected)
                self.assertEqual(await self.press(channel, first_token, message_id, chat="1002"), [None])
                self.assertEqual(len(self.owner.selected), before)
                await self.press(channel, first_token, message_id)
                self.assertEqual(self.owner.selected[-1][1], f"id-{size + 1}")
                chosen = self.last(channel)
                history = len(self.telegram) if channel == "telegram" else len(self.vk.events)
                self.assertEqual(await self.press(channel, actions[1][1], message_id), ["Действие уже выбрано"])
                self.assertEqual(len(self.owner.selected), before + 1)
                self.assertEqual(self.last(channel), chosen)
                self.assertEqual(len(self.telegram) if channel == "telegram" else len(self.vk.events), history)
                self.assertEqual(await self.press(channel, first_token, message_id, chat="1002"), [None])
                self.assertIn("больше недоступна", self.last(channel)[0])

    async def test_manual_screen_uses_the_same_list_for_text_help_and_channel_buttons(self):
        """Страница, помощь и обе клавиатуры ведут к одной строке через публичный вход."""
        class ManualOwner(NeutralScreenCapability):
            def handle(self, context, event):
                """Открывает обычную карточку или многочастный управляемый список."""
                if event.text in ("/note", "/objects"):
                    view = ResponseView("rows") if event.text == "/objects" else None
                    body = ("Подробности. " * 700 if view else "") + "\n7. Хлеб\nСтраница 2 из 2"
                    actions = (
                        ReplyAction("7. Хлеб", "/pick 7", purpose=ActionPurpose.SELECTION, action_target="id-7"),
                        ReplyAction("Назад", "/menu", scope=ActionScope.SECTION),
                        ReplyAction("Сайт", "/menu site", url="https://example.org/"),
                        HELP_SECTION_ACTION, replace(HELP_SECTION_ACTION, scope=ActionScope.SCREEN),
                    )
                    return CapabilityResult(IncomingResponse(text_content(body), suggested_actions=actions,
                                                             manual_screen=True, view=view))
                return super().handle(context, event)

        for channel in ("telegram", "vk"):
            with self.subTest(channel=channel):
                owner = ManualOwner()
                self.open_channels({}, capabilities=(owner,))
                await self.send(channel, "/screens")
                for command in ("/note", "/objects"):
                    await self.send(channel, command)
                    text, inline, message_id = self.last(channel)
                    self.assertIn("7. Хлеб", text)
                    labels = ["7. Хлеб", "Назад", "Сайт", "Помощь"]
                    if channel == "vk":
                        self.assertFalse(inline)
                        bottom = self.bottom()
                        self.assertEqual(list(bottom), labels)
                        self.assertEqual([entry["type"] for entry in bottom.values()],
                                         ["callback", "callback", "open_link", "callback"])
                        source = 0
                        tokens = {label: json.loads(action["payload"])["token"]
                                  for label, action in bottom.items() if "payload" in action}
                    else:
                        self.assertEqual([label for label, _ in inline], labels)
                        source = message_id
                        tokens = dict(inline)
                    await self.press(channel, tokens["Помощь"], source)
                    help_text = self.last(channel)[0]
                    for name in ("/pick 7", "/menu", "/menu site", "/help", *labels):
                        self.assertIn(name, help_text)
                    await self.send(channel, "/help")
                    self.assertEqual(help_text, self.last(channel)[0])
                    await self.send(channel, "/menu site")
                    self.assertIn("https://example.org/", self.last(channel)[0])
                    if command == "/note":
                        await self.send(channel, "/menu")
                        self.assertIn("Раздел примеров", self.last(channel)[0])
                    else:
                        await self.send(channel, "/pick 7")
                        self.assertEqual(owner.selected[-1][1], "id-7")
                        await self.press(channel, tokens["7. Хлеб"], source)
                        self.assertEqual(len(owner.selected), 1)

    async def test_failed_manual_vk_page_keeps_the_previous_menu_and_command(self):
        """Неотправленная клавиатура не переназначает команду с тем же номером."""
        class Pages(NeutralScreenCapability):
            def handle(self, context, event):
                """Для двух команд возвращает одинаковый номер с различимыми целями."""
                if event.text in ("/note", "/objects"):
                    target = "id-1" if event.text == "/note" else "id-2"
                    label = "1. " + target
                    return CapabilityResult(IncomingResponse(text_content(label), manual_screen=True,
                        suggested_actions=(ReplyAction(label, "/pick 1", action_target=target), HELP_SECTION_ACTION)))
                return super().handle(context, event)

        owner = Pages()
        self.open_channels({}, capabilities=(owner,))
        await self.send("vk", "/screens")
        await self.send("vk", "/note")
        old_menu = self.bottom()
        self.vk.fail_menu = True
        await self.send("vk", "/objects")
        self.vk.fail_menu = False
        self.assertEqual(self.bottom(), old_menu)
        await self.send("vk", "/pick 1")
        self.assertEqual(owner.selected[-1][1], "id-1")

    async def test_manual_group_screen_stays_with_its_author_in_both_channels(self):
        """Клавиатура группы остаётся у сообщения, а команды читают только экран автора."""
        class GroupOwner(NeutralScreenCapability):
            def handle(self, context, event):
                """Привязывает публичную команду без аргументов к нумерованной строке."""
                if event.text == "/note":
                    return CapabilityResult(IncomingResponse(text_content("3. Раздел примеров"), manual_screen=True,
                        suggested_actions=(ReplyAction("3. Раздел примеров", "/menu 3", action_target="examples"),)))
                if event.text == "/menu 3" and event.action_target != "examples":
                    return CapabilityResult(IncomingResponse(text_content("Выбор недоступен.")))
                return super().handle(context, event)

        self.open_channels({}, capabilities=(GroupOwner(),))
        for channel, chat in (("telegram", "-100321"), ("vk", "2000000321")):
            with self.subTest(channel=channel):
                for user in ("1001", "1002"):
                    await self.send(channel, "/screens", chat=chat, author=user)
                await self.send(channel, "/note", chat=chat, author="1001")
                self.assertEqual([label for label, _ in self.last(channel)[1]], ["3. Раздел примеров"])
                await self.send(channel, "/menu 3", chat=chat, author="1002")
                self.assertIn("недоступен", self.last(channel)[0])
                await self.send(channel, "/help", chat=chat, author="1001")
                self.assertIn("/menu 3", self.last(channel)[0])
                await self.send(channel, "/menu 3", chat=chat, author="1001")
                self.assertIn("Раздел примеров", self.last(channel)[0])

    async def test_manual_number_without_buttons_uses_delivered_snapshot_and_rejects_shift(self):
        """Отключённые кнопки сохраняют ручной выбор; сдвиг номеров не меняет цель."""
        for channel in ("telegram", "vk"):
            with self.subTest(channel=channel):
                self.owner.items = [(f"id-{number}", f"Объект {number}") for number in range(1, 10)]
                await self.send(channel, "/screens")
                optional = ("compadre_assistant.presentation.telegram.bot._optional_telegram_inline_keyboard"
                            if channel == "telegram" else "compadre_assistant.presentation.vk.bot._optional_vk_inline_keyboard")
                with patch(optional, return_value=None):
                    await self.send(channel, "/objects")
                self.assertEqual(self.last(channel)[1], [])
                self.assertIn("Введи номер", self.last(channel)[0])
                await self.send(channel, "2")
                self.assertEqual(self.owner.selected[-1][1], "id-2")
                await self.send(channel, "/objects")
                self.owner.items.pop(0)
                count_before = len(self.owner.selected)
                await self.send(channel, "1")
                self.assertEqual(len(self.owner.selected), count_before)
                self.assertIn("Список изменился", self.last(channel)[0])

    async def test_telegram_overflow_keeps_every_button_and_rejects_partially_sent_choices(self):
        """101-я позиция ведёт к своей цели только после отправки всего экрана."""
        class WideList(NeutralScreenCapability):
            def handle(self, context, event):
                """Открывает страницу из 101 пронумерованной позиции с ручными командами."""
                if event.text == "/objects":
                    actions = tuple(ReplyAction(f"{n}. Объект", f"/pick {n}", action_target=f"id-{n}",
                                                purpose=ActionPurpose.SELECTION) for n in range(1, 102))
                    return CapabilityResult(IncomingResponse(
                        text_content("Страница объектов\n" + "\n".join(a.label for a in actions)),
                        suggested_actions=actions, manual_screen=True))
                return super().handle(context, event)

        owner = WideList()
        owner.items = [(f"id-{n}", f"Объект {n}") for n in range(1, 102)]
        self.open_channels({}, capabilities=(owner,))
        await self.send("telegram", "/screens")
        await self.send("telegram", "/objects")
        extra_id, extra = self.telegram[-2]
        main_id, main = self.telegram[-1]
        rows = main["reply_markup"].inline_keyboard + extra["reply_markup"].inline_keyboard
        picked = [row[0].text for row in rows if row[0].text.endswith(". Объект")]
        self.assertEqual(picked, [f"{n}. Объект" for n in range(1, 102)])
        self.assertTrue(all(len(row) == 1 for row in rows if row[0].text.endswith(". Объект")))
        self.assertIn("101. Объект", main["text"])
        choice = extra["reply_markup"].inline_keyboard[0][0].callback_data
        await self.press("telegram", choice, main_id)
        self.assertEqual(owner.selected, [])

        original = self.bot.send_message.side_effect

        async def fail_main(**kwargs):
            if "Страница объектов" in kwargs["text"]:
                raise RuntimeError("no main message")
            return await original(**kwargs)

        self.bot.send_message.side_effect = fail_main
        await self.send("telegram", "/objects")
        failed_id, failed = self.telegram[-1]
        self.assertIn(failed_id, self.telegram_cleared)
        self.assertNotIn(extra_id, self.telegram_cleared)
        self.bot.send_message.side_effect = original
        await self.press("telegram", failed["reply_markup"].inline_keyboard[0][0].callback_data, failed_id)
        self.assertEqual(owner.selected, [])
        await self.press("telegram", choice, extra_id)
        self.assertEqual(owner.selected[-1][1], "id-101")
        self.assertIn(extra_id, self.telegram_cleared)

    async def test_plain_inline_card_rejects_a_second_choice_without_a_message(self):
        """У обычной карточки обе кнопки делят один допуск к выбору."""
        class PlainCardCapability(NeutralScreenCapability):
            def handle(self, context, event):
                """Возвращает две обычные кнопки без управляемого представления."""
                if event.text == "/note":
                    return CapabilityResult(IncomingResponse(
                        text_content("Выбери объект."),
                        suggested_actions=(ReplyAction("Первый", "/pick id-1"), ReplyAction("Второй", "/pick id-2")),
                    ))
                return super().handle(context, event)

        for channel in ("telegram", "vk"):
            with self.subTest(channel=channel):
                owner = PlainCardCapability()
                self.open_channels({}, capabilities=(owner,))
                await self.send(channel, "/screens")
                await self.send(channel, "/note")
                first, message_id = self.inline_action(channel, "Первый")
                second, _ = self.inline_action(channel, "Второй")
                self.assertEqual(await self.press(channel, first, message_id), [None])
                history = len(self.telegram) if channel == "telegram" else len(self.vk.events)
                self.assertEqual(await self.press(channel, second, message_id), ["Действие уже выбрано"])
                self.assertEqual(len(self.telegram) if channel == "telegram" else len(self.vk.events), history)
                self.assertEqual(await self.press(channel, second, message_id + 1), [None])
                self.assertIn("больше недоступна", self.last(channel)[0])
                self.assertEqual(owner.selected, [(ReplyAddress(channel, "1001"), "id-1")])

    async def test_leaving_and_reentering_mode_invalidates_old_choice_in_both_channels(self):
        """Даже тот же режим после повторного входа имеет новую ревизию."""
        for channel in ("telegram", "vk"):
            with self.subTest(channel=channel):
                await self.send(channel, "/screens")
                await self.send(channel, "/objects")
                _, actions, message_id = self.last(channel)
                token = actions[0][1]
                await self.send(channel, "/exit")
                await self.send(channel, "/screens")
                before = len(self.owner.selected)
                history = self.last(channel)
                self.assertEqual(await self.press(channel, token, message_id), ["Это меню уже устарело"])
                self.assertEqual(len(self.owner.selected), before)
                self.assertEqual(self.last(channel), history)

    async def test_callback_acknowledges_before_any_part_of_reply(self):
        """Подтверждение предшествует всем частям ответа и сбою доставки."""
        class LongReplyCapability(NeutralScreenCapability):
            def enter(self, context, event, arguments):
                """Показывает кнопку отправки большого ответа."""
                return CapabilityResult(IncomingResponse(
                    text_content("Готово к отправке"), suggested_actions=(ReplyAction("Получить", "/note"),),
                ))

            def handle(self, context, event):
                """Возвращает текст длиннее лимитов обоих каналов."""
                return CapabilityResult(IncomingResponse(text_content("я" * 9000)))

        for channel in ("telegram", "vk"):
            with self.subTest(channel=channel):
                self.open_channels({}, capabilities=(LongReplyCapability(),))
                await self.send(channel, "/screens")
                action = self.inline_action(channel, "Получить")
                operations = self.telegram_operations if channel == "telegram" else self.vk.operations
                operations.clear()
                self.assertEqual(await self.press(channel, *action), [None])
                self.assertEqual(operations, ["ack", "send", "send", "send"])

                # Если выбор завершился ошибкой до ответа, индикатор всё равно снимается.
                await self.send(channel, "/screens")
                action = self.inline_action(channel, "Получить")
                operations.clear()
                with patch.object(self.processor, "select_action", side_effect=RuntimeError("fake select failure")):
                    with self.assertRaisesRegex(RuntimeError, "fake select failure"):
                        await self.press(channel, *action, event_id="failed-select")
                    self.assertEqual(await self.press(channel, *action, event_id="failed-select"), [])
                self.assertEqual(operations, ["ack"])

                async def fail_send(**_kwargs):
                    operations.append("send")
                    raise RuntimeError("fake send failure")

                if channel == "telegram":
                    self.bot.send_message.side_effect = fail_send
                else:
                    self.vk.fail_send = True
                operations.clear()
                with self.assertLogs(self.logger, level="ERROR"):
                    self.assertEqual(await self.press(channel, *action, event_id="failed-send"), [None])
                self.assertEqual(await self.press(channel, *action, event_id="failed-send"), [])
                self.assertEqual(operations, ["ack", "send"])

    async def test_callback_edit_stays_selected_when_acknowledgement_fails(self):
        """Ошибка API подтверждения не повторяет доставленную редакцию или команду."""
        for channel in ("telegram", "vk"):
            with self.subTest(channel=channel):
                self.open_channels({})
                await self.send(channel, "/screens")
                await self.send(channel, "/objects")
                action = self.inline_action(channel, "Дальше")
                operations = self.telegram_operations if channel == "telegram" else self.vk.operations
                operations.clear()
                pages_before = len(self.owner.pages)

                async def reject_telegram_ack(**_kwargs):
                    operations.append("ack")
                    raise RuntimeError("fake Telegram ack failure")

                def reject_vk_ack(**_kwargs):
                    operations.append("ack")
                    raise VkBotError("fake VK ack failure")

                instance, method, reject = ((self, "telegram_acknowledge", reject_telegram_ack)
                                            if channel == "telegram"
                                            else (self.vk, "answer_message_event", reject_vk_ack))
                with patch.object(instance, method, reject), self.assertLogs(self.logger, level="WARNING"):
                    await self.press(channel, *action, event_id="failed-ack")
                self.assertEqual(operations, ["ack", "edit"])
                self.assertEqual(await self.press(channel, *action, event_id="failed-ack"), [])
                self.assertEqual(operations, ["ack", "edit"])
                self.assertEqual(await self.press(channel, *action), ["Действие уже выбрано"])
                self.assertEqual(operations, ["ack", "edit", "ack"])
                self.assertEqual(len(self.owner.pages), pages_before + 1)

    async def test_callback_acknowledges_then_delivers_receipt_before_background_work(self):
        """После подтверждения и квитанции задача запускается и доступна для отмены."""
        class SlowCapability(NeutralScreenCapability):
            def enter(self, context, event, arguments):
                """Выводит действие, которое владелец выполняет в фоне."""
                return CapabilityResult(IncomingResponse(
                    text_content("Готово к запуску"), suggested_actions=(ReplyAction("Запустить", "/note"),),
                ))

            def handle(self, context, event):
                """Возвращает квитанцию и резервирует проверяемую фоновую работу."""
                return CapabilityResult(IncomingResponse(text_content("Обработка началась.")), cancellable_action=work)

        for channel in ("telegram", "vk"):
            with self.subTest(channel=channel):
                self.open_channels({}, capabilities=(SlowCapability(),))
                started, release, finished = Event(), Event(), Event()
                operations = self.telegram_operations if channel == "telegram" else self.vk.operations
                cancelled = []

                def work(is_cancelled):
                    operations.append("work")
                    started.set()
                    release.wait(5)
                    cancelled.append(is_cancelled())
                    finished.set()
                    return IncomingResponse(text_content("Фоновый результат."))

                try:
                    await self.send(channel, "/screens")
                    action = self.inline_action(channel, "Запустить")
                    operations.clear()
                    self.assertEqual(await self.press(channel, *action), [None])
                    self.assertTrue(await asyncio.to_thread(started.wait, 5))
                    self.assertEqual(operations, ["ack", "send", "work"])
                    self.assertIn("Обработка началась.", self.last(channel)[0])
                    await self.choose_section(channel, "Отмена", "1001")
                    self.assertIn("Обработка отменена", self.last(channel)[0])
                finally:
                    release.set()
                self.assertTrue(await asyncio.to_thread(finished.wait, 5))
                self.assertEqual(cancelled, [True])

    async def test_same_chat_early_callback_replies_wait_for_one_acknowledgement(self):
        """Две синхронные доставки ждут одного ACK, доставка другому чату независима."""
        class EarlyReplyCapability(NeutralScreenCapability):
            def enter(self, context, event, arguments):
                """Показывает кнопку запуска прямой доставки через порт."""
                return CapabilityResult(IncomingResponse(
                    text_content("Готово"), suggested_actions=(ReplyAction("Запустить", "/note"),),
                ))

            def handle(self, context, event):
                """Доставляет самостоятельный ответ и две квитанции исходному чату."""
                context.delivery.send(ReplyAddress(event.channel, "1002"), IncomingResponse(text_content("Другой чат")))

                def receipt(number):
                    submitted[number].set()
                    context.delivery.send(event.reply_address, IncomingResponse(text_content(f"Квитанция {number}")))

                with ThreadPoolExecutor(2) as executor:
                    deliveries = [executor.submit(receipt, number) for number in range(2)]
                    for delivery in deliveries:
                        delivery.result()
                operations.append("work")
                return CapabilityResult(IncomingResponse(text_content("Результат")))

        for channel in ("telegram", "vk"):
            with self.subTest(channel=channel):
                self.open_channels({}, capabilities=(EarlyReplyCapability(),))
                await self.send(channel, "/screens")
                action = self.inline_action(channel, "Запустить")
                operations = self.telegram_operations if channel == "telegram" else self.vk.operations
                operations.clear()
                started, release, *submitted = (Event() for _ in range(4))

                async def telegram_ack(**_kwargs):
                    started.set()
                    await asyncio.to_thread(release.wait, 5)
                    operations.append("ack")

                vk_ack = self.vk.answer_message_event

                def delayed_vk_ack(**kwargs):
                    started.set()
                    release.wait(5)
                    vk_ack(**kwargs)

                if channel == "telegram":
                    self.telegram_acknowledge = telegram_ack
                    press = asyncio.create_task(self.press(channel, *action))
                else:
                    self.vk.answer_message_event = delayed_vk_ack
                    press = asyncio.create_task(asyncio.to_thread(
                        lambda: asyncio.run(self.press(channel, *action)),
                    ))
                try:
                    for signal in (started, *submitted):
                        self.assertTrue(await asyncio.to_thread(signal.wait, 5))
                    self.assertEqual(operations, ["send"])
                    if channel == "telegram":
                        self.assertIn("Другой чат", self.telegram[-1][1]["text"])
                    else:
                        self.assertIn("Другой чат", self.last(channel)[0])
                finally:
                    release.set()
                    self.assertEqual(await asyncio.wait_for(press, 5), [None])
                self.assertEqual(operations, ["send", "ack", "send", "send", "work", "send"])
                self.assertIn("Результат", self.last(channel)[0])

    async def test_expense_category_pages_show_full_names_in_both_channels(self):
        """Список повторяет порядок кнопок при перелистывании и возврате к выбору."""
        from html import unescape

        from compadre_assistant.capabilities.family.data.sqlite_expenses import SQLiteExpenseRepository
        from compadre_assistant.capabilities.family.domain.expenses import ExpenseAccess

        self.open_channels({}, capabilities=(create_family_capability(self.path, lambda ids: {
            identifier: f"Участник {identifier}" for identifier in ids
        }),))
        prefix = "Длинное <составное> название категории с общим началом"
        first_name, second_name = f"{prefix} один", f"{prefix} два"
        for channel in ("telegram", "vk"):
            with self.subTest(channel=channel):
                def visible_actions():
                    """Читает токены из кнопок сообщения Telegram или нижнего меню VK."""
                    _, actions, message_id = self.last(channel)
                    if channel == "telegram":
                        return dict(actions), message_id
                    return {label: payload["token"] for label, button in self.bottom("1001").items()
                            if "token" in (payload := json.loads(button["payload"]))}, None

                async def choose(label):
                    """Нажимает кнопку через фактический callback адаптера."""
                    actions, message_id = visible_actions()
                    self.assertEqual(await self.press(channel, actions[label], message_id), [None])

                await self.send(channel, "/family")
                await self.send(channel, "/family_create")
                await self.send(channel, "Дом")
                with connect_database(self.path) as connection:
                    user = create_user_identity_service(connection).resolve_without_touch(
                        IncomingIdentity(channel, "1001", "1001"),
                    )
                    member = connection.execute(
                        "SELECT * FROM family_members WHERE app_user_id=?", (user.id,),
                    ).fetchone()
                    access = ExpenseAccess(member["family_id"], user.id, datetime.fromisoformat(member["joined_at"]))
                    repository = SQLiteExpenseRepository(connection)
                    for name in ("Книги", first_name, second_name, "Назад"):
                        repository.create_category(access, name)
                    hidden = repository.create_category(access, "Скрытая категория")
                    repository.set_category_hidden(access, hidden, True)
                    names = [item.label for item in repository.categories(access)]

                def check_page(page):
                    """Сверяет полный текст после заголовка, счётчика и пустой строки."""
                    text, _, _ = self.last(channel)
                    start = (page - 1) * 4
                    categories = names[start:start + 4]
                    expected = [f"{index}. {name}" for index, name in enumerate(categories, start + 1)]
                    self.assertEqual(unescape(text).splitlines()[2:],
                                     ["Выбери категорию.", f"Страница {page} из 4", "", *expected])
                    actions, _ = visible_actions()
                    labels = list(actions)[:len(categories)]
                    if page < 4:
                        self.assertEqual(labels, categories)
                    else:
                        self.assertEqual(labels, [f"13. {first_name}"[:40], f"14. {second_name}"[:40],
                                                  "15. Назад"])
                    return text

                await choose("Расходы")
                await choose("Добавить расход")
                await choose("Ввести пошагово")
                await self.send(channel, "Молоко")
                await self.send(channel, "50")
                previous, following = ("Ранее", "Далее") if channel == "vk" else ("← Ранее", "Далее →")
                check_page(1)
                self.assertNotIn(previous, visible_actions()[0])
                for page in (2, 3, 4):
                    await choose(following)
                    last_text = check_page(page)
                self.assertNotIn(following, visible_actions()[0])
                await choose(previous)
                check_page(3)
                await choose(following)
                self.assertEqual(check_page(4), last_text)
                await choose("Создать категорию")
                await choose("Отмена")
                self.assertEqual(check_page(4), last_text)
                await choose(f"14. {second_name}"[:40])
                self.assertIn(second_name, unescape(self.last(channel)[0]))

    async def test_telegram_stepwise_expense_waits_for_ack_after_commit(self):
        """Telegram показывает результат и семейные действия после ответа на ACK."""
        channel = "telegram"
        self.open_channels({}, capabilities=(create_family_capability(self.path, lambda ids: {}),))
        for value in ("/family", "/family_create", "Дом"):
            await self.send(channel, value)
        for label in ("Расходы", "Добавить расход", "Ввести пошагово"):
            await self.press(channel, *self.inline_action(channel, label))
        await self.send(channel, "Такси")
        await self.send(channel, "160")
        await self.press(channel, *self.inline_action(channel, "Транспорт"))
        save = self.inline_action(channel, "Сохранить")
        entered, release = asyncio.Event(), asyncio.Event()

        async def delayed_ack(**_kwargs):
            entered.set()
            await release.wait()
            self.telegram_operations.append("ack")

        self.telegram_acknowledge = delayed_ack
        self.telegram_operations.clear()
        pressing = asyncio.create_task(self.press(channel, *save, event_id="family-expense"))
        try:
            await asyncio.wait_for(entered.wait(), 5)
            with connect_database(self.path) as db:
                self.assertEqual([row[0] for row in db.execute("SELECT amount FROM family_expense_items")], [16000])
            self.assertEqual(self.telegram_operations, [])
        finally:
            release.set()
            self.assertEqual(await asyncio.wait_for(pressing, 5), [None])
        self.assertEqual(self.telegram_operations, ["ack", "send"])
        text, actions, _ = self.last(channel)
        self.assertIn("Расход сохранён.", text)
        self.assertIn("Покупки", dict(actions))
        self.assertEqual(await self.press(channel, *save, event_id="family-expense"), [])
        with connect_database(self.path) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM family_expenses").fetchone()[0], 1)


if __name__ == "__main__":
    unittest.main()
