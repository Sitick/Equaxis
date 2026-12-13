"""Keyboard, mouse, focus and cursor painting for a single editable formula."""

from math import ceil
from dataclasses import replace

from PySide6.QtCore import QEvent, QLineF, QMimeData, QPointF, QSize, Qt, QTimer, Signal
from PySide6.QtGui import (
    QAction, QContextMenuEvent, QFocusEvent, QKeyEvent, QKeySequence, QMouseEvent,
    QPainter, QPalette, QPen, QTransform,
)
from PySide6.QtWidgets import (
    QApplication, QDialog, QFormLayout, QListWidget, QListWidgetItem, QMenu, QMessageBox, QSpinBox,
    QWidget,
)

from equaxis.engine import EngineError, IsolatedResult
from equaxis.engine.ast import DerivativeNotation, DiscreteNotation, LimitDirection
from equaxis.engine.limits import DEFAULT_LIMITS
from equaxis.qt_dialogs import APPLY_TEXT, parameter_buttons

from .clipboard import (
    EXPRESSION_MIME_TYPES, MAX_CLIPBOARD_BYTES, MIME_TYPE, ClipboardData, ClipboardError, copy_content, paste_content,
)
from .cursor import (
    Cursor, Position, _at_edge, beginning, calculus_argument_tab, end, local_edge, next_slot, step,
    matrix_argument_tab, parameters_edge, parameters_owner, solver_argument_tab, symbolic_argument_tab, vertical_target,
)
from .cursor_layout import CursorGeometry
from .editing import CommandResult, EditorState, delete_selection, insert_character
from .history import EditorHistory
from .layout import LayoutBox, Placement, layout_result
from .matrix_editing import MatrixCommand, change_matrix, insert_matrix, matrix_context
from .model import Address, EditIssue, EditNode, Kind, _limit_issue, cell_index, get_at, matrix_cell, solver_address, toggle_solver_layout
from .renderer import paint_diagnostic, paint_layout, paint_selection
from .selection import DefinitionParametersRange, LinearRange
from .navigation import expand_selection, horizontal_step, structural_step
from .structural import (
    LOGICAL_INFIX, Command, PunctuationPrefix, delete, execute, finish_limit_directions, insert_derivative,
    insert_discrete_range, insert_infinite_bound, logical_word,
    insert_integral, insert_limit, insert_transformation_call, is_punctuation, punctuation, set_result_operator,
    remove_vectorization, toggle_vectorize_undefined, vectorize_address,
)
from .vectorization_ui import VECTORIZATION_WITH_GAPS
from .unit_catalog import unit_catalog, unit_completions
from .unit_editing import complete_unit_token, declare_unit, insert_constant, insert_unit, type_unit, unit_path, unit_prefix, unit_tab
from .widget import FormulaWidget


SOLVER_LAYOUT_LABEL = "Структурное отображение решателя"


