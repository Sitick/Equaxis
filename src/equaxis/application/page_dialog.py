"""Page settings and a preview that uses the same physical geometry as the sheet."""

from PySide6.QtCore import QPointF, QRectF, Qt
from PySide6.QtGui import QPainter, QPalette, QPen
from PySide6.QtWidgets import (QComboBox, QDialog, QDialogButtonBox, QDoubleSpinBox,
                               QFormLayout, QHBoxLayout, QLabel, QPushButton, QVBoxLayout, QWidget)

from equaxis.qt_dialogs import parameter_buttons
from equaxis.worksheet.pages import (MAX_PAPER_MM, MIN_PAPER_MM, PAPER_SIZES,
                                    PageIndex, PageMargins, PageSettings, work_rect)
from equaxis.worksheet.regions import Position
from equaxis.worksheet.settings import MAX_COORDINATE_MM


class PagePreview(QWidget):
    def __init__(self, parent):
        super().__init__(parent)
        self.setMinimumSize(180, 225)
        self.setAccessibleName("Предварительный просмотр страницы")
        self.size_mm = (210, 297)
        self.settings: PageSettings | None = None

    def paintEvent(self, event):
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        width, height = self.size_mm
        scale = min((self.width() - 24) / width, (self.height() - 24) / height)
        paper = QRectF(0, 0, width * scale, height * scale)
        paper.moveCenter(QPointF(self.rect().center()))
        palette = self.palette()
        painter.setPen(QPen(palette.color(QPalette.ColorRole.Highlight), 2))
        painter.setBrush(palette.brush(QPalette.ColorRole.Base))
        painter.drawRect(paper)
        if self.settings is not None:
            work = work_rect(self.settings, PageIndex(0, 0))
            origin = self.settings.origin
            painter.setPen(QPen(palette.color(QPalette.ColorRole.Text), 1, Qt.PenStyle.DashLine))
            painter.setBrush(Qt.BrushStyle.NoBrush)
            painter.drawRect(QRectF(paper.x() + (work.left - origin.x_mm) * scale,
                                    paper.y() + (work.top - origin.y_mm) * scale,
                                    (work.right - work.left) * scale, (work.bottom - work.top) * scale))
        painter.end()


