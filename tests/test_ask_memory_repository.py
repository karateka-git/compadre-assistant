"""Проверяет изоляцию и транзакционные гарантии памяти ИИ на SQLite."""

import sqlite3
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Barrier

from compadre_assistant.capabilities.ai.data.sqlite_memory import SQLiteAskMemoryRepository
from compadre_assistant.capabilities.ai.domain.memory import AskHistory, AskMemorySnapshot, AskTurn
from compadre_assistant.core.data.sqlite.connection import connect_database
from compadre_assistant.core.data.sqlite.migration_runner import apply_migrations
from compadre_assistant.core.domain.chat_modes import ChatModeKey


class AskMemoryRepositoryTest(unittest.TestCase):
    """Выделяет новую базу с полной схемой для каждого сценария."""

    def setUp(self) -> None:
        """Регистрирует двух владельцев и подготавливает исходную историю."""
        self.path = Path(self.enterContext(TemporaryDirectory())) / "test.db"
        with connect_database(self.path) as db, db:
            apply_migrations(db)
            db.executemany("INSERT INTO app_users (id) VALUES (?)", [(1,), (2,)])
        self.repo = SQLiteAskMemoryRepository(self.path)
        self.key = ChatModeKey(1, "telegram", "123")
        self.history = AskHistory("Резюме", (AskTurn("Первый", "1"), AskTurn("Второй", "2")))

    def test_roundtrip_replacement_owner_and_clear(self) -> None:
        """Чтение, замена и очистка изолированы по каждой части адреса."""
        others = (ChatModeKey(2, "telegram", "123"), ChatModeKey(1, "vk", "123"),
                  ChatModeKey(1, "telegram", "124"))
        for key in (self.key, *others):
            self.assertEqual(self.repo.read(key), AskMemorySnapshot(0, AskHistory()))
            self.assertTrue(self.repo.replace_if_revision(key, 0, self.history))
        reopened = SQLiteAskMemoryRepository(self.path)
        self.assertEqual(reopened.read(self.key), AskMemorySnapshot(1, self.history))
        smaller = AskHistory("Новое резюме", self.history.turns[1:])
        self.assertTrue(reopened.replace_if_revision(self.key, 1, smaller))
        self.assertEqual(reopened.read(self.key), AskMemorySnapshot(2, smaller))
        self.repo.clear(self.key)
        self.assertFalse(reopened.replace_if_revision(self.key, 2, self.history))
        self.assertEqual(reopened.read(self.key), AskMemorySnapshot(3, AskHistory()))
        for key in others:
            self.assertEqual(reopened.read(key), AskMemorySnapshot(1, self.history))

    def test_clear_of_empty_chat_invalidates_in_flight_first_answer(self) -> None:
        """Невозможно записать запоздавший первый ответ после очистки."""
        before = self.repo.read(self.key)
        self.repo.clear(self.key)
        self.assertFalse(self.repo.replace_if_revision(self.key, before.revision, self.history))
        self.assertTrue(self.repo.replace_if_revision(self.key, 1, self.history))

    def test_constraints_and_failed_replacement_roll_back(self) -> None:
        """Ошибка вставки второй пары откатывает и замену резюме, и удаление пар."""
        missing = ChatModeKey(3, "vk", "123")
        with self.assertRaises(sqlite3.IntegrityError):
            self.repo.replace_if_revision(missing, 0, self.history)
        with self.assertRaises(sqlite3.IntegrityError):
            self.repo.clear(missing)
        self.assertEqual(self.repo.read(missing), AskMemorySnapshot(0, AskHistory()))
        self.assertTrue(self.repo.replace_if_revision(self.key, 0, self.history))
        invalid = AskHistory("Не закрепится", (AskTurn("1", "ответ"), AskTurn("2", "")))
        with self.assertRaises(sqlite3.IntegrityError):
            self.repo.replace_if_revision(self.key, 1, invalid)
        self.assertEqual(self.repo.read(self.key), AskMemorySnapshot(1, self.history))

    def test_clear_failure_restores_summary_pairs_and_revision(self) -> None:
        """Отказ SQLite при удалении пары откатывает всю операцию очистки."""
        self.repo.replace_if_revision(self.key, 0, self.history)
        with connect_database(self.path) as db, db:
            db.execute("CREATE TRIGGER stop_delete BEFORE DELETE ON ai_ask_turns "
                       "BEGIN SELECT RAISE(ABORT, 'stop'); END")
        with self.assertRaises(sqlite3.IntegrityError):
            self.repo.clear(self.key)
        self.assertEqual(self.repo.read(self.key), AskMemorySnapshot(1, self.history))

    def test_parallel_replacements_agree_on_single_winner(self) -> None:
        """Из двух одновременных записей с одной ревизией проходит одна."""
        barrier = Barrier(2)

        def replace(history: AskHistory) -> bool:
            barrier.wait(timeout=10)
            return self.repo.replace_if_revision(self.key, 0, history)

        choices = (self.history, AskHistory("Другой", (AskTurn("Ещё", "ответ"),)))
        with ThreadPoolExecutor(max_workers=2) as pool:
            outcomes = list(pool.map(replace, choices))
        self.assertEqual(outcomes.count(True), 1)
        self.assertEqual(self.repo.read(self.key), AskMemorySnapshot(1, choices[outcomes.index(True)]))

    def test_reader_observes_committed_snapshot_during_writer_transaction(self) -> None:
        """Пока другая транзакция меняет пары, читатель видит целый прежний снимок."""
        self.repo.replace_if_revision(self.key, 0, self.history)
        with connect_database(self.path) as writer, writer:
            writer.execute("UPDATE ai_ask_memory SET revision = 2, summary = 'Сжато'")
            writer.execute("DELETE FROM ai_ask_turns WHERE position = 0")
            self.assertEqual(self.repo.read(self.key), AskMemorySnapshot(1, self.history))
        expected = AskHistory("Сжато", self.history.turns[1:])
        self.assertEqual(self.repo.read(self.key), AskMemorySnapshot(2, expected))
