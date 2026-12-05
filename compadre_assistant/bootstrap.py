"""Собирает общие зависимости приложения и явно регистрирует возможности."""

from __future__ import annotations

import sqlite3
import logging
from dataclasses import dataclass, replace
from secrets import token_urlsafe
from threading import Event, RLock
from datetime import UTC, datetime
from functools import partial
from pathlib import Path
from contextlib import contextmanager
from collections.abc import Callable, Iterator, Mapping

from compadre_assistant.core.presentation.incoming.pending_input import PendingInput, PendingInputStore
from compadre_assistant.core.presentation.incoming.action_selection import ActionContext, ResponseActionStore
from compadre_assistant.capabilities.admin.bootstrap import create_admin_runtime
from compadre_assistant.capabilities.admin.data.configuration import load_admin_profile, load_admin_timeweb_config
from compadre_assistant.capabilities.admin.presentation.handler import AdminCapability
from compadre_assistant.capabilities.ai.bootstrap import create_ai_runtime
from compadre_assistant.capabilities.ai.data.configuration import AiConfig, load_ai_config
from compadre_assistant.capabilities.ai.presentation.handler import AiCapability
from compadre_assistant.capabilities.family.bootstrap import create_family_capability, create_shopping_notifications
from compadre_assistant.capabilities.family.data.expense_recognition import ReceiptRecognizer, receipt_timeout_seconds
from compadre_assistant.capabilities.family.presentation.handler import FamilyCapability
from compadre_assistant.capabilities.settings.presentation.handler import SettingsCapability
from compadre_assistant.core.data.config import load_messenger_dialogs
from compadre_assistant.core.presentation.incoming.deferred_actions import DeferredActions

from compadre_assistant.core.domain.capability_preferences import CapabilityDefault, GetUserCapabilitySelections
from compadre_assistant.core.presentation.notifications import NotificationRetry, NotificationSend, NotificationSource, NotificationTarget
from compadre_assistant.core.presentation.incoming.events import IncomingEvent, ReplyAddress
from compadre_assistant.core.presentation.incoming.ports import (
    BoundReplyAction,
    CallbackOutcome,
    ChannelCompletionHandler,
    CommandMenuUpdate,
    CommandMenuUpdateHandler,
    IncomingCapabilityPort,
    IncomingResponse,
    BackgroundReply,
    PendingInputExpiryHandler,
    ReplyAction,
)
from compadre_assistant.core.presentation.incoming.dispatcher import (
    IncomingMessageDispatcher,
    pending_expired_reply,
)
from compadre_assistant.core.presentation.incoming.registry import CapabilityRegistry

from compadre_assistant.core.domain.users.identity import UserIdentityService
from compadre_assistant.core.domain.users.entities import is_private_chat_address
from compadre_assistant.capabilities.obsidian.bootstrap import (
    AnalyzeArticleUseCaseFactory,
    GitHubConnectionStarter,
    ObsidianProcessRuntime,
    ProcessArticleUrlUseCaseFactory,
    ObsidianCapability,
    obsidian_descriptor,
    create_obsidian_process_runtime,
    process_url_for_cli,
    validate_external_http_url,
    validate_github_app_config,
    ObsidianConfig,
    load_obsidian_config,
    ObsidianConfigError,
    EmbeddingConfig,
    GitHubAppConfig,
)
from compadre_assistant.capabilities.obsidian.smoke import (
    AnalysisSmokeError,
    PipelineSmokeError,
    SQLiteSmokeError,
    run_analysis_smoke,
    run_pipeline_smoke,
    run_sqlite_smoke,
)
from compadre_assistant.presentation.shared.keyboard import VK_BOTTOM_MAX_ROWS, keyboard_rows
from compadre_assistant.core.data.sqlite.connection import connect_database
from compadre_assistant.core.data.sqlite.chat_mode_repository import SQLiteChatModeRepository
from compadre_assistant.core.data.sqlite.capability_preference_repository import SQLiteUserCapabilityPreferenceRepository
from compadre_assistant.core.domain.capability_preferences import UserCapabilityPreferenceRepository
from compadre_assistant.core.domain.chat_modes import ChatModeRepository
from compadre_assistant.core.data.sqlite.user_identity_repository import (
    SQLiteAppUserRepository,
    SQLiteExternalIdentityRepository,
    SQLiteIdentityLinkTokenRepository,
    SQLiteIdentityRebindConfirmationRepository,
    SQLiteIdentityLifecycleRepository,
)


LOGGER = logging.getLogger(__name__)
# Публичный ID режима для серверной конфигурации и диагностики.
AI_CAPABILITY_ID = AiCapability.descriptor.capability_id
# Неполный снимок требует нового чтения, даже если консервативное меню доставлено.
INCOMPLETE_MENU_SNAPSHOT = "Неполный снимок подтверждений"
_MENU_TOKEN_PREFIX = "menu."  # Отличает опубликованные действия раздела от действий сообщения.


@dataclass(frozen=True, slots=True)
class _MenuSnapshot:
    """Хранит проверенное меню, владельца и контекст его адресных действий."""

    update: CommandMenuUpdate
    complete: bool
    owner_id: int | None
    callback_context: ActionContext | None = None


def create_user_identity_service(connection: sqlite3.Connection) -> UserIdentityService:
    """Собирает сервис регистрации пользователей и привязки внешних каналов."""
    return UserIdentityService(
        app_user_repository=SQLiteAppUserRepository(connection),
        external_identity_repository=SQLiteExternalIdentityRepository(connection),
        link_token_repository=SQLiteIdentityLinkTokenRepository(connection),
        rebind_confirmation_repository=SQLiteIdentityRebindConfirmationRepository(
            connection
        ),
        lifecycle_repository=SQLiteIdentityLifecycleRepository(connection),
    )


