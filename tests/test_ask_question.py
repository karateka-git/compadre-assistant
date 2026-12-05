"""Проверки контекста, сжатия и ошибок сценария Ask."""

import ast
import importlib.util
from pathlib import Path
import unittest
from unittest.mock import Mock

from compadre_assistant.capabilities.ai.domain.errors import (
    AiModelTimeoutError, AiModelUnavailableError, ContextOverflowError, EmptyQuestionError,
    InvalidAskAnswerError, QuestionTooLongError,
)
from compadre_assistant.capabilities.ai.domain.memory import AskHistory, AskTurn
from compadre_assistant.capabilities.ai.domain.use_cases.ask_question import AskQuestion
from compadre_assistant.core.domain.chat_modes import ChatModeKey
from tests.ask_memory_helpers import MemoryAskRepository


class AskQuestionTest(unittest.TestCase):
    """Проверяет диалог и ограничение повторов без обращения к сети."""

    def setUp(self):
        self.model = Mock()
        self.model.answer.return_value = "Ответ"
        self.model.summarize.return_value = "Резюме"
        self.memory = MemoryAskRepository()
        self.key = ChatModeKey(1, "vk", "chat")
        self.ask = AskQuestion(model=self.model, memory=self.memory)

    def send(self, question):
        """Принимает вопрос в текущем чате и выполняет отложенное действие."""
        return self.ask.execute(self.ask.prepare(self.key, question), lambda: False)

    def test_history_rolls_eight_of_eleven_and_includes_previous_summary(self):
        for index in range(1, 20):
            self.send(str(index))
        first, second = [call.args[0] for call in self.model.summarize.call_args_list]
        self.assertEqual([turn.question for turn in first.turns], list(map(str, range(1, 9))))
        self.assertEqual(second.summary, "Резюме")
        self.assertEqual([turn.question for turn in second.turns], list(map(str, range(9, 17))))
        self.assertEqual(len(self.model.answer.call_args_list[10].kwargs["history"].turns), 10)
        self.assertEqual(len(self.memory.read(self.key).history.turns), 3)

    def test_empty_rejected_long_and_formatting_preserved(self):
        with self.assertRaises(EmptyQuestionError):
            self.send("  ")
        self.model.answer.assert_not_called()
        text = "Я" * 13000 + "\n  текст https://example.com"
        self.model.answer.return_value = " ответ\n "
        self.assertEqual(self.send(" " + text + "  ").text, " ответ\n ")
        self.assertEqual(self.model.answer.call_args.kwargs["question"], text)

    def test_bare_overflow_never_retries(self):
        self.model.answer.side_effect = ContextOverflowError()
        with self.assertRaises(QuestionTooLongError):
            self.send("Вопрос")
        self.assertEqual(self.model.answer.call_count, 1)
        self.assertEqual(self.memory.read(self.key).revision, 0)

    def test_early_compression_and_last_attempt(self):
        for terminal in ("Ответ на уточнение", ContextOverflowError(), AiModelTimeoutError()):
            with self.subTest(terminal=terminal):
                self.setUp()
                for question in ("А", "Б", "В", "Г"):
                    self.send(question)
                previous = self.memory.read(self.key)
                self.model.answer.reset_mock()
                self.model.answer.side_effect = [ContextOverflowError(), ContextOverflowError(), terminal]
                if isinstance(terminal, Exception):
                    error = QuestionTooLongError if isinstance(terminal, ContextOverflowError) else AiModelTimeoutError
                    with self.assertRaises(error):
                        self.send("Д")
                    self.assertEqual(self.memory.read(self.key), previous)
                else:
                    answer = self.send("Д")
                    self.assertTrue(answer.omitted_history)
                    self.assertEqual(self.memory.read(self.key).history.turns[-1], AskTurn("Д", terminal))
                histories = [call.kwargs["history"] for call in self.model.answer.call_args_list]
                self.assertEqual([len(h.turns) for h in histories], [4, 2, 0])
                self.assertEqual(histories[1].summary, "Резюме")
                self.assertEqual(histories[2], AskHistory())

    def test_compression_overflow_can_fall_back_once(self):
        self.send("Первый")
        self.model.summarize.side_effect = ContextOverflowError()
        self.model.answer.side_effect = [ContextOverflowError(), "Один ответ"]
        self.assertTrue(self.send("Второй").omitted_history)
        self.assertEqual(len(self.memory.read(self.key).history.turns), 2)
        self.assertEqual(self.model.answer.call_count, 3)

    def test_failed_early_summary_is_not_requested_again_for_the_same_eight_pairs(self):
        for i in range(10):
            self.send(str(i))
        self.model.answer.side_effect = [ContextOverflowError(), "Отдельный ответ"]
        self.model.summarize.side_effect = ContextOverflowError()
        self.assertTrue(self.send("Вопрос").omitted_history)
        self.model.summarize.assert_called_once()
        self.assertEqual(len(self.memory.read(self.key).history.turns), 11)

    def test_failed_maintenance_preserves_eleven_and_retries_before_next_question(self):
        self.model.summarize.side_effect = AiModelUnavailableError()
        for index in range(11):
            self.assertEqual(self.send(str(index)).text, "Ответ")
        before = self.memory.read(self.key)
        self.assertEqual(len(before.history.turns), 11)
        with self.assertRaises(AiModelUnavailableError):
            self.send("Следующий")
        self.assertEqual(self.memory.read(self.key), before)
        self.assertEqual(self.model.answer.call_count, 11)
        self.model.summarize.side_effect = None
        self.send("Следующий")
        self.assertEqual(len(self.model.answer.call_args.kwargs["history"].turns), 3)

    def test_overflow_during_batch_splits_only_rejected_material(self):
        consumed = []
        def summarize(history):
            text = "".join(t.question + t.answer for t in history.turns)
            if len(text) > 20:
                raise ContextOverflowError()
            consumed.append(text)
            return "Резюме"
        self.model.summarize.side_effect = summarize
        questions = ["К" * 50] + [str(i) for i in range(1, 11)]
        for question in questions:
            self.send(question)
        history = self.memory.read(self.key).history
        self.assertEqual(len(history.turns), 3)
        self.assertEqual("".join(consumed), "".join(q + "Ответ" for q in questions[:8]))
        self.send("После переполнения")
        self.assertLess(self.model.summarize.call_count, 32)

    def test_clear_and_cancellation_during_answer_preserve_empty_history(self):
        request = self.ask.prepare(self.key, "Поздний")
        self.model.answer.side_effect = lambda **kwargs: self.ask.clear(self.key) or "Ответ"
        self.assertIsNone(self.ask.execute(request, lambda: False))
        self.assertEqual(self.memory.read(self.key).history, AskHistory())
        cancelled = False
        def answer(**kwargs):
            nonlocal cancelled
            cancelled = True
            return "Ответ"
        self.model.answer.side_effect = answer
        result = self.ask.execute(self.ask.prepare(self.key, "Отмена"), lambda: cancelled)
        self.assertIsNone(result)
        self.assertEqual(self.memory.read(self.key).history, AskHistory())

    def test_invalid_or_unavailable_answer_never_writes(self):
        for response, error in (("  ", InvalidAskAnswerError), (AiModelUnavailableError(), AiModelUnavailableError)):
            with self.subTest(response=response):
                self.model.answer.side_effect = [response]
                with self.assertRaises(error):
                    self.send("Вопрос")
                self.assertEqual(self.memory.read(self.key).revision, 0)


