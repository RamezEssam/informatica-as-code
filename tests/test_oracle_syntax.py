"""Oracle-specific syntax: (+) outer joins, DECODE and TO_DATE.

Self-contained (own catalog) so it runs on its own:
    python -m unittest tests.test_oracle_syntax
"""

from __future__ import annotations

import os
import unittest
import xml.etree.ElementTree as ET
from datetime import datetime

from helper.registry import RegistryProvider
from informatica.validate import validate_mapping_xml
from logical.errors import UnsupportedSqlError
from main import build_mapping_xml

FIXTURES = os.path.join(os.path.dirname(__file__), "fixtures")
REGISTRY = RegistryProvider(os.path.join(FIXTURES, "oracle_syntax_sources.sql"),
                            os.path.join(FIXTURES, "oracle_syntax_targets.sql"), dialect="oracle")
WRITER = {"creation_date": datetime(2026, 1, 1), "folder_uuid": "00000000-0000-0000-0000-000000000000"}
A, B, R = "DEV.ACCOUNTS a", "DEV.BALANCES b", "DEV.BRANCHES r"


class Built:
    def __init__(self, xml: str):
        self.mapping = ET.fromstring(xml.split("\n", 2)[2]).find(".//MAPPING")

    def transformations(self, type_: str) -> list[ET.Element]:
        return [t for t in self.mapping.findall("TRANSFORMATION") if t.get("TYPE") == type_]

    @staticmethod
    def attr(t: ET.Element, name: str) -> str:
        return next(a.get("VALUE") for a in t.findall("TABLEATTRIBUTE") if a.get("NAME") == name)

    def joins(self) -> list[tuple[str, str]]:
        return [(self.attr(j, "Join Type"), self.attr(j, "Join Condition")) for j in self.transformations("Joiner")]

    def source_filter(self, table: str) -> str | None:
        sq = next(t for t in self.transformations("Source Qualifier") if t.get("NAME") == f"SQ_{table}")
        return next((a.get("VALUE") for a in sq.findall("TABLEATTRIBUTE") if a.get("NAME") == "Source Filter"),
                    None) or None

    def filters(self) -> list[str]:
        return [self.attr(f, "Filter Condition") for f in self.transformations("Filter")]

    def expression(self, port: str) -> str:
        return [f.get("EXPRESSION") for f in self.mapping.iter("TRANSFORMFIELD")
                if f.get("NAME") == port and f.get("EXPRESSION")][-1]


def build(sql: str, target: str = "ACCOUNT_LABELS", dialect: str = "oracle") -> Built:
    xml, _ = build_mapping_xml(sql, REGISTRY, target, f"m_{target}", dialect=dialect, dbd_name="DB_TEST",
                               repository="REP_TEST", folder="TEST", writer_options=WRITER)
    problems = validate_mapping_xml(xml, REGISTRY, "{name}", "{name}", None)
    assert not problems, "\n".join(problems)
    return Built(xml)