class EditorWidget(FormulaWidget):
    state_changed = Signal(object)
    command_issue_changed = Signal(object)
    unit_catalog_requested = Signal()
    result_unit_requested = Signal()
    result_unit_reset_requested = Signal()

    def __init__(self, parent: QWidget | None = None, *, history: EditorHistory | None = None):
        super().__init__(parent)
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self._state = EditorState.start()
        self._selection_expansions = []
        self._history = EditorHistory() if history is None else history
        self._result: IsolatedResult | None = None
        self._result_box: LayoutBox | None = None
        self.result_copy_actions: tuple[QAction, ...] = ()
        self.has_preferred_result_unit = False
        self._diagnostic_address: Address | None = None
        self._geometry_source: LayoutBox | None = None
        self._geometry: CursorGeometry | None = None
        self._cursor_visible = False
        self._preferred_x: float | None = None
        self._prefix: PunctuationPrefix | None = None
        self._logical_prefix: str | None = None
        self._dragging = False
        self._cell_drag: Address | None = None
        self._blink = QTimer(self)
        self._blink.timeout.connect(self._toggle_cursor)
        self._custom_units = ()
        self._completion = QListWidget(self)
        self._completion.setWindowFlags(Qt.WindowType.ToolTip | Qt.WindowType.WindowDoesNotAcceptFocus)
        self._completion.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self._completion.setAccessibleName("Подсказки единиц")
        self._completion.itemClicked.connect(self._apply_completion)
        self.undo_action = QAction("Отменить", self)
        self.redo_action = QAction("Повторить", self)
        self.undo_action.setToolTip("Отменить (Ctrl+Z)")
        self.redo_action.setToolTip("Повторить (Ctrl+Y / Ctrl+Shift+Z)")
        self.undo_action.triggered.connect(self.undo)
        self.redo_action.triggered.connect(self.redo)
        self._update_history_actions()
        super().set_editable(self._state.tree)

    @property
    def state(self) -> EditorState:
        return self._state

    @property
    def _edit_units(self) -> Address | None:
        cursor = self._state.cursor
        path = unit_path(self._state.tree, cursor.address)
        return path if path != cursor.address else None

    def set_state(self, state: EditorState) -> None:
        self._clear_sequence()
        if (issue := _limit_issue(state.tree, DEFAULT_LIMITS)) is not None:
            self.command_issue_changed.emit(issue)
            return
        self._history.end_group()
        if state.tree != self._state.tree:
            self.clear_history()
        self._apply(state)

    def clear_history(self) -> None:
        self._prefix = None
        self._logical_prefix = None
        self._history.clear()
        self._update_history_actions()

    def undo(self) -> None:
        self._clear_sequence()
        if (state := self._history.undo(self._state)) is not None:
            self.setFocus(Qt.FocusReason.OtherFocusReason)
            self._apply(state)
        self._update_history_actions()

    def redo(self) -> None:
        self._clear_sequence()
        if (state := self._history.redo(self._state)) is not None:
            self.setFocus(Qt.FocusReason.OtherFocusReason)
            self._apply(state)
        self._update_history_actions()

    def _update_history_actions(self) -> None:
        pending = self._prefix is not None and self._prefix.before.tree != self._state.tree
        self.undo_action.setEnabled(pending or self._history.can_undo)
        self.redo_action.setEnabled(not pending and self._history.can_redo)

    def set_result(self, result: IsolatedResult | None) -> None:
        self._result = result if result is not None and result.text is not None else None
        self.setToolTip((self._result.symbolic_notice or self._result.missing_elements_text)
                        if self._result is not None else "")
        self._result_box = layout_result(self._result, self.font(), self) if self._result is not None else None
        self._update_size()

    def set_diagnostic_address(self, address: Address | None) -> None:
        self._diagnostic_address = address
        self.update()

    def diagnostic_line(self) -> QLineF | None:
        """Underline in unscaled formula coordinates."""
        if self._diagnostic_address is None:
            return None
        rect = self._positions().region(self._diagnostic_address)
        y = rect.bottom() - 0.8
        return QLineF(rect.left(), y, rect.right(), y)

    def result_placement(self) -> Placement | None:
        box = getattr(self, "_result_box", None)
        if box is None or self.box is None:
            return None
        return Placement(box, self.box.width + 8, self.box.baseline - box.baseline)

    def result_unit_region(self):
        if self._result is None or self._result.dimension is None or (placement := self.result_placement()) is None:
            return None
        if placement.box.kind != "quantity":
            return None
        return placement.box.children[1].rect.translated(placement.x, placement.y)

    def _result_contains(self, point: QPointF) -> bool:
        placement = self.result_placement()
        return placement is not None and placement.rect.contains(point)

    def sizeHint(self) -> QSize:
        placement = self.result_placement()
        if placement is None or self.box is None:
            return super().sizeHint()
        width = placement.x + placement.box.width
        height = max(self.box.height, placement.y + placement.box.height) - min(0, placement.y)
        padding = 2 * self._margin
        return QSize(ceil(width * self.zoom) + padding, ceil(height * self.zoom) + padding)

    def _formula_transform(self) -> QTransform:
        transform = super()._formula_transform()
        if (placement := self.result_placement()) is not None and placement.y < 0:
            transform.translate(0, -placement.y)
        return transform

    def changeEvent(self, event: QEvent) -> None:
        super().changeEvent(event)
        if event.type() in (QEvent.Type.FontChange, QEvent.Type.DevicePixelRatioChange):
            if (result := getattr(self, "_result", None)) is not None:
                self.set_result(result)

    def run_command(self, command: Command) -> None:
        if command == Command.SYMBOLIC_RESULT:
            self.set_symbolic_operator()
            return
        if command == Command.RESULT:
            self.set_numeric_operator()
            return
        self.setFocus(Qt.FocusReason.OtherFocusReason)
        self._finish_prefix()
        self._apply_command(execute(self._state, command))

    def set_symbolic_operator(self, identifier: str | None = None, *, preserve: bool = False) -> None:
        self.setFocus(Qt.FocusReason.OtherFocusReason)
        self._finish_prefix()
        self._apply_command(set_result_operator(self._state, identifier, preserve=preserve))

    def set_numeric_operator(self) -> None:
        self.setFocus(Qt.FocusReason.OtherFocusReason)
        self._finish_prefix()
        self._apply_command(set_result_operator(self._state, symbolic=False))

    def insert_derivative(self, notation: DerivativeNotation, *, higher: bool = False) -> None:
        self.setFocus(Qt.FocusReason.OtherFocusReason)
        self._finish_prefix()
        self._apply_command(insert_derivative(self._state, notation, higher=higher))

    def insert_integral(self, *, definite: bool) -> None:
        self.setFocus(Qt.FocusReason.OtherFocusReason)
        self._finish_prefix()
        self._apply_command(insert_integral(self._state, definite=definite))

    def insert_limit(self, direction: LimitDirection | None = None) -> None:
        self.setFocus(Qt.FocusReason.OtherFocusReason)
        self._finish_prefix()
        self._apply_command(insert_limit(self._state, direction))

    def insert_discrete_range(self, notation: DiscreteNotation) -> None:
        self.setFocus(Qt.FocusReason.OtherFocusReason)
        self._finish_prefix()
        self._apply_command(insert_discrete_range(self._state, notation))

    def insert_transformation_call(self, identifier: str) -> None:
        self.setFocus(Qt.FocusReason.OtherFocusReason)
        self._finish_prefix()
        self._apply_command(insert_transformation_call(self._state, identifier))

    def insert_infinite_bound(self) -> None:
        self.setFocus(Qt.FocusReason.OtherFocusReason)
        self._finish_prefix()
        self._apply_command(insert_infinite_bound(self._state))

    def insert_unit(self, source: str = "", *, convert: bool = False) -> None:
        self.setFocus(Qt.FocusReason.OtherFocusReason)
        self._finish_prefix()
        self._apply_command(insert_unit(self._state, source, convert=convert))

    def declare_unit(self) -> None:
        self.setFocus(Qt.FocusReason.OtherFocusReason)
        self._finish_prefix()
        self._apply_command(declare_unit(self._state))

    def insert_constant(self, identifier: str) -> None:
        self.setFocus(Qt.FocusReason.OtherFocusReason)
        self._finish_prefix()
        self._apply_command(insert_constant(self._state, identifier))

    def set_custom_units(self, entries: tuple) -> None:
        self._custom_units = entries
        if self._completion.isVisible():
            self._show_completions()

    def _show_completions(self) -> None:
        prefix = unit_prefix(self._state)
        choices = unit_completions(prefix, unit_catalog(self._custom_units)) if prefix else ()
        if not choices or not self.isVisible():
            self._completion.hide()
            return
        self._completion.clear()
        for choice in choices:
            item = QListWidgetItem(f"{choice.identifier}   {choice.symbol}   {choice.title}")
            item.setData(Qt.ItemDataRole.UserRole, choice.identifier)
            self._completion.addItem(item)
        self._completion.setCurrentRow(0)
        row = self._completion.sizeHintForRow(0)
        self._completion.resize(max(240, self._completion.sizeHintForColumn(0) + 26), row * min(6, len(choices)) + 4)
        self._completion.move(self.mapToGlobal(self.cursor_line().p2().toPoint()))
        self._completion.show()

    def _apply_completion(self, item: QListWidgetItem | None) -> None:
        if item is not None:
            source = item.data(Qt.ItemDataRole.UserRole)
            self._apply_command(complete_unit_token(self._state, source))
        self._completion.hide()

    def _matrix_size_dialog(self, title: str, shape: tuple[int, int], confirm: str = APPLY_TEXT) -> tuple[int, int] | None:
        dialog = QDialog(self)
        dialog.setWindowTitle(title)
        form = QFormLayout(dialog)
        rows, cols = QSpinBox(dialog), QSpinBox(dialog)
        rows.setRange(1, DEFAULT_LIMITS.max_matrix_rows)
        cols.setRange(1, DEFAULT_LIMITS.max_matrix_cols)
        rows.setValue(shape[0])
        cols.setValue(shape[1])
        form.addRow("&Строки", rows)
        form.addRow("Ст&олбцы", cols)
        buttons = parameter_buttons(confirm)
        buttons.accepted.connect(dialog.accept)
        buttons.rejected.connect(dialog.reject)
        form.addRow(buttons)
        try:
            return (rows.value(), cols.value()) if dialog.exec() == QDialog.DialogCode.Accepted else None
        finally:
            dialog.deleteLater()

    def insert_matrix_dialog(self) -> None:
        if (shape := self._matrix_size_dialog("Вставить матрицу", (2, 2), "Вставить")) is not None:
            self.setFocus(Qt.FocusReason.OtherFocusReason)
            self._finish_prefix()
            self._apply_command(insert_matrix(self._state, *shape))

    def run_matrix_command(self, command: MatrixCommand) -> None:
        shape = None
        if command == MatrixCommand.RESIZE and (context := matrix_context(self._state)) is not None:
            node = get_at(self._state.tree, context[0])
            shape = self._matrix_size_dialog(command.value, node.matrix_shape)
            if shape is None:
                return
        result = change_matrix(self._state, command, shape=shape)
        if result.issue is not None and result.issue.code == "matrix_data_loss":
            answer = QMessageBox.question(
                self, command.value, result.issue.message,
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No, QMessageBox.StandardButton.No,
            )
            if answer != QMessageBox.StandardButton.Yes:
                return
            result = change_matrix(self._state, command, shape=shape, allow_loss=True)
        self.setFocus(Qt.FocusReason.OtherFocusReason)
        self._finish_prefix()
        self._apply_command(result)

    def _apply_command(self, result: CommandResult, *, record: bool = True) -> None:
        if record:
            self._history.end_group()
            self._edit(result.state)
        else:
            self._apply(result.state)
            self._update_history_actions()
        self.command_issue_changed.emit(result.issue)

    def _edit(self, state: EditorState, *, typing: bool = False) -> None:
        self._history.record(self._state, state, typing=typing)
        self._apply(state)
        self._update_history_actions()

    def _finish_prefix(self) -> None:
        self._logical_prefix = None
        prefix, self._prefix = self._prefix, None
        if prefix is not None:
            if not prefix.recorded:
                self._history.record(prefix.before, self._state, typing=prefix.symbol == '-')
            self._update_history_actions()

    def _punctuate(self, character: str) -> None:
        prefix = self._prefix
        if character == '.' and not (prefix is not None and prefix.symbol == '.' and prefix.result.state is self._state):
            # A lone decimal point stays in the existing typing group; only '..' is structural.
            self._finish_prefix()
            result, prefix = punctuation(self._state, '.')
            self._edit(result.state, typing=True)
            self._prefix = replace(prefix, recorded=True)
            self._update_history_actions()
            return
        if character != '-':
            self._history.end_group()
        if (prefix is not None and prefix.result.state is self._state
                and (character == '=' or character == '.' and prefix.symbol == '.'
                     or character == '>' and prefix.symbol == '-')):
            result, self._prefix = punctuation(self._state, character, prefix)
            self._history.record(self._state if prefix.recorded else prefix.before, result.state)
            self._apply_command(result, record=False)
        else:
            self._finish_prefix()
            result, self._prefix = punctuation(self._state, character)
            self._apply_command(result, record=self._prefix is None)

    def _clear_sequence(self) -> None:
        self._finish_prefix()
        self.command_issue_changed.emit(None)

    def finish_input(self) -> None:
        self._clear_sequence()
        if (word := logical_word(self._state)) is not None:
            self._apply_command(word)
        result = finish_limit_directions(self._state)
        if result.state != self._state or result.issue is not None:
            self._apply_command(result)

    def _apply(self, state: EditorState, *, preserve_x: bool = False) -> None:
        self._completion.hide()
        if not preserve_x:
            self._preferred_x = None
        previous = self._state
        previous_unit = self._edit_units
        self._state = state
        if state.tree != previous.tree:
            self._diagnostic_address = None
            super().set_editable(state.tree)
        elif previous_unit != self._edit_units and self.box is not None and self.box.unit_aliases:
            super().set_editable(state.tree)
        self._reset_blink()
        if state != previous:
            self._selection_expansions.clear()
            self.state_changed.emit(state)

    def _positions(self) -> CursorGeometry:
        if self.box is not self._geometry_source or self._geometry is None:
            assert self.box is not None
            self._geometry = CursorGeometry(self._state.tree, self.box)
            self._geometry_source = self.box
        return self._geometry

    def cursor_line(self) -> QLineF:
        """The current caret in widget coordinates, including margin and zoom."""
        return self._formula_transform().map(self._positions().line(self._visible_cursor()))

    def _visible_cursor(self) -> Cursor:
        selected = self._state.selected
        if selected is not None:
            return selected.edge(self._state.tree, right=self._state.selection.forward)
        return self._state.cursor

    def _move(self, cursor: Cursor, *, preserve_x: bool = False, extend: bool = False) -> None:
        self._clear_sequence()
        self._history.end_group()
        self._apply(self._state.move(cursor, extend=extend), preserve_x=preserve_x)

    def _move_horizontal(self, *, right: bool, extend: bool, structural: bool = False) -> None:
        if structural:
            self._clear_sequence()
            self._history.end_group()
            geometry = self._positions()
            self._apply(structural_step(self._state, right=right, extend=extend, visual_key=geometry.visual_key,
                                        visible_regions=geometry.selection_regions))
            return
        selected = self._state.selected
        if not extend and selected is not None:
            target = selected.edge(self._state.tree, right=right)
        elif extend and isinstance(selected, DefinitionParametersRange) and right != self._state.selection.forward:
            target = self._state.selection.anchor
        elif (extend and self._state.selection is None
              and (self._state.cursor.position == Position.PARAMETERS_AFTER) != right
              and (owner := parameters_owner(self._state.tree, self._state.cursor)) is not None):
            target = parameters_edge(get_at(self._state.tree, owner), owner, right=right)
        else:
            target = (step(self._state.tree, self._state.cursor, right=right) if extend else
                      horizontal_step(self._state.tree, self._state.cursor, right=right,
                                      visual_key=self._positions().visual_key))
        self._move(target, extend=extend)

    def _expand_selection(self):
        self._clear_sequence()
        self._history.end_group()
        previous = self._state
        state = expand_selection(previous, self._positions().selection_regions)
        chain = [*self._selection_expansions, (previous, state)] if state != previous else list(self._selection_expansions)
        self._apply(state)
        self._selection_expansions = chain

    def _shrink_selection(self):
        self._clear_sequence()
        self._history.end_group()
        if self._selection_expansions and self._selection_expansions[-1][1] == self._state:
            chain = list(self._selection_expansions)
            previous, _ = chain.pop()
            self._apply(previous)
            self._selection_expansions = chain

    def _move_vertical(self, *, up: bool, extend: bool) -> None:
        current = self._state.cursor
        target = vertical_target(self._state.tree, current, up=up)
        geometry = self._positions()
        if (cell := matrix_cell(self._state.tree, current.address)) is not None:
            path, row, col = cell
            current_cell = current.address[:len(path) + 1]
            node = get_at(self._state.tree, path)
            if target is None or target[:len(current_cell)] != current_cell:
                delta = -1 if up else 1
                if geometry.stacked_vector(path):
                    next_index = cell_index(node, row, col) + delta
                    if 0 <= next_index < len(node.children):
                        target = (*path, next_index)
                elif 0 <= row + delta < node.matrix_shape[0]:
                    target = (*path, cell_index(node, row + delta, col))
        if target is None:
            self._move(current, preserve_x=True, extend=extend)
            return
        center = geometry.line(current).center()
        if self._preferred_x is None:
            self._preferred_x = center.x()
        cursor = geometry.closest_in_branch(target, QPointF(self._preferred_x, center.y()))
        self._move(cursor, preserve_x=True, extend=extend)

    def _select_cells(self, path: Address, active: Cursor, *, extend: bool) -> None:
        selection = self._state.selection
        anchor = selection.anchor if extend and selection is not None and selection.matrix_address == path else (
            self._state.cursor if extend else active
        )
        self._clear_sequence()
        self._history.end_group()
        self._apply(self._state.select_cells(path, anchor, active))

    def _move_cell_selection(self, rows: int, cols: int) -> None:
        if (cell := matrix_cell(self._state.tree, self._state.cursor.address)) is None:
            return
        path, row, col = cell
        node = get_at(self._state.tree, path)
        height, width = node.matrix_shape
        row, col = min(max(row + rows, 0), height - 1), min(max(col + cols, 0), width - 1)
        offset = cell_index(node, row, col)
        self._select_cells(path, _at_edge(node.children[offset], (*path, offset)), extend=True)

    def select_all(self) -> None:
        self._clear_sequence()
        self._history.end_group()
        self._apply(self._state.select_all())

    def _copy(self, *, cut: bool = False) -> None:
        self._clear_sequence()
        self._history.end_group()
        original = self._state
        try:
            data = copy_content(original)
        except (ClipboardError, EngineError) as error:
            message = error.diagnostic.message if isinstance(error, EngineError) else str(error)
            self.command_issue_changed.emit(EditIssue("clipboard_copy_failed", message, original.cursor.address))
            return
        if data is None:
            return
        removed = delete_selection(original) if cut else CommandResult(original)
        if removed.issue is not None:
            self._apply_command(removed)
            return
        mime = QMimeData()
        mime.setText(data.text)
        if data.internal is not None:
            mime.setData(MIME_TYPE, data.internal)
        clipboard = QApplication.clipboard()
        try:
            clipboard.setMimeData(mime)
            if cut and self._state is original:
                stored = clipboard.mimeData()
                if stored is None or stored.text() != data.text or (
                    data.internal is not None and stored.data(MIME_TYPE) != data.internal
                ):
                    raise RuntimeError("Не удалось подтвердить запись формулы в буфер обмена")
        except RuntimeError as error:
            self.command_issue_changed.emit(EditIssue("clipboard_write_failed", str(error), original.cursor.address))
            return
        if cut and self._state is original:
            self._apply_command(removed)

    def _paste(self) -> None:
        try:
            self._paste_clipboard()
        except RuntimeError as error:
            self._apply_command(CommandResult(self._state, EditIssue("clipboard_read_failed", str(error), self._state.cursor.address)))

    def _paste_clipboard(self) -> None:
        self._clear_sequence()
        self._history.end_group()
        mime = QApplication.clipboard().mimeData()
        if mime is None:
            return
        # Region interchange owns validation; only a single region can supply math content.
        from equaxis.worksheet.clipboard import MIME_TYPE as REGIONS_MIME, expression_from_regions, MAX_BYTES
        if mime.hasFormat(REGIONS_MIME):
            try:
                payload = mime.data(REGIONS_MIME)
                if payload.size() > MAX_BYTES:
                    raise ClipboardError("Слишком большой буфер областей")
                data = expression_from_regions(bytes(payload))
            except (ClipboardError, RuntimeError) as error:
                self._apply_command(CommandResult(self._state, EditIssue("wrong_clipboard_context", str(error), self._state.cursor.address)))
                return
            self._apply_command(paste_content(self._state, data))
            return
        payload = next((mime.data(kind) for kind in EXPRESSION_MIME_TYPES if mime.hasFormat(kind)), None)
        if payload is not None and payload.size() > MAX_CLIPBOARD_BYTES:
            if not mime.hasText():
                issue = EditIssue("invalid_clipboard", "Слишком большой объём данных в буфере обмена", self._state.cursor.address)
                self._apply_command(CommandResult(self._state, issue))
                return
            payload = None
        data = ClipboardData(mime.text() if mime.hasText() else "", bytes(payload) if payload is not None else None)
        self._apply_command(paste_content(self._state, data))

    def contextMenuEvent(self, event: QContextMenuEvent) -> None:
        menu = QMenu(self)
        menu.addAction(self.undo_action)
        menu.addAction(self.redo_action)
        menu.addSeparator()
        copy = menu.addAction("Копировать")
        cut = menu.addAction("Вырезать")
        paste = menu.addAction("Вставить")
        menu.addSeparator()
        select_all = menu.addAction("Выделить всё")
        menu.addSeparator()
        menu.addAction(VECTORIZATION_WITH_GAPS, lambda: self.run_command(Command.VECTORIZE_UNDEFINED))
        address = vectorize_address(self._state)
        solver = solver_address(self._state.tree, self._state.cursor.address)
        if event.reason() == QContextMenuEvent.Reason.Mouse:
            point = self._formula_transform().inverted()[0].map(QPointF(event.pos()))
            geometry = self._positions()
            hit = geometry.hit_test(point).address
            address = geometry.vectorization_at(point)
            solver = solver_address(self._state.tree, hit)
            if solver is not None and not geometry.region(solver).contains(point):
                solver = None
        if address is not None:
            node = get_at(self._state.tree, address)
            toggle = menu.addAction("Разрешить неопределённые элементы")
            toggle.setCheckable(True)
            toggle.setChecked(node.token == "undefined")
            toggle.triggered.connect(lambda: self._toggle_vectorization(address))
            menu.addAction("Снять векторизацию", lambda: self._remove_vectorization(address))
        if solver is not None:
            toggle = menu.addAction(SOLVER_LAYOUT_LABEL)
            toggle.setCheckable(True)
            toggle.setChecked(get_at(self._state.tree, solver).structured_solver)
            toggle.triggered.connect(lambda: self.toggle_solver_layout(solver))
        if self.result_copy_actions:
            menu.addSeparator()
            menu.addActions(self.result_copy_actions)
        if self._result is not None and self._result.dimension is not None:
            menu.addSeparator()
            menu.addAction("Изменить единицу результата", self.result_unit_requested.emit)
        elif self.has_preferred_result_unit:
            menu.addSeparator()
            menu.addAction("Сбросить единицу результата", self.result_unit_reset_requested.emit)
        copy.setEnabled(self._state.selected is not None)
        cut.setEnabled(copy.isEnabled())
        mime = QApplication.clipboard().mimeData()
        paste.setEnabled(mime is not None and (mime.hasText() or any(mime.hasFormat(kind) for kind in EXPRESSION_MIME_TYPES)))
        copy.triggered.connect(self._copy)
        cut.triggered.connect(lambda checked=False: self._copy(cut=True))
        paste.triggered.connect(self._paste)
        select_all.triggered.connect(self.select_all)
        if matrix_context(self._state) is not None:
            matrix_menu = menu.addMenu("Матрица")
            for command in MatrixCommand:
                action = matrix_menu.addAction(command.value)
                action.triggered.connect(lambda checked=False, item=command: self.run_matrix_command(item))
        menu.aboutToHide.connect(menu.deleteLater)
        menu.popup(event.globalPos())
        event.accept()

    def _toggle_vectorization(self, address: Address) -> None:
        self.setFocus(Qt.FocusReason.OtherFocusReason)
        self._finish_prefix()
        self._apply_command(toggle_vectorize_undefined(self._state, address))

    def _remove_vectorization(self, address: Address) -> None:
        self.setFocus(Qt.FocusReason.OtherFocusReason)
        self._finish_prefix()
        self._apply_command(remove_vectorization(self._state, address))

    def toggle_solver_layout(self, address: Address) -> None:
        self.setFocus(Qt.FocusReason.OtherFocusReason)
        self._finish_prefix()
        tree = toggle_solver_layout(self._state.tree, address)
        self._apply_command(CommandResult(replace(self._state, tree=tree)))

    def _tab_matrix(self, forward: bool) -> bool:
        tree, cursor = self._state.tree, self._state.cursor
        node = get_at(tree, cursor.address)
        entry = Position.BEFORE if forward else Position.AFTER
        if isinstance(node, EditNode) and node.kind == Kind.MATRIX and cursor.position == entry:
            index = 0 if forward else len(node.children) - 1
            self._move(_at_edge(node.children[index], (*cursor.address, index), right=not forward))
            return True
        if (cell := matrix_cell(tree, cursor.address)) is not None:
            path, row, col = cell
            parent = get_at(tree, path)
            index = cell_index(parent, row, col) + (1 if forward else -1)
            target = (
                _at_edge(parent.children[index], (*path, index), right=not forward)
                if 0 <= index < len(parent.children)
                else Cursor(path, Position.AFTER if forward else Position.BEFORE)
            )
            self._move(target)
            return True
        return False

    def _tab_arguments(self, forward: bool) -> bool:
        tree, cursor = self._state.tree, self._state.cursor
        target = (solver_argument_tab(tree, cursor, forward=forward)
                  or matrix_argument_tab(tree, cursor, forward=forward)
                  or calculus_argument_tab(tree, cursor, forward=forward)
                  or symbolic_argument_tab(tree, cursor, forward=forward))
        if target is None:
            return False
        self._clear_sequence()
        self._apply_command(finish_limit_directions(self._state, destination=target))
        return True

    def event(self, event: QEvent) -> bool:
        if event.type() == QEvent.Type.KeyPress and event.key() in (Qt.Key.Key_Tab, Qt.Key.Key_Backtab):
            mod = Qt.KeyboardModifier
            if not event.modifiers() & (mod.ControlModifier | mod.AltModifier | mod.MetaModifier):
                forward = event.key() == Qt.Key.Key_Tab and not event.modifiers() & mod.ShiftModifier
                target = unit_tab(self._state, forward=forward)
                if target is not None:
                    self._move(target)
                    event.accept()
                    return True
                if self._tab_matrix(forward):
                    event.accept()
                    return True
                if self._tab_arguments(forward):
                    event.accept()
                    return True
        return super().event(event)

    def focusNextPrevChild(self, forward: bool) -> bool:
        if self.hasFocus():
            if self._tab_matrix(forward):
                return True
            if self._tab_arguments(forward):
                return True
            tree, cursor = self._state.tree, self._state.cursor
            node = get_at(tree, cursor.address)
            matrix = isinstance(node, EditNode) and node.kind == Kind.MATRIX
            if not matrix and (target := next_slot(tree, cursor, forward=forward)):
                self._move(target)
                return True
        self._finish_prefix()
        self._history.end_group()
        return super().focusNextPrevChild(forward)

    def keyPressEvent(self, event: QKeyEvent) -> None:
        key, modifiers = event.key(), event.modifiers()
        mod = Qt.KeyboardModifier
        keys = Qt.Key
        # NumLock can mark an otherwise ordinary digit or arrow as a keypad event.
        modifiers &= ~mod.KeypadModifier
        extend = bool(modifiers & mod.ShiftModifier)
        navigation_modifiers = modifiers ^ mod.ShiftModifier if extend else modifiers
        standard = QKeySequence.StandardKey
        if self._completion.isVisible() and modifiers == mod.NoModifier:
            if key in (keys.Key_Up, keys.Key_Down):
                step = -1 if key == keys.Key_Up else 1
                self._completion.setCurrentRow((self._completion.currentRow() + step) % self._completion.count())
                event.accept()
                return
            if key in (keys.Key_Return, keys.Key_Enter, keys.Key_Escape):
                if key == keys.Key_Escape:
                    self._completion.hide()
                else:
                    self._apply_completion(self._completion.currentItem())
                event.accept()
                return
        if event.matches(standard.Undo):
            self.undo()
        elif event.matches(standard.Redo) or (
            modifiers == mod.ControlModifier and key == keys.Key_Y
            or modifiers == (mod.ControlModifier | mod.ShiftModifier) and key == keys.Key_Z
        ):
            self.redo()
        elif event.matches(standard.SelectAll):
            self.select_all()
        elif event.matches(standard.Copy):
            self._copy()
        elif event.matches(standard.Cut):
            self._copy(cut=True)
        elif event.matches(standard.Paste):
            self._paste()
        elif modifiers == mod.ControlModifier and key in (keys.Key_Return, keys.Key_Enter):
            self.set_symbolic_operator(preserve=True)
        elif modifiers == mod.ShiftModifier and key in (keys.Key_Return, keys.Key_Enter):
            self.set_numeric_operator()
        elif modifiers == mod.ControlModifier and key == keys.Key_Backslash:
            self.run_command(Command.ROOT)
        elif modifiers == (mod.ControlModifier | mod.AltModifier) and key == keys.Key_V:
            self.run_command(Command.VECTORIZE)
        elif modifiers == (mod.ControlModifier | mod.AltModifier | mod.ShiftModifier) and key == keys.Key_V:
            self.run_command(Command.VECTORIZE_UNDEFINED)
        elif modifiers == mod.ControlModifier and key == keys.Key_M:
            self.insert_matrix_dialog()
        elif modifiers == mod.ControlModifier and key == keys.Key_U:
            self.unit_catalog_requested.emit()
        elif modifiers == (mod.AltModifier | mod.ShiftModifier) and key in (
            keys.Key_Left, keys.Key_Right, keys.Key_Up, keys.Key_Down,
        ):
            self._move_cell_selection((key == keys.Key_Down) - (key == keys.Key_Up), (key == keys.Key_Right) - (key == keys.Key_Left))
        elif modifiers == mod.ControlModifier and key == keys.Key_Up:
            self._expand_selection()
        elif modifiers == mod.ControlModifier and key == keys.Key_Down:
            self._shrink_selection()
        elif navigation_modifiers == mod.ControlModifier and key in (keys.Key_Home, keys.Key_End):
            self._move(beginning() if key == keys.Key_Home else end(), extend=extend)
        elif navigation_modifiers in (mod.NoModifier, mod.ControlModifier) and key in (keys.Key_Left, keys.Key_Right):
            self._move_horizontal(right=key == keys.Key_Right, extend=extend,
                                  structural=navigation_modifiers == mod.ControlModifier)
        elif navigation_modifiers == mod.NoModifier and key in (keys.Key_Up, keys.Key_Down):
            self._move_vertical(up=key == keys.Key_Up, extend=extend)
        elif navigation_modifiers == mod.NoModifier and key in (keys.Key_Home, keys.Key_End):
            self._move(local_edge(self._state.tree, self._state.cursor, right=key == keys.Key_End), extend=extend)
        elif modifiers == mod.NoModifier and key == keys.Key_Backspace and self._logical_prefix:
            self._logical_prefix = self._logical_prefix[:-1]
        elif modifiers == mod.NoModifier and key in (keys.Key_Backspace, keys.Key_Delete):
            self._finish_prefix()
            self._apply_command(delete(self._state, backward=key == keys.Key_Backspace))
        elif not modifiers & (mod.ControlModifier | mod.AltModifier | mod.MetaModifier) and (
            len(event.text()) == 1 and event.text().isprintable()
        ):
            character = event.text()
            if (unit_result := type_unit(self._state, character)) is not None:
                self._clear_sequence()
                self._apply_command(unit_result)
                if unit_result.issue is None and (character.isalnum() or character in "_µμΩΔ°′″"):
                    self._show_completions()
            elif character == " ":
                self._clear_sequence()
                if (word := logical_word(self._state)) is not None:
                    self._apply_command(word)
                if execute(self._state, Command.AND).issue is None:
                    self._logical_prefix = ""
            elif self._type_logical_infix(character):
                pass
            elif character == "{":
                self.insert_unit()
            elif is_punctuation(character):
                if (word := logical_word(self._state)) is not None:
                    self._apply_command(word)
                self._punctuate(character)
            else:
                self._clear_sequence()
                self._edit(insert_character(self._state, character), typing=True)
        else:
            # Releases and modifier-only presses are part of typing shifted symbols.
            if key not in (keys.Key_Shift, keys.Key_Control, keys.Key_Alt, keys.Key_Meta):
                self._finish_prefix()
                self._history.end_group()
            super().keyPressEvent(event)
            return
        event.accept()

    def _type_logical_infix(self, character: str) -> bool:
        if self._logical_prefix is None:
            return False
        prefix = self._logical_prefix + character
        if prefix in LOGICAL_INFIX:
            self.run_command(Command(prefix))
        elif any(command.startswith(prefix) for command in LOGICAL_INFIX):
            self._logical_prefix = prefix
        else:
            self._logical_prefix = None
            return False
        return True

    def mousePressEvent(self, event: QMouseEvent) -> None:
        if event.button() == Qt.MouseButton.LeftButton:
            if self._result_contains(self._point(event)):
                event.accept()
                return
            self.setFocus(Qt.FocusReason.MouseFocusReason)
            self._dragging = True
            point = self._point(event)
            cell = self._positions().cell_at(point) if event.modifiers() & Qt.KeyboardModifier.AltModifier else None
            self._cell_drag = cell[:-1] if cell is not None else None
            if cell is not None:
                self._select_cells(cell[:-1], self._positions().closest_in_branch(cell, point), extend=False)
            else:
                self._move(self._hit(event), extend=bool(event.modifiers() & Qt.KeyboardModifier.ShiftModifier))
            event.accept()
        else:
            super().mousePressEvent(event)

    def _point(self, event: QMouseEvent) -> QPointF:
        inverse, _ = self._formula_transform().inverted()
        return inverse.map(event.position())

    def _hit(self, event: QMouseEvent) -> Cursor:
        return self._positions().hit_test(self._point(event))

    def mouseMoveEvent(self, event: QMouseEvent) -> None:
        if self._dragging and event.buttons() & Qt.MouseButton.LeftButton:
            self._extend_drag(event)
            event.accept()
        else:
            super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event: QMouseEvent) -> None:
        if event.button() == Qt.MouseButton.LeftButton and self._dragging:
            self._dragging = False
            self._extend_drag(event)
            self._cell_drag = None
            event.accept()
        else:
            super().mouseReleaseEvent(event)

    def _extend_drag(self, event: QMouseEvent) -> None:
        if self._cell_drag is None:
            self._move(self._hit(event), extend=True)
            return
        point = self._point(event)
        geometry = self._positions()
        if (cell := geometry.cell_at(point, self._cell_drag)) is not None:
            self._select_cells(self._cell_drag, geometry.closest_in_branch(cell, point), extend=True)

    def mouseDoubleClickEvent(self, event: QMouseEvent) -> None:
        if event.button() == Qt.MouseButton.LeftButton:
            point = self._point(event)
            if self._result_contains(point):
                region = self.result_unit_region()
                if region is not None and region.contains(point):
                    self.result_unit_requested.emit()
                event.accept()
                return
            cursor = self._hit(event)
            geometry = self._positions()
            inside_text = cursor.position == Position.TEXT and geometry.region(cursor.address).contains(point)
            parameters = geometry.definition_parameters_at(point)
            if inside_text or parameters is not None:
                self.setFocus(Qt.FocusReason.MouseFocusReason)
                self._clear_sequence()
                self._history.end_group()
                self._dragging = False
                if inside_text:
                    state = self._state.move(local_edge(self._state.tree, cursor, right=False))
                    state = state.move(local_edge(state.tree, cursor, right=True), extend=True)
                else:
                    state = self._state.select_definition_parameters(parameters)
                self._apply(state)
                event.accept()
                return
        super().mouseDoubleClickEvent(event)

    def focusInEvent(self, event: QFocusEvent) -> None:
        super().focusInEvent(event)
        self._reset_blink()

    def focusOutEvent(self, event: QFocusEvent) -> None:
        super().focusOutEvent(event)
        self._completion.hide()
        self._blink.stop()
        self._cursor_visible = False
        self._preferred_x = None
        self._finish_prefix()
        self._history.end_group()
        self._dragging = False
        self.update()

    def _can_show_cursor(self) -> bool:
        if not self.hasFocus():
            return False
        selected = self._state.selected
        if selected is not None:
            return isinstance(selected, LinearRange) and not selected.editable
        cursor = self._state.cursor
        # A labeled unit slot already has a focus outline. Its centered caret
        # would cross the label instead of sitting between editable characters.
        return cursor.position != Position.SLOT or unit_path(self._state.tree, cursor.address) is None

    def _reset_blink(self) -> None:
        self._blink.stop()
        self._cursor_visible = self._can_show_cursor()
        interval = QApplication.cursorFlashTime()
        if self._cursor_visible and interval > 0:
            self._blink.start(max(1, interval // 2))
        self.update()

    def _toggle_cursor(self) -> None:
        if self._can_show_cursor():
            self._cursor_visible = not self._cursor_visible
            self.update()

    def _paint_overlay(self, painter: QPainter, palette: QPalette) -> None:
        if (placement := self.result_placement()) is not None:
            paint_layout(painter, placement.box, QPointF(placement.x, placement.y), palette.color(QPalette.ColorRole.Text))
        selected = self._state.selected
        regions = self._positions().selection_regions(selected) if selected is not None else ()
        if regions:
            paint_selection(painter, self.box, regions, palette)
        if (line := self.diagnostic_line()) is not None:
            on_selection = any(rect.contains(line.center()) for rect in regions)
            paint_diagnostic(painter, line, palette, selected=on_selection)
        if regions:
            return
        if not self.hasFocus():
            return
        cursor = self._visible_cursor()
        if cursor.position == Position.SLOT and selected is None:
            painter.setPen(QPen(palette.color(QPalette.ColorRole.Highlight), 1.3))
            painter.drawRect(self._positions().region(cursor.address).adjusted(-1, -1, 1, 1))
        if self._cursor_visible:
            pen = QPen(palette.color(QPalette.ColorRole.Text))
            pen.setWidthF(1.2)
            painter.setPen(pen)
            painter.drawLine(self._positions().line(cursor))