class PageDialog(QDialog):
    def __init__(self, parent, settings: PageSettings):
        super().__init__(parent)
        self.setWindowTitle("Параметры страницы")
        self.paper = QComboBox()
        for name in PAPER_SIZES:
            self.paper.addItem(name, name)
        self.paper.addItem("Пользовательский", "custom")
        self.paper.setCurrentIndex(self.paper.findData(settings.paper))
        self.orientation = QComboBox()
        self.orientation.addItem("Книжная", "portrait")
        self.orientation.addItem("Альбомная", "landscape")
        self.orientation.setCurrentIndex(self.orientation.findData(settings.orientation))
        self._paper = settings.paper
        self._orientation = settings.orientation
        self._custom = (settings.width_mm, settings.height_mm) if settings.paper == "custom" else PAPER_SIZES["A4"]
        width, height = settings.size_mm
        self.width_mm = self._spin(MIN_PAPER_MM, MAX_PAPER_MM, width)
        self.height_mm = self._spin(MIN_PAPER_MM, MAX_PAPER_MM, height)
        form = QFormLayout()
        for label, control in (("Формат", self.paper), ("Ориентация", self.orientation),
                               ("Ширина", self.width_mm), ("Высота", self.height_mm)):
            form.addRow(label, control)
        self.margins = {}
        for side, label in (("top", "Верхнее поле"), ("bottom", "Нижнее поле"),
                            ("left", "Левое поле"), ("right", "Правое поле")):
            control = self._spin(0, MAX_PAPER_MM, getattr(settings.margins, side))
            self.margins[side] = control
            form.addRow(label, control)
        apply_all = QPushButton("Верхнее поле для всех сторон")
        apply_all.clicked.connect(self._apply_all)
        form.addRow(apply_all)
        self.origin_x = self._spin(-MAX_COORDINATE_MM, MAX_COORDINATE_MM, settings.origin.x_mm)
        self.origin_y = self._spin(-MAX_COORDINATE_MM, MAX_COORDINATE_MM, settings.origin.y_mm)
        form.addRow("Начало сетки X", self.origin_x)
        form.addRow("Начало сетки Y", self.origin_y)
        self.preview = PagePreview(self)
        body = QHBoxLayout()
        body.addLayout(form)
        body.addWidget(self.preview, 1)
        layout = QVBoxLayout(self)
        layout.addLayout(body)
        self.error = QLabel()
        self.error.setWordWrap(True)
        layout.addWidget(self.error)
        self.buttons = parameter_buttons()
        self.buttons.accepted.connect(self._accept_valid)
        self.buttons.rejected.connect(self.reject)
        layout.addWidget(self.buttons)
        self.paper.currentIndexChanged.connect(self._dimensions_changed)
        self.orientation.currentIndexChanged.connect(self._dimensions_changed)
        # Opening and accepting the dialog must preserve unchanged values even
        # if they have more decimals than the spin box shows.
        self._original_mm = {self.width_mm: width, self.height_mm: height,
                             self.origin_x: settings.origin.x_mm, self.origin_y: settings.origin.y_mm}
        self._original_mm.update({control: getattr(settings.margins, side) for side, control in self.margins.items()})
        for control in self._original_mm:
            control.valueChanged.connect(lambda _, spin=control: self._discard_exact(spin))
        self._dimensions_changed()

    @staticmethod
    def _spin(low, high, value):
        spin = QDoubleSpinBox()
        spin.setRange(low, high)
        spin.setDecimals(6)
        spin.setSuffix(" мм")
        spin.setValue(value)
        return spin

    def _number(self, spin):
        return self._original_mm.get(spin, spin.value())

    def _discard_exact(self, control):
        self._original_mm.pop(control, None)
        self._refresh()

    def _dimensions_changed(self):
        if self._paper == "custom":
            size = (self._number(self.width_mm), self._number(self.height_mm))
            self._custom = size[::-1] if self._orientation == "landscape" else size
        self._paper = self.paper.currentData()
        self._orientation = self.orientation.currentData()
        width, height = self._custom if self._paper == "custom" else PAPER_SIZES[self._paper]
        if self._orientation == "landscape":
            width, height = height, width
        for spin, value in ((self.width_mm, width), (self.height_mm, height)):
            spin.setEnabled(self._paper == "custom")
            spin.setValue(value)
            self._original_mm[spin] = value
        self._refresh()

    def _apply_all(self):
        value = self._number(self.margins["top"])
        for side in ("left", "right", "bottom"):
            spin = self.margins[side]
            spin.setValue(value)
            self._original_mm[spin] = value
        self._refresh()

    def value(self) -> PageSettings:
        size = (self._number(self.width_mm), self._number(self.height_mm))
        if self.orientation.currentData() == "landscape":
            size = size[::-1]
        return PageSettings(self.paper.currentData(), *size, self.orientation.currentData(),
                            PageMargins(**{side: self._number(spin) for side, spin in self.margins.items()}),
                            Position(self._number(self.origin_x), self._number(self.origin_y)))

    def _refresh(self):
        self.preview.size_mm = (self._number(self.width_mm), self._number(self.height_mm))
        try:
            self.preview.settings = self.value()
            message = ""
        except ValueError as error:
            self.preview.settings = None
            message = str(error)
        self.error.setText(message)
        self.error.setVisible(bool(message))
        self.buttons.button(QDialogButtonBox.StandardButton.Ok).setEnabled(not message)
        self.preview.update()

    def _accept_valid(self):
        self._refresh()
        if self.preview.settings is not None:
            self.accept()
