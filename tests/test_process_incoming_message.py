from tests.response_assertions import content_text, response_text
from tests.test_incoming_boundary import _private_event
"""Тесты общего application-flow входящих сообщений."""
from compadre_assistant.capabilities.obsidian.domain.pending import PendingOrigin
from compadre_assistant.capabilities.obsidian.domain.vaults.entities import VaultActionConfirmation, VaultConfirmationAction
from compadre_assistant.core.domain.users.entities import IdentityRebindConfirmation

from dataclasses import replace
from types import SimpleNamespace
from datetime import UTC, datetime, timedelta
import unittest

from compadre_assistant.core.presentation.incoming.events import IncomingEvent
from compadre_assistant.capabilities.obsidian.domain.articles.incoming_messages import (
    ArticleIncomingMessage,
    SavedIncomingMessage,
)
from compadre_assistant.capabilities.obsidian.domain.articles.processing import (
    ProcessArticleUrlCommand,
    ProcessArticleUrlResult,
)
from compadre_assistant.capabilities.obsidian.domain.articles.analyzing import (
    AnalyzeArticleCommand,
    AnalyzeArticleResult,
)
from compadre_assistant.capabilities.obsidian.presentation.processing import ObsidianMessageHandler
from compadre_assistant.capabilities.settings.presentation.handler import SettingsCapability
from compadre_assistant.core.presentation.incoming.registry import CapabilityRegistry
from compadre_assistant.core.domain.chat_modes import ChatMode, ChatModeKey
from tests.test_incoming_boundary import MemoryChatModes
from tests.capability_preference_helpers import MemoryCapabilityPreferences
from compadre_assistant.capabilities.obsidian.presentation.results import ObsidianResultType
from compadre_assistant.core.presentation.incoming.dispatcher import (
    IncomingMessageResultType,
    IncomingMessageDispatcher,
)
from compadre_assistant.capabilities.obsidian.domain.reviews.proposal import PrepareObsidianReviewError
from compadre_assistant.capabilities.obsidian.domain.reviews.confirmation import (
    ObsidianConfirmationResult,
    ObsidianConfirmationStatus,
)
from compadre_assistant.capabilities.obsidian.domain.vaults.github_models import (
    GitHubConnectionCompletion,
    GitHubConnectionCompletionStatus,
    GitHubConnectionStartResult,
    GitHubConnectionStartStatus,
    GitHubDeviceAuthorization,
    GitHubGatewayError,
)
from compadre_assistant.capabilities.obsidian.domain.vaults.vault_selection import (
    GitHubAccountNotConnectedError,
    VaultDisconnectResult,
    VaultDisconnectStatus,
    VaultSelectionResult,
    VaultSelectionStatus,
)
from compadre_assistant.capabilities.obsidian.domain.vaults.vault_configuration import (
    VaultConfigurationError,
    VaultConfigurationErrorCode,
)
from compadre_assistant.capabilities.obsidian.domain.vaults.vault_sync import (
    VaultStatus,
    VaultSyncResult,
    VaultSyncStatus,
    VaultSyncWarningReason,
)
from compadre_assistant.capabilities.obsidian.domain.articles.entities import Article
from compadre_assistant.capabilities.obsidian.domain.articles.analysis import ArticleAnalysisResult
from compadre_assistant.capabilities.obsidian.domain.articles.statuses import ArticleStatus
from compadre_assistant.capabilities.obsidian.domain.reviews.entities import (
    ObsidianProposal,
    ObsidianProposalAction,
    ObsidianProposalStatus,
)
from compadre_assistant.core.domain.users.identity import IdentityAlreadyBoundError
from compadre_assistant.core.domain.users.entities import AppUser, IncomingIdentity
from compadre_assistant.capabilities.obsidian.domain.vaults.entities import ObsidianVault


class FakeArticleUrlUseCase:
    """Fake use case обработки URL для общего incoming-flow."""

    def __init__(self) -> None:
        self.commands: list[ProcessArticleUrlCommand] = []

    def get_saved_for_url(self, source_url: str, app_user_id: int) -> Article | None:
        """У тестового URL нет сохранённой статьи."""
        return None

    def execute(self, command: ProcessArticleUrlCommand) -> ProcessArticleUrlResult:
        """Возвращает успешный результат обработки статьи."""
        self.commands.append(command)
        return ProcessArticleUrlResult(
            article=Article(
                id=7,
                app_user_id=command.app_user_id,
                source_url=command.source_url,
                normalized_url=command.source_url,
                title="Article title",
                cleaned_text="Clean text",
                status=ArticleStatus.EXTRACTED,
            ),
            created=True,
            extracted=True,
        )

    def get_saved_for_user(self, article_id, app_user_id):
        return Article(
            id=article_id,
            app_user_id=app_user_id,
            source_url="https://example.com/article",
            normalized_url="https://example.com/article",
            status=ArticleStatus.EXTRACTED,
        )

    def reprocess_existing(
        self,
        *,
        article_id: int,
        app_user_id: int,
        incoming_message_id: int | None = None,
    ) -> ProcessArticleUrlResult:
        """Имитирует повторную загрузку сохранённой статьи."""
        return self.execute(
            ProcessArticleUrlCommand(
                source_url="https://example.com/article",
                app_user_id=app_user_id,
                incoming_message_id=incoming_message_id,
                force_reprocess=True,
                preserve_existing_on_failure=True,
            )
        )


class ReviewedArticleUrlUseCase(FakeArticleUrlUseCase):
    """Возвращает ранее завершённую статью без повторного извлечения."""

    def execute(self, command: ProcessArticleUrlCommand) -> ProcessArticleUrlResult:
        self.commands.append(command)
        return ProcessArticleUrlResult(
            article=Article(
                id=7,
                app_user_id=command.app_user_id,
                source_url=command.source_url,
                normalized_url=command.source_url,
                cleaned_text=None,
                status=ArticleStatus.REVIEWED,
            ),
            created=False,
            extracted=False,
        )


class FakeIncomingMessageRepository:
    """Fake repository входящих сообщений для общего incoming-flow."""

    def __init__(self) -> None:
        self.messages: list[ArticleIncomingMessage] = []
        self.links: list[tuple[int, int]] = []

    def save(self, message: ArticleIncomingMessage) -> SavedIncomingMessage:
        """Сохраняет сообщение в памяти."""
        self.messages.append(message)
        return SavedIncomingMessage(
            id=len(self.messages),
            app_user_id=message.app_user_id,
            channel=message.channel,
            chat_id=message.chat_id,
            message_id=message.message_id,
            text=message.text,
        )

    def link_to_article(
        self,
        *,
        incoming_message_id: int,
        article_id: int,
    ) -> SavedIncomingMessage | None:
        """Запоминает связь сообщения со статьей."""
        self.links.append((incoming_message_id, article_id))
        message = self.messages[incoming_message_id - 1]
        return SavedIncomingMessage(
            id=incoming_message_id,
            app_user_id=message.app_user_id,
            channel=message.channel,
            chat_id=message.chat_id,
            message_id=message.message_id,
            text=message.text,
            article_id=article_id,
        )


