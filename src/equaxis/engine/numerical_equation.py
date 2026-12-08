"""Bounded real root searches over checked equation operands."""

from collections.abc import Callable
from dataclasses import dataclass, replace
from typing import NoReturn

from mpmath import MPContext, mpf
import sympy as sp
from sympy.core.evalf import PrecisionExhausted
from sympy.polys.polyerrors import BasePolynomialError

from .ast import Span
from .diagnostics import Diagnostic, EngineError
from .equation import EquationOperands, NONNEGATIVE, NONZERO, constraint_domain
from .limits import EvaluationBudget, check_matrix_size, check_number, fail_limit
from .numerics import approximate_number
from .symbolic_transformations import differentiate_number, preflight_symbolic_operation, substitute_symbols


_DOMAIN = "nsolve_domain"
_NONCONVERGENCE = "nsolve_nonconvergence"


def _domain_error(span: Span | None) -> NoReturn:
    fail_limit(_DOMAIN, "nsolve: не подтверждена действительная область определения или непрерывность", span)


def _nonconvergence(span: Span | None) -> NoReturn:
    fail_limit(_NONCONVERGENCE, "nsolve: не удалось подтвердить сходимость с заданной точностью", span)


@dataclass(frozen=True)
class _Sample:
    point: mpf
    coordinate: sp.Expr
    residual: mpf
    expression: sp.Expr


class _RealEvaluation:
    _refine_zeros = False

    def __init__(self, precision: int, budget: EvaluationBudget, span: Span | None):
        self.precision = precision
        self.budget = budget
        self.span = span
        self.mp = MPContext()
        self.mp.dps = precision + 15
        self.tolerance = self.mp.power(10, -precision)
        self.step_tolerance = self.tolerance / 100

    def _real(self, value: sp.Expr, span: Span | None) -> mpf:
        self.budget.consume(span)
        check_number(value, self.budget.limits, span)
        if isinstance(value, sp.Rational):
            return self.mp.mpf(int(value.p)) / int(value.q)
        try:
            number = approximate_number(value, self.mp.dps)
            if self._refine_zeros and number is sp.S.Zero:
                # Nested functions can return a numerical zero after
                # cancellation even when the exact probe is off the root.
                self.budget.consume(span)
                number = approximate_number(value, 2 * self.mp.dps + 15)
        except PrecisionExhausted:
            _nonconvergence(span)
        if not isinstance(number, sp.Float) or number.is_finite is not True:
            _domain_error(span)
        check_number(number, self.budget.limits, span)
        return self.mp.make_mpf(number._mpf_)

    def _coordinate(self, point: mpf) -> sp.Rational:
        value = sp.Float(point._mpf_, precision=self.mp.prec)
        check_number(value, self.budget.limits, self.span)
        return sp.Rational(value)

    def _at(self, expression: sp.Expr, coordinates: dict[sp.Expr, sp.Expr], span: Span | None) -> sp.Expr:
        try:
            return substitute_symbols(expression, coordinates, self.budget, span, defer_exponential=True)
        except EngineError as error:
            if error.diagnostic.code in {"division_by_zero", "numeric_error", "invalid_argument_value"}:
                _domain_error(error.diagnostic.span)
            raise

    def _check_domains(self, operands: EquationOperands, coordinates: dict[sp.Expr, sp.Expr]) -> None:
        for constraint in operands.constraints:
            value = self._at(constraint.expression, coordinates, constraint.span)
            number = self._real(value, constraint.span)
            if constraint.allowed == NONZERO:
                valid = number != 0
            elif constraint.allowed == NONNEGATIVE:
                valid = number >= 0
            else:
                valid = number > 0
            if not valid:
                _domain_error(constraint.span)

    def _residual(self, expression: sp.Expr) -> mpf:
        value = self._real(expression, self.span)
        if not value and expression != 0:
            _nonconvergence(self.span)
        return value


