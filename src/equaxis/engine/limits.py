"""Per-expression resource limits and checks independent of the evaluator."""

from __future__ import annotations

import operator
import re
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, fields, replace
from decimal import Decimal
from math import gcd
from types import MappingProxyType
from typing import TYPE_CHECKING, NoReturn

from .ast import (
    Assignment, AttachUnit, Binary, Call, Comparison, ConstantReference, ConvertUnit, Derivative, DiscreteRange, Integral, Limit, Factorial, FunctionDefinition, Group,
    IndexAssignment, IndexExpression, MatrixLiteral, Name, Number, NumericResult, Span, Statement, SymbolicResult, Unary, UnitDefinitionStatement, RangeExpression,
    Vectorize,
)
from .diagnostics import Diagnostic, EngineError
from .settings import CalculationSettings, FORMULA_OPERATIONS

if TYPE_CHECKING:
    import sympy as sp

    from .prepared import PreparedExpressions


@dataclass(frozen=True)
class EvaluationLimits:
    max_expression_length: int = 32768
    max_ast_nodes: int = 4096
    max_ast_depth: int = 128
    max_call_depth: int = 64
    max_literal_digits: int = 1000
    max_literal_exponent: int = 10000
    max_integer_bits: int = 1000000
    max_factorial_argument: int = 10000
    max_precision: int = 1000
    max_operations: int = FORMULA_OPERATIONS
    max_output_length: int = 32768
    max_matrix_rows: int = 256
    max_matrix_cols: int = 256
    max_matrix_elements: int = 4096
    max_vector_elements: int = 10000

    def __post_init__(self) -> None:
        for field in fields(self):
            value = getattr(self, field.name)
            if type(value) is not int or value < 1:
                raise ValueError(f"{field.name} должен быть положительным целым числом")
        if self.max_vector_elements > 100000:
            raise ValueError("Длина вектора не может превышать 100000")


DEFAULT_LIMITS = EvaluationLimits()
NUMBER_PATTERN = r"(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][+-]?[0-9]+)?"
_LITERAL = re.compile(r"([0-9.]+)(?:[eE]([+-]?[0-9]+))?")
ARITHMETIC = MappingProxyType({
    "+": operator.add, "-": operator.sub, "*": operator.mul, "/": operator.truediv, "^": operator.pow,
})


def fail_limit(code: str, message: str, span: Span | None = None) -> NoReturn:
    raise EngineError(Diagnostic(code, message, span))


def check_source(source: str, limits: EvaluationLimits) -> None:
    if len(source) > limits.max_expression_length:
        fail_limit("expression_too_long", "Исходное выражение слишком длинное", Span(0, len(source), 1, 1))


def check_matrix_size(rows: int, cols: int, limits: EvaluationLimits, span: Span | None = None) -> None:
    if rows < 1 or cols < 1:
        fail_limit("invalid_matrix_shape", "Матрица должна содержать хотя бы одну строку и один столбец", span)
    if min(rows, cols) == 1 and max(rows, cols) > 1:
        if rows * cols > limits.max_vector_elements:
            fail_limit("matrix_limit_exceeded", "Превышена допустимая длина вектора", span)
        return
    if rows > limits.max_matrix_rows or cols > limits.max_matrix_cols or rows * cols > limits.max_matrix_elements:
        fail_limit("matrix_limit_exceeded", "Превышен допустимый размер матрицы", span)


def calculation_limits(settings: CalculationSettings, limits: EvaluationLimits = DEFAULT_LIMITS) -> EvaluationLimits:
    """An explicit resource policy takes precedence over the document preference."""
    if limits is not DEFAULT_LIMITS:
        return limits
    operations = FORMULA_OPERATIONS * settings.formula_budget_multiplier
    if operations == limits.max_operations and settings.max_vector_elements == limits.max_vector_elements:
        return limits
    return replace(limits, max_vector_elements=settings.max_vector_elements, max_operations=operations)


