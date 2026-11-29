"""Turn a compiled `Plan` into PowerCenter model objects (`informatica.models`).

The plan already decides every port, so this layer only maps plan nodes to
TRANSFORMATION / INSTANCE / CONNECTOR objects and fills in the table
attributes PowerCenter expects for each transformation type.  Sources and
targets become instances referring to definitions that already exist in
the repository folder; no SOURCE or TARGET definition is produced.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from informatica.models import (
    AssociatedSourceInstance,
    Attribute,
    Connector,
    FieldDependency,
    Group,
    InitProperty,
    Instance,
    InstanceType,
    Mapping,
    TargetLoadOrder,
    Transformation,
    TransformField,
)
from logical import plan as P
from logical.plan import Plan, PlanNode, Port

__all__ = ["TransformResult", "InformaticaTransformer", "transform_plan"]

_OUTPUT_DEFAULT = "ERROR('transformation error')"

# Table attributes in the order PowerCenter 10.5 exports them.
TRANSFORMATION_DEFAULTS: dict[str, list[tuple[str, str]]] = {
    P.SOURCE_QUALIFIER: [
        ("Sql Query", ""), ("User Defined Join", ""), ("Source Filter", ""), ("Number Of Sorted Ports", "0"),
        ("Tracing Level", "Normal"), ("Select Distinct", "NO"), ("Is Partitionable", "NO"), ("Pre SQL", ""),
        ("Post SQL", ""), ("Output is deterministic", "NO"), ("Output is repeatable", "Never"),
    ],
    P.JOINER: [
        ("Case Sensitive String Comparison", "YES"), ("Cache Directory", "$PMCacheDir"), ("Join Condition", ""),
        ("Join Type", "Normal Join"), ("Null ordering in master", "Null Is Highest Value"),
        ("Null ordering in detail", "Null Is Highest Value"), ("Tracing Level", "Normal"),
        ("Joiner Data Cache Size", "Auto"), ("Joiner Index Cache Size", "Auto"), ("Sorted Input", "NO"),
        ("Master Sort Order", "Auto"), ("Transformation Scope", "All Input"),
    ],
    P.FILTER: [("Filter Condition", "TRUE"), ("Tracing Level", "Normal")],
    P.AGGREGATOR: [
        ("Cache Directory", "$PMCacheDir"), ("Tracing Level", "Normal"), ("Sorted Input", "NO"),
        ("Aggregator Data Cache Size", "Auto"), ("Aggregator Index Cache Size", "Auto"),
        ("Transformation Scope", "All Input"),
    ],
    P.EXPRESSION: [("Tracing Level", "Normal")],
    P.SORTER: [
        ("Sorter Cache Size", "Auto"), ("Case Sensitive", "YES"), ("Work Directory", "$PMTempDir"),
        ("Distinct", "NO"), ("Null Treated Low", "NO"), ("Merge Only", "NO"),
        ("Partitioning", "Order records for individual partitions"), ("Tracing Level", "Normal"),
        ("Transformation Scope", "All Input"),
    ],
    P.UNION: [
        ("Language", "C"), ("Module Identifier", "pmuniontrans"), ("Class Name", ""),
        ("Function Identifier", "pmunionfunc"), ("Runtime Location", ""), ("Tracing Level", "Normal"),
        ("Is Partitionable", "Across Grid"), ("Inputs Must Block", "NO"), ("Is Active", "YES"),
        ("Update Strategy Transformation", "NO"), ("Transformation Scope", "Row"), ("Generate Transaction", "NO"),
        ("Output Is Repeatable", "Never"), ("Requires Single Thread Per Partition", "NO"),
        ("Output Is Deterministic", "YES"), ("Preserves Data Set Boundary", "No"),
    ],
}

UNION_TEMPLATE_ID = "303001"
UNION_TEMPLATE_NAME = "Union Transformation"
UNION_COMPONENT_VERSION = "1000000"


@dataclass
class ObjectReference:
    """A source/target definition the mapping uses, as it exists in the repository."""

    object_type: str          # "SOURCE" or "TARGET"
    object_name: str          # name of the definition
    ref_name: str             # name the mapping's instances use (the definition or a shortcut to it)
    dbd_name: str | None = None


@dataclass
class TransformResult:
    mapping: Mapping
    warnings: list[str] = field(default_factory=list)
    references: list[ObjectReference] = field(default_factory=list)


class InformaticaTransformer:
    def transform(self, plan: Plan, mapping_name: str, description: str = "") -> TransformResult:
        transformations: list[Transformation] = []
        instances: list[Instance] = []
        load_order: list[TargetLoadOrder] = []
        for node in plan.nodes.values():
            if node.kind == P.SOURCE:
                instances.append(Instance(name=node.name, type=InstanceType.SOURCE.value,
                                          transformation_type=P.SOURCE, transformation_name=node.ref_name,
                                          dbd_name=node.dbd_name, description=""))
            elif node.kind == P.TARGET:
                instances.append(Instance(name=node.name, type=InstanceType.TARGET.value,
                                          transformation_type=P.TARGET, transformation_name=node.ref_name,
                                          description=""))
                load_order.append(TargetLoadOrder(target_instance=node.name, order=str(len(load_order) + 1)))
            else:
                transformations.append(self._transformation(node))
                instance = Instance(name=node.name, type=InstanceType.TRANSFORMATION.value, reusable="NO",
                                    transformation_type=node.kind, transformation_name=node.name, description="")
                if node.associated_source:
                    instance.associated_source_instances.append(AssociatedSourceInstance(node.associated_source))
                instances.append(instance)

        connectors = []
        for edge in plan.edges:
            source, target = plan.nodes[edge.source], plan.nodes[edge.target]
            for from_port, to_port in edge.links:
                connectors.append(Connector(from_instance=source.name, from_instance_type=source.kind,
                                            from_field=from_port, to_instance=target.name,
                                            to_instance_type=target.kind, to_field=to_port))

        mapping = Mapping(name=mapping_name, description=description, transformations=transformations,
                          instances=instances, connectors=connectors, target_load_order=load_order,
                          is_valid="YES", object_version="1", version_number="1")
        references: dict[tuple[str, str], ObjectReference] = {}
        for node in plan.nodes.values():
            if node.kind in (P.SOURCE, P.TARGET):
                object_type = "SOURCE" if node.kind == P.SOURCE else "TARGET"
                references.setdefault((object_type, node.ref_name), ObjectReference(
                    object_type, node.object_name or node.ref_name, node.ref_name,
                    node.dbd_name if node.kind == P.SOURCE else None))
        return TransformResult(mapping=mapping, warnings=list(plan.warnings), references=list(references.values()))

    # ------------------------------------------------------------------

    def _transformation(self, node: PlanNode) -> Transformation:
        defaults = dict(TRANSFORMATION_DEFAULTS[node.kind])
        unknown = set(node.attributes) - set(defaults)
        if unknown:
            raise AssertionError(f"internal error: unknown attributes {unknown} for {node.kind}")
        defaults.update(node.attributes)
        transformation = Transformation(
            name=node.name, type=node.kind, description="", object_version="1", reusable="NO", version_number="1",
            fields=[self._field(node, p) for p in node.ports],
            table_attributes=[Attribute(name=k, value=v) for k, v in defaults.items()],
        )
        if node.kind == P.UNION:
            transformation.template_id = UNION_TEMPLATE_ID
            transformation.template_name = UNION_TEMPLATE_NAME
            transformation.groups = [Group(name="OUTPUT", order="1", type="OUTPUT", description="")] + [
                Group(name=g, order=str(i + 2), type="INPUT", description="") for i, g in enumerate(node.input_groups)]
            transformation.init_properties = [
                InitProperty(name="Programmatic Identifier for Class Factory", value="", description="", user_defined="NO"),
                InitProperty(name="Constructor", value="", description="", user_defined="NO"),
            ]
            outputs = [p.name for p in node.ports if p.port_type == P.OUTPUT]
            for out in outputs:
                for p in node.ports:
                    if p.feeds == out:
                        transformation.field_dependencies.append(FieldDependency(input_field=p.name, output_field=out))
        return transformation

    @staticmethod
    def _field(node: PlanNode, port: Port) -> TransformField:
        field_ = TransformField(name=port.name, datatype=port.type.datatype, port_type=port.port_type,
                                precision=str(port.type.precision), scale=str(port.type.scale),
                                description="", default_value="", picture_text="")
        if node.kind == P.EXPRESSION:
            field_.expression = port.expression if port.expression is not None else port.name
            field_.expression_type = "GENERAL"
            if port.port_type == P.OUTPUT:
                field_.default_value = _OUTPUT_DEFAULT
        elif node.kind == P.AGGREGATOR:
            if port.group_by:
                field_.expression, field_.expression_type = port.name, "GROUPBY"
            elif port.port_type == P.OUTPUT:
                field_.expression, field_.expression_type = port.expression, "GENERAL"
        elif node.kind == P.SORTER:
            field_.is_sort_key = "YES" if port.sort_key else "NO"
            field_.sort_direction = "DESCENDING" if port.descending else "ASCENDING"
        elif node.kind == P.UNION:
            field_.group = port.group
            field_.output_group = port.group
        return field_


def transform_plan(plan: Plan, mapping_name: str, description: str = "") -> TransformResult:
    return InformaticaTransformer().transform(plan, mapping_name, description)
