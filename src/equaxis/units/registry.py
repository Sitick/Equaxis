"""Read-only unit registry, SI prefixes and initial catalog."""

from collections.abc import Iterable, Iterator, Mapping
from dataclasses import dataclass, field
from fractions import Fraction
from itertools import islice
from types import MappingProxyType

from equaxis.engine.ast import Span
from equaxis.engine.limits import EvaluationBudget, EvaluationLimits, fail_limit

from .definitions import UnitDefinition, UnitKind, check_scale_limit, normalize_unit_name, scale_operation, unit_budget
from .dimensions import (
    AMOUNT, CURRENT, DIMENSIONLESS, LENGTH, LUMINOUS_INTENSITY, MASS, TEMPERATURE, TIME, Dimension,
)


MAX_REGISTRY_UNITS = 512
MAX_REGISTRY_ALIASES = 2048

_PREFIX_EXPONENTS = (
    ("q", -30), ("r", -27), ("y", -24), ("z", -21), ("a", -18), ("f", -15),
    ("p", -12), ("n", -9), ("µ", -6), ("m", -3), ("c", -2), ("d", -1),
    ("da", 1), ("h", 2), ("k", 3), ("M", 6), ("G", 9), ("T", 12),
    ("P", 15), ("E", 18), ("Z", 21), ("Y", 24), ("R", 27), ("Q", 30),
)
_PREFIXES = MappingProxyType({
    **{symbol: (symbol, exponent) for symbol, exponent in _PREFIX_EXPONENTS},
    "μ": ("µ", -6),
    "u": ("µ", -6),
})
SI_PREFIX_EXPONENTS = _PREFIX_EXPONENTS


