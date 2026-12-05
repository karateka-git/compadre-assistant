"""Проверяет текстовые последовательности через процессор и настоящую SQLite."""

from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
import re
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock

from tests.ask_memory_helpers import MemoryAskRepository
from compadre_assistant.core.presentation.incoming.ports import CallbackOutcome
from compadre_assistant.bootstrap import ChannelMessageProcessor
from compadre_assistant.capabilities.obsidian.domain.reviews.confirmation import ObsidianProposalConfirmationService
from compadre_assistant.capabilities.obsidian.data.sqlite.obsidian_proposal_repository import SQLiteObsidianProposalRepository
from compadre_assistant.capabilities.ai.domain.use_cases.ask_question import AskQuestion
from compadre_assistant.capabilities.ai.presentation.handler import AiCapability
from compadre_assistant.capabilities.obsidian.data.sqlite.analysis_result_repository import SQLiteArticleAnalysisResultRepository
from compadre_assistant.capabilities.obsidian.data.sqlite.article_repository import SQLiteArticleRepository
from compadre_assistant.capabilities.obsidian.data.sqlite.processing_error_repository import SQLiteProcessingErrorRecorder
from compadre_assistant.capabilities.obsidian.domain.articles.analyzing import AnalyzeArticleUseCase
from compadre_assistant.capabilities.obsidian.domain.articles.processing import ProcessArticleUrlUseCase
from compadre_assistant.capabilities.obsidian.presentation.processing import ObsidianMessageHandler
from compadre_assistant.core.data.sqlite.connection import connect_database
from compadre_assistant.core.data.sqlite.migration_runner import apply_migrations
from compadre_assistant.core.presentation.incoming.events import IncomingEvent
from tests.response_assertions import response_text
from tests.test_message_rendering import _HtmlReader
from compadre_assistant.presentation.telegram.rendering import render_telegram_content
from compadre_assistant.presentation.vk.rendering import render_vk_content
from tests.test_process_incoming_message import FakeVaultSelectionManager, _test_vault
from tests.test_telegram_flow_smoke import FakeArticleHtmlFetcher, FakeArticleTextExtractor, FakeArticleAnalyzer


