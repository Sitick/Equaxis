"""Convert supported SymPy values to bounded Equaxis notation without computing them."""

from dataclasses import dataclass, field, replace
import json

import sympy as sp

from equaxis.units.constants import BUILTIN_CONSTANTS
from equaxis.units import SI_REGISTRY, UnitDefinition, UnitKind
from equaxis.units.parser import parse_unit_syntax

from .ast import AttachUnit, Binary, Call, ConstantReference, Expression, Group, MatrixLiteral, Name, Number, Unary, UnitReference
from .context import RESERVED_NAMES
from .diagnostics import Diagnostic, EngineError
from .formatting import _integer_text, base_unit_source
from .functions import FUNCTIONS as BUILTIN_FUNCTIONS, SYMBOLIC_FUNCTIONS, SYMBOLIC_RESULT_FUNCTIONS
from .limits import ARITHMETIC, DEFAULT_LIMITS, EvaluationBudget, EvaluationLimits, check_output_length
from .matrix_display import MatrixDisplayUnits, unit_source
from .parser import parse
from .serializer import serialize
from .series import MAX_TAYLOR_ORDER
from .symbolic import SymbolicValue
from .symbolic_matrix import SymbolicMatrix
from .undefined import UndefinedValue
from .validation import normalize_name
from .vector_presentation import MAX_VECTOR_COPY_BYTES, VECTOR_PREVIEW_EDGE, VECTOR_PREVIEW_THRESHOLD, VectorPreview


_CONSTANTS = {item.number: item.identifier for item in BUILTIN_CONSTANTS.values() if item.unit is None}
_LOG_BASES = {sp.Integer(2): "log2", sp.Integer(10): "log10"}
FORMAL_EXPRESSION_NOTICE = (
    "Результат со свободными символами формален. Преобразования могут менять область определения выражения."
)


@dataclass(frozen=True)
class RemainderPresentation:
    variable: str
    center: Expression
    order: int

    @property
    def expression(self) -> Expression:
        variable, _, unit = self.variable.partition("{")
        base = _coordinate_expression(variable, unit[:-1]) if unit else Name(variable)
        if self.center != Number("0"):
            center = self.center
            negative, center = _unsigned(center)
            base = Binary("+" if negative else "-", base, center)
        return base if self.order == 1 else Binary("^", Group(base) if isinstance(base, Binary) else base,
                                                  Number(str(self.order)))

    def as_text(self, *, limits: EvaluationLimits = DEFAULT_LIMITS) -> str:
        return f"O({serialize(self.expression, limits=limits)})"


@dataclass(frozen=True)
class SymbolicPresentation:
    expression: Expression = field(compare=False)
    has_free_symbols: bool
    transformed: bool = False
    infinity: int = 0
    remainder: RemainderPresentation | None = None
    taylor: bool = False
    formal: bool = False
    has_dimensional_coordinates: bool = False


def _unsupported() -> EngineError:
    return EngineError(Diagnostic("unsupported_symbolic_result", "Нет представления для полученного символьного результата"))


def _call(name: str, *args: Expression) -> Call:
    return Call(Name(name), args)


def _unsigned(node: Expression) -> tuple[bool, Expression]:
    if isinstance(node, Unary) and node.operator == "-":
        return True, node.operand
    return False, node


