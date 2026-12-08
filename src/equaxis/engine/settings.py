"""Independent settings for numerical evaluation and display."""

from dataclasses import dataclass
from enum import StrEnum
from typing import Literal, TypeAlias


NumberFormat: TypeAlias = Literal["auto", "fixed", "scientific", "engineering", "fraction"]
BUDGET_MULTIPLIERS = (1, 2, 5, 10, 20, 50, 100)
FORMULA_OPERATIONS = 100_000
DOCUMENT_OPERATIONS = 1_000_000


class ComputationMode(StrEnum):
    EXACT = "exact"
    HYBRID = "hybrid"
    FAST = "fast"


@dataclass(frozen=True)
class CalculationSettings:
    precision: int = 15
    max_vector_elements: int = 10000
    mode: ComputationMode = ComputationMode.EXACT
    formula_budget_multiplier: int = 1
    document_budget_multiplier: int = 1

    def __post_init__(self) -> None:
        object.__setattr__(self, "mode", ComputationMode(self.mode))
        if type(self.precision) is not int or self.precision < 1:
            raise ValueError("precision должна быть положительным целым числом")
        if type(self.max_vector_elements) is not int or not 1 <= self.max_vector_elements <= 100000:
            raise ValueError("Длина вектора должна находиться в диапазоне 1–100000")
        for multiplier in self.budget_multipliers:
            if type(multiplier) is not int or multiplier not in BUDGET_MULTIPLIERS:
                raise ValueError("Допустимые множители бюджета: 1, 2, 5, 10, 20, 50, 100")

    @property
    def budget_multipliers(self) -> tuple[int, int]:
        return self.formula_budget_multiplier, self.document_budget_multiplier


@dataclass(frozen=True)
class DisplaySettings:
    decimal_places: int = 6
    trim_zeros: bool = True
    decimal_separator: Literal[".", ","] = "."
    number_format: NumberFormat = "auto"
    compact_complex: bool = False
    unit_mode: Literal['base', 'derived'] = 'derived'
    auto_prefixes: bool = False

    def __post_init__(self) -> None:
        if type(self.decimal_places) is not int or self.decimal_places < 0:
            raise ValueError("decimal_places должна быть неотрицательным целым числом")
        if type(self.trim_zeros) is not bool:
            raise ValueError("trim_zeros должна быть логическим значением")
        if self.decimal_separator not in (".", ","):
            raise ValueError("decimal_separator должна быть точкой или запятой")
        if self.number_format not in ("auto", "fixed", "scientific", "engineering", "fraction"):
            raise ValueError("Неизвестный number_format")
        if type(self.compact_complex) is not bool:
            raise ValueError("compact_complex должна быть логическим значением")
        if self.unit_mode not in ('base', 'derived'):
            raise ValueError('Неизвестный режим представления единиц')
        if type(self.auto_prefixes) is not bool:
            raise ValueError('auto_prefixes должна быть логическим значением')