def create_incoming_message_dispatcher(
    *,
    capabilities: tuple[IncomingCapabilityPort, ...],
    user_identity_service: UserIdentityService,
    chat_mode_repository: ChatModeRepository,
    capability_preference_repository: UserCapabilityPreferenceRepository,
    disabled_capabilities: tuple[CapabilityDescriptor, ...] = (),
    profile_access: Mapping[str, Callable[[int], bool]] | None = None,
    messenger_dialogs: Mapping[str, str | None] | None = None,
) -> IncomingMessageDispatcher:
    """Явно регистрирует собранные возможности и общий сценарий профиля.

    Args:
        capabilities: Только включённые обработчики, включая пользовательские реализации.
        user_identity_service: Общий сервис проверенных identities.
        chat_mode_repository: Хранилище режима конкретного чата.
        capability_preference_repository: Хранилище личного выбора AppUser.
        disabled_capabilities: Метаданные отключённых входов без внешних зависимостей.
        profile_access: Проверки допуска к ограниченным возможностям по ID профиля.
        messenger_dialogs: Публичные диалоги включённых каналов установки.

    Returns:
        Диспетчер с проверенным реестром точек входа.

    Raises:
        ValueError: Реестр содержит конфликт ID или команд входа.
    """
    return IncomingMessageDispatcher(
        registry=CapabilityRegistry(
            (*capabilities, SettingsCapability(messenger_dialogs, lambda user_id: user_identity_service.linked_channels(user_id))),
            disabled_capabilities, profile_access=profile_access,
        ),
        user_identity_service=user_identity_service,
        chat_mode_repository=chat_mode_repository,
        capability_preference_repository=capability_preference_repository,
    )


def validate_enabled_capabilities(enabled_capabilities: tuple[str, ...]) -> None:
    """Проверяет выбранные ID относительно доступных сборок приложения.

    Args:
        enabled_capabilities: ID из конфигурации запуска.

    Raises:
        ValueError: Список содержит повторный или неизвестный ID.
    """
    if len(set(enabled_capabilities)) != len(enabled_capabilities):
        raise ValueError("Конфликт ID включённых возможностей")
    unknown = set(enabled_capabilities) - {
        "obsidian", AI_CAPABILITY_ID, AdminCapability.descriptor.capability_id, FamilyCapability.descriptor.capability_id,
    }
    if unknown:
        raise ValueError(
            f"Неизвестные возможности в конфигурации: {', '.join(sorted(unknown))}"
        )


def load_obsidian_profile(
    enabled_capabilities: tuple[str, ...],
) -> ObsidianConfig | None:
    """Загружает предметный профиль только для включённого Obsidian.

    Args:
        enabled_capabilities: Проверенные ID выбранных возможностей.

    Returns:
        Профиль Obsidian либо `None`, если возможность отключена.

    Raises:
        ObsidianConfigError: Настройки включённой возможности некорректны.
    """
    return load_obsidian_config() if "obsidian" in enabled_capabilities else None


