CLASS lcl_transform IMPLEMENTATION.
  METHOD start_routine.
    DELETE SOURCE_PACKAGE WHERE /bic/zstatus = 'X' OR doc_type CP 'Z*'.
  ENDMETHOD.

  METHOD end_routine.
    TYPES: BEGIN OF ty_mat, material TYPE /bi0/oimaterial, matl_group TYPE /bi0/oimatl_group, END OF ty_mat.
    DATA: lt_mat TYPE STANDARD TABLE OF ty_mat,
          ls_mat TYPE ty_mat.
    FIELD-SYMBOLS: <result_fields> TYPE _ty_s_tg_1.

    IF RESULT_PACKAGE IS NOT INITIAL.
      SELECT material matl_group FROM /bi0/pmaterial
        INTO TABLE lt_mat
        FOR ALL ENTRIES IN RESULT_PACKAGE
        WHERE material = RESULT_PACKAGE-material
          AND objvers = 'A'.
      SORT lt_mat BY material.
    ENDIF.

    LOOP AT RESULT_PACKAGE ASSIGNING <result_fields>.
      READ TABLE lt_mat INTO ls_mat WITH KEY material = <result_fields>-material BINARY SEARCH.
      IF sy-subrc = 0.
        <result_fields>-matl_group = ls_mat-matl_group.
      ELSE.
        <result_fields>-matl_group = 'UNKNOWN'.
      ENDIF.
      <result_fields>-calmonth = <result_fields>-calday(6).
      <result_fields>-amount = <result_fields>-quantity * <result_fields>-price.
    ENDLOOP.
  ENDMETHOD.

  METHOD compute_0doc_key.
    CONCATENATE SOURCE_FIELDS-doc_number SOURCE_FIELDS-doc_item INTO RESULT SEPARATED BY '-'.
  ENDMETHOD.
ENDCLASS.
