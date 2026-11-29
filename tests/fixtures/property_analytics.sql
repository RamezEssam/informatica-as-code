with cte as (
	select a.ORDER_ID, a.ORDER_DATE, b.ORDER_STATUS
	FROM STG_ORDERS a
	LEFT JOIN STG_PRINTS b
		on a.ORDER_ID = b.ORDER_ID
		AND b.ORDER_STATUS = 'Complete'
	WHERE a.ORDER_DATE BETWEEN '20260101' and '20260530'
)


select
	CURRENT_DATE as analysis_date
	,cte.ORDER_STATUS
	,p."AREA_NAME"
	,p."DEVELOPER_NAME"
	,p."PROPERTY_TYPE"
	,p."FINISHING"
	,COUNT(p."ID") as total_units
	,ROUND(SUM(p."MAX_PRICE" + p."MIN_PRICE" / 2) / 1e6, 2) as total_inventory_value_M_EGP
	,ROUND(AVG((p."MAX_PRICE" + p."MIN_PRICE") / 2.0/ NULLIF(("MIN_UNIT_AREA" + "MAX_UNIT_AREA") / 2.0, 0)), 0) avg_price_per_sqm
	,ROUND(MIN((p."MAX_PRICE" + p."MIN_PRICE") / 2.0/ NULLIF(("MIN_UNIT_AREA" + "MAX_UNIT_AREA") / 2.0, 0)), 0)  AS min_price_per_sqm
	,ROUND(MAX((p."MAX_PRICE" + p."MIN_PRICE") / 2.0 / NULLIF(("MIN_UNIT_AREA" + "MAX_UNIT_AREA") / 2.0, 0)), 0)  AS max_price_per_sqm
	,ROUND(PERCENTILE_CONT(0.5) WITHIN GROUP (ORDER BY (p."MAX_PRICE" + p."MIN_PRICE") / 2.0 / NULLIF(("MIN_UNIT_AREA" + "MAX_UNIT_AREA") / 2.0, 0))::NUMERIC, 0)     AS median_price_per_sqm
	,ROUND(MIN((p."MAX_PRICE" + p."MIN_PRICE") / 2.0) / 1e6, 2)  AS min_price_M
	,ROUND(MAX((p."MAX_PRICE" + p."MIN_PRICE") / 2.0) / 1e6, 2)  AS max_price_M
	,ROUND(AVG((p."MAX_PRICE" + p."MIN_PRICE") / 2.0) / 1e6, 2)  AS avg_price_M
	,ROUND(PERCENTILE_CONT(0.5) WITHIN GROUP (ORDER BY (p."MAX_PRICE" + p."MIN_PRICE") / 2.0 / 1e6)::NUMERIC, 2)   median_price_M
	,ROUND((MAX((p."MAX_PRICE" + p."MIN_PRICE") / 2.0) - MIN(p."MIN_PRICE")) / 1e6, 2) AS price_spread_M
	,ROUND(AVG(p."PAYMENT_PLAN_YEARS"), 1) avg_installment_years
	,ROUND(PERCENTILE_CONT(0.5) WITHIN GROUP (ORDER BY p."PAYMENT_PLAN_YEARS")::NUMERIC, 2) median_installment_years
	,ROUND(AVG(p."PAYMENT_PLAN_DOWNPAYMENT" / NULLIF((p."MAX_PRICE" + p."MIN_PRICE") / 2.0,0) * 100), 1) AS avg_down_pct
	,ROUND(PERCENTILE_CONT(0.5) WITHIN GROUP (ORDER BY p."PAYMENT_PLAN_DOWNPAYMENT" / NULLIF((p."MAX_PRICE" + p."MIN_PRICE") / 2.0,0) * 100)::NUMERIC, 2) median_down_pct
	,ROUND(AVG(p."PAYMENT_PLAN_SINGLE_INSTALLMENT_AMOUNT"  * p."INSTALLMENT_FREQUENCY_RATIO" / 12),2) avg_monthly_installment
	,ROUND(PERCENTILE_CONT(0.5) WITHIN GROUP(ORDER BY p."PAYMENT_PLAN_SINGLE_INSTALLMENT_AMOUNT"  * p."INSTALLMENT_FREQUENCY_RATIO")::NUMERIC,2) median_monthly_installment
	,ROUND(AVG(((case when "DELIVERY_DATE" < CURRENT_DATE then CURRENT_DATE else p."DELIVERY_DATE" end)::DATE - p."VALID_FROM"::date) / 365.0), 1) AS avg_years_to_delivery
	,ROUND(PERCENTILE_CONT(0.5) WITHIN GROUP (ORDER BY (((case when p."DELIVERY_DATE" < CURRENT_DATE then CURRENT_DATE else p."DELIVERY_DATE" end)::DATE - p."VALID_FROM"::date) / 365.0))::NUMERIC, 1) AS median_years_to_delivery
	
FROM 
(
	select DISTINCT tbl_p."AREA_NAME", tbl_p."DEVELOPER_NAME",tbl_p."PROPERTY_TYPE",tbl_p."FINISHING",tbl_p."ID",tbl_p."MAX_PRICE",tbl_p."MIN_PRICE",tbl_p."MIN_UNIT_AREA",tbl_p."MAX_UNIT_AREA",tbl_p."PAYMENT_PLAN_YEARS",tbl_p."PAYMENT_PLAN_DOWNPAYMENT",tbl_p."PAYMENT_PLAN_SINGLE_INSTALLMENT_AMOUNT",tbl_p."DELIVERY_DATE",tbl_p."VALID_FROM",
		case 
			when tbl_p."PAYMENT_PLAN_INSTALLMENT_FREQUENCY" = 'quarterly' then 4.0
			when tbl_p."PAYMENT_PLAN_INSTALLMENT_FREQUENCY" = 'one-time' then 1.0
			when tbl_p."PAYMENT_PLAN_INSTALLMENT_FREQUENCY" = 'annually' then 1.0
			when tbl_p."PAYMENT_PLAN_INSTALLMENT_FREQUENCY" = 'semi-annually' then 2.0
			when tbl_p."PAYMENT_PLAN_INSTALLMENT_FREQUENCY" = 'monthly' then 12.0
		end "INSTALLMENT_FREQUENCY_RATIO"
	from dm_property tbl_p
	LEFT JOIN domain_property dm_p
		on tbl_p.ID = dm_p.ID1
	where tbl_p."IS_CURRENT" = 1
)p

LEFT JOIN cte
	on p.ID = cte.ORDER_ID
GROUP BY p."AREA_NAME",p."DEVELOPER_NAME",p."PROPERTY_TYPE", p."FINISHING", cte.ORDER_STATUS
