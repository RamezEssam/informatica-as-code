"""Compile a SELECT statement into a PowerCenter mapping plan.

Pipeline
--------
1. Parse with sqlglot and *qualify* the query against the source catalog:
   every column gets its table alias, ``*`` and ordinal references are
   expanded, ``USING`` becomes ``ON`` and unknown tables/columns are
   rejected.
2. Compile the qualified tree recursively.  Each relation in scope is a
   ``Stream``: the plan node currently producing its rows plus a map from
   ``(alias, column)`` (and from already-computed expressions) to the port
   of that node holding the value.  Column references are rewritten to port
   names through that map, so two columns with the same name coming from
   different tables can never be confused.
3. Each clause becomes the matching PowerCenter transformation:

   ==================  =====================================================
   table in FROM       Source instance + Source Qualifier; WHERE/ON
                       predicates local to the table are pushed into the
                       qualifier's Source Filter as native SQL
   JOIN                Joiner (key expressions computed in an Expression
                       first when they are not plain columns)
   WHERE / HAVING      Filter
   GROUP BY / aggs     Aggregator
   AGG(DISTINCT x)     one sorted pipeline split into branches joined back
                       by sorted-input Joiners on NULL-safe group keys
   window functions    Sorter + Expression with variable ports; aggregates
                       over a whole partition or peer group: sorted
                       Aggregator keyed by a row counter, joined back
   SELECT list         Expression
   DISTINCT            Source Qualifier "Select Distinct" or Aggregator
   ORDER BY            Sorter
   LIMIT / OFFSET      Expression row counter + Filter
   UNION [ALL]         Union (+ Aggregator for UNION)
   INTERSECT / EXCEPT  Aggregators + Joiner (+ Filter)
   CTE / subquery      compiled inline at every reference
   ==================  =====================================================

Constructs without a faithful equivalent raise ``UnsupportedSqlError``.
"""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from typing import Callable

from sqlglot import exp, parse_one
from sqlglot.errors import OptimizeError, ParseError
from sqlglot.optimizer.qualify import qualify

from helper.registry import RegistryProvider, TableSchema
from informatica import datatypes as dt
from informatica.datatypes import InfaType
from informatica.expressions import PADDED_COMPARISONS, ExpressionTranslator, string_key, string_keys_active
from logical import plan as P
from logical.errors import InvalidSqlError, UnsupportedSqlError
from logical.plan import Plan, PlanNode, Port, sanitize_name, unique_port_name


# ============================================================================
# Small AST helpers
# ============================================================================


def _arg(e: exp.Expression, name: str):
    """sqlglot renamed some arg keys (``from`` -> ``from_``); accept both."""
    value = e.args.get(name)
    return value if value is not None else e.args.get(name + "_")


def _conjuncts(e: exp.Expression | None) -> list[exp.Expression]:
    if e is None:
        return []
    if isinstance(e, exp.Paren) and isinstance(e.this, exp.And):
        return _conjuncts(e.this)
    if isinstance(e, exp.And):
        return _conjuncts(e.left) + _conjuncts(e.right)
    return [e]


def _and(terms: list[exp.Expression]) -> exp.Expression:
    result = terms[0]
    for t in terms[1:]:
        result = exp.And(this=result, expression=t)
    return result


def _has_subquery(e: exp.Expression) -> bool:
    return e.find(exp.Select, exp.Subquery, exp.Exists) is not None


def _eliminate_join_marks(tree: exp.Expression) -> None:
    """Rewrite Oracle's (+) outer joins into explicit LEFT JOINs.

    Runs on the qualified tree (every column names its table alias).  In
    each query block, the WHERE conditions holding (+) columns of a table
    become the ON clause of a LEFT JOIN of that table; the block's other
    tables keep their comma joins and WHERE conditions, which then apply
    after the outer join as they do in Oracle.  Uses Oracle cannot give a
    meaning to, or that have none in a mapping, are rejected.
    """
    blocks: list[exp.Select] = []
    for column in tree.find_all(exp.Column):
        if not column.args.get("join_mark"):
            continue
        select = column.find_ancestor(exp.Select)
        where = column.find_ancestor(exp.Where)
        if select is None or where is None or where.parent is not select:
            raise UnsupportedSqlError(f"(+) is only supported in WHERE conditions: {column.sql(dialect='oracle')}")
        if not any(select is b for b in blocks):
            blocks.append(select)
    for select in blocks:
        _rewrite_join_marks(select)


def _rewrite_join_marks(select: exp.Select) -> None:
    def marked(term: exp.Expression) -> list[exp.Column]:
        return [c for c in term.find_all(exp.Column) if c.args.get("join_mark")]

    from_key = "from_" if select.args.get("from_") is not None else "from"
    from_ = select.args.get(from_key)
    joins = list(select.args.get("joins") or [])
    for join in joins:
        if any(join.args.get(k) for k in ("on", "using", "side", "kind", "method")):
            raise UnsupportedSqlError(f"(+) cannot be combined with JOIN syntax in the same query; write the "
                                      f"outer join as LEFT JOIN ... ON instead: {join.sql(dialect='oracle')}")
    items = [from_.this] + [j.this for j in joins]
    aliases = [item.alias_or_name.lower() for item in items]

    on_terms: dict[str, list[exp.Expression]] = {}
    depends: dict[str, set[str]] = {}
    remaining: list[exp.Expression] = []
    for term in _conjuncts(select.args["where"].this):
        columns = marked(term)
        if not columns:
            remaining.append(term)
            continue
        if term.find(exp.Or, exp.In) is not None or _has_subquery(term):
            raise UnsupportedSqlError(f"A condition with (+) cannot use OR, IN or a subquery: {term.sql(dialect='oracle')}")
        tables = {c.table for c in columns}
        if len(tables) > 1:
            raise UnsupportedSqlError(f"(+) marks columns of more than one table in one condition: {term.sql(dialect='oracle')}")
        table = tables.pop()
        refs = {c.table for c in term.find_all(exp.Column)}
        if not refs <= set(aliases):
            raise UnsupportedSqlError(f"(+) conditions on a column of an outer query are not supported: "
                                      f"{term.sql(dialect='oracle')}")
        for column in columns:
            column.set("join_mark", False)
        on_terms.setdefault(table, []).append(term)
        depends.setdefault(table, set()).update(refs - {table})

    for table, deps in depends.items():
        if not deps:
            raise UnsupportedSqlError(f"The (+) conditions on {table} do not join it to another table: "
                                      f"{_and(on_terms[table]).sql(dialect='oracle')}")

    # Preserved tables first (in their written order), then each outer-joined
    # table once every table its conditions reference is joined.
    order = [a for a in aliases if a not in on_terms]
    pending = [a for a in aliases if a in on_terms]
    while pending:
        ready = next((a for a in pending if depends[a] <= set(order)), None)
        if ready is None:
            raise UnsupportedSqlError(f"The (+) conditions outer-join {', '.join(pending)} to each other in a "
                                      "circle; at least one table must be preserved")
        order.append(ready)
        pending.remove(ready)

    item_of = dict(zip(aliases, items))
    new_joins = []
    for alias in order[1:]:
        item = item_of[alias].pop()
        if alias in on_terms:
            new_joins.append(exp.Join(this=item, on=_and(on_terms[alias]), side="LEFT"))
        else:
            new_joins.append(exp.Join(this=item))
    select.set(from_key, exp.From(this=item_of[order[0]].pop()))
    select.set("joins", new_joins)
    select.set("where", exp.Where(this=_and(remaining)) if remaining else None)


def _is_agg(e: exp.Expression) -> bool:
    if isinstance(e, exp.WithinGroup):
        return True
    if isinstance(e, exp.Filter) and isinstance(e.this, exp.AggFunc):
        return True
    return isinstance(e, exp.AggFunc) and not isinstance(e.parent, (exp.WithinGroup, exp.Filter))


def _aggregates(e: exp.Expression) -> list[exp.Expression]:
    """Top-level aggregate calls in `e`, excluding window functions themselves
    (``SUM(x) OVER ()``) but including aggregates nested in a window spec."""
    found: list[exp.Expression] = []

    def visit(node: exp.Expression, under_window_func: bool) -> None:
        if isinstance(node, exp.Window):
            func = node.this
            for child in func.iter_expressions() if isinstance(func, exp.Expression) else []:
                visit(child, False)
            for p in node.args.get("partition_by") or []:
                visit(p, False)
            if node.args.get("order"):
                visit(node.args["order"], False)
            return
        if isinstance(node, (exp.Select, exp.Subquery)):
            return
        if _is_agg(node):
            found.append(node)
            return
        for child in node.iter_expressions():
            visit(child, False)

    visit(e, False)
    return found


def _substitute(e: exp.Expression, fn: Callable[[exp.Expression], exp.Expression | None]) -> exp.Expression:
    """Copy `e`, replacing every node for which `fn` returns a replacement
    (children of a replaced node are not visited)."""
    root = e.copy()

    def visit(node: exp.Expression) -> exp.Expression:
        replacement = fn(node)
        if replacement is not None:
            return replacement
        for key, value in list(node.args.items()):
            if isinstance(value, exp.Expression):
                node.set(key, visit(value))
            elif isinstance(value, list):
                node.set(key, [visit(v) if isinstance(v, exp.Expression) else v for v in value])
        return node

    return visit(root)


def _port_ref(name: str) -> exp.Column:
    return exp.Column(this=exp.Identifier(this=name, quoted=False))


def _average(total: str, count: str, result: InfaType) -> str:
    """total / count; an integer result type means the dialect's AVG truncates."""
    return f"TRUNC({total} / {count})" if result.is_integral else f"{total} / {count}"


def _is_constant(e: exp.Expression) -> bool:
    return isinstance(e, (exp.Literal, exp.Null, exp.Boolean))


def _datatype_for(t: InfaType) -> exp.DataType:
    """A sqlglot DataType whose translation yields `t` (used to build casts)."""
    if t.datatype == "nstring":
        return exp.DataType.build(f"NVARCHAR({t.precision})")
    if t.is_string:
        return exp.DataType.build(f"VARCHAR({t.precision})")
    if t.datatype == "decimal":
        return exp.DataType.build(f"DECIMAL({t.precision}, {t.scale})")
    if t.datatype == "bigint":
        return exp.DataType.build("BIGINT")
    if t.is_integral:
        return exp.DataType.build("INT")
    if t.datatype in ("double", "real"):
        return exp.DataType.build("DOUBLE")
    if t.is_temporal:
        return exp.DataType.build("TIMESTAMP")
    raise UnsupportedSqlError(f"Cannot convert to {t.datatype}")


class _VariableBuilder:
    """Appends LOCAL VARIABLE ports to an Expression.  PowerCenter evaluates
    variable ports top to bottom, so a port referring to one appended later
    reads that port's value from the previous row."""

    def __init__(self, node: PlanNode, taken: set[str]):
        self.node, self.taken = node, taken

    def __call__(self, base: str, typ: InfaType, expression: str | Callable[[str], str]) -> str:
        """Add a variable; `expression` may be a function of the port's own name."""
        name = unique_port_name(f"v_{base}", self.taken)
        port = Port(name, typ, P.VARIABLE, expression="")
        self.node.ports.append(port)
        port.expression = expression(name) if callable(expression) else expression
        return name

    def set(self, name: str, expression: str) -> None:
        self.node.port(name).expression = expression


# Databases where NULL sorts before any value in ascending order.
_NULLS_LOW_DIALECTS = {"tsql", "mysql", "sqlite", "spark", "databricks", "hive", "bigquery", "duckdb", ""}


# ============================================================================
# Compilation state
# ============================================================================


@dataclass
class SqInfo:
    node: PlanNode
    table: TableSchema
    alias: str
    filters: list[str] = field(default_factory=list)


@dataclass
class Stream:
    """Rows flowing out of `node`, and how SQL references map to its ports."""

    node: PlanNode
    cols: dict[tuple[str, str], str] = field(default_factory=dict)  # (alias, column) -> port
    exprs: dict[str, str] = field(default_factory=dict)             # expression SQL -> port
    extra: list[str] = field(default_factory=list)                  # other ports to carry along
    sq: dict[str, SqInfo] = field(default_factory=dict)              # alias -> its source qualifier
    null_supplying: set[str] = field(default_factory=set)
    grouped: bool = False                                           # after GROUP BY

    def visible_ports(self) -> list[Port]:
        wanted = {p.upper() for p in list(self.cols.values()) + list(self.exprs.values()) + self.extra}
        return [p for p in self.node.output_ports() if p.name.upper() in wanted]

    def with_node(self, node: PlanNode) -> "Stream":
        return replace(self, node=node, cols=dict(self.cols), exprs=dict(self.exprs), extra=list(self.extra),
                       sq=dict(self.sq), null_supplying=set(self.null_supplying))

    def aliases(self) -> set[str]:
        return {a for a, _ in self.cols}


@dataclass
class QueryResult:
    """Output of a (sub)query: ordered named columns and the node producing them."""

    node: PlanNode
    columns: list[tuple[str, str]]          # (column name, port)
    hidden: list[str] = field(default_factory=list)

    def ports(self) -> list[Port]:
        names = [p for _, p in self.columns] + self.hidden
        seen, result = set(), []
        for n in names:
            if n.upper() not in seen:
                seen.add(n.upper())
                result.append(self.node.port(n))
        return result


# ============================================================================
# Compiler
# ============================================================================


