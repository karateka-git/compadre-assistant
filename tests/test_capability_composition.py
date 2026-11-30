from tests.response_assertions import content_text, response_text
"""Автономные проверки новой сборки на временной SQLite и отложенной доставке."""

from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from pathlib import Path
from threading import Barrier, Event, Lock
from compadre_assistant.capabilities.obsidian.domain.pending import PendingOrigin
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from compadre_assistant.capabilities.obsidian.data.configuration.config import ObsidianConfig
from compadre_assistant.bootstrap import (
    create_channel_message_processor,
    create_user_identity_service,
    load_obsidian_profile,
    validate_enabled_capabilities,
)
from channel_helpers import process_channel_incoming_message
from compadre_assistant.capabilities.obsidian.bootstrap import ObsidianProcessRuntime, create_obsidian_process_runtime, create_vault_note_chunker
from compadre_assistant.capabilities.obsidian.data.sqlite.article_repository import SQLiteArticleRepository
from compadre_assistant.capabilities.obsidian.domain.articles.entities import Article
from compadre_assistant.capabilities.obsidian.domain.vaults.github_models import GitHubConnectionCompletion, GitHubConnectionCompletionStatus
from compadre_assistant.capabilities.obsidian.domain.vaults.vault_selection import GitHubAccountNotConnectedError
from compadre_assistant.capabilities.obsidian.presentation.processing import ObsidianMessageHandler
from compadre_assistant.core.data.sqlite.chat_mode_repository import SQLiteChatModeRepository
from compadre_assistant.core.data.sqlite.capability_preference_repository import SQLiteUserCapabilityPreferenceRepository
from compadre_assistant.core.domain.capability_preferences import UserCapabilityPreference
from compadre_assistant.core.data.sqlite.connection import connect_database
from compadre_assistant.core.data.sqlite.migration_runner import apply_migrations
from compadre_assistant.core.domain.chat_modes import ChatMode, ChatModeKey
from compadre_assistant.core.domain.users.entities import AppUser, IncomingIdentity
from compadre_assistant.core.presentation.incoming.events import IncomingEvent
from compadre_assistant.core.presentation.incoming.ports import HandlerContext
from test_process_incoming_message import FakeArticleUrlUseCase, FakeAnalysisUseCase, FakeConfirmationService, FakeGitHubConnectionStarter, FakeVaultSelectionManager, _proposal, _test_vault


