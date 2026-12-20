"""LaTeX for editor structures and displayed results, without evaluating them."""

from dataclasses import replace
import re

from equaxis.engine.ast import (
    AttachUnit, Binary, Comparison, DERIVATIVE_ARITY, Factorial, IndexExpression, MatrixLiteral, RangeExpression, Unary,
)
from equaxis.engine.identifiers import GREEK_LOWER, GREEK_VARIANTS
from equaxis.engine.matrix_display import VectorOrientation, vertical_vector
from equaxis.engine.presentation import IsolatedResult, NumberPart, NumericPresentation, PresentationKind, formatted_number_parts
from equaxis.engine.serializer import inline_needs_group
from equaxis.units.constants import BUILTIN_CONSTANTS
from equaxis.units.registry import SI_REGISTRY

from .clipboard import ClipboardError, MAX_CLIPBOARD_BYTES
from .model import Editable, EditNode, Kind, Placeholder, _unit_part, from_ast, name_index_split, unit_expression


_ESCAPED = str.maketrans({
    "\\": r"\textbackslash{}", "{": r"\{", "}": r"\}", "%": r"\%", "$": r"\$",
    "#": r"\#", "&": r"\&", "_": r"\_", "^": r"\textasciicircum{}", "~": r"\textasciitilde{}",
})
_GREEK = dict(zip(GREEK_LOWER, (
    "alpha", "beta", "gamma", "delta", "epsilon", "zeta", "eta", "theta", "iota", "kappa", "lambda",
    "mu", "nu", "xi", "", "pi", "rho", "sigma", "tau", "upsilon", "phi", "chi", "psi", "omega",
), strict=True))
_GREEK.update(zip(GREEK_VARIANTS, ("vartheta", "varphi", "varepsilon", "varrho", "varpi", "varsigma"), strict=True))
_GREEK.update({letter: _GREEK[letter.lower()].title() for letter in "ΓΔΘΛΞΠΣΥΦΨΩ"})
_UNIT_MACROS = {"Ω": r"\Omega{}", "µ": r"\mu{}", "μ": r"\mu{}"}
_OPERATORS = {"*": r"\cdot", "and": r"\land", "or": r"\lor", "xor": r"\oplus", "not": r"\lnot",
              "!=": r"\ne", "<=": r"\le", ">=": r"\ge", "==": "="}
_PRECEDENCE_KINDS = {Kind.BINARY: Binary, Kind.COMPARISON: Comparison, Kind.UNARY: Unary,
                     Kind.FACTORIAL: Factorial, Kind.INDEX: IndexExpression,
                     Kind.ATTACH_UNIT: AttachUnit, Kind.RANGE: RangeExpression}
_STANDARD_FUNCTIONS = frozenset(("sin", "cos", "tan", "cot", "sinh", "cosh", "tanh", "coth",
                                 "exp", "ln", "min", "max", "det", "arg"))
_SLOT = r"\square"


def _text(source: str) -> str:
    return r"\text{" + " ".join(source.split()).translate(_ESCAPED) + "}"


def _letters(source: str) -> str:
    if source.isascii():
        if source.isalnum() and len(source) == 1:
            return source
        if re.fullmatch(r"[A-Za-z0-9_]+", source):
            return r"\mathit{" + source.translate(_ESCAPED) + "}"
        return _text(source)
    parts = []
    for token in re.findall(r"[A-Za-z0-9_]+|[А-Яа-яЁё]+|.", source):
        symbol = "hbar" if token == "ℏ" else _GREEK.get(token)
        parts.append("\\" + symbol + "{}" if symbol else _text(token))
    return "".join(parts)


def _name(source: str) -> str:
    split = name_index_split(source)
    if split >= 0:
        return _letters(source[:split]) + "_{" + (_letters(source[split + 1:]) if source[split + 1:] else _SLOT) + "}"
    return _letters(source) if source else _SLOT


def _group(body: str, left: str = "(", right: str = ")") -> str:
    return r"\left" + left + body + r"\right" + right


def _frac(top: str, bottom: str) -> str:
    return r"\frac{" + top + "}{" + bottom + "}"


def _power(base: str, exponent: str) -> str:
    return "{" + base + "}^{" + exponent + "}"


def _matrix(rows: int, cols: int, cells: tuple[str, ...]) -> str:
    return r"\begin{bmatrix}" + r" \\ ".join(
        " & ".join(cells[row * cols:(row + 1) * cols]) for row in range(rows)
    ) + r"\end{bmatrix}"


def _operator_name(name: str) -> str:
    return r"\operatorname{" + name.translate(_ESCAPED) + "}"


