"""Searchable presentation of the existing unit registry."""

from dataclasses import dataclass, replace
from fractions import Fraction
from functools import lru_cache
from unicodedata import normalize

from sympy import Rational

from equaxis.engine.ast import AttachUnit
from equaxis.engine.diagnostics import EngineError
from equaxis.engine.isolated import CatalogUnit, IsolatedResult
from equaxis.engine.presentation import UnitPresentation
from equaxis.engine.presentation_text import unit_text
from equaxis.units.definitions import UnitDefinition, UnitKind
from equaxis.units.dimensions import LENGTH, TIME, Dimension
from equaxis.units.display import base_unit_source, derived_unit_sources, unit_factor_key
from equaxis.units.parser import UnitSyntaxKind, parse_unit, parse_unit_syntax
from equaxis.units.registry import SI_REGISTRY, SI_PREFIX_EXPONENTS, UnitRegistry


_GROUPS = (
    ("Длина", "m=метр inch=дюйм ft=фут"),
    ("Площадь и объём", "L=литр ha=гектар"),
    ("Масса", "kg=килограмм g=грамм t=тонна"),
    ("Время", "s=секунда min=минута h=час day=сутки Hz=герц"),
    ("Механика", "N=ньютон"),
    ("Давление", "Pa=паскаль bar=бар atm=атмосфера"),
    ("Энергия", "J=джоуль eV=электронвольт Wh=ватт-час"),
    ("Мощность", "W=ватт"),
    ("Напряжение", "V=вольт"),
    ("Электрический ток", "A=ампер"),
    ("Электрический заряд", "C=кулон Ah=ампер-час"),
    ("Сопротивление и проводимость", "ohm=ом S=сименс"),
    ("Ёмкость", "F=фарад"),
    ("Индуктивность", "H=генри"),
    ("Магнитные величины", "Wb=вебер T=тесла"),
    ("Температуры", "K=кельвин degC=градус_Цельсия degF=градус_Фаренгейта"),
    ("Температурные интервалы", "delta_K=интервал_Кельвина delta_degC=интервал_Цельсия delta_degF=интервал_Фаренгейта"),
    ("Углы", "rad=радиан deg=градус rev=оборот arcmin=угловая_минута arcsec=угловая_секунда"),
    ("Свет", "cd=кандела lm=люмен lx=люкс"),
    ("Вещество", "mol=моль kat=катал"),
    ("Излучение", "Bq=беккерель Gy=грэй Sv=зиверт"),
)
_METADATA = {
    identifier: (group, title.replace("_", " "))
    for group, pairs in _GROUPS for identifier, title in (pair.split("=") for pair in pairs.split())
}
KIND_LABELS = {
    UnitKind.LINEAR: "линейная", UnitKind.ABSOLUTE_TEMPERATURE: "абсолютная температура",
    UnitKind.TEMPERATURE_INTERVAL: "температурный интервал", UnitKind.ANGLE: "угол",
}
_PREFIX_RU = dict(zip((power for _, power in SI_PREFIX_EXPONENTS),
    ('квекто','ронто','иокто','зепто','атто','фемто','пико','нано','микро','милли','санти','деци',
     'дека','гекто','кило','мега','гига','тера','пета','экса','зетта','иотта','ронна','кветта'),strict=True))
_PREFIX_POWER = {('u' if prefix == 'µ' else prefix): power for prefix,power in SI_PREFIX_EXPONENTS}
_LENGTH_POWERS = {LENGTH**2: "квадратный", LENGTH**3: "кубический"}
_METRE_LETTERS = str.maketrans("mcdk", "мсдк")


def normalized_query(query: str) -> str:
    return normalize("NFC", query)


@dataclass(frozen=True)
class CatalogEntry:
    identifier: str
    symbol: str
    title: str
    category: str
    aliases: tuple[str, ...] = ()
    dimension: Dimension | None = None
    kind: UnitKind | None = None
    prefixed: bool = False
    description: str = ""
    prefix_rank: int = 0
    base_identifier: str = ''
    current: bool = False

    @property
    def spellings(self) -> tuple[str, ...]:
        return (self.identifier, self.symbol, *self.aliases)

    def matches(self, query: str) -> bool:
        query = normalized_query(query)
        return any(query in symbol for symbol in self.spellings) or (
            query.casefold() in self.title.casefold()
        )

    def completes(self, prefix: str) -> bool:
        return any(symbol.startswith(prefix) for symbol in self.spellings)


@lru_cache(maxsize=1)
def _builtins() -> tuple[CatalogEntry, ...]:
    entries = []
    for unit in SI_REGISTRY.units:
        category, title = _METADATA.get(unit.name, ("Другие единицы", unit.name))
        entries.append(CatalogEntry(
            unit.name, unit.symbol, title, category, unit.aliases, unit.dimension, unit.kind, base_identifier=unit.name,
        ))
        entries.extend(CatalogEntry(
            identifier, symbol,
            (_PREFIX_RU[_PREFIX_POWER[identifier.removesuffix(unit.name)]] + title
             if unit.name != 'delta_K' else _PREFIX_RU[_PREFIX_POWER[identifier.removesuffix(unit.name)]]+'кельвин (интервал)'),
            category, aliases, unit.dimension, unit.kind, prefixed=True,
            prefix_rank=_PREFIX_POWER[identifier.removesuffix(unit.name)], base_identifier=unit.name,
        ) for identifier, symbol, aliases in SI_REGISTRY.prefixed_names(unit))
    return tuple(entries)


