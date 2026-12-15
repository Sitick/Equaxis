"""Bindings for a single pass and read-only snapshots for lexical capture."""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import TypeAlias

import sympy as sp

from equaxis.units import DIMENSIONLESS, Dimension, ParsedUnit, QuantityValue, SI_REGISTRY, UnitDefinition, UnitKind, UnitRegistry
from equaxis.units.values import Unit

from .ast import AttachUnit, DERIVATIVE_ARITY, DISCRETE_OPERATORS, Expression, Name, Span
from .diagnostics import Diagnostic, EngineError
from .functions import FUNCTIONS
from .limits import DEFAULT_LIMITS, EvaluationLimits, check_matrix_size, check_number, check_precision
from .numerics import is_finite_number
from .scalar_value import ScalarValue, check_source_digits, minimum_source_digits
from .settings import CalculationSettings
from .undefined import UNDEFINED, UndefinedValue


@dataclass(frozen=True)
class BooleanValue:
    boolean: bool


@dataclass(frozen=True)
class MatrixValue:
    """A nonempty immutable matrix of finite SymPy numbers."""

    matrix: sp.ImmutableMatrix
    settings: CalculationSettings = field(default=CalculationSettings(), compare=False, repr=False, kw_only=True)
    limits: EvaluationLimits = field(default=DEFAULT_LIMITS, compare=False, repr=False, kw_only=True)
    cell_significant_digits: tuple[int | None, ...] | None = field(default=None, compare=False, kw_only=True)
    undefined_indices: frozenset[int] = field(default=frozenset(), kw_only=True)
    unknown_dimension_indices: frozenset[int] = field(default=frozenset(), kw_only=True)
    significant_digits: int | None = field(init=False, repr=False, compare=False)

    def __post_init__(self) -> None:
        if not isinstance(self.matrix, sp.ImmutableMatrix):
            raise TypeError("MatrixValue требует sympy.ImmutableMatrix")
        check_matrix_size(self.rows, self.cols, self.limits)
        check_precision(self.settings.precision, self.limits)
        if not isinstance(self.undefined_indices, frozenset) or any(
            type(index) is not int or not 0 <= index < len(self.matrix) or self.matrix[index] != 0
            for index in self.undefined_indices
        ):
            raise ValueError("Некорректная маска неопределённых элементов")
        if not isinstance(self.unknown_dimension_indices, frozenset) or not self.unknown_dimension_indices <= self.undefined_indices:
            raise ValueError("Некорректная маска неизвестных размерностей")
        digits = self.cell_significant_digits
        if digits is not None:
            if not isinstance(digits, tuple) or len(digits) != len(self.matrix):
                raise ValueError("Число записей точности не соответствует форме матрицы")
            for entry in digits:
                check_source_digits(entry)
        minimum = minimum_source_digits(digits or ())
        object.__setattr__(self, "significant_digits", minimum)
        if minimum is None:
            object.__setattr__(self, "cell_significant_digits", None)
        for element in self.matrix:
            check_number(element, self.limits)
            if not is_finite_number(element, precision=self.settings.precision):
                raise EngineError(Diagnostic("invalid_matrix_element", "Элемент матрицы должен быть конечным числом"))

    @property
    def rows(self) -> int:
        return self.matrix.rows

    @property
    def cols(self) -> int:
        return self.matrix.cols

    @property
    def shape(self) -> tuple[int, int]:
        return self.matrix.shape

    @property
    def elements(self) -> tuple[sp.Expr | UndefinedValue, ...]:
        """Return logical elements in row-major order."""
        return tuple(UNDEFINED if index in self.undefined_indices else value for index, value in enumerate(self.matrix))

    @property
    def is_vector(self) -> bool:
        return self.cols == 1

    def cell_digits(self, index: int) -> int | None:
        return None if self.cell_significant_digits is None else self.cell_significant_digits[index]

    def approximate(
        self, *, precision: int | None = None, limits: EvaluationLimits | None = None,
    ) -> sp.ImmutableMatrix:
        policy = self.limits if limits is None else limits
        require_defined(self)
        settings = self.settings if precision is None else CalculationSettings(precision=precision)
        check_matrix_size(self.rows, self.cols, policy)
        check_precision(settings.precision, policy)
        elements = [
            ScalarValue(
                element, settings=settings, limits=policy, significant_digits=self.cell_digits(index),
            ).approximate()
            for index, element in enumerate(self.matrix)
        ]
        return sp.ImmutableMatrix(self.rows, self.cols, elements)