class ChannelMessageProcessor:
    """Держит один реестр процесса и открывает core scope на каждое событие."""

    def __init__(self, *, database_path: Path,
                 capabilities: tuple[IncomingCapabilityPort, ...],
                 disabled_capabilities: tuple[CapabilityDescriptor, ...] = (),
                 profile_access: Mapping[str, Callable[[int], bool]] | None = None,
                 messenger_dialogs: Mapping[str, str | None] | None = None,
                 notification_sources: tuple[tuple[str, NotificationSource], ...] = ()) -> None:
        """Регистрирует обработчики при запуске без соединения с SQLite.

        Args:
            database_path: Общий путь SQLite для коротких core scopes.
            capabilities: Уже собранные входы включённых возможностей.
            disabled_capabilities: Метаданные отключённых входов.
            profile_access: Проверки допуска к ограниченным возможностям по ID профиля.
            messenger_dialogs: Публичные диалоги включённых каналов установки.

        Raises:
            ValueError: Повторный ID или команда входа в реестре.
        """
        self._notification_sources = notification_sources
        self._database_path = database_path
        self._pending_inputs = PendingInputStore()
        self._deferred_actions = DeferredActions()
        self._deferred_menu_closed = Event()
        self._response_actions = ResponseActionStore()
        # Ручной вход связан с последней подтверждённой доставкой в данном личном чате.
        self._registry = CapabilityRegistry(
            (*capabilities, SettingsCapability(messenger_dialogs, self._linked_channels)),
            disabled_capabilities, profile_access=profile_access,
        )
        # Одна блокировка сохраняет порядок публикаций при параллельных событиях.
        self._menu_lock = RLock()
        self._published_menus: dict[ReplyAddress, _MenuSnapshot] = {}
        # Снимок раздела на момент доставки адресных кнопок вместо обычного меню.
        self._screen_menu_snapshots: dict[ReplyAddress, _MenuSnapshot] = {}
        self._menu_failures: dict[ReplyAddress, str] = {}
        self._unregistered_menu_events: dict[ReplyAddress, IncomingEvent] = {}
        self._expiry_attempts: dict[ReplyAddress, tuple[str, _MenuSnapshot]] = {}

    def _notification_target(self, capability_id: str, user_id: int) -> NotificationTarget:
        with connect_database(self._database_path) as db:
            # Профиль, доступ и личная привязка читаются из одного снимка.
            db.execute("BEGIN")
            user = SQLiteAppUserRepository(db).get_by_id(user_id)
            if user is None:
                return NotificationTarget(False)
            defaults = tuple(CapabilityDefault(d.capability_id, d.enabled_by_default)
                             for d in self._registry.descriptors())
            selections = GetUserCapabilitySelections(SQLiteUserCapabilityPreferenceRepository(db), defaults)
            personal = self._registry.for_user(selections.execute(user_id), app_user_id=user_id, private_chat=True)
            if personal.by_id(capability_id) is None:
                return NotificationTarget(False)
            identities = create_user_identity_service(db)
            matches = [identity for identity in identities.list_known_private_chats(user)
                       if identity.channel == user.notification_channel
                       and is_private_chat_address(identity.channel, identity.external_user_id, identity.external_chat_id)
                       and identities.owns_known_private_chat(user, identity)]
            if len(matches) != 1:
                return NotificationTarget(True)
            return NotificationTarget(True, ReplyAddress(matches[0].channel, matches[0].external_chat_id))

    def dispatch_notifications(self, channel: str, send: NotificationSend, *, now: datetime | None = None) -> None:
        """Предлагает подключённым источникам одну отправку через работающий канал.

        Args:
            channel: ID адаптера, запустившего фоновый цикл.
            send: Отправка одного готового сообщения с подтверждением API.
            now: Время проверки сроков; по умолчанию текущее UTC.
        """
        for capability_id, source in self._notification_sources:
            route = partial(self._notification_target, capability_id)

            def deliver(user_id: int, address: ReplyAddress, response: IncomingResponse) -> None:
                # Адаптер получает сообщение только для всё ещё выбранного и принадлежащего профилю адреса.
                try:
                    current = route(user_id)
                except Exception as error:
                    # Адаптер ещё не вызван, поэтому повтор безопасен.
                    raise NotificationRetry(5) from error
                if address.channel != channel or current != NotificationTarget(True, address):
                    raise NotificationRetry(1)
                if channel == "vk":
                    with self._menu_lock:
                        send(address, self._vk_notice_with_screen(address, response))
                else:
                    send(address, response)
            source.dispatch(channel, now or datetime.now(UTC), route, deliver)

    def _delivered_notice_actions(self, user_id: int, address: ReplyAddress) -> tuple[BoundReplyAction, ...]:
        return tuple(action for _, source in self._notification_sources
                     for action in source.delivered_actions(user_id, address))

    def _vk_notice_with_screen(self, address: ReplyAddress, response: IncomingResponse) -> IncomingResponse:
        """Добавляет кнопку сводки к проверенным действиям текущего экрана личного VK."""
        event = IncomingEvent(address.channel, address.chat_id, "notification-menu", "/help", address.chat_id)
        with connect_database(self._database_path) as db:
            identities = create_user_identity_service(db)
            known = identities.find_known_private_chat(address.channel, address.chat_id)
            if known is None:
                raise NotificationRetry(1)
            dispatcher = IncomingMessageDispatcher(
                registry=self._registry, pending_inputs=self._pending_inputs, deferred_actions=self._deferred_actions,
                user_identity_service=identities, chat_mode_repository=SQLiteChatModeRepository(db),
                capability_preference_repository=SQLiteUserCapabilityPreferenceRepository(db),
            )
            context = dispatcher.action_context(event)
            actions = self._response_actions.screen_actions(event, context)
            if not actions:
                menu, _ = dispatcher.command_menu_snapshot(event, known_user=known[0], preserve_expired=True,
                                                           cleanup_pending=False)
                options = replace(response, bound_actions=(), suggested_actions=menu.section_actions or ())
                actions = dispatcher.bind_response_actions(event, options, self._response_actions,
                                                           view_origin=context).bound_actions
        return replace(response, bound_actions=(*actions, *response.bound_actions),
                       button_delivery=self._response_actions.button_delivery(event, None))

    def _linked_channels(self, app_user_id: int) -> frozenset[str]:
        with connect_database(self._database_path) as connection:
            return create_user_identity_service(connection).linked_channels(app_user_id)

    def close_deferred_actions(self) -> None:
        """Останавливает отложенные действия до закрытия зависимостей возможностей."""
        self._deferred_menu_closed.set()
        self._deferred_actions.close()

    def reply_for_unsupported_input(self, address: ReplyAddress) -> IncomingResponse | None:
        """Возвращает состояние занятого чата для события без поддерживаемого ввода.

        Args:
            address: Исходный адрес сообщения без текста и поддерживаемых вложений.

        Returns:
            Ответ занятого чата либо None для обычной подсказки адаптера.
        """
        with self._pending_inputs.lock(address):
            if self._deferred_actions.get(address) is not None:
                return IncomingMessageDispatcher.busy_reply()
        return None

    def _deferred_access(self, event: IncomingEvent, app_user_id: int,
                         capability_id: str, required_mode: str | None) -> bool:
        with connect_database(self._database_path) as connection:
            dispatcher = IncomingMessageDispatcher(
                registry=self._registry,
                user_identity_service=create_user_identity_service(connection),
                chat_mode_repository=SQLiteChatModeRepository(connection),
                capability_preference_repository=SQLiteUserCapabilityPreferenceRepository(connection),
            )
            return dispatcher.may_finish_deferred(event, app_user_id, capability_id, required_mode)

    @property
    def menu_delivery_failures(self) -> dict[ReplyAddress, str]:
        """Возвращает снимок ошибок доставки, ожидающих повторной попытки."""
        with self._menu_lock:
            return dict(self._menu_failures)

    def reconcile_menus(
        self, handler: CommandMenuUpdateHandler, *, notify_expiry: PendingInputExpiryHandler | None = None,
    ) -> None:
        """Восстанавливает или сверяет меню всех известных личных чатов.

        Вызывать при запуске с готовым обработчиком и после изменения серверной
        доступности или подтверждений. Повторный вызов проверяет TTL ввода и
        передаёт каналу только изменившиеся либо ранее не доставленные меню.

        Args:
            handler: Callback вне SQLite scope. False означает, что канал
                оставил меню без публикации.
            notify_expiry: Доставка уведомления с меню для истёкшего ожидания VK.
        """
        with self._menu_lock:
            try:
                with connect_database(self._database_path) as connection:
                    service = create_user_identity_service(connection)
                    identities = service.list_all_known_private_chats()
            except Exception as error:
                LOGGER.error("Could not enumerate known chats for menu reconciliation: error_type=%s", type(error).__name__)
                return
            events = {
                ReplyAddress(identity.channel, identity.external_chat_id):
                    (IncomingEvent(identity.channel, identity.external_chat_id, "menu-reconcile",
                                   "/help"), False)
                for _, identity in identities
            }
            for address in self._pending_inputs.addresses():
                if address in events:
                    continue
                if address in self._unregistered_menu_events:
                    events[address] = (self._unregistered_menu_events[address], True)
                elif notify_expiry is not None:
                    events[address] = (
                        IncomingEvent(address.channel, address.chat_id, "menu-reconcile", "/help"), False,
                    )
            for address in self._menu_failures:
                if address not in events and address in self._unregistered_menu_events:
                    events[address] = (self._unregistered_menu_events[address], True)
            for event, allow_unknown in events.values():
                if notify_expiry is not None:
                    if event.channel != "vk" or self._notify_pending_expiry(event, allow_unknown, notify_expiry):
                        continue
                self._reconcile_menu_event(event, handler, allow_unknown=allow_unknown)

    def run_menu_reconciliation(
        self, handler: CommandMenuUpdateHandler, stop: Event, *, interval_seconds: float = 30.0,
        notify_expiry: PendingInputExpiryHandler | None = None,
    ) -> None:
        """Запускает сверку при старте и периодически до сигнала остановки.

        Args:
            handler: Callback канала для публикации меню.
            stop: Сигнал завершения фонового цикла владельцем процесса.
            interval_seconds: Период проверки TTL и повторных доставок.
            notify_expiry: Доставка уведомления с меню для истёкшего ожидания VK.

        Raises:
            ValueError: Период не положителен.
        """
        if interval_seconds <= 0:
            raise ValueError("interval_seconds must be positive")
        self.reconcile_menus(handler, notify_expiry=notify_expiry)
        while not stop.wait(interval_seconds):
            self.reconcile_menus(handler, notify_expiry=notify_expiry)

    def _notify_pending_expiry(
        self, event: IncomingEvent, allow_unknown: bool, notify: PendingInputExpiryHandler,
    ) -> bool:
        """Доставляет сообщение с актуальным меню при истечении ожидания."""
        address = event.reply_address
        with self._pending_inputs.lock(address):
            pending = self._pending_inputs.get(address)
            if pending is None or not pending.retry_command or not self._pending_inputs.expired(pending):
                self._expiry_attempts.pop(address, None)
                return False
            try:
                # Блокировка чата сохраняет порядок с отменой и заменой ожидания.
                # SQLite scope заканчивается до внешней отправки.
                snapshot = self._read_menu_snapshot(event, allow_unknown=allow_unknown, expired_input=pending)
                if snapshot is None:
                    self._pending_inputs.clear(address, pending.request_id)
                    self._expiry_attempts.pop(address, None)
                    return False
                attempt = self._expiry_attempts.get(address)
                if attempt is None or attempt[0] != pending.request_id:
                    attempt = (pending.request_id, self._prepare_menu_callbacks(snapshot))
                    self._expiry_attempts[address] = attempt
                matches_attempt = self._same_menu_snapshot(attempt[1], snapshot)
                delivery = attempt[1] if matches_attempt else self._prepare_menu_callbacks(snapshot)
                if notify(pending.request_id, pending_expired_reply(pending), delivery.update):
                    self._pending_inputs.clear(address, pending.request_id)
                    self._expiry_attempts.pop(address, None)
                    # VK может подтвердить первую попытку с тем же random_id.
                    if (matches_attempt
                            and self._read_menu_snapshot(event, allow_unknown=allow_unknown) == snapshot):
                        self._record_menu_delivery(delivery)
                    else:
                        self._menu_failures[address] = "Состояние меню изменилось во время доставки"
                else:
                    self._menu_failures[address] = "Не удалось доставить уведомление об истечении"
            except Exception as error:
                self._menu_failures[address] = str(error)
                LOGGER.error("Could not notify about expired pending input: error_type=%s", type(error).__name__)
            return True

    def _reconcile_menu_event(
        self, event: IncomingEvent, handler: CommandMenuUpdateHandler, *,
        allow_unknown: bool,
        send: Callable[[CommandMenuUpdate], bool | None] | None = None,
    ) -> None:
        """Под процессной блокировкой перечитывает состояние перед доставкой."""
        address = event.reply_address
        try:
            snapshot = self._read_menu_snapshot(event, allow_unknown=allow_unknown)
            if snapshot is None:
                return
            if send is None and self._same_menu_snapshot(self._screen_menu_snapshots.get(address), snapshot):
                return
            if not snapshot.complete:
                # Скрываем /confirm, пока источник подтверждений недоступен.
                self._menu_failures.setdefault(address, INCOMPLETE_MENU_SNAPSHOT)
            published = self._published_menus.get(address)
            if (published is not None and self._same_menu_projection(published.update, snapshot.update)
                    and published.callback_context == snapshot.callback_context
                    and self._menu_failures.get(address) in (None, INCOMPLETE_MENU_SNAPSHOT)):
                if snapshot.complete:
                    self._acknowledge_menu(replace(published, complete=True))
                return
            delivery = self._prepare_menu_callbacks(snapshot)
            update = delivery.update
            sent = send(update) if send is not None else None
            if sent is False:
                self._menu_failures[address] = "Не удалось доставить меню с ответом"
                return
            if sent is None:
                if send is not None and not self._same_menu_snapshot(
                    self._read_menu_snapshot(event, allow_unknown=allow_unknown), snapshot,
                ):
                    self._menu_failures[address] = "Состояние меню изменилось во время доставки"
                    return
                if handler(update) is False:
                    return
            if not self._same_menu_snapshot(self._read_menu_snapshot(event, allow_unknown=allow_unknown), snapshot):
                self._menu_failures[address] = "Состояние меню изменилось во время доставки"
                return
            self._record_menu_delivery(delivery)
        except Exception as error:
            self._menu_failures[address] = str(error)
            LOGGER.error("Could not deliver reconciled command menu: error_type=%s", type(error).__name__)

    @staticmethod
    def _same_menu_projection(published: CommandMenuUpdate | None, current: CommandMenuUpdate) -> bool:
        if published is None or published.address != current.address:
            return False
        old_actions, actions = published.menu.section_actions, current.menu.section_actions
        if current.address.channel == "vk":
            # Новая редакция требует доставки даже при прежних подписях.
            def projection(action: ReplyAction) -> tuple[str, str | None, str | None, str | None, object | None]:
                callback_command = action.command if action.callback_in_menu else None
                return action.label, action.url, action.menu_revision, callback_command, action.action_target

            return tuple(map(projection, old_actions or ())) == tuple(map(projection, actions or ()))
        return published == current

    @classmethod
    def _same_menu_snapshot(cls, previous: _MenuSnapshot | None, current: _MenuSnapshot) -> bool:
        return (previous is not None and previous.owner_id == current.owner_id and previous.complete == current.complete
                and previous.callback_context == current.callback_context
                and cls._same_menu_projection(previous.update, current.update))

    @staticmethod
    def _prepare_menu_callbacks(snapshot: _MenuSnapshot) -> _MenuSnapshot:
        if snapshot.callback_context is None:
            return snapshot
        tokens = tuple((action.label, _MENU_TOKEN_PREFIX + token_urlsafe(24))
                       for action in (snapshot.update.menu.section_actions or ()) if action.callback_in_menu)
        return replace(snapshot, update=replace(snapshot.update, callback_tokens=tokens))

    def _claim_menu_callback(self, event: IncomingEvent, token: str) -> tuple[ActionContext, ReplyAction] | None:
        if not is_private_chat_address(event.channel, event.external_user_id, event.chat_id):
            return None
        address = event.reply_address
        with self._menu_lock:
            published = self._published_menus.get(address)
            if published is None or published.callback_context is None:
                return None
            label = next((label for label, value in published.update.callback_tokens if value == token), None)
            if label is None:
                return None
            current = self._read_menu_snapshot(event, allow_unknown=False, read_only=True)
            if current is None or not self._same_menu_snapshot(published, current):
                return None
            matches = [item for item in (published.update.menu.section_actions or ())
                       if item.callback_in_menu and item.label == label]
            if len(matches) != 1:
                return None
            # Принимаем только один переход из подтверждённой публикации.
            del self._published_menus[address]
            self._response_actions.remember_menu(
                address, published.callback_context, tuple(value for _, value in published.update.callback_tokens),
                selected=True,
            )
            return published.callback_context, matches[0]

    def _record_menu_delivery(self, snapshot: _MenuSnapshot) -> None:
        address = snapshot.update.address
        if snapshot.callback_context is not None:
            self._response_actions.remember_menu(
                address, snapshot.callback_context, tuple(token for _, token in snapshot.update.callback_tokens),
            )
        self._screen_menu_snapshots.pop(address, None)
        if snapshot.complete:
            self._acknowledge_menu(snapshot)
        else:
            self._published_menus[address] = snapshot
            self._menu_failures[address] = INCOMPLETE_MENU_SNAPSHOT

    def _acknowledge_menu(self, snapshot: _MenuSnapshot) -> None:
        address = snapshot.update.address
        self._published_menus[address] = snapshot
        self._menu_failures.pop(address, None)
        if self._pending_inputs.get(address) is None:
            self._unregistered_menu_events.pop(address, None)

    def _read_menu_snapshot(
        self, event: IncomingEvent, *, allow_unknown: bool, expired_input: PendingInput | None = None,
        read_only: bool = False,
    ) -> _MenuSnapshot | None:
        """Читает меню и владельца без доставки и без обновления identity."""
        address = event.reply_address
        if allow_unknown and not is_private_chat_address(
                address.channel, event.external_user_id, address.chat_id):
            return None
        callback_context = None
        with connect_database(self._database_path) as connection:
            service = create_user_identity_service(connection)
            known = service.find_known_private_chat(address.channel, address.chat_id)
            owner = None
            if known is not None:
                owner, current = known
                if event.external_user_id is None:
                    event = replace(event, external_user_id=current.external_user_id)
                elif event.external_user_id != current.external_user_id:
                    return None
            elif not allow_unknown or service.has_known_chat_address(address.channel, address.chat_id):
                return None
            elif not read_only:
                self._unregistered_menu_events[address] = event
            dispatcher = IncomingMessageDispatcher(
                registry=self._registry, pending_inputs=self._pending_inputs,
                deferred_actions=self._deferred_actions,
                user_identity_service=service,
                chat_mode_repository=SQLiteChatModeRepository(connection),
                capability_preference_repository=SQLiteUserCapabilityPreferenceRepository(connection),
            )
            if expired_input is not None and not dispatcher.may_notify_input_expired(
                event, expired_input, known_user=owner,
            ):
                return None
            menu, complete = dispatcher.command_menu_snapshot(
                event, known_user=owner, preserve_expired=True,
                cleanup_pending=not read_only,
            )
            if known is not None and not service.owns_known_private_chat(*known):
                return None
            if owner is not None and address.channel == "vk" and menu.section_actions:
                rows = keyboard_rows(menu.section_actions)
                if len(rows) > VK_BOTTOM_MAX_ROWS:
                    # Дополнительное сообщение остаётся видимым при смене нижнего
                    # меню. Его кнопки требуют токена именно доставленного снимка.
                    menu = replace(menu, section_actions=tuple(
                        replace(action, callback_in_menu=True) if index >= VK_BOTTOM_MAX_ROWS and action.url is None else action
                        for index, row in enumerate(rows) for action in row))
            if owner is not None and address.channel == "vk" and any(
                item.callback_in_menu for item in (menu.section_actions or ())
            ):
                callback_context = dispatcher.action_context(event)
        if address.channel == "vk" and menu.section_actions is not None:
            # В нижнем меню публикуются действия раздела; справка и подтверждения не меняют его снимок.
            menu = replace(menu, items=(), pending_input_label=None)
            complete = True
        return _MenuSnapshot(CommandMenuUpdate(address, menu), complete, owner.id if owner is not None else None,
                             callback_context)

    def deliver_response_menu(
        self, event: IncomingEvent, handler: CommandMenuUpdateHandler,
        send: Callable[[CommandMenuUpdate | None], tuple[bool, bool | None]],
        *, screen_actions_in_menu: bool = False, preserve_screen_menu: bool = False,
    ) -> bool:
        """Доставляет ответ и по возможности актуальное меню исходного чата.

        Args:
            event: Исходный адрес с явным автором события.
            handler: Адресная доставка меню, если её поддерживает канал.
            send: Доставка ответа. Возвращает успех всего ответа и успех
                доставки меню либо None при отсутствии подходящей части.
            screen_actions_in_menu: Ответ сам заменяет меню адресными кнопками экрана.
            preserve_screen_menu: При отказе или справке сохранить действующее меню карточки.

        Returns:
            Успех ответа, независимый от результата адресной доставки меню.
        """
        delivered = None

        def send_with_menu(update: CommandMenuUpdate) -> bool | None:
            nonlocal delivered
            # Даже исключение адаптера не должно вызвать повтор ответа без меню.
            delivered = False
            delivered, menu_delivered = send(update)
            return menu_delivered

        with self._menu_lock:
            address = event.reply_address
            if screen_actions_in_menu:
                delivered, menu_delivered = send(None)
                if menu_delivered:
                    self._published_menus.pop(address, None)
                    self._menu_failures.pop(address, None)
                    self._screen_menu_snapshots.pop(address, None)
                    # Подтверждение карточки могло изменить предметное состояние.
                    try:
                        snapshot = self._read_menu_snapshot(event, allow_unknown=True)
                        if snapshot is not None:
                            self._screen_menu_snapshots[address] = snapshot
                    except Exception as error:
                        LOGGER.error("Could not read section menu after screen delivery: error_type=%s", type(error).__name__)
                return delivered
            if preserve_screen_menu and address in self._screen_menu_snapshots:
                try:
                    snapshot = self._read_menu_snapshot(event, allow_unknown=True)
                except Exception as error:
                    LOGGER.error("Could not verify active screen menu: error_type=%s", type(error).__name__)
                    snapshot = None
                if snapshot is not None and self._same_menu_snapshot(self._screen_menu_snapshots[address], snapshot):
                    return send(None)[0]
            if not self._deferred_menu_closed.is_set():
                self._reconcile_menu_event(event, handler, allow_unknown=True, send=send_with_menu)
        return send(None)[0] if delivered is None else delivered

    def section_actions(self, event: IncomingEvent) -> tuple[ReplyAction, ...] | None:
        """Читает действия раздела через проверенный снимок без исполнения команд.

        Args:
            event: Адрес и явный автор запроса; текст игнорируется.

        Returns:
            Действия раздела, включая пустой набор, либо None при отсутствии
            проекции раздела. Ошибка источника передаётся вызывающему.
        """
        with self._menu_lock:
            snapshot = self._read_menu_snapshot(event, allow_unknown=True, read_only=True)
        return snapshot.update.menu.section_actions if snapshot is not None else None

    def __call__(self, incoming_message: IncomingEvent,
                 completion_handler: ChannelCompletionHandler | None = None,
                 menu_update_handler: CommandMenuUpdateHandler | None = None, *,
                 defer_origin_menu: bool = False) -> IncomingResponse:
        """Обрабатывает событие в коротком core scope.

        Args:
            incoming_message: Событие с identity и адресом исходного чата.
            completion_handler: Доставка последующего ответа каналу.
            menu_update_handler: Необязательная доставка изменившегося меню.
            defer_origin_menu: Сверить меню текущего адреса при доставке ответа.

        Returns:
            Текстовый ответ независимо от результата обновления меню.
        """
        return self._process(incoming_message, completion_handler, menu_update_handler,
                             defer_origin_menu=defer_origin_menu)

    def select_action(self, event: IncomingEvent, token: str,
                      completion_handler: ChannelCompletionHandler | None = None,
                      menu_update_handler: CommandMenuUpdateHandler | None = None, *,
                      defer_origin_menu: bool = False) -> IncomingResponse:
        """Выбирает адресное действие по серверному токену.

        Args:
            event: Канал, чат, явный автор и ID исходного сообщения. Текст игнорируется.
            token: Только непрозрачный token из response.bound_actions.
            completion_handler: Доставка фоновых ответов с тем же контрактом.
            menu_update_handler: Публикация изменившегося меню.
            defer_origin_menu: Сверить меню текущего адреса при доставке ответа.

        Returns:
            Обычный ответ, результат для всплывающей подсказки или безопасный отказ.
        """
        return self._process(event, completion_handler, menu_update_handler,
                             token=token if isinstance(token, str) else "",
                             defer_origin_menu=defer_origin_menu)

    def select_callback(self, event: IncomingEvent, token: str,
                        completion_handler: ChannelCompletionHandler | None = None,
                        menu_update_handler: CommandMenuUpdateHandler | None = None, *,
                        defer_origin_menu: bool = False) -> IncomingResponse:
        """Принимает нажатие с уникальным ID события и выбирает адресное действие.

        Args:
            event: Проверенные канал, чат, автор и уникальный ID события канала.
            token: Непрозрачный токен адресной кнопки.
            completion_handler: Доставка фоновых ответов.
            menu_update_handler: Доставка изменившегося меню.
            defer_origin_menu: Сверить меню при доставке ответа в исходный чат.

        Returns:
            Ответ выбора, подсказка для нажатия либо признак повторной доставки.
        """
        if not self._response_actions.accept_action_event(event):
            return IncomingResponse.for_callback(CallbackOutcome.DUPLICATE_EVENT)
        return self.select_action(event, token, completion_handler, menu_update_handler,
                                  defer_origin_menu=defer_origin_menu)

    def _process(self, incoming_message: IncomingEvent,
                 completion_handler: ChannelCompletionHandler | None,
                 menu_update_handler: CommandMenuUpdateHandler | None,
                 *, token: str | None = None, defer_origin_menu: bool = False) -> IncomingResponse:
        action_store = self._response_actions
        generation = action_store.event_generation()
        menu_choice = None
        section_callback = token is not None and token.startswith(_MENU_TOKEN_PREFIX)
        if section_callback:
            try:
                menu_choice = self._claim_menu_callback(incoming_message, token)
            except Exception as error:
                LOGGER.error("Could not validate section menu callback: error_type=%s", type(error).__name__)
        if token is not None:
            resolved = action_store.callback_source(incoming_message, token)
            if resolved is None:
                return IncomingResponse.for_callback(CallbackOutcome.STALE_MENU)
            incoming_message = resolved
        menu_updates: list[CommandMenuUpdate] = []
        origin = IncomingEvent(
            incoming_message.channel, incoming_message.chat_id, incoming_message.message_id,
            "ответ", incoming_message.external_user_id, action_layout=incoming_message.action_layout,
        )

        def refresh_deferred_menu(address: ReplyAddress) -> None:
            if menu_update_handler is None:
                return
            with self._menu_lock:
                if self._deferred_menu_closed.is_set():
                    return
                # Сверка берёт актуального владельца и состояние по сохранённому адресу.
                event = IncomingEvent(address.channel, address.chat_id, "menu-reconcile", "/help")
                self._reconcile_menu_event(event, menu_update_handler, allow_unknown=False)

        with connect_database(self._database_path) as connection:
            dispatcher = IncomingMessageDispatcher(
                registry=self._registry,
                pending_inputs=self._pending_inputs,
                deferred_actions=self._deferred_actions,
                deferred_access=self._deferred_access,
                deferred_menu_refresh=refresh_deferred_menu if menu_update_handler is not None else None,
                response_actions=action_store,
                notification_actions=self._delivered_notice_actions,
                user_identity_service=create_user_identity_service(connection),
                chat_mode_repository=SQLiteChatModeRepository(connection),
                capability_preference_repository=SQLiteUserCapabilityPreferenceRepository(connection),
            )
            try:
                original_context = dispatcher.action_context(incoming_message)
            except Exception:
                original_context = None
            completion_context = original_context

            def deliver(reply: BackgroundReply) -> None:
                """Связывает фоновые действия только с неизменившимся исходным чатом."""
                response = replace(reply.response, bound_actions=(), after_delivery=None)
                if completion_context is not None and reply.address == origin.reply_address:
                    try:
                        with connect_database(self._database_path) as background_connection:
                            background_dispatcher = IncomingMessageDispatcher(
                                registry=self._registry, pending_inputs=self._pending_inputs,
                                deferred_actions=self._deferred_actions,
                                user_identity_service=create_user_identity_service(background_connection),
                                chat_mode_repository=SQLiteChatModeRepository(background_connection),
                                capability_preference_repository=SQLiteUserCapabilityPreferenceRepository(background_connection),
                            )
                            current = background_dispatcher.action_context(origin)
                            if not completion_context.same_access(current):
                                return
                            if current == completion_context:
                                response = background_dispatcher.resume_navigation(origin, response)
                                response = background_dispatcher.bind_response_actions(
                                    origin, response, action_store, view_origin=completion_context,
                                    generation=generation, expected_context=completion_context,
                                )
                            else:
                                response = replace(response, manual_screen=False, suggested_actions=(), actions=(),
                                                   preserve_manual_screen=True, preserve_source_actions=True)
                    except Exception as error:
                        LOGGER.error("Could not bind background response actions: error_type=%s", type(error).__name__)
                        return
                response = replace(response, suggested_actions=tuple(
                    action for action in response.suggested_actions if action.url is None
                ))
                completion_handler(BackgroundReply(reply.address, response))

            completion = deliver if completion_handler is not None else None
            menu_handler = menu_updates.append if menu_update_handler is not None else None
            if token is None and not incoming_message.menu_choice and incoming_message.text.lstrip().startswith("/"):
                text = " ".join(incoming_message.text.split())
                if " " in text and self._registry.by_command(text.split()[0]) is not None:
                    notices = dispatcher.notification_actions_for(incoming_message)
                    token = next((action.token for action in notices if action.command == text), None)
            if token is None:
                response = dispatcher.execute(incoming_message, completion, menu_handler)
            elif menu_choice is not None and menu_choice[0] == original_context:
                command_event = replace(incoming_message, text=menu_choice[1].command, action_target=menu_choice[1].action_target, images=(),
                                        menu_choice=False, menu_revision=None)
                response = dispatcher.execute(command_event, completion, menu_handler)
                response = replace(response, preserve_source_actions=True)
            elif token.startswith("notice.") and original_context is not None and (
                    destination := dispatcher.notification_destination(incoming_message, token)) is not None:
                capability_id, command, reference = destination
                response = dispatcher.execute(replace(incoming_message, text=command, action_target=reference),
                                              completion, menu_handler)
                entered = dispatcher.action_context(incoming_message)
                if (response.error is None and entered.app_user_id == original_context.app_user_id
                        and entered.mode_id == capability_id
                        and entered.mode_revision == original_context.mode_revision + 1):
                    original_context = entered
            else:
                if section_callback and (outcome := action_store.menu_outcome(incoming_message, token, original_context)):
                    return IncomingResponse.for_callback(outcome)
                response = dispatcher.select_action(
                    incoming_message, token, action_store, completion, menu_handler,
                )
                if response.callback_outcome is not None:
                    return response
            if response.after_delivery is not None and original_context is not None:
                # Принятый фоновый ввод уже погашен, когда итог готов к доставке.
                completion_context = replace(original_context, pending_request_id=None)
            if (response.view is None and response.error is None and original_context is not None
                    and original_context.mode_id is not None):
                close_views = response.close_managed_views
                if not close_views:
                    try:
                        current = dispatcher.action_context(origin)
                        close_views = (current.app_user_id, current.mode_id, current.mode_revision) != (
                            original_context.app_user_id, original_context.mode_id, original_context.mode_revision,
                        )
                    except Exception as error:
                        LOGGER.error("Could not validate managed view transition: error_type=%s", type(error).__name__)
                if close_views:
                    response = replace(response, retire_views_after_delivery=lambda: action_store.retire_views(
                        origin, original_context, generation,
                    ))
            response = dispatcher.bind_response_actions(
                incoming_message, response, action_store, view_origin=original_context,
                generation=generation,
            )
        if menu_update_handler is not None:
            with self._menu_lock:
                # Первое сообщение личного чата также требует публикации:
                # до него у адаптера ещё нет снимка, даже если команда не меняла меню.
                addresses = list(dict.fromkeys(update.address for update in menu_updates))
                if (incoming_message.reply_address not in addresses
                        and incoming_message.reply_address not in self._published_menus):
                    addresses.append(incoming_message.reply_address)
                for address in addresses:
                    if defer_origin_menu and address == incoming_message.reply_address:
                        continue
                    self._reconcile_menu_event(
                        IncomingEvent(address.channel, address.chat_id,
                                      "menu-reconcile", "/help",
                                      incoming_message.external_user_id
                                      if address == incoming_message.reply_address else None),
                        menu_update_handler,
                        allow_unknown=address == incoming_message.reply_address,
                    )
        return response


