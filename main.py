"""Generate a PowerCenter mapping (XML) from a SELECT statement.

The XML contains only the mapping.  Import it into a folder that already
holds the source and target definitions it refers to.

Example
-------
    python main.py query.sql --sources sources.sql --targets targets.sql \\
        --target PROPERTY_ANALYTICS --mapping m_PROPERTY_ANALYTICS \\
        --repository REP_DEV --folder MY_FOLDER --dbd DB_DLH --dialect tsql \\
        -o m_PROPERTY_ANALYTICS.xml

Sources of several schemas under different DBDs:
    --dbd DEV_BFD=DB_BFD --dbd DLH_SEP26=DB_DLH --dbd DB_OTHER
"""

from __future__ import annotations

import argparse
import sys

from helper.registry import RegistryProvider
from informatica.transformer import transform_plan
from informatica.validate import validate_mapping_xml
from informatica.xmlwriter import MappingXmlWriter
from logical.compiler import MappingCompiler
from logical.errors import InvalidSqlError, UnsupportedSqlError


def build_mapping_xml(sql: str, registry: RegistryProvider, target: str, mapping_name: str, *,
                      dialect: str | None = None, dbd_name: str = "", repository: str = "REP_DEV",
                      folder: str = "FOLDER", repository_database_type: str = "Oracle",
                      source_ref_format: str | None = None, target_ref_format: str | None = None,
                      shared_folder: str | None = None, case_insensitive: bool = False,
                      dbd_by_schema: dict[str, str] | None = None,
                      writer_options: dict | None = None) -> tuple[str, list[str]]:
    default_format = "Shortcut_to_{name}" if shared_folder else "{name}"
    source_ref_format = source_ref_format or default_format
    target_ref_format = target_ref_format or default_format
    compiler = MappingCompiler(registry, dialect=dialect, dbd_name=dbd_name,
                               source_ref_format=source_ref_format, target_ref_format=target_ref_format,
                               case_insensitive=case_insensitive, dbd_by_schema=dbd_by_schema)
    plan = compiler.compile(sql, target)
    result = transform_plan(plan, mapping_name, description=f"Generated from SQL for target {target}")
    writer = MappingXmlWriter(repository_name=repository, folder_name=folder,
                              repository_database_type=repository_database_type, shared_folder=shared_folder,
                              **(writer_options or {}))
    return writer.write_to_string(result), result.warnings


def parse_dbd_options(values: list[str]) -> tuple[str, dict[str, str]]:
    """`--dbd` values -> (default DBD, {SCHEMA: DBD}).  Raises ValueError."""
    default = ""
    by_schema: dict[str, str] = {}
    for value in values:
        schema, sep, dbd = value.partition("=")
        if not sep:
            if default:
                raise ValueError(f"--dbd: more than one default DBD ({default}, {value}); "
                                 "give the others as SCHEMA=DBD")
            default = value.strip()
            continue
        schema, dbd = schema.strip().upper(), dbd.strip()
        if not schema or not dbd:
            raise ValueError(f"--dbd: expected SCHEMA=DBD, got '{value}'")
        if schema in by_schema and by_schema[schema] != dbd:
            raise ValueError(f"--dbd: schema {schema} is given two DBDs ({by_schema[schema]}, {dbd})")
        by_schema[schema] = dbd
    if not default and not by_schema:
        raise ValueError("--dbd: no DBD given")
    return default, by_schema


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("query", help="file containing one SELECT statement")
    parser.add_argument("--sources", required=True, help="CREATE TABLE scripts of the existing source definitions")
    parser.add_argument("--targets", required=True, help="CREATE TABLE scripts of the existing target definitions")
    parser.add_argument("--target", required=True, help="target table the query loads")
    parser.add_argument("--mapping", help="mapping name (default: m_<TARGET>)")
    parser.add_argument("-o", "--output", help="output XML file (default: <mapping>.xml)")
    parser.add_argument("--dialect", help="SQL dialect of the query and DDL, e.g. tsql, oracle, postgres")
    parser.add_argument("--dbd", required=True, action="append", metavar="[SCHEMA=]DBD",
                        help="DBD (source database) the source definitions live under in the repository. "
                             "Repeat as SCHEMA=DBD when sources of different schemas live under different "
                             "DBDs; a value without SCHEMA= is the DBD of all other sources")
    parser.add_argument("--repository", default="REP_DEV", help="repository name written in the XML")
    parser.add_argument("--folder", default="FOLDER", help="folder name written in the XML")
    parser.add_argument("--repository-db-type", default="Oracle", help="database type of the repository")
    parser.add_argument("--shared-folder",
                        help="shared folder holding the source/target definitions; the mapping then uses "
                             "shortcuts to them (declared in the XML, named Shortcut_to_<name> by default)")
    parser.add_argument("--source-ref-format",
                        help="name the mapping uses for a source: '{name}' (default) or, with --shared-folder, "
                             "'Shortcut_to_{name}' (default)")
    parser.add_argument("--target-ref-format", help="name the mapping uses for a target (same defaults)")
    parser.add_argument("--case-insensitive", action="store_true",
                        help="the database compares strings case-insensitively (e.g. a SQL Server *_CI_* "
                             "collation): comparisons, joins, grouping, DISTINCT and sorting ignore case")
    parser.add_argument("--skip-validation", action="store_true",
                        help="do not run the offline structural checks on the generated XML")
    args = parser.parse_args(argv)
    try:
        dbd_name, dbd_by_schema = parse_dbd_options(args.dbd)
    except ValueError as error:
        parser.error(str(error))

    mapping_name = args.mapping or f"m_{args.target.upper()}"
    output = args.output or f"{mapping_name}.xml"
    with open(args.query, "r", encoding="utf-8") as f:
        sql = f.read()
    try:
        registry = RegistryProvider(args.sources, args.targets, dialect=args.dialect)
        xml, warnings = build_mapping_xml(
            sql, registry, args.target, mapping_name, dialect=args.dialect, dbd_name=dbd_name,
            dbd_by_schema=dbd_by_schema,
            repository=args.repository, folder=args.folder, repository_database_type=args.repository_db_type,
            source_ref_format=args.source_ref_format, target_ref_format=args.target_ref_format,
            shared_folder=args.shared_folder, case_insensitive=args.case_insensitive)
    except (InvalidSqlError, UnsupportedSqlError, ValueError) as error:
        print(f"error: {error}", file=sys.stderr)
        return 1
    problems: list[str] = []
    if not args.skip_validation:
        default_format = "Shortcut_to_{name}" if args.shared_folder else "{name}"
        problems = validate_mapping_xml(xml, registry, args.source_ref_format or default_format,
                                        args.target_ref_format or default_format, args.shared_folder)
    with open(output, "w", encoding="utf-8", newline="\n") as f:
        f.write(xml)
    for warning in warnings:
        print(f"warning: {warning}", file=sys.stderr)
    print(f"wrote {output}")
    if problems:
        for problem in problems:
            print(f"error: {problem}", file=sys.stderr)
        print(f"error: the generated mapping fails {len(problems)} structural check(s)", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
