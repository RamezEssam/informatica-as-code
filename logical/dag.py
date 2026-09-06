from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


@dataclass
class DagNode:
    id: int
    op: str
    properties: dict[str, Any] = field(default_factory=dict)


@dataclass
class DagEdge:
    source: int
    target: int


@dataclass
class LogicalDag:
    nodes: dict[int, DagNode] = field(default_factory=dict)
    edges: list[DagEdge] = field(default_factory=list)

    _next_id: int = 0

    def add_node(
        self,
        op: str,
        **properties
    ) -> DagNode:

        node = DagNode(
            id=self._next_id,
            op=op,
            properties=properties
        )

        self.nodes[node.id] = node
        self._next_id += 1

        return node

    def connect(
        self,
        source: DagNode,
        target: DagNode
    ):
        self.edges.append(
            DagEdge(
                source=source.id,
                target=target.id
            )
        )

    def inputs(self, node: DagNode):
        return [
            edge.source
            for edge in self.edges
            if edge.target == node.id
        ]

    def outputs(self, node: DagNode):
        return [
            edge.target
            for edge in self.edges
            if edge.source == node.id
        ]