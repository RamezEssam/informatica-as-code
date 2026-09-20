"""
transformer.py

InformaticaTransformer: converts a `logical.dag.LogicalDag` (a small,
op-typed dataflow graph produced from parsed SQL — SOURCE / JOIN /
FILTER / PROJECT / AGGREGATE nodes whose expression-bearing properties
are sqlglot `Expression` trees) into Informatica PowerCenter design
objects from `informatica.models`: a `Mapping` full of `Instance` /
`Transformation` / `Connector` objects, plus the `Source` repository
objects it referenced.

--------------------------------------------------------------------
HOW A NODE BECOMES AN INFORMATICA OBJECT
--------------------------------------------------------------------
    SOURCE      -> Source (repository object, deduped by table name)
                   + an Instance(type=SOURCE) that uses it
    JOIN        -> Transformation(type="Joiner")   [ports mirror both
                   upstream branches; ON-clause becomes the
                   "Join Condition" table attribute]
    FILTER      -> Transformation(type="Filter")   [ports mirror the
                   single upstream branch; predicate becomes the
                   "Filter Condition" table attribute]
    PROJECT     -> Transformation(type="Expression") [one OUTPUT port
                   per SELECT item, expression translated to
                   Informatica expression syntax]
    AGGREGATE   -> Transformation(type="Aggregator") [GROUP BY columns
                   become INPUT/OUTPUT ports flagged "GROUP BY", each
                   aggregate becomes an OUTPUT port]

Every `DagEdge(source, target)` is expanded into one or more field-
level `Connector`s by matching port names between the upstream
instance's exposed ports and the downstream node's *required* input
names (full pass-through for JOIN/FILTER, "whatever columns its
expressions reference" for PROJECT/AGGREGATE).

--------------------------------------------------------------------
LIMITATIONS / THINGS TO VERIFY BEFORE USING THE OUTPUT
--------------------------------------------------------------------
* Source column lists are *inferred* purely from column references
  seen elsewhere in the DAG — not from a real catalog. They will be
  incomplete for any source column that is never referenced, and
  every inferred SourceField gets a placeholder "string"/255
  datatype. Reconcile against the real DBD/catalog before use.
* Output-port datatypes for computed expressions/aggregates are
  guessed from the shape of the expression (numeric-looking function
  -> decimal, CURRENT_DATE -> date/time, everything else -> string).
  These are starting points, not verified metadata.
* Expression translation (`to_informatica_expr`) covers the common
  sqlglot node types (comparisons, boolean logic, CASE, CAST, basic
  math/aggregate functions, BETWEEN, a MEDIAN-only mapping for
  PERCENTILE_CONT). Anything it doesn't recognize is emitted as
  `/* UNSUPPORTED:<NodeType> */` inline and also recorded in
  `TransformResult.warnings` — grep for both before trusting a
  mapping.
* Connector wiring is name-based (case-insensitive, uppercased). A
  bare, unqualified column reference that happens to collide with an
  upstream table alias is treated as "pass through every column of
  that alias" (this is what lets a `PROJECT` node re-select an entire
  upstream branch by its alias). Spot-check ambiguous cases.

--------------------------------------------------------------------
USAGE
--------------------------------------------------------------------
    from logical.dag import LogicalDag
    from informatica.transformer import InformaticaTransformer

    dag: LogicalDag = ...  # built elsewhere from parsed SQL
    result = InformaticaTransformer().transform(dag, mapping_name="m_MY_MAPPING")

    result.mapping     # informatica.models.Mapping
    result.sources     # list[informatica.models.Source]
    result.warnings    # list[str] — everything worth a human review
"""

from __future__ import annotations

import dataclasses
import enum
from collections import deque
from dataclasses import dataclass, field
from typing import Any

from informatica.models import (
    AssociatedSourceInstance,
    Attribute,
    Connector,
    InstanceType,
    Instance,
    Mapping,
    Nullable,
    PortType,
    Source,
    SourceField,
    Target,
    TargetField,
    TargetLoadOrder,
    Transformation,
    TransformField,
    TransformFieldAttribute,
)
from logical.dag import DagEdge, DagNode, LogicalDag
from helper.registry import RegistryProvider

__all__ = ["InformaticaTransformer", "TransformResult", "transform_dag"]


# ============================================================================
# EXPRESSION-TREE HELPERS
# ============================================================================
#
# The DAG's expression-bearing properties ('on', 'predicate', the
# expressions inside PROJECT/AGGREGATE) are sqlglot Expression trees.
# sqlglot stores each node's children in a `.args` dict (e.g.
# `EQ.args == {"this": ..., "expression": ...}`). `_arg` and `_walk`
# below read that shape generically, but fall back to plain attribute
# access / dataclass fields so the same code also works against a
# hand-rolled stand-in for sqlglot in tests or a different SQL parser.

_MISSING = object()


def _arg(node: Any, name: str, default: Any = None) -> Any:
    """Fetch a named child from an expression node.

    Works whether `node` exposes children through a sqlglot-style
    `.args` dict, through dataclass fields (the lightweight
    `Projection`/`Aggregate` wrapper nodes), or through plain
    attributes.
    """
    if node is None:
        return default
    args = getattr(node, "args", None)
    if isinstance(args, dict) and name in args:
        return args[name]
    return getattr(node, name, default)



def _walk(root: Any):
    """Yield `root` and every descendant iteratively."""
    stack = [root]
    visited = set()

    while stack:
        node = stack.pop()
        
        if node is None or isinstance(node, (str, int, float, bool, bytes)):
            continue

        node_id = id(node)
        if node_id in visited:
            continue
        visited.add(node_id)

        if isinstance(node, (list, tuple, set)):
            # Push in reverse order to preserve iteration order
            stack.extend(reversed(node))
            continue

        yield node

        args = getattr(node, "args", None)
        if isinstance(args, dict):
            children = list(args.values())
        elif dataclasses.is_dataclass(node):
            children = [getattr(node, f.name) for f in dataclasses.fields(node)]
        elif hasattr(node, "__dict__"):
            children = list(vars(node).values())
        else:
            children = []

        stack.extend(reversed(children))


# ============================================================================
# RESULT CONTAINER
# ============================================================================


@dataclass
class TransformResult:
    """Everything produced by one `InformaticaTransformer.transform()` call."""

    mapping: Mapping
    sources: list[Source] = field(default_factory=list)
    targets: list[Target] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)


