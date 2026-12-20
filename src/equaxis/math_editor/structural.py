"""Qt-free structural editing and interpretation of adjacent punctuation."""

from dataclasses import dataclass, replace
from enum import StrEnum

from equaxis.engine.ast import DERIVATIVE_ARITY, DISCRETE_OPERATORS, LIMIT_DIRECTIONS, DerivativeNotation, DiscreteNotation, LimitDirection, infinity_sign
from equaxis.engine.functions import SERIES_TRANSFORMATIONS, SYMBOLIC_TRANSFORMATIONS
from equaxis.engine.limits import DEFAULT_LIMITS, EvaluationLimits
from equaxis.units.constants import builtin_constant

from .cursor import Cursor, Position, _at_edge, editing_context, parameters_owner
from .editing import (
    CommandResult, EditorState, _commit, _finished_operand, _insert_infix, _insert_leaf_character, _leaf_cursor,
    _linear_parent, delete_character, edit_text, remove_definition_parameters, replace_selection,
)
from .selection import DefinitionParametersRange, IndexRange, LinearRange, MatrixRange, SubtreeRange, TextRange
from .model import (
    CALCULUS_KINDS, EMPTY, Address, Editable, EditIssue, EditNode, Kind, Placeholder, _RESULT_KINDS, _STATEMENTS, _UNIT_PARTS, call, get_at, group, indexed,
    _walk, name, number, replace_at, root, square_root, to_ast,
)
from .unit_editing import declare_unit, delete_unit, insert_unit, type_unit, type_unit_at, unit_range


class Command(StrEnum):
    FRACTION = "/"
    POWER = "^"
    SQUARE_ROOT = "\\"
    ROOT = "root"
    SOLVE = "solve"
    SOLVE_SYMBOLIC = "solve_symbolic"
    NSOLVE_INITIAL = "nsolve_initial"
    NSOLVE_INTERVAL = "nsolve_interval"
    VECTORIZE = "vectorize"
    VECTORIZE_UNDEFINED = "vectorize_undefined"
    TOGGLE_VECTORIZE_UNDEFINED = "toggle_vectorize_undefined"
    RANGE = ".."
    OPEN = "("
    CLOSE = ")"
    INDEX_OPEN = "["
    NAME_SUBSCRIPT = '_'
    INDEX_CLOSE = "]"
    COMMA = ","
    ASSIGN = ":"
    RESULT = "="
    SYMBOLIC_RESULT = "->"
    FACTORIAL = "!"
    EQUAL = "=="
    NOT_EQUAL = "!="
    LESS = "<"
    GREATER = ">"
    LESS_EQUAL = "<="
    GREATER_EQUAL = ">="
    AND = "and"
    XOR = "xor"
    OR = "or"
    NOT = "not"
    TRUE = "true"
    FALSE = "false"


_COMPARISONS = {
    Command.EQUAL, Command.NOT_EQUAL, Command.LESS, Command.GREATER, Command.LESS_EQUAL, Command.GREATER_EQUAL,
}
_BINARY = {Command.FRACTION, Command.POWER, Command.AND, Command.XOR, Command.OR}
_RESULT_COMMANDS = {Command.RESULT: Kind.RESULT, Command.SYMBOLIC_RESULT: Kind.SYMBOLIC_RESULT}
_STATEMENT_COMMANDS = (Command.ASSIGN, *_RESULT_COMMANDS)
_CALL_RANGE_GROUP = "Диапазон с шагом или среди нескольких аргументов заключите в скобки"
LOGICAL_INFIX = (Command.AND, Command.OR, Command.XOR)


def logical_word(state: EditorState) -> CommandResult | None:
    """Commit a reserved prefix word when a separator ends the identifier."""
    cursor = _leaf_cursor(state)
    node = get_at(state.tree, cursor.address)
    if (not isinstance(node, EditNode) or node.kind != Kind.NAME
            or cursor.position != Position.TEXT or cursor.offset != len(node.token)):
        return None
    path = cursor.address
    if not path and node.token == "unit":
        return declare_unit(state)
    if node.token == "not":
        return _commit(state, path, EditNode(Kind.UNARY, (EMPTY,), "not"), Cursor((*path, 0), Position.SLOT))
    if node.token in ("true", "false"):
        value = EditNode(Kind.BOOLEAN, token=node.token == "true")
        return _commit(state, path, value, Cursor(path, Position.AFTER))
    return None


def _reject(state: EditorState, code: str, message: str) -> CommandResult:
    return CommandResult(state, EditIssue(code, message, state.cursor.address))


def vectorize_address(state: EditorState, address: Address | None = None) -> Address | None:
    if address is None:
        address = state.selected.address if isinstance(state.selected, SubtreeRange) else state.cursor.address
    for depth in range(len(address), -1, -1):
        candidate = address[:depth]
        node = get_at(state.tree, candidate)
        if isinstance(node, EditNode) and node.kind == Kind.VECTORIZE:
            return candidate
    return None


def toggle_vectorize_undefined(
    state: EditorState, address: Address | None = None, *, limits: EvaluationLimits = DEFAULT_LIMITS,
) -> CommandResult:
    address = vectorize_address(state, address)
    if address is None:
        return _reject(state, "invalid_position", "Установите курсор внутри стрелки векторизации")
    node = get_at(state.tree, address)
    token = None if node.token == "undefined" else "undefined"
    return _commit(state, address, replace(node, token=token), state.cursor, limits=limits)


def remove_vectorization(state: EditorState, address: Address) -> CommandResult:
    node = get_at(state.tree, address)
    if not isinstance(node, EditNode) or node.kind != Kind.VECTORIZE:
        return CommandResult(state)
    operand = node.children[0]
    cursor = state.cursor
    depth = len(address)
    if cursor.address == address:
        cursor = _at_edge(operand, address, right=cursor.position == Position.AFTER)
    elif cursor.address[:depth] == address:
        cursor = replace(cursor, address=(*address, *cursor.address[depth + 1:]))
    return _commit(state, address, operand, cursor)