@dataclass(frozen=True, slots=True, init=False)
class UnitRegistry:
    units: tuple[UnitDefinition, ...]
    _by_id: Mapping[str, UnitDefinition] = field(repr=False, compare=False)
    _by_name: Mapping[str, UnitDefinition] = field(repr=False, compare=False)

    def __init__(self, units: Iterable[UnitDefinition]):
        if not isinstance(units, Iterable):
            fail_limit("invalid_unit_definition", "Реестр требует последовательность определений единиц")
        definitions = tuple(islice(units, MAX_REGISTRY_UNITS + 1))
        if len(definitions) > MAX_REGISTRY_UNITS:
            fail_limit("unit_registry_limit_exceeded", "Реестр содержит слишком много единиц")
        by_id: dict[str, UnitDefinition] = {}
        by_name: dict[str, UnitDefinition] = {}
        alias_count = 0
        for unit in definitions:
            if not isinstance(unit, UnitDefinition) or ":" in unit.identifier:
                fail_limit("invalid_unit_definition", "Реестр требует определения без вычисляемых приставок")
            if unit.identifier in by_id:
                fail_limit("unit_id_conflict", f"Повторяющийся идентификатор единицы: {unit.identifier}")
            by_id[unit.identifier] = unit
            alias_count += len(unit.aliases)
            if alias_count > MAX_REGISTRY_ALIASES:
                fail_limit("unit_registry_limit_exceeded", "Реестр содержит слишком много алиасов")
            for name in dict.fromkeys((unit.name, unit.symbol, *unit.aliases)):
                if name in by_name:
                    fail_limit("unit_alias_conflict", f"Имя или алиас используется несколькими единицами: {name}")
                by_name[name] = unit
        object.__setattr__(self, "units", definitions)
        object.__setattr__(self, "_by_id", MappingProxyType(by_id))
        object.__setattr__(self, "_by_name", MappingProxyType(by_name))

    def get_by_id(self, identifier: str) -> UnitDefinition:
        unit = self._by_id.get(identifier) if isinstance(identifier, str) else None
        if unit is None:
            fail_limit("unknown_unit", "Неизвестный идентификатор единицы")
        return unit

    def for_dimension(self, dimension: Dimension) -> tuple[UnitDefinition, ...]:
        return tuple(unit for unit in self.units if unit.dimension == dimension)

    def coherent_display_unit(self, dimension: Dimension, kind: UnitKind) -> UnitDefinition | None:
        """A display convention, not identification of a physical quantity from dimensions."""
        if kind is not UnitKind.LINEAR:
            return None
        return next((unit for unit in self.units if unit.kind is kind
                     and unit.dimension == dimension and unit.is_coherent), None)

    def engineering_display_unit(self, unit: UnitDefinition, exponent: int, *, budget=None) -> UnitDefinition:
        if not unit.allow_prefixes:
            return unit
        options = {0: unit.name}
        for prefix, power in _PREFIX_EXPONENTS:
            if power % 3:
                continue
            name = ('u' if prefix == 'µ' else prefix) + unit.name
            if name not in self._by_name and self.symbol_for(name) == prefix + unit.symbol:
                options[power] = name
        power = min(options, key=lambda p: (abs(p-exponent), abs(p), p))
        return unit if power == 0 else self.resolve(options[power], budget=budget)

    def check_new_name(self, name: str, span: Span | None = None) -> None:
        normalized = normalize_unit_name(name)
        if normalized is None:
            fail_limit("invalid_unit_name", "Некорректное имя пользовательской единицы", span)
        if normalized in self._by_id or normalized in self._by_name or any(
            (base := self._by_name.get(suffix)) is not None and base.allow_prefixes
            for _, suffix in self._prefix_splits(normalized)
        ):
            fail_limit("unit_name_conflict", f"Имя единицы уже используется: {name}", span)
        if len(self.units) >= MAX_REGISTRY_UNITS:
            fail_limit("unit_registry_limit_exceeded", "Реестр содержит слишком много единиц", span)

    def extended(self, unit: UnitDefinition) -> "UnitRegistry":
        self.check_new_name(unit.name)
        return UnitRegistry((*self.units, unit))

    def _prefix_splits(self, name: str) -> Iterator[tuple[tuple[str, int], str]]:
        for size in (1, 2):
            prefix = _PREFIXES.get(name[:size])
            if prefix is not None and len(name) > size:
                yield prefix, name[size:]

    def symbol_for(self, name: str) -> str:
        """Return the display spelling without evaluating a scale or resolving unknown names."""
        normalized = normalize_unit_name(name)
        exact = self._by_name.get(normalized)
        if exact is not None:
            return exact.symbol
        if normalized is None:
            return name
        matches = [
            prefix + base.symbol
            for (prefix, _), suffix in self._prefix_splits(normalized)
            if (base := self._by_name.get(suffix)) is not None and base.allow_prefixes
        ]
        return matches[0] if len(matches) == 1 else name

    def prefixed_names(self, unit: UnitDefinition) -> Iterator[tuple[str, str, tuple[str, ...]]]:
        """Names and aliases for browsing permitted prefixes without scale arithmetic."""
        if not unit.allow_prefixes:
            return
        for prefix, _ in _PREFIX_EXPONENTS:
            spelling = "u" if prefix == "µ" else prefix
            name = spelling + unit.name
            if name in self._by_name:
                continue
            symbol = prefix + unit.symbol
            if self.symbol_for(name) != symbol:
                continue
            accepted_prefixes = ("u", "µ", "μ") if prefix == "µ" else (prefix,)
            aliases = tuple(head + tail for head in accepted_prefixes for tail in (unit.name, unit.symbol, *unit.aliases))
            yield name, symbol, aliases

    def _lookup(self, name: str, span: Span | None) -> tuple[UnitDefinition, tuple[str, int] | None]:
        normalized = normalize_unit_name(name)
        if normalized is None:
            fail_limit("invalid_unit_name", "Некорректное имя единицы", span)
        exact = self._by_name.get(normalized)
        if exact is not None:
            return exact, None

        matches = []
        invalid_prefix = False
        for prefix, suffix in self._prefix_splits(normalized):
            base = self._by_name.get(suffix)
            if base is not None and base.allow_prefixes:
                matches.append((base, prefix))
            elif base is not None or any(
                (inner := self._by_name.get(tail)) is not None and inner.allow_prefixes
                for _, tail in self._prefix_splits(suffix)
            ):
                invalid_prefix = True
        if len(matches) > 1:
            fail_limit("ambiguous_unit", f"Неоднозначное сочетание приставки и единицы: {normalized}", span)
        if not matches:
            if invalid_prefix:
                fail_limit("invalid_unit_prefix", f"Приставка недопустима для единицы: {normalized}", span)
            fail_limit("unknown_unit", f"Неизвестная единица: {normalized}", span)

        return matches[0]

    def describe(self, name: str, span: Span | None = None) -> UnitDefinition:
        """Find the definition that supplies a name's dimension and kind."""
        definition, _ = self._lookup(name, span)
        return definition

    def resolve(
        self, name: str, *, limits: EvaluationLimits | None = None, budget: EvaluationBudget | None = None,
        span: Span | None = None,
    ) -> UnitDefinition:
        policy = unit_budget(limits, budget)
        base, prefix_data = self._lookup(name, span)
        if prefix_data is None:
            check_scale_limit(base.scale, policy.limits, span)
            if base.has_offset:
                check_scale_limit(base.offset, policy.limits, span)
            return base

        from sympy import Integer

        prefix, exponent = prefix_data
        factor = Integer(10) ** exponent
        scale = scale_operation("*", factor, base.scale, policy, span)
        interval_name = prefix + base.interval_name if base.interval_name else None
        return UnitDefinition(
            f"{base.identifier}:{prefix}", prefix + base.name, prefix + base.symbol,
            base.dimension, scale, kind=base.kind, source=base.source, interval_name=interval_name,
        )


