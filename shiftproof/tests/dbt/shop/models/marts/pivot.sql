select
  customer_id,
  {% for s in ['A','B'] %}
  sum(case when status = '{{ s }}' then 1 else 0 end) as n_{{ s }}{% if not loop.last %},{% endif %}
  {% endfor %}
from {{ ref('stg_orders') }}
group by 1
