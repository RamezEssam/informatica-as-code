from sqlglot import parse_one, exp
import pprint
from dataclasses import dataclass, field
from typing import Any

from logical.compiler import LogicalPlanCompiler
from informatica.transformer import transform_dag
from informatica.xmlwriter import MappingXmlWriter
from helper.registry import RegistryProvider



def read_query(input_file: str) -> str:
    with open(input_file, "r", encoding="utf-8") as f:
        query = f.read()
    return query
    

    
    
    
query_text = read_query("query.sql")

ast = parse_one(query_text)

registry = RegistryProvider("sources.sql", "targets.sql")
#pprint.pp(registry)

compiler = LogicalPlanCompiler()
dag = compiler.compile(ast, target_name="PROPERTY_ANALYTICS")

#pprint.pp(dag)

transformed = transform_dag(dag, registry)

#pprint.pp(transformed)


writer = MappingXmlWriter(repository_name="REP_PROD", sources_folder_name="Shared_metadata", mapping_folder_name="PROM_PRE_BFD_EOD", dbd_name="DB_DLH", registry = registry)
writer.write_to_file(transformed, "m_CUSTOMER_SUMMARY.xml")