class CapabilityCompositionTest(unittest.TestCase):
    """Проверяет сборку с реальными repositories и подменными внешними сервисами."""

    def setUp(self) -> None:
        self.directory = tempfile.TemporaryDirectory(prefix="capability-composition-")
        self.addCleanup(self.directory.cleanup)
        self.database_path = Path(self.directory.name) / "app.db"
        with connect_database(self.database_path) as connection:
            apply_migrations(connection)
            service = create_user_identity_service(connection)
            user = service.register_with_name(IncomingIdentity("telegram", "external", "chat"), display_name="Анатолий")
            self.user = service.update_display_name(app_user_id=user.id, display_name="Тест")
            SQLiteUserCapabilityPreferenceRepository(connection).upsert(
                UserCapabilityPreference(self.user.id, "obsidian", True)
            )
        self.key = ChatModeKey(self.user.id, "telegram", "chat")
        self.article = FakeArticleUrlUseCase()
        self.analysis = FakeAnalysisUseCase()

    def event(self, text: str, channel: str = "telegram", chat: str = "chat") -> IncomingEvent:
        """Создаёт событие зарегистрированного тестового пользователя."""
        return IncomingEvent(channel=channel, chat_id=chat, external_user_id="external", message_id="1", text=text)

    def process(self, text: str, *, chat: str = "chat", **overrides):
        """Открывает новую production-сборку на каждое тестовое сообщение."""
        return process_channel_incoming_message(
            database_path=self.database_path,
            incoming_message=self.event(text, chat=chat),
            obsidian_config=ObsidianConfig(openai_base_url="https://example.com/v1", openai_api_key="test", openai_model="test"),
            use_case_factory=lambda _connection: self.article,
            analysis_use_case_factory=lambda _connection: self.analysis,
            **overrides,
        )

    def test_composition_rejects_unknown_or_duplicate_enabled_ids(self) -> None:
        """Ошибки выбранных сборок появляются до запуска канала."""
        for identifiers in (("unknown",), ("obsidian", "obsidian"), ("ask",), ("ai", "ask")):
            with self.subTest(identifiers=identifiers), self.assertRaises(ValueError):
                validate_enabled_capabilities(identifiers)

    def test_composition_loads_obsidian_profile_only_when_enabled(self) -> None:
        """Выключенная возможность не читает свои настройки и не влияет на будущий модуль ИИ."""
        profile = ObsidianConfig()
        with patch("compadre_assistant.bootstrap.load_obsidian_config", return_value=profile) as loader:
            self.assertIsNone(load_obsidian_profile(("ai",)))
            loader.assert_not_called()
            self.assertIs(load_obsidian_profile(("obsidian",)), profile)
            loader.assert_called_once_with()

    def test_process_registry_reuses_handler_and_scopes_only_obsidian_events(self) -> None:
        """Общие команды обходят Obsidian scope, а предметные события получают новые соединения."""
        connections = []

        def article_factory(connection):
            """Записывает соединение, принадлежащее только текущей операции."""
            connections.append(connection)
            return self.article

        with create_channel_message_processor(
            database_path=self.database_path,
            obsidian_config=ObsidianConfig(openai_base_url="https://example.com/v1", openai_api_key="test", openai_model="test"),
            use_case_factory=article_factory,
            analysis_use_case_factory=lambda _connection: self.analysis,
        ) as processor:
            registered = processor._registry.by_id("obsidian")
            for command in ("/help", "/settings", "/status", "/name Имя", "/connect"):
                processor(self.event(command))
            self.assertEqual(connections, [])
            self.assertIn("Режим Obsidian", response_text(processor(self.event("/obsidian"))))
            self.assertIs(processor._registry.by_id("obsidian"), registered)
            self.assertIn("Режим Obsidian", response_text(processor(self.event("/obsidian"))))
        self.assertEqual(len(connections), 2)
        self.assertIsNot(connections[0], connections[1])
        for connection in connections:
            with self.assertRaises(sqlite3.ProgrammingError):
                connection.execute("SELECT 1")

    def test_obsidian_commands_toggle_access_without_erasing_saved_mode(self) -> None:
        """Выключение Obsidian сохраняет маршрут и возвращает его после enable."""
        self.assertIn("Режим Obsidian", response_text(self.process("/obsidian")))
        with connect_database(self.database_path) as connection:
            before = SQLiteChatModeRepository(connection).get_state(self.key)
        self.process("/settings", chat="settings-chat")
        self.assertIn("выключена", response_text(self.process("/disable obsidian", chat="settings-chat")))
        self.assertIn("лично выключена", response_text(self.process("обычный текст")))
        with connect_database(self.database_path) as connection:
            self.assertEqual(SQLiteChatModeRepository(connection).get_state(self.key), before)
        self.assertIn("Личный доступ к возможности «Статьи в Obsidian» включён",
                      response_text(self.process("/enable obsidian", chat="settings-chat")))
        self.assertNotIn("/enable obsidian", response_text(self.process("обычный текст")))

    def test_processor_closes_only_owned_process_clients(self) -> None:
        """Остановка процессного входа закрывает HTTP/LLM клиентов по одному разу."""
        class Client:
            def __init__(self):
                self.closes = 0

            def close(self):
                self.closes += 1

        github, llm, embedding = Client(), Client(), Client()
        runtime = ObsidianProcessRuntime(None, github, llm, embedding)
        with create_channel_message_processor(
            database_path=self.database_path,
            runtime=runtime, obsidian_config=ObsidianConfig(),
        ) as processor:
            processor(self.event("/help"))
            self.assertEqual((github.closes, llm.closes, embedding.closes), (0, 0, 0))
        self.assertEqual((github.closes, llm.closes, embedding.closes), (1, 1, 1))

    def test_failed_process_registration_closes_runtime_clients(self) -> None:
        """Сбой сборки реестра после создания runtime не оставляет открытых клиентов."""
        class Client:
            def __init__(self):
                self.closes = 0

            def close(self):
                self.closes += 1

        clients = (Client(), Client(), Client())
        runtime = ObsidianProcessRuntime(None, *clients)
        with patch("compadre_assistant.bootstrap.ChannelMessageProcessor", side_effect=ValueError("registry")):
            with self.assertRaisesRegex(ValueError, "registry"):
                with create_channel_message_processor(
                    database_path=self.database_path, runtime=runtime,
                    obsidian_config=ObsidianConfig(),
                ):
                    self.fail("Процесс не должен быть передан вызывающему коду")
        self.assertEqual(tuple(client.closes for client in clients), (1, 1, 1))

    def test_process_chunker_is_reused_for_separate_obsidian_operations(self) -> None:
        """Операции получают один неизменяемый chunker из процессного runtime."""
        with patch("compadre_assistant.capabilities.obsidian.bootstrap.create_vault_note_chunker",
                   wraps=create_vault_note_chunker) as factory:
            runtime = create_obsidian_process_runtime(
                database_path=self.database_path, github_app_config=None,
            )
            with create_channel_message_processor(
                database_path=self.database_path,
                runtime=runtime,
                obsidian_config=ObsidianConfig(openai_base_url="https://example.com/v1", openai_api_key="test", openai_model="test"),
                use_case_factory=lambda _connection: self.article,
                analysis_use_case_factory=lambda _connection: self.analysis,
            ) as processor:
                self.assertIn("Режим Obsidian", response_text(processor(self.event("/obsidian"))))
                self.assertIn("Режим Obsidian", response_text(processor(self.event("/obsidian"))))
            self.assertEqual(factory.call_count, 1)

    def test_parallel_events_do_not_share_obsidian_connection(self) -> None:
        """Два вызова одного зарегистрированного входа имеют разные SQLite scopes."""
        barrier = Barrier(2)
        guard = Lock()
        connections = []

        def article_factory(connection):
            """Удерживает два одновременных вызова внутри их собственных scopes."""
            with guard:
                connections.append(connection)
            barrier.wait(timeout=3)
            connection.execute("SELECT 1")
            return self.article

        with create_channel_message_processor(
            database_path=self.database_path,
            obsidian_config=ObsidianConfig(),
            use_case_factory=article_factory,
            analysis_use_case_factory=lambda _connection: self.analysis,
        ) as processor, ThreadPoolExecutor(max_workers=2) as executor:
            calls = [executor.submit(processor, self.event("/obsidian")) for _ in range(2)]
            for call in calls:
                self.assertIn("Режим Obsidian", response_text(call.result(timeout=5)))
        self.assertEqual(len(connections), 2)
        self.assertIsNot(connections[0], connections[1])

    def test_no_mode_and_exit_do_not_run_article_or_llm_after_restart(self) -> None:
        """Смена соединения сохраняет отсутствие режима и явный выход."""
        for text in ("https://example.com/article", "текст"):
            response = self.process(text)
            self.assertIn("/obsidian", {action.command for action in response.suggested_actions})
            self.assertNotIn("/obsidian", response_text(response))
        self.process("/obsidian")
        with connect_database(self.database_path) as connection:
            self.assertEqual(SQLiteChatModeRepository(connection).get(self.key).capability_id, "obsidian")
        self.process("/exit")
        for text in ("/start", "/register", "https://example.com/article"):
            self.process(text)
        with connect_database(self.database_path) as connection:
            self.assertIsNone(SQLiteChatModeRepository(connection).get(self.key))
            self.assertEqual(connection.execute("SELECT COUNT(*) FROM incoming_messages").fetchone()[0], 0)
        self.assertFalse(self.article.commands)
        self.assertFalse(self.analysis.commands)

    def test_disabled_obsidian_preserves_article_and_mode_without_building_entry(self) -> None:
        """Отключённый вход не собирает внешние зависимости и не удаляет свои данные."""
        with connect_database(self.database_path) as connection:
            SQLiteChatModeRepository(connection).save(ChatMode(self.key, "obsidian"))
            saved = SQLiteArticleRepository(connection).create(Article("https://example.com/article", "https://example.com/article", self.user.id))
        with patch("compadre_assistant.capabilities.obsidian.bootstrap.create_obsidian_entry") as factory:
            reply = self.process("https://example.com/article", enabled_capabilities=())
            self.assertIn("отключена", response_text(reply))
            self.assertIn("/exit", {action.command for action in reply.suggested_actions})
            self.assertIn("/settings", response_text(self.process("/help", enabled_capabilities=())))
            factory.assert_not_called()
        with connect_database(self.database_path) as connection:
            self.assertEqual(SQLiteChatModeRepository(connection).get(self.key).capability_id, "obsidian")
            self.assertEqual(SQLiteArticleRepository(connection).find_by_normalized_url(saved.normalized_url, app_user_id=self.user.id), saved)
        self.process("/exit", enabled_capabilities=())
        with connect_database(self.database_path) as connection:
            self.assertIsNone(SQLiteChatModeRepository(connection).get(self.key))
            self.assertIsNotNone(SQLiteArticleRepository(connection).find_by_normalized_url(saved.normalized_url, app_user_id=self.user.id))

    def test_obsidian_argument_reports_missing_github_provider(self) -> None:
        """Аргумент /obsidian входит в возможность и проверяет её провайдера."""
        with connect_database(self.database_path) as connection:
            SQLiteChatModeRepository(connection).save(ChatMode(self.key, "old"))
        reply = self.process("/obsidian https://example.com/article")
        self.assertIsNone(reply.error)
        self.assertIn("провайдер GitHub не настроен", response_text(reply))
        with connect_database(self.database_path) as connection:
            self.assertEqual(SQLiteChatModeRepository(connection).get(self.key).capability_id, "obsidian")
        self.assertFalse(self.article.commands)

    def test_device_flow_completion_uses_fresh_connection_after_exit(self) -> None:
        """Фоновый поток завершает исходный сценарий после закрытия соединения и /exit."""
        starter = FakeGitHubConnectionStarter()
        manager = FakeVaultSelectionManager(error=GitHubAccountNotConnectedError("not authorized"))
        runtime = ObsidianProcessRuntime(starter, object())
        connections = []
        delivered = []

        def article_factory(connection):
            """Наблюдает жизненный цикл каждого собранного SQLite-соединения."""
            connections.append(connection)
            connection.execute("SELECT 1")
            return self.article

        self.process("/obsidian")
        with patch("compadre_assistant.capabilities.obsidian.bootstrap.create_vault_selection_manager", return_value=manager):
            started = process_channel_incoming_message(
                database_path=self.database_path,
                incoming_message=self.event("https://github.com/octocat/notes Vault"),
                obsidian_config=ObsidianConfig(openai_base_url="https://example.com/v1", openai_api_key="test", openai_model="test"),
                runtime=runtime,
                use_case_factory=article_factory,
                analysis_use_case_factory=lambda _connection: self.analysis,
                completion_handler=delivered.append,
            )
            self.assertIn("ABCD-EFGH", response_text(started))
            original = connections[0]
            with self.assertRaises(sqlite3.ProgrammingError):
                original.execute("SELECT 1")
            self.process("/exit")
            manager.error = None
            with ThreadPoolExecutor(max_workers=1) as executor:
                executor.submit(starter.completion_handler, GitHubConnectionCompletion(GitHubConnectionCompletionStatus.CONNECTED, installation_count=1, account_login="octocat")).result()
        self.assertEqual(len(connections), 2)
        self.assertIsNot(connections[0], connections[1])
        self.assertEqual(manager.calls[-1], (self.user.id, "https://github.com/octocat/notes", "Vault"))
        self.assertIn("octocat/notes", response_text(delivered[-1].response))
        self.assertTrue(all(reply.address == self.event("текст").reply_address for reply in delivered))
        with connect_database(self.database_path) as connection:
            self.assertIsNone(SQLiteChatModeRepository(connection).get(self.key))

    def test_device_flow_finishes_after_disable_without_closing_runtime(self) -> None:
        """Запущенный Device Flow доставляет итог после disable в исходный чат."""
        class Client:
            """Учитывает закрытие общего process-клиента."""

            def __init__(self) -> None:
                self.closes = 0

            def close(self) -> None:
                """Отмечает завершение жизненного цикла processor."""
                self.closes += 1

        started = Event()
        release = Event()
        client = Client()
        starter = FakeGitHubConnectionStarter()
        manager = FakeVaultSelectionManager(error=GitHubAccountNotConnectedError("not authorized"))
        runtime = ObsidianProcessRuntime(starter, client)
        delivered = []
        with patch(
            "compadre_assistant.capabilities.obsidian.bootstrap.create_vault_selection_manager",
            return_value=manager,
        ), create_channel_message_processor(
            database_path=self.database_path,
            runtime=runtime,
            obsidian_config=ObsidianConfig(
                openai_base_url="https://example.com/v1", openai_api_key="test", openai_model="test"
            ),
            use_case_factory=lambda _connection: self.article,
            analysis_use_case_factory=lambda _connection: self.analysis,
        ) as processor:
            processor(self.event("/obsidian"))
            result = processor(
                self.event("https://github.com/octocat/notes Vault"),
                completion_handler=delivered.append,
            )
            self.assertIn("ABCD-EFGH", response_text(result))

            def complete() -> None:
                """Фиксирует начало фонового завершения до выключения."""
                started.set()
                if not release.wait(5):
                    raise TimeoutError("Тест не освободил Device Flow")
                manager.error = None
                starter.completion_handler(GitHubConnectionCompletion(
                    GitHubConnectionCompletionStatus.CONNECTED,
                    installation_count=1, account_login="octocat",
                ))

            with ThreadPoolExecutor(max_workers=1) as executor:
                future = executor.submit(complete)
                try:
                    self.assertTrue(started.wait(5))
                    processor(self.event("/settings", chat="settings-chat"))
                    self.assertIn("выключена", response_text(processor(self.event("/disable obsidian", chat="settings-chat"))))
                    self.assertEqual(client.closes, 0)
                finally:
                    release.set()
                future.result(timeout=5)
            self.assertIn("octocat/notes", response_text(delivered[-1].response))
            self.assertEqual(delivered[-1].address, self.event("текст").reply_address)
            self.assertIn("лично выключена", response_text(processor(self.event("текст"))))
            self.assertEqual(client.closes, 0)
        self.assertEqual(client.closes, 1)

    def test_rename_keeps_settings_mode(self) -> None:
        """Переименование готового профиля не выбирает Obsidian."""
        with connect_database(self.database_path) as connection:
            user = create_user_identity_service(connection).register_with_name(IncomingIdentity("vk", "new", "peer"), display_name="Анатолий")
        common = dict(database_path=self.database_path, obsidian_config=ObsidianConfig(openai_base_url="https://example.com/v1", openai_api_key="test", openai_model="test"), use_case_factory=lambda _connection: self.article, analysis_use_case_factory=lambda _connection: self.analysis)
        process_channel_incoming_message(incoming_message=IncomingEvent("vk", "peer", "0", "/settings", "new"), **common)
        reply = process_channel_incoming_message(incoming_message=IncomingEvent("vk", "peer", "1", "/name Имя", "new"), **common)
        self.assertIn("Теперь буду обращаться", response_text(reply))
        with connect_database(self.database_path) as connection:
            mode = SQLiteChatModeRepository(connection).get(ChatModeKey(user.id, "vk", "peer"))
            self.assertEqual(mode.capability_id, "settings")


