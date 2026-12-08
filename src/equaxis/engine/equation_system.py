"""Exact systems solved through affine elimination and polynomial candidate sets."""

from functools import cmp_to_key

import sympy as sp
from sympy.polys.polyerrors import BasePolynomialError
from sympy.solvers.solveset import NonlinearError

from .ast import Span
from .diagnostics import Diagnostic, EngineError
from .equation import (
    EquationConstraint, EquationOperands, NONNEGATIVE, NONZERO, _check, _conditional, _empty,
    _infinite_solutions, _unavailable, _zero, compare_real_roots, solve_equation,
)
from .limits import EvaluationBudget, check_matrix_size
from .symbolic_transformations import preflight_symbolic_operation, substitute_symbols


_EXACT_SOLVER_ERRORS = (ArithmeticError, BasePolynomialError, NotImplementedError, TypeError, ValueError)


class _System:
    def __init__(
        self, equations: tuple[EquationOperands, ...], variables: tuple[sp.Symbol, ...],
        domain: sp.Set, budget: EvaluationBudget, span: Span | None,
    ):
        self.equations = equations
        self.variables = variables
        self.domain = domain
        self.budget = budget
        self.span = span
        self.residuals = tuple(equation.left - equation.right for equation in equations)
        self.constraints = tuple(dict.fromkeys(guard for equation in equations for guard in equation.constraints))
        expressions = (*self.residuals, *(guard.expression for guard in self.constraints))
        self.parameters = set().union(*(expr.free_symbols for expr in expressions)).difference(variables)

    def _replace(self, expression: sp.Expr, values: dict[sp.Expr, sp.Expr], span: Span | None = None) -> sp.Expr:
        return substitute_symbols(expression, values, self.budget, span if span is not None else self.span)

    def _admissible(self, point: tuple[sp.Expr, ...], *, open_domain: bool = False) -> bool | None:
        if len(point) != len(self.variables):
            _unavailable(self.span)
        values = dict(zip(self.variables, point, strict=True))
        assumptions = {symbol: sp.Dummy(complex=True) for symbol in self.parameters}
        unconfirmed = False
        for value in point:
            _check(value, self.budget, self.span)
            if value.has(sp.Float) or value.free_symbols - self.parameters:
                _unavailable(self.span)
            membership = self.domain.contains(value.xreplace(assumptions))
            if membership is sp.S.false:
                return False
            unconfirmed |= membership is not sp.S.true
        for guard in self.constraints:
            value = self._replace(guard.expression, values, guard.span).xreplace(assumptions)
            if guard.allowed == NONZERO:
                zero = _zero(value, self.budget, guard.span)
                if zero is True:
                    return False
                unconfirmed |= zero is None
                continue
            allowed = sp.Interval.open(0, sp.oo) if open_domain and guard.allowed == NONNEGATIVE else guard.allowed
            membership = allowed.contains(value)
            if membership not in (sp.S.true, sp.S.false):
                membership = allowed.contains(sp.simplify(value))
            if membership is sp.S.false:
                return False
            unconfirmed |= membership is not sp.S.true
        for equation in self.equations:
            left = self._replace(equation.left, values)
            right = self._replace(equation.right, values)
            zero = _zero((left - right).xreplace(assumptions), self.budget, self.span)
            if zero is False:
                return False
            unconfirmed |= zero is None
        return None if unconfirmed else True

    def _linear_cost(self, rows: int) -> None:
        width = len(self.variables)
        self.budget.consume(self.span, max(1, rows * width * min(rows, width)))

    def _affine_solution(self, matrix: sp.Matrix, rhs: sp.Matrix) -> tuple[sp.Expr, ...]:
        def exact_zero(value):
            result = _zero(value, self.budget, self.span)
            if result is None:
                if self.parameters:
                    _conditional(self.span)
                _unavailable(self.span)
            return result

        reduced, pivots = matrix.row_join(rhs).rref(iszerofunc=exact_zero)
        if len(self.variables) in pivots:
            _empty(self.span)
        free = tuple(index for index in range(len(self.variables)) if index not in pivots)
        solution = list(self.variables)
        for row, column in enumerate(pivots):
            solution[column] = reduced[row, -1] - sum(reduced[row, index] * solution[index] for index in free)
        return tuple(solution)

    def parameter_solution(self) -> tuple[sp.Expr, ...]:
        # A fixed coefficient matrix cannot lose rank for special parameter values.
        # Verify consistency and the domain for all finite parameter values.
        self._linear_cost(len(self.residuals))
        try:
            matrix, rhs = sp.linear_eq_to_matrix(self.residuals, self.variables)
        except NonlinearError:
            _conditional(self.span)
        if matrix.free_symbols:
            _conditional(self.span)
        point = self._affine_solution(matrix, rhs)
        if any(value.free_symbols.intersection(self.variables) for value in point):
            _conditional(self.span)
        if self._admissible(point) is not True:
            _conditional(self.span)
        return point

    def _affine_candidates(
        self, solution: tuple[sp.Expr, ...], *, complete: bool,
    ) -> tuple[tuple[sp.Expr, ...], ...]:
        free = set().union(*(value.free_symbols for value in solution))
        if not free:
            return (solution,)
        bindings = dict(zip(self.variables, solution, strict=True))
        guards = tuple(EquationConstraint(self._replace(guard.expression, bindings, guard.span), guard.allowed, guard.span)
                       for guard in self.constraints)
        if complete and all(
            guard.allowed == NONZERO and guard.expression.is_rational_function(*free) for guard in guards
        ):
            for guard in guards:
                zero = _zero(guard.expression, self.budget, guard.span)
                if zero is True:
                    _empty(self.span)
                if zero is None and not _nonzero_rational(guard.expression, tuple(free), self.budget, guard.span):
                    _unavailable(guard.span)
            # A finite union of proper algebraic subsets cannot cover an affine space.
            _infinite_solutions(self.span)
        if complete and self.domain is sp.S.Reals and all(
            guard.expression.is_rational_function(*free) for guard in guards
        ):
            for value in (sp.S.Zero, sp.S.One, sp.S.NegativeOne):
                settings = dict.fromkeys(free, value)
                point = tuple(self._replace(coordinate, settings) for coordinate in solution)
                if self._admissible(point, open_domain=True) is True:
                    _infinite_solutions(self.span)
        if len(free) != 1:
            _unavailable(self.span)
        variable, = free
        expressions = tuple(self._replace(residual, bindings) for residual in self.residuals)
        active = tuple(expression for expression in expressions if expression != 0) or (sp.S.Zero,)
        for expression in active:
            try:
                roots = solve_equation(expression, sp.S.Zero, variable, self.domain, guards, self.budget, self.span)
            except EngineError as error:
                if error.diagnostic.code == "solve_unavailable" or error.diagnostic.code == "solve_infinite" and len(active) > 1:
                    continue
                raise
            return tuple(tuple(self._replace(value, {variable: root}) for value in solution) for root in roots)
        _unavailable(self.span)

    def _basis(self, expressions: tuple[sp.Expr, ...], symbols: tuple[sp.Symbol, ...]) -> sp.GroebnerBasis:
        degrees = []
        for expression in expressions:
            preflight_symbolic_operation(expression, self.budget, self.span, rational=True)
            degrees.append(max(1, sp.total_degree(expression, *symbols)))
        # Charge a degree-based estimate before entering polynomial elimination.
        work = 1
        for degree in sorted(degrees, reverse=True)[:len(symbols)]:
            work *= int(degree)
            self.budget.require(self.span, work)
        self.budget.consume(self.span, work)
        self.budget.consume(self.span, len(expressions) * len(symbols)**2)
        basis = sp.groebner(expressions, *symbols, extension=True)
        field = basis.domain
        if not (field.is_ZZ or field.is_QQ or field.is_AlgebraicField or (
            (field.is_PolynomialRing or field.is_FractionField) and len(field.symbols) == 1
            and field.symbols[0].is_transcendental is True
        )):
            _unavailable(self.span)
        for expression in basis:
            _check(expression, self.budget, self.span)
        return basis

    def _regular_real_point(self, basis: sp.GroebnerBasis) -> bool:
        """A nonsingular point of fewer real equations than variables certifies a real family."""
        count = len(basis.polys)
        if not 0 < count < len(self.variables):
            return False
        pivots = []
        for polynomial in basis.polys:
            pivot = next((symbol for symbol, degree in zip(self.variables, polynomial.monoms()[0], strict=True)
                          if degree and symbol not in pivots), None)
            if pivot is None:
                return False
            pivots.append(pivot)
        fixed = [symbol for symbol in self.variables if symbol not in pivots]
        self.budget.consume(self.span, count**3)
        jacobian = sp.Matrix(list(basis)).jacobian(pivots)
        for value in (sp.S.Zero, sp.S.One, sp.S.NegativeOne):
            known = dict.fromkeys(fixed, value)
            sliced = tuple(self._replace(expression, known) for expression in basis)
            self.budget.consume(self.span, count**3)
            try:
                candidates = sp.solve_poly_system(sliced, *pivots, strict=True, extension=True)
            except _EXACT_SOLVER_ERRORS:
                continue
            for candidate in candidates or ():
                values = known | dict(zip(pivots, candidate, strict=True))
                point = tuple(values[symbol] for symbol in self.variables)
                if self._admissible(point, open_domain=True) is not True:
                    continue
                derivative = jacobian.applyfunc(lambda entry: self._replace(entry, values))
                if _zero(derivative.det(), self.budget, self.span) is False:
                    return True
        return False

    def candidates(self) -> tuple[tuple[sp.Expr, ...], ...]:
        if self.parameters:
            return (self.parameter_solution(),)

        model = _PolynomialSystem(self)
        if model.affine:
            self._linear_cost(len(model.polynomials))
            solution = (self._affine_solution(*sp.linear_eq_to_matrix(model.polynomials, self.variables))
                        if model.polynomials else self.variables)
            return self._affine_candidates(solution, complete=model.complete)

        if not model.lifted and model.linear_rows:
            self._linear_cost(len(model.linear_rows))
            solution = self._affine_solution(*sp.linear_eq_to_matrix(model.linear_rows, self.variables))
            if len(set().union(*(value.free_symbols for value in solution))) <= 1:
                try:
                    return self._affine_candidates(solution, complete=False)
                except EngineError as error:
                    if error.diagnostic.code != "solve_unavailable":
                        raise
        basis = self._basis(model.polynomials, model.symbols)
        if list(basis) == [sp.S.One]:
            _empty(self.span)
        if not basis.is_zero_dimensional:
            if (self.domain is sp.S.Reals and model.complete and model.rational_domain
                    and self._regular_real_point(basis)):
                _infinite_solutions(self.span)
            basis = model.exclude_poles(basis)
        if list(basis) == [sp.S.One]:
            _empty(self.span)
        if not basis.is_zero_dimensional:
            if (self.domain is sp.S.Complexes and model.complete and model.rational_domain
                    and not model.lifted):
                _infinite_solutions(self.span)
            _unavailable(self.span)
        roots = sp.solve_poly_system(list(basis), *basis.gens, strict=True, extension=True)
        return tuple(tuple(root[:len(self.variables)]) for root in roots or ())

    def order(self, points: set[tuple[sp.Expr, ...]]) -> tuple[tuple[sp.Expr, ...], ...]:
        def compare(left, right):
            for a, b in zip(left, right, strict=True):
                if order := compare_real_roots(a, b, self.budget, self.span):
                    return order
            return 0

        real, other = [], []
        for point in sorted(points, key=lambda row: sp.default_sort_key(sp.Tuple(*row))):
            (real if all(value.is_number and value.is_real is True for value in point) else other).append(point)
        real.sort(key=cmp_to_key(compare))
        unique = []
        for point in real:
            if not unique or compare(unique[-1], point):
                unique.append(point)
        for point in other:
            if not any(all(_zero(a - b, self.budget, self.span) is True for a, b in zip(point, prior, strict=True))
                       for prior in unique):
                unique.append(point)
        return tuple(unique)


