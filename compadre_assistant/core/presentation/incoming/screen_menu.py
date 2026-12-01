"""Компактные панели кнопок одного доставленного экрана VK и Telegram."""

from dataclasses import dataclass, replace

from compadre_assistant.core.presentation.incoming.action_contracts import ActionPurpose
from compadre_assistant.core.presentation.incoming.commands import ChatCommand
from compadre_assistant.core.presentation.incoming.ports import IncomingResponse, PendingConfirmation, ReplyAction


_PAIR_LABEL_LIMIT = 12  # Более длинная подпись получает отдельный ряд.
_LIST_SIZE = 4  # Выбираемые позиции занимают собственные ряды.
_EXTRA_ROWS = 2  # На дополнительной панели последний ряд зарезервирован для переходов.


@dataclass(frozen=True, slots=True)
class MenuPageTarget:
    """Хранит карточку и номер панели, на которую ведёт адресная команда."""

    source: IncomingResponse
    number: int


@dataclass(frozen=True, slots=True)
class ScreenMenu:
    """Передаёт видимые действия с номерами рядов и адресные переходы."""

    buttons: tuple[ReplyAction, ...]
    navigation: tuple[ReplyAction, ...]
    page: int
    page_count: int


def _button_label(action: ReplyAction) -> str:
    return action.button_label or action.label


def _rows(actions: tuple[ReplyAction, ...]) -> list[list[ReplyAction]]:
    rows: list[list[ReplyAction]] = []
    for action in actions:
        previous = rows[-1][0] if rows and len(rows[-1]) == 1 else None
        if (previous is not None
                and previous.purpose != ActionPurpose.SELECTION and action.purpose != ActionPurpose.SELECTION
                and max(len(_button_label(previous)), len(_button_label(action))) <= _PAIR_LABEL_LIMIT
                and previous.row == action.row
                and (not isinstance(previous.action_target, PendingConfirmation)
                     and not isinstance(action.action_target, PendingConfirmation)
                     or previous.action_target == action.action_target)):
            rows[-1].append(action)
        else:
            rows.append([action])
    return rows


def layout_screen_menu(actions: tuple[ReplyAction, ...], source: IncomingResponse, page: int) -> ScreenMenu:
    """Располагает доступные кнопки, сохраняя исходные команды и их цели.

    Args:
        actions: Проверенные действия в порядке, заданном владельцем экрана.
        source: Исходная карточка для листания без запуска предметного обработчика.
        page: Желаемый номер панели, начиная с единицы.

    Returns:
        Кнопки выбранной панели и новые переходы, требующие адресной регистрации.
    """
    def link(label: str, number: int) -> ReplyAction:
        return ReplyAction(label, f"{ChatCommand.MENU_PAGE.value} {number}", action_target=MenuPageTarget(source, number))

    choices = tuple(item for item in actions if item.purpose == ActionPurpose.SELECTION)
    decisions = tuple(item for item in actions if isinstance(item.action_target, PendingConfirmation))
    list_items = choices or (decisions if len(decisions) > 2 else ())
    primary_rows = min(_LIST_SIZE, len(_rows(list_items))) + 2 if list_items else 2
    if list_items:
        other = tuple(item for item in actions if item not in list_items)
        actions = (*list_items, *other)
    rows = _rows(actions)
    visible = rows
    navigation = []
    page_count = 1
    # Владелец обычно сразу разбивает предметный список. Избыточные варианты
    # остаются достижимы через дополнительные панели и при восстановлении экрана.
    selection_overflow = len(choices) > _LIST_SIZE or len(decisions) > 2 * _LIST_SIZE
    if len(rows) > primary_rows or selection_overflow:
        help_action = next((item for item in actions if item.command == "/help"), None)
        ordered = tuple(item for item in actions if item is not help_action)
        # Два решения относятся к одному вопросу. При обычном ожидании
        # преимущество над переходами раздела получает отмена ввода.
        if not list_items:
            ordered = tuple(sorted(ordered, key=lambda item: (
                not isinstance(item.action_target, PendingConfirmation), item.purpose != ActionPurpose.CANCEL)))
        content = _rows(ordered)
        first_count = _LIST_SIZE if selection_overflow else primary_rows - 1
        first = content[:first_count]
        rest = content[first_count:]
        extras = [rest[start:start + _EXTRA_ROWS] for start in range(0, len(rest), _EXTRA_ROWS)]
        page_count += len(extras)
        page = min(max(1, page), page_count)
        if not extras:
            visible = [*first, *([[help_action]] if help_action else [])]
        elif page == 1:
            navigation.append(link("Ещё…", 2))
            visible = [*first, [*navigation, *([help_action] if help_action else [])]]
        else:
            own_back = any(_button_label(item) == "Назад" for row in extras[page - 2] for item in row)
            navigation.append(link("К кнопкам" if own_back else "Назад", page - 1))
            if page < 1 + len(extras):
                navigation.append(link("Ещё…", page + 1))
            visible = [*extras[page - 2], navigation]
    buttons = tuple(replace(action, row=row, label=_button_label(action))
                    for row, items in enumerate(visible) for action in items)
    return ScreenMenu(buttons, tuple(navigation), min(page, page_count), page_count)
