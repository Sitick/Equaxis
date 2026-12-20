"""Display data shared by the numerical formatter, the worker and its clients."""

from collections.abc import Sequence
from dataclasses import dataclass, field
from enum import StrEnum
import re

from equaxis.units.definitions import UnitKind, normalize_unit_name
from equaxis.units.dimensions import Dimension, MAX_DIMENSION_DENOMINATOR, MAX_DIMENSION_NUMERATOR
from equaxis.units.parser import MAX_UNIT_DEPTH, MAX_UNIT_NODES, UnitSyntax, UnitSyntaxKind

from .ast import AttachUnit, Binary, Expression, Group, MatrixLiteral, Name, Number, Unary, UnitReference
from .diagnostics import Diagnostic
from .functions import SERIES_NOTICE, TRANSFORMATION_NOTICE
from .limits import DEFAULT_LIMITS, EvaluationLimits
from .matrix_display import CellPositions
from .serializer import serialize


_COEFFICIENT = re.compile(r"-?[0-9]+(?:[.,][0-9]+)?")
_INTEGER = re.compile(r"-?[0-9]+")
_POSITIVE = re.compile(r"[1-9][0-9]*")
_EXPONENT = re.compile(r"[+-][0-9]+")


def matrix_text(cols: int, cells: Sequence[str], separator: str) -> str:
    if cols == 1:
        return "[" + separator.join(cells) + "]"
    rows = (
        "[" + separator.join(cells[start:start + cols]) + "]"
        for start in range(0, len(cells), cols)
    )
    return "[" + separator.join(rows) + "]"


@dataclass(frozen=True)
class NumberPart:
    coefficient: str
    denominator: str | None = None
    exponent: str | None = None

    def encode(self) -> list:
        return [self.coefficient, self.denominator, self.exponent]

    @property
    def text(self) -> str:
        if self.denominator is not None:
            return f"{self.coefficient}/{self.denominator}"
        if self.exponent is not None:
            return f"{self.coefficient}e{self.exponent}"
        return self.coefficient


@dataclass(frozen=True)
class NumericPresentation:
    real: NumberPart | None
    imaginary: NumberPart | None = None
    compact: bool = False
    implicit_coefficient: bool = False

    @property
    def undefined(self) -> bool:
        return self.real is None and self.imaginary is None

    def encode(self) -> list | str:
        if self.undefined:
            return "undefined"
        return [
            self.real.encode() if self.real is not None else None,
            self.imaginary.encode() if self.imaginary is not None else None,
            self.compact, self.implicit_coefficient,
        ]

    @property
    def text(self) -> str:
        if self.undefined:
            return "undefined"
        if self.imaginary is None:
            return self.real.text
        imaginary = self.imaginary.text
        if self.implicit_coefficient:
            imaginary = "-i" if imaginary.startswith("-") else "i"
        else:
            imaginary += "i" if self.compact else "*i"
        if self.real is None:
            return imaginary
        sign = " - " if imaginary.startswith("-") else " + "
        return self.real.text + sign + imaginary.removeprefix("-")


def quantity_number_text(number: NumericPresentation, symbol: str) -> str:
    text = number.text
    return f"({text})" if symbol and number.imaginary is not None else text


@dataclass(frozen=True)
class UnitPresentation:
    kind: UnitSyntaxKind
    token: str | None
    children: tuple["UnitPresentation", ...]

    @classmethod
    def from_syntax(cls, unit: UnitSyntax) -> "UnitPresentation":
        return cls(unit.kind, unit.token, tuple(map(cls.from_syntax, unit.children)))

    def encode(self) -> list:
        return [self.kind, self.token, *(child.encode() for child in self.children)]

    @property
    def source(self) -> str:
        if self.token is not None:
            return self.token
        if self.kind == UnitSyntaxKind.GROUP:
            return f"({self.children[0].source})"
        operator = {UnitSyntaxKind.PRODUCT: "*", UnitSyntaxKind.QUOTIENT: "/", UnitSyntaxKind.POWER: "^"}
        left, right = self.children
        return left.source + operator[self.kind] + right.source


@dataclass(frozen=True)
class QuantityPresentation:
    number: NumericPresentation
    unit: UnitPresentation | None
    kind: UnitKind


@dataclass(frozen=True)
class QuantityMatrixCellPresentation:
    number: NumericPresentation
    unit: UnitPresentation | None


