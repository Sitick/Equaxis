"""Interactive harness for the native formula renderer."""

import sys
from dataclasses import dataclass
from importlib.metadata import PackageNotFoundError, version

from PySide6.QtCore import QTimer, Qt
from PySide6.QtGui import QAction, QCloseEvent, QFont, QPalette
from PySide6.QtWidgets import (
    QApplication, QCheckBox, QComboBox, QFormLayout, QHBoxLayout, QLabel, QLineEdit, QMenu, QPushButton,
    QScrollArea, QSpinBox, QStackedWidget, QToolButton, QVBoxLayout, QWidget,
)

from equaxis.application.constants_panel import constant_groups
from equaxis.engine import Diagnostic, EngineError, IsolatedStatus, parse, serialize
from equaxis.qt_dialogs import install_dialog_translations

from .catalog_dialog import CatalogDialog
from .editing import EditorState
from .editor_widget import EditorWidget
from .evaluation import EvaluationPhase, EvaluationView
from .evaluation_controls import EvaluationControls
from .evaluation_process import QtEvaluation
from .model import (
    Address, EMPTY, Editable, EditIssue, EditNode, Kind, Placeholder, call, delete_at, fill_at, fraction,
    from_ast, get_at, group, matrix, name, number, power, replace_at, root, square_root, to_ast,
)
from .selection import TextRange
from .structural import Command
from .unit_catalog import result_unit_kind, result_unit_source, unit_catalog
from .vectorization_ui import (
    VECTORIZATION, VECTORIZATION_WITH_GAPS, configure_vectorization_button, set_vectorization_icons,
)
from .widget import FormulaWidget


APP_NAME = "Equaxis"


MATRIX_EXAMPLES = (
    "[1,2,3]",
    "[[1,2,3]]",
    "[[1,2],[3,4]]",
    "[[1/3,sqrt(2)],[x^2+1,(a+b)/c]]",
    "A := [[1,2,3],[4,5,6],[7,8,9]]",
    "transpose([[1,2,3],[4,5,6]])",
    "det([[1,2],[3,4]])",
)
INDEX_EXAMPLES = (
    "A[0,1]",
    "A[i+1,j]",
    "A[0,1]^2",
    "(A+B)[0,1]",
    "A[0,1] := 100",
    "f(x)[0]",
)
UNIT_EXAMPLES = (
    "U := 24{V}", "R := 4.7{kohm}", "C := 220{uF}", "g := 9.81{m/s^2}",
    "cp := 4200{J/(kg*K)}", "L := (1/3){m}", "Z := (3+4*const(i)){ohm}",
    "T := -40{degC}", "alpha := 90{deg}", "unit mil := 0.001{inch}",
    "to(24{V}/4.7{kohm},{mA}) =", "to(-40{degC},{degF}) =",
    "to([1,2,3]{A},{mA}) =", "[[2{ohm},1],[1{ohm},-1]]",
)
EXAMPLES = (
    "f(x) := (x^2+1)/sqrt(x+2)",
    "a := 10",
    "напряжение := 24",
    "a + b * c",
    "a / b",
    "(a + b) / (c + d)",
    "a / (b / c)",
    "(a / b) / c",
    "x^2",
    "x^(a+b)",
    "2^3^2",
    "(2^3)^2",
    "-x^2",
    "(-x)^2",
    "sqrt(a^2+b^2)",
    "root(x+1, 3)",
    "1 / (1 + a/b)",
    "sin(x) + cos(x)",
    "(3!)!",
    "a >= b and not false",
    "a + b =",
    "2.31e-4 / 1.5",
    *MATRIX_EXAMPLES,
    *INDEX_EXAMPLES,
    *UNIT_EXAMPLES,
)


@dataclass(frozen=True)
class DraftExample:
    label: str
    expression: Editable
    address: Address
    name_slot: bool = False


MATRIX_DRAFT = DraftExample(
    "Незавершённая матрица 3×3",
    matrix(3, 3, (
        number("1"), fraction(number("1"), number("3")), EMPTY,
        square_root(number("2")), power(name("x"), number("2")), number("1e-"),
        EMPTY, call("sin", (name("x"),)), root(number("12"), number("3")),
    )),
    (2,),
)


