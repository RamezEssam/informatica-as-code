-- Feature-coverage sample for RepSvc / MappingAutomation -> target DM_SUMMARY.
-- One row per customer (DM_SUMMARY.CUS_ID is the primary key).
WITH
-- UNION ALL and UNION (distinct) of three sources.
-- The single-table WHERE clauses (IN list, BETWEEN, LIKE) run as Source Filters.
all_customers AS (
    SELECT o.CUS_ID, o.CUS_NAME, o.STATUS, o.AMT_TOTAL
    FROM STG_ORDERS o
    WHERE o.STATUS IN ('OPEN', 'CLOSED')
    UNION ALL
    SELECT c.CUS_ID, c.CUS_NAME, c.STATUS, c.AMT_TOTAL
    FROM STG_CUSTOMERS c
    WHERE c.AMT_TOTAL BETWEEN 0 AND 1000000
    UNION
    SELECT i.CUS_ID, i.CONT_LD AS CUS_NAME, 'IFRS9' AS STATUS, CAST(i.AMT_TOTAL_OUT_USD AS DECIMAL(15, 2)) AS AMT_TOTAL
    FROM STG_IFRS9_EGP_CORPORATE i
    WHERE i.CONT_LD LIKE 'EG%'
),

-- EXCEPT: customers that are not inactive and never cancelled an order.
active_ids AS (
    SELECT c.CUS_ID FROM STG_CUSTOMERS c WHERE c.STATUS <> 'INACTIVE'
    EXCEPT
    SELECT o.CUS_ID FROM STG_ORDERS o WHERE o.STATUS = 'CANCELLED'
),

-- INTERSECT, SELECT DISTINCT on one table (Select Distinct on the Source Qualifier),
-- and a CTE that reads an earlier CTE.
ifrs_ids AS (
    SELECT DISTINCT i.CUS_ID FROM STG_IFRS9_EGP_CORPORATE i WHERE i.AMT_TOTAL_OUT_USD > 0
    INTERSECT
    SELECT a.CUS_ID FROM active_ids a
),

-- GROUP BY on an expression, aggregates, COUNT(DISTINCT) (split sorted pipeline),
-- a conditional aggregate, a percentile, HAVING, and an IN (subquery) that runs inside the Source Filter.
exposure AS (
    SELECT TRIM(i.CUS_ID) AS CUS_ID,
           SUM(i.AMT_TOTAL_OUT_USD) AS TOTAL_EXPOSURE,
           COUNT(*) AS CONTRACTS,
           COUNT(DISTINCT i.CONT_LD) AS DISTINCT_CONTRACTS,
           COUNT(*) FILTER (WHERE i.AMT_TOTAL_OUT_USD > 1000000) AS LARGE_CONTRACTS,
           PERCENTILE_CONT(0.9) WITHIN GROUP (ORDER BY i.AMT_TOTAL_OUT_USD) AS P90_EXPOSURE
    FROM STG_IFRS9_EGP_CORPORATE i
    WHERE i.CUS_ID IN (SELECT o.CUS_ID FROM STG_ORDERS o WHERE o.STATUS = 'OPEN')
    GROUP BY TRIM(i.CUS_ID)
    HAVING SUM(i.AMT_TOTAL_OUT_USD) > 0 AND COUNT(DISTINCT i.CONT_LD) >= 1
),

-- Window functions: ROW_NUMBER, LAG and DENSE_RANK on one partition, RANK on another ordering.
ranked AS (
    SELECT u.CUS_ID, u.CUS_NAME, u.STATUS, u.AMT_TOTAL,
           ROW_NUMBER() OVER (PARTITION BY u.CUS_ID ORDER BY u.AMT_TOTAL DESC) AS RN,
           LAG(u.AMT_TOTAL, 1, 0) OVER (PARTITION BY u.CUS_ID ORDER BY u.AMT_TOTAL DESC) AS PREV_AMT,
           DENSE_RANK() OVER (PARTITION BY u.CUS_ID ORDER BY u.AMT_TOTAL DESC) AS AMT_DENSE_RANK,
           RANK() OVER (ORDER BY u.AMT_TOTAL DESC) AS GLOBAL_RANK
    FROM all_customers u
)

SELECT
    r.CUS_ID,
    -- CASE, COALESCE, NULLIF, arithmetic and CAST
    CAST(
        COALESCE(e.TOTAL_EXPOSURE, 0)
        + CASE WHEN r.PREV_AMT > 0 THEN r.AMT_TOTAL - r.PREV_AMT ELSE r.AMT_TOTAL END
        + COALESCE(e.P90_EXPOSURE / NULLIF(m.MAX_AMT, 0), 0)
      AS DECIMAL(30, 8)) AS TOTAL_AMT,
    -- string functions, concatenation and a simple CASE
    CAST(
        UPPER(TRIM(COALESCE(c.CUS_NAME, r.CUS_NAME)))
        || CASE e.LARGE_CONTRACTS WHEN 0 THEN '' ELSE ' *' END
      AS VARCHAR(100)) AS CUS_NAME_UPPER
FROM ranked r
-- INNER JOIN with a set-operation result
JOIN ifrs_ids f
    ON f.CUS_ID = r.CUS_ID
-- LEFT JOIN with an extra condition on the null-supplying side (filters exposure before the join)
LEFT JOIN exposure e
    ON e.CUS_ID = r.CUS_ID AND e.CONTRACTS >= 1
-- LEFT JOIN with a condition on the preserved side (kept as a guard on the join key)
-- and one on the physical table (pushed into its Source Filter)
LEFT JOIN STG_CUSTOMERS c
    ON c.CUS_ID = r.CUS_ID AND r.AMT_DENSE_RANK = 1 AND c.STATUS LIKE 'A%'
-- CROSS JOIN with a one-row aggregate
CROSS JOIN (SELECT MAX(o.AMT_TOTAL) AS MAX_AMT FROM STG_ORDERS o) m
-- conditions across tables and on null-supplying tables become a Filter after the joins
WHERE r.RN = 1
  AND r.AMT_TOTAL <= m.MAX_AMT
  AND COALESCE(c.STATUS, 'N/A') <> 'BLOCKED'
  AND r.GLOBAL_RANK BETWEEN 1 AND 100000
-- ORDER BY a hidden expression, then LIMIT / OFFSET
ORDER BY COALESCE(e.TOTAL_EXPOSURE, 0) DESC, r.CUS_ID
LIMIT 5000 OFFSET 0
