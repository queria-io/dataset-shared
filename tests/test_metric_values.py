"""metric_values.py のテスト。

実行: python -m unittest discover -s tests
"""

import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

import metric_values

TABLE = """
columns:
  - {name: area_code}
  - {name: area_name}
  - {name: time}
  - {name: time_name}
  - {name: value}
metrics:
  - {name: rate, expr: "avg(value) filter (where kind = 'a')"}
annotations:
  queria:
    metrics:
      rate:
        title: {ja: 率, en: Rate}
        unit: {ja: "%", en: "%"}
        where: "kind = 'a'"
        time: {column: time, label: time_name}
        by: [{column: area_code, label: area_name}]
        default: {area_code: "00000"}
        chart: [trend]
"""


def repo(table: str) -> Path:
    root = Path(tempfile.mkdtemp())
    (root / "dbt_project.yml").write_text('name: "stats"\n')
    path = root / "models" / "labor" / "mart" / "mart_labor_rates.tabledoc.yml"
    path.parent.mkdir(parents=True)
    path.write_text(table)
    return root


class OssieTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = root = Path(tmp.name)
        (root / "dbt_project.yml").write_text("name: stats")
        (root / "models").mkdir()
        table = TABLE.split("metrics:", 1)[0] + "annotations:" + TABLE.split("annotations:")[1]
        table = table.replace("        where: \"kind = 'a'\"\n", "")
        (root / "models/note.fdl.md").write_text("---\ntable: labor.rates\n" + table + "---\nGuide")
        self.field = {"name": "src_rate", "expression": {"sql": '"value"'}}
        self.metric = {"name": "rate", "expression": {"sql": "AVG(src_rate)"}}
        self.dataset = {
            "name": "labor__rates",
            "source": {"kind": "table", "identifier": ["labor", "rates"]},
            "fields": [self.field],
            "metrics": [self.metric],
        }

    def read(self, path="example.ossie.yml", **options):
        resource = {"name": "model", "path": path, **options}
        (self.root / "datapackage.json").write_text(json.dumps({"resources": [resource]}))
        if ".." not in path:
            model = {"version": "0.3.0.dev0", "name": "stats", "datasets": [self.dataset]}
            (self.root / path).write_text(json.dumps(model))
        [number] = metric_values.numbers(self.root)
        return number

    def test_resolves_table_and_field(self):
        for number in (self.read(), self.read("model", mediatype="application/vnd.ossie+json")):
            self.assertEqual(metric_values.problems(number), [])
            self.assertIn("avg(value)", metric_values.latest(number))
            self.assertIn("FROM stats.labor.rates", metric_values.latest(number))

    def test_other_source_cannot_supply_same_name(self):
        self.dataset["source"]["identifier"][0] = "other"
        self.assertIsNone(self.read()["metric"])

    def test_ambiguous(self):
        self.dataset["metrics"].append(self.metric)
        with self.assertRaisesRegex(ValueError, "Ambiguous"):
            self.read()

    def test_no_arbitrary_sql(self):
        self.field["expression"]["sql"] = "value + 1"
        with self.assertRaisesRegex(ValueError, "declared column"):
            self.read()
        self.metric["expression"]["sql"] = "sum(src_rate) FROM other"
        with self.assertRaisesRegex(ValueError, "Unsupported"):
            self.read()

    def test_rejects_escape(self):
        with self.assertRaisesRegex(ValueError, "local Ossie"):
            self.read("../other.ossie.yaml")


class MetricValuesTest(unittest.TestCase):
    def test_reads_the_number_and_its_table(self):
        [number] = metric_values.numbers(repo(TABLE))
        self.assertEqual(number["table"], "stats.labor.rates")
        self.assertEqual(metric_values.problems(number), [])

    def test_sql_fixes_the_default_and_keeps_the_newest_period(self):
        [number] = metric_values.numbers(repo(TABLE))
        statement = metric_values.latest(number)
        self.assertIn("avg(value) filter (where kind = 'a') AS value", statement)
        self.assertIn("WHERE (kind = 'a') AND area_code = '00000'", statement)
        self.assertIn("ORDER BY period DESC) = 1", statement)

    def test_without_default_each_by_value_gets_a_row(self):
        [number] = metric_values.numbers(repo(TABLE.replace('        default: {area_code: "00000"}\n', "")))
        statement = metric_values.latest(number)
        self.assertIn("SELECT area_code, area_name, time AS period", statement)
        self.assertIn("PARTITION BY area_code", statement)
        self.assertIn("GROUP BY area_code, area_name, time, time_name", statement)

    def test_rollup_computes_every_height(self):
        table = TABLE.replace('        default: {area_code: "00000"}\n', "").replace(
            "by: [{column: area_code, label: area_name}]", "rollup: [{column: area_code, label: area_name}]"
        )
        [number] = metric_values.numbers(repo(table))
        self.assertEqual(metric_values.problems(number), [])
        self.assertIn("GROUP BY time, time_name, ROLLUP((area_code, area_name))", metric_values.sql(number))

    def test_series_has_the_default_row_and_one_open_column_each(self):
        [number] = metric_values.numbers(repo(TABLE))
        fixed, opened = metric_values.all_series(number)
        self.assertIn("concat_ws('|', 'stats.labor.rates.rate', '00000') AS value_key", fixed)
        self.assertIn("coalesce(CAST(area_code AS VARCHAR), '')", opened)
        self.assertIn("json_object('area_code', area_code, 'area_name', area_name)", opened)
        self.assertIn("ORDER BY period)[-120:] AS series", opened)

    def test_where_must_be_in_the_expression(self):
        [number] = metric_values.numbers(repo(TABLE.replace("where kind = 'a'", "where kind = 'b'")))
        self.assertEqual(len(metric_values.problems(number)), 1)

    def test_scale_multiplies_the_value(self):
        [number] = metric_values.numbers(repo(TABLE.replace("        chart: [trend]", "        scale: 1000\n        chart: [trend]")))
        self.assertEqual(metric_values.problems(number), [])
        self.assertIn("(avg(value) filter (where kind = 'a')) * 1000 AS value", metric_values.sql(number))

    def test_unit_columns_go_with_each_value(self):
        table = TABLE.replace('unit: {ja: "%", en: "%"}', "unit: {columns: {ja: time_name, en: time_name}}")
        [number] = metric_values.numbers(repo(table))
        self.assertEqual(metric_values.problems(number), [])
        self.assertIn("'time_name', time_name", metric_values.all_series(number)[0])

    def test_an_expression_without_agg_is_used_as_written(self):
        self.assertEqual(metric_values.value({"expr": "sum(a) / sum(b)"}), "sum(a) / sum(b)")

    def test_problems(self):
        broken = (
            TABLE.replace("name: rate, expr", "name: other, expr")
            .replace(", en: Rate}", "}")
            .replace("column: area_code, label", "column: nowhere, label")
            .replace("[trend]", "[pie]")
        )
        [number] = metric_values.numbers(repo(broken))
        self.assertEqual(
            metric_values.problems(number),
            [
                "no metric of this name in metrics:",
                "title needs ja and en",
                "by or rollup is not a column: nowhere",
                "default is not in by or rollup: area_code",
                "chart is not one of trend, rank, map, breakdown, none: pie",
            ],
        )


if __name__ == "__main__":
    unittest.main()