@dataclass(frozen=True)
class QuantityMatrixPresentation:
    rows: int
    cols: int
    cells: tuple[QuantityMatrixCellPresentation, ...]
    common_unit: UnitPresentation | None


class IsolatedStatus(StrEnum):
    VALUE = "value"
    DEFINITION = "definition"
    ERROR = "error"
    TIMEOUT = "timeout"
    FORMAT_ERROR = "format_error"


class PresentationKind(StrEnum):
    SYMBOLIC = "symbolic"
    UNDEFINED = "undefined"
    REAL = "real"
    COMPLEX = "complex"
    BOOLEAN = "boolean"
    FRACTION = "fraction"
    MATRIX = "matrix"
    QUANTITY = "quantity"
    QUANTITY_MATRIX = "quantity_matrix"
    VECTOR_PREVIEW = "vector_preview"


def _number_part_from_text(value: str) -> NumberPart:
    coefficient, _, denominator = value.partition("/")
    coefficient, _, exponent = coefficient.partition("e")
    return NumberPart(coefficient, denominator or None, exponent or None)


def formatted_number_parts(text: str, kind: PresentationKind | None) -> NumericPresentation | None:
    """Split the formatter's structural numeric text without changing its digits."""
    if kind == PresentationKind.COMPLEX and text.endswith("i"):
        real = None
        imaginary = text[:-1]
        for separator, sign in ((" - ", "-"), (" + ", "")):
            if separator in imaginary:
                real_text, imaginary = imaginary.split(separator, 1)
                real = _number_part_from_text(real_text)
                imaginary = sign + imaginary
                break
        compact = not imaginary.endswith("*")
        implicit = imaginary in ("", "-")
        coefficient = _number_part_from_text(imaginary + "1" if implicit else imaginary.removesuffix("*"))
        return NumericPresentation(real, coefficient, compact, implicit)
    if kind == PresentationKind.FRACTION or (
        kind in (PresentationKind.REAL, PresentationKind.COMPLEX) and "e" in text
    ):
        return NumericPresentation(_number_part_from_text(text))
    return None


@dataclass(frozen=True)
class DefinitionIssue:
    line: int
    diagnostic: Diagnostic


@dataclass(frozen=True)
class MatrixCellPresentation:
    text: str
    kind: PresentationKind
    fraction: tuple[str, str] | None = None


@dataclass(frozen=True)
class MatrixPresentation:
    rows: int
    cols: int
    cells: tuple[MatrixCellPresentation, ...]


VECTOR_PREVIEW_THRESHOLD = 64
VECTOR_PREVIEW_EDGE = 6
# Encoded clipboard strings share the existing 512 KiB result frame with the preview.
MAX_VECTOR_COPY_BYTES = 256 * 1024


@dataclass(frozen=True)
class VectorPreview:
    rows: int
    cols: int
    unit: UnitPresentation | None = None
    copy_text: str | None = None
    number_text: str | None = None
    undefined_count: int = 0
    quantity_sample: QuantityMatrixPresentation | None = None
    matrix_sample: MatrixPresentation | None = None


def dimensional_coordinate(name: str, unit: str) -> Expression:
    reference = UnitReference(unit)
    return Binary("/", AttachUnit(Name(name), reference), AttachUnit(Number("1"), reference))


def unsigned_expression(node: Expression) -> tuple[bool, Expression]:
    if isinstance(node, Unary) and node.operator == "-":
        return True, node.operand
    return False, node


FORMAL_EXPRESSION_NOTICE = (
    "Результат со свободными символами формален. Преобразования могут менять область определения выражения."
)


@dataclass(frozen=True)
class RemainderPresentation:
    variable: str
    center: Expression
    order: int

    @property
    def expression(self) -> Expression:
        variable, _, unit = self.variable.partition("{")
        base = dimensional_coordinate(variable, unit[:-1]) if unit else Name(variable)
        if self.center != Number("0"):
            center = self.center
            negative, center = unsigned_expression(center)
            base = Binary("+" if negative else "-", base, center)
        return base if self.order == 1 else Binary("^", Group(base) if isinstance(base, Binary) else base,
                                                  Number(str(self.order)))

    def as_text(self, *, limits: EvaluationLimits = DEFAULT_LIMITS) -> str:
        return f"O({serialize(self.expression, limits=limits)})"


