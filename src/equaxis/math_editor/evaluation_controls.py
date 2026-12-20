"""Settings for the direct-input demonstration."""

from PySide6.QtCore import Signal
from PySide6.QtWidgets import QCheckBox, QComboBox, QFormLayout, QHBoxLayout, QPlainTextEdit, QSpinBox, QWidget

from equaxis.engine import CalculationSettings, DisplaySettings
from equaxis.engine.limits import DEFAULT_LIMITS


class EvaluationControls(QWidget):
    calculation_changed = Signal(object)
    display_changed = Signal(object)
    definitions_changed = Signal(str)

    def __init__(self, parent: QWidget | None = None):
        super().__init__(parent)
        display = DisplaySettings()
        self.precision = QSpinBox()
        self.precision.setRange(1, DEFAULT_LIMITS.max_precision)
        self.precision.setValue(CalculationSettings().precision)
        self.vector_limit = QSpinBox()
        self.vector_limit.setRange(1, 100000)
        self.vector_limit.setValue(CalculationSettings().max_vector_elements)
        self.vector_limit.setToolTip('Предел длины N×1 и 1×N; бюджет операций и тайм-аут сохраняются.')
        self.decimal_places = QSpinBox()
        self.decimal_places.setRange(0, DEFAULT_LIMITS.max_precision)
        self.decimal_places.setValue(display.decimal_places)
        self.number_format = QComboBox()
        for label, mode in (
            ("Авто", "auto"), ("Фиксированный", "fixed"), ("Научный", "scientific"),
            ("Инженерный", "engineering"), ("Точная дробь", "fraction"),
        ):
            self.number_format.addItem(label, mode)
        self.number_format.setCurrentIndex(self.number_format.findData(display.number_format))
        self.decimal_separator = QComboBox()
        self.decimal_separator.addItems([".", ","])
        self.decimal_separator.setCurrentText(display.decimal_separator)
        self.trim_zeros = QCheckBox("Убирать конечные нули")
        self.trim_zeros.setChecked(display.trim_zeros)
        self.compact_complex = QCheckBox("Компактные комплексные числа")
        self.compact_complex.setChecked(display.compact_complex)
        self.unit_mode = QComboBox()
        self.unit_mode.addItem('Производные единицы СИ', 'derived')
        self.unit_mode.addItem('Базовые единицы СИ', 'base')
        self.unit_mode.setToolTip('При отсутствии явно заданной или сохранённой предпочтительной единицы.')
        self.auto_prefixes = QCheckBox('Автоматические метрические приставки')
        self.auto_prefixes.setChecked(display.auto_prefixes)
        self.auto_prefixes.setToolTip('В режиме производных единиц, только для автоматически выбранной единицы; to() и явный выбор сохраняются.')
        self.unit_mode.currentIndexChanged.connect(lambda: self.auto_prefixes.setEnabled(self.unit_mode.currentData() == 'derived'))
        self.definitions = QPlainTextEdit()
        self.definitions.setPlaceholderText("U := 24\nR := 4.7\nf(x) := x^2")
        self.definitions.setFixedHeight(72)

        form = QFormLayout(self)
        form.setContentsMargins(0, 0, 0, 0)
        form.addRow("Точность", self.precision)
        form.addRow("Максимальная длина вектора", self.vector_limit)
        form.addRow("Знаки после разделителя", self.decimal_places)
        form.addRow("Формат", self.number_format)
        form.addRow("Десятичный разделитель", self.decimal_separator)
        toggles = QHBoxLayout()
        toggles.addWidget(self.trim_zeros)
        toggles.addWidget(self.compact_complex)
        toggles.addStretch()
        form.addRow(toggles)
        form.addRow('Автоматическое представление единиц', self.unit_mode)
        form.addRow(self.auto_prefixes)
        form.addRow("Предварительные определения", self.definitions)

        self.precision.valueChanged.connect(
            lambda precision: self.calculation_changed.emit(CalculationSettings(precision, self.vector_limit.value())),
        )
        self.vector_limit.valueChanged.connect(
            lambda count: self.calculation_changed.emit(CalculationSettings(self.precision.value(), count)))
        self.decimal_places.valueChanged.connect(self._emit_display)
        self.number_format.currentIndexChanged.connect(self._emit_display)
        self.decimal_separator.currentTextChanged.connect(self._emit_display)
        self.trim_zeros.toggled.connect(self._emit_display)
        self.compact_complex.toggled.connect(self._emit_display)
        self.unit_mode.currentIndexChanged.connect(self._emit_display)
        self.auto_prefixes.toggled.connect(self._emit_display)
        self.definitions.textChanged.connect(lambda: self.definitions_changed.emit(self.definitions.toPlainText()))

    def _emit_display(self) -> None:
        self.display_changed.emit(DisplaySettings(
            decimal_places=self.decimal_places.value(), trim_zeros=self.trim_zeros.isChecked(),
            decimal_separator=self.decimal_separator.currentText(), number_format=self.number_format.currentData(),
            compact_complex=self.compact_complex.isChecked(),
            unit_mode=self.unit_mode.currentData(), auto_prefixes=self.auto_prefixes.isChecked(),
        ))
