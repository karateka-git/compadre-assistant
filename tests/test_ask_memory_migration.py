"""Проверяет добавление памяти ИИ к предыдущей схеме с пользовательскими данными."""

import shutil
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from compadre_assistant.core.data.sqlite.connection import connect_database
from compadre_assistant.core.data.sqlite.migration_runner import MIGRATIONS_DIR, apply_migrations


class AskMemoryMigrationTest(unittest.TestCase):
    """Проверяет переход с предыдущей схемы на временной SQLite."""

    def test_upgrade_preserves_profile_and_mode(self) -> None:
        """Обновление сохраняет профиль и выбор режима и создаёт пустую память."""
        with TemporaryDirectory() as temporary:
            root = Path(temporary)
            previous = root / "previous"
            previous.mkdir()
            for migration in MIGRATIONS_DIR.glob("*.sql"):
                if int(migration.name.split("_")[0]) < 16:
                    shutil.copyfile(migration, previous / migration.name)
            with connect_database(root / "test.db") as db:
                apply_migrations(db, previous)
                with db:
                    db.execute("INSERT INTO app_users (id, display_name) VALUES (9, 'Девять')")
                    db.execute("INSERT INTO active_chat_modes VALUES (9, 'vk', '42', 'ai', 2, 'date')")

                applied = apply_migrations(db)
                self.assertEqual(applied[0].name, "0016_ai_ask_memory.sql")
                self.assertEqual(apply_migrations(db), [])
                self.assertEqual(tuple(db.execute("SELECT id, display_name FROM app_users").fetchone()),
                                 (9, "Девять"))
                self.assertEqual(tuple(db.execute("SELECT * FROM active_chat_modes").fetchone()),
                                 (9, "vk", "42", "ai", 2, "date"))
                self.assertEqual(db.execute("SELECT * FROM ai_ask_memory").fetchall(), [])
                self.assertEqual(db.execute("SELECT * FROM ai_ask_turns").fetchall(), [])
                self.assertEqual(db.execute("PRAGMA foreign_key_check").fetchall(), [])
