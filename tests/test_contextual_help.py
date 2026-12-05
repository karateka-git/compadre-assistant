"""Матрица контекстной справки через публичный вход диспетчера."""

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from unittest.mock import Mock
import unittest

from compadre_assistant.capabilities.obsidian.presentation.commands import obsidian_descriptor
from compadre_assistant.capabilities.ai.domain.use_cases.ask_question import AskAnswer
from compadre_assistant.capabilities.ai.presentation.handler import AiCapability
from compadre_assistant.capabilities.settings.presentation.handler import SettingsCapability
from compadre_assistant.core.domain.chat_modes import ChatMode, ChatModeKey
from compadre_assistant.core.domain.users.entities import AppUser, IncomingIdentity, IdentityRebindConfirmation
from compadre_assistant.core.presentation.incoming.dispatcher import IncomingMessageDispatcher
from compadre_assistant.core.presentation.incoming.pending_input import PendingInputStore
from compadre_assistant.core.presentation.incoming.ports import ConfirmationQueryResult
from compadre_assistant.core.presentation.incoming.registry import CapabilityRegistry
from tests.capability_preference_helpers import MemoryCapabilityPreferences
from tests.test_confirmation_snapshot import QueryCapability
from tests.test_pending_input import InputCapability
from tests.test_incoming_boundary import FakeCapability, MemoryChatModes, _private_event as _event
from tests.response_assertions import response_text


class HelpCapability(QueryCapability, InputCapability):
    """Объявляет настоящий каталог Obsidian и наблюдаемые нейтральные ports."""


