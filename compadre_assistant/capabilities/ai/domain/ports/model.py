"""Port независимого запроса к языковой модели."""

from typing import Protocol

from compadre_assistant.capabilities.ai.domain.memory import AskHistory
from compadre_assistant.capabilities.ai.domain.ocr import OcrImage, OcrResult


class AskModel(Protocol):
    """Отвечает на текущий вопрос без накопления истории между вызовами."""

    def answer(self, *, question: str, instruction: str, history: AskHistory) -> str:
        """Получает ответ по истории и текущему вопросу.

        Args:
            question: Непустой вопрос.
            instruction: Системная инструкция сценария.
            history: Резюме и реплики диалога в хронологическом порядке.

        Returns:
            Непустой текст модели.

        Raises:
            ContextOverflowError: Провайдер отклонил длину входа.
            AiModelError: Получить корректный ответ не удалось.
        """

    def summarize(self, history: AskHistory) -> str:
        """Объединяет прежнее резюме и переданные пары в краткое резюме."""


class OcrModel(Protocol):
    """Распознаёт текст без истории диалога и внешних инструментов."""

    def recognize_text(self, *, image: OcrImage, instruction: str) -> OcrResult:
        """Получает распознанный текст или явное отсутствие текста.

        Args:
            image: Проверенный по размеру и сигнатуре файл.
            instruction: Фиксированная инструкция с форматом результата.

        Returns:
            Текст с сохранёнными переносами либо результат без текста.

        Raises:
            AiModelTimeoutError: Если истёк таймаут модели.
            AiModelUnavailableError: Если API или соединение недоступны.
            InvalidOcrAnswerError: Если ответ модели неполный или некорректный.
        """