def parse_symbolic_presentation(source: str, limits: EvaluationLimits, *, transformed: bool = False,
                                infinity: int = 0, taylor: bool = False,
                                remainder: tuple[str, str, int] | None = None,
                                formal: bool = False) -> SymbolicPresentation:
    """Validate the result syntax on either side of the worker boundary."""
    expression = parse(source, limits=limits)
    if infinity:
        operand = expression
        if isinstance(operand, AttachUnit):
            parse_unit_syntax(operand.unit.source)
            operand = operand.operand
        while isinstance(operand, Group):
            operand = operand.expression
        if operand != (Name("infinity") if infinity == 1 else Unary("-", Name("infinity"))):
            raise _unsupported()
        return SymbolicPresentation(expression, False, infinity=infinity)
    matrix = expression.operand if isinstance(expression, AttachUnit) else expression
    if isinstance(matrix, MatrixLiteral):
        if remainder is not None or taylor:
            raise _unsupported()
        if isinstance(expression, AttachUnit):
            parse_unit_syntax(expression.unit.source)
        pending = [cell for cell in matrix.elements if cell != Name("undefined")]
    else:
        pending = [] if expression == Name("undefined") else [expression]
    has_free_symbols = False
    has_dimensional_coordinates = False
    while pending:
        match pending.pop():
            case Number():
                pass
            case Name(identifier) if identifier not in RESERVED_NAMES:
                has_free_symbols = True
            case ConstantReference(Name(identifier)) if identifier in _CONSTANTS.values():
                pass
            case Group(operand) | Unary("+" | "-", operand):
                pending.append(operand)
            case AttachUnit(operand, unit):
                parse_unit_syntax(unit.source)
                if operand != Name("undefined"):
                    pending.append(operand)
            case Binary(operator, lhs, rhs) if operator in ARITHMETIC:
                if (operator == "/" and isinstance(lhs, AttachUnit) and isinstance(lhs.operand, Name)
                        and isinstance(rhs, AttachUnit) and rhs.operand == Number("1")
                        and lhs.unit.source == rhs.unit.source):
                    has_dimensional_coordinates = True
                pending.extend((lhs, rhs))
            case Call(Name(name), arguments) if name in SYMBOLIC_FUNCTIONS or name == "sign":
                function = BUILTIN_FUNCTIONS[name]
                if not function.min_args <= len(arguments) <= function.max_args:
                    raise _unsupported()
                pending.extend(arguments)
            case _:
                raise _unsupported()
    remainder_value = None
    if remainder is not None:
        variable, center_source, order = remainder
        variable_name, separator, unit_source = variable.partition("{")
        if (not taylor or normalize_name(variable_name) != variable_name or variable_name in RESERVED_NAMES
                or not 1 <= order <= MAX_TAYLOR_ORDER + 1):
            raise _unsupported()
        if separator:
            if len(unit_source) < 2 or not unit_source.endswith("}"):
                raise _unsupported()
            parse_unit_syntax(unit_source[:-1])
            has_dimensional_coordinates = True
        center = parse_symbolic_presentation(center_source, limits)
        if center.has_free_symbols:
            raise _unsupported()
        remainder_value = RemainderPresentation(variable, center.expression, order)
        check_output_length(len(source) + 3 + len(remainder_value.as_text(limits=limits)), limits.max_output_length)
    return SymbolicPresentation(expression, has_free_symbols, transformed, remainder=remainder_value, taylor=taylor,
                                formal=formal, has_dimensional_coordinates=has_dimensional_coordinates)


