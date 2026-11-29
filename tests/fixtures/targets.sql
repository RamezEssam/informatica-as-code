CREATE TABLE PROPERTY_ANALYTICS(
	analysis_date datetime not null,
	ORDER_STATUS varchar(200) not null,
	AREA_NAME varchar(200) not null,
	DEVELOPER_NAME varchar(200) not null,
	PROPERTY_TYPE varchar(200) not null,
	FINISHING varchar(200) not null,
	total_units bigint null,
	total_inventory_value_M_EGP decimal(30,8) null,
	avg_price_per_sqm decimal(30,8) null,
	min_price_per_sqm decimal(30,8) null,
	max_price_per_sqm decimal(30,8) null,
	median_price_per_sqm decimal(30,8) null,
	min_price_M decimal(30,8) null,
	max_price_M decimal(30,8) null,
	avg_price_M decimal(30,8) null,
	median_price_M decimal(30,8) null,
	price_spread_M decimal(30,8) null,
	avg_installment_years decimal(30,8) null,
	median_installment_years decimal(30,8) null,
	avg_down_pct decimal(30,8) null,
	median_down_pct decimal(30,8) null,
	avg_monthly_installment decimal(30,8) null,
	median_monthly_installment decimal(30,8) null,
	avg_years_to_delivery decimal(30,8) null,
	median_years_to_delivery decimal(30,8) null
)
--####

CREATE TABLE ORDERS_OUT(
	ORDER_ID bigint NULL,
	ORDER_STATUS varchar(200) NULL,
	ORDER_AMOUNT decimal(18,5) NULL,
	ORDER_DATE datetime NULL,
	CNT bigint NULL,
	TOTAL decimal(30,8) NULL,
	RN bigint NULL,
	PREV_AMOUNT decimal(18,5) NULL,
	LABEL varchar(100) NULL
)