class _Search(_RealEvaluation):
    def __init__(
        self, operands: EquationOperands, variable: sp.Symbol, precision: int,
        budget: EvaluationBudget, span: Span | None,
    ):
        super().__init__(precision, budget, span)
        self.operands = operands
        self.variable = variable
        # Secant converges only linearly at a multiple root.
        self.iterations = 20 * precision + 64

    def _sample(self, point: mpf, coordinate: sp.Expr | None = None) -> _Sample:
        self.budget.consume(self.span)
        coordinate = self._coordinate(point) if coordinate is None else coordinate
        coordinates = {self.variable: coordinate}
        self._check_domains(self.operands, coordinates)
        left = self._at(self.operands.left, coordinates, self.span)
        right = self._at(self.operands.right, coordinates, self.span)
        residual = left - right
        return _Sample(point, coordinate, self._residual(residual), residual)

    def _continuity(self, first: _Sample, second: _Sample) -> None:
        if not self.operands.constraints or first.coordinate == second.coordinate:
            return
        lower, upper = sorted((first.coordinate, second.coordinate))
        interval = sp.Interval(lower, upper)
        for constraint in self.operands.constraints:
            try:
                domain = constraint_domain(constraint, self.variable, interval, self.budget, guarded_real=True)
                missing = interval - domain
            except (ArithmeticError, BasePolynomialError, NotImplementedError, TypeError, ValueError):
                _domain_error(constraint.span)
            if missing is not sp.S.EmptySet:
                _domain_error(constraint.span)

    def _secant_point(self, first: _Sample, second: _Sample) -> mpf:
        if abs(first.residual) > abs(second.residual):
            first, second = second, first
        difference = second.residual - first.residual
        if abs(difference) <= 8 * self.mp.eps * abs(second.residual):
            difference = self._real(second.expression - first.expression, self.span)
        if not difference:
            _nonconvergence(self.span)
        return first.point - first.residual * (second.point - first.point) / difference

    def bracket(self, lower: _Sample, upper: _Sample) -> tuple[_Sample, mpf]:
        scale = max(abs(lower.residual), abs(upper.residual))
        if not lower.residual or not upper.residual:
            return (lower if not lower.residual else upper), scale
        if (lower.residual > 0) == (upper.residual > 0):
            fail_limit("nsolve_no_sign_change", "nsolve: на границах интервала нет необходимой смены знака невязки", self.span)
        self._continuity(lower, upper)

        for iteration in range(self.iterations):
            a, b = lower.point, upper.point
            best = lower if abs(lower.residual) <= abs(upper.residual) else upper
            if b - a <= abs(best.point) * self.step_tolerance and abs(best.residual) <= scale * self.tolerance:
                return best, scale
            middle = (a + b) / 2
            if iteration == 0 and a < 0 < b:
                point = self.mp.zero
            elif iteration % 2 == 0:
                proposal = self._secant_point(lower, upper)
                point = proposal if a < proposal < b else middle
            else:
                point = middle
            if not a < point < b:
                _nonconvergence(self.span)
            sample = self._sample(point)
            if not sample.residual:
                return sample, scale
            if (sample.residual > 0) == (lower.residual > 0):
                lower = sample
            else:
                upper = sample
        _nonconvergence(self.span)

    def _neighbor(self, initial: _Sample) -> _Sample:
        step = (abs(initial.point) or self.mp.one) / 100
        for _ in range(8):
            for direction in (1, -1):
                try:
                    return self._sample(initial.point + direction * step)
                except EngineError as error:
                    if error.diagnostic.code != _DOMAIN:
                        raise
            step /= 2
        _domain_error(self.span)

    def _move(self, current: _Sample, point: mpf) -> _Sample:
        for _ in range(8):
            try:
                return self._sample(point)
            except EngineError as error:
                if error.diagnostic.code != _DOMAIN:
                    raise
            point = (point + current.point) / 2
        _domain_error(self.span)

    def _nearby_bracket(self, sample: _Sample) -> bool:
        radius = abs(sample.point) * self.tolerance
        if not radius:
            return False
        try:
            left = self._sample(sample.point - radius)
            right = self._sample(sample.point + radius)
        except EngineError as error:
            if error.diagnostic.code != _DOMAIN:
                raise
            return False
        self._continuity(left, right)
        if not left.residual or not right.residual or (left.residual > 0) != (right.residual > 0):
            return True
        return self._certify_multiple_root(left, right)

    def _certify_multiple_root(self, left: _Sample, right: _Sample) -> bool:
        # An even root need not change the original residual's sign. Exact
        # factors or a square-free polynomial give a zero-equivalent sign test.
        residual = self.operands.left - self.operands.right
        pending = list(sp.Mul.make_args(residual))
        while pending:
            part = pending.pop()
            self.budget.consume(self.span)
            if not part.has(self.variable):
                continue
            if part.func is sp.Abs or isinstance(part, sp.Pow) and part.exp.is_Integer and part.exp.is_positive:
                pending.extend(sp.Mul.make_args(part.args[0]))
                continue
            if part.is_polynomial(self.variable):
                preflight_symbolic_operation(part, self.budget, self.span, rational=True)
                polynomial = part.as_poly(self.variable)
                if polynomial is not None and polynomial.domain.is_Exact:
                    part = polynomial.sqf_part().as_expr()
                    check_number(part, self.budget.limits, self.span)
            values = [self._real(self._at(part, {self.variable: sample.coordinate}, self.span), self.span)
                      for sample in (left, right)]
            a, b = values
            if not a or not b or (a > 0) != (b > 0):
                return True
        return False

    def secant(self, initial: _Sample) -> tuple[_Sample, mpf]:
        if not initial.residual:
            return initial, self.mp.zero
        previous, current = initial, self._neighbor(initial)
        scale = max(abs(previous.residual), abs(current.residual))
        initial_size = max(abs(previous.point), abs(current.point))
        checked_zero = False
        for _ in range(self.iterations):
            if not current.residual:
                return current, scale
            point = self._secant_point(previous, current)
            step = abs(point - current.point)
            if (step <= abs(current.point) * self.step_tolerance
                    and abs(current.residual) < abs(previous.residual)
                    and abs(current.residual) <= scale * self.tolerance):
                if self._nearby_bracket(current):
                    return current, scale
                _nonconvergence(self.span)
            if not checked_zero and abs(point) <= initial_size * self.tolerance:
                checked_zero = True
                try:
                    zero = self._sample(self.mp.zero)
                except EngineError as error:
                    if error.diagnostic.code != _DOMAIN:
                        raise
                else:
                    if not zero.residual:
                        return zero, scale
            if not step:
                _nonconvergence(self.span)
            previous, current = current, self._move(current, point)
        _nonconvergence(self.span)

    def finish(
        self, sample: _Sample, scale: mpf, controls: tuple[sp.Expr, ...],
        original: Callable[[], EquationOperands],
    ) -> sp.Float:
        value = sp.Float(sample.point._mpf_ if sample.point else 0, self.precision)
        check_number(value, self.budget.limits, self.span)
        rounded = sp.Rational(value)
        _, _, exponent, bits = value._mpf_
        quantum = sp.S(2)**(exponent + bits - value._prec)
        if len(controls) == 2:
            lower, upper = controls
            if rounded < lower or rounded > upper:
                shifted = rounded + quantum if rounded < lower else rounded - quantum
                value = sp.Float(shifted, self.precision)
                rounded = sp.Rational(value)
                if rounded < lower or rounded > upper:
                    _nonconvergence(self.span)
        operands = original()

        def verify(coordinate):
            coordinates = {self.variable: coordinate}
            self._check_domains(operands, coordinates)
            return (self._at(side, coordinates, self.span) for side in (operands.left, operands.right))

        try:
            left, right = verify(rounded)
        except EngineError as error:
            if sample.residual or len(controls) != 1 or error.diagnostic.code != _DOMAIN:
                raise
            # At an exact domain endpoint the nearest rounded value may be outside.
            shift = quantum if rounded < sample.coordinate else -quantum
            value = sp.Float(rounded + shift, self.precision)
            rounded = sp.Rational(value)
            left, right = verify(rounded)
        check_number(value, self.budget.limits, self.span)
        rounded_error = abs(self._real(left - right, self.span))
        final_scale = max(scale, abs(self._real(left, self.span)), abs(self._real(right, self.span)))
        # An independently verified exact root can be rounded even at a domain boundary.
        if sample.residual and rounded_error > 10 * self.tolerance * final_scale:
            _nonconvergence(self.span)
        return value