def _children(node: Statement) -> tuple[Statement, ...]:
    match node:
        case RangeExpression(start, stop, step):
            return (start, stop) if step is None else (start, stop, step)
        case Binary(_, left, right) | Comparison(_, left, right):
            return left, right
        case Unary(_, operand) | Factorial(operand) | Group(operand) | Vectorize(operand) | NumericResult(operand):
            return (operand,)
        case SymbolicResult(operand, transformation):
            return (operand,) if transformation is None else (operand, transformation)
        case Call(function, arguments):
            return (function, *arguments)
        case Derivative(_, expression, variable, point, order):
            return tuple(child for child in (expression, variable, point, order) if child is not None)
        case Integral(expression, variable, bounds):
            return expression, variable, *(bounds or ())
        case Limit(expression, variable, point, _):
            return expression, variable, point
        case DiscreteRange(_, expression, variable, lower, upper):
            return expression, variable, lower, upper
        case ConstantReference(identifier):
            return (identifier,)
        case AttachUnit(operand, _) | ConvertUnit(operand, _):
            return (operand,)
        case MatrixLiteral(_, _, elements):
            return elements
        case IndexExpression(base, indices):
            return (base, *indices)
        case Assignment(target, expression) | IndexAssignment(target, expression) | UnitDefinitionStatement(target, expression):
            return target, expression
        case FunctionDefinition(target, parameters, body):
            return (target, *parameters, body)
        case _:
            return ()


def check_ast(
    node: Statement, limits: EvaluationLimits, *,
    source_span: Span | None = None, validate_node: Callable[[Statement, int], None] | None = None,
) -> None:
    pending: list[tuple[Statement, int]] = [(node, 1)]
    count = 0
    text_size = 0
    while pending:
        current, depth = pending.pop()
        count += 1
        if validate_node is not None:
            validate_node(current, depth)
        if depth > limits.max_ast_depth:
            fail_limit("expression_too_deep", "Превышена глубина AST", source_span or current.span)
        if count > limits.max_ast_nodes:
            fail_limit("ast_limit_exceeded", "Превышено число узлов AST", current.span or source_span)
        if isinstance(current, Number):
            literal_parts(current.literal, limits, current.span)
            text_size += len(current.literal)
        elif isinstance(current, Name):
            text_size += len(current.identifier)
        elif isinstance(current, (AttachUnit, ConvertUnit)):
            if depth + 1 > limits.max_ast_depth:
                fail_limit("expression_too_deep", "Превышена глубина AST", source_span or current.unit.span)
            count += 1
            text_size += len(current.unit.source)
        elif isinstance(current, MatrixLiteral):
            check_matrix_size(current.rows, current.cols, limits, current.span)
        if text_size > limits.max_expression_length:
            fail_limit("expression_too_long", "Литералы и имена AST слишком длинные", current.span)
        if (
            isinstance(current, Call) and len(current.arguments) >= limits.max_ast_nodes
            or isinstance(current, FunctionDefinition) and len(current.parameters) >= limits.max_ast_nodes
        ):
            fail_limit("ast_limit_exceeded", "Превышено число узлов AST", current.span or source_span)
        children = _children(current)
        if count + len(pending) + len(children) > limits.max_ast_nodes:
            fail_limit("ast_limit_exceeded", "Превышено число узлов AST", current.span or source_span)
        pending.extend((child, depth + 1) for child in reversed(children))


def literal_parts(literal: str, limits: EvaluationLimits, span: Span | None) -> tuple[str, int]:
    if len(literal) > limits.max_expression_length:
        fail_limit("expression_too_long", "Числовой литерал слишком длинный", span)
    if not re.fullmatch(NUMBER_PATTERN, literal):
        fail_limit("invalid_number", "Некорректный числовой литерал", span)
    match = _LITERAL.fullmatch(literal)
    assert match is not None
    mantissa, exponent = match.groups()
    whole, _, fraction = mantissa.partition(".")
    digits = whole + fraction
    if len(digits) > limits.max_literal_digits:
        fail_limit("numeric_literal_too_large", "Слишком много цифр в мантиссе", span)
    exponent = exponent or "0"
    magnitude = exponent.lstrip("+-").lstrip("0")
    cap = limits.max_literal_exponent
    if len(magnitude) > decimal_digits(cap) or (magnitude and int(Decimal(magnitude)) > cap):
        fail_limit("numeric_literal_too_large", "Показатель научной записи слишком велик", span)
    scale = int(Decimal(magnitude or "0"))
    if exponent.startswith("-"):
        scale = -scale
    return digits, scale - len(fraction)