def set_result_operator(
    state: EditorState, identifier: str | None = None, *, preserve: bool = False,
    symbolic: bool = True,
    limits: EvaluationLimits = DEFAULT_LIMITS,
) -> CommandResult:
    root = state.tree
    old_suffix = None
    if isinstance(root, EditNode) and root.kind in _RESULT_KINDS:
        if symbolic and preserve and root.kind == Kind.SYMBOLIC_RESULT:
            return CommandResult(state)
        operand = root.children[0]
        if len(root.children) == 2:
            old_suffix = root.children[1]
    else:
        operand = root
    if not symbolic:
        if isinstance(operand, EditNode) and operand.kind in (Kind.DEFINITION, Kind.UNIT_DEFINITION):
            return _reject(state, "invalid_result_target", "Результат доступен для выражения или присваивания значения")
        destination = Cursor((), Position.AFTER)
        if isinstance(root, EditNode) and root.kind == Kind.RESULT:
            return CommandResult(EditorState(root, destination))
        return _commit(state, (), EditNode(Kind.RESULT, (operand,)), destination, limits=limits)
    if isinstance(operand, EditNode) and operand.kind in (*_STATEMENTS, Kind.UNIT):
        return _reject(state, "invalid_operand", "Преобразование требует отдельного выражения")
    children = (operand,)
    if operand == EMPTY:
        destination = Cursor((0,), Position.SLOT)
    else:
        destination = Cursor((), Position.AFTER)
    if identifier is not None:
        heading = name(identifier)
        operation = SYMBOLIC_TRANSFORMATIONS[identifier]
        count = len(operation.parameters) - 1
        suffix = heading if count == 0 else call(heading, (EMPTY,) * count)
        if count and old_suffix is not None and old_suffix.kind == Kind.CALL and len(old_suffix.children) == count + 1:
            previous = old_suffix.children[0]
            if previous == heading or (identifier in SERIES_TRANSFORMATIONS and isinstance(previous, EditNode)
                                       and previous.token in SERIES_TRANSFORMATIONS):
                suffix = call(heading, old_suffix.children[1:])
        children += (suffix,)
        if suffix.kind == Kind.CALL and (operand != EMPTY or identifier in SERIES_TRANSFORMATIONS):
            for index, argument in enumerate(suffix.children[1:], 1):
                if argument == EMPTY:
                    destination = Cursor((1, index), Position.SLOT)
                    break
    return _commit(state, (), EditNode(Kind.SYMBOLIC_RESULT, children), destination, limits=limits)


def set_symbolic_operator(
    state: EditorState, identifier: str | None = None, *, preserve: bool = False,
    limits: EvaluationLimits = DEFAULT_LIMITS,
) -> CommandResult:
    return set_result_operator(state, identifier, preserve=preserve, limits=limits)


def insert_derivative(
    state: EditorState, notation: DerivativeNotation, *, higher: bool = False,
    limits: EvaluationLimits = DEFAULT_LIMITS,
) -> CommandResult:
    return _insert_calculus(state, Kind.DERIVATIVE, DERIVATIVE_ARITY[notation] + higher, notation, limits)


def insert_integral(state: EditorState, *, definite: bool = False, limits: EvaluationLimits = DEFAULT_LIMITS) -> CommandResult:
    return _insert_calculus(state, Kind.INTEGRAL, 4 if definite else 2, None, limits)


def limit_address(state: EditorState) -> Address | None:
    if state.selected is not None or isinstance(get_at(state.tree, state.cursor.address), Placeholder):
        return None
    address = state.cursor.address
    for depth in range(len(address), -1, -1):
        prefix = address[:depth]
        node = get_at(state.tree, prefix)
        if isinstance(node, EditNode) and node.kind == Kind.LIMIT:
            return prefix
    return None


def insert_limit(state: EditorState, direction: LimitDirection | None = None,
                 *, limits: EvaluationLimits = DEFAULT_LIMITS) -> CommandResult:
    if (address := limit_address(state)) is not None:
        element = replace(get_at(state.tree, address), token=direction)
        cursor = state.cursor
        if direction is None and cursor.position == Position.DIRECTION:
            cursor = _at_edge(element.children[2], (*address, 2), right=True)
        return _commit(state, address, element, cursor, limits=limits)
    return _insert_calculus(state, Kind.LIMIT, 3, direction, limits)


def finish_limit_directions(
    state: EditorState, *, destination: Cursor | None = None, limits: EvaluationLimits = DEFAULT_LIMITS,
) -> CommandResult:
    """Commit a trailing sign when the point loses Tab focus or the formula is finished."""
    cursor = state.cursor if destination is None else destination
    tree = state.tree
    if destination is None:
        addresses = [path for node, path in _walk(tree) if isinstance(node, EditNode) and node.kind == Kind.LIMIT]
    else:
        active = state.cursor.address
        addresses = []
        for depth, index in enumerate(active):
            point = active[:depth + 1]
            if index == 2 and destination.address[:depth + 1] != point:
                parent = get_at(tree, active[:depth])
                if parent.kind == Kind.LIMIT:
                    addresses.append(active[:depth])
    issue = None
    for address in reversed(addresses):
        limit = get_at(tree, address)
        point = limit.children[2]
        if (not isinstance(point, EditNode) or point.kind != Kind.BINARY
                or point.token not in ("+", "-") or point.children[1] != EMPTY):
            continue
        expression = point.children[0]
        statement = to_ast(expression, limits=limits).statement
        if statement is None:
            continue
        point_address = (*address, 2)
        if infinity_sign(statement):
            issue = EditIssue("invalid_limit_direction", "Для бесконечной точки направление уже задано", point_address)
            continue
        tree = replace_at(tree, address, replace(limit, children=(*limit.children[:2], expression),
                                                token="left" if point.token == "-" else "right"))
        if cursor.address[:len(point_address)] == point_address:
            branch = cursor.address[len(point_address):]
            if branch[:1] == (0,):
                cursor = replace(cursor, address=(*point_address, *branch[1:]))
            else:
                cursor = _at_edge(expression, point_address, right=True)
    if tree is state.tree:
        return CommandResult(state if destination is None else state.move(destination), issue)
    result = _commit(state, (), tree, cursor, limits=limits)
    return CommandResult(result.state, result.issue or issue)


