"""Exact sets of solutions for one scalar equation."""

from dataclasses import dataclass
from functools import cmp_to_key
from typing import NoReturn

import sympy as sp
from sympy.polys.polyerrors import BasePolynomialError

from .ast import AttachUnit, Call, Comparison, Expression, Group, MatrixLiteral, Name, Span, UnitReference
from .context import formal_symbol_argument
from .diagnostics import Diagnostic, EngineError
from .limits import EvaluationBudget, check_matrix_size, check_number, fail_limit
from .symbolic_transformations import check_symbolic_size, preflight_symbolic_operation, substitute


_DOMAINS = {"real": sp.S.Reals, "complex": sp.S.Complexes}
NONZERO = sp.Complement(sp.S.Complexes, sp.FiniteSet(0))
POSITIVE = sp.Interval.open(0, sp.oo)
NONNEGATIVE = sp.Interval(0, sp.oo)


@dataclass(frozen=True)
class Unknown:
    name: Name
    annotation: UnitReference | None = None


@dataclass(frozen=True)
class SolveArguments:
    equations: tuple[Comparison, ...]
    declarations: tuple[Unknown, ...]
    domain: sp.Set
    system: bool
    symbolic: bool = False


def solve_arguments(node: Call) -> SolveArguments:
    if len(node.arguments) not in (2, 3, 4):
        fail_limit("argument_count", "solve: ожидается от 2 до 4 аргументов", node.span)
    first = _ungroup(node.arguments[0])
    system = isinstance(first, MatrixLiteral)
    if system:
        equations, declarations = _system_arguments(node)
    else:
        equation, declaration = _equation_arguments(node)
        equations, declarations = (equation,), (declaration,)
    domain = sp.S.Reals
    modifiers = node.arguments[2:]
    symbolic = bool(modifiers and modifiers[0] == Name("symbolic"))
    if symbolic:
        modifiers = modifiers[1:]
    if len(modifiers) > 1:
        fail_limit("argument_count", "solve: четвёртый аргумент доступен в режиме symbolic", node.span)
    if modifiers:
        marker, = modifiers
        if not isinstance(marker, Name) or marker.identifier not in _DOMAINS:
            fail_limit("solve_invalid_domain", "solve: область решения должна быть real или complex", marker.span)
        domain = _DOMAINS[marker.identifier]
    return SolveArguments(equations, declarations, domain, system, symbolic)


@dataclass(frozen=True)
class NumericalSolveArguments:
    equations: tuple[Comparison, ...]
    declarations: tuple[Unknown, ...]
    controls: tuple[Expression, ...] | Expression
    system: bool


def nsolve_arguments(node: Call) -> NumericalSolveArguments:
    if len(node.arguments) not in (3, 4):
        fail_limit("argument_count", "nsolve: ожидается 3 или 4 аргумента", node.span)
    if isinstance(_ungroup(node.arguments[0]), MatrixLiteral):
        if len(node.arguments) != 3:
            fail_limit("argument_count", "nsolve: для системы ожидается 3 аргумента", node.span)
        equations, declarations = _system_arguments(node)
        if len(equations) != len(declarations):
            fail_limit("nsolve_size_mismatch", "nsolve: число уравнений и неизвестных должно совпадать", node.span)
        initial = _ungroup(node.arguments[2])
        if isinstance(initial, MatrixLiteral):
            controls = _vector(initial, "nsolve_invalid_argument", "nsolve: ожидается вектор начальных приближений")
            check_initial_size(len(equations), len(controls), initial.span)
            return NumericalSolveArguments(equations, declarations, controls, True)
        return NumericalSolveArguments(equations, declarations, initial, True)
    equation, variable = _equation_arguments(node)
    return NumericalSolveArguments((equation,), (variable,), node.arguments[2:], False)


def check_initial_size(size: int, controls: int, span: Span | None) -> None:
    if size != controls:
        fail_limit("nsolve_size_mismatch", "nsolve: число начальных приближений должно совпадать с числом неизвестных", span)