DRAFT_EXAMPLES = (
    DraftExample("Пустая формула", EMPTY, ()),
    DraftExample("Пустая дробь", fraction(), (0,)),
    DraftExample("Дробь с числителем", fraction(number("1")), (1,)),
    DraftExample("Степень без показателя", power(name("x")), (1,)),
    DraftExample("Квадратный корень", square_root(), (0,)),
    DraftExample("Корень произвольной степени", root(name("x")), (1,)),
    DraftExample("Присваивание", EditNode(Kind.ASSIGNMENT, (name("a"), EMPTY)), (1,)),
    DraftExample("Вызов с пустым аргументом", call("f", (name("x"), EMPTY)), (2,)),
    DraftExample("Незавершённое число", number("1e-"), ()),
    DraftExample("Вложенная дробь", fraction(name("a"), group(fraction(EMPTY, name("c")))), (1, 0, 0)),
    DraftExample("Вложенная степень", power(name("x"), power(EMPTY, number("2"))), (1, 0)),
    DraftExample("Определение функции", EditNode(Kind.DEFINITION, (name("f"), EMPTY, EMPTY)), (1,), True),
    MATRIX_DRAFT,
)


_MATH_BUTTONS = (
    (Command.FRACTION, "Дробь", "Дробь", "/"),
    (Command.POWER, "Степень", "Степень", "^"),
    (Command.SQUARE_ROOT, "√", "Квадратный корень", "\\"),
    (Command.ROOT, "ⁿ√", "Корень произвольной степени", "Ctrl+\\"),
    (Command.OPEN, "(", "Открыть скобку или вызов", "("),
    (Command.CLOSE, ")", "Закрыть скобку или вызов", ")"),
    (Command.INDEX_OPEN, "[", "Вставить вычисляемый индекс", "["),
    (Command.NAME_SUBSCRIPT, 'aᵢ', 'Нижний индекс имени', '_'),
    (Command.INDEX_CLOSE, ']', 'Закрыть вычисляемый индекс', ']'),
    (Command.COMMA, ",", "Следующий аргумент", ","),
    (Command.ASSIGN, ":=", "Присваивание или определение функции", ":"),
    (Command.RESULT, "=", "Численное вычисление", "Shift+Enter"),
    (Command.SYMBOLIC_RESULT, "→", "Символьное вычисление", "Ctrl+Enter"),
      (Command.RANGE, 'a..b', 'Создать диапазон', '..'),
    (Command.FACTORIAL, "!", "Факториал", "!"),
)
_MATH_MENUS = (
    ("Сравнения", (Command.EQUAL, Command.NOT_EQUAL, Command.LESS, Command.GREATER,
                  Command.LESS_EQUAL, Command.GREATER_EQUAL)),
    ("Логика", (Command.AND, Command.XOR, Command.OR, Command.NOT, Command.TRUE, Command.FALSE)),
)


