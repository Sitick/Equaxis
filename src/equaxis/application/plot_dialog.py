"""Edit variable sources and support explicit conversion of legacy plots."""

from dataclasses import replace

from PySide6.QtCore import QSignalBlocker, Qt
from PySide6.QtGui import QColor
from PySide6.QtWidgets import (
    QCheckBox, QComboBox, QDialog, QDialogButtonBox, QDoubleSpinBox, QFormLayout, QHBoxLayout,
    QHeaderView, QLabel, QLineEdit, QMenu, QPlainTextEdit, QPushButton, QSpinBox, QTabWidget, QTableWidget,
    QTableWidgetItem, QVBoxLayout, QWidget,
)
from sympy import Rational

from equaxis.engine import EngineError
from equaxis.engine.identifiers import GREEK_LOWER, GREEK_UPPER, GREEK_VARIANTS
from equaxis.engine.limits import DEFAULT_LIMITS
from equaxis.math_editor.catalog_dialog import CatalogDialog
from equaxis.math_editor.unit_catalog import catalog_registry, unit_catalog
from equaxis.qt_dialogs import parameter_buttons, select_color
from equaxis.units import DIMENSIONLESS, UnitKind, parse_unit
from equaxis.units.display import automatic_unit_source, base_unit_source
from equaxis.worksheet.plot import (
    MAX_CURVES, MAX_PLOT_LABEL_LENGTH, MAX_PLOT_POINTS, CurveSeries, CurveStyle, FunctionSeries, ParametricSeries,
    PlotAppearance, PlotAxisSettings, PlotCurve, SamplingRange, VariableSeries, VectorSeries, match_curves,
    migrate_vector_series, named_curves, sources_from_text,
)
from equaxis.worksheet.plot_calculation import parse_plot_expression, plot_parameter

from .source_dialog import SourceEditor


_HELP = {
    "vector": ("Имя вектора, список, диапазон или выражение, возвращающее вектор.\n"
               "X = x, Y = y   ·   X = 0..10, Y = [0,1,4,9,16,25,36,49,64,81,100]"),
    "function": "Пример выражения — sin(x) или f(x). Границы можно задать как -2*const(pi) и 2*const(pi).",
    "parametric": "Для эллипса задайте X = 5*cos(t), Y = 3*sin(t), параметр t и границы 0 и 2*const(pi).",
}


class PlotSourceEditor(SourceEditor):
    def __init__(self, source, name):
        super().__init__(source, name)
        self.setTabChangesFocus(True)
        self.setLineWrapMode(QPlainTextEdit.LineWrapMode.NoWrap)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.blockCountChanged.connect(self._fit_lines)
        self._fit_lines(self.blockCount())

    def _fit_lines(self, count):
        margins = self.document().documentMargin() + self.frameWidth()
        self.setFixedHeight(round(self.fontMetrics().lineSpacing() * min(count, 3) + 2 * margins + 2))

    def contextMenuEvent(self, event):
        menu = QMenu(self)
        menu.setPalette(self.palette())
        has_selection = self.textCursor().hasSelection()
        for label, callback, enabled in (
            ("Отменить ввод", self.undo, self.document().isUndoAvailable()),
            ("Повторить ввод", self.redo, self.document().isRedoAvailable()),
            ("Вырезать", self.cut, has_selection), ("Копировать", self.copy, has_selection),
            ("Вставить", self.paste, self.canPaste()), ("Выделить всё", self.selectAll, not self.document().isEmpty()),
        ):
            menu.addAction(label, callback).setEnabled(enabled)
        greek = menu.addMenu("Греческие буквы")
        for name, letters in (("Строчные", GREEK_LOWER), ("Прописные", GREEK_UPPER), ("Варианты", GREEK_VARIANTS)):
            group = greek.addMenu(name)
            for letter in letters:
                group.addAction(letter, lambda checked=False, value=letter: self.insertPlainText(value))
        menu.exec(event.globalPos())
        menu.deleteLater()


def _choices(items):
    control = QComboBox()
    for label, value in items:
        control.addItem(label, value)
    return control