@dataclass(frozen=True, slots=True)
class MatrixCellUnit:
    dimension: Dimension = DIMENSIONLESS
    preferred_unit: Unit | None = None
    significant_digits: int | None = None
    kind: UnitKind = UnitKind.LINEAR

    def __post_init__(self) -> None:
        if not isinstance(self.dimension, Dimension):
            raise EngineError(Diagnostic("invalid_dimension", "Ячейке матрицы требуется размерность"))
        if (self.kind is not UnitKind.LINEAR and self.kind is not UnitKind.ANGLE) or (
            self.kind is UnitKind.ANGLE and self.dimension != DIMENSIONLESS
        ):
            raise EngineError(Diagnostic("unsupported_quantity_matrix_kind", "Матрица требует линейных или угловых величин"))
        if self.preferred_unit is not None and (
            not isinstance(self.preferred_unit, (ParsedUnit, UnitDefinition))
            or self.preferred_unit.kind is not self.kind or self.preferred_unit.dimension != self.dimension
        ):
            raise EngineError(Diagnostic("incompatible_dimensions", "Несовместимая единица ячейки матрицы"))
        if self.significant_digits is not None and (
            type(self.significant_digits) is not int or self.significant_digits < 1
        ):
            raise EngineError(Diagnostic("invalid_quantity_value", "Некорректная точность ячейки матрицы"))

    @property
    def signature(self) -> tuple[Dimension, UnitKind]:
        return self.dimension, self.kind


SCALAR_CELL = MatrixCellUnit()


@dataclass(frozen=True, slots=True, weakref_slot=True)
class QuantityMatrixValue:
    """Canonical numbers plus shared or row-major physical unit metadata."""

    numeric: MatrixValue
    metadata: MatrixCellUnit | tuple[MatrixCellUnit, ...]
    homogeneous_dimension: Dimension | None = field(init=False)
    homogeneous_kind: UnitKind | None = field(init=False)
    has_angles: bool = field(init=False, repr=False)
    significant_digits: int | None = field(init=False, repr=False)

    def __post_init__(self) -> None:
        if not isinstance(self.numeric, MatrixValue):
            raise TypeError("QuantityMatrixValue требует каноническую MatrixValue")
        if isinstance(self.metadata, MatrixCellUnit):
            dimension, kind = self.metadata.signature
            has_angles = kind is UnitKind.ANGLE
            digits = self.metadata.significant_digits
        elif (
            isinstance(self.metadata, tuple) and len(self.metadata) == len(self.matrix)
            and all(isinstance(cell, MatrixCellUnit) for cell in self.metadata)
        ):
            first = self.metadata[0]
            dimension, kind = first.signature if all(cell.signature == first.signature for cell in self.metadata) else (None, None)
            has_angles = any(cell.kind is UnitKind.ANGLE for cell in self.metadata)
            digits = min((
                cell.significant_digits for cell in self.metadata if cell.significant_digits is not None
            ), default=None)
            if all(cell == first for cell in self.metadata):
                object.__setattr__(self, "metadata", first)
        else:
            raise EngineError(Diagnostic("invalid_matrix_shape", "Число записей единиц не соответствует форме матрицы"))
        if (dimension, kind) == SCALAR_CELL.signature:
            raise EngineError(Diagnostic("invalid_quantity_matrix", "Безразмерная матрица использует MatrixValue"))
        if has_angles and any(
            self.cell_unit(index).kind is UnitKind.ANGLE and number.is_real is not True
            for index, number in enumerate(self.matrix)
        ):
            raise EngineError(Diagnostic("invalid_quantity_value", "Углы в матрице должны быть действительными"))
        object.__setattr__(self, "homogeneous_dimension", dimension)
        object.__setattr__(self, "homogeneous_kind", kind)
        object.__setattr__(self, "has_angles", has_angles)
        object.__setattr__(self, "significant_digits", digits)

    @property
    def matrix(self) -> sp.ImmutableMatrix:
        return self.numeric.matrix

    @property
    def rows(self) -> int:
        return self.numeric.rows

    @property
    def cols(self) -> int:
        return self.numeric.cols

    @property
    def shape(self) -> tuple[int, int]:
        return self.numeric.shape

    @property
    def is_vector(self) -> bool:
        return self.numeric.is_vector

    @property
    def elements(self) -> tuple[sp.Expr | UndefinedValue, ...]:
        return self.numeric.elements

    @property
    def undefined_indices(self) -> frozenset[int]:
        return self.numeric.undefined_indices

    @property
    def unknown_dimension_indices(self) -> frozenset[int]:
        return self.numeric.unknown_dimension_indices

    @property
    def settings(self) -> CalculationSettings:
        return self.numeric.settings

    @property
    def limits(self) -> EvaluationLimits:
        return self.numeric.limits

    def cell_unit(self, index: int) -> MatrixCellUnit:
        if not 0 <= index < len(self.matrix):
            raise IndexError(index)
        return self.metadata if isinstance(self.metadata, MatrixCellUnit) else self.metadata[index]

    def approximate(
        self, *, precision: int | None = None, limits: EvaluationLimits | None = None,
    ) -> sp.ImmutableMatrix:
        require_defined(self)
        if self.significant_digits is None:
            return self.numeric.approximate(precision=precision, limits=limits)
        policy = self.limits if limits is None else limits
        digits = self.settings.precision if precision is None else CalculationSettings(precision).precision
        check_matrix_size(self.rows, self.cols, policy)
        check_precision(digits, policy)
        values = []
        for index, number in enumerate(self.matrix):
            source_digits = self.cell_unit(index).significant_digits
            settings = CalculationSettings(digits if source_digits is None else min(digits, source_digits))
            values.append(ScalarValue(number, settings=settings, limits=policy).approximate())
        return sp.ImmutableMatrix(*self.shape, values)


