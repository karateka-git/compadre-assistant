"""Навигация от семейной сводки до строк одной покупки."""

from dataclasses import dataclass, field, replace
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

from ..domain.expense_reports import ExpensePeriod, ProductSelection, ReportPage
from ..domain.expenses import ExpenseAccess, ExpenseLineRef, ExpenseRepository
from ..domain.expense_categories import ExpenseCategory, category_label
from .expense_chart import render_chart
from .expense_receipt import day_label, item_details, money, receipt_header, receipt_pages
from compadre_assistant.core.presentation.incoming.action_contracts import ActionPurpose
from compadre_assistant.core.presentation.incoming.ports import ReplyAction, IncomingResponse
from compadre_assistant.core.presentation.message_content import text_content


_MONTH_TITLES = ("январь", "февраль", "март", "апрель", "май", "июнь",
                 "июль", "август", "сентябрь", "октябрь", "ноябрь", "декабрь")
_CHART_PAGE_SIZE = 20  # Ограничивает высоту одного PNG при большом семейном каталоге.


@dataclass(frozen=True, slots=True)
class ReportScreen:
    """Узел навигации с выбранными фильтрами и номером страницы."""

    kind: str
    page: int = 0
    category: int | None = 0
    product: ProductSelection | None = None
    purchase: int | None = None
    title: str = ""
    all_time: bool = False  # Результаты поиска и покупки найденного товара охватывают все даты.
    selected_category: ExpenseCategory | None = None
    line: ExpenseLineRef | None = None


@dataclass(frozen=True, slots=True)
class ExpenseTarget:
    """Сохраняет сессию, версию и предметную цель показанного действия."""

    session: str
    revision: int | str | None = None
    screen: ReportScreen | None = None
    draft_revision: int | None = None
    category_id: int | None = None