class FakeAnalysisUseCase:
    """Fake use case LLM-анализа для общего incoming-flow."""

    def __init__(self) -> None:
        self.commands: list[AnalyzeArticleCommand] = []

    def execute(self, command: AnalyzeArticleCommand) -> AnalyzeArticleResult:
        """Запоминает команду и возвращает новый анализ."""
        self.commands.append(command)
        article = Article(
            id=command.article_id,
            app_user_id=command.app_user_id,
            source_url="https://example.com/article",
            normalized_url="https://example.com/article",
            title="Article title",
            cleaned_text="Clean text",
            status=ArticleStatus.ANALYZED,
        )
        return AnalyzeArticleResult(
            article=article,
            analysis=ArticleAnalysisResult(
                id=3,
                app_user_id=command.app_user_id,
                article_id=command.article_id,
                llm_model="fake-llm",
                prompt_version="article-summary-v1",
                result_text="## Кратко\nНовый анализ.",
            ),
            created=True,
        )


class FakeReviewUseCase:
    """Fake подготовки proposal после сохранённого анализа."""

    def __init__(self, *, error: Exception | None = None) -> None:
        self.error = error
        self.commands = []
        self.result = SimpleNamespace(
            proposal=replace(_proposal(), action=ObsidianProposalAction.ADD, proposed_markdown="Заметка", reasoning="Причина", target_path="Notes/article.md")
        )

    def execute(self, command):
        """Запоминает review-команду или воспроизводит ожидаемую ошибку."""
        self.commands.append(command)
        if self.error is not None:
            raise self.error
        return self.result


class FakeConfirmationService:
    """Имитирует pending и сохранённый результат Obsidian review."""

    def __init__(self, proposal: ObsidianProposal | None) -> None:
        self.proposal = proposal
        self.confirm_calls = 0
        self.cancel_calls = 0

    def list_pending(self, app_user_id: int, origin: PendingOrigin):
        return (
            (self.proposal,)
            if self.proposal is not None and self.proposal.status is ObsidianProposalStatus.PENDING
            and self.proposal.origin == origin
            else ()
        )

    def get_active_for_article(self, *, app_user_id, article_id):
        return (
            self.proposal
            if self.proposal.status is ObsidianProposalStatus.PENDING
            and self.proposal.article_id == article_id
            else None
        )

    def get_latest_applied(self, *, app_user_id: int, article_id: int):
        return self.proposal

    def confirm(self, app_user_id: int, **_decision) -> ObsidianConfirmationResult:
        self.confirm_calls += 1
        return ObsidianConfirmationResult(
            status=ObsidianConfirmationStatus.APPLIED,
            proposal=self.proposal,
        )

    def cancel(self, app_user_id: int, **_decision) -> ObsidianConfirmationResult:
        self.cancel_calls += 1
        return ObsidianConfirmationResult(
            status=ObsidianConfirmationStatus.CANCELLED,
            proposal=self.proposal,
        )


class FakeUserIdentityService:
    """Fake identity service для команд зарегистрированного пользователя."""

    def __init__(self) -> None:
        self.app_user = AppUser(id=42, display_name="Test User")

    def resolve(self, _identity: IncomingIdentity) -> AppUser | None:
        """Всегда возвращает пользователя."""
        return self.app_user


    def confirm_rebind(self, _identity: IncomingIdentity, **_decision) -> AppUser:
        """Возвращает пользователя для тестов подтверждения перепривязки."""
        return self.app_user

    def cancel_rebind(self, _identity: IncomingIdentity, **_decision) -> None:
        """Запоминает отмену перепривязки."""

    def update_display_name(
        self,
        *,
        app_user_id: int,
        display_name: str,
    ) -> AppUser:
        """Обновляет тестовое имя пользователя."""
        self.app_user = AppUser(
            id=app_user_id,
            display_name=" ".join(display_name.split()),
        )
        return self.app_user


class FakeRebindIdentityService(FakeUserIdentityService):
    """Fake identity service для проверки подтверждения перепривязки."""

    def __init__(self) -> None:
        super().__init__()
        self.target_user = AppUser(id=99, display_name="Target User")
        self.rebind_requested = False
        self.rebind_confirmed = False
        self.rebind_cancelled = False
        self.pending_rebind = False

    def link(self, *, code: str, identity: IncomingIdentity) -> AppUser:
        """Имитирует попытку привязать уже связанный канал."""
        raise IdentityAlreadyBoundError("External identity is already bound")

    def request_rebind_confirmation(
        self,
        *,
        code: str,
        identity: IncomingIdentity,
    ) -> AppUser:
        """Имитирует создание ожидающего подтверждения перепривязки."""
        self.rebind_requested = True
        self.pending_rebind = True
        return IdentityRebindConfirmation(
            1,
            42,
            99,
            identity.channel,
            identity.external_user_id,
            identity.external_chat_id,
            "hash",
            datetime.now(UTC) + timedelta(minutes=10),
        )


    def confirm_rebind(self, _identity: IncomingIdentity, **_decision) -> AppUser:
        """Имитирует подтвержденную перепривязку."""
        self.rebind_confirmed = True
        self.pending_rebind = False
        return self.target_user

    def cancel_rebind(self, _identity: IncomingIdentity, **_decision) -> None:
        """Имитирует отмену перепривязки."""
        self.rebind_cancelled = True
        self.pending_rebind = False


class FakeRegisteringIdentityService:
    """Fake identity service для проверки регистрации и `/start`."""

    def __init__(self, existing: AppUser | None = None) -> None:
        self.app_user = existing or AppUser(id=77)
        self.register_calls = 0
        self._existing = existing

    def resolve(self, _identity: IncomingIdentity) -> AppUser | None:
        """Возвращает существующего пользователя, если он задан."""
        return self._existing


    def register_with_name(self, _identity: IncomingIdentity, *, display_name: str) -> AppUser:
        """Создает пользователя и запоминает регистрацию."""
        self.register_calls += 1
        self.app_user = AppUser(id=self.app_user.id, display_name=" ".join(display_name.split()))
        self._existing = self.app_user
        return self.app_user

    def update_display_name(
        self,
        *,
        app_user_id: int,
        display_name: str,
    ) -> AppUser:
        """Сохраняет тестовое имя после регистрации."""
        self.app_user = AppUser(
            id=app_user_id,
            display_name=" ".join(display_name.split()),
        )
        self._existing = self.app_user
        return self.app_user