Matrix: TypeAlias = MatrixValue | QuantityMatrixValue
Value: TypeAlias = ScalarValue | BooleanValue | Matrix | QuantityValue | UndefinedValue


def require_defined(value: Value, span: Span | None = None) -> None:
    if isinstance(value, UndefinedValue) or isinstance(value, (MatrixValue, QuantityMatrixValue)) and value.undefined_indices:
        raise EngineError(Diagnostic("undefined_value", "Операция требует определённых значений", span))


@dataclass(frozen=True)
class UserFunction:
    parameters: tuple[str, ...]
    body: Expression
    captured: Mapping[str, Binding] = field(repr=False)
    _unit_registry: UnitRegistry = field(default=SI_REGISTRY, repr=False, kw_only=True)
    # Set by the evaluator when it owns the read-only lexical snapshot.
    _snapshot_captures: bool = field(default=False, repr=False, compare=False, kw_only=True)

    def call_context(self, arguments: tuple[Value, ...]) -> EvaluationContext:
        return EvaluationContext(
            self.captured, locals_=dict(zip(self.parameters, arguments, strict=True)), _seed_origin=False,
            _unit_registry=self._unit_registry, _function=self,
        )


Binding: TypeAlias = Value | UserFunction
LOGICAL_KEYWORDS = ("and", "xor", "or", "not", "true", "false")
ORIGIN_NAME = "ORIGIN"
DEFAULT_ORIGIN = ScalarValue(sp.S.Zero)
RESERVED_NAMES = frozenset(FUNCTIONS) | frozenset(DERIVATIVE_ARITY) | frozenset(LOGICAL_KEYWORDS) | {"integrate", "lim", "solve", "nsolve", *DISCRETE_OPERATORS,
    ORIGIN_NAME, "const", "vectorize", "undefined",
}


def formal_symbol_argument(variable: Expression, *, allow_unit: bool = False) -> Name:
    if allow_unit and isinstance(variable, AttachUnit):
        variable = variable.operand
    if not isinstance(variable, Name) or variable.identifier in RESERVED_NAMES:
        raise EngineError(Diagnostic(
            "invalid_symbolic_variable", "Второй аргумент должен быть обычным незарезервированным именем", variable.span,
        ))
    return variable