@contextmanager
def create_channel_message_processor(
    *, database_path: Path, runtime: ObsidianProcessRuntime | None = None,
    obsidian_config: ObsidianConfig | None = None,
    use_case_factory: ProcessArticleUrlUseCaseFactory | None = None,
    analysis_use_case_factory: AnalyzeArticleUseCaseFactory | None = None,
    enabled_capabilities: tuple[str, ...] = ("obsidian",),
    ai_config: AiConfig | None = None,
    messenger_dialogs: Mapping[str, str | None] | None = None,
) -> Iterator[ChannelMessageProcessor]:
    """Создаёт процессные входы и закрывает принадлежащие им клиенты при выходе.

    Args:
        database_path: Общий путь SQLite для событий и предметных операций.
        runtime: Процессные зависимости Obsidian либо `None`.
        obsidian_config: Профиль настроек включённой возможности.
        use_case_factory: Подменная фабрика article pipeline для тестов.
        analysis_use_case_factory: Подменная фабрика анализа для тестов.
        enabled_capabilities: Явно включённые ID.
        ai_config: Профиль ИИ либо None для чтения ASK_* при включении.
        messenger_dialogs: Публичные диалоги либо None для чтения настроек установки.

    Yields:
        Обработчик всех сообщений процесса с одним реестром.

    Raises:
        ValueError: Список включённых ID или профиль возможности некорректен.
    """
    try:
        validate_enabled_capabilities(enabled_capabilities)
        admin_id = AdminCapability.descriptor.capability_id
        admin_enabled = admin_id in enabled_capabilities
        trusted_admin_ids = load_admin_profile() if admin_enabled else frozenset()
        if "obsidian" in enabled_capabilities and obsidian_config is None:
            raise ValueError("Для включённого Obsidian требуется его профиль настроек")
        entry = ObsidianCapability(
            database_path=database_path,
            openai_base_url=obsidian_config.openai_base_url,
            openai_api_key=obsidian_config.openai_api_key,
            openai_model=obsidian_config.openai_model,
            runtime=runtime, use_case_factory=use_case_factory,
            analysis_use_case_factory=analysis_use_case_factory,
            chunking_config=obsidian_config.chunking,
            embedding_config=obsidian_config.embedding,
            created_note_tag=obsidian_config.obsidian_created_note_tag,
        ) if "obsidian" in enabled_capabilities else None
        with (
            create_admin_runtime(enabled=admin_enabled) as admin,
            create_ai_runtime(enabled=AI_CAPABILITY_ID in enabled_capabilities, database_path=database_path, config=ai_config) as ai,
        ):
            capabilities = (entry,) if entry is not None else ()
            disabled = () if entry is not None else (
                obsidian_descriptor(),
            )
            if ai is not None:
                capabilities += (ai,)
            else:
                disabled += (AiCapability.descriptor,)
            if admin is not None:
                capabilities += (admin,)
            else:
                disabled += (AdminCapability.descriptor,)
            sources = ()
            if FamilyCapability.descriptor.capability_id in enabled_capabilities:
                def family_member_names(app_user_ids: tuple[int, ...]) -> Mapping[int, str | None]:
                    """Передаёт имена профилей, уже проверенных семейным сценарием."""
                    with connect_database(database_path) as connection:
                        profiles = SQLiteAppUserRepository(connection)
                        return {
                            app_user_id: profile.display_name
                            for app_user_id in app_user_ids
                            if (profile := profiles.get_by_id(app_user_id)) is not None
                        }

                def receipt_settings() -> tuple[str, str, str, float]:
                    """Загружает профиль только при запросе распознавания расхода."""
                    profile = ai_config or load_ai_config()
                    return profile.base_url, profile.api_key, profile.model, receipt_timeout_seconds()

                capabilities += (create_family_capability(database_path, family_member_names,
                                                          ReceiptRecognizer(receipt_settings)),)
                sources = (("family", create_shopping_notifications(database_path, family_member_names)),)
            else:
                disabled += (FamilyCapability.descriptor,)
            processor = ChannelMessageProcessor(
                database_path=database_path,
                messenger_dialogs=load_messenger_dialogs() if messenger_dialogs is None else messenger_dialogs,
                capabilities=capabilities,
                notification_sources=sources,
                disabled_capabilities=disabled,
                profile_access={admin_id: trusted_admin_ids.__contains__} if admin_enabled else None,
            )
            try:
                yield processor
            finally:
                processor.close_deferred_actions()
    finally:
        if runtime is not None:
            runtime.close()
