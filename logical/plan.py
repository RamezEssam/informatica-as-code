"""Physical mapping plan.

The compiler turns a SELECT into a graph of PlanNodes.  Each node is one
PowerCenter object (source instance, transformation or target instance)
with its ports fully decided: names, datatypes, port types and
expressions already translated to the Informatica expression language.
Each edge says exactly which upstream port feeds which downstream port,
so the transformer/XML writer never has to guess by name.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from informatica.datatypes import InfaType


# Port types, as written in TRANSFORMFIELD/@PORTTYPE
INPUT = "INPUT"
OUTPUT = "OUTPUT"
INPUT_OUTPUT = "INPUT/OUTPUT"
MASTER = "INPUT/OUTPUT/MASTER"
VARIABLE = "LOCAL VARIABLE"

# Node kinds
SOURCE = "Source Definition"
TARGET = "Target Definition"
SOURCE_QUALIFIER = "Source Qualifier"
EXPRESSION = "Expression"
FILTER = "Filter"
JOINER = "Joiner"
AGGREGATOR = "Aggregator"
SORTER = "Sorter"
UNION = "Custom Transformation"   # Union is a Custom Transformation template


@dataclass
class Port:
    name: str
    type: InfaType
    port_type: str
    expression: str | None = None   # Informatica expression text
    group_by: bool = False           # Aggregator
    sort_key: bool = False           # Sorter
    descending: bool = False         # Sorter
    group: str | None = None         # Union input/output group
    feeds: str | None = None         # Union input port: the output port it feeds


@dataclass
class PlanNode:
    id: int
    kind: str
    name: str                                  # instance (and transformation) name
    ports: list[Port] = field(default_factory=list)
    attributes: dict[str, str] = field(default_factory=dict)
    # Source / target instances: name of the existing repository object.
    ref_name: str | None = None
    object_name: str | None = None             # the source/target definition's own name
    dbd_name: str | None = None
    # Source qualifier: the source instance it reads from.
    associated_source: str | None = None
    # Union: ordered input group names.
    input_groups: list[str] = field(default_factory=list)

    def port(self, name: str) -> Port:
        for p in self.ports:
            if p.name == name:
                return p
        raise KeyError(f"{self.name} has no port {name}")

    def has_port(self, name: str) -> bool:
        lowered = name.lower()
        return any(p.name.lower() == lowered for p in self.ports)

    def output_ports(self) -> list[Port]:
        return [p for p in self.ports if p.port_type in (OUTPUT, INPUT_OUTPUT, MASTER)]


@dataclass
class PlanEdge:
    source: int
    target: int
    links: list[tuple[str, str]] = field(default_factory=list)   # (from_port, to_port)


@dataclass
class Plan:
    nodes: dict[int, PlanNode] = field(default_factory=dict)
    edges: list[PlanEdge] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    _next_id: int = 0
    _names: set[str] = field(default_factory=set)

    def add(self, kind: str, base_name: str, **kwargs) -> PlanNode:
        node = PlanNode(id=self._next_id, kind=kind, name=self.unique_name(base_name), **kwargs)
        self._next_id += 1
        self.nodes[node.id] = node
        return node

    def unique_name(self, base: str) -> str:
        base = sanitize_name(base, fallback="OBJ")[:80]
        candidate, n = base, 1
        while candidate.upper() in self._names:
            candidate = f"{base}{n}"
            n += 1
        self._names.add(candidate.upper())
        return candidate

    def link(self, source: PlanNode, target: PlanNode, links: list[tuple[str, str]]) -> None:
        for from_port, to_port in links:
            source.port(from_port)
            target.port(to_port)
        edge = next((e for e in self.edges if e.source == source.id and e.target == target.id), None)
        if edge is None:
            self.edges.append(PlanEdge(source.id, target.id, list(links)))
        else:
            edge.links.extend(links)

    def inputs(self, node: PlanNode) -> list[PlanEdge]:
        return [e for e in self.edges if e.target == node.id]


def sanitize_name(name: str, fallback: str = "PORT") -> str:
    """Make `name` a legal PowerCenter object/port name."""
    cleaned = "".join(ch if (ch.isalnum() or ch == "_") else "_" for ch in str(name))
    cleaned = cleaned.lstrip("_")
    if not cleaned:
        cleaned = fallback
    if not cleaned[0].isalpha():
        cleaned = f"{fallback}_{cleaned}"
    return cleaned


def unique_port_name(base: str, taken: set[str]) -> str:
    """Pick a port name not in `taken` (compared case-insensitively) and reserve it."""
    base = sanitize_name(base)[:76]
    candidate, n = base, 1
    while candidate.upper() in taken:
        candidate = f"{base}{n}"
        n += 1
    taken.add(candidate.upper())
    return candidate