def decimal_digits(n: int) -> int:
    """Count decimal digits of a nonnegative integer without converting it to text."""
    if n == 0:
        return 1
    # Floor estimate for (bit_length - 1) * log10(2), then an exact comparison.
    candidate = ((n.bit_length() - 1) * 301029995663981195) // 10**18 + 1
    return candidate + (n >= 10**candidate)


def check_precision(precision: int, limits: EvaluationLimits, span: Span | None = None) -> None:
    if precision > limits.max_precision:
        fail_limit("precision_limit_exceeded", "Превышена допустимая вычислительная точность", span)


def check_output_length(length: int, maximum: int, span: Span | None = None) -> None:
    if length > maximum:
        fail_limit("output_limit_exceeded", "Превышена допустимая длина результата", span)


def integer_text(value: int, max_length: int) -> str:
    # Decimal(int) stays exact and avoids Python's limit on int-to-string conversion.
    check_output_length(decimal_digits(abs(value)) + (value < 0), max_length)
    return format(Decimal(value), "f")


def _check_bits(bits: int, limits: EvaluationLimits, span: Span | None) -> None:
    if bits > limits.max_integer_bits:
        fail_limit("numeric_limit_exceeded", "Превышен допустимый размер числового компонента", span)


def _check_product(a: int, b: int, limits: EvaluationLimits, span: Span | None) -> None:
    if a and b:
        _check_bits(a.bit_length() + b.bit_length() - 1, limits, span)


