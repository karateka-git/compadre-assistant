"""Проверяет общий контракт через ядро с временной БД и настоящим допуском."""

from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from compadre_assistant.bootstrap import ChannelMessageProcessor, create_user_identity_service
from compadre_assistant.core.data.sqlite.connection import connect_database
from compadre_assistant.core.data.sqlite.migration_runner import apply_migrations
from compadre_assistant.core.domain.users.entities import IncomingIdentity
from compadre_assistant.core.presentation.incoming.action_contracts import (
    ActionLayoutLimits, ActionPurpose, ActionScope, ScreenDestination,
)
from compadre_assistant.core.presentation.incoming.dispatcher import IncomingMessageDispatcher
from compadre_assistant.core.presentation.incoming.action_selection import ActionContext, ResponseActionStore
from compadre_assistant.core.presentation.incoming.events import IncomingEvent
from compadre_assistant.core.presentation.incoming.menu import HELP_SECTION_ACTION
from compadre_assistant.core.presentation.incoming.ports import (
    CapabilityCommand, CapabilityHelp, CapabilityResult, HelpSection, IncomingResponse,
    ReplyAction, ResponseView, SectionActionsQueryPort,
)
from compadre_assistant.core.presentation.message_content import text_content
from tests.response_assertions import response_text
from tests.test_incoming_boundary import FakeCapability


class ActionCapability(FakeCapability, SectionActionsQueryPort):
    """Описывает нейтральный экран и раздел, не зная канала доставки."""

    def __init__(self):
        """Объявляет один предметный вход и наблюдения за запросами."""
        super().__init__()
        self._descriptor = replace(self.descriptor, help=CapabilityHelp((HelpSection(
            "Действия", (CapabilityCommand("/choose", (), "выбрать"),),
        ),)))
        self.available = (ReplyAction("Выбрать", "/choose first", scope=ActionScope.SECTION),)
        self.reads = []
        self.read_error = None
        self.on_read = None
        self.layout = None

    def section_actions(self, app_user, address, mode_revision, pending):
        """Возвращает текущие действия, сохраняя прочитанный контекст."""
        self.reads.append((app_user.id, address, mode_revision, pending))
        if self.read_error is not None:
            raise self.read_error
        if self.on_read is not None:
            self.on_read()
        return self.available

    def handle(self, context, event):
        """Сохраняет переданные ядром ограничения и штатную команду."""
        self.layout = context.action_layout
        super().handle(context, event)
        return CapabilityResult(IncomingResponse(text_content("Действия. /choose"),
                                                 suggested_actions=self.available))