class OracleOuterJoins(unittest.TestCase):
    def test_marked_side_is_the_outer_joined_table(self):
        for where in ("a.ACCOUNT_ID = b.ACCOUNT_ID(+)", "b.ACCOUNT_ID(+) = a.ACCOUNT_ID"):
            with self.subTest(where=where):
                m = build(f"SELECT a.ACCOUNT_ID, a.NOTE AS LABEL FROM {A}, {B} WHERE {where}")
                self.assertEqual([t for t, _ in m.joins()], ["Master Outer Join"])

    def test_same_as_left_join(self):
        oracle = build(f"SELECT a.ACCOUNT_ID, b.KIND AS LABEL FROM {B}, {A} WHERE a.ACCOUNT_ID = b.ACCOUNT_ID(+)")
        ansi = build(f"SELECT a.ACCOUNT_ID, b.KIND AS LABEL FROM {A} LEFT JOIN {B} ON a.ACCOUNT_ID = b.ACCOUNT_ID")
        self.assertEqual(oracle.joins(), ansi.joins())

    def test_marked_filter_applies_before_the_join(self):
        m = build(f"SELECT a.ACCOUNT_ID, a.NOTE AS LABEL FROM {A}, {B} "
                  "WHERE a.ACCOUNT_ID = b.ACCOUNT_ID(+) AND b.KIND(+) = 'X'")
        self.assertEqual(m.source_filter("BALANCES"), "KIND = 'X'")
        self.assertEqual(m.filters(), [])

    def test_unmarked_filter_applies_after_the_join(self):
        m = build(f"SELECT a.ACCOUNT_ID, a.NOTE AS LABEL FROM {A}, {B} "
                  "WHERE a.ACCOUNT_ID = b.ACCOUNT_ID(+) AND b.KIND = 'X'")
        self.assertIsNone(m.source_filter("BALANCES"))
        self.assertEqual(m.filters(), ["KIND = 'X'"])

    def test_inner_and_outer_joins_together(self):
        m = build(f"SELECT a.ACCOUNT_ID, r.BRANCH_NAME AS LABEL FROM {A}, {B}, {R} "
                  "WHERE a.ACCOUNT_ID = b.ACCOUNT_ID(+) AND a.BRANCH_CODE = r.BRANCH_CODE")
        self.assertEqual(sorted(t for t, _ in m.joins()), ["Master Outer Join", "Normal Join"])

    def test_two_outer_joined_tables(self):
        m = build(f"SELECT a.ACCOUNT_ID, r.BRANCH_NAME AS LABEL FROM {R}, {B}, {A} "
                  "WHERE r.BRANCH_CODE(+) = a.BRANCH_CODE AND b.ACCOUNT_ID(+) = a.ACCOUNT_ID")
        self.assertEqual([t for t, _ in m.joins()], ["Master Outer Join", "Master Outer Join"])

    def test_outer_joined_to_two_tables(self):
        # Oracle 12c+: b is outer-joined to the join of a and r.
        m = build(f"SELECT a.ACCOUNT_ID, b.KIND AS LABEL FROM {A}, {B}, {R} "
                  "WHERE a.ACCOUNT_ID = b.ACCOUNT_ID(+) AND r.BRANCH_CODE = b.KIND(+) AND a.BRANCH_CODE = r.BRANCH_CODE")
        joins = m.joins()
        self.assertEqual([t for t, _ in joins], ["Normal Join", "Master Outer Join"])
        self.assertEqual(len(joins[1][1].split(" AND ")), 2)

    def test_in_a_derived_table(self):
        m = build(f"SELECT d.ACCOUNT_ID, d.KIND AS LABEL FROM "
                  f"(SELECT a.ACCOUNT_ID, b.KIND FROM {A}, {B} WHERE a.ACCOUNT_ID = b.ACCOUNT_ID(+)) d")
        self.assertEqual([t for t, _ in m.joins()], ["Master Outer Join"])

    def test_unsupported_uses_are_rejected(self):
        for sql in (
            f"SELECT a.ACCOUNT_ID, a.NOTE AS LABEL FROM {A}, {B} WHERE a.ACCOUNT_ID = b.ACCOUNT_ID(+) OR a.NOTE = 'x'",
            f"SELECT a.ACCOUNT_ID, a.NOTE AS LABEL FROM {A}, {B} WHERE b.KIND(+) IN ('X', 'Y') "
            "AND a.ACCOUNT_ID = b.ACCOUNT_ID(+)",
            f"SELECT a.ACCOUNT_ID, a.NOTE AS LABEL FROM {A} JOIN {R} ON a.BRANCH_CODE = r.BRANCH_CODE, {B} "
            "WHERE a.ACCOUNT_ID = b.ACCOUNT_ID(+)",
            f"SELECT a.ACCOUNT_ID, a.NOTE AS LABEL FROM {A}, {B} "
            "WHERE a.ACCOUNT_ID(+) = b.ACCOUNT_ID AND b.AMOUNT(+) = a.ACCOUNT_ID",
            f"SELECT a.ACCOUNT_ID, a.NOTE AS LABEL FROM {A}, {B} WHERE b.KIND(+) = 'X'",
            f"SELECT a.ACCOUNT_ID, a.NOTE || b.KIND(+) AS LABEL FROM {A}, {B} WHERE a.ACCOUNT_ID = b.ACCOUNT_ID(+)",
        ):
            with self.subTest(sql=sql), self.assertRaises(UnsupportedSqlError):
                build(sql)


class OraclePassthroughFunctions(unittest.TestCase):
    def test_decode(self):
        sql = f"SELECT a.ACCOUNT_ID, DECODE(a.BRANCH_CODE, 'A', 'x', 'y') AS LABEL FROM {A}"
        for dialect in ("oracle", "tsql"):
            with self.subTest(dialect=dialect):
                self.assertEqual(build(sql, dialect=dialect).expression("LABEL"),
                                 "DECODE(BRANCH_CODE, 'A', 'x', 'y')")

    def test_decode_in_a_source_filter_stays_native(self):
        m = build(f"SELECT a.ACCOUNT_ID, a.NOTE AS LABEL FROM {A} WHERE DECODE(a.BRANCH_CODE, 'A', 1, 0) = 1")
        self.assertEqual(m.source_filter("ACCOUNTS"), "DECODE(BRANCH_CODE, 'A', 1, 0) = 1")

    def test_to_date_keeps_the_format(self):
        for fmt, expected in (("YYYY-MM-DD", "YYYY-MM-DD"), ("DD.MM.YYYY HH24:MI:SS", "DD.MM.YYYY HH24:MI:SS"),
                              ("MM/DD/YYYY HH:MI:SS AM", "MM/DD/YYYY HH12:MI:SS AM")):
            with self.subTest(fmt=fmt):
                m = build(f"SELECT a.ACCOUNT_ID, TO_DATE(a.NOTE, '{fmt}') AS LABEL FROM {A}", "ACCOUNT_DATES")
                self.assertEqual(m.expression("LABEL"), f"TO_DATE(NOTE, '{expected}')")

    def test_to_date_in_a_comparison(self):
        m = build(f"SELECT a.ACCOUNT_ID, CASE WHEN a.OPEN_DATE > TO_DATE(a.NOTE, 'YYYY-MM-DD') THEN 'Y' END AS LABEL "
                  f"FROM {A}")
        self.assertEqual(m.expression("LABEL"), "DECODE(TRUE, OPEN_DATE > TO_DATE(NOTE, 'YYYY-MM-DD'), 'Y')")

    def test_to_date_without_format_is_rejected(self):
        with self.assertRaises(UnsupportedSqlError):
            build(f"SELECT a.ACCOUNT_ID, TO_DATE(a.NOTE) AS LABEL FROM {A}", "ACCOUNT_DATES")


if __name__ == "__main__":
    unittest.main()
