"""Снимок памяти вопроса и контракт атомарного сохранения диалога."""

from dataclasses import dataclass
from typing import Protocol

from compadre_assistant.core.domain.chat_modes import ChatModeKey


@dataclass(frozen=True, slots=True)
class AskTurn:
    """Содержит вопрос и полный ответ модели для одного завершённого обмена."""

    question: str
    answer: str


@dataclass(frozen=True, slots=True)
class AskHistory:
    """Хранит резюме старых обменов и последующие пары в порядке диалога."""

    summary: str = ""
    turns: tuple[AskTurn, ...] = ()


@dataclass(frozen=True, slots=True)
class AskMemorySnapshot:
    """Связывает историю с ревизией для защиты от устаревшей записи.

    Нулевая ревизия означает, что память чата ещё не записывали и не очищали.
    """

    revision: int
    history: AskHistory


class AskMemoryRepository(Protocol):
    """Определяет операции с памятью пользователя в одном чате канала."""

    def read(self, key: ChatModeKey) -> AskMemorySnapshot:
        """Возвращает согласованные ревизию, резюме и пары указанного диалога."""
        ...

    def replace_if_revision(
        self, key: ChatModeKey, expected_revision: int, history: AskHistory
    ) -> bool:
        """Одновременно записывает историю и увеличивает ревизию.

        Args:
            key: Владелец и адрес диалога.
            expected_revision: Ревизия, на основе которой подготовлена история.
            history: Новое резюме и упорядоченные завершённые пары.

        Returns:
            True при записи или False, если диалог уже изменён или очищен.
        """
        ...

    def clear(self, key: ChatModeKey) -> None:
        """Удаляет историю и увеличивает ревизию даже для впервые очищенного чата."""
        ...