class FakeGitHubConnectionStarter:
    """Возвращает предсказуемый Device Flow challenge."""

    def __init__(self, *, error: Exception | None = None) -> None:
        self.error = error
        self.app_user_ids: list[int] = []
        self.completion_handler = None

    def get_pending(
        self, _app_user_id: int, _origin: PendingOrigin
    ) -> GitHubConnectionStartResult | None:
        """Не сообщает об авторизации до её запуска тестом."""
        return None

    @property
    def installation_url(self) -> str:
        """Возвращает тестовую страницу установки App."""
        return "https://github.com/apps/compadre-assistant/installations/new"

    def start(
        self,
        app_user_id: int,
        _origin: PendingOrigin,
        _completion_handler=None,
    ) -> GitHubConnectionStartResult:
        """Запоминает пользователя или поднимает настроенную ошибку."""
        self.app_user_ids.append(app_user_id)
        self.completion_handler = _completion_handler
        if self.error is not None:
            raise self.error
        return GitHubConnectionStartResult(
            status=GitHubConnectionStartStatus.STARTED,
            installation_url=("https://github.com/apps/compadre-assistant/installations/new"),
            authorization=GitHubDeviceAuthorization(
                device_code="device-secret",
                user_code="ABCD-EFGH",
                verification_uri="https://github.com/login/device",
                expires_in=900,
                interval=5,
            ),
        )


class FakeVaultSelectionManager:
    """Имитирует выбор и подтверждаемую замену Obsidian vault."""

    def __init__(
        self,
        status: VaultSelectionStatus = VaultSelectionStatus.SELECTED,
        *,
        error: Exception | None = None,
        selected: ObsidianVault | None = None,
    ) -> None:
        self.status = status
        self.error = error
        self.selected = selected
        self.calls: list[tuple[int, str, str]] = []
        self.replacement_pending = False
        self.disconnect_pending = False
        self.pending_origin = PendingOrigin("telegram", "chat-1")

    def get_selected(self, _app_user_id: int) -> ObsidianVault | None:
        """Возвращает настроенный активный vault."""
        return self.selected

    def select(
        self,
        *,
        app_user_id: int,
        origin: PendingOrigin,
        repository_url: str,
        root_path: str = "",
    ) -> VaultSelectionResult:
        """Запоминает команду и возвращает настроенный результат."""
        self.pending_origin = origin
        self.calls.append((app_user_id, repository_url, root_path))
        if self.error is not None:
            raise self.error
        self.replacement_pending = self.status is VaultSelectionStatus.REPLACEMENT_CONFIRMATION_REQUIRED
        vault = _test_vault(app_user_id)
        if self.status in {
            VaultSelectionStatus.SELECTED,
            VaultSelectionStatus.ALREADY_SELECTED,
        }:
            self.selected = vault
        return VaultSelectionResult(self.status, vault)

    def get_pending(self, app_user_id: int, origin: PendingOrigin):
        if origin != self.pending_origin or not (self.replacement_pending or self.disconnect_pending):
            return None
        action = (
            VaultConfirmationAction.REPLACE
            if self.replacement_pending
            else VaultConfirmationAction.DISCONNECT
        )
        return VaultActionConfirmation(
            app_user_id=app_user_id,
            origin=origin,
            base_vault_id=1,
            id=1,
            action=action,
            expires_at=datetime.now(UTC) + timedelta(minutes=10),
            replacement=_test_vault(app_user_id) if action is VaultConfirmationAction.REPLACE else None,
        )

    def request_disconnect(self, app_user_id: int, origin: PendingOrigin):
        if self.selected is None:
            return VaultDisconnectResult(VaultDisconnectStatus.NOT_CONNECTED)
        self.pending_origin = origin
        self.disconnect_pending = True
        return VaultDisconnectResult(
            VaultDisconnectStatus.CONFIRMATION_REQUIRED,
            self.selected,
            self.get_pending(app_user_id, origin),
        )

    def decide(self, app_user_id, *, confirmation_id, origin, version, action, approve):
        if action is VaultConfirmationAction.REPLACE:
            self.replacement_pending = False
            return VaultSelectionResult(
                VaultSelectionStatus.REPLACED if approve else VaultSelectionStatus.CANCELLED,
                _test_vault(app_user_id),
            )
        self.disconnect_pending = False
        vault = self.selected or _test_vault(app_user_id)
        if approve:
            self.selected = None
        return VaultDisconnectResult(
            VaultDisconnectStatus.DISCONNECTED if approve else VaultDisconnectStatus.CANCELLED, vault
        )


class FakeVaultSyncManager:
    """Имитирует ручную и ленивую синхронизацию vault."""

    def __init__(
        self,
        *,
        error: Exception | None = None,
        status: VaultSyncStatus = VaultSyncStatus.FRESH,
        usable_local_snapshot: bool = True,
        embedding_update_failed: bool = False,
    ) -> None:
        self.error = error
        self.status = status
        self.usable_local_snapshot = usable_local_snapshot
        self.embedding_update_failed = embedding_update_failed
        self.auto_calls: list[int] = []

    def sync(self, app_user_id: int) -> VaultSyncResult:
        """Возвращает успешную ручную проверку."""
        return VaultSyncResult(
            status=VaultSyncStatus.UNCHANGED,
            vault=_test_vault(app_user_id),
        )

    def sync_if_stale(self, app_user_id: int) -> VaultSyncResult:
        """Запоминает автоматическую проверку либо поднимает ошибку."""
        self.auto_calls.append(app_user_id)
        if self.error is not None:
            raise self.error
        return VaultSyncResult(
            status=self.status,
            vault=_test_vault(app_user_id),
            total_notes=3,
            embedding_update_failed=self.embedding_update_failed,
        )

    def get_status(self, app_user_id: int) -> VaultStatus:
        """Возвращает тестовый статус подключённого vault."""
        vault = _test_vault(app_user_id)
        if self.usable_local_snapshot:
            vault = replace(
                vault,
                head_commit_sha="commit-sha",
                tree_sha="tree-sha",
            )
        return VaultStatus(
            vault=vault,
            note_count=3,
            chunk_index_current=self.usable_local_snapshot,
            embedding_index_current=(
                not self.embedding_update_failed
                if self.usable_local_snapshot
                else False
            ),
        )


class RecordingObsidianHandler(ObsidianMessageHandler):
    """Наблюдает внутренний результат presentation для детальных предметных проверок."""

    def _process(self, *args, **kwargs):
        self.subject_result = super()._process(*args, **kwargs)
        return self.subject_result


