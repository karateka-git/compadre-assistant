"""Одноразовые действия ответа без зависимости от SDK и хранилищ возможностей."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, replace
from secrets import token_urlsafe
from threading import RLock
from time import monotonic

from compadre_assistant.core.domain.users.entities import is_private_chat_address
from compadre_assistant.core.presentation.incoming.action_contracts import ActionScope
from compadre_assistant.core.presentation.incoming.events import IncomingEvent, ReplyAddress
from compadre_assistant.core.presentation.incoming.ports import (
    BoundReplyAction, CallbackOutcome, ConfirmationAction, PendingConfirmation, ReplyAction, ResponseView,
    ResponseViewDelivery,
)


@dataclass(frozen=True, slots=True)
class ActionContext:
    """Фиксирует владельца, ревизию режима, доступ, ввод и фоновую работу."""

    app_user_id: int | None
    mode_id: str | None
    mode_revision: int
    access: tuple[tuple[str, bool, bool, bool], ...]
    pending_request_id: str | None
    deferred_request_id: str | None = None

    def same_access(self, current: ActionContext | None) -> bool:
        """Проверяет владельца и доступ к возможности после смены экрана."""
        if current is None or self.app_user_id != current.app_user_id:
            return False
        return self.mode_id is None or any(
            name == self.mode_id and available and enabled and visible
            for name, available, enabled, visible in current.access
        )


@dataclass(frozen=True, slots=True)
class RegisteredAction:
    """Хранит точную команду и проверяемый серверный контекст токена."""

    response_id: str
    origin: ReplyAddress
    external_user_id: str
    context: ActionContext
    command: str
    expires_at: float
    confirmation: PendingConfirmation | None = None
    action: ConfirmationAction | None = None
    view: PreparedResponseView | None = None
    delivered_message_id: str | None = None
    selected: bool = False
    screen_bound: bool = False  # Кнопка действует только на подтверждённом ручном экране.
    action_target: object | None = None  # Серверные данные цели для проверки владельцем.
    section_revision: str | None = None  # Поколение данных раздела, например членство в семье.
    button_message_id: str | None = None  # Дополнительное сообщение с кнопкой.
    notice_message_id: str | None = None  # Дополнительная копия кнопки в текущей сводке VK.
    button_generation: int | None = None  # Поколение экрана с вынесенной кнопкой.


@dataclass(frozen=True, slots=True)
class _MenuSelection:
    """Хранит владельца опубликованного нижнего меню на срок показа подсказок."""

    origin: ReplyAddress
    context: ActionContext
    expires_at: float
    outcome: CallbackOutcome


@dataclass(frozen=True, slots=True)
class _ViewOwner:
    """Ограничивает замену экранов одним профилем, чатом и возможностью."""

    origin: ReplyAddress
    external_user_id: str
    app_user_id: int
    mode_id: str


@dataclass(frozen=True, slots=True)
class _ViewScope:
    """Связывает экран с владельцем и конкретной ревизией режима."""

    owner: _ViewOwner
    mode_revision: int
    key: str


@dataclass(frozen=True, slots=True)
class PreparedResponseView:
    """Связывает поколение кнопок с одной попыткой доставки."""

    scope: _ViewScope
    generation: int
    delivery: ResponseViewDelivery


@dataclass(slots=True)
class _DeliveredScreen:
    """Помнит подтверждённый экран конкретного автора до окончания срока."""

    expires_at: float
    generation: int = -1
    actions_expire_at: float = 0
    context: ActionContext | None = None
    actions: tuple[BoundReplyAction, ...] = ()
    view: PreparedResponseView | None = None
    button_messages: tuple[str, ...] = ()  # Клавиатуры сверх лимита одного сообщения.
    notice_messages: tuple[str, ...] = ()  # Дополнительные ряды последней фоновой сводки.


@dataclass(slots=True)
class _ViewSlot:
    """Хранит отдельно запланированную и подтверждённую доставку."""

    generation: int
    expires_at: float
    delivered_generation: int | None = None
    delivered_message_id: str | None = None
    delivered_in_parts: bool = False
    delivered_action_scope: ActionScope | None = None
    action_scope: ActionScope | None = None
    started: bool = False
    sending: bool = False
    cleanup_previous: bool = False
    retired: bool = False  # Новый экран уже доставлен, но этот ещё отправляется.


class ResponseActionStore:
    """Ограничивает срок и память токенов; перезапуск безопасно забывает их все."""

    def __init__(self, *, ttl_seconds: float = 600, max_entries: int = 4096,
                 clock: Callable[[], float] = monotonic) -> None:
        """Задаёт положительный TTL, предел записей и монотонные часы."""
        if ttl_seconds <= 0 or max_entries <= 0:
            raise ValueError("TTL и предел записей должны быть положительными")
        self._ttl = ttl_seconds
        self._limit = max_entries
        self._clock = clock
        self._entries: dict[str, RegisteredAction] = {}
        self._screens: dict[tuple[ReplyAddress, str], _DeliveredScreen] = {}
        self._views: dict[_ViewScope, _ViewSlot] = {}
        self._retirements: dict[_ViewOwner, tuple[int, float]] = {}
        self._menu_selections: dict[str, _MenuSelection] = {}
        self._action_events: dict[tuple[ReplyAddress, str | None, str, bool], float] = {}
        self._generation = 0
        self._lock = RLock()

    def accept_action_event(self, event: IncomingEvent, *, manual: bool = False) -> bool:
        """Резервирует ID до исполнения, раздельно для сообщений и callback канала.

        Args:
            event: Источник, автор и уникальный ID входящего события.
            manual: Принимается ручная команда доставленного экрана.

        Returns:
            True при первом приёме события за срок жизни записи.
        """
        key = (event.reply_address, event.external_user_id, event.message_id, manual)
        with self._lock:
            now = self._clock()
            while self._action_events:
                first = next(iter(self._action_events))
                if self._action_events[first] > now:
                    break
                del self._action_events[first]
            if key in self._action_events:
                return False
            if len(self._action_events) >= self._limit:
                del self._action_events[next(iter(self._action_events))]
            self._action_events[key] = now + self._ttl
            return True

    def remember_menu(self, origin: ReplyAddress, context: ActionContext, tokens: tuple[str, ...], *,
                      selected: bool = False) -> None:
        """Запоминает доставленные кнопки личного меню и принятый выбор автора."""
        outcome = CallbackOutcome.ALREADY_SELECTED if selected else CallbackOutcome.STALE_MENU
        with self._lock:
            self._prune()
            for token in tokens:
                if token not in self._menu_selections and len(self._menu_selections) >= self._limit:
                    del self._menu_selections[next(iter(self._menu_selections))]
                self._menu_selections[token] = _MenuSelection(origin, context, self._clock() + self._ttl, outcome)

    def menu_outcome(self, event: IncomingEvent, token: str, context: ActionContext | None) -> CallbackOutcome | None:
        """Читает исход известного меню только для владельца с теми же допусками."""
        if not is_private_chat_address(event.channel, event.external_user_id, event.chat_id):
            return None
        with self._lock:
            self._prune()
            entry = self._menu_selections.get(token)
            if entry is None or entry.origin != event.reply_address or not entry.context.same_access(context):
                return None
            return entry.outcome

    def event_generation(self) -> int:
        """Выдаёт порядковый номер до вызова обработчика события."""
        with self._lock:
            self._generation += 1
            return self._generation

    def screen_receipt(
        self, event: IncomingEvent, context: ActionContext, generation: int,
        actions: tuple[BoundReplyAction, ...], view: PreparedResponseView | None,
        previous: Callable[[bool], None] | None,
    ) -> Callable[[bool], None] | None:
        """Готовит подтверждение доставки ручных действий или очистку старого экрана.

        Args:
            event: Адрес чата и автор, включая пользователя до регистрации.
            context: Допуск на момент подготовки ответа.
            generation: Порядок исходного события.
            actions: Полный набор проверенных действий либо пустой набор при выходе.
            view: Управляемое представление с отдельным подтверждением ID сообщения.
            previous: Уведомление владельца, которое также должно получить результат.

        Returns:
            Однократный обработчик факта доставки для адаптера канала.
        """
        if not event.external_user_id:
            return previous
        key = event.reply_address, event.external_user_id
        with self._lock:
            self._prune()
            slot = self._screen_slot(key)
            expires = self._clock() + self._ttl
            slot.expires_at = expires
        finished = False

        def finish(delivered: bool) -> None:
            nonlocal finished
            with self._lock:
                if finished:
                    return
                finished = True
                view_slot = self._views.get(view.scope) if view else None
                view_ready = view is None or (
                    view_slot is not None and not view_slot.retired
                    and view_slot.delivered_generation == view.generation
                )
                if (delivered and self._screens.get(key) is slot and expires > self._clock()
                        and generation >= slot.generation and view_ready):
                    slot.actions_expire_at = expires
                    slot.generation = generation
                    slot.context = context
                    slot.actions = actions
                    slot.view = view
            if previous is not None:
                previous(delivered)

        return finish

    def has_manual_target(self, event: IncomingEvent, command: str) -> bool:
        """Проверяет наличие команды в сохранённом снимке до чтения допуска из БД.

        Результат служит для выбора маршрута. Допуск и состояние доставки
        проверяются отдельно в screen_actions и при приёме действия.
        """
        with self._lock:
            slot = self._screens.get((event.reply_address, event.external_user_id or ""))
            return bool(slot and any(action.needs_target and action.command == command for action in slot.actions))

    def current_confirmation_tokens(self, actions: tuple[BoundReplyAction, ...],
                                    pending: tuple[PendingConfirmation, ...]) -> set[str]:
        """Находит решения доставленного экрана, чьи ожидания всё ещё доступны."""
        with self._lock:
            return {action.token for action in actions
                    if (entry := self._entries.get(action.token)) is not None
                    and entry.confirmation in pending and entry.action in entry.confirmation.actions}

    def screen_actions(self, event: IncomingEvent, context: ActionContext) -> tuple[BoundReplyAction, ...]:
        """Возвращает снимок подтверждённой страницы только её текущему владельцу."""
        with self._lock:
            self._prune()
            slot = self._screens.get((event.reply_address, event.external_user_id or ""))
            if slot is None or slot.context != context or slot.actions_expire_at <= self._clock():
                return ()
            if slot.view is not None:
                view = self._views.get(slot.view.scope)
                if (view is None or view.retired or view.sending
                        or view.delivered_generation != slot.view.generation):
                    return ()
            # Успешный выбор уже мог погасить действие, пока следующий экран ещё в пути.
            if any(action.token and (not (entry := self._entries.get(action.token)) or entry.selected)
                   for action in slot.actions):
                return ()
            return slot.actions

    def prepare_view(
        self, event: IncomingEvent, context: ActionContext, generation: int, view: ResponseView,
    ) -> PreparedResponseView | None:
        """Готовит одну публикацию или замену подтверждённого сообщения.

        Args:
            event: Проверенный адрес, автор и при нажатии ID сообщения с кнопкой.
            context: Контекст активной возможности после повторной проверки.
            generation: Выданное событию поколение до вызова обработчика.
            view: Запрошенное представление возможности.

        Returns:
            Резерв доставки и поколение кнопок либо None при устаревшей
            операции, недоступном исходном сообщении или занятой доставке.
        """
        owner = self._view_owner(event, context)
        if owner is None:
            return None
        scope = _ViewScope(owner, context.mode_revision, view.key)
        with self._lock:
            self._prune()
            if view.cleanup_previous and generation <= self._retirements.get(owner, (0, 0))[0]:
                return None
            slot = self._views.get(scope)
            if slot is not None and (slot.sending or slot.retired or generation <= slot.generation):
                return None
            target = None
            if view.update:
                target = slot.delivered_message_id if slot is not None and slot.delivered_generation is not None else None
                # Переход от раздела может начаться вручную до подтверждения его списка.
                opening_screen = view.action_scope == ActionScope.SCREEN and (
                    slot is None or (slot.delivered_message_id is None and slot.action_scope == ActionScope.SECTION)
                )
                if event.callback_message_id not in (None, target) or (target is None and not opening_screen):
                    return None
            if slot is None:
                if len(self._views) >= self._limit:
                    candidate = next((item for item, state in self._views.items() if not state.sending), None)
                    if candidate is None:
                        return None
                    del self._views[candidate]
                slot = self._views[scope] = _ViewSlot(generation, self._clock() + self._ttl)
            slot.generation = generation
            slot.expires_at = self._clock() + self._ttl
            slot.started = False
            slot.cleanup_previous = view.cleanup_previous
            slot.action_scope = view.action_scope
            target_has_parts = target is not None and slot.delivered_in_parts
            section_transition = (target is not None and slot.delivered_action_scope is not None
                                  and view.action_scope is not None and slot.delivered_action_scope != view.action_scope)
        finish_replacement = (
            lambda message_id, multipart: self._finish_view(
                scope, generation, target, message_id, view.on_delivered, replacement=True, multipart=multipart,
            )
        ) if view.allow_multiple_messages or target_has_parts or section_transition else None
        delivery = ResponseViewDelivery(
            target, view.unavailable,
            lambda: self._start_view(scope, generation),
            lambda message_id: self._finish_view(scope, generation, target, message_id, view.on_delivered),
            allow_multiple_messages=view.allow_multiple_messages,
            target_has_multiple_messages=target_has_parts,
            finish_replacement=finish_replacement,
            section_transition=section_transition,
            screen_actions_in_menu=(view.screen_actions_in_menu and event.channel == "vk"
                                    and is_private_chat_address(event.channel, event.external_user_id, event.chat_id)),
        )
        return PreparedResponseView(scope, generation, delivery)

    def _start_view(self, scope: _ViewScope, generation: int) -> bool:
        with self._lock:
            self._prune()
            slot = self._views.get(scope)
            if slot is None or slot.generation != generation or slot.started or slot.retired:
                return False
            slot.started = True
            slot.sending = True
            return True

    def _finish_view(
        self, scope: _ViewScope, generation: int, target: str | None, message_id: str | None,
        on_delivered: Callable[[], None] | None, *, replacement: bool = False, multipart: bool = False,
    ) -> tuple[str, ...]:
        with self._lock:
            slot = self._views.get(scope)
            if slot is None or slot.generation != generation or not slot.sending:
                return ()
            slot.sending = False
            slot.expires_at = self._clock() + self._ttl
            previous_id = slot.delivered_message_id
            confirmed = bool(message_id and (
                target is None or (message_id != target if replacement else message_id == target)
            ))
            if slot.retired:
                del self._views[scope]
                return tuple(dict.fromkeys(value for value in (previous_id, message_id if confirmed else None) if value))
            retired = ()
            if confirmed:
                for token, entry in self._entries.items():
                    if entry.view is not None and entry.view.scope == scope and entry.view.generation == generation:
                        self._entries[token] = replace(entry, delivered_message_id=message_id)
                slot.delivered_generation = generation
                slot.delivered_message_id = message_id
                slot.delivered_in_parts = multipart
                slot.delivered_action_scope = slot.action_scope
                if slot.cleanup_previous:
                    retired = self._retire_views(scope.owner, generation)
                    if previous_id is not None and previous_id != message_id:
                        retired = (*retired, previous_id)
            elif target is not None and not replacement:
                # Неопределённый результат edit требует открыть представление снова.
                slot.delivered_generation = None
        if confirmed and on_delivered is not None:
            on_delivered()
        return retired

    def retire_views(self, event: IncomingEvent, context: ActionContext, generation: int) -> tuple[str, ...]:
        """Снимает с учёта прежние отслеживаемые экраны после доставки замены.

        Args:
            event: Проверенный адрес и автор исходного события.
            context: Профиль и режим прежнего экрана.
            generation: Номер события, доставившего замену.

        Returns:
            ID сообщений, которые больше нельзя обновить как представления.
        """
        owner = self._view_owner(event, context)
        with self._lock:
            self._prune()
            return self._retire_views(owner, generation) if owner is not None else ()

    @staticmethod
    def _view_owner(event: IncomingEvent, context: ActionContext) -> _ViewOwner | None:
        if not event.external_user_id or context.app_user_id is None or context.mode_id is None:
            return None
        return _ViewOwner(event.reply_address, event.external_user_id, context.app_user_id, context.mode_id)

    def _retire_views(self, owner: _ViewOwner, generation: int) -> tuple[str, ...]:
        # Незавершённый запрос к каналу сам отдаст свой ID на очистку. Иначе
        # его edit мог бы вернуть клавиатуру уже после отдельного снятия.
        self._retirements[owner] = (max(generation, self._retirements.get(owner, (0, 0))[0]),
                                    self._clock() + self._ttl)
        if len(self._retirements) > self._limit:
            del self._retirements[next(iter(self._retirements))]
        retired = []
        for scope, slot in tuple(self._views.items()):
            if scope.owner != owner or not slot.cleanup_previous or slot.generation >= generation or slot.retired:
                continue
            if slot.sending:
                slot.retired = True
            else:
                del self._views[scope]
                if slot.delivered_message_id is not None:
                    retired.append(slot.delivered_message_id)
        return tuple(retired)

    def managed_action_owner(self, event: IncomingEvent, token: str) -> str | None:
        """Возвращает режим известной кнопки только для её исходного автора и чата."""
        with self._lock:
            self._prune()
            entry = self._entries.get(token) if isinstance(token, str) else None
            if (entry is None or entry.view is None or entry.origin != event.reply_address
                    or entry.external_user_id != event.external_user_id):
                return None
            return entry.context.mode_id

    def _screen_slot(self, key: tuple[ReplyAddress, str]) -> _DeliveredScreen:
        slot = self._screens.get(key)
        if slot is None:
            if len(self._screens) >= self._limit:
                del self._screens[next(iter(self._screens))]
            slot = self._screens[key] = _DeliveredScreen(self._clock() + self._ttl)
        return slot

    def button_delivery(
        self, event: IncomingEvent, generation: int | None,
    ) -> Callable[[dict[str, str], tuple[str, ...] | None], tuple[str, ...]]:
        """Готовит подтверждение дополнительных клавиатур одного ответа канала.

        Args:
            event: Чат и владелец, которым доставляются кнопки.
            generation: Поколение основного ответа. Фоновая сводка передаёт
                None и дополняет поколение, действующее в начале доставки.

        Returns:
            Обработчик токенов и ID сообщений. До доставки None вместо списка
            ID резервирует новые кнопки. После доставки результат содержит ID
            клавиатур, которые больше не относятся к текущему экрану.
        """
        key = event.reply_address, event.external_user_id
        copies = generation is None
        with self._lock:
            self._prune()
            slot = self._screen_slot(key)
            expected = slot.generation if copies else generation

        def update(messages: dict[str, str], ids: tuple[str, ...] | None) -> tuple[str, ...]:
            with self._lock:
                current = self._screens.get(key)
                if ids is not None and (current is not slot or current.generation != expected):
                    return ids
                for token, message_id in messages.items():
                    entry = self._entries.get(token)
                    if entry is not None:
                        self._entries[token] = (replace(entry, notice_message_id=message_id) if copies else
                                                replace(entry, button_message_id=message_id, button_generation=expected))
                if ids is None:
                    return ()
                obsolete = current.notice_messages
                current.notice_messages = ids if copies else ()
                if not copies:
                    obsolete += current.button_messages
                    current.button_messages = ids
                return obsolete

        return update

    def callback_source(self, event: IncomingEvent, token: str) -> IncomingEvent | None:
        """Проверяет ID нажатой кнопки и восстанавливает адрес управляемой карточки."""
        with self._lock:
            self._prune()
            entry = self._entries.get(token)
            if entry is None or entry.origin != event.reply_address or entry.external_user_id != event.external_user_id:
                return event
            if entry.button_generation is not None:
                current = self._screens.get((event.reply_address, event.external_user_id))
                if current is None or current.generation != entry.button_generation:
                    return None
            companion = bool(event.callback_message_id and event.callback_message_id in (
                entry.button_message_id, entry.notice_message_id,
            ))
            if entry.button_message_id is not None and not companion:
                return None
            if entry.view is None or (not companion and (event.callback_message_id is not None
                                                         or not entry.view.delivery.screen_actions_in_menu)):
                return event
            slot = self._views.get(entry.view.scope)
            if slot is None or slot.delivered_generation != entry.view.generation:
                return event
            return replace(event, callback_message_id=slot.delivered_message_id)

    def protects_keyboard(self, event: IncomingEvent, token: str) -> bool:
        """Проверяет, могло ли нажатие прийти с управляемой клавиатуры."""
        if event.callback_message_id is None:
            return False
        with self._lock:
            self._prune()
            action = self._entries.get(token) if isinstance(token, str) else None
            return (
                action is not None and action.view is not None and action.origin == event.reply_address
                or any(scope.owner.origin == event.reply_address and slot.delivered_message_id == event.callback_message_id
                       for scope, slot in self._views.items())
            )

    def register(self, event: IncomingEvent, context: ActionContext,
                 actions: tuple[tuple[ReplyAction, PendingConfirmation | None, ConfirmationAction | None], ...],
                 *, view: PreparedResponseView | None = None, screen_bound: bool = False,
                 ) -> tuple[BoundReplyAction, ...]:
        """Связывает действия одного ответа с непрозрачными случайными токенами.

        Args:
            event: Проверенный исходный адрес с явным отправителем.
            context: Снимок допуска именно этого ответа.
            actions: Проверенные описания действий и необязательные адресные ожидания.
            view: Поколение управляемого ответа, требующее подтверждения доставки.
            screen_bound: Обычная кнопка также требует активного снимка экрана.

        Returns:
            Контракт сериализации адаптером; команда в callback не передаётся.
        """
        if not event.external_user_id or len(actions) > self._limit:
            return ()
        with self._lock:
            self._prune()
            while len(self._entries) + len(actions) > self._limit:
                del self._entries[next(iter(self._entries))]
            response_id = token_urlsafe(16)
            result = []
            for description, confirmation, action in actions:
                token = "" if description.url is not None else token_urlsafe(24)
                if token:
                    self._entries[token] = RegisteredAction(
                        response_id, event.reply_address, event.external_user_id, context,
                        description.command, self._clock() + self._ttl, confirmation, action, view,
                        screen_bound=screen_bound, section_revision=description.menu_revision, action_target=description.action_target,
                    )
                result.append(BoundReplyAction(
                    description.label, token, response_id, description.row,
                    description.scope, description.purpose, description.destination, description.url,
                    description.command, description.url_revision, confirmation.description if confirmation else "",
                    description.action_target is not None or description.url is not None,
                ))
            return tuple(result)

    def claim(
        self, event: IncomingEvent, token: str, *, context: ActionContext | None = None,
        allowed_commands: frozenset[str] | None = None, manual: bool = False,
    ) -> RegisteredAction | CallbackOutcome | None:
        """Атомарно принимает один выбор, обезвреживая соседние кнопки.

        Чужой автор не потребляет токен владельца. После допуска к проверке
        контекста токен не восстанавливается даже при ошибке с неизвестным исходом.
        Другие ответы с тем же адресным ожиданием также становятся неактивными.

        Args:
            event: Адрес, автор и ID фактически нажатого сообщения.
            token: Непрозрачный токен действия.
            context: Проверенный текущий контекст автора кнопки.
            allowed_commands: Команды, которые чат может принять в текущем состоянии.
            manual: Проверить принадлежность токена текущему доставленному экрану.

        Returns:
            Действие после допуска, подсказка владельцу известного экрана либо None.
        """
        if not isinstance(token, str) or len(token) != 32:
            return None
        with self._lock:
            self._prune()
            entry = self._entries.get(token)
            if entry is None or entry.origin != event.reply_address or entry.external_user_id != event.external_user_id:
                return None
            if entry.screen_bound and not entry.selected and (context is None or not any(
                    item.token == token for item in self.screen_actions(event, context))):
                return CallbackOutcome.STALE_MENU if entry.context.same_access(context) else None
            if entry.selected or entry.view is not None:
                in_menu = entry.view is not None and entry.view.delivery.screen_actions_in_menu
                matches_source = (event.callback_message_id == entry.delivered_message_id
                                  or event.callback_message_id is None and in_menu)
                screen_menu = entry.screen_bound and event.channel == "vk" and event.callback_message_id is None
                # У ручного выбора простого сообщения канал не сообщает ID самой клавиатуры.
                selected_by_text = entry.screen_bound and entry.selected and entry.delivered_message_id is None
                valid_source = (entry.delivered_message_id is not None and (manual or matches_source)
                                or screen_menu or selected_by_text)
                if not valid_source or not entry.context.same_access(context):
                    return None
                if entry.selected:
                    return CallbackOutcome.ALREADY_SELECTED
            if entry.view is not None:
                slot = self._views.get(entry.view.scope)
                if (context != entry.context or slot is None or slot.retired
                        or slot.delivered_generation != entry.view.generation):
                    return CallbackOutcome.STALE_MENU
                if slot.sending or (not manual and event.callback_message_id != slot.delivered_message_id):
                    return None
            if allowed_commands is not None and entry.command not in allowed_commands:
                return None
            # Справка читает текущий контекст. Она оставляет кнопки шага действующими.
            if entry.command.split(maxsplit=1)[0] == "/help" and entry.confirmation is None:
                return entry
            if manual and not self.accept_action_event(event, manual=True):
                return CallbackOutcome.ALREADY_SELECTED
            selected_source = event.callback_message_id if context == entry.context else None
            if manual and entry.view is not None:
                selected_source = entry.delivered_message_id
            for key, other in tuple(self._entries.items()):
                same_confirmation = (entry.confirmation is not None
                                     and other.origin == entry.origin
                                     and other.context.app_user_id == entry.context.app_user_id
                                     and other.confirmation == entry.confirmation)
                if other.response_id == entry.response_id and (selected_source is not None or entry.screen_bound):
                    self._entries[key] = replace(other, selected=True, delivered_message_id=selected_source)
                elif other.response_id == entry.response_id or (same_confirmation and not other.selected):
                    del self._entries[key]
            return entry

    def _prune(self) -> None:
        now = self._clock()
        for key, slot in tuple(self._screens.items()):
            if now >= slot.expires_at:
                del self._screens[key]
        for token, entry in tuple(self._entries.items()):
            if now >= entry.expires_at:
                del self._entries[token]
        for scope, slot in tuple(self._views.items()):
            if not slot.sending and now >= slot.expires_at:
                del self._views[scope]
        for owner, (_, expires_at) in tuple(self._retirements.items()):
            if now >= expires_at:
                del self._retirements[owner]
        for token, entry in tuple(self._menu_selections.items()):
            if now >= entry.expires_at:
                del self._menu_selections[token]
