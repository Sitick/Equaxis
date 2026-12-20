"""Source data for math regions; geometry and results belong to the view cache."""

from dataclasses import dataclass, field, replace
from functools import cached_property
from typing import Literal
from uuid import uuid4

from equaxis.engine import EngineError, parse, serialize
from equaxis.engine.ast import Assignment, IndexAssignment, NumericResult, SymbolicResult
from equaxis.engine.settings import DisplaySettings
from equaxis.engine.limits import DEFAULT_LIMITS
from equaxis.engine.matrix_display import CellUnits, VectorOrientation, validate_cell_units
from equaxis.math_editor.model import (
    EMPTY, Editable, EditNode, Placeholder, _limit_issue, from_ast, structured_solvers, to_ast, with_solver_layouts,
)

from .settings import MAX_COORDINATE_MM, finite_number, validate_region_id


@dataclass(frozen=True)
class Position:
    x_mm: float = 0.0
    y_mm: float = 0.0

    def __post_init__(self) -> None:
        for name, value in (("x_mm", self.x_mm), ("y_mm", self.y_mm)):
            finite_number(value, name)
            if abs(value) > MAX_COORDINATE_MM:
                raise ValueError(f"{name} exceeds worksheet bounds")


@dataclass(frozen=True, init=False)
class RegionDisplay:
    result_unit: str | None = None
    formatting: DisplaySettings = field(default_factory=DisplaySettings)
    inherit: bool = True
    cell_units: CellUnits = ()
    vector_orientation: VectorOrientation = VectorOrientation.BY_SHAPE

    def __init__(self, result_unit: str | None = None, formatting: DisplaySettings | None = None,
                 inherit: bool | None = None, *, cell_units: CellUnits = (),
                 vector_orientation: VectorOrientation = VectorOrientation.BY_SHAPE):
        object.__setattr__(self,'result_unit',result_unit)
        object.__setattr__(self,'formatting',DisplaySettings() if formatting is None else formatting)
        object.__setattr__(self,'inherit',formatting is None if inherit is None else inherit)
        object.__setattr__(self, 'cell_units', validate_cell_units(cell_units))
        object.__setattr__(self, 'vector_orientation', VectorOrientation(vector_orientation))
        self.__post_init__()

    def __post_init__(self) -> None:
        if self.result_unit is not None and not isinstance(self.result_unit, str):
            raise ValueError("Result unit must be text or None")
        if not isinstance(self.formatting, DisplaySettings):
            raise ValueError("Invalid result formatting settings")
        if type(self.inherit) is not bool:
            raise ValueError('Invalid display inheritance')


def _formula_content(tree: Editable) -> tuple[str, Editable | None]:
    conversion = to_ast(tree)
    if conversion.statement is None:
        return "", tree
    return serialize(conversion.statement), None


@dataclass(frozen=True)
class MathRegion:
    source: str
    position: Position = field(default_factory=Position)
    display: RegionDisplay = field(default_factory=RegionDisplay)
    id: str = field(default_factory=lambda: str(uuid4()))
    kind: Literal["math"] = field(default="math", init=False)
    draft: Editable | None = None
    structured_solvers: tuple[int, ...] = ()
    enabled: bool = True

    def __post_init__(self) -> None:
        if not isinstance(self.source, str):
            raise ValueError("Formula source must be text")
        validate_region_id(self.id)
        if type(self.enabled) is not bool:
            raise ValueError("Invalid calculation state")
        if not isinstance(self.position, Position) or not isinstance(self.display, RegionDisplay):
            raise ValueError("Invalid region settings")
        if self.draft is not None:
            if self.source or not isinstance(self.draft, (EditNode, Placeholder)):
                raise ValueError("A draft replaces the source and must be an editor tree")
            if (issue := _limit_issue(self.draft, DEFAULT_LIMITS)) is not None:
                raise ValueError(issue.message)
            if structured_solvers(self.draft):
                raise ValueError("Представление вызовов хранится отдельно от черновика")
        indices = self.structured_solvers
        if (not isinstance(indices, tuple) or len(indices) > DEFAULT_LIMITS.max_ast_nodes
                or any(type(index) is not int or not 0 <= index < DEFAULT_LIMITS.max_ast_nodes for index in indices)
                or any(left >= right for left, right in zip(indices, indices[1:]))):
            raise ValueError("Ожидаются возрастающие номера структурных вызовов")
        if indices:
            try:
                # Check that every index points to a solver call in this formula.
                _ = self.tree
            except EngineError as error:
                raise ValueError(error.diagnostic.message) from error

    @classmethod
    def from_tree(cls, tree: Editable = EMPTY, **fields) -> "MathRegion":
        indices = structured_solvers(tree)
        plain = with_solver_layouts(tree, ()) if indices else tree
        source, draft = _formula_content(plain)
        return cls(source=source, draft=draft, structured_solvers=indices, **fields)

    def with_tree(self, tree: Editable) -> "MathRegion":
        layout = structured_solvers(tree)
        plain = with_solver_layouts(tree, ()) if layout else tree
        if (layout or self.structured_solvers) and plain == self._plain_tree:
            return replace(self, structured_solvers=layout)
        source, draft = _formula_content(plain)
        return replace(self, source=source, draft=draft, structured_solvers=layout)

    @classmethod
    def from_draft_source(cls, source: str, **fields) -> "MathRegion":
        from equaxis.math_editor.draft_codec import decode_draft

        return cls(source="", draft=decode_draft(source), **fields)

    def draft_source(self) -> str | None:
        from equaxis.math_editor.draft_codec import encode_draft

        return None if self.draft is None else encode_draft(self.draft)

    @cached_property
    def statement(self):
        return parse(self.source)

    @cached_property
    def symbolic_result(self) -> SymbolicResult | None:
        if self.draft is None and "->" in self.source:
            try:
                node = self.statement
                if isinstance(node, SymbolicResult):
                    return node
            except EngineError:
                pass
        return None

    @cached_property
    def mathematical_source(self) -> str:
        return self._mathematical_source(lambda _: self.statement)

    def _mathematical_source(self, parse_source) -> str:
        if self.draft is not None or ':=' not in self.source:
            return self.source
        try:
            node = parse_source(self.source)
            binding = node.expression if isinstance(node, NumericResult) else node
            if isinstance(binding, (Assignment, IndexAssignment)):
                return serialize(binding)
        except EngineError:
            pass
        return self.source

    @cached_property
    def _plain_tree(self) -> Editable:
        if self.draft is not None:
            return self.draft
        # A derived in-memory tree never replaces the source used by future storage.
        return from_ast(self.statement)

    @cached_property
    def tree(self) -> Editable:
        tree = self._plain_tree
        return with_solver_layouts(tree, self.structured_solvers) if self.structured_solvers else tree

    def tree_for_source_layout(self) -> Editable:
        """Prepare display without retaining an editor tree for each unopened formula."""
        if self.draft is not None or self.structured_solvers or "tree" in self.__dict__:
            return self.tree
        statement = self.__dict__.get("statement") or parse(self.source)
        if self.enabled and "mathematical_source" not in self.__dict__:
            self.__dict__["mathematical_source"] = self._mathematical_source(lambda _: statement)
        return from_ast(statement)