@lru_cache(maxsize=32)
def catalog_registry(custom: tuple[CatalogUnit, ...], *, for_range: bool = False) -> UnitRegistry:
    if not custom:
        return SI_REGISTRY
    # Compatibility only needs the confirmed dimensions and kinds. When
    # converting a plot range use the published scales as before; the worker
    # resolves actual result conversions in its original exact registry.
    units = (UnitDefinition(entry.name, entry.name, entry.name, entry.dimension,
                            Rational(str(entry.scale)) if for_range else 1, kind=entry.kind)
             for entry in custom if not for_range or entry.scale is not None)
    return UnitRegistry((*SI_REGISTRY.units, *units))


def _compound_entry(source, unit, syntax, *, base="", rank=None):
    tree = UnitPresentation.from_syntax(syntax)
    symbol = unit_text(tree)
    title = "Составная единица"
    category = "Составные единицы"
    aliases = ()
    adjective = _LENGTH_POWERS.get(unit.dimension)
    if adjective and syntax.kind == UnitSyntaxKind.POWER and syntax.children[0].kind == UnitSyntaxKind.SYMBOL:
        atom = syntax.children[0].token
        if atom in ("mm", "cm", "dm", "m", "km"):
            localized = atom.translate(_METRE_LETTERS)
            aliases = (symbol, source.replace(atom, localized, 1))
            symbol = symbol.replace(atom, localized, 1)
            title = f"{adjective} {(_PREFIX_RU[rank] if rank is not None else '')}метр"
            category = "Площадь и объём"
    elif unit.dimension == LENGTH / TIME:
        category = "Скорость"
    return CatalogEntry(source, symbol, title, category, aliases, unit.dimension, unit.kind,
                        prefixed=rank is not None, prefix_rank=rank or 0, base_identifier=base)


@lru_cache(maxsize=256)
def _derived_entries(dimension: Dimension) -> tuple[CatalogEntry, ...]:
    sources = derived_unit_sources(dimension)
    if not sources:
        return ()
    entries = []
    for source, rank in sources:
        try:
            unit = parse_unit(source, registry=SI_REGISTRY)
        except EngineError:
            continue
        entries.append(_compound_entry(source, unit, parse_unit_syntax(source), base=sources[0][0], rank=rank))
    return tuple(entries)


def unit_catalog(
    custom: tuple[CatalogUnit, ...] = (), *, dimension: Dimension | None = None, kind: UnitKind | None = None,
    current: str = "", preferred: tuple[str | None, ...] = (), favorites: tuple[str, ...] = (),
) -> tuple[CatalogEntry, ...]:
    named = (*_builtins(), *(CatalogEntry(
        unit.name, unit.name, unit.name, "Пользовательские единицы", dimension=unit.dimension, kind=unit.kind,
    ) for unit in custom))
    if dimension is None:
        browse_dimensions = (*_LENGTH_POWERS, LENGTH / TIME)
        entries = (*named, *(entry for item in browse_dimensions for entry in _derived_entries(item)))
        return tuple(entry for entry in entries if kind is None or entry.kind is kind)
    if kind is None:
        kind = UnitKind.LINEAR
    registry = catalog_registry(custom)
    entries = {((entry.symbol, Fraction(1)),): entry
               for entry in named if entry.dimension == dimension and entry.kind is kind}
    if kind is UnitKind.LINEAR:
        for entry in _derived_entries(dimension):
            entries[unit_factor_key(parse_unit_syntax(entry.identifier), entry.identifier, registry)] = entry

    active_key = None
    for source in dict.fromkeys((base_unit_source(dimension, kind), *preferred, *favorites, current)):
        if not source:
            continue
        try:
            unit = parse_unit(source, registry=registry)
        except EngineError:
            continue
        if (unit.dimension, unit.kind) != (dimension, kind):
            continue
        syntax = parse_unit_syntax(source)
        key = unit_factor_key(syntax, source, registry)
        entry = entries.get(key)
        if entry is None:
            entry = _compound_entry(source, unit, syntax)
        active = source == current
        if source != entry.identifier:
            entry = replace(entry, aliases=(*entry.aliases, entry.identifier if active else source))
        if active:
            entry = replace(entry, identifier=source, current=True)
            active_key = key
        entries[key] = entry
    active = (entries.pop(active_key),) if active_key is not None else ()
    return (*active, *entries.values())


def unit_completions(prefix: str, entries: tuple[CatalogEntry, ...]) -> tuple[CatalogEntry, ...]:
    prefix = normalized_query(prefix)
    candidates = [entry for entry in entries if "/" not in entry.identifier and "^" not in entry.identifier
                  and entry.completes(prefix)]
    candidates.sort(key=lambda entry: (prefix not in entry.spellings, not entry.identifier.startswith(prefix),
                                       len(entry.identifier), entry.identifier))
    return tuple(candidates[:12])


def result_unit_source(result: IsolatedResult) -> str:
    if result.matrix_default_unit is not None:
        return result.matrix_default_unit
    if result.quantity is not None:
        unit = result.quantity.unit
    elif result.quantity_matrix is not None:
        unit = result.quantity_matrix.common_unit
    elif result.vector_preview is not None:
        unit = result.vector_preview.unit
    elif result.symbolic is not None and isinstance(result.symbolic.expression, AttachUnit):
        return result.symbolic.expression.unit.source
    else:
        unit = None
    return unit.source if unit is not None else ""


def result_unit_kind(result: IsolatedResult, custom: tuple[CatalogUnit, ...]) -> UnitKind:
    if result.quantity is not None:
        return result.quantity.kind
    if (result.symbolic is not None or result.matrix_default_unit is not None) and (source := result_unit_source(result)):
        try:
            return parse_unit(source, registry=catalog_registry(custom)).kind
        except EngineError:
            pass
    return UnitKind.LINEAR