class MappingCompiler:
    """Compiles one SELECT statement into a `Plan` writing to one target."""

    def __init__(self, registry: RegistryProvider, dialect: str | None = None, dbd_name: str = "",
                 source_ref_format: str = "{name}", target_ref_format: str = "{name}",
                 case_insensitive: bool = False, dbd_by_schema: dict[str, str] | None = None):
        self.registry = registry
        self.dialect = dialect
        # DBD of the sources: per schema (owner) of the table, else `dbd_name`
        self.dbd_name = dbd_name
        self.dbd_by_schema = {k.upper(): v for k, v in (dbd_by_schema or {}).items()}
        self.source_ref_format = source_ref_format
        self.target_ref_format = target_ref_format
        # the database compares strings case-insensitively (e.g. a *_CI_* SQL Server collation)
        self.case_insensitive = case_insensitive
        # string comparisons, grouping and joins go through keys (case folded / trailing spaces dropped)
        self.string_keys = string_keys_active(dialect, case_insensitive)
        self.plan = Plan()

    # ------------------------------------------------------------------
    # Entry point
    # ------------------------------------------------------------------

    def compile(self, sql: str, target_name: str) -> Plan:
        self.plan = Plan()
        self._used_schemas: set[str] = set()
        tree = self._prepare(sql)
        result = self._query(tree, {}, sanitize_name(target_name).upper())
        self._target(result, target_name)
        unused = sorted(set(self.dbd_by_schema) - self._used_schemas)
        if unused:
            self._warn(f"No source of the query is in schema(s) {', '.join(unused)}; their --dbd setting is unused")
        for node in self.plan.nodes.values():
            if node.kind == P.JOINER and self.case_insensitive:
                node.attributes["Case Sensitive String Comparison"] = "NO"
        wide = sorted({f"{n.name}.{p.name}" for n in self.plan.nodes.values() if n.kind not in (P.SOURCE, P.TARGET)
                       for p in n.ports if p.type.datatype == "decimal" and p.type.precision > 15})
        if wide:
            self._warn(f"{len(wide)} decimal port(s) have more than 15 digits (e.g. {wide[0]}); enable 'Enable high "
                       "precision' in the session, otherwise PowerCenter computes them as double (15 digits)")
        return self.plan

    def _prepare(self, sql: str) -> exp.Expression:
        try:
            tree = parse_one(sql, read=self.dialect)
        except ParseError as error:
            raise InvalidSqlError(f"Cannot parse the query: {error}") from None
        if not isinstance(tree, exp.Query):
            raise UnsupportedSqlError("Only SELECT statements (optionally with WITH / UNION) are supported")
        # Treat quoted and unquoted simple identifiers alike: PowerCenter and
        # the catalog are case-insensitive, sqlglot would otherwise keep
        # "QUOTED" names case-sensitive.
        for ident in tree.find_all(exp.Identifier):
            if ident.quoted and ident.this.replace("_", "").isalnum():
                ident.set("quoted", False)
        try:
            tree = qualify(tree, dialect=self.dialect, schema=self.registry.sqlglot_schema(),
                           quote_identifiers=False, identify=False, validate_qualify_columns=True)
        except OptimizeError as error:
            raise InvalidSqlError(f"Query does not match the source catalog: {error}") from None
        # qualify() normalises identifiers the dialect's way (upper case for
        # Oracle / Snowflake, lower case for most others).  The compiler works
        # on lower-case names and resolves real names through the catalog.
        for ident in tree.find_all(exp.Identifier):
            ident.set("this", ident.this.lower())
        _eliminate_join_marks(tree)
        return tree

    def _warn(self, message: str) -> None:
        if message not in self.plan.warnings:
            self.plan.warnings.append(message)

    def _translator(self, node_or_types, allow_aggregates: bool = False,
                    null_count_as_zero: bool = False) -> ExpressionTranslator:
        types = node_or_types if isinstance(node_or_types, dict) else {p.name: p.type for p in node_or_types.ports}
        return ExpressionTranslator(types, allow_aggregates=allow_aggregates, dialect=self.dialect, warn=self._warn,
                                    case_insensitive=self.case_insensitive, null_count_as_zero=null_count_as_zero)

    def _key_text(self, port: str, t: InfaType) -> str:
        """Expression text of the value the database compares for `port`."""
        return string_key(port, self.dialect, self.case_insensitive) if t.is_string and self.string_keys else port

    def _key_expr(self, e: exp.Expression) -> exp.Expression:
        """sqlglot form of `_key_text` (for expressions computed later)."""
        if (self.dialect or "").lower() in PADDED_COMPARISONS:
            e = exp.Trim(this=e, position="TRAILING")
        if self.case_insensitive:
            e = exp.Upper(this=e)
        return e

    def _string_key_ports(self, stream: Stream, ports: list[str], name: str) -> tuple[Stream, dict[str, str]]:
        """Compute comparison keys for the string `ports` (when strings
        compare by key); returns the stream and {port: key port}."""
        if not self.string_keys:
            return stream, {}
        types = {p.name: p.type for p in stream.node.ports}
        strings = [p for p in dict.fromkeys(ports) if types[p].is_string]
        if not strings:
            return stream, {}
        stream = stream.with_node(stream.node)
        stream.extra = list(dict.fromkeys(stream.extra + list(ports)))
        stream, keys = self._compute(stream, [(f"KEY_{p}", (self._key_text(p, types[p]), types[p])) for p in strings],
                                     name)
        return stream, dict(zip(strings, keys))

    # ------------------------------------------------------------------
    # Queries
    # ------------------------------------------------------------------

    def _with(self, e: exp.Expression, ctes: dict) -> dict:
        with_ = _arg(e, "with")
        if with_ is None:
            return ctes
        if with_.args.get("recursive"):
            raise UnsupportedSqlError("Recursive CTEs are not supported")
        scope = dict(ctes)
        for cte in with_.expressions:
            # A CTE body sees the CTEs defined before it (and the outer ones).
            scope[cte.alias.lower()] = (cte.this, dict(scope))
        return scope

    def _query(self, e: exp.Expression, ctes: dict, label: str) -> QueryResult:
        ctes = self._with(e, ctes)
        if isinstance(e, exp.Select):
            return self._select(e, ctes, label)
        if isinstance(e, (exp.Union, exp.Intersect, exp.Except)):
            return self._set_operation(e, ctes, label)
        if isinstance(e, exp.Subquery):
            result = self._query(e.this, ctes, label)
            return self._order_limit(result, e, label, select=None)
        raise UnsupportedSqlError(f"Unsupported query: {type(e).__name__}")

    # ------------------------------------------------------------------
    # SELECT
    # ------------------------------------------------------------------

    def _select(self, select: exp.Select, ctes: dict, label: str) -> QueryResult:
        for clause in ("qualify", "laterals", "pivots", "windows", "connect", "match", "into", "prewhere"):
            if select.args.get(clause):
                raise UnsupportedSqlError(f"{clause.upper()} clauses are not supported")
        distinct = select.args.get("distinct")
        if distinct is not None and distinct.args.get("on"):
            raise UnsupportedSqlError("DISTINCT ON is not supported")
        from_ = _arg(select, "from")
        if from_ is None:
            raise UnsupportedSqlError("A query without FROM has no source to read from; "
                                      "a mapping needs at least one source table")
        if from_.expressions:
            raise UnsupportedSqlError("Multiple FROM expressions are not supported")

        joins = list(select.args.get("joins") or [])
        items = [from_.this] + [j.this for j in joins]
        aliases = [self._item_alias(item) for item in items]
        if len(set(aliases)) != len(aliases):
            raise InvalidSqlError(f"Duplicate table alias in FROM: {aliases}")
        kinds = [self._join_kind(j) for j in joins]
        null_supplying = self._null_supplying(aliases, kinds)
        alias_set = set(aliases)

        # ---- classify WHERE conjuncts ---------------------------------
        where = select.args.get("where")
        where_terms = _conjuncts(where.this) if where else []
        join_extra: dict[int, list[exp.Expression]] = {}
        post_where: list[exp.Expression] = []
        sq_pushed: list[exp.Expression] = []
        for term in where_terms:
            if _has_subquery(term):
                self._check_native_subqueries(term, ctes)
            refs = self._refs(term, alias_set)
            if len(refs) == 1:
                alias = next(iter(refs))
                index = aliases.index(alias)
                if self._is_physical(items[index], ctes) and alias not in null_supplying:
                    sq_pushed.append(term)
                post_where.append(term)
                continue
            if (len(refs) == 2 and isinstance(term, exp.EQ) and not _has_subquery(term)
                    and not (refs & null_supplying)):
                left_refs = self._refs(term.left, alias_set)
                right_refs = self._refs(term.right, alias_set)
                if len(left_refs) == 1 and len(right_refs) == 1 and left_refs != right_refs:
                    later = max(aliases.index(next(iter(left_refs))), aliases.index(next(iter(right_refs))))
                    if kinds[later - 1] in ("INNER", "CROSS"):
                        join_extra.setdefault(later - 1, []).append(term)
                        continue
            post_where.append(term)

        # ---- which columns does this SELECT need from each relation ----
        pushed_ids = {id(n) for t in sq_pushed for n in t.walk()}
        needed: dict[str, list[str]] = {a: [] for a in aliases}
        for column in select.find_all(exp.Column):
            if id(column) in pushed_ids or column.table not in alias_set:
                continue
            if column.find_ancestor(exp.Select) is not select:
                continue
            if column.name not in needed[column.table]:
                needed[column.table].append(column.name)

        # SELECT DISTINCT over one table's plain columns -> Source Qualifier "Select Distinct".
        sq_distinct = bool(
            distinct is not None and not joins and self._is_physical(items[0], ctes)
            and len(sq_pushed) == len(where_terms) and not select.args.get("group")
            and not select.args.get("having") and not select.find(exp.Window)
            and all(isinstance(i.unalias(), exp.Column) for i in select.expressions)
            and not any(_aggregates(i) for i in select.expressions)
        )
        if sq_distinct:
            needed[aliases[0]] = [i.unalias().name for i in select.expressions]
            order = select.args.get("order")
            if order is not None:
                for o in order.expressions:
                    for c in o.find_all(exp.Column):
                        if c.table == aliases[0] and c.name not in needed[aliases[0]]:
                            raise InvalidSqlError("ORDER BY items must appear in the select list with SELECT DISTINCT")

        # ---- FROM / JOIN ----------------------------------------------
        branches = [self._from_item(item, alias, ctes, needed[alias], label, sq_distinct and i == 0)
                    for i, (item, alias) in enumerate(zip(items, aliases))]
        stream = branches[0]
        for i, join in enumerate(joins):
            stream = self._join(stream, branches[i + 1], join, kinds[i], join_extra.get(i, []), label)

        # ---- WHERE ----------------------------------------------------
        stream = self._filter(stream, post_where, f"FIL_{label}")

        # ---- GROUP BY / aggregates / HAVING ---------------------------
        group = select.args.get("group")
        having = select.args.get("having")
        order = select.args.get("order")
        if group is not None and any(group.args.get(k) for k in ("rollup", "cube", "grouping_sets", "totals")):
            raise UnsupportedSqlError("ROLLUP / CUBE / GROUPING SETS are not supported")
        agg_sources = list(select.expressions) + ([having.this] if having else []) + \
            ([o.this for o in order.expressions] if order else [])
        if group is not None or having is not None or any(_aggregates(e) for e in agg_sources):
            stream = self._aggregate(stream, select, label)
            if having is not None:
                stream = self._filter(stream, [having.this], f"FIL_{label}_HAVING")

        # ---- window functions -----------------------------------------
        window_sources = list(select.expressions) + ([o.this for o in order.expressions] if order else [])
        windows: list[exp.Window] = []
        for e in window_sources:
            for w in e.find_all(exp.Window):
                if w.find_ancestor(exp.Select) is select and w.sql() not in {x.sql() for x in windows}:
                    windows.append(w)
        if windows:
            stream = self._window(stream, windows, label)

        # ---- SELECT list (+ hidden ORDER BY keys) ---------------------
        result, sort_keys = self._project(stream, select, label, distinct is not None)

        # ---- DISTINCT -------------------------------------------------
        if distinct is not None and not sq_distinct:
            result = self._distinct(result, f"AGG_{label}_DISTINCT")

        return self._order_limit(result, select, label, select=select, sort_keys=sort_keys)

    @staticmethod
    def _item_alias(item: exp.Expression) -> str:
        if isinstance(item, (exp.Table, exp.Subquery)):
            alias = item.alias_or_name
            if not alias:
                raise InvalidSqlError("Every derived table needs an alias")
            return alias.lower()
        raise UnsupportedSqlError(f"Unsupported FROM item: {item.sql()}")

    def _is_physical(self, item: exp.Expression, ctes: dict) -> bool:
        return isinstance(item, exp.Table) and item.name.lower() not in ctes

    @staticmethod
    def _join_kind(join: exp.Join) -> str:
        if join.args.get("method"):
            raise UnsupportedSqlError(f"{join.args['method']} joins are not supported")
        side = (join.side or "").upper()
        kind = (join.kind or "").upper()
        if kind in ("SEMI", "ANTI", "ASOF") or join.args.get("using"):
            raise UnsupportedSqlError(f"Unsupported join: {join.sql()}")
        if isinstance(join.this, exp.Lateral) or kind in ("APPLY",):
            raise UnsupportedSqlError("LATERAL / APPLY joins are not supported")
        if side in ("LEFT", "RIGHT", "FULL"):
            return side
        if kind == "CROSS" or join.args.get("on") is None:
            return "CROSS"
        return "INNER"

    @staticmethod
    def _null_supplying(aliases: list[str], kinds: list[str]) -> set[str]:
        result: set[str] = set()
        seen = {aliases[0]}
        for alias, kind in zip(aliases[1:], kinds):
            if kind == "LEFT":
                result.add(alias)
            elif kind == "RIGHT":
                result |= seen
            elif kind == "FULL":
                result |= seen | {alias}
            seen.add(alias)
        return result

    @staticmethod
    def _refs(e: exp.Expression, aliases: set[str]) -> set[str]:
        """Aliases of the enclosing SELECT that `e` references (also from
        inside correlated subqueries)."""
        return {c.table for c in e.find_all(exp.Column) if c.table in aliases}

    # ------------------------------------------------------------------
    # FROM items
    # ------------------------------------------------------------------

    def _from_item(self, item: exp.Expression, alias: str, ctes: dict, needed: list[str], label: str,
                   select_distinct: bool) -> Stream:
        if isinstance(item, exp.Table):
            name = item.name.lower()
            if name in ctes:
                body, scope = ctes[name]
                return self._derived(self._query(body, scope, alias.upper()), alias)
            return self._physical(item, alias, needed, select_distinct)
        if isinstance(item, exp.Subquery):
            return self._derived(self._query(item.this, ctes, alias.upper()), alias)
        raise UnsupportedSqlError(f"Unsupported FROM item: {item.sql()}")

    def _dbd_for(self, table: TableSchema, table_expr: exp.Table) -> str:
        """DBD the source definition of `table` lives under: the one given for
        its schema (from the DDL, else from the query), else the default."""
        schema = (table.schema or table_expr.db or "").upper()
        if schema and schema in self.dbd_by_schema:
            self._used_schemas.add(schema)
            return self.dbd_by_schema[schema]
        if not self.dbd_name and self.dbd_by_schema:
            where = f"schema {schema}" if schema else "no schema"
            raise InvalidSqlError(f"No DBD given for source {table.table_name} ({where}); add --dbd "
                                  f"{schema or '<DBD>'}{'=<DBD>' if schema else ''} or a default --dbd <DBD>")
        return self.dbd_name

    def _derived(self, result: QueryResult, alias: str) -> Stream:
        cols = {(alias, name): port for name, port in result.columns}
        return Stream(node=result.node, cols=cols)

    def _physical(self, table_expr: exp.Table, alias: str, needed: list[str], select_distinct: bool) -> Stream:
        table = self.registry.source(table_expr.name)
        if table is None:
            raise InvalidSqlError(f"Table '{table_expr.name}' is not in the source catalog")
        ref_name = self.source_ref_format.format(name=table.table_name)
        source = self.plan.add(P.SOURCE, ref_name, ref_name=ref_name, object_name=table.table_name,
                               dbd_name=self._dbd_for(table, table_expr),
                               ports=[Port(f.field_name, f.infa_type, P.OUTPUT) for f in table.fields])
        fields = [table.field(n) for n in needed]
        if any(f is None for f in fields):
            missing = [n for n, f in zip(needed, fields) if f is None]
            raise InvalidSqlError(f"Unknown column(s) {missing} in table {table.table_name}")
        if not fields:
            fields = [table.fields[0]]   # a source qualifier needs at least one port
        if not select_distinct:
            fields = [f for f in table.fields if f in fields]  # keep table order
        sq = self.plan.add(P.SOURCE_QUALIFIER, f"SQ_{ref_name}", associated_source=source.name,
                           ports=[Port(f.field_name, f.infa_type, P.INPUT_OUTPUT) for f in fields],
                           attributes={"Select Distinct": "YES" if select_distinct else "NO"})
        self.plan.link(source, sq, [(f.field_name, f.field_name) for f in fields])
        info = SqInfo(node=sq, table=table, alias=alias)
        return Stream(node=sq, cols={(alias, f.field_name.lower()): f.field_name for f in fields},
                      sq={alias: info})

    # ------------------------------------------------------------------
    # Rewriting SQL expressions onto ports
    # ------------------------------------------------------------------

    def _rewrite(self, e: exp.Expression, stream: Stream) -> exp.Expression:
        def fn(node: exp.Expression) -> exp.Expression | None:
            if isinstance(node, (exp.Select, exp.Subquery, exp.Exists)):
                raise UnsupportedSqlError(
                    f"Subqueries are only supported in FROM, or in WHERE when they can run inside a single "
                    f"table's source filter: {e.sql()}")
            if stream.exprs and not _is_constant(node) and not isinstance(node, exp.Column):
                port = stream.exprs.get(node.sql())
                if port is not None:
                    return _port_ref(port)
            if isinstance(node, exp.Column):
                if isinstance(node.this, exp.Star):
                    raise UnsupportedSqlError(f"Unexpanded * in {e.sql()}")
                port = stream.cols.get((node.table, node.name.lower())) or stream.exprs.get(node.sql())
                if port is None:
                    if stream.grouped:
                        raise InvalidSqlError(
                            f"Column {node.sql()} must appear in the GROUP BY clause or be used in an aggregate")
                    raise InvalidSqlError(f"Cannot resolve column {node.sql()}")
                return _port_ref(port)
            if stream.grouped and _is_agg(node):
                raise AssertionError(f"internal error: aggregate {node.sql()} was not computed")
            if isinstance(node, exp.Window):
                raise AssertionError(f"internal error: window {node.sql()} was not computed")
            return None

        return _substitute(e, fn)

    # ------------------------------------------------------------------
    # Generic building blocks
    # ------------------------------------------------------------------

    def _passthrough(self, stream: Stream, kind: str, name: str, attributes: dict | None = None) -> Stream:
        node = self.plan.add(kind, name, attributes=dict(attributes or {}),
                             ports=[Port(p.name, p.type, P.INPUT_OUTPUT) for p in stream.visible_ports()])
        self.plan.link(stream.node, node, [(p.name, p.name) for p in node.ports])
        return stream.with_node(node)

    def _compute(self, stream: Stream, items: list[tuple[str, exp.Expression | tuple[str, InfaType]]],
                 name: str) -> tuple[Stream, list[str]]:
        """Pass `stream` through an Expression adding computed output ports.
        Items are (base port name, rewritten expression) or (base, (text, type))."""
        new = self._passthrough(stream, P.EXPRESSION, name)
        taken = {p.name.upper() for p in new.node.ports}
        translator = self._translator(new.node)
        names = []
        for base, expression in items:
            port_name = unique_port_name(base, taken)
            if isinstance(expression, tuple):
                text, typ = expression
            else:
                text, typ = translator.translate(expression), translator.type_of(expression)
            new.node.ports.append(Port(port_name, typ, P.OUTPUT, expression=text))
            new.extra.append(port_name)
            names.append(port_name)
        return new, names

    def _ensure_ports(self, stream: Stream, expressions: list[exp.Expression], name: str,
                      base: str) -> tuple[Stream, list[str]]:
        """Ports holding each (rewritten) expression, computing the ones that
        are not already plain port references."""
        rewritten = [self._rewrite(e, stream) for e in expressions]
        to_compute = [(i, r) for i, r in enumerate(rewritten) if not isinstance(r, exp.Column)]
        ports: list[str | None] = [r.name if isinstance(r, exp.Column) else None for r in rewritten]
        if to_compute:
            stream, names = self._compute(stream, [(f"{base}{i + 1}", r) for i, r in to_compute], name)
            for (i, _), port in zip(to_compute, names):
                ports[i] = port
        return stream, ports  # type: ignore[return-value]

    def _filter(self, stream: Stream, terms: list[exp.Expression], name: str) -> Stream:
        remaining: list[exp.Expression] = []
        for term in terms:
            refs = self._refs(term, stream.aliases())
            if len(refs) == 1:
                alias = next(iter(refs))
                info = stream.sq.get(alias)
                if info is not None and alias not in stream.null_supplying:
                    self._push_source_filter(info, term)
                    continue
            if _has_subquery(term):
                raise UnsupportedSqlError(
                    "Subqueries in WHERE are only supported when they reference a single outer table, which "
                    f"lets them run inside that table's source filter: {term.sql()}")
            remaining.append(term)
        if not remaining:
            return stream
        new = self._passthrough(stream, P.FILTER, name)
        condition = self._rewrite(_and(remaining), stream)
        new.node.attributes["Filter Condition"] = self._translator(new.node).translate(condition)
        return new

    def _check_native_subqueries(self, term: exp.Expression, ctes: dict) -> None:
        """A subquery pushed into a Source Filter runs in the database: it may
        only read tables that exist there."""
        if term.find(exp.With) is not None:
            raise UnsupportedSqlError(f"WITH inside a WHERE subquery is not supported: {term.sql()}")
        for table in term.find_all(exp.Table):
            if table.name.lower() in ctes:
                raise UnsupportedSqlError(
                    f"The subquery reads the CTE '{table.name}', which does not exist in the database where the "
                    f"source filter runs; reference the source table, or join the CTE instead: {term.sql()}")
            if self.registry.source(table.name) is None:
                raise InvalidSqlError(f"Table '{table.name}' is not in the source catalog")

    @staticmethod
    def _subquery_source(column: exp.Column) -> exp.Expression | None:
        """The FROM/JOIN item of the innermost enclosing SELECT that `column`'s
        qualifier names (None: the column belongs to the outer query)."""
        node = column.parent
        while node is not None:
            if isinstance(node, exp.Select):
                from_ = _arg(node, "from")
                items = ([from_.this] if from_ is not None else []) + [j.this for j in node.args.get("joins") or []]
                for item in items:
                    if item.alias_or_name.lower() == column.table:
                        return item
            node = node.parent
        return None

    def _push_source_filter(self, info: SqInfo, term: exp.Expression) -> None:
        sql = term.copy()
        nested = _has_subquery(sql)
        # Outer columns are qualified with the table name; an inner item
        # named the same way would capture them, so it gets another alias.
        renamed: dict[int, str] = {}
        taken = {t.alias_or_name.lower() for t in sql.find_all(exp.Table, exp.Subquery)}
        for item in list(sql.find_all(exp.Table, exp.Subquery)):
            if item.alias_or_name.lower() == info.table.table_name.lower():
                renamed[id(item)] = unique_port_name(f"{item.alias_or_name}_sub", taken).lower()
        for column in list(sql.find_all(exp.Column)):
            inner = self._subquery_source(column) if nested else None
            if inner is not None:
                # a column of a table the subquery reads: its catalog spelling
                table = self.registry.source(inner.name) if isinstance(inner, exp.Table) else None
                field_def = table.field(column.name) if table is not None else None
                if field_def is not None:
                    column.set("this", exp.Identifier(this=field_def.field_name, quoted=False))
                if id(inner) in renamed:
                    column.set("table", exp.Identifier(this=renamed[id(inner)], quoted=False))
                continue
            if column.table != info.alias:
                continue
            field_def = info.table.field(column.name)
            if field_def is None:
                raise InvalidSqlError(f"Unknown column {column.sql()}")
            column.set("this", exp.Identifier(this=field_def.field_name, quoted=False))
            column.set("table", exp.Identifier(this=info.table.table_name, quoted=False) if nested else None)
        for item in list(sql.find_all(exp.Table, exp.Subquery)):
            if id(item) in renamed:
                item.set("alias", exp.TableAlias(this=exp.Identifier(this=renamed[id(item)], quoted=False)))
        for table_expr in sql.find_all(exp.Table):
            table = self.registry.source(table_expr.name)
            if table is not None:
                table_expr.set("this", exp.Identifier(this=table.table_name, quoted=False))
        info.filters.append(sql.sql(dialect=self.dialect))
        filters = info.filters
        info.node.attributes["Source Filter"] = filters[0] if len(filters) == 1 else \
            " AND ".join(f"({f})" for f in filters)

    # ------------------------------------------------------------------
    # JOIN
    # ------------------------------------------------------------------

    def _join(self, left: Stream, right: Stream, join: exp.Join, kind: str, extra: list[exp.Expression],
              label: str) -> Stream:
        left_aliases, right_aliases = left.aliases(), right.aliases()
        all_aliases = left_aliases | right_aliases
        terms = _conjuncts(join.args.get("on")) + extra
        keys: list[tuple[exp.Expression, exp.Expression]] = []
        left_filter, right_filter, left_guard, right_guard, post = [], [], [], [], []
        for term in terms:
            if _has_subquery(term):
                raise UnsupportedSqlError(f"Subqueries in a join condition are not supported: {term.sql()}")
            refs = self._refs(term, all_aliases)
            in_left, in_right = refs & left_aliases, refs & right_aliases
            if not in_right and in_left:
                (left_filter if kind in ("INNER", "CROSS", "RIGHT") else left_guard).append(term)
            elif not in_left and in_right:
                (right_filter if kind in ("INNER", "CROSS", "LEFT") else right_guard).append(term)
            elif not refs:
                (post if kind in ("INNER", "CROSS") else (right_guard if kind == "RIGHT" else left_guard)).append(term)
            else:
                pair = self._key_pair(term, left_aliases, right_aliases)
                if pair is not None:
                    keys.append(pair)
                elif kind in ("INNER", "CROSS"):
                    post.append(term)
                else:
                    raise UnsupportedSqlError(
                        f"{kind} JOIN conditions must be equalities between the two sides: {term.sql()}")
        if not keys:
            if kind not in ("INNER", "CROSS"):
                raise UnsupportedSqlError(f"A {kind} JOIN needs at least one equality between the two sides")
            keys = [(exp.Literal.number(1), exp.Literal.number(1))]   # cross join on a constant key

        left = self._filter(left, left_filter, f"FIL_{label}_PRE_JOIN")
        right = self._filter(right, right_filter, f"FIL_{label}_PRE_JOIN")

        # Conditions on the preserved side of an outer join cannot filter it;
        # instead the join key is nulled out where they fail, so those rows
        # find no match (the Joiner never matches NULL keys).
        def guarded(expression: exp.Expression, guards: list[exp.Expression]) -> exp.Expression:
            if not guards:
                return expression
            return exp.If(this=_and(guards), true=expression, false=exp.Null())

        left_keys = [guarded(l, left_guard) for l, _ in keys]
        right_keys = [guarded(r, right_guard) for _, r in keys]
        left_keys, right_keys = self._align_key_types(left, right, left_keys, right_keys)
        left, left_ports = self._ensure_ports(left, left_keys, f"EXP_{label}_JOIN_KEYS", "JOIN_KEY")
        right, right_ports = self._ensure_ports(right, right_keys, f"EXP_{label}_JOIN_KEYS", "JOIN_KEY")

        master, detail = (left, right) if kind == "RIGHT" else (right, left)
        master_keys, detail_keys = (left_ports, right_ports) if kind == "RIGHT" else (right_ports, left_ports)
        join_type = {"INNER": "Normal Join", "CROSS": "Normal Join", "LEFT": "Master Outer Join",
                     "RIGHT": "Master Outer Join", "FULL": "Full Outer Join"}[kind]

        right_label = sanitize_name("_".join(sorted(right_aliases)).upper())
        node = self.plan.add(P.JOINER, f"JNR_{label}_{right_label}", attributes={"Join Type": join_type})
        taken: set[str] = set()
        renamed: dict[int, dict[str, str]] = {}
        for side, port_type in ((detail, P.INPUT_OUTPUT), (master, P.MASTER)):
            mapping = {}
            ports = side.visible_ports()
            key_names = {k.upper() for k in (master_keys if side is master else detail_keys)}
            ports += [p for p in side.node.output_ports() if p.name.upper() in key_names and p not in ports]
            for p in ports:
                new_name = unique_port_name(p.name, taken)
                node.ports.append(Port(new_name, p.type, port_type))
                mapping[p.name] = new_name
            renamed[id(side)] = mapping
            self.plan.link(side.node, node, list(mapping.items()))
        conditions = [f"{renamed[id(master)][m]} = {renamed[id(detail)][d]}" for m, d in zip(master_keys, detail_keys)]
        node.attributes["Join Condition"] = " AND ".join(conditions)

        merged = Stream(node=node)
        for side in (left, right):
            mapping = renamed[id(side)]
            merged.cols.update({key: mapping[port] for key, port in side.cols.items() if port in mapping})
            merged.exprs.update({key: mapping[port] for key, port in side.exprs.items() if port in mapping})
            merged.sq.update(side.sq)
            merged.null_supplying |= side.null_supplying
        if kind == "LEFT":
            merged.null_supplying |= right_aliases
        elif kind == "RIGHT":
            merged.null_supplying |= left_aliases
        elif kind == "FULL":
            merged.null_supplying |= left_aliases | right_aliases
        return self._filter(merged, post, f"FIL_{label}_JOIN")

    def _key_pair(self, term: exp.Expression, left_aliases: set[str], right_aliases: set[str]):
        if not isinstance(term, exp.EQ):
            return None
        a = self._refs(term.left, left_aliases | right_aliases)
        b = self._refs(term.right, left_aliases | right_aliases)
        if a and b and a <= left_aliases and b <= right_aliases:
            return term.left, term.right
        if a and b and a <= right_aliases and b <= left_aliases:
            return term.right, term.left
        return None

    def _align_key_types(self, left: Stream, right: Stream, left_keys, right_keys):
        """Joiner condition ports must have the same datatype on both sides."""
        lt, rt = self._translator(left.node), self._translator(right.node)
        new_left, new_right = [], []
        for lk, rk in zip(left_keys, right_keys):
            ltype = lt.type_of(self._rewrite(lk, left))
            rtype = rt.type_of(self._rewrite(rk, right))
            if ltype.datatype != rtype.datatype or (ltype.datatype == "decimal" and ltype != rtype):
                common = dt.widen(ltype, rtype)
                if ltype != common:
                    lk = exp.Cast(this=lk, to=_datatype_for(common))
                if rtype != common:
                    rk = exp.Cast(this=rk, to=_datatype_for(common))
            if self.string_keys and ltype.is_string and rtype.is_string:
                lk, rk = self._key_expr(lk), self._key_expr(rk)
            new_left.append(lk)
            new_right.append(rk)
        return new_left, new_right

    # ------------------------------------------------------------------
    # GROUP BY / aggregates
    # ------------------------------------------------------------------

    def _null_safe_key(self, port: str, t: InfaType) -> tuple[str, InfaType]:
        """A never-NULL string equal for equal values, NULL included (a Joiner
        never matches NULL keys, SQL grouping and set operations do).  Strings
        that the database compares as equal get the same key."""
        text = self._key_text(port, t) if t.is_string else (
            f"TO_CHAR({port}, 'YYYY-MM-DD HH24:MI:SS.NS')" if t.is_temporal else f"TO_CHAR({port})")
        width = t.precision + 1 if t.is_string else t.precision + 40
        return f"IIF(ISNULL({port}), '~', '#' || {text})", dt.string(width, t.datatype == "nstring")

    @staticmethod
    def _distinct_argument(agg: exp.Expression) -> exp.Expression | None:
        """The argument of AGG(DISTINCT x) [FILTER (...)], or None for other aggregates.
        MIN/MAX(DISTINCT x) equal MIN/MAX(x) and are not treated as distinct."""
        inner = agg.this if isinstance(agg, exp.Filter) else agg
        argument = inner.this if isinstance(inner, exp.AggFunc) else None
        if not isinstance(argument, exp.Distinct) or isinstance(inner, (exp.Min, exp.Max)):
            return None
        if len(argument.expressions) != 1:
            raise UnsupportedSqlError(f"DISTINCT over several expressions is not supported: {agg.sql()}")
        return argument.expressions[0]

    def _aggregate(self, stream: Stream, select: exp.Select, label: str) -> Stream:
        group = select.args.get("group")
        group_exprs = list(group.expressions) if group is not None else []
        having = select.args.get("having")
        order = select.args.get("order")

        # 1. group keys as ports (computed first when they are expressions)
        stream, group_ports = self._ensure_ports(stream, group_exprs, f"EXP_{label}_GROUP_KEYS", "GROUP_KEY")
        group_by_sql = {g.sql(): p for g, p in zip(group_exprs, group_ports)}
        group_port_set = {p.upper() for p in group_ports}

        sources = [i.unalias() for i in select.expressions] + ([having.this] if having else []) + \
            ([o.this for o in order.expressions] if order else [])
        all_aggs: dict[str, exp.Expression] = {}
        for source in sources:
            for agg in _aggregates(source):
                all_aggs.setdefault(agg.sql(), agg)
        if any(self._distinct_argument(a) is not None for a in all_aggs.values()):
            return self._aggregate_split(stream, list(all_aggs.values()), group_exprs, group_ports, label)

        def rewrite_output(e: exp.Expression) -> exp.Expression:
            """Aggregator output: aggregates read any input; anything outside
            an aggregate must be a GROUP BY expression."""
            def fn(node: exp.Expression) -> exp.Expression | None:
                if _is_agg(node):
                    return self._rewrite(node, stream)
                if not _is_constant(node) and node.sql() in group_by_sql:
                    return _port_ref(group_by_sql[node.sql()])
                if isinstance(node, exp.Column):
                    port = stream.cols.get((node.table, node.name.lower()))
                    if port is None or port.upper() not in group_port_set:
                        raise InvalidSqlError(
                            f"Column {node.sql()} must appear in the GROUP BY clause or be used in an aggregate")
                    return _port_ref(port)
                if isinstance(node, exp.Window):
                    raise AssertionError("internal error: window inside aggregator output")
                return None
            return _substitute(e, fn)

        # 2. what the Aggregator computes
        outputs: list[tuple[str, exp.Expression, str]] = []   # (base name, original, key sql)
        whole_items: dict[str, str] = {}
        for item in select.expressions:
            expression = item.unalias()
            if _aggregates(expression) and not expression.find(exp.Window):
                outputs.append((item.alias_or_name, expression, expression.sql()))
                whole_items[expression.sql()] = item.alias_or_name
        extra_sources = list(select.expressions) + ([having.this] if having else []) + \
            ([o.this for o in order.expressions] if order else [])
        for source in extra_sources:
            if any(source is item for item in select.expressions) and source.unalias().sql() in whole_items:
                continue
            for agg in _aggregates(source.unalias()):
                if agg.sql() not in whole_items and agg.sql() not in {k for _, _, k in outputs}:
                    outputs.append((f"AGG{len(outputs) + 1}", agg, agg.sql()))

        # strings the database treats as equal ('a' / 'A ' ...) must fall in one group:
        # group by their comparison key, and pass one of the group's values on
        stream, group_keys = self._string_key_ports(stream, group_ports, f"EXP_{label}_GROUP_KEYS")
        in_types = {p.name: p.type for p in stream.node.ports}
        # without GROUP BY, SQL returns one row even for no input: COUNT is 0 then
        translator = self._translator(in_types, allow_aggregates=True, null_count_as_zero=not group_exprs)
        rewritten = [(base, rewrite_output(original), key) for base, original, key in outputs]

        # 3. build the Aggregator
        node = self.plan.add(P.AGGREGATOR, f"AGG_{label}")
        taken: set[str] = set()
        links: list[tuple[str, str]] = []
        for port in list(group_keys.values()) + group_ports:
            if port.upper() in taken:
                continue
            taken.add(port.upper())
            grouped = port not in group_keys
            node.ports.append(Port(port, in_types[port], P.INPUT_OUTPUT, expression=port if grouped else None,
                                   group_by=grouped))
            links.append((port, port))
        inputs: list[str] = []
        for _, r, _ in rewritten:
            for c in r.find_all(exp.Column):
                if c.name.upper() not in taken and c.name not in inputs:
                    inputs.append(c.name)
        if not node.ports and not inputs:
            inputs.append(stream.visible_ports()[0].name)   # e.g. only COUNT(*)
        for port in inputs:
            taken.add(port.upper())
            node.ports.append(Port(port, in_types[port], P.INPUT))
            links.append((port, port))
        post = Stream(node=node, grouped=True)
        for (alias, column), port in stream.cols.items():
            if port.upper() in group_port_set:
                post.cols[(alias, column)] = port
        for sql, port in group_by_sql.items():
            post.exprs[sql] = port
        for base, r, key in rewritten:
            name = unique_port_name(base.upper(), taken)
            node.ports.append(Port(name, translator.type_of(r), P.OUTPUT, expression=translator.translate(r)))
            post.exprs[key] = name
        self.plan.link(stream.node, node, links)
        return post

    def _aggregate_split(self, stream: Stream, aggs: list[exp.Expression], group_exprs: list[exp.Expression],
                         group_ports: list[str], label: str) -> Stream:
        """GROUP BY with DISTINCT aggregates, computed on one pipeline.

        An Aggregator has no DISTINCT, so each distinct argument gets its own
        branch that first collapses duplicates and then aggregates.  All
        branches split from one sorted pipeline and are joined back with
        sorted-input Joiners (the only way PowerCenter joins branches of the
        same pipeline)::

            [EXP keys] -> SRT (group keys, first distinct argument)
               |-> AGG main (sorted): group columns + plain aggregates ----------> JNR detail
               '-> [SRT] [FIL] AGG (sorted; keys + x) -> AGG (sorted; keys): f(x) -> JNR master

        The join keys are NULL-safe strings built from the group columns, and
        the data is sorted on those strings so their order is the order the
        Joiners see.  Every step between the Sorter and the Joiners keeps row
        order.
        """
        group_by_sql = {g.sql(): p for g, p in zip(group_exprs, group_ports)}
        group_cols = list(dict.fromkeys(group_ports))

        branches: dict[tuple[str, str], dict] = {}
        plain: list[exp.Expression] = []
        for agg in aggs:
            argument = self._distinct_argument(agg)
            if argument is None:
                plain.append(agg)
                continue
            condition = None
            if isinstance(agg, exp.Filter):
                condition = agg.expression.this if isinstance(agg.expression, exp.Where) else agg.expression
            key = (argument.sql(), condition.sql() if condition is not None else "")
            branches.setdefault(key, {"argument": argument, "condition": condition, "aggs": []})["aggs"].append(agg)
        specs = list(branches.values())
        if self.string_keys:
            # COUNT(DISTINCT s) counts the strings the database tells apart
            translator = self._translator(stream.node)
            for spec in specs:
                if translator.type_of(self._rewrite(spec["argument"], stream)).is_string:
                    spec["argument"] = self._key_expr(spec["argument"])

        # 1. distinct arguments as ports, then the NULL-safe group keys
        stream, arg_ports = self._ensure_ports(stream, [s["argument"] for s in specs],
                                               f"EXP_{label}_DISTINCT_ARGS", "DISTINCT_ARG")
        for spec, port in zip(specs, arg_ports):
            spec["port"] = port
        stream.extra = list(dict.fromkeys(stream.extra + arg_ports))
        keys: list[str] = []
        if group_cols:
            types = {p.name: p.type for p in stream.node.ports}
            stream, keys = self._compute(
                stream, [(f"GROUP_KEY_NS{i + 1}", self._null_safe_key(p, types[p])) for i, p in enumerate(group_cols)],
                f"EXP_{label}_GROUP_KEYS_NS")
        sorted_by_keys = "YES" if keys else "NO"

        # 2. one sort serves the main Aggregator and the first branch
        sorted_stream = self._sorter(stream, [(k, False, None) for k in keys] + [(specs[0]["port"], False, None)],
                                     f"SRT_{label}_GROUPS")

        # 3. main Aggregator: group columns and the plain aggregates
        in_types = {p.name: p.type for p in sorted_stream.node.ports}
        translator = self._translator(in_types, allow_aggregates=True, null_count_as_zero=not keys)
        main = self.plan.add(P.AGGREGATOR, f"AGG_{label}", attributes={"Sorted Input": sorted_by_keys})
        taken: set[str] = set()
        links: list[tuple[str, str]] = []

        def add(port: str, port_type: str, group_by: bool = False) -> None:
            if port.upper() in taken:
                return
            taken.add(port.upper())
            main.ports.append(Port(port, in_types[port], port_type, expression=port if group_by else None,
                                   group_by=group_by))
            links.append((port, port))

        for k in keys:
            add(k, P.INPUT_OUTPUT, group_by=True)
        for p in group_cols:
            add(p, P.INPUT_OUTPUT)          # constant within a group, so the group's value
        rewritten_plain = [(agg, self._rewrite(agg, sorted_stream)) for agg in plain]
        for _, r in rewritten_plain:
            for c in r.find_all(exp.Column):
                add(c.name, P.INPUT)
        if not main.ports:
            add(sorted_stream.visible_ports()[0].name, P.INPUT)
        agg_ports: dict[str, str] = {}
        for agg, r in rewritten_plain:
            name = unique_port_name(f"AGG{len(agg_ports) + 1}", taken)
            main.ports.append(Port(name, translator.type_of(r), P.OUTPUT, expression=translator.translate(r)))
            agg_ports[agg.sql()] = name
        self.plan.link(sorted_stream.node, main, links)
        current = Stream(node=main, extra=[p.name for p in main.ports if p.port_type != P.INPUT])

        # 4. one branch per distinct argument (and FILTER clause), joined back
        null_to_zero: list[str] = []
        for i, spec in enumerate(specs):
            argument_port = spec["port"]
            condition = self._rewrite(spec["condition"], sorted_stream) if spec["condition"] is not None else None
            needed = keys + [argument_port] + ([c.name for c in condition.find_all(exp.Column)] if condition else [])
            branch = Stream(node=sorted_stream.node, extra=list(dict.fromkeys(needed)))
            if i > 0:
                branch = self._sorter(branch, [(k, False, None) for k in keys] + [(argument_port, False, None)],
                                      f"SRT_{label}_DISTINCT")
            if condition is not None:
                branch = self._passthrough(branch, P.FILTER, f"FIL_{label}_DISTINCT",
                                           {"Filter Condition": self._translator(branch.node).translate(condition)})

            dedupe = self.plan.add(P.AGGREGATOR, f"AGG_{label}_DISTINCT", attributes={"Sorted Input": "YES"})
            for p in keys + [argument_port]:
                dedupe.ports.append(Port(p, branch.node.port(p).type, P.INPUT_OUTPUT, expression=p, group_by=True))
            self.plan.link(branch.node, dedupe, [(p, p) for p in keys + [argument_port]])

            result = self.plan.add(P.AGGREGATOR, f"AGG_{label}_DISTINCT_RESULT",
                                   attributes={"Sorted Input": sorted_by_keys})
            for k in keys:
                result.ports.append(Port(k, dedupe.port(k).type, P.INPUT_OUTPUT, expression=k, group_by=True))
            result.ports.append(Port(argument_port, dedupe.port(argument_port).type, P.INPUT))
            result_translator = self._translator(dedupe, allow_aggregates=True)
            result_taken = {p.name.upper() for p in result.ports}
            outputs: dict[str, str] = {}
            for agg in spec["aggs"]:
                inner = agg.this if isinstance(agg, exp.Filter) else agg
                over_distinct_rows = type(inner)(this=_port_ref(argument_port))
                name = unique_port_name(f"DISTINCT_{type(inner).__name__.upper()}", result_taken)
                result.ports.append(Port(name, result_translator.type_of(over_distinct_rows), P.OUTPUT,
                                         expression=result_translator.translate(over_distinct_rows)))
                outputs[agg.sql()] = name
                if isinstance(inner, exp.Count) and (condition is not None or not keys):
                    # groups the FILTER removed entirely / no input rows at all without GROUP BY
                    null_to_zero.append(agg.sql())
            self.plan.link(dedupe, result, [(p.name, p.name) for p in result.ports if p.port_type != P.OUTPUT])

            master = Stream(node=result, extra=[p.name for p in result.ports if p.port_type != P.INPUT])
            detail_keys, master_keys = keys, keys
            if not keys:     # one row on each side: join on a constant
                current, detail_keys = self._compute(current, [("JOIN_KEY", ("1", dt.INTEGER))],
                                                     f"EXP_{label}_JOIN_KEY")
                master, master_keys = self._compute(master, [("JOIN_KEY", ("1", dt.INTEGER))],
                                                    f"EXP_{label}_JOIN_KEY")
            current, renamed = self._sorted_join(current, master, detail_keys, master_keys, f"JNR_{label}_DISTINCT")
            for sql, port in outputs.items():
                agg_ports[sql] = renamed[port]

        if null_to_zero:
            current, names = self._compute(
                current, [(f"{agg_ports[s]}_OR_ZERO", (f"IIF(ISNULL({agg_ports[s]}), 0, {agg_ports[s]})", dt.BIGINT))
                          for s in null_to_zero], f"EXP_{label}_DISTINCT_COUNTS")
            for s, name in zip(null_to_zero, names):
                agg_ports[s] = name

        post = Stream(node=current.node, grouped=True)
        for (alias, column), port in stream.cols.items():
            if port in group_cols:
                post.cols[(alias, column)] = port
        for sql, port in group_by_sql.items():
            post.exprs[sql] = port
        post.exprs.update(agg_ports)
        return post

    def _sorted_join(self, detail: Stream, master: Stream, detail_keys: list[str], master_keys: list[str],
                     name: str) -> tuple[Stream, dict[str, str]]:
        """Sorted-input Joiner keeping every detail row (Master Outer Join keeps
        the detail order, so Joiners can be chained).  Keys are in sort order."""
        node = self.plan.add(P.JOINER, name, attributes={"Join Type": "Master Outer Join", "Sorted Input": "YES"})
        taken: set[str] = set()
        maps: list[dict[str, str]] = []
        for side, port_type in ((detail, P.INPUT_OUTPUT), (master, P.MASTER)):
            mapping = {}
            for p in side.visible_ports():
                mapping[p.name] = unique_port_name(p.name, taken)
                node.ports.append(Port(mapping[p.name], p.type, port_type))
            self.plan.link(side.node, node, list(mapping.items()))
            maps.append(mapping)
        node.attributes["Join Condition"] = " AND ".join(
            f"{maps[1][m]} = {maps[0][d]}" for d, m in zip(detail_keys, master_keys))
        carried = list(maps[0].values()) + [v for k, v in maps[1].items() if k not in master_keys]
        return Stream(node=node, extra=carried), maps[1]

    # ------------------------------------------------------------------
    # Window functions
    # ------------------------------------------------------------------

    _RANKING_FUNCTIONS = ("ROW_NUMBER", "RANK", "DENSE_RANK", "LAG", "LEAD")
    _MAX_PRECEDING_ROWS = 100

    def _classify_window(self, w: exp.Window) -> tuple[str, str, int]:
        """(function name, frame, rows back).  Frames:

        rank     ROW_NUMBER / RANK / DENSE_RANK / LAG / LEAD
        whole    aggregate over the whole partition (no ORDER BY, or UNBOUNDED .. UNBOUNDED)
        range    running aggregate, peers (ties in ORDER BY) share a value - SQL's default frame
        rows     running aggregate, row by row (ROWS UNBOUNDED PRECEDING)
        bounded  aggregate over the current row and the n rows before it (ROWS n PRECEDING)
        """
        func = w.this
        name = type(func).__name__.upper() if not isinstance(func, exp.Anonymous) else str(func.this).upper()
        name = {"ROWNUMBER": "ROW_NUMBER", "DENSERANK": "DENSE_RANK"}.get(name, name)
        if name in self._RANKING_FUNCTIONS:
            if isinstance(func, (exp.Lag, exp.Lead)):
                offset = func.args.get("offset")
                if offset is None:
                    return name, "rank", 1
                if not (isinstance(offset, exp.Literal) and not offset.is_string and offset.this.isdigit()):
                    raise UnsupportedSqlError(f"{name} needs an integer literal offset: {w.sql()}")
                if int(offset.this) > self._MAX_PRECEDING_ROWS:
                    raise UnsupportedSqlError(f"{name} offset {offset.this} is larger than the supported "
                                              f"{self._MAX_PRECEDING_ROWS} rows")
                return name, "rank", int(offset.this)
            return name, "rank", 0
        inner = func.this if isinstance(func, exp.Filter) else func
        if not isinstance(inner, exp.AggFunc) or isinstance(inner, exp.WithinGroup):
            raise UnsupportedSqlError(f"Window function {name} is not supported (supported: ROW_NUMBER, RANK, "
                                      "DENSE_RANK, LAG, LEAD and aggregate functions)")
        if isinstance(inner.this, exp.Distinct):
            raise UnsupportedSqlError(f"DISTINCT inside a window aggregate is not supported: {w.sql()}")
        name = type(inner).__name__.upper()

        has_order = bool(w.args.get("order"))
        frame, back = ("range" if has_order else "whole"), 0
        spec = w.args.get("spec")
        if spec is not None:
            def bound(value) -> str:
                if isinstance(value, exp.Expression) and not isinstance(value, exp.Literal):
                    return value.name.upper()
                return value.upper() if isinstance(value, str) else ""

            kind = str(spec.args.get("kind") or "").upper()
            start, start_side = spec.args.get("start"), str(spec.args.get("start_side") or "").upper()
            end, end_side = spec.args.get("end"), str(spec.args.get("end_side") or "").upper()
            start_bound = bound(start)
            end_bound = bound(end) if end is not None else "CURRENT ROW"
            if start_bound == "UNBOUNDED" and start_side == "PRECEDING" and end_bound == "UNBOUNDED" \
                    and end_side == "FOLLOWING":
                frame = "whole"
            elif start_bound == "UNBOUNDED" and start_side == "PRECEDING" and end_bound == "CURRENT ROW":
                frame = "rows" if kind == "ROWS" else ("range" if has_order else "whole")
            elif kind == "ROWS" and end_bound == "CURRENT ROW" and (
                    start_bound == "CURRENT ROW" or (isinstance(start, exp.Literal) and start_side == "PRECEDING"
                                                     and start.this.isdigit())):
                frame, back = "bounded", (0 if start_bound == "CURRENT ROW" else int(start.this))
                if back > self._MAX_PRECEDING_ROWS:
                    raise UnsupportedSqlError(
                        f"ROWS {back} PRECEDING is larger than the supported {self._MAX_PRECEDING_ROWS} rows")
            else:
                raise UnsupportedSqlError(
                    "Supported window frames: UNBOUNDED PRECEDING to CURRENT ROW or UNBOUNDED FOLLOWING, and "
                    f"ROWS n PRECEDING to CURRENT ROW; not {spec.sql()}")

        if frame != "whole":
            if isinstance(func, exp.Filter):
                raise UnsupportedSqlError(f"FILTER is only supported on whole-partition window aggregates: {w.sql()}")
            if not isinstance(inner, (exp.Sum, exp.Count, exp.Avg, exp.Min, exp.Max)):
                raise UnsupportedSqlError(f"{name} is only supported over a whole partition: {w.sql()}")
            if frame == "bounded" and isinstance(inner, (exp.Min, exp.Max)):
                raise UnsupportedSqlError(f"{name} over a ROWS n PRECEDING frame is not supported: {w.sql()}")
        return name, frame, back

    def _window(self, stream: Stream, windows: list[exp.Window], label: str) -> Stream:
        specs: dict[tuple, dict] = {}
        for w in windows:
            name, frame, back = self._classify_window(w)
            partition = list(w.args.get("partition_by") or [])
            ordered = list(w.args["order"].expressions) if w.args.get("order") else []
            reverse = name == "LEAD"
            order = [(o.this, bool(o.args.get("desc")) ^ reverse, o.args.get("nulls_first")) for o in ordered]
            key = (tuple(p.sql() for p in partition), tuple((o.sql(), d) for o, d, _ in order))
            specs.setdefault(key, {"partition": partition, "order": order, "funcs": []})["funcs"].append(
                (w, name, frame, back))

        for spec in specs.values():
            partition, order, funcs = spec["partition"], spec["order"], spec["funcs"]
            # ports for the values LAG/LEAD and the row-by-row aggregates read
            valued = [f for f in funcs if f[2] in ("rank", "rows", "range", "bounded") and f[1] not in
                      ("ROW_NUMBER", "RANK", "DENSE_RANK") and not self._counts_rows(f[0])]
            stream, ports = self._ensure_ports(
                stream, partition + [o for o, _, _ in order] + [f[0].this.this for f in valued],
                f"EXP_{label}_WINDOW_KEYS", "WINDOW_KEY")
            part_ports = ports[:len(partition)]
            order_ports = ports[len(partition):len(partition) + len(order)]
            value_ports = {id(f[0]): p for f, p in zip(valued, ports[len(partition) + len(order):])}
            sort_keys = [(p, False, None) for p in part_ports] + \
                        [(p, desc, nf) for p, (_, desc, nf) in zip(order_ports, order)]
            if sort_keys:
                stream = self._sorter(stream, sort_keys, f"SRT_{label}_WINDOW")
            stream, sequences = self._window_expression(stream, part_ports, order_ports, funcs, value_ports, label)
            whole = [f for f in funcs if f[2] == "whole"]
            if whole:
                stream = self._window_whole(stream, whole, sequences["partition"], label)
            ranged = [f for f in funcs if f[2] == "range"]
            if ranged:
                stream = self._window_range(stream, ranged, sequences["partition"], sequences["peer"],
                                            value_ports, label)
        return stream

    @staticmethod
    def _counts_rows(w: exp.Window) -> bool:
        """COUNT(*) OVER (...): no value to read."""
        return isinstance(w.this, exp.Count) and (w.this.this is None or isinstance(w.this.this, exp.Star))

    def _rewrite_window_function(self, func: exp.Expression, stream: Stream) -> exp.Expression:
        """Rewrite the arguments of a window aggregate (the call itself is not
        an aggregate of the enclosing query, so `_rewrite` must not see it)."""
        copy = func.copy()
        if isinstance(copy, exp.Filter):    # AGG(x) FILTER (WHERE ...)
            copy.set("this", self._rewrite_window_function(copy.this, stream))
            copy.set("expression", self._rewrite(copy.expression, stream))
            return copy
        for key, value in list(copy.args.items()):
            if isinstance(value, exp.Expression):
                copy.set(key, self._rewrite(value, stream))   # SUM(SUM(x)) OVER: the inner SUM is a port
        return copy

    def _window_value_types(self, node: PlanNode, func: exp.AggFunc, value_port: str | None) -> dict[str, InfaType]:
        translator = self._translator(node, allow_aggregates=True)
        value = _port_ref(value_port) if value_port else None
        value_type = node.port(value_port).type if value_port else dt.BIGINT
        return {
            "value": value_type,
            "sum": translator.type_of(exp.Sum(this=value)) if value is not None else dt.BIGINT,
            "avg": translator.type_of(exp.Avg(this=value)) if value is not None else dt.DOUBLE,
        }

    def _running_function(self, var, new: str, func: exp.AggFunc, partials: dict[str, str],
                          types: dict[str, InfaType]) -> tuple[str, InfaType]:
        """Variable ports accumulating `func` across rows (reset when `new` = 1).

        `partials` are the per-row (or per-peer-group) contributions: "sum"
        (NULL when there is no value), "count" (non-NULL values), "rows",
        "min" and "max".  `var(base, type, build)` adds a variable port whose
        expression `build(own_name)` may refer to its own previous value.
        Returns the output expression and its type.
        """
        def nz(text: str) -> str:
            return f"IIF(ISNULL({text}), 0, {text})"

        if isinstance(func, exp.Count) and (func.this is None or isinstance(func.this, exp.Star)):
            rows = var("RUN_ROWS", dt.BIGINT, lambda me: f"IIF({new} = 1, {partials['rows']}, {me} + {partials['rows']})")
            return rows, dt.BIGINT
        if isinstance(func, (exp.Min, exp.Max)):
            if types["value"].is_string and self.case_insensitive:
                raise UnsupportedSqlError(f"Running MIN/MAX of strings under a case-insensitive collation is not "
                                          f"supported: {func.sql()}")
            # A flag remembers whether any non-NULL value was seen in the partition.
            # The best-value port comes first so it reads the flag's previous-row value.
            op, part = ("<", "min") if isinstance(func, exp.Min) else (">", "max")
            value = partials[part]
            best = var(f"RUN_{part.upper()}", types["value"], "")
            seen = var(f"RUN_{part.upper()}_SEEN", dt.INTEGER, lambda me: (
                f"IIF({new} = 1, IIF(ISNULL({value}), 0, 1), IIF(ISNULL({value}), {me}, 1))"))
            var.set(best, f"IIF(ISNULL({value}), {best}, IIF({new} = 1 OR {seen} = 0, {value}, "
                          f"IIF({value} {op} {best}, {value}, {best})))")
            return f"IIF({seen} = 0, NULL, {best})", types["value"]
        count = var("RUN_COUNT", dt.BIGINT,
                    lambda me: f"IIF({new} = 1, {partials['count']}, {me} + {partials['count']})")
        if isinstance(func, exp.Count):
            return count, dt.BIGINT
        total = var("RUN_SUM", types["sum"],
                    lambda me: f"IIF({new} = 1, {nz(partials['sum'])}, {me} + {nz(partials['sum'])})")
        if isinstance(func, exp.Sum):
            return f"IIF({count} = 0, NULL, {total})", types["sum"]
        return f"IIF({count} = 0, NULL, {_average(total, count, types['avg'])})", types["avg"]

    def _window_expression(self, stream: Stream, part_ports: list[str], order_ports: list[str],
                           funcs: list[tuple[exp.Window, str, str, int]], value_ports: dict[int, str],
                           label: str) -> tuple[Stream, dict[str, str]]:
        new = self._passthrough(stream, P.EXPRESSION, f"EXP_{label}_WINDOW")
        node = new.node
        types = {p.name: p.type for p in node.ports}
        taken = {p.name.upper() for p in node.ports}
        deferred: list[Port] = []   # variable ports evaluated after everything that reads their old value
        var = _VariableBuilder(node, taken)

        def deferred_var(base: str, typ: InfaType) -> Port:
            port = Port(unique_port_name(f"v_{base}", taken), typ, P.VARIABLE)
            deferred.append(port)
            return port

        names = {f[1] for f in funcs if f[2] == "rank"}
        frames = {f[2] for f in funcs}
        need_ties = bool(names & {"RANK", "DENSE_RANK"}) or "range" in frames
        # offset 1 reads the previous-row ports; larger offsets keep a register chain
        lag_ports = [value_ports[id(f[0])] for f in funcs if f[1] in ("LAG", "LEAD") and f[3] == 1]
        tracked = list(dict.fromkeys(part_ports + (order_ports if need_ties else []) + lag_ports))
        prev: dict[str, tuple[str, str]] = {}
        for p in tracked:   # names reserved now, ports appended after their uses
            prev[p] = (unique_port_name(f"v_PREV_{p}", taken), unique_port_name(f"v_PREV_{p}_NULL", taken))
        seen_name = unique_port_name("v_SEEN", taken)

        def same(ports: list[str]) -> str:
            # strings equal the way the database compares them (case, trailing spaces)
            checks = [f"IIF(ISNULL({p}), {prev[p][1]} = 1, {prev[p][1]} = 0 AND "
                      f"{self._key_text(p, types[p])} = {self._key_text(prev[p][0], types[p])})" for p in ports]
            return " AND ".join(checks) if checks else "TRUE"

        new_group = var("NEW_GROUP", dt.INTEGER,
                        f"IIF({seen_name} = 0, 1, IIF({same(part_ports)}, 0, 1))" if part_ports
                        else f"IIF({seen_name} = 0, 1, 0)")
        tie = var("TIE", dt.INTEGER, f"IIF({new_group} = 1, 0, IIF({same(order_ports)}, 1, 0))") if need_ties else None
        row_number = var("ROW_NUMBER", dt.BIGINT, lambda me: f"IIF({new_group} = 1, 1, {me} + 1)")
        rank = dense = None
        if "RANK" in names:
            rank = var("RANK", dt.BIGINT, lambda me: f"IIF({new_group} = 1, 1, IIF({tie} = 1, {me}, {row_number}))")
        if "DENSE_RANK" in names:
            dense = var("DENSE_RANK", dt.BIGINT, lambda me: f"IIF({new_group} = 1, 1, IIF({tie} = 1, {me}, {me} + 1))")
        lag_vars = {}
        for p in dict.fromkeys(lag_ports):
            lag_vars[p] = (var(f"LAG_{p}", types[p], prev[p][0]), var(f"LAG_{p}_NULL", dt.INTEGER, prev[p][1]))

        # sequence numbers of partitions and of peer groups: ascending keys for sorted joins
        sequences: dict[str, str] = {}
        if frames & {"whole", "range"}:
            part_seq = var("PARTITION_SEQ", dt.BIGINT, lambda me: f"IIF({new_group} = 1, {me} + 1, {me})")
            sequences["partition"] = unique_port_name("PARTITION_SEQ", taken)
            deferred.append(Port(sequences["partition"], dt.BIGINT, P.OUTPUT, expression=part_seq))
        if "range" in frames:
            peer_seq = var("PEER_SEQ", dt.BIGINT, lambda me: f"IIF({tie} = 0, {me} + 1, {me})")
            sequences["peer"] = unique_port_name("PEER_SEQ", taken)
            deferred.append(Port(sequences["peer"], dt.BIGINT, P.OUTPUT, expression=peer_seq))

        outputs: dict[int, tuple[str, InfaType]] = {}
        shifts: list[Port] = []
        far_lags: dict[tuple[str, int], tuple[str, str]] = {}
        for w, name, frame, back in funcs:
            if frame == "rows":
                value = value_ports.get(id(w))
                partials = {"rows": "1", "count": f"IIF(ISNULL({value}), 0, 1)" if value else "1",
                            "sum": value or "1", "min": value or "", "max": value or ""}
                outputs[id(w)] = self._running_function(var, new_group, w.this, partials,
                                                        self._window_value_types(node, w.this, value))
            elif frame == "bounded":
                outputs[id(w)] = self._bounded_function(var, deferred_var, shifts, row_number, w.this, back,
                                                        value_ports.get(id(w)), node)
            elif name in ("LAG", "LEAD") and back > 1:
                p = value_ports[id(w)]
                if (p, back) not in far_lags:
                    far_lags[(p, back)] = self._lag_registers(var, deferred_var, shifts, p, types[p], back)

        node.ports.extend(shifts)
        for p in tracked:
            node.ports.append(Port(prev[p][0], types[p], P.VARIABLE, expression=p))
            node.ports.append(Port(prev[p][1], dt.INTEGER, P.VARIABLE, expression=f"IIF(ISNULL({p}), 1, 0)"))
        node.ports.append(Port(seen_name, dt.INTEGER, P.VARIABLE, expression="1"))
        node.ports.extend(p for p in deferred if p.port_type == P.OUTPUT)
        new.extra += list(sequences.values())

        for w, name, frame, back in funcs:
            if frame in ("whole", "range"):
                continue
            if name == "ROW_NUMBER":
                expression, typ = row_number, dt.BIGINT
            elif name == "RANK":
                expression, typ = rank, dt.BIGINT
            elif name == "DENSE_RANK":
                expression, typ = dense, dt.BIGINT
            elif name in ("LAG", "LEAD"):
                p = value_ports[id(w)]
                default = w.this.args.get("default")
                default_text = self._translator(new.node).translate(self._rewrite(default, stream)) \
                    if default is not None else "NULL"
                if back == 0:
                    expression = p
                elif back == 1:
                    value, is_null = lag_vars[p]
                    expression = f"IIF({new_group} = 1, {default_text}, IIF({is_null} = 1, NULL, {value}))"
                else:
                    # rows before the partition's `back`-th have no row that far back
                    value, is_null = far_lags[(p, back)]
                    expression = (f"IIF({row_number} <= {back}, {default_text}, "
                                  f"IIF({is_null} = 1, NULL, {value}))")
                typ = types[p]
            else:
                expression, typ = outputs[id(w)]
            out = unique_port_name(f"{name}_{len(new.exprs) + 1}", taken)
            node.ports.append(Port(out, typ, P.OUTPUT, expression=expression))
            new.exprs[w.sql()] = out
        return new, sequences

    @staticmethod
    def _lag_registers(var, deferred_var, shifts: list[Port], value: str, typ: InfaType,
                       back: int) -> tuple[str, str]:
        """Variables holding `value` (and whether it was NULL) from `back` rows
        earlier: a chain of registers that shifts by one every row.  The
        returned variables are evaluated before the shift, so they read the
        registers as the previous row left them."""
        registers = [(deferred_var(f"LAG_{value}_{i}", typ), deferred_var(f"LAG_{value}_{i}_NULL", dt.INTEGER))
                     for i in range(1, back + 1)]
        far_value, far_null = registers[back - 1]
        # register `back` holds, before this row's shift, the value from `back` rows ago
        result = var(f"LAG{back}_{value}", typ, far_value.name), var(f"LAG{back}_{value}_NULL", dt.INTEGER,
                                                                     far_null.name)
        for i in range(back, 0, -1):     # register i takes register i-1's value, register 1 the current row
            val, null = registers[i - 1]
            if i == 1:
                val.expression, null.expression = value, f"IIF(ISNULL({value}), 1, 0)"
            else:
                val.expression, null.expression = registers[i - 2][0].name, registers[i - 2][1].name
            shifts += [val, null]
        return result

    def _bounded_function(self, var, deferred_var, shifts: list[Port], row_number: str, func: exp.AggFunc,
                          back: int, value: str | None, node: PlanNode) -> tuple[str, InfaType]:
        """SUM/COUNT/AVG over ROWS `back` PRECEDING: the previous `back` values
        are kept in variable ports that shift by one every row."""
        if value is None:   # COUNT(*): rows in the frame
            return f"IIF({row_number} > {back}, {back + 1}, {row_number})", dt.BIGINT
        types = self._window_value_types(node, func, value)
        registers = [(deferred_var(f"WIN_{value}_{i}", types["value"]), deferred_var(f"WIN_{value}_{i}_SEEN", dt.INTEGER))
                     for i in range(1, back + 1)]
        present = f"IIF(ISNULL({value}), 0, 1)"
        count_terms = [present] + [f"IIF({row_number} > {i}, {seen.name}, 0)" for i, (_, seen) in enumerate(registers, 1)]
        sum_terms = [f"IIF(ISNULL({value}), 0, {value})"] + \
            [f"IIF({row_number} > {i}, {val.name}, 0)" for i, (val, _) in enumerate(registers, 1)]
        count = var("WIN_COUNT", dt.BIGINT, " + ".join(count_terms))
        total = var("WIN_SUM", types["sum"], " + ".join(sum_terms))
        # shift: register i takes register i-1's value, register 1 the current row
        for i in range(back, 0, -1):
            val, seen = registers[i - 1]
            if i == 1:
                val.expression, seen.expression = f"IIF(ISNULL({value}), 0, {value})", present
            else:
                val.expression, seen.expression = registers[i - 2][0].name, registers[i - 2][1].name
            shifts += [val, seen]
        if isinstance(func, exp.Count):
            return count, dt.BIGINT
        if isinstance(func, exp.Sum):
            return f"IIF({count} = 0, NULL, {total})", types["sum"]
        return f"IIF({count} = 0, NULL, {_average(total, count, types['avg'])})", types["avg"]

    def _window_whole(self, stream: Stream, funcs: list[tuple[exp.Window, str, str, int]], partition_seq: str,
                      label: str) -> Stream:
        """Aggregates over whole partitions: a sorted Aggregator per partition
        number, joined back to every row of the partition."""
        in_types = {p.name: p.type for p in stream.node.ports}
        translator = self._translator(in_types, allow_aggregates=True)
        node = self.plan.add(P.AGGREGATOR, f"AGG_{label}_WINDOW", attributes={"Sorted Input": "YES"})
        node.ports.append(Port(partition_seq, in_types[partition_seq], P.INPUT_OUTPUT, expression=partition_seq,
                               group_by=True))
        rewritten = [(w, name, self._rewrite_window_function(w.this, stream)) for w, name, _, _ in funcs]
        inputs = list(dict.fromkeys(c.name for _, _, r in rewritten for c in r.find_all(exp.Column)
                                    if c.name != partition_seq))
        for port in inputs:
            node.ports.append(Port(port, in_types[port], P.INPUT))
        taken = {p.name.upper() for p in node.ports}
        outputs = {}
        for w, name, r in rewritten:
            out = unique_port_name(f"{name}_OVER_PARTITION", taken)
            node.ports.append(Port(out, translator.type_of(r), P.OUTPUT, expression=translator.translate(r)))
            outputs[w.sql()] = out
        self.plan.link(stream.node, node, [(p, p) for p in [partition_seq] + inputs])
        master = Stream(node=node, extra=[partition_seq] + list(outputs.values()))
        joined, renamed = self._sorted_join(stream, master, [partition_seq], [partition_seq], f"JNR_{label}_WINDOW")
        result = stream.with_node(joined.node)
        for sql, port in outputs.items():
            result.exprs[sql] = renamed[port]
        return result

    def _window_range(self, stream: Stream, funcs: list[tuple[exp.Window, str, str, int]], partition_seq: str,
                      peer_seq: str, value_ports: dict[int, str], label: str) -> Stream:
        """Running aggregates with SQL's default RANGE frame, where rows tied
        on ORDER BY (peers) share one value: aggregate per peer group, run the
        totals across peer groups, join back on the peer group number."""
        in_types = {p.name: p.type for p in stream.node.ports}
        peers = self.plan.add(P.AGGREGATOR, f"AGG_{label}_WINDOW_PEERS", attributes={"Sorted Input": "YES"})
        peers.ports.append(Port(peer_seq, in_types[peer_seq], P.INPUT_OUTPUT, expression=peer_seq, group_by=True))
        peers.ports.append(Port(partition_seq, in_types[partition_seq], P.INPUT_OUTPUT))   # constant per peer group
        values = list(dict.fromkeys(v for f in funcs if (v := value_ports.get(id(f[0])))))
        for v in values:
            peers.ports.append(Port(v, in_types[v], P.INPUT))
        taken = {p.name.upper() for p in peers.ports}
        translator = self._translator(in_types, allow_aggregates=True)
        partial_ports: dict[tuple[str | None, str], str] = {}

        def partial(value: str | None, kind: str) -> str:
            if (value, kind) not in partial_ports:
                expression = {"rows": exp.Count(this=exp.Star()), "count": exp.Count(this=_port_ref(value or "")),
                              "sum": exp.Sum(this=_port_ref(value or "")), "min": exp.Min(this=_port_ref(value or "")),
                              "max": exp.Max(this=_port_ref(value or ""))}[kind]
                name = unique_port_name(f"PEER_{kind.upper()}" + (f"_{value}" if value else ""), taken)
                peers.ports.append(Port(name, translator.type_of(expression), P.OUTPUT,
                                        expression=translator.translate(expression)))
                partial_ports[(value, kind)] = name
            return partial_ports[(value, kind)]

        plans = []
        for w, name, _, _ in funcs:
            value = value_ports.get(id(w))
            func = w.this
            needed = ["rows"] if value is None else (
                ["count", "sum"] if isinstance(func, (exp.Sum, exp.Avg)) else
                ["count"] if isinstance(func, exp.Count) else ["min" if isinstance(func, exp.Min) else "max"])
            plans.append((w, name, value, {k: partial(value, k) for k in needed}))
        self.plan.link(stream.node, peers, [(p.name, p.name) for p in peers.ports if p.port_type != P.OUTPUT])

        running = self._passthrough(Stream(node=peers, extra=[p.name for p in peers.ports if p.port_type != P.INPUT]),
                                    P.EXPRESSION, f"EXP_{label}_WINDOW_RUNNING")
        node = running.node
        run_taken = {p.name.upper() for p in node.ports}
        var = _VariableBuilder(node, run_taken)

        last_partition = unique_port_name("v_LAST_PARTITION", run_taken)
        new_partition = var("NEW_PARTITION", dt.INTEGER, f"IIF({partition_seq} = {last_partition}, 0, 1)")
        outputs = {}
        for w, name, value, partials in plans:
            text, typ = self._running_function(var, new_partition, w.this, partials,
                                               self._window_value_types(stream.node, w.this, value))
            outputs[w.sql()] = (text, typ, name)
        node.ports.append(Port(last_partition, dt.BIGINT, P.VARIABLE, expression=partition_seq))
        result_ports = []
        for sql, (text, typ, name) in outputs.items():
            out = unique_port_name(f"{name}_RUNNING", run_taken)
            node.ports.append(Port(out, typ, P.OUTPUT, expression=text))
            result_ports.append((sql, out))
        master = Stream(node=node, extra=[peer_seq] + [p for _, p in result_ports])
        joined, renamed = self._sorted_join(stream, master, [peer_seq], [peer_seq], f"JNR_{label}_WINDOW")
        result = stream.with_node(joined.node)
        for sql, port in result_ports:
            result.exprs[sql] = renamed[port]
        return result

    # ------------------------------------------------------------------
    # SELECT list
    # ------------------------------------------------------------------

    def _project(self, stream: Stream, select: exp.Select, label: str,
                 distinct: bool) -> tuple[QueryResult, list[tuple[str, bool, bool | None]]]:
        outputs: list[tuple[str, exp.Expression]] = []
        for item in select.expressions:
            if isinstance(item.unalias(), exp.Star):
                raise UnsupportedSqlError("SELECT * could not be expanded")
            outputs.append((item.alias_or_name, self._rewrite(item.unalias(), stream)))

        # ORDER BY items: output columns, or hidden computed sort keys.
        order = select.args.get("order")
        sort_refs: list[tuple[tuple[str, object], bool, bool | None]] = []
        hidden: list[exp.Expression] = []
        if order is not None:
            names = [n.lower() for n, _ in outputs]
            item_sql = [i.unalias().sql() for i in select.expressions]
            for o in order.expressions:
                e, desc, nulls_first = o.this, bool(o.args.get("desc")), o.args.get("nulls_first")
                if isinstance(e, exp.Column) and not e.table and e.name.lower() in names:
                    sort_refs.append((("out", names.index(e.name.lower())), desc, nulls_first))
                elif isinstance(e, exp.Literal) and not e.is_string and e.this.isdigit():
                    sort_refs.append((("out", int(e.this) - 1), desc, nulls_first))
                elif e.sql() in item_sql:
                    sort_refs.append((("out", item_sql.index(e.sql())), desc, nulls_first))
                else:
                    if distinct:
                        raise InvalidSqlError("ORDER BY items must appear in the select list with SELECT DISTINCT")
                    sort_refs.append((("hidden", len(hidden)), desc, nulls_first))
                    hidden.append(self._rewrite(e, stream))

        upstream = {p.name: p for p in stream.node.ports}
        trivial = (not hidden and all(isinstance(r, exp.Column) and r.name.lower() == n.lower() for n, r in outputs)
                   and len({r.name for _, r in outputs}) == len(outputs))
        if trivial:
            result = QueryResult(stream.node, [(n.lower(), r.name) for n, r in outputs])
        else:
            result = self._project_expression(stream, outputs, hidden, upstream, label)
        sort_keys = []
        for (where, index), desc, nulls_first in sort_refs:
            port = result.columns[index][1] if where == "out" else result.hidden[index]
            sort_keys.append((port, desc, nulls_first))
        return result, sort_keys

    def _project_expression(self, stream: Stream, outputs, hidden, upstream: dict[str, Port],
                            label: str) -> QueryResult:
        node = self.plan.add(P.EXPRESSION, f"EXP_{label}")
        taken: set[str] = set()
        in_names: dict[str, str] = {}      # upstream port -> port in this Expression
        passthrough_outputs: dict[int, str] = {}

        # A bare column selected under its own name becomes an INPUT/OUTPUT port.
        for i, (name, r) in enumerate(outputs):
            if isinstance(r, exp.Column) and r.name.lower() == name.lower() and r.name not in in_names:
                in_names[r.name] = r.name
                taken.add(r.name.upper())
                passthrough_outputs[i] = r.name
        out_names: dict[int, str] = {}
        for i, (name, _) in enumerate(outputs):
            out_names[i] = passthrough_outputs.get(i) or unique_port_name(name.upper(), taken)
        hidden_names = [unique_port_name(f"SORT_KEY{i + 1}", taken) for i in range(len(hidden))]

        referenced: list[str] = []
        for _, r in outputs:
            referenced += [c.name for c in r.find_all(exp.Column)]
        for r in hidden:
            referenced += [c.name for c in r.find_all(exp.Column)]
        if not referenced:
            referenced = [stream.visible_ports()[0].name]   # an Expression needs a connected input
        for port in dict.fromkeys(referenced):
            if port not in in_names:
                in_names[port] = port if port.upper() not in taken else unique_port_name(f"{port}_IN", taken)
                taken.add(in_names[port].upper())

        io_ports = set(passthrough_outputs.values())
        for port, local in in_names.items():
            if local in io_ports:
                continue
            node.ports.append(Port(local, upstream[port].type, P.INPUT, expression=local))
        types = {in_names[p]: upstream[p].type for p in in_names}
        translator = self._translator(types)

        def localize(e: exp.Expression) -> exp.Expression:
            return _substitute(e, lambda n: _port_ref(in_names[n.name]) if isinstance(n, exp.Column) else None)

        for i, (_, r) in enumerate(outputs):
            name = out_names[i]
            if i in passthrough_outputs:
                node.ports.append(Port(name, upstream[r.name].type, P.INPUT_OUTPUT, expression=name))
                continue
            local = localize(r)
            node.ports.append(Port(name, translator.type_of(local), P.OUTPUT, expression=translator.translate(local)))
        for name, r in zip(hidden_names, hidden):
            local = localize(r)
            node.ports.append(Port(name, translator.type_of(local), P.OUTPUT, expression=translator.translate(local)))
        self.plan.link(stream.node, node, [(p, local) for p, local in in_names.items()])
        return QueryResult(node, [(n.lower(), out_names[i]) for i, (n, _) in enumerate(outputs)], hidden_names)

    # ------------------------------------------------------------------
    # DISTINCT / ORDER BY / LIMIT on a query result
    # ------------------------------------------------------------------

    def _result_passthrough(self, result: QueryResult, kind: str, name: str, **port_args) -> QueryResult:
        node = self.plan.add(kind, name)
        for p in result.ports():
            node.ports.append(Port(p.name, p.type, P.INPUT_OUTPUT,
                                   **({k: v(p) for k, v in port_args.items()} if port_args else {})))
        self.plan.link(result.node, node, [(p.name, p.name) for p in node.ports])
        return QueryResult(node, list(result.columns), list(result.hidden))

    def _distinct(self, result: QueryResult, name: str) -> QueryResult:
        ports = result.ports()
        stream = Stream(node=result.node, extra=[p.name for p in ports])
        stream, keys = self._string_key_ports(stream, [p.name for p in ports], f"EXP_{name}_KEYS")
        if not keys:
            return self._result_passthrough(result, P.AGGREGATOR, name,
                                            group_by=lambda p: True, expression=lambda p: p.name)
        # strings the database treats as equal collapse into one row, which keeps one of their values
        node = self.plan.add(P.AGGREGATOR, name)
        for key in keys.values():
            node.ports.append(Port(key, stream.node.port(key).type, P.INPUT, expression=key, group_by=True))
        for p in ports:
            grouped = p.name not in keys
            node.ports.append(Port(p.name, p.type, P.INPUT_OUTPUT, expression=p.name if grouped else None,
                                   group_by=grouped))
        self.plan.link(stream.node, node, [(p.name, p.name) for p in node.ports])
        return QueryResult(node, list(result.columns), list(result.hidden))

    def _sorter(self, stream: Stream, keys: list[tuple[str, bool, bool | None]], name: str) -> Stream:
        """Sort `stream` on `keys` = (port, descending, nulls_first).  A
        nulls_first of None means the NULL placement does not matter (group
        and partition keys only need equal values to be adjacent).

        A Sorter has one 'Null Treated Low' setting for all its keys.  When
        the keys need NULLs placed differently, each such key is preceded by a
        computed 0/1 key that puts its NULLs first or last explicitly."""
        placements = {bool(nf) != desc for _, desc, nf in keys if nf is not None}   # True: NULL sorts low
        flags: list[str] = []
        if len(placements) > 1:
            items = [(f"NULLS_{port}", (f"IIF(ISNULL({port}), {0 if nf else 1}, {1 if nf else 0})", dt.INTEGER))
                     for port, _, nf in keys if nf is not None]
            stream = stream.with_node(stream.node)
            stream.extra = list(dict.fromkeys(stream.extra + [port for port, _, _ in keys]))
            stream, flags = self._compute(stream, items, f"EXP_{name}_NULL_ORDER")
            flagged, remaining = [], iter(flags)
            for port, desc, nf in keys:
                if nf is not None:
                    flagged.append((next(remaining), False, None))
                flagged.append((port, desc, nf))
            keys = flagged
            low = True      # irrelevant: every key that cares has its own NULL flag
        elif placements:
            low = placements.pop()
        else:
            low = (self.dialect or "").lower() in _NULLS_LOW_DIALECTS
        node = self.plan.add(P.SORTER, name, attributes={"Null Treated Low": "YES" if low else "NO",
                                                         "Case Sensitive": "NO" if self.case_insensitive else "YES"})
        visible = {p.name: p for p in stream.visible_ports()}
        for p in stream.node.output_ports():
            if any(p.name == k for k, _, _ in keys):
                visible.setdefault(p.name, p)
        key_names = list(dict.fromkeys(k for k, _, _ in keys))
        directions = {}
        for k, desc, _ in keys:
            directions.setdefault(k, desc)
        for k in key_names:
            node.ports.append(Port(k, visible[k].type, P.INPUT_OUTPUT, sort_key=True, descending=directions[k]))
        for n, p in visible.items():
            if n not in directions:
                node.ports.append(Port(n, p.type, P.INPUT_OUTPUT))
        self.plan.link(stream.node, node, [(p.name, p.name) for p in node.ports])
        new = stream.with_node(node)
        new.extra = [p for p in dict.fromkeys(new.extra + key_names) if p not in flags]
        return new

    def _order_limit(self, result: QueryResult, e: exp.Expression, label: str, select: exp.Select | None,
                     sort_keys: list | None = None) -> QueryResult:
        order = e.args.get("order")
        if order is not None and sort_keys is None:
            names = [n for n, _ in result.columns]
            sort_keys = []
            for o in order.expressions:
                key = o.this
                if isinstance(key, exp.Column) and key.name.lower() in names:
                    index = names.index(key.name.lower())
                elif isinstance(key, exp.Literal) and not key.is_string and key.this.isdigit():
                    index = int(key.this) - 1
                else:
                    raise UnsupportedSqlError(f"ORDER BY of a set operation must name an output column: {key.sql()}")
                sort_keys.append((result.columns[index][1], bool(o.args.get("desc")), o.args.get("nulls_first")))
        if sort_keys:
            stream = Stream(node=result.node, extra=[p.name for p in result.ports()])
            sorted_stream = self._sorter(stream, sort_keys, f"SRT_{label}")
            result = QueryResult(sorted_stream.node, list(result.columns), list(result.hidden))

        limit, offset = e.args.get("limit"), e.args.get("offset")
        count = start = None
        if limit is not None:
            if isinstance(limit, exp.Fetch):
                options = limit.args.get("limit_options")
                if options is not None and (options.args.get("percent") or options.args.get("with_ties")):
                    raise UnsupportedSqlError("FETCH ... PERCENT / WITH TIES is not supported")
                count = limit.args.get("count")
            else:
                count = limit.expression
            count = self._int_literal(count, "LIMIT")
        if offset is not None:
            start = self._int_literal(offset.expression, "OFFSET")
        if count is None and not start:
            return result

        stream = Stream(node=result.node, extra=[p.name for p in result.ports()])
        new = self._passthrough(stream, P.EXPRESSION, f"EXP_{label}_ROW_NUMBER")
        taken = {p.name.upper() for p in new.node.ports}
        counter = unique_port_name("v_ROW_NUMBER", taken)
        new.node.ports.append(Port(counter, dt.BIGINT, P.VARIABLE, expression=f"{counter} + 1"))
        row_number = unique_port_name("ROW_NUMBER", taken)
        new.node.ports.append(Port(row_number, dt.BIGINT, P.OUTPUT, expression=counter))
        new.extra.append(row_number)
        start = start or 0
        condition = f"{row_number} > {start}" if start else ""
        if count is not None:
            condition = (condition + " AND " if condition else "") + f"{row_number} <= {start + count}"
        filtered = self._passthrough(new, P.FILTER, f"FIL_{label}_LIMIT", {"Filter Condition": condition})
        return QueryResult(filtered.node, list(result.columns), list(result.hidden))

    @staticmethod
    def _int_literal(e: exp.Expression | None, clause: str) -> int:
        if isinstance(e, exp.Literal) and not e.is_string and e.this.isdigit():
            return int(e.this)
        raise UnsupportedSqlError(f"{clause} must be an integer literal")

    # ------------------------------------------------------------------
    # Set operations
    # ------------------------------------------------------------------

    def _set_operation(self, e: exp.Expression, ctes: dict, label: str) -> QueryResult:
        distinct = e.args.get("distinct") is not False
        if isinstance(e, exp.Union):
            branches = self._flatten_union(e, distinct)
            results = [self._query(b, ctes, f"{label}_{i + 1}") for i, b in enumerate(branches)]
            result = self._union(results, label)
            if distinct:
                result = self._distinct(result, f"AGG_{label}_DISTINCT")
        else:
            if not distinct:
                raise UnsupportedSqlError(f"{type(e).__name__.upper()} ALL is not supported")
            left = self._query(e.left, ctes, f"{label}_1")
            right = self._query(e.right, ctes, f"{label}_2")
            result = self._intersect_except(left, right, isinstance(e, exp.Intersect), label)
        return self._order_limit(result, e, label, select=None)

    @staticmethod
    def _flatten_union(e: exp.Expression, distinct: bool) -> list[exp.Expression]:
        branches = []
        for side in (e.left, e.right):
            same = (isinstance(side, exp.Union) and (side.args.get("distinct") is not False) == distinct
                    and not any(side.args.get(k) for k in ("order", "limit", "offset", "with", "with_")))
            branches += MappingCompiler._flatten_union(side, distinct) if same else [side]
        return branches

    def _check_arity(self, results: list[QueryResult]) -> None:
        widths = {len(r.columns) for r in results}
        if len(widths) != 1:
            raise InvalidSqlError("Each side of a set operation must select the same number of columns")

    def _union(self, results: list[QueryResult], label: str) -> QueryResult:
        self._check_arity(results)
        types = []
        for i in range(len(results[0].columns)):
            t = results[0].node.port(results[0].columns[i][1]).type
            for r in results[1:]:
                t = dt.widen(t, r.node.port(r.columns[i][1]).type)
            types.append(t)
        groups = [f"INPUT{i + 1}" for i in range(len(results))]
        node = self.plan.add(P.UNION, f"UN_{label}", input_groups=groups)
        taken: set[str] = set()
        out_names = []
        for (name, _), t in zip(results[0].columns, types):
            out = unique_port_name(name.upper(), taken)
            out_names.append(out)
            node.ports.append(Port(out, t, P.OUTPUT, group="OUTPUT"))
        for g, r in zip(groups, results):
            links = []
            for (_, port), out, t in zip(r.columns, out_names, types):
                in_name = unique_port_name(out, taken)
                node.ports.append(Port(in_name, t, P.INPUT, group=g, feeds=out))
                links.append((port, in_name))
            self.plan.link(r.node, node, links)
        return QueryResult(node, [(n, out) for (n, _), out in zip(results[0].columns, out_names)])

    def _intersect_except(self, left: QueryResult, right: QueryResult, intersect: bool, label: str) -> QueryResult:
        self._check_arity([left, right])
        left = self._distinct(left, f"AGG_{label}_1_DISTINCT")
        right = self._distinct(right, f"AGG_{label}_2_DISTINCT")

        def keyed(result: QueryResult, side: str, flag: bool) -> tuple[Stream, list[str]]:
            stream = Stream(node=result.node, extra=[p for _, p in result.columns])
            items = []
            for _, port in result.columns:
                # NULLs compare equal in set operations; give them a key that matches.
                items.append((f"SET_KEY{len(items) + 1}", self._null_safe_key(port, result.node.port(port).type)))
            if flag:
                items.append(("MATCHED", ("1", dt.INTEGER)))
            return self._compute(stream, items, f"EXP_{label}_{side}_SET_KEYS")

        left_stream, left_keys = keyed(left, "1", False)
        right_stream, right_keys = keyed(right, "2", True)
        matched = right_keys.pop()
        node = self.plan.add(P.JOINER, f"JNR_{label}",
                             attributes={"Join Type": "Normal Join" if intersect else "Master Outer Join"})
        taken: set[str] = set()
        maps = []
        for stream, port_type, names in ((left_stream, P.INPUT_OUTPUT, [p for _, p in left.columns] + left_keys),
                                         (right_stream, P.MASTER, right_keys + [matched])):
            mapping = {}
            for n in names:
                mapping[n] = unique_port_name(n, taken)
                node.ports.append(Port(mapping[n], stream.node.port(n).type, port_type))
            self.plan.link(stream.node, node, list(mapping.items()))
            maps.append(mapping)
        node.attributes["Join Condition"] = " AND ".join(
            f"{maps[1][r]} = {maps[0][l]}" for l, r in zip(left_keys, right_keys))
        columns = [(n, maps[0][p]) for n, p in left.columns]
        if intersect:
            return QueryResult(node, columns)
        stream = Stream(node=node, extra=[p for _, p in columns] + [maps[1][matched]])
        filtered = self._passthrough(stream, P.FILTER, f"FIL_{label}_EXCEPT",
                                     {"Filter Condition": f"ISNULL({maps[1][matched]})"})
        return QueryResult(filtered.node, columns)

    # ------------------------------------------------------------------
    # Target
    # ------------------------------------------------------------------

    def _target(self, result: QueryResult, target_name: str) -> None:
        table = self.registry.target(target_name)
        if table is None:
            raise InvalidSqlError(f"Target '{target_name}' is not in the target catalog")
        ref_name = self.target_ref_format.format(name=table.table_name)
        node = self.plan.add(P.TARGET, ref_name, ref_name=ref_name, object_name=table.table_name,
                             ports=[Port(f.field_name, f.infa_type, P.INPUT) for f in table.fields])
        links, unmatched = [], []
        for name, port in result.columns:
            field_def = table.field(name)
            if field_def is None:
                unmatched.append(name)
                continue
            if any(to == field_def.field_name for _, to in links):
                raise InvalidSqlError(f"Two select items feed target column {field_def.field_name}")
            links.append((port, field_def.field_name))
        if not links:
            raise InvalidSqlError(f"No select item matches a column of target {table.table_name} "
                                  "(select items are matched to target columns by name)")
        if unmatched:
            self._warn(f"Select items with no matching column in target {table.table_name} are not loaded: "
                       f"{', '.join(unmatched)}")
        fed = {to for _, to in links}
        missing = [f.field_name for f in table.fields if f.field_name not in fed]
        if missing:
            self._warn(f"Target columns not fed by the query: {', '.join(missing)}")
        for port, field_name in links:
            source_type = result.node.port(port).type
            target_type = table.field(field_name).infa_type
            if source_type.is_string and target_type.is_string and source_type.precision > target_type.precision:
                self._warn(f"{port} ({source_type.datatype}({source_type.precision})) may be truncated by "
                           f"target column {field_name} ({target_type.datatype}({target_type.precision}))")
        self.plan.link(result.node, node, links)
