"""Early real numerical evaluation behind the existing evaluator's typed dispatch."""

from collections import Counter
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from math import isqrt
from time import perf_counter

from mpmath import MPContext
from mpmath.libmp import prec_to_dps
import sympy as sp

from .diagnostics import EngineError
from .limits import check_number


FUNCTIONS = frozenset(("sin", "cos", "tan", "exp", "ln", "log", "log10", "log2", "sqrt"))
_TRIG = frozenset(("sin", "cos", "tan"))
_LOG_BASE = {"log": 10, "log10": 10, "log2": 2}
_NUMPY_FUNCTIONS = frozenset(("sin", "cos", "exp"))
NUMPY_MAX_PRECISION = 12
NUMPY_MIN_ELEMENTS = 128


@dataclass
class BackendStatistics:
    calls: Counter = field(default_factory=Counter)
    elements: Counter = field(default_factory=Counter)
    seconds: Counter = field(default_factory=Counter)
    refusals: Counter = field(default_factory=Counter)
    conversions: int = 0


_statistics: ContextVar[BackendStatistics | None] = ContextVar("numeric_backend_statistics", default=None)


@contextmanager
def observe_backends():
    statistics = BackendStatistics()
    token = _statistics.set(statistics)
    try:
        yield statistics
    finally:
        _statistics.reset(token)


def _record(backend, count, started):
    if (statistics := _statistics.get()) is not None:
        statistics.calls[backend] += 1
        statistics.elements[backend] += count
        if started is not None:
            statistics.seconds[backend] += perf_counter() - started


def _refuse(reason, count=1):
    if (statistics := _statistics.get()) is not None:
        statistics.refusals[reason] += count
    return None


def _start_timer():
    return perf_counter() if _statistics.get() is not None else None


def _converted(count):
    if (statistics := _statistics.get()) is not None:
        statistics.conversions += count


def _record_preparation(backend, started):
    if started is not None:
        _statistics.get().seconds[backend + "_preparation"] += perf_counter() - started


def _checked_float(value, digits, limits, span):
    result = sp.Float(value, digits)
    try:
        check_number(result, limits, span)
    except EngineError:
        return _refuse("float_storage_limit")
    if result.is_finite is not True:
        return _refuse("nonfinite_result")
    _converted(1)
    return result


def _exact_rational_case(name, value):
    if value == 0 and name in ("sin", "cos", "tan", "exp", "sqrt"):
        return sp.S.One if name in ("cos", "exp") else sp.S.Zero
    if value == 1 and (name == "ln" or name in _LOG_BASE):
        return sp.S.Zero
    if name == "sqrt" and value > 0:
        p, q = int(value.p), int(value.q)
        a, b = isqrt(p), isqrt(q)
        if a*a == p and b*b == q:
            return sp.Rational(a, b)
    if name in _LOG_BASE and value > 0 and (value.p == 1 or value.q == 1):
        power, exact = sp.integer_log(max(int(value.p), int(value.q)), _LOG_BASE[name])
        if exact:
            return sp.Integer(power if value.q == 1 else -power)
    return None


