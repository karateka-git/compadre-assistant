"""Диагностика результата обработчика общего входа Telegram и VK."""

import logging
from collections.abc import Callable
from time import monotonic
from typing import ParamSpec

from compadre_assistant.core.presentation.incoming.ports import IncomingResponse


_P = ParamSpec("_P")
_LOGGER = logging.getLogger(__name__)


def process_with_logging(
    processor: Callable[_P, IncomingResponse], /, *args: _P.args, **kwargs: _P.kwargs,
) -> IncomingResponse:
    """Вызывает обработчик, измеряя время до получения ответа или исключения.

    Args:
        processor: Обработчик сообщения или выбранного действия.
        args: Позиционные аргументы исходного вызова.
        kwargs: Именованные аргументы исходного вызова.

    Returns:
        Ответ обработчика с исходными действиями и правилами доставки.

    Raises:
        Exception: Ошибка обработчика передаётся адаптеру канала.
    """
    started = monotonic()
    try:
        response = processor(*args, **kwargs)
    except Exception as error:
        _LOGGER.error("event=incoming_processing outcome=raised duration_ms=%.1f error_type=%s",
                      (monotonic() - started) * 1000, type(error).__name__)
        raise
    duration_ms = (monotonic() - started) * 1000
    if response.error is not None:
        _LOGGER.error("event=incoming_processing outcome=failed duration_ms=%.1f error_type=%s",
                      duration_ms, type(response.error).__name__)
    else:
        outcome = response.callback_outcome.value if response.callback_outcome is not None else "returned"
        _LOGGER.info("event=incoming_processing outcome=%s duration_ms=%.1f", outcome, duration_ms)
    return response