class TextCommandSequencesTest(unittest.TestCase):
    """Связывает общие команды, реальные use cases и изоляцию сообщений."""

    def setUp(self):
        """Создаёт БД без профилей, подменяя только сеть и выбранное хранилище."""
        directory = TemporaryDirectory(prefix="text-sequences-")
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / "app.db"
        self.connection = self.enterContext(connect_database(self.path))
        apply_migrations(self.connection)
        self.fetcher = FakeArticleHtmlFetcher()
        self.analyzer = FakeArticleAnalyzer()
        repository = SQLiteArticleRepository(self.connection)
        errors = SQLiteProcessingErrorRecorder(self.connection)
        self.manager = FakeVaultSelectionManager(selected=_test_vault(1))
        self.confirmations = ObsidianProposalConfirmationService(
            proposal_repository=SQLiteObsidianProposalRepository(self.connection),
            vault_repository=Mock(), lease_repository=Mock(), github_gateway=Mock())
        self.obsidian = ObsidianMessageHandler(
            article_url_use_case=ProcessArticleUrlUseCase(
                article_repository=repository, html_fetcher=self.fetcher,
                text_extractor=FakeArticleTextExtractor(), error_recorder=errors),
            article_analysis_use_case=AnalyzeArticleUseCase(
                article_repository=repository, analyzer=self.analyzer,
                analysis_result_repository=SQLiteArticleAnalysisResultRepository(self.connection),
                error_recorder=errors),
            vault_selection_manager=self.manager,
            obsidian_confirmation_service=self.confirmations,
        )
        self.model = Mock()
        self.model.answer.return_value = "Ответ модели"
        self.ask = AiCapability(AskQuestion(model=self.model, memory=MemoryAskRepository()), Mock())
        self.now = datetime.now(timezone.utc)
        self.sequence = 0
        self.restart()

    def restart(self, *, ask_enabled=True):
        """Пересоздаёт процессный ввод, оставляя профиль и режим в SQLite."""
        self.processor = ChannelMessageProcessor(
            database_path=self.path,
            capabilities=(self.obsidian, self.ask) if ask_enabled else (self.obsidian,),
            disabled_capabilities=() if ask_enabled else (self.ask.descriptor,),
        )
        # Управляем только временем; ввод создаётся штатными командами процессора.
        self.processor._pending_inputs._clock = lambda: self.now

    def send(self, text, channel="telegram", chat="101", user="101"):
        """Отправляет очередное сообщение с новым ID через штатный core scope."""
        self.sequence += 1
        return self.processor(IncomingEvent(channel, chat, str(self.sequence), text, user))

    def say(self, text, **address):
        """Возвращает текст ответа на очередное сообщение."""
        return response_text(self.send(text, **address))

    def register(self, name="Первый", **address):
        """Создаёт профиль только публичной последовательностью из двух сообщений."""
        self.assertIn("Как к тебе обращаться", self.say("/register", **address))
        self.assertIn("Регистрация завершена", self.say(name, **address))

    def code(self, **address):
        """Извлекает из ответа точный код для ручной привязки другого канала."""
        self.say("/settings", **address)
        match = re.search(r"Код привязки: ([\w-]+)", self.say("/connect telegram" if address.get("channel") == "vk" else "/connect vk", **address))
        self.assertIsNotNone(match)
        return match.group(1)

    def profile_names(self):
        """Читает сохранённый результат регистрации и переименования."""
        return [row[0] for row in self.connection.execute("SELECT display_name FROM app_users ORDER BY id")]

    def test_registration_retry_cancel_restart_and_no_implicit_name(self):
        """До принятия имени нет записи, старый обход обычным текстом отсутствует."""
        self.assertNotIn("/ask", self.say("/help"))
        self.say("/register Имя")
        self.assertEqual(self.profile_names(), [])
        self.say("/register")
        retry = self.send("https://example.com")
        self.assertIn("Имя не принято", response_text(retry))
        self.assertIn("Отмена", {action.label for action in retry.bound_actions})
        self.assertNotIn("/cancel", response_text(retry))
        self.assertEqual(self.profile_names(), [])
        self.assertIn("Регистрация не завершена", self.say("/help"))
        self.assertIn("Ввод отменён", self.say("/cancel"))
        self.say("Имя без ожидания")
        self.assertEqual(self.profile_names(), [])
        self.say("/register")
        self.restart()
        self.say("Имя после перезапуска")
        self.assertEqual(self.profile_names(), [])
        self.register()
        self.assertIn("уже зарегистрирован", self.say("/register"))
        self.say("Другое имя без команды")
        self.assertEqual(self.profile_names(), ["Первый"])

    def test_core_direct_and_prompted_commands_across_linked_channels(self):
        """Коды, имена и выбор возможностей сохраняются между независимыми scopes."""
        self.register()
        code = self.code()
        self.assertIn("следующим сообщением", self.say("/link", channel="vk"))
        self.assertIn("Код привязки не принят", self.say("wrong", channel="vk"))
        self.assertIn("привязал", self.say(code, channel="vk"))
        self.say("/settings", channel="vk")
        self.assertIn("уже привязан", self.say("/connect vk"))
        self.say("/name")
        for info in ("/help", "/status", "/capabilities", "/start"):
            self.say(info)
        self.assertIn("Имя не принято", self.say("x" * 81))
        self.say("Новое имя")
        self.assertIn("Новое имя", self.say("/status", channel="vk"))
        self.say("/name Прямое имя", channel="vk")
        self.assertEqual(self.profile_names(), ["Прямое имя"])
        self.say("/enable")
        self.assertIn("Пришли ID", self.say("missing"))
        self.say("obsidian")
        self.say("/obsidian")
        self.say("/disable", channel="vk")
        self.say("obsidian", channel="vk")
        self.assertIn("недоступен", self.say("/help"))
        self.say("/enable obsidian", channel="vk")
        self.assertIn("Команды режима obsidian", self.say("/help"))
        self.say("/disable obsidian", channel="vk")
        self.assertIn("выключена", self.say("https://example.com/article"))
        self.assertFalse(self.fetcher.calls)

    def test_unregistered_telegram_can_link_existing_vk_profile(self):
        """До регистрации обратная привязка принимает прямую команду с кодом."""
        self.register("Профиль VK", channel="vk")
        self.assertIn("Создать профиль", {action.label for action in self.send("/settings").bound_actions})
        self.assertIn("привязал", self.say("/link " + self.code(channel="vk")))
        self.assertIn("Профиль VK", self.say("/settings"))
        self.assertEqual(self.profile_names(), ["Профиль VK"])

    def test_ask_and_reanalyze_keep_subject_pipeline_and_mode(self):
        """Ask требует явной смены режима, а повторный анализ сохраняет сценарий."""
        self.register()
        self.say("/settings")
        self.say("/enable obsidian")
        self.say("/obsidian")
        self.assertIn("Анализ готов", self.say("https://example.com/article"))
        self.assertIn("Использую сохранённый анализ", self.say("https://example.com/article"))
        self.assertEqual(len(self.fetcher.calls), 1)
        outside_ai = self.send("/ask")
        self.assertEqual({action.label for action in outside_ai.bound_actions}, {"Режим ИИ", "Помощь"})
        self.assertNotIn("/ai", response_text(outside_ai))
        self.model.answer.assert_not_called()
        self.say("/ai")
        self.say("/ask")
        self.assertEqual(self.say("  "), "Вопрос пуст. Пришли непустой вопрос или нажми «Отмена».")
        self.assertEqual(self.say("Вопрос"), "Ответ модели")
        self.assertEqual(self.say("/ask Второй"), "Ответ модели")
        self.assertEqual(self.model.answer.call_count, 2)
        outside_obsidian = self.send("/reanalyze")
        self.assertIn("/obsidian", {action.command for action in outside_obsidian.suggested_actions})
        self.assertNotIn("/obsidian", response_text(outside_obsidian))
        self.say("/obsidian")
        self.assertIn("числовой ID", self.say("/reanalyze"))
        self.assertIn("Ожидание ID продолжается", self.say("abc"))
        self.assertIn("недоступна", self.say("999"))
        self.assertIn("Анализ обновлён", self.say("1"))
        self.assertIn("Анализ обновлён", self.say("/reanalyze 1"))
        self.assertEqual(self.analyzer.article_ids, [1, 1, 1])
        self.assertEqual(len(self.fetcher.calls), 3)
        self.assertIn("Команды режима obsidian", self.say("/help"))
        self.say("/exit")
        self.say("/reanalyze")
        self.say("1")
        self.assertEqual(self.analyzer.article_ids, [1, 1, 1])

    def test_ttl_retry_cancel_and_restart_preserve_saved_mode(self):
        """TTL всех владельцев даёт выполнимую команду, перезапуск теряет только ввод."""
        self.register()
        self.say("/settings")
        self.say("/enable obsidian")
        self.say("/obsidian")
        for command in ("/name", "/link", "/disable", "/ask", "/reanalyze"):
            with self.subTest(command=command):
                if command in ("/ask", "/reanalyze"):
                    self.say("/ai" if command == "/ask" else "/obsidian")
                else:
                    self.say("/settings")
                self.say(command)
                self.now += timedelta(minutes=10)
                expired = self.send("позднее значение")
                self.assertIn("Срок ожидания ввода истёк", response_text(expired))
                self.assertNotIn(command, response_text(expired))
                self.assertIn(command, {action.command for action in expired.suggested_actions})
                self.assertNotIn("/cancel", self.say("/help"))
        self.say("/ai")
        self.say("/ask")
        self.say("/cancel")
        self.assertEqual(self.say("/cancel"),
                         "В этом чате нечего отменять.")
        self.say("/settings")
        self.say("/name")
        self.restart()
        self.assertIn("/name", self.say("/help"))
        self.say("Не новое имя")
        self.assertEqual(self.profile_names(), ["Первый"])
        self.model.answer.assert_not_called()
        self.assertFalse(self.analyzer.article_ids)

    def test_isolation_replacement_and_disabled_access(self):
        """Один чат отменяется отдельно; отключение во втором канале запрещает ввод."""
        self.register()
        self.say("/link " + self.code(), channel="vk")
        self.say("/ai")
        self.say("/ai", channel="vk")
        self.say("/ask")
        self.say("/ask", channel="vk")
        self.say("/cancel")
        self.assertEqual(self.say("VK вопрос", channel="vk"), "Ответ модели")
        self.say("/ask")
        self.say("/settings", channel="vk")
        self.say("/disable ai", channel="vk")
        self.assertIn("выключена", self.say("Отложенный вопрос"))
        self.say("/enable ai", channel="vk")
        self.say("/ask")
        self.say("/unknown")
        self.say("Не вопрос")
        self.assertEqual(self.model.answer.call_count, 1)
        self.restart(ask_enabled=False)
        self.assertNotIn("/ask", self.say("/help"))
        self.assertIn("недоступна на сервере", self.say("/ask"))
        self.assertEqual(self.model.answer.call_count, 1)

    def test_identity_confirmation_full_partial_and_replayed_selection(self):
        """От кода до переноса проверяет просмотр, частичный снимок и повторный выбор."""
        self.register()
        self.register("Второй", channel="vk")
        self.say("/settings", channel="vk")
        self.say("/enable obsidian", channel="vk")
        self.say("/link", channel="vk")
        created = self.send(self.code(), channel="vk")
        self.assertEqual(len(created.actions), 2)
        selected = created.actions[0].command
        self.assertEqual([a.command for a in self.send("/confirm", channel="vk").actions],
                         [a.command for a in created.actions])
        self.assertFalse(self.send("/confirm").actions)
        self.say("да", channel="vk")
        self.assertIn("Второй", self.say("/status", channel="vk"))
        self.say("/obsidian", channel="vk")
        self.obsidian._obsidian_confirmation_service = None
        partial = self.send("/confirm", channel="vk")
        partial.after_delivery(True)
        self.assertIn("Список действий неполный", response_text(partial))
        self.assertEqual([a.command for a in partial.actions], [a.command for a in created.actions])
        self.assertIn("Подтверждение недоступно", self.say(selected))
        self.assertIn("Подтверждение недоступно", self.say(selected, channel="vk"))
        self.obsidian._obsidian_confirmation_service = self.confirmations
        self.send("/confirm", channel="vk").after_delivery(True)
        self.assertIn("перепривязал", self.say(selected, channel="vk"))
        self.say("/settings", channel="vk")
        self.assertIn("Первый", self.say("/status", channel="vk"))
        self.assertIn("Подтверждение недоступно", self.say(selected, channel="vk"))
        self.assertEqual(self.say("/confirm", channel="vk"),
            "В этом чате нет действий, которые нужно подтвердить.")

    def test_obsidian_confirmation_short_and_addressed_from_command(self):
        """Запрос отключения показывает точный выбор; просмотр и /cancel не решают его."""
        self.register()
        self.say("/settings")
        self.say("/enable obsidian")
        self.say("/obsidian")
        self.say("/vault_disconnect")
        choices = self.send("/confirm")
        self.assertEqual(len(choices.actions), 2)
        self.say("/cancel")
        self.assertTrue(self.manager.disconnect_pending)
        self.say("нет")
        self.assertFalse(self.manager.disconnect_pending)
        self.assertIsNotNone(self.manager.selected)
        self.say("/vault_disconnect")
        command = self.send("/confirm").actions[0].command
        self.say("/exit")
        self.say(command)
        self.assertTrue(self.manager.disconnect_pending)
        self.say("/obsidian")
        self.send("/confirm").after_delivery(True)
        self.say(command)
        self.assertFalse(self.manager.disconnect_pending)
        self.assertIsNone(self.manager.selected)

    def test_variable_name_and_model_output_remain_literal_in_both_channels(self):
        """Реальные ответы профиля и Ask не превращают переменные данные в разметку."""
        name = 'Аня <b>& "😀"'
        self.register(name)
        model_text = ('Ответ <b>модели</b> &amp; `код` 👩‍💻 е\u0301\n' * 220)
        self.model.answer.return_value = model_text
        self.say("/settings")
        status = self.send("/status")
        self.say("/ai")
        responses = (status, self.send("/ask Вопрос"))
        self.assertIn(name, response_text(responses[0]))
        self.assertEqual(response_text(responses[1]), model_text)
        for response in responses:
            expected = response_text(response)
            telegram = render_telegram_content(response.content)
            vk = render_vk_content(response.content)
            self.assertEqual("".join("".join(_HtmlReader(part.text).parts) for part in telegram), expected)
            self.assertEqual("".join(part.text for part in vk), expected)
        self.assertGreater(len(telegram), 1)
        self.assertGreater(len(vk), 1)

    def test_ai_entry_offers_ask_button_only_while_mode_is_active(self) -> None:
        """Кнопка входного ответа начинает ввод, а после выхода становится недоступной."""
        address = {"chat": "1001", "user": "1001"}
        self.register(**address)
        event = IncomingEvent("telegram", "1001", "callback", "выбор", "1001")

        entered = self.send("/ai", **address)
        entered.after_delivery(True)
        event = replace(event, callback_message_id="15")
        button = next(action for action in entered.bound_actions if action.label == "Задать вопрос")
        selected = self.processor.select_action(event, button.token)
        self.assertIn("Введи один вопрос", response_text(selected))
        self.assertEqual(self.say("Вопрос из кнопки", **address), "Ответ модели")
        self.assertEqual(self.model.answer.call_args.kwargs["question"], "Вопрос из кнопки")

        entered = self.send("/ai", **address)
        entered.after_delivery(True)
        event = replace(event, callback_message_id="18", message_id="second-click")
        button = next(action for action in entered.bound_actions if action.label == "Задать вопрос")
        self.say("/exit", **address)
        rejected = self.processor.select_action(event, button.token)
        self.assertEqual(rejected.callback_outcome.value, "stale_menu")
        self.assertEqual(self.model.answer.call_count, 1)

    def test_text_confirmation_makes_visible_old_button_unusable(self):
        """Текстовый отказ закрывает ожидание; старая кнопка не отключает хранилище."""
        address = {"chat": "1001", "user": "1001"}
        self.register(**address)
        self.say("/settings", **address)
        self.say("/enable obsidian", **address)
        self.say("/obsidian", **address)
        response = self.send("/vault_disconnect", **address)
        self.assertTrue(response.bound_actions)
        response.after_delivery(True)
        old_button = response.bound_actions[0]
        cancel = next(action.command for action in response.actions if action.command.endswith(" no"))
        self.say(cancel, **address)
        self.assertFalse(self.manager.disconnect_pending)
        self.assertIsNotNone(self.manager.selected)
        event = IncomingEvent("telegram", "1001", "old-click", "выбор", "1001", callback_message_id="15")
        selected = self.processor.select_action(event, old_button.token)
        self.assertEqual(selected.callback_outcome, CallbackOutcome.ALREADY_SELECTED)
        self.assertFalse(self.manager.disconnect_pending)
        self.assertIsNotNone(self.manager.selected)

        fresh = self.send("/vault_disconnect", **address)
        fresh.after_delivery(True)
        cancel_button = fresh.bound_actions[1]
        self.processor.select_action(replace(event, callback_message_id="19", message_id="fresh-click"), cancel_button.token)
        self.assertFalse(self.manager.disconnect_pending)
        self.assertIsNotNone(self.manager.selected)