class PresentationScenario:
    """Разделяет наблюдение subject-результата и общую маршрутизацию в тестах."""

    def __init__(self, dispatcher, handler, modes) -> None:
        self.dispatcher = dispatcher
        self.handler = handler
        self.modes = modes

    def execute(self, event, completion_handler=None):
        """Запускает настоящий handle и наблюдает внутренний subject-результат."""
        user = self.dispatcher._user_identity_service.resolve(IncomingIdentity(event.channel, event.external_user_id or event.chat_id, event.chat_id))
        if user is not None and user.display_name is not None:
            # Эти проверки задают уже выбранный Obsidian-сценарий; отсутствие режима
            # и явный enter проверяются отдельно через публичный API диспетчера.
            self.modes.save(ChatMode(ChatModeKey(user.id, event.channel, event.chat_id), "obsidian"))
        self.handler.subject_result = None
        result = self.dispatcher._execute(event, completion_handler)
        return self.handler.subject_result or result


def _make_use_case(**dependencies: object) -> PresentationScenario:
    """Собирает новый контракт и наблюдение внутренних результатов Obsidian."""
    identity_service = dependencies.pop("user_identity_service", None)
    if identity_service is None:
        identity_service = FakeUserIdentityService()
        identity_service.app_user = AppUser(id=1, display_name="Тест")
    dependencies.setdefault("vault_selection_manager", FakeVaultSelectionManager(selected=_test_vault(42)))
    obsidian = RecordingObsidianHandler(**dependencies)
    modes = MemoryChatModes()
    preferences = MemoryCapabilityPreferences()
    preferences.rows[(identity_service.app_user.id, "obsidian")] = True
    dispatcher = IncomingMessageDispatcher(
        registry=CapabilityRegistry((obsidian, SettingsCapability(linked_channels=lambda _user_id: frozenset()))),
        user_identity_service=identity_service,
        chat_mode_repository=modes,
        capability_preference_repository=preferences,
    )
    return PresentationScenario(dispatcher, obsidian, modes)


