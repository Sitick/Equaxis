"""Internal cache verification against a pass with no result or coordinate reuse."""

from collections.abc import Mapping
from dataclasses import fields, is_dataclass

from sympy import Basic, Float, MatrixBase

from equaxis.engine.limits import DEFAULT_LIMITS
from equaxis.engine.prepared import PreparedExpressions
from equaxis.units.registry import SI_REGISTRY, UnitRegistry

from .calculation import evaluate_document
from .plot_calculation import VariablePlotCache


def calculate_reference(document, *, limits=DEFAULT_LIMITS, pass_limits=None, _observe=None):
    return evaluate_document(document, limits=limits, pass_limits=pass_limits,
                             _plot_cache=VariablePlotCache(max_entries=0), _observe=_observe,
                             _prepared=PreparedExpressions(max_entries=0))


def _typed(value):
    """Include precision and source metadata omitted by presentation/value equality."""
    if value is SI_REGISTRY:
        return SI_REGISTRY
    if isinstance(value, UnitRegistry):
        return type(value), tuple(map(_typed, value.units))
    if isinstance(value, Float):
        return type(value), value._mpf_, value._prec
    if isinstance(value, Basic):
        return type(value), tuple(map(_typed, value.args)) if value.args else value
    if isinstance(value, MatrixBase):
        return type(value), value.shape, tuple(map(_typed, value))
    if isinstance(value, Mapping):
        return {key: _typed(item) for key, item in value.items()}
    if is_dataclass(value):
        return type(value), tuple(_typed(getattr(value, field.name)) for field in fields(value))
    if isinstance(value, (tuple, list)):
        return type(value), tuple(map(_typed, value))
    return type(value), value


def compare_calculations(cache, document, *, limits=DEFAULT_LIMITS, pass_limits=None):
    """Verify one revision, including live suffix environments and retained checkpoints."""
    optimized_states = {}
    reference_states = {}

    def observe(states):
        def capture(index, context, operations):
            states[index] = context.snapshot(), context.unit_registry, operations, context.unavailable_names()
        return capture

    optimized = cache.calculate(document, limits=limits, pass_limits=pass_limits,
                                _observe=observe(optimized_states))
    reference = calculate_reference(document, limits=limits, pass_limits=pass_limits,
                                    _observe=observe(reference_states))
    for field in ("completed", "diagnostic", "operations"):
        if getattr(optimized, field) != getattr(reference, field):
            raise AssertionError(f"Pass {field} differs: {getattr(optimized, field)!r} != {getattr(reference, field)!r}")
    for index, (actual, expected) in enumerate(zip(optimized.regions, reference.regions, strict=True)):
        if actual != expected:
            raise AssertionError(f"Region {actual.region_id} at {index} differs: {actual!r} != {expected!r}")
        for field in ("value", "presented", "registry", "plot_operations"):
            left, right = getattr(actual, field), getattr(expected, field)
            if left is not right and _typed(left) != _typed(right):
                raise AssertionError(f"Region {actual.region_id} at {index} has different {field}")
        if actual.replay is not None:
            bindings, registry, _, unavailable = reference_states[index + 1]
            if (_typed(actual.replay.binding) != _typed(bindings.get(actual.replay.target))
                    or (actual.replay.target is not None
                        and (actual.replay.binding is None) != (actual.replay.target in unavailable))
                    or actual.replay.registry != registry):
                raise AssertionError(f"Region {actual.region_id} at {index} has a different cached effect")
    for label, states in (("environment", optimized_states), ("checkpoint", cache.checkpoints)):
        for index, state in states.items():
            bindings, registry, operations, unavailable = state
            expected_bindings, expected_registry, expected_operations, expected_unavailable = reference_states[index]
            if ((_typed(bindings), registry, operations, unavailable)
                    != (_typed(expected_bindings), expected_registry, expected_operations, expected_unavailable)):
                raise AssertionError(f"Different {label} at position {index}")
    return optimized
