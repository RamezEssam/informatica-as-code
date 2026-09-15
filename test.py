from sqlglot import parse_one, exp
import pprint
from helper.registry import RegistryProvider
from logical.compiler import LogicalPlanCompiler






def read_query(input_file: str) -> str:
    with open(input_file, "r", encoding="utf-8") as f:
        query = f.read()
    return query
        
    
query_text = read_query("sq.sql")

# registry = RegistryProvider("sources.sql", "targets.sql")

# pprint.pp(registry)

ast = parse_one(query_text)

pprint.pp(ast)

# compiler = LogicalPlanCompiler()
# dag = compiler.compile(ast, target_name="PROPERTY_ANALYTICS")

# pprint.pp(dag)

