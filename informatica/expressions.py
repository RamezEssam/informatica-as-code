"""Translate sqlglot expression trees into the PowerCenter expression language.

The trees handed to the translator have already been rewritten by the
compiler: every column reference is a bare ``exp.Column`` whose name is a
port of the transformation the expression lives in.  ``port_types`` gives
the datatype of each of those ports, which drives the type-dependent parts
of the translation (date arithmetic, comparing dates with string literals,
casts) and the type inference used to size output ports.

Anything without an exact Informatica equivalent raises
``UnsupportedSqlError``; nothing is emitted on a best-effort basis.
"""

from __future__ import annotations

import re
from decimal import Decimal, InvalidOperation
from typing import Callable, Mapping

from sqlglot import exp
from sqlglot.dialects.dialect import Dialect

from informatica import datatypes as dt
from informatica.datatypes import InfaType
from logical.errors import UnsupportedSqlError

# Binding strength of Informatica operators (higher binds tighter).
_OR, _AND, _NOT, _CMP, _CONCAT, _ADD, _MUL, _UNARY, _ATOM = range(1, 10)

_COMPARISONS = {exp.EQ: "=", exp.NEQ: "<>", exp.GT: ">", exp.GTE: ">=", exp.LT: "<", exp.LTE: "<="}
_ARITHMETIC = {exp.Add: ("+", _ADD), exp.Sub: ("-", _ADD), exp.Mul: ("*", _MUL), exp.Div: ("/", _MUL)}

_DATE_UNITS = {
    "YEAR": "YYYY", "YEARS": "YYYY", "YY": "YYYY", "YYYY": "YYYY",
    "MONTH": "MM", "MONTHS": "MM", "MM": "MM", "M": "MM",
    "DAY": "DD", "DAYS": "DD", "DD": "DD", "D": "DD",
    "HOUR": "HH", "HOURS": "HH", "HH": "HH",
    "MINUTE": "MI", "MINUTES": "MI", "MI": "MI", "N": "MI",
    "SECOND": "SS", "SECONDS": "SS", "SS": "SS", "S": "SS",
    # no Informatica format: handled case by case
    "WEEK": "WEEK", "WEEKS": "WEEK", "WK": "WEEK", "WW": "WEEK",
    "QUARTER": "QUARTER", "QUARTERS": "QUARTER", "QQ": "QUARTER", "Q": "QUARTER",
}

# T-SQL CONVERT styles between dates and text: Informatica format and text length.
_TSQL_DATE_STYLES: dict[int, tuple[str, int]] = {
    1: ("MM/DD/YY", 8), 101: ("MM/DD/YYYY", 10),
    2: ("YY.MM.DD", 8), 102: ("YYYY.MM.DD", 10),
    3: ("DD/MM/YY", 8), 103: ("DD/MM/YYYY", 10),
    4: ("DD.MM.YY", 8), 104: ("DD.MM.YYYY", 10),
    5: ("DD-MM-YY", 8), 105: ("DD-MM-YYYY", 10),
    10: ("MM-DD-YY", 8), 110: ("MM-DD-YYYY", 10),
    11: ("YY/MM/DD", 8), 111: ("YYYY/MM/DD", 10),
    12: ("YYMMDD", 6), 112: ("YYYYMMDD", 8),
    23: ("YYYY-MM-DD", 10),
    20: ("YYYY-MM-DD HH24:MI:SS", 19), 120: ("YYYY-MM-DD HH24:MI:SS", 19),
    8: ("HH24:MI:SS", 8), 108: ("HH24:MI:SS", 8),
}
# Text every dialect converts to the same number when it is compared with one.
_NUMERIC_TEXT = re.compile(r"[+-]?(\d+(\.\d*)?|\.\d+)")
# A Sunday: T-SQL DATEDIFF(week, ...) counts Saturday-to-Sunday boundaries, whatever DATEFIRST is.
_SUNDAY = "TO_DATE('1900-01-07', 'YYYY-MM-DD')"

# Functions users may write directly in the SQL because they mean the same in
# Informatica (sqlglot leaves unknown functions as exp.Anonymous).
_PASSTHROUGH_FUNCTIONS = {
    "DECODE", "IIF", "ISNULL", "INSTR", "LPAD", "RPAD", "LTRIM", "RTRIM", "SUBSTR", "REPLACESTR", "REPLACECHR",
    "REG_MATCH", "REG_REPLACE", "REG_EXTRACT", "TO_DATE", "TO_CHAR", "TO_DECIMAL", "TO_INTEGER", "TO_BIGINT",
    "TO_FLOAT", "ADD_TO_DATE", "DATE_DIFF", "GET_DATE_PART", "SET_DATE_PART", "LAST_DAY", "TRUNC", "INITCAP",
    "CHR", "ASCII", "IS_DATE", "IS_NUMBER", "IS_SPACES", "MD5", "CRC32", "METAPHONE", "SOUNDEX", "SYSTIMESTAMP",
}


# ---------------------------------------------------------------------------
# Dialect semantics that differ from the Informatica expression language.
# ---------------------------------------------------------------------------

# CAST(<fraction> AS INT) truncates (elsewhere it rounds half away from zero,
# which is what TO_INTEGER does without its flag).
_TRUNCATING_INT_CAST = {"tsql", "spark", "spark2", "databricks", "hive", "sqlite"}
# CAST(<double> AS INT) rounds half to even: no Informatica equivalent.
_HALF_EVEN_FLOAT_CAST = {"postgres"}
# AVG over an integer column returns a (truncated) integer.
_INTEGER_AVG = {"tsql"}
# `a || b` treats NULL as an empty string (Informatica's || does the same);
# everywhere else a NULL operand makes the result NULL.
_NULL_IGNORING_PIPE = {"oracle"}
# CONCAT(...) treats NULL as an empty string when sqlglot does not say so.
_NULL_IGNORING_CONCAT = {"oracle"}
# CONCAT_WS returns NULL when any argument is NULL (elsewhere NULLs are skipped).
_NULL_PROPAGATING_CONCAT_WS = {"snowflake"}
# `string + string` concatenates, NULL-propagating.
_PLUS_CONCATENATES = {"tsql"}
# LIKE patterns support [abc] / [^abc] character classes.
_LIKE_CHAR_CLASSES = {"tsql"}
# String comparisons ignore trailing spaces ('a' = 'a  '), whatever the collation.
PADDED_COMPARISONS = {"tsql"}


def string_key(text: str, dialect: str | None, case_insensitive: bool) -> str:
    """Informatica expression turning the string `text` into the value the
    database compares (trailing spaces dropped, case folded)."""
    if (dialect or "").lower() in PADDED_COMPARISONS:
        text = f"RTRIM({text})"
    if case_insensitive:
        text = f"UPPER({text})"
    return text


def string_keys_active(dialect: str | None, case_insensitive: bool) -> bool:
    return case_insensitive or (dialect or "").lower() in PADDED_COMPARISONS

# Result types of the Informatica functions accepted as written.
_PASSTHROUGH_TYPES: dict[str, InfaType] = {
    "TO_DATE": dt.DATETIME, "ADD_TO_DATE": dt.DATETIME, "SET_DATE_PART": dt.DATETIME, "LAST_DAY": dt.DATETIME,
    "SYSTIMESTAMP": dt.DATETIME, "TO_INTEGER": dt.INTEGER, "TO_BIGINT": dt.BIGINT, "TO_FLOAT": dt.DOUBLE,
    "DATE_DIFF": dt.DOUBLE, "GET_DATE_PART": dt.INTEGER, "INSTR": dt.INTEGER, "ASCII": dt.INTEGER,
    "IS_DATE": dt.INTEGER, "IS_NUMBER": dt.INTEGER, "IS_SPACES": dt.INTEGER, "REG_MATCH": dt.INTEGER,
    "ISNULL": dt.INTEGER, "CRC32": dt.BIGINT, "CHR": dt.string(1), "MD5": dt.string(32), "SOUNDEX": dt.string(4),
}


