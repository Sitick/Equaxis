"""Qt Widgets preview of the same print snapshot that is written to PDF."""

from collections import defaultdict

from PySide6.QtCore import QRectF, QSignalBlocker, Qt, Signal
from PySide6.QtGui import QColor, QPainter, QPalette, QPen
from PySide6.QtWidgets import (
    QCheckBox, QComboBox, QDialog, QHBoxLayout, QHeaderView, QLabel, QLineEdit, QPushButton,
    QScrollArea, QSpinBox, QStatusBar, QStyle, QTreeWidget, QTreeWidgetItem, QVBoxLayout, QWidget,
)

from equaxis.worksheet.calculation import ResultPhase
from equaxis.worksheet.geometry import DISPLAY_UNITS_PER_MM
from equaxis.worksheet.pages import parse_page_selection
from equaxis.worksheet.printing import PrintDocument, PrintPage


_PAGE_ROLE = Qt.ItemDataRole.UserRole


class _PageCanvas(QWidget):
    def __init__(self) -> None:
        super().__init__()
        self.setAccessibleName("Печатная страница")
        self.document: PrintDocument | None = None
        self.page: PrintPage | None = None
        self.scale = 1.0
        self.show_margins = False

    def paintEvent(self, event) -> None:
        if self.document is None or self.page is None:
            return
        with QPainter(self) as painter:
            painter.fillRect(event.rect(), QColor("white"))
            painter.scale(self.scale, self.scale)
            self.document.paint_page(painter, self.page.index)
            if self.show_margins:
                work = self.page.printable.relative_to(self.page.paper)
                painter.setPen(QPen(QColor("#777777"), 0, Qt.PenStyle.DashLine))
                painter.drawRect(QRectF(work.left, work.top, work.right - work.left, work.bottom - work.top))


class _PageScrollArea(QScrollArea):
    resized = Signal()

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        self.resized.emit()