class NumericBackend:
    def __init__(self, digits):
        self.digits = digits
        self._mp = None

    @staticmethod
    def supports(name):
        return name in FUNCTIONS

    @property
    def mp(self):
        if self._mp is None:
            self._mp = MPContext()
            self._mp.dps = self.digits + 15
        return self._mp

    def _argument(self, value):
        started = _start_timer()
        mp = self.mp
        _converted(1)
        if isinstance(value, sp.Rational):
            converted = mp.mpf(int(value.p)) / int(value.q)
        else:
            converted = mp.make_mpf(value._mpf_)
        _record_preparation("mpmath", started)
        return converted

    def rational_division(self, quotient, limits, span):
        value = self._argument(quotient)
        _record("mpmath", 1, None)
        return _checked_float(value._mpf_, self.digits, limits, span)

    def unary(self, name, value, limits, span):
        if isinstance(value, sp.Rational):
            exact = _exact_rational_case(name, value)
            if exact is not None:
                _record("exact_special", 1, None)
                return exact
        elif not isinstance(value, sp.Float) or value.is_finite is not True:
            return _refuse("symbolic_or_complex_argument")
        if (name == "sqrt" and value < 0) or (name in ("ln", *_LOG_BASE) and value <= 0):
            return _refuse("domain_or_pole")
        if name in _TRIG and abs(value) > 10**6:
            return _refuse("trigonometric_argument_reduction")
        if name == "exp" and abs(value) > limits.max_integer_bits // 2:
            return _refuse("exponential_range")

        digits = min(self.digits, prec_to_dps(value._prec)) if isinstance(value, sp.Float) else self.digits
        mp = self.mp
        argument = self._argument(value)
        started = _start_timer()
        try:
            if name in ("ln", *_LOG_BASE):
                if isinstance(value, sp.Rational) and value.q < 2*value.p < 3*value.q:
                    # Preserve the small difference from one before binary conversion.
                    result = mp.log1p(mp.mpf(int(value.p - value.q)) / int(value.q))
                else:
                    result = mp.ln(argument)
                if name in _LOG_BASE:
                    result /= mp.ln(_LOG_BASE[name])
            else:
                result = getattr(mp, name)(argument)
                if name in _TRIG and argument:
                    # Argument rounding is amplified near zeros, and by 1/cos² for tan.
                    relative_budget = mp.power(10, -digits) / 8
                    input_error = 8 * mp.eps * abs(argument)
                    sensitivity = abs(mp.sin(argument) * mp.cos(argument)) if name == "tan" else abs(result)
                    if input_error > relative_budget * sensitivity:
                        return _refuse("near_trigonometric_zero_or_pole")
        except (ArithmeticError, ValueError):
            return _refuse("mpmath_numeric_error")
        finally:
            _record("mpmath", 1, started)
        if not isinstance(result, mp.mpf) or not mp.isfinite(result):
            return _refuse("nonfinite_or_complex_result")
        return _checked_float(result._mpf_, digits, limits, span)

    def batch(self, name, values, limits, span):
        if name not in _NUMPY_FUNCTIONS or self.digits > NUMPY_MAX_PRECISION or len(values) < NUMPY_MIN_ELEMENTS:
            return None
        try:
            import numpy as np
        except (ImportError, OSError):
            return _refuse("numpy_unavailable")
        started = _start_timer()
        arguments = []
        for value in values:
            if not isinstance(value, sp.Rational):
                return _refuse("numpy_nonrational_argument")
            p, q = int(value.p), int(value.q)
            if abs(p).bit_length() > 53 or q.bit_length() > 53:
                return _refuse("numpy_argument_conversion")
            argument = p / q
            if abs(argument) > 64:
                return _refuse("numpy_argument_range")
            arguments.append(argument)
        inputs = np.asarray(arguments, dtype=np.float64)
        _converted(len(values))
        _record_preparation("numpy", started)
        started = _start_timer()
        outputs = getattr(np, name)(inputs)
        _record("numpy", len(values), started)
        # A conservative absolute margin for conversion and the libm/ufunc result
        # under the bounded argument range. Relative admission fails closed near zeros.
        margin = 8 * np.finfo(np.float64).eps * (1 + np.abs(inputs))
        relative_margin = margin if name == "exp" else margin / np.maximum(np.abs(outputs), np.finfo(float).tiny)
        accepted = np.isfinite(outputs) & (relative_margin <= 10.0**(-self.digits) / 8)
        results = []
        for original, value, suitable in zip(values, outputs, accepted, strict=True):
            if original == 0:
                result = _exact_rational_case(name, original)
            elif suitable:
                result = _checked_float(float(value), self.digits, limits, span)
            else:
                _refuse("numpy_relative_error_bound")
                result = self.unary(name, original, limits, span)
            if result is None:
                return None
            results.append(result)
        return results


def backend_for(budget, digits):
    backend = getattr(budget, "numeric_backend", None)
    if backend is None or backend.digits != digits:
        budget.numeric_backend = backend = NumericBackend(digits)
    return backend
