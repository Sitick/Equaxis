"""Commands on unit slots and their lexemes in the ordinary formula tree."""

from dataclasses import dataclass

from equaxis.engine import EngineError
from equaxis.engine.limits import DEFAULT_LIMITS, EvaluationLimits
from equaxis.units.parser import UnitSyntax, UnitSyntaxKind, parse_unit_draft, parse_unit_syntax
from equaxis.units.constants import builtin_constant

from .cursor import Cursor, Position, _at_edge, _is_text, editing_context, positions
from .editing import CommandResult, EditorState, _commit, _finished_operand, _leaf_cursor, replace_selection
from .model import (
    EMPTY, Address, Editable, EditIssue, EditNode, Kind, Placeholder,
    get_at, name, unit_draft,
)
from .selection import SubtreeRange, TextRange


def unit_path(tree: Editable, address: Address) -> Address | None:
    node = tree
    for depth in range(len(address) + 1):
        if isinstance(node, EditNode) and node.kind == Kind.UNIT:
            return address[:depth]
        if depth < len(address):
            node = node.children[address[depth]]
    return None


def _syntax(node: EditNode) -> UnitSyntax | None:
    try:
        return parse_unit_draft(node.token)[0] if node.draft else parse_unit_syntax(node.token)
    except EngineError:
        return None


def _spans(node: EditNode, path: Address) -> dict[Address, UnitSyntax]:
    syntax = _syntax(node)
    pending = [((*path, 0), syntax)] if syntax is not None else []
    spans = {}
    while pending:
        branch, part = pending.pop()
        spans[branch] = part
        pending.extend(((*branch, index), child) for index, child in enumerate(part.children))
    return spans


def _offsets(source: str, part: UnitSyntax) -> tuple[int, ...]:
    start, end = part.span.start, part.span.end
    return (start, *(i + 1 for i in range(start, end) if not source[i].isspace()))


@dataclass(frozen=True)
class UnitRange:
    path: Address
    start: int
    end: int
    whole: bool = False
    exponent: bool = False


def _exponent(tree: Editable, path: Address, address: Address) -> bool:
    return any(
        get_at(tree, address[:depth]).kind == Kind.UNIT_POWER and address[depth] == 1
        for depth in range(len(path), len(address))
    )


def unit_range(state: EditorState) -> UnitRange | None:
    selected = state.selected
    if selected is not None and not isinstance(selected, (SubtreeRange, TextRange)):
        return None
    address = selected.address if selected is not None else state.cursor.address
    if (path := unit_path(state.tree, address)) is None:
        return None
    node = get_at(state.tree, path)
    exponent = _exponent(state.tree, path, address)
    part = _spans(node, path).get(address) if address != path else None
    start, end = (part.span.start, part.span.end) if part is not None else (0, len(node.token))
    if isinstance(selected, SubtreeRange):
        return UnitRange(path, start, end, address == path, exponent)
    if isinstance(selected, TextRange) or state.cursor.position == Position.TEXT:
        offsets = _offsets(node.token, part) if part is not None else range(start, end + 1)
        if isinstance(selected, TextRange):
            return UnitRange(path, offsets[selected.start], offsets[selected.end], exponent=exponent)
        offset = offsets[state.cursor.offset]
    else:
        offset = end if state.cursor.position == Position.AFTER else start
    return UnitRange(path, offset, offset, exponent=exponent)


def _issue(state: EditorState, code: str, message: str) -> CommandResult:
    return CommandResult(state, EditIssue(code, message, state.cursor.address))


def _destination(node: EditNode, path: Address, offset: int) -> Cursor:
    best = None
    for address, part in _spans(node, path).items():
        if not part.span.start <= offset <= part.span.end:
            continue
        if part.kind == UnitSyntaxKind.SLOT:
            return Cursor(address, Position.SLOT)
        if part.kind in (UnitSyntaxKind.SYMBOL, UnitSyntaxKind.INTEGER):
            offsets = _offsets(node.token, part)
            index = min(range(len(offsets)), key=lambda i: abs(offsets[i] - offset))
            best = Cursor(address, Position.TEXT, index)
        elif offset == part.span.end and best is None:
            best = Cursor(address, Position.AFTER)
    return best or Cursor(path, Position.AFTER if offset else Position.BEFORE)