class PrintPreviewDialog(QDialog):
    export_requested = Signal()
    print_requested = Signal()

    def __init__(self, snapshot: PrintDocument, parent: QWidget) -> None:
        super().__init__(parent)
        self.setWindowTitle("Предварительный просмотр")
        self.resize(960, 760)
        self.snapshot = snapshot
        self.selected_numbers: tuple[int, ...] | None = None

        layout = QVBoxLayout(self)
        navigation = QHBoxLayout()
        self.first = self._button("Первая", lambda: self.go_to_page(1))
        self.previous = self._button("Предыдущая", lambda: self.go_to_page(self.page_number.value() - 1))
        self.next = self._button("Следующая", lambda: self.go_to_page(self.page_number.value() + 1))
        self.last = self._button("Последняя", lambda: self.go_to_page(len(self.snapshot.printable_pages)))
        for button in (self.first, self.previous, self.next, self.last):
            navigation.addWidget(button)
        navigation.addWidget(QLabel("Страница"))
        self.page_number = QSpinBox()
        self.page_number.setAccessibleName("Номер страницы")
        self.page_number.setKeyboardTracking(False)
        self.page_number.valueChanged.connect(self._page_changed)
        navigation.addWidget(self.page_number)
        self.page_count = QLabel()
        navigation.addWidget(self.page_count)
        navigation.addStretch()
        self.zoom = QComboBox()
        self.zoom.setAccessibleName("Масштаб страницы")
        self.zoom.addItem("Страница целиком", "fit_page")
        self.zoom.addItem("По ширине", "fit_width")
        for percent in (25, 50, 75, 100, 125, 150, 200, 300, 400):
            self.zoom.addItem(f"{percent} %", percent)
        navigation.addWidget(self.zoom)
        layout.addLayout(navigation)

        paper_bar = QHBoxLayout()
        self.paper_format = QLabel()
        paper_bar.addWidget(self.paper_format)
        paper_bar.addStretch()
        self.show_margins = QCheckBox("Показать поля")
        self.show_margins.toggled.connect(self._show_fields)
        paper_bar.addWidget(self.show_margins)
        layout.addLayout(paper_bar)

        self.canvas = _PageCanvas()
        self.scroll = _PageScrollArea()
        self.scroll.setAlignment(Qt.AlignmentFlag.AlignHCenter | Qt.AlignmentFlag.AlignTop)
        self.scroll.viewport().setBackgroundRole(QPalette.ColorRole.Mid)
        self.scroll.viewport().setAutoFillBackground(True)
        self.scroll.setWidget(self.canvas)
        self.scroll.resized.connect(self._resize_page)
        self.zoom.currentIndexChanged.connect(self._resize_page)
        layout.addWidget(self.scroll, 1)
        self.empty = QLabel("Нет страниц с содержимым внутри печатных полей.")
        self.empty.setAlignment(Qt.AlignmentFlag.AlignCenter)
        layout.addWidget(self.empty, 1)

        self.diagnostics = QTreeWidget()
        self.diagnostics.setAccessibleName("Предупреждения печатного снимка")
        self.diagnostics.setHeaderLabels(("Страница", "Предупреждение"))
        self.diagnostics.setRootIsDecorated(False)
        self.diagnostics.setUniformRowHeights(True)
        self.diagnostics.header().setSectionResizeMode(0, QHeaderView.ResizeMode.ResizeToContents)
        self.diagnostics.itemClicked.connect(self._diagnostic_selected)
        self.diagnostics.itemActivated.connect(self._diagnostic_selected)
        layout.addWidget(self.diagnostics)

        export = QHBoxLayout()
        self.page_mode = QComboBox()
        self.page_mode.setAccessibleName("Выбор страниц")
        for label, mode in (("Все страницы", "all"), ("Текущая страница", "current"), ("Диапазон страниц", "range")):
            self.page_mode.addItem(label, mode)
        self.page_mode.currentIndexChanged.connect(self._update_output)
        export.addWidget(self.page_mode)
        self.page_range = QLineEdit()
        self.page_range.setAccessibleName("Диапазон страниц")
        self.page_range.setPlaceholderText("1-3,5,7-9")
        self.page_range.textChanged.connect(self._update_output)
        export.addWidget(self.page_range, 1)
        export.addStretch()
        self.export_button = self._button("Экспорт в PDF…", lambda: self.export_requested.emit())
        export.addWidget(self.export_button)
        self.print_button = self._button("Печать…", lambda: self.print_requested.emit())
        export.addWidget(self.print_button)
        export.addWidget(self._button("Закрыть", self.reject))
        layout.addLayout(export)
        self.export_hint = QLabel()
        self.export_hint.setWordWrap(True)
        layout.addWidget(self.export_hint)
        self.status = QStatusBar()
        self.status.setSizeGripEnabled(False)
        self.status.hide()
        self.status.messageChanged.connect(lambda message: self.status.setVisible(bool(message)))
        layout.addWidget(self.status)
        self.set_snapshot(snapshot)

    @staticmethod
    def _button(label, slot) -> QPushButton:
        button = QPushButton(label)
        button.setAutoDefault(False)
        button.clicked.connect(slot)
        return button

    def set_snapshot(self, snapshot: PrintDocument) -> None:
        previous = self.canvas.page
        self.snapshot = snapshot
        self.canvas.document = snapshot
        count = len(snapshot.printable_pages)
        number = min(max(self.page_number.value(), 1), count)
        if previous is not None:
            number = next((i for i, page in enumerate(snapshot.printable_pages, 1)
                           if page.index == previous.index), number)
        with QSignalBlocker(self.page_number):
            self.page_number.setRange(1 if count else 0, count)
            self.page_number.setValue(number)
        self.page_number.setEnabled(bool(count))
        self.zoom.setEnabled(bool(count))
        self.show_margins.setEnabled(bool(count))
        self.scroll.setVisible(bool(count))
        self.empty.setVisible(not count)
        self.page_count.setText(f"из {count}")
        settings = snapshot.settings
        width, height = (f"{value:g}".replace(".", ",") for value in settings.size_mm)
        paper = "Пользовательский формат" if settings.paper == "custom" else settings.paper
        orientation = "альбомная" if settings.orientation == "landscape" else "книжная"
        self.paper_format.setText(f"{paper} · {orientation} · {width} × {height} мм")
        self._show_diagnostics()
        self._page_changed()

    def go_to_page(self, number: int) -> None:
        self.page_number.setValue(number)

    def _page_changed(self) -> None:
        number, count = self.page_number.value(), len(self.snapshot.printable_pages)
        self.first.setEnabled(number > 1)
        self.previous.setEnabled(number > 1)
        self.next.setEnabled(number < count)
        self.last.setEnabled(number < count)
        self.canvas.page = self.snapshot.printable_pages[number - 1] if count else None
        self.scroll.horizontalScrollBar().setValue(0)
        self.scroll.verticalScrollBar().setValue(0)
        self._resize_page()
        self._update_output()

    def _resize_page(self) -> None:
        if self.canvas.page is None:
            return
        width, height = self.snapshot.settings.size_mm
        zoom = self.zoom.currentData()
        viewport = self.scroll.maximumViewportSize()
        available_width = max(1, viewport.width())
        available_height = max(1, viewport.height())
        if zoom == "fit_page":
            scale = min(available_width / width, available_height / height)
        elif zoom == "fit_width":
            if round(available_width * height / width) > available_height:
                available_width = max(1, available_width - self.scroll.style().pixelMetric(
                    QStyle.PixelMetric.PM_ScrollBarExtent, None, self.scroll
                ))
            scale = available_width / width
        else:
            scale = DISPLAY_UNITS_PER_MM * zoom / 100
        self.canvas.scale = scale
        self.canvas.setFixedSize(max(1, round(width * scale)), max(1, round(height * scale)))
        self.canvas.update()

    def _show_fields(self, visible: bool) -> None:
        self.canvas.show_margins = visible
        self.canvas.update()

    def _update_output(self) -> None:
        count = len(self.snapshot.printable_pages)
        mode = self.page_mode.currentData()
        self.page_mode.setEnabled(bool(count))
        self.page_range.setVisible(mode == "range" and bool(count))
        self.selected_numbers = None
        message = ""
        if count:
            if mode == "current":
                self.selected_numbers = (self.page_number.value(),)
            elif mode == "range":
                try:
                    self.selected_numbers = parse_page_selection(self.page_range.text(), count)
                except ValueError as error:
                    message = str(error)
        can_output = count > 0 and not message and not self.snapshot.requires_calculation
        if self.snapshot.requires_calculation:
            pending = "Дождитесь завершения вычислений или закройте просмотр и выполните пересчёт листа (F9)."
            message = f"{message}\n{pending}" if message else pending
        self.export_hint.setText(message)
        self.export_hint.setVisible(bool(message))
        self.export_button.setEnabled(can_output)
        self.print_button.setEnabled(can_output)

    def _show_diagnostics(self) -> None:
        self.diagnostics.clear()
        snapshot = self.snapshot
        page_numbers = {page.index: number for number, page in enumerate(snapshot.printable_pages, 1)}
        messages = defaultdict(dict)
        for issue in snapshot.issues:
            if issue.phase == ResultPhase.INCOMPLETE:
                message = "Незавершённая формула"
            elif issue.phase == ResultPhase.ERROR:
                message = "Ошибка вычисления или отображения"
            elif issue.phase == ResultPhase.SUCCESS and issue.diagnostic is not None:
                message = "Ошибка единицы результата"
            else:
                continue
            if issue.diagnostic is not None:
                message += f" · {issue.diagnostic.message}"
            messages[issue.region_id][message] = None
        for issue in snapshot.pending_issues:
            message = ("Вычисление выполняется" if issue.phase == ResultPhase.RUNNING
                       else "Нет актуального результата")
            messages[issue.region_id][message] = None

        if snapshot.calculation_diagnostic is not None:
            self._add_diagnostic(None, snapshot.calculation_diagnostic.message)
        for page in snapshot.pages:
            number = page_numbers.get(page.index)
            if number is None:
                self._add_diagnostic(None, f"Страница сетки {page.index.label} целиком обрезана полями.")
            problems = dict.fromkeys(message for region_id in page.region_ids for message in messages.get(region_id, ()))
            if any(issue.outside_margins for issue in page.clipping) and number is not None:
                problems["Содержимое за печатными полями обрезано."] = None
            if any(issue.crosses_page for issue in page.clipping):
                problems["Область пересекает границу бумаги."] = None
            for message in problems:
                if number is None:
                    message = f"Страница сетки {page.index.label} · {message}"
                self._add_diagnostic(number, message)
        count = self.diagnostics.topLevelItemCount()
        if count:
            row_height = self.diagnostics.sizeHintForRow(0)
            self.diagnostics.setFixedHeight(self.diagnostics.header().sizeHint().height()
                                            + min(count, 5) * row_height + 2 * self.diagnostics.frameWidth())
        self.diagnostics.setVisible(bool(count))

    def _add_diagnostic(self, number: int | None, message: str) -> None:
        item = QTreeWidgetItem(("—" if number is None else str(number), message))
        item.setData(0, _PAGE_ROLE, number)
        item.setToolTip(1, message)
        self.diagnostics.addTopLevelItem(item)

    def _diagnostic_selected(self, item: QTreeWidgetItem) -> None:
        if (number := item.data(0, _PAGE_ROLE)) is not None:
            self.go_to_page(number)