class ContextualHelpTest(unittest.TestCase):
    """Проверяет контекст, права, TTL и независимость просмотра от исполнения."""

    def setUp(self):
        """Собирает профиль с Obsidian, Ask и дополнительным эффективным входом."""
        self.now = datetime(2026, 10, 27, tzinfo=UTC)
        self.store = PendingInputStore(lambda: self.now)
        self.identity = Mock()
        self.identity.resolve.return_value = AppUser(23, "Имя")
        self.identity.get_pending_rebind.return_value = None
        self.identity.find_known_private_chat.side_effect = lambda channel, chat: (
            (self.identity.resolve.return_value, IncomingIdentity(channel, chat, chat))
            if self.identity.resolve.return_value is not None else None
        )
        self.identity.has_known_chat_address.return_value = False
        self.identity.list_known_private_chats.return_value = ()
        self.obsidian = HelpCapability()
        self.obsidian._descriptor = replace(obsidian_descriptor(), enabled_by_default=True)
        question = Mock()
        question.execute.return_value = AskAnswer("Ответ модели", False)
        self.ask = AiCapability(question, Mock())
        self.other = FakeCapability("other", "/other")
        self.settings = SettingsCapability(linked_channels=lambda _user_id: frozenset())
        self.preferences = MemoryCapabilityPreferences()
        self.modes = MemoryChatModes()
        self.key = ChatModeKey(23, "telegram", "101")
        self.registry = CapabilityRegistry((self.obsidian, self.ask, self.other, self.settings))
        self.dispatcher = self.build()

    def build(self):
        """Внедряет общий каталог, не открывая предметные repositories."""
        return IncomingMessageDispatcher(registry=self.registry, user_identity_service=self.identity,
            chat_mode_repository=self.modes, capability_preference_repository=self.preferences,
            pending_inputs=self.store)

    def send(self, command="/help", chat="101", channel="telegram"):
        """Возвращает текст результата настоящего маршрута."""
        return response_text(self.dispatcher.execute(_event(command, chat, channel)))

    def rebind(self):
        """Задаёт актуальное адресное действие ядра в исходном чате."""
        self.identity.get_pending_rebind.return_value = IdentityRebindConfirmation(
            4, 23, 24, "telegram", "101", "101", "hash", self.now + timedelta(minutes=10))

    def test_unknown_and_registration_overlay(self):
        """До профиля доступны два действия, а регистрация заменяет их вводом имени."""
        self.identity.resolve.return_value = None
        text = self.send()
        for command in ("/register", "/link", "/link <code>"):
            self.assertIn(command, text)
        for command in ("/status", "/name", "/ask", "/obsidian", "/cancel", "/confirm"):
            self.assertNotIn(command, text)
        self.send("/register")
        pending = self.store.get(_event("x").reply_address)
        text = self.send()
        self.assertIn("Регистрация не завершена", text)
        self.assertIn("/cancel", text)
        self.assertNotIn("/link", text)
        self.assertEqual(self.store.get(pending.chat_key), pending)
        self.identity.register_with_name.assert_not_called()
        self.send("/cancel")
        self.assertNotIn("/cancel", self.send())

    def test_settings_screen_keeps_manual_commands_in_help(self):
        """В личном чате действия настроек видны на кнопках, а синтаксис — в справке."""
        for channel in ("telegram", "vk"):
            with self.subTest(channel=channel):
                response = self.dispatcher.execute(_event("/settings", "101", channel))
                self.assertIn("Настройки открыты. Профиль: Имя.", response_text(response))
                self.assertIn("Личные возможности", response_text(response))
                commands = {action.command for action in response.suggested_actions}
                help_text = self.send(channel=channel)
                for command in ("/name", "/connect", "/capabilities", "/help", "/exit"):
                    self.assertIn(command, commands)
                    self.assertIn(command, help_text)

    def test_main_lists_entries_without_subject_commands(self):
        """Основной режим показывает входы, но не внутренние команды возможностей."""
        text = self.send()
        for command in ("/settings", "/obsidian", "/ai", "/other"):
            self.assertIn(command, text)
        for command in ("/name", "/capabilities", "/connect", "/ask", "/vault_sync", "/reanalyze", "/cancel", "/confirm"):
            self.assertNotIn(command, text)
        self.assertFalse(self.other.entries)

    def test_active_mode_hides_other_entries_but_preserves_manual_access(self):
        """Активный каталог не расширяет общую справку; скрытый вход остаётся рабочим."""
        self.modes.save(ChatMode(self.key, "obsidian"))
        text = self.send()
        for command in ("/vault_sync", "/reanalyze", "/exit", "/help"):
            self.assertIn(command, text)
        for command in ("/status", "/capabilities", "/connect", "/ask", "/name", "/enable", "/other", "/confirm", "/cancel"):
            self.assertNotIn(command, text)
        self.assertIn("/other", self.send(chat="other"))
        self.assertEqual(self.modes.get(self.key).capability_id, "obsidian")
        self.send("/other")
        self.assertTrue(self.other.entries)

    def test_unavailable_modes_and_effective_alternatives(self):
        """Выключенный, серверно недоступный и неизвестный режимы имеют отдельную ветку."""
        for reason in ("personal", "server", "unknown"):
            with self.subTest(reason=reason):
                self.modes.save(ChatMode(self.key, "missing" if reason == "unknown" else "obsidian"))
                self.preferences.rows[(23, "obsidian")] = reason != "personal"
                if reason == "server":
                    self.registry = CapabilityRegistry((self.ask, self.other, self.settings), (self.obsidian.descriptor,))
                    self.dispatcher = self.build()
                text = self.send()
                self.assertIn("недоступен", text)
                self.assertIn("лично выключена" if reason == "personal" else "недоступна на сервере", text)
                self.assertIn("/exit", text)
                self.assertIn("/ai", text)
                self.assertNotIn("/vault_sync", text)
                self.assertNotIn("/obsidian", text)
                self.assertIn("/settings", text)

    def test_pending_is_preserved_until_expired_disabled_or_context_changed(self):
        """Просмотр сохраняет ID и срок, но удаляет ввод, который уже нельзя исполнить."""
        self.modes.save(ChatMode(self.key, "obsidian"))
        for invalidation in ("ttl", "disabled", "mode", "profile"):
            with self.subTest(invalidation=invalidation):
                self.identity.resolve.return_value = AppUser(23, "Имя")
                self.preferences.rows[(23, "obsidian")] = True
                self.modes.save(ChatMode(self.key, "obsidian"))
                pending = self.store.begin(_event("x").reply_address, "obsidian", "article", app_user_id=23,
                                           required_mode="obsidian", value_label="ID статьи Obsidian")
                text = self.send()
                self.assertIn("Ожидается ID статьи Obsidian", text)
                self.assertIn("/cancel", text)
                self.assertEqual(self.store.get(pending.chat_key), pending)
                if invalidation == "ttl": self.now += timedelta(minutes=10)
                elif invalidation == "disabled": self.preferences.rows[(23, "obsidian")] = False
                elif invalidation == "mode": self.modes.clear(self.key)
                else: self.identity.resolve.return_value = AppUser(24, "Другой")
                self.assertNotIn("/cancel", self.send())
                self.assertIsNone(self.store.get(pending.chat_key))
        self.assertFalse(self.obsidian.values)

    def test_ask_and_unknown_link_show_current_expected_value(self):
        """Вопрос в режиме ИИ и код до регистрации показывают ожидаемое значение."""
        self.send("/ai")
        self.send("/ask")
        text = self.send()
        self.assertIn("Ожидается вопрос для модели", text)
        self.assertIn("/ask", text)
        self.assertNotIn("/vault_sync", text)
        self.assertIn("/cancel", text)
        self.assertEqual(self.modes.get(self.key).capability_id, "ai")
        self.identity.resolve.return_value = None
        self.send("/link")
        text = self.send()
        self.assertIn("Ожидается код привязки", text)
        self.assertNotIn("/register", text)
        self.assertIn("/cancel", text)

    def test_confirmations_complete_incomplete_and_pre_profile(self):
        """Справка называет решения и разрешает профилю перечитать неполный список."""
        self.rebind()
        self.modes.save(ChatMode(self.key, "obsidian"))
        for registered, complete in ((True, True), (True, False), (False, True)):
            with self.subTest(registered=registered, complete=complete):
                self.identity.resolve.return_value = AppUser(23, "Имя") if registered else None
                self.obsidian.query.return_value = ConfirmationQueryResult("complete" if complete else "unavailable")
                text = self.send()
                self.assertIn("Перенести аккаунт", text)
                self.assertIn("Отменить перенос", text)
                self.assertNotIn("/confirm core identity", text)
                self.assertEqual("/confirm —" in text, registered)
                self.assertEqual("неполный" in text, not complete)
        self.identity.confirm_rebind.assert_not_called()
        self.identity.cancel_rebind.assert_not_called()

    def test_help_does_not_grant_access_after_preferences_change(self):
        """Показанный вход повторно проверяет доступ при следующем вызове."""
        self.assertIn("/other", self.send())
        self.preferences.rows[(23, "other")] = False
        self.assertIn("лично выключена", self.send("/other"))
        self.assertFalse(self.other.entries)

    def test_active_ask_disabled_and_no_available_entries(self):
        """Личный запрет скрывает команды режима, пустой каталог даёт следующий шаг."""
        self.modes.save(ChatMode(self.key, "ai"))
        self.preferences.rows[(23, "ai")] = False
        self.assertNotIn("/ask", self.send())
        self.modes.clear(self.key)
        self.preferences.rows[(23, "obsidian")] = False
        self.preferences.rows[(23, "other")] = False
        text = self.send()
        self.assertIn("/settings", text)
        self.assertNotIn("/obsidian", text)
        self.assertNotIn("/ai", text)

    def test_unavailable_pending_owner_and_adjacent_chats(self):
        """Серверное отключение убирает ожидание только проверяемого чата."""
        pending = self.store.begin(_event("x").reply_address, "obsidian", "article", app_user_id=23)
        adjacent = self.store.begin(_event("x", "adjacent").reply_address, "core", "profile_name", app_user_id=23)
        self.registry = CapabilityRegistry((self.ask,), (self.obsidian.descriptor,))
        self.dispatcher = self.build()
        self.assertNotIn("/cancel", self.send())
        self.assertIsNone(self.store.get(pending.chat_key))
        self.assertEqual(self.store.get(adjacent.chat_key), adjacent)
        self.assertIn("/cancel", self.send(chat="adjacent"))
        self.assertNotIn("/cancel", self.send(channel="vk"))

    def test_empty_incomplete_snapshot_offers_reread_without_decision(self):
        """Неудачный опрос без известных действий остаётся явной неполнотой."""
        self.modes.save(ChatMode(self.key, "obsidian"))
        self.obsidian.query.return_value = ConfirmationQueryResult("unavailable")
        text = self.send()
        self.assertIn("Не удалось получить полный список", text)
        self.assertIn("/confirm — показать актуальные действия без выбора решения", text)

    def test_saved_one_shot_is_not_an_active_mode(self):
        """Сохранённый одноразовый режим даёт выход и рабочие входы."""
        one_shot = FakeCapability("one_shot", "/once")
        one_shot._descriptor = replace(one_shot.descriptor, persistent_mode=False)
        self.registry = CapabilityRegistry((self.ask, self.obsidian, one_shot, self.settings))
        self.dispatcher = self.build()
        self.modes.save(ChatMode(self.key, "one_shot"))
        text = self.send()
        self.assertIn("Сохранённый режим one_shot устарел", text)
        self.assertIn("/exit", text)
        self.assertIn("/ai", text)
        self.assertIn("/obsidian", text)
        self.assertIn("/settings", text)
        self.assertNotIn("Команды режима one_shot", text)
        self.assertNotIn("Не удалось получить", text)
        self.assertNotIn("/confirm", text)
        self.assertEqual(self.modes.get(self.key).capability_id, "one_shot")