def _date_format_for(literal: str) -> tuple[str, str]:
    """Return (normalised literal, Informatica date format) for a date string."""
    text = literal.strip()
    patterns = [
        (r"\d{8}", "YYYYMMDD"),
        (r"\d{14}", "YYYYMMDDHH24MISS"),
        (r"\d{4}-\d{2}-\d{2}", "YYYY-MM-DD"),
        (r"\d{4}/\d{2}/\d{2}", "YYYY/MM/DD"),
        (r"\d{4}-\d{2}-\d{2}[ T]\d{2}:\d{2}", "YYYY-MM-DD HH24:MI"),
        (r"\d{4}-\d{2}-\d{2}[ T]\d{2}:\d{2}:\d{2}", "YYYY-MM-DD HH24:MI:SS"),
    ]
    for pattern, fmt in patterns:
        if re.fullmatch(pattern, text):
            return text.replace("T", " "), fmt
    m = re.fullmatch(r"(\d{4}-\d{2}-\d{2})[ T](\d{2}:\d{2}:\d{2})\.(\d{1,9})", text)
    if m:
        digits = len(m.group(3))
        unit, width = ("MS", 3) if digits <= 3 else (("US", 6) if digits <= 6 else ("NS", 9))
        return f"{m.group(1)} {m.group(2)}.{m.group(3).ljust(width, '0')}", f"YYYY-MM-DD HH24:MI:SS.{unit}"
    raise UnsupportedSqlError(f"Cannot tell the date format of the literal '{literal}'; "
                              "write it as YYYY-MM-DD, YYYYMMDD or YYYY-MM-DD HH:MI:SS")


def string_literal(value: str) -> str:
    """Informatica string literal; embedded quotes become CHR(39)."""
    if "'" not in value:
        return f"'{value}'"
    parts = value.split("'")
    pieces = []
    for i, part in enumerate(parts):
        if part:
            pieces.append(f"'{part}'")
        if i < len(parts) - 1:
            pieces.append("CHR(39)")
    return " || ".join(pieces)


def number_literal(text: str) -> str:
    try:
        value = Decimal(text)
    except InvalidOperation:
        raise UnsupportedSqlError(f"Unsupported numeric literal {text}")
    if "e" in text.lower():
        rendered = format(value, "f")
        if "." in rendered:
            rendered = rendered.rstrip("0").rstrip(".") or "0"
        return rendered
    return text


def like_to_regex(pattern: str, escape: str | None = None, char_classes: bool = False) -> str:
    """Regex matching what LIKE `pattern` matches (``.`` matches newlines via (?s)).
    `char_classes`: T-SQL ``[abc]``, ``[a-z]`` and ``[^abc]`` sets."""
    out = []
    i = 0
    while i < len(pattern):
        ch = pattern[i]
        if escape and ch == escape and i + 1 < len(pattern):
            out.append(re.escape(pattern[i + 1]))
            i += 2
            continue
        if char_classes and ch == "[":
            end = pattern.find("]", i + 2)    # a ']' right after '[' is a member, as in T-SQL
            if end != -1:
                body = pattern[i + 1:end]
                negate = body.startswith("^")
                if negate:
                    body = body[1:]
                members = []
                for j, c in enumerate(body):
                    inner_range = c == "-" and 0 < j < len(body) - 1
                    members.append("-" if inner_range else re.escape(c))
                out.append(("[^" if negate else "[") + "".join(members) + "]")
                i = end + 1
                continue
        if ch == "%":
            out.append(".*")
        elif ch == "_":
            out.append(".")
        else:
            out.append(re.escape(ch))
        i += 1
    return "".join(out)


