.LOGON tdprod/etl_user,;
.SET ERROROUT STDOUT;
CREATE VIEW risk.recent_tx AS
SEL t.acct_id, t.amount, t.tx_date,
    ZEROIFNULL(t.fee) AS fee
FROM risk.transactions t
WHERE t.tx_date > CURRENT_DATE - 30
QUALIFY ROW_NUMBER() OVER (PARTITION BY t.acct_id ORDER BY t.tx_date DESC) <= 5;
.IF ERRORCODE <> 0 THEN .QUIT 8;
COLLECT STATISTICS ON risk.transactions COLUMN (acct_id);
.LOGOFF;
.QUIT 0;
