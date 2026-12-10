{% macro cents_to_dollars(col) %}
    round({{ col }} / 100, 2)
{% endmacro %}

{% macro safe_div(a, b) %}
    {{ return(adapter.dispatch('safe_div')(a, b)) }}
{% endmacro %}

{% macro snowflake__safe_div(a, b) %}
    div0({{ a }}, {{ b }})
{% endmacro %}
