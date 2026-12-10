CREATE VIEW dbo.active_cards AS
SELECT card_id, ISNULL(limit_amt, 0) AS limit_amt, DATEADD(day, -30, GETDATE()) AS since
FROM dbo.cards WHERE status = 'A'
GO
CREATE PROCEDURE dbo.block_card @card_id INT AS
BEGIN
  SET NOCOUNT ON;
  UPDATE dbo.cards SET status = 'B' WHERE card_id = @card_id;
  IF @@ROWCOUNT = 0
    RAISERROR('card not found', 16, 1);
END
GO