def insert_discrete_range(state: EditorState, notation: DiscreteNotation,
                          *, limits: EvaluationLimits = DEFAULT_LIMITS) -> CommandResult:
    return _insert_calculus(state, Kind.DISCRETE_RANGE, 4, notation, limits)


def insert_transformation_call(
    state: EditorState, identifier: str, *, limits: EvaluationLimits = DEFAULT_LIMITS,
) -> CommandResult:
    operation = SYMBOLIC_TRANSFORMATIONS[identifier]
    return _insert_calculus(state, Kind.CALL, len(operation.parameters), None, limits, heading=(name(identifier),))


def _insert_calculus(
    state: EditorState, kind: Kind, count: int, token: str | None, limits: EvaluationLimits,
    *, heading: tuple[Editable, ...] = (), trailing: tuple[Editable, ...] = (),
) -> CommandResult:
    selected = state.selected
    if isinstance(selected, (SubtreeRange, LinearRange)):
        operand = selected.extract(state.tree)
    elif selected is None and _leaf_cursor(state).position == Position.SLOT:
        operand = EMPTY
    else:
        operand = None
    if operand is None or isinstance(operand, EditNode) and operand.kind in (*_STATEMENTS, Kind.UNIT, *_UNIT_PARTS):
        return _reject(state, "invalid_operand", "Выделите выражение или установите курсор в пустую позицию")
    fields = (EMPTY,) * (count - 1)
    element = EditNode(kind, (*heading, operand, *fields, *trailing), token)
    first_empty = len(heading) + (0 if operand == EMPTY else 1)
    cursor = (Cursor((first_empty,), Position.SLOT) if first_empty < len(element.children)
              else _at_edge(element, (), right=True))
    if isinstance(selected, LinearRange):
        return replace_selection(state, element, limits=limits, cursor=cursor)
    path = selected.address if isinstance(selected, SubtreeRange) else _leaf_cursor(state).address
    return _commit(state, path, element, replace(cursor, address=(*path, *cursor.address)), limits=limits)


def insert_infinite_bound(state: EditorState, *, limits: EvaluationLimits = DEFAULT_LIMITS) -> CommandResult:
    cursor = _leaf_cursor(state)
    path = state.selected.address if isinstance(state.selected, SubtreeRange) else cursor.address
    if path and (state.selected is None or isinstance(state.selected, SubtreeRange)):
        for depth in (len(path) - 1, len(path) - 2):
            if depth < 0:
                break
            node = get_at(state.tree, path[:depth])
            index = path[depth]
            if not (node.kind == Kind.INTEGRAL and index in (2, 3)
                    or node.kind == Kind.LIMIT and index == 2 and node.token is None
                    or node.kind == Kind.DISCRETE_RANGE and index == 3 and depth == len(path) - 1):
                continue
            bound = get_at(state.tree, path[:depth + 1])
            if depth == len(path) - 1 or (bound.kind == Kind.UNARY and bound.token == "-"):
                if isinstance(get_at(state.tree, path), Placeholder) or isinstance(state.selected, SubtreeRange):
                    element = name("infinity")
                    return _commit(state, path, element, _at_edge(element, path, right=True), limits=limits)
    return _reject(state, "invalid_infinite_bound", "Выберите пустую или выделенную границу, допускающую бесконечность")


_SOLVER_TEMPLATES = {
    Command.SOLVE: ("solve", 2),
    Command.SOLVE_SYMBOLIC: ("solve", 2),
    Command.NSOLVE_INITIAL: ("nsolve", 3),
    Command.NSOLVE_INTERVAL: ("nsolve", 4),
}


def insert_character(state: EditorState, character: str) -> EditorState:
    """Apply one character from the input method, preserving unfinished tokens."""
    if len(character) != 1:
        return state
    if (result := type_unit(state, character)) is not None:
        return result.state
    if character == "{":
        return insert_unit(state).state
    if character == " " and state.tree == name("unit") and _leaf_cursor(state).offset == 4:
        return declare_unit(state).state
    return insert_math_character(state, character)


def insert_math_character(state: EditorState, character: str) -> EditorState:
    """Insert a character once the current position has been routed to math input."""
    selected = state.selected
    if isinstance(selected, (IndexRange, MatrixRange)):
        return state
    if isinstance(selected, TextRange):
        return edit_text(state, selected, character).state
    if isinstance(selected, (SubtreeRange, LinearRange)):
        removed = delete_selection(state)
        if removed.issue is not None:
            return state
        inserted = insert_character(removed.state, character)
        return state if inserted is removed.state else inserted
    return _insert_leaf_character(state, character)


