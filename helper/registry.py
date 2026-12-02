"""Catalog of the source and target tables that already exist in the
PowerCenter folder.

The catalog is read from ``CREATE TABLE`` scripts.  It is only used to
resolve and validate column references and to give ports the right
datatypes; no SOURCE/TARGET definitions are emitted from it.

Scripts exported by a database tool (for example Oracle's DBMS_METADATA or
SQL Developer DDL) are accepted as they are: the ``CREATE INDEX``,
``ALTER``, ``COMMENT`` and ``GRANT`` statements around the tables are
skipped, and constraint states and physical attributes the parser does not
read (``ENABLE``, ``USING INDEX``, ``STORAGE``, ``TABLESPACE``, ...) are left
out of the table definitions.
"""

from __future__ import annotations

import logging
from contextlib import contextmanager
from dataclasses import dataclass, field

from sqlglot import exp, parse_one
from sqlglot.dialects.dialect import Dialect
from sqlglot.errors import ParseError
from sqlglot.tokens import Token, TokenType

from informatica.datatypes import InfaType, from_native


@dataclass
class TableField:
    field_name: str
    field_dtype: str                       # native type, e.g. "nvarchar"
    precision: int | None = None
    scale: int | None = None
    nullable: bool = True

    @property
    def infa_type(self) -> InfaType:
        return from_native(self.field_dtype, self.precision, self.scale)


@dataclass
class TableSchema:
    table_name: str                        # exact name of the definition in the repository
    schema: str | None = None              # schema / owner the DDL names (e.g. "DEV" in "DEV"."T")
    fields: list[TableField] = field(default_factory=list)

    def field(self, name: str) -> TableField | None:
        wanted = name.lower()
        return next((f for f in self.fields if f.field_name.lower() == wanted), None)