def _system_arguments(node: Call) -> tuple[tuple[Comparison, ...], tuple[Unknown, ...]]:
    name = node.function.identifier
    elements = _vector(node.arguments[0], f"{name}_expected_equations", f"{name}: ожидается вектор уравнений")
    equations = tuple(_equation(item, name, system=True) for item in elements)
    variables = _vector(node.arguments[1], f"{name}_expected_variables", f"{name}: ожидается вектор искомых имён")
    declarations = tuple(map(_unknown, variables))
    names = set()
    for declaration in declarations:
        variable = declaration.name
        if variable.identifier in names:
            fail_limit(f"{name}_duplicate_variable", f"{name}: искомые переменные должны быть уникальны", variable.span)
        names.add(variable.identifier)
    return equations, declarations


def _ungroup(node: Expression) -> Expression:
    while isinstance(node, Group):
        node = node.expression
    return node


def _vector(node: Expression, code: str, message: str) -> tuple[Expression, ...]:
    node = _ungroup(node)
    if not isinstance(node, MatrixLiteral) or min(node.rows, node.cols) != 1 or not node.elements:
        fail_limit(code, message, node.span)
    return node.elements


def _equation(node: Expression, name: str, *, system: bool = False) -> Comparison:
    equation = _ungroup(node)
    if not isinstance(equation, Comparison) or equation.operator != "==":
        expected = "каждый элемент первого вектора" if system else "первый аргумент"
        fail_limit(f"{name}_expected_equation", f"{name}: {expected} должен быть уравнением с оператором ==", equation.span)
    return equation


def _unknown(node: Expression) -> Unknown:
    return Unknown(formal_symbol_argument(node, allow_unit=True), node.unit if isinstance(node, AttachUnit) else None)


def _equation_arguments(node: Call) -> tuple[Comparison, Unknown]:
    return _equation(node.arguments[0], node.function.identifier), _unknown(node.arguments[1])


@dataclass(frozen=True)
class EquationConstraint:
    expression: sp.Expr
    allowed: sp.Set
    span: Span | None


@dataclass(frozen=True)
class EquationOperands:
    left: sp.Expr
    right: sp.Expr
    constraints: tuple[EquationConstraint, ...]
    significant_digits: int | None = None


def _unavailable(span: Span | None) -> NoReturn:
    fail_limit("solve_unavailable", "solve: не удалось подтвердить точное полное множество решений", span)


def _conditional(span: Span | None) -> NoReturn:
    fail_limit("solve_conditional", "solve: решение зависит от условий на параметры. Задайте их значения", span)


def _empty(span: Span | None) -> NoReturn:
    fail_limit("solve_no_solutions", "solve: в выбранной области нет решений", span)


def _infinite_solutions(span: Span | None) -> NoReturn:
    fail_limit("solve_infinite", "solve: уравнение имеет бесконечное множество решений", span)


def _check(expression: sp.Expr, budget: EvaluationBudget, span: Span | None) -> None:
    budget.consume(span, check_symbolic_size(expression, budget.limits, span))
    check_number(expression, budget.limits, span)


def _zero(expression: sp.Expr, budget: EvaluationBudget, span: Span | None) -> bool | None:
    _check(expression, budget, span)
    if expression.is_zero is not None:
        return expression.is_zero
    reduced = sp.simplify(expression)
    _check(reduced, budget, span)
    return reduced.is_zero


def _root_zero(
    expression: sp.Expr, variable: sp.Symbol, root: sp.Expr, budget: EvaluationBudget, span: Span | None,
) -> bool | None:
    # Complex RootOf values do not always have useful zero assumptions after substitution.
    if isinstance(root, sp.CRootOf) and expression.is_polynomial(variable):
        polynomial = expression.as_poly(variable)
        if polynomial is not None and (polynomial.domain.is_ZZ or polynomial.domain.is_QQ):
            modulus = sp.Poly(root.poly.as_expr().xreplace({root.poly.gen: variable}), variable, domain="QQ")
            return polynomial.rem(modulus).is_zero
    return _zero(substitute(expression, variable, root, budget, span), budget, span)


def _allowed(
    constraint: EquationConstraint, variable: sp.Symbol, root: sp.Expr, budget: EvaluationBudget,
) -> bool | None:
    expression, allowed, span = constraint.expression, constraint.allowed, constraint.span
    if allowed == NONZERO:
        zero = _root_zero(expression, variable, root, budget, span)
        return None if zero is None else not zero
    value = substitute(expression, variable, root, budget, span)
    _check(value, budget, span)
    membership = allowed.contains(value)
    if membership not in (sp.S.true, sp.S.false):
        membership = allowed.contains(sp.simplify(value))
    return True if membership is sp.S.true else False if membership is sp.S.false else None


