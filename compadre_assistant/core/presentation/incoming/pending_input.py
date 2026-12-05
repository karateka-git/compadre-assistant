from __future__ import annotations

from collections.abc import Callable
from contextlib import AbstractContextManager
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from threading import RLock
from typing import TYPE_CHECKING
from uuid import uuid4

from compadre_assistant.core.presentation.incoming.events import ReplyAddress

if TYPE_CHECKING:
    from compadre_assistant.core.presentation.incoming.ports import IncomingResponse, ReplyAction


@dataclass(frozen=True, slots=True)
class PendingInput:
    """Описывает временный маршрут следующего значения в исходном чате."""

    chat_key: ReplyAddress
    owner_id: str
    input_kind: str
    request_id: str
    created_at: datetime
    expires_at: datetime
    app_user_id: int | None = None  # Профиль на момент начала ввода; смена отменяет действие.
    value_label: str = "значение"  # Пользовательское название задаёт владелец ввода.
    required_mode: str | None = None  # Предметный ввод допустим только в указанном активном режиме.
    retry_command: str | None = None  # Команда владельца для нового ввода после истечения срока.
    accepts_images: bool = False  # Ожидание может принять событие с изображениями.
    cancel_only_menu: bool = False  # Ожидание заменяет обычное меню раздела.
    cancel_return_action: ReplyAction | None = None  # Переход после явной отмены ввода.
    external_user_id: str | None = None  # Автор ожидания, даже если профиля ещё нет.
    menu_actions: tuple[ReplyAction, ...] = ()  # Альтернативы вводу на этом шаге.
    cancel_response: IncomingResponse | None = None  # Готовый ответ владельца после отмены.
    cancel_mode_revision: int | None = None  # Ревизия режима, к которой относится готовый ответ.
    restore_on_cancel: bool = False  # Владелец восстанавливает родительский экран при отмене.


class PendingInputStore:
    """Хранит одно ожидание на чат в памяти текущего процесса.

    Args:
        clock: Источник timezone-aware времени; результат нормализуется в UTC.
    """

    def __init__(self, clock: Callable[[], datetime] | None = None) -> None:
        """Создаёт пустой реестр и ограниченный набор блокировок чатов."""
        self._clock = clock or (lambda: datetime.now(timezone.utc))
        self._entries: dict[ReplyAddress, PendingInput] = {}
        self._entries_lock = RLock()
        # Полосы ограничивают память и сериализуют повторные события одного чата.
        self._locks = tuple(RLock() for _ in range(64))

    def lock(self, chat_key: ReplyAddress) -> AbstractContextManager:
        """Возвращает reentrant-блокировку для атомарной обработки события чата."""
        return self._locks[hash(chat_key) % len(self._locks)]

    def _now(self) -> datetime:
        now = self._clock()
        if now.utcoffset() is None:
            raise ValueError("Часы ожидания должны возвращать timezone-aware datetime")
        return now.astimezone(timezone.utc)

    def begin(
        self, chat_key: ReplyAddress, owner_id: str, input_kind: str, *,
        app_user_id: int | None = None, required_mode: str | None = None,
        value_label: str = "значение", retry_command: str | None = None, accepts_images: bool = False,
        cancel_only_menu: bool = False, cancel_return_action: ReplyAction | None = None,
        external_user_id: str | None = None, menu_actions: tuple[ReplyAction, ...] = (),
        cancel_response: IncomingResponse | None = None, cancel_mode_revision: int | None = None,
        restore_on_cancel: bool = False,
    ) -> PendingInput:
        """Заменяет ожидание новым ID и сроком ровно десять минут.

        Args:
            chat_key: Канал и чат, в том числе до создания AppUser.
            owner_id: Публичный ID владельца ввода.
            input_kind: Тип значения, интерпретируемый только владельцем.
            app_user_id: Ожидаемый профиль для повторной проверки ввода.
            value_label: Название ожидаемого значения для общей справки.
            required_mode: Обязательный активный режим; None не ограничивает режим.
            retry_command: Точная команда владельца для повторного начала ввода.
            accepts_images: Можно ли передать событие с изображениями владельцу.
            cancel_only_menu: Заменить ли меню раздела действиями ожидания, отменой и справкой.
            cancel_return_action: Действие возврата с точной командой и способом показа.
            external_user_id: Автор ожидания, если продолжение должен прислать именно он.
            menu_actions: Действия владельца в меню на время этого ожидания.
            cancel_response: Готовый ответ без повторного исполнения команды владельца.
            cancel_mode_revision: Ревизия режима, в которой допустим готовый ответ.
            restore_on_cancel: Передать отмену владельцу после повторной проверки контекста.

        Returns:
            Новая неизменяемая запись.

        Raises:
            ValueError: В этом чате действует ожидание другого явного автора.
        """
        with self.lock(chat_key):
            now = self._now()
            with self._entries_lock:
                previous = self._entries.get(chat_key)
                if (previous is not None and previous.external_user_id is not None
                        and previous.external_user_id != external_user_id and now < previous.expires_at):
                    raise ValueError("Ожидается ввод от другого автора чата")
                pending = PendingInput(chat_key, owner_id, input_kind, uuid4().hex,
                                       now, now + timedelta(minutes=10), app_user_id, value_label, required_mode,
                                       retry_command, accepts_images, cancel_only_menu, cancel_return_action,
                                       external_user_id, menu_actions, cancel_response, cancel_mode_revision,
                                       restore_on_cancel)
                self._entries[chat_key] = pending
            return pending

    def get(self, chat_key: ReplyAddress) -> PendingInput | None:
        """Читает запись, сохраняя истёкшую до первого обрабатываемого события."""
        with self.lock(chat_key):
            with self._entries_lock:
                return self._entries.get(chat_key)

    def addresses(self) -> tuple[ReplyAddress, ...]:
        """Возвращает адреса активной памяти для периодической проверки TTL."""
        with self._entries_lock:
            return tuple(self._entries)

    def expired(self, pending: PendingInput) -> bool:
        """Проверяет исходный срок, не продлевая его при повторной попытке."""
        return self._now() >= pending.expires_at

    def clear(self, chat_key: ReplyAddress, request_id: str | None = None) -> bool:
        """Удаляет запись, если её ID совпадает, либо безусловно при отмене.

        Args:
            chat_key: Исходный адрес ожидания.
            request_id: Ожидаемый ID; защищает замену от старого завершения.

        Returns:
            True, если существующая запись удалена.
        """
        with self.lock(chat_key):
            with self._entries_lock:
                current = self._entries.get(chat_key)
                if current is None or (request_id is not None and current.request_id != request_id):
                    return False
                del self._entries[chat_key]
                return True