def _expression(number: sp.Expr, budget: EvaluationBudget, coordinates=()) -> Expression:
    limits = budget.limits

    def integer(number: int) -> Number:
        return Number(_integer_text(number, min(limits.max_literal_digits, limits.max_output_length)))

    physical = {symbol: base_unit_source(dimension, kind) for symbol, dimension, kind in coordinates}

    def convert(item: sp.Expr, depth: int = 1) -> Expression:
        budget.consume(None)
        if depth > limits.max_ast_depth:
            raise _unsupported()
        if isinstance(item, sp.Rational):
            numerator, denominator = int(item.p), int(item.q)
            node = integer(abs(numerator))
            if denominator != 1:
                node = Binary("/", node, integer(denominator))
            return Unary("-", node) if numerator < 0 else node
        if isinstance(item, sp.Float):
            literal = str(item)
            node = Number(literal.removeprefix("-"))
            return Unary("-", node) if literal.startswith("-") else node
        if item in physical:
            return _coordinate_expression(item.name.partition("@")[0], physical[item])
        if type(item) is sp.Symbol:
            return Name(item.name)
        if (identifier := _CONSTANTS.get(item)) is not None:
            return ConstantReference(Name(identifier))
        if type(item) is sp.Add:
            first, *terms = item.args
            total = convert(first, depth + 1)
            for term in terms:
                negative, operand = _unsigned(convert(term, depth + 1))
                total = Binary("-" if negative else "+", total, operand)
            return total
        if type(item) is sp.Mul:
            negative, product = False, None
            for term in item.args:
                sign, operand = _unsigned(convert(term, depth + 1))
                negative ^= sign
                if product is None or product == Number("1"):
                    product = operand
                elif operand != Number("1"):
                    product = Binary("*", product, operand)
            return Unary("-", product) if negative else product
        if type(item) is sp.Pow:
            base, exponent = item.args
            operand = convert(base, depth + 1)
            if isinstance(exponent, sp.Integer) and exponent < 0:
                degree = -int(exponent)
                denominator = operand if degree == 1 else Binary("^", operand, integer(degree))
                return Binary("/", Number("1"), denominator)
            if isinstance(exponent, sp.Rational) and exponent.q == 2 and abs(int(exponent.p)) == 1:
                radical = _call("sqrt", operand)
                return Binary("/", Number("1"), radical) if exponent.p < 0 else radical
            return Binary("^", operand, convert(exponent, depth + 1))
        if item.func is sp.log and len(item.args) == 2:
            if (name := _LOG_BASES.get(item.args[1])) is not None:
                return _call(name, convert(item.args[0], depth + 1))
        if item.func is sp.exp:
            return Binary("^", convert(sp.E, depth + 1), convert(item.args[0], depth + 1))
        if (name := SYMBOLIC_RESULT_FUNCTIONS.get(type(item))) is not None:
            return _call(name, *(convert(arg, depth + 1) for arg in item.args))
        raise _unsupported()

    return convert(number)


def _coordinate_expression(name: str, unit: str) -> Expression:
    reference = UnitReference(unit)
    return Binary("/", AttachUnit(Name(name), reference), AttachUnit(Number("1"), reference))


def _dimensional_expression(value: SymbolicValue, budget: EvaluationBudget, *, base: bool = False,
                            infinity: int = 0, series: bool = False, attach: bool = True,
                            fraction_form: bool = False) -> Expression:
    number = value.number
    source = None
    if value.dimensional:
        unit = None if base else value.preferred_unit or SI_REGISTRY.coherent_display_unit(value.dimension, value.kind)
        if unit is not None:
            source = unit.name if isinstance(unit, UnitDefinition) else unit.source
            if not infinity:
                # The whole series is represented in a coherent unit, including its O term.
                if unit.offset and not series:
                    number = budget.arithmetic("-", number, unit.offset, span=None)
                if unit.scale != 1:
                    number = budget.arithmetic("/", number, unit.scale, span=None)
        else:
            source = base_unit_source(value.dimension, value.kind)
    if infinity:
        expression = Name("infinity") if infinity == 1 else Unary("-", Name("infinity"))
    elif fraction_form and (parts := number.as_numer_denom())[1] != 1:
        numerator, denominator = (_expression(part, budget, value.coordinates) for part in parts)
        expression = Binary("/", numerator, denominator)
    else:
        expression = _expression(number, budget, value.coordinates)
    return AttachUnit(expression, UnitReference(source)) if source and attach else expression