@dataclass(frozen=True)
class SymbolicPresentation:
    expression: Expression = field(compare=False)
    has_free_symbols: bool
    transformed: bool = False
    infinity: int = 0
    remainder: RemainderPresentation | None = None
    taylor: bool = False
    formal: bool = False
    has_dimensional_coordinates: bool = False


@dataclass(frozen=True)
class CatalogUnit:
    name: str
    dimension: Dimension
    kind: UnitKind
    scale: float | None = None


@dataclass(frozen=True)
class IsolatedResult:
    text: str | None = None
    diagnostic: Diagnostic | None = None
    status: IsolatedStatus = IsolatedStatus.VALUE
    kind: PresentationKind | None = None
    fraction: tuple[str, str] | None = None
    definition_issue: DefinitionIssue | None = None
    matrix: MatrixPresentation | None = None
    quantity: QuantityPresentation | None = None
    quantity_matrix: QuantityMatrixPresentation | None = None
    dimension: Dimension | None = None
    custom_units: tuple[CatalogUnit, ...] = ()
    active_unit: str | None = None
    unit_issue: Diagnostic | None = None
    request_id: int | None = None
    vector_preview: VectorPreview | None = None
    approximate: bool = False
    constant_id: str | None = None
    symbolic: SymbolicPresentation | None = None
    matrix_default_unit: str | None = None
    discarded_cell_units: CellPositions = ()

    @property
    def vector_shape(self) -> tuple[int, int] | None:
        if self.vector_preview is not None:
            return self.vector_preview.rows, self.vector_preview.cols
        matrix = self.matrix or self.quantity_matrix
        if self.symbolic is not None:
            expression = self.symbolic.expression
            if isinstance(expression, AttachUnit):
                expression = expression.operand
            if isinstance(expression, MatrixLiteral):
                matrix = expression
        if matrix is not None and min(matrix.rows, matrix.cols) == 1 < max(matrix.rows, matrix.cols):
            return matrix.rows, matrix.cols
        return None

    def matrix_cell_at(self, index: int) -> tuple[tuple[int, int], str] | None:
        """Return the document position and displayed unit of a visible cell."""
        quantity = self.vector_preview.quantity_sample if self.vector_preview is not None else self.quantity_matrix
        if quantity is not None:
            matrix = quantity
            if not 0 <= index < len(matrix.cells):
                return None
            unit = matrix.common_unit or matrix.cells[index].unit
            source = unit.source if unit is not None else ""
        elif self.symbolic is not None:
            expression = self.symbolic.expression
            common = expression.unit.source if isinstance(expression, AttachUnit) else ""
            matrix = expression.operand if common else expression
            if not isinstance(matrix, MatrixLiteral) or not 0 <= index < len(matrix.elements):
                return None
            cell = matrix.elements[index]
            source = common or (cell.unit.source if isinstance(cell, AttachUnit) else "")
        else:
            return None
        cols = matrix.cols
        if (preview := self.vector_preview) is not None:
            cols = preview.cols
            if index >= VECTOR_PREVIEW_EDGE:
                index += preview.rows * cols - 2 * VECTOR_PREVIEW_EDGE
        return divmod(index, cols), source

    @property
    def symbolic_notice(self) -> str:
        if self.symbolic is not None and self.symbolic.has_dimensional_coordinates:
            return "Свободная размерная переменная показана как отношение к единице. Для переноса скопируйте исходную формулу."
        if self.symbolic is not None and self.symbolic.taylor:
            return SERIES_NOTICE
        if self.symbolic is not None and self.symbolic.transformed:
            return TRANSFORMATION_NOTICE
        return (FORMAL_EXPRESSION_NOTICE if self.symbolic is not None
                and (self.symbolic.has_free_symbols or self.symbolic.formal) else "")

    @property
    def missing_elements_text(self) -> str:
        if self.vector_preview is not None:
            count = self.vector_preview.undefined_count
            size = self.vector_preview.rows * self.vector_preview.cols
        elif self.matrix is not None:
            size = len(self.matrix.cells)
            count = sum(cell.kind == PresentationKind.UNDEFINED for cell in self.matrix.cells)
        elif self.quantity_matrix is not None:
            size = len(self.quantity_matrix.cells)
            count = sum(cell.number.undefined for cell in self.quantity_matrix.cells)
        elif self.symbolic is not None:
            expression = self.symbolic.expression
            if isinstance(expression, AttachUnit):
                expression = expression.operand
            if not isinstance(expression, MatrixLiteral):
                return ""
            cells = expression.elements
            size = len(cells)
            count = sum((cell.operand if isinstance(cell, AttachUnit) else cell) == Name("undefined") for cell in cells)
        else:
            return ""
        return f"Элементов: {size}\nНе определено: {count}" if count else ""