def execute(
    state: EditorState, command: Command, *, limits: EvaluationLimits = DEFAULT_LIMITS,
) -> CommandResult:
    if isinstance(state.selected, DefinitionParametersRange):
        return _reject(state, "invalid_operand", "Установите курсор внутри параметра или выделите выражение")
    if command in _SOLVER_TEMPLATES:
        if state.selected is not None:
            return _reject(state, "invalid_operand", "Установите курсор в пустую позицию")
        function, count = _SOLVER_TEMPLATES[command]
        trailing = (name("symbolic"),) if command == Command.SOLVE_SYMBOLIC else ()
        return _insert_calculus(state, Kind.CALL, count, None, limits, heading=(name(function),), trailing=trailing)
    if command == Command.TOGGLE_VECTORIZE_UNDEFINED:
        return toggle_vectorize_undefined(state, limits=limits)
    if command == Command.NAME_SUBSCRIPT:
        if state.selected is not None:
            if not isinstance(state.selected, SubtreeRange) or not isinstance(state.selected.extract(state.tree),EditNode) or state.selected.extract(state.tree).kind != Kind.NAME:
                return _reject(state,'invalid_name_subscript','Индекс имени требует имени или пустой позиции')
            state = state.move(state.selected.edge(state.tree,right=True))
        node = get_at(state.tree,_leaf_cursor(state).address)
        if isinstance(node,Placeholder):
            path = _leaf_cursor(state).address
            return _commit(state,path,name('_',draft=True),Cursor(path,Position.TEXT,0))
        if not isinstance(node,Placeholder) and (not isinstance(node,EditNode) or node.kind != Kind.NAME):
            return _reject(state,'invalid_name_subscript','Индекс имени требует имени')
        from .model import name_index_split
        path=_leaf_cursor(state).address
        split=name_index_split(node.token)
        if split>=0:
            return CommandResult(state.move(Cursor(path,Position.TEXT,split+1)))
        state=state.move(Cursor(path,Position.TEXT,len(node.token)))
        return CommandResult(insert_character(state,'_'))
    if (target := unit_range(state)) is not None:
        if command in (Command.FRACTION, Command.POWER, Command.OPEN, Command.CLOSE):
            return type_unit_at(state, command.value, target)
        return _reject(state, "invalid_unit_operation", "Операция не входит в грамматику физических единиц")
    selected = state.selected
    if isinstance(selected, (IndexRange, MatrixRange)):
        return _reject(state, "invalid_index_selection", "Команда требует одного выражения")
    if isinstance(selected, TextRange):
        return _reject(state, "partial_text_selection", "Выделите число или имя целиком для структурной команды")
    if isinstance(selected, LinearRange):
        fragment = selected.extract(state.tree)
        if fragment is None or command in (*_STATEMENT_COMMANDS, Command.CLOSE, Command.INDEX_CLOSE, Command.COMMA):
            return _reject(state, "unsafe_linear_range", "Для этой команды выделите самостоятельное выражение")
        wrapped = execute(EditorState.start(fragment).select_all(), command, limits=limits)
        if wrapped.issue is not None:
            return CommandResult(state, wrapped.issue)
        return replace_selection(state, wrapped.state.tree, limits=limits, cursor=wrapped.state.cursor)
    if command in _COMPARISONS:
        return _insert_infix(state, Kind.COMPARISON, command.value, limits=limits, selected=selected)
    if command in _BINARY:
        return _insert_infix(state, Kind.BINARY, command.value, limits=limits, selected=selected)
    if command == Command.FACTORIAL:
        return _insert_infix(state, Kind.FACTORIAL, None, limits=limits, selected=selected)
    if command == Command.RANGE:
        cursor = _leaf_cursor(state)
        if not cursor.address and cursor.position == Position.AFTER and isinstance(state.tree, EditNode) and state.tree.kind == Kind.ASSIGNMENT:
            state = state.move(_at_edge(state.tree.children[1], (1,), right=True))
            cursor = _leaf_cursor(state)
        for depth in range(len(cursor.address) - 1, -1, -1):
            parent = get_at(state.tree, cursor.address[:depth])
            if parent.kind in (Kind.GROUP, Kind.VECTORIZE):
                break
            if parent.kind == Kind.CALL:
                if len(parent.children) == 2 and cursor.address[depth] == 1:
                    break
                return _reject(state, "range_requires_group", _CALL_RANGE_GROUP)
            if parent.kind in CALCULUS_KINDS:
                return _reject(state, "range_requires_group", _CALL_RANGE_GROUP)
            if parent.kind in (Kind.MATRIX, Kind.INDEX):
                return _reject(state, 'range_requires_group', 'Вложенный диапазон требует скобок или range()')
        if isinstance(get_at(state.tree, cursor.address), Placeholder):
            return _commit(state, cursor.address, EditNode(Kind.RANGE, (EMPTY, EMPTY)),
                           Cursor((*cursor.address, 0), Position.SLOT), limits=limits)
        return _insert_infix(state, Kind.RANGE, None, limits=limits, selected=selected)
    if selected is not None and command in (*_STATEMENT_COMMANDS, Command.CLOSE, Command.INDEX_CLOSE, Command.COMMA):
        result = execute(state.move(selected.edge(state.tree, right=True)), command, limits=limits)
        return CommandResult(state, result.issue) if result.issue is not None else result
    if selected is not None and command in (Command.TRUE, Command.FALSE):
        return replace_selection(state, EditNode(Kind.BOOLEAN, token=command == Command.TRUE), limits=limits)
    if command in _STATEMENT_COMMANDS:
        return _statement(state, command, limits)
    if command == Command.CLOSE:
        return _close(state, limits)
    if command == Command.INDEX_CLOSE:
        return _close_index(state, limits)
    if command == Command.COMMA:
        return _next_argument(state, limits)
    return _insert_at_cursor(state, command, limits, selected=selected)


