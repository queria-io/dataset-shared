{#
  incremental の作り方 replace_partitions。モデルは毎回すべての行を作り、前の版と分割
  (partitioned_by の値) ごとに行数と行のハッシュの合計を比べ、違う分割だけを消して入れ直す。
  変わらない分割のデータファイルは前の版のものをそのまま使う。

  列の名前・並び・型が前の版と違うときは、すべての分割を書き直す (dbt の --full-refresh と同じ)。

  モデルに materialized='incremental'・incremental_strategy='replace_partitions'・partitioned_by を付ける。
#}
{% macro get_incremental_replace_partitions_sql(arg_dict) %}
  {%- set target = arg_dict['target_relation'] -%}
  {%- set source = arg_dict['temp_relation'] -%}
  {%- set parts = replace_partitions_expressions() -%}
  {%- set columns = arg_dict['dest_columns'] | map(attribute='name') | list -%}
  {#- 列の名前・並び・型が前の版と違うときは、分割ごとに比べられないので、テーブルを作り直す -#}
  {%- if replace_partitions_shape(arg_dict['dest_columns']) != replace_partitions_shape(adapter.get_columns_in_relation(source)) -%}
    {%- set rebuild -%}
      drop table {{ target }};
      {{ create_table_as(False, target, 'select * from ' ~ source, partitioned_by=parts | join(', ')) }}
    {%- endset -%}
    {{ return(rebuild) }}
  {%- endif -%}
  {%- set quoted = columns | map('replace', '"', '""') | list -%}
  {%- set cols_csv = '"' ~ quoted | join('", "') ~ '"' -%}
  {%- set changed = '__replace_partitions_' ~ target.identifier -%}
  {%- set matches -%}
    {%- for part in parts %}c.__p{{ loop.index0 }} is not distinct from ({{ part }}){{ ' and ' if not loop.last }}{% endfor -%}
  {%- endset -%}

  create or replace temporary table "{{ changed }}" as
  with
    old_parts as (
      select {% for part in parts %}({{ part }}) as __p{{ loop.index0 }}, {% endfor %}count(*) as n, sum(hash({{ cols_csv }})) as h
      from {{ target }}
      group by all
    ),
    new_parts as (
      select {% for part in parts %}({{ part }}) as __p{{ loop.index0 }}, {% endfor %}count(*) as n, sum(hash({{ cols_csv }})) as h
      from {{ source }}
      group by all
    )
  select {% for part in parts %}coalesce(o.__p{{ loop.index0 }}, n.__p{{ loop.index0 }}) as __p{{ loop.index0 }}{{ ', ' if not loop.last }}{% endfor %}
  from old_parts as o
  full join new_parts as n
    on {% for part in parts %}o.__p{{ loop.index0 }} is not distinct from n.__p{{ loop.index0 }}{{ ' and ' if not loop.last }}{% endfor %}
  where o.n is distinct from n.n or o.h is distinct from n.h;

  delete from {{ target }}
  where exists (select 1 from "{{ changed }}" as c where {{ matches }});

  insert into {{ target }} ({{ cols_csv }})
  select {{ cols_csv }}
  from {{ source }}
  where exists (select 1 from "{{ changed }}" as c where {{ matches }});

  drop table "{{ changed }}"
{% endmacro %}


{#- partitioned_by (無ければ partition_by) の式の並び。dbt-duckdb と同じく文字列か並びを受ける -#}
{% macro replace_partitions_expressions() %}
  {%- set raw = config.get('partitioned_by') or config.get('partition_by') -%}
  {%- if raw is string -%}
    {%- set raw = raw.split(',') -%}
  {%- endif -%}
  {%- set parts = (raw or []) | map('trim') | reject('equalto', '') | list -%}
  {%- if parts | length == 0 -%}
    {% do exceptions.raise_compiler_error(
      "replace_partitions: " ~ this ~ " has no partitioned_by. Replacing partitions needs the table split into them."
    ) %}
  {%- endif -%}
  {{ return(parts) }}
{% endmacro %}


{#- 列の名前 (小文字) と型の並び。前のバージョンとモデルの作るテーブルを比べる。
    DuckLake は GEOMETRY の座標参照系を残さないので、座標参照系は比べない -#}
{% macro replace_partitions_shape(columns) %}
  {%- set shape = [] -%}
  {%- for column in columns -%}
    {%- do shape.append((column.name | lower, modules.re.sub("geometry\('[^']*'\)", "geometry", column.data_type | lower))) -%}
  {%- endfor -%}
  {{ return(shape) }}
{% endmacro %}
