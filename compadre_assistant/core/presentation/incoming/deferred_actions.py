"""Ограничивает процессные действия, которые можно отменить после приёма ввода."""

from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from contextvars import copy_context
from time import monotonic
from dataclasses import dataclass, field
import logging
from threading import Event, Lock
from uuid import uuid4

from compadre_assistant.core.presentation.incoming.events import ReplyAddress
from compadre_assistant.core.presentation.incoming.menu import BUSY_COMMAND_MENU
from compadre_assistant.core.presentation.incoming.ports import CancellableAction, CommandMenu, IncomingResponse, PreparedResult
from compadre_assistant.core.presentation.message_content import text_content


_LOGGER = logging.getLogger(__name__)


@dataclass(eq=False, slots=True)
class DeferredAction:
    """Хранит одно поколение работы и исходного владельца в памяти процесса."""

    address: ReplyAddress
    app_user_id: int
    external_user_id: str | None
    request_id: str = field(default_factory=lambda: uuid4().hex)  # Привязывает кнопку отмены к работе.
    cancelled: Event = field(default_factory=Event, repr=False)
    submitted: bool = False  # Исполнитель занял слот до выхода сетевого вызова.
    exits: tuple[str, ...] = ()  # Разрешённые владельцем переходы без отмены работы.
    menu: CommandMenu = BUSY_COMMAND_MENU  # Проекция действующего поколения работы.
    detached: bool = False  # Чат освобождён, слот пула остаётся за работой.
    result_claimed: bool = False  # Отделённый результат также может быть принят только один раз.


class DeferredActions:
    """Хранит принятые действия и исполняет до четырёх работ без очереди."""

    def __init__(self, *, capacity: int = 4) -> None:
        """Создаёт пул с общим пределом для зарезервированных и начатых работ."""
        self._executor = ThreadPoolExecutor(max_workers=capacity, thread_name_prefix="incoming-action")
        self._capacity = capacity
        self._actions: dict[ReplyAddress, DeferredAction] = {}
        self._slots: set[DeferredAction] = set()
        self._lock = Lock()
        self._closed = False

    def get(self, address: ReplyAddress) -> DeferredAction | None:
        """Возвращает действующее поколение по адресу чата."""
        with self._lock:
            return self._actions.get(address)

    def reserve(self, address: ReplyAddress, app_user_id: int, external_user_id: str | None,
                *, exits: tuple[str, ...] = (), menu: CommandMenu = BUSY_COMMAND_MENU) -> DeferredAction | None:
        """Занимает место до отправки квитанции; None означает отсутствие свободного слота."""
        with self._lock:
            if self._closed or len(self._slots) >= self._capacity or address in self._actions:
                return None
            action = DeferredAction(address, app_user_id, external_user_id, exits=exits, menu=menu)
            self._slots.add(action)
            self._actions[address] = action
            return action

    def detach(self, action: DeferredAction) -> None:
        """Освобождает чат для разрешённого перехода, сохраняя работу в пуле."""
        with self._lock:
            if self._actions.get(action.address) is action:
                del self._actions[action.address]
                action.detached = True

    def cancel(self, action: DeferredAction) -> bool:
        """Снимает только переданное поколение и помечает его результат недействительным."""
        with self._lock:
            return self._cancel_locked(action)

    def _cancel_locked(self, action: DeferredAction) -> bool:
        if self._actions.get(action.address) is action:
            del self._actions[action.address]
        elif not action.detached or action not in self._slots:
            return False
        action.cancelled.set()
        if not action.submitted:
            self._slots.discard(action)
        return True

    def after_delivery(
        self, action: DeferredAction, delivered: bool,
        work: CancellableAction,
        finish: Callable[[IncomingResponse | PreparedResult], None],
        on_released: Callable[[], None] | None = None,
    ) -> None:
        """Запускает работу после успешной квитанции либо освобождает её место.

        Args:
            action: Текущее поколение чата из reserve.
            delivered: Адаптер подтвердил успешную отправку квитанции.
            work: Обработка вне блокировки с предикатом отмены.
            finish: Проверка допуска и передача результата в канал.
            on_released: Уведомление об освобождении чата без команды отмены.
        """
        with self._lock:
            if action not in self._slots or action.cancelled.is_set() or action.submitted:
                return
            if not delivered:
                _LOGGER.info("event=deferred_submit outcome=receipt_unconfirmed")
                self._cancel_locked(action)
            else:
                action.submitted = True
                try:
                    self._executor.submit(copy_context().run, self._run, action, work, finish, on_released)
                    _LOGGER.info("event=deferred_submit outcome=submitted")
                    return
                except RuntimeError:
                    self._cancel_locked(action)
                    self._slots.discard(action)
                    _LOGGER.error("Deferred input executor could not start work")
        if not action.detached:
            self._notify_released(on_released)

    def claim_result(self, action: DeferredAction) -> bool:
        """Освобождает чат в момент передачи результата, если отмена не успела первой."""
        with self._lock:
            if action not in self._slots or action.cancelled.is_set() or action.result_claimed:
                return False
            if self._actions.get(action.address) is action:
                del self._actions[action.address]
            elif not action.detached:
                return False
            action.result_claimed = True
            return True

    def _run(self, action: DeferredAction, work: CancellableAction,
             finish: Callable[[IncomingResponse | PreparedResult], None], on_released: Callable[[], None] | None) -> None:
        try:
            started = monotonic()
            if action.cancelled.is_set():
                _LOGGER.info("event=deferred_work outcome=cancelled")
                return
            _LOGGER.info("event=deferred_work outcome=started")
            try:
                response = work(action.cancelled.is_set)
            except Exception as error:
                _LOGGER.error("event=deferred_work outcome=failed duration_ms=%.1f error_type=%s",
                              (monotonic() - started) * 1000, type(error).__name__)
                response = IncomingResponse(text_content("Не удалось обработать ввод. Попробуй ещё раз."))
            else:
                _LOGGER.info("event=deferred_work outcome=%s duration_ms=%.1f",
                             "cancelled" if action.cancelled.is_set() else "returned", (monotonic() - started) * 1000)
            if not action.cancelled.is_set():
                finish(response)
        except Exception as error:
            _LOGGER.error("Deferred input reply failed: error_type=%s", type(error).__name__)
        finally:
            with self._lock:
                notify = not action.detached and not action.cancelled.is_set()
                self._cancel_locked(action)
                self._slots.discard(action)
            if notify:
                self._notify_released(on_released)

    def _notify_released(self, on_released: Callable[[], None] | None) -> None:
        if on_released is None:
            return
        with self._lock:
            closed = self._closed
        if not closed:
            try:
                on_released()
            except Exception as error:
                _LOGGER.error("Deferred input release notification failed: error_type=%s", type(error).__name__)

    def close(self) -> None:
        """Останавливает приём, отменяет текущие поколения и ждёт выхода исполнителей."""
        with self._lock:
            self._closed = True
            for action in tuple(self._slots):
                self._cancel_locked(action)
        self._executor.shutdown(wait=True)
