"""Infer the dimensions of equation coordinates before constructing the solver AST."""

from dataclasses import dataclass
from fractions import Fraction

from equaxis.units import DIMENSIONLESS, Dimension

from .ast import AttachUnit, Binary, Call, ConvertUnit, Factorial, Group, Name, Unary, Vectorize
from .context import EvaluationContext, UserFunction
from .diagnostics import EngineError
from .functions import EXPLICIT_ELEMENTWISE
from .limits import _children, fail_limit
from .quantity_arithmetic import _PRESERVE


class DimensionAnalysisUnavailable(Exception):
    def __init__(self, expression):
        self.expression = expression


@dataclass(frozen=True)
class _Measure:
    # Coefficients of unknown dimensions followed by the seven fixed SI exponents.
    terms: tuple[Fraction, ...]
    number: Fraction | None = None
    untyped_zero: bool = False


class EquationDimensions:
    def __init__(self, budget, operation, unknowns, known, resolve_unit):
        self.budget = budget
        self.operation = operation
        self.missing = tuple(name for name, dimension in unknowns.items() if dimension is None)
        self.width = len(self.missing)
        self.variables = {
            name: self._fixed(dimension) if dimension is not None else _Measure(
                tuple(Fraction(name == column) for column in self.missing) + DIMENSIONLESS.exponents,
            )
            for name, dimension in unknowns.items()
        }
        self.known = known
        self.resolve_unit = resolve_unit
        self.constraints = []
        self.zero = self._fixed(DIMENSIONLESS)

    def _fixed(self, dimension, number=None, untyped_zero=False):
        return _Measure((Fraction(0),) * self.width + dimension.exponents, number, untyped_zero)

    def _checked(self, terms, node):
        for value in terms:
            if max(value.numerator.bit_length(), value.denominator.bit_length()) > self.budget.limits.max_integer_bits:
                fail_limit("dimension_limit_exceeded", "Превышен предел расчёта размерностей", node.span)
        return terms

    def _combine(self, left, right, factor, node):
        self.budget.consume(node.span, len(left.terms))
        return self._checked(tuple(a + factor * b for a, b in zip(left.terms, right.terms, strict=True)), node)

    def _equal(self, left, right, node, *, allow_zero=False):
        if allow_zero and (left.untyped_zero or right.untyped_zero):
            return right if left.untyped_zero else left
        terms = self._combine(left, right, -1, node)
        if any(terms):
            self.constraints.append((terms, node))
        return left

    def _dependencies(self, node, variables, cache):
        key = id(node)
        if key not in cache:
            self.budget.consume(node.span)
            if isinstance(node, Name):
                result = node.identifier in variables
            else:
                result = any(self._dependencies(child, variables, cache) for child in _children(node))
            cache[key] = result
        return cache[key]

    def _visit(self, node, scope, variables, local, cache):
        if isinstance(node, Name) and node.identifier in variables:
            return variables[node.identifier]
        if not self._dependencies(node, variables, cache):
            dimension, number, untyped_zero = self.known(node, scope, local)
            return self._fixed(dimension, number, untyped_zero)

        def visit(operand):
            return self._visit(operand, scope, variables, local, cache)

        match node:
            case Group(operand) | Vectorize(operand):
                return visit(operand)
            case Unary("+" | "-", operand):
                value = visit(operand)
                number = -value.number if node.operator == "-" and value.number is not None else value.number
                return _Measure(value.terms, number, value.untyped_zero)
            case Binary("+" | "-", left, right):
                value = self._equal(visit(left), visit(right), node, allow_zero=True)
                return _Measure(value.terms)
            case Binary("*" | "/", left, right):
                return _Measure(self._combine(visit(left), visit(right), 1 if node.operator == "*" else -1, node))
            case Binary("^", base, exponent):
                value, power = visit(base), visit(exponent)
                self._equal(power, self.zero, exponent)
                if power.number is None:
                    if not any(value.terms[:self.width]) and any(value.terms[self.width:]):
                        fail_limit("invalid_quantity_exponent",
                                   "Степень физической величины должна быть точным рациональным числом", exponent.span)
                    self._equal(value, self.zero, base)
                    return self.zero
                return _Measure(self._combine(self.zero, value, power.number, node))
            case AttachUnit(operand, reference):
                self._equal(visit(operand), self.zero, operand)
                return self._fixed(self.resolve_unit(reference, scope).dimension)
            case ConvertUnit(operand, reference):
                unit = self._fixed(self.resolve_unit(reference, scope).dimension)
                return self._equal(unit, visit(operand), node)
            case Factorial(operand):
                self._equal(visit(operand), self.zero, operand)
                return self.zero
            case Call(function, arguments):
                name = function.identifier
                if name in variables or name in local:
                    raise DimensionAnalysisUnavailable(node)
                values = tuple(visit(argument) for argument in arguments)
                if name in _PRESERVE and len(values) == 1:
                    return _Measure(values[0].terms)
                if (name, len(values)) in (("sqrt", 1), ("root", 2)):
                    degree = Fraction(2)
                    if name == "root":
                        self._equal(values[1], self.zero, arguments[1])
                        degree = values[1].number
                        if degree is None or degree <= 0 or degree.denominator != 1:
                            self._equal(values[0], self.zero, arguments[0])
                            return self.zero
                    return _Measure(self._combine(self.zero, values[0], 1 / degree, node))
                if name in EXPLICIT_ELEMENTWISE:
                    # The equation evaluator accepts physical arguments only in the cases above.
                    for argument, value in zip(arguments, values, strict=True):
                        self._equal(value, self.zero, argument)
                    return self.zero
                definition = scope.get(name)
                if isinstance(definition, UserFunction) and len(definition.parameters) == len(values):
                    with self.budget.call(node.span):
                        body_scope = EvaluationContext(definition.captured, _seed_origin=False, _function=definition,
                                                       _unit_registry=definition._unit_registry)
                        return self._visit(definition.body, body_scope,
                                           dict(zip(definition.parameters, values, strict=True)), {}, {})
        raise DimensionAnalysisUnavailable(node)

    def infer(self, equations, scope, local):
        cache = {}
        for equation in equations:
            left = self._visit(equation.left, scope, self.variables, local, cache)
            right = self._visit(equation.right, scope, self.variables, local, cache)
            self._equal(left, right, equation, allow_zero=True)

        # Reduce all seven right-hand sides together with exact rational arithmetic.
        pivots = {}
        for row, node in self.constraints:
            for column, pivot in sorted(pivots.items()):
                if row[column]:
                    row = self._combine(_Measure(row), _Measure(pivot), -row[column], node)
            column = next((index for index in range(self.width) if row[index]), None)
            if column is None:
                if any(row[self.width:]):
                    fail_limit("incompatible_dimensions",
                               f"{self.operation}: противоречивые размерности в уравнениях", node.span)
                continue
            normalized = self._checked(tuple(value / row[column] for value in row), node)
            for index, pivot in pivots.items():
                if pivot[column]:
                    pivots[index] = self._combine(_Measure(pivot), _Measure(normalized), -pivot[column], node)
            pivots[column] = normalized

        free = set(range(self.width)) - pivots.keys()
        dimensions = dict.fromkeys(self.missing, DIMENSIONLESS)
        try:
            for index, row in pivots.items():
                fixed = row[self.width:]
                if any(fixed) and any(row[column] for column in free):
                    fail_limit("solve_ambiguous_dimensions",
                               f"{self.operation}: размерности неоднозначны. Укажите единицы неизвестных явно",
                               equations[0].span)
                dimensions[self.missing[index]] = Dimension(tuple(-value for value in fixed))
        except EngineError as error:
            fail_limit(error.diagnostic.code, error.diagnostic.message, equations[0].span)
        return dimensions