def _call_name(node: Editable) -> str:
    if not isinstance(node, EditNode) or node.kind != Kind.NAME or not node.token:
        return expression_latex(node)
    token = node.token
    if token in _STANDARD_FUNCTIONS:
        return "\\" + token
    if token in ("log", "log10", "log2"):
        return r"\log_{" + (token[3:] or "10") + "}"
    if token in ("asin", "acos", "atan"):
        return r"\arc" + token[1:]
    if token.isascii() and token.isalnum() and len(token) > 1:
        return _operator_name(token)
    return _name(token)


def _operand(parent: EditNode, index: int, *, right: bool = False) -> str:
    child = parent.children[index]
    rendered = expression_latex(child)
    if isinstance(child, EditNode) and inline_needs_group(
        _PRECEDENCE_KINDS[parent.kind], parent.token, _PRECEDENCE_KINDS.get(child.kind, object),
        child.token, right=right,
    ):
        return _group(rendered)
    return rendered


def _mantissa(value: str) -> str:
    return value.replace(",", "{,}") if re.fullmatch(r"[+-]?[0-9.,]+", value) else _text(value)


def _number_part(part: NumberPart) -> str:
    if part.denominator is not None:
        negative = part.coefficient.startswith("-")
        return ("-" if negative else "") + _frac(_mantissa(part.coefficient.removeprefix("-")), _mantissa(part.denominator))
    text = _mantissa(part.coefficient)
    if part.exponent is not None:
        text += r" \times " + _power("10", _mantissa(part.exponent.removeprefix("+")))
    return text


def _number(number: NumericPresentation) -> str:
    if number.undefined:
        return _operator_name("undefined")
    real = "" if number.real is None else _number_part(number.real)
    if (imaginary := number.imaginary) is None:
        return real
    negative = imaginary.coefficient.startswith("-")
    positive = replace(imaginary, coefficient=imaginary.coefficient.removeprefix("-"))
    coefficient = "" if number.implicit_coefficient else _number_part(positive)
    times = r" \cdot " if coefficient and not number.compact else ""
    sign = (" - " if negative else " + ") if real else ("-" if negative else "")
    return real + sign + coefficient + times + r"\mathrm{i}"


def _formatted_number(text: str, kind: PresentationKind | None) -> str:
    if (number := formatted_number_parts(text, kind)) is not None:
        return _number(number)
    if re.fullmatch(r"[+-]?[0-9]+(?:[.,][0-9]*)?|[+-]?[.,][0-9]+", text):
        return _mantissa(text)
    if text in ("true", "false", "undefined"):
        return _operator_name(text)
    return _text(text)


def _unit_symbol(source: str) -> str:
    if all(char.isascii() or char in _UNIT_MACROS for char in source):
        symbol = "".join(_UNIT_MACROS.get(char, char.translate(_ESCAPED)) for char in source)
        return r"\mathrm{" + symbol + "}"
    if source.startswith("°"):
        return r"{}^\circ" + (_unit_symbol(source[1:]) if len(source) > 1 else "")
    # Text mode retains UTF-8 unit symbols such as Ω and Cyrillic custom units.
    return _text(source)


def _formal(node: Editable, order: str | None = None) -> str:
    unit = None
    if isinstance(node, EditNode) and node.kind == Kind.ATTACH_UNIT:
        node, unit = node.children
    variable = expression_latex(node)
    if order is not None:
        variable = _power(variable, order)
    return variable if unit is None else variable + r"\," + _group(expression_latex(unit), "[", "]")


def _bound(node: Editable) -> str:
    if isinstance(node, EditNode) and node.kind == Kind.UNARY and node.token == "-":
        operand = node.children[0]
        if isinstance(operand, EditNode) and operand.kind == Kind.NAME and operand.token == "infinity":
            return r"-\infty"
    if isinstance(node, EditNode) and node.kind == Kind.NAME and node.token == "infinity":
        return r"\infty"
    return expression_latex(node)


def _derivative(node: EditNode) -> str:
    body, variable, *options = node.children
    differential = r"\partial" if node.token == "partial" else r"\mathrm{d}"
    order = expression_latex(node.children[-1]) if len(node.children) > DERIVATIVE_ARITY[node.token] else None
    numerator = differential if order is None else _power(differential, order)
    fraction = _frac(numerator, differential + r"\," + _formal(variable, order))
    operand = expression_latex(body)
    if isinstance(body, EditNode) and body.kind != Kind.GROUP:
        operand = _group(operand)
    result = fraction + r"\," + operand
    if node.token == "diffat":
        result = r"\left." + result + r"\right|_{" + _formal(variable) + "=" + expression_latex(options[0]) + "}"
    return result