class ExpressionTranslator:
    """Translates rewritten sqlglot expressions for one transformation."""

    def __init__(self, port_types: Mapping[str, InfaType], allow_aggregates: bool = False,
                 dialect: str | None = None, warn: Callable[[str], None] | None = None,
                 case_insensitive: bool = False, null_count_as_zero: bool = False):
        self.port_types = {k.upper(): v for k, v in port_types.items()}
        self.allow_aggregates = allow_aggregates
        self.dialect = (dialect or "").lower()
        self._warn = warn or (lambda message: None)
        self._in_aggregate = False
        # string comparisons follow a case-insensitive collation
        self.case_insensitive = case_insensitive
        self.padded = self.dialect in PADDED_COMPARISONS
        # COUNT in an Aggregator without group-by ports: NULL (no input row) -> 0
        self.null_count_as_zero = null_count_as_zero

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    def translate(self, e: exp.Expression) -> str:
        return self._t(e)[0]

    def type_of(self, e: exp.Expression) -> InfaType:
        t = self._type(e)
        return t if t is not None else dt.STRING_DEFAULT

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------

    def _port_type(self, name: str) -> InfaType:
        try:
            return self.port_types[name.upper()]
        except KeyError:
            raise AssertionError(f"internal error: expression references unknown port {name}") from None

    def _wrap(self, e: exp.Expression, min_prec: int) -> str:
        text, prec = self._t(e)
        return f"({text})" if prec < min_prec else text

    def _args(self, *items) -> str:
        return ", ".join(self.translate(i) for i in items if i is not None)

    def _func(self, name: str, *items) -> tuple[str, int]:
        return f"{name}({self._args(*items)})", _ATOM

    def _unit(self, unit: exp.Expression | None, default: str = "DD", special: tuple[str, ...] = ()) -> str:
        """Informatica date format for a SQL date part.  WEEK and QUARTER have
        none; they are returned as is only to callers listing them in `special`."""
        if unit is None:
            return default
        name = unit.name.upper() if isinstance(unit, exp.Expression) else str(unit).upper()
        code = _DATE_UNITS.get(name)
        if code is None or (code in ("WEEK", "QUARTER") and code not in special):
            raise UnsupportedSqlError(f"Unsupported date part '{name}' here")
        return code

    def _coerce_to_date(self, e: exp.Expression) -> str:
        """Render `e` for comparison with a date/time value."""
        if isinstance(e, exp.Literal) and e.is_string:
            value, fmt = _date_format_for(e.this)
            return f"TO_DATE({string_literal(value)}, '{fmt}')"
        return self._wrap(e, _CMP + 1)

    def _comparison_operands(self, left: exp.Expression, right: exp.Expression) -> tuple[str, str]:
        lt, rt = self._type(left), self._type(right)
        if lt is not None and lt.is_temporal:
            return self._wrap(left, _CMP + 1), self._coerce_to_date(right)
        if rt is not None and rt.is_temporal:
            return self._coerce_to_date(left), self._wrap(right, _CMP + 1)
        numbers = self._numbers_compared_with_text([left, right])
        if numbers is not None:
            return numbers[0], numbers[1]
        if self._compares_strings(left, right):
            return self._string_key(left), self._string_key(right)
        return self._wrap(left, _CMP + 1), self._wrap(right, _CMP + 1)

    # ------------------------------------------------------------------
    # String comparison semantics (collation, trailing spaces)
    # ------------------------------------------------------------------

    @property
    def _string_keys(self) -> bool:
        return self.case_insensitive or self.padded

    def _compares_strings(self, *items: exp.Expression) -> bool:
        """True when comparing `items` must follow the database's string rules."""
        if not self._string_keys:
            return False
        types = [self._type(i) for i in items]
        return any(t is not None and t.is_string for t in types) and \
            all(t is None or t.is_string for t in types)

    def _string_key(self, e: exp.Expression) -> str:
        """`e` as the database compares it: trailing spaces ignored (T-SQL),
        case folded (case-insensitive collation)."""
        if isinstance(e, exp.Literal) and e.is_string:
            value = e.this.rstrip(" ") if self.padded else e.this
            return string_literal(value.upper() if self.case_insensitive else value)
        if isinstance(e, exp.Null):
            return "NULL"
        return string_key(self.translate(e), self.dialect, self.case_insensitive)

    def _aggregate(self, name: str, e: exp.Expression, argument: exp.Expression | None,
                   condition: exp.Expression | None = None, extra: list[str] | None = None) -> tuple[str, int]:
        if not self.allow_aggregates:
            raise AssertionError("internal error: aggregate function outside an Aggregator")
        if self._in_aggregate:
            raise UnsupportedSqlError(f"Nested aggregate functions are not supported: {e.sql()}")
        if isinstance(argument, exp.Distinct):
            raise UnsupportedSqlError(
                f"{name}(DISTINCT ...) has no Aggregator equivalent; aggregate a DISTINCT subquery instead: {e.sql()}")
        self._in_aggregate = True
        try:
            parts = ["*" if isinstance(argument, exp.Star) else self.translate(argument)]
        finally:
            self._in_aggregate = False
        parts.extend(extra or [])
        if condition is not None:
            parts.append(self.translate(condition))
        return f"{name}({', '.join(parts)})", _ATOM

    # ------------------------------------------------------------------
    # Translation
    # ------------------------------------------------------------------

    def _t(self, e: exp.Expression) -> tuple[str, int]:  # noqa: C901 - one dispatch table
        if isinstance(e, exp.Column):
            if isinstance(e.this, exp.Star):
                raise UnsupportedSqlError("'*' is only allowed inside COUNT(*)")
            self._port_type(e.name)
            return e.name, _ATOM
        if isinstance(e, exp.Literal):
            return (string_literal(e.this), _ATOM) if e.is_string else (number_literal(e.this), _ATOM)
        if isinstance(e, exp.Boolean):
            return ("TRUE" if e.this else "FALSE"), _ATOM
        if isinstance(e, exp.Null):
            return "NULL", _ATOM
        if isinstance(e, exp.Paren):
            return f"({self.translate(e.this)})", _ATOM
        if isinstance(e, exp.Neg):
            return f"-{self._wrap(e.this, _UNARY)}", _UNARY
        if isinstance(e, exp.Not):
            return f"NOT {self._wrap(e.this, _NOT)}", _NOT
        if isinstance(e, exp.And):
            return f"{self._wrap(e.left, _AND)} AND {self._wrap(e.right, _AND + 1)}", _AND
        if isinstance(e, exp.Or):
            return f"{self._wrap(e.left, _OR)} OR {self._wrap(e.right, _OR + 1)}", _OR
        for cls, op in _COMPARISONS.items():
            if type(e) is cls:
                left, right = self._comparison_operands(e.left, e.right)
                return f"{left} {op} {right}", _CMP
        if isinstance(e, (exp.Add, exp.Sub)):
            lt, rt = self._type(e.left), self._type(e.right)
            if (lt is not None and lt.is_string) or (rt is not None and rt.is_string):
                if (isinstance(e, exp.Add) and self.dialect in _PLUS_CONCATENATES
                        and all(t is None or t.is_string for t in (lt, rt))):
                    return self._concat(self._flatten(e, exp.Add), "propagate")
                raise UnsupportedSqlError(f"Arithmetic on a string relies on an implicit conversion; "
                                          f"CAST the operand explicitly: {e.sql()}")
            if lt is not None and lt.is_temporal:
                if isinstance(e, exp.Sub) and rt is not None and rt.is_temporal:
                    return f"DATE_DIFF({self._args(e.left, e.right)}, 'DD')", _ATOM
                if rt is not None and rt.is_numeric:
                    amount = self._wrap(e.right, _UNARY) if isinstance(e, exp.Add) else f"-{self._wrap(e.right, _UNARY)}"
                    return f"ADD_TO_DATE({self.translate(e.left)}, 'DD', {amount})", _ATOM
            if rt is not None and rt.is_temporal and isinstance(e, exp.Add) and lt is not None and lt.is_numeric:
                return f"ADD_TO_DATE({self.translate(e.right)}, 'DD', {self.translate(e.left)})", _ATOM
        if isinstance(e, exp.Div):
            return self._divide(e)
        for cls, (op, prec) in _ARITHMETIC.items():
            if type(e) is cls:
                for side in (e.left, e.right):
                    t = self._type(side)
                    if t is not None and not t.is_numeric:
                        raise UnsupportedSqlError(f"Arithmetic on a {t.datatype} relies on an implicit "
                                                  f"conversion; CAST the operand explicitly: {e.sql()}")
                return f"{self._wrap(e.left, prec)} {op} {self._wrap(e.right, prec + 1)}", prec
        if isinstance(e, exp.Mod):
            return self._func("MOD", e.left, e.right)
        if isinstance(e, exp.IntDiv):
            return f"TRUNC({self._wrap(e.left, _MUL)} / {self._wrap(e.right, _MUL + 1)})", _ATOM
        if isinstance(e, exp.DPipe):
            mode = "ignore" if self.dialect in _NULL_IGNORING_PIPE else "propagate"
            return self._concat(self._flatten(e, exp.DPipe), mode)
        if isinstance(e, exp.ConcatWs):     # a subclass of Concat
            return self._concat_ws(e)
        if isinstance(e, exp.Concat):
            mode = ("empty" if e.args.get("coalesce") else
                    "ignore" if self.dialect in _NULL_IGNORING_CONCAT else "propagate")
            return self._concat(list(e.expressions), mode)
        if isinstance(e, exp.Between):
            low_e, high_e = e.args["low"], e.args["high"]
            temporal = (self._type(e.this) or dt.STRING_DEFAULT).is_temporal
            numbers = None if temporal else self._numbers_compared_with_text([e.this, low_e, high_e])
            if numbers is not None:
                target, low, high = numbers
            elif self._compares_strings(e.this, low_e, high_e):
                target, low, high = (self._string_key(x) for x in (e.this, low_e, high_e))
            else:
                target = self._wrap(e.this, _CMP + 1)
                low = self._coerce_to_date(low_e) if temporal else self._wrap(low_e, _CMP + 1)
                high = self._coerce_to_date(high_e) if temporal else self._wrap(high_e, _CMP + 1)
            return f"({target} >= {low} AND {target} <= {high})", _ATOM
        if isinstance(e, exp.In):
            if e.args.get("query") is not None or e.args.get("unnest") is not None:
                raise UnsupportedSqlError(
                    f"IN (subquery) can only be pushed into a source qualifier filter: {e.sql()}")
            numbers = self._numbers_compared_with_text([e.this, *e.expressions])
            if numbers is not None:
                return f"IN({', '.join(numbers)})", _ATOM
            if self._compares_strings(e.this, *e.expressions):
                values = [self._string_key(i) for i in [e.this, *e.expressions]]
                return f"IN({', '.join(values)})", _ATOM
            temporal = (self._type(e.this) or dt.STRING_DEFAULT).is_temporal
            items = [self._coerce_to_date(i) if temporal else self.translate(i) for i in e.expressions]
            return f"IN({', '.join([self.translate(e.this)] + items)})", _ATOM
        if isinstance(e, exp.Is):
            if isinstance(e.expression, exp.Null):
                return f"ISNULL({self.translate(e.this)})", _ATOM
            if isinstance(e.expression, exp.Boolean):
                return f"{self._wrap(e.this, _CMP + 1)} = {self.translate(e.expression)}", _CMP
            raise UnsupportedSqlError(f"Unsupported IS predicate: {e.sql()}")
        if isinstance(e, exp.Escape) and isinstance(e.this, (exp.Like, exp.ILike)):
            return self._like(e.this, e.expression)
        if isinstance(e, (exp.Like, exp.ILike)):
            return self._like(e, None)
        if isinstance(e, exp.Case):
            return self._case(e)
        if isinstance(e, exp.If):
            return self._func("IIF", e.this, e.args.get("true"), e.args.get("false") or exp.Null())
        if isinstance(e, exp.Coalesce):
            items = [e.this] + list(e.expressions)
            text = self.translate(items[-1])
            for item in reversed(items[:-1]):
                value = self.translate(item)
                text = f"IIF(ISNULL({value}), {text}, {value})"
            return text, _ATOM
        if isinstance(e, exp.Nullif):
            left, right = self._comparison_operands(e.this, e.expression)
            return f"IIF({left} = {right}, NULL, {self.translate(e.this)})", _ATOM
        if isinstance(e, (exp.Cast, exp.TryCast)):
            return self._cast(e)
        if isinstance(e, exp.ToChar):
            return self._to_char(e)
        if isinstance(e, (exp.Greatest, exp.Least)):
            name = "GREATEST" if isinstance(e, exp.Greatest) else "LEAST"
            if self._compares_strings(e.this, *e.expressions):
                self._reject_string_ordering(e)
            return self._func(name, e.this, *e.expressions)

        # --- strings ---------------------------------------------------
        if isinstance(e, exp.Upper):
            return self._func("UPPER", e.this)
        if isinstance(e, exp.Lower):
            return self._func("LOWER", e.this)
        if isinstance(e, exp.Initcap):
            return self._func("INITCAP", e.this)
        if isinstance(e, exp.Length):
            return self._func("LENGTH", e.this)
        if isinstance(e, exp.Trim):
            position = (e.args.get("position") or "BOTH").upper()
            chars = e.expression
            if position == "LEADING":
                return self._func("LTRIM", e.this, chars)
            if position == "TRAILING":
                return self._func("RTRIM", e.this, chars)
            inner = self._func("RTRIM", e.this, chars)[0]
            return (f"LTRIM({inner}, {self.translate(chars)})" if chars is not None else f"LTRIM({inner})"), _ATOM
        if isinstance(e, exp.Substring):
            return self._func("SUBSTR", e.this, e.args.get("start") or exp.Literal.number(1), e.args.get("length"))
        if isinstance(e, exp.Left):
            return self._func("SUBSTR", e.this, exp.Literal.number(1), e.expression)
        if isinstance(e, exp.Right):
            n = self.translate(e.expression)
            value = self.translate(e.this)
            return f"IIF(LENGTH({value}) <= {n}, {value}, SUBSTR({value}, -{n}, {n}))", _ATOM
        if isinstance(e, exp.Replace):
            case_flag = 0 if self.case_insensitive else 1     # REPLACESTR's CaseFlag: 0 ignores case
            return f"REPLACESTR({case_flag}, {self._args(e.this, e.expression, e.args.get('replacement') or exp.Literal.string(''))})", _ATOM
        if isinstance(e, exp.StrPosition):
            if self.case_insensitive:
                position = e.args.get("position")
                items = [f"UPPER({self.translate(e.this)})", f"UPPER({self.translate(e.args.get('substr'))})"] + \
                    ([self.translate(position)] if position is not None else [])
                return f"INSTR({', '.join(items)})", _ATOM
            return self._func("INSTR", e.this, e.args.get("substr"), e.args.get("position"))
        if isinstance(e, exp.Pad):
            name = "LPAD" if e.args.get("is_left") else "RPAD"
            return self._func(name, e.this, e.expression, e.args.get("fill_pattern"))

        # --- numbers ---------------------------------------------------
        simple_math = {exp.Abs: "ABS", exp.Ceil: "CEIL", exp.Floor: "FLOOR", exp.Sqrt: "SQRT", exp.Ln: "LN",
                       exp.Exp: "EXP", exp.Sign: "SIGN"}
        for cls, name in simple_math.items():
            if type(e) is cls:
                if cls in (exp.Ceil, exp.Floor) and e.args.get("decimals") is not None:
                    raise UnsupportedSqlError(f"{name} with a precision argument is not supported: {e.sql()}")
                return self._func(name, e.this)
        if isinstance(e, exp.Pow):
            return self._func("POWER", e.this, e.expression)
        if isinstance(e, exp.Log):
            if e.expression is None:
                return (self._func("LN", e.this) if self.dialect in ("tsql", "") else
                        (f"LOG(10, {self.translate(e.this)})", _ATOM))
            return self._func("LOG", e.this, e.expression)
        if isinstance(e, exp.Round):
            return self._func("ROUND", e.this, e.args.get("decimals"))

        # --- dates -----------------------------------------------------
        # SQL evaluates the current date/time once per statement; SESSSTARTTIME is
        # fixed for the session, where SYSDATE would change from row to row.
        if isinstance(e, exp.CurrentDate):
            return "TRUNC(SESSSTARTTIME)", _ATOM
        if isinstance(e, (exp.CurrentTimestamp, exp.CurrentDatetime)):
            return "SESSSTARTTIME", _ATOM
        for cls, part in ((exp.Year, "YYYY"), (exp.Month, "MM"), (exp.Day, "DD")):
            if type(e) is cls:
                return f"GET_DATE_PART({self.translate(e.this)}, '{part}')", _ATOM
        if isinstance(e, exp.Extract):
            unit = self._unit(e.this, special=("QUARTER",))
            if unit == "QUARTER":
                return f"({self._quarter(self.translate(e.expression))} + 1)", _ATOM
            return f"GET_DATE_PART({self.translate(e.expression)}, '{unit}')", _ATOM
        if isinstance(e, (exp.DateAdd, exp.TsOrDsAdd, exp.TimestampAdd, exp.DatetimeAdd,
                          exp.DateSub, exp.TimestampSub, exp.DatetimeSub)):
            return self._date_add(e)
        if isinstance(e, exp.DateDiff):
            return self._date_diff_boundaries(e)
        if isinstance(e, (exp.TimestampDiff, exp.DatetimeDiff)):
            return self._date_diff_elapsed(e)
        if isinstance(e, (exp.DateTrunc, exp.TimestampTrunc, exp.DatetimeTrunc)):
            unit = self._unit(e.args.get("unit"), special=("QUARTER",))
            value = self.translate(e.this)
            if unit == "QUARTER":
                return (f"ADD_TO_DATE(TRUNC({value}, 'MM'), 'MM', "
                        f"-MOD(GET_DATE_PART({value}, 'MM') - 1, 3))"), _ATOM
            return f"TRUNC({value}, '{unit}')", _ATOM
        if isinstance(e, exp.LastDay):
            unit = e.args.get("unit")
            if unit is not None and self._unit(unit) != "MM":
                raise UnsupportedSqlError(f"LAST_DAY is only supported for months: {e.sql()}")
            value = f"LAST_DAY({self._date_operand(e.this, e)})"
            # Oracle keeps the time of day; EOMONTH and the others return a date.
            return (value if self.dialect == "oracle" else f"TRUNC({value})"), _ATOM
        if isinstance(e, exp.DateFromParts):
            return self._date_from_parts(e)
        if isinstance(e, exp.Convert):
            return self._convert(e)
        if isinstance(e, (exp.TimeStrToTime, exp.TsOrDsToDate, exp.TsOrDsToTimestamp, exp.TsOrDsToDatetime)):
            # Implicit text-to-date conversions sqlglot inserts (e.g. T-SQL DATEDIFF arguments).
            source = self._type(e.this) or dt.STRING_DEFAULT
            if source.is_temporal:
                return (f"TRUNC({self.translate(e.this)})", _ATOM) if isinstance(e, exp.TsOrDsToDate) \
                    else self._t(e.this)
            if isinstance(e.this, exp.Literal) and e.this.is_string:
                literal, fmt = _date_format_for(e.this.this)
                return f"TO_DATE({string_literal(literal)}, '{fmt}')", _ATOM
            if isinstance(e.this, exp.Null):
                return "NULL", _ATOM
            raise UnsupportedSqlError(
                f"{e.this.sql()} is text used as a date; its format is not known. Convert it explicitly with "
                f"TO_DATE(<text>, '<format>'): {e.sql()}")

        # --- aggregates ------------------------------------------------
        if isinstance(e, exp.Filter) and isinstance(e.this, exp.AggFunc):
            condition = e.expression.this if isinstance(e.expression, exp.Where) else e.expression
            return self._aggregate_function(e.this, condition)
        if isinstance(e, exp.WithinGroup):
            return self._percentile(e)
        if isinstance(e, exp.AggFunc):
            return self._aggregate_function(e, None)

        call = self._passthrough_call(e)
        if call is not None:
            return self._func(*call)
        if isinstance(e, exp.Anonymous):
            raise UnsupportedSqlError(f"Function {str(e.this).upper()}() has no known Informatica equivalent")
        if isinstance(e, exp.Window):
            raise UnsupportedSqlError(f"Unsupported window function: {e.sql()}")
        if isinstance(e, (exp.Subquery, exp.Exists, exp.Select)):
            raise UnsupportedSqlError(f"Subqueries are only supported in FROM, or in WHERE when they can be "
                                      f"pushed into a single table's source filter: {e.sql()}")
        raise UnsupportedSqlError(f"Unsupported SQL expression ({type(e).__name__}): {e.sql()}")

    def _aggregate_function(self, e: exp.AggFunc, condition: exp.Expression | None) -> tuple[str, int]:
        names = {exp.Sum: "SUM", exp.Avg: "AVG", exp.Min: "MIN", exp.Max: "MAX", exp.Count: "COUNT",
                 exp.Median: "MEDIAN", exp.Stddev: "STDDEV", exp.StddevSamp: "STDDEV",
                 exp.Variance: "VARIANCE"}
        name = names.get(type(e))
        if name is None:
            raise UnsupportedSqlError(f"Aggregate function {type(e).__name__.upper()} is not supported: {e.sql()}")
        argument = e.this
        if isinstance(e, (exp.Min, exp.Max)) and isinstance(argument, exp.Distinct) and len(argument.expressions) == 1:
            argument = argument.expressions[0]   # MIN/MAX(DISTINCT x) = MIN/MAX(x)
        if isinstance(e, exp.Count) and argument is None:
            argument = exp.Star()
        if isinstance(e, (exp.Min, exp.Max)) and e.expressions:
            raise UnsupportedSqlError(f"{name} with several arguments is not supported: {e.sql()}")
        if isinstance(e, (exp.Min, exp.Max)) and self.case_insensitive and argument is not None \
                and not isinstance(argument, exp.Star) and (self._type(argument) or dt.INTEGER).is_string:
            self._reject_string_ordering(e)
        text, prec = self._aggregate(name, e, argument, condition)
        if isinstance(e, exp.Avg) and self._integer_average(argument):
            return f"TRUNC({text})", _ATOM
        if isinstance(e, exp.Count) and self.null_count_as_zero:
            return f"IIF(ISNULL({text}), 0, {text})", _ATOM
        return text, prec

    @staticmethod
    def _reject_string_ordering(e: exp.Expression) -> None:
        raise UnsupportedSqlError(
            f"Ordering strings under a case-insensitive collation picks values Informatica (which orders them "
            f"case-sensitively) would not; apply UPPER or LOWER explicitly: {e.sql()}")

    def _integer_average(self, argument: exp.Expression | None) -> bool:
        """AVG of an integer column yields a truncated integer in this dialect."""
        if self.dialect not in _INTEGER_AVG or argument is None or isinstance(argument, exp.Distinct):
            return False
        t = self._type(argument)
        return t is not None and t.is_integral

    # ------------------------------------------------------------------
    # Operators whose meaning depends on the dialect
    # ------------------------------------------------------------------

    def _integer_division(self, e: exp.Div) -> bool:
        """`a / b` of two integers is an integer division (truncating) in this dialect."""
        lt, rt = self._type(e.left), self._type(e.right)
        return bool(e.args.get("typed")) and lt is not None and rt is not None and lt.is_integral and rt.is_integral

    def _divide(self, e: exp.Div) -> tuple[str, int]:
        for side in (e.left, e.right):
            t = self._type(side)
            if t is not None and not t.is_numeric:
                raise UnsupportedSqlError(f"Arithmetic on a {t.datatype} relies on an implicit conversion; "
                                          f"CAST the operand explicitly: {e.sql()}")
        left, right = self._wrap(e.left, _MUL), self._wrap(e.right, _MUL + 1)
        text, prec = f"{left} / {right}", _MUL
        if self._integer_division(e):
            text, prec = f"TRUNC({text})", _ATOM
        if e.args.get("safe"):     # division by zero yields NULL
            text, prec = f"IIF({self._wrap(e.right, _CMP + 1)} = 0, NULL, {text})", _ATOM
        return text, prec

    @staticmethod
    def _flatten(e: exp.Expression, cls: type) -> list[exp.Expression]:
        if isinstance(e, cls):
            return ExpressionTranslator._flatten(e.left, cls) + ExpressionTranslator._flatten(e.right, cls)
        return [e]

    def _concat(self, items: list[exp.Expression], nulls: str) -> tuple[str, int]:
        """Concatenate `items`.  Informatica's || skips a NULL operand (and is
        NULL only when all are), so: `nulls` = "ignore" -> plain ||;
        "empty" -> NULL counts as '' (the result is never NULL);
        "propagate" -> any NULL operand makes the result NULL."""
        if nulls == "empty":
            items = [i for i in items if not isinstance(i, exp.Null)] or [exp.Literal.string("")]
        elif nulls == "propagate" and any(isinstance(i, exp.Null) for i in items):
            return "NULL", _ATOM
        parts = [self._as_text(i) for i in items]
        if nulls == "empty":
            parts = [p if isinstance(i, exp.Literal) else f"IIF(ISNULL({self.translate(i)}), '', {p})"
                     for i, p in zip(items, parts)]
        text = " || ".join(parts)
        if nulls == "propagate":
            nullable = [self.translate(i) for i in items if not isinstance(i, exp.Literal)]
            if nullable:
                checks = " OR ".join(f"ISNULL({n})" for n in nullable)
                return f"IIF({checks}, NULL, {text})", _ATOM
        return text, _CONCAT

    def _as_text(self, e: exp.Expression) -> str:
        """`e` as a concatenation operand.  Integers convert to text the same
        way everywhere; for other values the database's text format (scale,
        exponent, date format) decides, so they must be converted explicitly."""
        if isinstance(e, exp.Literal) and not e.is_string:
            return string_literal(number_literal(e.this))
        t = self._type(e)
        if t is None or t.is_string:
            return self._wrap(e, _CONCAT + 1)
        if t.is_integral:
            return f"TO_CHAR({self.translate(e)})"
        raise UnsupportedSqlError(f"Concatenating a {t.datatype} value converts it to text in a database-specific "
                                  f"format; convert it explicitly first (CAST or TO_CHAR): {e.sql()}")

    def _concat_ws(self, e: exp.ConcatWs) -> tuple[str, int]:
        separator, *items = e.expressions
        if not (isinstance(separator, exp.Literal) and separator.is_string):
            raise UnsupportedSqlError(f"CONCAT_WS is only supported with a literal separator: {e.sql()}")
        if self.dialect in _NULL_PROPAGATING_CONCAT_WS:
            joined = [items[0]]
            for item in items[1:]:
                joined += [separator, item]
            return self._concat(joined, "propagate")
        # NULL arguments are skipped: prefix every present value with the
        # separator, then drop the leading separator.
        sep = string_literal(separator.this)
        pieces = [f"{sep} || {self._as_text(i)}" if isinstance(i, exp.Literal) else
                  f"IIF(ISNULL({self.translate(i)}), '', {sep} || {self._as_text(i)})"
                  for i in items if not isinstance(i, exp.Null)]
        if not pieces:
            return "''", _ATOM
        return f"SUBSTR({' || '.join(pieces)}, {len(separator.this) + 1})", _ATOM

    def _date_operand(self, e: exp.Expression, whole: exp.Expression) -> str:
        t = self._type(e)
        if isinstance(e, exp.Literal) and e.is_string:
            return self._coerce_to_date(e)
        if t is not None and not t.is_temporal:
            raise UnsupportedSqlError(f"{e.sql()} is not a date; convert it explicitly with TO_DATE: {whole.sql()}")
        return self.translate(e)

    def _date_diff_boundaries(self, e: exp.DateDiff) -> tuple[str, int]:
        """DATEDIFF(unit, start, end): the number of unit boundaries crossed
        (DATEDIFF(day, '23:00', '01:00 next day') = 1).  Informatica's
        DATE_DIFF returns the fractional difference instead, so both dates are
        truncated to the unit first."""
        unit = self._unit(e.args.get("unit"), special=("WEEK", "QUARTER"))
        end, start = self._date_operand(e.this, e), self._date_operand(e.expression, e)

        def part(value: str, p: str) -> str:
            return f"GET_DATE_PART({value}, '{p}')"

        if unit == "QUARTER":
            return (f"(({part(end, 'YYYY')} - {part(start, 'YYYY')}) * 4 + "
                    f"{self._quarter(end)} - {self._quarter(start)})"), _ATOM
        if unit == "WEEK":
            if self.dialect != "tsql":
                raise UnsupportedSqlError(f"Week boundaries depend on the database's first day of the week: "
                                          f"{e.sql()}")

            def week(value: str) -> str:   # whole weeks since a Sunday
                return f"FLOOR(DATE_DIFF(TRUNC({value}, 'DD'), {_SUNDAY}, 'DD') / 7)"

            return f"TO_BIGINT({week(end)} - {week(start)})", _ATOM
        if unit == "YYYY":
            return f"({part(end, 'YYYY')} - {part(start, 'YYYY')})", _ATOM
        if unit == "MM":
            return (f"(({part(end, 'YYYY')} - {part(start, 'YYYY')}) * 12 + "
                    f"{part(end, 'MM')} - {part(start, 'MM')})"), _ATOM
        if unit == "SS":
            return (f"TO_BIGINT(DATE_DIFF(TRUNC({end}, 'MI'), TRUNC({start}, 'MI'), 'SS') + "
                    f"{part(end, 'SS')} - {part(start, 'SS')})"), _ATOM
        return f"TO_BIGINT(DATE_DIFF(TRUNC({end}, '{unit}'), TRUNC({start}, '{unit}'), '{unit}'))", _ATOM

    def _date_diff_elapsed(self, e: exp.Expression) -> tuple[str, int]:
        """TIMESTAMPDIFF(unit, start, end): whole units elapsed (truncated)."""
        unit = self._unit(e.args.get("unit"), special=("WEEK",))
        if unit in ("YYYY", "MM"):
            raise UnsupportedSqlError(f"Whole months/years elapsed have no exact Informatica equivalent: {e.sql()}")
        end, start = self._date_operand(e.this, e), self._date_operand(e.expression, e)
        if unit == "WEEK":
            return f"TO_BIGINT(DATE_DIFF({end}, {start}, 'DD') / 7, TRUE)", _ATOM
        return f"TO_BIGINT(DATE_DIFF({end}, {start}, '{unit}'), TRUE)", _ATOM

    @staticmethod
    def _quarter(value: str) -> str:
        """0-based quarter of a date."""
        return f"TRUNC((GET_DATE_PART({value}, 'MM') - 1) / 3)"

    def _date_add(self, e: exp.Expression) -> tuple[str, int]:
        unit = self._unit(e.args.get("unit"), special=("WEEK", "QUARTER"))
        amount = self._wrap(e.expression, _MUL + 1)
        if unit == "WEEK":
            unit, amount = "DD", f"7 * {amount}"
        elif unit == "QUARTER":
            unit, amount = "MM", f"3 * {amount}"
        if isinstance(e, (exp.DateSub, exp.TimestampSub, exp.DatetimeSub)):
            amount = f"-{amount}" if amount[0] != "-" else amount[1:]
        return f"ADD_TO_DATE({self._date_operand(e.this, e)}, '{unit}', {amount})", _ATOM

    def _date_from_parts(self, e: exp.DateFromParts) -> tuple[str, int]:
        parts = [e.args.get(k) for k in ("year", "month", "day")]
        if any(p is None for p in parts):
            raise UnsupportedSqlError(f"DATEFROMPARTS needs a year, a month and a day: {e.sql()}")
        if all(isinstance(p, exp.Literal) and not p.is_string and p.this.isdigit() for p in parts):
            y, m, d = (int(p.this) for p in parts)
            return f"TO_DATE('{y:04d}-{m:02d}-{d:02d}', 'YYYY-MM-DD')", _ATOM
        for p in parts:
            t = self._type(p)
            if t is not None and not t.is_integral:
                raise UnsupportedSqlError(f"DATEFROMPARTS arguments must be integers: {e.sql()}")
        year, month, day = (self.translate(p) for p in parts)
        # Day last, so the month is set while the day is still the 1st.
        text = (f"SET_DATE_PART(SET_DATE_PART(SET_DATE_PART(TO_DATE('2000-01-01', 'YYYY-MM-DD'), "
                f"'YYYY', {year}), 'MM', {month}), 'DD', {day})")
        nullable = [self.translate(p) for p in parts if not isinstance(p, exp.Literal)]
        if nullable:
            text = f"IIF({' OR '.join(f'ISNULL({n})' for n in nullable)}, NULL, {text})"
        return text, _ATOM

    def _convert(self, e: exp.Convert) -> tuple[str, int]:
        """T-SQL CONVERT(type, value [, style]) / TRY_CONVERT."""
        cast_class = exp.TryCast if e.args.get("safe") else exp.Cast
        cast = cast_class(this=e.expression, to=e.this)
        style_expr = e.args.get("style")
        if style_expr is None:
            return self._cast(cast)
        if not (isinstance(style_expr, exp.Literal) and not style_expr.is_string and style_expr.this.isdigit()):
            raise UnsupportedSqlError(f"CONVERT needs a literal style number: {e.sql()}")
        style = int(style_expr.this)
        if style == 0:
            return self._cast(cast)
        target = dt.from_sqlglot(e.this)
        source = self._type(e.expression) or dt.STRING_DEFAULT
        if style not in _TSQL_DATE_STYLES or not (
                (source.is_temporal and target.is_string) or (source.is_string and target.is_temporal)):
            raise UnsupportedSqlError(f"CONVERT style {style} is not supported here (supported: date <-> text "
                                      f"styles {sorted(_TSQL_DATE_STYLES)}): {e.sql()}")
        fmt, width = _TSQL_DATE_STYLES[style]
        value = self.translate(e.expression)
        if source.is_temporal:
            text = f"TO_CHAR({value}, '{fmt}')"
            if target.precision < width:      # VARCHAR(n) shorter than the text: cut, as SQL Server does
                text = f"SUBSTR({text}, 1, {target.precision})"
            return text, _ATOM
        if isinstance(e.expression, exp.Literal):
            text = f"TO_DATE({string_literal(e.expression.this)}, '{fmt}')"
        elif e.args.get("safe"):
            raise UnsupportedSqlError(f"TRY_CONVERT from text has no exact Informatica equivalent: {e.sql()}")
        else:
            text = f"TO_DATE({value}, '{fmt}')"
        to_name = e.this.this.name.upper() if isinstance(e.this.this, exp.DataType.Type) else ""
        return (f"TRUNC({text})" if to_name == "DATE" else text), _ATOM

    def _percentile(self, e: exp.WithinGroup) -> tuple[str, int]:
        inner = e.this
        if not isinstance(inner, exp.PercentileCont):
            raise UnsupportedSqlError(f"Only PERCENTILE_CONT(...) WITHIN GROUP is supported: {e.sql()}")
        order = e.expression
        keys = order.expressions if isinstance(order, exp.Order) else []
        if len(keys) != 1:
            raise UnsupportedSqlError(f"PERCENTILE_CONT needs exactly one ORDER BY expression: {e.sql()}")
        key = keys[0]
        if key.args.get("desc"):
            raise UnsupportedSqlError(f"PERCENTILE_CONT with ORDER BY ... DESC is not supported: {e.sql()}")
        try:
            fraction = Decimal(inner.this.name)
        except (InvalidOperation, AttributeError):
            raise UnsupportedSqlError(f"PERCENTILE_CONT needs a literal fraction: {e.sql()}") from None
        if fraction == Decimal("0.5"):
            return self._aggregate("MEDIAN", e, key.this)
        return self._aggregate("PERCENTILE", e, key.this, extra=[number_literal(str(fraction * 100))])

    def _like(self, e: exp.Expression, escape: exp.Expression | None) -> tuple[str, int]:
        pattern = e.expression
        if not (isinstance(pattern, exp.Literal) and pattern.is_string):
            raise UnsupportedSqlError(f"LIKE is only supported with a literal pattern: {e.sql()}")
        escape_char = escape.this if isinstance(escape, exp.Literal) else None
        regex = like_to_regex(pattern.this, escape_char, char_classes=self.dialect in _LIKE_CHAR_CLASSES)
        ignore_case = isinstance(e, exp.ILike) or self.case_insensitive
        regex = ("(?is)" if ignore_case else "(?s)") + regex
        return f"REG_MATCH({self.translate(e.this)}, {string_literal(regex)})", _ATOM

    def _case(self, e: exp.Case) -> tuple[str, int]:
        subject = e.this
        branches = e.args.get("ifs") or []
        if subject is not None and any(isinstance(b.this, exp.Null) for b in branches):
            # CASE x WHEN NULL never matches in SQL; DECODE would match a NULL x
            branches = [b for b in branches if not isinstance(b.this, exp.Null)]
            if not branches:
                default = e.args.get("default")
                return (self.translate(default), _ATOM) if default is not None else ("NULL", _ATOM)
        numbers = None if subject is None else self._numbers_compared_with_text([subject, *[b.this for b in branches]])
        keyed = numbers is None and subject is not None and self._compares_strings(subject, *[b.this for b in branches])
        if numbers is not None:
            args = [numbers[0]]
        else:
            args = [(self._string_key(subject) if keyed else self.translate(subject)) if subject is not None else "TRUE"]
        for i, branch in enumerate(branches):
            if numbers is not None:
                args.append(numbers[i + 1])
            else:
                args.append(self._string_key(branch.this) if keyed else self.translate(branch.this))
            args.append(self.translate(branch.args["true"]))
        default = e.args.get("default")
        if default is not None:
            args.append(self.translate(default))
        return f"DECODE({', '.join(args)})", _ATOM

    def _cast(self, e: exp.Cast) -> tuple[str, int]:
        target = dt.from_sqlglot(e.to)
        if isinstance(e.this, exp.Null):
            return "NULL", _ATOM
        source = self._type(e.this) or dt.STRING_DEFAULT
        value = self.translate(e.this)
        to_name = e.to.this.name.upper() if isinstance(e.to.this, exp.DataType.Type) else str(e.to.this).upper()
        if isinstance(e, exp.TryCast) and source.is_string and not target.is_string:
            # TRY_CAST returns NULL for text the database cannot parse; the
            # Informatica conversions accept other spellings or fail the row.
            raise UnsupportedSqlError(f"TRY_CAST from text has no exact Informatica equivalent; test the text "
                                      f"with IS_NUMBER / IS_DATE and convert it explicitly: {e.sql()}")
        if target.is_temporal:
            if source.is_temporal:
                return (f"TRUNC({value})", _ATOM) if to_name == "DATE" else (value, _ATOM)
            if isinstance(e.this, exp.Literal) and e.this.is_string:
                literal, fmt = _date_format_for(e.this.this)
                return f"TO_DATE({string_literal(literal)}, '{fmt}')", _ATOM
            if source.is_string:
                raise UnsupportedSqlError(
                    f"CAST of text to {to_name} depends on the text's format, which is not known; use "
                    f"TO_DATE(<text>, '<format>') instead: {e.sql()}")
            raise UnsupportedSqlError(f"Cannot cast a {source.datatype} to a date: {e.sql()}")
        if target.is_string:
            if source.is_temporal:
                if self.dialect == "tsql":
                    # SQL Server's default text form depends on the column type ('Jan  1 2026 12:00AM' for
                    # datetime, '2026-01-01' for date), which the port type does not tell apart.
                    raise UnsupportedSqlError(f"Converting a date to text needs an explicit format; use "
                                              f"CONVERT(VARCHAR(n), <date>, <style>): {e.sql()}")
                return f"TO_CHAR({value}, 'YYYY-MM-DD HH24:MI:SS')", _ATOM
            if source.is_string:
                return (f"SUBSTR({value}, 1, {target.precision})", _ATOM) if target.precision < source.precision else (value, _ATOM)
            return f"TO_CHAR({value})", _ATOM
        if target.datatype == "decimal":
            return f"TO_DECIMAL({value}, {target.scale})", _ATOM
        if target.is_integral:
            function = "TO_BIGINT" if target.datatype == "bigint" else "TO_INTEGER"
            if source.is_temporal:
                raise UnsupportedSqlError(f"Cannot cast a date to a number: {e.sql()}")
            if source.is_integral:
                return f"{function}({value})", _ATOM
            if self.dialect in _HALF_EVEN_FLOAT_CAST and source.datatype in ("double", "real"):
                raise UnsupportedSqlError(
                    f"CAST of a floating-point value to an integer rounds half to even here, which Informatica "
                    f"cannot reproduce; ROUND or TRUNC the value first: {e.sql()}")
            # TO_INTEGER(x) rounds half away from zero; TO_INTEGER(x, TRUE) truncates.
            truncate = self.dialect in _TRUNCATING_INT_CAST
            return (f"{function}({value}, TRUE)" if truncate else f"{function}({value})"), _ATOM
        if target.datatype in ("double", "real"):
            return f"TO_FLOAT({value})", _ATOM
        raise UnsupportedSqlError(f"Unsupported CAST target type: {e.sql()}")

    def _to_char(self, e: exp.ToChar) -> tuple[str, int]:
        """TO_CHAR(x) without a format (Oracle, Snowflake)."""
        sql = e.sql(dialect=self.dialect or None)
        if e.args.get("format") is not None or e.args.get("nlsparam") is not None:
            raise UnsupportedSqlError(f"TO_CHAR with a format is not supported: {sql}")
        if isinstance(e.this, exp.Null):
            return "NULL", _ATOM
        source = self._type(e.this) or dt.STRING_DEFAULT
        if source.is_string:
            return self._t(e.this)
        if source.is_integral or (source.datatype == "decimal" and source.scale == 0):
            return f"TO_CHAR({self.translate(e.this)})", _ATOM
        if source.is_temporal:
            raise UnsupportedSqlError(f"TO_CHAR of a date without a format follows the database session's date "
                                      f"format, which is not known; give the format, e.g. "
                                      f"TO_CHAR(<date>, 'YYYY-MM-DD'): {sql}")
        raise UnsupportedSqlError(f"TO_CHAR of a {source.datatype} without a format writes the number in the "
                                  f"database's own way (e.g. '.5' for 0.5), which Informatica's TO_CHAR does not "
                                  f"reproduce; ROUND/TRUNC it to an integer or convert it explicitly: {sql}")

    # ------------------------------------------------------------------
    # Comparing numbers with text
    # ------------------------------------------------------------------

    def _numbers_compared_with_text(self, items: list[exp.Expression]) -> list[str] | None:
        """When `items` compare numbers with text, each item rendered as a
        number (the database converts the text); None when they do not mix."""
        types = [self._type(i) for i in items]
        number = next((t for t in types if t is not None and t.is_numeric), None)
        if number is None or not any(t is not None and t.is_string for t in types):
            return None
        return [self._number_from_text(i, number) if t is not None and t.is_string else self._wrap(i, _CMP + 1)
                for i, t in zip(items, types)]

    def _number_from_text(self, e: exp.Expression, number: InfaType) -> str:
        """The number the database turns the text `e` into when comparing it
        with a `number`.  Only literals are converted: for other text the
        conversion (and whether it fails) depends on the data."""
        if isinstance(e, exp.Literal) and e.is_string:
            text = e.this.strip()
            # T-SQL converts the text to the number's type: '1.0' does not convert to an int
            integral_only = self.dialect == "tsql" and number.is_integral
            if _NUMERIC_TEXT.fullmatch(text) and not (integral_only and "." in text):
                return format(Decimal(text), "f")
            raise UnsupportedSqlError(f"The text '{e.this}' is compared with a number but does not convert to "
                                      f"one exactly; write it as a number literal")
        raise UnsupportedSqlError(f"{e.sql()} is text compared with a number, which relies on an implicit "
                                  f"conversion; CAST one side explicitly")

    # ------------------------------------------------------------------
    # Type inference
    # ------------------------------------------------------------------

    def _type(self, e: exp.Expression) -> InfaType | None:  # noqa: C901
        """Datatype of `e`; None means NULL (fits any type)."""
        if isinstance(e, exp.Column):
            return self._port_type(e.name)
        if isinstance(e, exp.Literal):
            if e.is_string:
                return dt.string(max(len(e.this), 1))
            text = number_literal(e.this)
            if "e" in e.this.lower():      # 1e6: a float in T-SQL / MySQL, an exact numeric elsewhere
                if self.dialect in ("tsql", "mysql"):
                    return dt.DOUBLE
                whole, _, frac = text.lstrip("-").partition(".")
                return dt.decimal(len(whole) + len(frac), len(frac))
            if "." not in text:
                return dt.INTEGER if abs(int(text)) < 2**31 else (dt.BIGINT if abs(int(text)) < 2**63 else dt.decimal(len(text), 0))
            whole, frac = text.lstrip("-").split(".")
            return dt.decimal(len(whole) + len(frac), len(frac))
        if isinstance(e, exp.Null):
            return None
        if isinstance(e, (exp.Paren, exp.Neg)):
            return self._type(e.this)
        if isinstance(e, (exp.Predicate, exp.Not, exp.Connector, exp.Boolean, exp.Is, exp.In, exp.Between, exp.Escape)):
            return dt.INTEGER
        if isinstance(e, (exp.Add, exp.Sub)):
            lt, rt = self._type(e.left), self._type(e.right)
            if (lt is not None and lt.is_string) or (rt is not None and rt.is_string):   # T-SQL 'a' + 'b'
                parts = [t or dt.string(1) for t in (lt, rt)]
                return dt.string(sum(t.precision for t in parts), any(t.datatype == "nstring" for t in parts))
            if lt is not None and lt.is_temporal:
                return dt.DOUBLE if (isinstance(e, exp.Sub) and rt is not None and rt.is_temporal) else dt.DATETIME
            if rt is not None and rt.is_temporal:
                return dt.DATETIME
            return self._numeric_result(lt, rt, "add")
        if isinstance(e, exp.Mul):
            return self._numeric_result(self._type(e.left), self._type(e.right), "mul")
        if isinstance(e, exp.Div):
            lt, rt = self._type(e.left), self._type(e.right)
            if self._integer_division(e):
                return dt.BIGINT if "bigint" in (lt.datatype, rt.datatype) else dt.INTEGER
            return self._numeric_result(lt, rt, "div")
        if isinstance(e, (exp.Mod, exp.IntDiv)):
            return self._type(e.left)
        if isinstance(e, (exp.DPipe, exp.Concat, exp.ConcatWs)):
            parts = [e.left, e.right] if isinstance(e, exp.DPipe) else list(e.expressions)
            if isinstance(e, exp.ConcatWs):    # the separator appears between every two items
                parts = parts[1:] + [parts[0]] * (len(parts) - 2)

            def width(p: exp.Expression) -> int:
                t = self._type(p) or dt.string(1)
                return t.precision if t.is_string else t.precision + 1     # integers: digits and sign

            total = sum(width(p) for p in parts)
            national = any((self._type(p) or dt.STRING_DEFAULT).datatype == "nstring" for p in parts)
            return dt.string(total, national)
        if isinstance(e, exp.Case):
            branches = [b.args["true"] for b in e.args.get("ifs") or []] + ([e.args["default"]] if e.args.get("default") else [])
            return self._widen_all(branches)
        if isinstance(e, exp.If):
            return self._widen_all([e.args.get("true"), e.args.get("false")])
        if isinstance(e, exp.Coalesce):
            return self._widen_all([e.this] + list(e.expressions))
        if isinstance(e, exp.Nullif):
            return self._type(e.this)
        if isinstance(e, (exp.Greatest, exp.Least)):
            return self._widen_all([e.this] + list(e.expressions))
        if isinstance(e, exp.Convert):
            target = dt.from_sqlglot(e.this)
            style = e.args.get("style")
            if target.is_string and isinstance(style, exp.Literal) and style.this.isdigit() \
                    and int(style.this) in _TSQL_DATE_STYLES:
                return dt.string(min(target.precision, _TSQL_DATE_STYLES[int(style.this)][1]))
            return self._type(exp.Cast(this=e.expression, to=e.this))
        if isinstance(e, (exp.LastDay, exp.DateFromParts)):
            return dt.DATETIME
        if isinstance(e, (exp.Cast, exp.TryCast)):
            target = dt.from_sqlglot(e.to)
            source = self._type(e.this)
            if target.is_string and source is not None and source.is_string and source.precision <= target.precision:
                return source
            return target
        if isinstance(e, (exp.TimeStrToTime, exp.TsOrDsToDate, exp.TsOrDsToTimestamp, exp.TsOrDsToDatetime)):
            return dt.DATETIME
        if isinstance(e, exp.ToChar):
            source = self._type(e.this)
            if source is None or source.is_string:
                return source
            return dt.string(source.precision + 1) if source.is_numeric else dt.STRING_DEFAULT  # digits and sign
        if isinstance(e, (exp.Upper, exp.Lower, exp.Initcap, exp.Trim, exp.Replace)):
            base = self._type(e.this) or dt.STRING_DEFAULT
            return base if base.is_string else dt.STRING_DEFAULT
        if isinstance(e, (exp.Substring, exp.Left, exp.Right)):
            base = self._type(e.this) or dt.STRING_DEFAULT
            return base if base.is_string else dt.STRING_DEFAULT
        if isinstance(e, exp.Pad):
            length = e.expression
            if isinstance(length, exp.Literal) and not length.is_string:
                return dt.string(int(length.this))
            return dt.STRING_DEFAULT
        if isinstance(e, (exp.Length, exp.StrPosition, exp.Year, exp.Month, exp.Day, exp.Extract)):
            return dt.INTEGER
        if isinstance(e, (exp.Abs, exp.Ceil, exp.Floor, exp.Sign)):
            return self._type(e.this) or dt.DOUBLE
        if isinstance(e, exp.Round):
            base = self._type(e.this) or dt.DOUBLE
            decimals = e.args.get("decimals")
            if base.datatype == "decimal" and isinstance(decimals, exp.Literal) and not decimals.is_string:
                return dt.decimal(base.precision, min(base.scale, int(decimals.this)))
            return base
        if isinstance(e, (exp.Sqrt, exp.Ln, exp.Log, exp.Exp, exp.Pow)):
            return dt.DOUBLE
        if isinstance(e, (exp.CurrentDate, exp.CurrentTimestamp, exp.CurrentDatetime, exp.DateAdd, exp.TsOrDsAdd,
                          exp.TimestampAdd, exp.DatetimeAdd, exp.DateSub, exp.TimestampSub, exp.DatetimeSub,
                          exp.DateTrunc, exp.TimestampTrunc, exp.DatetimeTrunc)):
            return dt.DATETIME
        if isinstance(e, (exp.DateDiff, exp.TimestampDiff, exp.DatetimeDiff)):
            return dt.BIGINT
        if isinstance(e, exp.Filter):
            return self._type(e.this)
        if isinstance(e, exp.Count):
            return dt.BIGINT
        if isinstance(e, exp.Sum):
            base = self._type(e.this) or dt.DOUBLE
            if base.is_integral:
                return dt.BIGINT
            if base.datatype == "decimal":
                return dt.decimal(min(base.precision + 10, dt.MAX_DECIMAL_PRECISION), base.scale)
            return dt.DOUBLE
        if isinstance(e, exp.Avg):
            base = self._type(e.this) or dt.DOUBLE
            if self._integer_average(e.this):
                return dt.BIGINT if base.datatype == "bigint" else dt.INTEGER
            if base.datatype in ("double", "real"):
                return dt.DOUBLE
            return dt.decimal(28, max(base.scale, 10))
        if isinstance(e, (exp.Min, exp.Max)):
            return self._type(e.this)
        if isinstance(e, (exp.Median, exp.Stddev, exp.StddevSamp, exp.Variance, exp.WithinGroup)):
            return dt.DOUBLE
        call = self._passthrough_call(e)
        if call is not None:
            return self._passthrough_type(call[0], list(call[1:]))
        return dt.STRING_DEFAULT

    def _passthrough_call(self, e: exp.Expression) -> tuple | None:
        """(NAME, *args) when `e` is an Informatica function written directly
        in the SQL.  Most arrive as exp.Anonymous; DECODE (every dialect) and
        Oracle's TO_DATE are parsed by sqlglot into nodes of their own."""
        if isinstance(e, exp.Anonymous):
            name = str(e.this).upper()
            return (name, *e.expressions) if name in _PASSTHROUGH_FUNCTIONS else None
        if isinstance(e, exp.DecodeCase):
            return ("DECODE", *e.expressions)
        if isinstance(e, exp.StrToDate) and self.dialect == "oracle":
            if e.args.get("format") is None:
                # Oracle then reads the text with the session's NLS_DATE_FORMAT.
                raise UnsupportedSqlError(f"TO_DATE without a format depends on the session's NLS_DATE_FORMAT; "
                                          f"give the format explicitly: {e.sql(dialect='oracle')}")
            # sqlglot converted the Oracle format to strftime; convert it back
            # (Informatica's date formats are Oracle's).
            fmt = Dialect.get_or_raise("oracle").generator().format_time(e)   # quoted SQL literal
            return ("TO_DATE", e.this, exp.Literal.string(fmt[1:-1].replace("''", "'")))
        return None

    def _passthrough_type(self, name: str, args: list[exp.Expression]) -> InfaType | None:
        """Result type of an Informatica function written directly in the SQL."""
        if name in _PASSTHROUGH_TYPES:
            return _PASSTHROUGH_TYPES[name]

        def arg_type(i: int) -> InfaType | None:
            return self._type(args[i]) if i < len(args) else None

        if name == "TO_DECIMAL":
            scale = args[1] if len(args) > 1 else None
            digits = int(scale.this) if isinstance(scale, exp.Literal) and not scale.is_string else 0
            return dt.decimal(dt.MAX_DECIMAL_PRECISION, digits)
        if name == "TRUNC":
            return arg_type(0) or dt.DOUBLE
        if name == "IIF":
            return self._widen_all(args[1:3])
        if name == "DECODE":
            results = args[2::2] + ([args[-1]] if len(args) % 2 == 0 and len(args) > 2 else [])
            return self._widen_all(results)
        if name in ("LPAD", "RPAD"):
            length = args[1] if len(args) > 1 else None
            if isinstance(length, exp.Literal) and not length.is_string:
                return dt.string(int(length.this))
            return dt.STRING_DEFAULT
        if name in ("REPLACESTR", "REPLACECHR"):    # (CaseFlag, InputString, ...)
            base = arg_type(1)
            return dt.string(max(base.precision, 255), base.datatype == "nstring") if base and base.is_string \
                else dt.STRING_DEFAULT
        if name in ("LTRIM", "RTRIM", "SUBSTR", "INITCAP", "REG_EXTRACT", "METAPHONE"):
            base = arg_type(0)
            return base if base is not None and base.is_string else dt.STRING_DEFAULT
        if name == "REG_REPLACE":
            base = arg_type(0)
            return dt.string(max(base.precision, 255), base.datatype == "nstring") if base and base.is_string \
                else dt.STRING_DEFAULT
        if name == "TO_CHAR":
            base = arg_type(0)
            return base if base is not None and base.is_string else dt.string(64)
        return dt.STRING_DEFAULT

    def _widen_all(self, items) -> InfaType | None:
        result: InfaType | None = None
        for item in items:
            if item is None:
                continue
            t = self._type(item)
            if t is None:
                continue
            result = t if result is None else dt.widen(result, t)
        return result

    @staticmethod
    def _numeric_result(lt: InfaType | None, rt: InfaType | None, op: str) -> InfaType:
        lt = lt or rt or dt.INTEGER
        rt = rt or lt
        if not (lt.is_numeric and rt.is_numeric):
            return dt.DOUBLE
        if lt.datatype in ("double", "real") or rt.datatype in ("double", "real"):
            return dt.DOUBLE
        if op == "div":
            return dt.decimal(28, max(lt.scale, rt.scale, 10))
        if lt.is_integral and rt.is_integral:
            return dt.BIGINT if "bigint" in (lt.datatype, rt.datatype) or op == "mul" else dt.INTEGER
        if op == "mul":
            return dt.decimal(min(lt.precision + rt.precision, dt.MAX_DECIMAL_PRECISION), min(lt.scale + rt.scale, 18))
        scale = max(lt.scale, rt.scale)
        integral = max(lt.precision - lt.scale, rt.precision - rt.scale) + 1
        return dt.decimal(min(integral + scale, dt.MAX_DECIMAL_PRECISION), scale)
