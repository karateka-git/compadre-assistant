"""Контекст диагностической попытки для входов, обработки и доставки."""

import logging
import time
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Literal
from uuid import uuid4


_attempt_fields: ContextVar[str] = ContextVar("attempt_fields", default="")


@contextmanager
def log_attempt(
    channel: Literal["telegram", "vk", "cli"],
    action: Literal["message", "callback", "process_url"],
) -> Iterator[None]:
    """Связывает записи внутри одной попытки и восстанавливает внешний контекст.

    Args:
        channel: Имя точки входа приложения.
        action: Вид действия без пользовательских аргументов.
    """
    token = _attempt_fields.set(f"attempt_id={uuid4().hex} channel={channel} action={action} ")
    try:
        logging.getLogger(__name__).info("event=attempt_started")
        yield
    finally:
        _attempt_fields.reset(token)


class OperationFormatter(logging.Formatter):
    """Выводит UTC и добавляет поля попытки к записям внутри её контекста."""

    converter = time.gmtime

    def formatMessage(self, record: logging.LogRecord) -> str:
        """Добавляет корреляцию, сохраняя исходные поля вложенной операции."""
        record.attempt_fields = _attempt_fields.get()
        return super().formatMessage(record)
