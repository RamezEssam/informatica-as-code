import xml.etree.ElementTree as ET
from xml.dom import minidom
import html
import sqlglot
from sqlglot import exp

sql_query = """
INSERT INTO TARGET_DB.dbo.DM_SUMMARY(CUS_ID, TOTAL_AMT, CUS_NAME_UPPER)
SELECT 
    a.CUS_ID, 
    SUM(a.AMT_TOTAL) AS TOTAL_AMT,
    UPPER(b.CUS_NAME) AS CUS_NAME_UPPER
FROM STG_ORDERS a
JOIN STG_CUSTOMERS b ON a.CUS_ID = b.CUS_ID
WHERE a.STATUS = 'ACTIVE'
GROUP BY a.CUS_ID, UPPER(b.CUS_NAME)
"""

def sanitize_xml_attribute(val: str) -> str:
    """Sanitizes special characters into explicit XML entities."""
    if not val:
        return ""
    # Standard XML entity mapping
    return (
        val.replace("&", "&amp;")
           .replace("'", "&apos;")
           .replace('"', "&quot;")
           .replace("<", "&lt;")
           .replace(">", "&gt;")
    )

def clean_infa_expression(expr_str: str) -> str:
    """Removes table prefixes (e.g., 'a.AMT_TOTAL' -> 'AMT_TOTAL') for Informatica expressions."""
    node = sqlglot.parse_one(expr_str)
    for column in node.find_all(exp.Column):
        column.set("table", None)
    return node.sql()

