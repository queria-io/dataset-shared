"""check_description.py のテスト。実行: uv run --no-project --with duckdb python -m unittest tests.test_check_description"""

import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import duckdb

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

import check_description  # noqa: E402
import check_shrink  # noqa: E402
import fdl_read  # noqa: E402
from check_description import Described, is_older, lost  # noqa: E402

TABLES = {"a.t", "a.u", "a.v"}
FULL = Described(TABLES, {(t, "ja") for t in TABLES}, {(t, "ja") for t in TABLES}, TABLES)


class LostTest(unittest.TestCase):
    def test_same_description(self):
        self.assertEqual(lost(FULL, FULL, set(), True), [])

    def test_descriptions_lost(self):
        after = FULL._replace(texts=FULL.texts - {("a.t", "ja")}, columns=FULL.columns - {("a.u", "ja")})
        self.assertEqual(
            lost(FULL, after, set(), False),
            ["a.t: lost its description (ja)", "a.u: lost its columns' descriptions (ja)"],
        )
        self.assertEqual(lost(FULL, after, {"a.t", "a.u"}, False), [])
        self.assertEqual(lost(FULL, after, {"*"}, False), [])

    def test_language_added_to_a_text_without_one(self):
        before = FULL._replace(columns={("a.t", "und")})
        self.assertEqual(lost(before, before._replace(columns={("a.t", "ja"), ("a.t", "en")}), set(), False), [])
        self.assertEqual(
            lost(before, before._replace(columns=set()), set(), False), ["a.t: lost its columns' descriptions (und)"]
        )

    def test_sql_lost_in_half_of_the_tables(self):
        self.assertEqual(lost(FULL, FULL._replace(sql={"a.t", "a.u"}), set(), False), [])
        self.assertEqual(
            lost(FULL, FULL._replace(sql={"a.t"}), set(), False), ["a.u: lost its SQL", "a.v: lost its SQL"]
        )

    def test_table_gone(self):
        after = Described({"a.t"}, {("a.t", "ja")}, {("a.t", "ja")}, {"a.t"})
        self.assertEqual(lost(FULL, after, set(), False), [])
        self.assertEqual(len(lost(FULL, after, set(), True)), 2)


class CatalogTest(unittest.TestCase):
    def test_compares_the_catalog_with_the_copy(self):
        with tempfile.TemporaryDirectory() as folder:
            working = f"{folder}/work.sqlite"
            con = duckdb.connect()
            con.execute("INSTALL ducklake; LOAD ducklake; INSTALL sqlite; LOAD sqlite")
            con.execute(f"ATTACH 'ducklake:{working}' AS lake (META_TYPE 'sqlite', DATA_PATH '{folder}/data/')")
            con.execute(
                """
                CREATE SCHEMA lake._tabledoc; CREATE SCHEMA lake.a; CREATE TABLE lake.a.t (i INT);
                CREATE TABLE lake._tabledoc.tables (schema_name VARCHAR, table_name VARCHAR, sql VARCHAR);
                CREATE TABLE lake._tabledoc.descriptions
                    (schema_name VARCHAR, table_name VARCHAR, column_name VARCHAR, language VARCHAR, title VARCHAR, description VARCHAR);
                INSERT INTO lake._tabledoc.tables VALUES ('a', 't', 'SELECT 1');
                INSERT INTO lake._tabledoc.descriptions VALUES ('', '', '', 'ja', 'dataset', NULL), ('a', 't', '', 'ja', 'T', NULL), ('a', 't', 'i', 'ja', 'I', NULL);
                """
            )
            con.execute("DETACH lake")
            before = check_shrink.copy(working)
            con.execute(f"ATTACH 'ducklake:{working}' AS lake (META_TYPE 'sqlite')")
            con.execute("DELETE FROM lake._tabledoc.descriptions WHERE table_name = 't' AND column_name = ''")
            # fdl push writes the catalog again, without its earlier snapshots.
            con.execute("CALL ducklake_expire_snapshots('lake', older_than => now())")
            con.close()
            env = {"FDL_WORKING": working, "FDL_DATA_PATH": f"{folder}/data/", "FDL_ALLOW_SHRINK": ""}
            with mock.patch.dict(os.environ, env), mock.patch.object(fdl_read, "refresh"):
                with self.assertRaises(SystemExit):
                    check_description.main([before])
                os.environ["FDL_ALLOW_SHRINK"] = "a.t"
                check_description.main([before])
                os.environ["FDL_ALLOW_SHRINK"] = ""
                check_description.main([working])


class IsOlderTest(unittest.TestCase):
    def test_commit_times(self):
        with tempfile.TemporaryDirectory() as folder:

            def git(*args, at="0"):
                stamp = f"17000000{at}0 +0000"
                env = os.environ | {"GIT_AUTHOR_DATE": stamp, "GIT_COMMITTER_DATE": stamp}
                identity = ("-c", "user.name=t", "-c", "user.email=t@example.com", "-c", "commit.gpgsign=false")
                return subprocess.run(
                    ["git", "-C", folder, *identity, *args], env=env, check=True, capture_output=True, text=True
                ).stdout.strip()

            git("init", "-q")
            commits = []
            for at in "12":
                git("commit", "-q", "--allow-empty", "-m", at, at=at)
                commits.append(git("rev-parse", "HEAD"))
            here = os.getcwd()
            self.addCleanup(os.chdir, here)
            os.chdir(folder)
            self.assertFalse(is_older(commits[0]))
            self.assertFalse(is_older(commits[1]))
            self.assertFalse(is_older(""))
            self.assertFalse(is_older("0" * 40))
            git("checkout", "-q", commits[0])
            self.assertTrue(is_older(commits[1]))
            os.chdir(here)


if __name__ == "__main__":
    unittest.main()
