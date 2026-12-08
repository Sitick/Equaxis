"""Canonical SI spelling and bounded alternatives built from registry factors."""

from functools import lru_cache
from fractions import Fraction

from .definitions import UnitKind
from .dimensions import TEMPERATURE, Dimension
from .parser import UnitSyntax, UnitSyntaxKind
from .registry import SI_PREFIX_EXPONENTS, SI_REGISTRY, UnitRegistry


_SI_BASE_NAMES = ("m", "kg", "s", "A", "K", "mol", "cd")
_COMMON_PREFIX_POWERS = frozenset((-3, -2, -1, 3))
# Joint changes of base factors cover customary metric expressions such as
# km/h and g/cm³. A profile is used only when both factors occur.
_FACTOR_PROFILES = ((("m", "km"), ("s", "h")), (("m", "cm"), ("kg", "g")))


def _factor(name, power):
    if power == 1:
        return name
    exponent = f"({power})" if power.denominator != 1 else str(power)
    return f"{name}^{exponent}"


def _base_factors(dimension):
    return tuple((name, power) for name, power in zip(_SI_BASE_NAMES, dimension.exponents, strict=True) if power)


def base_unit_source(dimension: Dimension, kind: UnitKind = UnitKind.LINEAR) -> str:
    if kind is UnitKind.ANGLE:
        return "rad"
    if kind is UnitKind.TEMPERATURE_INTERVAL:
        return "delta_K"
    if kind is UnitKind.LINEAR and dimension == TEMPERATURE:
        return "K^1"
    return "*".join(_factor(name, power) for name, power in _base_factors(dimension))


def automatic_unit_source(dimension: Dimension, kind: UnitKind = UnitKind.LINEAR,
                          registry: UnitRegistry = SI_REGISTRY) -> str:
    named = registry.coherent_display_unit(dimension, kind)
    return named.name if named is not None else base_unit_source(dimension, kind)


def unit_factor_key(syntax: UnitSyntax, source: str, registry: UnitRegistry = SI_REGISTRY) -> tuple:
    """Compare unit spellings by their named factors, combining equal powers."""
    factors = {}

    def collect(node, power):
        match node.kind:
            case UnitSyntaxKind.SYMBOL:
                symbol = registry.symbol_for(node.token)
                factors[symbol] = factors.get(symbol, 0) + power
            case UnitSyntaxKind.GROUP:
                collect(node.children[0], power)
            case UnitSyntaxKind.POWER:
                base, exponent = node.children
                literal = "".join(source[exponent.span.start:exponent.span.end].split()).strip("()")
                collect(base, power * Fraction(literal))
            case UnitSyntaxKind.PRODUCT | UnitSyntaxKind.QUOTIENT:
                left, right = node.children
                collect(left, power)
                collect(right, -power if node.kind == UnitSyntaxKind.QUOTIENT else power)

    collect(syntax, Fraction(1))
    return tuple(sorted((symbol, power) for symbol, power in factors.items() if power))


def _quotient(factors, replacements):
    factors = sorted(factors, key=lambda factor: factor[0] != "kg")
    numerator = "*".join(_factor(replacements.get(name, name), power) for name, power in factors if power > 0)
    denominator = [_factor(replacements.get(name, name), -power) for name, power in factors if power < 0]
    if not denominator:
        return numerator
    divisor = denominator[0] if len(denominator) == 1 else f"({'*'.join(denominator)})"
    return f"{numerator or '1'}/{divisor}"


@lru_cache(maxsize=256)
def derived_unit_sources(dimension: Dimension) -> tuple[tuple[str, int | None], ...]:
    """Offer one common prefix at a time and a fixed number of joint substitutions."""
    factors = _base_factors(dimension)
    if not factors or dimension == TEMPERATURE or (len(factors) == 1 and factors[0][1] == 1):
        return ()
    variants = [(_quotient(factors, {}), None)]
    prefix_powers = dict(SI_PREFIX_EXPONENTS)
    prefix_ranks = {}
    for name, _ in factors:
        base = SI_REGISTRY.get_by_id(name)
        for source, symbol, _ in SI_REGISTRY.prefixed_names(base):
            rank = prefix_powers[symbol.removesuffix(base.symbol)]
            if rank in _COMMON_PREFIX_POWERS:
                prefix_ranks[source] = rank
                variants.append((_quotient(factors, {name: source}), rank))
    for profile in _FACTOR_PROFILES:
        if all(any(name == factor for factor, _ in factors) for name, _ in profile):
            variants.append((_quotient(factors, dict(profile)), prefix_ranks[profile[0][1]]))
    return tuple(variants)
