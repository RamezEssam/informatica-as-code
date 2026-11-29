"""PowerCenter repository XML serializer (mapping only).

The document holds a single FOLDER with a single MAPPING.  Source and
target instances refer by name to definitions (or shortcuts) that already
exist in the folder the XML is imported into, so no SOURCE, TARGET or
SHORTCUT element is written.  Element and attribute order follows a
PowerCenter 10.5 export (REPOSITORY_VERSION 189.98).
"""

from __future__ import annotations

import uuid
import xml.etree.ElementTree as ET
from datetime import datetime
from typing import Any
from xml.dom import minidom

from informatica.models import Instance, InstanceType, Mapping, Transformation, TransformField
from informatica.transformer import TransformResult

POWERMART_REPOSITORY_VERSION = "189.98"
REPOSITORY_VERSION = "189"


class MappingXmlWriter:
    def __init__(self, repository_name: str = "REP_DEV", folder_name: str = "FOLDER",
                 repository_database_type: str = "Oracle", folder_owner: str = "Administrator",
                 creation_date: datetime | None = None, folder_uuid: str | None = None,
                 shared_folder: str | None = None) -> None:
        # shared_folder: when the definitions live in a shared folder, the
        # mapping reaches them through shortcuts.  The XML then declares those
        # shortcuts (pointers to the existing definitions, never the
        # definitions themselves) so the import can resolve them.
        self.shared_folder = shared_folder
        self.repository_name = repository_name
        self.folder_name = folder_name
        self.repository_database_type = repository_database_type
        self.folder_owner = folder_owner
        self.creation_date = creation_date
        self.folder_uuid = folder_uuid

    def write_to_string(self, result: TransformResult) -> str:
        created = (self.creation_date or datetime.now()).strftime("%m/%d/%Y %H:%M:%S")
        root = ET.Element("POWERMART", {"CREATION_DATE": created, "REPOSITORY_VERSION": POWERMART_REPOSITORY_VERSION})
        repository = ET.SubElement(root, "REPOSITORY", {"NAME": self.repository_name, "VERSION": REPOSITORY_VERSION,
                                                       "CODEPAGE": "UTF-8",
                                                       "DATABASETYPE": self.repository_database_type})
        folder = ET.SubElement(repository, "FOLDER", {
            "NAME": self.folder_name, "GROUP": "", "OWNER": self.folder_owner, "SHARED": "NOTSHARED",
            "DESCRIPTION": "", "PERMISSIONS": "rwx---r--", "UUID": self.folder_uuid or str(uuid.uuid4())})
        self._mapping(folder, result.mapping)
        if self.shared_folder:
            for ref in result.references:
                self._shortcut(folder, ref)
        pretty = minidom.parseString(ET.tostring(root, encoding="utf-8")).toprettyxml(indent="    ", encoding="UTF-8")
        lines = pretty.decode("utf-8").splitlines(True)
        return lines[0] + '<!DOCTYPE POWERMART SYSTEM "powrmart.dtd">\n' + "".join(lines[1:])

    def write_to_file(self, result: TransformResult, filepath: str) -> None:
        with open(filepath, "w", encoding="utf-8", newline="\n") as file:
            file.write(self.write_to_string(result))

    # ------------------------------------------------------------------

    @staticmethod
    def _attrs(**values: Any) -> dict[str, str]:
        """Keep the given order, drop unset optionals; ElementTree escapes."""
        return {key: str(value) for key, value in values.items() if value is not None}

    def _mapping(self, parent: ET.Element, mapping: Mapping) -> None:
        elem = ET.SubElement(parent, "MAPPING", self._attrs(
            DESCRIPTION=mapping.description or "", ISVALID=mapping.is_valid or "YES", NAME=mapping.name,
            OBJECTVERSION=mapping.object_version or "1", VERSIONNUMBER=mapping.version_number or "1"))
        for transformation in mapping.transformations:
            self._transformation(elem, transformation)
        for instance in mapping.instances:
            self._instance(elem, instance)
        for c in mapping.connectors:
            ET.SubElement(elem, "CONNECTOR", self._attrs(
                FROMFIELD=c.from_field, FROMINSTANCE=c.from_instance, FROMINSTANCETYPE=c.from_instance_type,
                TOFIELD=c.to_field, TOINSTANCE=c.to_instance, TOINSTANCETYPE=c.to_instance_type))
        for order in mapping.target_load_order:
            ET.SubElement(elem, "TARGETLOADORDER", self._attrs(ORDER=order.order or "1",
                                                               TARGETINSTANCE=order.target_instance))
        for v in mapping.variables:
            ET.SubElement(elem, "MAPPINGVARIABLE", self._attrs(
                DATATYPE=v.datatype, DEFAULTVALUE=v.default_value or "", DESCRIPTION=v.description or "",
                ISEXPRESSIONVARIABLE="NO", ISPARAM=v.is_parameter or "NO", NAME=v.name, PRECISION=v.precision,
                SCALE=v.scale or "0", USERDEFINED=v.user_defined or "YES"))
        ET.SubElement(elem, "ERPINFO")

    def _shortcut(self, parent: ET.Element, ref) -> None:
        if ref.ref_name == ref.object_name:
            raise ValueError(f"Shortcut to {ref.object_name} needs a different name; use a reference format "
                             "such as 'Shortcut_to_{name}'")
        is_source = ref.object_type == "SOURCE"
        ET.SubElement(parent, "SHORTCUT", self._attrs(
            COMMENTS="", DBDNAME=(ref.dbd_name or "") if is_source else None, FOLDERNAME=self.shared_folder,
            NAME=ref.ref_name, OBJECTSUBTYPE="Source Definition" if is_source else "Target Definition",
            OBJECTTYPE=ref.object_type, REFERENCEDDBD=(ref.dbd_name or "") if is_source else None,
            REFERENCETYPE="LOCAL", REFOBJECTNAME=ref.object_name, REPOSITORYNAME=self.repository_name,
            VERSIONNUMBER="1"))

    def _transformation(self, parent: ET.Element, t: Transformation) -> None:
        elem = ET.SubElement(parent, "TRANSFORMATION", self._attrs(
            COMPONENTVERSION="1000000" if t.template_id else None, DESCRIPTION=t.description or "", NAME=t.name,
            OBJECTVERSION=t.object_version or "1", REUSABLE=t.reusable or "NO", TEMPLATEID=t.template_id,
            TEMPLATENAME=t.template_name, TYPE=t.type, VERSIONNUMBER=t.version_number or "1"))
        for g in t.groups:
            ET.SubElement(elem, "GROUP", self._attrs(DESCRIPTION=g.description or "", NAME=g.name, ORDER=g.order,
                                                    TYPE=g.type))
        for f in t.fields:
            self._field(elem, f)
        for a in t.table_attributes:
            ET.SubElement(elem, "TABLEATTRIBUTE", {"NAME": a.name, "VALUE": a.value})
        for p in t.init_properties:
            ET.SubElement(elem, "INITPROP", self._attrs(DESCRIPTION=p.description or "", NAME=p.name,
                                                       USERDEFINED=p.user_defined or "NO", VALUE=p.value))
        for d in t.field_dependencies:
            ET.SubElement(elem, "FIELDDEPENDENCY", {"INPUTFIELD": d.input_field, "OUTPUTFIELD": d.output_field})

    @staticmethod
    def _field(parent: ET.Element, f: TransformField) -> None:
        attrs = {"DATATYPE": f.datatype, "DEFAULTVALUE": f.default_value or "", "DESCRIPTION": f.description or ""}
        if f.expression is not None:
            attrs["EXPRESSION"] = f.expression
            attrs["EXPRESSIONTYPE"] = f.expression_type or "GENERAL"
        if f.group is not None:
            attrs["GROUP"] = f.group
        if f.is_sort_key is not None:
            attrs["ISSORTKEY"] = f.is_sort_key
        attrs["NAME"] = f.name
        if f.output_group is not None:
            attrs["OUTPUTGROUP"] = f.output_group
        attrs.update({"PICTURETEXT": f.picture_text or "", "PORTTYPE": f.port_type, "PRECISION": f.precision,
                      "SCALE": f.scale or "0"})
        if f.sort_direction is not None:
            attrs["SORTDIRECTION"] = f.sort_direction
        ET.SubElement(parent, "TRANSFORMFIELD", attrs)

    def _instance(self, parent: ET.Element, i: Instance) -> None:
        is_source = i.type == InstanceType.SOURCE.value
        is_target = i.type == InstanceType.TARGET.value
        elem = ET.SubElement(parent, "INSTANCE", self._attrs(
            DBDNAME=(i.dbd_name or "") if is_source else None, DESCRIPTION=i.description or "", NAME=i.name,
            REUSABLE=None if (is_source or is_target) else (i.reusable or "NO"),
            TRANSFORMATION_NAME=i.transformation_name, TRANSFORMATION_TYPE=i.transformation_type, TYPE=i.type))
        for a in i.associated_source_instances:
            ET.SubElement(elem, "ASSOCIATED_SOURCE_INSTANCE", {"NAME": a.name})