def _builtin(
    name: str, dimension: Dimension, scale: int | Fraction = 1, *,
    symbol: str | None = None, aliases: tuple[str, ...] = (), prefixes: bool = True,
    source: str = "BIPM SI Brochure",
) -> UnitDefinition:
    return UnitDefinition(name, name, symbol or name, dimension, scale, allow_prefixes=prefixes, aliases=aliases,
                          source=source, si_coherent=bool(scale == 1 and source == 'BIPM SI Brochure'))


_AREA = LENGTH**2
_VOLUME = LENGTH**3
_FREQUENCY = TIME.inverse()
_FORCE = MASS * LENGTH / TIME**2
_PRESSURE = _FORCE / _AREA
_ENERGY = _FORCE * LENGTH
_POWER = _ENERGY / TIME
_CHARGE = CURRENT * TIME
_VOLTAGE = _POWER / CURRENT
_RESISTANCE = _VOLTAGE / CURRENT
_FLUX = _VOLTAGE * TIME
_DOSE = _ENERGY / MASS

SI_REGISTRY = UnitRegistry((
    _builtin("m", LENGTH),
    _builtin("kg", MASS, prefixes=False),
    _builtin("s", TIME),
    _builtin("A", CURRENT),
    UnitDefinition("K", "K", "K", TEMPERATURE, kind=UnitKind.ABSOLUTE_TEMPERATURE,
                   allow_prefixes=True, interval_name="delta_K", source="BIPM SI Brochure"),
    _builtin("mol", AMOUNT),
    _builtin("cd", LUMINOUS_INTENSITY),
    _builtin("g", MASS, Fraction(1, 1000)),
    _builtin("t", MASS, 1000),
    _builtin("Hz", _FREQUENCY),
    _builtin("N", _FORCE),
    _builtin("Pa", _PRESSURE),
    _builtin("J", _ENERGY),
    _builtin("W", _POWER),
    _builtin("C", _CHARGE),
    _builtin("V", _VOLTAGE),
    _builtin("ohm", _RESISTANCE, symbol="Ω"),
    _builtin("S", _RESISTANCE.inverse()),
    _builtin("F", _CHARGE / _VOLTAGE),
    _builtin("H", _FLUX / CURRENT),
    _builtin("Wb", _FLUX),
    _builtin("T", _FLUX / _AREA),
    _builtin("lm", LUMINOUS_INTENSITY),
    _builtin("lx", LUMINOUS_INTENSITY / _AREA),
    _builtin("Bq", _FREQUENCY),
    _builtin("Gy", _DOSE),
    _builtin("Sv", _DOSE),
    _builtin("kat", AMOUNT / TIME),
    _builtin("L", _VOLUME, Fraction(1, 1000), aliases=("l",)),
    _builtin("min", TIME, 60, prefixes=False),
    _builtin("h", TIME, 3600, prefixes=False),
    _builtin("day", TIME, 86400, symbol="d", prefixes=False),
    _builtin("inch", LENGTH, Fraction(127, 5000), symbol="in", prefixes=False, source="NIST SP 811"),
    _builtin("ft", LENGTH, Fraction(381, 1250), prefixes=False, source="NIST SP 811"),
    _builtin("ha", _AREA, 10000, prefixes=False),
    _builtin("bar", _PRESSURE, 100000, source="NIST SP 811"),
    _builtin("atm", _PRESSURE, 101325, prefixes=False, source="CGPM 1954, Resolution 4"),
    _builtin("eV", _ENERGY, Fraction(1602176634, 10**28)),
    _builtin("Wh", _ENERGY, 3600, source="BIPM SI Brochure, W·h"),
    _builtin("Ah", _CHARGE, 3600, source="BIPM SI Brochure, A·h"),
    UnitDefinition("degC", "degC", "°C", TEMPERATURE, offset=Fraction("273.15"),
                   kind=UnitKind.ABSOLUTE_TEMPERATURE, interval_name="delta_degC", source="BIPM SI Brochure"),
    UnitDefinition("degF", "degF", "°F", TEMPERATURE, Fraction(5, 9), Fraction(45967, 180),
                   kind=UnitKind.ABSOLUTE_TEMPERATURE, interval_name="delta_degF", source="NIST SP 811"),
    UnitDefinition("delta_K", "delta_K", "ΔK", TEMPERATURE, kind=UnitKind.TEMPERATURE_INTERVAL,
                   allow_prefixes=True, source="BIPM SI Brochure"),
    UnitDefinition("delta_degC", "delta_degC", "Δ°C", TEMPERATURE, kind=UnitKind.TEMPERATURE_INTERVAL,
                   source="BIPM SI Brochure"),
    UnitDefinition("delta_degF", "delta_degF", "Δ°F", TEMPERATURE, Fraction(5, 9),
                   kind=UnitKind.TEMPERATURE_INTERVAL, source="NIST SP 811"),
    UnitDefinition("rad", "rad", "rad", DIMENSIONLESS, kind=UnitKind.ANGLE,
                   allow_prefixes=True, source="BIPM SI Brochure"),
    UnitDefinition("deg", "deg", "°", DIMENSIONLESS, Fraction(1, 180), kind=UnitKind.ANGLE,
                   source="BIPM SI Brochure", scale_times_pi=True),
    UnitDefinition("rev", "rev", "rev", DIMENSIONLESS, 2, kind=UnitKind.ANGLE,
                   source="1 rev = 360 deg", scale_times_pi=True),
    UnitDefinition("arcmin", "arcmin", "′", DIMENSIONLESS, Fraction(1, 10800), kind=UnitKind.ANGLE,
                   source="BIPM SI Brochure", scale_times_pi=True),
    UnitDefinition("arcsec", "arcsec", "″", DIMENSIONLESS, Fraction(1, 648000), kind=UnitKind.ANGLE,
                   source="BIPM SI Brochure", scale_times_pi=True),
))
