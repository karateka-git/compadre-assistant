"""Раскладка действий текущей предметной страницы для VK и Telegram."""

from typing import TypeVar

from compadre_assistant.core.presentation.incoming.action_contracts import ActionPurpose
from compadre_assistant.core.presentation.incoming.ports import BoundReplyAction, ReplyAction


_Action = TypeVar("_Action", BoundReplyAction, ReplyAction)
VK_BOTTOM_MAX_ROWS = 10  # Техническая вместимость нижней клавиатуры VK.
_PAIR_LABEL_LIMIT = 12  # Ориентир читаемости двух соседних подписей на телефоне.


def keyboard_rows(actions: tuple[_Action, ...]) -> list[list[_Action]]:
    """Размещает все доступные действия, сохраняя порядок и группы владельца.

    Args:
        actions: Действия в порядке экрана. Совпадающий номер ряда допускает
            объединение соседних коротких кнопок. Позиция списка занимает ряд целиком.

    Returns:
        Ряды исходных действий с неизменными командами, ссылками и токенами.
    """
    rows: list[list[_Action]] = []
    seen_rows: set[int] = set()
    for action in actions:
        if action.row is not None and (type(action.row) is not int or action.row < 0):
            raise ValueError("Action row must be a nonnegative integer")
        previous = rows[-1][0] if rows and len(rows[-1]) == 1 else None
        if action.row is not None:
            if action.row in seen_rows and rows[-1][-1].row != action.row:
                raise ValueError("Actions in the same row must be consecutive")
            seen_rows.add(action.row)
        if (previous is not None and previous.row == action.row
                and previous.purpose != ActionPurpose.SELECTION and action.purpose != ActionPurpose.SELECTION
                and len(previous.label) <= _PAIR_LABEL_LIMIT and len(action.label) <= _PAIR_LABEL_LIMIT):
            rows[-1].append(action)
        else:
            rows.append([action])
    return rows
