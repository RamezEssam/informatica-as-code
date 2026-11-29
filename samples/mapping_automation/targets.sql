-- Target definitions in RepSvc / MappingAutomation (Teradata).

CREATE TABLE DM_SUMMARY(
	CUS_ID varchar(50) NOT NULL PRIMARY KEY,
	TOTAL_AMT decimal(30,8) NULL,
	CUS_NAME_UPPER varchar(100) NULL
);

CREATE TABLE DM_IFRS9_EGP_CORPORATE(
	CONT_LD varchar(150) NOT NULL PRIMARY KEY,
	CUS_ID varchar(50) NULL,
	AMT_TOTAL_OUT_USD decimal(30,8) NULL
);
