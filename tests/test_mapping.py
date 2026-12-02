"""End-to-end tests: SQL -> mapping XML, checked structurally and for the
specific transformations each SQL construct must produce.

Run with:  python -m unittest discover -s tests -t .
"""

from __future__ import annotations

import contextlib
import io
import os
import tempfile
import unittest
import xml.etree.ElementTree as ET
from datetime import datetime

from helper.registry import RegistryProvider
from informatica.validate import validate_mapping_xml
from logical.errors import InvalidSqlError, UnsupportedSqlError
from informatica import validate as validate_cli
from informatica.datatypes import InfaType
from main import build_mapping_xml
from main import main as generate_cli
from main import parse_dbd_options

HERE = os.path.dirname(__file__)
FIXTURES = os.path.join(HERE, "fixtures")
REGISTRY = RegistryProvider(os.path.join(FIXTURES, "sources.sql"), os.path.join(FIXTURES, "targets.sql"))


def read_fixture(name: str) -> str:
    with open(os.path.join(FIXTURES, name), encoding="utf-8") as f:
        return f.read()


WRITER = {"creation_date": datetime(2026, 1, 1), "folder_uuid": "00000000-0000-0000-0000-000000000000"}


class Mapping:
    """Parsed generated mapping with small query helpers."""

    def __init__(self, xml: str, warnings: list[str]):
        self.xml = xml
        self.warnings = warnings
        self.root = ET.fromstring(xml.split("\n", 2)[2])
        self.mapping = self.root.find(".//MAPPING")

    def transformations(self, type_: str | None = None) -> list[ET.Element]:
        return [t for t in self.mapping.findall("TRANSFORMATION") if type_ is None or t.get("TYPE") == type_]

    def one(self, type_: str) -> ET.Element:
        found = self.transformations(type_)
        assert len(found) == 1, f"expected one {type_}, found {[t.get('NAME') for t in found]}"
        return found[0]

    @staticmethod
    def attr(t: ET.Element, name: str) -> str:
        return next(a.get("VALUE") for a in t.findall("TABLEATTRIBUTE") if a.get("NAME") == name)

    @staticmethod
    def ports(t: ET.Element) -> dict[str, ET.Element]:
        return {f.get("NAME"): f for f in t.findall("TRANSFORMFIELD")}

    def expressions(self) -> list[str]:
        return [f.get("EXPRESSION") for f in self.mapping.iter("TRANSFORMFIELD") if f.get("EXPRESSION")]

    def connectors_to(self, instance: str) -> list[tuple[str, str, str]]:
        return [(c.get("FROMINSTANCE"), c.get("FROMFIELD"), c.get("TOFIELD"))
                for c in self.mapping.findall("CONNECTOR") if c.get("TOINSTANCE") == instance]


def build(sql: str, target: str = "ORDERS_OUT", dialect: str | None = None, **kwargs) -> Mapping:
    xml, warnings = build_mapping_xml(sql, REGISTRY, target, f"m_{target}", dialect=dialect, dbd_name="DB_TEST",
                                      repository="REP_TEST", folder="TEST", writer_options=WRITER, **kwargs)
    default = "Shortcut_to_{name}" if kwargs.get("shared_folder") else "{name}"
    problems = validate_mapping_xml(xml, REGISTRY, kwargs.get("source_ref_format") or default,
                                    kwargs.get("target_ref_format") or default, kwargs.get("shared_folder"))
    assert not problems, "\n".join(problems)
    return Mapping(xml, warnings)


class DocumentShape(unittest.TestCase):
    def test_only_a_mapping_is_emitted(self):
        m = build("SELECT o.ORDER_ID FROM STG_ORDERS o")
        self.assertIsNone(m.root.find(".//SOURCE"))
        self.assertIsNone(m.root.find(".//TARGET"))
        self.assertIsNone(m.root.find(".//SHORTCUT"))
        self.assertEqual(m.root.get("REPOSITORY_VERSION"), "189.98")
        source = next(i for i in m.mapping.findall("INSTANCE") if i.get("TYPE") == "SOURCE")
        self.assertEqual((source.get("TRANSFORMATION_NAME"), source.get("DBDNAME")), ("STG_ORDERS", "DB_TEST"))
        self.assertEqual(m.mapping[-1].tag, "ERPINFO")

    def test_shortcut_reference_names(self):
        m = build("SELECT o.ORDER_ID FROM STG_ORDERS o", source_ref_format="Shortcut_to_{name}",
                  target_ref_format="Shortcut_to_{name}")
        names = {i.get("TYPE"): i.get("TRANSFORMATION_NAME") for i in m.mapping.findall("INSTANCE")}
        self.assertEqual(names["SOURCE"], "Shortcut_to_STG_ORDERS")
        self.assertEqual(names["TARGET"], "Shortcut_to_ORDERS_OUT")
        self.assertEqual(m.one("Source Qualifier").get("NAME"), "SQ_Shortcut_to_STG_ORDERS")

    def test_shared_folder_declares_shortcuts_not_definitions(self):
        m = build(read_fixture("property_analytics.sql"), target="PROPERTY_ANALYTICS", shared_folder="Shared_metadata")
        self.assertIsNone(m.root.find(".//SOURCE"))
        self.assertIsNone(m.root.find(".//TARGET"))
        folder = m.root.find(".//FOLDER")
        self.assertEqual([child.tag for child in folder][0], "MAPPING")
        shortcuts = {s.get("NAME"): s.attrib for s in folder.findall("SHORTCUT")}
        self.assertEqual(shortcuts["Shortcut_to_dm_property"], {
            "COMMENTS": "", "DBDNAME": "DB_TEST", "FOLDERNAME": "Shared_metadata", "NAME": "Shortcut_to_dm_property",
            "OBJECTSUBTYPE": "Source Definition", "OBJECTTYPE": "SOURCE", "REFERENCEDDBD": "DB_TEST",
            "REFERENCETYPE": "LOCAL", "REFOBJECTNAME": "dm_property", "REPOSITORYNAME": "REP_TEST",
            "VERSIONNUMBER": "1"})
        self.assertEqual(shortcuts["Shortcut_to_PROPERTY_ANALYTICS"]["OBJECTSUBTYPE"], "Target Definition")
        self.assertNotIn("DBDNAME", shortcuts["Shortcut_to_PROPERTY_ANALYTICS"])
        self.assertEqual(len(shortcuts), 5)   # 4 sources + 1 target, each declared once

    def test_target_fields_keep_catalog_case(self):
        m = build(read_fixture("property_analytics.sql"),
                  target="PROPERTY_ANALYTICS")
        fed = {to for _, _, to in m.connectors_to("PROPERTY_ANALYTICS")}
        self.assertIn("analysis_date", fed)
        self.assertIn("total_inventory_value_M_EGP", fed)
        self.assertEqual(len(fed), 25)

    def test_output_is_deterministic(self):
        sql = "SELECT o.ORDER_ID FROM STG_ORDERS o"
        self.assertEqual(build(sql).xml, build(sql).xml)


class SourceQualifiers(unittest.TestCase):
    def test_query_without_where(self):
        m = build("SELECT ORDER_ID FROM STG_ORDERS")
        self.assertEqual(self.attr_filter(m), "")

    def test_unqualified_where_is_pushed_and_its_columns_are_not_ports(self):
        m = build("SELECT ORDER_ID FROM STG_ORDERS WHERE ORDER_AMOUNT > 5")
        sq = m.one("Source Qualifier")
        self.assertEqual(m.attr(sq, "Source Filter"), "ORDER_AMOUNT > 5")
        self.assertEqual(list(m.ports(sq)), ["ORDER_ID"])
        self.assertEqual(m.transformations("Filter"), [])

    def test_filter_is_native_sql(self):
        m = build("SELECT o.ORDER_ID FROM STG_ORDERS o WHERE o.ORDER_ID IN (1, 2) AND o.ORDER_ID IS NOT NULL "
                  "AND o.ORDER_DATE >= '2026-01-01'", dialect="tsql")
        self.assertEqual(self.attr_filter(m),
                         "(ORDER_ID IN (1, 2)) AND (NOT ORDER_ID IS NULL) AND (ORDER_DATE >= '2026-01-01')")

    def test_in_subquery_runs_inside_source_filter(self):
        m = build("SELECT o.ORDER_ID FROM STG_ORDERS o WHERE o.ORDER_ID IN "
                  "(SELECT p.ORDER_ID FROM STG_PRINTS p WHERE p.ORDER_STATUS = 'x')")
        # tables and columns inside the subquery use the catalog spelling
        self.assertEqual(self.attr_filter(m), "STG_ORDERS.ORDER_ID IN (SELECT p.ORDER_ID AS order_id FROM "
                                              "STG_PRINTS AS p WHERE p.ORDER_STATUS = 'x')")
        self.assertEqual(len(m.transformations("Source Qualifier")), 1)

    def test_subquery_on_the_same_table_does_not_capture_outer_columns(self):
        m = build("SELECT o.ORDER_ID FROM STG_ORDERS o WHERE EXISTS "
                  "(SELECT 1 FROM STG_ORDERS WHERE STG_ORDERS.ORDER_ID = o.ORDER_ID + 1)", dialect="tsql")
        self.assertEqual(self.attr_filter(m), "EXISTS(SELECT 1 AS [1] FROM STG_ORDERS AS stg_orders_sub "
                                              "WHERE stg_orders_sub.ORDER_ID = STG_ORDERS.ORDER_ID + 1)")

    def test_subquery_reading_a_cte_is_rejected(self):
        # the Source Filter runs in the database, where the CTE does not exist
        with self.assertRaises(UnsupportedSqlError):
            build("WITH c AS (SELECT p.ORDER_ID FROM STG_PRINTS p) "
                  "SELECT o.ORDER_ID FROM STG_ORDERS o WHERE o.ORDER_ID IN (SELECT c.ORDER_ID FROM c)")

    def test_select_distinct_single_table(self):
        m = build("SELECT DISTINCT o.ORDER_ID FROM STG_ORDERS o WHERE o.ORDER_AMOUNT > 1")
        self.assertEqual(m.attr(m.one("Source Qualifier"), "Select Distinct"), "YES")
        self.assertEqual(m.transformations("Aggregator"), [])

    @staticmethod
    def attr_filter(m: Mapping) -> str:
        return m.attr(m.one("Source Qualifier"), "Source Filter")


