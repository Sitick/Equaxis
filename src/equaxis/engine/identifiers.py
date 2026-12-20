"""Identifier alphabet, reserved names and formal argument checks."""

from .ast import AttachUnit, DERIVATIVE_ARITY, DISCRETE_OPERATORS, Expression, Name
from .diagnostics import Diagnostic, EngineError
from .functions import FUNCTIONS

GREEK_LOWER = "αβγδεζηθικλμνξοπρστυφχψω"
GREEK_UPPER = "ΑΒΓΔΕΖΗΘΙΚΛΜΝΞΟΠΡΣΤΥΦΧΨΩ"
GREEK_VARIANTS = "ϑϕϵϱϖς"
GREEK_LETTERS = GREEK_LOWER + GREEK_UPPER + GREEK_VARIANTS


LOGICAL_KEYWORDS = ("and", "xor", "or", "not", "true", "false")
ORIGIN_NAME = "ORIGIN"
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