class RegistryProvider:
    """Reads source and target table definitions from DDL files.

    Each file may contain several ``CREATE TABLE`` statements, separated by
    ``;`` or by the legacy ``--####`` marker.  Index, ALTER, COMMENT and GRANT
    statements are skipped; any other statement is an error.
    """

    def __init__(self, sources_file: str, targets_file: str, seperator: str = "--####", dialect: str | None = None):
        self.sources_file = sources_file
        self.targets_file = targets_file
        self.seperator = seperator
        self.dialect = dialect
        self.sources: dict[str, TableSchema] = self._read(sources_file)
        self.targets: dict[str, TableSchema] = self._read(targets_file)

    # ------------------------------------------------------------------
    # Lookups (case-insensitive)
    # ------------------------------------------------------------------

    def source(self, name: str) -> TableSchema | None:
        return self.sources.get(name.upper())

    def target(self, name: str) -> TableSchema | None:
        return self.targets.get(name.upper())

    def sqlglot_schema(self) -> dict[str, dict[str, str]]:
        """Source tables as a sqlglot schema mapping (lower-cased names)."""
        return {
            table.table_name.lower(): {f.field_name.lower(): f.field_dtype for f in table.fields}
            for table in self.sources.values()
        }

    # ------------------------------------------------------------------
    # Parsing
    # ------------------------------------------------------------------

    def _read(self, path: str) -> dict[str, TableSchema]:
        with open(path, "r", encoding="utf-8") as f:
            text = f.read()
        dialect = Dialect.get_or_raise(self.dialect)
        tables: dict[str, TableSchema] = {}
        for chunk in text.split(self.seperator):
            if not chunk.strip():
                continue
            for tokens in _statements(dialect.tokenize(chunk)):
                words = [t.text.upper() for t in tokens[:4]]
                if _is_skipped_statement(words):
                    continue
                statement_sql = chunk[tokens[0].start:tokens[-1].end + 1]
                if words[:2] != ["CREATE", "TABLE"] and words != ["CREATE", "GLOBAL", "TEMPORARY", "TABLE"]:
                    raise ValueError(f"{path}: only CREATE TABLE statements are allowed, got: {statement_sql[:80]}")
                try:
                    with _quiet_sqlglot():
                        statement = parse_one(statement_sql, read=self.dialect)
                except ParseError:
                    statement = None
                if not (isinstance(statement, exp.Create) and isinstance(statement.this, exp.Schema)):
                    # Exported DDL the parser does not read whole (or only as an opaque
                    # command): keep only what defines the columns.
                    statement = parse_one(_column_definitions_only(chunk, tokens), read=self.dialect)
                table = self._parse_table(statement, path, _written_types(tokens))
                key = table.table_name.upper()
                if key in tables:
                    raise ValueError(f"Table '{table.table_name}' is defined twice in {path}")
                tables[key] = table
        return tables

    @staticmethod
    def _parse_table(statement: exp.Expression, path: str,
                     written_types: dict[str, str] | None = None) -> TableSchema:
        if not isinstance(statement, exp.Create) or statement.kind != "TABLE":
            raise ValueError(f"{path}: only CREATE TABLE statements are allowed, got: {statement.sql()[:80]}")
        schema = statement.this
        if not isinstance(schema, exp.Schema):
            raise ValueError(f"{path}: CREATE TABLE without a column list: {statement.sql()[:80]}")
        table_name = schema.this.name
        fields: list[TableField] = []
        for col in schema.expressions:
            if not isinstance(col, exp.ColumnDef):
                continue  # table-level constraints
            kind = col.args.get("kind")
            if kind is None:
                raise ValueError(f"{path}: column '{col.name}' of '{table_name}' has no datatype")
            if isinstance(kind.this, exp.DataType.Type):
                native = kind.this.name.lower()
                if kind.this == exp.DataType.Type.USERDEFINED:
                    native = kind.args.get("kind", "").lower()
            else:
                native = str(kind.this).lower()
            if native == "decimal" and (written_types or {}).get(col.name.upper()) == "NUMBER":
                native = "number"         # sqlglot reads Oracle's NUMBER as DECIMAL
            params: list[int | None] = []
            for p in kind.expressions:
                if isinstance(p.this, exp.Star):
                    params.append(38)     # Oracle NUMBER(*, s): the maximum precision
                    continue
                try:
                    params.append(int(p.this.name if isinstance(p.this, exp.Expression) else p.this))
                except (TypeError, ValueError):
                    params.append(None)  # MAX
            not_null = any(isinstance(c.kind, (exp.NotNullColumnConstraint, exp.PrimaryKeyColumnConstraint))
                           and not (isinstance(c.kind, exp.NotNullColumnConstraint) and c.kind.args.get("allow_null"))
                           for c in col.constraints)
            fields.append(TableField(
                field_name=col.name,
                field_dtype=_NATIVE_NAMES.get(native, native),
                precision=params[0] if params else None,
                scale=params[1] if len(params) > 1 else None,
                nullable=not not_null,
            ))
            fields[-1].infa_type  # validate the type early
        return TableSchema(table_name=table_name, schema=schema.this.db or None, fields=fields)


# sqlglot normalises some type names; map them back to the native spelling.
_NATIVE_NAMES = {
    "double": "float",
    "timestamp": "datetime2",
    "smallint": "smallint",
    "boolean": "bit",
    "uuid": "uniqueidentifier",
}


# ---------------------------------------------------------------------------
# Reading exported DDL scripts
# ---------------------------------------------------------------------------

# Statements found next to the tables in exported scripts; they define nothing
# the catalog needs.
_SKIPPED_STATEMENTS = (
    ("CREATE", "INDEX"), ("CREATE", "UNIQUE", "INDEX"), ("CREATE", "BITMAP", "INDEX"),
    ("ALTER",), ("COMMENT",), ("GRANT",),
)
# Words that end a column's datatype and start its constraints or options.
_COLUMN_OPTION_WORDS = {
    "NOT", "NULL", "DEFAULT", "CONSTRAINT", "PRIMARY", "UNIQUE", "CHECK", "REFERENCES", "ENABLE", "DISABLE",
    "COLLATE", "GENERATED", "INVISIBLE", "VISIBLE", "ENCRYPT", "SORT", "IDENTITY", "AS",
}
# Words that start a table-level element of the column list.
_TABLE_CONSTRAINT_WORDS = {"CONSTRAINT", "PRIMARY", "UNIQUE", "FOREIGN", "CHECK", "SUPPLEMENTAL", "PERIOD"}


