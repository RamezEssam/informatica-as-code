"""
models.py

Domain model for Informatica PowerCenter Repository XML metadata.

Based primarily on the Informatica Repository DTD Grammar - Version 7.1.

The classes are divided into two conceptual layers:

1. Repository/design-time objects:
   - PowerMart
   - Repository
   - Folder
   - Source
   - Target
   - Transformation
   - Mapplet
   - Shortcut

2. Mapping/dataflow objects:
   - Mapping
   - Instance
   - Connector
   - MappingDependency
   - TargetLoadOrder
   - MappingVariable

The model preserves Informatica's CDATA values as strings wherever
possible. Conversion to int/bool/etc. should happen in a separate
normalization layer if desired.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from typing import Any


# ============================================================================
# ENUMERATIONS
# ============================================================================


class YesNo(str, Enum):
    YES = "YES"
    NO = "NO"


class Nullable(str, Enum):
    NULL = "NULL"
    NOTNULL = "NOTNULL"


class PortType(str, Enum):
    INPUT = "INPUT"
    OUTPUT = "OUTPUT"
    INPUT_OUTPUT = "INPUT/OUTPUT"


class InstanceType(str, Enum):
    SOURCE = "SOURCE"
    TARGET = "TARGET"
    TRANSFORMATION = "TRANSFORMATION"
    MAPPLET = "MAPPLET"


class ParentType(str, Enum):
    MAPPING = "MAPPING"
    MAPPLET = "MAPPLET"


# ============================================================================
# GENERIC / SHARED METADATA
# ============================================================================


@dataclass
class Attribute:
    """
    Generic Informatica NAME/VALUE pair.

    Used by:
        ATTRIBUTE
        TABLEATTRIBUTE
        FIELDATTRIBUTE
    """

    name: str
    value: str


@dataclass
class MetadataExtension:
    """Informatica METADATAEXTENSION."""

    name: str
    vendor_name: str
    domain_name: str
    datatype: str
    value: str

    max_length: str | None = None
    description: str | None = None

    is_share_read: str | None = None
    is_share_write: str | None = None
    is_client_visible: str | None = None
    is_client_editable: str | None = None
    is_reusable: str | None = None


@dataclass
class Group:
    """Informatica GROUP."""

    name: str
    order: str
    type: str

    description: str | None = None
    expression: str | None = None


@dataclass
class FlatFile:
    """Informatica FLATFILE metadata."""

    filename: str | None = None
    file_type: str | None = None
    delimited: str | None = None
    delimiters: str | None = None
    delimiters_in_binary: str | None = None
    quote_character: str | None = None
    null_character: str | None = None
    null_char_type: str | None = None

    stage_file_reinit: str | None = None
    stage_file_persist: str | None = None
    repeatable: str | None = None

    consecutive_delimiters_as_one: str | None = None
    strip_trailing_blanks: str | None = None

    pad_bytes: str | None = None
    skip_leading_bytes: str | None = None
    skip_trailing_bytes: str | None = None

    line_sequential: str | None = None
    keep_escape_char: str | None = None
    shift_sensitive_data: str | None = None
    escape_character: str | None = None

    skip_rows: str | None = None
    codepage: str | None = None


# ============================================================================
# SOURCE METADATA
# ============================================================================


@dataclass
class SourceField:
    """
    Informatica SOURCEFIELD.

    SOURCEFIELD is recursive in the DTD:

        <!ELEMENT SOURCEFIELD (SOURCEFIELD*, FIELDATTRIBUTE*)>

    Therefore fields can contain nested child fields, which is useful
    for hierarchical/mainframe-style metadata.
    """

    name: str

    business_name: str | None = None
    description: str | None = None

    datatype: str | None = None
    key_type: str | None = None
    precision: str | None = None
    scale: str | None = None
    nullable: str | None = None

    usage: str | None = None
    usage_flags: str | None = None
    level: str | None = None
    field_type: str | None = None

    picture_text: str | None = None
    occurs: str | None = None
    redefines: str | None = None

    referenced_table: str | None = None
    referenced_field: str | None = None
    referenced_dbd: str | None = None

    offset: str | None = None
    length: str | None = None
    physical_offset: str | None = None
    physical_length: str | None = None

    field_number: str | None = None
    hidden: str | None = None
    group: str | None = None
    shift_state: str | None = None

    fields: list[SourceField] = field(default_factory=list)
    attributes: list[Attribute] = field(default_factory=list)


@dataclass
class Source:
    """Informatica SOURCE."""

    name: str
    database_type: str

    dbd_name: str | None = None
    business_name: str | None = None
    description: str | None = None

    object_version: str | None = None
    owner_name: str | None = None
    ibm_comp: str | None = None

    database_subtype: str | None = None
    version_number: str | None = None
    crc_value: str | None = None

    flat_file: FlatFile | None = None

    groups: list[Group] = field(default_factory=list)
    fields: list[SourceField] = field(default_factory=list)

    table_attributes: list[Attribute] = field(default_factory=list)

    metadata_extensions: list[MetadataExtension] = field(
        default_factory=list
    )


# ============================================================================
# TARGET METADATA
# ============================================================================


@dataclass
class TargetField:
    """Informatica TARGETFIELD."""

    name: str
    datatype: str
    precision: str

    business_name: str | None = None
    description: str | None = None

    key_type: str | None = None
    scale: str | None = None
    field_number: str | None = None
    nullable: str | None = None

    picture_text: str | None = None

    referenced_table: str | None = None
    referenced_field: str | None = None

    group: str | None = None

    is_filename_field: str | None = None

    attributes: list[Attribute] = field(default_factory=list)


@dataclass
class TargetIndexField:
    """Informatica TARGETINDEXFIELD."""

    name: str


@dataclass
class TargetIndex:
    """Informatica TARGETINDEX."""

    name: str

    fields: list[TargetIndexField] = field(default_factory=list)

    unique: str | None = None
    description: str | None = None


@dataclass
class Target:
    """Informatica TARGET."""

    name: str
    database_type: str

    business_name: str | None = None
    description: str | None = None

    object_version: str | None = None
    constraint: str | None = None
    table_options: str | None = None
    table_type: str | None = None

    version_number: str | None = None
    crc_value: str | None = None

    keywords: list[str] = field(default_factory=list)

    flat_file: FlatFile | None = None

    groups: list[Group] = field(default_factory=list)
    fields: list[TargetField] = field(default_factory=list)
    indexes: list[TargetIndex] = field(default_factory=list)

    table_attributes: list[Attribute] = field(default_factory=list)

    metadata_extensions: list[MetadataExtension] = field(
        default_factory=list
    )


# ============================================================================
# TRANSFORMATION METADATA
# ============================================================================


@dataclass
class TransformFieldAttribute:
    """Informatica TRANSFORMFIELDATTR."""

    name: str
    value: str


@dataclass
class TransformField:
    """
    Informatica TRANSFORMFIELD.

    Represents a transformation port/field.

    The meaning of many attributes depends on the transformation TYPE.
    """

    name: str
    datatype: str
    port_type: str
    precision: str

    description: str | None = None
    scale: str | None = None
    picture_text: str | None = None

    default_value: str | None = None

    expression: str | None = None
    expression_type: str | None = None
    expression_description: str | None = None

    field_number: str | None = None

    ref_source_field: str | None = None
    mapplet_group: str | None = None

    ref_field: str | None = None
    ref_transformation: str | None = None
    ref_instance_type: str | None = None

    sequence_generator_value: str | None = None

    group: str | None = None
    output_group: str | None = None

    is_sort_key: str | None = None
    sort_direction: str | None = None

    ignore_null_inputs: str | None = None
    ignore_in_compare: str | None = None

    attributes: list[TransformFieldAttribute] = field(
        default_factory=list
    )


@dataclass
class TransformFieldAttributeDefinition:
    """Informatica TRANSFORMFIELDATTRDEF."""

    name: str
    type: str
    datatype: str

    description: str | None = None
    default_value: str | None = None
    order: str | None = None


@dataclass
class FieldDependency:
    """Informatica FIELDDEPENDENCY."""

    input_field: str
    output_field: str


@dataclass
class InitProperty:
    """Informatica INITPROP."""

    name: str
    value: str

    description: str | None = None
    user_defined: str | None = None


@dataclass
class Transformation:
    """
    Informatica TRANSFORMATION.

    This represents the transformation definition itself.

    It should be distinguished from Instance, which represents the
    use of a transformation inside a Mapping or Mapplet.
    """

    name: str
    type: str

    description: str | None = None
    object_version: str | None = None
    reusable: str | None = None

    is_vsam_normalizer: str | None = None

    ref_source_name: str | None = None
    ref_dbd_name: str | None = None

    template_id: str | None = None
    template_name: str | None = None

    parent: str | None = None
    parent_type: str | None = None

    version_number: str | None = None
    crc_value: str | None = None

    groups: list[Group] = field(default_factory=list)

    source_fields: list[SourceField] = field(
        default_factory=list
    )

    fields: list[TransformField] = field(
        default_factory=list
    )

    table_attributes: list[Attribute] = field(
        default_factory=list
    )

    init_properties: list[InitProperty] = field(
        default_factory=list
    )

    metadata_extensions: list[MetadataExtension] = field(
        default_factory=list
    )

    field_attribute_definitions: list[
        TransformFieldAttributeDefinition
    ] = field(default_factory=list)

    field_dependencies: list[FieldDependency] = field(
        default_factory=list
    )

    flat_file: FlatFile | None = None


# ============================================================================
# MAPPING OBJECTS
# ============================================================================


@dataclass
class AssociatedSourceInstance:
    """Informatica ASSOCIATED_SOURCE_INSTANCE."""

    name: str


@dataclass
class Instance:
    """
    Informatica INSTANCE.

    An Instance is a placement/use of a repository object inside
    a Mapping or Mapplet.

    It is deliberately separate from Transformation.
    """

    name: str

    description: str | None = None
    type: str | None = None

    reusable: str | None = None

    transformation_type: str | None = None
    transformation_name: str | None = None

    dbd_name: str | None = None

    associated_dsq: str | None = None
    associated_dsq_type: str | None = None

    table_attributes: list[Attribute] = field(
        default_factory=list
    )

    init_properties: list[InitProperty] = field(
        default_factory=list
    )

    associated_source_instances: list[
        AssociatedSourceInstance
    ] = field(default_factory=list)


@dataclass
class Connector:
    """
    Informatica CONNECTOR.

    Represents a dataflow edge:

        FROMINSTANCE.FROMFIELD
                  |
                  v
        TOINSTANCE.TOFIELD
    """

    from_instance: str
    from_instance_type: str
    from_field: str

    to_instance: str
    to_instance_type: str
    to_field: str


@dataclass
class MappingDependency:
    """
    Informatica MAPDEPENDENCY.

    This is different from Connector.

    Connector:
        represents data flowing between ports.

    MappingDependency:
        represents a dependency between mapping objects/instances.
    """

    from_instance: str
    from_instance_type: str

    to_instance: str
    to_instance_type: str


@dataclass
class TargetLoadOrder:
    """Informatica TARGETLOADORDER."""

    target_instance: str
    order: str | None = None


@dataclass
class MappingVariable:
    """Informatica MAPPINGVARIABLE."""

    name: str
    datatype: str
    precision: str

    description: str | None = None
    scale: str | None = None
    default_value: str | None = None

    aggregate_function: str | None = None
    user_defined: str | None = None
    is_parameter: str | None = None


# ============================================================================
# DATAFLOW CONTAINER
# ============================================================================


@dataclass
class DataflowContainer:
    """
    Common structure shared by Mapping and Mapplet.

    Both contain:
        TRANSFORMATION*
        INSTANCE*
        CONNECTOR*
        MAPPINGVARIABLE*
    """

    name: str

    transformations: list[Transformation] = field(
        default_factory=list
    )

    instances: list[Instance] = field(
        default_factory=list
    )

    connectors: list[Connector] = field(
        default_factory=list
    )

    variables: list[MappingVariable] = field(
        default_factory=list
    )


@dataclass
class Mapping(DataflowContainer):
    """Informatica MAPPING."""

    description: str | None = None
    object_version: str | None = None

    is_valid: str | None = None
    is_profile_mapping: str | None = None

    version_number: str | None = None
    crc_value: str | None = None

    dependencies: list[MappingDependency] = field(
        default_factory=list
    )

    target_load_order: list[TargetLoadOrder] = field(
        default_factory=list
    )

    metadata_extensions: list[MetadataExtension] = field(
        default_factory=list
    )


@dataclass
class Mapplet(DataflowContainer):
    """Informatica MAPPLET."""

    description: str | None = None
    object_version: str | None = None

    is_valid: str | None = None

    version_number: str | None = None
    crc_value: str | None = None

    metadata_extensions: list[MetadataExtension] = field(
        default_factory=list
    )


# ============================================================================
# SHORTCUTS
# ============================================================================


@dataclass
class Shortcut:
    """Informatica SHORTCUT."""

    name: str

    repository_name: str
    referenced_object_name: str

    reference_type: str
    object_type: str

    folder_name: str

    dbd_name: str | None = None
    referenced_dbd: str | None = None

    object_subtype: str | None = None

    folder_version_name: str | None = None
    comments: str | None = None

    version_number: str | None = None
    template_id: str | None = None


# ============================================================================
# FOLDER / REPOSITORY
# ============================================================================


@dataclass
class FolderVersion:
    """
    Informatica FOLDERVERSION.

    Represents a folder version containing repository objects.
    """

    name: str

    description: str | None = None

    sources: list[Source] = field(default_factory=list)
    targets: list[Target] = field(default_factory=list)

    transformations: list[Transformation] = field(
        default_factory=list
    )

    mapplets: list[Mapplet] = field(
        default_factory=list
    )

    mappings: list[Mapping] = field(
        default_factory=list
    )

    shortcuts: list[Shortcut] = field(
        default_factory=list
    )


@dataclass
class Folder:
    """Informatica FOLDER."""

    name: str

    description: str | None = None
    shared: str | None = None

    owner: str | None = None
    group: str | None = None
    permissions: str | None = None
    uuid: str | None = None

    folder_versions: list[FolderVersion] = field(
        default_factory=list
    )

    sources: list[Source] = field(
        default_factory=list
    )

    targets: list[Target] = field(
        default_factory=list
    )

    transformations: list[Transformation] = field(
        default_factory=list
    )

    mapplets: list[Mapplet] = field(
        default_factory=list
    )

    mappings: list[Mapping] = field(
        default_factory=list
    )

    shortcuts: list[Shortcut] = field(
        default_factory=list
    )


@dataclass
class Repository:
    """Informatica REPOSITORY."""

    name: str

    database_type: str | None = None
    codepage: str | None = None
    version: str | None = None
    parent_repository: str | None = None

    folders: list[Folder] = field(
        default_factory=list
    )


@dataclass
class PowerMart:
    """Root Informatica POWERMART document."""

    creation_date: str | None = None
    repository_version: str | None = None

    repositories: list[Repository] = field(
        default_factory=list
    )


# ============================================================================
# OPTIONAL NORMALIZED DATAFLOW MODEL
# ============================================================================


@dataclass(frozen=True)
class PortRef:
    """
    Reference to a port in a mapping instance.

    Example:
        PortRef(
            instance="EXP_CUSTOMER",
            field="CUSTOMER_ID",
        )
    """

    instance: str
    field: str


@dataclass(frozen=True)
class DataFlowEdge:
    """
    Normalized representation of a CONNECTOR.

    This is useful for graph algorithms and execution planning.
    """

    source: PortRef
    target: PortRef


@dataclass
class MappingGraph:
    """
    Normalized graph representation of a Mapping.

    This is intentionally separate from the XML-oriented Mapping model.

    The Mapping model mirrors Informatica metadata.

    MappingGraph represents the mapping as an executable dataflow graph.
    """

    mapping_name: str

    nodes: dict[str, Instance] = field(
        default_factory=dict
    )

    edges: list[DataFlowEdge] = field(
        default_factory=list
    )

    def add_instance(self, instance: Instance) -> None:
        """Add an instance to the graph."""

        self.nodes[instance.name] = instance

    def add_edge(
        self,
        source_instance: str,
        source_field: str,
        target_instance: str,
        target_field: str,
    ) -> None:
        """Add a dataflow edge."""

        self.edges.append(
            DataFlowEdge(
                source=PortRef(
                    instance=source_instance,
                    field=source_field,
                ),
                target=PortRef(
                    instance=target_instance,
                    field=target_field,
                ),
            )
        )


# ============================================================================
# CONVENIENCE METHODS
# ============================================================================


def mapping_to_graph(mapping: Mapping) -> MappingGraph:
    """
    Convert the XML-oriented Mapping model into a normalized
    MappingGraph.

    This does not resolve transformations or shortcuts. It simply
    converts INSTANCE and CONNECTOR metadata into graph structures.
    """

    graph = MappingGraph(mapping_name=mapping.name)

    for instance in mapping.instances:
        graph.add_instance(instance)

    for connector in mapping.connectors:
        graph.add_edge(
            source_instance=connector.from_instance,
            source_field=connector.from_field,
            target_instance=connector.to_instance,
            target_field=connector.to_field,
        )

    return graph


def find_transformation(
    folder: Folder,
    name: str,
) -> Transformation | None:
    """
    Find a transformation definition in a folder by name.
    """

    for transformation in folder.transformations:
        if transformation.name == name:
            return transformation

    return None


def find_mapping(
    folder: Folder,
    name: str,
) -> Mapping | None:
    """
    Find a mapping in a folder by name.
    """

    for mapping in folder.mappings:
        if mapping.name == name:
            return mapping

    return None


def find_source(
    folder: Folder,
    name: str,
) -> Source | None:
    """
    Find a source in a folder by name.
    """

    for source in folder.sources:
        if source.name == name:
            return source

    return None


def find_target(
    folder: Folder,
    name: str,
) -> Target | None:
    """
    Find a target in a folder by name.
    """

    for target in folder.targets:
        if target.name == name:
            return target

    return None


# # ============================================================================
# # EXAMPLE OBJECT CONSTRUCTION
# # ============================================================================

# if __name__ == "__main__":

    # source = Source(
        # name="SRC_CUSTOMER",
        # database_type="Oracle",
        # dbd_name="ORACLE_DB",
        # fields=[
            # SourceField(
                # name="CUSTOMER_ID",
                # datatype="integer",
                # precision="10",
                # nullable="NOTNULL",
            # ),
            # SourceField(
                # name="FIRST_NAME",
                # datatype="string",
                # precision="100",
            # ),
            # SourceField(
                # name="LAST_NAME",
                # datatype="string",
                # precision="100",
            # ),
        # ],
    # )

    # expression = Transformation(
        # name="EXP_CUSTOMER",
        # type="Expression",
        # fields=[
            # TransformField(
                # name="CUSTOMER_ID",
                # datatype="integer",
                # port_type="INPUT",
                # precision="10",
            # ),
            # TransformField(
                # name="FULL_NAME",
                # datatype="string",
                # port_type="OUTPUT",
                # precision="200",
                # expression="FIRST_NAME || ' ' || LAST_NAME",
            # ),
        # ],
    # )

    # mapping = Mapping(
        # name="m_CUSTOMER",
        # transformations=[
            # expression,
        # ],
        # instances=[
            # Instance(
                # name="SRC_CUSTOMER_1",
                # type="SOURCE",
                # transformation_name="SRC_CUSTOMER",
            # ),
            # Instance(
                # name="EXP_CUSTOMER_1",
                # type="TRANSFORMATION",
                # transformation_type="Expression",
                # transformation_name="EXP_CUSTOMER",
            # ),
        # ],
        # connectors=[
            # Connector(
                # from_instance="SRC_CUSTOMER_1",
                # from_instance_type="SOURCE",
                # from_field="CUSTOMER_ID",
                # to_instance="EXP_CUSTOMER_1",
                # to_instance_type="TRANSFORMATION",
                # to_field="CUSTOMER_ID",
            # ),
            # Connector(
                # from_instance="SRC_CUSTOMER_1",
                # from_instance_type="SOURCE",
                # from_field="FIRST_NAME",
                # to_instance="EXP_CUSTOMER_1",
                # to_instance_type="TRANSFORMATION",
                # to_field="FIRST_NAME",
            # ),
            # Connector(
                # from_instance="SRC_CUSTOMER_1",
                # from_instance_type="SOURCE",
                # from_field="LAST_NAME",
                # to_instance="EXP_CUSTOMER_1",
                # to_instance_type="TRANSFORMATION",
                # to_field="LAST_NAME",
            # ),
        # ],
    # )

    # graph = mapping_to_graph(mapping)

    # print(f"Mapping: {graph.mapping_name}")
    # print(f"Instances: {list(graph.nodes)}")

    # for edge in graph.edges:
        # print(
            # f"{edge.source.instance}.{edge.source.field}"
            # f" -> "
            # f"{edge.target.instance}.{edge.target.field}"
        # )
