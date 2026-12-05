"""Память диалогов для проверок сценариев без SQLite."""

from compadre_assistant.capabilities.ai.domain.memory import AskHistory, AskMemoryRepository, AskMemorySnapshot
from compadre_assistant.core.domain.chat_modes import ChatModeKey


class MemoryAskRepository(AskMemoryRepository):
    """Воспроизводит версионный контракт хранилища для локальных сценариев."""

    def __init__(self) -> None:
        self.rows: dict[ChatModeKey, AskMemorySnapshot] = {}

    def read(self, key: ChatModeKey) -> AskMemorySnapshot:
        """Возвращает текущий снимок или начальное состояние."""
        return self.rows.get(key, AskMemorySnapshot(0, AskHistory()))

    def replace_if_revision(self, key: ChatModeKey, expected_revision: int, history: AskHistory) -> bool:
        """Меняет снимок при совпадении ожидаемой ревизии."""
        if self.read(key).revision != expected_revision:
            return False
        self.rows[key] = AskMemorySnapshot(expected_revision + 1, history)
        return True

    def clear(self, key: ChatModeKey) -> None:
        """Стирает тексты и меняет ревизию."""
        self.rows[key] = AskMemorySnapshot(self.read(key).revision + 1, AskHistory())
