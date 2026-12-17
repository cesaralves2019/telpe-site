CLASS zcl_sales_amdp DEFINITION PUBLIC FINAL CREATE PUBLIC.
  PUBLIC SECTION.
    INTERFACES if_amdp_marker_hdb.
    CLASS-METHODS get_open_items
      IMPORTING VALUE(iv_client) TYPE mandt
                VALUE(iv_date)   TYPE dats
      EXPORTING VALUE(et_items)  TYPE tt_items.
ENDCLASS.

CLASS zcl_sales_amdp IMPLEMENTATION.
  METHOD get_open_items BY DATABASE PROCEDURE FOR HDB LANGUAGE SQLSCRIPT
                        OPTIONS READ-ONLY
                        USING vbak vbap.
    lt_heads = SELECT vbeln, kunnr, erdat
                 FROM vbak
                WHERE mandt = SESSION_CONTEXT('CLIENT')
                  AND erdat <= :iv_date;

    et_items = SELECT h.vbeln, h.kunnr, i.posnr,
                      IFNULL(i.netwr, 0) AS netwr,
                      DAYS_BETWEEN(TO_DATE(h.erdat, 'YYYYMMDD'), CURRENT_DATE) AS age_days,
                      NDIV0(i.netwr, i.kwmeng) AS unit_price
                 FROM :lt_heads AS h
                 INNER JOIN vbap AS i ON i.vbeln = h.vbeln AND i.mandt = :iv_client
                WHERE i.abgru = '';
  ENDMETHOD.
ENDCLASS.
