-- Source definitions in RepSvc / MappingAutomation (DBD: STAGING, Teradata),
-- copied from the folder's exports. Names and columns must match the repository exactly.

CREATE TABLE STG_ORDERS(
	CUS_ID varchar(50) NOT NULL PRIMARY KEY,
	AMT_TOTAL decimal(15,2) NULL,
	CUS_NAME varchar(100) NULL,
	STATUS varchar(20) NULL
);

CREATE TABLE STG_CUSTOMERS(
	CUS_ID varchar(50) NOT NULL PRIMARY KEY,
	AMT_TOTAL decimal(15,2) NULL,
	CUS_NAME varchar(100) NULL,
	STATUS varchar(20) NULL
);

CREATE TABLE STG_IFRS9_EGP_CORPORATE(
	CONT_LD varchar(150) NOT NULL PRIMARY KEY,
	CUS_ID varchar(50) NULL,
	AMT_TOTAL_OUT_USD decimal(30,8) NULL
);