@contextmanager
def _quiet_sqlglot():
    """Silence sqlglot's 'falling back to a Command' warning: such statements
    are read again from their column definitions."""
    logger = logging.getLogger("sqlglot")
    level = logger.level
    logger.setLevel(logging.ERROR)
    try:
        yield
    finally:
        logger.setLevel(level)


def _statements(tokens: list[Token]) -> list[list[Token]]:
    """`tokens` split at semicolons (a SQL*Plus ``/`` line between statements is dropped)."""
    statements: list[list[Token]] = []
    current: list[Token] = []
    for token in tokens:
        if token.token_type == TokenType.SEMICOLON:
            if current:
                statements.append(current)
            current = []
        elif token.token_type == TokenType.SLASH and not current:
            continue
        else:
            current.append(token)
    if current:
        statements.append(current)
    return statements


def _is_skipped_statement(words: list[str]) -> bool:
    return any(tuple(words[:len(prefix)]) == prefix for prefix in _SKIPPED_STATEMENTS)


def _column_elements(tokens: list[Token]) -> tuple[int, list[list[Token]]]:
    """Index of the column list's opening parenthesis, and the tokens of each
    comma-separated element inside it."""
    start = next((i for i, t in enumerate(tokens) if t.token_type == TokenType.L_PAREN), None)
    if start is None:
        return -1, []
    elements: list[list[Token]] = [[]]
    depth = 0
    for token in tokens[start:]:
        if token.token_type == TokenType.L_PAREN:
            depth += 1
            if depth == 1:
                continue
        elif token.token_type == TokenType.R_PAREN:
            depth -= 1
            if depth == 0:
                break
        elif token.token_type == TokenType.COMMA and depth == 1:
            elements.append([])
            continue
        elements[-1].append(token)
    return start, [e for e in elements if e]


def _column_parts(element: list[Token]) -> tuple[list[Token], bool] | None:
    """(datatype tokens, NOT NULL?) of a column definition; None for a
    table-level constraint."""
    if len(element) < 2 or element[0].text.upper() in _TABLE_CONSTRAINT_WORDS:
        return None
    depth = 0
    type_end = len(element)
    for i, token in enumerate(element[1:], start=1):
        if token.token_type == TokenType.L_PAREN:
            depth += 1
        elif token.token_type == TokenType.R_PAREN:
            depth -= 1
        elif depth == 0 and token.text.upper() in _COLUMN_OPTION_WORDS:
            type_end = i
            break
    words = [t.text.upper() for t in element[type_end:]]
    not_null = any(words[i:i + 2] in (["NOT", "NULL"], ["PRIMARY", "KEY"]) for i in range(len(words)))
    return element[1:type_end], not_null


def _column_definitions_only(text: str, tokens: list[Token]) -> str:
    """The CREATE TABLE statement with each column reduced to its name,
    datatype and NOT NULL, without table constraints or physical options."""
    start, elements = _column_elements(tokens)
    if start < 0:
        return text[tokens[0].start:tokens[-1].end + 1]
    columns = []
    for element in elements:
        parts = _column_parts(element)
        if parts is None or not parts[0]:
            continue
        type_tokens, not_null = parts
        name = text[element[0].start:element[0].end + 1]
        datatype = text[type_tokens[0].start:type_tokens[-1].end + 1]
        columns.append(f"{name} {datatype}" + (" NOT NULL" if not_null else ""))
    header = text[tokens[0].start:tokens[start].start]
    return header + "(\n  " + ",\n  ".join(columns) + "\n)"


def _written_types(tokens: list[Token]) -> dict[str, str]:
    """Upper-cased column name -> the first word of its datatype as written."""
    _, elements = _column_elements(tokens)
    written: dict[str, str] = {}
    for element in elements:
        parts = _column_parts(element)
        if parts is not None and parts[0]:
            written[element[0].text.upper()] = parts[0][0].text.upper()
    return written
