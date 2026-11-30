"""Экраны проверки и исправления семейной покупки в исходном чате."""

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
from ..domain.recognition import ExpenseRecognitionError, ExpenseRecognizer
from compadre_assistant.core.presentation.incoming.action_contracts import ActionPurpose, ActionScope, ScreenDestination
from compadre_assistant.core.presentation.incoming.events import ImageLoadError, IncomingEvent, ReplyAddress
from compadre_assistant.core.presentation.incoming.menu import HELP_SECTION_ACTION
from compadre_assistant.core.presentation.incoming.pending_input import PendingInput
from compadre_assistant.core.presentation.incoming.ports import (
    CANCEL_SECTION_ACTION, HandlerContext, IncomingResponse, PendingInputOutcome, PendingInputResult, ReplyAction,
    PreparedResult, ResponseView,
)
from compadre_assistant.core.presentation.message_content import compose_content, text_content
from .expense_browser import ExpenseBrowser, ReportScreen
from .expense_receipt import item_details, money as _money, receipt_header, receipt_pages


EXPENSES = "/family_expenses"  # Один вход и адресные действия раздела.
_TTL = 600  # Десять минут после показа редакции.
_PAGE = 4  # Страница выбора с отдельной кнопкой для каждого варианта.
_MONTH_PROMPT = "Введи месяц и год цифрами, например 11.2026."
_MENU_HELP = replace(HELP_SECTION_ACTION, scope=ActionScope.SCREEN)
_MENU_CANCEL = replace(CANCEL_SECTION_ACTION, scope=ActionScope.SCREEN)
_RECOGNIZE_PROMPT = "Пришли одно фото чека или опиши покупку сообщением в течение 10 минут."
_MANUAL_NAME_PROMPT = "Введи название покупки или услуги, например «Такси домой»."


def _reply(text: str, *actions: ReplyAction, close_screen: bool = False) -> IncomingResponse:
    return IncomingResponse(text_content(text), suggested_actions=actions, close_managed_views=close_screen)


def expenses_action(family_id: int) -> ReplyAction:
    """Открывает расходы указанной семьи из меню или после завершения ввода."""
    return ReplyAction("Расходы", f"{EXPENSES} open {family_id}", scope=ActionScope.SECTION,
                       purpose=ActionPurpose.NAVIGATION, destination=ScreenDestination("family-expenses"))