class ScreenActionsCoreTest(unittest.TestCase):
    """Проверяет чтение меню, привязку и отказ без сетевых SDK."""

    def setUp(self):
        """Создаёт изолированную актуальную БД и два личных чата."""
        root = Path(self.enterContext(TemporaryDirectory(prefix="screen-actions-core-")))
        self.path = root / "app.db"
        with connect_database(self.path) as connection:
            apply_migrations(connection)
            service = create_user_identity_service(connection)
            for channel in ("telegram", "vk"):
                service.register_with_name(IncomingIdentity(channel, "1001", "1001"), display_name="Тест")
        self.owner = ActionCapability()
        self.processor = ChannelMessageProcessor(database_path=self.path, capabilities=(self.owner,))
        self.event = IncomingEvent("telegram", "1001", "request", "/selected", "1001")
        self.processor(self.event)
        self.processor(replace(self.event, channel="vk"))

    def issue(self, response, *, event=None):
        """Передаёт подготовленный владельцем экран обычной привязке ядра."""
        with patch.object(IncomingMessageDispatcher, "execute", return_value=response):
            return self.processor(event or self.event)

    def test_compact_panels_preserve_card_help_waiting_and_target_until_delivery(self):
        """Перелистывание сохраняет выбор и ввод при сбое, повторе, истечении и в чужом чате."""
        limits = ActionLayoutLimits(30, 6, 5, 40, compact_menu=True)
        for channel in ("telegram", "vk"):
            with self.subTest(channel=channel):
                event = replace(self.event, channel=channel, action_layout=limits)
                now = 1500.0
                self.processor._response_actions = ResponseActionStore(clock=lambda: now)
                pending = self.processor._pending_inputs.begin(event.reply_address, "selected", "value",
                                                              required_mode="selected", external_user_id="1001")
                deliveries = []
                items = tuple(ReplyAction(f"Длинное действие {i}", f"/choose {i}", action_target=f"row-{i}")
                              for i in range(1, 8))
                card = IncomingResponse(text_content("Карточка 4. Все семь действий."), manual_screen=True,
                                        suggested_actions=(*items, HELP_SECTION_ACTION), after_delivery=deliveries.append,
                                        png_image=b"original")
                first = self.issue(card, event=event)
                first.after_delivery(True)
                self.assertEqual(deliveries, [True])
                self.assertEqual([a.label for a in first.bound_actions], [items[0].label, "Ещё…", "Помощь"])
                more = first.bound_actions[1]
                before = len(self.owner.calls)
                foreign = self.processor.select_action(replace(event, external_user_id="2002"), more.token)
                self.assertFalse(any(a.command.startswith("/menu_page") for a in foreign.bound_actions))
                second = self.processor.select_action(event, more.token)
                self.assertIn(response_text(card), response_text(second))
                self.assertIn(f"панель 2 из 4\n{items[1].label}\n{items[2].label}", response_text(second))
                self.assertIsNone(second.png_image)
                self.assertEqual([a.label for a in second.bound_actions], [items[1].label, items[2].label, "Назад", "Ещё…"])
                second.after_delivery(False)
                labels = set()
                for turn, page in enumerate((2, 3, 4, 3, 2, 1)):
                    reply = self.processor(replace(event, text=f"/menu_page {page}", message_id=f"panel-{turn}"))
                    if page == 1:
                        self.assertEqual(response_text(reply), response_text(card))
                    else:
                        self.assertIn(response_text(card), response_text(reply))
                        self.assertIn(f"панель {page} из 4", response_text(reply))
                        self.assertEqual(response_text(reply).count("Дополнительные действия"), 1)
                    reply.after_delivery(True)
                    for button in reply.bound_actions:
                        if button.command.startswith("/menu_page "):
                            entry = self.processor._response_actions._entries[button.token]
                            template = entry.action_target.source
                            self.assertEqual(template.suggested_actions, card.suggested_actions)
                            self.assertFalse(template.bound_actions)
                            self.assertIsNone(template.after_delivery)
                            self.assertIsNone(template.png_image)
                            self.assertEqual(entry.expires_at, 2100)
                    labels.update(a.label for a in reply.bound_actions)
                    now += 1
                self.assertTrue(all(item.label in labels for item in items))
                self.assertEqual(self.processor._pending_inputs.get(event.reply_address), pending)
                self.assertEqual(deliveries, [True])
                self.assertEqual(len(self.owner.calls), before)
                help_text = response_text(self.processor(replace(event, text="/help")))
                self.assertTrue(all(item.command in help_text for item in items))
                self.assertIsNotNone(self.processor.select_action(event, more.token).callback_outcome)
                now = 2101.0
                expired = self.processor(replace(event, text="/menu_page 2", message_id="expired"))
                self.assertIn("страница кнопок недоступна", response_text(expired))
                self.assertEqual(len(self.owner.calls), before)

    def test_compact_menu_does_not_repeat_a_card_with_an_expired_link(self):
        """Повторная публикация всей карточки требует актуальной ссылки из её текста."""
        event = replace(self.event, action_layout=ActionLayoutLimits(30, 6, 5, 40, compact_menu=True))
        items = (ReplyAction("Первое действие", "/choose first"), ReplyAction("Второе действие", "/choose second"),
                 ReplyAction("Получить доступ", "/choose open", url="https://example.com", url_revision="code-7"),
                 HELP_SECTION_ACTION)
        card = self.issue(IncomingResponse(text_content("Код 123, https://example.com"), manual_screen=True,
                                           suggested_actions=items), event=event)
        card.after_delivery(True)
        with patch.object(ActionCapability, "link_available", create=True, return_value=False):
            denied = self.processor(replace(event, text="/menu_page 2", message_id="expired-url"))
            self.assertIn("Ссылка на этом экране больше недоступна", response_text(denied))
            self.assertNotIn("123", response_text(denied))
            self.assertFalse(denied.bound_actions)

    def test_compact_list_shows_each_position_on_a_row_and_preserves_hidden_choice(self):
        """Список имеет до двух служебных рядов, полный номер остаётся рабочей командой."""
        event = replace(self.event, action_layout=ActionLayoutLimits(30, 6, 5, 40, compact_menu=True))
        items = tuple(ReplyAction(f"{i}. Позиция", f"/choose {i}", purpose=ActionPurpose.SELECTION,
                                  action_target=f"row-{i}") for i in range(1, 5))
        other = tuple(ReplyAction(f"Дополнительно {i}", f"/choose option {i}") for i in range(4))
        card = self.issue(IncomingResponse(text_content("Страница 2 из 3"), manual_screen=True,
                                           suggested_actions=(*other, *items, HELP_SECTION_ACTION)), event=event)
        card.after_delivery(True)
        self.assertEqual([(a.row, a.label) for a in card.bound_actions[:4]], list(enumerate(a.label for a in items)))
        self.assertLessEqual(len({a.row for a in card.bound_actions}), 6)
        next_page = self.processor(replace(event, text="/menu_page 2", message_id="next"))
        next_page.after_delivery(True)
        self.assertFalse(any(a.command == "/choose 3" for a in next_page.bound_actions))
        self.processor(replace(event, text="/choose 3", message_id="select"))
        self.assertEqual(self.owner.calls[-1][1].action_target, "row-3")
        self.assertEqual(self.owner.calls[-1][1].text, "/choose 3")

    def test_compact_view_edits_original_message_and_preserves_full_decision_labels(self):
        """Источник остаётся управляемой карточкой, короткая подпись существует только на кнопке."""
        delivered = []
        view = ResponseView("choices", on_delivered=lambda: delivered.append("owner"))
        event = replace(self.event, action_layout=ActionLayoutLimits(30, 6, 5, 40, compact_menu=True))
        items = (ReplyAction("Принять предложение по статье", "/choose accept", button_label="Принять"),
                 ReplyAction("Отменить запрос по статье", "/choose reject", button_label="Отменить"),
                 ReplyAction("Открыть настройки", "/choose settings"),
                 ReplyAction("Выйти из режима", "/exit"), HELP_SECTION_ACTION)
        card = self.issue(IncomingResponse(text_content("Исходная статья"), manual_screen=True,
                                           view=view, suggested_actions=items), event=event)
        self.assertEqual([(a.row, a.label) for a in card.bound_actions],
                         [(0, "Принять"), (0, "Отменить"), (1, "Ещё…"), (1, "Помощь")])
        self.assertTrue(card.view_delivery.start())
        card.view_delivery.finish("22")
        card.after_delivery(True)
        self.assertIn("Принять предложение по статье", response_text(self.processor(replace(event, text="/help"))))
        callback = replace(event, callback_message_id="22")
        failed = self.processor.select_action(callback, card.bound_actions[2].token)
        self.assertTrue(failed.view_delivery.start())
        failed.view_delivery.finish(None)
        failed.after_delivery(False)
        panel = self.processor.select_action(callback, card.bound_actions[2].token)
        self.assertEqual(panel.view_delivery.target_message_id, "22")
        self.assertTrue(panel.view_delivery.start())
        panel.view_delivery.finish("22")
        panel.after_delivery(True)
        self.assertEqual(delivered, ["owner"])
        self.assertIn("Назад", [a.label for a in panel.bound_actions])
        manual = self.processor(replace(event, text="/choose accept"))
        self.assertTrue(manual)
        self.assertEqual(self.owner.calls[-1][1].text, "/choose accept")

    def test_screen_snapshot_uses_confirmed_generation_and_owner(self):
        """Сбой и поздние квитанции не меняют выбор, пока новая страница не доставлена."""
        now = [10.0]
        store = ResponseActionStore(clock=lambda: now[0])
        context = ActionContext(None, None, 0, (), None)
        rows = (ReplyAction("Седьмая строка", "/register", action_target="row-7"),)
        older, current = (store.register(self.event, context, ((row, None, None),)) for row in rows * 2)
        notified = []
        first = store.screen_receipt(self.event, context, 1, older, None, notified.append)
        second = store.screen_receipt(self.event, context, 2, current, None, None)
        self.assertFalse(store.screen_actions(self.event, context))
        second(True)
        first(True)
        first(False)
        self.assertEqual(notified, [True])
        self.assertEqual(store.screen_actions(self.event, context), current)
        self.assertEqual(current[0].command, "/register")
        for foreign in (replace(self.event, chat_id="42"), replace(self.event, external_user_id="42")):
            self.assertFalse(store.screen_actions(foreign, context))
        self.assertFalse(store.screen_actions(self.event, replace(context, app_user_id=1)))
        store.screen_receipt(self.event, context, 3, (), None, None)(False)
        self.assertEqual(store.screen_actions(self.event, context), current)
        store.screen_receipt(self.event, context, 4, (), None, None)(True)
        self.assertFalse(store.screen_actions(self.event, context))

    def test_plain_text_delivery_activates_manual_actions_with_zero_button_budget(self):
        """Публикация текста сохраняет номер из сообщения даже без клавиатуры."""
        event = replace(self.event, action_layout=ActionLayoutLimits())
        response = self.issue(IncomingResponse(text_content("7. Чек"),
            suggested_actions=(ReplyAction("Чек", "/choose first", action_target="row-7"),),
            manual_screen=True), event=event)
        with connect_database(self.path) as connection:
            # Получаем реальный допуск тестового профиля в активном разделе.
            user = create_user_identity_service(connection).find_known_private_chat("telegram", "1001")[0]
        action = response.bound_actions[0]
        store = self.processor._response_actions
        context = store._entries[action.token].context
        self.assertEqual(context.app_user_id, user.id)
        self.assertFalse(store.screen_actions(event, context))
        response.after_delivery(True)
        self.assertEqual(store.screen_actions(event, context), (action,))

    def test_manual_help_choice_url_and_bad_number_use_the_same_delivered_screen(self):
        """Подсказки и ссылка сохраняют экран; команда один раз выполняет показанный выбор."""
        self.owner.available = (
            ReplyAction("7. Хлеб", "/choose buy 7", action_target="buy-id"),
            ReplyAction("Следующая страница", "/choose page 2"),
            ReplyAction("Открыть бота", "/choose bot", url="https://example.org/bot"),
            HELP_SECTION_ACTION,
        )
        response = self.issue(IncomingResponse(text_content("7. Хлеб"), manual_screen=True,
                                               suggested_actions=self.owner.available))
        response.after_delivery(True)
        def send(text):
            return self.processor(replace(self.event, text=text))

        for request, expected in (
            ("/help", "/choose buy 7 — 7. Хлеб"),
            ("/choose bot", "https://example.org/bot"),
            ("/help", "/choose page 2 — Следующая страница"),
        ):
            result = send(request)
            self.assertIn(expected, response_text(result))
            self.assertNotIn("buy-id", response_text(result))
            self.assertTrue(result.preserve_manual_screen)
        calls = len(self.owner.calls)
        send("/choose buy 7")
        self.assertEqual(len(self.owner.calls), calls + 1)
        self.assertEqual(self.owner.calls[-1][1].text, "/choose buy 7")
        self.assertEqual(self.owner.calls[-1][1].action_target, "buy-id")
        self.processor.select_action(self.event, response.bound_actions[0].token)
        self.assertEqual(len(self.owner.calls), calls + 1)

    def test_manual_choice_for_managed_page_requires_delivery_and_live_generation(self):
        """Ручной выбор разделяет допуск и одноразовый токен с кнопкой карточки."""
        def page(label):
            return self.issue(IncomingResponse(text_content(label), manual_screen=True,
                view=ResponseView("manual"), suggested_actions=(
                    ReplyAction(label, "/choose 4", purpose=ActionPurpose.SELECTION, action_target=label),)))

        old = page("старая")
        self.assertTrue(old.view_delivery.start())
        old.view_delivery.finish("10")
        old.after_delivery(True)
        new = page("новая")
        self.assertTrue(new.view_delivery.start())
        new.view_delivery.finish(None)
        new.after_delivery(False)
        self.assertIn("старая", response_text(self.processor(replace(self.event, text="/help"))))
        new = page("новая")
        self.assertTrue(new.view_delivery.start())
        new.view_delivery.finish("11")
        new.after_delivery(True)
        self.processor(replace(self.event, text="/choose 4"))
        self.assertEqual(self.owner.calls[-1][1].action_target, "новая")
        count = len(self.owner.calls)
        self.processor.select_action(replace(self.event, callback_message_id="11"), new.bound_actions[0].token)
        self.assertEqual(len(self.owner.calls), count)

    def test_screen_help_button_and_invalid_command_preserve_unregistered_input(self):
        """При регистрации просмотр справки и ошибка номера сохраняют ввод имени."""
        event = replace(self.event, chat_id="2002", external_user_id="2002", text="/register")
        self.processor(event)
        screen = self.issue(IncomingResponse(text_content("Пришли имя."),
            manual_screen=True, suggested_actions=(ReplyAction("Отмена", "/cancel"), HELP_SECTION_ACTION)),
            event=event)
        screen.after_delivery(True)
        help_reply = self.processor.select_action(event, screen.bound_actions[1].token)
        self.assertIn("/cancel", response_text(help_reply))
        self.assertEqual(response_text(help_reply), response_text(self.processor(replace(event, text="/help"))))
        self.assertIn("недоступно", response_text(self.processor(replace(event, text="/confirm yes -1"))))
        self.processor(replace(event, text="Света"))
        with connect_database(self.path) as connection:
            user, _ = create_user_identity_service(connection).find_known_private_chat("telegram", "2002")
            self.assertEqual(user.display_name, "Света")

    def test_group_manual_actions_are_scoped_to_author_and_mode(self):
        """Номер группового экрана доступен только автору до выхода из режима."""
        group = replace(self.event, chat_id="-2400")
        self.processor(group)
        screen = self.issue(IncomingResponse(text_content("4. Выбрать"), manual_screen=True,
            suggested_actions=(ReplyAction("Выбрать", "/choose 4", action_target="row-4"),)), event=group)
        screen.after_delivery(True)
        request = replace(group, text="/choose 4")
        count = len(self.owner.calls)
        self.assertNotIn("Выбрать", response_text(self.processor(replace(request, external_user_id="3003"))))
        self.assertEqual(len(self.owner.calls), count)
        self.processor(replace(group, text="/exit"))
        self.assertIn("Открой раздел", response_text(self.processor(request)))
        self.assertEqual(len(self.owner.calls), count)

    def test_query_is_read_only_and_uses_the_same_description_in_both_channels(self):
        """Текст запроса /exit не выполняется, а действия не дублируются."""
        before = (len(self.owner.entries), len(self.owner.calls))
        for channel in ("telegram", "vk"):
            event = replace(self.event, channel=channel, text="/exit")
            self.assertEqual(self.processor.section_actions(event), (*self.owner.available, HELP_SECTION_ACTION))
            response = self.processor(replace(event, text="/choose"))
            self.assertEqual(response.suggested_actions, self.owner.available)
            self.assertEqual(response.bound_actions[0].scope, ActionScope.SECTION)
        self.assertEqual(len(self.owner.entries), before[0])
        self.assertEqual(len(self.owner.calls), before[1] + 2)
        self.assertEqual({read[1].channel for read in self.owner.reads}, {"telegram", "vk"})

    def test_empty_snapshot_is_distinct_from_unsupported_and_failure(self):
        """Пустой раздел не возвращает прежний каталог, сбой не маскируется."""
        self.owner.available = ()
        self.assertEqual(self.processor.section_actions(self.event), ())
        self.owner.read_error = RuntimeError("source unavailable")
        with self.assertRaisesRegex(RuntimeError, "source unavailable"):
            self.processor.section_actions(self.event)
        self.owner.read_error = None
        self.processor(replace(self.event, text="/exit"))
        self.assertIn("/selected", {action.command for action in self.processor.section_actions(self.event)})

    def test_unknown_foreign_and_revoked_context_do_not_query_owner(self):
        """Нижнее меню не раскрывается чужому автору или недоступному режиму."""
        self.assertIsNone(self.processor.section_actions(replace(self.event, external_user_id="other")))
        unknown = replace(self.event, chat_id="2002", external_user_id="2002", text="/start")
        first = self.processor.section_actions(unknown)
        self.assertEqual([action.command for action in first], ["/register", "/link", "/help"])
        welcome = self.processor(unknown)
        self.assertEqual(welcome.suggested_actions, first)
        self.assertEqual([action.label for action in welcome.bound_actions], ["Создать профиль", "У меня есть код", "Помощь"])
        self.assertEqual(self.owner.reads, [])
        self.processor(replace(self.event, text="/settings"))
        self.processor(replace(self.event, text="/disable selected"))
        self.owner.reads.clear()
        self.assertIn("/capabilities", {action.command for action in self.processor.section_actions(self.event)})
        self.assertEqual(self.owner.reads, [])

    def test_query_filters_unknown_owner_and_direct_confirmation_and_rejects_screen_scope(self):
        """Новая проекция не обходит проверку владельца и адресного ожидания."""
        self.owner.available = (
            ReplyAction("Чужое", "/name Новый", scope=ActionScope.SECTION),
            ReplyAction("Неизвестное", "/unregistered", scope=ActionScope.SECTION),
            ReplyAction("Подтвердить", "/confirm selected task 1 1 yes", scope=ActionScope.SECTION),
            *self.owner.available,
        )
        self.assertEqual(tuple(action.command for action in self.processor.section_actions(self.event)),
                         ("/choose first", "/help"))
        self.owner.available = (ReplyAction("Выбор", "/choose first"),)
        with self.assertRaisesRegex(ValueError, "belonging to a screen"):
            self.processor.section_actions(self.event)

    def test_profile_choice_requires_delivered_message_and_current_request(self):
        """Старый выбор доступа не исполняется до доставки и после отмены."""
        self.processor(replace(self.event, text="/settings"))
        choice = self.processor(replace(self.event, text="/disable"))
        button = next(action for action in choice.bound_actions if action.purpose == ActionPurpose.SELECTION)
        press = replace(self.event, callback_message_id="42")
        self.assertEqual(self.processor.select_action(press, button.token).callback_outcome.notice,
                         "Это меню уже устарело")
        self.assertTrue(choice.view_delivery.start())
        choice.view_delivery.finish("42")
        choice.after_delivery(True)
        self.processor(replace(self.event, text="/cancel"))
        self.assertEqual(self.processor.select_action(press, button.token).callback_outcome.notice,
                         "Это меню уже устарело")
        self.processor(replace(self.event, text="/disable"))
        self.assertIn("выключена", response_text(self.processor(replace(self.event, text="selected"))))

    def test_menu_label_executes_current_command_and_rejects_removed_action(self):
        """Подпись не исполняется как текст; исчезнувшее действие не запускается."""
        event = replace(self.event, channel="vk", text="Выбрать", menu_choice=True)
        self.processor(event)
        self.assertEqual(self.owner.calls[-1][1].text, "/choose first")
        before = len(self.owner.calls)
        self.owner.available = ()
        self.processor(event)
        self.assertEqual(len(self.owner.calls), before)

    def test_layout_and_navigation_metadata_reach_owner_and_bound_action(self):
        """Ядро не подменяет страницу перехода и ограничения адаптера."""
        limits = ActionLayoutLimits(30, 6, 5, 40)
        self.owner.available = (ReplyAction("Назад", "/choose page 2", scope=ActionScope.SECTION,
                                           purpose=ActionPurpose.NAVIGATION,
                                           destination=ScreenDestination("list", 2)),)
        response = self.processor(replace(self.event, text="/choose", action_layout=limits))
        self.assertIs(self.owner.layout, limits)
        self.assertEqual(response.bound_actions[0].destination, ScreenDestination("list", 2))
        self.assertEqual(response.bound_actions[0].purpose, ActionPurpose.NAVIGATION)

    def test_selection_requires_confirmed_message_and_preserves_stable_target(self):
        """Адресный выбор доступен лишь из доставленного поколения и один раз."""
        description = ReplyAction("11. Объект", "/choose stable-id", purpose=ActionPurpose.SELECTION)
        response = IncomingResponse(text_content("Выбери 11."), suggested_actions=(description,))
        self.assertEqual(self.issue(response).bound_actions, ())
        bound = self.issue(replace(response, view=ResponseView("selection")))
        button = bound.bound_actions[0]
        event = replace(self.event, text="/choose forged", callback_message_id="42")
        self.assertIn("больше недоступна", response_text(self.processor.select_action(event, button.token)))
        self.assertTrue(bound.view_delivery.start())
        bound.view_delivery.finish("42")
        self.processor.select_action(event, button.token)
        self.assertEqual(self.owner.calls[-1][1].text, "/choose stable-id")
        self.assertEqual(self.processor.select_action(event, button.token).callback_outcome.notice,
                         "Действие уже выбрано")

    def test_url_is_only_exposed_as_validated_bound_action(self):
        """Ссылка не регистрирует команду и отсутствует при отказе привязки."""
        response = IncomingResponse(text_content("Открой диалог."), suggested_actions=(
            ReplyAction("Бот", "/choose bot", url="https://example.com/bot"),
        ))
        bound = self.issue(response)
        self.assertEqual(bound.bound_actions[0].url, "https://example.com/bot")
        self.assertEqual(bound.bound_actions[0].token, "")
        self.assertEqual(bound.suggested_actions, ())
        rejected = self.issue(response, event=replace(self.event, external_user_id="other"))
        self.assertEqual(rejected.bound_actions, ())
        self.assertEqual(rejected.suggested_actions, ())
        stale = self.issue(replace(response, view=ResponseView(
            "missing", update=True, unavailable=text_content("Открой заново."),
        )))
        self.assertTrue(all(action.url is None for action in stale.bound_actions))
        self.assertIn("Помощь", {action.label for action in stale.bound_actions})
        self.assertTrue(all(action.url is None for action in stale.suggested_actions))

    def test_background_url_is_removed_after_context_change(self):
        """Поздний ответ не раскрывает URL-кнопку из завершённого режима."""
        delivered = []
        self.processor(replace(self.event, text="/choose"), delivered.append)
        delivery = self.owner.delivery
        response = IncomingResponse(text_content("Диалог."), suggested_actions=(
            ReplyAction("Бот", "/choose bot", url="https://example.com/bot"),
        ))
        delivery.send(self.event.reply_address, response)
        self.assertEqual(delivered[-1].response.bound_actions[0].url, "https://example.com/bot")
        self.processor(replace(self.event, text="/exit"))
        delivery.send(self.event.reply_address, response)
        self.assertEqual(delivered[-1].response.bound_actions, ())
        self.assertEqual(delivered[-1].response.suggested_actions, ())

    def test_background_navigation_is_removed_if_context_changes_while_reading_it(self):
        """Пересчёт фоновых кнопок не переносит их в режим, который успел смениться."""
        delivered = []
        self.processor(replace(self.event, text="/choose"), delivered.append)

        def leave():
            """Меняет ревизию после первой проверки фонового контекста."""
            self.owner.on_read = None
            self.processor(replace(self.event, text="/exit"))

        self.owner.on_read = leave
        response = IncomingResponse(text_content("Фоновый результат."), suggested_actions=(
            ReplyAction("Открыть", "/choose first"),
        ))
        with self.assertLogs("compadre_assistant.core.presentation.incoming.dispatcher", level="ERROR"):
            self.owner.delivery.send(self.event.reply_address, response)
        actual = delivered[-1].response
        self.assertEqual(response_text(actual), "Фоновый результат.")
        self.assertEqual(actual.suggested_actions, ())
        self.assertEqual(actual.bound_actions, ())

    def test_section_source_failure_preserves_content_and_does_not_publish_empty_menu(self):
        """Недоступный источник меню не блокирует содержательный ответ."""
        self.owner.read_error = RuntimeError("menu source unavailable")
        updates = []
        with self.assertLogs(level="ERROR"):
            response = self.processor(replace(self.event, text="/choose"),
                                      menu_update_handler=updates.append, defer_origin_menu=True)
        self.assertIn("Действия", response_text(response))
        deliveries = []

        def send(update):
            """Отмечает фактическую доставку ответа с необязательным меню."""
            deliveries.append((response_text(response), update))
            return True, None

        with self.assertLogs(level="ERROR"):
            self.assertTrue(self.processor.deliver_response_menu(self.event, updates.append, send))
        self.assertEqual(deliveries, [(response_text(response), None)])
        self.assertEqual(updates, [])
        self.assertIn("menu source unavailable", self.processor.menu_delivery_failures[self.event.reply_address])

    def test_old_owner_does_not_trigger_additional_action_context_reads(self):
        """Не перенесённый режим сохраняет прежний путь построения меню."""
        processor = ChannelMessageProcessor(database_path=self.path, capabilities=(FakeCapability(),))
        with patch.object(IncomingMessageDispatcher, "action_context",
                          side_effect=AssertionError("unexpected extra context read")):
            self.assertIsNone(processor.section_actions(self.event))

    def test_context_change_during_query_rejects_the_whole_snapshot(self):
        """Снимок старого раздела не публикуется после смены владельца режима."""
        def leave():
            """Завершает режим во время чтения действий."""
            self.owner.on_read = None
            self.processor(replace(self.event, text="/exit"))

        self.owner.on_read = leave
        with self.assertRaisesRegex(RuntimeError, "context changed"):
            self.processor.section_actions(self.event)

    def test_url_is_rejected_if_mode_revision_changes_between_context_snapshots(self):
        """Ссылка не переживает повторный вход между выполнением и привязкой."""
        original = IncomingMessageDispatcher.action_context
        reads = 0

        def changed(dispatcher, event):
            """Моделирует смену ревизии сразу после исходного снимка."""
            nonlocal reads
            context = original(dispatcher, event)
            reads += 1
            return context if reads == 1 else replace(context, mode_revision=context.mode_revision + 1)

        response = IncomingResponse(text_content("Диалог."), suggested_actions=(
            ReplyAction("Бот", "/choose bot", url="https://example.com/bot"),
        ))
        with patch.object(IncomingMessageDispatcher, "action_context", changed):
            rejected = self.issue(response)
        self.assertEqual(rejected.bound_actions, ())
        self.assertEqual(rejected.suggested_actions, ())

    def test_failed_replacement_keeps_previous_selection_and_never_activates_new_page(self):
        """Неудачная отправка нового экрана сохраняет привязку доставленной страницы."""
        def screen(target):
            """Описывает поколение адресного выбора со стабильной целью."""
            return IncomingResponse(text_content("Выбери номер или /cancel."), suggested_actions=(
                ReplyAction("1. Объект", f"/choose {target}", purpose=ActionPurpose.SELECTION),
            ), view=ResponseView("choice", cleanup_previous=True))

        first = self.issue(screen("first"))
        self.assertTrue(first.view_delivery.start())
        first.view_delivery.finish("42")
        replacement = self.issue(screen("second"))
        self.assertTrue(replacement.view_delivery.start())
        replacement.view_delivery.finish(None)
        event = replace(self.event, callback_message_id="42")
        self.processor.select_action(event, replacement.bound_actions[0].token)
        self.assertEqual(self.owner.calls, [])
        self.processor.select_action(event, first.bound_actions[0].token)
        self.assertEqual(self.owner.calls[-1][1].text, "/choose first")


if __name__ == "__main__":
    unittest.main()