class Joins(unittest.TestCase):
    def test_left_join_is_master_outer_with_right_side_as_master(self):
        m = build("SELECT a.ORDER_ID, b.ORDER_STATUS FROM STG_ORDERS a LEFT JOIN STG_PRINTS b "
                  "ON a.ORDER_ID = b.ORDER_ID AND b.ORDER_STATUS = 'Complete'")
        joiner = m.one("Joiner")
        self.assertEqual(m.attr(joiner, "Join Type"), "Master Outer Join")
        self.assertEqual(m.attr(joiner, "Join Condition"), "ORDER_ID1 = ORDER_ID")
        self.assertEqual(m.ports(joiner)["ORDER_ID1"].get("PORTTYPE"), "INPUT/OUTPUT/MASTER")
        prints = next(t for t in m.transformations("Source Qualifier") if "PRINTS" in t.get("NAME"))
        self.assertEqual(m.attr(prints, "Source Filter"), "ORDER_STATUS = 'Complete'")

    def test_condition_on_preserved_side_guards_the_join_key(self):
        m = build("SELECT a.ORDER_ID, b.ORDER_STATUS FROM STG_ORDERS a LEFT JOIN STG_PRINTS b "
                  "ON a.ORDER_ID = b.ORDER_ID AND a.ORDER_AMOUNT > 10")
        orders = next(t for t in m.transformations("Source Qualifier") if "ORDERS" in t.get("NAME"))
        self.assertEqual(m.attr(orders, "Source Filter"), "")  # must not drop unmatched rows
        self.assertIn("IIF(ORDER_AMOUNT > 10, ORDER_ID, NULL)", m.expressions())

    def test_where_on_null_supplying_side_runs_after_the_join(self):
        m = build("SELECT a.ORDER_ID FROM STG_ORDERS a LEFT JOIN STG_PRINTS b ON a.ORDER_ID = b.ORDER_ID "
                  "WHERE b.ORDER_STATUS = 'x'")
        self.assertEqual(m.attr(m.one("Filter"), "Filter Condition"), "ORDER_STATUS = 'x'")

    def test_right_and_full_joins(self):
        m = build("SELECT a.ORDER_ID FROM STG_ORDERS a RIGHT JOIN STG_PRINTS b ON a.ORDER_ID = b.ORDER_ID")
        joiner = m.one("Joiner")
        self.assertEqual(m.attr(joiner, "Join Type"), "Master Outer Join")
        masters = {f.get("NAME") for f in joiner.findall("TRANSFORMFIELD")
                   if f.get("PORTTYPE") == "INPUT/OUTPUT/MASTER"}
        master_sources = {src for src, _, to in m.connectors_to(joiner.get("NAME")) if to in masters}
        self.assertEqual(master_sources, {"SQ_STG_ORDERS"})   # the left (null-supplying) side is master
        m = build("SELECT a.ORDER_ID FROM STG_ORDERS a FULL JOIN STG_PRINTS b ON a.ORDER_ID = b.ORDER_ID")
        self.assertEqual(m.attr(m.one("Joiner"), "Join Type"), "Full Outer Join")

    def test_cross_table_where_is_kept(self):
        m = build("SELECT a.ORDER_ID, b.ORDER_STATUS FROM STG_ORDERS a JOIN STG_PRINTS b "
                  "ON a.ORDER_ID = b.ORDER_ID WHERE a.ORDER_AMOUNT > b.ORDER_ID")
        self.assertEqual(m.attr(m.one("Filter"), "Filter Condition"), "ORDER_AMOUNT > ORDER_ID1")

    def test_comma_join_uses_where_equality(self):
        m = build("SELECT a.ORDER_ID, b.ORDER_STATUS FROM STG_ORDERS a, STG_PRINTS b WHERE a.ORDER_ID = b.ORDER_ID")
        self.assertEqual(m.attr(m.one("Joiner"), "Join Condition"), "ORDER_ID1 = ORDER_ID")
        self.assertEqual(m.transformations("Filter"), [])

    def test_cross_join_uses_a_constant_key(self):
        m = build("SELECT a.ORDER_ID, b.ORDER_STATUS FROM STG_ORDERS a CROSS JOIN STG_PRINTS b")
        self.assertEqual(m.attr(m.one("Joiner"), "Join Condition"), "JOIN_KEY11 = JOIN_KEY1")

    def test_same_column_name_from_both_sides_is_not_confused(self):
        m = build("SELECT b.ORDER_ID, a.ORDER_AMOUNT FROM STG_ORDERS a JOIN STG_PRINTS b ON a.ORDER_ID = b.ORDER_ID")
        joiner = m.one("Joiner")
        from_b = {to for src, _, to in m.connectors_to(joiner.get("NAME")) if src == "SQ_STG_PRINTS"}
        self.assertEqual(from_b, {"ORDER_ID1"})            # b's ORDER_ID, renamed in the Joiner
        select = m.ports(next(t for t in m.transformations("Expression")))
        self.assertEqual(select["ORDER_ID"].get("EXPRESSION"), "ORDER_ID1")

    def test_key_datatypes_are_aligned(self):
        m = build("SELECT a.ORDER_ID FROM STG_ORDERS a JOIN STG_ORDERS b ON a.ORDER_ID = b.ORDER_AMOUNT")
        self.assertIn("TO_DECIMAL(ORDER_ID, 5)", m.expressions())

    def test_number_joined_to_text_is_rejected(self):
        # The database would convert one side implicitly, by its own rules.
        with self.assertRaises(UnsupportedSqlError):
            build("SELECT a.ORDER_ID FROM STG_ORDERS a JOIN STG_PRINTS b ON a.ORDER_ID = b.ORDER_STATUS")

    def test_self_join_of_a_cte_reads_the_table_twice(self):
        m = build("WITH c AS (SELECT o.ORDER_ID, o.ORDER_AMOUNT FROM STG_ORDERS o) "
                  "SELECT x.ORDER_ID, y.ORDER_AMOUNT FROM c x JOIN c y ON x.ORDER_ID = y.ORDER_ID")
        self.assertEqual(len(m.transformations("Source Qualifier")), 2)

    def test_non_equi_outer_join_is_rejected(self):
        with self.assertRaises(UnsupportedSqlError):
            build("SELECT a.ORDER_ID FROM STG_ORDERS a LEFT JOIN STG_PRINTS b ON a.ORDER_ID > b.ORDER_ID")


class Aggregation(unittest.TestCase):
    def test_aggregator_has_input_ports_for_aggregated_columns(self):
        m = build("SELECT o.ORDER_ID, SUM(o.ORDER_AMOUNT) AS TOTAL, COUNT(*) AS CNT FROM STG_ORDERS o "
                  "GROUP BY o.ORDER_ID HAVING SUM(o.ORDER_AMOUNT) > 100")
        agg = m.ports(m.one("Aggregator"))
        self.assertEqual(agg["ORDER_ID"].get("EXPRESSIONTYPE"), "GROUPBY")
        self.assertEqual(agg["ORDER_AMOUNT"].get("PORTTYPE"), "INPUT")
        self.assertEqual(agg["TOTAL"].get("EXPRESSION"), "SUM(ORDER_AMOUNT)")
        self.assertEqual(agg["CNT"].get("EXPRESSION"), "COUNT(*)")
        self.assertEqual(m.attr(m.one("Filter"), "Filter Condition"), "TOTAL > 100")

    def test_group_by_expression_is_computed_first(self):
        m = build("SELECT YEAR(o.ORDER_DATE) AS RN, COUNT(*) AS CNT FROM STG_ORDERS o GROUP BY YEAR(o.ORDER_DATE)")
        self.assertIn("GET_DATE_PART(ORDER_DATE, 'YYYY')", m.expressions())
        agg = m.ports(m.one("Aggregator"))
        self.assertEqual(agg["GROUP_KEY1"].get("EXPRESSIONTYPE"), "GROUPBY")

    def test_ungrouped_column_is_rejected(self):
        with self.assertRaises(InvalidSqlError):
            build("SELECT o.ORDER_ID, o.ORDER_DATE, COUNT(*) AS CNT FROM STG_ORDERS o GROUP BY o.ORDER_ID")

    def test_distinct_over_several_columns_is_rejected(self):
        with self.assertRaises(UnsupportedSqlError):
            build("SELECT COUNT(DISTINCT o.ORDER_ID, o.ORDER_DATE) AS CNT FROM STG_ORDERS o")

    def test_conditional_aggregate_and_percentile(self):
        m = build("SELECT COUNT(*) FILTER (WHERE o.ORDER_AMOUNT > 1) AS CNT, "
                  "PERCENTILE_CONT(0.9) WITHIN GROUP (ORDER BY o.ORDER_AMOUNT) AS TOTAL FROM STG_ORDERS o")
        self.assertIn("IIF(ISNULL(COUNT(*, ORDER_AMOUNT > 1)), 0, COUNT(*, ORDER_AMOUNT > 1))", m.expressions())
        self.assertIn("PERCENTILE(ORDER_AMOUNT, 90.0)", m.expressions())

    def test_distinct_after_join_groups_on_selected_columns(self):
        m = build("SELECT DISTINCT b.ORDER_STATUS FROM STG_ORDERS a JOIN STG_PRINTS b ON a.ORDER_ID = b.ORDER_ID")
        agg = m.one("Aggregator")
        self.assertEqual([f.get("NAME") for f in agg.findall("TRANSFORMFIELD")], ["ORDER_STATUS"])
        for sq in m.transformations("Source Qualifier"):
            self.assertEqual(m.attr(sq, "Select Distinct"), "NO")


