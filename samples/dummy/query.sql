select count(*) AS ROW_COUNT from (

	SELECT a.col_a, b.col_b, c.col_c
	FROM tbl_a a
	INNER JOIN tbl_b b
		on a.id = b.id
	INNER JOIN tbl_c c
		on a.sk = c.id
		
	WHERE a.START = 1
	and b.STATUS = 2
	AND c.COND = 3
)t

where t.col_a > 10