def _insert_at_cursor(
    state: EditorState, command: Command, limits: EvaluationLimits, *, selected: SubtreeRange | None,
) -> CommandResult:
    cursor = _leaf_cursor(state) if selected is None else selected.edge(state.tree, right=True)
    path = cursor.address
    current = get_at(state.tree, path)
    if isinstance(current, EditNode) and current.kind == Kind.UNIT:
        return _reject(state, "invalid_position", "Структурная команда требует математическое выражение")
    if isinstance(current, Placeholder) or selected is not None and current.kind not in _STATEMENTS:
        operand = current
    else:
        operand = _finished_operand(current, cursor)
        if command == Command.NOT and (
            cursor.position == Position.BEFORE or cursor.position == Position.TEXT and cursor.offset == 0
        ):
            operand = current
        if operand is None:
            return _reject(state, "invalid_operand", "Установите курсор в пустую позицию или на границу операнда")

    first = (*path, 0)
    destination = _at_edge(operand, first, right=True)
    match command:
        case Command.INDEX_OPEN:
            if isinstance(operand, Placeholder):
                return _reject(state, "invalid_operand", "Перед индексом требуется выражение")
            element = indexed(operand, EMPTY)
            destination = Cursor((*path, 1), Position.SLOT)
        case Command.OPEN if selected is None and isinstance(operand, EditNode) and operand.kind == Kind.NAME:
            if path == (1,) and state.tree.kind == Kind.SYMBOLIC_RESULT:
                operation = SYMBOLIC_TRANSFORMATIONS.get(operand.token)
                if operation is None:
                    return _reject(state, "unknown_symbolic_transformation", "Неизвестное преобразование над стрелкой")
                count = len(operation.parameters) - 1
                if not count:
                    return _reject(state, "argument_count", "Это преобразование записывается без скобок")
                element = call(operand, (EMPTY,) * count)
                destination = Cursor((*path, 1), Position.SLOT)
            elif operand.token == Command.VECTORIZE.value:
                element = EditNode(Kind.VECTORIZE, (EMPTY,))
                destination = Cursor(first, Position.SLOT)
            else:
                element = call(operand, (EMPTY,))
                destination = Cursor((*path, 1), Position.SLOT)
        case Command.OPEN:
            element = group(operand)
        case Command.VECTORIZE | Command.VECTORIZE_UNDEFINED:
            token = "undefined" if command == Command.VECTORIZE_UNDEFINED else None
            element = EditNode(Kind.VECTORIZE, (operand,), token)
        case Command.SQUARE_ROOT:
            element = square_root(operand)
        case Command.ROOT:
            element = root(operand)
            if isinstance(operand, EditNode):
                destination = Cursor((*path, 1), Position.SLOT)
        case Command.NOT:
            element = EditNode(Kind.UNARY, (operand,), command.value)
        case Command.TRUE | Command.FALSE if isinstance(operand, Placeholder):
            element = EditNode(Kind.BOOLEAN, token=command == Command.TRUE)
            destination = Cursor(path, Position.AFTER)
        case Command.TRUE | Command.FALSE:
            return _reject(state, "invalid_position", "Для логической константы нужна пустая позиция")
        case _:
            raise ValueError(f"Unknown structural command: {command}")
    return _commit(state, path, element, destination, limits=limits)


def _statement(state: EditorState, command: Command, limits: EvaluationLimits) -> CommandResult:
    cursor = _leaf_cursor(state)
    if command in _RESULT_COMMANDS and isinstance(state.tree, EditNode) and state.tree.kind in _RESULT_KINDS:
        kind = _RESULT_COMMANDS[command]
        expression = state.tree.children[0]
        if state.tree.kind == kind:
            if kind == Kind.SYMBOLIC_RESULT:
                return CommandResult(state)
            return _reject(state, "invalid_result_target", "Выражение уже содержит оператор результата")
        if kind == Kind.SYMBOLIC_RESULT and isinstance(expression, EditNode) and expression.kind == Kind.ASSIGNMENT:
            return _reject(state, "invalid_symbolic_result", "Оператор -> требует отдельное выражение без присваивания")
        at_suffix_end = (len(state.tree.children) == 2
                         and cursor == _at_edge(state.tree.children[1], (1,), right=True))
        if cursor == Cursor((), Position.AFTER) or cursor == _at_edge(expression, (0,), right=True) or at_suffix_end:
            return _commit(state, (), EditNode(kind, (expression,)), Cursor((), Position.AFTER), limits=limits)
        return _reject(state, "invalid_position", "Установите курсор в конце выражения")
    if (command == Command.RESULT and cursor.address == () and cursor.position == Position.AFTER
            and isinstance(state.tree, EditNode) and state.tree.kind == Kind.ASSIGNMENT):
        cursor = _at_edge(state.tree.children[1], (1,), right=True)
    path = cursor.address
    current = get_at(state.tree, path)
    operand = _finished_operand(current, cursor)
    if operand is None:
        return _reject(state, "invalid_operand", "Завершите выражение и установите курсор в его конце")
    if (
        command == Command.ASSIGN and path == (0,) and state.tree.kind == Kind.UNIT_DEFINITION
        and operand.kind == Kind.NAME
    ):
        return _commit(state, (0,), operand, _at_edge(state.tree.children[1], (1,)), limits=limits)
    if command in _RESULT_COMMANDS:
        if command == Command.SYMBOLIC_RESULT and isinstance(state.tree, EditNode) and state.tree.kind in _STATEMENTS:
            return _reject(state, "invalid_symbolic_result", "Оператор -> требует отдельное выражение без присваивания")
        if isinstance(state.tree, EditNode) and state.tree.kind in (Kind.DEFINITION, Kind.UNIT_DEFINITION):
            return _reject(state, "invalid_result_target", "Результат доступен для выражения или присваивания значения")
        for depth in range(len(path), 0, -1):
            parent = get_at(state.tree, path[:depth - 1])
            if not (_linear_parent(parent, path[depth - 1]) or
                    parent.kind == Kind.RANGE and path[depth - 1] == len(parent.children) - 1 or
                    depth == 1 and parent.kind == Kind.ASSIGNMENT and path[0] == 1):
                return _reject(state, "invalid_position", "Выйдите из вложенной области перед вставкой результата")
        expression = replace_at(state.tree, path, operand)
        element = EditNode(_RESULT_COMMANDS[command], (expression,))
        return _commit(state, (), element, Cursor((), Position.AFTER), limits=limits)

    if operand.kind in (Kind.BUILTIN_CONSTANT, Kind.CONSTANT):
        return _reject(state, "invalid_assignment_target", "Встроенная константа недопустима как цель присваивания")
    if path or operand.kind not in (Kind.NAME, Kind.CALL, Kind.INDEX):
        return _reject(state, "invalid_definition", "Присваивание требует имя или законченный заголовок функции")
    if operand.kind in (Kind.NAME, Kind.INDEX):
        if operand.kind == Kind.INDEX and (
            not isinstance(operand.children[0], EditNode) or operand.children[0].kind != Kind.NAME
        ):
            return _reject(state, "invalid_index_target", "Цель присваивания по индексу требует имени матрицы")
        element = EditNode(Kind.ASSIGNMENT, (operand, EMPTY))
    else:
        if any(not isinstance(child, EditNode) or child.kind != Kind.NAME for child in operand.children):
            return _reject(state, "invalid_parameter", "Заполните параметры заголовка допустимыми именами")
        element = EditNode(Kind.DEFINITION, (*operand.children, EMPTY))
    # Validate the signature with the same AST checks as any other finished formula.
    signature = replace_at(element, (len(element.children) - 1,), number("0"))
    if (issue := to_ast(signature, limits=limits).issue) is not None:
        return CommandResult(state, issue)
    return _commit(state, (), element, Cursor((len(element.children) - 1,), Position.SLOT), limits=limits)