class IncomingMessageDispatcherTest(unittest.TestCase):
    """Проверяет общий application-flow без Telegram adapter."""

    def test_execute_help_is_available_without_registered_identity(self) -> None:
        """`/help` возвращает список команд до регистрации пользователя."""
        use_case = _make_use_case(
            article_url_use_case=FakeArticleUrlUseCase(),
            user_identity_service=FakeRegisteringIdentityService(),
        )

        result = use_case.execute(_telegram_message("/help"))

        self.assertIn("/register", response_text(result))
        self.assertNotIn("/obsidian", response_text(result))

    def test_execute_processes_url_and_links_saved_message(self) -> None:
        """Сообщение со ссылкой проходит общий flow и возвращает structured result."""
        article_use_case = FakeArticleUrlUseCase()
        message_repository = FakeIncomingMessageRepository()
        use_case = _make_use_case(
            article_url_use_case=article_use_case,
            incoming_message_repository=message_repository,
        )

        result = use_case.execute(
            IncomingEvent(
                channel="vk",
                chat_id="chat-1",
                message_id="msg-1",
                text="https://example.com/article",
            )
        )

        self.assertEqual(result.type, ObsidianResultType.ARTICLE_PROCESSED)
        self.assertEqual(article_use_case.commands[0].app_user_id, 1)
        self.assertEqual(article_use_case.commands[0].incoming_message_id, 1)
        self.assertEqual(message_repository.messages[0].app_user_id, 1)
        self.assertEqual(message_repository.links, [(1, 7)])

    def test_unknown_saved_article_stops_before_sync_and_message_save(self) -> None:
        """Неизвестный статус статьи останавливает вход до внешнего preflight."""
        article_use_case = FakeArticleUrlUseCase()
        article_use_case.get_saved_for_url = lambda url, user: Article(
            id=7, app_user_id=user, source_url=url, normalized_url=url, status=ArticleStatus.UNKNOWN
        )
        messages = FakeIncomingMessageRepository()
        sync = FakeVaultSyncManager()
        use_case = _make_use_case(
            article_url_use_case=article_use_case,
            incoming_message_repository=messages,
            vault_sync_manager=sync,
        )

        result = use_case.execute(IncomingEvent(
            channel="vk", chat_id="chat-1", message_id="msg-1",
            text="https://example.com/article",
        ))

        self.assertIn("неизвестен текущей версии", result.text_override)
        self.assertEqual(sync.auto_calls, [])
        self.assertEqual(article_use_case.commands, [])
        self.assertEqual(messages.messages, [])

    def test_execute_prepares_obsidian_review_after_analysis(self) -> None:
        """Обычный URL-flow подключает 10.9 сразу после LLM-анализа."""
        review_use_case = FakeReviewUseCase()
        use_case = _make_use_case(
            article_url_use_case=FakeArticleUrlUseCase(),
            article_analysis_use_case=FakeAnalysisUseCase(),
            obsidian_review_use_case=review_use_case,
        )

        result = use_case.execute(
            IncomingEvent(
                channel="vk",
                chat_id="chat-1",
                message_id="msg-1",
                text="https://example.com/article",
            )
        )

        self.assertEqual(
            result.type,
            ObsidianResultType.ARTICLE_REVIEW_PREPARED,
        )
        self.assertIs(result.review_result, review_use_case.result)
        self.assertEqual(review_use_case.commands[0].article_id, 7)
        self.assertEqual(review_use_case.commands[0].analysis.id, 3)

    def test_execute_isolates_review_failure_from_channel_worker(self) -> None:
        """Ошибка 10.9 возвращается структурированно и не выходит из execute."""
        review_use_case = FakeReviewUseCase(
            error=PrepareObsidianReviewError("search failed")
        )
        use_case = _make_use_case(
            article_url_use_case=FakeArticleUrlUseCase(),
            article_analysis_use_case=FakeAnalysisUseCase(),
            obsidian_review_use_case=review_use_case,
        )

        result = use_case.execute(
            IncomingEvent(
                channel="telegram",
                chat_id="chat-1",
                message_id="msg-1",
                text="https://example.com/article",
            )
        )

        self.assertEqual(result.type, ObsidianResultType.ARTICLE_REVIEW_FAILED)
        self.assertIsInstance(result.error, PrepareObsidianReviewError)

    def test_execute_checks_stale_vault_before_article_in_common_flow(self) -> None:
        """Telegram/VK-независимый flow проверяет vault до article use case."""
        article_use_case = FakeArticleUrlUseCase()
        sync_manager = FakeVaultSyncManager()
        use_case = _make_use_case(
            article_url_use_case=article_use_case,
            user_identity_service=FakeUserIdentityService(),
            vault_sync_manager=sync_manager,
        )

        result = use_case.execute(
            _telegram_message("https://example.com/article")
        )

        self.assertEqual(sync_manager.auto_calls, [42])
        self.assertEqual(len(article_use_case.commands), 1)
        self.assertEqual(result.vault_sync_result.status, VaultSyncStatus.FRESH)

    def test_execute_uses_local_vault_when_automatic_github_check_fails(self) -> None:
        """Сбой GitHub не останавливает статью и возвращает предупреждение."""
        article_use_case = FakeArticleUrlUseCase()
        sync_manager = FakeVaultSyncManager(
            error=GitHubGatewayError("GitHub request failed with HTTP 503")
        )
        use_case = _make_use_case(
            article_url_use_case=article_use_case,
            user_identity_service=FakeUserIdentityService(),
            vault_sync_manager=sync_manager,
        )

        result = use_case.execute(
            _telegram_message("https://example.com/article")
        )

        self.assertEqual(result.type, ObsidianResultType.ARTICLE_PROCESSED)
        self.assertEqual(len(article_use_case.commands), 1)
        self.assertIsNone(result.error)
        self.assertEqual(
            result.vault_sync_warning.reason,
            VaultSyncWarningReason.UPDATE_FAILED,
        )
        self.assertEqual(result.vault_sync_warning.note_count, 3)

    def test_execute_stops_before_paid_pipeline_without_usable_snapshot(self) -> None:
        """Нет HEAD/tree или chunk marker — URL и LLM не запускаются."""
        article_use_case = FakeArticleUrlUseCase()
        analysis_use_case = FakeAnalysisUseCase()
        sync_manager = FakeVaultSyncManager(
            error=GitHubGatewayError("GitHub unavailable"),
            usable_local_snapshot=False,
        )
        use_case = _make_use_case(
            article_url_use_case=article_use_case,
            article_analysis_use_case=analysis_use_case,
            user_identity_service=FakeUserIdentityService(),
            vault_sync_manager=sync_manager,
        )

        result = use_case.execute(_telegram_message("https://example.com/article"))

        self.assertEqual(result.type, ObsidianResultType.GITHUB_SYNC_FAILED)
        self.assertEqual(article_use_case.commands, [])
        self.assertEqual(analysis_use_case.commands, [])
        self.assertIsNotNone(result.error)

    def test_embedding_warning_continues_with_ready_fts_snapshot(self) -> None:
        """Semantic-сбой не блокирует статью при готовых source SHA и FTS."""
        article_use_case = FakeArticleUrlUseCase()
        sync_manager = FakeVaultSyncManager(embedding_update_failed=True)
        use_case = _make_use_case(
            article_url_use_case=article_use_case,
            user_identity_service=FakeUserIdentityService(),
            vault_sync_manager=sync_manager,
        )

        result = use_case.execute(_telegram_message("https://example.com/article"))

        self.assertEqual(result.type, ObsidianResultType.ARTICLE_PROCESSED)
        self.assertEqual(len(article_use_case.commands), 1)
        self.assertEqual(
            result.vault_sync_warning.reason,
            VaultSyncWarningReason.EMBEDDING_UPDATE_FAILED,
        )

    def test_execute_stops_article_when_vault_configuration_is_missing(
        self,
    ) -> None:
        """Ошибка обязательной конфигурации не маскируется GitHub fallback."""
        article_use_case = FakeArticleUrlUseCase()
        use_case = _make_use_case(
            article_url_use_case=article_use_case,
            user_identity_service=FakeUserIdentityService(),
            vault_sync_manager=FakeVaultSyncManager(
                error=VaultConfigurationError(
                    VaultConfigurationErrorCode.MISSING
                )
            ),
        )

        result = use_case.execute(
            _telegram_message("https://example.com/article")
        )

        self.assertEqual(
            result.type,
            ObsidianResultType.GITHUB_VAULT_CONFIGURATION_REQUIRED,
        )
        self.assertEqual(article_use_case.commands, [])

    def test_execute_uses_local_vault_while_other_channel_syncs(self) -> None:
        """Активный lease не останавливает статью и объясняется предупреждением."""
        article_use_case = FakeArticleUrlUseCase()
        use_case = _make_use_case(
            article_url_use_case=article_use_case,
            user_identity_service=FakeUserIdentityService(),
            vault_sync_manager=FakeVaultSyncManager(
                status=VaultSyncStatus.IN_PROGRESS
            ),
        )

        result = use_case.execute(
            _telegram_message("https://example.com/article")
        )

        self.assertEqual(result.type, ObsidianResultType.ARTICLE_PROCESSED)
        self.assertEqual(len(article_use_case.commands), 1)
        self.assertIsNone(result.error)
        self.assertEqual(
            result.vault_sync_warning.reason,
            VaultSyncWarningReason.IN_PROGRESS,
        )
        self.assertEqual(result.vault_sync_warning.note_count, 3)

    def test_execute_returns_missing_url_without_saving_message(self) -> None:
        """Сообщение без URL не сохраняется и возвращает structured result."""
        message_repository = FakeIncomingMessageRepository()
        use_case = _make_use_case(
            article_url_use_case=FakeArticleUrlUseCase(),
            incoming_message_repository=message_repository,
        )

        result = use_case.execute(
            IncomingEvent(
                channel="vk",
                chat_id="chat-1",
                message_id="msg-1",
                text="hello",
            )
        )

        self.assertEqual(result.type, ObsidianResultType.ARTICLE_URL_MISSING)
        self.assertEqual(message_repository.messages, [])

    def test_execute_returns_status_for_registered_identity(self) -> None:
        """Команда `/status` в настройках показывает сведения о профиле."""
        use_case = _make_use_case(
            article_url_use_case=FakeArticleUrlUseCase(),
            user_identity_service=FakeUserIdentityService(),
        )

        use_case.dispatcher.execute(_telegram_message("/settings"))
        result = use_case.dispatcher.execute(_telegram_message("/status"))

        self.assertIn("Профиль", response_text(result))

    def test_repository_url_starts_github_authorization_when_account_is_missing(
        self,
    ) -> None:
        """Repository URL запускает Device Flow для внутреннего app_user."""
        starter = FakeGitHubConnectionStarter()
        manager = FakeVaultSelectionManager(
            error=GitHubAccountNotConnectedError("GitHub is not authorized")
        )
        use_case = _make_use_case(
            article_url_use_case=FakeArticleUrlUseCase(),
            user_identity_service=FakeUserIdentityService(),
            github_connection_starter=starter,
            vault_selection_manager=manager,
        )

        result = use_case.execute(
            _telegram_message("https://github.com/octocat/notes")
        )

        self.assertEqual(result.type, ObsidianResultType.GITHUB_CONNECT_STARTED)
        self.assertEqual(result.github_connection.authorization.user_code, "ABCD-EFGH")
        self.assertEqual(starter.app_user_ids, [42])
        response = use_case.dispatcher.execute(_telegram_message("https://github.com/octocat/notes"))
        self.assertIn("ABCD-EFGH", response_text(response))
        self.assertIn("https://github.com/login/device", response_text(response))
        self.assertEqual(tuple(action.url for action in response.suggested_actions if action.url is not None),
                         ("https://github.com/login/device",))

    def test_execute_reports_unconfigured_github_connector(self) -> None:
        """Repository URL сообщает об отключённой GitHub App конфигурации."""
        use_case = _make_use_case(
            article_url_use_case=FakeArticleUrlUseCase(),
            user_identity_service=FakeUserIdentityService(),
            vault_selection_manager=FakeVaultSelectionManager(
                error=GitHubAccountNotConnectedError("GitHub is not authorized")
            ),
        )

        result = use_case.execute(
            _telegram_message("https://github.com/octocat/notes")
        )

        self.assertEqual(
            result.type,
            ObsidianResultType.GITHUB_CONNECT_UNAVAILABLE,
        )

    def test_execute_selects_github_vault_for_shared_app_user(self) -> None:
        """Обычная GitHub-ссылка передаёт repository и path общему сервису."""
        manager = FakeVaultSelectionManager()
        use_case = _make_use_case(
            article_url_use_case=FakeArticleUrlUseCase(),
            user_identity_service=FakeUserIdentityService(),
            vault_selection_manager=manager,
        )

        result = use_case.execute(
            _telegram_message(
                "https://github.com/octocat/notes Vault/Personal"
            )
        )

        self.assertEqual(result.type, ObsidianResultType.GITHUB_VAULT_SELECTED)
        self.assertEqual(
            manager.calls,
            [(42, "https://github.com/octocat/notes", "Vault/Personal")],
        )

    def test_execute_confirms_and_cancels_vault_replacement(self) -> None:
        """Ответы `да` и `нет` управляют pending vault по `app_user_id`."""
        manager = FakeVaultSelectionManager(
            VaultSelectionStatus.REPLACEMENT_CONFIRMATION_REQUIRED
        )
        use_case = _make_use_case(
            article_url_use_case=FakeArticleUrlUseCase(),
            user_identity_service=FakeUserIdentityService(),
            vault_selection_manager=manager,
            obsidian_confirmation_service=FakeConfirmationService(None),
        )
        pending = use_case.execute(
            _telegram_message("https://github.com/octocat/second")
        )
        confirmed = use_case.execute(_telegram_message("да"))

        manager.replacement_pending = True
        cancelled = use_case.execute(_telegram_message("нет"))

        self.assertEqual(
            pending.type,
            ObsidianResultType
            .GITHUB_VAULT_REPLACEMENT_CONFIRMATION_REQUIRED,
        )
        self.assertEqual(
            confirmed.type,
            ObsidianResultType.GITHUB_VAULT_REPLACED,
        )
        self.assertEqual(
            cancelled.type,
            ObsidianResultType.GITHUB_VAULT_REPLACEMENT_CANCELLED,
        )

    def test_execute_disconnects_vault_only_after_confirmation(self) -> None:
        """Команда создаёт подтверждение, `нет` отменяет, а `да` удаляет vault."""
        manager = FakeVaultSelectionManager(selected=_test_vault(42))
        use_case = _make_use_case(
            article_url_use_case=FakeArticleUrlUseCase(),
            user_identity_service=FakeUserIdentityService(),
            vault_selection_manager=manager,
            obsidian_confirmation_service=FakeConfirmationService(None),
        )

        requested = use_case.execute(_telegram_message("/vault_disconnect"))
        cancelled = use_case.execute(_telegram_message("нет"))
        use_case.execute(_telegram_message("/vault_disconnect"))
        confirmed = use_case.execute(_telegram_message("да"))

        self.assertEqual(
            requested.type,
            ObsidianResultType.GITHUB_DISCONNECT_CONFIRMATION_REQUIRED,
        )
        self.assertEqual(
            cancelled.type,
            ObsidianResultType.GITHUB_DISCONNECT_CANCELLED,
        )
        self.assertEqual(
            confirmed.type,
            ObsidianResultType.GITHUB_DISCONNECTED,
        )
        self.assertIsNone(manager.selected)

    def test_execute_disconnect_reports_missing_vault(self) -> None:
        """Команда без активного vault не создаёт подтверждение."""
        use_case = _make_use_case(
            article_url_use_case=FakeArticleUrlUseCase(),
            user_identity_service=FakeUserIdentityService(),
            vault_selection_manager=FakeVaultSelectionManager(),
        )

        result = use_case.execute(_telegram_message("/vault_disconnect"))

        self.assertEqual(
            result.type,
            ObsidianResultType.GITHUB_DISCONNECT_NOT_CONNECTED,
        )

    def test_execute_hides_github_gateway_failure_behind_typed_result(self) -> None:
        """Сетевая ошибка GitHub не запускает article pipeline."""
        starter = FakeGitHubConnectionStarter(
            error=GitHubGatewayError("GitHub request failed with HTTP 503")
        )
        article_use_case = FakeArticleUrlUseCase()
        use_case = _make_use_case(
            article_url_use_case=article_use_case,
            user_identity_service=FakeUserIdentityService(),
            github_connection_starter=starter,
            vault_selection_manager=FakeVaultSelectionManager(
                error=GitHubAccountNotConnectedError("GitHub is not authorized")
            ),
        )

        result = use_case.execute(
            _telegram_message("https://github.com/octocat/notes")
        )

        self.assertEqual(result.type, ObsidianResultType.GITHUB_CONNECT_FAILED)
        self.assertEqual(article_use_case.commands, [])

    def test_authorization_completion_continues_original_vault_selection(self) -> None:
        """После Device Flow бот автоматически продолжает исходный repository."""
        starter = FakeGitHubConnectionStarter()
        manager = FakeVaultSelectionManager(
            error=GitHubAccountNotConnectedError("GitHub is not authorized")
        )
        completions = []
        use_case = _make_use_case(
            article_url_use_case=FakeArticleUrlUseCase(),
            user_identity_service=FakeUserIdentityService(),
            github_connection_starter=starter,
            vault_selection_manager=manager,
        )

        started = use_case.execute(
            _telegram_message("https://github.com/octocat/notes Vault"),
            completions.append,
        )
        manager.error = None
        starter.completion_handler(
            GitHubConnectionCompletion(
                GitHubConnectionCompletionStatus.CONNECTED,
                installation_count=1,
                account_login="octocat",
            )
        )

        self.assertEqual(started.type, ObsidianResultType.GITHUB_CONNECT_STARTED)
        self.assertEqual(len(completions), 3)  # Квитанция, авторизация, выбранный vault.
        self.assertIn("первую синхронизацию", response_text(completions[1].response))
        self.assertIn("octocat/notes", response_text(completions[2].response))
        self.assertTrue(all(reply.address == _telegram_message("текст").reply_address for reply in completions))
        self.assertEqual(
            manager.calls[-1],
            (42, "https://github.com/octocat/notes", "Vault"),
        )

    def test_authorization_without_installation_requests_app_setup(self) -> None:
        """После Device Flow без installation бот даёт ссылку настройки App."""
        starter = FakeGitHubConnectionStarter()
        manager = FakeVaultSelectionManager(
            error=GitHubAccountNotConnectedError("GitHub is not authorized")
        )
        completions = []
        use_case = _make_use_case(
            article_url_use_case=FakeArticleUrlUseCase(),
            user_identity_service=FakeUserIdentityService(),
            github_connection_starter=starter,
            vault_selection_manager=manager,
        )

        use_case.execute(
            _telegram_message("https://github.com/octocat/notes"),
            completions.append,
        )
        starter.completion_handler(
            GitHubConnectionCompletion(
                GitHubConnectionCompletionStatus.NO_INSTALLATIONS
            )
        )

        self.assertIn(starter.installation_url, response_text(completions[-1].response))

    def test_article_is_blocked_until_obsidian_has_vault(self) -> None:
        """Статьи внутри Obsidian требуют подключённый vault готового профиля."""
        article_use_case = FakeArticleUrlUseCase()
        use_case = _make_use_case(
            article_url_use_case=article_use_case,
            user_identity_service=FakeUserIdentityService(),
            vault_selection_manager=FakeVaultSelectionManager(),
        )

        result = use_case.execute(
            _telegram_message("https://example.com/article")
        )

        self.assertEqual(
            result.type,
            ObsidianResultType.VAULT_REQUIRED,
        )
        self.assertEqual(article_use_case.commands, [])

    def test_execute_registers_new_identity(self) -> None:
        """Команда `/register` запрашивает имя без создания пользователя."""
        identity_service = FakeRegisteringIdentityService()
        use_case = _make_use_case(
            article_url_use_case=FakeArticleUrlUseCase(),
            user_identity_service=identity_service,
        )

        result = use_case.execute(_telegram_message("/register"))

        self.assertEqual(result.type, IncomingMessageResultType.REGISTRATION_NAME_REQUIRED)
        self.assertIsNone(result.app_user)
        self.assertEqual(identity_service.register_calls, 0)

    def test_execute_saves_registration_name_before_vault(self) -> None:
        """Обычный текст после `/register` становится общим именем профиля."""
        identity_service = FakeRegisteringIdentityService()
        use_case = _make_use_case(
            article_url_use_case=FakeArticleUrlUseCase(),
            user_identity_service=identity_service,
            vault_selection_manager=FakeVaultSelectionManager(),
        )

        use_case.execute(_telegram_message("/register"))
        result = use_case.execute(_telegram_message("  Влад   Ерофеев  "))

        self.assertEqual(
            result.type,
            IncomingMessageResultType.REGISTRATION_NAME_SAVED,
        )
        self.assertEqual(result.app_user.display_name, "Влад Ерофеев")
        self.assertIsNone(use_case.modes.get(ChatModeKey(77, "telegram", "chat-1")))

    def test_ordinary_text_does_not_fill_legacy_null_name(self) -> None:
        """Обычный текст не заполняет имя профиля без активного ожидания."""
        identity_service = FakeRegisteringIdentityService(existing=AppUser(id=42))
        use_case = _make_use_case(
            article_url_use_case=FakeArticleUrlUseCase(),
            user_identity_service=identity_service,
        )
        use_case.execute(_telegram_message("Влад"))
        self.assertIsNone(identity_service._existing.display_name)

    def test_execute_name_command_changes_profile_name(self) -> None:
        """`/name` меняет общее имя пользователя всех связанных каналов."""
        identity_service = FakeUserIdentityService()
        use_case = _make_use_case(
            article_url_use_case=FakeArticleUrlUseCase(),
            user_identity_service=identity_service,
        )

        use_case.dispatcher.execute(_telegram_message("/settings"))
        result = use_case.dispatcher.execute(_telegram_message("/name Влад"))

        self.assertIn("Влад", response_text(result))
        self.assertEqual(identity_service.app_user.display_name, "Влад")

    def test_execute_no_without_confirmation_reports_missing_action(self) -> None:
        """`нет` без pending-действия не сообщает о несуществующей отмене."""
        use_case = _make_use_case(
            article_url_use_case=FakeArticleUrlUseCase(),
            user_identity_service=FakeUserIdentityService(),
            vault_selection_manager=FakeVaultSelectionManager(
                selected=_test_vault(42)
            ),
        )

        result = use_case.execute(_telegram_message("нет"))

        self.assertEqual(
            result.type,
            IncomingMessageResultType.CONFIRMATION_MISSING,
        )

    def test_execute_reports_already_registered_identity(self) -> None:
        """Повторный `/register` не создает пользователя заново."""
        identity_service = FakeRegisteringIdentityService(
            existing=AppUser(id=42, display_name="Test User")
        )
        use_case = _make_use_case(
            article_url_use_case=FakeArticleUrlUseCase(),
            user_identity_service=identity_service,
        )

        result = use_case.execute(_telegram_message("/register"))

        self.assertEqual(result.type, IncomingMessageResultType.ALREADY_REGISTERED)
        self.assertEqual(result.app_user.id, 42)
        self.assertEqual(identity_service.register_calls, 0)

    def test_execute_start_reports_registered_identity(self) -> None:
        """`/start` для привязанного канала возвращает registered-start result."""
        identity_service = FakeRegisteringIdentityService(
            existing=AppUser(id=42, display_name="Test User")
        )
        use_case = _make_use_case(
            article_url_use_case=FakeArticleUrlUseCase(),
            user_identity_service=identity_service,
        )

        result = use_case.execute(_telegram_message("/start"))

        self.assertEqual(result.type, IncomingMessageResultType.START_REGISTERED)
        self.assertEqual(result.app_user.id, 42)

    def test_execute_start_reports_unknown_identity(self) -> None:
        """`/start` для нового канала возвращает onboarding result."""
        use_case = _make_use_case(
            article_url_use_case=FakeArticleUrlUseCase(),
            user_identity_service=FakeRegisteringIdentityService(),
        )

        result = use_case.execute(_telegram_message("/start"))

        self.assertEqual(result.type, IncomingMessageResultType.START_UNREGISTERED)

    def test_execute_link_requests_rebind_confirmation_for_bound_identity(self) -> None:
        """`/link <code>` для привязанного канала просит подтвердить перепривязку."""
        identity_service = FakeRebindIdentityService()
        use_case = _make_use_case(
            article_url_use_case=FakeArticleUrlUseCase(),
            user_identity_service=identity_service,
        )

        use_case.dispatcher.execute(_private_event("/settings"))
        result = use_case.dispatcher.execute(_private_event("/link ABC123"))

        self.assertIn("Перенести аккаунт?", response_text(result))
        self.assertNotIn("/confirm", response_text(result))
        self.assertEqual("/confirm yes", result.actions[0].command)
        self.assertTrue(identity_service.rebind_requested)

    def test_addressed_yes_confirms_pending_rebind(self) -> None:
        """Адресная команда подтверждает ожидающую перепривязку канала."""
        identity_service = FakeRebindIdentityService()
        identity_service.pending_rebind = True
        use_case = _make_use_case(
            article_url_use_case=FakeArticleUrlUseCase(),
            user_identity_service=identity_service,
        )

        event = _private_event("/confirm yes")
        from compadre_assistant.core.presentation.incoming.ports import PendingConfirmation
        target = PendingConfirmation("core", "identity", 1, 1, event.reply_address, ())
        result = use_case.execute(replace(event, action_target=target))

        self.assertEqual(result.type, IncomingMessageResultType.LINK_REBOUND)
        self.assertEqual(result.app_user.id, 99)
        self.assertTrue(identity_service.rebind_confirmed)

    def test_addressed_no_cancels_pending_rebind(self) -> None:
        """Адресная команда отменяет ожидающую перепривязку канала."""
        identity_service = FakeRebindIdentityService()
        identity_service.pending_rebind = True
        use_case = _make_use_case(
            article_url_use_case=FakeArticleUrlUseCase(),
            user_identity_service=identity_service,
        )

        event = _private_event("/confirm no")
        from compadre_assistant.core.presentation.incoming.ports import PendingConfirmation
        target = PendingConfirmation("core", "identity", 1, 1, event.reply_address, ())
        result = use_case.execute(replace(event, action_target=target))

        self.assertEqual(result.type, IncomingMessageResultType.LINK_REBIND_CANCELLED)
        self.assertTrue(identity_service.rebind_cancelled)

    def test_execute_waits_for_yes_or_no_when_rebind_is_pending(self) -> None:
        """Ожидание identity не перехватывает обычный текст Obsidian."""
        identity_service = FakeRebindIdentityService()
        identity_service.pending_rebind = True
        article_use_case = FakeArticleUrlUseCase()
        use_case = _make_use_case(
            article_url_use_case=article_use_case,
            user_identity_service=identity_service,
        )

        result = use_case.execute(_telegram_message("потом"))

        self.assertEqual(
            result.type,
            ObsidianResultType.ARTICLE_URL_MISSING,
        )
        self.assertEqual(article_use_case.commands, [])

    def test_execute_reanalyze_forces_article_analysis(self) -> None:
        """Команда `/reanalyze` запускает анализ с force=True."""
        analysis_use_case = FakeAnalysisUseCase()
        use_case = _make_use_case(
            article_url_use_case=FakeArticleUrlUseCase(),
            article_analysis_use_case=analysis_use_case,
            user_identity_service=FakeUserIdentityService(),
        )

        result = use_case.execute(_telegram_message("/reanalyze 7"))

        self.assertEqual(result.type, ObsidianResultType.ARTICLE_REANALYZED)
        self.assertEqual(analysis_use_case.commands[0].article_id, 7)
        self.assertEqual(analysis_use_case.commands[0].app_user_id, 42)
        self.assertTrue(analysis_use_case.commands[0].force)

    def test_pending_review_accepts_local_yes_without_blocking_other_text(self) -> None:
        """Pending proposal оставляет обычный предметный текст доступным."""
        proposal = _proposal()
        confirmation = FakeConfirmationService(proposal)
        article_use_case = FakeArticleUrlUseCase()
        use_case = _make_use_case(
            article_url_use_case=article_use_case,
            user_identity_service=FakeUserIdentityService(),
            obsidian_confirmation_service=confirmation,
        )

        pending = use_case.execute(_telegram_message("позже"))
        applied = use_case.execute(_telegram_message("да"))

        self.assertEqual(
            pending.type,
            ObsidianResultType.ARTICLE_URL_MISSING,
        )
        self.assertEqual(applied.type, ObsidianResultType.ARTICLE_REVIEW_APPLIED)
        self.assertEqual(confirmation.confirm_calls, 1)
        self.assertEqual(article_use_case.commands, [])

    def test_repeat_reviewed_url_returns_saved_result_without_analysis(self) -> None:
        """Повторная reviewed-ссылка возвращает историю без нового LLM-вызова."""
        analysis = FakeAnalysisUseCase()
        confirmation = FakeConfirmationService(
            _proposal(status=ObsidianProposalStatus.APPLIED)
        )
        article_use_case = ReviewedArticleUrlUseCase()
        use_case = _make_use_case(
            article_url_use_case=article_use_case,
            article_analysis_use_case=analysis,
            user_identity_service=FakeUserIdentityService(),
            obsidian_confirmation_service=confirmation,
        )

        result = use_case.execute(
            _telegram_message("https://example.com/article")
        )

        self.assertEqual(result.type, ObsidianResultType.ARTICLE_REVIEWED_RESULT)
        self.assertEqual(len(article_use_case.commands), 1)
        self.assertEqual(len(analysis.commands), 1)
        self.assertFalse(analysis.commands[0].force)
        self.assertIsNotNone(result.analysis_result)


