"""Display data shared by the numerical formatter, the worker and its clients."""

from dataclasses import dataclass
import re

from equaxis.units.definitions import UnitKind, normalize_unit_name
from equaxis.units.dimensions import MAX_DIMENSION_DENOMINATOR, MAX_DIMENSION_NUMERATOR
from equaxis.units.parser import MAX_UNIT_DEPTH, MAX_UNIT_NODES, UnitSyntax, UnitSyntaxKind


_COEFFICIENT = re.compile(r"-?[0-9]+(?:[.,][0-9]+)?")
_INTEGER = re.compile(r"-?[0-9]+")
_POSITIVE = re.compile(r"[1-9][0-9]*")
_EXPONENT = re.compile(r"[+-][0-9]+")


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
