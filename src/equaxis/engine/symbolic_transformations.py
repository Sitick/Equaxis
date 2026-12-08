"""Bound explicit transformations and substitute only into supported SymPy expressions."""

from collections.abc import Callable

import sympy as sp
from sympy.polys.polyerrors import PolynomialError

from .ast import Span
from .diagnostics import Diagnostic, EngineError
from .functions import FUNCTIONS, SYMBOLIC_RESULT_FUNCTIONS, SymbolicTransformation
from .limits import EvaluationBudget, EvaluationLimits, check_number, fail_limit


TRANSFORMATION_NOTICE = "Формальное преобразование может менять область определения исходного выражения."
_RATIONAL_OPERATIONS = {"simplify", "factor", "cancel", "apart"}
_LOG_BASES = {sp.S(2): "log2", sp.S(10): "log10"}
_ScalarOperation = Callable[[str, tuple[sp.Expr, ...]], sp.Expr]


def check_symbolic_size(number: sp.Expr, limits: EvaluationLimits, span: Span | None) -> int:
    pending = [(number, 1)]
    count = 0
    while pending:
        part, depth = pending.pop()
        count += 1
        if depth > limits.max_ast_depth:
            fail_limit("expression_too_deep", "Превышена глубина символьного результата", span)
        if count + len(pending) + len(part.args) > limits.max_ast_nodes:
            fail_limit("ast_limit_exceeded", "Превышено число узлов символьного результата", span)
        pending.extend((child, depth + 1) for child in part.args)
    return count


def substitute(
    expression: sp.Expr, variable: sp.Symbol, replacement: sp.Expr,
    budget: EvaluationBudget, span: Span | None, *, defer_exponential: bool = False,
) -> sp.Expr:
    return _rewrite(expression, {variable: replacement}, budget, span, preserve_form=False,
                    deferred=set() if defer_exponential else None)


def substitute_symbols(
    expression: sp.Expr, replacements: dict[sp.Expr, sp.Expr], budget: EvaluationBudget,
    span: Span | None, *, preserve_form: bool = False, defer_exponential: bool = False,
) -> sp.Expr:
    if not replacements:
        return expression
    return _rewrite(expression, replacements, budget, span, preserve_form=preserve_form,
                    deferred=set() if defer_exponential else None)


def differentiate_number(
    result: sp.Expr, formal: sp.Symbol, order: int, budget: EvaluationBudget, span: Span | None,
) -> sp.Expr:
    for _ in range(order):
        size = check_symbolic_size(result, budget.limits, span)
        # A product rule can visit and copy factors for each differentiated term.
        fanout = max((len(part.args) for part in sp.preorder_traversal(result) if type(part) is sp.Mul), default=1)
        budget.consume(span, size * fanout)
        try:
            result = sp.diff(result, formal, simplify=False)
        except (NotImplementedError, ValueError, TypeError) as error:
            raise EngineError(Diagnostic("unsupported_derivative", "Производная этого выражения не поддерживается", span)) from error
        check_symbolic_size(result, budget.limits, span)
        check_number(result, budget.limits, span)
        if any(
            part.args and type(part) not in (sp.Add, sp.Mul, sp.Pow) and type(part) not in SYMBOLIC_RESULT_FUNCTIONS
            for part in sp.preorder_traversal(result)
        ):
            fail_limit("unsupported_derivative", "Производную нельзя представить как поддерживаемое скалярное выражение", span)
        if result == 0:
            break
    return result


def evaluate_transformed_number(
    expression: sp.Expr, budget: EvaluationBudget, span: Span | None, calculate: _ScalarOperation,
) -> sp.Expr:
    return _rewrite(expression, {}, budget, span, preserve_form=False, calculate=calculate)


def validate_scalar_call(name: str, args: tuple[sp.Expr, ...], span: Span | None) -> None:
    if name in ("atan2", "complex"):
        if any(value.is_real is False for value in args):
            raise EngineError(Diagnostic("invalid_argument_type", "Ожидается вещественный аргумент", span))
    elif (validator := FUNCTIONS[name].validate) is not None:
        validator(args, span)
    if (
        name in ("ln", "log", "log10", "log2", "cot", "coth") and args[0].is_zero is True
        or name in ("atanh", "acoth") and ((args[0] - 1).is_zero is True or (args[0] + 1).is_zero is True)
        or name == "atan2" and all(arg.is_zero is True for arg in args)
    ):
        raise EngineError(Diagnostic("numeric_error", "Функция не определена для этих аргументов", span))