def validate_origin(value: Binding, span: Span | None = None) -> None:
    if not (isinstance(value, ScalarValue) and isinstance(value.number, sp.Integer) and value.number in (0, 1)):
        raise EngineError(Diagnostic("invalid_origin", "ORIGIN допускает только точное целое значение 0 или 1", span))


class EvaluationContext:
    def __init__(
        self,
        bindings: Mapping[str, Binding] | None = None,
        *,
        locals_: Mapping[str, Value] | None = None,
        _seed_origin: bool = True,
        _unit_registry: UnitRegistry = SI_REGISTRY,
        _unavailable: Iterable[str] = (),
        _function: UserFunction | None = None,
    ) -> None:
        self._unit_registry = _unit_registry
        self._bindings = dict(bindings) if bindings is not None else {}
        self._unavailable = set(_unavailable)
        self._parameters = dict(locals_ or {})
        self.function = _function
        if ORIGIN_NAME in self._bindings:
            validate_origin(self._bindings[ORIGIN_NAME])
        elif _seed_origin:
            self._bindings[ORIGIN_NAME] = DEFAULT_ORIGIN
        if locals_ is not None:
            if ORIGIN_NAME in locals_:
                raise EngineError(Diagnostic("reserved_name", "ORIGIN нельзя использовать как локальный параметр"))
            self._bindings.update(locals_)

    @property
    def unit_registry(self) -> UnitRegistry:
        return self._unit_registry

    def bind_unit(self, unit: UnitDefinition) -> None:
        self._unit_registry = self._unit_registry.extended(unit)

    def get(self, name: str) -> Binding | None:
        if name == "undefined":
            return UNDEFINED
        return self._bindings.get(name)

    def physical_signature(self, name: str) -> tuple[Dimension, UnitKind] | None:
        value = self._bindings.get(name)
        if isinstance(value, QuantityValue):
            return value.dimension, value.kind
        if isinstance(value, ScalarValue):
            return DIMENSIONLESS, UnitKind.LINEAR
        return None

    def with_local(self, name: str, value: Value) -> "EvaluationContext":
        return _LocalContext(self, name, value)

    def parameters(self) -> Mapping[str, Value]:
        return self._parameters

    def bind(self, name: str, binding: Binding) -> None:
        if name == ORIGIN_NAME:
            validate_origin(binding)
        elif name in RESERVED_NAMES:
            raise ValueError(f"Зарезервированное имя: {name}")
        self._bindings[name] = binding
        self._unavailable.discard(name)

    def invalidate(self, name: str) -> None:
        self._bindings.pop(name, None)
        if name not in RESERVED_NAMES or name == ORIGIN_NAME:
            self._unavailable.add(name)

    def is_unavailable(self, name: str) -> bool:
        return name in self._unavailable

    def unavailable_names(self) -> frozenset[str]:
        return frozenset(self._unavailable)

    def snapshot(self, names: Iterable[str] | None = None) -> Mapping[str, Binding]:
        if names is None:
            return MappingProxyType(self._bindings.copy())
        return MappingProxyType({name: self._bindings[name] for name in names if name in self._bindings})


class _LocalContext(EvaluationContext):
    """Keep local reads out of the parent context's dependency trace."""

    def __init__(self, parent: EvaluationContext, name: str, value: Value):
        super().__init__({name: value}, _seed_origin=False, _unit_registry=parent.unit_registry, _function=parent.function)
        self._parent = parent

    def get(self, name: str) -> Binding | None:
        if name in self._bindings:
            return self._bindings[name]
        return self._parent.get(name)

    def physical_signature(self, name: str) -> tuple[Dimension, UnitKind] | None:
        if name in self._bindings:
            return super().physical_signature(name)
        return self._parent.physical_signature(name)

    def parameters(self) -> Mapping[str, Value]:
        return {name: value for name, value in self._parent.parameters().items() if name not in self._bindings}

    def is_unavailable(self, name: str) -> bool:
        return name not in self._bindings and self._parent.is_unavailable(name)