def check_decimal_power(exponent: int, limits: EvaluationLimits, span: Span | None = None) -> None:
    _check_bits((exponent * 3321928) // 1000000 + 1, limits, span)


def check_decimal_scale(value: int, exponent: int, limits: EvaluationLimits, span: Span | None = None) -> None:
    check_decimal_power(exponent, limits, span)
    if value:
        _check_bits(value.bit_length() + exponent * 3321928 // 1000000, limits, span)


def make_number(node: Number, limits: EvaluationLimits) -> sp.Rational:
    import sympy as sp

    digits, scale = literal_parts(node.literal, limits, node.span)
    digits = digits.lstrip("0")
    if not digits:
        return sp.S.Zero
    if scale < 0:
        stripped = digits.rstrip("0")
        zeros = min(len(digits) - len(stripped), -scale)
        if zeros:
            digits, scale = digits[:-zeros], scale + zeros
    check_decimal_power(len(digits) - 1 + max(scale, 0), limits, node.span)
    check_decimal_power(max(-scale, 0), limits, node.span)
    coefficient = int(Decimal(digits))
    if scale >= 0:
        value = sp.Integer(coefficient * 10**scale)
    else:
        value = sp.Rational(coefficient, 10**(-scale))
    check_number(value, limits, node.span)
    return value


def check_number(value: object, limits: EvaluationLimits, span: Span | None = None) -> None:
    import sympy as sp

    if isinstance(value, sp.Rational):
        _check_bits(max(int(value.p).bit_length(), int(value.q).bit_length()), limits, span)
    elif isinstance(value, sp.Float):
        # Inspect binary storage without allocating its exact ratio.
        _, _, exponent, width = value._mpf_
        _check_bits(max(width + max(exponent, 0), 1 - exponent), limits, span)
    elif isinstance(value, sp.Expr):
        for part in value.atoms(sp.Rational, sp.Float, sp.Pow):
            if isinstance(part, sp.Pow):
                _power(part.base, part.exp, limits, span)
            else:
                check_number(part, limits, span)


def _power(base: sp.Expr, exponent: sp.Expr, limits: EvaluationLimits, span: Span | None) -> None:
    import sympy as sp

    if isinstance(exponent, sp.Rational):
        numerator, denominator = abs(int(exponent.p)), int(exponent.q)
        if isinstance(base, sp.Rational) and abs(base) in (0, 1):
            return
        if denominator > limits.max_integer_bits:
            fail_limit("numeric_limit_exceeded", "Слишком велик знаменатель показателя степени", span)
        whole = numerator // denominator
        if isinstance(base, sp.Rational):
            bits = max(int(base.p).bit_length(), int(base.q).bit_length())
            _check_bits((bits - 1) * whole + 1, limits, span)
        elif base not in (sp.I, -sp.I):
            # Keep the degree of a complex or unevaluated power bounded as well.
            _check_bits(numerator, limits, span)
            if whole > min(limits.max_operations, FORMULA_OPERATIONS):
                fail_limit("operation_limit_exceeded", "Слишком велика степень нерационального основания", span)


def check_arithmetic(
    operation: str, left: sp.Expr, right: sp.Expr, limits: EvaluationLimits, span: Span | None,
) -> None:
    if operation == "^":
        _power(left, right, limits, span)
        return
    import sympy as sp

    if not (isinstance(left, sp.Rational) and isinstance(right, sp.Rational)):
        return
    a, b, c, d = int(left.p), int(left.q), int(right.p), int(right.q)
    if operation in ("+", "-"):
        common = gcd(b, d)
        _check_product(a, d // common, limits, span)
        _check_product(c, b // common, limits, span)
        _check_product(b, d // common, limits, span)
    elif operation in ("*", "/"):
        if operation == "/":
            c, d = d, c
        first, second = gcd(a, d), gcd(c, b)
        if not first or not second:
            return
        _check_product(a // first, c // second, limits, span)
        _check_product(b // second, d // first, limits, span)


class EvaluationBudget:
    """Local to one top-level evaluation, shared by every call it makes."""

    def __init__(self, limits: EvaluationLimits, *, prepared: PreparedExpressions | None = None):
        self.limits = limits
        self.remaining = limits.max_operations
        self.depth = 0
        self.preserve_float = False
        self.checked_bodies: set[int] = set()
        self._prepared = prepared
        self.settings: CalculationSettings | None = None

    @property
    def prepared(self) -> PreparedExpressions:
        if self._prepared is None:
            from .prepared import PreparedExpressions

            self._prepared = PreparedExpressions()
        return self._prepared

    @property
    def available(self) -> int:
        return self.remaining

    @property
    def can_replay_operand(self) -> bool:
        """Whether the debits of a successful operand can be replayed as one."""
        return True

    def require(self, span: Span | None, cost: int) -> None:
        if cost > self.remaining:
            fail_limit("operation_limit_exceeded", "Исчерпан бюджет операций", span)

    def consume(self, span: Span | None, cost: int = 1) -> None:
        self.require(span, cost)
        self.remaining -= cost

    def arithmetic(self, operation: str, left: sp.Expr, right: sp.Expr, *, span: Span | None) -> sp.Expr:
        self.consume(span)
        check_arithmetic(operation, left, right, self.limits, span)
        result = ARITHMETIC[operation](left, right)
        check_number(result, self.limits, span)
        return result

    @contextmanager
    def call(self, span: Span | None) -> Iterator[None]:
        if self.depth >= self.limits.max_call_depth:
            fail_limit("call_depth_exceeded", "Превышена глубина вызовов пользовательских функций", span)
        self.depth += 1
        try:
            yield
        finally:
            self.depth -= 1

    def before_builtin(self, name: str, args: tuple[sp.Expr, ...], span: Span | None) -> None:
        self.consume(span, len(args))
        if name == "factorial":
            n = int(args[0])
            if n > self.limits.max_factorial_argument:
                fail_limit("numeric_limit_exceeded", "Аргумент факториала превышает лимит", span)
            self.consume(span, n)
            _check_bits(1 + sum(k.bit_length() - 1 for k in range(2, n + 1)), self.limits, span)
        elif name == "binomial":
            n, k = map(int, args)
            if 0 < k < n:
                k = min(k, n - k)
                self.consume(span, k)
                # C(n, k) >= (n/k)^k. Bound the output before calculating it.
                _check_bits(k * ((n // k).bit_length() - 1) + 1, self.limits, span)
        elif name == "round" and len(args) == 2:
            import sympy as sp

            places = int(args[1])
            check_decimal_power(abs(places), self.limits, span)
            if isinstance(args[0], sp.Rational):
                scaled = int(args[0].p if places >= 0 else args[0].q)
                check_decimal_scale(scaled, abs(places), self.limits, span)
        elif name == "root":
            if args[1] > self.limits.max_integer_bits:
                fail_limit("numeric_limit_exceeded", "Слишком велика степень корня", span)
