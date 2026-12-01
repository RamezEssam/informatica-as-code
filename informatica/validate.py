"""Structural checks of a generated mapping XML.

These are the checks PowerCenter's import/validation performs that can be
done offline: every connector joins existing ports in the right direction,
no port is fed twice, every input is fed, expressions only reference ports
of their own transformation, Joiner rules, and the source/target instances
match the catalog of existing definitions.
"""

from __future__ import annotations

import re
import xml.etree.ElementTree as ET
from collections import Counter, defaultdict

from helper.registry import RegistryProvider

DATATYPES = {"string", "nstring", "text", "ntext", "integer", "small integer", "bigint", "decimal", "double",
             "real", "date/time", "binary"}
_OUT = {"OUTPUT", "INPUT/OUTPUT", "INPUT/OUTPUT/MASTER"}
_IN = {"INPUT", "INPUT/OUTPUT", "INPUT/OUTPUT/MASTER"}
_KEYWORDS = {"AND", "OR", "NOT", "NULL", "TRUE", "FALSE", "SYSDATE", "SESSSTARTTIME", "IN"}
_TOKEN = re.compile(r"'[^']*'|\b[A-Za-z_][A-Za-z0-9_$#]*\b(\s*\()?")


def _attr(t: ET.Element, name: str) -> str | None:
    return next((a.get("VALUE") for a in t.findall("TABLEATTRIBUTE") if a.get("NAME") == name), None)


def expression_identifiers(expression: str) -> set[str]:
    """Port-like identifiers in an Informatica expression (functions,
    keywords and string literals excluded)."""
    names = set()
    for match in _TOKEN.finditer(expression):
        token = match.group(0)
        if token.startswith("'") or match.group(1):
            continue
        if token.upper() in _KEYWORDS:
            continue
        names.add(token)
    return names