class DistinctAggregates(unittest.TestCase):
    """COUNT/SUM/AVG(DISTINCT ...): branches of one sorted pipeline joined back."""

    SQL = ("SELECT p.ORDER_STATUS, COUNT(DISTINCT p.ORDER_ID) AS CNT, COUNT(*) AS RN, "
           "SUM(p.ORDER_ID) AS TOTAL FROM STG_PRINTS p GROUP BY p.ORDER_STATUS")

    def test_single_pipeline_shape(self):
        m = build(self.SQL)
        self.assertEqual(len(m.transformations("Source Qualifier")), 1)        # data is read once
        sorter = m.one("Sorter")
        self.assertEqual([n for n, f in m.ports(sorter).items() if f.get("ISSORTKEY") == "YES"],
                         ["GROUP_KEY_NS1", "ORDER_ID"])
        self.assertIn("IIF(ISNULL(ORDER_STATUS), '~', '#' || ORDER_STATUS)", m.expressions())
        aggs = {t.get("NAME"): t for t in m.transformations("Aggregator")}
        self.assertEqual(set(aggs), {"AGG_ORDERS_OUT", "AGG_ORDERS_OUT_DISTINCT", "AGG_ORDERS_OUT_DISTINCT_RESULT"})
        for agg in aggs.values():
            self.assertEqual(m.attr(agg, "Sorted Input"), "YES")
        main = m.ports(aggs["AGG_ORDERS_OUT"])
        self.assertEqual(main["GROUP_KEY_NS1"].get("EXPRESSIONTYPE"), "GROUPBY")
        self.assertIsNone(main["ORDER_STATUS"].get("EXPRESSIONTYPE"))           # carried, not grouped
        dedupe = m.ports(aggs["AGG_ORDERS_OUT_DISTINCT"])
        self.assertEqual([n for n, f in dedupe.items() if f.get("EXPRESSIONTYPE") == "GROUPBY"],
                         ["GROUP_KEY_NS1", "ORDER_ID"])
        self.assertEqual(m.ports(aggs["AGG_ORDERS_OUT_DISTINCT_RESULT"])["DISTINCT_COUNT"].get("EXPRESSION"),
                         "COUNT(ORDER_ID)")
        joiner = m.one("Joiner")
        self.assertEqual((m.attr(joiner, "Sorted Input"), m.attr(joiner, "Join Type"), m.attr(joiner, "Join Condition")),
                         ("YES", "Master Outer Join", "GROUP_KEY_NS11 = GROUP_KEY_NS1"))

    def test_outputs_reach_the_target(self):
        m = build(self.SQL)
        fed = {to for _, _, to in m.connectors_to("ORDERS_OUT")}
        self.assertEqual(fed, {"ORDER_STATUS", "CNT", "RN", "TOTAL"})

    def test_validator_rejects_an_unsorted_branch_join(self):
        m = build(self.SQL)
        broken = m.xml.replace('<TABLEATTRIBUTE NAME="Sorted Input" VALUE="YES"/>',
                               '<TABLEATTRIBUTE NAME="Sorted Input" VALUE="NO"/>')
        problems = validate_mapping_xml(broken, REGISTRY)
        self.assertTrue(any("same pipeline" in p for p in problems), problems)

    def test_several_distinct_arguments_and_expressions(self):
        m = build("SELECT o.ORDER_DATE, SUM(o.ORDER_AMOUNT) / COUNT(DISTINCT o.ORDER_ID) AS TOTAL, "
                  "AVG(DISTINCT o.ORDER_AMOUNT) AS PREV_AMOUNT, SUM(DISTINCT o.ORDER_AMOUNT) AS ORDER_AMOUNT "
                  "FROM STG_ORDERS o GROUP BY o.ORDER_DATE HAVING COUNT(DISTINCT o.ORDER_ID) > 1")
        self.assertEqual(len(m.transformations("Joiner")), 2)       # one branch per distinct argument
        self.assertEqual(len(m.transformations("Sorter")), 2)       # the second branch re-sorts
        self.assertEqual(len(m.transformations("Source Qualifier")), 1)
        result_ports = [m.ports(t) for t in m.transformations("Aggregator") if "DISTINCT_RESULT" in t.get("NAME")]
        expressions = sorted(f.get("EXPRESSION") for ports in result_ports for f in ports.values()
                             if f.get("PORTTYPE") == "OUTPUT")
        self.assertEqual(expressions, ["AVG(ORDER_AMOUNT)", "COUNT(ORDER_ID)", "SUM(ORDER_AMOUNT)"])
        self.assertIn("AGG1 / DISTINCT_COUNT", m.expressions())       # combined after the joins
        self.assertEqual(m.attr(m.one("Filter"), "Filter Condition"), "DISTINCT_COUNT > 1")

    def test_no_group_by_joins_on_a_constant(self):
        m = build("SELECT COUNT(DISTINCT o.ORDER_ID) AS CNT, COUNT(*) AS RN FROM STG_ORDERS o")
        joiner = m.one("Joiner")
        self.assertEqual(m.attr(joiner, "Join Condition"), "JOIN_KEY1 = JOIN_KEY")
        self.assertEqual(m.attr(m.one("Sorter"), "Null Treated Low"), "YES")

    def test_filter_clause_and_count_of_filtered_out_groups(self):
        m = build("SELECT p.ORDER_STATUS, COUNT(DISTINCT p.ORDER_ID) FILTER (WHERE p.ORDER_ID > 10) AS CNT "
                  "FROM STG_PRINTS p GROUP BY p.ORDER_STATUS")
        self.assertEqual(m.attr(m.one("Filter"), "Filter Condition"), "ORDER_ID > 10")
        self.assertIn("IIF(ISNULL(DISTINCT_COUNT), 0, DISTINCT_COUNT)", m.expressions())

    def test_expression_argument_and_group_key(self):
        m = build("SELECT YEAR(o.ORDER_DATE) AS RN, COUNT(DISTINCT UPPER(CAST(o.ORDER_ID AS VARCHAR(20)))) AS CNT "
                  "FROM STG_ORDERS o GROUP BY YEAR(o.ORDER_DATE)")
        self.assertIn("UPPER(TO_CHAR(ORDER_ID))", m.expressions())
        self.assertIn("IIF(ISNULL(GROUP_KEY1), '~', '#' || TO_CHAR(GROUP_KEY1))", m.expressions())

    def test_min_max_distinct_need_no_branch(self):
        m = build("SELECT MAX(DISTINCT o.ORDER_AMOUNT) AS TOTAL FROM STG_ORDERS o")
        self.assertEqual(m.transformations("Joiner"), [])
        self.assertIn("MAX(ORDER_AMOUNT)", m.expressions())

    def test_ungrouped_column_is_still_rejected(self):
        with self.assertRaises(InvalidSqlError):
            build("SELECT o.ORDER_ID, o.ORDER_DATE, COUNT(DISTINCT o.ORDER_AMOUNT) AS CNT "
                  "FROM STG_ORDERS o GROUP BY o.ORDER_ID")


class Clauses(unittest.TestCase):
    def test_order_by_limit_offset(self):
        m = build("SELECT o.ORDER_ID FROM STG_ORDERS o ORDER BY o.ORDER_AMOUNT DESC LIMIT 3 OFFSET 2")
        sorter = m.ports(m.one("Sorter"))
        self.assertEqual(sorter["SORT_KEY1"].get("SORTDIRECTION"), "DESCENDING")
        self.assertEqual(m.attr(m.one("Filter"), "Filter Condition"), "ROW_NUMBER > 2 AND ROW_NUMBER <= 5")

    def test_tsql_top(self):
        m = build("SELECT TOP 5 o.ORDER_ID FROM STG_ORDERS o ORDER BY o.ORDER_ID", dialect="tsql")
        self.assertEqual(m.attr(m.one("Filter"), "Filter Condition"), "ROW_NUMBER <= 5")
        self.assertEqual(m.attr(m.one("Sorter"), "Null Treated Low"), "YES")

    def test_cte_chain(self):
        m = build("WITH x AS (SELECT a.ORDER_ID FROM STG_ORDERS a WHERE a.ORDER_AMOUNT > 1), "
                  "y AS (SELECT x.ORDER_ID FROM x) SELECT y.ORDER_ID FROM y")
        sq = m.one("Source Qualifier")
        self.assertEqual(m.attr(sq, "Source Filter"), "ORDER_AMOUNT > 1")

    def test_derived_table_filter_compares_dates(self):
        m = build("SELECT d.ORDER_DATE FROM (SELECT o.ORDER_DATE, o.ORDER_AMOUNT + 1 AS X FROM STG_ORDERS o) d "
                  "WHERE d.ORDER_DATE >= '2026-01-31' AND d.X > 3")
        self.assertEqual(m.attr(m.one("Filter"), "Filter Condition"),
                         "ORDER_DATE >= TO_DATE('2026-01-31', 'YYYY-MM-DD') AND X > 3")

    def test_window_functions(self):
        m = build("SELECT o.ORDER_ID, ROW_NUMBER() OVER (PARTITION BY o.ORDER_DATE ORDER BY o.ORDER_AMOUNT) AS RN, "
                  "LAG(o.ORDER_AMOUNT) OVER (PARTITION BY o.ORDER_DATE ORDER BY o.ORDER_AMOUNT) AS PREV_AMOUNT "
                  "FROM STG_ORDERS o")
        sorter = m.ports(m.one("Sorter"))
        self.assertEqual([n for n, f in sorter.items() if f.get("ISSORTKEY") == "YES"], ["ORDER_DATE", "ORDER_AMOUNT"])
        window = next(t for t in m.transformations("Expression") if t.get("NAME").endswith("WINDOW"))
        types = {f.get("NAME"): f.get("PORTTYPE") for f in window.findall("TRANSFORMFIELD")}
        self.assertEqual(types["v_ROW_NUMBER"], "LOCAL VARIABLE")

    def test_unsupported_window_function(self):
        with self.assertRaises(UnsupportedSqlError):
            build("SELECT SUM(o.ORDER_AMOUNT) OVER (PARTITION BY o.ORDER_ID ORDER BY o.ORDER_DATE "
                  "ROWS BETWEEN CURRENT ROW AND 2 FOLLOWING) AS TOTAL FROM STG_ORDERS o")


