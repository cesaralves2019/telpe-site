{{ config(materialized='view') }}
-- orders cleaned
select
    order_id,
    customer_id,
    try_to_date(created_at::varchar) as created_on,
    amount_cents / 100 as amount,
    iff(status = 'X', null, status) as status,
    '{{ var("region", "eu") }}' as region
from {{ ref('raw_orders') }}