def _curve_pair(curve):
    return curve.x_variable, curve.y_variable


def _opacity_percent(intensity):
    if intensity in (0, 255):
        return intensity * 100 // 255
    return max(1, min(99, round(intensity * 100 / 255)))


def _opacity_intensity(percent, original):
    return original if percent == _opacity_percent(original) else round(percent * 255 / 100)


class AxisControls:
    def __init__(self, title, settings, form):
        self.title = title
        self.scale = _choices((("Линейный", "linear"), ("Логарифмический (10)", "log")))
        self.scale.setCurrentIndex(self.scale.findData(settings.scale))
        form.addRow(f"Масштаб {title}", self.scale)
        self.automatic = QCheckBox("Автоматический диапазон")
        form.addRow(f"Диапазон {title}", self.automatic)
        self.minimum, self.maximum = QLineEdit(), QLineEdit()
        limits = QHBoxLayout()
        for edit, caption in ((self.minimum, "Минимум"), (self.maximum, "Максимум")):
            edit.setAccessibleName(f"{caption} {title}")
            edit.setPlaceholderText(caption)
            limits.addWidget(edit)
        form.addRow(limits)
        self.automatic.toggled.connect(self._enable_limits)
        self.set_range(settings.minimum, settings.maximum)
        self._enable_limits(self.automatic.isChecked())

    def _enable_limits(self, automatic):
        self.minimum.setEnabled(not automatic)
        self.maximum.setEnabled(not automatic)

    def set_range(self, minimum, maximum):
        self.automatic.setChecked(minimum is None)
        for edit, value in ((self.minimum, minimum), (self.maximum, maximum)):
            edit.setText("" if value is None else str(value))

    def value(self):
        try:
            bounds = (None, None)
            if not self.automatic.isChecked():
                bounds = tuple(float(edit.text().strip().replace(",", ".")) for edit in (self.minimum, self.maximum))
        except ValueError as error:
            raise ValueError(f"{self.title}: введите числовые границы диапазона") from error
        try:
            return PlotAxisSettings(self.scale.currentData(), *bounds)
        except ValueError as error:
            raise ValueError(f"{self.title}: {error}") from error