def symbolic_presentation(value: SymbolicValue, budget: EvaluationBudget, *, base: bool = False) -> tuple[str, SymbolicPresentation]:
    limits = budget.limits
    if value.number in (sp.oo, -sp.oo):
        direction = 1 if value.number is sp.oo else -1
        text = serialize(_dimensional_expression(value, budget, base=base, infinity=direction), limits=limits)
        budget.consume(None)
        return text, parse_symbolic_presentation(text, limits, infinity=direction)
    text = serialize(_dimensional_expression(value, budget, base=base or value.remainder is not None,
                                             series=value.remainder is not None), limits=limits)
    remainder = None
    if value.remainder is not None:
        order = value.remainder
        center = serialize(_expression(order.center, budget), limits=limits)
        variable = order.variable
        for symbol, dimension, kind in value.coordinates:
            if symbol.name.partition("@")[0] == variable:
                variable = f"{variable}{{{base_unit_source(dimension, kind)}}}"
                break
        remainder = (variable, center, order.order)
    return text, parse_symbolic_presentation(text, limits, transformed=value.transformed,
                                            taylor=value.taylor, remainder=remainder, formal=value.formal)


def symbolic_matrix_presentation(
    value: SymbolicMatrix, budget: EvaluationBudget, *, base: bool = False,
    units: MatrixDisplayUnits,
) -> tuple[str, SymbolicPresentation, VectorPreview | None]:
    limits = budget.limits
    count = len(value.cells)
    compact = min(value.shape) == 1 and count > VECTOR_PREVIEW_THRESHOLD

    def convert(index):
        cell = value.cells[index]
        selected = units.overrides.get(index, units.default)
        common = bool(units.common_source)
        if isinstance(cell, UndefinedValue):
            budget.consume(None)
            unit = selected or (None if base else cell.preferred_unit)
            if not common and cell.dimension is not None and (
                not cell.dimension.is_dimensionless or cell.kind is UnitKind.ANGLE
            ):
                return AttachUnit(Name("undefined"), UnitReference(unit_source(unit, cell.dimension, cell.kind)))
            return Name("undefined")
        if common or selected is not None:
            cell = replace(cell, preferred_unit=selected)
        return _dimensional_expression(cell, budget, base=(base or common) and selected is None, attach=not common,
                                       fraction_form=value.formal)

    def matrix_source(shape, cells):
        expression = MatrixLiteral(*shape, cells)
        if units.common_source:
            expression = AttachUnit(expression, UnitReference(units.common_source))
        return serialize(expression, limits=limits)

    if not compact:
        source = matrix_source(value.shape, tuple(map(convert, range(count))))
        presentation = parse_symbolic_presentation(source, limits, transformed=value.transformed,
                                                   formal=value.formal)
        return source, presentation, None

    edge = VECTOR_PREVIEW_EDGE
    indices = (*range(edge), *range(count - edge, count))
    sample = {index: convert(index) for index in indices}
    shape = (1, 2 * edge) if value.rows == 1 else (2 * edge, 1)
    source = matrix_source(shape, tuple(sample.values()))
    formal = value.formal or any(cell.number.free_symbols for cell in value.cells if not isinstance(cell, UndefinedValue))
    presentation = parse_symbolic_presentation(source, limits, transformed=value.transformed, formal=formal)
    copy = None
    try:
        # Serialize cells independently, so complete clipboard text does not need
        # a full matrix AST or the much smaller visible-expression budget.
        parts = []
        size = len("[[]]") + count
        for index in range(count):
            part = serialize(sample[index] if index in sample else convert(index), limits=limits)
            size += len(json.dumps(part, ensure_ascii=True)) - 2
            if size > MAX_VECTOR_COPY_BYTES:
                break
            parts.append(part)
        else:
            joined = ",".join(parts)
            complete = f"[[{joined}]]" if value.rows == 1 else f"[{joined}]"
            if units.common_source:
                complete += "{" + units.common_source + "}"
            if len(json.dumps([complete, None], ensure_ascii=True)) <= MAX_VECTOR_COPY_BYTES:
                copy = complete
    except EngineError:
        # A complete copy may exceed its resource policy while the preview fits.
        pass
    return source, presentation, VectorPreview(
        *value.shape, copy_text=copy,
        undefined_count=sum(isinstance(cell, UndefinedValue) for cell in value.cells),
    )