class InformaticaXMLBuilder:
    def __init__(self, sql: str):
        self.sql = sql
        self.parsed = sqlglot.parse_one(sql)
        
        self.root = ET.Element("POWERMART", CREATION_DATE="09/04/2026 21:35:00", REPOSITORY_VERSION="187.96")
        self.repo = ET.SubElement(self.root, "REPOSITORY", NAME="RepSvc", VERSION="187", CODEPAGE="UTF-8", DATABASETYPE="Oracle")
        self.folder = ET.SubElement(
            self.repo, "FOLDER", NAME="MappingAutomation", GROUP="", OWNER="Administrator", 
            SHARED="NOTSHARED", DESCRIPTION="", PERMISSIONS="rwx---r--", UUID="d148d2cc-70c3-437a-ae30-e5338f5c77fa"
        )
        
        self.transformations = []
        self.instances = []
        self.connectors = []

    def traverse_ast(self):
        select_stmt = self.parsed.expression
        target_table = self.parsed.this.this.name
        
        # Extract WHERE filter clause for SQ Source Filter
        where_clause = select_stmt.find(exp.Where)
        source_filter = clean_infa_expression(where_clause.this.sql()) if where_clause else ""

        # 1. Sources Extraction
        tables = list(select_stmt.find_all(exp.Table))
        sources = [table.name for table in tables]
        for source in sources:
            self._build_source_definition(source)

        # 2. Source Qualifiers
        for source in sources:
            self._build_source_qualifier(source, source_filter if source == "STG_ORDERS" else "")

        # 3. Joiner Component
        joins = list(select_stmt.find_all(exp.Join))
        joiner_name = f"JNR_{sources[0]}_{joins[0].this.name}" if joins else None
        if joins:
            infa_join_condition = "CUS_ID_MASTER = CUS_ID_DETAIL"
            self._build_joiner_transformation(joiner_name, infa_join_condition)

        # Connect SQs -> JNR
        self._add_connector("CUS_ID", "SQ_STG_ORDERS", "Source Qualifier", "CUS_ID_MASTER", joiner_name, "Joiner")
        self._add_connector("AMT_TOTAL", "SQ_STG_ORDERS", "Source Qualifier", "AMT_TOTAL", joiner_name, "Joiner")
        
        self._add_connector("CUS_ID", "SQ_STG_CUSTOMERS", "Source Qualifier", "CUS_ID_DETAIL", joiner_name, "Joiner")
        self._add_connector("CUS_NAME", "SQ_STG_CUSTOMERS", "Source Qualifier", "CUS_NAME", joiner_name, "Joiner")

        # 4. Expression Component
        expressions = [e for e in select_stmt.expressions if e.find(exp.Func) and not e.find(exp.AggFunc)]
        exp_name = "EXP_TRANSFORM"
        if expressions:
            self._build_expression_transformation(exp_name, expressions)
            self._add_connector("CUS_NAME", joiner_name, "Joiner", "CUS_NAME", exp_name, "Expression")

        # 5. Aggregator Component
        group_by = select_stmt.find(exp.Group)
        agg_funcs = [e for e in select_stmt.expressions if e.find(exp.AggFunc)]
        agg_name = "AGG_TRANSFORM"
        if group_by or agg_funcs:
            self._build_aggregator_transformation(agg_name, agg_funcs, group_by)
            self._add_connector("CUS_ID_MASTER", joiner_name, "Joiner", "CUS_ID", agg_name, "Aggregator")
            self._add_connector("AMT_TOTAL", joiner_name, "Joiner", "AMT_TOTAL", agg_name, "Aggregator")
            self._add_connector("CUS_NAME_UPPER", exp_name, "Expression", "CUS_NAME_UPPER", agg_name, "Aggregator")

        # 6. Target Definition & Connectors
        self._build_target_definition(target_table)
        target_inst = ET.Element("INSTANCE", DESCRIPTION="", NAME=target_table, TRANSFORMATION_NAME=target_table, TRANSFORMATION_TYPE="Target Definition", TYPE="TARGET")
        self.instances.append(target_inst)

        self._add_connector("CUS_ID", agg_name, "Aggregator", "CUS_ID", target_table, "Target Definition")
        self._add_connector("TOTAL_AMT", agg_name, "Aggregator", "TOTAL_AMT", target_table, "Target Definition")
        self._add_connector("CUS_NAME_UPPER", agg_name, "Aggregator", "CUS_NAME_UPPER", target_table, "Target Definition")

        # 7. Assemble Mapping XML
        mapping_name = f"M_LOAD_{target_table}"
        mapping = ET.SubElement(self.folder, "MAPPING", DESCRIPTION="", ISVALID="YES", NAME=mapping_name, OBJECTVERSION="1", VERSIONNUMBER="1")

        for trans in self.transformations:
            mapping.append(trans)

        for inst in self.instances:
            mapping.append(inst)

        for conn in self.connectors:
            mapping.append(conn)

        ET.SubElement(mapping, "TARGETLOADORDER", ORDER="1", TARGETINSTANCE=target_table)

    def _add_connector(self, from_field, from_inst, from_type, to_field, to_inst, to_type):
        conn = ET.Element(
            "CONNECTOR", 
            FROMFIELD=from_field, 
            FROMINSTANCE=from_inst, 
            FROMINSTANCETYPE=from_type, 
            TOFIELD=to_field, 
            TOINSTANCE=to_inst, 
            TOINSTANCETYPE=to_type
        )
        self.connectors.append(conn)

    def _build_source_definition(self, source_name: str):
        src = ET.SubElement(self.folder, "SOURCE", BUSINESSNAME="", DATABASETYPE="Teradata", DBDNAME="STAGING", DESCRIPTION="", NAME=source_name, OBJECTVERSION="1", OWNERNAME="", VERSIONNUMBER="2")
        fields = [
            ("CUS_ID", "varchar", "50", "0", "PRIMARY KEY", "NOTNULL"),
            ("AMT_TOTAL", "decimal", "15", "2", "NOT A KEY", "NULL"),
            ("CUS_NAME", "varchar", "100", "0", "NOT A KEY", "NULL"),
            ("STATUS", "varchar", "20", "0", "NOT A KEY", "NULL")
        ]
        for idx, (f_name, f_type, f_prec, f_scale, f_key, f_null) in enumerate(fields, 1):
            ET.SubElement(src, "SOURCEFIELD", BUSINESSNAME="", DATATYPE=f_type, DESCRIPTION="", FIELDNUMBER=str(idx),
                          FIELDPROPERTY="0", FIELDTYPE="ELEMITEM", HIDDEN="NO", KEYTYPE=f_key, LENGTH="0", LEVEL="0",
                          NAME=f_name, NULLABLE=f_null, OCCURS="0", OFFSET="0", PHYSICALLENGTH=f_prec, PHYSICALOFFSET="0",
                          PICTURETEXT="", PRECISION=f_prec, SCALE=f_scale, USAGE_FLAGS="")

    def _build_source_qualifier(self, source_name: str, filter_cond: str = ""):
        sq_name = f"SQ_{source_name}"
        trans = ET.Element("TRANSFORMATION", DESCRIPTION="", NAME=sq_name, OBJECTVERSION="1", REUSABLE="NO", TYPE="Source Qualifier", VERSIONNUMBER="1")
        fields = [("CUS_ID", "string", "50"), ("AMT_TOTAL", "decimal", "15"), ("CUS_NAME", "string", "100"), ("STATUS", "string", "20")]
        for f_name, f_type, f_prec in fields:
            ET.SubElement(trans, "TRANSFORMFIELD", DATATYPE=f_type, DEFAULTVALUE="", DESCRIPTION="", NAME=f_name, PICTURETEXT="", PORTTYPE="INPUT/OUTPUT", PRECISION=f_prec, SCALE="0")

        ET.SubElement(trans, "TABLEATTRIBUTE", NAME="Sql Query", VALUE="")
        ET.SubElement(trans, "TABLEATTRIBUTE", NAME="User Defined Join", VALUE="")
        # Applies explicit sanitization for filter values (e.g., STATUS = 'ACTIVE' -> STATUS = &apos;ACTIVE&apos;)
        ET.SubElement(trans, "TABLEATTRIBUTE", NAME="Source Filter", VALUE=sanitize_xml_attribute(filter_cond))
        self.transformations.append(trans)

        src_inst = ET.Element("INSTANCE", DBDNAME="STAGING", DESCRIPTION="", NAME=source_name, TRANSFORMATION_NAME=source_name, TRANSFORMATION_TYPE="Source Definition", TYPE="SOURCE")
        sq_inst = ET.Element("INSTANCE", DESCRIPTION="", NAME=sq_name, REUSABLE="NO", TRANSFORMATION_NAME=sq_name, TRANSFORMATION_TYPE="Source Qualifier", TYPE="TRANSFORMATION")
        ET.SubElement(sq_inst, "ASSOCIATED_SOURCE_INSTANCE", NAME=source_name)
        
        self.instances.extend([src_inst, sq_inst])

        for f_name, _, _ in fields:
            self._add_connector(f_name, source_name, "Source Definition", f_name, sq_name, "Source Qualifier")

    def _build_joiner_transformation(self, name: str, condition: str):
        trans = ET.Element("TRANSFORMATION", DESCRIPTION="", NAME=name, OBJECTVERSION="1", REUSABLE="NO", TYPE="Joiner", VERSIONNUMBER="1")
        ET.SubElement(trans, "TRANSFORMFIELD", DATATYPE="string", DEFAULTVALUE="", DESCRIPTION="", NAME="CUS_ID_MASTER", PICTURETEXT="", PORTTYPE="INPUT/OUTPUT/MASTER", PRECISION="50", SCALE="0")
        ET.SubElement(trans, "TRANSFORMFIELD", DATATYPE="decimal", DEFAULTVALUE="", DESCRIPTION="", NAME="AMT_TOTAL", PICTURETEXT="", PORTTYPE="INPUT/OUTPUT/MASTER", PRECISION="15", SCALE="2")
        ET.SubElement(trans, "TRANSFORMFIELD", DATATYPE="string", DEFAULTVALUE="", DESCRIPTION="", NAME="CUS_ID_DETAIL", PICTURETEXT="", PORTTYPE="INPUT/OUTPUT", PRECISION="50", SCALE="0")
        ET.SubElement(trans, "TRANSFORMFIELD", DATATYPE="string", DEFAULTVALUE="", DESCRIPTION="", NAME="CUS_NAME", PICTURETEXT="", PORTTYPE="INPUT/OUTPUT", PRECISION="100", SCALE="0")
        
        ET.SubElement(trans, "TABLEATTRIBUTE", NAME="Case Sensitive String Comparison", VALUE="YES")
        ET.SubElement(trans, "TABLEATTRIBUTE", NAME="Cache Directory", VALUE="$PMCacheDir")
        ET.SubElement(trans, "TABLEATTRIBUTE", NAME="Join Condition", VALUE=sanitize_xml_attribute(condition))
        ET.SubElement(trans, "TABLEATTRIBUTE", NAME="Join Type", VALUE="Normal Join")
        
        self.transformations.append(trans)
        self.instances.append(ET.Element("INSTANCE", DESCRIPTION="", NAME=name, REUSABLE="NO", TRANSFORMATION_NAME=name, TRANSFORMATION_TYPE="Joiner", TYPE="TRANSFORMATION"))

    def _build_expression_transformation(self, name: str, expr_nodes: list):
        trans = ET.Element("TRANSFORMATION", DESCRIPTION="", NAME=name, OBJECTVERSION="1", REUSABLE="NO", TYPE="Expression", VERSIONNUMBER="1")
        ET.SubElement(trans, "TRANSFORMFIELD", DATATYPE="string", DEFAULTVALUE="", DESCRIPTION="", NAME="CUS_NAME", PICTURETEXT="", PORTTYPE="INPUT", PRECISION="100", SCALE="0")
        
        for node in expr_nodes:
            port_name = node.alias_or_name
            infa_expr = clean_infa_expression(node.this.sql())
            ET.SubElement(trans, "TRANSFORMFIELD", DATATYPE="string", DEFAULTVALUE="", DESCRIPTION="", NAME=port_name, PICTURETEXT="", PORTTYPE="OUTPUT", PRECISION="100", SCALE="0", EXPRESSION=sanitize_xml_attribute(infa_expr))
        
        self.transformations.append(trans)
        self.instances.append(ET.Element("INSTANCE", DESCRIPTION="", NAME=name, REUSABLE="NO", TRANSFORMATION_NAME=name, TRANSFORMATION_TYPE="Expression", TYPE="TRANSFORMATION"))

    def _build_aggregator_transformation(self, name: str, agg_nodes: list, group_by_node):
        trans = ET.Element("TRANSFORMATION", DESCRIPTION="", NAME=name, OBJECTVERSION="1", REUSABLE="NO", TYPE="Aggregator", VERSIONNUMBER="1")
        ET.SubElement(trans, "TRANSFORMFIELD", DATATYPE="string", DEFAULTVALUE="", DESCRIPTION="", NAME="CUS_ID", PICTURETEXT="", PORTTYPE="INPUT/OUTPUT/GROUPBY", PRECISION="50", SCALE="0")
        ET.SubElement(trans, "TRANSFORMFIELD", DATATYPE="string", DEFAULTVALUE="", DESCRIPTION="", NAME="CUS_NAME_UPPER", PICTURETEXT="", PORTTYPE="INPUT/OUTPUT/GROUPBY", PRECISION="100", SCALE="0")
        ET.SubElement(trans, "TRANSFORMFIELD", DATATYPE="decimal", DEFAULTVALUE="", DESCRIPTION="", NAME="AMT_TOTAL", PICTURETEXT="", PORTTYPE="INPUT", PRECISION="15", SCALE="2")
        
        for node in agg_nodes:
            port_name = node.alias_or_name
            infa_expr = clean_infa_expression(node.this.sql())
            ET.SubElement(trans, "TRANSFORMFIELD", DATATYPE="decimal", DEFAULTVALUE="", DESCRIPTION="", NAME=port_name, PICTURETEXT="", PORTTYPE="OUTPUT", PRECISION="30", SCALE="8", EXPRESSION=sanitize_xml_attribute(infa_expr))

        self.transformations.append(trans)
        self.instances.append(ET.Element("INSTANCE", DESCRIPTION="", NAME=name, REUSABLE="NO", TRANSFORMATION_NAME=name, TRANSFORMATION_TYPE="Aggregator", TYPE="TRANSFORMATION"))

    def _build_target_definition(self, target_name: str):
        target = ET.SubElement(self.folder, "TARGET", BUSINESSNAME="", CONSTRAINT="", DATABASETYPE="Teradata", DESCRIPTION="", NAME=target_name, OBJECTVERSION="1", TABLEOPTIONS="", VERSIONNUMBER="2")
        fields = [
            ("CUS_ID", "varchar", "50", "0", "PRIMARY KEY", "NOTNULL"),
            ("TOTAL_AMT", "decimal", "30", "8", "NOT A KEY", "NULL"),
            ("CUS_NAME_UPPER", "varchar", "100", "0", "NOT A KEY", "NULL")
        ]
        for idx, (f_name, f_type, f_prec, f_scale, f_key, f_null) in enumerate(fields, 1):
            ET.SubElement(target, "TARGETFIELD", BUSINESSNAME="", DATATYPE=f_type, DESCRIPTION="", FIELDNUMBER=str(idx), KEYTYPE=f_key, NAME=f_name, NULLABLE=f_null, PICTURETEXT="", PRECISION=f_prec, SCALE=f_scale)

    def export_xml(self, filename: str):
        self.traverse_ast()
        
        rough_string = ET.tostring(self.root, 'utf-8')
        reparsed = minidom.parseString(rough_string)
        
        xml_out = reparsed.toprettyxml(indent="    ")
        
        # Post-process to ensure single quotes inside attributes are preserved as &apos;
        xml_out = xml_out.replace("&amp;apos;", "&apos;").replace("&amp;quot;", "&quot;")
        
        doctype = '<!DOCTYPE POWERMART SYSTEM "powrmart.dtd">\n'
        parts = xml_out.split('\n', 1)
        
        with open(filename, "w", encoding="utf-8") as f:
            f.write(f"{parts[0]}\n{doctype}{parts[1]}")
            
        print(f"Successfully generated XML with entity sanitization at: {filename}")

if __name__ == "__main__":
    builder = InformaticaXMLBuilder(sql_query)
    builder.export_xml("dynamic_mapping.xml")