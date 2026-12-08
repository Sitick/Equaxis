"""Immutable source tree; positions do not participate in structural equality."""

from dataclasses import dataclass, field
from typing import Literal, TypeAlias


@dataclass(frozen=True)
class Span:
    start: int
    end: int
    line: int
    column: int


@dataclass(frozen=True, kw_only=True)
class Node:
    span: Span | None = field(default=None, compare=False)


@dataclass(frozen=True)
class Number(Node):
    literal: str


@dataclass(frozen=True)
class Boolean(Node):
    value: bool


@dataclass(frozen=True)
class Name(Node):
    identifier: str


@dataclass(frozen=True)
class Unary(Node):
    operator: Literal["+", "-", "not"]
    operand: "Expression"


@dataclass(frozen=True)
class Binary(Node):
    operator: Literal["+", "-", "*", "/", "^", "and", "xor", "or"]
    left: "Expression"
    right: "Expression"


@dataclass(frozen=True)
class Comparison(Node):
    operator: Literal["==", "!=", "<", ">", "<=", ">="]
    left: "Expression"
    right: "Expression"


@dataclass(frozen=True)
class Factorial(Node):
    operand: "Expression"


@dataclass(frozen=True)
class Group(Node):
    expression: "Expression"


@dataclass(frozen=True)
class Vectorize(Node):
    expression: "Expression"
    allow_undefined: bool = False


@dataclass(frozen=True)
class Call(Node):
    function: Name
    arguments: tuple["Expression", ...]


DerivativeNotation: TypeAlias = Literal["diff", "partial", "diffat"]
DERIVATIVE_ARITY: dict[DerivativeNotation, int] = {"diff": 2, "partial": 2, "diffat": 3}


@dataclass(frozen=True)
class Derivative(Node):
    notation: DerivativeNotation
    expression: "Expression"
    variable: "Expression"
    point: "Expression | None" = None
    order: "Expression | None" = None

    @classmethod
    def from_arguments(
        cls, notation: DerivativeNotation, arguments: tuple["Expression", ...], *, span: Span | None = None,
    ) -> "Derivative":
        expression, variable, *options = arguments
        point = options.pop(0) if notation == "diffat" else None
        return cls(notation, expression, variable, point, next(iter(options), None), span=span)


@dataclass(frozen=True)
class Integral(Node):
    expression: "Expression"
    variable: "Expression"
    bounds: tuple["Expression", "Expression"] | None = None


LimitDirection: TypeAlias = Literal["left", "right"]
LIMIT_DIRECTIONS = ("left", "right")
DiscreteNotation: TypeAlias = Literal["sum_range", "prod_range"]
DISCRETE_OPERATORS = ("sum_range", "prod_range")


@dataclass(frozen=True)
class Limit(Node):
    expression: "Expression"
    variable: "Expression"
    point: "Expression"
    direction: LimitDirection | None = None


@dataclass(frozen=True)
class DiscreteRange(Node):
    notation: DiscreteNotation
    expression: "Expression"
    variable: "Expression"
    lower: "Expression"
    upper: "Expression"


def infinity_sign(bound: "Expression") -> int:
    """Recognize contextual infinity in a calculus argument."""
    match bound:
        case Name("infinity"):
            return 1
        case Unary("-", Name("infinity")):
            return -1
        case _:
            return 0


@dataclass(frozen=True)
class UnitReference(Node):
    """Verbatim text between braces, resolved separately in the unit namespace."""

    source: str


@dataclass(frozen=True)
class AttachUnit(Node):
    operand: "Expression"
    unit: UnitReference


@dataclass(frozen=True)
class ConvertUnit(Node):
    operand: "Expression"
    unit: UnitReference


@dataclass(frozen=True)
class ConstantReference(Node):
    identifier: Name


@dataclass(frozen=True)
class UnitDefinitionStatement(Node):
    target: Name
    expression: "Expression"


@dataclass(frozen=True)
class MatrixLiteral(Node):
    rows: int
    cols: int
    elements: tuple["Expression", ...]  # Row-major, with source positions on each expression.


@dataclass(frozen=True)
class IndexExpression(Node):
    base: "Expression"
    indices: tuple["Expression", ...]


@dataclass(frozen=True)
class RangeExpression(Node):
    start: "Expression"
    stop: "Expression"
    step: "Expression | None" = None


@dataclass(frozen=True)
class Assignment(Node):
    target: Name
    expression: "Expression"


@dataclass(frozen=True)
class IndexAssignment(Node):
    target: IndexExpression
    expression: "Expression"


@dataclass(frozen=True)
class FunctionDefinition(Node):
    target: Name
    parameters: tuple[Name, ...]
    body: "Expression"


@dataclass(frozen=True)
class NumericResult(Node):
    expression: "Expression | Assignment | IndexAssignment"


@dataclass(frozen=True)
class SymbolicResult(Node):
    expression: "Expression"
    transformation: Name | Call | None = None


Expression: TypeAlias = (
    Number | Boolean | Name | Unary | Binary | Comparison | Factorial | Group | Vectorize | Call | MatrixLiteral | IndexExpression
    | AttachUnit | ConvertUnit | ConstantReference | RangeExpression | Derivative | Integral | Limit | DiscreteRange
)
Statement: TypeAlias = Expression | Assignment | IndexAssignment | FunctionDefinition | NumericResult | SymbolicResult | UnitDefinitionStatement
