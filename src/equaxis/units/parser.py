"""Parse only unit names, products, quotients, groups and exact powers."""

from __future__ import annotations

from dataclasses import dataclass, replace
from enum import StrEnum
from fractions import Fraction
from functools import lru_cache
import re
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    import sympy as sp

from equaxis.engine.ast import Span
from equaxis.engine.diagnostics import EngineError
from equaxis.engine.limits import EvaluationBudget, EvaluationLimits, fail_limit

from .definitions import (
    MAX_UNIT_SOURCE_LENGTH, UnitDefinition, UnitKind, check_kind_dimension, exact_coefficient, normalize_unit_name,
    scale_operation, unit_budget,
)
from .dimensions import DIMENSIONLESS, Dimension, MAX_DIMENSION_DENOMINATOR, MAX_DIMENSION_NUMERATOR
from .registry import SI_REGISTRY, UnitRegistry


MAX_UNIT_NODES = 512
MAX_UNIT_DEPTH = 64
_TOKENS = re.compile(r"\s+|Δ°[CF]?|°[CF]|[0-9]+|\w+|.", re.DOTALL)
_INTEGER = re.compile(r"[0-9]+")


class UnitSyntaxKind(StrEnum):
    SYMBOL = "symbol"
    PRODUCT = "product"
    QUOTIENT = "quotient"
    POWER = "power"
    GROUP = "group"
    INTEGER = "integer"
    SLOT = "slot"


@dataclass(frozen=True, slots=True)
class UnitSyntax:
    kind: UnitSyntaxKind
    token: str | None
    children: tuple["UnitSyntax", ...]
    span: Span


def offset_unit_span(local: Span, position: Span) -> Span:
    return Span(
        position.start + local.start, position.start + local.end,
        position.line + local.line - 1, position.column + local.column - 1 if local.line == 1 else local.column,
    )


@dataclass(frozen=True, slots=True)
class ParsedUnit:
    """A unit expression with its original source spelling."""

    source: str
    dimension: Dimension
    scale: sp.Expr
    kind: UnitKind = UnitKind.LINEAR
    offset: sp.Expr | int = 0
    interval_name: str | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.source, str) or not self.source or len(self.source) > MAX_UNIT_SOURCE_LENGTH:
            fail_limit("unit_syntax_error", "Требуется исходная запись единицы допустимой длины")
        if not isinstance(self.dimension, Dimension):
            fail_limit("invalid_dimension", "Записи единицы требуется размерность")
        object.__setattr__(self, "scale", exact_coefficient(self.scale, positive=True))
        object.__setattr__(self, "offset", exact_coefficient(self.offset, positive=False))
        if not isinstance(self.kind, UnitKind) or (self.offset and self.kind is not UnitKind.ABSOLUTE_TEMPERATURE):
            fail_limit("invalid_unit_definition", "Некорректный семантический вид или смещение единицы")
        check_kind_dimension(self.dimension, self.kind)


@dataclass(frozen=True, slots=True)
class _Term:
    dimension: Dimension
    scale: sp.Expr | None
    depth: int
    atom: UnitDefinition | None = None

    def require_composable(self, span: Span) -> None:
        if self.atom is not None and self.atom.has_offset:
            fail_limit("affine_unit_in_compound", "Аффинная шкала недопустима в составной единице", span)


@dataclass(frozen=True, slots=True)
class _SyntaxTerm:
    tree: UnitSyntax
    depth: int


