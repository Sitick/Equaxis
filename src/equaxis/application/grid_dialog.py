"""Validated grid appearance with reversible live preview."""

from dataclasses import replace

from PySide6.QtCore import Signal
from PySide6.QtGui import QColor
from PySide6.QtWidgets import (
    QComboBox, QDialog, QDialogButtonBox, QDoubleSpinBox, QFormLayout,
    QLabel, QLineEdit, QPushButton,
)

from equaxis.qt_dialogs import parameter_buttons, select_color
from equaxis.worksheet.settings import GridSettings, MIN_GRID_STEP_MM, MAX_GRID_STEP_MM


class GridDialog(QDialog):
    preview = Signal(object)

    def __init__(self, settings: GridSettings, parent=None) -> None:
        super().__init__(parent)
        if parent is not None:
            self.setPalette(parent.palette())
        self.setWindowTitle("Настройки сетки")
        self.original = settings
        self.grid = settings
        self.step = QLineEdit(str(settings.step_mm))
        self.step.setAccessibleName("Шаг сетки в миллиметрах")
        self.style = QComboBox()
        self.style.addItem("Линии", "lines")
        self.style.addItem("Точки", "dots")
        self.style.setCurrentIndex(self.style.findData(settings.style))
        self.color = QLineEdit(settings.color or "")
        self.color.setPlaceholderText("Цвет темы или #RRGGBB")
        self.choose_color = QPushButton("Выбрать цвет…")
        self.opacity = QDoubleSpinBox()
        self.opacity.setRange(0, 100)
        self.opacity.setDecimals(1)
        self.opacity.setSuffix(" %")
        self.opacity.setValue(settings.opacity * 100)
        self.issue = QLabel()
        self.issue.setWordWrap(True)
        self.buttons = parameter_buttons()
        form = QFormLayout(self)
        form.addRow("Шаг, мм", self.step)
        form.addRow(QLabel(f"Допустимо {MIN_GRID_STEP_MM:g}–{MAX_GRID_STEP_MM:g} мм; дробные значения разрешены."))
        form.addRow("Тип", self.style)
        form.addRow("Цвет", self.color)
        form.addRow(self.choose_color)
        form.addRow("Непрозрачность", self.opacity)
        form.addRow(self.issue)
        form.addRow(self.buttons)
        self.step.textChanged.connect(self._preview)
        self.color.textChanged.connect(self._preview)
        self.style.currentIndexChanged.connect(self._preview)
        self.opacity.valueChanged.connect(self._preview)
        self.choose_color.clicked.connect(self._choose_color)
        self.buttons.accepted.connect(self.accept)
        self.buttons.rejected.connect(self.reject)

    def _preview(self) -> None:
        try:
            grid = replace(self.original, step_mm=float(self.step.text().strip().replace(",", ".")),
                           style=self.style.currentData(), color=self.color.text().strip() or None,
                           opacity=self.opacity.value() / 100)
        except ValueError:
            self.issue.setText("Проверьте шаг сетки и цвет (#RRGGBB или пустое поле для цвета темы).")
            self.buttons.button(QDialogButtonBox.StandardButton.Ok).setEnabled(False)
            return
        self.buttons.button(QDialogButtonBox.StandardButton.Ok).setEnabled(True)
        self.issue.clear()
        self.grid = grid
        self.preview.emit(grid)

    def accept(self) -> None:
        self._preview()
        if self.buttons.button(QDialogButtonBox.StandardButton.Ok).isEnabled():
            super().accept()

    def _choose_color(self) -> None:
        color = select_color(QColor(self.color.text() or "#808080"), self, "Цвет сетки")
        if color.isValid():
            self.color.setText(color.name())