def expression_latex(node: Editable) -> str:
    """Keep groups and operator roles even when the editor tree is incomplete."""
    text = _expression(node)
    if len(text) > MAX_CLIPBOARD_BYTES:
        raise ClipboardError("Слишком большой объём LaTeX в буфере обмена.")
    return text


def _expression(node: Editable) -> str:
    if isinstance(node, Placeholder):
        return _SLOT
    token, parts = node.token, node.children

    def child(index: int) -> str:
        return expression_latex(parts[index])

    match node.kind:
        case Kind.NUMBER:
            if not token:
                return _SLOT
            coefficient, exponent = re.split("[eE]", token, maxsplit=1) if re.search("[eE]", token) else (token, "")
            return _number_part(NumberPart(coefficient, exponent=exponent)) if re.fullmatch(r"[+-]?[0-9]+", exponent) else (
                _mantissa(token) if re.fullmatch(r"[0-9.]+", token) else _text(token))
        case Kind.NAME:
            return _name(token)
        case Kind.BOOLEAN:
            return _operator_name("true" if token else "false")
        case Kind.UNARY:
            return _OPERATORS.get(token, token) + " " + _operand(node, 0)
        case Kind.BINARY if token == "/":
            return _frac(child(0), child(1))
        case Kind.BINARY if token == "^":
            base = _operand(node, 0)
            if isinstance(parts[0], EditNode) and parts[0].kind == Kind.NUMBER and re.search("[eE]", parts[0].token):
                base = _group(base)
            return _power(base, child(1))
        case Kind.BINARY | Kind.COMPARISON:
            return f"{_operand(node, 0)} {_OPERATORS.get(token, token)} {_operand(node, 1, right=True)}"
        case Kind.FACTORIAL:
            return _operand(node, 0) + "!"
        case Kind.GROUP:
            return _group(child(0))
        case Kind.VECTORIZE:
            arrow = r"\overrightarrow{" + child(0) + "}"
            return arrow if token != "undefined" else r"\overset{\text{undef}}{" + arrow + "}"
        case Kind.CALL:
            arguments = ", ".join(map(expression_latex, parts[1:]))
            return _call_name(parts[0]) + _group(arguments)
        case Kind.SQRT | Kind.ROOT:
            # Braces hide any closing square brackets inside a root index.
            index = "[{" + child(1) + "}]" if node.kind == Kind.ROOT else ""
            return r"\sqrt" + index + "{" + child(0) + "}"
        case Kind.MATRIX:
            return _matrix(*node.matrix_shape, tuple(map(expression_latex, parts)))
        case Kind.INDEX:
            return _operand(node, 0) + _group(", ".join(map(expression_latex, parts[1:])), "[", "]")
        case Kind.RANGE:
            return child(0) + r" \ldotp\ldotp " + child(1) + (", " + child(2) if len(parts) == 3 else "")
        case Kind.ASSIGNMENT | Kind.UNIT_DEFINITION:
            prefix = r"\operatorname{unit}\ " if node.kind == Kind.UNIT_DEFINITION else ""
            return prefix + child(0) + r" \mathrel{:=} " + child(1)
        case Kind.DEFINITION:
            return _call_name(parts[0]) + _group(", ".join(map(expression_latex, parts[1:-1]))) + r" \mathrel{:=} " + child(-1)
        case Kind.RESULT:
            return child(0) + " ="
        case Kind.SYMBOLIC_RESULT:
            return child(0) + (r" \to" if len(parts) == 1 else r" \xrightarrow{" + child(1) + "}")
        case Kind.DERIVATIVE:
            return _derivative(node)
        case Kind.INTEGRAL:
            bounds = "_{" + _bound(parts[2]) + "}^{" + _bound(parts[3]) + "}" if len(parts) == 4 else ""
            return r"\int" + bounds + " " + child(0) + r"\,\mathrm{d}" + _formal(parts[1])
        case Kind.LIMIT:
            point = _bound(parts[2])
            if token is not None:
                if isinstance(parts[2], EditNode) and parts[2].kind in (Kind.BINARY, Kind.UNARY, Kind.COMPARISON, Kind.RANGE):
                    point = _group(point)
                point = _power(point, "-" if token == "left" else "+")
            return r"\lim_{" + _formal(parts[1]) + r" \to " + point + "} " + _calculus_body(parts[0])
        case Kind.DISCRETE_RANGE:
            glyph = r"\sum" if token == "sum_range" else r"\prod"
            return glyph + "_{" + _formal(parts[1]) + "=" + child(2) + "}^{" + _bound(parts[3]) + "} " + _calculus_body(parts[0])
        case Kind.ATTACH_UNIT:
            return _operand(node, 0) + r"\," + child(1)
        case Kind.CONVERT_UNIT:
            return _operator_name("to") + _group(child(0) + ", " + child(1))
        case Kind.CONSTANT:
            return _operator_name("const") + _group(child(0))
        case Kind.BUILTIN_CONSTANT:
            constant = BUILTIN_CONSTANTS[token]
            symbol = _letters(constant.symbol)
            if constant.subscript:
                symbol += "_{" + _letters(constant.subscript) + "}"
            return r"\boxed{" + symbol + "}"
        case Kind.UNIT:
            return child(0)
        case Kind.UNIT_SYMBOL:
            return _unit_symbol(SI_REGISTRY.symbol_for(token))
        case Kind.UNIT_PRODUCT:
            return child(0) + r" \cdot " + child(1)
        case Kind.UNIT_QUOTIENT:
            return _frac(child(0), child(1))
        case Kind.UNIT_POWER:
            return _power(child(0), child(1))
        case Kind.UNIT_GROUP:
            return _group(child(0))
        case Kind.UNIT_INTEGER:
            return token
        case Kind.UNIT_INVALID:
            return _text(token) if token else _SLOT
    raise TypeError(f"Unknown editor node: {node.kind}")


