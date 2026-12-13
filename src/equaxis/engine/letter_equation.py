"""Exact roots for equations with literal parameters, subject to domain checks."""

import sympy as sp
from sympy.polys.polyerrors import BasePolynomialError

from .equation import EquationConstraint, NONNEGATIVE, NONZERO, _empty, _infinite_solutions
from .limits import fail_limit
from .symbolic_transformations import check_symbolic_size, preflight_symbolic_operation


def _unavailable(span):
    fail_limit("solve_symbolic_unavailable",
               "solve: буквенный режим требует линейное или квадратное уравнение либо квадратную линейную систему",
               span)


def solve_parameter_equations(equations, variables, domain, budget, span, *, system):
    constraints = [guard for equation in equations for guard in equation.constraints]

    def checked(expression):
        check_symbolic_size(expression, budget.limits, span)
        return expression

    def require(expression, allowed):
        member = allowed.contains(expression)
        if member is sp.S.false:
            _empty(span)
        if member is not sp.S.true:
            constraints.append(EquationConstraint(checked(expression), allowed, span))

    def simplified(expression):
        preflight_symbolic_operation(checked(expression), budget, span, rational=True)
        return checked(sp.factor_terms(expression))

    size = len(variables)
    if system and (size != len(equations) or size > 6):
        _unavailable(span)
    polynomials = []
    try:
        for equation in equations:
            expression = checked(equation.left - equation.right)
            preflight_symbolic_operation(expression, budget, span, rational=True)
            numerator, denominator = map(checked, sp.fraction(sp.together(expression)))
            require(denominator, NONZERO)
            polynomial = sp.Poly(numerator, *variables)
            if domain is sp.S.Reals and any(coefficient.is_real is not True for coefficient in polynomial.coeffs()):
                _unavailable(span)
            polynomials.append(polynomial)
    except BasePolynomialError:
        _unavailable(span)
    if system:
        if any(polynomial.total_degree() > 1 for polynomial in polynomials):
            _unavailable(span)
        budget.consume(span, (size + 1) * size**4)
        matrix = sp.Matrix([[poly.coeff_monomial(var) for var in variables] for poly in polynomials])
        rhs = sp.Matrix([-poly.coeff_monomial(1) for poly in polynomials])
        determinant = checked(matrix.det(method="berkowitz"))
        if determinant.is_zero is True:
            _unavailable(span)
        require(determinant, NONZERO)
        roots = []
        for index in range(size):
            replaced = matrix.copy()
            replaced[:, index] = rhs
            roots.append(simplified(replaced.det(method="berkowitz") / determinant))
        solutions = (tuple(roots),)
    else:
        polynomial, = polynomials
        degree = polynomial.degree()
        if polynomial.is_zero:
            _infinite_solutions(span)
        if degree == 0:
            if polynomial.LC().is_zero is False:
                _empty(span)
            _unavailable(span)
        if degree not in (1, 2):
            _unavailable(span)
        leading, *tail = polynomial.all_coeffs()
        require(leading, NONZERO)
        if degree == 1:
            solutions = ((simplified(-tail[0] / leading),),)
        else:
            linear, constant = tail
            discriminant = checked(linear**2 - 4 * leading * constant)
            if domain is sp.S.Reals:
                require(discriminant, NONNEGATIVE)
            radical = sp.sqrt(discriminant)
            solutions = tuple(dict.fromkeys((simplified((-linear + term) / (2 * leading)),)
                                            for term in (-radical, radical)))

    # Keep guards after eliminating the unknowns, including guards canceled by SymPy.
    accepted = []
    for candidate in solutions:
        substitutions = dict(zip(variables, candidate, strict=True))
        unresolved = set()
        for guard in constraints:
            budget.consume(span)
            expression = guard.expression
            if expression.free_symbols.intersection(variables):
                preflight_symbolic_operation(expression, budget, span, rational=True)
                expression = checked(expression.xreplace(substitutions))
            if guard.allowed == NONZERO:
                if expression.could_extract_minus_sign():
                    expression = -expression
            member = guard.allowed.contains(expression)
            if member is sp.S.false:
                break
            if member is not sp.S.true:
                unresolved.add((checked(expression), guard.allowed))
        else:
            accepted.append((candidate, unresolved))
    if not accepted:
        _empty(span)
    # A single generic solution set cannot represent branches valid on different domains.
    if any(guards != accepted[0][1] for _, guards in accepted[1:]):
        _unavailable(span)
    return tuple(candidate for candidate, _ in accepted)