def constraint_domain(
    constraint: EquationConstraint, variable: sp.Symbol, domain: sp.Set, budget: EvaluationBudget,
    *, guarded_real: bool = False,
) -> sp.Set:
    expression, allowed = constraint.expression, constraint.allowed
    preflight_symbolic_operation(expression, budget, constraint.span, rational=True)
    if allowed == NONZERO:
        return domain - sp.solveset(expression, variable, domain)
    if expression.is_real is False:
        return sp.S.EmptySet
    if expression.is_real is not True and not guarded_real:
        _unavailable(constraint.span)
    condition = sp.Gt(expression, 0) if allowed == POSITIVE else sp.Ge(expression, 0)
    return sp.solveset(condition, variable, domain)


def _parameter_root(expression: sp.Expr, variable: sp.Symbol, domain: sp.Set, span: Span | None) -> sp.Expr:
    if isinstance(expression, sp.Pow) and expression.exp.is_Integer and expression.exp.is_positive:
        expression = expression.base
    polynomial = expression.as_poly(variable)
    if polynomial is None or polynomial.degree() != 1:
        _conditional(span)
    leading, constant = polynomial.all_coeffs()
    if leading.is_zero is not False:
        _conditional(span)
    root = -constant / leading
    # Unknown parameters may be any finite scalar. Keep their original symbols in the result.
    assumed = root.xreplace({symbol: sp.Dummy(complex=True) for symbol in root.free_symbols})
    if domain.contains(assumed) is not sp.S.true:
        _conditional(span)
    return root


def _exponent(term: sp.Expr, variable: sp.Symbol) -> sp.Expr | None:
    if term == 1:
        return sp.S.Zero
    if term.func is sp.exp:
        return term.args[0]
    if isinstance(term, sp.Pow) and not term.base.has(variable) and term.base.is_zero is False:
        return term.exp * sp.log(term.base)
    return None


def _complex_exponential(
    expression: sp.Expr, variable: sp.Symbol, domain: sp.Set, budget: EvaluationBudget, span: Span | None,
) -> sp.Set:
    # Dividing by a nonzero exponential preserves all branches. Inverting each side
    # separately in SymPy can otherwise return just one root of 2**z == 3**z.
    terms = [term.as_independent(variable, as_Add=False) for term in sp.Add.make_args(expression)]
    if any(coefficient.is_zero is not False for coefficient, _ in terms):
        _unavailable(span)
    exponents = [_exponent(term, variable) for _, term in terms]
    if any(exponent is None for exponent in exponents):
        _unavailable(span)
    if len(terms) == 1:
        return sp.S.EmptySet
    if len(terms) != 2:
        _unavailable(span)
    first, second = exponents
    exponent = first - second
    preflight_symbolic_operation(exponent, budget, span, rational=True)
    ratio = -terms[1][0] / terms[0][0]
    if not exponent.has(variable):
        zero = _zero(sp.exp(exponent) - ratio, budget, span)
        if zero is None:
            _unavailable(span)
        return domain if zero else sp.S.EmptySet
    linear = exponent.as_poly(variable)
    if linear is None or linear.degree() != 1:
        _unavailable(span)
    slope, constant = linear.all_coeffs()
    if slope.is_zero is not False:
        _unavailable(span)
    offset = (sp.log(ratio) - constant) / slope
    step = 2 * sp.pi * sp.I / slope
    _check(offset, budget, span)
    _check(step, budget, span)
    if domain is sp.S.Reals:
        imaginary_offset, imaginary_step = sp.im(offset), sp.im(step)
        if imaginary_step.is_zero is False:
            index = -imaginary_offset / imaginary_step
            if index.is_integer is False:
                return sp.S.EmptySet
            if index.is_integer is not True:
                _unavailable(span)
            return sp.FiniteSet(sp.re(offset) + index * sp.re(step))
        if imaginary_offset.is_zero is False and imaginary_step.is_zero is True:
            return sp.S.EmptySet
        if imaginary_offset.is_zero is not True or imaginary_step.is_zero is not True:
            _unavailable(span)
    index = sp.Dummy(integer=True)
    return sp.ImageSet(sp.Lambda(index, offset + index * step), sp.S.Integers)


