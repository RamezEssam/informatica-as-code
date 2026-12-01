"""PowerCenter transformation datatypes and conversions from native SQL types."""

from __future__ import annotations

from dataclasses import dataclass

from sqlglot import exp


@dataclass(frozen=True)
class InfaType:
    """A PowerCenter transformation datatype (what TRANSFORMFIELD carries)."""

    datatype: str
    precision: int
    scale: int = 0

    @property
    def is_string(self) -> bool:
        return self.datatype in ("string", "nstring", "text", "ntext")

    @property
    def is_numeric(self) -> bool:
        return self.datatype in ("integer", "small integer", "bigint", "decimal", "double", "real")

    @property
    def is_integral(self) -> bool:
        return self.datatype in ("integer", "small integer", "bigint")

    @property
    def is_temporal(self) -> bool:
        return self.datatype == "date/time"


STRING_DEFAULT = InfaType("string", 255)
INTEGER = InfaType("integer", 10)
SMALL_INTEGER = InfaType("small integer", 5)
BIGINT = InfaType("bigint", 19)
DOUBLE = InfaType("double", 15)
REAL = InfaType("real", 7)
DATETIME = InfaType("date/time", 29, 9)
DECIMAL_DEFAULT = InfaType("decimal", 28, 10)

MAX_DECIMAL_PRECISION = 38
MAX_STRING_PRECISION = 104_857_600


def decimal(precision: int | None, scale: int | None) -> InfaType:
    precision = precision or 28
    precision = max(1, min(precision, MAX_DECIMAL_PRECISION))
    scale = max(0, min(scale or 0, precision))
    return InfaType("decimal", precision, scale)


def string(length: int | None, national: bool = False) -> InfaType:
    length = length or 255
    return InfaType("nstring" if national else "string", max(1, min(length, MAX_STRING_PRECISION)))


# ---------------------------------------------------------------------------
# Native (database) type -> transformation type.
# Covers the SQL Server and Oracle type names used in DDL files.
# ---------------------------------------------------------------------------

_STRING_TYPES = {"char", "varchar", "varchar2", "text", "string", "character", "character varying", "clob", "long", "uniqueidentifier", "xml", "sysname"}
_NSTRING_TYPES = {"nchar", "nvarchar", "nvarchar2", "ntext", "nclob"}
_DATE_TYPES = {"date", "datetime", "datetime2", "smalldatetime", "datetimeoffset", "time", "timestamp", "timestamptz", "timestamp with time zone", "timestamp without time zone"}
_BINARY_TYPES = {"binary", "varbinary", "image", "blob", "raw", "long raw", "bytea", "rowversion"}


def from_native(native: str, precision: int | None = None, scale: int | None = None) -> InfaType:
    """Map a native column type (as written in CREATE TABLE) to a port type."""
    name = native.strip().lower()
    if name in _NSTRING_TYPES:
        return string(precision or (4000 if name in ("ntext", "nclob") else 255), national=True)
    if name in _STRING_TYPES:
        if name == "uniqueidentifier":
            return string(38)
        return string(precision or (4000 if name in ("text", "clob", "long", "xml") else 255))
    if name in ("bit", "boolean", "bool"):
        return string(1) if name == "bit" else INTEGER
    if name == "tinyint" or name == "smallint":
        return SMALL_INTEGER
    if name in ("int", "integer", "int4", "mediumint"):
        return INTEGER
    if name in ("bigint", "int8"):
        return BIGINT
    if name in ("decimal", "numeric", "number", "dec"):
        if precision is None:
            return DOUBLE if name == "number" else decimal(18, 0)
        return decimal(precision, scale)
    if name in ("money",):
        return decimal(19, 4)
    if name in ("smallmoney",):
        return decimal(10, 4)
    if name in ("float", "double", "double precision", "binary_double", "float8"):
        if name == "float" and precision is not None and precision <= 24:
            return REAL
        return DOUBLE
    if name in ("real", "binary_float", "float4"):
        return REAL
    if name in _DATE_TYPES:
        return DATETIME
    if name in _BINARY_TYPES:
        return InfaType("binary", precision or 4000)
    raise ValueError(f"Unsupported native column type '{native}'")


def from_sqlglot(dtype: exp.DataType) -> InfaType:
    """Map a sqlglot DataType (e.g. the target of a CAST) to a port type."""
    params = [p for p in dtype.expressions if isinstance(p, exp.DataTypeParam)]
    values: list[int] = []
    for p in params:
        try:
            values.append(int(p.this.name))
        except (TypeError, ValueError, AttributeError):
            values.append(None)  # e.g. VARCHAR(MAX)
    precision = values[0] if values else None
    scale = values[1] if len(values) > 1 else None
    name = dtype.this.name.lower() if isinstance(dtype.this, exp.DataType.Type) else str(dtype.this).lower()
    aliases = {"nvarchar": "nvarchar", "nchar": "nchar", "varchar": "varchar", "char": "char", "text": "text",
               "int": "int", "bigint": "bigint", "smallint": "smallint", "tinyint": "tinyint", "decimal": "decimal",
               "double": "double", "float": "float", "date": "date", "datetime": "datetime", "datetime2": "datetime2",
               "timestamp": "timestamp", "timestamptz": "timestamptz", "time": "time", "boolean": "boolean",
               "money": "money", "binary": "binary", "varbinary": "varbinary", "uniqueidentifier": "uniqueidentifier",
               "bit": "bit", "real": "real", "smallmoney": "smallmoney", "datetimeoffset": "datetimeoffset",
               "smalldatetime": "smalldatetime"}
    native = aliases.get(name, name)
    if native == "decimal" and precision is None:
        return DECIMAL_DEFAULT
    return from_native(native, precision, scale)


def widen(a: InfaType, b: InfaType) -> InfaType:
    """The smallest type able to hold values of both `a` and `b`."""
    if a == b:
        return a
    if a.is_string and b.is_string:
        national = "nstring" in (a.datatype, b.datatype)
        return string(max(a.precision, b.precision), national)
    if a.is_numeric and b.is_numeric:
        if "double" in (a.datatype, b.datatype) or "real" in (a.datatype, b.datatype):
            return DOUBLE
        if a.is_integral and b.is_integral:
            order = ["small integer", "integer", "bigint"]
            return a if order.index(a.datatype) >= order.index(b.datatype) else b
        scale = max(a.scale, b.scale)
        integral = max(a.precision - a.scale, b.precision - b.scale)
        return decimal(min(integral + scale, MAX_DECIMAL_PRECISION), scale)
    if a.is_temporal and b.is_temporal:
        return DATETIME
    if a.datatype == b.datatype == "binary":
        return InfaType("binary", max(a.precision, b.precision))
    # Incompatible families: the database would convert one side implicitly,
    # by rules a mapping cannot reproduce exactly.
    from logical.errors import UnsupportedSqlError
    raise UnsupportedSqlError(f"Cannot combine a {a.datatype} with a {b.datatype} value without an explicit "
                              "CAST (in UNION branches, CASE/COALESCE results or join keys)")