class PlotDialog(QDialog):
    def __init__(self, parent, region, *, converting=False):
        super().__init__(parent)
        self.setAttribute(Qt.WidgetAttribute.WA_WindowPropagation)
        self.setWindowTitle("Перевод старого графика" if converting else "Параметры графика")
        self.region = region
        self._single_compat = isinstance(region.series, VariableSeries) and not converting
        initial = region.series
        if isinstance(initial, VariableSeries):
            initial = named_curves(initial, region.id)
        if converting:
            initial = CurveSeries((PlotCurve("x", "y", id=region.id),))
        self._curves = initial.curves
        self._quick_reference = initial.curves
        self._units = {"x_unit": initial.x_unit, "y_unit": initial.y_unit}
        self._quick_valid = not converting
        self._table_valid = True
        layout = QVBoxLayout(self)
        self.tabs = QTabWidget()
        layout.addWidget(self.tabs)
        form, axes_form, appearance_form = (self._tab(title) for title in ("Кривые", "Оси", "Оформление"))
        if converting:
            help_text = QLabel("Задайте формулы на листе выше графика, затем укажите имена переменных. "
                               "После применения они заменят старые источники и параметры семплирования.")
            help_text.setWordWrap(True)
            form.addRow(help_text)
        self.sources = {}
        self.labels = {}
        for field, caption, placeholder in (
            ("x_variable", "Переменные X", "x или x1; x2"), ("y_variable", "Переменные Y", "y1; y2; y3"),
        ):
            editor = QLineEdit()
            editor.setMaxLength(MAX_CURVES * (DEFAULT_LIMITS.max_expression_length + 2))
            editor.setAccessibleName(caption)
            editor.setPlaceholderText(placeholder)
            self.sources[field] = editor
            form.addRow(caption, editor)

        self.table = QTableWidget(0, 4)
        self.table.setHorizontalHeaderLabels(("№", "Переменная X", "Переменная Y", "Название кривой"))
        self.table.setSelectionBehavior(QTableWidget.SelectionBehavior.SelectRows)
        self.table.setSelectionMode(QTableWidget.SelectionMode.SingleSelection)
        self.table.verticalHeader().hide()
        self.table.horizontalHeader().setSectionResizeMode(0, QHeaderView.ResizeMode.ResizeToContents)
        for column in range(1, 4):
            self.table.horizontalHeader().setSectionResizeMode(column, QHeaderView.ResizeMode.Stretch)
        self.table.setMinimumHeight(126)
        form.addRow(self.table)
        tools = QHBoxLayout()
        self.add_curve = QPushButton("Добавить")
        self.remove_curve = QPushButton("Удалить")
        self.move_up = QPushButton("Выше")
        self.move_down = QPushButton("Ниже")
        for button, callback in (
            (self.add_curve, self._append), (self.remove_curve, self._remove),
            (self.move_up, lambda: self._move(-1)), (self.move_down, lambda: self._move(1)),
        ):
            tools.addWidget(button)
            button.clicked.connect(callback)
        form.addRow(tools)
        self._curve_style_controls(form)
        self.legend = QCheckBox("Показывать легенду")
        self.legend.setChecked(initial.legend)
        form.addRow(self.legend)
        self.table.cellChanged.connect(self._edit_cell)
        self.table.currentCellChanged.connect(self._actions)
        for field, caption in (("title", "Заголовок"), ("x_label", "Подпись оси X"), ("y_label", "Подпись оси Y")):
            editor = QLineEdit(getattr(region, field))
            editor.setAccessibleName(caption)
            self.labels[field] = editor
            (appearance_form if field == "title" else axes_form).addRow(caption, editor)
        self.unit_buttons = {}
        self.axis_controls = {}
        self._preserved_axes = {key: getattr(region, f"{key[0]}_axis") for key in ("x_unit", "y_unit")}
        for key, title in (("x_unit", "Единица оси X"), ("y_unit", "Единица оси Y")):
            button = QPushButton(self._units[key] or "Автоматически")
            button.setAccessibleName(title)
            button.clicked.connect(lambda checked=False, axis=key: self._choose_unit(axis))
            self.unit_buttons[key] = button
            axes_form.addRow(title, button)
            axis = key[0]
            self.axis_controls[key] = AxisControls(axis.upper(), getattr(region, f"{axis}_axis"), axes_form)
        self.reset_axes = QPushButton("Сбросить диапазоны осей")
        self.reset_axes.clicked.connect(self._reset_ranges)
        axes_form.addRow(self.reset_axes)
        self._appearance_controls(appearance_form)
        self.status = QLabel()
        self.status.setTextFormat(Qt.TextFormat.PlainText)
        self.status.setWordWrap(True)
        self.status.hide()
        layout.addWidget(self.status)
        self.buttons = parameter_buttons()
        self.apply = self.buttons.button(QDialogButtonBox.StandardButton.Ok)
        self.buttons.accepted.connect(self.accept)
        self.buttons.rejected.connect(self.reject)
        layout.addWidget(self.buttons)
        self.setMinimumWidth(520)
        self.sources["x_variable"].setFocus()
        self._value = region
        self._fill_table(0)
        if not converting:
            self._show_sources()
        for editor in self.sources.values():
            editor.textChanged.connect(self._quick_edit)
        self._actions()

    def _set_status(self, message):
        self.status.setText(message)
        self.status.setVisible(bool(message))

    def _tab(self, title):
        page = QWidget()
        self.tabs.addTab(page, title)
        return QFormLayout(page)

    def _curve_style_controls(self, form):
        self.curve_style = QWidget()
        rows = QFormLayout(self.curve_style)
        rows.setContentsMargins(0, 0, 0, 0)
        self.line = _choices((("Сплошная", "solid"), ("Штриховая", "dash"), ("Точечная", "dot"),
                              ("Штрихпунктирная", "dash_dot")))
        self.marker = _choices((("Без маркеров", "none"), ("Круг", "circle"), ("Квадрат", "square"),
                                ("Треугольник", "triangle"), ("Крест", "cross")))
        self.width = QDoubleSpinBox()
        self.width.setRange(0.5, 5)
        self.width.setSingleStep(0.5)
        self.marker_size = QDoubleSpinBox()
        self.marker_size.setRange(1, 30)
        self.width.setAccessibleName("Толщина линии")
        self.marker_size.setAccessibleName("Размер маркеров")
        for title, key, size_key, combo, size in (
            ("Линия", "line", "width", self.line, self.width),
            ("Маркеры", "marker", "marker_size", self.marker, self.marker_size),
        ):
            row = QHBoxLayout()
            row.addWidget(combo, 1)
            row.addWidget(size)
            rows.addRow(title, row)
            combo.currentIndexChanged.connect(lambda index, field=key, control=combo:
                                              self._update_style(**{field: control.itemData(index)}))
            size.valueChanged.connect(lambda value, field=size_key: self._update_style(**{field: value}))
        colors = QHBoxLayout()
        self.color = QPushButton()
        self.color.clicked.connect(self._pick_color)
        automatic = QPushButton("Автоматический цвет")
        automatic.clicked.connect(lambda: self._update_style(color=None))
        colors.addWidget(self.color)
        colors.addWidget(automatic)
        rows.addRow("Цвет", colors)
        form.addRow(self.curve_style)

    def _appearance_controls(self, form):
        appearance = self.region.appearance
        self.antialias = _choices((("Из настроек приложения", None), ("Включено", True), ("Выключено", False)))
        self.antialias.setCurrentIndex(self.antialias.findData(appearance.antialias))
        form.addRow("Сглаживание", self.antialias)
        self.grid = []
        for title, visible, intensity in (
            ("Основная сетка", appearance.major_grid, appearance.major_intensity),
            ("Дополнительная сетка", appearance.minor_grid, appearance.minor_intensity),
        ):
            check, spin = QCheckBox("Показывать"), QSpinBox()
            check.setChecked(visible)
            opacity_label = QLabel("Непрозрачность, %")
            opacity_label.setBuddy(spin)
            spin.setAccessibleName(f"{title} · Непрозрачность, %")
            spin.setRange(0, 100)
            spin.setSuffix(" %")
            spin.setValue(_opacity_percent(intensity))
            opacity_help = "0% — полностью прозрачная сетка\n100% — полностью непрозрачная сетка"
            spin.setToolTip(opacity_help)
            opacity_label.setToolTip(opacity_help)
            spin.setEnabled(visible)
            check.toggled.connect(spin.setEnabled)
            row = QHBoxLayout()
            row.addWidget(check)
            row.addWidget(opacity_label)
            row.addWidget(spin)
            form.addRow(title, row)
            self.grid.append((check, spin))

    def _reset_ranges(self):
        for axis in self.axis_controls.values():
            axis.set_range(None, None)

    def _show_style(self, style):
        with QSignalBlocker(self.line), QSignalBlocker(self.marker), QSignalBlocker(self.width), QSignalBlocker(self.marker_size):
            self.line.setCurrentIndex(self.line.findData(style.line))
            self.marker.setCurrentIndex(self.marker.findData(style.marker))
            self.width.setValue(style.width)
            self.marker_size.setValue(style.marker_size)
        self.color.setText(style.color or "Выбрать цвет…")
        self.marker_size.setEnabled(style.marker != "none")

    def _pick_color(self):
        style = self._curves[self.table.currentRow()].style
        chosen = select_color(QColor(style.color or "#1e59a7"), self, "Цвет кривой")
        if chosen.isValid():
            self._update_style(color=chosen.name())

    def _update_style(self, **changes):
        row = self.table.currentRow()
        curve = self._curves[row]
        style = replace(curve.style, **changes)
        self._curves = (*self._curves[:row], replace(curve, style=style), *self._curves[row + 1:])
        self._quick_reference = self._curves
        self.color.setText(style.color or "Выбрать цвет…")
        self.marker_size.setEnabled(style.marker != "none")

    def _actions(self):
        row = self.table.currentRow()
        valid = self._quick_valid and self._table_valid
        self.table.setEnabled(self._quick_valid)
        self.add_curve.setEnabled(valid and len(self._curves) < MAX_CURVES)
        self.remove_curve.setEnabled(valid and row >= 0 and len(self._curves) > 1)
        self.move_up.setEnabled(valid and row > 0)
        self.move_down.setEnabled(valid and 0 <= row < len(self._curves) - 1)
        self.curve_style.setEnabled(valid and row >= 0)
        if row >= 0:
            self._show_style(self._curves[row].style)

    def _fill_table(self, current):
        with QSignalBlocker(self.table):
            self.table.setRowCount(len(self._curves))
            for row, curve in enumerate(self._curves):
                for column, value in enumerate((str(row + 1), curve.x_variable, curve.y_variable, curve.label)):
                    item = QTableWidgetItem(value)
                    if column == 0:
                        item.setFlags(item.flags() & ~Qt.ItemFlag.ItemIsEditable)
                    self.table.setItem(row, column, item)
            self.table.setCurrentCell(current, 1)
        self._actions()

    def _show_sources(self):
        shared_x = len({curve.x_variable for curve in self._curves}) == 1
        for name, editor in self.sources.items():
            values = [getattr(curve, name) for curve in self._curves]
            compress = (name == "x_variable" or not shared_x) and len(set(values)) == 1
            with QSignalBlocker(editor):
                editor.setText(values[0] if compress else "; ".join(values))

    def _quick_edit(self):
        try:
            pairs = sources_from_text(*(editor.text() for editor in self.sources.values()))
        except ValueError as error:
            self._quick_valid = False
            self._set_status(str(error))
            self._actions()
            return False
        self._quick_valid = True
        current_pairs = tuple(map(_curve_pair, self._curves))
        if pairs != current_pairs or not self._table_valid:
            selected = self.table.currentRow()
            identifier = self._curves[selected].id if selected >= 0 else None
            # Editing X and Y successively can restore exact pairs that temporarily disappeared.
            previous = {curve.id: curve for curve in self._curves}
            restored = set(pairs) - set(current_pairs)
            for curve in self._quick_reference:
                active = previous.get(curve.id)
                if _curve_pair(curve) in restored and (active is None or _curve_pair(active) not in pairs):
                    previous[curve.id] = curve
            self._curves = match_curves(tuple(previous.values()), pairs)
            row = next((index for index, curve in enumerate(self._curves) if curve.id == identifier),
                       max(0, min(selected, len(pairs) - 1)))
            self._table_valid = True
            self._fill_table(row)
        else:
            self._actions()
        self._set_status("")
        return True

    def _replace_curves(self, curves, row):
        self._curves = curves
        self._quick_reference = curves
        self._fill_table(row)
        self._show_sources()
        self._set_status("")

    def _edit_cell(self, _row, column):
        if column == 0:
            return
        try:
            curves = tuple(replace(curve, **{key: self.table.item(index, col).text()
                                            for col, key in enumerate(("x_variable", "y_variable", "label"), 1)})
                           for index, curve in enumerate(self._curves))
        except ValueError as error:
            self._table_valid = False
            self._set_status(str(error))
            self._actions()
            return
        self._table_valid = True
        self._curves = curves
        self._quick_reference = curves
        with QSignalBlocker(self.table):
            for index, curve in enumerate(curves):
                self.table.item(index, 1).setText(curve.x_variable)
                self.table.item(index, 2).setText(curve.y_variable)
        self._show_sources()
        self._set_status("")
        self._actions()

    def _append(self):
        source = self._curves[max(0, self.table.currentRow())]
        self._replace_curves((*self._curves, PlotCurve(source.x_variable, source.y_variable)), len(self._curves))

    def _remove(self):
        row = self.table.currentRow()
        remaining = self._curves[:row] + self._curves[row + 1:]
        self._replace_curves(remaining, min(row, len(remaining) - 1))

    def _move(self, step):
        row = self.table.currentRow()
        curves = list(self._curves)
        curves[row], curves[row + step] = curves[row + step], curves[row]
        self._replace_curves(tuple(curves), row + step)

    def _choose_unit(self, key):
        parent = self.parentWidget()
        while parent is not None and not hasattr(parent, "calculation"):
            parent = parent.parentWidget()
        record = parent.calculation.controller.results.get(self.region.id) if parent is not None else None
        dimension, kind, automatic, displayed = None, None, None, ""
        plot = record.plot_data if record is not None else None
        if (isinstance(self.region.series, CurveSeries) and plot is not None and plot.axes is not None
                and tuple(map(_curve_pair, self._curves)) == tuple(map(_curve_pair, self.region.series.curves))):
            axis = plot.axes[key == "y_unit"]
            dimension, kind, displayed = axis.dimension, axis.kind, axis.unit
            if kind is UnitKind.ANGLE:
                automatic = "rad"
            elif dimension != DIMENSIONLESS:
                automatic = automatic_unit_source(dimension)
        custom = record.catalog if record is not None else ()
        current = self._units[key] or displayed
        recent = parent.recent_result_units if parent is not None else ()
        favorites = parent.favorite_units if parent is not None else ()
        entries = tuple(entry for entry in unit_catalog(custom, dimension=dimension, kind=kind,
                                                       current=current, preferred=recent, favorites=favorites)
                        if entry.kind in (UnitKind.LINEAR, UnitKind.ANGLE)
                        and (entry.dimension != DIMENSIONLESS or entry.kind is UnitKind.ANGLE))
        base_source = base_unit_source(dimension, kind) if dimension is not None and displayed else None
        dialog = CatalogDialog(self, self.unit_buttons[key].accessibleName(), entries,
                               result_source=current, base_source=base_source)

        def choose(source):
            if source == self._units[key]:
                return
            controls = self.axis_controls[key]
            if not controls.automatic.isChecked():
                try:
                    old_source, new_source = self._units[key] or automatic, source or automatic
                    registry = catalog_registry(custom, for_range=True)
                    if old_source is None or new_source is None:
                        explicit = parse_unit(old_source or new_source, registry=registry)
                        automatic_source = ("rad" if explicit.kind is UnitKind.ANGLE
                                            else automatic_unit_source(explicit.dimension))
                        old_source, new_source = old_source or automatic_source, new_source or automatic_source
                    old, new = (parse_unit(name, registry=registry) for name in (old_source, new_source))
                    if (old.dimension, old.kind) != (new.dimension, new.kind):
                        raise ValueError("Для переноса диапазона требуются совместимые единицы")
                    axis = controls.value()
                    bounds = tuple(float(Rational(str(bound)) * old.scale / new.scale)
                                   for bound in (axis.minimum, axis.maximum))
                    converted = PlotAxisSettings(axis.scale, *bounds)
                except (ValueError, EngineError, OverflowError) as error:
                    detail = error.diagnostic.message if isinstance(error, EngineError) else str(error)
                    self._set_status(f"Диапазон {key[0].upper()}: {detail}")
                    return
                controls.set_range(converted.minimum, converted.maximum)
                if axis == self._preserved_axes[key]:
                    self._preserved_axes[key] = converted
            if parent is not None:
                parent.remember_result_unit(self._units[key])
                parent.remember_result_unit(source)
            self._units[key] = source
            self.unit_buttons[key].setText(source or "Автоматически")
            if self._quick_valid and self._table_valid:
                self._set_status("")

        dialog.chosen.connect(choose)
        dialog.reset_requested.connect(lambda: choose(None))
        dialog.base_requested.connect(lambda: choose(base_source))
        if parent is not None:
            dialog.favorite_requested.connect(parent.add_favorite)
        dialog.exec()
        dialog.deleteLater()

    def accept(self):
        if not self._table_valid or not self._quick_edit():
            return
        try:
            series = CurveSeries(self._curves, **self._units, legend=self.legend.isChecked())
            if (self._single_compat and len(self._curves) == 1 and self._curves[0].id == self.region.id
                    and not self._curves[0].label
                    and self._curves[0].style == CurveStyle() and series.legend and not any(self._units.values())):
                series = VariableSeries(self._curves[0].x_variable, self._curves[0].y_variable)
            (major, major_level), (minor, minor_level) = self.grid
            appearance = PlotAppearance(self.antialias.currentData(), major.isChecked(), minor.isChecked(),
                                        _opacity_intensity(major_level.value(), self.region.appearance.major_intensity),
                                        _opacity_intensity(minor_level.value(), self.region.appearance.minor_intensity))
            x_axis = self.axis_controls["x_unit"].value()
            y_axis = self.axis_controls["y_unit"].value()
            state = self.region.view_state
            state = replace(state, x=state.x if x_axis == self._preserved_axes["x_unit"] else None,
                            y=state.y if y_axis == self._preserved_axes["y_unit"] else None)
            self._value = replace(self.region, series=series, x_axis=x_axis, y_axis=y_axis,
                                  view_state=state, appearance=appearance,
                                  **{name: field.text() for name, field in self.labels.items()})
        except ValueError as error:
            self._set_status(str(error))
            return
        super().accept()

    def value(self):
        return self._value


