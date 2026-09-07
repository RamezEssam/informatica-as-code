from sqlglot import parse_one, exp
import pprint
from dataclasses import dataclass, field
from typing import Any

from logical.compiler import LogicalPlanCompiler
from informatica.transformer import transform_dag



def read_query(input_file: str) -> str:
    with open(input_file, "r", encoding="utf-8") as f:
        query = f.read()
    return query
    

    
    
    
query_text = read_query("query.sql")

ast = parse_one(query_text)



compiler = LogicalPlanCompiler()
dag = compiler.compile(ast)

transformed = transform_dag(dag)

pprint.pp(transformed)