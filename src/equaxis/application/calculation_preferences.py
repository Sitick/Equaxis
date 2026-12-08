"""Validated application defaults for new worksheets."""

import json
from dataclasses import asdict, dataclass

from equaxis.engine.limits import DEFAULT_LIMITS
from equaxis.engine.settings import CalculationSettings
from equaxis.worksheet.order import DEFAULT_ROW_HEIGHT_MM, validate_row_height
from equaxis.worksheet.settings import DEFAULT_DEBOUNCE_MS, validate_debounce_ms


_DEFAULTS_KEY = "application/calculation/defaults"
_LEGACY_DELAY_KEY = "application/calculation/debounce_ms"


@dataclass(frozen=True)
class CalculationPreferences:
    calculation: CalculationSettings = CalculationSettings()
    row_height_mm: float = DEFAULT_ROW_HEIGHT_MM
    debounce_ms: int = DEFAULT_DEBOUNCE_MS

    def __post_init__(self) -> None:
        if not isinstance(self.calculation, CalculationSettings) or self.calculation.precision > DEFAULT_LIMITS.max_precision:
            raise ValueError("Invalid worksheet calculation preferences")
        validate_row_height(self.row_height_mm)
        validate_debounce_ms(self.debounce_ms)


def load_calculation_defaults(store) -> CalculationPreferences:
    raw = store.value(_DEFAULTS_KEY)
    try:
        if raw is None:
            delay = store.value(_LEGACY_DELAY_KEY, DEFAULT_DEBOUNCE_MS)
            if isinstance(delay, str) and len(delay) <= 4 and delay.isdecimal():
                delay = int(delay)
            return CalculationPreferences(debounce_ms=delay)
        if isinstance(raw, str) and len(raw) <= 4096:
            data = json.loads(raw)
            return CalculationPreferences(CalculationSettings(**data["calculation"]), data["row_height_mm"], data["debounce_ms"])
    except (ValueError, KeyError, TypeError, RecursionError):
        pass
    return CalculationPreferences()


def save_calculation_defaults(store, preferences: CalculationPreferences) -> None:
    store.setValue(_DEFAULTS_KEY, json.dumps(asdict(preferences), separators=(",", ":")))
    store.sync()