class _UnitParser:
    def __init__(self, source: str, registry: UnitRegistry | None, budget: EvaluationBudget, *,
                 draft: bool = False, evaluate_scale: bool = True):
        self.source = source
        self.registry = registry
        self.budget = budget
        self.draft = draft
        self.evaluate_scale = evaluate_scale
        self.incomplete = False
        self.tokens = (token for token in _TOKENS.finditer(source) if not token.group().isspace())
        self.nodes = 0
        self.end = 0
        self.start = 0
        self.value = ""
        self._advance()

    def _advance(self) -> None:
        self.end = self.start + len(self.value)
        token = next(self.tokens, None)
        self.value = "" if token is None else token.group()
        self.start = len(self.source) if token is None else token.start()

    def _span(self) -> Span:
        line = self.source.count("\n", 0, self.start) + 1
        column = self.start - self.source.rfind("\n", 0, self.start)
        return Span(self.start, self.start + len(self.value), line, column)

    def _expect(self, value: str) -> None:
        if self.value != value:
            fail_limit("unit_syntax_error", f"Ожидалось «{value}» в выражении единицы", self._span())
        self._advance()

    def _check_depth(self, depth: int, span: Span) -> None:
        if depth > min(MAX_UNIT_DEPTH, self.budget.limits.max_ast_depth):
            fail_limit("expression_too_deep", "Превышена глубина выражения единицы", span)

    def _node(self, depth: int, span: Span) -> None:
        self._check_depth(depth, span)
        self.nodes += 1
        if self.nodes > min(MAX_UNIT_NODES, self.budget.limits.max_ast_nodes):
            fail_limit("ast_limit_exceeded", "Слишком много узлов в выражении единицы", span)
        self.budget.consume(span)

    def _unsigned_integer(self, maximum: int) -> int:
        span = self._span()
        if not _INTEGER.fullmatch(self.value):
            fail_limit("unit_syntax_error", "В степени единицы ожидалось целое число", span)
        digits = self.value.lstrip("0") or "0"
        bound = str(maximum)
        if len(self.value) > self.budget.limits.max_literal_digits or (
            len(digits) > len(bound) or (len(digits) == len(bound) and digits > bound)
        ):
            fail_limit("dimension_limit_exceeded", "Компонент степени единицы превышает предел", span)
        self._advance()
        return int(digits)

    def _syntax(
        self, kind: UnitSyntaxKind, start: Span, *children: UnitSyntax,
        token: str | None = None,
    ) -> UnitSyntax:
        end = max(start.start, self.end, *(child.span.end for child in children)) if children else max(start.start, self.end)
        return UnitSyntax(kind, token, children, replace(start, end=end))

    def _slot(self) -> UnitSyntax:
        self.incomplete = True
        span = self._span()
        return UnitSyntax(UnitSyntaxKind.SLOT, None, (), replace(span, end=span.start))

    def _close_group(self) -> None:
        if self.draft and not self.value:
            self.incomplete = True
        else:
            self._expect(")")

    def _exponent(self) -> tuple[Fraction, UnitSyntax | None]:
        start = self._span()
        grouped = self.value == "("
        if grouped:
            self._advance()
        integer_start = self._span()
        sign = -1 if self.value == "-" else 1
        sign_text = ""
        if self.value in ("-", "+"):
            sign_text = self.value
            self._advance()
        numerator_text = sign_text + self.value
        if self.draft and self.value in ("", ")"):
            tree = self._slot()
            if sign_text:
                tree = self._syntax(UnitSyntaxKind.INTEGER, integer_start, token=sign_text)
            if grouped:
                self._close_group()
                tree = self._syntax(UnitSyntaxKind.GROUP, start, tree)
            return Fraction(1), tree
        numerator = self._unsigned_integer(min(MAX_DIMENSION_NUMERATOR, self.budget.limits.max_literal_exponent))
        integer = UnitSyntaxKind.INTEGER
        tree = self._syntax(integer, integer_start, token=numerator_text) if self.registry is None else None
        denominator = 1
        if grouped and self.value == "/":
            self._advance()
            span = self._span()
            denominator_text = self.value
            if tree is not None:
                if self.draft and self.value in ("", ")"):
                    bottom = self._slot()
                else:
                    denominator = self._unsigned_integer(MAX_DIMENSION_DENOMINATOR)
                    if not denominator:
                        fail_limit("unit_syntax_error", "Знаменатель степени единицы должен быть положительным", span)
                    bottom = self._syntax(integer, span, token=denominator_text)
                tree = self._syntax(UnitSyntaxKind.QUOTIENT, integer_start, tree, bottom)
            else:
                denominator = self._unsigned_integer(MAX_DIMENSION_DENOMINATOR)
                if not denominator:
                    fail_limit("unit_syntax_error", "Знаменатель степени единицы должен быть положительным", span)
        if grouped:
            self._close_group()
            if tree is not None:
                tree = self._syntax(UnitSyntaxKind.GROUP, start, tree)
        return Fraction(sign * numerator, denominator), tree

    def _atom(self, nesting: int) -> _Term | _SyntaxTerm:
        span = self._span()
        self._node(nesting, span)
        if self.value == "(":
            self._advance()
            term = self.expression(nesting + 1)
            self._close_group()
            if isinstance(term, _SyntaxTerm):
                return _SyntaxTerm(self._syntax(UnitSyntaxKind.GROUP, span, term.tree), term.depth + 1)
            return replace(term, depth=term.depth + 1)
        if self.registry is None:
            if self.draft and self.value in ("", ")", "*", "/", "^"):
                return _SyntaxTerm(self._slot(), 1)
            if self.draft and self.value == "Δ°":
                self.incomplete = True
                self._advance()
                return _SyntaxTerm(self._syntax(UnitSyntaxKind.SYMBOL, span, token="Δ°"), 1)
            if self.value != "1" and normalize_unit_name(self.value) is None:
                fail_limit("unit_syntax_error", "Ожидалось имя единицы или открывающая скобка", span)
            token = self.value
            self._advance()
            return _SyntaxTerm(self._syntax(UnitSyntaxKind.SYMBOL, span, token=token), 1)
        if self.value == "1":
            self._advance()
            scale = exact_coefficient(1, positive=True) if self.evaluate_scale else None
            return _Term(DIMENSIONLESS, scale, 1)
        if normalize_unit_name(self.value) is None:
            fail_limit("unit_syntax_error", "Ожидалось имя единицы или открывающая скобка", span)
        if self.evaluate_scale:
            unit = self.registry.resolve(self.value, budget=self.budget, span=span)
            scale = unit.scale
        else:
            unit = self.registry.describe(self.value, span)
            scale = None
        self._advance()
        return _Term(unit.dimension, scale, 1, unit)

    def _powered(self, nesting: int) -> _Term | _SyntaxTerm:
        term = self._atom(nesting)
        if self.value != "^":
            return term
        span = self._span()
        if isinstance(term, _Term):
            term.require_composable(span)
        depth = term.depth + 1
        self._node(nesting + depth - 1, span)
        self._advance()
        exponent, tree = self._exponent()
        if isinstance(term, _SyntaxTerm):
            assert tree is not None
            return _SyntaxTerm(self._syntax(UnitSyntaxKind.POWER, term.tree.span, term.tree, tree), depth)
        try:
            dimension = term.dimension ** exponent
        except EngineError as error:
            raise EngineError(replace(error.diagnostic, span=span)) from error
        scale = None
        if term.scale is not None:
            from sympy import Rational

            scale = scale_operation("^", term.scale, Rational(exponent.numerator, exponent.denominator), self.budget, span)
        return _Term(dimension, scale, depth)

    def expression(self, nesting: int = 1) -> _Term | _SyntaxTerm:
        left = self._powered(nesting)
        while self.value in ("*", "/"):
            operator, span = self.value, self._span()
            self._node(nesting + left.depth, span)
            self._advance()
            right = self._powered(nesting + 1)
            if isinstance(left, _Term) and isinstance(right, _Term):
                left.require_composable(span)
                right.require_composable(span)
            depth = max(left.depth, right.depth) + 1
            self._check_depth(nesting + depth - 1, span)
            if isinstance(left, _SyntaxTerm):
                assert isinstance(right, _SyntaxTerm)
                kind = UnitSyntaxKind.PRODUCT if operator == "*" else UnitSyntaxKind.QUOTIENT
                left = _SyntaxTerm(self._syntax(kind, left.tree.span, left.tree, right.tree), depth)
                continue
            assert isinstance(right, _Term)
            try:
                dimension = left.dimension * right.dimension if operator == "*" else left.dimension / right.dimension
            except EngineError as error:
                raise EngineError(replace(error.diagnostic, span=span)) from error
            scale = None
            if left.scale is not None:
                assert right.scale is not None
                scale = scale_operation(operator, left.scale, right.scale, self.budget, span)
            left = _Term(dimension, scale, depth)
        return left