@dataclass(slots=True)
class ExpenseBrowser:
    """Хранит выбранный месяц и путь открытых экранов исходного чата."""

    month: date
    size: int
    stack: list[ReportScreen] = field(default_factory=lambda: [ReportScreen("home")])
    revision: int = 0

    @classmethod
    def open(cls, zone: str, channel: str) -> "ExpenseBrowser":
        """Открывает текущий месяц семьи с учётом бюджета кнопок канала."""
        today = datetime.now(ZoneInfo(zone)).date()
        return cls(today.replace(day=1), 4 if channel == "vk" else 5)

    @property
    def period(self) -> ExpensePeriod:
        """Возвращает выбранный календарный месяц."""
        last = self.month.replace(day=28) + timedelta(days=4)
        return ExpensePeriod(self.month, last.replace(day=1))

    def select_month(self, month: date) -> None:
        """Открывает меню истории за выбранный месяц."""
        self.month = month.replace(day=1)
        self.stack = [ReportScreen("home"), ReportScreen("history menu")]

    def navigate(self, target: ReportScreen) -> None:
        """Меняет страницу внутри экрана или переходит между уровнями."""
        if target.kind == "back":
            if len(self.stack) > 1:
                self.stack.pop()
        elif target.kind == self.stack[-1].kind:
            self.stack[-1] = target
        else:
            self.stack.append(target)

    def find(self, repo: ExpenseRepository, access: ExpenseAccess, query: str) -> None:
        """Ищет по всей истории и открывает покупки единственного товара либо список совпадений."""
        found = repo.search(access, None, query, 0, 1)
        if found.count == 1:
            item = found.rows[0]
            self.navigate(ReportScreen("history", product=ProductSelection(item.id), title=item.name, all_time=True))
        else:
            self.navigate(ReportScreen("results", title=query, all_time=True))

    def render(
        self, repo: ExpenseRepository, access: ExpenseAccess, token: str, *, in_menu: bool = False,
    ) -> IncomingResponse:
        """Формирует отчёт за период экрана и привязывает действия к его снимку.

        Args:
            repo: Хранилище отчётов и покупок семьи.
            access: Доступ действующего участника семьи.
            token: Идентификатор открытого раздела расходов.
            in_menu: Действия текущей карточки показаны в нижнем меню VK.

        Returns:
            Текст отчёта и действия для показанного экрана.
        """
        self.revision += 1
        screen = self.stack[-1]
        heading = f"{_MONTH_TITLES[self.month.month - 1]} {self.month.year}"
        actions: list[ReplyAction] = []

        def button(label: str, target: ReportScreen, row: int, *, suffix: str = "",
                   number: int | None = None) -> None:
            operation = target.kind
            if target.kind == screen.kind and target.page != screen.page:
                operation = f"page {target.page + 1}"
            elif number is not None:
                operation = f"{operation} {number}"
            cmd = f"/family_expenses {operation}"
            if in_menu and len(label + suffix) > 40:
                label = label[:39 - len(suffix)].rstrip() + "…"
            actions.append(ReplyAction((label + suffix)[:40], cmd, row=row,
                                       purpose=ActionPurpose.SELECTION if number is not None else ActionPurpose.ACTION,
                                       action_target=ExpenseTarget(token, self.revision, target)))

        def pages(last: int, row: int) -> str:
            previous, following = ("Ранее", "Далее") if in_menu else ("← Ранее", "Далее →")
            for delta, label in ((-1, previous), (1, following)):
                page = screen.page + delta
                if 0 <= page < last:
                    button(label, replace(screen, page=page), row)
            return f"Страница {screen.page + 1} из {last}"

        start = screen.page * self.size
        if screen.kind in ("home", "chart"):
            summary = repo.summary(access, self.period)
            lines = [f"Расходы семьи · {heading}"]
            categories = summary.categories
            if screen.kind == "chart":
                last = max(1, (len(categories) + _CHART_PAGE_SIZE - 1) // _CHART_PAGE_SIZE)
                if screen.page >= last:
                    screen = self.stack[-1] = replace(screen, page=last - 1)
                start = screen.page * _CHART_PAGE_SIZE
                categories = categories[start:start + _CHART_PAGE_SIZE]
            rows = [(category_label(item.name) if item.id is not None else item.name, item.amount)
                    for item in categories]
            if rows:
                lines.extend((f"Всего {money(summary.total)}", ""))
                lines.extend(f"{name} — {money(amount)}" for name, amount in rows)
            else:
                lines.extend(("", "За этот месяц расходов пока нет."))
            if screen.kind == "chart":
                png = None
                if rows:
                    try:
                        chart_heading = heading if last == 1 else f"{heading} · {screen.page + 1}/{last}"
                        png = render_chart(
                            chart_heading, money(summary.total),
                            [(name, amount, money(amount)) for name, amount in rows],
                            minimum=min(0, summary.categories[-1].amount),
                            maximum=max(0, summary.categories[0].amount),
                        )
                    except OSError:
                        lines.append("Не удалось построить изображение.")
                if last > 1:
                    lines.extend(("", pages(last, 0)))
                button("По категориям", ReportScreen("by-category"), 1)
                button("Назад", ReportScreen("back"), 2)
                return IncomingResponse(text_content("\n".join(lines)), suggested_actions=tuple(actions), png_image=png)
            button("Добавить расход", ReportScreen("add"), 0)
            button("История", ReportScreen("history menu"), 1)
            button("Категории", ReportScreen("categories"), 1)
            button("Назад", ReportScreen("family"), 2)
            return IncomingResponse(text_content("\n".join(lines)), suggested_actions=tuple(actions))

        if screen.kind == "history menu":
            button("Список", ReportScreen("history"), 0)
            button("Диаграмма", ReportScreen("chart"), 0)
            button("Сменить месяц", ReportScreen("period"), 1)
            button("Найти товар", ReportScreen("search"), 1)
            button("Часовой пояс семьи", ReportScreen("timezone"), 2)
            button("Назад", ReportScreen("back"), 3)
            return IncomingResponse(text_content(f"История · {heading}"), suggested_actions=tuple(actions))

        if screen.kind in ("categories", "category hidden"):
            hidden = screen.kind == "category hidden"
            catalog = repo.categories(access, hidden=hidden)
            last = max(1, (len(catalog) + self.size - 1) // self.size)
            if screen.page >= last:
                screen = self.stack[-1] = replace(screen, page=last - 1)
                start = screen.page * self.size
            lines = ["Скрытые категории" if hidden else "Категории семьи", ""]
            if not catalog:
                lines.append("Скрытых категорий пока нет.")
            for index, category in enumerate(catalog[start:start + self.size], start + 1):
                label = f"{index}. {category.label}"
                lines.append(label)
                button(label, ReportScreen("category", selected_category=category), index - start - 1,
                       number=index)
            row = len(actions)
            if last > 1:
                lines.extend(("", pages(last, row)))
                row += 1
            if not hidden:
                button("Создать категорию", ReportScreen("category create"), row)
                button("Скрытые", ReportScreen("category hidden"), row)
                row += int(in_menu)
            button("Назад", ReportScreen("back"), row)
        elif screen.kind == "category":
            category = screen.selected_category
            lines = [category.label]
            if category.is_fallback:
                lines.extend(("", "Бот выбирает эту категорию, если не может определить другую."))
            else:
                lines.append("Скрыта из списка для новых трат." if category.hidden else "Доступна для новых трат.")
                button("Переименовать", ReportScreen("category rename", selected_category=category), 0)
                change = "category restore" if category.hidden else "category hide"
                button("Вернуть" if category.hidden else "Скрыть", ReportScreen(change, selected_category=category), 1)
            button("Назад", ReportScreen("back"), 2 if actions else 0)
        elif screen.kind == "period":
            lines = ["Период отчёта", f"Сейчас выбран {heading}."]
            lines.append("Выбери текущий, предыдущий или другой месяц.")
            for row, (text, kind) in enumerate((("Текущий месяц", "month current"), ("Предыдущий месяц", "month previous"),
                                                ("Другой месяц", "month"))):
                button(text, ReportScreen(kind), row)
            button("Назад", ReportScreen("back"), 3)
        elif screen.kind == "timezone":
            lines = ["Часовой пояс семьи", repo.timezone(access), "",
                     "Этот пояс действует для всех участников семьи."]
            button("Изменить пояс", ReportScreen("timezone set"), 0)
            button("Назад", ReportScreen("back"), 1)
        elif screen.kind in ("receipt items", "receipt item"):
            if screen.kind == "receipt items":
                card = repo.card(access, screen.purchase)
                items = [item for item in card.items if item.saved_line is not None] if card else []
                lines = ["Выбери позицию для смены категории.", ""]
                for row, item in enumerate(items[start:start + self.size]):
                    label = f"{item.saved_line.position}. {item.product or 'Без детализации'}"
                    lines.append(f"{label} — {money(item.amount)} · {category_label(item.category)}")
                    button(label, ReportScreen("receipt item", line=item.saved_line, title=label), row,
                           number=item.saved_line.position)
                count = len(items)
            else:
                categories = repo.categories(access)
                lines = [screen.title, "", "Выбери новую категорию."]
                for row, category in enumerate(categories[start:start + self.size]):
                    label = f"{start + row + 1}. {category.label}"
                    lines.append(label)
                    button(label, ReportScreen("receipt category", line=screen.line, selected_category=category), row,
                           number=start + row + 1)
                count = len(categories)
            last = max(1, (count + self.size - 1) // self.size)
            if screen.page >= last:
                self.stack[-1] = replace(screen, page=last - 1)
                return self.render(repo, access, token, in_menu=in_menu)
            row = len(actions)
            if last > 1:
                lines.extend(("", pages(last, row)))
                row += 1
            button("Назад", ReportScreen("back"), row)
        elif screen.kind == "receipt":
            card = repo.card(access, screen.purchase)
            if card is None:
                lines = ["Покупка недоступна."]
            else:
                # Разницу до итога уже показывает шапка. Строка без товара внутри
                # известной категории остаётся частью этой категории.
                groups = {}
                for item in card.items:
                    if item.category is not None:
                        groups.setdefault(item.category, []).append(item)
                totals = {name: sum(item.amount for item in items) for name, items in groups.items()}
                header = receipt_header(card.description or "Покупка", card.purchase_date,
                                        sum(totals.values()), card.receipt_total, "Всего")
                rows = []
                for category, items in groups.items():
                    group = f"{category_label(category)} — {money(totals[category])}"
                    for item in items:
                        body = [f"  {item.product or 'Без детализации'} — {money(item.amount)}"]
                        body.extend(f"  {detail}" for detail in item_details(item, show_category=False))
                        rows.append((group, "\n".join(body)))
                card_pages = receipt_pages(header, rows)
                if screen.page >= len(card_pages):
                    screen = self.stack[-1] = replace(screen, page=len(card_pages) - 1)
                lines = [card_pages[screen.page]]
                if len(card_pages) > 1:
                    lines.extend(("", pages(len(card_pages), 0)))
            row = int(bool(actions))
            if card and any(item.saved_line is not None for item in card.items):
                button("Изменить категорию", ReportScreen("receipt items", purchase=card.id), row)
            button("Назад", ReportScreen("back"), row)
        else:
            total_label = "Всего"
            if screen.kind == "by-category":
                summary = repo.summary(access, self.period)
                results = ReportPage(summary.categories[start:start + self.size], len(summary.categories), summary.total)
                title = "Категории"
            elif screen.kind == "products":
                results = repo.products(access, self.period, screen.category, start, self.size)
                title = screen.title
                if screen.category is not None:
                    catalog = repo.categories(access)
                    category = next((c for c in catalog if c.id == screen.category), None)
                    if category is None:
                        category = next((c for c in repo.categories(access, hidden=True) if c.id == screen.category), None)
                    if category:
                        title = category.label
                total_label = "В категории"
            elif screen.kind == "results":
                results = repo.search(access, None, screen.title, start, self.size)
                title = f"Поиск «{screen.title}»"
                total_label = "По найденным товарам"
            else:
                period = None if screen.all_time else self.period
                results = repo.history(access, period, start, self.size, screen.product)
                title = screen.title or "История покупок"
                if screen.product is not None:
                    total_label = "По этой позиции"
            last = max(1, (results.count + self.size - 1) // self.size)
            if screen.page >= last:
                self.stack[-1] = replace(screen, page=last - 1)
                return self.render(repo, access, token, in_menu=in_menu)
            lines = [f"{title} · {'за всё время' if screen.all_time else heading}"]
            if results.count:
                lines.extend((f"{total_label} {money(results.total)}", ""))
            for index, item in enumerate(results.rows):
                name = item.name
                if screen.kind == "by-category":
                    if item.id is not None:
                        name = category_label(name)
                    target = ReportScreen("products", category=item.id, title=name)
                elif screen.kind in ("products", "results"):
                    target = ReportScreen("history", product=ProductSelection(item.id, screen.category),
                                          title=item.name, all_time=screen.all_time)
                else:
                    target = ReportScreen("receipt", purchase=item.id)
                prefix = day = ""
                if item.purchase_date:
                    date_format = "%d.%m.%Y " if screen.all_time else "%d.%m "
                    prefix = item.purchase_date.strftime(date_format)
                    year = f" {item.purchase_date.year}" if screen.all_time else ""
                    day = f"{day_label(item.purchase_date)}{year} · "
                number = start + index + 1
                lines.append(f"{number}. {day}{name} — {money(item.amount)}")
                button(f"{number}. {prefix}{name}", target, index, suffix=f" · {money(item.amount)}",
                       number=number)
            if not results.count:
                empty = "За этот месяц покупок нет."
                if screen.all_time:
                    empty = ("В истории трат семьи нет товаров с таким названием."
                             if screen.kind == "results" else "В истории трат семьи нет покупок этого товара.")
                lines.extend(("", empty))
            nav = len(actions)
            if results.count > self.size:
                lines.extend(("", pages((results.count + self.size - 1) // self.size, nav)))
            button("Назад", ReportScreen("back"), nav + int(len(actions) > nav))
        return IncomingResponse(text_content("\n".join(lines)), suggested_actions=tuple(actions))
