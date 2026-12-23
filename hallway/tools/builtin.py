"""Two tools that every small language model needs.

It does not know what day it is, and it is bad at arithmetic.
"""

from __future__ import annotations

import time
from typing import Annotated

from ..errors import ToolError
from ..kit.hints import Field
from .tool import tool

TYPE_CHECKING = False
if TYPE_CHECKING:
    import ast
    from collections.abc import Callable
    from typing import Any

#: Larger numbers take long to calculate and tell nobody anything.
_MAX_BITS = 20_000


@tool(read_only=True, open_world=False)
def now() -> str:
    """Tells the current date, weekday, local time and time zone."""
    moment = time.localtime()
    hours, minutes = divmod(abs(moment.tm_gmtoff) // 60, 60)
    sign = "-" if moment.tm_gmtoff < 0 else "+"
    clock = time.strftime("%A, %Y-%m-%d, %H:%M", moment)
    return f"{clock} ({moment.tm_zone}, UTC{sign}{hours:02}:{minutes:02})"


@tool(read_only=True, open_world=False)
def calculate(
    expression: Annotated[str, Field('For example "(12.5 + 3) * 2", "sqrt(2)" or "15% of 80"')],
) -> str:
    """Calculates exactly. Use it for all arithmetic."""
    import ast

    if len(expression) > 500:
        raise ToolError("The expression is too long. Split the calculation into steps.")
    try:
        tree = ast.parse(_in_python(expression), mode="eval")
        return _format(_value(tree.body))
    except SyntaxError:
        raise ToolError(f"This is not an arithmetic expression: {expression}") from None
    except ZeroDivisionError:
        raise ToolError("Division by zero.") from None
    except OverflowError:
        raise ToolError("The result is too large.") from None
    except (ValueError, TypeError) as exc:
        raise ToolError(f"That cannot be calculated: {exc}") from None
    except (RecursionError, MemoryError):
        raise ToolError("The expression is nested too deeply.") from None


def _in_python(expression: str) -> str:
    """Translate the usual ways to write arithmetic."""
    import re

    text = expression.strip().rstrip("=").strip()
    for sign, operator in (("×", "*"), ("·", "*"), ("÷", "/"), ("−", "-"), ("^", "**")):
        text = text.replace(sign, operator)
    if re.search(r"[\d)]\s*[-+]\s*[\d.]+\s*%(?!\s*(of\b|[\d.(]))", text):
        raise ToolError(
            f'"{expression}" can mean two things. For example, write "200 * 1.15" to add 15% of '
            '200, or "200 + 0.15" to add 0.15.'
        )
    text = re.sub(r"%\s*of\b", "/100*", text)
    # A percent sign before a number or a bracket means the remainder.
    text = re.sub(r"([\d.]+)\s*%(?!\s*[\d.(a-z])", r"(\1/100)", text)
    if re.search(r"[A-Za-z]", text) is None:
        text = re.sub(r"(?<![\d.])(\d{1,3})((?:,\d{3})+)(?![\d,])", _without_commas, text)
    return text


def _without_commas(match: Any) -> str:
    return str(match[0]).replace(",", "")


def _format(value: Any) -> str:
    if isinstance(value, complex):
        raise ToolError("The result is not a real number.")
    if isinstance(value, float):
        if value - value != 0:  # infinity
            raise OverflowError
        return f"{value:.12g}"
    return str(value)


def _value(node: ast.AST) -> Any:
    """Evaluate the few kinds of nodes that make up arithmetic."""
    import ast

    if isinstance(node, ast.Constant) and type(node.value) in (int, float):
        return node.value
    if isinstance(node, ast.BinOp):
        return _binary(type(node.op).__name__, _value(node.left), _value(node.right))
    if isinstance(node, ast.UnaryOp) and isinstance(node.op, (ast.UAdd, ast.USub)):
        value = _value(node.operand)
        return -value if isinstance(node.op, ast.USub) else value
    names = _names()
    if isinstance(node, ast.Name):
        if isinstance(names.get(node.id), float):
            return names[node.id]
        raise ToolError(f'"{node.id}" is unknown. {_known(names)}')
    if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and not node.keywords:
        function = names.get(node.func.id)
        if callable(function):
            return function(*(_value(argument) for argument in node.args))
        raise ToolError(f'The function "{node.func.id}" is unknown. {_known(names)}')
    raise SyntaxError


def _binary(operator: str, left: Any, right: Any) -> Any:
    if operator == "Pow":
        if isinstance(left, int) and isinstance(right, int) and right > 0:
            _check_bits(left.bit_length() * right)
        return left**right
    if operator == "Mult" and isinstance(left, int) and isinstance(right, int):
        _check_bits(left.bit_length() + right.bit_length())
    if operator == "Add":
        return left + right
    if operator == "Sub":
        return left - right
    if operator == "Mult":
        return left * right
    if operator == "Div":
        return left / right
    if operator == "FloorDiv":
        return left // right
    if operator == "Mod":
        return left % right
    raise SyntaxError


def _check_bits(bits: int) -> None:
    if bits > _MAX_BITS:
        raise OverflowError


def _factorial(number: Any) -> int:
    import math

    if number > 1000:
        raise OverflowError
    return math.factorial(number)


def _rounded(function: Callable[[float], float]) -> Callable[[float], float]:
    """sin(pi) is 0, and not 0.00000000000000012246 as computers believe."""
    return lambda angle: round(function(angle), 15) + 0.0


def _names() -> dict[str, float | Callable[..., Any]]:
    import math

    names: dict[str, Any] = {"pi": math.pi, "e": math.e, "ln": math.log, "log": math.log}
    names.update(abs=abs, round=round, min=min, max=max, factorial=_factorial)
    for name in ("sin", "cos", "tan"):
        names[name] = _rounded(getattr(math, name))
    for name in (
        *("sqrt", "exp", "floor", "ceil", "log10", "log2", "gcd"),
        *("asin", "acos", "atan", "atan2", "radians", "degrees"),
    ):
        names[name] = getattr(math, name)
    return names


def _known(names: dict[str, Any]) -> str:
    return f"These are known: {', '.join(sorted(names))}."


TOOLS = (now, calculate)