def _close(state: EditorState, limits: EvaluationLimits) -> CommandResult:
    path = state.cursor.address
    for depth in range(len(path) - 1, -1, -1):
        address = path[:depth]
        parent = get_at(state.tree, address)
        if parent.kind in (Kind.MATRIX, Kind.INDEX):
            break
        if parent.kind in (Kind.GROUP, Kind.CALL, Kind.CONVERT_UNIT, Kind.CONSTANT, Kind.VECTORIZE, *CALCULUS_KINDS):
            if parent.kind == Kind.CALL and path[depth] == 0:
                break
            destination = Cursor(address, Position.AFTER)
            if parent.kind == Kind.CALL and parent.children[0] == name("const") and len(parent.children) == 2:
                argument = parent.children[1]
                if isinstance(argument, EditNode) and argument.kind == Kind.NAME and not argument.draft:
                    constant = builtin_constant(argument.token)
                    element = (EditNode(Kind.BUILTIN_CONSTANT, token=constant.identifier) if constant is not None
                               else EditNode(Kind.CONSTANT, (argument,)))
                    return _commit(state, address, element, destination, limits=limits)
            if parent.kind == Kind.CONSTANT:
                argument = parent.children[0]
                if isinstance(argument, EditNode) and not argument.draft and (item := builtin_constant(argument.token)):
                    return _commit(state, address, EditNode(Kind.BUILTIN_CONSTANT, token=item.identifier), destination,
                                   limits=limits)
            if (
                parent.kind == Kind.CALL and len(parent.children) == 2
                and state.cursor == Cursor((*address, 1), Position.SLOT)
                and not (address == (1,) and state.tree.kind == Kind.SYMBOLIC_RESULT)
            ):
                return _commit(state, address, replace(parent, children=parent.children[:1]), destination, limits=limits)
            current = get_at(state.tree, path)
            finished = _finished_operand(current, _leaf_cursor(state))
            element = parent if finished is None or finished is current else replace_at(parent, path[depth:], finished)
            if element.kind == Kind.CALL and isinstance(element.children[0], EditNode):
                notation = element.children[0].token
                if (arity := DERIVATIVE_ARITY.get(notation)) is not None and len(element.children) - 1 in (arity, arity + 1):
                    element = EditNode(Kind.DERIVATIVE, element.children[1:], notation)
                elif notation == "integrate" and len(element.children) in (3, 5):
                    element = EditNode(Kind.INTEGRAL, element.children[1:])
                elif notation == "lim" and len(element.children) in (4, 5):
                    direction = None
                    if len(element.children) == 5:
                        marker = element.children[4]
                        if not isinstance(marker, EditNode) or marker.kind != Kind.NAME or marker.token not in LIMIT_DIRECTIONS:
                            return _reject(state, "invalid_limit_direction", "Направление предела должно быть left или right")
                        direction = marker.token
                    element = EditNode(Kind.LIMIT, element.children[1:4], direction)
                elif notation in DISCRETE_OPERATORS and len(element.children) == 5:
                    element = EditNode(Kind.DISCRETE_RANGE, element.children[1:], notation)
            if element is not parent:
                return _commit(state, address, element, destination, limits=limits)
            return CommandResult(state.move(destination))
    return _reject(state, "no_open_delimiter", "Курсор находится вне скобок или аргументов вызова")