def preflight_symbolic_operation(
    expression: sp.Expr, budget: EvaluationBudget, span: Span | None, *, rational: bool,
) -> None:
    """Charge the tree and estimate additive growth before asking SymPy to expand it."""
    maximum = budget.limits.max_ast_nodes

    def bounded(terms: int) -> int:
        if terms > maximum:
            fail_limit("ast_limit_exceeded", "Преобразование может превысить допустимый размер выражения", span)
        return terms

    def visit(part) -> tuple[int, int]:
        budget.consume(span)
        children = [visit(child) for child in part.args]
        if type(part) is sp.Add:
            return bounded(sum(terms for terms, _ in children)), max(degree for _, degree in children)
        if type(part) is sp.Mul:
            count, degree = 1, 0
            for terms, child_degree in children:
                count, degree = bounded(count * terms), degree + child_degree
            return count, degree
        if type(part) is sp.Pow and isinstance(part.exp, sp.Integer):
            terms, degree = children[0]
            exponent = abs(int(part.exp))
            count = 1
            # C(terms + exponent - 1, exponent) with early saturation.
            for index in range(1, min(terms - 1, exponent) + 1):
                count = bounded(count * (terms + exponent - index) // index)
            return count, exponent * degree
        return 1, 0 if part.is_number else 1

    terms, degree = visit(expression)
    if rational and degree > maximum:
        fail_limit("ast_limit_exceeded", "Превышена допустимая степень для преобразования полинома", span)
    budget.consume(span, terms)


def _rewrite(
    expression: sp.Expr, replacements: dict[sp.Expr, sp.Expr], budget: EvaluationBudget,
    span: Span | None, *, preserve_form: bool, calculate: _ScalarOperation | None = None,
    deferred: set[sp.Expr] | None = None,
) -> sp.Expr:
    """Replace atoms in allowed constructors. In substitution, check powers before rebuilding."""
    budget.consume(span)
    if expression in replacements:
        return replacements[expression]
    if not expression.args:
        return expression
    arguments = tuple(_rewrite(child, replacements, budget, span, preserve_form=preserve_form, calculate=calculate,
                               deferred=deferred)
                      for child in expression.args)
    if calculate is None and all(before is after for before, after in zip(expression.args, arguments, strict=True)):
        return expression
    constructor = type(expression)
    if deferred is not None and (
        any(argument in deferred for argument in arguments)
        or constructor is sp.exp and arguments[0].has(sp.log)
        and any(item.q > budget.limits.max_integer_bits for item in arguments[0].atoms(sp.Rational))
    ):
        # A parent constructor may simplify exp(q*log(a)) back to a radical
        # with a trial-dependent degree. Keep that branch ready for evalf.
        if constructor in (sp.Add, sp.Mul, sp.Pow) or constructor in SYMBOLIC_RESULT_FUNCTIONS:
            result = constructor(*arguments, evaluate=False)
            check_symbolic_size(result, budget.limits, span)
            check_number(result, budget.limits, span)
            deferred.add(result)
            return result
    if constructor is sp.Pow:
        base, exponent = arguments
        if base.is_zero is True and exponent.is_negative is True:
            raise EngineError(Diagnostic("division_by_zero", "Деление на ноль после подстановки", span))
        approximate = not isinstance(exponent, sp.Integer) and any(arg.has(sp.Float) for arg in arguments)
        if calculate is not None:
            result = calculate("^", arguments)
        elif preserve_form or approximate:
            result = sp.Pow(*arguments, evaluate=False)
        else:
            result = budget.arithmetic("^", base, exponent, span=span)
    elif constructor in (sp.Add, sp.Mul):
        if preserve_form:
            result = constructor(*arguments, evaluate=False)
        else:
            operation = "+" if constructor is sp.Add else "*"
            result, *remaining = arguments
            for argument in remaining:
                result = (budget.arithmetic(operation, result, argument, span=span) if calculate is None
                          else calculate(operation, (result, argument)))
    elif (function := SYMBOLIC_RESULT_FUNCTIONS.get(constructor)) is not None:
        if constructor is sp.log and len(arguments) == 2:
            function = _LOG_BASES.get(arguments[1])
            if function is None:
                raise EngineError(Diagnostic("unsupported_symbolic_result", "Неподдерживаемое основание логарифма", span))
            if calculate is not None:
                arguments = arguments[:1]
        if calculate is not None:
            result = calculate(function, arguments)
        elif not preserve_form:
            validate_scalar_call(function, arguments, span)
            result = (constructor(*arguments, evaluate=False) if any(arg.has(sp.Float) for arg in arguments)
                      else constructor(*arguments))
        else:
            result = constructor(*arguments, evaluate=False)
    else:
        raise EngineError(Diagnostic("unsupported_symbolic_result", "Нет представления для полученного символьного результата", span))
    if not preserve_form:
        check_symbolic_size(result, budget.limits, span)
    check_number(result, budget.limits, span)
    return result


def transform(
    name: str, operation: SymbolicTransformation, expression: sp.Expr, arguments: tuple[sp.Expr, ...],
    budget: EvaluationBudget, span: Span | None,
) -> sp.Expr:
    if not operation.preserves_domain:
        variable, replacement = arguments
        return substitute(expression, variable, replacement, budget, span)

    preflight_symbolic_operation(expression, budget, span, rational=name in _RATIONAL_OPERATIONS)
    # Polynomial algorithms may silently reconstruct Float coefficients as rationals.
    # Treat a stored Float as an opaque coefficient during the transformation.
    stored = sorted(expression.atoms(sp.Float), key=lambda value: (value._mpf_, value._prec))
    floats = {value: sp.Dummy(f"coefficient_{index}", real=True, finite=True)
              for index, value in enumerate(stored)}
    if floats:
        expression = _rewrite(expression, floats, budget, span, preserve_form=True)
    try:
        assert operation.handler is not None
        result = operation.handler(expression, *arguments)
    except ZeroDivisionError as error:
        raise EngineError(Diagnostic("division_by_zero", "Деление на ноль при преобразовании", span)) from error
    except (PolynomialError, NotImplementedError, ValueError, TypeError) as error:
        raise EngineError(Diagnostic(
            "symbolic_transformation_failed", f"{name}: преобразование для этого выражения недоступно", span,
        )) from error
    if floats:
        check_symbolic_size(result, budget.limits, span)
        result = _rewrite(
            result, {symbol: value for value, symbol in floats.items()}, budget, span, preserve_form=True,
        )
    return result