class WindowAggregates(unittest.TestCase):
    """Aggregate functions with OVER (...): whole partitions, running totals
    (RANGE and ROWS frames) and ROWS n PRECEDING frames."""

    @staticmethod
    def variables(m: Mapping, name: str) -> list[tuple[str, str]]:
        t = next(t for t in m.transformations() if t.get("NAME") == name)
        return [(f.get("NAME"), f.get("EXPRESSION")) for f in t.findall("TRANSFORMFIELD")
                if f.get("PORTTYPE") == "LOCAL VARIABLE"]

    def test_whole_partition_aggregate_joins_back_on_partition_number(self):
        m = build("SELECT o.ORDER_ID, SUM(o.ORDER_AMOUNT) OVER (PARTITION BY o.ORDER_DATE) AS TOTAL FROM STG_ORDERS o")
        self.assertEqual(len(m.transformations("Source Qualifier")), 1)          # read once
        self.assertEqual([n for n, f in m.ports(m.one("Sorter")).items() if f.get("ISSORTKEY") == "YES"],
                         ["ORDER_DATE"])
        self.assertIn(("v_PARTITION_SEQ", "IIF(v_NEW_GROUP = 1, v_PARTITION_SEQ + 1, v_PARTITION_SEQ)"),
                      self.variables(m, "EXP_ORDERS_OUT_WINDOW"))
        agg = m.one("Aggregator")
        self.assertEqual(m.attr(agg, "Sorted Input"), "YES")
        self.assertEqual(m.ports(agg)["PARTITION_SEQ"].get("EXPRESSIONTYPE"), "GROUPBY")
        self.assertEqual(m.ports(agg)["SUM_OVER_PARTITION"].get("EXPRESSION"), "SUM(ORDER_AMOUNT)")
        joiner = m.one("Joiner")
        self.assertEqual((m.attr(joiner, "Sorted Input"), m.attr(joiner, "Join Type"), m.attr(joiner, "Join Condition")),
                         ("YES", "Master Outer Join", "PARTITION_SEQ1 = PARTITION_SEQ"))

    def test_null_partition_keys_form_one_partition(self):
        m = build("SELECT o.ORDER_ID, COUNT(*) OVER (PARTITION BY o.ORDER_DATE) AS CNT FROM STG_ORDERS o")
        new_group = dict(self.variables(m, "EXP_ORDERS_OUT_WINDOW"))["v_NEW_GROUP"]
        self.assertIn("IIF(ISNULL(ORDER_DATE), v_PREV_ORDER_DATE_NULL = 1", new_group)
        self.assertEqual(m.ports(m.one("Aggregator"))["COUNT_OVER_PARTITION"].get("EXPRESSION"), "COUNT(*)")

    def test_share_of_partition_total(self):
        m = build("SELECT o.ORDER_ID, o.ORDER_AMOUNT / SUM(o.ORDER_AMOUNT) OVER (PARTITION BY o.ORDER_DATE) AS TOTAL "
                  "FROM STG_ORDERS o")
        self.assertIn("ORDER_AMOUNT / SUM_OVER_PARTITION", m.expressions())

    def test_empty_over_and_filter_clause(self):
        m = build("SELECT o.ORDER_ID, SUM(o.ORDER_AMOUNT) FILTER (WHERE o.ORDER_AMOUNT > 1) OVER () AS TOTAL "
                  "FROM STG_ORDERS o")
        self.assertEqual(m.transformations("Sorter"), [])                       # one partition: no sort needed
        self.assertIn("SUM(ORDER_AMOUNT, ORDER_AMOUNT > 1)", m.expressions())

    def test_default_frame_gives_peers_the_same_running_total(self):
        m = build("SELECT o.ORDER_ID, SUM(o.ORDER_AMOUNT) OVER (PARTITION BY o.ORDER_DATE ORDER BY o.ORDER_ID) AS TOTAL "
                  "FROM STG_ORDERS o")
        self.assertIn(("v_PEER_SEQ", "IIF(v_TIE = 0, v_PEER_SEQ + 1, v_PEER_SEQ)"),
                      self.variables(m, "EXP_ORDERS_OUT_WINDOW"))
        peers = m.ports(next(t for t in m.transformations("Aggregator") if t.get("NAME").endswith("PEERS")))
        self.assertEqual(peers["PEER_SEQ"].get("EXPRESSIONTYPE"), "GROUPBY")
        self.assertEqual(peers["PEER_SUM_ORDER_AMOUNT"].get("EXPRESSION"), "SUM(ORDER_AMOUNT)")
        running = dict(self.variables(m, "EXP_ORDERS_OUT_WINDOW_RUNNING"))
        self.assertEqual(running["v_NEW_PARTITION"], "IIF(PARTITION_SEQ = v_LAST_PARTITION, 0, 1)")
        self.assertEqual(running["v_RUN_SUM"], "IIF(v_NEW_PARTITION = 1, IIF(ISNULL(PEER_SUM_ORDER_AMOUNT), 0, "
                         "PEER_SUM_ORDER_AMOUNT), v_RUN_SUM + IIF(ISNULL(PEER_SUM_ORDER_AMOUNT), 0, PEER_SUM_ORDER_AMOUNT))")
        self.assertEqual(m.attr(m.one("Joiner"), "Join Condition"), "PEER_SEQ1 = PEER_SEQ")

    def test_rows_frame_runs_row_by_row(self):
        m = build("SELECT o.ORDER_ID, AVG(o.ORDER_AMOUNT) OVER (PARTITION BY o.ORDER_DATE ORDER BY o.ORDER_ID "
                  "ROWS BETWEEN UNBOUNDED PRECEDING AND CURRENT ROW) AS TOTAL FROM STG_ORDERS o")
        self.assertEqual(m.transformations("Joiner"), [])
        self.assertEqual(m.transformations("Aggregator"), [])
        variables = dict(self.variables(m, "EXP_ORDERS_OUT_WINDOW"))
        self.assertEqual(variables["v_RUN_COUNT"],
                         "IIF(v_NEW_GROUP = 1, IIF(ISNULL(ORDER_AMOUNT), 0, 1), v_RUN_COUNT + IIF(ISNULL(ORDER_AMOUNT), 0, 1))")
        self.assertIn("IIF(v_RUN_COUNT = 0, NULL, v_RUN_SUM / v_RUN_COUNT)", m.expressions())

    def test_running_min_and_max_skip_nulls(self):
        m = build("SELECT o.ORDER_ID, MIN(o.ORDER_AMOUNT) OVER (ORDER BY o.ORDER_ID ROWS UNBOUNDED PRECEDING) AS TOTAL, "
                  "MAX(o.ORDER_AMOUNT) OVER (ORDER BY o.ORDER_ID) AS PREV_AMOUNT FROM STG_ORDERS o")
        rows = self.variables(m, "EXP_ORDERS_OUT_WINDOW")
        names = [n for n, _ in rows]
        self.assertLess(names.index("v_RUN_MIN"), names.index("v_RUN_MIN_SEEN"))   # reads the previous flag
        self.assertIn("IIF(v_RUN_MIN_SEEN = 0, NULL, v_RUN_MIN)", m.expressions())
        self.assertIn("IIF(v_RUN_MAX_SEEN = 0, NULL, v_RUN_MAX)", m.expressions())

    def test_rows_preceding_frame_keeps_previous_values(self):
        m = build("SELECT o.ORDER_ID, SUM(o.ORDER_AMOUNT) OVER (PARTITION BY o.ORDER_DATE ORDER BY o.ORDER_ID "
                  "ROWS BETWEEN 2 PRECEDING AND CURRENT ROW) AS TOTAL, COUNT(*) OVER (PARTITION BY o.ORDER_DATE "
                  "ORDER BY o.ORDER_ID ROWS 2 PRECEDING) AS CNT FROM STG_ORDERS o")
        variables = self.variables(m, "EXP_ORDERS_OUT_WINDOW")
        values = dict(variables)
        self.assertEqual(values["v_WIN_SUM"], "IIF(ISNULL(ORDER_AMOUNT), 0, ORDER_AMOUNT) + "
                         "IIF(v_ROW_NUMBER > 1, v_WIN_ORDER_AMOUNT_1, 0) + IIF(v_ROW_NUMBER > 2, v_WIN_ORDER_AMOUNT_2, 0)")
        names = [n for n, _ in variables]
        # shift from the oldest register down, after the sum has read them
        self.assertLess(names.index("v_WIN_SUM"), names.index("v_WIN_ORDER_AMOUNT_2"))
        self.assertLess(names.index("v_WIN_ORDER_AMOUNT_2"), names.index("v_WIN_ORDER_AMOUNT_1"))
        self.assertEqual(values["v_WIN_ORDER_AMOUNT_2"], "v_WIN_ORDER_AMOUNT_1")
        self.assertIn("IIF(v_ROW_NUMBER > 2, 3, v_ROW_NUMBER)", m.expressions())

    def test_window_over_aggregated_rows(self):
        m = build("SELECT o.ORDER_DATE, SUM(o.ORDER_AMOUNT) AS TOTAL, "
                  "SUM(SUM(o.ORDER_AMOUNT)) OVER () AS ORDER_AMOUNT FROM STG_ORDERS o GROUP BY o.ORDER_DATE")
        window_agg = next(t for t in m.transformations("Aggregator") if t.get("NAME").endswith("WINDOW"))
        self.assertEqual(m.ports(window_agg)["SUM_OVER_PARTITION"].get("EXPRESSION"), "SUM(TOTAL)")

    def test_shares_the_sort_with_ranking_functions(self):
        m = build("SELECT o.ORDER_ID, RANK() OVER (PARTITION BY o.ORDER_DATE ORDER BY o.ORDER_ID) AS RN, "
                  "COUNT(o.ORDER_ID) OVER (PARTITION BY o.ORDER_DATE ORDER BY o.ORDER_ID) AS CNT, "
                  "MAX(o.ORDER_AMOUNT) OVER (PARTITION BY o.ORDER_DATE ORDER BY o.ORDER_ID "
                  "RANGE BETWEEN UNBOUNDED PRECEDING AND UNBOUNDED FOLLOWING) AS TOTAL FROM STG_ORDERS o")
        self.assertEqual(len(m.transformations("Sorter")), 1)
        self.assertEqual(len(m.transformations("Joiner")), 2)    # whole partition + peers

    def test_unsupported_window_aggregates(self):
        frame = "OVER (PARTITION BY o.ORDER_DATE ORDER BY o.ORDER_ID {})"
        cases = [
            "SUM(o.ORDER_AMOUNT) " + frame.format("ROWS BETWEEN 1 PRECEDING AND 1 FOLLOWING"),
            "SUM(o.ORDER_AMOUNT) " + frame.format("RANGE BETWEEN 5 PRECEDING AND CURRENT ROW"),
            "SUM(o.ORDER_AMOUNT) " + frame.format("ROWS BETWEEN 101 PRECEDING AND CURRENT ROW"),
            "MIN(o.ORDER_AMOUNT) " + frame.format("ROWS BETWEEN 2 PRECEDING AND CURRENT ROW"),
            "MEDIAN(o.ORDER_AMOUNT) " + frame.format(""),
            "SUM(o.ORDER_AMOUNT) FILTER (WHERE o.ORDER_AMOUNT > 1) " + frame.format(""),
            "COUNT(DISTINCT o.ORDER_AMOUNT) OVER (PARTITION BY o.ORDER_DATE)",
        ]
        for window in cases:
            with self.subTest(window=window), self.assertRaises(UnsupportedSqlError):
                build(f"SELECT o.ORDER_ID, {window} AS TOTAL FROM STG_ORDERS o")