def _next_argument(state: EditorState, limits: EvaluationLimits) -> CommandResult:
    path = state.cursor.address
    for depth in range(len(path) - 1, -1, -1):
        address = path[:depth]
        parent = get_at(state.tree, address)
        if parent.kind == Kind.RANGE:
            if address and get_at(state.tree, address[:-1]).kind in (Kind.CALL, Kind.VECTORIZE, *CALCULUS_KINDS):
                return _reject(state, "range_requires_group", _CALL_RANGE_GROUP)
            index = path[depth]
            if index != 1:
                return _reject(state, 'invalid_range_step', 'Шаг указывается после конца диапазона')
            current = get_at(state.tree, path)
            finished = _finished_operand(current, _leaf_cursor(state))
            element = parent if finished is None or finished is current else replace_at(parent, path[depth:], finished)
            if len(element.children) == 2:
                element = EditNode(Kind.RANGE, (*element.children, EMPTY))
            return _commit(state, address, element, _at_edge(element.children[2], (*address, 2)), limits=limits)
        if parent.kind in (Kind.GROUP, Kind.MATRIX, Kind.VECTORIZE):
            break
        if parent.kind == Kind.CONVERT_UNIT and path[depth] == 0:
            unit = parent.children[1]
            target = (*address, 1)
            if isinstance(unit, EditNode):
                target = (*target, 0)
                unit = unit.children[0]
            return CommandResult(state.move(_at_edge(unit, target)))
        if parent.kind not in (Kind.CALL, Kind.INDEX, *CALCULUS_KINDS):
            continue
        index = path[depth]
        if index == 0 and parent.kind in (Kind.CALL, Kind.INDEX):
            break
        if parent.kind == Kind.CALL and len(parent.children) == 2:
            argument = parent.children[1]
            if isinstance(argument, EditNode) and argument.kind == Kind.RANGE:
                return _reject(state, "range_requires_group", _CALL_RANGE_GROUP)
        if parent.kind == Kind.INDEX and index == 2:
            return _reject(state, "matrix_index_count", "Допускается не более двух индексов")
        next_path = (*address, index + 1)
        current = get_at(state.tree, path)
        cursor = _leaf_cursor(state)
        finished = _finished_operand(current, cursor)
        element = parent if finished is None or finished is current else replace_at(parent, path[depth:], finished)
        if index + 1 < len(element.children):
            destination = _at_edge(element.children[index + 1], next_path)
        else:
            if address == (1,) and state.tree.kind == Kind.SYMBOLIC_RESULT:
                return _reject(state, "argument_count", "Все дополнительные позиции уже созданы")
            if parent.kind == Kind.DERIVATIVE:
                if len(element.children) > DERIVATIVE_ARITY[element.token]:
                    return _reject(state, "argument_count", "Позиция порядка уже создана")
                element = replace(element, children=(*element.children, EMPTY))
            elif parent.kind == Kind.INTEGRAL:
                if len(element.children) == 4:
                    return _reject(state, "argument_count", "Оба предела уже добавлены")
                element = replace(element, children=(*element.children, EMPTY, EMPTY))
            elif parent.kind == Kind.INDEX:
                element = indexed(*element.children, EMPTY)
            elif parent.kind in (Kind.LIMIT, Kind.DISCRETE_RANGE):
                return _reject(state, "argument_count", "Все позиции оператора уже созданы")
            else:
                element = replace(element, children=(*element.children, EMPTY))
            destination = Cursor(next_path, Position.SLOT)
        return _commit(state, address, element, destination, limits=limits)
    return _reject(state, "no_argument", "Запятая доступна внутри аргументов вызова и индексов")


def _close_index(state: EditorState, limits: EvaluationLimits) -> CommandResult:
    path = state.cursor.address
    for depth in range(len(path) - 1, -1, -1):
        address = path[:depth]
        parent = get_at(state.tree, address)
        if parent.kind in (Kind.GROUP, Kind.CALL, Kind.MATRIX, Kind.VECTORIZE, *CALCULUS_KINDS):
            break
        if parent.kind == Kind.INDEX and path[depth]:
            current = get_at(state.tree, path)
            finished = _finished_operand(current, _leaf_cursor(state))
            destination = Cursor(address, Position.AFTER)
            if finished is not None and finished is not current:
                return _commit(state, path, finished, destination, limits=limits)
            return CommandResult(state.move(destination))
    return _reject(state, "no_open_delimiter", "Курсор находится вне индексного выражения")


def delete_selection(state: EditorState) -> CommandResult:
    selected = state.selected
    if isinstance(selected, DefinitionParametersRange):
        return remove_definition_parameters(state, selected.address)
    if selected is not None and (result := delete_unit(state, backward=True)) is not None:
        return result
    return replace_selection(state, "" if isinstance(selected, TextRange) else EMPTY)


