# informatica-as-code

Generates a PowerCenter 10.5 mapping (repository XML, `REPOSITORY_VERSION="189.98"`) from a SQL `SELECT`.

The XML holds **only the mapping**. Its source and target instances refer by name to definitions that already
exist in the repository. No SOURCE or TARGET definitions are written. The one addition is `--shared-folder`
(below): the XML then also declares `<SHORTCUT>` elements, which point to the existing definitions without
copying them.

## Setup

Requires Python 3.9 or later (tested with 3.14).

```
pip install -r requirements.txt
```

## Usage

```
python main.py query.sql --sources sources.sql --targets targets.sql --target PROPERTY_ANALYTICS \
    --dbd DB_DLH --folder MY_FOLDER --repository REP_DEV --dialect tsql -o m_PROPERTY_ANALYTICS.xml
```

* `--sources` / `--targets`: `CREATE TABLE` scripts describing the definitions that exist in the folder
  (separated by `;` or `--####`). They are used to resolve and validate columns and to type ports. Scripts
  exported by a database tool (such as Oracle's DBMS_METADATA / SQL Developer DDL) can be used as they are:
  `CREATE INDEX`, `ALTER`, `COMMENT` and `GRANT` statements are skipped, and constraint states and physical
  attributes (`ENABLE`, `USING INDEX`, `STORAGE`, `TABLESPACE`, ...) are ignored. Any other statement is an error.
  Oracle `NUMBER` without a precision becomes a `double` port (it can hold any scale), `NUMBER(*,s)` a
  `decimal(38,s)`.
* `--dbd`: the DBD name the source definitions live under. When sources of different schemas (owners) live under
  different DBDs, repeat it as `SCHEMA=DBD`; a value without `SCHEMA=` is the DBD of all other sources:
  `--dbd DEV_BFD=DB_BFD --dbd DLH_SEP26=DB_DLH --dbd DB_OTHER`. A source's schema is the one its `CREATE TABLE`
  names (`"DEV_BFD"."TE_ISB_CRR_KTO_S"`), else the one the query names. Without a default, a source whose schema
  has no DBD is an error. Table names must still be unique across schemas.
* `--shared-folder`: set this when the definitions live in a shared folder (for example `Shared_metadata`). The
  mapping then uses shortcuts named `Shortcut_to_<name>` and the XML declares them with `<SHORTCUT>`
  elements. These are pointers to the existing definitions, not copies of them. Without this option, the
  definitions must sit directly in the folder you import into.
* `--source-ref-format` / `--target-ref-format`: override the object names the mapping uses.
* Table names in the DDL files must match the repository definition names exactly, including case
  (`dm_property` is not `DM_PROPERTY`). Source Filters use these spellings too.
* `--dialect`: the sqlglot dialect of the query (also used to write Source Filters). Dialect-specific semantics
  are kept: for example, in `tsql` an integer division truncates, `CAST(x AS INT)` truncates and `'a' + 'b'`
  concatenates; `||` and `CONCAT` treat NULL the way the dialect does.
* `--case-insensitive`: the database compares strings case-insensitively (for example a SQL Server `*_CI_*`
  collation, the SQL Server default). See [String comparisons](#string-comparisons).
* `--skip-validation`: do not run the structural checks (see [Checking output](#checking-output)) on the result.

Select items are matched to target columns by name (case-insensitive).

## Dialects

Any dialect sqlglot reads can be parsed. Semantics that differ between databases are handled and tested for
`tsql` (SQL Server), `oracle`, `postgres` and `snowflake`, and for standard SQL when `--dialect` is omitted.
MySQL, Spark/Databricks, Hive, DuckDB and BigQuery get some of their rules but are not tested.

SQL Server functions and syntax that translate:

* dates: `DATEADD`, `DATEDIFF` / `DATEDIFF_BIG` and `DATEPART` with year, quarter, month, day, hour, minute or
  second (`DATEADD` and `DATEDIFF` also with week), `YEAR` / `MONTH` / `DAY`, `EOMONTH`, `DATEFROMPARTS`,
  `GETDATE()` / `SYSDATETIME()`;
* conversions: `CAST`, `CONVERT` and `TRY_CONVERT` (date ⇄ text with styles 1-5, 8, 10-12, 20, 23, 101-105,
  108, 110-112, 120), `TRY_CAST` from numbers;
* text: `LEN`, `CHARINDEX`, `SUBSTRING`, `LEFT`, `RIGHT`, `UPPER`, `LOWER`, `LTRIM`, `RTRIM`, `TRIM`, `REPLACE`,
  `CONCAT`, `CONCAT_WS`, `+`, `LIKE` with `[...]` classes;
* `ISNULL`, `COALESCE`, `NULLIF`, `IIF`, `CASE`, `ROUND`, `ABS`, `CEILING`, `FLOOR`, `POWER`, `SQRT`, `%`;
* `TOP`, `OFFSET ... FETCH`, `[bracketed]` names, `dbo.` prefixes, table hints such as `WITH (NOLOCK)`.

`DATEDIFF` counts boundaries crossed, as SQL Server does (`DATEDIFF(week, ...)` counts Sundays, whatever
`DATEFIRST` is). Not supported: `DATEPART(week / weekday)` (they depend on `DATEFIRST`), `FORMAT`, `DATENAME`,
`CAST` / `CONVERT` of a date to text without a style, `CONVERT` style 121 and the money/float styles,
`CONCAT` of a decimal or date without an explicit conversion, `PATINDEX`, `REPLICATE`, `REVERSE`, `STUFF`,
`NEWID`, `GETUTCDATE`, `STRING_AGG` and `CROSS APPLY`.

Oracle's `TO_CHAR(x)` without a format translates when `x` is text (it is returned as is) or an integer;
`TO_CHAR` of a fractional number or a date without a format, and `TO_CHAR` with a format, are rejected.
`TO_DATE(x, 'format')` keeps its format; `TO_DATE(x)` without one is rejected (it depends on `NLS_DATE_FORMAT`).

Oracle `(+)` outer joins in the WHERE clause of comma joins become Joiners exactly like `LEFT JOIN ... ON`:
the conditions holding `(+)` columns of a table form its join condition (a `(+)` filter such as
`b.KIND(+) = 'X'` filters that table before the join), and the other WHERE conditions apply after the join, as
in Oracle. A table may be outer-joined to several others. Rejected: `(+)` mixed with `JOIN` syntax in the same
query block, `(+)` conditions using `OR`, `IN` or a subquery, `(+)` outside WHERE, `(+)` conditions that do
not join the table to another one, and tables outer-joined to each other in a circle.

A number compared with a text literal (`num_col = '11'`, `IN ('1', '2')`, `BETWEEN`, `CASE num_col WHEN '7'`)
compares with the number the literal stands for, as the databases do; in `tsql` the literal must also convert to
the column's type (`'1.0'` does not convert to an `INT`). A number compared with any other text is rejected.

## String comparisons

PowerCenter compares strings exactly. Databases often do not, so the mapping compares a key instead of the raw
value wherever strings are compared: filters, `IN`, `BETWEEN`, `CASE`, join keys, `GROUP BY`, `DISTINCT`,
`UNION`, `INTERSECT` / `EXCEPT`, `COUNT(DISTINCT ...)` and window partitions.

* `tsql`: trailing spaces are ignored (`'a' = 'a  '`), as SQL Server always does. The key is `RTRIM(x)`.
* `--case-insensitive`: case is ignored too. The key becomes `UPPER(...)`, Sorters and Joiners are set to
  case-insensitive, `LIKE`, `REPLACE` and `CHARINDEX` ignore case. `MIN` / `MAX` / `GREATEST` / `LEAST` of
  strings are rejected, because PowerCenter would order them case-sensitively.

Grouped or de-duplicated strings that differ only in case or trailing spaces come out as one of their values,
as in the database.

## Run-time semantics

* `CURRENT_TIMESTAMP`, `GETDATE()` and the like become `SESSSTARTTIME` (`CURRENT_DATE`: `TRUNC(SESSSTARTTIME)`):
  one value for the whole run, as SQL has one per statement. It is the PowerCenter server's clock, not the
  database's.
* Decimals wider than 15 digits need the session's *Enable high precision* option; otherwise PowerCenter
  computes them as double. The generator warns when the mapping has such ports.
* An aggregate without `GROUP BY` returns one row in SQL even when no rows reach it. The mapping turns a NULL
  `COUNT` into 0 for that case. Whether PowerCenter's Aggregator emits a row at all for empty input is not
  documented; check it once on your server (see below).

## What each SQL construct becomes

| SQL | Mapping |
| --- | --- |
| table in FROM | source instance + Source Qualifier |
| WHERE / ON predicate on one table | Source Filter (native SQL), when it does not change outer-join semantics |
| other WHERE predicates | Filter |
| `[INNER/LEFT/RIGHT/FULL/CROSS] JOIN`, comma joins | Joiner (the preserved side is detail) |
| GROUP BY, aggregates, HAVING | Aggregator (+ Filter) |
| `COUNT/SUM/AVG(DISTINCT x)` | one sorted pipeline split into branches: main Aggregator + per argument a de-duplicating and an aggregating Aggregator, joined back with sorted-input Joiners on NULL-safe group keys |
| `ROW_NUMBER`, `RANK`, `DENSE_RANK`, `LAG`, `LEAD` (offset 0 to 100) | Sorter + Expression with variable ports |
| aggregate `OVER (PARTITION BY ...)` with no ORDER BY, or a frame `UNBOUNDED PRECEDING AND UNBOUNDED FOLLOWING` | Sorter + Expression that numbers the partitions; a sorted Aggregator per partition number, joined back with a sorted Joiner |
| `SUM/COUNT/AVG/MIN/MAX OVER (... ORDER BY ...)` (default `RANGE` frame) | running total per group of tied rows: a sorted Aggregator per tie group, an Expression that accumulates within the partition, joined back so tied rows share a value |
| `... ROWS BETWEEN UNBOUNDED PRECEDING AND CURRENT ROW` | running total row by row in the window Expression |
| `SUM/COUNT/AVG ... ROWS BETWEEN n PRECEDING AND CURRENT ROW` (n ≤ 100) | the previous n values kept in variable ports that shift each row |
| SELECT list | Expression |
| DISTINCT | Source Qualifier *Select Distinct*, or Aggregator |
| ORDER BY | Sorter; when the keys need NULLs placed differently (`NULLS FIRST` on one, `NULLS LAST` on another), each such key is preceded by a computed NULL-placement key |
| LIMIT / OFFSET / TOP / FETCH | Expression row counter + Filter |
| UNION ALL / UNION | Union (+ Aggregator) |
| INTERSECT / EXCEPT | Aggregators + Joiner (+ Filter) |
| CTEs, derived tables | compiled inline at each reference |
| `x IN (SELECT ...)` / `EXISTS` on a single table | inside that table's Source Filter; the subquery may only read source tables (not CTEs) |

Anything without a faithful equivalent is rejected with an error instead of being approximated. Examples are:

* `DISTINCT` over several expressions (`COUNT(DISTINCT a, b)`), scalar subqueries, non-equi outer joins, and
  unknown functions;
* conversions whose result the database decides by rules a mapping cannot reproduce: text converted to a date
  with no explicit format (write `TO_DATE(x, 'YYYY-MM-DD')`), `TRY_CAST` from text, arithmetic on text, and
  values of different kinds (text and numbers, dates and text) combined in a UNION, CASE, COALESCE or join key
  without an explicit `CAST`;
* `TIMESTAMPDIFF` in months or years, and in `postgres` a `CAST` of a floating-point value to an integer (which
  rounds half to even).

Informatica functions written directly in the SQL (`DECODE`, `IIF`, `TO_DATE`, `REG_MATCH`, `ADD_TO_DATE`, ...)
are passed through unchanged.

For window functions, the rejected cases are:

* frames that reach forward, such as `ROWS BETWEEN CURRENT ROW AND 2 FOLLOWING`;
* `RANGE n PRECEDING`;
* MIN/MAX over `ROWS n PRECEDING`;
* any aggregate other than SUM/COUNT/AVG/MIN/MAX in a running frame (MEDIAN, PERCENTILE, STDDEV and so on work
  only over a whole partition);
* `FILTER (WHERE ...)` on a running frame;
* `DISTINCT` inside `OVER`;
* `LAG` / `LEAD` with an offset that is not an integer literal, or is larger than 100.

All window functions follow the sorted row order of one pipeline. If the session uses partitioning, partition
it on the `PARTITION BY` columns at the window Sorter.

## Checking output

`main.py` checks every mapping it writes and exits with an error when a check fails. The same checks can be run
on any mapping XML:

```
python -m informatica.validate m_PROPERTY_ANALYTICS.xml --sources sources.sql --targets targets.sql
```

(add `--shared-folder` and the reference formats when the mapping was generated with them).

These are structural checks that mirror what the PowerCenter import validates: connectors and port directions,
every input port fed exactly once, port names and datatypes, expressions referring only to ports of their own
transformation, Joiner rules (master/detail, branches of one pipeline only with sorted input), rows sorted on
the keys of sorted-input Aggregators and Joiners, shortcuts, and source/target instances matching the catalog.
They do not parse or type-check expression text (function names, argument types), so an import into
PowerCenter remains the final check.

### In PowerCenter

Import a generated mapping into a test folder with `pmrep` (or the Designer's *Repository > Import Objects*),
using a control file that maps the folder written in the XML to the target folder:

```xml
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE IMPORTPARAMS SYSTEM "impcntl.dtd">
<IMPORTPARAMS CHECKIN_AFTER_IMPORT="NO">
    <FOLDERMAP SOURCEFOLDERNAME="MY_FOLDER" SOURCEREPOSITORYNAME="REP_DEV"
               TARGETFOLDERNAME="MY_FOLDER" TARGETREPOSITORYNAME="REP_DEV"/>
    <RESOLVECONFLICT>
        <TYPEOBJECT OBJECTTYPENAME="ALL" RESOLUTION="REPLACE"/>
    </RESOLVECONFLICT>
</IMPORTPARAMS>
```

```
pmrep connect -r REP_DEV -d <domain> -n <user> -x <password>
pmrep objectimport -i m_PROPERTY_ANALYTICS.xml -c import_control.xml
```

Then validate the mapping in the Designer and run it once against a known data set whose result you compare
with the query's. Do this once per kind of query you rely on, including an aggregate over an empty source.

Tests:

```
python -m unittest discover -s tests -t .
```
