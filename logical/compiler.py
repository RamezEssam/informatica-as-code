from __future__ import annotations

from sqlglot import exp

from .dag import LogicalDag, DagNode
from .nodes import Op
from .expressions import Projection, OrderItem, Aggregate


class LogicalPlanCompiler:

    def __init__(self):
        self.dag = LogicalDag()

    # ------------------------------------------------------------------
    # Query inspection
    # ------------------------------------------------------------------

    def _has_window(self, select: exp.Select) -> bool:
        return next(select.find_all(exp.Window), None) is not None

    def _has_aggregation(self, select: exp.Select) -> bool:
        return (
            select.args.get("group") is not None
            or next(select.find_all(exp.AggFunc), None) is not None
        )
        

    # ------------------------------------------------------------------
    # Window
    # ------------------------------------------------------------------

    def _add_window(
        self,
        input_node: DagNode,
        select: exp.Select
    ):

        functions = []

        for expression in select.expressions:
            for window in expression.find_all(exp.Window):
                functions.append(window)

        node = self.dag.add_node(
            Op.WINDOW,
            functions=functions
        )

        self.dag.connect(
            input_node,
            node
        )

        return node

    # ------------------------------------------------------------------
    # Set operations
    # ------------------------------------------------------------------

    def _compile_except(self, expression):

        left = self._compile_query(expression.left)
        right = self._compile_query(expression.right)

        node = self.dag.add_node(
            Op.EXCEPT
        )

        self.dag.connect(left, node)
        self.dag.connect(right, node)

        return node

    def _compile_intersect(self, expression):

        left = self._compile_query(expression.left)
        right = self._compile_query(expression.right)

        node = self.dag.add_node(
            Op.INTERSECT
        )

        self.dag.connect(left, node)
        self.dag.connect(right, node)

        return node

    def _compile_union(self, union):

        left = self._compile_query(union.left)
        right = self._compile_query(union.right)

        op = (
            Op.UNION_ALL
            if union.args.get("distinct") is False
            else Op.UNION
        )

        node = self.dag.add_node(op)

        self.dag.connect(left, node)
        self.dag.connect(right, node)

        return node

    # ------------------------------------------------------------------
    # OFFSET / LIMIT
    # ------------------------------------------------------------------

    def _add_offset(
        self,
        input_node: DagNode,
        offset
    ):

        node = self.dag.add_node(
            Op.OFFSET,
            expression=offset.expression
        )

        self.dag.connect(
            input_node,
            node
        )

        return node

    def _add_limit(
        self,
        input_node: DagNode,
        limit
    ):

        node = self.dag.add_node(
            Op.LIMIT,
            expression=limit.expression
        )

        self.dag.connect(
            input_node,
            node
        )

        return node

    # ------------------------------------------------------------------
    # SORT
    # ------------------------------------------------------------------

    def _add_sort(
        self,
        input_node: DagNode,
        order
    ):

        items = []

        for ordered in order.expressions:

            items.append(
                OrderItem(
                    expression=ordered.this,
                    descending=ordered.args.get(
                        "desc",
                        False
                    ),
                    nulls_first=ordered.args.get(
                        "nulls_first"
                    )
                )
            )

        node = self.dag.add_node(
            Op.SORT,
            items=items
        )

        self.dag.connect(
            input_node,
            node
        )

        return node

    # ------------------------------------------------------------------
    # DISTINCT
    # ------------------------------------------------------------------

    def _add_distinct(
        self,
        input_node: DagNode,
        columns: list[exp.Column]
    ):

        node = self.dag.add_node(
            Op.DISTINCT,
            columns=columns
        )

        self.dag.connect(
            input_node,
            node
        )

        return node

    # ------------------------------------------------------------------
    # AGGREGATE
    # ------------------------------------------------------------------

    def _add_aggregate(
        self,
        input_node: DagNode,
        select: exp.Select
    ):

        group = select.args.get("group")

        group_by = []

        if group:
            group_by = [
                expression
                for expression in group.expressions
            ]

        aggregates = []

        for expression in select.expressions:

            if isinstance(expression, exp.Alias):
                actual = expression.this
                alias = expression.alias
            else:
                actual = expression
                alias = None

            # Only add SELECT expressions that actually contain
            # aggregate functions.
            if next(actual.find_all(exp.AggFunc), None) is not None:

                aggregates.append(
                    Aggregate(
                        expression=actual,
                        alias=alias
                    )
                )

        node = self.dag.add_node(
            Op.AGGREGATE,
            group_by=group_by,
            aggregates=aggregates
        )

        self.dag.connect(
            input_node,
            node
        )

        return node

    # ------------------------------------------------------------------
    # JOIN
    # ------------------------------------------------------------------
    
    def _get_join_type(self, join: exp.Join) -> str:

        kind = join.args.get("kind")
        side = join.args.get("side")

        kind = (kind or "").upper()
        side = (side or "").upper()

        if kind == "CROSS":
            return "CROSS"

        if side == "LEFT":
            return "LEFT"

        if side == "RIGHT":
            return "RIGHT"

        if side == "FULL":
            return "FULL"

        if kind == "INNER":
            return "INNER"

        # Plain JOIN = INNER JOIN
        return "INNER"

    def _compile_join(
        self,
        left: DagNode,
        join: exp.Join,
        filters: exp.Where,
        columns,
        is_distinct,
        cte_scope
    ):

        right = self._compile_relation(
            join.this,
            filters,
            columns,
            is_distinct,
            cte_scope
        )

        node = self.dag.add_node(
            Op.JOIN,
            kind=self._get_join_type(join),
            on=join.args.get("on"),
            using=join.args.get("using")
        )

        self.dag.connect(
            left,
            node
        )

        self.dag.connect(
            right,
            node
        )

        return node

    # ------------------------------------------------------------------
    # PROJECT
    # ------------------------------------------------------------------

    def _add_project(
        self,
        input_node: DagNode,
        select: exp.Select
    ):

        projections = []

        for idx, expression in enumerate(select.expressions):

            if isinstance(expression, exp.Alias):

                actual = expression.this
                alias = expression.alias

            else:

                actual = expression
                alias = None

            # If this is an aggregate expression, the aggregate
            # should already have been produced by the AGGREGATE node.
            #
            # Example:
            #
            #     COUNT(*) AS cnt
            #
            # becomes a reference to "cnt" after aggregation.
            #
            if next(actual.find_all(exp.AggFunc), None) is not None:

                if alias is None:
                    alias = f"unnamed_column{idx+1}"

                projections.append(
                    Projection(
                        expression=exp.column(alias),
                        alias=alias
                    )
                )

            else:

                projections.append(
                    Projection(
                        expression=actual,
                        alias=alias
                    )
                )

        node = self.dag.add_node(
            Op.PROJECT,
            expressions=projections
        )

        self.dag.connect(
            input_node,
            node
        )

        return node
            

    # ------------------------------------------------------------------
    # FILTER
    # ------------------------------------------------------------------

    def _add_filter(
        self,
        input_node: DagNode,
        predicate
    ):

        node = self.dag.add_node(
            Op.FILTER,
            predicate=predicate
        )

        self.dag.connect(
            input_node,
            node
        )

        return node
        
    # ------------------------------------------------------------------
    # TARGET
    # ------------------------------------------------------------------
    
    def _add_target(self, projection, target_name):
        
        node = self.dag.add_node(
            Op.TARGET, 
            name=target_name,
            columns=projection.properties.get("expressions")

        )
        
        self.dag.connect(
            projection,
            node
        )

    # ------------------------------------------------------------------
    # RELATIONS
    # ------------------------------------------------------------------
    
    def _get_filters_for_table(
        self,
        where: exp.Where,
        table: exp.Table,
    ) -> exp.Expression | None:

        table_name = table.name
        table_alias = table.alias

        def is_table_local(node: exp.Expression) -> bool:
            for column in node.find_all(exp.Column):
                if column.table not in (table_alias, table_name):
                    return False

            return True

        expression = where.this

        if is_table_local(expression):
            return expression

        return None

    def _compile_subquery(
        self,
        subquery: exp.Subquery,
        filters: exp.Where,
        cte_scope
    ):

        return self._compile_query(
            subquery.this,
            cte_scope
        )

    def _compile_table(
        self,
        table: exp.Table,
        filters: exp.Where,
        columns: list[exp.Column],
        is_distinct: bool,
        cte_scope
    ):
        
        name = table.name
        cte_node = cte_scope.get(name.lower())
        
        if cte_node is not None:
            return cte_node
        

        alias_or_name = table.alias if table.args.get("alias") else table.name
        
        source = self.dag.add_node(
            Op.SOURCE,
            name=table.name,
            alias=alias_or_name,
            catalog=table.catalog,
            db=table.db
        )
        
        table_filters = self._get_filters_for_table(filters, table)
        sq = self.dag.add_node(
            Op.SOURCE_QUALIFIER,
            name=f"SQ_Shortcut_to_{table.name}",
            predicate=table_filters,
            is_distinct=is_distinct,
            fields=[col for col in columns if col.table == alias_or_name] 
        )
        
        self.dag.connect(
            source,
            sq
        )
        
        return sq



    def _compile_values(
        self,
        values: exp.Values
    ):

        rows = []

        for tuple_expression in values.expressions:

            if isinstance(tuple_expression, exp.Tuple):
                rows.append(
                    list(tuple_expression.expressions)
                )
            else:
                rows.append(
                    [tuple_expression]
                )

        return self.dag.add_node(
            Op.VALUES,
            rows=rows
        )

    def _compile_relation(
        self,
        relation,
        filters,
        columns,
        is_distinct,
        cte_scope
    ):

        if isinstance(relation, exp.Table):
            return self._compile_table(relation, filters, columns,is_distinct, cte_scope)

        if isinstance(relation, exp.Subquery):
            return self._compile_subquery(relation, filters, cte_scope)

        if isinstance(relation, exp.Values):
            return self._compile_values(relation)
            

        raise NotImplementedError(
            f"Unsupported relation: "
            f"{type(relation).__name__}"
        )

    # ------------------------------------------------------------------
    # FROM
    # ------------------------------------------------------------------

    def _compile_from(
        self,
        from_clause,
        filters,
        columns,
        is_distinct,
        cte_scope
    ):

        if from_clause is None:
            return self.dag.add_node(
                Op.VALUES,
                rows=[[]]
            )

        # SQLGlot normally stores the first FROM relation in .this.
        #
        # But depending on the SQLGlot version / expression shape,
        # it is safer to explicitly inspect the expression.
        relation = from_clause.this

        return self._compile_relation(
            relation,
            filters,
            columns,
            is_distinct,
            cte_scope
        )

    # ------------------------------------------------------------------
    # SELECT
    # ------------------------------------------------------------------

    def _compile_select(
        self,
        select: exp.Select,
        cte_scope=None
    ):
        
        # --------------------------------------------------------------
        # CTE
        # --------------------------------------------------------------
        
        cte_scope = dict(cte_scope or {})
        with_clause = select.args.get("with_")
        if with_clause:
            for cte in with_clause.expressions:
                cte_scope[cte.alias.lower()] = self._compile_query(cte.this, cte_scope)
        

        # --------------------------------------------------------------
        # FROM
        # --------------------------------------------------------------
        columns = list(select.find_all(exp.Column))
        current = self._compile_from(
            select.args.get("from_"),
            select.args.get("where"),
            columns,
            True if select.args.get("distinct") else False,
            cte_scope
        )
        


        # --------------------------------------------------------------
        # JOIN
        # --------------------------------------------------------------

        for join in select.args.get("joins", []):

            current = self._compile_join(
                current,
                join,
                select.args.get("where"),
                columns,
                False,
                cte_scope
            )

        # --------------------------------------------------------------
        # WHERE
        # --------------------------------------------------------------

        where = select.args.get("where")
        is_from_subquery = isinstance(select.args.get("from_").this, exp.Subquery)
        if where and is_from_subquery:

            current = self._add_filter(
                current,
                where.this
            )

        # --------------------------------------------------------------
        # GROUP BY / AGGREGATE
        # --------------------------------------------------------------

        if self._has_aggregation(select):

            current = self._add_aggregate(
                current,
                select
            )

        # --------------------------------------------------------------
        # WINDOW
        # --------------------------------------------------------------

        if self._has_window(select):

            current = self._add_window(
                current,
                select
            )

        # --------------------------------------------------------------
        # PROJECT
        # --------------------------------------------------------------

        current = self._add_project(
            current,
            select
        )

        # --------------------------------------------------------------
        # DISTINCT
        # --------------------------------------------------------------

        if select.args.get("distinct"):

            current = self._add_distinct(
                current,
                columns
            )

        # --------------------------------------------------------------
        # ORDER BY
        # --------------------------------------------------------------

        order = select.args.get("order")

        if order:

            current = self._add_sort(
                current,
                order
            )

        # --------------------------------------------------------------
        # OFFSET
        # --------------------------------------------------------------

        offset = select.args.get("offset")

        if offset:

            current = self._add_offset(
                current,
                offset
            )

        # --------------------------------------------------------------
        # LIMIT
        # --------------------------------------------------------------

        limit = select.args.get("limit")

        if limit:

            current = self._add_limit(
                current,
                limit
            )

        return current

    # ------------------------------------------------------------------
    # Entry point
    # ------------------------------------------------------------------

    def compile(
        self,
        expression: exp.Expression,
        target_name: str
        
    ) -> LogicalDag:

        self._compile_query(
            expression
        )
        
        if self.dag._next_id - 1 > 0:
            last_projection = self.dag.nodes[self.dag._next_id - 1]
            if last_projection.op == Op.PROJECT:
                self._add_target(last_projection, target_name)

        return self.dag

    # ------------------------------------------------------------------
    # QUERY DISPATCH
    # ------------------------------------------------------------------

    def _compile_query(
        self,
        expression, 
        cte_scope=None
    ):
        
        if cte_scope is None:
            cte_scope = {}

        if isinstance(expression, exp.Select):
            return self._compile_select(
                expression
            )

        if isinstance(expression, exp.Union):
            return self._compile_union(
                expression
            )

        if isinstance(expression, exp.Intersect):
            return self._compile_intersect(
                expression
            )

        if isinstance(expression, exp.Except):
            return self._compile_except(
                expression
            )

        raise NotImplementedError(
            f"Unsupported query: "
            f"{type(expression).__name__}"
        )