class LegacyPlotDialog(QDialog):
    def __init__(self, parent, region):
        super().__init__(parent)
        self.setAttribute(Qt.WidgetAttribute.WA_WindowPropagation)
        self.region = region
        self.setWindowTitle("Параметры графика · старый формат")
        self.form = QFormLayout(self)
        convert = QPushButton("Перевести на переменные…")
        convert.clicked.connect(self._convert)
        self.form.addRow(convert)
        self._converted = None
        self.mode = QComboBox()
        self.mode.setAccessibleName("Режим")
        for name, label in (("vector", "Векторы"), ("function", "Функция"), ("parametric", "Параметрический")):
            self.mode.addItem(label, name)
        self.form.addRow("Режим", self.mode)
        self.help = QLabel()
        self.help.setTextFormat(Qt.TextFormat.PlainText)
        self.help.setWordWrap(True)
        self.form.addRow(self.help)

        self.pages = {}
        self.sources = {}
        self.counts = {}
        original = region.series
        for mode, source in (
            ("vector", original if isinstance(original, VectorSeries) else VectorSeries()),
            ("function", original if isinstance(original, FunctionSeries) else FunctionSeries()),
            ("parametric", original if isinstance(original, ParametricSeries) else ParametricSeries()),
        ):
            self._add_mode(mode, source)
        self.x_source = self.sources["vector"]["x_source"]
        self.y_source = self.sources["vector"]["y_source"]

        self.labels = {}
        for field, caption in (("title", "Заголовок"), ("x_label", "Подпись оси X"), ("y_label", "Подпись оси Y")):
            editor = QLineEdit(getattr(region, field))
            editor.setAccessibleName(caption)
            editor.textChanged.connect(self._validate_length)
            self.form.addRow(caption, editor)
            self.labels[field] = editor
        self.escapes = QLabel(r"Специальные символы источника показаны как \r, \u2028, \u2029 и \\.")
        self.form.addRow(self.escapes)
        self.status = QLabel()
        self.status.setTextFormat(Qt.TextFormat.PlainText)
        self.status.setWordWrap(True)
        self.form.addRow(self.status)
        self.buttons = parameter_buttons()
        self.apply = self.buttons.button(QDialogButtonBox.StandardButton.Ok)
        self.buttons.accepted.connect(self.accept)
        self.buttons.rejected.connect(self.reject)
        self.form.addRow(self.buttons)
        initial = "vector" if isinstance(original, VectorSeries) else "function" if isinstance(original, FunctionSeries) else "parametric"
        self.mode.setCurrentIndex(self.mode.findData(initial))
        self.mode.currentIndexChanged.connect(self._show_mode)
        self.setMinimumWidth(420)
        self._show_mode()
        next(iter(self.sources[initial].values())).setFocus()

    def _add_mode(self, mode, series):
        page = QWidget(self)
        fields = QFormLayout(page)
        fields.setContentsMargins(0, 0, 0, 0)
        self.sources[mode] = {}
        self.pages[mode] = page
        self.form.addRow(page)

        def add(model, field, caption, placeholder):
            editor = PlotSourceEditor(getattr(model, field), caption)
            editor.setPlaceholderText(placeholder)
            editor.setToolTip(_HELP[mode] + "\nГреческие буквы доступны в контекстном меню поля.")
            editor.textChanged.connect(self._validate_length)
            fields.addRow(caption, editor)
            self.sources[mode][field] = editor

        if isinstance(series, FunctionSeries):
            add(series, "expression", "Выражение", "sin(x)")
        else:
            vector = isinstance(series, VectorSeries)
            add(series, "x_source", "Выражение X", "x или 0..10" if vector else "5*cos(t)")
            add(series, "y_source", "Выражение Y", "y или [0,1,4,…]" if vector else "3*sin(t)")
        if not isinstance(series, VectorSeries):
            add(series.sampling, "parameter", "Аргумент" if mode == "function" else "Параметр", "x" if mode == "function" else "t")
            add(series.sampling, "start", "Начало", "-10" if mode == "function" else "0")
            add(series.sampling, "stop", "Конец", "10" if mode == "function" else "2*const(pi)")
            count = QSpinBox()
            count.setAccessibleName("Количество точек")
            count.setToolTip("Равномерная сетка с обеими границами. Действуют пределы длины вектора и бюджета листа.")
            count.setRange(2, MAX_PLOT_POINTS)
            count.setValue(series.sampling.count)
            count.valueChanged.connect(self._validate_length)
            fields.addRow("Количество точек", count)
            self.counts[mode] = count

    def _show_mode(self):
        mode = self.mode.currentData()
        for key, page in self.pages.items():
            self.form.setRowVisible(page, key == mode)
        self.help.setText(_HELP[mode])
        self.form.setRowVisible(self.escapes, any(editor.escaped for editor in self.sources[mode].values()))
        self._validate_length()
        self.adjustSize()

    def _validate_length(self):
        editors = self.sources[self.mode.currentData()].values()
        message = ""
        if any(len(editor.source()) > DEFAULT_LIMITS.max_expression_length for editor in editors):
            message = "Исходное выражение превышает допустимую длину."
        elif any(len(editor.text()) > MAX_PLOT_LABEL_LENGTH for editor in self.labels.values()):
            message = "Подпись графика слишком длинная."
        self._set_status(message)
        self.apply.setEnabled(not message)

    def _set_status(self, message):
        self.status.setText(message)
        self.form.setRowVisible(self.status, bool(message))

    def accept(self):
        if not self.apply.isEnabled():
            return
        for key, editor in self.sources[self.mode.currentData()].items():
            try:
                if key == "parameter":
                    plot_parameter(editor.source())
                else:
                    parse_plot_expression(editor.source(), limits=DEFAULT_LIMITS)
            except EngineError as error:
                diagnostic = error.diagnostic
                location = "" if diagnostic.span is None else f", строка {diagnostic.span.line}, позиция {diagnostic.span.column}"
                self._set_status(f"{editor.accessibleName()}{location}. {diagnostic.message}")
                editor.setFocus()
                return
        super().accept()

    def value(self):
        if self._converted is not None:
            return self._converted
        mode = self.mode.currentData()
        values = {field: editor.source() for field, editor in self.sources[mode].items()}
        changes = {field: editor.text() for field, editor in self.labels.items()}
        if mode == "vector":
            series = migrate_vector_series(VectorSeries(**values))
        else:
            sampling = SamplingRange(
                values.pop("parameter"), values.pop("start"), values.pop("stop"), self.counts[mode].value(),
            )
            cls = FunctionSeries if mode == "function" else ParametricSeries
            series = cls(**values, sampling=sampling)
        return replace(self.region, series=series, **changes)

    def _convert(self):
        labels = {name: field.text() for name, field in self.labels.items()}
        try:
            original = replace(self.region, **labels)
        except ValueError as error:
            self._set_status(str(error))
            return
        dialog = PlotDialog(self, original, converting=True)
        try:
            if dialog.exec() == QDialog.DialogCode.Accepted:
                self._converted = dialog.value()
                super().accept()
        finally:
            dialog.deleteLater()