def _nonzero_rational(expression, symbols, budget, span) -> bool:
    preflight_symbolic_operation(expression, budget, span, rational=True)
    numerator, _ = sp.fraction(sp.together(expression))
    poly = numerator.as_poly(*symbols)
    return poly is not None and not poly.is_zero and any(_zero(value, budget, span) is False for value in poly.coeffs())


class _PolynomialSystem:
    def __init__(self, system: _System):
        self.system = system
        self.symbols = system.variables
        self.polynomials: tuple[sp.Expr, ...] = ()
        self.linear_rows: list[sp.Expr] = []
        self.denominators: tuple[sp.Expr, ...] = ()
        self.complete = True
        self.affine = True

        for expression in system.residuals:
            self._add_equation(expression)
        self.lifted = self.symbols != system.variables
        self.rational_domain = not self.lifted and all(
            guard.expression.is_rational_function(*self.symbols)
            and (system.domain is sp.S.Reals or guard.allowed == NONZERO)
            for guard in system.constraints
        )

    def _lift(self, part: sp.Expr, auxiliary: dict[sp.Expr, tuple[sp.Expr, sp.Symbol, sp.Expr]]) -> sp.Expr:
        budget, span = self.system.budget, self.system.span
        budget.consume(span)
        if part in auxiliary:
            return auxiliary[part][0]
        if not part.has(*self.system.variables) or part in self.system.variables:
            return part
        if part.func in (sp.Add, sp.Mul):
            return part.func(*(self._lift(arg, auxiliary) for arg in part.args), evaluate=False)
        if part.func is sp.Pow and isinstance(part.exp, sp.Rational):
            base = self._lift(part.base, auxiliary)
            if part.exp.is_Integer:
                return sp.Pow(base, part.exp, evaluate=False)
            variable = sp.Dummy(real=True) if self.system.domain is sp.S.Reals else sp.Dummy()
            relation = budget.arithmetic("^", variable, part.exp.q, span=span) - base
            result = budget.arithmetic("^", variable, part.exp.p, span=span)
        elif part.func is sp.Abs and part.args[0].is_real is True:
            base = self._lift(part.args[0], auxiliary)
            variable = result = sp.Dummy(real=True)
            relation = variable**2 - budget.arithmetic("^", base, sp.S(2), span=span)
        elif part.func is sp.sign and part.args[0].is_real is True:
            variable = result = sp.Dummy(real=True)
            relation = variable**3 - variable
        else:
            raise NonlinearError("Unsupported algebraic operation")
        auxiliary[part] = result, variable, relation
        return result

    def _polynomial(self, expression: sp.Expr, symbols: tuple[sp.Symbol, ...]) -> tuple[sp.Poly, sp.Expr]:
        budget, span = self.system.budget, self.system.span
        preflight_symbolic_operation(expression, budget, span, rational=True)
        numerator, denominator = sp.fraction(sp.together(expression))
        _check(numerator, budget, span)
        _check(denominator, budget, span)
        polynomial = numerator.as_poly(*symbols)
        if polynomial is None:
            raise NonlinearError("Nonpolynomial numerator")
        return polynomial, denominator

    def _real_parts(self, polynomial: sp.Poly) -> tuple[sp.Expr, ...]:
        expressions = (polynomial.as_expr(),)
        if self.system.domain is sp.S.Reals and expressions[0].is_real is not True:
            real, imaginary = {}, {}
            for degrees, coefficient in polynomial.terms():
                self.system.budget.consume(self.system.span)
                real[degrees], imaginary[degrees] = coefficient.as_real_imag()
            expressions = tuple(sp.Poly.from_dict(terms, polynomial.gens).as_expr() for terms in (real, imaginary))
        parts = []
        for expression in expressions:
            terms = sp.Add.make_args(expression)
            if len(terms) > 1 and self.system.domain is sp.S.Reals and (
                all(term.is_nonnegative is True for term in terms) or all(term.is_nonpositive is True for term in terms)
            ):
                parts.extend(terms)
            elif expression != 0:
                parts.append(expression)
        return tuple(parts)

    def _add_equation(self, expression: sp.Expr) -> None:
        auxiliary = {}
        try:
            lifted = self._lift(expression, auxiliary)
            symbols = (*self.symbols, *(entry[1] for entry in auxiliary.values()))
            equations = (lifted, *(entry[2] for entry in auxiliary.values()))
            rows = tuple(self._polynomial(expr, symbols) for expr in equations)
        except NonlinearError:
            self.complete = False
            return
        self.symbols = symbols
        for polynomial, denominator in rows:
            parts = self._real_parts(polynomial)
            for part in parts:
                if part.has(*symbols):
                    self.polynomials += (part,)
                    if polynomial.total_degree() <= 1:
                        self.linear_rows.append(part)
                    continue
                zero = _zero(part, self.system.budget, self.system.span)
                if zero is False:
                    _empty(self.system.span)
                if zero is None:
                    _unavailable(self.system.span)
            self.affine &= not auxiliary and polynomial.total_degree() <= 1
            if denominator.has(*symbols):
                self.denominators += (denominator,)

    def exclude_poles(self, basis: sp.GroebnerBasis) -> sp.GroebnerBasis:
        # Saturation removes entire components lying on a rational pole.
        poles = list(self.denominators)
        for guard in self.system.constraints:
            if guard.allowed == NONZERO and guard.expression.is_rational_function(*self.symbols):
                polynomial, denominator = self._polynomial(guard.expression, self.symbols)
                poles.extend((polynomial.as_expr(), denominator))
        for value in poles:
            if not value.has(*self.symbols):
                zero = _zero(value, self.system.budget, self.system.span)
                if zero is True:
                    _empty(self.system.span)
                if zero is None:
                    _unavailable(self.system.span)
        if not any(value.has(*self.symbols) for value in poles):
            return basis
        inverse = sp.Dummy()
        equation = sp.Mul(inverse, *dict.fromkeys(poles), evaluate=False) - 1
        return self.system._basis((*basis, equation), (*self.symbols, inverse))


def solve_system(
    equations: tuple[EquationOperands, ...], variables: tuple[sp.Symbol, ...],
    domain: sp.Set, budget: EvaluationBudget, span: Span | None,
) -> tuple[tuple[sp.Expr, ...], ...]:
    if len(variables) == len(equations) == 1:
        equation, = equations
        roots = solve_equation(equation.left, equation.right, variables[0], domain, equation.constraints, budget, span)
        return tuple((root,) for root in roots)
    system = _System(equations, variables, domain, budget, span)
    try:
        for expression in system.residuals:
            preflight_symbolic_operation(expression, budget, span, rational=True)
        points = set()
        for point in system.candidates():
            admissible = system._admissible(point)
            if admissible is None:
                _unavailable(span)
            if admissible:
                points.add(point)
        if not points:
            _empty(span)
        ordered = system.order(points)
        check_matrix_size(len(variables), len(ordered), budget.limits, span)
        return ordered
    except _EXACT_SOLVER_ERRORS as error:
        raise EngineError(Diagnostic("solve_unavailable",
                                     "solve: не удалось подтвердить точное полное множество решений системы", span)) from error