def delete(state: EditorState, *, backward: bool) -> CommandResult:
    selected = state.selected
    if isinstance(selected, SubtreeRange):
        node = get_at(state.tree, selected.address)
        if isinstance(node, EditNode) and node.kind == Kind.VECTORIZE:
            return remove_vectorization(state, selected.address)
    if selected is not None:
        return delete_selection(state)
    cursor = state.cursor
    if not backward and isinstance(state.tree, EditNode) and state.tree.kind in _RESULT_KINDS:
        operand = state.tree.children[0]
        edge = _at_edge(operand, (0,), right=True)
        if cursor == edge or cursor == editing_context(state.tree, edge):
            return _commit(state, (), operand, replace(cursor, address=cursor.address[1:]))
    if backward == (cursor.position == Position.PARAMETERS_AFTER):
        if (definition := parameters_owner(state.tree, cursor)) is not None:
            parameters = get_at(state.tree, definition).children[1:-1]
            if all(isinstance(parameter, Placeholder) for parameter in parameters):
                return remove_definition_parameters(state, definition)
            return _reject(state, "parameters_not_selected", "Сначала выделите список параметров")
    if (result := delete_unit(state, backward=backward)) is not None:
        return result
    if state.cursor.position == Position.DIRECTION:
        return insert_limit(state)
    if (backward and state.cursor == Cursor((), Position.AFTER) and isinstance(state.tree, EditNode)
            and state.tree.kind == Kind.SYMBOLIC_RESULT and len(state.tree.children) == 2):
        return set_symbolic_operator(state)
    edited = delete_character(state, backward=backward)
    if edited is not state:
        return CommandResult(edited)
    path = cursor.address
    if backward and (cursor.position == Position.BEFORE or cursor.position == Position.TEXT and cursor.offset == 0):
        for depth in range(len(path) - 1, -1, -1):
            address, index = path[:depth], path[depth]
            parent = get_at(state.tree, address)
            child_path = path[:depth + 1]
            edge = _at_edge(parent.children[index], child_path)
            if cursor != edge and cursor != editing_context(state.tree, edge):
                break
            if (parent.kind == Kind.UNARY and parent.token in ("+", "-")
                    or parent.kind == Kind.BINARY and index == 1 and parent.children[0] == EMPTY):
                destination = replace(cursor, address=(*address, *path[depth + 1:]))
                return _commit(state, address, parent.children[index], destination)
    if cursor.position == Position.SLOT and path:
        address, index = path[:-1], path[-1]
        parent = get_at(state.tree, address)
        if parent.kind == Kind.DEFINITION and 0 < index < len(parent.children) - 1:
            if len(parent.children) == 3:
                return remove_definition_parameters(state, address)
            element = replace(parent, children=parent.children[:index] + parent.children[index + 1:])
            return _commit(state, address, element, _at_edge(element.children[index], path))
        if parent.kind == Kind.CALL and index:
            if address == (1,) and state.tree.kind == Kind.SYMBOLIC_RESULT:
                return CommandResult(state)
            element = replace(parent, children=parent.children[:index] + parent.children[index + 1:])
            destination = (
                _at_edge(element.children[index], path) if index < len(element.children)
                else Cursor(address, Position.AFTER)
            )
            return _commit(state, address, element, destination)
        if parent.kind == Kind.INDEX and index == 2:
            element = indexed(*parent.children[:2])
            return _commit(state, address, element, _at_edge(element.children[1], (*address, 1), right=True))
        if parent.kind == Kind.DERIVATIVE and index == DERIVATIVE_ARITY[parent.token]:
            element = replace(parent, children=parent.children[:-1])
            return _commit(state, address, element, Cursor(address, Position.AFTER))
        if parent.kind == Kind.INTEGRAL and index >= 2 and parent.children[2:] == (EMPTY, EMPTY):
            element = replace(parent, children=parent.children[:2])
            return _commit(state, address, element, Cursor(address, Position.AFTER))
        if parent.kind == Kind.VECTORIZE:
            return CommandResult(state)
    elif cursor.position == (Position.AFTER if backward else Position.BEFORE):
        address = path
    else:
        return CommandResult(state)
    node = get_at(state.tree, address)
    if isinstance(node, EditNode) and node.kind == Kind.VECTORIZE:
        return remove_vectorization(state, address)
    element = _without_operator(node, leading=not backward)
    if element is None:
        return CommandResult(state)
    return _commit(state, address, element, _at_edge(element, address, right=backward))


def _without_operator(node: Editable, *, leading: bool = False) -> Editable | None:
    if isinstance(node, Placeholder):
        return None
    children = node.children
    match node.kind:
        case Kind.UNARY if leading and node.token in ("+", "-"):
            return children[0]
        case Kind.BUILTIN_CONSTANT:
            return EMPTY
        case (Kind.FACTORIAL | Kind.RESULT | Kind.SYMBOLIC_RESULT
              | Kind.DERIVATIVE | Kind.INTEGRAL | Kind.LIMIT | Kind.DISCRETE_RANGE):
            return children[0]
        case Kind.BINARY | Kind.COMPARISON | Kind.ASSIGNMENT:
            filled = [child for child in children if not isinstance(child, Placeholder)]
            if len(filled) < 2:
                return filled[0] if filled else EMPTY
        case Kind.GROUP | Kind.SQRT | Kind.UNARY if isinstance(children[0], Placeholder):
            return EMPTY
        case Kind.ROOT if isinstance(children[1], Placeholder):
            return children[0]
        case Kind.CALL if len(children) == 1:
            return children[0]
        case Kind.RANGE if len(children) == 3 and isinstance(children[2], Placeholder):
            return EditNode(Kind.RANGE, children[:2])
        case Kind.RANGE if sum(not isinstance(child, Placeholder) for child in children) <= 1:
            return next((child for child in children if not isinstance(child, Placeholder)), EMPTY)
        case Kind.INDEX if all(isinstance(child, Placeholder) for child in children[1:]):
            return children[0]
        case Kind.DEFINITION if isinstance(children[-1], Placeholder):
            return call(children[0], children[1:-1])
    return None


_PUNCTUATION = {command.value: command for command in Command if len(command.value) == 1 and command != Command.NAME_SUBSCRIPT}
_PUNCTUATION['.'] = Command.RANGE
_PAIRS = {"=": Command.EQUAL, "!": Command.NOT_EQUAL, "<": Command.LESS_EQUAL, ">": Command.GREATER_EQUAL}


@dataclass(frozen=True)
class PunctuationPrefix:
    symbol: str
    before: EditorState
    result: CommandResult
    recorded: bool = False


def punctuation(
    state: EditorState, symbol: str, prefix: PunctuationPrefix | None = None,
) -> tuple[CommandResult, PunctuationPrefix | None]:
    """Adjacent punctuation can replace a provisional single-key action."""
    if symbol == '.' and prefix is not None and prefix.symbol == '.' and prefix.result.state is state:
        return execute(prefix.before, Command.RANGE), None
    if symbol == '>' and prefix is not None and prefix.symbol == '-' and prefix.result.state is state:
        return execute(prefix.before, Command.SYMBOLIC_RESULT), None
    if symbol in ('.', '-'):
        result = CommandResult(insert_character(state, symbol))
        return result, PunctuationPrefix(symbol, state, result)
    if symbol == "=" and prefix is not None and prefix.symbol in (*_PAIRS, ':') and prefix.result.state is state:
        if prefix.symbol == ":":
            return prefix.result, None
        return execute(prefix.before, _PAIRS[prefix.symbol]), None
    result = execute(state, _PUNCTUATION[symbol])
    pending = PunctuationPrefix(symbol, state, result) if symbol in (*_PAIRS, ":") else None
    return result, pending


def is_punctuation(symbol: str) -> bool:
    return symbol == '-' or symbol in _PUNCTUATION
