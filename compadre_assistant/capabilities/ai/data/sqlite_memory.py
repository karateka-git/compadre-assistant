"""Хранит диалог ИИ в коротких SQLite-транзакциях."""

from pathlib import Path

from compadre_assistant.capabilities.ai.data.memory_dtos import (
    AskMemoryRowDto, snapshot_from_rows, turn_parameters,
)
from compadre_assistant.capabilities.ai.domain.memory import (
    AskHistory, AskMemoryRepository, AskMemorySnapshot,
)
from compadre_assistant.core.data.sqlite.connection import connect_database
from compadre_assistant.core.domain.chat_modes import ChatModeKey


class SQLiteAskMemoryRepository(AskMemoryRepository):
    """Сохраняет независимые версии памяти по профилю, каналу и чату."""

    def __init__(self, database_path: Path) -> None:
        self._database_path = database_path

    def read(self, key: ChatModeKey) -> AskMemorySnapshot:
        """Читает резюме и пары одним запросом, чтобы получить одну ревизию."""
        with connect_database(self._database_path) as db:
            rows = db.execute(
                "SELECT m.revision, m.summary, t.question, t.answer FROM ai_ask_memory AS m "
                "LEFT JOIN ai_ask_turns AS t USING (app_user_id, channel, chat_id) "
                "WHERE m.app_user_id = ? AND m.channel = ? AND m.chat_id = ? ORDER BY t.position",
                (key.app_user_id, key.channel, key.chat_id),
            ).fetchall()
        return snapshot_from_rows([AskMemoryRowDto(**dict(row)) for row in rows])

    def replace_if_revision(
        self, key: ChatModeKey, expected_revision: int, history: AskHistory
    ) -> bool:
        """Записывает новый снимок, если исходная ревизия всё ещё актуальна.

        Args:
            key: Владелец и адрес диалога.
            expected_revision: Ревизия, которую обработчик прочитал до обращения к модели.
            history: Обновлённое резюме и завершённые пары.

        Returns:
            True после записи или False для устаревшей ревизии.
        """
        address = (key.app_user_id, key.channel, key.chat_id)
        with connect_database(self._database_path) as db, db:
            if expected_revision == 0:
                changed = db.execute(
                    "INSERT INTO ai_ask_memory (app_user_id, channel, chat_id, summary, revision) "
                    "VALUES (?, ?, ?, ?, 1) ON CONFLICT(app_user_id, channel, chat_id) DO NOTHING",
                    (*address, history.summary),
                )
            else:
                changed = db.execute(
                    "UPDATE ai_ask_memory SET summary = ?, revision = revision + 1 "
                    "WHERE app_user_id = ? AND channel = ? AND chat_id = ? AND revision = ?",
                    (history.summary, *address, expected_revision),
                )
            if changed.rowcount == 0:
                return False
            db.execute(
                "DELETE FROM ai_ask_turns WHERE app_user_id = ? AND channel = ? AND chat_id = ?",
                address,
            )
            db.executemany(
                "INSERT INTO ai_ask_turns (app_user_id, channel, chat_id, position, question, answer) "
                "VALUES (?, ?, ?, ?, ?, ?)", turn_parameters(history.turns, address),
            )
        return True

    def clear(self, key: ChatModeKey) -> None:
        """Стирает тексты и изменяет ревизию, включая первое обращение к чату."""
        address = (key.app_user_id, key.channel, key.chat_id)
        with connect_database(self._database_path) as db, db:
            db.execute(
                "INSERT INTO ai_ask_memory (app_user_id, channel, chat_id, revision, summary) "
                "VALUES (?, ?, ?, 1, '') ON CONFLICT(app_user_id, channel, chat_id) "
                "DO UPDATE SET revision = revision + 1, summary = ''", address,
            )
            db.execute(
                "DELETE FROM ai_ask_turns WHERE app_user_id = ? AND channel = ? AND chat_id = ?",
                address,
            )