class DemoWindow(QWidget):
    def __init__(self, *, evaluation: QtEvaluation | None = None) -> None:
        super().__init__()
        self.setWindowTitle(f"{APP_NAME} — редактор формул")
        self.resize(700, 460)

        self.mode = QComboBox()
        self.mode.addItems(("Текст выражения", "Структурные примеры", "Прямой ввод"))
        self.examples = QComboBox()
        self.examples.addItems(EXAMPLES)
        self.source = QLineEdit(EXAMPLES[0])
        self.source.setPlaceholderText("Например, (a+b)/sqrt(x^2+1)")
        self.draft_examples = QComboBox()
        self.draft_examples.addItems([example.label for example in DRAFT_EXAMPLES])
        self.fill_button = QPushButton("Заполнить")
        self.delete_button = QPushButton("Удалить")
        self.replace_button = QPushButton("Заменить")
        self.target_label = QLabel()
        self._draft: Editable = DRAFT_EXAMPLES[0].expression
        self.zoom_control = QSpinBox()
        self.zoom_control.setRange(50, 300)
        self.zoom_control.setSingleStep(25)
        self.zoom_control.setValue(100)
        self.zoom_control.setSuffix(" %")

        self.preview = FormulaWidget()
        self.preview.setFont(QFont("Cambria Math", 24))
        self.preview.setAccessibleName("Отрисованная формула")
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setWidget(self.preview)
        self.editor = EditorWidget()
        self.editor.setFont(self.preview.font())
        self.editor.setAccessibleName("Редактируемая формула")
        self.evaluation = QtEvaluation(self) if evaluation is None else evaluation
        self.editor_scroll = QScrollArea()
        self.editor_scroll.setWidgetResizable(True)
        self.editor_scroll.setWidget(self.editor)
        self.evaluation_message = QLabel()
        self.evaluation_message.setTextFormat(Qt.TextFormat.PlainText)
        self.evaluation_message.setWordWrap(True)
        self.evaluation_message.hide()
        editor_page = QWidget()
        editor_layout = QVBoxLayout(editor_page)
        editor_layout.setContentsMargins(0, 0, 0, 0)
        editor_layout.addWidget(self.editor_scroll, 1)
        editor_layout.addWidget(self.evaluation_message)
        self.view = QStackedWidget()
        self.view.addWidget(scroll)
        self.view.addWidget(editor_page)

        self.diagnostics = QLabel()
        self.diagnostics.setTextFormat(Qt.TextFormat.PlainText)
        self.diagnostics.setWordWrap(True)
        self.diagnostics.hide()

        text_panel = QWidget()
        text_controls = QFormLayout(text_panel)
        text_controls.setContentsMargins(0, 0, 0, 0)
        text_controls.addRow("&Пример", self.examples)
        text_controls.addRow("&Выражение", self.source)
        self.open_source = QPushButton("Открыть в редакторе")
        self.open_source.clicked.connect(self._open_source)
        text_controls.addRow(self.open_source)
        draft_panel = QWidget()
        draft_controls = QFormLayout(draft_panel)
        draft_controls.setContentsMargins(0, 0, 0, 0)
        draft_controls.addRow("&Пример", self.draft_examples)
        actions = QHBoxLayout()
        for button in (self.fill_button, self.delete_button, self.replace_button):
            actions.addWidget(button)
        actions.addStretch()
        draft_controls.addRow(self.target_label, actions)
        edit_panel = QWidget()
        edit_controls = QFormLayout(edit_panel)
        edit_controls.setContentsMargins(0, 0, 0, 0)
        self.edit_examples = QComboBox()
        self.edit_examples.addItems([example.label for example in DRAFT_EXAMPLES])
        self.show_debug = QCheckBox("Показывать состояние")
        self.debug = QLabel()
        self.debug.setTextFormat(Qt.TextFormat.PlainText)
        self.debug.setWordWrap(True)
        self.debug.hide()
        choices = QHBoxLayout()
        choices.addWidget(self.edit_examples, 1)
        clear = QPushButton("Очистить")
        clear.clicked.connect(self._clear_editor)
        choices.addWidget(clear)
        choice_label = QLabel("&Заготовка")
        choice_label.setBuddy(self.edit_examples)
        edit_controls.addRow(choice_label, choices)
        edit_controls.addRow(self._math_panel())
        edit_controls.addRow(self.show_debug)
        edit_controls.addRow(self.debug)
        self.evaluation_controls = EvaluationControls()
        self.evaluation_controls.hide()
        settings_toggle = QCheckBox("Настройки вычисления")
        settings_toggle.toggled.connect(self.evaluation_controls.setVisible)
        self.copy_result = QPushButton("Копировать результат")
        self.copy_result.setEnabled(False)
        self.copy_result.clicked.connect(self._copy_result)
        self.publish_unit = QPushButton("В предварительные определения")
        self.publish_unit.hide()
        self.publish_unit.clicked.connect(self._publish_unit)
        result_actions = QHBoxLayout()
        for action in (self.editor.undo_action, self.editor.redo_action):
            button = QToolButton()
            button.setDefaultAction(action)
            button.setFocusPolicy(Qt.FocusPolicy.NoFocus)
            result_actions.addWidget(button)
        result_actions.addWidget(settings_toggle)
        result_actions.addStretch()
        result_actions.addWidget(self.publish_unit)
        result_actions.addWidget(self.copy_result)
        edit_controls.addRow(result_actions)
        edit_controls.addRow(self.evaluation_controls)
        self.panels = QStackedWidget()
        self.panels.addWidget(text_panel)
        self.panels.addWidget(draft_panel)
        self.panels.addWidget(edit_panel)
        controls = QFormLayout()
        controls.addRow("&Режим", self.mode)
        controls.addRow("&Масштаб", self.zoom_control)
        layout = QVBoxLayout(self)
        layout.addLayout(controls)
        layout.addWidget(self.panels)
        layout.addWidget(self.diagnostics)
        layout.addWidget(self.view, 1)

        self.examples.activated.connect(self._load_example)
        self.source.textChanged.connect(self._set_text_source)
        self.mode.currentIndexChanged.connect(self._switch_mode)
        self.draft_examples.currentIndexChanged.connect(self._load_draft)
        self.fill_button.clicked.connect(self._fill)
        self.delete_button.clicked.connect(self._delete)
        self.replace_button.clicked.connect(self._replace)
        self.zoom_control.valueChanged.connect(self._set_zoom)
        self.preview.diagnostic_changed.connect(self._show_diagnostic)
        self.edit_examples.currentIndexChanged.connect(self._load_edit_example)
        self.editor.state_changed.connect(self._editor_changed)
        self.editor.command_issue_changed.connect(self._show_editor_issue)
        self.editor.unit_catalog_requested.connect(self._open_unit_catalog)
        self.editor.result_unit_requested.connect(self._open_result_catalog)
        self.editor.result_unit_reset_requested.connect(self.evaluation.reset_result_unit)
        self.show_debug.toggled.connect(self._toggle_debug)
        self.evaluation.changed.connect(self._show_evaluation)
        self.evaluation.catalog_changed.connect(self.editor.set_custom_units)
        self.evaluation_controls.calculation_changed.connect(
            lambda calculation: self.evaluation.update(calculation=calculation),
        )
        self.evaluation_controls.definitions_changed.connect(
            lambda definitions: self.evaluation.update(definitions=definitions),
        )
        self.evaluation_controls.display_changed.connect(self.evaluation.set_display)
        self.preview.set_source(self.source.text())

    def _load_example(self, index: int) -> None:
        self.source.setText(self.examples.itemText(index))

    def _set_text_source(self, source: str) -> None:
        if self.mode.currentIndex() == 0:
            self.preview.set_source(source)

    def _open_source(self) -> None:
        try:
            tree = from_ast(parse(self.source.text()))
        except EngineError as error:
            self._show_diagnostic(error.diagnostic)
            return
        self.editor.set_state(EditorState.start(tree))
        self.mode.setCurrentIndex(2)

    def _switch_mode(self, index: int) -> None:
        self.panels.setCurrentIndex(index)
        self.view.setCurrentIndex(1 if index == 2 else 0)
        if index == 2:
            self._show_diagnostic(None)
            self.editor.setFocus(Qt.FocusReason.OtherFocusReason)
            self._editor_changed(self.editor.state)
        elif index == 1:
            self._display_draft()
        else:
            self.preview.set_source(self.source.text())

    def _load_draft(self, index: int) -> None:
        self._draft = DRAFT_EXAMPLES[index].expression
        if self.mode.currentIndex() == 1:
            self._display_draft()

    def _example(self) -> DraftExample:
        return DRAFT_EXAMPLES[self.draft_examples.currentIndex()]

    def _display_draft(self) -> None:
        self.preview.set_editable(self._draft)
        address = self._example().address
        empty = isinstance(get_at(self._draft, address), Placeholder)
        self.fill_button.setEnabled(empty)
        self.delete_button.setEnabled(not empty)
        self.target_label.setText("Адрес: " + _address_text(address))
        if (issue := to_ast(self._draft).issue) is not None:
            self.diagnostics.setText(f"{issue.message} ({_address_text(issue.address)})")
            self.diagnostics.show()

    def _fill(self) -> None:
        example = self._example()
        self._draft = fill_at(self._draft, example.address, name("x") if example.name_slot else number("2"))
        self._display_draft()

    def _delete(self) -> None:
        self._draft = delete_at(self._draft, self._example().address)
        self._display_draft()

    def _replace(self) -> None:
        example = self._example()
        element = name("t") if example.name_slot else fraction(number("3"), number("4"))
        self._draft = replace_at(self._draft, example.address, element)
        self._display_draft()

    def _set_zoom(self, percent: int) -> None:
        self.preview.set_zoom(percent / 100)
        self.editor.set_zoom(percent / 100)
        if self.mode.currentIndex() == 2:
            self._ensure_cursor_visible()

    def _load_edit_example(self, index: int) -> None:
        self.editor.set_state(EditorState.start(DRAFT_EXAMPLES[index].expression))
        self.editor.clear_history()
        if self.mode.currentIndex() == 2:
            self.editor.setFocus(Qt.FocusReason.OtherFocusReason)

    def _clear_editor(self) -> None:
        if self.edit_examples.currentIndex() == 0:
            self._load_edit_example(0)
        else:
            self.edit_examples.setCurrentIndex(0)

    def _math_panel(self) -> QWidget:
        panel = QWidget()
        panel.setAccessibleName("Математические операции")
        row = QHBoxLayout(panel)
        row.setContentsMargins(0, 0, 0, 0)
        row.setSpacing(4)
        matrix_button = QToolButton()
        matrix_button.setObjectName("math_matrix")
        matrix_button.setText("Матрица")
        matrix_button.setAccessibleName("Вставить матрицу")
        matrix_button.setToolTip("Вставить матрицу · Ctrl+M")
        matrix_button.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        matrix_button.clicked.connect(self.editor.insert_matrix_dialog)
        row.addWidget(matrix_button)
        for command, label, name, key in _MATH_BUTTONS:
            button = QToolButton()
            button.setObjectName(f"math_{command.name.lower()}")
            button.setText(label)
            button.setAccessibleName(name)
            button.setToolTip(f"{name} · {key}")
            button.setFocusPolicy(Qt.FocusPolicy.NoFocus)
            button.clicked.connect(lambda checked=False, action=command: self.editor.run_command(action))
            row.addWidget(button)
        vectorization = QToolButton()
        vectorization.setObjectName("math_vectorize")
        vectorization.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        strict = vectorization.addAction(VECTORIZATION, lambda: self.editor.run_command(Command.VECTORIZE))
        gaps = vectorization.addAction(VECTORIZATION_WITH_GAPS, lambda: self.editor.run_command(Command.VECTORIZE_UNDEFINED))
        for action in (strict, gaps):
            action.setShortcutContext(Qt.ShortcutContext.WidgetShortcut)
        vectorization.setDefaultAction(strict)
        configure_vectorization_button(vectorization, strict, gaps)
        set_vectorization_icons(strict, gaps, self.palette().color(QPalette.ColorRole.ButtonText))
        row.addWidget(vectorization)
        for label, commands in _MATH_MENUS:
            button = QToolButton()
            button.setObjectName(f"math_{commands[0].name.lower()}_menu")
            button.setText(label)
            button.setFocusPolicy(Qt.FocusPolicy.NoFocus)
            menu = QMenu(button)
            for command in commands:
                action = menu.addAction(command.value)
                action.triggered.connect(lambda checked=False, item=command: self.editor.run_command(item))
            button.setMenu(menu)
            button.setPopupMode(QToolButton.ToolButtonPopupMode.InstantPopup)
            row.addWidget(button)
        for label, object_name, actions in (
            ("Единицы", "math_units", (
                ("Вставить единицу  {", self.editor.insert_unit),
                ("Каталог единиц  Ctrl+U", self._open_unit_catalog),
                ("Преобразовать единицу  to()", lambda: self.editor.insert_unit(convert=True)),
                ("Объявить пользовательскую единицу", self.editor.declare_unit),
            )),
            ("Константы", "math_constants", ()),
        ):
            button = QToolButton()
            button.setObjectName(object_name)
            button.setText(label)
            button.setFocusPolicy(Qt.FocusPolicy.NoFocus)
            menu = QMenu(button)
            for text, callback in actions:
                menu.addAction(text).triggered.connect(lambda checked=False, run=callback: run())
            if object_name == "math_constants":
                constant_groups(menu, self._constant_action)
            button.setMenu(menu)
            button.setPopupMode(QToolButton.ToolButtonPopupMode.InstantPopup)
            row.addWidget(button)
        row.addStretch()
        return panel

    def _catalog_window(self, title, entries, **options) -> CatalogDialog:
        dialog = CatalogDialog(self, title, entries, **options)
        dialog.destroyed.connect(lambda _: QTimer.singleShot(0, self._restore_editor_focus))
        dialog.finished.connect(dialog.deleteLater)
        return dialog

    def _restore_editor_focus(self) -> None:
        if self.isVisible() and self.mode.currentIndex() == 2 and QApplication.activeModalWidget() is None:
            self.activateWindow()
            self.editor.setFocus(Qt.FocusReason.OtherFocusReason)

    def _open_unit_catalog(self) -> None:
        dialog = self._catalog_window("Каталог физических единиц", unit_catalog(self.evaluation.catalog))
        dialog.chosen.connect(self.editor.insert_unit)
        self.evaluation.catalog_changed.connect(dialog.update_unit_catalog)
        dialog.open()

    def _constant_action(self, item) -> QAction:
        action = QAction(item.label, self)
        action.setObjectName(f"constant.{item.identifier}")
        action.triggered.connect(lambda: self.editor.insert_constant(item.identifier))
        return action

    def _open_result_catalog(self) -> None:
        from equaxis.units.display import base_unit_source
        view = self.evaluation.controller.view
        result = view.result
        if view.phase != EvaluationPhase.VALUE or result is None or result.dimension is None:
            return
        current = result_unit_source(result)
        kind = result_unit_kind(result, self.evaluation.catalog)
        base_source = base_unit_source(result.dimension, kind)
        entries = unit_catalog(self.evaluation.catalog, dimension=result.dimension, kind=kind, current=current,
                               preferred=(self.evaluation.preferred_unit, self.evaluation.previous_unit))
        dialog = self._catalog_window(
            "Единица результата", entries, result_source=current,
            can_restore=self.evaluation.has_previous_unit,
            base_source=base_source,
        )
        dialog.chosen.connect(lambda source: self.evaluation.set_result_unit(source))
        dialog.reset_requested.connect(self.evaluation.reset_result_unit)
        dialog.base_requested.connect(lambda: self.evaluation.set_result_unit(base_source))
        dialog.restore_requested.connect(self.evaluation.restore_result_unit)
        dialog.open()

    def _publish_unit(self) -> None:
        if self.evaluation.controller.view.phase != EvaluationPhase.DEFINITION:
            return
        tree = self.editor.state.tree
        if not isinstance(tree, EditNode) or tree.kind != Kind.UNIT_DEFINITION:
            return
        converted = to_ast(tree)
        if converted.statement is None:
            return
        definitions = self.evaluation_controls.definitions
        current = definitions.toPlainText().rstrip()
        source = serialize(converted.statement)
        self._clear_editor()
        definitions.setPlainText("\n".join(filter(None, (current, source))))

    def _show_editor_issue(self, issue: EditIssue | None) -> None:
        if self.mode.currentIndex() == 2:
            self._show_diagnostic(Diagnostic(issue.code, issue.message) if issue is not None else None)

    def _editor_changed(self, state: EditorState) -> None:
        self.evaluation.update(tree=state.tree)
        self._ensure_cursor_visible()
        if self.show_debug.isChecked():
            self.debug.setText(_debug_text(state))

    def _show_evaluation(self, view: EvaluationView) -> None:
        result = view.result
        value = result if result is not None and result.status == IsolatedStatus.VALUE else None
        self.editor.set_result(value)
        self.editor.has_preferred_result_unit = self.evaluation.preferred_unit is not None
        self.editor.set_diagnostic_address(view.address)
        self.copy_result.setEnabled(value is not None and value.text is not None)
        tree = self.editor.state.tree
        self.publish_unit.setVisible(
            view.phase == EvaluationPhase.DEFINITION and isinstance(tree, EditNode) and tree.kind == Kind.UNIT_DEFINITION,
        )
        message = {
            EvaluationPhase.DRAFT: "Ожидание завершения выражения",
            EvaluationPhase.WAITING: "Ожидание пересчёта",
            EvaluationPhase.RUNNING: "Выполняется вычисление",
            EvaluationPhase.DEFINITION: "Определение принято",
        }.get(view.phase, "")
        if view.issue is not None:
            detail = f"{view.issue.message} ({_address_text(view.issue.address)})"
            message = f"{message} · {detail}" if message else detail
        if result is not None:
            if result.diagnostic is not None:
                message = result.diagnostic.message
                if result.diagnostic.function_path:
                    scope = " → ".join(result.diagnostic.function_path)
                    message = f"Вызов функции {scope} · {message}"
                if result.diagnostic.span is not None:
                    message += f" (столбец {result.diagnostic.span.column})"
            if result.unit_issue is not None:
                active = result.active_unit or "автоматическая единица"
                message = f"{result.unit_issue.message}. Единица результата: {active}"
            if (issue := result.definition_issue) is not None:
                warning = f"Предварительные определения, строка {issue.line}: {issue.diagnostic.message}"
                message = f"{message}\n{warning}" if message else warning
        self.evaluation_message.setText(message)
        self.evaluation_message.setVisible(bool(message))

    def _copy_result(self) -> None:
        view = self.evaluation.controller.view
        if view.result is not None and view.result.status == IsolatedStatus.VALUE and view.result.text is not None:
            try:
                from equaxis.engine.presentation_text import result_text
                text = result_text(view.result)
                QApplication.clipboard().setText(text)
            except (ValueError, RuntimeError) as error:
                self.evaluation_message.setText(str(error))
                self.evaluation_message.show()

    def closeEvent(self, event: QCloseEvent) -> None:
        self.evaluation.close()
        super().closeEvent(event)

    def _toggle_debug(self, visible: bool) -> None:
        self.debug.setVisible(visible)
        if visible:
            self.debug.setText(_debug_text(self.editor.state))

    def _ensure_cursor_visible(self) -> None:
        point = self.editor.cursor_line().center()
        self.editor_scroll.ensureVisible(round(point.x()), round(point.y()), 20, 24)

    def _show_diagnostic(self, diagnostic: Diagnostic | None) -> None:
        if diagnostic is None:
            self.diagnostics.clear()
            self.diagnostics.hide()
            return
        message = diagnostic.message
        if diagnostic.span is not None:
            message += f" (строка {diagnostic.span.line}, столбец {diagnostic.span.column})"
        self.diagnostics.setText(message)
        self.diagnostics.show()