def _action(label: str, arguments: str) -> ReplyAction:
    return ReplyAction(label, (EXPENSES + " " + arguments).strip())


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
    edit_return_command: str | None = None
    draft: _Draft | None = None
    deadline: float = 0
    request: PendingInput | None = None
    manual_available: bool = False
    recognizing: bool = False  # До готовности результата срок черновика ещё не начался.
    manual_date: date | None = None
    manual_name: str | None = None
    browser: ExpenseBrowser | None = None
    picker: _CategoryPicker | None = None
    displayed: IncomingResponse | None = None
    help_return: str | None = None

    @property
    def purchase(self) -> ExpensePurchase | None:
        """Возвращает покупку открытой редакции на экране проверки."""
        return self.draft.purchase if self.draft else None

    def screen(self, response: IncomingResponse, *, update: bool = False, actions_in_menu: bool = False,
               help_overlay: bool = False) -> IncomingResponse:
        """Привязывает текст и кнопки к сообщению этой сессии расходов.

        Args:
            response: Содержимое и действия текущего шага.
            update: Обновить доставленное сообщение этой сессии.
            actions_in_menu: Показать адресные кнопки этого экрана в нижнем меню.
            help_overlay: Оставить исходный экран для возврата из справки.

        Returns:
            Ответ с параметрами публикации или обновления карточки.
        """
        if actions_in_menu and not help_overlay:
            self.displayed = response
            self.help_return = None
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

    def _available_draft(self, session: _Session) -> _Draft | None:
        draft = self._drafts.get(session.address)
        if draft and (draft.access != session.access or draft.mode != session.mode or self._clock() >= draft.deadline):
            del self._drafts[session.address]
            return None
        return draft

    def _report(self, session, repo, notice="", *, update=False):
        in_menu = session.address.channel == "vk"
        response = session.browser.render(
            repo, session.access, session.token, can_resume=self._available_draft(session) is not None, in_menu=in_menu,
        )
        kind = session.browser.stack[-1].kind
        if kind == "history":
            response = replace(response, content=compose_content(f"Семья «{session.family_name}»\n\n", response.content))
        if notice:
            response = replace(response, content=compose_content(text_content(notice), response.content))
        manual_screen = kind in ("home", "history", "card")
        if in_menu or manual_screen:
            response = replace(response, manual_screen=manual_screen,
                               suggested_actions=(*response.suggested_actions, _MENU_HELP))
        return session.screen(response, update=update, actions_in_menu=in_menu)

    def screen_help(
        self, address: ReplyAddress, access: ExpenseAccess, mode: int,
        pending: PendingInput | None, arguments: str,
    ) -> IncomingResponse | None:
        """Показывает подсказку шага VK и возвращает его исходную карточку.

        Args:
            address: Исходный чат.
            access: Проверенное членство владельца.
            mode: Редакция семейного режима.
            pending: Ожидание, действующее в ядре.
            arguments: Одноразовый адрес возврата или пустая строка.

        Returns:
            Справка, сохранённый экран либо None вне текущего шага расходов.
        """
        with self._lock:
            session = self._sessions.get(address)
            if (session is None or session.mode != mode or session.access != access
                    or self._clock() >= session.deadline or session.displayed is None
                    or session.request != pending):
                return None
            if arguments:
                if arguments != session.help_return:
                    return None
                return session.screen(session.displayed, update=True, actions_in_menu=True)
            if pending and pending.input_kind == "expense:recognize":
                hint = "Пришли фото чека или опиши покупку. Для ручного ввода выбери «Ввести пошагово»."
            elif pending:
                hint = pending.value_label
            elif session.picker:
                hint = "Выбери категорию позиции или создай новую."
            elif session.draft_screen:
                hint = {
                    "view": "Проверь позиции и итог. Расход появится в отчёте после сохранения.",
                    "edit": "Выбери, что исправить в чеке.",
                    "positions": "Выбери позицию для исправления или добавь новую.",
                    "row": "Выбери, что изменить в этой позиции.",
                    "last_position": "В расходе должна остаться хотя бы одна позиция.",
                }[session.draft_screen.kind]
            elif session.browser:
                hint = {
                    "home": "Добавь расход или выбери отчёт за нужный месяц.",
                    "chart": "На диаграмме видны доли категорий за выбранный месяц.",
                    "period": "Выбери месяц для отчёта.",
                    "zone": "Пояс семьи определяет дату новой покупки.",
                    "catalog": "Выбери категорию для настройки или создай новую.",
                    "hidden_catalog": "Выбери скрытую категорию, чтобы вернуть её в список.",
                    "category_settings": "Здесь видны доступные действия для выбранной категории.",
                    "groups": "Здесь видны расходы за месяц по категориям.",
                    "products": "Здесь видны товары выбранной категории.",
                    "search": "Здесь видны товары, подходящие под запрос за выбранный месяц.",
                    "history": "Выбери покупку из списка, чтобы посмотреть чек.",
                    "card": "В сохранённом чеке можно проверить позиции и итог покупки.",
                    "saved_positions": "Выбери позицию, у которой нужно изменить категорию.",
                    "saved_categories": "Выбери новую категорию для этой позиции.",
                }[session.browser.stack[-1].kind]
            else:
                hint = "Продолжи пошаговый ввод или снова открой расходы."
            commands = "\n\n/family_expenses — открыть расходы семьи"
            if pending:
                commands += "\n/cancel — отменить ввод"
            session.help_return = "back " + uuid4().hex
            back = ReplyAction("Назад", "/help " + session.help_return, scope=ActionScope.SCREEN)
            # Справка заменяет видимую карточку, но адресует прежний ввод и его срок.
            return session.screen(_reply("Расходы\n\n" + hint + commands, back),
                                  update=True, actions_in_menu=True, help_overlay=True)

    def section_menu(self, address: ReplyAddress, mode: int, access: ExpenseAccess) -> tuple[ReplyAction, ...]:
        """Возвращает действия VK для актуальной сессии вне активного ожидания.

        Args:
            address: Адрес личного чата.
            mode: Редакция семейного режима.
            access: Проверенное действующее членство в семье.

        Returns:
            Переход к исходному экрану после отмены ожидаемого значения.
        """
        with self._lock:
            session = self._sessions.get(address)
            if (address.channel != "vk" or session is None
                    or session.access != access or session.mode != mode or self._clock() >= session.deadline
                    or session.request is None or session.request.cancel_return_action is None):
                return ()
            return session.request.cancel_return_action, HELP_SECTION_ACTION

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
        return ReplyAction("Ввести пошагово", f"{EXPENSES} manual {session.token}", scope=ActionScope.SECTION)

    def _ask(self, context, event, session, kind: str, prompt: str, *, images=False, return_command=EXPENSES,
             update=False):
        if context.pending_inputs is None:
            return self._expired(session.access, session.address)
        menu_actions = (self._manual_action(session),) if images else ()
        return_action = None
        if session.address.channel != "vk":
            return_action = ReplyAction("Вернуться", return_command)
        elif return_command != EXPENSES:
            return_action = ReplyAction("Вернуться", return_command, scope=ActionScope.SECTION,
                                        callback_in_menu=True, menu_revision=uuid4().hex)
        session.request = context.pending_inputs.begin(event.reply_address, "family", "expense:" + kind,
            app_user_id=context.app_user.id, required_mode="family", value_label=prompt, retry_command=EXPENSES,
            accepts_images=images, cancel_only_menu=True, cancel_return_action=return_action,
            external_user_id=event.external_user_id, menu_actions=menu_actions)
        session.manual_available = images
        if session.draft is None:
            session.deadline = self._clock() + _TTL
        return self._input_prompt(session, prompt, *menu_actions, update=update, close_screen=True)

    @staticmethod
    def _input_prompt(session: _Session, prompt: str, *actions: ReplyAction, update: bool = False,
                      close_screen: bool = False) -> IncomingResponse:
        if session.address.channel != "vk":
            return _reply(prompt, *actions, CANCEL_SECTION_ACTION, close_screen=close_screen)
        screen_actions = tuple(replace(action, scope=ActionScope.SCREEN) for action in actions)
        return session.screen(
            _reply(prompt, *screen_actions, _MENU_CANCEL, _MENU_HELP), update=update, actions_in_menu=True,
        )

    def _retry(self, session: _Session, prompt: str, *actions: ReplyAction) -> PendingInputResult:
        return PendingInputResult(self._input_prompt(session, prompt, *actions), PendingInputOutcome.RETRY)

    def _ask_report(self, context, event, session, kind, prompt, *, restore_screen=False):
        in_menu = session.address.channel == "vk"
        return_command = EXPENSES
        if in_menu or restore_screen:
            session.browser.targets.clear()
            return_command = self._report_return_command(session)
        return self._ask(context, event, session, kind, prompt, return_command=return_command, update=in_menu)

    @staticmethod
    def _report_return_command(session: _Session) -> str:
        return f"{EXPENSES} report_return {session.token} {session.browser.revision}"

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
            if not args or args == ["open", str(access.family_id)]:
                session = self._fresh(event.reply_address, access, context.mode_revision, family_name)
                with self._repository() as repo:
                    session.browser = ExpenseBrowser.open(repo.timezone(access), event.reply_address.channel)
                    return self._report(session, repo)
            session = self._current(event, context, access)
            if session is None or len(args) < 2 or args[1] != session.token:
                return self._expired(access, event.reply_address)
            if session.picker is not None:
                if (args[0] != "pick" or len(args) != 4 or args[2] != session.picker.revision
                        or args[3] not in session.picker.allowed):
                    return self._expired(access, event.reply_address)
                return self._picker_action(context, event, session, args[3], family_home)
            if args[0] == "report_return" and session.browser and args[2:] == [str(session.browser.revision)]:
                session.request = None
                with self._repository() as repo:
                    return self._report(session, repo)
            if args[0] == "browse" and session.browser and session.purchase is None:
                browser = session.browser
                if (len(args) != 4 or args[2] != str(browser.revision) or not args[3].isascii()
                        or not args[3].isdigit() or len(args[3]) > 2 or int(args[3]) >= len(browser.targets)):
                    return self._expired(access, event.reply_address)
                target = browser.targets[int(args[3])]
                if target.kind == "family":
                    self._sessions.pop(session.address)
                    return session.screen(family_home(), update=True)
                if target.kind == "resume":
                    draft = self._available_draft(session)
                    if draft is None:
                        return self._expired(access, event.reply_address)
                    self._latest_entry[session.address] = session
                    session.draft = draft
                    session.deadline = draft.deadline
                    session.browser = None
                    return self._show_draft(session, _DraftScreen("view"), update=True)
                session.deadline = self._clock() + _TTL
                if target.kind == "add":
                    self._latest_entry[session.address] = session
                    session.browser = None
                    return self._ask(context, event, session, "recognize", _RECOGNIZE_PROMPT, images=True, update=True)
                if target.kind in ("create_category", "rename_category"):
                    prompt = ("Введи название новой категории." if target.kind == "create_category"
                              else f"{target.selected_category.label}\n\nВведи новое название. Оно появится и в прошлых чеках.")
                    return self._ask_report(context, event, session, target.kind, prompt, restore_screen=True)
                if target.kind == "search_input":
                    return self._ask_report(context, event, session, target.kind,
                                            "Введи название товара или его часть, например «молоко».")
                if target.kind in ("month_input", "zone_input"):
                    prompt = (_MONTH_PROMPT if target.kind == "month_input"
                              else "Введи часовой пояс IANA, например Asia/Omsk.")
                    return self._ask_report(context, event, session, target.kind, prompt)
                with self._repository() as repo:
                    if target.kind == "apply_saved_category":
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
                    if target.kind == "toggle_category":
                        category = target.selected_category
                        try:
                            changed = repo.set_category_hidden(access, category, not category.hidden)
                            notice = (f"«{changed.label}» скрыта. Прежние расходы остались в отчётах." if changed.hidden
                                      else f"«{changed.label}» снова доступна для новых трат.")
                        except InvalidCategory as error:
                            notice = str(error)
                        browser.navigate(ReportScreen("back"))
                        return self._report(session, repo, notice, update=True)
                    if target.kind in ("current", "previous"):
                        today = datetime.now(ZoneInfo(repo.timezone(access))).date()
                        month = today if target.kind == "current" else today.replace(day=1) - timedelta(days=1)
                        browser.select_month(month)
                    else:
                        browser.navigate(target)
                    update = target.kind != "chart" or session.address.channel == "vk"
                    return self._report(session, repo, update=update)
            if args[0] == "manual" and len(args) == 2 and session.manual_available:
                with self._repository() as repo:
                    session.manual_date = datetime.now(ZoneInfo(repo.timezone(access))).date()
                return self._ask(context, event, session, "manual_name", _MANUAL_NAME_PROMPT, update=True)
            command = f"{EXPENSES} {' '.join(args)}"
            if (session.draft is not None and session.draft_screen is not None
                    and command == session.edit_return_command):
                session.request = None
                return self._show_draft(session, session.draft_screen)
            if (session.draft is None or command not in session.draft_commands
                    or self._available_draft(session) is not session.draft):
                return self._expired(access, event.reply_address)
            try:
                return self._draft_action(context, event, session, args[0], args[4:], family_home)
            except InvalidExpense:
                return self._expired(access, event.reply_address)

    def _draft_action(self, context, event, session, verb, args, family_home):
        draft = session.draft
        purchase = draft.purchase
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
        if verb in ("view", "edit", "positions", "row"):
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
                   "insert": "Введи название и сумму в рублях через вертикальную черту.\nХлеб | 59"}
        if verb in prompts:
            index = ""
            if verb in ("name", "amount"):
                index = args[0]
                if not 0 <= int(index) < len(purchase.items):
                    raise ValueError
            session.draft_commands = frozenset()
            session.edit_return_command = f"{EXPENSES} edit_return {session.token} {session.screen_revision}"
            return self._ask(context, event, session, f"{verb}:{index}", prompts[verb],
                             return_command=session.edit_return_command, update=True)
        return self._expired(session.access, session.address)

    def _finish(self, session: _Session, family_home: Callable[[], IncomingResponse], message: str) -> IncomingResponse:
        self._sessions.pop(session.address)
        if session.draft is not None:
            self._drafts.pop(session.address)
        return replace(family_home(), content=text_content(message))

    @staticmethod
    def _button(session, label, verb, argument=""):
        return _action(label, f"{verb} {session.token} {session.draft.revision} {session.screen_revision} {argument}".strip())

    def _show_draft(self, session: _Session, screen: _DraftScreen, *, update: bool = False) -> IncomingResponse:
        session.screen_revision += 1
        session.edit_return_command = None
        if screen.kind == "view":
            response = self._review(session, screen.index)
            screen = _DraftScreen("view", session.review_page)
        elif screen.kind == "edit":
            response = self._edit_menu(session)
        elif screen.kind == "positions":
            response = self._positions(session, screen.index)
        elif screen.kind == "row":
            response = self._row(session, screen.index)
        elif screen.kind == "last_position":
            response = _reply("В расходе должна остаться хотя бы одна позиция.",
                              self._button(session, "Назад", "view", str(session.review_page)))
        else:
            raise ValueError(f"Неизвестный экран черновика: {screen.kind}")
        session.draft_screen = screen
        actions = response.suggested_actions
        session.draft_commands = frozenset(action.command for action in actions)
        in_menu = session.address.channel == "vk"
        if in_menu:
            rows = [action.row for action in actions if action.row is not None]
            help_action = replace(_MENU_HELP, row=max(rows) + 1) if rows else _MENU_HELP
            response = replace(response, suggested_actions=(*actions, help_action))
        return session.screen(response, update=update, actions_in_menu=in_menu)

    def _edit_menu(self, session: _Session) -> IncomingResponse:
        purchase = session.purchase
        options = tuple(self._button(session, label, cmd) for label, cmd in (
            ("Позиции", "positions"), ("Дата", "date"), ("Магазин", "shop"), ("Итог чека", "total"),
        ))
        header = receipt_header(purchase.description or "Расход", purchase.purchase_date,
                                sum(item.amount for item in purchase.items), purchase.receipt_total, "К оплате")
        return _reply("\n".join((*header, "", "Что исправить?")), *options,
                      self._button(session, "Назад", "view", str(session.review_page)))

    def _row(self, session: _Session, index: int) -> IncomingResponse:
        item = session.purchase.items[index]
        lines = [f"{index + 1}. {item.product or 'Без детализации'} — {_money(item.amount)}",
                 *item_details(item, show_category=True)]
        actions = tuple(self._button(session, label, cmd, str(index)) for label, cmd in (
            ("Название", "name"), ("Сумма", "amount"), ("Категория", "category"), ("Удалить позицию", "delete"),
        ))
        return _reply("\n".join(lines), *actions, self._button(session, "Назад", "positions", str(index // _PAGE)))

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
        nav = self._page_buttons(session, page, pages, "positions", labels=labels)
        items = session.purchase.items[page * _PAGE:(page + 1) * _PAGE]
        actions = [self._button(session, f"{i + 1}. {(item.product or 'Без детализации')[:24]}", "row", str(i))
                   for i, item in enumerate(items, page * _PAGE)]
        # В VK зарезервированы ряды для раздела навигации и возврата.
        actions = [replace(action, row=i) for i, action in enumerate(actions)]
        actions.extend(replace(action, row=len(items)) for action in nav)
        actions.append(replace(self._button(session, "Добавить позицию", "insert"), row=len(items)+bool(nav)))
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
        nav = self._page_buttons(session, page, len(pages), "view", labels=labels)
        session.review_page = page
        text = pages[page]
        if len(pages) > 1:
            text += f"\nСтраница {page + 1} из {len(pages)}"
        actions = self._review_actions(session)
        if in_menu:
            actions = tuple(replace(action, row=1) for action in actions)
        return _reply(text, *nav, *actions)

    def _review_actions(self, session):
        return (self._button(session, "Сохранить", "save"), self._button(session, "Исправить", "edit"),
                self._button(session, "Отменить", "cancel"))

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
            buttons.append((label[:40], str(category.id), row))
        nav = len(buttons)
        if picker.page:
            buttons.append((previous, "previous", nav))
        if picker.page < pages - 1:
            buttons.append((following, "next", nav))
        if pages > 1:
            lines.append(f"Страница {picker.page + 1} из {pages}")
            nav += 1
        if category_lines:
            lines.extend(("", *category_lines))
        buttons.extend((("Создать категорию", "new", nav),
                        ("Назад" if session.purchase else "Отменить", "back", nav)))
        picker.allowed = tuple(action for _, action, _ in buttons)
        actions = tuple(ReplyAction(label, f"{EXPENSES} pick {session.token} {picker.revision} {action}", row=row)
                        for label, action, row in buttons)
        if in_menu:
            actions = (*actions, replace(_MENU_HELP, row=nav + 1))
        return session.screen(_reply("\n".join(lines), *actions), update=update, actions_in_menu=in_menu)

    @staticmethod
    def _picker_return_command(session: _Session) -> str:
        return f"{EXPENSES} pick {session.token} {session.picker.revision} return"

    def _picker_action(self, context, event, session, operation, family_home):
        picker = session.picker
        if operation == "new":
            picker.allowed = ("return",)
            return self._ask(context, event, session, "new_draft_category",
                             "Введи название категории. Семья увидит её после сохранения расхода.",
                             return_command=self._picker_return_command(session), update=True)
        if operation == "back":
            session.picker = None
            if picker.back is not None:
                return self._show_draft(session, picker.back, update=True)
            return self._finish(session, family_home, "Ввод расхода отменён.")
        if operation in ("previous", "next", "return"):
            session.request = None
            picker.page += int(operation == "next") - int(operation == "previous")
            return self._categories(session, update=operation != "return")
        with self._repository() as repo:
            category = next((c for c in repo.categories(session.access) if str(c.id) == operation), None)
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
        previous = session.draft
        session.draft = _Draft(session.access, session.mode, previous.operation_id if previous else session.token,
                               previous.revision + 1 if previous else 1, purchase, session.deadline)
        self._drafts[session.address] = session.draft
        session.request = None

    def _update(self, session, purchase, *, update_screen=False):
        self._store_draft(session, purchase)
        return self._show_draft(session, _DraftScreen("view", session.review_page), update=update_screen)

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
            if kind in ("create_category", "rename_category") and session.browser:
                browser = session.browser
                notice = ""
                with self._repository() as repo:
                    try:
                        if kind == "create_category":
                            category = repo.create_category(access, event.text)
                        else:
                            category = repo.rename_category(access, browser.stack[-1].selected_category, event.text)
                        browser.navigate(ReportScreen("category_settings", selected_category=category))
                    except StaleCategory as error:
                        notice = str(error)
                        browser.navigate(ReportScreen("back"))
                    except InvalidCategory as error:
                        return self._retry(session, str(error) + "\nВведи другое название.")
                    response = self._report(session, repo, notice)
                session.request = None
                session.deadline = self._clock() + _TTL
                return PendingInputResult(response, PendingInputOutcome.COMPLETE)
            if kind == "search_input" and session.browser:
                query = event.text.strip()
                if not 0 < len(query) <= 256:
                    return self._retry(session, "Введи название до 256 символов.")
                with self._repository() as repo:
                    session.browser.find(repo, access, query)
                    session.request = None
                    session.deadline = self._clock() + _TTL
                    response = self._report(session, repo)
                return PendingInputResult(response, PendingInputOutcome.COMPLETE)
            if kind in ("month_input", "zone_input") and session.browser:
                try:
                    with self._repository() as repo:
                        if kind == "month_input":
                            month = datetime.strptime(event.text.strip(), "%m.%Y").date()
                            if month.year == 9999 and month.month == 12:
                                raise ValueError
                            session.browser.select_month(month)
                        else:
                            repo.set_timezone(access, event.text.strip())
                            session.browser = ExpenseBrowser.open(repo.timezone(access), event.reply_address.channel)
                        response = self._report(session, repo)
                except FamilyAccessEnded:
                    raise
                except ValueError:
                    prompt = (_MONTH_PROMPT if kind == "month_input"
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
        if not text or (field != "insert" and len(text) > 256):
            raise ValueError
        if field == "date":
            purchase = replace(purchase, purchase_date=datetime.strptime(text, "%d.%m.%Y").date())
        elif field == "shop":
            purchase = replace(purchase, description=text)
        elif field == "total":
            purchase = replace(purchase, receipt_total=_cents(text))
        else:
            items = list(purchase.items)
            if field == "insert":
                name, amount = (part.strip() for part in text.split("|"))
                if not 0 < len(name) <= 256 or len(amount) > 256:
                    raise ValueError
                session.picker = _CategoryPicker(ExpenseItem(None, name, _cents(amount)), len(items),
                                                back=session.draft_screen)
                session.request = None
                session.edit_return_command = None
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
        try:
            if self._recognizer is None or cancelled():
                raise ExpenseRecognitionError
            with self._repository() as repo:
                categories = repo.categories(session.access)
            value = event.images[0].read_bytes() if event.images else event.text
            purchase = self._recognizer.recognize(value, today, categories)
            purchase.reconciled_items()
        except (ImageLoadError, ExpenseRecognitionError, FamilyAccessEnded, InvalidExpense):
            purchase = None
        finally:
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
            session.manual_available = True
            session.deadline = self._clock() + _TTL
            in_menu = session.address.channel == "vk"
            expenses = expenses_action(session.access.family_id)
            actions = (_action("Ввести пошагово", "manual " + session.token), expenses)
            if in_menu:
                actions = (actions[0], replace(expenses, scope=ActionScope.SCREEN), _MENU_HELP)
            response = _reply("Не удалось разобрать расход.\n\n"
                              "Выбери «Ввести пошагово» или открой «Расходы» → «Добавить расход», чтобы отправить его ещё раз.",
                              *actions)
            return session.screen(response, actions_in_menu=True) if in_menu else response
