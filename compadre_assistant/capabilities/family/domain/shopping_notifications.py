"""Определяет срок и видимый состав семейной сводки для одного получателя."""

from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Protocol

from compadre_assistant.capabilities.family.domain.shopping import ShoppingItem, ShoppingItemStatus


_QUIET_PERIOD = timedelta(minutes=2)  # Ждём следующих позиций из той же серии добавлений.
_MAX_WAIT = timedelta(minutes=10)  # Продолжающийся ввод не должен отодвигать сводку дольше.


@dataclass(frozen=True, slots=True)
class ShoppingBatch:
    """Адресует подборку текущему членству получателя независимо от его канала."""

    id: int
    family_id: int
    recipient_id: int
    joined_at: datetime


class ShoppingBatchRepository(Protocol):
    """Читает ожидающие отправки и перечитывает актуальные товары по их адресу."""

    def due_batches(self, now: datetime) -> tuple[ShoppingBatch, ...]:
        """Возвращает подборки с наступившим сроком и действующим членством."""
        ...

    def claim(
        self, batch: ShoppingBatch, now: datetime, *, expected_items: tuple[ShoppingItem, ...] | None = None,
    ) -> bool:
        """Атомарно закрепляет созревшую подборку за одним отправителем."""
        ...

    def finish(self, batch: ShoppingBatch, retry_at: datetime | None = None) -> None:
        """Завершает попытку или возвращает подборку в очередь после явного отказа."""
        ...

    def current_items(self, batch: ShoppingBatch) -> tuple[ShoppingItem, ...]:
        """Возвращает ещё нужные товары либо пустой кортеж для завершённого членства."""
        ...

    def mark_delivered(self, batch: ShoppingBatch, channel: str, chat_id: str) -> None:
        """Завершает подтверждённую попытку и сохраняет вход в указанном чате получателя."""
        ...

    def delivered_batch(self, recipient_id: int, channel: str, chat_id: str) -> ShoppingBatch | None:
        """Находит последнюю доставленную сводку этого профиля и чата при прежнем членстве."""
        ...


@dataclass(frozen=True, slots=True)
class ShoppingBatchWindow:
    """Окно от первого чужого добавления до срока отправки сводки."""

    started_at: datetime
    due_at: datetime

    @classmethod
    def start(cls, now: datetime) -> "ShoppingBatchWindow":
        """Открывает подборку в момент первого добавления для получателя."""
        return cls(now, now + _QUIET_PERIOD)

    def extend(self, now: datetime) -> "ShoppingBatchWindow | None":
        """Возвращает продлённое окно либо None, если нужна новая подборка.

        Args:
            now: Время следующего добавления для этого получателя.

        Returns:
            Обновлённое окно до наступления срока. В сам момент срока
            прежняя подборка уже закрыта, даже если доставка задержалась.
        """
        if now >= self.due_at:
            return None
        # Транзакции могут получить блокировку в ином порядке, чем запросили время.
        due_at = min(self.started_at + _MAX_WAIT, max(self.due_at, now + _QUIET_PERIOD))
        return ShoppingBatchWindow(self.started_at, due_at)


def notification_items(items: Iterable[ShoppingItem], recipient_id: int) -> tuple[ShoppingItem, ...]:
    """Возвращает ещё нужные чужие позиции подборки в порядке добавления.

    Args:
        items: Актуальные позиции из подборки, сформированной для получателя.
        recipient_id: Профиль, для которого готовится сообщение.

    Returns:
        Позиции по постоянному номеру в семье, включая одинаковые названия.
        Пустой результат означает, что отправка не нужна.
    """
    return tuple(sorted(
        (item for item in items
         if item.status == ShoppingItemStatus.NEEDED and item.created_by_app_user_id != recipient_id),
        key=lambda item: item.number,
    ))
