{% set cols = ['a','b'] %}
select {{ cols | join(', ') }} from {% if target.name == 'prod' %} prod.t {% else %} dev.t {% endif %} where