def _parse(
    source: str, registry: UnitRegistry | None, policy: EvaluationBudget, *,
    draft: bool = False, evaluate_scale: bool = True,
) -> tuple[_Term | _SyntaxTerm, bool]:
    if not isinstance(source, str):
        fail_limit("unit_syntax_error", "Выражение единицы должно быть строкой")
    if len(source) > min(MAX_UNIT_SOURCE_LENGTH, policy.limits.max_expression_length):
        fail_limit("expression_too_long", "Выражение единицы слишком длинное", Span(0, len(source), 1, 1))
    parser = _UnitParser(source, registry, policy, draft=draft, evaluate_scale=evaluate_scale)
    term = parser.expression()
    if parser.value:
        fail_limit("unit_syntax_error", "Лишний токен в выражении единицы", parser._span())
    return term, parser.incomplete


@lru_cache(maxsize=256)
def parse_unit_syntax(source: str, *, limits: EvaluationLimits | None = None) -> UnitSyntax:
    """Read unit structure and positions without resolving names or computing its scale."""
    term, _ = _parse(source, None, unit_budget(limits, None))
    assert isinstance(term, _SyntaxTerm)
    return term.tree


@lru_cache(maxsize=256)
def parse_unit_draft(source: str) -> tuple[UnitSyntax, bool]:
    term, incomplete = _parse(source, None, unit_budget(None, None), draft=True)
    assert isinstance(term, _SyntaxTerm)
    return term.tree, incomplete


def unit_signature(source: str, *, registry: UnitRegistry = SI_REGISTRY) -> tuple[Dimension, UnitKind]:
    """Resolve a unit's dimension and kind without calculating its scale."""
    term, _ = _parse(source, registry, unit_budget(None, None), evaluate_scale=False)
    assert isinstance(term, _Term)
    return term.dimension, term.atom.kind if term.atom is not None else UnitKind.LINEAR


def parse_unit(
    source: str, *, registry: UnitRegistry = SI_REGISTRY,
    limits: EvaluationLimits | None = None, budget: EvaluationBudget | None = None,
) -> ParsedUnit:
    """Parse the contents of a unit suffix, with spans relative to that text."""
    if not isinstance(registry, UnitRegistry):
        fail_limit("invalid_unit_definition", "Для разбора выражения требуется реестр единиц")
    term, _ = _parse(source, registry, unit_budget(limits, budget))
    assert isinstance(term, _Term) and term.scale is not None
    atom = term.atom
    if atom is None:
        return ParsedUnit(source, term.dimension, term.scale)
    return ParsedUnit(source, term.dimension, term.scale, atom.kind, atom.offset, atom.interval_name)
