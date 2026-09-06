with cte as (
	select a, b, c
	FROM STG_ORDERS a
	LEFT JOIN STG_PRINTS b
		on a.ID = b.ORDER_ID
		AND a.STATUS = "Complete"
	WHERE a.ORDER_DATE BETWEEN '20260101' and '20260530'
)


select
	CURRENT_DATE as analysis_date
	,cte.b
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
	,ROUND(AVG("PAYMENT_PLAN_SINGLE_INSTALLMENT_AMOUNT"  * "INSTALLMENT_FREQUENCY_RATIO" / 12),2) avg_monthly_installment
	,ROUND(PERCENTILE_CONT(0.5) WITHIN GROUP(ORDER BY"PAYMENT_PLAN_SINGLE_INSTALLMENT_AMOUNT"  * "INSTALLMENT_FREQUENCY_RATIO")::NUMERIC,2) median_monthly_installment
	,ROUND(AVG(((case when "DELIVERY_DATE" < CURRENT_DATE then CURRENT_DATE else "DELIVERY_DATE" end)::DATE - "VALID_FROM"::date) / 365.0), 1) AS avg_years_to_delivery
	,ROUND(PERCENTILE_CONT(0.5) WITHIN GROUP (ORDER BY (((case when "DELIVERY_DATE" < CURRENT_DATE then CURRENT_DATE else "DELIVERY_DATE" end)::DATE - "VALID_FROM"::date) / 365.0))::NUMERIC, 1) AS median_years_to_delivery
	
FROM 
(
	select "AREA_NAME", "DEVELOPER_NAME","PROPERTY_TYPE","FINISHING","ID","MAX_PRICE","MIN_PRICE","MAX_PRICE","MIN_UNIT_AREA","MAX_UNIT_AREA","PAYMENT_PLAN_YEARS","PAYMENT_PLAN_DOWNPAYMENT","PAYMENT_PLAN_SINGLE_INSTALLMENT_AMOUNT","DELIVERY_DATE","VALID_FROM",
		case 
			when "PAYMENT_PLAN_INSTALLMENT_FREQUENCY" = 'quarterly' then 4.0
			when "PAYMENT_PLAN_INSTALLMENT_FREQUENCY" = 'one-time' then 1.0
			when "PAYMENT_PLAN_INSTALLMENT_FREQUENCY" = 'annually' then 1.0
			when "PAYMENT_PLAN_INSTALLMENT_FREQUENCY" = 'semi-annually' then 2.0
			when "PAYMENT_PLAN_INSTALLMENT_FREQUENCY" = 'monthly' then 12.0
		end "INSTALLMENT_FREQUENCY_RATIO"
	from dm_property tbl_p
	LEFT JOIN domain_property dm_p
		on tbl_p.SK = dm_p.ID
	where "IS_CURRENT"
)p

LEFT JOIN cte
	on p.ID = cte.a
GROUP BY p."AREA_NAME",p."DEVELOPER_NAME",p."PROPERTY_TYPE", p."FINISHING", cte.b