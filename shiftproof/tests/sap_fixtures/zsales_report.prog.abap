REPORT zsales_report.

TABLES: vbak.
SELECT-OPTIONS: s_vkorg FOR vbak-vkorg,
                s_erdat FOR vbak-erdat.
PARAMETERS: p_auart TYPE vbak-auart DEFAULT 'TA'.

DATA: lt_orders TYPE STANDARD TABLE OF vbak,
      lt_items  TYPE STANDARD TABLE OF vbap,
      ls_order  TYPE vbak.

START-OF-SELECTION.
  AUTHORITY-CHECK OBJECT 'V_VBAK_VKO' ID 'VKORG' FIELD '1000' ID 'ACTVT' FIELD '03'.

  " Orders of the period
  SELECT vbeln erdat vkorg netwr waerk
    FROM vbak
    INTO CORRESPONDING FIELDS OF TABLE lt_orders
    WHERE vkorg IN s_vkorg
      AND erdat IN s_erdat
      AND auart EQ p_auart
      AND faksk IS INITIAL.

  IF lt_orders IS NOT INITIAL.
    SELECT vbeln, posnr, matnr, kwmeng, netwr
      FROM vbap
      FOR ALL ENTRIES IN @lt_orders
      WHERE vbeln = @lt_orders-vbeln
      INTO TABLE @DATA(lt_vbap).
  ENDIF.

  SELECT SINGLE * FROM vbak INTO @ls_order WHERE vbeln = @ls_order-vbeln.

  SELECT FROM vbak AS h
    INNER JOIN vbap AS i ON h~vbeln = i~vbeln
    LEFT OUTER JOIN kna1 AS k ON k~kunnr = h~kunnr
    FIELDS h~kunnr, k~name1, SUM( i~netwr ) AS total, division( SUM( i~kwmeng ), COUNT(*), 2 ) AS avg_qty
    WHERE h~erdat >= @sy-datum
    GROUP BY h~kunnr, k~name1
    ORDER BY total DESCENDING
    INTO TABLE @DATA(lt_top)
    UP TO 10 ROWS.

  LOOP AT lt_top INTO DATA(ls_top).
    WRITE: / ls_top-kunnr, ls_top-total.
  ENDLOOP.

  UPDATE zsales_flag SET processed = @abap_true, changed_on = @sy-datum WHERE vbeln IN @s_vkorg.