class SetOperations(unittest.TestCase):
    def test_union_all(self):
        m = build("SELECT a.ORDER_ID FROM STG_ORDERS a UNION ALL SELECT b.ORDER_ID FROM STG_PRINTS b "
                  "UNION ALL SELECT c.ORDER_ID FROM STG_ORDERS c")
        union = m.one("Custom Transformation")
        self.assertEqual(union.get("TEMPLATENAME"), "Union Transformation")
        self.assertEqual(len(union.findall("GROUP")), 4)
        self.assertEqual(m.transformations("Aggregator"), [])

    def test_union_is_distinct(self):
        m = build("SELECT a.ORDER_ID FROM STG_ORDERS a UNION SELECT b.ORDER_ID FROM STG_PRINTS b")
        self.assertEqual(len(m.transformations("Aggregator")), 1)

    def test_intersect_and_except(self):
        m = build("SELECT a.ORDER_ID FROM STG_ORDERS a INTERSECT SELECT b.ORDER_ID FROM STG_PRINTS b")
        self.assertEqual(m.attr(m.one("Joiner"), "Join Type"), "Normal Join")
        m = build("SELECT a.ORDER_ID FROM STG_ORDERS a EXCEPT SELECT b.ORDER_ID FROM STG_PRINTS b")
        self.assertEqual(m.attr(m.one("Joiner"), "Join Type"), "Master Outer Join")
        self.assertEqual(m.attr(m.one("Filter"), "Filter Condition"), "ISNULL(MATCHED)")


class Expressions(unittest.TestCase):
    def test_functions_keep_all_arguments(self):
        m = build("SELECT o.ORDER_ID, COALESCE(o.ORDER_AMOUNT, 0) AS ORDER_AMOUNT, "
                  "SUBSTRING(CAST(o.ORDER_ID AS VARCHAR(20)), 1, 3) || 'x' AS LABEL FROM STG_ORDERS o")
        self.assertIn("IIF(ISNULL(ORDER_AMOUNT_IN), 0, ORDER_AMOUNT_IN)", m.expressions())
        # standard SQL: a NULL operand makes || return NULL (Informatica's || would skip it)
        self.assertIn("IIF(ISNULL(SUBSTR(TO_CHAR(ORDER_ID), 1, 3)), NULL, SUBSTR(TO_CHAR(ORDER_ID), 1, 3) || 'x')",
                      m.expressions())

    def test_predicates_in_filter(self):
        m = build("SELECT d.LABEL FROM (SELECT o.ORDER_ID, CAST(o.ORDER_ID AS VARCHAR(20)) AS LABEL FROM STG_ORDERS o) d "
                  "WHERE d.ORDER_ID IN (1, 2) AND d.LABEL LIKE '1_%' AND d.LABEL <> 'it''s'")
        self.assertEqual(m.attr(m.one("Filter"), "Filter Condition"),
                         "IN(ORDER_ID, 1, 2) AND REG_MATCH(LABEL, '(?s)1..*') AND LABEL <> 'it' || CHR(39) || 's'")

    def test_tsql_date_functions(self):
        m = build("SELECT DATEDIFF(day, o.ORDER_DATE, GETDATE()) AS CNT, DATEADD(month, 1, o.ORDER_DATE) AS ORDER_DATE "
                  "FROM STG_ORDERS o", dialect="tsql")
        # DATEDIFF counts day boundaries crossed, not elapsed (fractional) days
        self.assertIn("TO_BIGINT(DATE_DIFF(TRUNC(SESSSTARTTIME, 'DD'), TRUNC(ORDER_DATE_IN, 'DD'), 'DD'))", m.expressions())
        self.assertIn("ADD_TO_DATE(ORDER_DATE_IN, 'MM', 1)", m.expressions())

    def test_unknown_function_is_rejected(self):
        with self.assertRaises(UnsupportedSqlError):
            build("SELECT SOME_UDF(o.ORDER_ID) AS LABEL FROM STG_ORDERS o")


class Dialects(unittest.TestCase):
    def test_upper_case_normalizing_dialects(self):
        for dialect in ("oracle", "snowflake", "postgres", "tsql"):
            with self.subTest(dialect=dialect):
                m = build("SELECT o.ORDER_ID, p.ORDER_STATUS FROM STG_ORDERS o JOIN STG_PRINTS p "
                          "ON o.ORDER_ID = p.ORDER_ID WHERE o.ORDER_AMOUNT > 0", dialect=dialect)
                self.assertEqual(m.attr(m.transformations("Source Qualifier")[0], "Source Filter"),
                                 "ORDER_AMOUNT > 0")
                self.assertEqual(len(m.transformations("Joiner")), 1)

    def test_integer_division_and_average(self):
        m = build("SELECT o.ORDER_ID / 2 AS CNT, AVG(o.ORDER_ID) AS TOTAL FROM STG_ORDERS o GROUP BY o.ORDER_ID",
                  dialect="tsql")
        self.assertIn("TRUNC(ORDER_ID / 2)", m.expressions())
        self.assertIn("TRUNC(AVG(ORDER_ID))", m.expressions())
        m = build("SELECT o.ORDER_ID / 2 AS TOTAL FROM STG_ORDERS o", dialect="oracle")
        self.assertIn("ORDER_ID / 2", m.expressions())

    def test_running_integer_average_truncates(self):
        m = build("SELECT o.ORDER_ID, AVG(o.ORDER_ID) OVER (ORDER BY o.ORDER_DATE ROWS UNBOUNDED PRECEDING) AS CNT "
                  "FROM STG_ORDERS o", dialect="tsql")
        self.assertIn("IIF(v_RUN_COUNT = 0, NULL, TRUNC(v_RUN_SUM / v_RUN_COUNT))", m.expressions())

    def test_cast_to_integer_rounds_or_truncates(self):
        sql = "SELECT CAST(o.ORDER_AMOUNT AS INT) AS CNT FROM STG_ORDERS o"
        self.assertIn("TO_INTEGER(ORDER_AMOUNT, TRUE)", build(sql, dialect="tsql").expressions())
        self.assertIn("TO_INTEGER(ORDER_AMOUNT)", build(sql, dialect="oracle").expressions())

    def test_string_plus_concatenates_in_tsql(self):
        m = build("SELECT p.ORDER_STATUS + 'x' AS LABEL FROM STG_PRINTS p", dialect="tsql")
        self.assertIn("IIF(ISNULL(ORDER_STATUS), NULL, ORDER_STATUS || 'x')", m.expressions())
        with self.assertRaises(UnsupportedSqlError):
            build("SELECT p.ORDER_STATUS + p.ORDER_ID AS LABEL FROM STG_PRINTS p", dialect="tsql")

    def test_concatenation_nulls(self):
        sql = "SELECT CONCAT(p.ORDER_STATUS, 'x') AS LABEL FROM STG_PRINTS p"
        self.assertIn("IIF(ISNULL(ORDER_STATUS), '', ORDER_STATUS) || 'x'", build(sql, dialect="tsql").expressions())
        self.assertIn("ORDER_STATUS || 'x'", build("SELECT p.ORDER_STATUS || 'x' AS LABEL FROM STG_PRINTS p",
                                                   dialect="oracle").expressions())
        m = build("SELECT CONCAT_WS('-', p.ORDER_STATUS, 'x') AS LABEL FROM STG_PRINTS p", dialect="tsql")
        self.assertIn("SUBSTR(IIF(ISNULL(ORDER_STATUS), '', '-' || ORDER_STATUS) || '-' || 'x', 2)",
                      m.expressions())

    def test_tsql_like_character_classes(self):
        m = build("SELECT d.LABEL FROM (SELECT CAST(o.ORDER_ID AS VARCHAR(20)) AS LABEL FROM STG_ORDERS o) d "
                  "WHERE d.LABEL LIKE '[1-3^]%' AND d.LABEL LIKE '[^a]_'", dialect="tsql")
        self.assertEqual(m.attr(m.one("Filter"), "Filter Condition"),
                         r"REG_MATCH(LABEL, '(?s)[1-3\^].*') AND REG_MATCH(LABEL, '(?s)[^a].')")

    def test_datediff_counts_boundaries(self):
        m = build("SELECT DATEDIFF(month, o.ORDER_DATE, '2026-03-01') AS CNT, "
                  "DATEDIFF(second, o.ORDER_DATE, o.ORDER_DATE) AS TOTAL FROM STG_ORDERS o", dialect="tsql")
        self.assertIn("((GET_DATE_PART(TO_DATE('2026-03-01', 'YYYY-MM-DD'), 'YYYY') - GET_DATE_PART(ORDER_DATE, "
                      "'YYYY')) * 12 + GET_DATE_PART(TO_DATE('2026-03-01', 'YYYY-MM-DD'), 'MM') - "
                      "GET_DATE_PART(ORDER_DATE, 'MM'))", m.expressions())
        self.assertIn("TO_BIGINT(DATE_DIFF(TRUNC(ORDER_DATE, 'MI'), TRUNC(ORDER_DATE, 'MI'), 'SS') + "
                      "GET_DATE_PART(ORDER_DATE, 'SS') - GET_DATE_PART(ORDER_DATE, 'SS'))", m.expressions())

    def test_informatica_functions_have_their_result_types(self):
        m = build("SELECT d.ORDER_ID FROM (SELECT o.ORDER_ID, CAST(o.ORDER_ID AS VARCHAR(4)) AS Y FROM STG_ORDERS o) d "
                  "WHERE TO_DATE(d.Y, 'YYYY') > '2020-01-01'")
        self.assertEqual(m.attr(m.one("Filter"), "Filter Condition"),
                         "TO_DATE(Y, 'YYYY') > TO_DATE('2020-01-01', 'YYYY-MM-DD')")

    def test_conversions_that_would_be_guesses_are_rejected(self):
        cases = [
            "SELECT TRY_CAST(p.ORDER_STATUS AS INT) AS CNT FROM STG_PRINTS p",
            "SELECT CAST(p.ORDER_STATUS AS DATE) AS ORDER_DATE FROM STG_PRINTS p",
            "SELECT DATEDIFF(day, p.ORDER_STATUS, GETDATE()) AS CNT FROM STG_PRINTS p",
            "SELECT o.ORDER_ID FROM STG_ORDERS o UNION ALL SELECT p.ORDER_STATUS FROM STG_PRINTS p",
            "SELECT COALESCE(p.ORDER_STATUS, p.ORDER_ID) AS LABEL FROM STG_PRINTS p",
        ]
        for sql in cases:
            with self.subTest(sql=sql), self.assertRaises(UnsupportedSqlError):
                build(sql, dialect="tsql")

    def test_half_even_float_cast_is_rejected(self):
        with self.assertRaises(UnsupportedSqlError):
            build("SELECT CAST(p.MIN_UNIT_AREA AS INT) AS total_units FROM dm_property p",
                  target="PROPERTY_ANALYTICS", dialect="postgres")


