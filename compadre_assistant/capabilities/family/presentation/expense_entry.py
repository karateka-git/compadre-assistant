"""Экраны проверки и исправления семейной покупки в исходном чате."""

import logging
from collections.abc import Callable
from contextlib import AbstractContextManager
from dataclasses import dataclass, replace
from datetime import date, datetime, timedelta
from decimal import Decimal, InvalidOperation
from threading import RLock
from time import monotonic
from uuid import uuid4
from weakref import WeakValueDictionary
from zoneinfo import ZoneInfo

from ..domain.expenses import ExpenseAccess, ExpenseCategoryUnavailable, ExpenseItem, ExpensePurchase, ExpenseRepository, ExpenseSource, InvalidExpense
from ..domain.membership import FamilyAccessEnded
from ..domain.expense_categories import InvalidCategory, StaleCategory, category_name
from ..domain.recognition import ExpenseRecognitionError, ExpenseRecognizer, RecognitionFailure
from compadre_assistant.core.presentation.incoming.action_contracts import ActionPurpose, ActionScope, ScreenDestination
from compadre_assistant.core.presentation.incoming.events import ImageLoadError, IncomingEvent, ReplyAddress
from compadre_assistant.core.presentation.incoming.menu import HELP_SECTION_ACTION
from compadre_assistant.core.presentation.incoming.pending_input import PendingInput
from compadre_assistant.core.presentation.incoming.ports import (
    CANCEL_SECTION_ACTION, HandlerContext, IncomingResponse, PendingInputOutcome, PendingInputResult, ReplyAction,
    PreparedResult, ResponseView,
)
from compadre_assistant.core.presentation.message_content import compose_content, text_content
from .expense_browser import ExpenseBrowser, ExpenseTarget, ReportScreen
from .expense_receipt import item_details, money as _money, receipt_header, receipt_pages


_LOGGER = logging.getLogger(__name__)
EXPENSES = "/family_expenses"  # Один вход и адресные действия раздела.
_TTL = 600  # Десять минут после показа редакции.
_PAGE = 4  # Страница выбора с отдельной кнопкой для каждого варианта.
_MONTH_PROMPT = "Введи месяц и год цифрами, например 11.2026."
_MENU_HELP = replace(HELP_SECTION_ACTION, scope=ActionScope.SCREEN)
_MENU_CANCEL = replace(CANCEL_SECTION_ACTION, scope=ActionScope.SCREEN)
_RECOGNIZE_PROMPT = "Пришли одно фото чека или опиши покупку сообщением в течение 10 минут."
_MANUAL_NAME_PROMPT = "Введи название покупки или услуги, например «Такси домой»."


def _reply(text: str, *actions: ReplyAction, close_screen: bool = False) -> IncomingResponse:
    return IncomingResponse(text_content(text), suggested_actions=actions, close_managed_views=close_screen,
                            manual_screen=True)


def expenses_action(family_id: int) -> ReplyAction:
    """Открывает расходы указанной семьи из меню или после завершения ввода."""
    return ReplyAction("Расходы", EXPENSES, action_target=family_id, scope=ActionScope.SECTION,
                       purpose=ActionPurpose.NAVIGATION, destination=ScreenDestination("family-expenses"))


def _cents(value: str) -> int:
    number = Decimal(value.strip().replace(",", "."))
    if not number.is_finite() or number < 0 or number > 10**12 or number.as_tuple().exponent < -2:
        raise ValueError
    return int(number * 100)


@dataclass(frozen=True, slots=True)
class _Draft:
    access: ExpenseAccess
    mode: int | None
    operation_id: str
    revision: int
    purchase: ExpensePurchase
    deadline: float


@dataclass(frozen=True, slots=True)
class _DraftScreen:
    kind: str
    index: int = 0  # Номер страницы либо позиции, начиная с нуля.


@dataclass(slots=True)
class _CategoryPicker:
    item: ExpenseItem
    position: int
    page: int = 0
    revision: str = ""
    allowed: tuple[str, ...] = ()
    back: _DraftScreen | None = None


@dataclass(slots=True, weakref_slot=True)
class _Session:
    access: ExpenseAccess
    mode: int | None
    token: str
    address: ReplyAddress
    family_name: str
    review_page: int = 0
    draft_screen: _DraftScreen | None = None
    screen_revision: int = 0
    draft_commands: frozenset[str] = frozenset()
    previous_draft: _Draft | None = None  # Исходная редакция при вводе нового чека из карточки.
    manual_from_error: bool = False  # Пошаговый ввод открыт из результата неудачного разбора.
    draft: _Draft | None = None
    deadline: float = 0
    request: PendingInput | None = None
    manual_available: bool = False
    recognizing: bool = False  # До готовности результата срок черновика ещё не начался.
    manual_date: date | None = None
    manual_name: str | None = None
    browser: ExpenseBrowser | None = None
    picker: _CategoryPicker | None = None

    @property
    def purchase(self) -> ExpensePurchase | None:
        """Возвращает покупку открытой редакции на экране проверки."""
        return self.draft.purchase if self.draft else None

    def screen(self, response: IncomingResponse, *, update: bool = False, actions_in_menu: bool = False) -> IncomingResponse:
        """Привязывает текст и кнопки к сообщению этой сессии расходов.

        Args:
            response: Содержимое и действия текущего шага.
            update: Обновить доставленное сообщение этой сессии.
            actions_in_menu: Показать адресные кнопки этого экрана в нижнем меню.

        Returns:
            Ответ с параметрами публикации или обновления карточки.
        """
        return replace(response, view=ResponseView(
            f"family-expenses:{self.token}", update=update, cleanup_previous=True,
            action_scope=ActionScope.SCREEN, allow_multiple_messages=True,
            screen_actions_in_menu=actions_in_menu,
            unavailable=text_content("Не удалось обновить экран. Открой «Расходы» заново."),
            recovery_action=replace(expenses_action(self.access.family_id), scope=ActionScope.SCREEN),
        ))


