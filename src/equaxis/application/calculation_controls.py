"""Small native dialogs for worksheet precision and per-region display preferences."""

from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import (
    QCheckBox, QComboBox, QDialog, QDoubleSpinBox, QFormLayout, QGroupBox, QHBoxLayout,
    QLabel, QSpinBox, QPushButton,
)

from equaxis.engine import CalculationSettings, ComputationMode, DisplaySettings
from equaxis.engine.limits import DEFAULT_LIMITS
from equaxis.engine.settings import BUDGET_MULTIPLIERS, DOCUMENT_OPERATIONS, FORMULA_OPERATIONS
from equaxis.qt_dialogs import parameter_buttons
from equaxis.worksheet.settings import DEFAULT_DEBOUNCE_MS, MAX_DEBOUNCE_MS
from .calculation_preferences import CalculationPreferences


MODE_LABELS = {
    ComputationMode.EXACT: "Точный",
    ComputationMode.HYBRID: "Гибридный",
    ComputationMode.FAST: "Быстрый",
}
_MODE_DESCRIPTIONS = {
    ComputationMode.EXACT: "Сохраняет точные и символьные значения.",
    ComputationMode.HYBRID: "Сохраняет точные скалярные вычисления и численно вычисляет поддерживаемые поэлементные функции.",
    ComputationMode.FAST: "Численно вычисляет поддерживаемые скалярные и поэлементные операции. Промежуточные значения могут терять точность.",
}


def computation_mode_combo():
    combo = QComboBox()
    combo.setAccessibleName("Режим вычислений")
    for mode, label in MODE_LABELS.items():
        combo.addItem(label, mode.value)
        combo.setItemData(combo.count() - 1, _MODE_DESCRIPTIONS[mode], Qt.ItemDataRole.ToolTipRole)
    return combo


def _add_budget(form, label, base, current, description):
    combo = QComboBox()
    combo.setAccessibleName(label)
    combo.setToolTip(
        f"{description} Бюджет измеряется в условных операциях. Ограничение времени действует отдельно. "
        "Увеличение бюджета может повысить нагрузку. Бюджеты формулы и документа настраиваются независимо."
    )
    for multiplier in BUDGET_MULTIPLIERS:
        combo.addItem(f"×{multiplier}", multiplier)
    operations = QLabel()

    def update_operations():
        count = f"{base * combo.currentData():,}".replace(",", "\u00a0")
        operations.setText(f"{count} операций")

    combo.setCurrentIndex(combo.findData(current))
    combo.currentIndexChanged.connect(update_operations)
    update_operations()
    row = QHBoxLayout()
    row.addWidget(combo)
    row.addWidget(operations)
    row.addStretch()
    form.addRow(label, row)
    return combo