class ObsidianEntryStateTest(unittest.TestCase):
    """Проверяет актуальное состояние возможности при повторном явном входе."""

    def test_enter_reports_pending_review_without_confirmation(self) -> None:
        """Вход напоминает о proposal без его применения или отмены."""
        confirmation = FakeConfirmationService(
            replace(_proposal(), origin=PendingOrigin("telegram", "chat"))
        )
        handler = ObsidianMessageHandler(
            article_url_use_case=FakeArticleUrlUseCase(), obsidian_confirmation_service=confirmation
        )
        response = handler.enter(
            HandlerContext(AppUser(42, display_name="Тест")),
            IncomingEvent("telegram", "chat", "1", "/obsidian"),
            "",
        ).response
        self.assertIn("Ожидаю решения по предложению", response_text(response))
        self.assertNotIn("/confirm", response_text(response))
        self.assertEqual(tuple(action.command for action in response.actions), (
            "/confirm obsidian proposal 1 1 yes", "/confirm obsidian proposal 1 1 no",
        ))
        self.assertEqual(confirmation.confirm_calls, 0)
        self.assertEqual(confirmation.cancel_calls, 0)

    def test_enter_refreshes_vault_and_pending_actions_without_executing_them(self) -> None:
        """Повторный вход читает новое состояние vault и сохранённых действий."""
        manager = FakeVaultSelectionManager(selected=_test_vault(42))
        handler = ObsidianMessageHandler(
            article_url_use_case=FakeArticleUrlUseCase(), vault_selection_manager=manager
        )
        event = IncomingEvent("telegram", "chat", "1", "/obsidian")
        context = HandlerContext(AppUser(42, display_name="Тест"))
        self.assertIn("octocat/notes", response_text(handler.enter(context, event, "").response))
        manager.selected = replace(manager.selected, repository="changed")
        manager.pending_origin = PendingOrigin("telegram", "chat")
        manager.disconnect_pending = True
        response = handler.enter(context, event, "").response
        self.assertIn("octocat/changed", response_text(response))
        self.assertIn("Отключить текущее хранилище", response_text(response))
        self.assertEqual(len(response.actions), 2)
        self.assertTrue(manager.disconnect_pending)
        self.assertFalse(manager.replacement_pending)


if __name__ == "__main__":
    unittest.main()
