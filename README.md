# informatica-as-code

Generates a PowerCenter 10.5 mapping (repository XML, `REPOSITORY_VERSION="189.98"`) from a SQL `SELECT`.

The XML holds **only the mapping**. Its source and target instances refer by name to definitions that already
exist in the folder you import into. No SOURCE, TARGET or SHORTCUT definitions are written.

## Usage

```
python main.py query.sql --sources sources.sql --targets targets.sql --target PROPERTY_ANALYTICS \
    --dbd DB_DLH --folder MY_FOLDER --repository REP_DEV --dialect tsql -o m_PROPERTY_ANALYTICS.xml
```

* `--sources` / `--targets`: `CREATE TABLE` scripts describing the definitions that exist in the folder
  (separated by `;` or `--####`). They are used to resolve and validate columns and to type ports.
* `--dbd`: the DBD name the source definitions live under.
* `--shared-folder`: set this when the definitions live in a shared folder (for example `Shared_metadata`). The
  mapping then uses shortcuts named `Shortcut_to_<name>` and the XML declares them with `<SHORTCUT>`
  elements. These are pointers to the existing definitions, not copies of them. Without this option, the
  definitions must sit directly in the folder you import into.
* `--source-ref-format` / `--target-ref-format`: override the object names the mapping uses.
* Table names in the DDL files must match the repository definition names exactly, including case
  (`dm_property` is not `DM_PROPERTY`).
* `--dialect`: the sqlglot dialect of the query (also used to write Source Filters).

Select items are matched to target columns by name (case-insensitive).

## What each SQL construct becomes

| SQL | Mapping |
| --- | --- |
| table in FROM | source instance + Source Qualifier |
| WHERE / ON predicate on one table | Source Filter (native SQL), when it does not change outer-join semantics |
| other WHERE predicates | Filter |
| `[INNER/LEFT/RIGHT/FULL/CROSS] JOIN`, comma joins | Joiner (the preserved side is detail) |
| GROUP BY, aggregates, HAVING | Aggregator (+ Filter) |
| `COUNT/SUM/AVG(DISTINCT x)` | one sorted pipeline split into branches: main Aggregator + per argument a de-duplicating and an aggregating Aggregator, joined back with sorted-input Joiners on NULL-safe group keys |
| `ROW_NUMBER`, `RANK`, `DENSE_RANK`, `LAG`, `LEAD` | Sorter + Expression with variable ports |
| SELECT list | Expression |
| DISTINCT | Source Qualifier *Select Distinct*, or Aggregator |
| ORDER BY | Sorter |
| LIMIT / OFFSET / TOP / FETCH | Expression row counter + Filter |
| UNION ALL / UNION | Union (+ Aggregator) |
| INTERSECT / EXCEPT | Aggregators + Joiner (+ Filter) |
| CTEs, derived tables | compiled inline at each reference |
| `x IN (SELECT ...)` / `EXISTS` on a single table | inside that table's Source Filter |

Anything without a faithful equivalent is rejected with an error instead of being approximated. Examples are
`DISTINCT` over several expressions (`COUNT(DISTINCT a, b)`), window aggregates such as `SUM() OVER`, scalar
subqueries, non-equi outer joins, and unknown functions.

## Checking output

`informatica/validate.py` runs offline the structural checks the PowerCenter import performs: connectors,
port directions, fed inputs, expression references, Joiner rules, and catalog references.

```
python -m unittest discover -s tests -t .
```