class TsqlFunctions(unittest.TestCase):
    def expression(self, select: str, target_column: str) -> str:
        m = build(f"SELECT {select} AS {target_column} FROM STG_ORDERS o", dialect="tsql")
        return m.expressions()[-1]

    def test_concat_converts_integers_to_text(self):
        self.assertEqual(self.expression("CONCAT('#', o.ORDER_ID)", "LABEL"),
                         "'#' || IIF(ISNULL(ORDER_ID), '', TO_CHAR(ORDER_ID))")
        self.assertEqual(self.expression("CONCAT('#', 7)", "LABEL"), "'#' || '7'")

    def test_concat_of_decimals_and_dates_is_rejected(self):
        for item in ("o.ORDER_AMOUNT", "o.ORDER_DATE"):
            with self.subTest(item=item), self.assertRaises(UnsupportedSqlError):
                self.expression(f"CONCAT('#', {item})", "LABEL")

    def test_convert_without_style_is_a_cast(self):
        self.assertEqual(self.expression("CONVERT(DATE, o.ORDER_DATE)", "ORDER_DATE"), "TRUNC(ORDER_DATE_IN)")
        self.assertEqual(self.expression("CONVERT(INT, o.ORDER_AMOUNT)", "CNT"), "TO_INTEGER(ORDER_AMOUNT, TRUE)")
        self.assertEqual(self.expression("TRY_CONVERT(INT, o.ORDER_AMOUNT)", "CNT"), "TO_INTEGER(ORDER_AMOUNT, TRUE)")

    def test_convert_date_to_text_with_style(self):
        self.assertEqual(self.expression("CONVERT(VARCHAR(8), o.ORDER_DATE, 112)", "LABEL"),
                         "TO_CHAR(ORDER_DATE, 'YYYYMMDD')")
        self.assertEqual(self.expression("CONVERT(VARCHAR(10), o.ORDER_DATE, 120)", "LABEL"),
                         "SUBSTR(TO_CHAR(ORDER_DATE, 'YYYY-MM-DD HH24:MI:SS'), 1, 10)")
        self.assertEqual(self.expression("CONVERT(VARCHAR(10), o.ORDER_DATE, 103)", "LABEL"),
                         "TO_CHAR(ORDER_DATE, 'DD/MM/YYYY')")

    def test_convert_text_to_date_with_style(self):
        m = build("SELECT CONVERT(DATE, p.ORDER_STATUS, 103) AS ORDER_DATE FROM STG_PRINTS p", dialect="tsql")
        self.assertIn("TRUNC(TO_DATE(ORDER_STATUS, 'DD/MM/YYYY'))", m.expressions())
        m = build("SELECT CONVERT(DATETIME, '2026-01-31 10:00:00', 120) AS ORDER_DATE FROM STG_PRINTS p",
                  dialect="tsql")
        self.assertIn("TO_DATE('2026-01-31 10:00:00', 'YYYY-MM-DD HH24:MI:SS')", m.expressions())

    def test_unsupported_conversions(self):
        cases = [
            "SELECT CONVERT(VARCHAR(30), o.ORDER_DATE, 121) AS LABEL FROM STG_ORDERS o",     # precision varies
            "SELECT CONVERT(VARCHAR(30), o.ORDER_AMOUNT, 1) AS LABEL FROM STG_ORDERS o",     # money style
            "SELECT CAST(o.ORDER_DATE AS VARCHAR(30)) AS LABEL FROM STG_ORDERS o",           # 'Jan  1 2026 ...'
            "SELECT CONVERT(DATE, p.ORDER_STATUS) AS ORDER_DATE FROM STG_PRINTS p",          # format unknown
            "SELECT TRY_CONVERT(DATE, p.ORDER_STATUS, 103) AS ORDER_DATE FROM STG_PRINTS p",
        ]
        for sql in cases:
            with self.subTest(sql=sql), self.assertRaises(UnsupportedSqlError):
                build(sql, dialect="tsql")

    def test_week_and_quarter(self):
        self.assertEqual(self.expression("DATEADD(week, 2, o.ORDER_DATE)", "ORDER_DATE"),
                         "ADD_TO_DATE(ORDER_DATE_IN, 'DD', 7 * 2)")
        self.assertEqual(self.expression("DATEADD(qq, -1, o.ORDER_DATE)", "ORDER_DATE"),
                         "ADD_TO_DATE(ORDER_DATE_IN, 'MM', 3 * -1)")
        self.assertEqual(self.expression("DATEPART(quarter, o.ORDER_DATE)", "CNT"),
                         "(TRUNC((GET_DATE_PART(ORDER_DATE, 'MM') - 1) / 3) + 1)")
        self.assertEqual(self.expression("DATEDIFF(quarter, o.ORDER_DATE, '2026-12-31')", "CNT"),
                         "((GET_DATE_PART(TO_DATE('2026-12-31', 'YYYY-MM-DD'), 'YYYY') - GET_DATE_PART(ORDER_DATE, "
                         "'YYYY')) * 4 + TRUNC((GET_DATE_PART(TO_DATE('2026-12-31', 'YYYY-MM-DD'), 'MM') - 1) / 3) - "
                         "TRUNC((GET_DATE_PART(ORDER_DATE, 'MM') - 1) / 3))")
        self.assertEqual(self.expression("DATEDIFF(week, o.ORDER_DATE, GETDATE())", "CNT"),
                         "TO_BIGINT(FLOOR(DATE_DIFF(TRUNC(SESSSTARTTIME, 'DD'), TO_DATE('1900-01-07', 'YYYY-MM-DD'), 'DD') "
                         "/ 7) - FLOOR(DATE_DIFF(TRUNC(ORDER_DATE, 'DD'), TO_DATE('1900-01-07', 'YYYY-MM-DD'), 'DD') "
                         "/ 7))")

    def test_week_boundaries_are_rejected_outside_tsql(self):
        with self.assertRaises(UnsupportedSqlError):
            build("SELECT DATEDIFF(week, o.ORDER_DATE, o.ORDER_DATE) AS CNT FROM STG_ORDERS o", dialect="snowflake")
        with self.assertRaises(UnsupportedSqlError):
            build("SELECT DATEPART(week, o.ORDER_DATE) AS CNT FROM STG_ORDERS o", dialect="tsql")

    def test_eomonth(self):
        self.assertEqual(self.expression("EOMONTH(o.ORDER_DATE)", "ORDER_DATE"), "TRUNC(LAST_DAY(TRUNC(ORDER_DATE_IN)))")
        self.assertEqual(self.expression("EOMONTH(o.ORDER_DATE, 1)", "ORDER_DATE"),
                         "TRUNC(LAST_DAY(ADD_TO_DATE(TRUNC(ORDER_DATE_IN), 'MM', 1)))")

    def test_datefromparts(self):
        self.assertEqual(self.expression("DATEFROMPARTS(2026, 2, 28)", "ORDER_DATE"),
                         "TO_DATE('2026-02-28', 'YYYY-MM-DD')")
        self.assertEqual(self.expression("DATEFROMPARTS(YEAR(o.ORDER_DATE), 1, 1)", "ORDER_DATE"),
                         "IIF(ISNULL(GET_DATE_PART(TRUNC(ORDER_DATE_IN), 'YYYY')), NULL, SET_DATE_PART(SET_DATE_PART("
                         "SET_DATE_PART(TO_DATE('2000-01-01', 'YYYY-MM-DD'), 'YYYY', GET_DATE_PART(TRUNC(ORDER_DATE_IN), "
                         "'YYYY')), 'MM', 1), 'DD', 1))")


class StringComparisons(unittest.TestCase):
    """SQL Server ignores trailing spaces when comparing strings; a *_CI_*
    collation also ignores case.  Everything that compares strings in the
    mapping must do the same."""

    def test_tsql_comparisons_ignore_trailing_spaces(self):
        m = build("SELECT d.LABEL FROM (SELECT p.ORDER_STATUS AS LABEL FROM STG_PRINTS p) d "
                  "WHERE d.LABEL = 'done  ' AND d.LABEL IN ('a', 'b ')", dialect="tsql")
        self.assertEqual(m.attr(m.one("Filter"), "Filter Condition"),
                         "RTRIM(LABEL) = 'done' AND IN(RTRIM(LABEL), 'a', 'b')")

    def test_other_dialects_compare_strings_as_is(self):
        m = build("SELECT d.LABEL FROM (SELECT p.ORDER_STATUS AS LABEL FROM STG_PRINTS p) d "
                  "WHERE d.LABEL = 'done'", dialect="postgres")
        self.assertEqual(m.attr(m.one("Filter"), "Filter Condition"), "LABEL = 'done'")

    def test_case_insensitive_comparisons(self):
        m = build("SELECT d.LABEL FROM (SELECT p.ORDER_STATUS AS LABEL FROM STG_PRINTS p) d "
                  "WHERE d.LABEL = 'Done' AND d.LABEL LIKE 'a%' AND CASE d.LABEL WHEN 'x' THEN 1 END = 1",
                  dialect="tsql", case_insensitive=True)
        self.assertEqual(m.attr(m.one("Filter"), "Filter Condition"),
                         "UPPER(RTRIM(LABEL)) = 'DONE' AND REG_MATCH(LABEL, '(?is)a.*') AND "
                         "DECODE(UPPER(RTRIM(LABEL)), 'X', 1) = 1")

    def test_join_keys_compare_like_the_database(self):
        m = build("SELECT p.ORDER_ID FROM STG_PRINTS p JOIN STG_PRINTS q ON p.ORDER_STATUS = q.ORDER_STATUS",
                  dialect="tsql", case_insensitive=True)
        self.assertIn("UPPER(RTRIM(ORDER_STATUS))", m.expressions())
        self.assertEqual(m.attr(m.one("Joiner"), "Case Sensitive String Comparison"), "NO")

    def test_group_by_string_groups_on_its_key_and_keeps_a_value(self):
        m = build("SELECT p.ORDER_STATUS, COUNT(*) AS CNT FROM STG_PRINTS p GROUP BY p.ORDER_STATUS",
                  dialect="tsql", case_insensitive=True)
        agg = m.ports(m.one("Aggregator"))
        self.assertEqual(agg["KEY_ORDER_STATUS"].get("EXPRESSIONTYPE"), "GROUPBY")
        self.assertNotEqual(agg["ORDER_STATUS"].get("EXPRESSIONTYPE"), "GROUPBY")
        self.assertIn("UPPER(RTRIM(ORDER_STATUS))", m.expressions())

    def test_distinct_and_count_distinct_use_keys(self):
        m = build("SELECT DISTINCT d.LABEL FROM (SELECT p.ORDER_STATUS AS LABEL FROM STG_PRINTS p) d",
                  dialect="tsql")
        agg = m.ports(m.one("Aggregator"))
        self.assertEqual(agg["KEY_LABEL"].get("EXPRESSIONTYPE"), "GROUPBY")
        self.assertIn("RTRIM(LABEL)", m.expressions())
        m = build("SELECT p.ORDER_ID, COUNT(DISTINCT p.ORDER_STATUS) AS CNT FROM STG_PRINTS p GROUP BY p.ORDER_ID",
                  dialect="tsql", case_insensitive=True)
        self.assertIn("UPPER(RTRIM(ORDER_STATUS))", m.expressions())

    def test_window_partitions_compare_strings_like_the_database(self):
        m = build("SELECT p.ORDER_ID AS ORDER_ID, ROW_NUMBER() OVER (PARTITION BY p.ORDER_STATUS ORDER BY p.ORDER_ID) "
                  "AS RN FROM STG_PRINTS p", dialect="tsql", case_insensitive=True)
        self.assertTrue(any("UPPER(RTRIM(ORDER_STATUS)) = UPPER(RTRIM(v_PREV_ORDER_STATUS))" in e
                            for e in m.expressions()))
        self.assertEqual(m.attr(m.one("Sorter"), "Case Sensitive"), "NO")

    def test_string_ordering_under_case_insensitive_collation_is_rejected(self):
        for sql in ("SELECT MAX(p.ORDER_STATUS) AS LABEL FROM STG_PRINTS p",
                    "SELECT GREATEST(p.ORDER_STATUS, 'a') AS LABEL FROM STG_PRINTS p"):
            with self.subTest(sql=sql), self.assertRaises(UnsupportedSqlError):
                build(sql, dialect="tsql", case_insensitive=True)

    def test_case_when_null_never_matches(self):
        m = build("SELECT CASE p.ORDER_STATUS WHEN NULL THEN 'n' WHEN 'a' THEN 'x' END AS LABEL FROM STG_PRINTS p")
        self.assertIn("DECODE(ORDER_STATUS, 'a', 'x')", m.expressions())


