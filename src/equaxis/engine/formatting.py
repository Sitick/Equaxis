"""Render immutable worksheet values without reducing them to machine floats."""

from dataclasses import replace
from decimal import Decimal
from collections.abc import Callable, Sequence

import sympy as sp
from mpmath.libmp import prec_to_dps

from equaxis.units import ParsedUnit, SI_REGISTRY, UnitKind
from equaxis.units.display import base_unit_source
from .matrix_display import MatrixDisplayUnits, unit_source

from .context import BooleanValue, MatrixValue, QuantityMatrixValue, QuantityValue, ScalarValue, Value
from .diagnostics import Diagnostic, EngineError
from .limits import (
    EvaluationBudget, EvaluationLimits, check_decimal_scale, check_matrix_size, check_number, check_output_length,
    check_precision, decimal_digits,
)
from .numerics import approximate_number
from .presentation import NumberPart, NumericPresentation
from .settings import CalculationSettings, ComputationMode, DisplaySettings
from .undefined import UndefinedValue


def _integer_text(value: int, max_length: int) -> str:
    # Decimal(int) stays exact and avoids Python's limit on int-to-string conversion.
    check_output_length(decimal_digits(abs(value)) + (value < 0), max_length)
    return format(Decimal(value), "f")


def _exponent(value: sp.Rational) -> int:
    if not value:
        return 0
    numerator, denominator = abs(int(value.p)), int(value.q)
    candidate = decimal_digits(numerator) - decimal_digits(denominator)
    if candidate >= 0:
        below = numerator < denominator * 10**candidate
    else:
        below = numerator * 10**(-candidate) < denominator
    return candidate - int(below)


def _auto_fixed(exponent: int, places: int) -> bool:
    return max(-4, -places) <= exponent < 6


def _as_rational(number: sp.Expr, settings: DisplaySettings, limits: EvaluationLimits) -> sp.Rational:
    if isinstance(number, (sp.Rational, sp.Float)):
        return sp.Rational(number)

    places = settings.decimal_places
    precision = max(15, places + 8)
    approximation = _real_approximation(number, precision, limits)
    exponent = _exponent(approximation)
    fixed = settings.number_format == "fixed" or (
        settings.number_format in ("auto", "fraction") and _auto_fixed(exponent, places)
    )
    if fixed and (required := exponent + 1 + places + 8) > precision:
        check_output_length(max(1, exponent + 1), limits.max_output_length)
        return _real_approximation(number, required, limits)
    return approximation


def _real_approximation(number: sp.Expr, precision: int, limits: EvaluationLimits) -> sp.Rational:
    check_precision(precision, limits)
    rounded = approximate_number(number, precision)
    if not isinstance(rounded, (sp.Rational, sp.Float)):
        raise ValueError("Не удалось вычислить вещественный компонент")
    check_number(rounded, limits)
    return sp.Rational(rounded)


def _rounded_units(value: sp.Rational, places: int, limits: EvaluationLimits) -> int:
    numerator, denominator = abs(int(value.p)), int(value.q)
    if places >= 0:
        check_decimal_scale(numerator, places, limits)
        numerator *= 10**places
    else:
        check_decimal_scale(denominator, -places, limits)
        denominator *= 10**(-places)
    units, remainder = divmod(numerator, denominator)
    doubled = remainder * 2
    if doubled > denominator or (doubled == denominator and units % 2):
        units += 1
    return units


def _decimal_text(units: int, settings: DisplaySettings, limits: EvaluationLimits) -> str:
    places = settings.decimal_places
    digits = _integer_text(units, limits.max_output_length + places)
    if places == 0:
        return digits
    digits = digits.zfill(places + 1)
    whole, fraction = digits[:-places], digits[-places:]
    if settings.trim_zeros:
        fraction = fraction.rstrip("0")
    return whole + settings.decimal_separator + fraction if fraction else whole


