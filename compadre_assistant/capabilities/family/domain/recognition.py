"""Подготовка позиций, общих для ввода чека и свободного текста."""

from dataclasses import replace
from datetime import date
from enum import Enum
from typing import Protocol

from .expenses import ExpenseItem, ExpensePurchase, InvalidExpense
from .expense_categories import ExpenseCategory

class RecognitionFailure(Enum):
    """Задаёт безопасную пару этапа и наблюдаемой причины сбоя."""

    UNKNOWN = ("recognition", "unknown")  # Реализация не сообщила причину.
    UNAVAILABLE = ("configuration", "unavailable")  # Распознаватель не настроен.
    INVALID_INPUT = ("input_validation", "invalid_input")  # Размер или формат входа недопустим.
    CONFIGURATION = ("configuration", "invalid_configuration")  # Невозможно подготовить клиент.
    TIMEOUT = ("provider_call", "timeout")  # Клиент исчерпал время ожидания.
    HTTP = ("provider_call", "http_error")  # Провайдер вернул HTTP-ошибку.
    TRANSPORT = ("provider_call", "transport_error")  # Ответ сервера не получен.
    REQUEST = ("provider_call", "request_error")  # Причину сбоя вызова уточнить не удалось.
    PROVIDER_RESPONSE = ("provider_call", "invalid_response")  # Клиент не смог прочитать ответ.
    RESPONSE = ("response_validation", "invalid_response")  # Ответ не даёт допустимого черновика.


class ExpenseRecognitionError(Exception):
    """Передаёт диагностический итог без текста запроса или исключения SDK."""

    def __init__(self, reason: RecognitionFailure = RecognitionFailure.UNKNOWN, *,
                 stage_ms: float | None = None, http_status: int | None = None) -> None:
        """Принимает категорию сбоя, длительность его этапа и известный HTTP-статус."""
        super().__init__("Не удалось разобрать расход")
        self.reason = reason
        self.stage_ms = stage_ms
        self.http_status = http_status


class ExpenseRecognizer(Protocol):
    """Предлагает один черновик по сообщению или байтам чека."""

    def recognize(self, value: str | bytes, today: date, categories: tuple[ExpenseCategory, ...]) -> ExpensePurchase:
        """Возвращает покупку с датой по календарю семьи и категориями из переданного снимка.

        Raises:
            ExpenseRecognitionError: Ошибка входа, провайдера или структуры ответа.
        """
        ...


def allocate_discount(items: tuple[ExpenseItem, ...], eligible: list[int], discount: int) -> tuple[ExpenseItem, ...]:
    """Распределяет общую скидку в копейках по индексам подходящих строк.

    Доли с равным остатком округляются по порядку чека.

    Raises:
        InvalidExpense: Скидка превышает стоимость подходящих строк.
    """
    if not discount:
        return items
    total = sum(items[index].amount for index in eligible)
    if discount < 0 or discount > total:
        raise InvalidExpense("Проверь общую скидку")
    portions = {index: divmod(discount * items[index].amount, total) for index in eligible}
    extra = discount - sum(part[0] for part in portions.values())
    winners = set(sorted(eligible, key=lambda index: (-portions[index][1], index))[:extra])
    return tuple(replace(item, amount=item.amount - portions[index][0] - int(index in winners))
                 if index in portions else item for index, item in enumerate(items))