class AskDomainBoundaryTest(unittest.TestCase):
    """Защищает domain Ask от SDK, хранилищ и других модулей приложения."""

    def test_domain_imports_only_own_domain_and_pure_standard_modules(self) -> None:
        """Разрешены собственный domain и явный набор чистых стандартных модулей."""
        root = Path(__file__).resolve().parents[1]
        domain = root / "compadre_assistant" / "capabilities" / "ai" / "domain"
        pure_modules = {
            "__future__", "typing", "dataclasses", "enum", "collections", "abc",
            "datetime", "uuid",
        }
        for path in domain.rglob("*.py"):
            package = ".".join(path.relative_to(root).parts[:-1])
            with self.subTest(path=str(path.relative_to(root))):
                syntax = ast.parse(path.read_text(encoding="utf-8"))
                for node in ast.walk(syntax):
                    modules = []
                    if isinstance(node, ast.Import):
                        modules = [alias.name for alias in node.names]
                    elif isinstance(node, ast.ImportFrom):
                        module = node.module or ""
                        if node.level:
                            module = importlib.util.resolve_name("." * node.level + module, package)
                        modules = [module]
                    for module in modules:
                        self.assertTrue(
                            module == "compadre_assistant.capabilities.ai.domain"
                            or module.startswith("compadre_assistant.capabilities.ai.domain.")
                            or module.startswith("compadre_assistant.core.domain.")
                            or module.split(".")[0] in pure_modules,
                            f"Запрещённая зависимость Ask domain: {module}",
                        )


if __name__ == "__main__":
    unittest.main()