def find_root(
    operands: EquationOperands, variable: sp.Symbol, controls: tuple[sp.Expr, ...],
    original: Callable[[], EquationOperands], precision: int, budget: EvaluationBudget, span: Span | None,
) -> sp.Float:
    search = _Search(operands, variable, precision, budget, span)
    if len(controls) == 2 and sp.Lt(*controls) is not sp.S.true:
        fail_limit("nsolve_invalid_interval", "nsolve: нижняя граница должна быть меньше верхней", span)
    try:
        if len(controls) == 1:
            initial, = controls
            root, scale = search.secant(search._sample(search._real(initial, span), initial))
        else:
            lower, upper = (search._sample(search._real(bound, span), bound) for bound in controls)
            root, scale = search.bracket(lower, upper)
        return search.finish(root, scale, controls, original)
    except (ArithmeticError, BasePolynomialError, TypeError, ValueError) as error:
        raise EngineError(Diagnostic(_NONCONVERGENCE,
                                     "nsolve: не удалось подтвердить сходимость с заданной точностью", span)) from error


@dataclass(frozen=True)
class _SystemSample:
    residuals: tuple[mpf, ...]
    magnitudes: tuple[mpf, ...]

    def error(self, scales: tuple[mpf, ...]) -> mpf:
        return max(abs(value) / scale if scale else abs(value)
                   for value, scale in zip(self.residuals, scales, strict=True))