def validate_mapping_xml(xml: str, registry: RegistryProvider, source_ref_format: str = "{name}",
                         target_ref_format: str = "{name}", shared_folder: str | None = None) -> list[str]:
    problems: list[str] = []
    if '<!DOCTYPE POWERMART SYSTEM "powrmart.dtd">' not in xml:
        problems.append("missing powrmart.dtd DOCTYPE")
    root = ET.fromstring(xml.split("\n", 2)[2] if xml.startswith("<?xml") else xml)
    if root.tag != "POWERMART":
        return problems + ["root element is not POWERMART"]
    for tag in ("SOURCE", "TARGET") + (() if shared_folder else ("SHORTCUT",)):
        if root.find(f".//{tag}") is not None:
            problems.append(f"document contains a {tag} definition")
    shortcuts = {s.get("NAME"): s for s in root.findall(".//SHORTCUT")}
    for s in shortcuts.values():
        if s.get("FOLDERNAME") != shared_folder:
            problems.append(f"shortcut {s.get('NAME')} points to folder {s.get('FOLDERNAME')}")
        known = registry.sources if s.get("OBJECTTYPE") == "SOURCE" else registry.targets
        if s.get("REFOBJECTNAME") not in {t.table_name for t in known.values()}:
            problems.append(f"shortcut {s.get('NAME')} points to unknown object {s.get('REFOBJECTNAME')}")
    mappings = root.findall("./REPOSITORY/FOLDER/MAPPING")
    if len(mappings) != 1:
        return problems + [f"expected exactly one MAPPING, found {len(mappings)}"]
    mapping = mappings[0]

    sources = {source_ref_format.format(name=t.table_name): t for t in registry.sources.values()}
    targets = {target_ref_format.format(name=t.table_name): t for t in registry.targets.values()}

    transformations = {t.get("NAME"): t for t in mapping.findall("TRANSFORMATION")}
    for name, count in Counter(t.get("NAME") for t in mapping.findall("TRANSFORMATION")).items():
        if count > 1:
            problems.append(f"transformation name {name} used {count} times")

    ports: dict[str, dict[str, str]] = {}
    kinds: dict[str, str] = {}
    for inst in mapping.findall("INSTANCE"):
        name, typ, ref = inst.get("NAME"), inst.get("TYPE"), inst.get("TRANSFORMATION_NAME")
        if name in ports:
            problems.append(f"instance name {name} used twice")
        kinds[name] = inst.get("TRANSFORMATION_TYPE")
        if shared_folder and typ in ("SOURCE", "TARGET"):
            shortcut = shortcuts.get(ref)
            if shortcut is None or shortcut.get("OBJECTTYPE") != typ:
                problems.append(f"{typ.lower()} instance {name} uses {ref}, which no SHORTCUT declares")
            elif typ == "SOURCE" and shortcut.get("DBDNAME") != inst.get("DBDNAME"):
                problems.append(f"source instance {name} DBDNAME differs from its shortcut")
        if typ == "SOURCE":
            table = sources.get(ref)
            if table is None:
                problems.append(f"source instance {name} refers to unknown source {ref}")
                ports[name] = {}
            else:
                ports[name] = {f.field_name: "OUTPUT" for f in table.fields}
            if not inst.get("DBDNAME"):
                problems.append(f"source instance {name} has no DBDNAME")
        elif typ == "TARGET":
            table = targets.get(ref)
            if table is None:
                problems.append(f"target instance {name} refers to unknown target {ref}")
                ports[name] = {}
            else:
                ports[name] = {f.field_name: "INPUT" for f in table.fields}
        else:
            t = transformations.get(ref)
            if t is None:
                problems.append(f"instance {name} refers to missing transformation {ref}")
                ports[name] = {}
                continue
            if inst.get("TRANSFORMATION_TYPE") != t.get("TYPE"):
                problems.append(f"instance {name} type {inst.get('TRANSFORMATION_TYPE')} != {t.get('TYPE')}")
            ports[name] = {f.get("NAME"): f.get("PORTTYPE") for f in t.findall("TRANSFORMFIELD")}
            if t.get("TYPE") == "Source Qualifier":
                assoc = [a.get("NAME") for a in inst.findall("ASSOCIATED_SOURCE_INSTANCE")]
                if len(assoc) != 1:
                    problems.append(f"source qualifier {name} must have one associated source")
    for name in transformations:
        if name not in ports:
            problems.append(f"transformation {name} has no instance")

    # ---- ports and expressions ---------------------------------------
    for name, t in transformations.items():
        typ = t.get("TYPE")
        fields = t.findall("TRANSFORMFIELD")
        names = [f.get("NAME") for f in fields]
        for n, count in Counter(n.upper() for n in names).items():
            if count > 1:
                problems.append(f"{name}: port {n} defined {count} times")
        port_set = {n.upper() for n in names}
        for f in fields:
            dtype, p, s = f.get("DATATYPE"), f.get("PRECISION"), f.get("SCALE")
            if dtype not in DATATYPES:
                problems.append(f"{name}.{f.get('NAME')}: invalid datatype {dtype}")
            if not (p and p.isdigit() and s and s.isdigit()):
                problems.append(f"{name}.{f.get('NAME')}: invalid precision/scale {p}/{s}")
            elif dtype == "decimal" and (int(p) > 38 or int(s) > int(p)):
                problems.append(f"{name}.{f.get('NAME')}: invalid decimal({p},{s})")
            if not re.fullmatch(r"[A-Za-z][A-Za-z0-9_]*", f.get("NAME") or ""):
                problems.append(f"{name}: invalid port name {f.get('NAME')!r}")
            expression = f.get("EXPRESSION")
            if expression is not None:
                unknown = {i for i in expression_identifiers(expression) if i.upper() not in port_set}
                if unknown:
                    problems.append(f"{name}.{f.get('NAME')}: expression references unknown ports {sorted(unknown)}")
        attrs = {a.get("NAME"): a.get("VALUE") for a in t.findall("TABLEATTRIBUTE")}
        for attr in ("Filter Condition", "Join Condition"):
            if attr in attrs:
                unknown = {i for i in expression_identifiers(attrs[attr]) if i.upper() not in port_set}
                if unknown:
                    problems.append(f"{name}: {attr} references unknown ports {sorted(unknown)}")
        if typ == "Joiner":
            condition = attrs.get("Join Condition", "")
            if not condition:
                problems.append(f"{name}: empty join condition")
            masters = {f.get("NAME") for f in fields if f.get("PORTTYPE") == "INPUT/OUTPUT/MASTER"}
            if not masters:
                problems.append(f"{name}: no master ports")
            for term in condition.split(" AND "):
                parts = [x.strip() for x in term.split("=")]
                if len(parts) != 2 or parts[0] not in masters or parts[1] in masters:
                    problems.append(f"{name}: join term must be 'master = detail': {term}")
        if typ == "Filter" and not attrs.get("Filter Condition"):
            problems.append(f"{name}: empty filter condition")
        if typ == "Custom Transformation":
            outputs = {f.get("NAME") for f in fields if f.get("PORTTYPE") == "OUTPUT"}
            inputs = {f.get("NAME") for f in fields if f.get("PORTTYPE") == "INPUT"}
            deps = {(d.get("INPUTFIELD"), d.get("OUTPUTFIELD")) for d in t.findall("FIELDDEPENDENCY")}
            if {i for i, _ in deps} != inputs or not {o for _, o in deps} <= outputs:
                problems.append(f"{name}: union field dependencies do not cover the input ports")

    # ---- connectors --------------------------------------------------
    fed: Counter = Counter()
    graph: dict[str, set[str]] = defaultdict(set)
    for c in mapping.findall("CONNECTOR"):
        fi, ff, ti, tf = c.get("FROMINSTANCE"), c.get("FROMFIELD"), c.get("TOINSTANCE"), c.get("TOFIELD")
        if fi not in ports or ti not in ports:
            problems.append(f"connector between unknown instances {fi} -> {ti}")
            continue
        if c.get("FROMINSTANCETYPE") != kinds.get(fi) or c.get("TOINSTANCETYPE") != kinds.get(ti):
            problems.append(f"connector {fi}.{ff} -> {ti}.{tf}: wrong instance type")
        if ff not in ports[fi]:
            problems.append(f"connector from missing port {fi}.{ff}")
        elif ports[fi][ff] not in _OUT:
            problems.append(f"connector from non-output port {fi}.{ff} ({ports[fi][ff]})")
        if tf not in ports[ti]:
            problems.append(f"connector to missing port {ti}.{tf}")
        elif ports[ti][tf] not in _IN:
            problems.append(f"connector to non-input port {ti}.{tf} ({ports[ti][tf]})")
        fed[(ti, tf)] += 1
        graph[fi].add(ti)
    for (ti, tf), count in fed.items():
        if count > 1:
            problems.append(f"port {ti}.{tf} is fed by {count} connectors")
    for name, t in transformations.items():
        for f in t.findall("TRANSFORMFIELD"):
            if f.get("PORTTYPE") in _IN and (name, f.get("NAME")) not in fed:
                problems.append(f"input port {name}.{f.get('NAME')} is not connected")

    # ---- graph: acyclic, joiner inputs from different pipelines ---------
    parents: dict[str, set[str]] = defaultdict(set)
    for a, bs in graph.items():
        for b in bs:
            parents[b].add(a)

    def origins(node: str, seen: set[str] | None = None) -> set[str]:
        seen = seen or set()
        if node in seen:
            problems.append(f"cycle through {node}")
            return set()
        seen = seen | {node}
        if kinds.get(node) == "Source Qualifier":
            return {node}
        result: set[str] = set()
        for p in parents.get(node, ()):
            result |= origins(p, seen)
        return result

    for name, t in transformations.items():
        if t.get("TYPE") != "Joiner":
            continue
        masters = {f.get("NAME") for f in t.findall("TRANSFORMFIELD") if f.get("PORTTYPE") == "INPUT/OUTPUT/MASTER"}
        sides: dict[bool, set[str]] = {True: set(), False: set()}
        for c in mapping.findall("CONNECTOR"):
            if c.get("TOINSTANCE") == name:
                sides[c.get("TOFIELD") in masters].add(c.get("FROMINSTANCE"))
        if len(sides[True]) != 1 or len(sides[False]) != 1:
            problems.append(f"{name}: master and detail must each come from exactly one transformation")
            continue
        sorted_input = _attr(t, "Sorted Input") == "YES"
        if not sorted_input and origins(next(iter(sides[True]))) & origins(next(iter(sides[False]))):
            problems.append(f"{name}: master and detail come from the same pipeline (needs sorted input)")

    # ---- sorted input: rows must arrive ordered by the grouping/join keys ---
    links_into: dict[str, dict[str, tuple[str, str]]] = defaultdict(dict)   # to -> to_field -> (from, from_field)
    for c in mapping.findall("CONNECTOR"):
        links_into[c.get("TOINSTANCE")][c.get("TOFIELD")] = (c.get("FROMINSTANCE"), c.get("FROMFIELD"))

    def order_of(node: str, depth: int = 0) -> list[str] | None:
        """Port names (of `node`) its output rows are sorted by, None if unsorted."""
        t = transformations.get(node)
        if t is None or depth > 100:
            return None
        typ = t.get("TYPE")
        if typ == "Sorter":
            return [f.get("NAME") for f in t.findall("TRANSFORMFIELD") if f.get("ISSORTKEY") == "YES"]
        if typ not in ("Expression", "Filter", "Aggregator", "Joiner"):
            return None
        if typ in ("Aggregator", "Joiner") and _attr(t, "Sorted Input") != "YES":
            return None
        if typ == "Joiner":   # sorted Normal / Master Outer joins keep the detail order
            if _attr(t, "Join Type") not in ("Normal Join", "Master Outer Join"):
                return None
            masters = {f.get("NAME") for f in t.findall("TRANSFORMFIELD")
                       if f.get("PORTTYPE") == "INPUT/OUTPUT/MASTER"}
            incoming = {to: src for to, src in links_into[node].items() if to not in masters}
        else:
            incoming = links_into[node]
        upstream = {src for src, _ in incoming.values()}
        if len(upstream) != 1:
            return None
        parent = next(iter(upstream))
        parent_order = order_of(parent, depth + 1)
        if parent_order is None:
            return None
        back = {from_field: to for to, (_, from_field) in incoming.items()}
        result = []
        for key in parent_order:      # keys survive while the port is passed on
            if key not in back:
                break
            result.append(back[key])
        if typ == "Aggregator":
            groups = [f.get("NAME") for f in t.findall("TRANSFORMFIELD") if f.get("EXPRESSIONTYPE") == "GROUPBY"]
            result = result[:len(groups)]
        return result

    def input_order(node: str, fields: set[str]) -> list[str] | None:
        """Order of the rows reaching `node` through `fields`, named as `node`'s ports."""
        sources = {links_into[node][f][0] for f in fields if f in links_into[node]}
        if len(sources) != 1:
            return None
        parent = next(iter(sources))
        order = order_of(parent)
        if order is None:
            return None
        back = {from_field: to for to, (src, from_field) in links_into[node].items() if src == parent}
        return [back[k] for k in order if k in back]

    def counter_port(node: str, field_name: str, depth: int = 0) -> bool:
        """True when `field_name` of `node` carries a non-decreasing row counter:
        an Expression output reading a variable `v = IIF(cond, v + 1, v)`, passed
        on unchanged through transformations that keep row order."""
        t = transformations.get(node)
        if t is None or depth > 100:
            return False
        fields = {f.get("NAME"): f for f in t.findall("TRANSFORMFIELD")}
        f = fields.get(field_name)
        if f is None:
            return False
        typ = t.get("TYPE")
        if typ == "Expression" and f.get("PORTTYPE") == "OUTPUT":
            variable = fields.get(f.get("EXPRESSION") or "")
            if variable is None or variable.get("PORTTYPE") != "LOCAL VARIABLE":
                return False
            v = re.escape(variable.get("NAME"))
            return re.fullmatch(rf"IIF\(.+, {v} \+ 1, {v}\)", variable.get("EXPRESSION") or "") is not None
        keeps_order = typ in ("Expression", "Filter") or (
            typ in ("Aggregator", "Joiner") and _attr(t, "Sorted Input") == "YES")
        if not keeps_order or field_name not in links_into[node]:
            return False
        if typ == "Joiner" and f.get("PORTTYPE") == "INPUT/OUTPUT/MASTER":
            return False
        source, source_field = links_into[node][field_name]
        return counter_port(source, source_field, depth + 1)

    def counter_input(node: str, field_name: str) -> bool:
        source = links_into[node].get(field_name)
        return source is not None and counter_port(source[0], source[1])

    def constant_port(node: str, field_name: str) -> bool:
        source = links_into[node].get(field_name)
        if source is None or source[0] not in transformations:
            return False
        upstream = transformations[source[0]]
        f = next((f for f in upstream.findall("TRANSFORMFIELD") if f.get("NAME") == source[1]), None)
        return f is not None and f.get("PORTTYPE") == "OUTPUT" and re.fullmatch(r"\d+", f.get("EXPRESSION") or "") is not None

    for name, t in transformations.items():
        if _attr(t, "Sorted Input") != "YES":
            continue
        fields = {f.get("NAME"): f for f in t.findall("TRANSFORMFIELD")}
        if t.get("TYPE") == "Aggregator":
            groups = [n for n, f in fields.items() if f.get("EXPRESSIONTYPE") == "GROUPBY"]
            if len(groups) == 1 and counter_input(name, groups[0]):
                continue      # grouped by a row counter: always in order
            order = input_order(name, set(fields))
            if order is None or order[:len(groups)] != groups:
                problems.append(f"{name}: sorted input, but rows are not sorted by its group-by ports {groups}")
        elif t.get("TYPE") == "Joiner":
            terms = [[x.strip() for x in term.split("=")] for term in _attr(t, "Join Condition").split(" AND ")]
            masters = {n for n, f in fields.items() if f.get("PORTTYPE") == "INPUT/OUTPUT/MASTER"}
            for side, ports_ in (("master", masters), ("detail", set(fields) - masters)):
                keys = [m if side == "master" else d for m, d in terms]
                if all(constant_port(name, k) for k in keys):
                    continue          # one constant key: every row has the same key, trivially sorted
                if len(keys) == 1 and counter_input(name, keys[0]):
                    continue          # joined on a row counter: always in order
                order = input_order(name, ports_)
                if order is None or order[:len(keys)] != keys:
                    problems.append(f"{name}: sorted input, but the {side} rows are not sorted by {keys}")

    target_instances = {i.get("NAME") for i in mapping.findall("INSTANCE") if i.get("TYPE") == "TARGET"}
    ordered = {o.get("TARGETINSTANCE") for o in mapping.findall("TARGETLOADORDER")}
    if ordered != target_instances:
        problems.append("TARGETLOADORDER does not list exactly the target instances")
    return problems