def _telegram_message(text: str) -> IncomingEvent:
    """Создаёт входящее Telegram-сообщение для команд incoming-flow."""
    return IncomingEvent(
        channel="telegram",
        chat_id="chat-1",
        message_id="msg-1",
        external_user_id="user-1",
        text=text,
    )


def _proposal(
    *,
    status: ObsidianProposalStatus = ObsidianProposalStatus.PENDING,
) -> ObsidianProposal:
    """Создаёт сохранённое skip-предложение для incoming-flow."""
    return ObsidianProposal(
        origin=PendingOrigin("telegram", "chat-1"),
        id=1,
        app_user_id=42,
        article_id=7,
        analysis_id=3,
        vault_id=1,
        action=ObsidianProposalAction.SKIP,
        reasoning="Материал не добавляет новых знаний.",
        base_commit_sha="commit",
        base_tree_sha="tree",
        status=status,
        completed_at=(datetime.now(UTC) if status is ObsidianProposalStatus.APPLIED else None),
    )


def _test_vault(app_user_id: int) -> ObsidianVault:
    """Создаёт выбранный vault для incoming-flow тестов."""
    return ObsidianVault(
        id=1,
        app_user_id=app_user_id,
        installation_id=101,
        repository_id=501,
        owner="octocat",
        repository="notes",
        branch="main",
        root_path="Vault",
    )


if __name__ == "__main__":
    unittest.main()
