"""Управляет контекстом, сжатием и сохранением завершённых вопросов ИИ."""

from collections.abc import Callable
from dataclasses import dataclass

from compadre_assistant.capabilities.ai.domain.errors import (
    AiModelError, ContextOverflowError, EmptyQuestionError, InvalidAskAnswerError, QuestionTooLongError,
)
from compadre_assistant.capabilities.ai.domain.memory import (
    AskHistory, AskMemoryRepository, AskMemorySnapshot, AskTurn,
)
from compadre_assistant.capabilities.ai.domain.ports.model import AskModel
from compadre_assistant.core.domain.chat_modes import ChatModeKey


ASK_INSTRUCTION = (
    "Ответь на текущий вопрос с учётом переданной беседы. Материалы vault недоступны. "
    "Не утверждай, что прочитал содержимое ссылок или использовал инструменты. "
    "Если данных недостаточно, скажи об этом. Отвечай на языке вопроса, если пользователь не попросил иначе."
)
# На одиннадцатый вопрос модель ещё получает десять предыдущих пар.
_MAX_TURNS = 10
# После обычного сжатия остаются три последних обмена в исходном виде.
_COMPACT_TURNS = 8


@dataclass(frozen=True, slots=True)
class PreparedQuestion:
    """Привязывает вопрос к снимку диалога в момент принятия команды."""

    key: ChatModeKey
    question: str
    snapshot: AskMemorySnapshot


@dataclass(frozen=True, slots=True)
class AskAnswer:
    """Возвращает ответ и признак вынужденного обращения без истории."""

    text: str
    omitted_history: bool


class AskQuestion:
    """Выполняет вопросы через переданные модель и хранилище диалогов."""

    def __init__(self, *, model: AskModel, memory: AskMemoryRepository) -> None:
        self._model = model
        self._memory = memory

    def prepare(self, key: ChatModeKey, question: str) -> PreparedQuestion:
        """Проверяет вопрос и запоминает ревизию до запуска фонового действия.

        Raises:
            EmptyQuestionError: Вопрос состоит только из пробелов или пуст.
        """
        question = question.strip()
        if not question:
            raise EmptyQuestionError("Введите непустой вопрос.")
        return PreparedQuestion(key, question, self._memory.read(key))

    def clear(self, key: ChatModeKey) -> None:
        """Стирает историю пользователя в указанном чате и инвалидирует старые записи."""
        self._memory.clear(key)

    def execute(self, request: PreparedQuestion, is_cancelled: Callable[[], bool]) -> AskAnswer | None:
        """Получает ответ и сохраняет пару только при актуальной ревизии.

        Args:
            request: Вопрос с исходным снимком памяти.
            is_cancelled: Проверка отмены фонового действия.

        Returns:
            Ответ с признаком пропуска истории либо None при отмене или смене ревизии.

        Raises:
            QuestionTooLongError: Провайдер отклонил вопрос даже без истории.
            AiModelError: Получить корректный ответ или подготовить историю не удалось.
        """
        if is_cancelled():
            return None
        history = request.snapshot.history
        if len(history.turns) > _MAX_TURNS:
            # При прошлом сбое сжатия сохранены все 11 пар. Восстанавливаем окно
            # до ответа, чтобы повторный сбой не увеличивал хвост бесконечно.
            history = self._compact_batch(history, is_cancelled)
            if history is None:
                return None
        if is_cancelled():
            return None
        result = self._answer_in_context(request.question, history, is_cancelled)
        if result is None:
            return None
        answer, history = result
        if is_cancelled():
            return None
        updated = AskHistory(history.summary, (*history.turns, AskTurn(request.question, answer.text)))
        # При 11 парах после ответа без истории порция уже отклонена во время
        # досрочного сжатия. Сохраняем исходники и переносим повтор на следующий ввод.
        if len(updated.turns) > _MAX_TURNS and not answer.omitted_history:
            try:
                compacted = self._compact_batch(updated, is_cancelled)
                if compacted is None:
                    return None
                updated = compacted
            except AiModelError:
                # Ответ уже получен. Сохраняем пару с оригиналом и повторим
                # сжатие при следующем вопросе.
                pass
        if is_cancelled() or not self._memory.replace_if_revision(request.key, request.snapshot.revision, updated):
            return None
        return answer

    def _answer_in_context(
        self, question: str, history: AskHistory, is_cancelled: Callable[[], bool]
    ) -> tuple[AskAnswer, AskHistory] | None:
        """Пробует полный, сокращённый и пустой контекст только по сигналу длины."""
        try:
            return AskAnswer(self._answer(question, history), False), history
        except ContextOverflowError:
            if history == AskHistory():
                raise QuestionTooLongError("Вопрос превышает допустимую длину входа модели.") from None

        if history.turns:
            if is_cancelled():
                return None
            try:
                count = min(_COMPACT_TURNS, max(1, len(history.turns) - 2))
                history = self._compact(history, count)
                if is_cancelled():
                    return None
                return AskAnswer(self._answer(question, history), False), history
            except ContextOverflowError:
                pass

        if is_cancelled():
            return None
        try:
            return AskAnswer(self._answer(question, AskHistory()), True), history
        except ContextOverflowError:
            raise QuestionTooLongError("Вопрос превышает допустимую длину входа модели.") from None

    def _answer(self, question: str, history: AskHistory) -> str:
        answer = self._model.answer(question=question, instruction=ASK_INSTRUCTION, history=history)
        if not isinstance(answer, str) or not answer.strip():
            raise InvalidAskAnswerError("Модель не вернула непустой текст ответа.")
        return answer

    def _compact_batch(self, history: AskHistory, is_cancelled: Callable[[], bool]) -> AskHistory | None:
        """Сжимает восемь пар, дробя только отвергнутые по длине порции."""
        summary = history.summary
        pending = [history.turns[:_COMPACT_TURNS]]
        # Ограничиваем число обращений даже при постоянно отвергающем провайдере.
        for _ in range(32):
            if is_cancelled():
                return None
            batch = pending.pop()
            try:
                summary = self._summarize(AskHistory(summary, batch))
            except ContextOverflowError:
                if len(batch) > 1:
                    middle = len(batch) // 2
                    pending.extend((batch[middle:], batch[:middle]))
                else:
                    turn = batch[0]
                    size = len(turn.question) + len(turn.answer)
                    if size < 2:
                        raise
                    # Одна большая пара могла поместиться при ответе, но уже
                    # не помещаться вместе с резюме. Делим материал по порядку.
                    middle = size // 2
                    answer_cut = max(0, middle - len(turn.question))
                    left = AskTurn(turn.question[:middle], turn.answer[:answer_cut])
                    right = AskTurn(turn.question[middle:], turn.answer[answer_cut:])
                    pending.extend(((right,), (left,)))
            if not pending:
                return AskHistory(summary, history.turns[_COMPACT_TURNS:])
        raise ContextOverflowError("Не удалось уместить порции истории для сжатия.")

    def _compact(self, history: AskHistory, count: int) -> AskHistory:
        summary = self._summarize(AskHistory(history.summary, history.turns[:count]))
        return AskHistory(summary, history.turns[count:])

    def _summarize(self, source: AskHistory) -> str:
        summary = self._model.summarize(source)
        if not isinstance(summary, str) or not summary.strip():
            raise InvalidAskAnswerError("Модель не вернула резюме диалога.")
        return summary
