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
}

# Functions users may write directly in the SQL because they mean the same in
# Informatica (sqlglot leaves unknown functions as exp.Anonymous).
_PASSTHROUGH_FUNCTIONS = {
    "DECODE", "IIF", "ISNULL", "INSTR", "LPAD", "RPAD", "LTRIM", "RTRIM", "SUBSTR", "REPLACESTR", "REPLACECHR",
    "REG_MATCH", "REG_REPLACE", "REG_EXTRACT", "TO_DATE", "TO_CHAR", "TO_DECIMAL", "TO_INTEGER", "TO_BIGINT",
    "TO_FLOAT", "ADD_TO_DATE", "DATE_DIFF", "GET_DATE_PART", "SET_DATE_PART", "LAST_DAY", "TRUNC", "INITCAP",
    "CHR", "ASCII", "IS_DATE", "IS_NUMBER", "IS_SPACES", "MD5", "CRC32", "METAPHONE", "SOUNDEX", "SYSTIMESTAMP",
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


def like_to_regex(pattern: str, escape: str | None = None) -> str:
    out = []
    i = 0
    while i < len(pattern):
        ch = pattern[i]
        if escape and ch == escape and i + 1 < len(pattern):
            out.append(re.escape(pattern[i + 1]))
            i += 2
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
                 dialect: str | None = None, warn: Callable[[str], None] | None = None):
        self.port_types = {k.upper(): v for k, v in port_types.items()}
        self.allow_aggregates = allow_aggregates
        self.dialect = (dialect or "").lower()
        self._warn = warn or (lambda message: None)
        self._in_aggregate = False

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

    def _unit(self, unit: exp.Expression | None, default: str = "DD") -> str:
        if unit is None:
            return default
        name = unit.name.upper() if isinstance(unit, exp.Expression) else str(unit).upper()
        try:
            return _DATE_UNITS[name]
        except KeyError:
            raise UnsupportedSqlError(f"Unsupported date part '{name}'") from None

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
        return self._wrap(left, _CMP + 1), self._wrap(right, _CMP + 1)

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
            if lt is not None and lt.is_temporal:
                if isinstance(e, exp.Sub) and rt is not None and rt.is_temporal:
                    return f"DATE_DIFF({self._args(e.left, e.right)}, 'DD')", _ATOM
                if rt is not None and rt.is_numeric:
                    amount = self._wrap(e.right, _UNARY) if isinstance(e, exp.Add) else f"-{self._wrap(e.right, _UNARY)}"
                    return f"ADD_TO_DATE({self.translate(e.left)}, 'DD', {amount})", _ATOM
            if rt is not None and rt.is_temporal and isinstance(e, exp.Add) and lt is not None and lt.is_numeric:
                return f"ADD_TO_DATE({self.translate(e.right)}, 'DD', {self.translate(e.left)})", _ATOM
        for cls, (op, prec) in _ARITHMETIC.items():
            if type(e) is cls:
                return f"{self._wrap(e.left, prec)} {op} {self._wrap(e.right, prec + 1)}", prec
        if isinstance(e, exp.Mod):
            return self._func("MOD", e.left, e.right)
        if isinstance(e, exp.IntDiv):
            return f"TRUNC({self._wrap(e.left, _MUL)} / {self._wrap(e.right, _MUL + 1)})", _ATOM
        if isinstance(e, exp.DPipe):
            return f"{self._wrap(e.left, _CONCAT)} || {self._wrap(e.right, _CONCAT + 1)}", _CONCAT
        if isinstance(e, exp.Concat):
            return " || ".join(self._wrap(a, _CONCAT + 1) for a in e.expressions), _CONCAT
        if isinstance(e, exp.ConcatWs):
            sep, *items = e.expressions
            separator = self._wrap(sep, _CONCAT + 1)
            return f" || {separator} || ".join(self._wrap(a, _CONCAT + 1) for a in items), _CONCAT
        if isinstance(e, exp.Between):
            target = self._wrap(e.this, _CMP + 1)
            temporal = (self._type(e.this) or dt.STRING_DEFAULT).is_temporal
            low = self._coerce_to_date(e.args["low"]) if temporal else self._wrap(e.args["low"], _CMP + 1)
            high = self._coerce_to_date(e.args["high"]) if temporal else self._wrap(e.args["high"], _CMP + 1)
            return f"({target} >= {low} AND {target} <= {high})", _ATOM
        if isinstance(e, exp.In):
            if e.args.get("query") is not None or e.args.get("unnest") is not None:
                raise UnsupportedSqlError(
                    f"IN (subquery) can only be pushed into a source qualifier filter: {e.sql()}")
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
        if isinstance(e, (exp.Greatest, exp.Least)):
            name = "GREATEST" if isinstance(e, exp.Greatest) else "LEAST"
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
            return f"REPLACESTR(1, {self._args(e.this, e.expression, e.args.get('replacement') or exp.Literal.string(''))})", _ATOM
        if isinstance(e, exp.StrPosition):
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
        if isinstance(e, exp.CurrentDate):
            return "TRUNC(SYSDATE)", _ATOM
        if isinstance(e, (exp.CurrentTimestamp, exp.CurrentDatetime)):
            return "SYSDATE", _ATOM
        for cls, part in ((exp.Year, "YYYY"), (exp.Month, "MM"), (exp.Day, "DD")):
            if type(e) is cls:
                return f"GET_DATE_PART({self.translate(e.this)}, '{part}')", _ATOM
        if isinstance(e, exp.Extract):
            return f"GET_DATE_PART({self.translate(e.expression)}, '{self._unit(e.this)}')", _ATOM
        if isinstance(e, (exp.DateAdd, exp.TsOrDsAdd, exp.TimestampAdd, exp.DatetimeAdd)):
            return f"ADD_TO_DATE({self.translate(e.this)}, '{self._unit(e.args.get('unit'))}', {self.translate(e.expression)})", _ATOM
        if isinstance(e, (exp.DateSub, exp.TimestampSub, exp.DatetimeSub)):
            return f"ADD_TO_DATE({self.translate(e.this)}, '{self._unit(e.args.get('unit'))}', -{self._wrap(e.expression, _UNARY)})", _ATOM
        if isinstance(e, (exp.DateDiff, exp.TimestampDiff, exp.DatetimeDiff)):
            return f"DATE_DIFF({self.translate(e.this)}, {self.translate(e.expression)}, '{self._unit(e.args.get('unit'))}')", _ATOM
        if isinstance(e, (exp.DateTrunc, exp.TimestampTrunc, exp.DatetimeTrunc)):
            unit = e.args.get("unit")
            return f"TRUNC({self.translate(e.this)}, '{self._unit(unit)}')", _ATOM
        if isinstance(e, (exp.TimeStrToTime, exp.TsOrDsToDate, exp.TsOrDsToTimestamp, exp.TsOrDsToDatetime)):
            # Implicit text-to-date conversions sqlglot inserts (e.g. T-SQL DATEDIFF arguments).
            source = self._type(e.this) or dt.STRING_DEFAULT
            if source.is_temporal:
                return self._t(e.this)
            if isinstance(e.this, exp.Literal) and e.this.is_string:
                literal, fmt = _date_format_for(e.this.this)
                return f"TO_DATE({string_literal(literal)}, '{fmt}')", _ATOM
            self._warn(f"{e.this.sql()} is converted to a date assuming the format YYYY-MM-DD HH24:MI:SS")
            return f"TO_DATE({self.translate(e.this)}, 'YYYY-MM-DD HH24:MI:SS')", _ATOM

        # --- aggregates ------------------------------------------------
        if isinstance(e, exp.Filter) and isinstance(e.this, exp.AggFunc):
            condition = e.expression.this if isinstance(e.expression, exp.Where) else e.expression
            return self._aggregate_function(e.this, condition)
        if isinstance(e, exp.WithinGroup):
            return self._percentile(e)
        if isinstance(e, exp.AggFunc):
            return self._aggregate_function(e, None)

        if isinstance(e, exp.Anonymous):
            name = str(e.this).upper()
            if name in _PASSTHROUGH_FUNCTIONS:
                return self._func(name, *e.expressions)
            raise UnsupportedSqlError(f"Function {name}() has no known Informatica equivalent")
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
        return self._aggregate(name, e, argument, condition)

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
        regex = like_to_regex(pattern.this, escape_char)
        if isinstance(e, exp.ILike):
            regex = "(?i)" + regex
        return f"REG_MATCH({self.translate(e.this)}, {string_literal(regex)})", _ATOM

    def _case(self, e: exp.Case) -> tuple[str, int]:
        subject = e.this
        args = [self.translate(subject) if subject is not None else "TRUE"]
        for branch in e.args.get("ifs") or []:
            args.append(self.translate(branch.this))
            args.append(self.translate(branch.args["true"]))
        default = e.args.get("default")
        if default is not None:
            args.append(self.translate(default))
        return f"DECODE({', '.join(args)})", _ATOM

    def _cast(self, e: exp.Cast) -> tuple[str, int]:
        target = dt.from_sqlglot(e.to)
        source = self._type(e.this) or dt.STRING_DEFAULT
        value = self.translate(e.this)
        to_name = e.to.this.name.upper() if isinstance(e.to.this, exp.DataType.Type) else str(e.to.this).upper()
        if target.is_temporal:
            if source.is_temporal:
                return (f"TRUNC({value})", _ATOM) if to_name == "DATE" else (value, _ATOM)
            if isinstance(e.this, exp.Literal) and e.this.is_string:
                literal, fmt = _date_format_for(e.this.this)
                return f"TO_DATE({string_literal(literal)}, '{fmt}')", _ATOM
            if source.is_string:
                fmt = "YYYY-MM-DD" if to_name == "DATE" else "YYYY-MM-DD HH24:MI:SS"
                self._warn(f"CAST({e.this.sql()} AS {to_name}) assumes the text is formatted as {fmt}")
                return f"TO_DATE({value}, '{fmt}')", _ATOM
            raise UnsupportedSqlError(f"Cannot cast a {source.datatype} to a date: {e.sql()}")
        if target.is_string:
            if source.is_temporal:
                fmt = "YYYY-MM-DD" if source == dt.DATETIME and to_name == "DATE" else "YYYY-MM-DD HH24:MI:SS"
                return f"TO_CHAR({value}, '{fmt}')", _ATOM
            if source.is_string:
                return (f"SUBSTR({value}, 1, {target.precision})", _ATOM) if target.precision < source.precision else (value, _ATOM)
            return f"TO_CHAR({value})", _ATOM
        if target.datatype == "decimal":
            return f"TO_DECIMAL({value}, {target.scale})", _ATOM
        if target.datatype in ("integer", "small integer"):
            return f"TO_INTEGER({value})", _ATOM
        if target.datatype == "bigint":
            return f"TO_BIGINT({value})", _ATOM
        if target.datatype in ("double", "real"):
            return f"TO_FLOAT({value})", _ATOM
        raise UnsupportedSqlError(f"Unsupported CAST target type: {e.sql()}")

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
            if lt is not None and lt.is_temporal:
                return dt.DOUBLE if (isinstance(e, exp.Sub) and rt is not None and rt.is_temporal) else dt.DATETIME
            if rt is not None and rt.is_temporal:
                return dt.DATETIME
            return self._numeric_result(lt, rt, "add")
        if isinstance(e, exp.Mul):
            return self._numeric_result(self._type(e.left), self._type(e.right), "mul")
        if isinstance(e, exp.Div):
            return self._numeric_result(self._type(e.left), self._type(e.right), "div")
        if isinstance(e, (exp.Mod, exp.IntDiv)):
            return self._type(e.left)
        if isinstance(e, (exp.DPipe, exp.Concat, exp.ConcatWs)):
            parts = [e.left, e.right] if isinstance(e, exp.DPipe) else list(e.expressions)
            total = sum((self._type(p) or dt.string(1)).precision for p in parts)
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
        if isinstance(e, (exp.Cast, exp.TryCast)):
            target = dt.from_sqlglot(e.to)
            source = self._type(e.this)
            if target.is_string and source is not None and source.is_string and source.precision <= target.precision:
                return source
            return target
        if isinstance(e, (exp.TimeStrToTime, exp.TsOrDsToDate, exp.TsOrDsToTimestamp, exp.TsOrDsToDatetime)):
            return dt.DATETIME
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
            return dt.DOUBLE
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
            if base.datatype in ("double", "real"):
                return dt.DOUBLE
            return dt.decimal(28, max(base.scale, 10))
        if isinstance(e, (exp.Min, exp.Max)):
            return self._type(e.this)
        if isinstance(e, (exp.Median, exp.Stddev, exp.StddevSamp, exp.Variance, exp.WithinGroup)):
            return dt.DOUBLE
        if isinstance(e, exp.Anonymous):
            return dt.STRING_DEFAULT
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
