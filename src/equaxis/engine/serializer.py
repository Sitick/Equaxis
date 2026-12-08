from .ast import (
    Assignment, AttachUnit, Binary, Boolean, Call, Comparison, ConstantReference, ConvertUnit, Derivative, DiscreteRange, Integral, Limit, Expression, Factorial, FunctionDefinition,
    Group, IndexAssignment, IndexExpression, MatrixLiteral, Name, Number, NumericResult, Statement, SymbolicResult, Unary, UnitDefinitionStatement, RangeExpression,
    Vectorize,
)
from .limits import DEFAULT_LIMITS, EvaluationLimits, fail_limit
from .validation import validate_ast


_BINARY_PRECEDENCE = {"or": 1, "xor": 2, "and": 3, "+": 6, "-": 6, "*": 7, "/": 7, "^": 9}
_NOT = 4
_COMPARISON = 5
_SIGN = 8
_FACTORIAL = 10
_INDEX = 11
_ATOM = 12


def _precedence(kind: type, operator: str | None) -> int:
    if kind is RangeExpression:
        return 0
    if kind is Binary:
        return _BINARY_PRECEDENCE.get(operator, 0)
    if kind is Comparison:
        return _COMPARISON
    if kind is Unary:
        return _NOT if operator == "not" else _SIGN
    if kind is Factorial:
        return _FACTORIAL
    if kind in (IndexExpression, AttachUnit):
        return _INDEX
    return _ATOM


def operand_needs_group(
    parent: Unary | Binary | Comparison | Factorial | IndexExpression | AttachUnit, child: Expression, *, right: bool = False,
) -> bool:
    """Whether inline notation must insert parentheses around this operand."""
    return inline_needs_group(
        type(parent), getattr(parent, "operator", None),
        type(child), getattr(child, "operator", None), right=right,
    )


def inline_needs_group(
    parent: type, operator: str | None, child: type, child_operator: str | None, *, right: bool = False,
) -> bool:
    """Share precedence with presentations whose operands are not finished ASTs."""
    if parent is Binary and operator == "^":
        # The exponent accepts a leading sign. The base must be a postfix expression.
        minimum = _SIGN if right else _BINARY_PRECEDENCE["^"] + 1
    elif parent is Binary:
        minimum = _precedence(parent, operator) + right
    elif parent is Comparison:
        minimum = _COMPARISON + 1
    elif parent in (Factorial, IndexExpression, AttachUnit):
        minimum = _INDEX
    else:
        minimum = _precedence(parent, operator)
    return _precedence(child, child_operator) < minimum


def serialize(node: Statement, *, limits: EvaluationLimits = DEFAULT_LIMITS) -> str:
    """Keep Group nodes and add parentheses only when the tree requires them."""
    validate_ast(node, limits=limits)
    try:
        text = _serialize(node)
    except RecursionError:
        fail_limit("expression_too_deep", "Слишком глубокий AST для сериализации", node.span)
    # Allow normalized spaces while bounding the amount of generated text.
    if len(text) > limits.max_output_length:
        fail_limit("output_limit_exceeded", "Сериализованное выражение слишком длинное", node.span)
    return text


def _serialize(node: Statement) -> str:
    match node:
        case RangeExpression(start, stop, step):
            text = f"{_embedded(start)}..{_embedded(stop)}"
            return text if step is None else text + ', ' + _embedded(step)
        case Number(literal):
            return literal
        case Boolean(value):
            return "true" if value else "false"
        case Name(identifier):
            return identifier
        case Group(expression):
            return f"({_serialize(expression)})"
        case Vectorize(expression, allow_undefined):
            arguments = (expression, Name("undefined")) if allow_undefined else (expression,)
            return f"vectorize({_call_arguments(arguments)})"
        case Integral(expression, variable, bounds):
            return f"integrate({_call_arguments((expression, variable, *(bounds or ())))})"
        case Limit(expression, variable, point, direction):
            arguments = (expression, variable, point)
            if direction is not None:
                arguments += (Name(direction),)
            return f"lim({_call_arguments(arguments)})"
        case DiscreteRange(notation, expression, variable, lower, upper):
            return f"{notation}({_call_arguments((expression, variable, lower, upper))})"
        case Derivative(notation, expression, variable, point, order):
            arguments = tuple(argument for argument in (expression, variable, point, order) if argument is not None)
            return f"{notation}({_call_arguments(arguments)})"
        case Call(function, arguments):
            return f"{_serialize(function)}({_call_arguments(arguments)})"
        case AttachUnit(operand, unit):
            return f"{_operand(node, operand)}{{{unit.source}}}"
        case ConvertUnit(operand, unit):
            return f"to({_embedded(operand)}, {{{unit.source}}})"
        case ConstantReference(identifier):
            return f"const({_serialize(identifier)})"
        case UnitDefinitionStatement(target, expression):
            return f"unit {_serialize(target)} := {_serialize(expression)}"
        case IndexExpression(base, indices):
            return f"{_operand(node, base)}[{', '.join(map(_embedded, indices))}]"
        case MatrixLiteral(_, 1, elements):
            return f"[{', '.join(map(_embedded, elements))}]"
        case MatrixLiteral(_, cols, elements):
            rows = (
                f"[{', '.join(map(_embedded, elements[start:start + cols]))}]"
                for start in range(0, len(elements), cols)
            )
            return f"[{', '.join(rows)}]"
        case Unary(operator, operand):
            prefix = "not " if operator == "not" else operator
            return prefix + _operand(node, operand)
        case Binary(operator, left, right) | Comparison(operator, left, right):
            return f"{_operand(node, left)} {operator} {_operand(node, right, right=True)}"
        case Factorial(operand):
            return f"{_operand(node, operand)}!"
        case Assignment(target, expression) | IndexAssignment(target, expression):
            return f"{_serialize(target)} := {_serialize(expression)}"
        case FunctionDefinition(target, parameters, body):
            return f"{_serialize(target)}({', '.join(map(_serialize, parameters))}) := {_serialize(body)}"
        case NumericResult(expression):
            return f"{_serialize(expression)} ="
        case SymbolicResult(expression, transformation):
            suffix = "" if transformation is None else f" {_serialize(transformation)}"
            return f"{_serialize(expression)} ->{suffix}"
    raise TypeError(f"Unsupported AST node: {type(node).__name__}")


def _call_arguments(arguments: tuple[Expression, ...]) -> str:
    if len(arguments) == 1 and isinstance(arguments[0], RangeExpression) and arguments[0].step is None:
        return _serialize(arguments[0])
    return ", ".join(map(_embedded, arguments))


def _embedded(node: Expression) -> str:
    text = _serialize(node)
    return f"({text})" if isinstance(node, RangeExpression) else text


def _operand(
    parent: Unary | Binary | Comparison | Factorial | IndexExpression | AttachUnit, node: Expression, *, right: bool = False,
) -> str:
    text = _serialize(node)
    return f"({text})" if operand_needs_group(parent, node, right=right) else text
