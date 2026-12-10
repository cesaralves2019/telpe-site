{{ config(materialized='incremental', unique_key='day') }}

select
    date_trunc('day', created_on) as day,
    count(*) as orders,
    {{ safe_div('sum(amount)', 'count(*)') }} as avg_amount,
    {{ cents_to_dollars('sum(amount) * 100') }} as total
from {{ ref('stg_orders') }}
{% if is_incremental() %}
where created_on > (select max(day) from {{ this }})
{% endif %}
group by 1