def replace_unit_text(
    state: EditorState, target: UnitRange, text: str, *, limits: EvaluationLimits = DEFAULT_LIMITS,
) -> CommandResult:
    original = get_at(state.tree, target.path).token
    try:
        unit = unit_draft(original[:target.start] + text + original[target.end:])
    except EngineError as error:
        diagnostic = error.diagnostic
        return _issue(state, diagnostic.code, diagnostic.message)
    destination = _destination(unit, target.path, target.start + len(text))
    return _commit(state, target.path, unit, destination, limits=limits)


def paste_unit_fragment(
    state: EditorState, target: UnitRange, source: str, *,
    operand: Address | None = None, limits: EvaluationLimits = DEFAULT_LIMITS,
) -> CommandResult:
    if target.exponent or target.whole:
        return replace_unit_text(state, target, source, limits=limits)
    try:
        syntax, _ = parse_unit_draft(source)
    except EngineError:
        # Some fragments, such as a numerator of an exponent, are only valid in their destination.
        return replace_unit_text(state, target, source, limits=limits)
    composite = syntax.kind in (UnitSyntaxKind.GROUP, UnitSyntaxKind.POWER, UnitSyntaxKind.PRODUCT, UnitSyntaxKind.QUOTIENT)
    if composite:
        if operand is None and isinstance(state.selected, SubtreeRange):
            operand = state.selected.address
        elif operand is None and state.selected is None and state.cursor.position == Position.SLOT:
            operand = state.cursor.address
        if operand is None:
            return _issue(state, "invalid_unit_clipboard", "Для составной единицы выделите операнд целиком или пустой слот")
        parent = get_at(state.tree, operand[:-1])
        if (
            parent.kind == Kind.UNIT_POWER and operand[-1] == 0 and syntax.kind != UnitSyntaxKind.GROUP
            or parent.kind in (Kind.UNIT_PRODUCT, Kind.UNIT_QUOTIENT) and operand[-1] == 1
            and syntax.kind in (UnitSyntaxKind.PRODUCT, UnitSyntaxKind.QUOTIENT)
        ):
            source = f"({source})"
    return replace_unit_text(state, target, source, limits=limits)


def type_unit(state: EditorState, character: str) -> CommandResult | None:
    if (target := unit_range(state)) is None:
        return None
    return type_unit_at(state, character, target)


def type_unit_at(state: EditorState, character: str, target: UnitRange) -> CommandResult:
    if character == "}":
        return close_unit(state, target.path)
    if character == ")" and state.cursor == Cursor(target.path, Position.AFTER):
        parent = get_at(state.tree, target.path[:-1])
        if parent.kind == Kind.CONVERT_UNIT:
            return CommandResult(state.move(Cursor(target.path[:-1], Position.AFTER)))
    if character == "{":
        return _issue(state, "invalid_unit_attachment", "В этой позиции уже есть область единицы")
    if character in "·−":
        character = {"·": "*", "−": "-"}[character]
    return replace_unit_text(state, target, character)


def close_unit(state: EditorState, path: Address) -> CommandResult:
    unit = get_at(state.tree, path)
    if unit.draft or _syntax(unit) is None:
        return _issue(state, "incomplete_unit", "Завершите выражение физической единицы")
    parent = get_at(state.tree, path[:-1])
    if parent.kind == Kind.CONVERT_UNIT:
        return CommandResult(state.move(Cursor(path, Position.AFTER)))
    return CommandResult(state.move(Cursor(path[:-1], Position.AFTER)))