# ============================================================================
# TRANSFORMER
# ============================================================================


class InformaticaTransformer:
    """Transforms a `LogicalDag` into Informatica `Mapping`/`Source` objects.

    One instance is reusable across multiple `transform()` calls; all
    per-run state is reset at the start of each call.
    """

    # Informatica Joiner "Join Type" table-attribute values, keyed by
    # the DAG's JOIN `kind` property.
    _JOIN_TYPE_MAP = {
        "INNER": "Normal Join",
        "LEFT": "Detail Outer Join",
        "RIGHT": "Master Outer Join",
        "FULL": "Full Outer Join",
        "CROSS": "Normal Join",
    }

    # sqlglot CAST target-type names -> Informatica conversion function.
    _CAST_FUNC_MAP = {
        "DECIMAL": "TO_DECIMAL",
        "NUMERIC": "TO_DECIMAL",
        "DATE": "TO_DATE",
        "DATETIME": "TO_DATE",
        "TIMESTAMP": "TO_DATE",
        "INT": "TO_INTEGER",
        "INTEGER": "TO_INTEGER",
        "BIGINT": "TO_INTEGER",
        "SMALLINT": "TO_INTEGER",
        "CHAR": "TO_CHAR",
        "VARCHAR": "TO_CHAR",
        "TEXT": "TO_CHAR",
        "STRING": "TO_CHAR",
        "FLOAT": "TO_FLOAT",
        "DOUBLE": "TO_FLOAT",
        "REAL": "TO_FLOAT",
    }

    # Expression node types whose output is heuristically "numeric".
    _NUMERIC_ROOTS = {"Sum", "Avg", "Round", "Div", "Add", "Sub", "Mul", "Min", "Max"}
    _DATE_ROOTS = {"CurrentDate"}

    def __init__(self) -> None:
        self._reset()

    # ------------------------------------------------------------------
    # Public entry point
    # ------------------------------------------------------------------

    def transform(self, dag: LogicalDag, registry: RegistryProvider, mapping_name: str = "m_GENERATED") -> TransformResult:
        """Transform `dag` into a `TransformResult`.

        Nodes are visited in topological order so that every node's
        upstream ports already exist by the time it is processed.
        """
        self._reset()
        self._dag = dag
        self._alias_columns = self._collect_alias_columns(dag)
        self._registry = registry

        for node in self._topological_order(dag):
            op = self._op_name(node)
            handler = getattr(self, f"_handle_{op.lower()}", None)
            if handler is None:
                self._warn(f"No handler registered for op '{op}' (node {node.id}); node skipped.")
                continue
            handler(node)

        self._connect_edges(dag)

        mapping = Mapping(
            name=mapping_name,
            transformations=self._transformations,
            instances=list(self._instances.values()),
            connectors=self._connectors,
            target_load_order=self._target_load_order,
        )
        return TransformResult(
            mapping=mapping,
            sources=list(self._sources.values()),
            targets=list(self._targets.values()),
            warnings=list(self._warnings),
        )

    # ------------------------------------------------------------------
    # Per-run state
    # ------------------------------------------------------------------

    def _reset(self) -> None:
        self._dag: LogicalDag | None = None

        # lower(alias) -> set of UPPER(column) names referenced anywhere
        # in the DAG for that alias. Built once up front; used both to
        # seed inferred Source field lists and to resolve
        # "SELECT <alias>" wildcard-style projections.
        self._alias_columns: dict[str, set[str]] = {}

        # node.id -> the Instance generated for that node
        self._instances: dict[int, Instance] = {}

        # node.id -> {port_name: TransformField} exposed by that node,
        # i.e. what a downstream node can wire a Connector into.
        self._instance_ports: dict[int, dict[str, TransformField]] = {}

        # node.id -> set of port names this node actually consumes from
        # its upstream node(s), or None to mean "everything available"
        # (used for JOIN/FILTER, which pass every incoming field
        # through untouched).
        self._required_inputs: dict[int, set[str] | None] = {}

        # (node_id, upstream_node_id, original_name) -> final (possibly
        # collision-suffixed) port name, for JOIN/FILTER mirrored ports.
        self._connector_alias: dict[tuple[int, int, str], str] = {}

        self._transformations: list[Transformation] = []
        self._connectors: list[Connector] = []
        self._sources: dict[str, Source] = {}
        self._targets: dict[str, Target] = {}
        self._target_load_order: list[TargetLoadOrder] = []

        self._used_names: set[str] = set()
        self._name_counters: dict[str, int] = {}
        self._warnings: list[str] = []
        self._registry = None

    def _warn(self, message: str) -> None:
        self._warnings.append(message)

    # ------------------------------------------------------------------
    # Small naming / normalization utilities
    # ------------------------------------------------------------------
    @staticmethod
    def sanitize_xml_attribute(val: str) -> str:
        """Sanitizes special characters, quote delimiters, whitespace control characters,
        and non-printable ASCII into explicit XML entities suitable for attributes.
        """
        if not val:
            return ""

        # Character translation table for XML attribute escaping
        # Handles 5 core XML entities + control/whitespace characters
        translation_table = {
            ord("&"): "&amp;",
            ord("<"): "&lt;",
            ord(">"): "&gt;",
            ord('"'): "&quot;",
            ord("'"): "&apos;",
            ord("\r"): "&#xD;",  # Preserves Carriage Return inside attributes
            ord("\n"): "&#xA;",  # Preserves Line Feed / Newline inside attributes
            ord("\t"): "&#x9;",  # Preserves Tab characters inside attributes
        }

        # Escape control characters (0x00 - 0x1F) excluding \t, \n, \r
        for char_code in range(32):
            if char_code not in (9, 10, 13):
                # Replace invalid ASCII control characters with numeric hex entities
                translation_table[char_code] = f"&#x{char_code:X};"

        return val.translate(translation_table)

    @staticmethod
    def _normalize(name: Any) -> str:
        return str(name).strip().strip('"').strip("'").upper()

    @staticmethod
    def _port_precision(datatype: str | None, precision: str | None) -> str:
        """Return a legal PowerCenter port precision for catalog-derived fields."""
        dtype = (datatype or "").upper()
        if dtype in {"DATE", "DATETIME", "DATETIME2", "TIMESTAMP", "TIME"}:
            return str(precision or "29")
        if dtype == "BIGINT":
            return str(precision or "19")
        if dtype in {"INT", "INTEGER", "SMALLINT", "TINYINT"}:
            return str(precision or "10")
        if dtype in {"FLOAT", "DOUBLE", "REAL"}:
            return str(precision or "15")
        if dtype in {"DECIMAL", "NUMERIC", "NUMBER"}:
            return str(precision or "28")
        return str(precision or "255")

    @staticmethod
    def _port_scale(datatype: str | None, scale: str | None) -> str:
        if (datatype or "").upper() in {"DATE", "DATETIME", "DATETIME2", "TIMESTAMP", "TIME"}:
            return str(scale or "9")
        return str(scale or "0")

    def _unique_name(self, base: str) -> str:
        candidate = base or "INST"
        n = 2
        while candidate in self._used_names:
            candidate = f"{base}_{n}"
            n += 1
        self._used_names.add(candidate)
        return candidate

    def _next_name(self, prefix: str) -> str:
        n = self._name_counters.get(prefix, 0) + 1
        self._name_counters[prefix] = n
        name = f"{prefix}_{n}"
        self._used_names.add(name)
        return name

    @staticmethod
    def _unique_field_name(base: str, existing: dict[str, Any]) -> str:
        n = 1
        candidate = f"{base}{n}"
        while candidate in existing:
            n += 1
            candidate = f"{base}{n}"
        return candidate

    def _op_name(self, node: DagNode) -> str:
        value = getattr(node.op, "value", node.op)
        return str(value).upper()

    # ------------------------------------------------------------------
    # Topological ordering
    # ------------------------------------------------------------------

    def _topological_order(self, dag: LogicalDag) -> list[DagNode]:
        in_degree = {nid: 0 for nid in dag.nodes}
        adjacency: dict[int, list[int]] = {nid: [] for nid in dag.nodes}
        for edge in dag.edges:
            if edge.source in adjacency and edge.target in in_degree:
                adjacency[edge.source].append(edge.target)
                in_degree[edge.target] += 1

        queue = deque(nid for nid, deg in in_degree.items() if deg == 0)
        ordered: list[int] = []
        while queue:
            nid = queue.popleft()
            ordered.append(nid)
            for nxt in adjacency[nid]:
                in_degree[nxt] -= 1
                if in_degree[nxt] == 0:
                    queue.append(nxt)

        if len(ordered) != len(dag.nodes):
            self._warn(
                "DAG is not a strict DAG (cycle or dangling edge detected); "
                "remaining nodes were appended in insertion order, which may "
                "produce an invalid mapping."
            )
            seen = set(ordered)
            ordered.extend(nid for nid in dag.nodes if nid not in seen)

        return [dag.nodes[nid] for nid in ordered]

    # ------------------------------------------------------------------
    # Pass 1: alias -> referenced-column registry
    # ------------------------------------------------------------------

    def _collect_alias_columns(self, dag: LogicalDag) -> dict[str, set[str]]:
        registry: dict[str, set[str]] = {}
        for node in dag.nodes.values():
            for value in node.properties.values():
                for sub in _walk(value):
                    if type(sub).__name__ != "Column":
                        continue
                    table = _arg(sub, "table")
                    table_name = _arg(table, "this") if table is not None else None
                    ident = _arg(sub, "this")
                    col_name = _arg(ident, "this") if ident is not None else None
                    if table_name and col_name:
                        registry.setdefault(str(table_name).lower(), set()).add(
                            self._normalize(col_name)
                        )
        return registry

    def _extract_column_names(self, expr: Any) -> set[str]:
        names: set[str] = set()
        for sub in _walk(expr):
            if type(sub).__name__ != "Column":
                continue
            ident = _arg(sub, "this")
            col_name = _arg(ident, "this") if ident is not None else None
            if col_name:
                names.add(self._normalize(col_name))
        return names

    # ------------------------------------------------------------------
    # Node handlers: SOURCE
    # ------------------------------------------------------------------

    def _handle_source(self, node: DagNode) -> None:
        props = node.properties
        table_name = self._normalize(props.get("name") or f"SRC_{node.id}")
        alias = props.get("alias") or table_name

        source_table = self._registry.sources.get(table_name)
        
        if source_table is None:
            raise KeyError(f"{table_name} is missing from source registry")

        source = Source(
            name=table_name,
            database_type=(props.get("db") or props.get("catalog") or "Oracle") or "Oracle",
            fields=[
                SourceField(
                    name=col.field_name,
                    datatype=col.field_dtype,
                    precision=col.field_dtype_params.get("p") or col.field_dtype_params.get("n") or "",
                    scale=col.field_dtype_params.get("s") or "",
                    nullable="NOTNULL" if col.field_constraints.get("NotNullColumnConstraint") else "NULL",
                )
                for col in source_table.fields
            ],
        )
        self._sources[table_name] = source

        instance_name = self._unique_name(self._normalize(alias))
        instance = Instance(
            name=instance_name,
            type=InstanceType.SOURCE.value,
            transformation_name=source.name,
        )
        self._instances[node.id] = instance

        ports = {
            f.name: TransformField(
                name=f.name,
                datatype=f.datatype or "string",
                port_type=PortType.OUTPUT.value,
                precision=self._port_precision(f.datatype, f.precision),
                scale=self._port_scale(f.datatype, f.scale),
            )
            for f in source.fields
        }
        self._instance_ports[node.id] = ports
        self._required_inputs[node.id] = set()
        
        
    # ------------------------------------------------------------------
    # Node handlers: SOURCE QUALIFIER
    # ------------------------------------------------------------------
    def _handle_source_qualifier(self, node: DagNode) -> None:
        upstream_ids = self._dag.inputs(node) if self._dag else []
        fields, ports = self._mirror_ports(node, upstream_ids)
        if node.properties.get("fields"):
            referenced_fields = [tf.name.upper() for tf in node.properties.get("fields")]
            fields = [f for f in fields if f.name in referenced_fields]
            ports = {name: tf for name, tf in ports.items() if name in referenced_fields}

        predicate = node.properties.get("predicate")
        # ElementTree performs XML escaping while serializing.  Escaping here
        # would turn '&' into the literal text '&amp;' in the repository.
        condition_text = self.to_informatica_expr(predicate) if predicate is not None else "TRUE"
        transformation_name = node.properties.get("name")
        transformation = Transformation(
            name=transformation_name,
            type="Source Qualifier",
            fields=fields,
            table_attributes=[
                Attribute(name="Source Filter", value=condition_text),
                Attribute(name="Select Distinct", value="YES" if node.properties.get("is_distinct") else "NO")
            ],
        )
        self._transformations.append(transformation)

        instance = Instance(
            name=transformation_name,
            type=InstanceType.TRANSFORMATION.value,
            transformation_type="Source Qualifier",
            transformation_name=transformation_name,
            associated_source_instances=[
                AssociatedSourceInstance(name=self._instances[uid].name)
                for uid in upstream_ids
                if self._instances.get(uid) is not None
                and self._instances[uid].type == InstanceType.SOURCE.value
            ],
        )
        self._instances[node.id] = instance
        self._instance_ports[node.id] = ports
        self._required_inputs[node.id] = None  # full pass-through        
    # ------------------------------------------------------------------
    # Node handlers: TARGET
    # ------------------------------------------------------------------
        
    def _handle_target(self, node: DagNode) -> None:
        props = node.properties
        table_name = self._normalize(props.get("name") or f"TRGT_{node.id}")
        alias = props.get("alias") or table_name

        target_table = self._registry.targets.get(table_name)
        
        if target_table is None:
            raise KeyError(f"{table_name} is missing from target registry")

        target = Target(
            name=table_name,
            database_type=(props.get("db") or props.get("catalog") or "Oracle") or "Oracle",
            fields=[
                TargetField(
                    name=col.field_name,
                    datatype=col.field_dtype,
                    precision=col.field_dtype_params.get("p") or col.field_dtype_params.get("n") or "",
                    scale=col.field_dtype_params.get("s") or "",
                    nullable="NOTNULL" if col.field_constraints.get("NotNullColumnConstraint") else "NULL",
                )
                for col in target_table.fields
            ],
        )
        self._targets[table_name] = target

        instance_name = self._unique_name(self._normalize(alias))
        instance = Instance(
            name=instance_name,
            type=InstanceType.TARGET.value,
            transformation_name=target.name,
        )
        self._instances[node.id] = instance
        self._target_load_order.append(TargetLoadOrder(target_instance=instance_name, order=str(len(self._target_load_order) + 1)))

        ports = {
            f.name: TransformField(
                name=f.name,
                datatype=f.datatype or "string",
                port_type=PortType.INPUT.value,
                precision=self._port_precision(f.datatype, f.precision),
                scale=self._port_scale(f.datatype, f.scale),
            )
            for f in target.fields
        }
        self._instance_ports[node.id] = ports
        self._required_inputs[node.id] = None
    # ------------------------------------------------------------------
    # Shared helper: mirror every upstream port through unchanged
    # (used by JOIN and FILTER, both of which pass every incoming
    # field through by default in Informatica).
    # ------------------------------------------------------------------

    def _mirror_ports(
        self, node: DagNode, upstream_ids: list[int]
    ) -> tuple[list[TransformField], dict[str, TransformField]]:
        fields: list[TransformField] = []
        ports: dict[str, TransformField] = {}
        for uid in upstream_ids:
            for name, upstream_field in self._instance_ports.get(uid, {}).items():
                final_name = name
                if final_name in ports:
                    final_name = self._unique_field_name(final_name, ports)
                    self._warn(
                        f"Field '{name}' arrives from more than one branch into "
                        f"node {node.id}; renamed to '{final_name}' on that side."
                    )
                tf = TransformField(
                    name=final_name,
                    datatype=upstream_field.datatype,
                    port_type=PortType.INPUT_OUTPUT.value,
                    precision=upstream_field.precision,
                    scale=upstream_field.scale,
                )
                ports[final_name] = tf
                fields.append(tf)
                self._connector_alias[(node.id, uid, name)] = final_name
        return fields, ports

    def _source_aliases_for_node(self, node_id: int) -> set[str]:
        """Find the SQL source aliases that feed a DAG node."""
        if self._dag is None:
            return set()
        node = self._dag.nodes.get(node_id)
        if node is None:
            return set()
        if self._op_name(node) == "SOURCE":
            return {self._normalize(node.properties.get("alias") or node.properties.get("name") or "")}
        aliases: set[str] = set()
        for upstream_id in self._dag.inputs(node):
            aliases |= self._source_aliases_for_node(upstream_id)
        return aliases

    def _join_operand(self, node: DagNode, value: Any, upstream_ids: list[int], master_id: int) -> tuple[str, int | None]:
        """Render a join operand and resolve a qualified SQL column to its port."""
        if type(value).__name__ != "Column":
            return self.to_informatica_expr(value), None
        identifier = _arg(value, "this")
        column_name = self._normalize(_arg(identifier, "this", ""))
        table = _arg(value, "table")
        table_name = self._normalize(_arg(table, "this", "")) if table is not None else ""
        candidates = [uid for uid in upstream_ids if not table_name or table_name in self._source_aliases_for_node(uid)]
        # CTE aliases are not necessarily source-table aliases by the time a
        # logical JOIN is built.  A unique port name is still an unambiguous
        # way to identify its incoming branch.
        if len(candidates) != 1:
            by_port = [uid for uid in upstream_ids if column_name in self._instance_ports.get(uid, {})]
            if len(by_port) == 1:
                candidates = by_port
        if len(candidates) != 1:
            return column_name, None
        upstream_id = candidates[0]
        port_name = self._connector_alias.get((node.id, upstream_id, column_name), column_name)
        return port_name, upstream_id

    def _join_condition(self, node: DagNode, expression: Any, upstream_ids: list[int], master_id: int) -> str:
        """Emit master-port-first conditions using collision-safe port names."""
        cls = type(expression).__name__
        if cls in {"And", "Or"}:
            left = self._join_condition(node, _arg(expression, "this"), upstream_ids, master_id)
            right = self._join_condition(node, _arg(expression, "expression"), upstream_ids, master_id)
            return f"{left} {'AND' if cls == 'And' else 'OR'} {right}"
        operators = {"EQ": "=", "NEQ": "!=", "GT": ">", "GTE": ">=", "LT": "<", "LTE": "<="}
        if cls in operators:
            left, left_source = self._join_operand(node, _arg(expression, "this"), upstream_ids, master_id)
            right, right_source = self._join_operand(node, _arg(expression, "expression"), upstream_ids, master_id)
            if right_source == master_id and left_source != master_id:
                left, right = right, left
            return f"{left} {operators[cls]} {right}"
        return self.to_informatica_expr(expression)

    def _join_sources(self, node: DagNode, expression: Any, upstream_ids: list[int], master_id: int) -> set[int]:
        sources: set[int] = set()
        for part in _walk(expression):
            if type(part).__name__ == "Column":
                _, source = self._join_operand(node, part, upstream_ids, master_id)
                if source is not None:
                    sources.add(source)
        return sources

    @staticmethod
    def _and_terms(expression: Any) -> list[Any]:
        if type(expression).__name__ != "And":
            return [expression]
        return InformaticaTransformer._and_terms(_arg(expression, "this")) + InformaticaTransformer._and_terms(_arg(expression, "expression"))

    def _append_source_filter(self, upstream_id: int, condition: str) -> bool:
        instance = self._instances.get(upstream_id)
        if instance is None or instance.transformation_type != "Source Qualifier":
            return False
        transformation = next((t for t in self._transformations if t.name == instance.transformation_name), None)
        if transformation is None:
            return False
        existing = next((a for a in transformation.table_attributes if a.name == "Source Filter"), None)
        if existing is None:
            transformation.table_attributes.append(Attribute(name="Source Filter", value=condition))
        elif existing.value in {"", "TRUE"}:
            existing.value = condition
        else:
            existing.value = f"({existing.value}) AND ({condition})"
        return True

    # ------------------------------------------------------------------
    # Node handlers: JOIN
    # ------------------------------------------------------------------

    def _handle_join(self, node: DagNode) -> None:
        props = node.properties
        upstream_ids = self._dag.inputs(node) if self._dag else []
        fields, ports = self._mirror_ports(node, upstream_ids)

        # A Joiner requires one input group to be the master group.  SQL's
        # right input is master for INNER/LEFT joins; reverse that for RIGHT.
        # FULL joins still need manual review in PowerCenter, but remain
        # structurally valid with the right branch as master.
        if upstream_ids:
            master_id = upstream_ids[0] if str(props.get("kind", "")).upper() == "RIGHT" else upstream_ids[-1]
            for original_name in self._instance_ports.get(master_id, {}):
                final_name = self._connector_alias.get((node.id, master_id, original_name), original_name)
                if final_name in ports:
                    ports[final_name].port_type = "INPUT/OUTPUT/MASTER"

        condition_expr = props.get("on")
        join_terms: list[str] = []
        if condition_expr is not None and upstream_ids:
            for term in self._and_terms(condition_expr):
                term_sources = self._join_sources(node, term, upstream_ids, master_id)
                term_text = self._join_condition(node, term, upstream_ids, master_id)
                if len(term_sources) == 1 and self._append_source_filter(next(iter(term_sources)), term_text):
                    continue
                join_terms.append(term_text)
        condition_text = " AND ".join(join_terms)

        if props.get("using"):
            self._warn(
                f"JOIN ... USING clause on node {node.id} was not expanded into "
                "an explicit join condition; fill in 'Join Condition' manually."
            )

        join_type = self._JOIN_TYPE_MAP.get(str(props.get("kind", "")).upper(), "Normal Join")

        transformation_name = self._next_name("JNR")
        transformation = Transformation(
            name=transformation_name,
            type="Joiner",
            fields=fields,
            table_attributes=[
                Attribute(name="Join Condition", value=condition_text),
                Attribute(name="Join Type", value=join_type),
            ],
        )
        self._transformations.append(transformation)

        instance = Instance(
            name=transformation_name,
            type=InstanceType.TRANSFORMATION.value,
            transformation_type="Joiner",
            transformation_name=transformation_name,
        )
        self._instances[node.id] = instance
        self._instance_ports[node.id] = ports
        self._required_inputs[node.id] = None  # full pass-through, both sides

    # ------------------------------------------------------------------
    # Node handlers: FILTER
    # ------------------------------------------------------------------

    def _handle_filter(self, node: DagNode) -> None:
        upstream_ids = self._dag.inputs(node) if self._dag else []
        fields, ports = self._mirror_ports(node, upstream_ids)

        predicate = node.properties.get("predicate")
        condition_text = self.to_informatica_expr(predicate) if predicate is not None else "TRUE"

        transformation_name = self._next_name("FIL")
        transformation = Transformation(
            name=transformation_name,
            type="Filter",
            fields=fields,
            table_attributes=[Attribute(name="Filter Condition", value=condition_text)],
        )
        self._transformations.append(transformation)

        instance = Instance(
            name=transformation_name,
            type=InstanceType.TRANSFORMATION.value,
            transformation_type="Filter",
            transformation_name=transformation_name,
        )
        self._instances[node.id] = instance
        self._instance_ports[node.id] = ports
        self._required_inputs[node.id] = None  # full pass-through

    # ------------------------------------------------------------------
    # Node handlers: PROJECT
    # ------------------------------------------------------------------

    def _wildcard_token(self, expr: Any) -> str:
        ident = _arg(expr, "this")
        token = _arg(ident, "this") if ident is not None else ""
        return str(token).lower()

    def _try_wildcard_alias(
        self, expr: Any, upstream_ids: list[int]
    ) -> dict[str, TransformField] | None:
        """If `expr` is a bare, unqualified column whose name matches a
        known table alias (e.g. `SELECT a` meaning "everything from
        alias a"), resolve it to that alias's full set of referenced
        upstream fields instead of a single literal column."""
        if type(expr).__name__ != "Column":
            return None
        if _arg(expr, "table"):
            return None  # a genuinely qualified column, not a wildcard
        token = self._wildcard_token(expr)
        if not token or token not in self._alias_columns:
            return None
        referenced = self._alias_columns[token]
        resolved: dict[str, TransformField] = {}
        for uid in upstream_ids:
            for name, pfield in self._instance_ports.get(uid, {}).items():
                if name in referenced:
                    resolved[name] = pfield
        return resolved or None

    def _handle_project(self, node: DagNode) -> None:
        upstream_ids = self._dag.inputs(node) if self._dag else []
        fields: list[TransformField] = []
        ports: dict[str, TransformField] = {}
        consumed: set[str] = set()
        fallback_counter = 0

        for projection in node.properties.get("expressions", []):
            expr = _arg(projection, "expression")
            alias = _arg(projection, "alias")

            wildcard = self._try_wildcard_alias(expr, upstream_ids)
            if wildcard is not None:
                token = self._wildcard_token(expr)
                consumed |= self._alias_columns.get(token, set())
                for name, source_field in wildcard.items():
                    if name in ports:
                        continue
                    tf = TransformField(
                        name=name,
                        datatype=source_field.datatype,
                        port_type=PortType.OUTPUT.value,
                        precision=source_field.precision,
                        scale=source_field.scale,
                        expression=name,
                        expression_type="GENERAL",
                    )
                    ports[name] = tf
                    fields.append(tf)
                continue

            consumed |= self._extract_column_names(expr)

            if alias:
                name = self._normalize(alias)
            elif type(expr).__name__ == "Column":
                ident = _arg(expr, "this")
                name = self._normalize(_arg(ident, "this", f"COL_{fallback_counter}"))
            else:
                fallback_counter += 1
                name = f"{type(expr).__name__.upper()}_{fallback_counter}"
                self._warn(
                    f"Unaliased expression in PROJECT node {node.id}; generated "
                    f"port name '{name}'. Consider adding an explicit alias in "
                    "the source SQL for a more meaningful field name."
                )

            if name in ports:
                name = self._unique_field_name(name, ports)

            expr_text = self.to_informatica_expr(expr)
            datatype, precision, scale = self._guess_datatype(expr)
            tf = TransformField(
                name=name,
                datatype=datatype,
                port_type=PortType.OUTPUT.value,
                precision=precision,
                scale=scale,
                expression=expr_text,
                expression_type="GENERAL",
            )
            ports[name] = tf
            fields.append(tf)

        # Every referenced upstream field must exist as an INPUT (or
        # INPUT/OUTPUT) port in an Expression transformation.  Previously we
        # connected into output-only ports, which PowerCenter correctly rejects.
        input_fields: list[TransformField] = []
        for name in sorted(consumed):
            upstream_field = self._lookup_upstream_field(upstream_ids, name)
            if upstream_field is None:
                self._warn(f"Expression node {node.id} references unknown input port '{name}'.")
                continue
            output = ports.get(name)
            if output is not None:
                output.port_type = PortType.INPUT_OUTPUT.value
                continue
            input_fields.append(TransformField(
                name=name,
                datatype=upstream_field.datatype,
                port_type=PortType.INPUT.value,
                precision=upstream_field.precision,
                scale=upstream_field.scale,
            ))

        transformation_name = self._next_name("EXP")
        transformation = Transformation(name=transformation_name, type="Expression", fields=input_fields + fields)
        self._transformations.append(transformation)

        instance = Instance(
            name=transformation_name,
            type=InstanceType.TRANSFORMATION.value,
            transformation_type="Expression",
            transformation_name=transformation_name,
        )
        self._instances[node.id] = instance
        self._instance_ports[node.id] = ports
        self._required_inputs[node.id] = consumed

    # ------------------------------------------------------------------
    # Node handlers: AGGREGATE
    # ------------------------------------------------------------------

    def _lookup_upstream_field(self, upstream_ids: list[int], name: str) -> TransformField | None:
        for uid in upstream_ids:
            found = self._instance_ports.get(uid, {}).get(name)
            if found is not None:
                return found
        return None

    def _handle_aggregate(self, node: DagNode) -> None:
        upstream_ids = self._dag.inputs(node) if self._dag else []
        props = node.properties
        fields: list[TransformField] = []
        ports: dict[str, TransformField] = {}
        consumed: set[str] = set()

        for col in props.get("group_by", []):
            names = self._extract_column_names(col)
            consumed |= names
            for name in names:
                if name in ports:
                    continue
                upstream_field = self._lookup_upstream_field(upstream_ids, name)
                tf = TransformField(
                    name=name,
                    datatype=upstream_field.datatype if upstream_field else "string",
                    port_type=PortType.INPUT_OUTPUT.value,
                    precision=upstream_field.precision if upstream_field else "255",
                    scale=upstream_field.scale if upstream_field else None,
                    attributes=[TransformFieldAttribute(name="GROUP BY", value="YES")],
                )
                ports[name] = tf
                fields.append(tf)

        for agg in props.get("aggregates", []):
            expr = _arg(agg, "expression")
            alias = _arg(agg, "alias")
            name = self._normalize(alias) if alias else f"AGG_{len(fields) + 1}"
            if name in ports:
                name = self._unique_field_name(name, ports)
            consumed |= self._extract_column_names(expr)
            expr_text = self.to_informatica_expr(expr)
            datatype, precision, scale = self._guess_datatype(expr)
            tf = TransformField(
                name=name,
                datatype=datatype,
                port_type=PortType.OUTPUT.value,
                precision=precision,
                scale=scale,
                expression=expr_text,
                expression_type="GENERAL",
            )
            ports[name] = tf
            fields.append(tf)

        transformation_name = self._next_name("AGG")
        transformation = Transformation(name=transformation_name, type="Aggregator", fields=fields)
        self._transformations.append(transformation)

        instance = Instance(
            name=transformation_name,
            type=InstanceType.TRANSFORMATION.value,
            transformation_type="Aggregator",
            transformation_name=transformation_name,
        )
        self._instances[node.id] = instance
        self._instance_ports[node.id] = ports
        self._required_inputs[node.id] = consumed
        
    # ------------------------------------------------------------------
    # Node handlers: DISTINCT
    # ------------------------------------------------------------------
    def _handle_distinct(self, node: DagNode) -> None:
        upstream_ids = self._dag.inputs(node) if self._dag else []
        props = node.properties
        fields: list[TransformField] = []
        ports: dict[str, TransformField] = {}
        consumed: set[str] = set()

        for col in props.get("columns", []):
            names = self._extract_column_names(col)
            consumed |= names
            for name in names:
                if name in ports:
                    continue
                upstream_field = self._lookup_upstream_field(upstream_ids, name)
                tf = TransformField(
                    name=name,
                    datatype=upstream_field.datatype if upstream_field else "string",
                    port_type=PortType.INPUT_OUTPUT.value,
                    precision=upstream_field.precision if upstream_field else "255",
                    scale=upstream_field.scale if upstream_field else None,
                    attributes=[TransformFieldAttribute(name="GROUP BY", value="YES")],
                )
                ports[name] = tf
                fields.append(tf)

        for agg in props.get("aggregates", []):
            expr = _arg(agg, "expression")
            alias = _arg(agg, "alias")
            name = self._normalize(alias) if alias else f"AGG_{len(fields) + 1}"
            if name in ports:
                name = self._unique_field_name(name, ports)
            consumed |= self._extract_column_names(expr)
            expr_text = self.to_informatica_expr(expr)
            datatype, precision, scale = self._guess_datatype(expr)
            tf = TransformField(
                name=name,
                datatype=datatype,
                port_type=PortType.OUTPUT.value,
                precision=precision,
                scale=scale,
                expression=expr_text,
                expression_type="GENERAL",
            )
            ports[name] = tf
            fields.append(tf)

        transformation_name = self._next_name("AGG")
        transformation = Transformation(name=transformation_name, type="Aggregator", fields=fields)
        self._transformations.append(transformation)

        instance = Instance(
            name=transformation_name,
            type=InstanceType.TRANSFORMATION.value,
            transformation_type="Aggregator",
            transformation_name=transformation_name,
        )
        self._instances[node.id] = instance
        self._instance_ports[node.id] = ports
        self._required_inputs[node.id] = consumed
    # ------------------------------------------------------------------
    # Datatype heuristics
    # ------------------------------------------------------------------

    def _guess_datatype(self, expr: Any) -> tuple[str, str, str | None]:
        """Best-effort (datatype, precision, scale) guess for a computed
        expression's output port. This is a heuristic, not a real type
        inference engine — always verify against expected results."""
        cls = type(expr).__name__

        if cls == "Count":
            return "integer", "10", None

        if cls == "Cast":
            to_type = _arg(expr, "to")
            dtype = _arg(to_type, "this") if to_type is not None else None
            dtype_name = str(getattr(dtype, "name", dtype)).upper() if dtype is not None else ""
            if dtype_name in ("DATE", "DATETIME", "TIMESTAMP"):
                return "date/time", "29", None
            if dtype_name in ("INT", "INTEGER", "BIGINT", "SMALLINT"):
                return "integer", "10", None
            if dtype_name in ("DECIMAL", "NUMERIC", "FLOAT", "DOUBLE", "REAL"):
                return "decimal", "28", "10"
            return "string", "255", None

        if cls in self._NUMERIC_ROOTS or cls == "WithinGroup":
            return "decimal", "28", "10"

        if cls in self._DATE_ROOTS:
            return "date/time", "29", None

        return "string", "255", None

    # ------------------------------------------------------------------
    # Expression translation: sqlglot Expression -> Informatica syntax
    # ------------------------------------------------------------------

    def to_informatica_expr(self, expr: Any) -> str:
        """Best-effort translation of a sqlglot expression tree into
        Informatica expression-language syntax. Unrecognized node types
        are emitted as `/* UNSUPPORTED:<Type> */` and logged as a
        warning rather than silently guessed at."""
        if expr is None:
            return ""
        if isinstance(expr, str):
            return expr
        if isinstance(expr, (int, float)):
            return str(expr)

        cls = type(expr).__name__
        handler = getattr(self, f"_expr_{cls.lower()}", None)
        if handler is not None:
            return handler(expr)

        # Generic fallback for simple unary function-shaped nodes
        # (UPPER, LOWER, TRIM, LENGTH, ABS, ... ) that don't need a
        # dedicated handler: NodeName(this=<x>) -> "NODENAME(<x>)".
        this_arg = _arg(expr, "this", _MISSING)
        if this_arg is not _MISSING and this_arg is not None and not isinstance(this_arg, (list, tuple)):
            inner = self.to_informatica_expr(this_arg)
            return f"{cls.upper()}({inner})"

        sql_method = getattr(expr, "sql", None)
        if callable(sql_method):
            try:
                return str(sql_method())
            except Exception:  # pragma: no cover - defensive, best effort only
                pass

        self._warn(f"Unsupported expression node type '{cls}' encountered during translation.")
        return f"/* UNSUPPORTED:{cls} */"

    def _binary(self, expr: Any, op_symbol: str) -> str:
        left = self.to_informatica_expr(_arg(expr, "this"))
        right = self.to_informatica_expr(_arg(expr, "expression"))
        return f"{left} {op_symbol} {right}"

    def _expr_identifier(self, expr: Any) -> str:
        return str(_arg(expr, "this", ""))

    def _expr_column(self, expr: Any) -> str:
        # Informatica ports are referenced by name only within a
        # transformation, so the table qualifier is intentionally
        # dropped here.
        ident = _arg(expr, "this")
        return self.to_informatica_expr(ident) if ident is not None else ""

    def _expr_literal(self, expr: Any) -> str:
        value = _arg(expr, "this")
        is_string = bool(_arg(expr, "is_string", False))
        if is_string:
            escaped = str(value).replace("'", "''")
            return f"'{escaped}'"
        return str(value)

    def _expr_star(self, expr: Any) -> str:
        self._warn(
            "SELECT * could not be expanded into explicit ports; add explicit "
            "columns upstream or extend the transformer's wildcard handling."
        )
        return "*"

    def _expr_eq(self, expr: Any) -> str:
        return self._binary(expr, "=")

    def _expr_neq(self, expr: Any) -> str:
        return self._binary(expr, "<>")

    def _expr_gt(self, expr: Any) -> str:
        return self._binary(expr, ">")

    def _expr_gte(self, expr: Any) -> str:
        return self._binary(expr, ">=")

    def _expr_lt(self, expr: Any) -> str:
        return self._binary(expr, "<")

    def _expr_lte(self, expr: Any) -> str:
        return self._binary(expr, "<=")

    def _expr_and(self, expr: Any) -> str:
        return self._binary(expr, "AND")

    def _expr_or(self, expr: Any) -> str:
        return self._binary(expr, "OR")

    def _expr_add(self, expr: Any) -> str:
        return self._binary(expr, "+")

    def _expr_sub(self, expr: Any) -> str:
        return self._binary(expr, "-")

    def _expr_mul(self, expr: Any) -> str:
        return self._binary(expr, "*")

    def _expr_div(self, expr: Any) -> str:
        return self._binary(expr, "/")

    def _expr_not(self, expr: Any) -> str:
        inner = self.to_informatica_expr(_arg(expr, "this"))
        return f"NOT {inner}"

    def _expr_paren(self, expr: Any) -> str:
        inner = self.to_informatica_expr(_arg(expr, "this"))
        return f"({inner})"

    def _expr_between(self, expr: Any) -> str:
        target = self.to_informatica_expr(_arg(expr, "this"))
        low = self.to_informatica_expr(_arg(expr, "low"))
        high = self.to_informatica_expr(_arg(expr, "high"))
        return f"({target} >= {low} AND {target} <= {high})"

    def _expr_is(self, expr: Any) -> str:
        left = self.to_informatica_expr(_arg(expr, "this"))
        right_raw = _arg(expr, "expression")
        if right_raw is None or type(right_raw).__name__ == "Null":
            return f"ISNULL({left})"
        right = self.to_informatica_expr(right_raw)
        return f"{left} = {right}"

    def _expr_in(self, expr: Any) -> str:
        target = self.to_informatica_expr(_arg(expr, "this"))
        options = _arg(expr, "expressions", []) or []
        rendered = ", ".join(self.to_informatica_expr(o) for o in options)
        return f"{target} IN ({rendered})"

    def _expr_like(self, expr: Any) -> str:
        left = self.to_informatica_expr(_arg(expr, "this"))
        right = self.to_informatica_expr(_arg(expr, "expression"))
        self._warn(
            "LIKE was converted to REG_MATCH(); verify the wildcard-to-regex "
            "translation (SQL '%'/'_' vs. regex) by hand."
        )
        return f"REG_MATCH({left}, {right})"

    def _expr_case(self, expr: Any) -> str:
        ifs = _arg(expr, "ifs", []) or []
        default = _arg(expr, "default")

        def build(i: int) -> str:
            if i >= len(ifs):
                return self.to_informatica_expr(default) if default is not None else "NULL"
            branch = ifs[i]
            cond = self.to_informatica_expr(_arg(branch, "this"))
            result = self.to_informatica_expr(_arg(branch, "true"))
            rest = build(i + 1)
            return f"IIF({cond}, {result}, {rest})"

        return build(0)

    def _expr_round(self, expr: Any) -> str:
        inner = self.to_informatica_expr(_arg(expr, "this"))
        decimals = _arg(expr, "decimals")
        if decimals is not None:
            return f"ROUND({inner}, {self.to_informatica_expr(decimals)})"
        return f"ROUND({inner})"

    def _agg_func(self, expr: Any, name: str) -> str:
        inner = self.to_informatica_expr(_arg(expr, "this"))
        return f"{name}({inner})"

    def _expr_sum(self, expr: Any) -> str:
        return self._agg_func(expr, "SUM")

    def _expr_avg(self, expr: Any) -> str:
        return self._agg_func(expr, "AVG")

    def _expr_min(self, expr: Any) -> str:
        return self._agg_func(expr, "MIN")

    def _expr_max(self, expr: Any) -> str:
        return self._agg_func(expr, "MAX")

    def _expr_count(self, expr: Any) -> str:
        return self._agg_func(expr, "COUNT")

    def _expr_nullif(self, expr: Any) -> str:
        left = self.to_informatica_expr(_arg(expr, "this"))
        right = self.to_informatica_expr(_arg(expr, "expression"))
        return f"IIF({left} = {right}, NULL, {left})"

    def _expr_currentdate(self, expr: Any) -> str:
        return "SYSDATE"

    def _expr_cast(self, expr: Any) -> str:
        inner = self.to_informatica_expr(_arg(expr, "this"))
        to_type = _arg(expr, "to")
        dtype = _arg(to_type, "this") if to_type is not None else None
        dtype_name = str(getattr(dtype, "name", dtype)).upper() if dtype is not None else ""
        func = self._CAST_FUNC_MAP.get(dtype_name)
        if func is None:
            self._warn(f"No Informatica cast mapping for target type '{dtype_name}'; used TO_CHAR().")
            func = "TO_CHAR"
        return f"{func}({inner})"

    def _expr_withingroup(self, expr: Any) -> str:
        # Only the PERCENTILE_CONT(0.5) WITHIN GROUP (ORDER BY x) ->
        # MEDIAN(x) case has a direct Informatica equivalent.
        inner = _arg(expr, "this")
        order = _arg(expr, "expression")

        pct = None
        if type(inner).__name__ == "PercentileCont":
            pct_lit = _arg(inner, "this")
            pct = _arg(pct_lit, "this") if pct_lit is not None else None

        target_expr = None
        if order is not None:
            ordered = _arg(order, "expressions", []) or []
            if ordered:
                target_expr = _arg(ordered[0], "this")
        target = self.to_informatica_expr(target_expr) if target_expr is not None else ""

        try:
            pct_value = float(pct) if pct is not None else None
        except (TypeError, ValueError):
            pct_value = None

        if pct_value is not None and abs(pct_value - 0.5) < 1e-9:
            return f"MEDIAN({target})"

        self._warn(
            "WITHIN GROUP / PERCENTILE_CONT at a non-median percentile has no "
            "direct Informatica Aggregator equivalent; review manually."
        )
        pct_display = pct if pct is not None else "?"
        return f"/* UNSUPPORTED: PERCENTILE_CONT({pct_display}) */ MEDIAN({target})"

    # ------------------------------------------------------------------
    # Connector wiring
    # ------------------------------------------------------------------

    def _connect_edges(self, dag: LogicalDag) -> None:
        for edge in dag.edges:
            u, v = edge.source, edge.target
            u_inst = self._instances.get(u)
            v_inst = self._instances.get(v)
            if u_inst is None or v_inst is None:
                continue

            source_ports = self._instance_ports.get(u, {})
            required = self._required_inputs.get(v)

            for name in source_ports:
                final_name = self._connector_alias.get((v, u, name), name)
                if required is not None and name not in required and final_name not in required:
                    continue
                self._connectors.append(
                    Connector(
                        from_instance=u_inst.name,
                        from_instance_type=u_inst.type or InstanceType.TRANSFORMATION.value,
                        from_field=name,
                        to_instance=v_inst.name,
                        to_instance_type=v_inst.type or InstanceType.TRANSFORMATION.value,
                        to_field=final_name,
                    )
                )


# ============================================================================
# CONVENIENCE FUNCTION
# ============================================================================


def transform_dag(dag: LogicalDag, registry: RegistryProvider, mapping_name: str = "m_GENERATED") -> TransformResult:
    """One-shot convenience wrapper around `InformaticaTransformer().transform()`."""
    return InformaticaTransformer().transform(dag, registry=registry, mapping_name=mapping_name)
