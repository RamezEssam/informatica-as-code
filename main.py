import sys
from sqlglot import parse_one, exp
from dataclasses import dataclass



@dataclass
class SelectQuery:
    table: str
    columns: list[str]
    where: str | None
    distinct: bool
    
@dataclass
class Mapping:
    name: str
    transformations: list
    connections: list
    
@dataclass
class Transformation:
    name: str
    type: str


class QueryParser:

    def parse(self, sql: str) -> SelectQuery:
        
        tree = parse_one(sql)

        if not isinstance(tree, exp.Select):
            raise ValueError("Only SELECT statements are supported")

        table = self._parse_table(tree)
        columns = self._parse_columns(tree)
        where = self._parse_where(tree)
        distinct = True if tree.args.get("distinct") else False

        return SelectQuery(
            table=table,
            columns=columns,
            where=where,
            distinct=distinct
        )

    def _parse_table(self, tree: exp.Select) -> str:
        from_clause = tree.args.get("from_")

        if from_clause is None:
            raise ValueError("Query must contain FROM")

        table = from_clause.this

        if not isinstance(table, exp.Table):
            raise ValueError("Only tables are supported in FROM")

        return table.name

    def _parse_columns(self, tree: exp.Select) -> list[str]:
        columns = []

        for expression in tree.expressions:

            if isinstance(expression, exp.Star):
                raise ValueError("SELECT * is not accepted. Please follow best practices.")

            elif isinstance(expression, exp.Column):
                columns.append(expression.name)

            else:
                raise ValueError(f"Unsupported SELECT expression: \"{expression.sql()}\"")

        return columns

    def _parse_where(self, tree: exp.Select) -> str | None:
        where = tree.args.get("where")

        if where is None:
            return None

        return where.this.sql()


def read_query(input_file: str) -> str:
    with open(input_file, "r", encoding="utf-8") as f:
        query = f.read()
    return query
    
    


if __name__ == '__main__':

    args = sys.argv
    if (len(args) < 2):
        print("No input file was provided")
        print(f"Usage: python {args[0]} <query.sql>")
        exit(1)
        
        
    query_text = read_query(args[1])
    
    parser = QueryParser()
    
    query = parser.parse(query_text)
    
    print(query)
    