class SessionSemantics(unittest.TestCase):
    def test_current_time_is_fixed_for_the_run(self):
        m = build("SELECT CURRENT_TIMESTAMP AS ORDER_DATE, o.ORDER_ID FROM STG_ORDERS o")
        self.assertIn("SESSSTARTTIME", m.expressions())

    def test_scalar_count_is_zero_without_rows(self):
        m = build("SELECT COUNT(*) AS CNT FROM STG_ORDERS o")
        self.assertIn("IIF(ISNULL(COUNT(*)), 0, COUNT(*))", m.expressions())
        m = build("SELECT o.ORDER_ID, COUNT(*) AS CNT FROM STG_ORDERS o GROUP BY o.ORDER_ID")
        self.assertIn("COUNT(*)", m.expressions())

    def test_high_precision_warning(self):
        m = build("SELECT SUM(o.ORDER_AMOUNT) AS TOTAL FROM STG_ORDERS o")
        self.assertTrue(any("Enable high precision" in w for w in m.warnings))


class NullOrdering(unittest.TestCase):
    @staticmethod
    def sort_keys(m: Mapping) -> list[tuple[str, str]]:
        return [(f.get("NAME"), f.get("SORTDIRECTION")) for f in m.one("Sorter").findall("TRANSFORMFIELD")
                if f.get("ISSORTKEY") == "YES"]

    def test_mixed_null_placement_gets_explicit_null_keys(self):
        m = build("SELECT o.ORDER_ID, o.ORDER_AMOUNT FROM STG_ORDERS o "
                  "ORDER BY o.ORDER_ID NULLS FIRST, o.ORDER_AMOUNT DESC NULLS FIRST", dialect="postgres")
        self.assertEqual(self.sort_keys(m), [("NULLS_ORDER_ID", "ASCENDING"), ("ORDER_ID", "ASCENDING"),
                                             ("NULLS_ORDER_AMOUNT", "ASCENDING"), ("ORDER_AMOUNT", "DESCENDING")])
        self.assertIn("IIF(ISNULL(ORDER_ID), 0, 1)", m.expressions())
        self.assertFalse([w for w in m.warnings if "NULLS" in w])

    def test_partition_keys_do_not_decide_null_placement(self):
        m = build("SELECT o.ORDER_ID, ROW_NUMBER() OVER (PARTITION BY o.ORDER_AMOUNT ORDER BY o.ORDER_DATE "
                  "NULLS FIRST) AS RN FROM STG_ORDERS o", dialect="postgres")
        self.assertEqual(m.attr(m.one("Sorter"), "Null Treated Low"), "YES")
        self.assertEqual(len(self.sort_keys(m)), 2)


class LagLeadOffsets(unittest.TestCase):
    @staticmethod
    def window_ports(m: Mapping) -> dict[str, str]:
        node = next(t for t in m.transformations("Expression") if t.get("NAME").endswith("_WINDOW"))
        return {f.get("NAME"): f.get("EXPRESSION") for f in node.findall("TRANSFORMFIELD")}

    def test_lag_with_offset_keeps_a_register_chain(self):
        m = build("SELECT o.ORDER_ID, LAG(o.ORDER_AMOUNT, 2, 0) OVER (PARTITION BY o.ORDER_DATE ORDER BY o.ORDER_ID) "
                  "AS PREV_AMOUNT FROM STG_ORDERS o")
        ports = self.window_ports(m)
        names = list(ports)
        # read the oldest register before the chain shifts; the chain shifts oldest first
        self.assertEqual(ports["v_LAG2_ORDER_AMOUNT"], "v_LAG_ORDER_AMOUNT_2")
        self.assertEqual(ports["v_LAG_ORDER_AMOUNT_2"], "v_LAG_ORDER_AMOUNT_1")
        self.assertEqual(ports["v_LAG_ORDER_AMOUNT_1"], "ORDER_AMOUNT")
        self.assertLess(names.index("v_LAG2_ORDER_AMOUNT"), names.index("v_LAG_ORDER_AMOUNT_2"))
        self.assertLess(names.index("v_LAG_ORDER_AMOUNT_2"), names.index("v_LAG_ORDER_AMOUNT_1"))
        self.assertIn("IIF(v_ROW_NUMBER <= 2, 0, IIF(v_LAG2_ORDER_AMOUNT_NULL = 1, NULL, v_LAG2_ORDER_AMOUNT))",
                      ports.values())

    def test_lead_with_offset_reads_the_reversed_order(self):
        m = build("SELECT o.ORDER_ID, LEAD(o.ORDER_AMOUNT, 3) OVER (ORDER BY o.ORDER_ID) AS PREV_AMOUNT "
                  "FROM STG_ORDERS o")
        sorter = m.one("Sorter")
        self.assertEqual(m.ports(sorter)["ORDER_ID"].get("SORTDIRECTION"), "DESCENDING")
        self.assertIn("IIF(v_ROW_NUMBER <= 3, NULL, IIF(v_LAG3_ORDER_AMOUNT_NULL = 1, NULL, v_LAG3_ORDER_AMOUNT))",
                      self.window_ports(m).values())

    def test_offset_zero_is_the_current_value(self):
        m = build("SELECT o.ORDER_ID, LAG(o.ORDER_AMOUNT, 0) OVER (ORDER BY o.ORDER_ID) AS PREV_AMOUNT "
                  "FROM STG_ORDERS o")
        self.assertIn("ORDER_AMOUNT", self.window_ports(m).values())

    def test_unsupported_offsets(self):
        for sql in ("SELECT LAG(o.ORDER_AMOUNT, 101) OVER (ORDER BY o.ORDER_ID) AS PREV_AMOUNT FROM STG_ORDERS o",
                    "SELECT LAG(o.ORDER_AMOUNT, o.ORDER_ID) OVER (ORDER BY o.ORDER_ID) AS PREV_AMOUNT "
                    "FROM STG_ORDERS o"):
            with self.subTest(sql=sql), self.assertRaises(UnsupportedSqlError):
                build(sql)


class CommandLine(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.catalog = ["--sources", os.path.join(FIXTURES, "sources.sql"),
                        "--targets", os.path.join(FIXTURES, "targets.sql")]

    def run_cli(self, cli, argv: list[str]) -> tuple[int, str]:
        err = io.StringIO()
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(err):
            code = cli(argv)
        return code, err.getvalue()

    def generate(self) -> str:
        query = os.path.join(self.dir.name, "q.sql")
        with open(query, "w", encoding="utf-8") as f:
            f.write("SELECT o.ORDER_ID, o.ORDER_AMOUNT FROM STG_ORDERS o")
        output = os.path.join(self.dir.name, "m.xml")
        code, err = self.run_cli(generate_cli, [query, *self.catalog, "--target", "ORDERS_OUT", "--dbd", "DB",
                                                "-o", output])
        self.assertEqual(code, 0, err)
        return output

    def test_generated_mapping_passes_the_validator_cli(self):
        code, err = self.run_cli(validate_cli.main, [self.generate(), *self.catalog])
        self.assertEqual(code, 0, err)

    def test_validator_cli_reports_problems(self):
        path = self.generate()
        with open(path, encoding="utf-8") as f:
            xml = f.read()
        with open(path, "w", encoding="utf-8") as f:
            f.write(xml.replace('TOFIELD="ORDER_AMOUNT"', 'TOFIELD="NO_SUCH_PORT"', 1))
        code, err = self.run_cli(validate_cli.main, [path, *self.catalog])
        self.assertEqual(code, 1)
        self.assertIn("NO_SUCH_PORT", err)


ORACLE_REGISTRY = RegistryProvider(os.path.join(FIXTURES, "oracle_sources.sql"),
                                   os.path.join(FIXTURES, "oracle_targets.sql"), dialect="oracle")


def build_oracle(sql: str, target: str = "ACCOUNT_CHECKS", **kwargs) -> Mapping:
    kwargs.setdefault("dbd_name", "DB_TEST")
    xml, warnings = build_mapping_xml(sql, ORACLE_REGISTRY, target, f"m_{target}", dialect="oracle",
                                      repository="REP_TEST", folder="TEST", writer_options=WRITER, **kwargs)
    ref_format = "Shortcut_to_{name}" if kwargs.get("shared_folder") else "{name}"
    problems = validate_mapping_xml(xml, ORACLE_REGISTRY, ref_format, ref_format, kwargs.get("shared_folder"))
    assert not problems, "\n".join(problems)
    return Mapping(xml, warnings)


class OracleCatalog(unittest.TestCase):
    def test_exported_ddl_is_read(self):
        self.assertEqual(sorted(ORACLE_REGISTRY.sources), ["ACCOUNTS", "BALANCES", "BRANCHES"])
        self.assertEqual(ORACLE_REGISTRY.source("BRANCHES").schema, "OPS")
        accounts = ORACLE_REGISTRY.source("ACCOUNTS")
        self.assertEqual([f.field_name for f in accounts.fields],
                         ["ACCOUNT_ID", "BRANCH_CODE", "PRODUCT_NUM", "BALANCE", "FX_RATE", "DPD_COUNTER",
                          "OPEN_DATE", "VALID_FROM", "NOTE"])
        self.assertFalse(accounts.field("ACCOUNT_ID").nullable)
        self.assertTrue(accounts.field("BALANCE").nullable)

    def test_oracle_number_types(self):
        accounts = ORACLE_REGISTRY.source("ACCOUNTS")
        types = {name: accounts.field(name).infa_type for name in ("PRODUCT_NUM", "BALANCE", "FX_RATE", "DPD_COUNTER")}
        self.assertEqual(types["PRODUCT_NUM"], InfaType("decimal", 10, 0))
        self.assertEqual(types["BALANCE"], InfaType("decimal", 18, 2))
        self.assertEqual(types["FX_RATE"], InfaType("double", 15, 0))       # NUMBER: any scale, never decimal(18,0)
        self.assertEqual(types["DPD_COUNTER"], InfaType("decimal", 38, 0))  # NUMBER(*,0)

    def test_unsized_number_keeps_fractions_in_the_mapping(self):
        m = build_oracle("SELECT b.AMOUNT * a.FX_RATE AS CONVERTED FROM DEV.ACCOUNTS a "
                         "JOIN DEV.BALANCES b ON a.ACCOUNT_ID = b.ACCOUNT_ID")
        sq = next(t for t in m.transformations("Source Qualifier") if t.get("NAME") == "SQ_ACCOUNTS")
        self.assertEqual(m.ports(sq)["FX_RATE"].get("DATATYPE"), "double")

    def test_other_statements_are_still_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "bad.sql")
            with open(path, "w", encoding="utf-8") as f:
                f.write("CREATE TABLE T (A NUMBER);\nSELECT 1 FROM DUAL;\n")
            with self.assertRaises(ValueError):
                RegistryProvider(path, os.path.join(FIXTURES, "oracle_targets.sql"), dialect="oracle")