def _calculus_body(node: Editable) -> str:
    body = expression_latex(node)
    return _group(body) if isinstance(node, EditNode) and node.kind in (Kind.BINARY, Kind.COMPARISON) else body


def _quantity(number: NumericPresentation, unit) -> str:
    text = _number(number)
    if unit is not None:
        if number.imaginary is not None:
            text = _group(text)
        text += r"\," + expression_latex(_unit_part(unit))
    return text


def _result_matrix(rows, cols, cells, unit, orientation, preview) -> str:
    if preview is not None:
        edge = len(cells) // 2
        vertical = vertical_vector(preview.cols, orientation)
        cells = (*cells[:edge], r"\vdots" if vertical else r"\ldots", *cells[edge:])
        rows, cols = (len(cells), 1) if vertical else (1, len(cells))
    elif min(rows, cols) == 1 < max(rows, cols):
        rows, cols = (len(cells), 1) if vertical_vector(cols, orientation) else (1, len(cells))
    body = _matrix(rows, cols, cells)
    if unit:
        body += r"\," + expression_latex(_unit_part(unit))
    if preview is not None:
        body += rf"\quad({preview.rows}\times {preview.cols})"
    return body


def result_latex(result: IsolatedResult, orientation: VectorOrientation) -> str:
    """Format the result or the same abbreviated vector that is displayed."""
    preview = result.vector_preview
    if (symbolic := result.symbolic) is not None:
        expression = symbolic.expression
        unit = expression.unit if isinstance(expression, AttachUnit) else None
        if symbolic.infinity:
            body = r"+\infty" if symbolic.infinity > 0 else r"-\infty"
            return body if unit is None else body + r"\," + expression_latex(unit_expression(unit.source))
        if result.vector_shape is not None:
            matrix = expression if unit is None else expression.operand
            assert isinstance(matrix, MatrixLiteral)
            cells = tuple(expression_latex(from_ast(cell)) for cell in matrix.elements)
            typed_unit = None
            if unit is not None:
                from equaxis.engine.presentation import UnitPresentation
                from equaxis.units.parser import parse_unit_syntax

                typed_unit = UnitPresentation.from_syntax(parse_unit_syntax(unit.source))
            return _result_matrix(matrix.rows, matrix.cols, cells, typed_unit, orientation, preview)
        if symbolic.remainder is None:
            return expression_latex(from_ast(expression))
        polynomial = expression_latex(from_ast(expression if unit is None else expression.operand))
        order = r"\mathrm{O}" + _group(expression_latex(from_ast(symbolic.remainder.expression)))
        body = order if result.text == "0" else polynomial + " + " + order
        return body if unit is None else _group(body) + r"\," + expression_latex(unit_expression(unit.source))
    if result.quantity is not None:
        return _quantity(result.quantity.number, result.quantity.unit)
    quantity_matrix = preview.quantity_sample if preview else result.quantity_matrix
    if quantity_matrix is not None:
        matrix = quantity_matrix
        cells = tuple(_quantity(cell.number, cell.unit) for cell in matrix.cells)
        return _result_matrix(matrix.rows, matrix.cols, cells, matrix.common_unit, orientation, preview)
    matrix = preview.matrix_sample if preview else result.matrix
    if matrix is not None:
        cells = tuple(_formatted_number(cell.text, cell.kind) for cell in matrix.cells)
        return _result_matrix(matrix.rows, matrix.cols, cells, None, orientation, preview)
    return _formatted_number(result.text or "", result.kind)


def selection_text_latex(text: str) -> str:
    """Text ranges retain the selected letters, including literal underscores."""
    return _letters(text) if text else ""