def complete_unit_token(state: EditorState, source: str) -> CommandResult:
    path = unit_path(state.tree, state.cursor.address)
    if path is None:
        return _issue(state, "invalid_position", "Установите курсор в области физической единицы")
    unit = get_at(state.tree, path)
    part = _spans(unit, path).get(state.cursor.address)
    if part is None or part.kind != UnitSyntaxKind.SYMBOL:
        return _issue(state, "invalid_position", "Требуется идентификатор физической единицы")
    return paste_unit_fragment(
        state, UnitRange(path, part.span.start, part.span.end, exponent=_exponent(state.tree, path, state.cursor.address)),
        source, operand=state.cursor.address,
    )


def unit_prefix(state: EditorState) -> str | None:
    if state.selected is not None or state.cursor.position != Position.TEXT:
        return None
    node = get_at(state.tree, state.cursor.address)
    if node.kind == Kind.UNIT_SYMBOL and state.cursor.offset == len(node.token):
        return node.token if node.token != "1" else None
    return None


def unit_tab(state: EditorState, *, forward: bool) -> Cursor | None:
    path = unit_path(state.tree, state.cursor.address)
    if path is None:
        return None
    unit = get_at(state.tree, path)
    stops = positions(unit)
    current = Cursor(state.cursor.address[len(path):], state.cursor.position, state.cursor.offset)
    index = stops.index(current)
    candidates = stops[index + 1:] if forward else reversed(stops[:index])
    for stop in candidates:
        node = get_at(unit, stop.address)
        if stop.address != current.address and (
            stop.position == Position.SLOT
            or _is_text(node) and stop.position == Position.TEXT and stop.offset == (0 if forward else len(node.token))
        ):
            return Cursor((*path, *stop.address), stop.position, stop.offset)
    if forward:
        return Cursor(path[:-1], Position.AFTER)
    parent = get_at(state.tree, path[:-1])
    return _at_edge(parent.children[0], (*path[:-1], 0), right=True)


def _detach_unit(state: EditorState, path: Address, attachment: EditNode) -> CommandResult:
    value = attachment.children[0]
    return _commit(state, path, value, _at_edge(value, path, right=True))


def _empty_unit(unit: Editable) -> bool:
    return isinstance(unit, Placeholder) or (unit.kind == Kind.UNIT and isinstance(unit.children[0], Placeholder))


def delete_unit(state: EditorState, *, backward: bool) -> CommandResult | None:
    cursor = state.cursor
    target = unit_range(state)
    if target is None and backward and state.selected is None and cursor.position == Position.AFTER:
        outside = editing_context(state.tree, cursor)
        attachment = get_at(state.tree, outside.address)
        if isinstance(attachment, EditNode) and attachment.kind == Kind.ATTACH_UNIT:
            path = (*outside.address, 1)
            unit = attachment.children[1]
            if _empty_unit(unit):
                return _detach_unit(state, outside.address, attachment)
            # The closing brace is implicit on the sheet. Backspace reaches the last unit character.
            cursor = Cursor(path, Position.AFTER)
            target = unit_range(state.move(cursor))
    if target is None and not backward and state.selected is None and cursor.address and cursor.address[-1] == 0:
        path = cursor.address[:-1]
        parent = get_at(state.tree, path)
        if (parent.kind == Kind.ATTACH_UNIT and cursor == _at_edge(parent.children[0], cursor.address, right=True)
                and _empty_unit(parent.children[1])):
            return _detach_unit(state, path, parent)
    if target is None:
        return None
    path = target.path
    original = get_at(state.tree, path)
    at_empty_edge = (state.selected is None and cursor.address == path and _empty_unit(original)
                     and cursor.position == (Position.AFTER if backward else Position.BEFORE))
    if target.whole or at_empty_edge:
        parent = get_at(state.tree, path[:-1])
        if parent.kind == Kind.ATTACH_UNIT:
            return _detach_unit(state, path[:-1], parent)
    if state.selected is not None:
        return replace_unit_text(state, target, "")
    address = cursor.address
    node = get_at(state.tree, address)
    if isinstance(node, EditNode):
        if node.kind == Kind.UNIT_SYMBOL and cursor.offset == (0 if backward else len(node.token)):
            return CommandResult(state)
        if node.kind == Kind.UNIT_POWER and backward and cursor.position == Position.AFTER:
            spans = _spans(original, path)
            start = spans[(*address, 0)].span.end
            return replace_unit_text(state, UnitRange(path, start, target.end), "")
    start = target.start - int(backward)
    end = start + 1
    if not 0 <= start < end <= len(original.token):
        return CommandResult(state)
    return replace_unit_text(state, UnitRange(path, start, end), "")