class OracleConversions(unittest.TestCase):
    def expression(self, select: str, target_column: str = "LABEL") -> str:
        m = build_oracle(f"SELECT {select} AS {target_column} FROM DEV.ACCOUNTS a")
        return m.expressions()[-1]

    def test_to_char_without_format(self):
        self.assertEqual(self.expression("TO_CHAR(a.NOTE)"), "NOTE")
        self.assertEqual(self.expression("TO_CHAR(SUBSTR(TO_CHAR(a.ACCOUNT_ID), 1, 12))"),
                         "SUBSTR(ACCOUNT_ID, 1, 12)")
        self.assertEqual(self.expression("TO_CHAR(a.PRODUCT_NUM)"), "TO_CHAR(PRODUCT_NUM)")

    def test_to_char_that_would_guess_is_rejected(self):
        for item in ("a.BALANCE", "a.FX_RATE", "a.OPEN_DATE", "a.OPEN_DATE, 'YYYY'"):
            with self.subTest(item=item), self.assertRaises(UnsupportedSqlError):
                self.expression(f"TO_CHAR({item})")

    def test_number_compared_with_text_literal(self):
        self.assertEqual(self.expression("CASE WHEN a.PRODUCT_NUM = '11' THEN 'Y' END"),
                         "DECODE(TRUE, PRODUCT_NUM = 11, 'Y')")
        self.assertEqual(self.expression("CASE WHEN ROUND(a.BALANCE) <> ' 0 ' THEN 'Y' END"),
                         "DECODE(TRUE, ROUND(BALANCE) <> 0, 'Y')")
        self.assertEqual(self.expression("CASE WHEN a.PRODUCT_NUM IN ('1', 2) THEN 'Y' END"),
                         "DECODE(TRUE, IN(PRODUCT_NUM, 1, 2), 'Y')")
        self.assertEqual(self.expression("CASE WHEN a.BALANCE BETWEEN '-1.5' AND '.5' THEN 'Y' END"),
                         "DECODE(TRUE, (BALANCE >= -1.5 AND BALANCE <= 0.5), 'Y')")
        self.assertEqual(self.expression("CASE a.PRODUCT_NUM WHEN '7' THEN 'Y' ELSE 'N' END"),
                         "DECODE(PRODUCT_NUM, 7, 'Y', 'N')")

    def test_number_compared_with_other_text_is_rejected(self):
        for condition in ("a.PRODUCT_NUM = a.NOTE", "a.PRODUCT_NUM = 'abc'", "a.PRODUCT_NUM IN ('1e3')"):
            with self.subTest(condition=condition), self.assertRaises(UnsupportedSqlError):
                self.expression(f"CASE WHEN {condition} THEN 'Y' END")

    def test_tsql_converts_text_to_the_number_type(self):
        m = build("SELECT CASE WHEN o.ORDER_AMOUNT > '1.5' THEN 'Y' END AS LABEL FROM STG_ORDERS o", dialect="tsql")
        self.assertIn("DECODE(TRUE, ORDER_AMOUNT > 1.5, 'Y')", m.expressions())
        with self.assertRaises(UnsupportedSqlError):     # '1.0' does not convert to a bigint in T-SQL
            build("SELECT CASE WHEN o.ORDER_ID = '1.0' THEN 'Y' END AS LABEL FROM STG_ORDERS o", dialect="tsql")


class DbdPerSchema(unittest.TestCase):
    SQL = ("SELECT a.ACCOUNT_ID, b.BRANCH_NAME AS LABEL FROM DEV.ACCOUNTS a "
           "JOIN OPS.BRANCHES b ON a.BRANCH_CODE = b.BRANCH_CODE")

    @staticmethod
    def source_dbds(m: Mapping) -> dict[str, str]:
        return {i.get("TRANSFORMATION_NAME"): i.get("DBDNAME") for i in m.mapping.findall("INSTANCE")
                if i.get("TYPE") == "SOURCE"}

    def test_each_schema_gets_its_dbd(self):
        m = build_oracle(self.SQL, dbd_name="", dbd_by_schema={"dev": "DB_DEV", "OPS": "DB_OPS"})
        self.assertEqual(self.source_dbds(m), {"ACCOUNTS": "DB_DEV", "BRANCHES": "DB_OPS"})
        self.assertFalse(any("--dbd" in w for w in m.warnings))

    def test_shortcuts_reference_the_schema_dbd(self):
        m = build_oracle(self.SQL, dbd_name="", dbd_by_schema={"DEV": "DB_DEV", "OPS": "DB_OPS"},
                         shared_folder="Shared_metadata")
        shortcuts = {s.get("REFERENCEDDBD") for s in m.root.iter("SHORTCUT") if s.get("OBJECTTYPE") == "SOURCE"}
        self.assertEqual(shortcuts, {"DB_DEV", "DB_OPS"})

    def test_unlisted_schemas_use_the_default(self):
        m = build_oracle(self.SQL, dbd_name="DB_DEFAULT", dbd_by_schema={"OPS": "DB_OPS", "HR": "DB_HR"})
        self.assertEqual(self.source_dbds(m), {"ACCOUNTS": "DB_DEFAULT", "BRANCHES": "DB_OPS"})
        self.assertTrue(any("HR" in w and "unused" in w for w in m.warnings))

    def test_schema_without_dbd_is_an_error(self):
        with self.assertRaises(InvalidSqlError):
            build_oracle(self.SQL, dbd_name="", dbd_by_schema={"OPS": "DB_OPS"})

    def test_dbd_options(self):
        self.assertEqual(parse_dbd_options(["DB"]), ("DB", {}))
        self.assertEqual(parse_dbd_options(["dev=DB_DEV", "DB", "OPS = DB_OPS"]),
                         ("DB", {"DEV": "DB_DEV", "OPS": "DB_OPS"}))
        for values in (["A", "B"], ["DEV=A", "DEV=B"], ["=A"], ["DEV="]):
            with self.subTest(values=values), self.assertRaises(ValueError):
                parse_dbd_options(values)

    def test_command_line(self):
        with tempfile.TemporaryDirectory() as tmp:
            query, output = os.path.join(tmp, "q.sql"), os.path.join(tmp, "m.xml")
            with open(query, "w", encoding="utf-8") as f:
                f.write(self.SQL)
            argv = [query, "--sources", os.path.join(FIXTURES, "oracle_sources.sql"),
                    "--targets", os.path.join(FIXTURES, "oracle_targets.sql"), "--target", "ACCOUNT_CHECKS",
                    "--dialect", "oracle", "--dbd", "DEV=DB_DEV", "--dbd", "OPS=DB_OPS", "-o", output]
            with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()) as err:
                code = generate_cli(argv)
            self.assertEqual(code, 0, err.getvalue())
            with open(output, encoding="utf-8") as f:
                xml = f.read()
            self.assertIn('DBDNAME="DB_DEV"', xml)
            self.assertIn('DBDNAME="DB_OPS"', xml)


class Rejections(unittest.TestCase):
    def test_invalid_queries(self):
        cases = {
            "SELECT o.NOPE FROM STG_ORDERS o": InvalidSqlError,
            "SELECT x.A FROM NOT_A_TABLE x": InvalidSqlError,
            "SELECT 1 AS ORDER_ID": UnsupportedSqlError,
            "SELECT (SELECT MAX(p.ORDER_ID) FROM STG_PRINTS p) AS ORDER_ID FROM STG_ORDERS o": UnsupportedSqlError,
            "SELECT a.ORDER_ID FROM STG_ORDERS a JOIN STG_PRINTS b ON a.ORDER_ID = b.ORDER_ID "
            "WHERE a.ORDER_ID IN (SELECT c.ORDER_ID FROM STG_PRINTS c WHERE c.ORDER_STATUS = b.ORDER_STATUS)":
                UnsupportedSqlError,
            "SELECT o.ORDER_AMOUNT AS NOT_IN_TARGET FROM STG_ORDERS o": InvalidSqlError,
        }
        for sql, error in cases.items():
            with self.subTest(sql=sql), self.assertRaises(error):
                build(sql)

    def test_sample_query_against_its_catalog_is_valid(self):
        m = build(read_fixture("property_analytics.sql"),
                  target="PROPERTY_ANALYTICS")
        self.assertEqual(len(m.transformations("Joiner")), 3)
        self.assertFalse(any("UNSUPPORTED" in e for e in m.expressions()))


if __name__ == "__main__":
    unittest.main()
