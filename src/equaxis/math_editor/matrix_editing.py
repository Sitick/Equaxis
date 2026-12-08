"""Structural matrix commands shared by the keyboard, context menu and clipboard."""

from dataclasses import replace
from enum import StrEnum

from equaxis.engine import EngineError
from equaxis.engine.limits import DEFAULT_LIMITS, EvaluationLimits, check_matrix_size

from .cursor import Cursor, Position, _at_edge
from .editing import CommandResult, EditorState, _commit, replace_selection
from .model import (
    EMPTY, Address, EditIssue, EditNode, Kind, Placeholder, cell_index, get_at, matrix, matrix_cell,
)
from .selection import LinearRange, MatrixRange, SubtreeRange


class MatrixCommand(StrEnum):
    ROW_ABOVE = "Вставить строку выше"
    ROW_BELOW = "Вставить строку ниже"
    COL_LEFT = "Вставить столбец слева"
    COL_RIGHT = "Вставить столбец справа"
    DELETE_ROW = "Удалить строку"
    DELETE_COL = "Удалить столбец"
    RESIZE = "Изменить размер матрицы"
    CLEAR_CELL = "Очистить текущую ячейку"


def _issue(state: EditorState, code: str, message: str, path: Address | None = None) -> CommandResult:
    return CommandResult(state, EditIssue(code, message, state.cursor.address if path is None else path))


def _size_issue(state: EditorState, rows: int, cols: int, limits: EvaluationLimits) -> CommandResult | None:
    if type(rows) is not int or type(cols) is not int:
        return _issue(state, "invalid_matrix_shape", "Требуются целые размеры матрицы")
    try:
        check_matrix_size(rows, cols, DEFAULT_LIMITS)
        check_matrix_size(rows, cols, limits)
    except EngineError as error:
        return _issue(state, error.diagnostic.code, error.diagnostic.message)
    if rows * cols + 1 > min(limits.max_ast_nodes, DEFAULT_LIMITS.max_ast_nodes):
        return _issue(state, "ast_limit_exceeded", "Превышено число узлов редактируемой формулы")
    return None


def insert_matrix(
    state: EditorState, rows: int, cols: int, *, limits: EvaluationLimits = DEFAULT_LIMITS,
) -> CommandResult:
    if (issue := _size_issue(state, rows, cols, limits)) is not None:
        return issue
    tree = matrix(rows, cols, (EMPTY,) * (rows * cols))
    selected = state.selected
    if isinstance(selected, LinearRange):
        return replace_selection(state, tree, limits=limits, cursor=Cursor((0,), Position.SLOT))
    if isinstance(selected, SubtreeRange):
        address = selected.address
    elif selected is None and state.cursor.position == Position.SLOT:
        address = state.cursor.address
    else:
        return _issue(state, "invalid_position", "Выделите выражение или установите курсор в пустую позицию")
    return _commit(state, address, tree, Cursor((*address, 0), Position.SLOT), limits=limits)


def matrix_context(state: EditorState) -> tuple[Address, int, int] | None:
    address = state.cursor.address
    node = get_at(state.tree, address)
    if isinstance(node, EditNode) and node.kind == Kind.MATRIX:
        return address, 0, 0
    return matrix_cell(state.tree, address)


def change_matrix(
    state: EditorState, command: MatrixCommand, *, shape: tuple[int, int] | None = None,
    allow_loss: bool = False, limits: EvaluationLimits = DEFAULT_LIMITS,
) -> CommandResult:
    context = matrix_context(state)
    if context is None:
        return _issue(state, "invalid_position", "Установите курсор в матрицу")
    path, row, col = context
    node = get_at(state.tree, path)
    rows, cols = node.matrix_shape
    row_map: list[int | None] = list(range(rows))
    col_map: list[int | None] = list(range(cols))

    if command == MatrixCommand.CLEAR_CELL:
        address = (*path, cell_index(node, row, col))
        return _commit(state, address, EMPTY, Cursor(address, Position.SLOT), limits=limits)
    if command == MatrixCommand.RESIZE:
        if shape is None:
            return CommandResult(state)
        nr, nc = shape
        if (issue := _size_issue(state, nr, nc, limits)) is not None:
            return issue
        row_map = [i if i < rows else None for i in range(nr)]
        col_map = [i if i < cols else None for i in range(nc)]
    elif command in (MatrixCommand.ROW_ABOVE, MatrixCommand.ROW_BELOW):
        row_map.insert(row + (command == MatrixCommand.ROW_BELOW), None)
    elif command in (MatrixCommand.COL_LEFT, MatrixCommand.COL_RIGHT):
        col_map.insert(col + (command == MatrixCommand.COL_RIGHT), None)
    elif command == MatrixCommand.DELETE_ROW:
        row_map.pop(row)
    elif command == MatrixCommand.DELETE_COL:
        col_map.pop(col)

    nr, nc = len(row_map), len(col_map)
    if (issue := _size_issue(state, nr, nc, limits)) is not None:
        return issue
    kept_rows, kept_cols = set(row_map), set(col_map)
    dropped = sum(
        not isinstance(cell, Placeholder) and (i // cols not in kept_rows or i % cols not in kept_cols)
        for i, cell in enumerate(node.children)
    )
    if dropped and not allow_loss:
        return _issue(state, "matrix_data_loss", f"Будет удалено заполненных ячеек: {dropped}. Продолжить?", path)
    cells = tuple(
        EMPTY if r is None or c is None else node.children[r * cols + c] for r in row_map for c in col_map
    )
    edited = matrix(nr, nc, cells)
    if edited == node:
        return CommandResult(state)
    r = row_map.index(row) if row in kept_rows else min(row, nr - 1)
    c = col_map.index(col) if col in kept_cols else min(col, nc - 1)
    address = (*path, r * nc + c)
    cursor = (
        replace(state.cursor, address=(*address, *state.cursor.address[len(path) + 1:]))
        if row in kept_rows and col in kept_cols and len(state.cursor.address) > len(path)
        else _at_edge(cells[address[-1]], address)
    )
    return _commit(state, path, edited, cursor, limits=limits)


def paste_cells(
    state: EditorState, source: EditNode, *, limits: EvaluationLimits = DEFAULT_LIMITS,
) -> CommandResult:
    selected = state.selected
    if isinstance(selected, MatrixRange):
        path, top, left = selected.address, selected.top, selected.left
        if selected.shape != source.matrix_shape:
            return _issue(state, "matrix_paste_shape", "Размер вставляемой области должен совпадать с выделением", path)
    elif selected is None and (target := matrix_cell(state.tree, state.cursor.address)) is not None:
        path, top, left = target
    else:
        return _issue(state, "invalid_matrix_selection", "Установите курсор в ячейку или выделите область")
    target = get_at(state.tree, path)
    rows, cols = target.matrix_shape
    height, width = source.matrix_shape
    if top + height > rows or left + width > cols:
        return _issue(state, "matrix_paste_shape", "Область не помещается в матрицу", path)
    cells = list(target.children)
    for r in range(height):
        start = (top + r) * cols + left
        cells[start:start + width] = source.children[r * width:(r + 1) * width]
    address = (*path, top * cols + left)
    return _commit(
        state, path, replace(target, children=tuple(cells)), _at_edge(cells[address[-1]], address), limits=limits,
    )
