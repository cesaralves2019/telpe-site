@AbapCatalog.sqlViewName: 'ZVSALESITEM'
@AbapCatalog.compiler.compareFilter: true
@AccessControl.authorizationCheck: #CHECK
@EndUserText.label: 'Sales order items'
define view Z_I_SalesItem
  with parameters p_date : abap.dats
  as select from vbap as i
    inner join vbak as h on h.vbeln = i.vbeln
  association [0..1] to kna1 as _Customer on $projection.SoldTo = _Customer.kunnr
  association [0..*] to makt as _Text on $projection.Material = _Text.matnr
{
  key i.vbeln as SalesOrder,
  key i.posnr as Item,
      h.kunnr as SoldTo,
      i.matnr as Material,
      _Customer.name1 as CustomerName,
      _Text[ spras = $session.system_language ].maktx as MaterialText,
      @Semantics.amount.currencyCode: 'Currency'
      cast( i.netwr as abap.dec( 15, 2 ) ) as NetAmount,
      h.waerk as Currency,
      concat( i.vbeln, i.posnr ) as ItemKey,
      dats_days_between( h.erdat, $parameters.p_date ) as AgeDays,
      case when i.abgru = '' then 'OPEN' else 'REJECTED' end as Status,
      _Customer
}
where h.auart = 'TA' and h.erdat <= $parameters.p_date

@Analytics.dataCategory: #CUBE
define view entity Z_C_SalesCube as select from Z_I_SalesItem( p_date: $session.system_date ) {
  key SalesOrder,
  SoldTo,
  Currency,
  @Aggregation.default: #SUM
  NetAmount,
  @Aggregation.default: #SUM
  AgeDays
}

define transient view entity Z_Q_Sales
  provider contract analytical_query
  as projection on Z_C_SalesCube
{
  @AnalyticsDetails.query.axis: #ROWS
  SoldTo,
  @AnalyticsDetails.query.axis: #FREE
  Currency,
  NetAmount,
  @Aggregation.default: #FORMULA
  @EndUserText.label: 'Average age'
  $projection.AgeDays / $projection.NetAmount as Ratio,
  @Aggregation.default: #SUM
  case when Currency = 'EUR' then NetAmount end as NetEur
}