class _NewtonSearch(_RealEvaluation):
    _refine_zeros = True

    def __init__(
        self, equations: tuple[EquationOperands, ...], variables: tuple[sp.Symbol, ...],
        precision: int, budget: EvaluationBudget, span: Span | None,
    ):
        super().__init__(precision, budget, span)
        self.equations = equations
        self.variables = variables
        size = len(variables)
        check_matrix_size(size, size, budget.limits, span)
        self.jacobian = tuple(
            tuple(self._partial(residual, variable) for variable in variables)
            for residual in (equation.left - equation.right for equation in equations)
        )

    def _partial(self, residual: sp.Expr, variable: sp.Symbol) -> sp.Expr | None:
        try:
            return differentiate_number(residual, variable, 1, self.budget, self.span)
        except EngineError as error:
            if error.diagnostic.code != "unsupported_derivative":
                raise
            return None

    def _coordinates(self, point: tuple[mpf, ...]) -> dict[sp.Expr, sp.Expr]:
        return {variable: self._coordinate(value) for variable, value in zip(self.variables, point, strict=True)}

    def _operands_at(self, equation: EquationOperands, coordinates: dict[sp.Expr, sp.Expr]) -> tuple[sp.Expr, sp.Expr]:
        self._check_domains(equation, coordinates)
        return (self._at(equation.left, coordinates, self.span), self._at(equation.right, coordinates, self.span))

    def _sample(self, coordinates: dict[sp.Expr, sp.Expr]) -> _SystemSample:
        residuals, magnitudes = [], []
        for equation in self.equations:
            left, right = self._operands_at(equation, coordinates)
            magnitudes.append(max(abs(self._real(left, self.span)), abs(self._real(right, self.span))))
            residuals.append(self._residual(left - right))
        return _SystemSample(tuple(residuals), tuple(magnitudes))

    def _singular(self) -> NoReturn:
        fail_limit("nsolve_singular_jacobian", "nsolve: матрица Якоби вырождена или численно неразрешима", self.span)

    def _difference(
        self, equation: EquationOperands, variable: sp.Symbol, coordinates: dict[sp.Expr, sp.Expr],
    ) -> mpf:
        center = coordinates[variable]
        scale = abs(self._real(center, self.span)) or self.mp.one
        # A centered quotient has second-order truncation error. Reserve
        # working digits for both the subtraction and the change of step.
        width = self._coordinate(scale * self.mp.power(10, -(self.mp.dps // 3)))

        def residual(offset: sp.Expr) -> sp.Expr:
            left, right = self._operands_at(equation, {**coordinates, variable: center + offset})
            return left - right

        def slope(step: sp.Expr) -> mpf:
            return self._residual((residual(step) - residual(-step)) / (2 * step))

        coarse, fine = slope(width), slope(width / 2)
        if abs(coarse - fine) > max(abs(coarse), abs(fine)) / 8:
            self._singular()
        return fine

    def _direction(
        self, coordinates: dict[sp.Expr, sp.Expr], sample: _SystemSample,
    ) -> tuple[tuple[mpf, ...], tuple[tuple[mpf, ...], ...]]:
        size = len(self.variables)
        self.budget.consume(self.span, size**3 + 3 * size**2)
        jacobian = tuple(
            tuple(self._difference(equation, variable, coordinates) if entry is None
                  else self._real(self._at(entry, coordinates, self.span), self.span)
                  for entry, variable in zip(row, self.variables, strict=True))
            for row, equation in zip(self.jacobian, self.equations, strict=True)
        )
        # Equilibrate rows and columns before the pivot test so differing
        # equation and variable scales do not by themselves imply singularity.
        rows = tuple(max(map(abs, row)) for row in jacobian)
        if not all(rows):
            self._singular()
        matrix = tuple(tuple(entry / scale for entry in row) for row, scale in zip(jacobian, rows, strict=True))
        columns = tuple(max(map(abs, column)) for column in zip(*matrix, strict=True))
        if not all(columns):
            self._singular()
        matrix = self.mp.matrix([[entry / scale for entry, scale in zip(row, columns, strict=True)] for row in matrix])
        rhs = self.mp.matrix([-value / scale for value, scale in zip(sample.residuals, rows, strict=True)])
        try:
            solution = self.mp.lu_solve(matrix, rhs)
        except ZeroDivisionError:
            self._singular()
        direction = tuple(value / scale for value, scale in zip(solution, columns, strict=True))
        if not all(map(self.mp.isfinite, direction)):
            _nonconvergence(self.span)
        return direction, jacobian

    def _confirm_domain(
        self, coordinates: dict[sp.Expr, sp.Expr], direction: tuple[mpf, ...],
    ) -> None:
        guards = tuple(constraint for equation in self.equations for constraint in equation.constraints
                       if constraint.allowed != NONNEGATIVE)
        if not guards or not any(direction):
            return
        # Reject apparent roots at excluded points even when rounding and
        # cancellation leave the trial coordinates just to one side of a hole.
        parameter = sp.Dummy(real=True)
        interval = sp.Interval(0, 2)
        line = {variable: coordinates[variable] + self._coordinate(step) * parameter
                for variable, step in zip(self.variables, direction, strict=True)}
        for guard in guards:
            try:
                expression = substitute_symbols(guard.expression, line, self.budget, guard.span, preserve_form=True)
                constraint = replace(guard, expression=expression)
                domain = constraint_domain(constraint, parameter, interval, self.budget, guarded_real=True)
                missing = interval - domain
            except (ArithmeticError, BasePolynomialError, NotImplementedError, TypeError, ValueError):
                _domain_error(guard.span)
            if missing is not sp.S.EmptySet:
                _domain_error(guard.span)

    def search(self, initial: tuple[sp.Expr, ...], step_scales: tuple[sp.Expr, ...]) -> tuple[sp.Float, ...]:
        point = tuple(self._real(value, self.span) for value in initial)
        floors = tuple(self._real(value, self.span) for value in step_scales)
        coordinates = dict(zip(self.variables, initial, strict=True))
        sample = self._sample(coordinates)
        # Multiple roots may converge only linearly.
        for _ in range(20 * self.precision + 64):
            direction, jacobian = self._direction(coordinates, sample)
            coordinate_scales = tuple(max(abs(value), abs(step)) for value, step in zip(point, direction, strict=True))
            scales = tuple(max(magnitude, self.mp.fdot(map(abs, row), coordinate_scales))
                           for row, magnitude in zip(jacobian, sample.magnitudes, strict=True))
            error = sample.error(scales)
            if not any(sample.residuals):
                return self._finish(coordinates, scales)
            scales_for_step = tuple(max(floor, abs(value)) for floor, value in zip(floors, point, strict=True))
            step_size = self._step_size(scales_for_step, direction)
            if error <= self.tolerance and step_size <= self.step_tolerance:
                # Probe the entire correction, even when adding it at the
                # working precision would round back to the same point.
                probe = {variable: coordinates[variable] + self._coordinate(step)
                         for variable, step in zip(self.variables, direction, strict=True)}
                probe_sample = self._sample(probe)
                correction, _ = self._direction(probe, probe_sample)
                # A regular root gives a sharply smaller Newton correction.
                # A small residual near a flat tail or a singularity can
                # satisfy the first test while failing this one.
                if probe_sample.error(scales) <= self.tolerance and self._step_size(scales_for_step, correction) <= step_size / 8:
                    self._confirm_domain(coordinates, direction)
                    return self._finish(probe, scales)

            domain_error = None
            for backtrack in range(24):
                trial = tuple(value + self.mp.ldexp(step, -backtrack) for value, step in zip(point, direction, strict=True))
                if trial == point:
                    _nonconvergence(self.span)
                trial_coordinates = self._coordinates(trial)
                try:
                    trial_sample = self._sample(trial_coordinates)
                except EngineError as exc:
                    if exc.diagnostic.code != _DOMAIN:
                        raise
                    domain_error = exc
                    continue
                domain_error = None
                if trial_sample.error(scales) < error:
                    break
            else:
                if domain_error is not None:
                    raise domain_error
                _nonconvergence(self.span)

            point, coordinates, sample = trial, trial_coordinates, trial_sample
        _nonconvergence(self.span)

    @staticmethod
    def _step_size(scales: tuple[mpf, ...], direction: tuple[mpf, ...]) -> mpf:
        return max(abs(step) / scale for scale, step in zip(scales, direction, strict=True))

    def _finish(self, coordinates: dict[sp.Expr, sp.Expr], scales: tuple[mpf, ...]) -> tuple[sp.Float, ...]:
        values = tuple(sp.Float(coordinates[variable], self.precision) for variable in self.variables)
        for value in values:
            check_number(value, self.budget.limits, self.span)
        rounded = {variable: sp.Rational(value) for variable, value in zip(self.variables, values, strict=True)}
        verified = self._sample(rounded)
        final_scales = tuple(max(scale, magnitude) for scale, magnitude in zip(scales, verified.magnitudes, strict=True))
        if verified.error(final_scales) > 10 * self.tolerance:
            _nonconvergence(self.span)
        return values


def find_system_root(
    equations: tuple[EquationOperands, ...], variables: tuple[sp.Symbol, ...], initial: tuple[sp.Expr, ...],
    precision: int, budget: EvaluationBudget, span: Span | None, *, step_scales: tuple[sp.Expr, ...],
) -> tuple[sp.Float, ...]:
    try:
        return _NewtonSearch(equations, variables, precision, budget, span).search(initial, step_scales)
    except (ArithmeticError, BasePolynomialError, TypeError, ValueError) as error:
        raise EngineError(Diagnostic(_NONCONVERGENCE,
                                     "nsolve: не удалось подтвердить сходимость с заданной точностью", span)) from error