def _address_text(address: Address) -> str:
    return "/".join(map(str, address)) or "корень"


def _debug_text(state: EditorState) -> str:
    cursor = state.cursor
    node = get_at(state.tree, cursor.address)
    kind = node.kind.value if isinstance(node, EditNode) else "placeholder"
    info = f"{_address_text(cursor.address)} · {cursor.position.value} · {kind}"
    if cursor.offset is not None:
        info += f" · смещение {cursor.offset}"
    if (selected := state.selected) is not None:
        info += f" · выделено {_address_text(selected.address)}"
        if isinstance(selected, TextRange):
            info += f" [{selected.start}, {selected.end})"
    conversion = to_ast(state.tree)
    if conversion.issue is not None:
        issue = conversion.issue
        return f"{info}\n{issue.message} ({_address_text(issue.address)})"
    assert conversion.statement is not None
    try:
        source = serialize(conversion.statement)
    except EngineError as error:
        return f"{info}\n{error.diagnostic.message}"
    return f"{info}\nГотово: {source}"


def main() -> int:
    application = QApplication(sys.argv)
    install_dialog_translations(application)
    application.setApplicationName(APP_NAME)
    application.setApplicationDisplayName(APP_NAME)
    try:
        application.setApplicationVersion(version("equaxis"))
    except PackageNotFoundError:
        pass  # A source checkout can also run via PYTHONPATH.
    window = DemoWindow()
    window.show()
    return application.exec()


if __name__ == "__main__":
    raise SystemExit(main())
