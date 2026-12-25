"""macros/replace_partitions.sql のテスト。手元の DuckLake に dbt で 2 回書き、変わった分割だけが書き直されるかを見る。

実行: uv run --no-project --with duckdb --with dbt-duckdb python -m unittest tests.test_replace_partitions
"""

import subprocess
import sys
import tempfile
import textwrap
import unittest
from pathlib import Path

import duckdb

SHARED = Path(__file__).resolve().parents[1]

MODEL = """\
{{ config(materialized='incremental', incremental_strategy='replace_partitions', partitioned_by='p') }}
select p::integer as p, v::varchar as v{{ var('extra', '') }}
from (values {{ var('rows') }}) as t(p, v)
order by p, v
"""


class ReplacePartitionsTest(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())
        self.data = self.dir / "data"
        self.data.mkdir()
        self.meta = self.dir / "meta.ducklake"
        (self.dir / "dbt_project.yml").write_text(textwrap.dedent("""\
            name: replace_partitions_test
            version: "1.0.0"
            config-version: 2
            profile: replace_partitions_test
            model-paths: ["models"]
            macro-paths: ["shared/macros"]
            models:
              replace_partitions_test:
                +database: lake
            """))
        # データセットと同じく、shared/ に取り出したこのリポジトリのマクロを読む
        (self.dir / "shared").symlink_to(SHARED)
        (self.dir / "profiles.yml").write_text(textwrap.dedent(f"""\
            replace_partitions_test:
              target: default
              outputs:
                default:
                  type: duckdb
                  path: ":memory:"
                  database: lake
                  schema: main
                  threads: 1
                  extensions: [ducklake, spatial]
                  attach:
                    - path: "ducklake:{self.meta}"
                      alias: lake
                      is_ducklake: true
                      options:
                        DATA_PATH: "{self.data}/"
                        DATA_INLINING_ROW_LIMIT: 0
            """))
        (self.dir / "models").mkdir()
        (self.dir / "models" / "parts.sql").write_text(MODEL)

    def dbt(self, *args, ok=True):
        # 別のプロセスで回す。同じプロセスの dbt はカタログを開いたままにし、テストから ATTACH できない
        done = subprocess.run(
            [sys.executable, "-c", "from dbt.cli.main import cli; cli()", *args,
             "--project-dir", str(self.dir), "--profiles-dir", str(self.dir)],
            capture_output=True, text=True,
        )
        if ok:
            self.assertEqual(done.returncode, 0, done.stdout[-3000:] + done.stderr[-3000:])
        return done

    def run_model(self, rows, *flags, extra="", ok=True):
        values = ", ".join(f"({p}, '{v}')" for p, v in rows)
        return self.dbt("run", "--vars", f'{{"rows": "{values}", "extra": "{extra}"}}', *flags, ok=ok)

    def read(self):
        con = duckdb.connect()
        con.execute(f"ATTACH 'ducklake:{self.meta}' AS lake (DATA_PATH '{self.data}/', READ_ONLY)")
        rows = con.execute("SELECT p, v FROM lake.main.parts ORDER BY p, v").fetchall()
        files = {}
        for (path,) in con.execute("SELECT data_file FROM ducklake_list_files('lake', 'parts')").fetchall():
            part = next(seg for seg in Path(path).parts if seg.startswith("p="))
            files.setdefault(part, []).append(path)
        con.close()
        return rows, files

    def test_only_changed_partitions_are_rewritten(self):
        self.run_model([(1, "a"), (1, "b"), (2, "c"), (3, "d")])
        rows, before = self.read()
        self.assertEqual(rows, [(1, "a"), (1, "b"), (2, "c"), (3, "d")])
        self.assertEqual(sorted(before), ["p=1", "p=2", "p=3"])

        # p=1 は同じ、p=2 は値が変わり、p=3 は無くなり、p=4 が増える
        self.run_model([(1, "b"), (1, "a"), (2, "x"), (4, "e")])
        rows, after = self.read()
        self.assertEqual(rows, [(1, "a"), (1, "b"), (2, "x"), (4, "e")])
        self.assertEqual(sorted(after), ["p=1", "p=2", "p=4"])
        self.assertEqual(after["p=1"], before["p=1"])
        self.assertNotEqual(after["p=2"], before["p=2"])
        self.assertEqual(len(after["p=2"]), 1)

        # 何も変わらなければファイルも変わらない
        self.run_model([(1, "a"), (1, "b"), (2, "x"), (4, "e")])
        self.assertEqual(self.read()[1], after)

    def test_changed_columns_rewrite_every_partition(self):
        self.run_model([(1, "a"), (2, "b")])
        before = self.read()[1]
        self.run_model([(1, "a"), (2, "b")], extra=", 1 as w")
        con = duckdb.connect()
        con.execute(f"ATTACH 'ducklake:{self.meta}' AS lake (DATA_PATH '{self.data}/', READ_ONLY)")
        self.assertEqual(con.execute("SELECT p, v, w FROM lake.main.parts ORDER BY p").fetchall(), [(1, "a", 1), (2, "b", 1)])
        con.close()
        after = self.read()[1]
        self.assertEqual(sorted(after), ["p=1", "p=2"])
        self.assertTrue(all(after[part] != before[part] for part in after))

        # 作り直した後も分割ごとに入れ直す
        self.run_model([(1, "a"), (2, "c")], extra=", 1 as w")
        self.assertEqual(self.read()[1]["p=1"], after["p=1"])

    def test_geometry_with_a_reference_system_is_compared_by_value(self):
        geometry = ", ST_SetCRS(ST_Point(p, p), 'EPSG:4612') as geometry"
        self.run_model([(1, "a"), (2, "b")], extra=geometry)
        before = self.read()[1]
        self.run_model([(1, "a"), (2, "c")], extra=geometry)
        after = self.read()[1]
        self.assertEqual(after["p=1"], before["p=1"])
        self.assertNotEqual(after["p=2"], before["p=2"])


if __name__ == "__main__":
    unittest.main()
