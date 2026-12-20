"""Registry and argument contracts for built-in calls."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from functools import cache, cached_property, partial
from pkgutil import resolve_name
from types import MappingProxyType
from typing import TYPE_CHECKING

from .ast import Span
from .diagnostics import Diagnostic, EngineError, LocalMathError
from .limits import EvaluationBudget, check_number
from .undefined import UndefinedValue

if TYPE_CHECKING:
    import sympy as sp


Arguments = tuple["sp.Expr", ...]
Validator = Callable[[Arguments, Span | None], None]


@dataclass(frozen=True)
class SymbolicTransformation:
    _handler: str | None
    parameters: tuple[str, ...]
    title: str

    @property
    def binds_symbol(self) -> bool:
        return len(self.parameters) > 1

    @property
    def preserves_domain(self) -> bool:
        return self._handler is not None

    @cached_property
    def handler(self) -> Callable[..., sp.Expr] | None:
        return resolve_name(self._handler) if self._handler is not None else None

    @property
    def uses_outward_symbol(self) -> bool:
        return self.binds_symbol and (self.preserves_domain or len(self.parameters) == 4)


SERIES_TRANSFORMATIONS = ("series", "taylor")
MAX_TAYLOR_ORDER = 20
SERIES_NOTICE = (
    "Для точных данных коэффициенты сохраняют точность. Метка ≈ относится к численным значениям "
    "при вычислении полинома. Погрешность приближения исходной функции зависит от точки. "
    "Остаточный член O обозначает локальный порядок, без численной оценки погрешности."
)
TRANSFORMATION_NOTICE = "Формальное преобразование может менять область определения исходного выражения."


SYMBOLIC_TRANSFORMATIONS = MappingProxyType({
    "simplify": SymbolicTransformation("sympy:simplify", ("выражение",), "Упростить выражение"),
    "expand": SymbolicTransformation("sympy:expand", ("выражение",), "Раскрыть скобки"),
    "factor": SymbolicTransformation("sympy:factor", ("выражение",), "Разложить на множители"),
    "cancel": SymbolicTransformation("sympy:cancel", ("выражение",), "Сократить рациональную дробь"),
    "collect": SymbolicTransformation("sympy:collect", ("выражение", "имя"), "Сгруппировать по переменной"),
    "apart": SymbolicTransformation("sympy:apart", ("выражение", "имя"), "Разложить на простые дроби"),
    "subs": SymbolicTransformation(None, ("выражение", "имя", "замена"), "Подставить выражение"),
    "series": SymbolicTransformation(None, ("выражение", "имя", "центр", "порядок"),
                                     "Разложение Тейлора с обозначением порядка остаточного члена"),
    "taylor": SymbolicTransformation(None, ("выражение", "имя", "центр", "порядок"),
                                     "Полином Тейлора без остаточного члена"),
})


@dataclass(frozen=True)
class BuiltinFunction:
    _handler: str | Callable[..., sp.Expr]
    min_args: int = 1
    max_args: int | None = 1
    validate: Validator | None = None
    checked_arithmetic: bool = False
    matrix_samples: bool = False
    matrix_handler: "MatrixBuiltinFunction | None" = None

    @cached_property
    def handler(self) -> Callable[..., sp.Expr]:
        return resolve_name(self._handler) if isinstance(self._handler, str) else self._handler

    def check_known_arguments(self, values, number, span, budget):
        budget.consume(span, len(values))
        if self.validate is not None:
            import sympy as sp

            # Validators inspect argument roles only. No replacement reaches a numeric handler.
            self.validate(tuple(sp.S.One if isinstance(value, UndefinedValue) else number(value) for value in values), span)

    def calculate(
        self, arguments: Arguments, span: Span | None, *, precision: int = 15,
        budget: EvaluationBudget | None = None, name: str = "", matrix_sample: bool = False,
    ) -> sp.Expr:
        import sympy as sp

        from .numerics import is_finite_number

        try:
            if self.matrix_samples:
                _check_count(name, len(arguments), self.min_args, self.max_args, span)
            for value in arguments:
                if not isinstance(value, sp.Expr) or value.is_number is not True:
                    raise EngineError(Diagnostic("invalid_argument_type", "Ожидается скалярное число", span))
                if not is_finite_number(value, precision=precision):
                    raise EngineError(Diagnostic("numeric_error", "Аргумент не является конечным числом", span))
            if self.validate is not None:
                self.validate(arguments, span)
            if budget is not None:
                budget.before_builtin(name, arguments, span)
                if matrix_sample:
                    count = len(arguments)
                    if name == "median":
                        budget.consume(span, count * (count - 1).bit_length())
                    elif name in ("min", "max"):
                        budget.consume(span, count * (count - 1) // 2)
            if budget is not None and self.checked_arithmetic:
                result = self.handler(*arguments, arithmetic=partial(budget.arithmetic, span=span))
            else:
                result = self.handler(*arguments)
            if budget is not None:
                check_number(result, budget.limits, span)
            if not is_finite_number(result, precision=precision):
                error = LocalMathError if name in POLE_FUNCTIONS and result in (sp.nan, sp.zoo, sp.oo, -sp.oo) else EngineError
                raise error(Diagnostic("numeric_error", "Функция не дала конечное число", span))
            return result
        except ZeroDivisionError as error:
            raise EngineError(Diagnostic("division_by_zero", "Деление на ноль", span)) from error
        except (ArithmeticError, ValueError, TypeError, RecursionError) as error:
            raise EngineError(Diagnostic("numeric_error", str(error), span)) from error


@dataclass(frozen=True)
class MatrixBuiltinFunction:
    _handler: str | Callable[..., sp.Expr | sp.ImmutableMatrix]
    _argument_types: tuple[type | str, ...]
    uses_origin: bool = False
    optional_args: int = 0

    @cached_property
    def handler(self) -> Callable[..., sp.Expr | sp.ImmutableMatrix]:
        return resolve_name(self._handler) if isinstance(self._handler, str) else self._handler

    @cached_property
    def argument_types(self) -> tuple[type, ...]:
        return tuple(resolve_name(kind) if isinstance(kind, str) else kind for kind in self._argument_types)

    @property
    def min_args(self) -> int:
        return len(self._argument_types) - self.optional_args

    @property
    def max_args(self) -> int:
        return len(self._argument_types)

    def calculate(
        self, arguments: tuple[object, ...], span: Span | None, *,
        precision: int, budget: EvaluationBudget, name: str, origin: int,
        argument_spans: tuple[Span | None, ...],
    ) -> sp.Expr | sp.ImmutableMatrix:
        import sympy as sp

        from .matrix_arithmetic import MatrixArithmetic
        from .numerics import is_finite_number

        for index, (value, expected) in enumerate(zip(arguments, self.argument_types[:len(arguments)], strict=True), 1):
            if expected is sp.ImmutableMatrix and not isinstance(value, sp.ImmutableMatrix):
                raise EngineError(Diagnostic("invalid_argument_type", f"{name}: аргумент {index} должен быть матрицей", span))
            if expected is sp.Expr:
                if not isinstance(value, sp.Expr) or isinstance(value, sp.ImmutableMatrix) or value.is_number is not True:
                    raise EngineError(Diagnostic("invalid_argument_type", f"{name}: аргумент {index} должен быть числом", span))
                if not is_finite_number(value, precision=precision):
                    raise EngineError(Diagnostic("numeric_error", "Аргумент не является конечным числом", span))
        budget.consume(span, len(arguments))
        arithmetic = MatrixArithmetic(budget, span, precision)
        if self.uses_origin:
            return self.handler(arithmetic, *arguments, origin=origin, index_spans=argument_spans[1:])
        return self.handler(arithmetic, *arguments)


def _real(arguments: Arguments, span: Span | None) -> None:
    if any(value.is_real is not True for value in arguments):
        raise EngineError(Diagnostic("invalid_argument_type", "Ожидается вещественное число", span))


def _arg_arguments(arguments: Arguments, span: Span | None) -> None:
    if arguments[0].is_zero is True:
        raise LocalMathError(Diagnostic("invalid_argument_value", "Аргумент нуля не определён", span))


def _integer(value: int) -> sp.Integer:
    from sympy import Integer

    return Integer(value)


def _complex(real: sp.Expr, imaginary: sp.Expr) -> sp.Expr:
    import sympy as sp

    return real + sp.I * imaginary


def _integers(arguments: Arguments, span: Span | None) -> None:
    _real(arguments, span)
    if any(value.is_integer is not True for value in arguments):
        raise EngineError(Diagnostic("invalid_argument_value", "Ожидается точное целое число", span))


def _nonnegative_integers(arguments: Arguments, span: Span | None) -> None:
    _integers(arguments, span)
    if any(value.is_nonnegative is not True for value in arguments):
        raise LocalMathError(Diagnostic("invalid_argument_value", "Ожидается неотрицательное целое число", span))


def _root_arguments(arguments: Arguments, span: Span | None) -> None:
    degree = arguments[1]
    _integers((degree,), span)
    if degree.is_positive is not True:
        raise LocalMathError(Diagnostic("invalid_argument_value", "Степень корня должна быть положительной", span))


def _root(value: sp.Expr, degree: sp.Expr) -> sp.Expr:
    import sympy as sp

    if value.is_negative is True and degree.is_odd is True:
        return sp.real_root(value, degree)
    return sp.root(value, degree)


def _mod_arguments(arguments: Arguments, span: Span | None) -> None:
    _real(arguments, span)
    if arguments[1].is_zero is True:
        raise LocalMathError(Diagnostic("division_by_zero", "Деление на ноль", span))


def _round_arguments(arguments: Arguments, span: Span | None) -> None:
    _real(arguments[:1], span)
    _integers(arguments[1:], span)


def _round(value: sp.Expr, digits: sp.Expr | int = 0) -> sp.Expr:
    import sympy as sp

    # Preserve the stored float value during scaling, including near a midpoint.
    if isinstance(value, sp.Float):
        value = sp.Rational(value)
    scale = sp.Integer(10) ** digits
    scaled = value * scale
    lower = sp.floor(scaled)
    fraction = scaled - lower
    if fraction > sp.S.Half or (fraction == sp.S.Half and lower.is_odd):
        lower += 1
    return lower / scale


def _trunc(value: sp.Expr) -> sp.Expr:
    import sympy as sp

    return sp.sign(value) * sp.floor(sp.Abs(value))


def _log10(value: sp.Expr) -> sp.Expr:
    import sympy as sp

    return sp.log(value, 10)


def _log2(value: sp.Expr) -> sp.Expr:
    import sympy as sp

    return sp.log(value, 2)


_MATRIX = "sympy:ImmutableMatrix"
_SCALAR = "sympy:Expr"
POLE_FUNCTIONS = frozenset({
    "tan", "cot", "atan2", "tanh", "coth", "atanh", "acoth", "ln", "log", "log10", "log2",
})


# A scalar handler alone does not establish a contract for arrays.
AUTO_ELEMENTWISE = frozenset({
    "sin", "cos", "tan", "cot", "asin", "acos", "atan", "atan2", "acot",
    "sinh", "cosh", "tanh", "coth", "asinh", "acosh", "atanh", "acoth",
    "sqrt", "root", "exp", "ln", "log", "log10", "log2",
    "erf", "erfc", "erfi",
    "round", "floor", "ceil", "trunc", "abs", "sign", "re", "im",
})
EXPLICIT_ELEMENTWISE = AUTO_ELEMENTWISE | {"mod", "factorial", "binomial", "arg", "conjugate", "complex"}

SYMBOLIC_FUNCTIONS = frozenset({
    "sin", "cos", "tan", "cot", "asin", "acos", "atan", "atan2", "acot",
    "sinh", "cosh", "tanh", "coth", "asinh", "acosh", "atanh", "acoth",
    "sqrt", "root", "exp", "ln", "log", "log10", "log2",
    "erf", "erfc", "erfi",
    "abs", "re", "im", "arg", "conjugate", "complex",
})


FUNCTIONS = MappingProxyType({
    "sin": BuiltinFunction("sympy:sin"),
    "cos": BuiltinFunction("sympy:cos"),
    "tan": BuiltinFunction("sympy:tan"),
    "cot": BuiltinFunction("sympy:cot"),
    "asin": BuiltinFunction("sympy:asin"),
    "acos": BuiltinFunction("sympy:acos"),
    "atan": BuiltinFunction("sympy:atan"),
    "atan2": BuiltinFunction("sympy:atan2", 2, 2, _real),
    "acot": BuiltinFunction("sympy:acot"),
    "sinh": BuiltinFunction("sympy:sinh"),
    "cosh": BuiltinFunction("sympy:cosh"),
    "tanh": BuiltinFunction("sympy:tanh"),
    "coth": BuiltinFunction("sympy:coth"),
    "asinh": BuiltinFunction("sympy:asinh"),
    "acosh": BuiltinFunction("sympy:acosh"),
    "atanh": BuiltinFunction("sympy:atanh"),
    "acoth": BuiltinFunction("sympy:acoth"),
    "sqrt": BuiltinFunction("sympy:sqrt"),
    "root": BuiltinFunction(_root, 2, 2, _root_arguments),
    "exp": BuiltinFunction("sympy:exp"),
    "erf": BuiltinFunction("sympy:erf"),
    "erfc": BuiltinFunction("sympy:erfc"),
    "erfi": BuiltinFunction("sympy:erfi"),
    "ln": BuiltinFunction("sympy:log"),
    "log": BuiltinFunction(_log10),
    "log10": BuiltinFunction(_log10),
    "log2": BuiltinFunction(_log2),
    "round": BuiltinFunction(_round, 1, 2, _round_arguments),
    "floor": BuiltinFunction("sympy:floor", validate=_real),
    "ceil": BuiltinFunction("sympy:ceiling", validate=_real),
    "trunc": BuiltinFunction(_trunc, validate=_real),
    "abs": BuiltinFunction("sympy:Abs"),
    "min": BuiltinFunction("sympy:Min", max_args=None, validate=_real, matrix_samples=True),
    "max": BuiltinFunction("sympy:Max", max_args=None, validate=_real, matrix_samples=True),
    "sign": BuiltinFunction("sympy:sign"),
    "mod": BuiltinFunction("sympy:Mod", 2, 2, _mod_arguments),
    "factorial": BuiltinFunction("sympy:factorial", validate=_nonnegative_integers),
    "binomial": BuiltinFunction("sympy:binomial", 2, 2, _nonnegative_integers),
    "re": BuiltinFunction("sympy:re"),
    "im": BuiltinFunction("sympy:im"),
    "arg": BuiltinFunction("sympy:arg", validate=_arg_arguments),
    "conjugate": BuiltinFunction(
        "sympy:conjugate", matrix_handler=MatrixBuiltinFunction("equaxis.engine.matrix_arithmetic:MatrixArithmetic.conjugate", (_MATRIX,)),
    ),
    "complex": BuiltinFunction(_complex, 2, 2, _real),
    "sum": BuiltinFunction("equaxis.engine.statistics:sum_values", 1, None, _real, checked_arithmetic=True, matrix_samples=True),
    "prod": BuiltinFunction("equaxis.engine.statistics:product_values", 1, None, _real, checked_arithmetic=True, matrix_samples=True),
    "mean": BuiltinFunction("equaxis.engine.statistics:mean", 1, None, _real, checked_arithmetic=True, matrix_samples=True),
    "median": BuiltinFunction("equaxis.engine.statistics:median", 1, None, _real, checked_arithmetic=True, matrix_samples=True),
    "variance": BuiltinFunction("equaxis.engine.statistics:variance", 1, None, _real, checked_arithmetic=True, matrix_samples=True),
    "sample_variance": BuiltinFunction("equaxis.engine.statistics:sample_variance", 2, None, _real, checked_arithmetic=True, matrix_samples=True),
    "stdev": BuiltinFunction("equaxis.engine.statistics:stdev", 1, None, _real, checked_arithmetic=True, matrix_samples=True),
    "sample_stdev": BuiltinFunction("equaxis.engine.statistics:sample_stdev", 2, None, _real, checked_arithmetic=True, matrix_samples=True),
    "rms": BuiltinFunction("equaxis.engine.statistics:rms", 1, None, _real, checked_arithmetic=True, matrix_samples=True),
    "hadamard": MatrixBuiltinFunction("equaxis.engine.matrix_arithmetic:MatrixArithmetic.hadamard", (_MATRIX, _MATRIX)),
    "zeros": MatrixBuiltinFunction("equaxis.engine.matrix_arithmetic:MatrixArithmetic.zeros", (_SCALAR, _SCALAR)),
    "ones": MatrixBuiltinFunction("equaxis.engine.matrix_arithmetic:MatrixArithmetic.ones", (_SCALAR, _SCALAR)),
    "identity": MatrixBuiltinFunction("equaxis.engine.matrix_arithmetic:MatrixArithmetic.identity", (_SCALAR,)),
    "fill": MatrixBuiltinFunction("equaxis.engine.matrix_arithmetic:MatrixArithmetic.fill", (_SCALAR, _SCALAR, _SCALAR)),
    "diag": MatrixBuiltinFunction("equaxis.engine.matrix_arithmetic:MatrixArithmetic.diag", (_MATRIX,)),
    "rows": MatrixBuiltinFunction(lambda _, matrix: _integer(matrix.rows), (_MATRIX,)),
    "cols": MatrixBuiltinFunction(lambda _, matrix: _integer(matrix.cols), (_MATRIX,)),
    "size": MatrixBuiltinFunction(lambda _, matrix: _integer(len(matrix)), (_MATRIX,)),
    "length": MatrixBuiltinFunction(lambda arithmetic, vector: _integer(arithmetic.length(vector)), (_MATRIX,)),
    "range": MatrixBuiltinFunction("equaxis.engine.ranges:numerical_range", (_SCALAR, _SCALAR, _SCALAR), optional_args=1),
    "transpose": MatrixBuiltinFunction("equaxis.engine.matrix_arithmetic:MatrixArithmetic.transpose", (_MATRIX,)),
    "reshape": MatrixBuiltinFunction("equaxis.engine.matrix_arithmetic:MatrixArithmetic.reshape", (_MATRIX, _SCALAR, _SCALAR)),
    "adjoint": MatrixBuiltinFunction("equaxis.engine.matrix_arithmetic:MatrixArithmetic.adjoint", (_MATRIX,)),
    "row": MatrixBuiltinFunction("equaxis.engine.matrix_arithmetic:MatrixArithmetic.row", (_MATRIX, object), uses_origin=True),
    "col": MatrixBuiltinFunction("equaxis.engine.matrix_arithmetic:MatrixArithmetic.col", (_MATRIX, object), uses_origin=True),
    "augment": MatrixBuiltinFunction("equaxis.engine.matrix_arithmetic:MatrixArithmetic.augment", (_MATRIX, _MATRIX)),
    "stack": MatrixBuiltinFunction("equaxis.engine.matrix_arithmetic:MatrixArithmetic.stack", (_MATRIX, _MATRIX)),
    "submatrix": MatrixBuiltinFunction("equaxis.engine.matrix_arithmetic:MatrixArithmetic.submatrix", (_MATRIX, object, object, object, object), uses_origin=True),
    "det": MatrixBuiltinFunction("equaxis.engine.matrix_arithmetic:MatrixArithmetic.determinant", (_MATRIX,)),
    "inv": MatrixBuiltinFunction("equaxis.engine.matrix_arithmetic:MatrixArithmetic.inverse", (_MATRIX,)),
    "rank": MatrixBuiltinFunction("equaxis.engine.matrix_arithmetic:MatrixArithmetic.rank", (_MATRIX,)),
    "trace": MatrixBuiltinFunction("equaxis.engine.matrix_arithmetic:MatrixArithmetic.trace", (_MATRIX,)),
    "dot": MatrixBuiltinFunction("equaxis.engine.matrix_arithmetic:MatrixArithmetic.dot", (_MATRIX, _MATRIX)),
    "cross": MatrixBuiltinFunction("equaxis.engine.matrix_arithmetic:MatrixArithmetic.cross", (_MATRIX, _MATRIX)),
    "norm": MatrixBuiltinFunction("equaxis.engine.matrix_arithmetic:MatrixArithmetic.norm", (_MATRIX,)),
    "norm_fro": MatrixBuiltinFunction("equaxis.engine.matrix_arithmetic:MatrixArithmetic.norm_fro", (_MATRIX,)),
    "lsolve": MatrixBuiltinFunction("equaxis.engine.matrix_arithmetic:MatrixArithmetic.solve", (_MATRIX, _MATRIX)),
    **{name: operation for name, operation in SYMBOLIC_TRANSFORMATIONS.items() if name != "series"},
})

@cache
def symbolic_result_functions():
    from sympy import FunctionClass

    return MappingProxyType({
        function.handler: name for name, function in FUNCTIONS.items()
        if (name in SYMBOLIC_FUNCTIONS or name == "sign") and isinstance(function.handler, FunctionClass)
    })


def resolve_function(name: str, count: int, span: Span | None) -> BuiltinFunction | MatrixBuiltinFunction | SymbolicTransformation:
    function = FUNCTIONS.get(name)
    if function is None:
        raise EngineError(Diagnostic("unknown_function", f"Неизвестная функция: {name}", span))
    if isinstance(function, SymbolicTransformation):
        arity = len(function.parameters)
        _check_count(name, count, arity, arity, span)
        return function
    minimum = 1 if isinstance(function, BuiltinFunction) and function.matrix_samples else function.min_args
    _check_count(name, count, minimum, function.max_args, span)
    return function


def _check_count(name: str, count: int, minimum: int, maximum: int | None, span: Span | None) -> None:
    if count < minimum or (maximum is not None and count > maximum):
        if maximum is None:
            expected = f"не менее {minimum}"
        elif minimum == maximum:
            expected = str(minimum)
        else:
            expected = f"от {minimum} до {maximum}"
        message = f"{name}: ожидаемое число аргументов {expected}, получено {count}"
        raise EngineError(Diagnostic("argument_count", message, span))