def _complex_logarithmic(
    expression: sp.Expr, variable: sp.Symbol, budget: EvaluationBudget, span: Span | None,
) -> sp.Set:
    constant, dependent = expression.as_independent(variable, as_Add=True)
    terms = [term.as_independent(variable, as_Add=False) for term in sp.Add.make_args(dependent)]
    scale = terms[0][0]
    ratios = [coefficient / scale for coefficient, _ in terms]
    if scale.is_zero is not False or any(
        term.func is not sp.log or len(term.args) != 1 or not isinstance(ratio, sp.Rational)
        for (_, term), ratio in zip(terms, ratios, strict=True)
    ):
        _unavailable(span)
    multiplier = sp.ilcm(*(ratio.q for ratio in ratios), 1)
    product = sp.S.One
    for (_, term), ratio in zip(terms, ratios, strict=True):
        factor = budget.arithmetic("^", term.args[0], multiplier * ratio, span=span)
        product = budget.arithmetic("*", product, factor, span=span)
    # Exponentiation gives necessary conditions. Verify every finite candidate
    # against the principal logarithms in the original equation.
    candidate_equation = product - sp.exp(-constant * multiplier / scale)
    preflight_symbolic_operation(candidate_equation, budget, span, rational=True)
    if not candidate_equation.is_rational_function(variable):
        _unavailable(span)
    candidates = sp.solveset(candidate_equation, variable, sp.S.Complexes)
    if _finite_candidates(candidates) is None:
        _unavailable(span)
    return candidates


def _solution_set(
    expression: sp.Expr, variable: sp.Symbol, domain: sp.Set, budget: EvaluationBudget, span: Span | None,
) -> sp.Set:
    if (domain is sp.S.Complexes or expression.has(sp.I)) and (
        any(part.has(variable) for part in expression.atoms(sp.exp))
        or any(part.exp.has(variable) for part in expression.atoms(sp.Pow))
    ):
        return _complex_exponential(expression, variable, domain, budget, span)
    if domain is sp.S.Complexes and any(part.has(variable) for part in expression.atoms(sp.log)):
        return _complex_logarithmic(expression, variable, budget, span)
    if domain is sp.S.Reals and expression.has(sp.I):
        # A real unknown can occur in an equation with complex coefficients.
        # Invert both real equations to keep every periodic branch.
        real, imaginary = expression.as_real_imag()
        for part in (real, imaginary):
            preflight_symbolic_operation(part, budget, span, rational=True)
        return sp.Intersection(sp.solveset(real, variable, domain), sp.solveset(imaginary, variable, domain))
    return sp.solveset(expression, variable, domain)


def _complex_modulus(
    expression: sp.Expr, variable: sp.Symbol, constraints: tuple[EquationConstraint, ...],
    budget: EvaluationBudget, span: Span | None,
) -> sp.Set | None:
    constant, dependent = expression.as_independent(variable, as_Add=True)
    coefficient, modulus = dependent.as_independent(variable, as_Add=False)
    if modulus.func is not sp.Abs or coefficient.is_zero is not False:
        return None
    radius = -constant / coefficient
    if radius.is_real is False or radius.is_negative is True:
        return sp.S.EmptySet
    argument = modulus.args[0]
    if radius.is_zero is True:
        return _solution_set(argument, variable, sp.S.Complexes, budget, span)
    affine = argument.as_poly(variable)
    if radius.is_positive is True and not constraints and affine is not None and affine.degree() == 1:
        _infinite_solutions(span)
    return None


def _infinite(solutions: sp.Set, budget: EvaluationBudget, span: Span | None) -> bool:
    budget.consume(span)
    if solutions.is_finite_set is False:
        return True
    if isinstance(solutions, sp.Union):
        return any(_infinite(part, budget, span) for part in solutions.args)
    if isinstance(solutions, sp.ImageSet) and solutions.base_sets == (sp.S.Integers,):
        parameter, = solutions.lamda.variables
        image = solutions.lamda.expr
        _check(image, budget, span)
        linear = image.as_poly(parameter)
        return linear is not None and linear.degree() == 1 and linear.LC().is_zero is False
    return False


