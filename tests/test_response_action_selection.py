"""Проверки безопасного выбора кнопок без SDK Telegram/VK."""

from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from compadre_assistant.bootstrap import ChannelMessageProcessor, create_user_identity_service
from compadre_assistant.core.data.sqlite.connection import connect_database
from compadre_assistant.core.data.sqlite.migration_runner import apply_migrations
from compadre_assistant.core.domain.users.entities import IncomingIdentity
from compadre_assistant.core.presentation.incoming.action_selection import ResponseActionStore
from compadre_assistant.core.presentation.incoming.dispatcher import IncomingMessageDispatcher
from compadre_assistant.core.presentation.incoming.events import ImageAttachment, IncomingEvent
from compadre_assistant.core.presentation.incoming.ports import (
    CallbackOutcome, CapabilityCommand, CapabilityHelp, ConfirmationAction, ConfirmationQueryResult, HelpSection,
    IncomingResponse, PendingConfirmation, ReplyAction,
)
from compadre_assistant.core.presentation.message_content import text_content
from tests.test_incoming_boundary import FakeCapability
from tests.response_assertions import response_text


class ResponseActionSelectionTest(unittest.TestCase):
    """Проверяет реальную SQLite identity, режим и входящий маршрут."""

    def setUp(self):
        directory = TemporaryDirectory(prefix="response-actions-")
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / "app.db"
        with connect_database(self.path) as connection:
            apply_migrations(connection)
            service = create_user_identity_service(connection)
            self.user = service.register_with_name(IncomingIdentity("telegram", "1001", "1001"), display_name="Первый")
        self.capability = FakeCapability()
        self.processor = ChannelMessageProcessor(database_path=self.path, capabilities=(self.capability,))
        self.event = IncomingEvent("telegram", "1001", "callback", "не команда", "1001")
        self.processor(replace(self.event, text="/settings"))

    def issue(self, command="/name Выбрано", label="Подпись", response=None):
        """Эмулирует явно заданные владельцем действия конкретного ответа."""
        response = response or IncomingResponse(text_content(command), suggested_actions=(ReplyAction(label, command),))
        with patch.object(IncomingMessageDispatcher, "execute", return_value=response):
            return self.processor(self.event)

    def name(self):
        """Читает имя без обновления identity."""
        with connect_database(self.path) as connection:
            return create_user_identity_service(connection).find_known_private_chat("telegram", "1001")[0].display_name

    def test_exact_command_and_opaque_token_ignore_label_and_callback_text(self):
        response = self.issue(label="/name Взлом")
        button = response.bound_actions[0]
        self.assertEqual(len(button.token), 32)
        self.assertNotIn("name", button.token)
        self.processor.select_action(replace(self.event, text="/name Подмена"), button.token)
        self.assertEqual(self.name(), "Выбрано")

    def test_callback_never_carries_image_into_the_registered_command(self):
        """Точная команда выполняется даже при ошибочной передаче вложения адаптером."""
        button = self.issue().bound_actions[0]
        with patch.object(ImageAttachment, "read_bytes", side_effect=AssertionError("unexpected download")) as read:
            event = replace(self.event, images=(ImageAttachment(lambda: b"photo"),))
            self.processor.select_action(event, button.token)
        read.assert_not_called()
        self.assertEqual(self.name(), "Выбрано")

    def test_foreign_chat_user_channel_and_missing_sender_cannot_consume_token(self):
        button = self.issue().bound_actions[0]
        for event in (replace(self.event, chat_id="2002"), replace(self.event, external_user_id="2002"),
                      replace(self.event, channel="vk"), replace(self.event, external_user_id=None)):
            self.assertIn("больше недоступна", response_text(self.processor.select_action(event, button.token)))
            self.assertEqual(self.name(), "Первый")
        self.processor.select_action(self.event, button.token)
        self.assertEqual(self.name(), "Выбрано")

    def test_invalid_tokens_never_execute_event_text(self):
        for token in (None, "", "/name Взлом", "x" * 32, "x" * 10000):
            self.processor.select_action(replace(self.event, text="/name Взлом"), token)
        self.assertEqual(self.name(), "Первый")

    def test_repeat_concurrent_clicks_execute_once(self):
        """Атомарно разрешает только одну из двух кнопок одного сообщения."""
        response = IncomingResponse(text_content("Выбор"), suggested_actions=(
            ReplyAction("Первый", "/name Синий"), ReplyAction("Второй", "/name Красный"),
        ))
        buttons = self.issue(response=response).bound_actions
        event = replace(self.event, callback_message_id="42")

        def choose(index):
            return self.processor.select_callback(replace(event, message_id=str(index)),
                                                  buttons[index % 2].token)

        with ThreadPoolExecutor(max_workers=8) as pool:
            outcomes = [item.callback_outcome for item in pool.map(choose, range(16))]
        self.assertEqual(outcomes.count(None), 1)
        self.assertEqual(outcomes.count(CallbackOutcome.ALREADY_SELECTED), 15)
        self.assertIn(self.name(), ("Синий", "Красный"))

    def test_consumed_action_notice_expires_and_remains_bound_to_the_original_source(self):
        """История кнопки не подтверждает нажатие чужому адресу и забывается по TTL."""
        now = [0.0]
        self.processor._response_actions = ResponseActionStore(ttl_seconds=10, clock=lambda: now[0])
        button = self.issue().bound_actions[0]
        event = replace(self.event, callback_message_id="42")
        self.processor.select_action(event, button.token)
        self.assertEqual(self.processor.select_action(event, button.token).callback_outcome,
                         CallbackOutcome.ALREADY_SELECTED)
        for foreign in (replace(event, callback_message_id="43"), replace(event, external_user_id="2002"),
                        replace(event, chat_id="2002")):
            self.assertIsNone(self.processor.select_action(foreign, button.token).callback_outcome)
        now[0] = 10
        self.assertIsNone(self.processor.select_action(event, button.token).callback_outcome)
        self.assertEqual(self.name(), "Выбрано")

    def test_enable_disable_choices_are_bound_to_the_current_pending_input(self):
        """Кнопка выбора выполняет точную команду и не действует повторно."""
        disable = self.processor(replace(self.event, text="/disable"))
        self.assertEqual(tuple(action.command for action in disable.suggested_actions),
                         ("/disable selected", "/cancel", "/help"))
        self.assertTrue(disable.view_delivery.start())
        disable.view_delivery.finish("42")
        disable.after_delivery(True)
        press = replace(self.event, callback_message_id="42")
        button = disable.bound_actions[0]
        self.processor.select_action(press, button.token)
        self.assertEqual(self.processor.select_action(press, button.token).callback_outcome,
                         CallbackOutcome.ALREADY_SELECTED)

        enable = self.processor(replace(self.event, text="/enable"))
        self.assertEqual(tuple(action.command for action in enable.suggested_actions),
                         ("/enable selected", "/cancel", "/help"))
        self.assertTrue(enable.view_delivery.start())
        enable.view_delivery.finish("43")
        enable.after_delivery(True)
        self.processor.select_action(replace(self.event, callback_message_id="43"), enable.bound_actions[0].token)
        self.processor(replace(self.event, text="/exit"))
        self.assertIn("/selected", response_text(self.processor(replace(self.event, text="/help"))))

    def test_sibling_action_is_consumed_but_other_response_survives(self):
        response = IncomingResponse(text_content("Выбор"), suggested_actions=(
            ReplyAction("Один", "/name Один"), ReplyAction("Два", "/name Два")))
        first = self.issue(response=response)
        second = self.issue()
        self.assertEqual(first.bound_actions[0].response_id, first.bound_actions[1].response_id)
        self.assertNotEqual(first.bound_actions[0].response_id, second.bound_actions[0].response_id)
        self.processor.select_action(self.event, first.bound_actions[0].token)
        self.processor.select_action(self.event, first.bound_actions[1].token)
        self.assertEqual(self.name(), "Один")
        self.processor.select_action(self.event, second.bound_actions[0].token)
        self.assertEqual(self.name(), "Выбрано")

    def test_restart_expiry_and_eviction_fail_closed(self):
        now = [0.0]
        self.processor._response_actions = ResponseActionStore(ttl_seconds=10, max_entries=1, clock=lambda: now[0])
        evicted = self.issue().bound_actions[0]
        current = self.issue().bound_actions[0]
        self.processor.select_action(self.event, evicted.token)
        now[0] = 10
        self.processor.select_action(self.event, current.token)
        fresh = self.issue().bound_actions[0]
        restarted = ChannelMessageProcessor(database_path=self.path, capabilities=(self.capability,))
        restarted.select_action(self.event, fresh.token)
        self.assertEqual(self.name(), "Первый")

    def test_callback_event_deduplication_is_atomic_bounded_and_expires(self):
        """Точный повтор события подавляется в пределах TTL и адреса."""
        now = [0.0]
        store = ResponseActionStore(ttl_seconds=10, max_entries=2, clock=lambda: now[0])
        with ThreadPoolExecutor(max_workers=4) as pool:
            responses = list(pool.map(store.accept_action_event, [self.event] * 8))
        self.assertEqual(responses.count(True), 1)
        self.assertTrue(store.accept_action_event(replace(self.event, channel="vk")))
        self.assertTrue(store.accept_action_event(replace(self.event, chat_id="2002")))
        self.assertTrue(store.accept_action_event(self.event))
        self.assertFalse(store.accept_action_event(self.event))
        now[0] = 10
        self.assertTrue(store.accept_action_event(self.event))

    def test_mode_round_trip_and_access_change_reject_old_button(self):
        button = self.issue().bound_actions[0]
        self.processor(replace(self.event, text="/selected"))
        self.processor(replace(self.event, text="/exit"))
        self.processor.select_action(self.event, button.token)
        self.assertEqual(self.name(), "Первый")
        self.processor(replace(self.event, text="/settings"))
        button = self.issue().bound_actions[0]
        self.processor(replace(self.event, text="/selected"))
        self.processor.select_action(self.event, button.token)
        self.assertEqual(self.name(), "Первый")

    def test_mode_command_requires_active_owner_for_text_and_button(self) -> None:
        """Оба пути пропускают команду только в активный и доступный режим."""
        other = FakeCapability("other", "/other")
        self.capability._descriptor = replace(
            self.capability.descriptor,
            help=CapabilityHelp(sections=(HelpSection(
                "Действия", (CapabilityCommand("/run_selected", (), "выполнить действие"),)
            ),)),
        )
        self.processor = ChannelMessageProcessor(
            database_path=self.path, capabilities=(self.capability, other)
        )
        command = "/run_selected argument"

        def send(text: str) -> str:
            return response_text(self.processor(replace(self.event, text=text)))

        unregistered = replace(self.event, chat_id="2002", external_user_id="2002", text=command)
        self.assertIn("Создать профиль", {action.label for action in self.processor(unregistered).bound_actions})
        self.assertIn("Открой раздел", send(command))
        send("/other")
        self.assertIn("Открой раздел", send(command))
        self.assertFalse(other.calls)
        self.assertFalse(self.capability.calls)
        self.assertFalse(self.issue(command).bound_actions)

        send("/selected")
        send("/name")
        self.assertEqual(send(command), "Тестовый ответ")
        self.assertIn("нечего отменять", send("/cancel"))
        self.assertEqual(self.name(), "Первый")
        button = self.issue(command).bound_actions[0]
        self.assertEqual(
            response_text(self.processor.select_action(self.event, button.token)),
            "Тестовый ответ",
        )
        self.assertEqual([event.text for _, event in self.capability.calls], [command, command])

        button = self.issue(command).bound_actions[0]
        send("/other")
        self.assertIn("больше недоступна", response_text(self.processor.select_action(self.event, button.token)))
        self.assertIn("Открой раздел", send(command))
        send("/selected")
        button = self.issue(command).bound_actions[0]
        other_chat = replace(self.event, chat_id="2002", text="/settings")
        self.processor(other_chat)
        self.processor(replace(other_chat, text="/disable selected"))
        self.assertIn("больше недоступна", response_text(self.processor.select_action(self.event, button.token)))
        self.assertIn("лично выключена", send(command))
        self.assertEqual(len(self.capability.calls), 2)
        self.assertFalse(other.calls)

    def test_owner_change_rejects_old_button(self):
        button = self.issue().bound_actions[0]
        with connect_database(self.path) as connection:
            service = create_user_identity_service(connection)
            other = service.register_with_name(IncomingIdentity("vk", "2002", "2002"), display_name="Другой")
            connection.execute("UPDATE external_identities SET app_user_id = ? WHERE channel = 'telegram'", (other.id,))
            connection.commit()
        self.processor.select_action(self.event, button.token)
        self.assertEqual(self.name(), "Другой")

    def test_cancel_cannot_cancel_replaced_pending_input(self):
        self.processor(replace(self.event, text="/name"))
        button = self.issue(command="/cancel").bound_actions[0]
        self.processor(replace(self.event, text="/link"))
        pending = self.processor._pending_inputs.get(self.event.reply_address)
        self.processor.select_action(self.event, button.token)
        self.assertEqual(self.processor._pending_inputs.get(self.event.reply_address), pending)

    def confirmation(self):
        """Создаёт публичный снимок адресного ожидания."""
        action = ConfirmationAction("core:identity:1:1:yes", "Перенести", "/confirm yes")
        pending = PendingConfirmation("core", "identity", 1, 1, self.event.reply_address, (action,))
        return action, pending

    def test_confirmation_requires_exact_live_owner_operation_id_version_state(self):
        action, pending = self.confirmation()
        for changed in (None, replace(pending, owner_id="other"), replace(pending, operation="other"),
                        replace(pending, confirmation_id=2), replace(pending, version=2),
                        replace(pending, actions=())):
            with self.subTest(changed=changed):
                with patch.object(IncomingMessageDispatcher, "_action_confirmations",
                                  return_value=ConfirmationQueryResult("complete", (pending,))):
                    button = self.issue(response=IncomingResponse(text_content("Ожидание"), actions=(action,))).bound_actions[0]
                with patch.object(IncomingMessageDispatcher, "_action_confirmations",
                                  return_value=ConfirmationQueryResult("complete", (changed,) if changed else ())):
                    with patch.object(IncomingMessageDispatcher, "execute") as execute:
                        self.processor.select_action(self.event, button.token)
                        execute.assert_not_called()

    def test_compact_confirmation_keeps_full_labels_and_checks_version_after_page_turn(self):
        """Короткие решения на основной панели сохраняют описания и адресную проверку."""
        from compadre_assistant.core.presentation.incoming.action_contracts import ActionLayoutLimits

        self.event = replace(self.event, action_layout=ActionLayoutLimits(30, 6, 5, 40, compact_menu=True))
        approve, pending = self.confirmation()
        approve = replace(approve, label="Принять предложение по статье", button_label="Принять")
        cancel = replace(approve, action_id="cancel", command="/confirm no", label="Отменить запрос по статье",
                         button_label="Отменить")
        pending = replace(pending, actions=(approve, cancel))
        items = (ReplyAction("Следующий раздел", "/start"), ReplyAction("Выйти из режима", "/exit"),
                 ReplyAction("Помощь", "/help"))
        current = ConfirmationQueryResult("complete", (pending,))
        with patch.object(IncomingMessageDispatcher, "_action_confirmations", return_value=current) as query:
            response = self.issue(response=IncomingResponse(text_content("Статья и последствия решения"),
                                  actions=pending.actions, suggested_actions=items, manual_screen=True))
            response.after_delivery(True)
            self.assertEqual([a.label for a in response.bound_actions], ["Принять", "Отменить", "Ещё…", "Помощь"])
            help_text = response_text(self.processor(replace(self.event, text="/help")))
            self.assertIn(approve.label, help_text)
            self.assertIn(cancel.label, help_text)
            more = self.processor.select_action(self.event, response.bound_actions[2].token)
            more.after_delivery(True)
            query.return_value = ConfirmationQueryResult("complete", (replace(pending, version=pending.version + 1),))
            denied = self.processor(replace(self.event, text="/confirm yes", message_id="stale-revision"))
            self.assertIn("Подтверждение недоступно", response_text(denied))

    def test_confirmation_routes_exact_command_and_invalidates_other_response(self):
        action, pending = self.confirmation()
        with patch.object(IncomingMessageDispatcher, "_action_confirmations",
                          return_value=ConfirmationQueryResult("complete", (pending,))):
            response = IncomingResponse(text_content("Выбор"), actions=(action,))
            first, second = self.issue(response=response), self.issue(response=response)
            with patch.object(IncomingMessageDispatcher, "execute", return_value=IncomingResponse(text_content("OK"))) as execute:
                self.processor.select_action(self.event, first.bound_actions[0].token)
                self.processor.select_action(self.event, second.bound_actions[0].token)
                execute.assert_called_once()
                self.assertEqual(execute.call_args.args[0].text, action.command)

    def test_partial_snapshot_cannot_issue_or_execute_confirmation(self):
        action, pending = self.confirmation()
        response = IncomingResponse(text_content("Ожидание"), actions=(action,))
        with patch.object(IncomingMessageDispatcher, "_action_confirmations",
                          return_value=ConfirmationQueryResult("complete", (pending,))):
            button = self.issue(response=response).bound_actions[0]
        with patch.object(IncomingMessageDispatcher, "_action_confirmations",
                          return_value=ConfirmationQueryResult("unavailable", (pending,))):
            self.assertFalse(self.issue(response=response).bound_actions)
            with patch.object(IncomingMessageDispatcher, "execute") as execute:
                self.processor.select_action(self.event, button.token)
                execute.assert_not_called()

    def test_confirmation_label_may_differ_but_id_and_command_must_match(self):
        """Уточнение подписи допустимо, подмена ID или команды не выдаёт token."""
        action, pending = self.confirmation()
        with patch.object(IncomingMessageDispatcher, "_action_confirmations",
                          return_value=ConfirmationQueryResult("complete", (pending,))):
            for changed in (replace(action, action_id="other"),
                            replace(action, command="/confirm no")):
                self.assertFalse(self.issue(response=IncomingResponse(
                    text_content("Выбор"), actions=(changed,))).bound_actions)
            response = self.issue(response=IncomingResponse(text_content("Выбор"),
                actions=(replace(action, label="Короткая подпись"),)))
            with patch.object(IncomingMessageDispatcher, "execute",
                              return_value=IncomingResponse(text_content("OK"))) as execute:
                self.processor.select_action(self.event, response.bound_actions[0].token)
                execute.assert_called_once()
                self.assertEqual(execute.call_args.args[0].text, action.command)

    def test_no_confirmation_bypass_or_unknown_command_as_suggestion(self):
        action, _ = self.confirmation()
        self.assertFalse(self.issue(command=action.command).bound_actions)
        self.assertFalse(self.issue(command="/unknown").bound_actions)
        self.assertFalse(self.issue(response=IncomingResponse(text_content("Нет"), actions=(action,))).bound_actions)

    def test_background_actions_keep_original_identity_and_reject_changed_context(self):
        self.capability._descriptor = replace(
            self.capability.descriptor,
            help=CapabilityHelp(sections=(HelpSection(
                "Действия", (CapabilityCommand("/rename_selected", (), "выполнить действие"),)
            ),)),
        )
        self.processor = ChannelMessageProcessor(database_path=self.path, capabilities=(self.capability,))
        self.processor(replace(self.event, text="/selected"))
        delivered = []
        self.processor(self.event, delivered.append)
        delivery = self.capability.delivery
        response = IncomingResponse(text_content("Действие"), suggested_actions=(
            ReplyAction("Действие", "/rename_selected Фон"),
        ))
        delivery.send(self.event.reply_address, response)
        self.assertTrue(delivered[-1].response.bound_actions)
        button = delivered[-1].response.bound_actions[0]
        self.processor.select_action(self.event, button.token)
        self.assertEqual(self.capability.calls[-1][1].text, "/rename_selected Фон")
        self.processor(replace(self.event, text="/exit"))
        delivery.send(self.event.reply_address, response)
        self.assertFalse(delivered[-1].response.bound_actions)


if __name__ == "__main__":
    unittest.main()
