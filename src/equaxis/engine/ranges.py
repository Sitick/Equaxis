"""Bounded inclusive numerical ranges, represented by ordinary column matrices."""

import sympy as sp

from .diagnostics import Diagnostic, EngineError
from .limits import check_matrix_size
from .numerics import compare_numbers


def numerical_range(arithmetic, start, stop, step=sp.S.One):
    span = arithmetic.span
    if any(value.is_real is not True for value in (start, stop, step)):
        raise EngineError(Diagnostic('invalid_argument_type', 'Диапазон требует конечные вещественные числа', span))
    if step.is_zero is True:
        raise EngineError(Diagnostic('invalid_range_step', 'Шаг диапазона не может быть нулевым', span))
    distance = arithmetic._scalar('/', arithmetic._scalar('-', stop, start), step)
    if compare_numbers('<', distance, sp.S.Zero, span, arithmetic.precision):
        raise EngineError(Diagnostic('invalid_range_direction', 'Направление шага не соответствует границам диапазона', span))
    count = sp.floor(distance) + 1
    if not isinstance(count, sp.Integer):
        raise EngineError(Diagnostic('invalid_argument_value', 'Не удалось определить длину диапазона', span))
    count = int(count)
    check_matrix_size(count, 1, arithmetic.budget.limits, span)
    # Check the whole allocation and arithmetic cost before constructing any element.
    arithmetic.budget.require(span, 2 * count)
    values = (arithmetic._scalar('+', start, arithmetic._scalar('*', sp.Integer(i), step)) for i in range(count))
    return arithmetic._build(count, 1, values, cost=2 * count)