def _operand(state: EditorState) -> tuple[Address, Editable] | None:
    if isinstance(state.selected, SubtreeRange):
        path = state.selected.address
        node = get_at(state.tree, path)
        return path, node
    if state.selected is not None:
        return None
    cursor = _leaf_cursor(state)
    node = get_at(state.tree, cursor.address)
    if isinstance(node, Placeholder):
        return cursor.address, node
    finished = _finished_operand(node, cursor)
    return (cursor.address, finished) if finished is not None else None


def insert_unit(state: EditorState, source: str = "", *, convert: bool = False) -> CommandResult:
    if (target := unit_range(state)) is not None:
        if not source:
            return type_unit_at(state, "{", target)
        if state.selected is None:
            node = get_at(state.tree, state.cursor.address)
            if isinstance(node, EditNode) and node.kind == Kind.UNIT_SYMBOL:
                return complete_unit_token(state, source)
            if state.cursor.address == target.path:
                target = UnitRange(target.path, 0, len(node.token), whole=True)
        return paste_unit_fragment(state, target, source)
    operand = _operand(state)
    if operand is None:
        return _issue(state, "invalid_position", "Установите курсор после операнда или выделите его целиком")
    path, node = operand
    try:
        unit = unit_draft(source)
    except EngineError as error:
        return _issue(state, error.diagnostic.code, error.diagnostic.message)
    if path and path[-1] == 2 and isinstance(node, Placeholder):
        parent = get_at(state.tree, path[:-1])
        if parent.kind == Kind.CALL and parent.children[0] == name("to") and len(parent.children) == 3:
            path = path[:-1]
            node = parent.children[1]
            convert = True
    if path and path[-1] == 1 and isinstance(node, Placeholder):
        parent = get_at(state.tree, path[:-1])
        if parent.kind in (Kind.ATTACH_UNIT, Kind.CONVERT_UNIT):
            return _commit(state, path, unit, _destination(unit, path, len(source)))
    if isinstance(node, EditNode) and node.kind == Kind.ATTACH_UNIT and not convert:
        return _issue(state, "invalid_unit_attachment", "У операнда уже есть единица. Выберите её для редактирования")
    kind = Kind.CONVERT_UNIT if convert else Kind.ATTACH_UNIT
    if isinstance(node, Placeholder):
        # Wrapping an empty formula opens its value first. The unit is reachable by Tab.
        destination = Cursor((*path, 0), Position.SLOT)
    elif source:
        destination = Cursor(path, Position.AFTER)
    else:
        destination = _destination(unit, (*path, 1), 0)
    try:
        element = EditNode(kind, (node, unit))
    except ValueError:
        return _issue(state, "invalid_position", "Для присоединения требуется математический операнд")
    return _commit(state, path, element, destination)


def declare_unit(state: EditorState) -> CommandResult:
    if not isinstance(state.tree, Placeholder) and state.tree != name("unit"):
        return _issue(state, "invalid_position", "Объявление единицы создаётся в пустой формуле")
    return _commit(state, (), EditNode(Kind.UNIT_DEFINITION, (EMPTY, EMPTY)), Cursor((0,), Position.SLOT))


def insert_constant(state: EditorState, identifier: str) -> CommandResult:
    constant = builtin_constant(identifier)
    if constant is None:
        return _issue(state, "unknown_constant", f"Неизвестная константа: {identifier}")
    node = EditNode(Kind.BUILTIN_CONSTANT, token=constant.identifier)
    if state.selected is not None:
        return replace_selection(state, node)
    path = state.cursor.address
    if state.cursor.position != Position.SLOT:
        return _issue(state, "invalid_position", "Для вставки константы выберите пустую позицию")
    return _commit(state, path, node, Cursor(path, Position.AFTER))
