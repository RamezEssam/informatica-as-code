CREATE TABLE dm_property(
	SK nvarchar(50) NOT NULL,
	AREA_NAME nvarchar(50) NOT NULL,
	DEVELOPER_NAME nvarchar(50) NOT NULL,
	PROPERTY_TYPE nvarchar(50) NOT NULL,
	FINISHING nvarchar(50) NULL,
	ID bigint NOT NULL,
	MAX_PRICE decimal(18,5) NULL,
	MIN_PRICE decimal(18,5) NULL,
	MIN_UNIT_AREA float null,
	MAX_UNIT_AREA float null,
	PAYMENT_PLAN_YEARS int null,
	PAYMENT_PLAN_DOWNPAYMENT decimal(18,5) NULL,
	PAYMENT_PLAN_SINGLE_INSTALLMENT_AMOUNT decimal(18,5) NULL,
	PAYMENT_PLAN_INSTALLMENT_FREQUENCY nvarchar(50),
	DELIVERY_DATE date,
	VALID_FROM datetime,
	IS_CURRENT BIT,
)

--####

CREATE TABLE domain_property(
	ID nvarchar(50) NOT NULL,
	AREA_NAME1 nvarchar(50) NOT NULL,
	DEVELOPER_NAME1 nvarchar(50) NOT NULL,
	PROPERTY_TYPE1 nvarchar(50) NOT NULL,
	FINISHING1 nvarchar(50) NULL,
	ID1 bigint NOT NULL,
	MAX_PRICE1 decimal(18,5) NULL,
	MIN_PRICE1 decimal(18,5) NULL,
	MIN_UNIT_AREA1 float null,
	MAX_UNIT_AREA1 float null,
	PAYMENT_PLAN_YEARS1 int null,
	PAYMENT_PLAN_DOWNPAYMENT1 decimal(18,5) NULL,
	PAYMENT_PLAN_SINGLE_INSTALLMENT_AMOUNT1 decimal(18,5) NULL,
	DELIVERY_DATE1 date,
	VALID_FROM1 datetime
)

--####

CREATE TABLE STG_ORDERS(
	ORDER_ID bigint NOT NULL,
	ORDER_DATE datetime NOT NULL,
	ORDER_AMOUNT decimal(18,5) NOT NULL
)

--####


CREATE TABLE STG_PRINTS(
	ORDER_ID bigint NOT NULL,
	ORDER_STATUS varchar(200) NOT NULL
)


--####

CREATE TABLE PROPERTY_ANALYTICS(

	ANALYSIS_DATE date,
	,AREA_NAME nvarchar(50) NULL,
	,DEVELOPER_NAME nvarchar(50) NULL,
	,PROPERTY_TYPE nvarchar(50) NULL,
	,FINISHING nvarchar(50) NULL,
	,total_units decimal(18,5) NULL,
	,total_inventory_value_M_EGP decimal(18,5) NULL,
	,avg_price_per_sqm decimal(18,5) NULL,
	,min_price_per_sqm decimal(18,5) NULL,
	,max_price_per_sqm decimal(18,5) NULL,
	,median_price_per_sqm decimal(18,5) NULL,
	,min_price_M decimal(18,5) NULL,
	,max_price_M decimal(18,5) NULL,
	,avg_price_M decimal(18,5) NULL,
	,median_price_M decimal(18,5) NULL,
	,price_spread_M decimal(18,5) NULL,
	,avg_installment_years decimal(18,5) NULL,
	,median_installment_years decimal(18,5) NULL,
	,avg_down_pct decimal(18,5) NULL,
	,median_down_pct decimal(18,5) NULL,
	,avg_monthly_installment decimal(18,5) NULL,
	,median_monthly_installment decimal(18,5) NULL,
	,avg_years_to_delivery decimal(18,5) NULL,
	,median_years_to_delivery decimal(18,5) NULL,
)
	
 
 
