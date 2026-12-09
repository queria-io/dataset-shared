{#
  The published name of a mart table drops what only dbt needs: the layer
  (mart_), the schema (plans_documents in plans is documents)
  and the dataset (tsukuba_parking in tsukuba is parking), so model files keep
  names unique in the project while tables read plans.documents.
  On for a project that sets `vars: {public_names: true}`; an explicit alias wins.
#}
{% macro generate_alias_name(custom_alias_name=none, node=none) -%}
  {%- if custom_alias_name -%}
    {{ custom_alias_name | trim }}
  {%- elif node.resource_type == 'model' and var('public_names', false) and 'mart' in node.fqn[:-1] -%}
    {{ public_table_name(node) }}
  {%- elif node.version -%}
    {{ node.name ~ "_v" ~ (node.version | replace(".", "_")) }}
  {%- else -%}
    {{ node.name }}
  {%- endif -%}
{%- endmacro %}

{% macro public_table_name(node) -%}
  {%- set schema = generate_schema_name(node.config.schema, node) | trim -%}
  {%- set prefixes = ['mart_', schema ~ '_', node.database ~ '_'] -%}
  {%- set ns = namespace(name=node.name) -%}
  {#- Prefixes may repeat in any order (ckan_mart_tsukuba_parking): strip until none is left. -#}
  {%- for _ in range(prefixes | length * 2) -%}
    {%- for prefix in prefixes -%}
      {%- if ns.name.startswith(prefix) and ns.name | length > prefix | length -%}
        {%- set ns.name = ns.name[prefix | length:] -%}
      {%- endif -%}
    {%- endfor -%}
  {%- endfor -%}
  {{ ns.name }}
{%- endmacro %}
