-- Dummy source definitions for samples/dummy/query.sql

CREATE TABLE TBL_A(
	ID int NOT NULL PRIMARY KEY,
	SK int NULL,
	COL_A int NULL,
	START int NULL
);

CREATE TABLE TBL_B(
	ID int NOT NULL PRIMARY KEY,
	COL_B varchar(100) NULL,
	STATUS int NULL
);

CREATE TABLE TBL_C(
	ID int NOT NULL PRIMARY KEY,
	COL_C varchar(100) NULL,
	COND int NULL
);