class ExpenseEntry:
    """Ведёт подготовку покупки с проверкой текущего членства на каждом шаге."""

    def __init__(self, repository: Callable[[], AbstractContextManager[ExpenseRepository]],
                 recognizer: ExpenseRecognizer | None, clock: Callable[[], float] = monotonic) -> None:
        """Принимает фабрику хранилища, распознаватель и часы срока ввода."""
        self._repository = repository
        self._recognizer = recognizer
        self._clock = clock
        self._lock = RLock()
        self._sessions: dict[ReplyAddress, _Session] = {}
        # Выбор месяца переживает истечение снимка экрана и закрывается при выходе из раздела.
        self._months: dict[ReplyAddress, tuple[ExpenseAccess, int | None, date]] = {}
        self._drafts: dict[ReplyAddress, _Draft] = {}
        # Поколение доступно, пока сеанс удерживает текущий экран или исполнитель.
        self._latest_entry: WeakValueDictionary[ReplyAddress, _Session] = WeakValueDictionary()

    def _fresh(self, address: ReplyAddress, access: ExpenseAccess, mode: int | None, family_name: str) -> _Session:
        for key, old in list(self._sessions.items()):
            if old.deadline <= self._clock() and not old.recognizing:
                del self._sessions[key]
        for key, draft in list(self._drafts.items()):
            if draft.deadline <= self._clock():
                del self._drafts[key]
        session = _Session(access, mode, uuid4().hex, address, family_name, deadline=self._clock() + _TTL)
        self._sessions[address] = session
        return session

    def leave(self, address: ReplyAddress) -> None:
        """Завершает навигацию расходов при переходе в другой раздел семьи."""
        with self._lock:
            self._sessions.pop(address, None)
            self._months.pop(address, None)

    def _available_draft(self, session: _Session) -> _Draft | None:
        draft = self._drafts.get(session.address)
        if draft and (draft.access != session.access or draft.mode != session.mode or self._clock() >= draft.deadline):
            del self._drafts[session.address]
            return None
        return draft

    def _report(self, session, repo, notice="", *, update=False):
        in_menu = session.address.channel == "vk"
        response = session.browser.render(
            repo, session.access, session.token, in_menu=in_menu,
        )
        self._months[session.address] = (session.access, session.mode, session.browser.month)
        kind = session.browser.stack[-1].kind
        if kind == "history":
            response = replace(response, content=compose_content(f"Семья «{session.family_name}»\n\n", response.content))
        if notice:
            response = replace(response, content=compose_content(text_content(notice), response.content))
        response = replace(response, manual_screen=True, suggested_actions=(*response.suggested_actions, _MENU_HELP))
        return session.screen(response, update=update, actions_in_menu=in_menu)

    def _current(self, event: IncomingEvent, context: HandlerContext, access: ExpenseAccess) -> _Session | None:
        session = self._sessions.get(event.reply_address)
        if (session and session.mode == context.mode_revision and session.access == access
                and self._clock() < session.deadline):
            return session
        return None

    @staticmethod
    def _expired(access: ExpenseAccess, address: ReplyAddress) -> IncomingResponse:
        message = "Этот экран уже закрыт. Открой «Расходы»."
        reopen = expenses_action(access.family_id)
        if address.channel != "vk":
            return _reply(message, reopen)
        return replace(_reply(message, replace(reopen, scope=ActionScope.SCREEN), _MENU_HELP), view=ResponseView(
            "family-expenses-recovery", cleanup_previous=True, action_scope=ActionScope.SCREEN,
            screen_actions_in_menu=True,
        ))

    @staticmethod
    def _manual_action(session: _Session) -> ReplyAction:
        return ReplyAction("Ввести пошагово", f"{EXPENSES} manual", action_target=ExpenseTarget(session.token), scope=ActionScope.SECTION)

    def _ask(self, context, event, session, kind: str, prompt: str, *, images=False, update=False):
        if context.pending_inputs is None:
            return self._expired(session.access, session.address)
        menu_actions = (self._manual_action(session),) if images else ()
        session.request = context.pending_inputs.begin(event.reply_address, "family", "expense:" + kind,
            app_user_id=context.app_user.id, required_mode="family", value_label=prompt, retry_command=EXPENSES,
            accepts_images=images, cancel_only_menu=True, restore_on_cancel=True, cancel_mode_revision=context.mode_revision,
            external_user_id=event.external_user_id, menu_actions=menu_actions)
        session.manual_available = images
        if session.draft is None:
            session.deadline = self._clock() + _TTL
        return self._input_prompt(session, prompt, *menu_actions, update=update, close_screen=True)

    @staticmethod
    def _input_prompt(session: _Session, prompt: str, *actions: ReplyAction, update: bool = False,
                      close_screen: bool = False) -> IncomingResponse:
        if session.address.channel != "vk":
            return _reply(prompt, *actions, CANCEL_SECTION_ACTION, _MENU_HELP, close_screen=close_screen)
        screen_actions = tuple(replace(action, scope=ActionScope.SCREEN) for action in actions)
        return session.screen(
            _reply(prompt, *screen_actions, _MENU_CANCEL, _MENU_HELP), update=update, actions_in_menu=True,
        )

    def _retry(self, session: _Session, prompt: str, *actions: ReplyAction) -> PendingInputResult:
        return PendingInputResult(self._input_prompt(session, prompt, *actions), PendingInputOutcome.RETRY)

    def _ask_report(self, context, event, session, kind, prompt):
        session.browser.revision += 1
        return self._ask(context, event, session, kind, prompt, update=session.address.channel == "vk")

    def handle(self, context: HandlerContext, event: IncomingEvent, access: ExpenseAccess,
               arguments: str, *, family_name: str, family_home: Callable[[], IncomingResponse]) -> IncomingResponse:
        """Открывает раздел или выполняет действие показанной редакции.

        Args:
            context: Допущенный профиль, режим и порты ядра.
            event: Событие текущего личного чата.
            access: Доступ действующего участника семьи.
            arguments: Аргументы команды расходов.
            family_name: Название текущей семьи для контекста истории покупок.
            family_home: Формирует семейное меню для возврата и завершения расхода.

        Returns:
            Текущий экран расходов или меню семьи после возврата.
        """
        with self._lock:
            args = arguments.split()
            if not args:
                if isinstance(event.action_target, int) and event.action_target != access.family_id:
                    return self._expired(access, event.reply_address)
                session = self._fresh(event.reply_address, access, context.mode_revision, family_name)
                with self._repository() as repo:
                    session.browser = ExpenseBrowser.open(repo.timezone(access), event.reply_address.channel)
                    selection = self._months.get(session.address)
                    if selection is not None:
                        owner, mode_revision, month = selection
                        if owner == access and mode_revision == session.mode:
                            session.browser.month = month
                    return self._report(session, repo)
            session = self._current(event, context, access)
            bound = event.action_target
            if session is None or not isinstance(bound, ExpenseTarget) or bound.session != session.token:
                return self._expired(access, event.reply_address)
            if session.picker is not None:
                if len(args) != 2 or args[0] != "category" or bound.revision != session.picker.revision:
                    return self._expired(access, event.reply_address)
                operation = args[1]
                if operation not in session.picker.allowed:
                    return self._expired(access, event.reply_address)
                return self._picker_action(context, event, session, operation, bound.category_id, family_home)
            if bound.screen is not None and session.browser and session.purchase is None:
                browser = session.browser
                if bound.revision != browser.revision:
                    return self._expired(access, event.reply_address)
                target = bound.screen
                operation = " ".join(args[:-1] if args[-1].isdecimal() else args)
                if operation == "page":
                    if (target.kind != browser.stack[-1].kind or args != ["page", str(target.page + 1)]):
                        return self._expired(access, event.reply_address)
                    browser.navigate(target)
                    with self._repository() as repo:
                        return self._report(session, repo, update=True)
                if operation != target.kind:
                    return self._expired(access, event.reply_address)
                if operation == "family":
                    self.leave(session.address)
                    return session.screen(family_home(), update=True)
                if operation == "add":
                    self._latest_entry[session.address] = session
                    draft = self._available_draft(session)
                    if draft is None:
                        session.browser.revision += 1
                        return self._ask(context, event, session, "recognize", _RECOGNIZE_PROMPT,
                                         images=True, update=True)
                    session.draft = draft
                    session.deadline = draft.deadline
                    return self._show_draft(session, _DraftScreen("review"), update=True)
                session.deadline = self._clock() + _TTL
                if operation in ("category create", "category rename"):
                    prompt = ("Введи название новой категории." if operation == "category create"
                              else f"{target.selected_category.label}\n\nВведи новое название. Оно появится и в прошлых чеках.")
                    return self._ask_report(context, event, session, operation, prompt)
                if operation == "search":
                    return self._ask_report(context, event, session, operation,
                                            "Введи название товара или его часть. Поищу по всей истории трат семьи. "
                                            "На ввод 10 минут.")
                if operation in ("month", "timezone set"):
                    prompt = (_MONTH_PROMPT if operation == "month"
                              else "Введи часовой пояс IANA, например Asia/Omsk.")
                    return self._ask_report(context, event, session, operation, prompt)
                with self._repository() as repo:
                    if operation == "receipt category":
                        try:
                            repo.set_item_category(access, target.line, target.selected_category)
                            notice = "Категория позиции сохранена."
                        except StaleCategory as error:
                            notice = str(error)
                        except InvalidCategory as error:
                            return self._report(session, repo, str(error), update=True)
                        browser.navigate(ReportScreen("back"))
                        browser.navigate(ReportScreen("back"))
                        return self._report(session, repo, notice, update=True)
                    if operation in ("category hide", "category restore"):
                        category = target.selected_category
                        try:
                            changed = repo.set_category_hidden(access, category, operation == "category hide")
                            notice = (f"«{changed.label}» скрыта. Прежние расходы остались в отчётах." if changed.hidden
                                      else f"«{changed.label}» снова доступна для новых трат.")
                        except InvalidCategory as error:
                            notice = str(error)
                        browser.navigate(ReportScreen("back"))
                        return self._report(session, repo, notice, update=True)
                    if operation in ("month current", "month previous"):
                        today = datetime.now(ZoneInfo(repo.timezone(access))).date()
                        month = today if operation == "month current" else today.replace(day=1) - timedelta(days=1)
                        browser.select_month(month)
                    else:
                        browser.navigate(target)
                    update = operation != "chart" or session.address.channel == "vk"
                    return self._report(session, repo, update=update)
            if args == ["manual"] and session.manual_available:
                session.manual_from_error = session.request is None
                with self._repository() as repo:
                    session.manual_date = datetime.now(ZoneInfo(repo.timezone(access))).date()
                return self._ask(context, event, session, "manual_name", _MANUAL_NAME_PROMPT, update=True)
            command = f"{EXPENSES} {' '.join(args)}"
            if (session.draft is None or command not in session.draft_commands
                    or bound.revision != session.screen_revision or bound.draft_revision != session.draft.revision
                    or self._available_draft(session) is not session.draft):
                return self._expired(access, event.reply_address)
            try:
                return self._draft_action(context, event, session, args[1], [str(int(x) - 1) for x in args[2:]], family_home)
            except InvalidExpense:
                return self._expired(access, event.reply_address)

    def _draft_action(self, context, event, session, verb, args, family_home):
        draft = session.draft
        purchase = draft.purchase
        if verb == "new":
            session.previous_draft = draft
            session.draft = None
            session.draft_commands = frozenset()
            session.review_page = 0
            return self._ask(context, event, session, "recognize", _RECOGNIZE_PROMPT, images=True, update=True)
        if verb == "cancel":
            return self._finish(session, family_home, "Ввод расхода отменён.")
        if verb == "save":
            try:
                with self._repository() as repo:
                    repo.save(draft.access, draft.operation_id, draft.revision, purchase)
            except ExpenseCategoryUnavailable as error:
                position = error.position - 1
                session.picker = _CategoryPicker(purchase.items[position], position, back=session.draft_screen)
                return self._categories(session, notice=str(error), update=True)
            total = purchase.receipt_total if purchase.receipt_total is not None else sum(i.amount for i in purchase.items)
            name = purchase.description or (purchase.items[0].product if len(purchase.items) == 1 else None)
            summary = f"{name} — {_money(total)}" if name else f"Всего {_money(total)}"
            return self._finish(session, family_home, f"Расход сохранён.\n{summary}")
        if verb in ("review", "edit", "items", "item"):
            return self._show_draft(session, _DraftScreen(verb, int(args[0]) if args else 0), update=True)
        if verb == "delete":
            index = int(args[0])
            if not 0 <= index < len(purchase.items):
                raise ValueError
            if len(purchase.items) == 1:
                return self._show_draft(session, _DraftScreen("last_position"), update=True)
            return self._update(session, replace(purchase, items=purchase.items[:index] + purchase.items[index + 1:]),
                                update_screen=True)
        if verb == "category":
            index = int(args[0])
            if not 0 <= index < len(purchase.items):
                raise ValueError
            session.picker = _CategoryPicker(purchase.items[index], index, back=session.draft_screen)
            return self._categories(session, update=True)
        prompts = {"name": "Введи новое название позиции (до 256 символов).",
                   "amount": "Введи сумму за всю позицию в рублях, например 71,99.",
                   "date": "Введи дату покупки цифрами, например 23.11.2026.",
                   "shop": "Введи магазин или описание покупки (до 256 символов).",
                   "total": "Введи итог к оплате в рублях, например 556,76.",
                   "add-item": "Введи название и сумму в рублях через вертикальную черту.\nХлеб | 59"}
        if verb in prompts:
            index = ""
            if verb in ("name", "amount"):
                index = args[0]
                if not 0 <= int(index) < len(purchase.items):
                    raise ValueError
            session.draft_commands = frozenset()
            return self._ask(context, event, session, f"{verb}:{index}", prompts[verb], update=True)
        return self._expired(session.access, session.address)

    def _finish(self, session: _Session, family_home: Callable[[], IncomingResponse], message: str) -> IncomingResponse:
        self.leave(session.address)
        if session.draft is not None:
            self._drafts.pop(session.address)
        home = family_home()
        return replace(home, content=compose_content(message, "\n\n", home.content))

    @staticmethod
    def _button(session, label, verb, argument=""):
        command = f"{EXPENSES} draft {verb}"
        if argument:
            command += f" {int(argument) + 1}"
        return ReplyAction(label, command, action_target=ExpenseTarget(session.token, session.screen_revision,
                                                                     draft_revision=session.draft.revision))

    def _show_draft(self, session: _Session, screen: _DraftScreen, *, update: bool = False) -> IncomingResponse:
        session.screen_revision += 1
        if screen.kind == "review":
            response = self._review(session, screen.index)
            screen = _DraftScreen("review", session.review_page)
        elif screen.kind == "edit":
            response = self._edit_menu(session)
        elif screen.kind == "items":
            response = self._positions(session, screen.index)
        elif screen.kind == "item":
            response = self._row(session, screen.index)
        elif screen.kind == "last_position":
            response = _reply("В расходе должна остаться хотя бы одна позиция.",
                              self._button(session, "Назад", "review", str(session.review_page)))
        else:
            raise ValueError(f"Неизвестный экран черновика: {screen.kind}")
        session.draft_screen = screen
        actions = response.suggested_actions
        session.draft_commands = frozenset(action.command for action in actions)
        in_menu = session.address.channel == "vk"
        rows = [action.row for action in actions if action.row is not None]
        help_action = replace(_MENU_HELP, row=max(rows) + 1) if rows else _MENU_HELP
        response = replace(response, suggested_actions=(*actions, help_action))
        return session.screen(response, update=update, actions_in_menu=in_menu)

    def _edit_menu(self, session: _Session) -> IncomingResponse:
        purchase = session.purchase
        options = tuple(self._button(session, label, cmd) for label, cmd in (
            ("Позиции", "items"), ("Дата", "date"), ("Магазин", "shop"), ("Итог чека", "total"),
        ))
        header = receipt_header(purchase.description or "Расход", purchase.purchase_date,
                                sum(item.amount for item in purchase.items), purchase.receipt_total, "К оплате")
        return _reply("\n".join((*header, "", "Что исправить? Позиции, дату, магазин или итог чека.")), *options,
                      self._button(session, "Назад", "review", str(session.review_page)))

    def _row(self, session: _Session, index: int) -> IncomingResponse:
        item = session.purchase.items[index]
        lines = [f"{index + 1}. {item.product or 'Без детализации'} — {_money(item.amount)}",
                 *item_details(item, show_category=True)]
        actions = tuple(self._button(session, label, cmd, str(index)) for label, cmd in (
            ("Название", "name"), ("Сумма", "amount"), ("Категория", "category"), ("Удалить позицию", "delete"),
        ))
        return _reply("\n".join(lines), *actions, self._button(session, "Назад", "items", str(index // _PAGE)))

    def _page_buttons(self, session, page, count, verb, *, labels=("← Ранее", "Далее →")):
        if not 0 <= page < count:
            raise ValueError
        actions = []
        for target, label in ((page - 1, labels[0]), (page + 1, labels[1])):
            if 0 <= target < count:
                actions.append(replace(self._button(session, label, verb, str(target)), row=0))
        return actions

    def _positions(self, session, page):
        pages = (len(session.purchase.items) + _PAGE - 1) // _PAGE
        labels = ("Ранее", "Далее") if session.address.channel == "vk" else ("← Ранее", "Далее →")
        nav = self._page_buttons(session, page, pages, "items", labels=labels)
        items = session.purchase.items[page * _PAGE:(page + 1) * _PAGE]
        actions = [self._button(session, f"{i + 1}. {(item.product or 'Без детализации')[:24]}", "item", str(i))
                   for i, item in enumerate(items, page * _PAGE)]
        # В VK зарезервированы ряды для раздела навигации и возврата.
        actions = [replace(action, row=i, purpose=ActionPurpose.SELECTION) for i, action in enumerate(actions)]
        actions.extend(replace(action, row=len(items)) for action in nav)
        actions.append(replace(self._button(session, "Добавить позицию", "add-item"), row=len(items)+bool(nav)))
        actions.append(replace(self._button(session, "Назад", "edit"), row=len(items)+bool(nav)))
        lines = ["Выбери позицию для исправления.", ""]
        lines.extend(f"{i}. {item.product or 'Без детализации'} — {_money(item.amount)}"
                     for i, item in enumerate(items, page * _PAGE + 1))
        if pages > 1:
            lines.extend(("", f"Страница {page + 1} из {pages}"))
        return _reply("\n".join(lines), *actions)

    def _review(self, session, page):
        purchase = session.purchase
        header = receipt_header(purchase.description or "Расход", purchase.purchase_date,
                               sum(item.amount for item in purchase.items), purchase.receipt_total, "К оплате")
        rows = []
        for i, item in enumerate(purchase.items, 1):
            title = f"{i}. {item.product or 'Без детализации'} — {_money(item.amount)}"
            rows.append((None, "\n".join(("", title, *item_details(item, show_category=True)))))
        pages = receipt_pages(header, rows)
        page = min(page, len(pages) - 1)
        in_menu = session.address.channel == "vk"
        labels = ("Ранее", "Далее") if in_menu else ("← Ранее", "Далее →")
        nav = self._page_buttons(session, page, len(pages), "review", labels=labels)
        session.review_page = page
        text = pages[page]
        if len(pages) > 1:
            text += f"\nСтраница {page + 1} из {len(pages)}"
        actions = self._review_actions(session)
        if in_menu:
            actions = tuple(replace(action, row=2 if action.command.endswith(" draft new") else 1) for action in actions)
        return _reply(text, *nav, *actions)

    def _review_actions(self, session):
        return (self._button(session, "Сохранить", "save"), self._button(session, "Исправить", "edit"),
                self._button(session, "Отменить", "cancel"), self._button(session, "Начать новый расход", "new"))

    def _categories(self, session, *, notice="", update=False):
        picker = session.picker
        with self._repository() as repo:
            categories = repo.categories(session.access)
        pages = max(1, (len(categories) + _PAGE - 1) // _PAGE)
        picker.page = min(picker.page, pages - 1)
        picker.revision = uuid4().hex
        first = picker.page * _PAGE
        lines = [f"{picker.item.product or 'Без детализации'} — {_money(picker.item.amount)}", "",
                 notice or "Выбери категорию."]
        in_menu = session.address.channel == "vk"
        previous, following = ("Ранее", "Далее") if in_menu else ("← Ранее", "Далее →")
        category_lines = []
        buttons = []
        for row, category in enumerate(categories[first:first + _PAGE]):
            label = category.label
            numbered_label = f"{first + row + 1}. {label}"
            category_lines.append(numbered_label)
            if len(label) > 40 or label in (previous, following, "Создать категорию", "Назад", "Отменить", "Помощь"):
                label = numbered_label
            buttons.append((label[:40], str(first + row + 1), row, category.id))
        nav = len(buttons)
        if picker.page:
            buttons.append((previous, "previous", nav, None))
        if picker.page < pages - 1:
            buttons.append((following, "next", nav, None))
        if pages > 1:
            lines.append(f"Страница {picker.page + 1} из {pages}")
            nav += 1
        if category_lines:
            lines.extend(("", *category_lines))
        buttons.extend((("Создать категорию", "new", nav, None),
                        ("Назад" if session.purchase else "Отменить", "back", nav, None)))
        picker.allowed = tuple(operation for _, operation, _, _ in buttons)
        actions = tuple(ReplyAction(label, f"{EXPENSES} category {operation}", row=row,
                                    purpose=ActionPurpose.SELECTION if category_id is not None else ActionPurpose.ACTION,
                                    action_target=ExpenseTarget(session.token, picker.revision, category_id=category_id))
                        for label, operation, row, category_id in buttons)
        actions = (*actions, replace(_MENU_HELP, row=nav + 1))
        return session.screen(_reply("\n".join(lines), *actions), update=update, actions_in_menu=in_menu)

    def _picker_action(self, context, event, session, operation, category_id, family_home):
        picker = session.picker
        if operation == "new":
            picker.allowed = ()
            return self._ask(context, event, session, "new_draft_category",
                             "Введи название категории. Семья увидит её после сохранения расхода.", update=True)
        if operation == "back":
            session.picker = None
            if picker.back is not None:
                return self._show_draft(session, picker.back, update=True)
            return self._finish(session, family_home, "Ввод расхода отменён.")
        if operation in ("previous", "next"):
            session.request = None
            picker.page += int(operation == "next") - int(operation == "previous")
            return self._categories(session, update=True)
        with self._repository() as repo:
            category = next((c for c in repo.categories(session.access) if c.id == category_id), None)
        if category is None:
            return self._categories(session, notice="Категорию скрыли. Выбери другую.", update=True)
        return self._apply_category(session, category.name, category.id, update=True)

    def _apply_category(self, session, name, category_id, *, update):
        picker = session.picker
        item = replace(picker.item, category=name, category_id=category_id)
        if session.purchase is None:
            purchase = ExpensePurchase(session.manual_date, ExpenseSource.MANUAL, (item,))
        else:
            items = list(session.purchase.items)
            items[picker.position:picker.position + 1] = [item]
            purchase = replace(session.purchase, items=tuple(items))
        session.picker = None
        return self._update(session, purchase, update_screen=update)

    def _store_draft(self, session, purchase):
        purchase.reconciled_items()
        session.deadline = self._clock() + _TTL
        session.previous_draft = None
        previous = session.draft
        session.draft = _Draft(session.access, session.mode, previous.operation_id if previous else uuid4().hex,
                               previous.revision + 1 if previous else 1, purchase, session.deadline)
        self._drafts[session.address] = session.draft
        session.request = None

    def _update(self, session, purchase, *, update_screen=False):
        self._store_draft(session, purchase)
        return self._show_draft(session, _DraftScreen("review", session.review_page), update=update_screen)

    def cancel_input(self, context: HandlerContext, event: IncomingEvent, access: ExpenseAccess,
                     pending: PendingInput) -> IncomingResponse:
        """Восстанавливает актуальный экран, с которого начался отменённый ввод.

        Args:
            context: Допущенный профиль с действующей ревизией режима.
            event: Событие отмены в исходном чате.
            access: Заново проверенное членство в семье.
            pending: Ожидание, снятое ядром перед возвратом.

        Returns:
            Родительский экран с доступными действиями либо путь восстановления.
        """
        with self._lock:
            session = self._current(event, context, access)
            if session is None or session.request != pending:
                return self._expired(access, event.reply_address)
            kind = pending.input_kind.removeprefix("expense:")
            session.request = None
            session.manual_available = False
            if session.draft is not None and self._available_draft(session) is not session.draft:
                return self._expired(access, event.reply_address)
            if kind == "manual_amount":
                return self._ask(context, event, session, "manual_name", _MANUAL_NAME_PROMPT)
            if kind == "manual_name":
                if session.manual_from_error:
                    return self._recognition_failed(session)
                return self._ask(context, event, session, "recognize", _RECOGNIZE_PROMPT, images=True)
            if kind == "new_draft_category":
                return self._categories(session)
            if kind == "recognize" and session.previous_draft is not None:
                if session.previous_draft is self._available_draft(session):
                    session.draft = session.previous_draft
                    session.previous_draft = None
                    session.deadline = session.draft.deadline
                    return self._show_draft(session, session.draft_screen)
                return self._expired(access, event.reply_address)
            if session.draft is not None:
                return self._show_draft(session, session.draft_screen)
            with self._repository() as repo:
                if kind == "category rename":
                    screen = session.browser.stack[-1]
                    previous = screen.selected_category
                    categories = repo.categories(access, hidden=previous.hidden)
                    current = next((item for item in categories if item.id == previous.id), None)
                    if current is None:
                        session.browser.navigate(ReportScreen("back"))
                    else:
                        session.browser.navigate(replace(screen, selected_category=current))
                return self._report(session, repo)

    def continue_input(self, context: HandlerContext, event: IncomingEvent, access: ExpenseAccess,
                       pending: PendingInput) -> PendingInputResult:
        """Принимает ответ на запрос или запускает распознавание вне блокировки."""
        with self._lock:
            session = self._current(event, context, access)
            if session is None or session.request != pending:
                return PendingInputResult(self._expired(access, event.reply_address), PendingInputOutcome.COMPLETE)
            kind = pending.input_kind.removeprefix("expense:")
            if kind == "new_draft_category" and session.picker:
                try:
                    name = category_name(event.text)
                    with self._repository() as repo:
                        matched = next((c for c in repo.categories(access) if c.name.casefold() == name.casefold()), None)
                        if not matched and any(c.name.casefold() == name.casefold() for c in repo.categories(access, hidden=True)):
                            raise InvalidCategory("Эта категория скрыта. Введи другое название или верни её в настройках.")
                except InvalidCategory as error:
                    return self._retry(session, str(error))
                response = self._apply_category(session, matched.name if matched else name, matched.id if matched else None,
                                                update=False)
                return PendingInputResult(response, PendingInputOutcome.COMPLETE)
            if kind in ("category create", "category rename") and session.browser:
                browser = session.browser
                notice = ""
                with self._repository() as repo:
                    try:
                        if kind == "category create":
                            category = repo.create_category(access, event.text)
                        else:
                            category = repo.rename_category(access, browser.stack[-1].selected_category, event.text)
                        browser.navigate(ReportScreen("category", selected_category=category))
                    except StaleCategory as error:
                        notice = str(error)
                        browser.navigate(ReportScreen("back"))
                    except InvalidCategory as error:
                        return self._retry(session, str(error) + "\nВведи другое название.")
                    response = self._report(session, repo, notice)
                session.request = None
                session.deadline = self._clock() + _TTL
                return PendingInputResult(response, PendingInputOutcome.COMPLETE)
            if kind == "search" and session.browser:
                query = event.text.strip()
                if not 0 < len(query) <= 256:
                    return self._retry(session, "Введи название до 256 символов.")
                with self._repository() as repo:
                    session.browser.find(repo, access, query)
                    session.request = None
                    session.deadline = self._clock() + _TTL
                    response = self._report(session, repo)
                return PendingInputResult(response, PendingInputOutcome.COMPLETE)
            if kind in ("month", "timezone set") and session.browser:
                try:
                    with self._repository() as repo:
                        if kind == "month":
                            month = datetime.strptime(event.text.strip(), "%m.%Y").date()
                            if month.year == 9999 and month.month == 12:
                                raise ValueError
                            session.browser.select_month(month)
                        else:
                            repo.set_timezone(access, event.text.strip())
                            session.browser.select_month(datetime.now(ZoneInfo(repo.timezone(access))).date())
                        response = self._report(session, repo)
                except FamilyAccessEnded:
                    raise
                except ValueError:
                    prompt = (_MONTH_PROMPT if kind == "month"
                              else "Пояс не найден. Введи название IANA, например Asia/Omsk.")
                    return self._retry(session, prompt)
                session.request = None
                session.deadline = self._clock() + _TTL
                return PendingInputResult(response, PendingInputOutcome.COMPLETE)
            if kind == "manual_name":
                name = event.text.strip()
                if not name or len(name) > 256:
                    return self._retry(session, "Введи название до 256 символов.")
                session.manual_name = name
                response = self._ask(context, event, session, "manual_amount",
                                     f"{name}\n\nВведи сумму в рублях, например 450,50.")
                return PendingInputResult(response, PendingInputOutcome.COMPLETE)
            if kind == "manual_amount":
                try:
                    amount = _cents(event.text)
                except (ValueError, InvalidOperation):
                    return self._retry(session, pending.value_label)
                session.request = None
                session.deadline = self._clock() + _TTL
                session.picker = _CategoryPicker(ExpenseItem(None, session.manual_name, amount), 0)
                return PendingInputResult(self._categories(session), PendingInputOutcome.COMPLETE)
            if kind == "recognize":
                if len(event.images) > 1 or not (event.images or event.text.strip()):
                    return self._retry(session, "Пришли одно фото или текст.", self._manual_action(session))
                with self._repository() as repo:
                    today = datetime.now(ZoneInfo(repo.timezone(access))).date()
                return PendingInputResult(_reply("Разбираю расход."), PendingInputOutcome.COMPLETE,
                    cancellable_action=lambda cancelled: self._recognize(event, session, today, cancelled))
            try:
                result = self._edit(session, kind, event.text.strip())
            except FamilyAccessEnded:
                raise
            except (ValueError, InvalidOperation, IndexError):
                return self._retry(session, pending.value_label)
            return PendingInputResult(result, PendingInputOutcome.COMPLETE)

    def _edit(self, session, kind, text):
        field, index = kind.split(":")
        purchase = session.purchase
        if not text or (field != "add-item" and len(text) > 256):
            raise ValueError
        if field == "date":
            purchase = replace(purchase, purchase_date=datetime.strptime(text, "%d.%m.%Y").date())
        elif field == "shop":
            purchase = replace(purchase, description=text)
        elif field == "total":
            purchase = replace(purchase, receipt_total=_cents(text))
        else:
            items = list(purchase.items)
            if field == "add-item":
                name, amount = (part.strip() for part in text.split("|"))
                if not 0 < len(name) <= 256 or len(amount) > 256:
                    raise ValueError
                session.picker = _CategoryPicker(ExpenseItem(None, name, _cents(amount)), len(items),
                                                back=session.draft_screen)
                session.request = None
                return self._categories(session)
            else:
                key = {"name": "product", "amount": "amount"}[field]
                value = _cents(text) if field == "amount" else text
                changes = {key: value}
                if field == "amount" and value != items[int(index)].amount:
                    changes["amount_before_discount"] = None
                items[int(index)] = replace(items[int(index)], **changes)
            purchase = replace(purchase, items=tuple(items))
        return self._update(session, purchase)

    def _recognize(self, event, session, today, cancelled):
        # При занятом пуле ядро оставляет исходный запрос для повтора.
        with self._lock:
            session.request = None
            session.manual_available = False
            session.recognizing = True
        started = stage_started = monotonic()
        source = "photo" if event.images else "text"
        _LOGGER.info("event=expense_recognition_started source=%s", source)
        purchase = None
        outcome, stage, cause = "succeeded", "recognition", "none"
        level, stage_ms, status = logging.INFO, None, None
        try:
            if cancelled():
                outcome = "cancelled"
                return PreparedResult(lambda foreground: self._finish_recognition(session, None, foreground))
            if self._recognizer is None:
                raise ExpenseRecognitionError(RecognitionFailure.UNAVAILABLE)
            stage = "categories"
            with self._repository() as repo:
                categories = repo.categories(session.access)
            stage, stage_started = "input_load", monotonic()
            value = event.images[0].read_bytes() if event.images else event.text
            stage, stage_started = "recognition", monotonic()
            purchase = self._recognizer.recognize(value, today, categories)
            stage, stage_started = "purchase_validation", monotonic()
            purchase.reconciled_items()
        except ImageLoadError:
            level, outcome, stage, cause = logging.WARNING, "failed", "photo_load", "image_load_failed"
        except ExpenseRecognitionError as error:
            level, outcome = logging.WARNING, "failed"
            stage, cause = error.reason.value
            stage_ms, status = error.stage_ms, error.http_status
        except FamilyAccessEnded:
            outcome, cause = "access_ended", "access_ended"
        except InvalidExpense:
            purchase = None
            level, outcome, cause = logging.WARNING, "failed", "invalid_purchase"
        except Exception as error:
            level, outcome, cause = logging.ERROR, "failed", type(error).__name__
            raise
        finally:
            finished = monotonic()
            if stage_ms is None:
                stage_ms = (finished - stage_started) * 1000
            status_field = f" http_status={status}" if type(status) is int else ""
            _LOGGER.log(level, "event=expense_recognition_finished source=%s outcome=%s stage=%s "
                        "error_type=%s stage_ms=%.1f total_ms=%.1f%s",
                        source, outcome, stage, cause, stage_ms, (finished - started) * 1000, status_field)
            with self._lock:
                session.recognizing = False
                if not cancelled():
                    session.deadline = self._clock() + _TTL
        return PreparedResult(lambda foreground: self._finish_recognition(session, purchase, foreground))

    def _finish_recognition(self, session: _Session, purchase: ExpensePurchase | None,
                            foreground: bool) -> IncomingResponse | None:
        with self._lock:
            if self._latest_entry.get(session.address) is not session:
                return None
            current_screen = foreground and self._sessions.get(session.address) is session
            try:
                with self._repository() as repo:
                    categories = {c.id: c.name for c in repo.categories(session.access)}
            except FamilyAccessEnded:
                return _reply("Доступ к семье завершён. Открой семью для актуальных действий.",
                              ReplyAction("Семья", "/family")) if current_screen else None
            if purchase is not None:
                purchase = replace(purchase, items=tuple(
                    replace(item, category=categories[item.category_id]) if item.category_id in categories else item
                    for item in purchase.items))
                if current_screen:
                    return self._update(session, purchase)
                self._store_draft(session, purchase)
                return None
            if not current_screen:
                return None
            return self._recognition_failed(session)

    def _recognition_failed(self, session: _Session) -> IncomingResponse:
        session.manual_available = True
        session.deadline = self._clock() + _TTL
        in_menu = session.address.channel == "vk"
        expenses = expenses_action(session.access.family_id)
        actions = (self._manual_action(session), expenses)
        if in_menu:
            actions = (actions[0], replace(expenses, scope=ActionScope.SCREEN), _MENU_HELP)
        response = _reply("Не удалось разобрать расход.\n\n"
                          "Выбери «Ввести пошагово» или вернись в «Расходы».",
                          *actions)
        return session.screen(response, actions_in_menu=True) if in_menu else response