def _format_real(number: sp.Expr, settings: DisplaySettings, limits: EvaluationLimits) -> tuple[NumberPart, bool]:
    check_number(number, limits)
    mode, places = settings.number_format, settings.decimal_places
    if mode == "fraction" and isinstance(number, sp.Rational):
        numerator = _integer_text(int(number.p), limits.max_output_length)
        if number.q == 1:
            return NumberPart(numerator), not number
        available = limits.max_output_length - len(numerator) - 1
        return NumberPart(numerator, denominator=_integer_text(int(number.q), available)), False

    check_precision(places, limits)
    value = _as_rational(number, settings, limits)
    exponent = _exponent(value)
    units = None
    if mode in ("fraction", "auto"):
        mode = "fixed" if not value or _auto_fixed(exponent, places) else "scientific"
        if mode == "fixed":
            units = _rounded_units(value, places, limits)
            if units >= 10 ** (places + 6):
                mode = "scientific"

    if mode == "fixed":
        check_output_length(max(1, exponent + 1), limits.max_output_length)
        if units is None:
            units = _rounded_units(value, places, limits)
        power = None
    else:
        step = 3 if mode == "engineering" else 1
        exponent = (exponent // step) * step
        units = _rounded_units(value, places - exponent, limits)
        limit = 10**step
        if units >= limit * 10**places:
            units //= limit
            exponent += step
        power = None if mode == 'engineering' and exponent == 0 else f"{exponent:+d}"
    sign = "-" if value < 0 and units else ""
    return NumberPart(sign + _decimal_text(units, settings, limits), exponent=power), units == 0


def _source_precision_real(
    number: sp.Expr, digits: int, settings: DisplaySettings, limits: EvaluationLimits,
) -> tuple[NumberPart, bool]:
    check_precision(settings.decimal_places, limits)
    check_precision(digits, limits)
    # Convert the rounded source-precision decimal, without displaying its binary storage digits.
    rounded = sp.Rational(str(approximate_number(number, digits)))
    check_number(rounded, limits)
    exponent = _exponent(rounded)
    mode = settings.number_format
    if mode in ("auto", "fraction"):
        mode = "fixed" if _auto_fixed(exponent, settings.decimal_places) else "scientific"
    leading = {
        "fixed": exponent + 1, "scientific": 1, "engineering": exponent % 3 + 1,
    }[mode]
    settings = replace(settings, number_format=mode, decimal_places=min(settings.decimal_places, max(0, digits - leading)))
    return _format_real(rounded, settings, limits)


def _value_parts(
    number: sp.Expr, digits: int | None, calculation: CalculationSettings, settings: DisplaySettings,
    limits: EvaluationLimits,
) -> NumericPresentation:
    if calculation.mode is not ComputationMode.EXACT and not isinstance(number, sp.Rational):
        storage_digits = min((prec_to_dps(value._prec) for value in number.atoms(sp.Float)), default=None)
        if storage_digits is not None:
            digits = storage_digits if digits is None else min(storage_digits, digits)
    return _format_checked_parts(number, settings, limits,
                                 digits=None if digits is None else min(digits, calculation.precision))


def _quantity_parts(
    value: QuantityValue, settings: DisplaySettings, limits: EvaluationLimits, budget: EvaluationBudget | None = None,
) -> tuple[NumericPresentation, str]:
    unit = value.preferred_unit or _automatic_unit(value.dimension, value.kind, (value.canonical,), settings, limits, budget)
    number = value.canonical if unit is None else value.value_in(unit, limits=limits, budget=budget)
    presentation = _value_parts(number, value.significant_digits, value.settings, settings, limits)
    if unit is not None:
        symbol = " ".join(unit.source.split()) if isinstance(unit, ParsedUnit) else unit.symbol
    else:
        symbol = base_unit_source(value.dimension, value.kind)
    return presentation, symbol


def _automatic_unit(dimension, kind, numbers, settings, limits, budget=None):
    if settings.unit_mode == 'base':
        return None
    unit = SI_REGISTRY.coherent_display_unit(dimension, kind)
    if unit is None or not settings.auto_prefixes or not unit.allow_prefixes:
        return unit
    # A homogeneous matrix uses one prefix, selected from its largest real/imaginary component.
    largest = sp.S.Zero
    for number in numbers:
        for component in number.as_real_imag():
            approximation = abs(_real_approximation(component, 15, limits))
            if approximation > largest:
                largest = approximation
    if largest == 0:
        return unit
    # The 15-digit display decision avoids a binary approximation just below 1e-6
    # selecting n instead of µ. It never rounds the stored canonical value.
    exponent = Decimal(str(sp.N(largest, 15))).adjusted() // 3 * 3
    return SI_REGISTRY.engineering_display_unit(unit, exponent, budget=budget)


def _quantity_number_text(number: NumericPresentation, symbol: str) -> str:
    text = number.text
    return f"({text})" if symbol and number.imaginary is not None else text


def _format_quantity(
    value: QuantityValue, settings: DisplaySettings, limits: EvaluationLimits,
    budget: EvaluationBudget | None = None,
) -> tuple[str, NumericPresentation, str]:
    number, symbol = _quantity_parts(value, settings, limits, budget)
    text = _quantity_number_text(number, symbol)
    result = f"{text} {symbol}" if symbol else text
    check_output_length(len(result), limits.max_output_length)
    return result, number, symbol


def format_value(
    value: Value, settings: DisplaySettings = DisplaySettings(), *, limits: EvaluationLimits | None = None,
    _budget: EvaluationBudget | None = None,
) -> str:
    """Format a worksheet result separately from its calculation precision."""
    if isinstance(value, (BooleanValue, UndefinedValue)):
        result = "undefined" if isinstance(value, UndefinedValue) else "true" if value.boolean else "false"
        if limits is not None:
            check_output_length(len(result), limits.max_output_length)
        return result
    if not isinstance(value, (ScalarValue, MatrixValue, QuantityMatrixValue, QuantityValue)):
        raise TypeError("Ожидается числовое, логическое или матричное значение")
    if _budget is not None and limits is not None and _budget.limits != limits:
        raise ValueError("Переданные лимиты и бюджет операций должны совпадать")
    policy = limits if limits is not None else (_budget.limits if _budget is not None else value.limits)
    if isinstance(value, MatrixValue):
        return format_matrix(value, settings, policy)[0]
    try:
        if isinstance(value, QuantityMatrixValue):
            return _format_quantity_matrix(value, settings, EvaluationBudget(policy) if _budget is None else _budget)
        if isinstance(value, QuantityValue):
            return _format_quantity(value, settings, policy, _budget)[0]
        result = _value_parts(value.number, value.significant_digits, value.settings, settings, policy).text
    except (ArithmeticError, ValueError, TypeError, RecursionError) as error:
        raise EngineError(Diagnostic("numeric_error", str(error))) from error
    check_output_length(len(result), policy.max_output_length)
    return result


def _quantity_matrix_units(value, settings, budget, overrides=None) -> MatrixDisplayUnits:
    dimension = value.homogeneous_dimension
    default = None
    if dimension is not None:
        default = value.cell_unit(0).preferred_unit or _automatic_unit(
            dimension, value.homogeneous_kind, value.matrix, settings, budget.limits, budget,
        )
    return MatrixDisplayUnits.select(dimension, len(value.matrix), default, overrides or {}, kind=value.homogeneous_kind)


def _format_quantity_matrix(
    value: QuantityMatrixValue, settings: DisplaySettings, budget: EvaluationBudget,
    *, collect: Callable[[NumericPresentation, str], None] | None = None,
    units: MatrixDisplayUnits | None = None, indices: tuple[int, ...] | None = None,
) -> str:
    limits = budget.limits
    if indices is None:
        count = len(value.matrix)
        rows, cols = value.shape
        indices = range(count)
    else:
        count = len(indices)
        rows, cols = (1, count) if value.rows == 1 else (count, 1)
    check_matrix_size(rows, cols, limits)
    budget.consume(None, count)
    separator = "; " if settings.decimal_separator == "," else ", "
    length = 2 + len(separator) * (count - 1) + (2 * rows if cols != 1 else 0)
    if units is None:
        units = _quantity_matrix_units(value, settings, budget)
    suffix = f" {units.common_source}" if units.common_source else ""
    length += len(suffix)
    check_output_length(length, limits.max_output_length)
    cells = []
    numbers = value.matrix if isinstance(indices, range) else (value.matrix[index] for index in indices)
    for index, number in zip(indices, numbers, strict=True):
        metadata = value.cell_unit(index)
        default = units.default if value.homogeneous_dimension is not None else metadata.preferred_unit
        unit = units.overrides.get(index, default)
        symbol = ""
        if index in value.undefined_indices:
            presentation = NumericPresentation(None)
            text = presentation.text
            if not metadata.dimension.is_dimensionless or metadata.kind is UnitKind.ANGLE:
                symbol = unit_source(unit, metadata.dimension, metadata.kind)
        elif metadata.dimension.is_dimensionless and metadata.kind is UnitKind.LINEAR:
            presentation = _value_parts(number, metadata.significant_digits, value.settings, settings, limits)
            text = presentation.text
        else:
            quantity = QuantityValue(
                number, metadata.dimension, preferred_unit=unit, kind=metadata.kind,
                significant_digits=metadata.significant_digits, settings=value.settings, limits=limits,
            )
            presentation, symbol = _quantity_parts(quantity, settings, limits, budget)
            text = _quantity_number_text(presentation, symbol)
        if not suffix and symbol:
            if "/" in text and not text.startswith("("):
                text = f"({text})"
            text = f"{text}{{{symbol}}}"
        length += len(text)
        check_output_length(length, limits.max_output_length)
        cells.append(text)
        if collect is not None:
            collect(presentation, symbol)
    return matrix_text(cols, cells, separator) + suffix


def format_matrix(
    value: MatrixValue, settings: DisplaySettings, limits: EvaluationLimits,
) -> tuple[str, tuple[str, ...]]:
    cells = _matrix_cells(value, settings, limits)
    separator = "; " if settings.decimal_separator == "," else ", "
    return matrix_text(value.cols, cells, separator), cells


def _matrix_cells(value: MatrixValue, settings: DisplaySettings, limits: EvaluationLimits) -> tuple[str, ...]:
    try:
        return _format_matrix_cells(value, settings, limits)
    except (ArithmeticError, ValueError, TypeError, RecursionError) as error:
        raise EngineError(Diagnostic("numeric_error", str(error))) from error


def _format_matrix_cells(
    value: MatrixValue, settings: DisplaySettings, limits: EvaluationLimits,
) -> tuple[str, ...]:
    check_matrix_size(value.rows, value.cols, limits)
    length = 2 + 2 * (value.rows * value.cols - 1)
    if not value.is_vector:
        length += 2 * value.rows
    check_output_length(length, limits.max_output_length)
    cells = []
    plain_integers = settings.trim_zeros and settings.number_format in ("auto", "fixed")
    # Immutable dense matrices store the checked elements in row-major order in their arguments.
    for index, element in enumerate(value.matrix.args[2]):
        digits = value.cell_digits(index)
        if index in value.undefined_indices:
            text = "undefined"
        elif plain_integers and digits is None and isinstance(element, sp.Integer) and abs(integer := int(element)) < 10**6:
            # The ordinary fixed formatter prints these integers exactly and trims all fractional zeros.
            check_number(element, limits)
            check_precision(settings.decimal_places, limits)
            check_decimal_scale(abs(integer), settings.decimal_places, limits)
            text = str(integer)
        else:
            text = _value_parts(element, digits, value.settings, settings, limits).text
        length += len(text)
        check_output_length(length, limits.max_output_length)
        cells.append(text)
    return tuple(cells)


def matrix_text(cols: int, cells: Sequence[str], separator: str) -> str:
    if cols == 1:
        return "[" + separator.join(cells) + "]"
    rows = (
        "[" + separator.join(cells[start:start + cols]) + "]"
        for start in range(0, len(cells), cols)
    )
    return "[" + separator.join(rows) + "]"


def _format_checked_parts(
    number: sp.Expr, settings: DisplaySettings, limits: EvaluationLimits, *, digits: int | None = None,
) -> NumericPresentation:
    check_number(number, limits)

    def real_part_for(value: sp.Expr) -> tuple[NumberPart, bool]:
        if digits is None:
            return _format_real(value, settings, limits)
        return _source_precision_real(value, digits, settings, limits)

    if number.is_real is True:
        return NumericPresentation(real_part_for(number)[0])
    real, imaginary = number.as_real_imag()
    real_part, real_zero = real_part_for(real)
    if imaginary.is_zero is True:
        return NumericPresentation(real_part)
    implicit = settings.compact_complex and (imaginary - 1).is_zero is True
    negative_one = settings.compact_complex and not implicit and (imaginary + 1).is_zero is True
    if implicit or negative_one:
        imaginary_part = NumberPart("-1" if negative_one else "1")
    else:
        imaginary_part, imaginary_zero = real_part_for(imaginary)
        if imaginary_zero:
            return NumericPresentation(real_part)
    return NumericPresentation(None if real_zero else real_part, imaginary_part, settings.compact_complex,
                               implicit or negative_one)