def decode_number(data: object, max_length: int) -> NumericPresentation:
    def part(value: object) -> NumberPart | None:
        if value is None:
            return None
        if not isinstance(value, list) or len(value) != 3:
            raise ValueError("Invalid numerical part")
        coefficient, denominator, exponent = value
        if not isinstance(coefficient, str) or not _COEFFICIENT.fullmatch(coefficient):
            raise ValueError("Invalid coefficient")
        if denominator is not None and (
            not isinstance(denominator, str) or not _POSITIVE.fullmatch(denominator)
            or not _INTEGER.fullmatch(coefficient) or exponent is not None
        ):
            raise ValueError("Invalid denominator")
        if exponent is not None and (not isinstance(exponent, str) or not _EXPONENT.fullmatch(exponent)):
            raise ValueError("Invalid exponent")
        return NumberPart(coefficient, denominator, exponent)

    if not isinstance(data, list) or len(data) != 4 or any(type(flag) is not bool for flag in data[2:]):
        raise ValueError("Invalid number presentation")
    real, imaginary = part(data[0]), part(data[1])
    compact, implicit = data[2:]
    if (
        real is None and imaginary is None or compact and imaginary is None
        or implicit and (not compact or imaginary not in (NumberPart("1"), NumberPart("-1")))
    ):
        raise ValueError("Invalid complex number presentation")
    number = NumericPresentation(real, imaginary, compact, implicit)
    if len(number.text) > max_length:
        raise ValueError("Number presentation is too long")
    return number


def _bounded_integer(text: object, maximum: int, *, signed: bool) -> bool:
    if not isinstance(text, str) or not re.fullmatch(r"[+-]?[0-9]+" if signed else r"[0-9]+", text):
        return False
    digits = text.lstrip("+-").lstrip("0") or "0"
    bound = str(maximum)
    return (len(digits), digits) <= (len(bound), bound) and (signed or digits != "0")


def decode_unit(data: object) -> UnitPresentation | None:
    if data is None:
        return None
    remaining = MAX_UNIT_NODES
    kind_type = UnitSyntaxKind

    def visit(value: object, depth: int, *, slot: str = "unit") -> UnitPresentation:
        nonlocal remaining
        if depth > MAX_UNIT_DEPTH + 3 or not isinstance(value, list) or not 2 <= len(value) <= 4:
            raise ValueError("Invalid unit structure")
        if slot == "unit":
            remaining -= 1
            if remaining < 0 or depth > MAX_UNIT_DEPTH:
                raise ValueError("Unit structure exceeds limits")
        kind, token, *children = value
        kind = kind_type(kind)
        if kind == kind_type.SYMBOL and slot == "unit":
            valid = not children and (token == "1" or normalize_unit_name(token) is not None)
            slots = ()
        elif kind == kind_type.INTEGER and slot in ("power", "group_power", "numerator", "denominator"):
            signed = slot != "denominator"
            maximum = MAX_DIMENSION_NUMERATOR if signed else MAX_DIMENSION_DENOMINATOR
            valid = not children and isinstance(token, str) and len(token) <= 4096 and _bounded_integer(
                token, maximum, signed=signed,
            )
            slots = ()
        else:
            slots = {
                (kind_type.GROUP, "unit"): ("unit",),
                (kind_type.GROUP, "power"): ("group_power",),
                (kind_type.POWER, "unit"): ("unit", "power"),
                (kind_type.PRODUCT, "unit"): ("unit", "unit"),
                (kind_type.QUOTIENT, "unit"): ("unit", "unit"),
                (kind_type.QUOTIENT, "group_power"): ("numerator", "denominator"),
            }.get((kind, slot), ())
            valid = token is None and bool(slots) and len(children) == len(slots)
        if not valid:
            raise ValueError("Invalid unit token or operands")
        return UnitPresentation(kind, token, tuple(
            visit(child, depth + 1, slot=child_slot) for child, child_slot in zip(children, slots, strict=True)
        ))

    return visit(data, 1)