def _finite_candidates(solutions: sp.Set) -> sp.FiniteSet | None:
    if solutions is sp.S.EmptySet or isinstance(solutions, sp.FiniteSet):
        return solutions
    if isinstance(solutions, sp.ConditionSet):
        return _finite_candidates(solutions.base_set)
    if isinstance(solutions, sp.Union):
        parts = tuple(map(_finite_candidates, solutions.args))
        if all(part is not None for part in parts):
            return sp.Union(*parts)
    return None


def compare_real_roots(left: sp.Expr, right: sp.Expr, budget: EvaluationBudget, span: Span | None) -> int:
    budget.consume(span)
    if left == right or sp.Eq(left, right) is sp.S.true:
        return 0
    less = sp.Lt(left, right)
    if less not in (sp.S.true, sp.S.false):
        _unavailable(span)
    return -1 if less is sp.S.true else 1


def _ordered(roots: list[sp.Expr], budget: EvaluationBudget, span: Span | None) -> tuple[sp.Expr, ...]:
    real = [root for root in roots if root.is_real is True]
    other = sorted((root for root in roots if root.is_real is not True), key=sp.default_sort_key)

    def compare(left, right):
        return compare_real_roots(left, right, budget, span)
    real.sort(key=cmp_to_key(compare))
    unique = []
    for root in real:
        if not unique or compare(unique[-1], root):
            unique.append(root)
    return (*unique, *other)


def solve_equation(
    left: sp.Expr, right: sp.Expr, variable: sp.Symbol, domain: sp.Set,
    constraints: tuple[EquationConstraint, ...], budget: EvaluationBudget, span: Span | None,
) -> tuple[sp.Expr, ...]:
    expression = left - right
    preflight_symbolic_operation(expression, budget, span, rational=True)
    _check(expression, budget, span)
    try:
        if expression.free_symbols - {variable}:
            root = _parameter_root(expression, variable, domain, span)
            if any(_allowed(constraint, variable, root, budget) is not True for constraint in constraints):
                _conditional(span)
            return (root,)

        if variable not in expression.free_symbols:
            constant_zero = _zero(expression, budget, span)
            if constant_zero is None:
                _unavailable(span)
            candidates = domain if constant_zero else sp.S.EmptySet
        else:
            candidates = (_complex_modulus(expression, variable, constraints, budget, span)
                          if domain is sp.S.Complexes and expression.has(sp.Abs) else None)
            if candidates is None:
                candidates = _solution_set(expression, variable, domain, budget, span)
        finite = _finite_candidates(candidates)
        if finite is None:
            if candidates.has(sp.ConditionSet):
                _unavailable(span)
            for constraint in constraints:
                budget.consume(constraint.span)
                if constraint.expression.free_symbols - {variable}:
                    _conditional(span)
                candidates &= constraint_domain(constraint, variable, domain, budget)
            if not candidates.has(sp.ConditionSet) and _infinite(candidates, budget, span):
                _infinite_solutions(span)
            finite = _finite_candidates(candidates)
            if finite is None:
                _unavailable(span)

        if finite is sp.S.EmptySet:
            _empty(span)
        roots = []
        for root in finite:
            _check(root, budget, span)
            if root.free_symbols or root.has(sp.Float) or root.is_finite is not True:
                _unavailable(span)
            if domain.contains(root) is not sp.S.true:
                _unavailable(span)
            unconfirmed = False
            for constraint in constraints:
                allowed = _allowed(constraint, variable, root, budget)
                if allowed is False:
                    break
                unconfirmed |= allowed is None
            else:
                zero = _root_zero(expression, variable, root, budget, span)
                if zero is False:
                    continue
                if zero is None or unconfirmed:
                    if any(constraint.expression.free_symbols - {variable} for constraint in constraints):
                        _conditional(span)
                    _unavailable(span)
                roots.append(root)
        if not roots:
            _empty(span)
        check_matrix_size(len(roots), 1, budget.limits, span)
        return _ordered(roots, budget, span)
    except (NotImplementedError, BasePolynomialError, ValueError, TypeError) as error:
        # Some SymPy inversions and set operations have no implementation for the requested domain.
        raise EngineError(Diagnostic("solve_unavailable",
                                     "solve: не удалось подтвердить точное полное множество решений", span)) from error
