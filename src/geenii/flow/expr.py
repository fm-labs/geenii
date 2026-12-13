"""
Conditions for `when:` (and other places that need a yes/no from the run state).

A small, safe expression language. It is parsed with Python's `ast` module, but
never evaluated with `eval`: only the node types below are allowed, and they
are interpreted here.

    when: ${build.rc} == 0
    when: ${confirm} and ${check.data.count} > 3
    when: not ${vars.dry_run}
    when: ${vars.env} in ["staging", "prod"]
    when: ${ask.answer} == "yes" or ${vars.force}
    when: false

- `${...}` references resolve like in step configs.
- Literals: numbers, strings ('...' or "..."), true/false/null (also True/False/None), lists.
- Operators: `and`, `or`, `not`, `==`, `!=`, `<`, `<=`, `>`, `>=`, `in`, `not in`,
  unary `-`, parentheses. Comparisons can be chained (`0 < ${x} <= 10`).
- A single reference (`${step.ok}`) or literal is tested for truthiness.
- Comparing values of different types with `<` etc. is an error, not false.
"""

import ast
import operator
import re
from collections.abc import Callable
from typing import Any

from geenii.flow.errors import FlowError

_REF = re.compile(r"\$\{([^}]+)\}")
_NAMES = {"true": True, "false": False, "null": None, "True": True, "False": False, "None": None}
_COMPARE = {
    ast.Eq: operator.eq,
    ast.NotEq: operator.ne,
    ast.Lt: operator.lt,
    ast.LtE: operator.le,
    ast.Gt: operator.gt,
    ast.GtE: operator.ge,
    ast.In: lambda a, b: a in b,
    ast.NotIn: lambda a, b: a not in b,
}


class ExpressionError(FlowError):
    pass


def evaluate(expression: Any, lookup: Callable[[str], Any]) -> Any:
    """Evaluate a condition; lookup resolves a reference ("step.field") to its value"""
    if not isinstance(expression, str):
        return expression
    refs: dict[str, str] = {}

    def placeholder(m: re.Match) -> str:
        name = f"__ref{len(refs)}"
        refs[name] = m.group(1)
        return name

    source = _REF.sub(placeholder, expression.strip())
    if not source:
        raise ExpressionError("Empty condition")
    try:
        tree = ast.parse(source, mode="eval")
    except SyntaxError as e:
        raise ExpressionError(f"Invalid condition {expression!r}: {e.msg}") from None
    values: dict[str, Any] = {}

    def value_of(name: str) -> Any:
        if name not in values:
            values[name] = lookup(refs[name])
        return values[name]

    return _eval(tree.body, value_of, refs, expression)


def is_true(expression: Any, lookup: Callable[[str], Any]) -> bool:
    return bool(evaluate(expression, lookup))


def check(expression: Any) -> None:
    """Raise ExpressionError if the condition can't be parsed or uses something that isn't allowed"""
    if not isinstance(expression, str):
        return
    source = _REF.sub(lambda m: "__ref", expression.strip())
    try:
        tree = ast.parse(source, mode="eval")
    except SyntaxError as e:
        raise ExpressionError(f"Invalid condition {expression!r}: {e.msg}") from None
    _check_nodes(tree.body, expression)


def _check_nodes(node: ast.AST, expression: str) -> None:
    allowed = (
        ast.BoolOp,
        ast.And,
        ast.Or,
        ast.UnaryOp,
        ast.Not,
        ast.USub,
        ast.Compare,
        ast.Constant,
        ast.Name,
        ast.Load,
        ast.List,
        ast.Tuple,
        *_COMPARE,
    )
    for n in ast.walk(node):
        if not isinstance(n, allowed):
            raise ExpressionError(f"Invalid condition {expression!r}: {type(n).__name__} is not allowed")
        if isinstance(n, ast.Name) and n.id not in _NAMES and not n.id.startswith("__ref"):
            raise ExpressionError(
                f"Invalid condition {expression!r}: unknown name '{n.id}' (use ${{...}} for references, quotes for strings)"
            )


def _eval(node: ast.AST, value_of: Callable[[str], Any], refs: dict[str, str], expression: str) -> Any:
    def ev(n: ast.AST) -> Any:
        if isinstance(n, ast.Constant):
            return n.value
        if isinstance(n, ast.Name):
            if n.id in refs:
                return value_of(n.id)
            if n.id in _NAMES:
                return _NAMES[n.id]
            raise ExpressionError(
                f"Invalid condition {expression!r}: unknown name '{n.id}' (use ${{...}} for references, quotes for strings)"
            )
        if isinstance(n, ast.BoolOp):
            if isinstance(n.op, ast.And):
                result: Any = True
                for v in n.values:
                    result = ev(v)
                    if not result:
                        return result
                return result
            result = False
            for v in n.values:
                result = ev(v)
                if result:
                    return result
            return result
        if isinstance(n, ast.UnaryOp):
            if isinstance(n.op, ast.Not):
                return not ev(n.operand)
            if isinstance(n.op, ast.USub):
                v = ev(n.operand)
                if isinstance(v, bool) or not isinstance(v, (int, float)):
                    raise ExpressionError(f"Invalid condition {expression!r}: '-' needs a number")
                return -v
        if isinstance(n, ast.Compare):
            left = ev(n.left)
            for op, right_node in zip(n.ops, n.comparators, strict=True):
                fn = _COMPARE.get(type(op))
                if fn is None:
                    break
                right = ev(right_node)
                try:
                    ok = fn(left, right)
                except TypeError as e:
                    raise ExpressionError(f"Condition {expression!r}: {e}") from None
                if not ok:
                    return False
                left = right
            else:
                return True
        if isinstance(n, (ast.List, ast.Tuple)):
            return [ev(e) for e in n.elts]
        raise ExpressionError(f"Invalid condition {expression!r}: {type(n).__name__} is not allowed")

    return ev(node)