def main(argv: list[str] | None = None) -> int:
    """Command line: check a mapping XML file against the DDL catalog."""
    import argparse
    import sys

    parser = argparse.ArgumentParser(prog="python -m informatica.validate",
                                     description="Run the offline structural checks on a generated mapping XML.")
    parser.add_argument("xml", help="mapping XML file")
    parser.add_argument("--sources", required=True, help="CREATE TABLE scripts of the existing source definitions")
    parser.add_argument("--targets", required=True, help="CREATE TABLE scripts of the existing target definitions")
    parser.add_argument("--dialect", help="SQL dialect of the DDL files")
    parser.add_argument("--shared-folder", help="shared folder the shortcuts point to, if the mapping uses shortcuts")
    parser.add_argument("--source-ref-format", help="name the mapping uses for a source (default: '{name}', or "
                                                    "'Shortcut_to_{name}' with --shared-folder)")
    parser.add_argument("--target-ref-format", help="name the mapping uses for a target (same defaults)")
    args = parser.parse_args(argv)

    default_format = "Shortcut_to_{name}" if args.shared_folder else "{name}"
    try:
        registry = RegistryProvider(args.sources, args.targets, dialect=args.dialect)
        with open(args.xml, "r", encoding="utf-8") as f:
            xml = f.read()
        problems = validate_mapping_xml(xml, registry, args.source_ref_format or default_format,
                                        args.target_ref_format or default_format, args.shared_folder)
    except (OSError, ValueError, ET.ParseError) as error:
        print(f"error: {error}", file=sys.stderr)
        return 2
    for problem in problems:
        print(f"problem: {problem}", file=sys.stderr)
    print(f"{args.xml}: {len(problems)} problem(s)")
    return 1 if problems else 0


if __name__ == "__main__":
    raise SystemExit(main())
