from dataclasses import dataclass
from typing import Optional

from sqlglot import exp


@dataclass
class CteDefinition:
    name: str
    root: DagNode

@dataclass
class ColumnRef:
    name: str
    table: Optional[str] = None


@dataclass
class Projection:
    expression: exp.Expression
    alias: Optional[str] = None


@dataclass
class OrderItem:
    expression: exp.Expression
    descending: bool = False
    nulls_first: Optional[bool] = None


@dataclass
class Aggregate:
    expression: exp.Expression
    alias: str | None = None