class CalculationDialog(QDialog):
    defaults_requested = Signal(object)

    def __init__(self, parent, document, debounce_ms=DEFAULT_DEBOUNCE_MS, *, acceleration_allowed=True):
        super().__init__(parent)
        self.setWindowTitle("Вычисление листа")
        self.precision = QSpinBox()
        self.precision.setRange(1, DEFAULT_LIMITS.max_precision)
        self.precision.setValue(document.calculation.precision)
        self.vector_limit = QSpinBox()
        self.vector_limit.setRange(1, 100000)
        self.vector_limit.setValue(document.calculation.max_vector_elements)
        self.vector_limit.setToolTip('Для N×1 и 1×N. Бюджеты операций и времени остаются в силе.')
        self.row_height = QDoubleSpinBox()
        self.row_height.setDecimals(3)
        self.row_height.setRange(0.001, 2_000_000)
        self.row_height.setSuffix(" мм")
        self.row_height.setValue(document.row_height_mm)
        self.row_height.setToolTip("Логические строки не зависят от сетки. Изменение требует пересчёта.")
        form = QFormLayout(self)
        self.mode = computation_mode_combo()
        self.preferred_mode = document.calculation.mode
        if acceleration_allowed:
            self.mode.setCurrentIndex(self.mode.findData(self.preferred_mode.value))
            self.mode.currentIndexChanged.connect(self._mode_changed)
            self._mode_changed()
        else:
            self.mode.setEnabled(False)
            self._update_mode_tooltip()
        form.addRow("Режим вычислений", self.mode)
        form.addRow("Вычислительная точность", self.precision)
        form.addRow("Максимальная длина вектора", self.vector_limit)
        limits_group = QGroupBox("Вычислительные ограничения")
        budgets = QFormLayout(limits_group)
        self.formula_budget = _add_budget(
            budgets, "Бюджет одной формулы", FORMULA_OPERATIONS, document.calculation.formula_budget_multiplier,
            "Ограничивает сложность вычисления одной формулы вместе с её вложенными вызовами.",
        )
        self.document_budget = _add_budget(
            budgets, "Бюджет документа", DOCUMENT_OPERATIONS, document.calculation.document_budget_multiplier,
            "Ограничивает суммарную стоимость математических формул за один проход по листу.",
        )
        form.addRow(limits_group)
        form.addRow("Высота логической полосы", self.row_height)
        self.debounce = QSpinBox()
        self.debounce.setRange(0, MAX_DEBOUNCE_MS)
        self.debounce.setSuffix(' мс')
        self.debounce.setValue(debounce_ms)
        self.debounce.setToolTip('0 — без искусственной задержки. Очередь и защита от устаревших ответов сохраняются. F9 не зависит от задержки.')
        self.defaults_button = QPushButton("Восстановить заводские настройки")
        self.defaults_button.clicked.connect(self._restore_defaults)
        self.save_defaults_button = QPushButton("Сохранить для новых документов")
        self.save_defaults_button.clicked.connect(lambda: self.defaults_requested.emit(self.value()))
        self.defaults_status = QLabel()
        self.defaults_status.hide()
        form.addRow('Задержка автоматического пересчёта', self.debounce)
        form.addRow(self.defaults_button)
        form.addRow(self.save_defaults_button)
        form.addRow(self.defaults_status)
        buttons = parameter_buttons()
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        form.addRow(buttons)

    def _restore_defaults(self):
        defaults = CalculationPreferences()
        self.preferred_mode = defaults.calculation.mode
        self.mode.setCurrentIndex(self.mode.findData(self.preferred_mode.value))
        self._update_mode_tooltip()
        self.precision.setValue(defaults.calculation.precision)
        self.vector_limit.setValue(defaults.calculation.max_vector_elements)
        self.formula_budget.setCurrentIndex(self.formula_budget.findData(defaults.calculation.formula_budget_multiplier))
        self.document_budget.setCurrentIndex(self.document_budget.findData(defaults.calculation.document_budget_multiplier))
        self.row_height.setValue(defaults.row_height_mm)
        self.debounce.setValue(defaults.debounce_ms)

    def value(self) -> CalculationPreferences:
        calculation = CalculationSettings(
            self.precision.value(), self.vector_limit.value(), self.preferred_mode,
            formula_budget_multiplier=self.formula_budget.currentData(),
            document_budget_multiplier=self.document_budget.currentData(),
        )
        return CalculationPreferences(calculation, self.row_height.value(), self.debounce.value())

    def show_defaults_saved(self, saved: bool) -> None:
        self.defaults_status.setText("Сохранено для новых документов" if saved else "Не удалось сохранить настройки")
        self.defaults_status.show()

    def _mode_changed(self):
        self.preferred_mode = ComputationMode(self.mode.currentData())
        self._update_mode_tooltip()

    def _update_mode_tooltip(self):
        if self.mode.isEnabled():
            self.mode.setToolTip(_MODE_DESCRIPTIONS[self.preferred_mode])
        else:
            self.mode.setToolTip(f"Ускорение отключено в настройках приложения. Предпочтение листа: {MODE_LABELS[self.preferred_mode]}.")


class ResultDisplayDialog(QDialog):
    def __init__(self, parent, display):
        super().__init__(parent)
        self.setWindowTitle("Представление результата области")
        self.number_format = QComboBox()
        for label, value in (("Авто", "auto"), ("Фиксированный", "fixed"), ("Научный", "scientific"),
                             ("Инженерный", "engineering"), ("Точная дробь", "fraction")):
            self.number_format.addItem(label, value)
        self.number_format.setCurrentIndex(self.number_format.findData(display.number_format))
        self.decimal_places = QSpinBox()
        self.decimal_places.setRange(0, DEFAULT_LIMITS.max_precision)
        self.decimal_places.setValue(display.decimal_places)
        self.trim_zeros = QCheckBox("Убирать конечные нули")
        self.trim_zeros.setChecked(display.trim_zeros)
        self.compact = QCheckBox("Компактные комплексные числа")
        self.compact.setChecked(display.compact_complex)
        self.separator = QComboBox()
        self.separator.addItems([".", ","])
        self.separator.setCurrentText(display.decimal_separator)
        form = QFormLayout(self)
        form.addRow("Формат", self.number_format)
        form.addRow("Знаки после разделителя", self.decimal_places)
        form.addRow("Разделитель", self.separator)
        form.addRow(self.trim_zeros)
        form.addRow(self.compact)
        self.unit_mode = QComboBox()
        self.unit_mode.addItem('Производные единицы СИ', 'derived')
        self.unit_mode.addItem('Базовые единицы СИ', 'base')
        self.unit_mode.setCurrentIndex(self.unit_mode.findData(display.unit_mode))
        self.unit_mode.setToolTip('Используется при отсутствии явно заданной или сохранённой предпочтительной единицы.')
        self.auto_prefixes = QCheckBox('Автоматические метрические приставки')
        self.auto_prefixes.setChecked(display.auto_prefixes)
        self.auto_prefixes.setToolTip('В режиме производных единиц, только для автоматически выбранной единицы. Явные единицы и to() сохраняются.')
        self.auto_prefixes.setEnabled(display.unit_mode == 'derived')
        self.unit_mode.currentIndexChanged.connect(lambda: self.auto_prefixes.setEnabled(self.unit_mode.currentData() == 'derived'))
        form.addRow('Автоматическое представление единиц', self.unit_mode)
        form.addRow(self.auto_prefixes)
        buttons = parameter_buttons()
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        form.addRow(buttons)

    def value(self):
        return DisplaySettings(self.decimal_places.value(), self.trim_zeros.isChecked(), self.separator.currentText(),
                               self.number_format.currentData(), self.compact.isChecked(),
                               self.unit_mode.currentData(), self.auto_prefixes.isChecked())
