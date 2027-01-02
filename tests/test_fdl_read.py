"""scripts/fdl_read.py のテスト。

実行: uv run --no-project --with duckdb --with dbt-duckdb python -m unittest discover -s tests
"""

import sys
import unittest
import unittest.mock
from pathlib import Path

import duckdb

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

import fdl_read  # noqa: E402

REMOTE = "https://data.queria.io/datasets/queria/gijiroku/"
OWNER = "https://data.queria.io/datasets/queria/"
BUILD = {"FDL_WORKING": "/build/.fdl/work.sqlite", "FDL_REMOTE": REMOTE}


class SetupTest(unittest.TestCase):
    def test_secret_for_the_remote(self):
        statements = fdl_read.setup(REMOTE, lambda remote: "to'ken")
        con = duckdb.connect()
        con.execute("INSTALL httpfs")
        con.execute("LOAD httpfs")
        for statement in statements:
            con.execute(statement)
        found = con.execute("SELECT type, scope FROM duckdb_secrets() WHERE name = 'fdl_read'").fetchall()
        self.assertEqual(found, [("http", [OWNER])])

    def test_scope_is_the_owner_of_a_queria_dataset(self):
        self.assertEqual(fdl_read.scope(REMOTE), OWNER)
        self.assertEqual(fdl_read.scope(REMOTE.rstrip("/")), OWNER)
        for other in ("https://example.com/data/", "https://data.queria.io/datasets/queria/"):
            self.assertEqual(fdl_read.scope(other), other)

    def test_nothing_without_remote_or_token(self):
        self.assertEqual(fdl_read.setup(None, lambda remote: "token"), [])
        self.assertEqual(fdl_read.setup(REMOTE, lambda remote: None), [])
        self.assertEqual(fdl_read.setup("/tmp/repo", lambda remote: "token"), [])

    def test_wheel_build_scopes_the_job_token_to_the_dataset(self):
        with unittest.mock.patch.dict("os.environ", {**BUILD, "FDL_NATIVE_BUILD": "1"}, clear=True), \
             unittest.mock.patch("queria_token.token", return_value="example") as token:
            self.assertEqual(fdl_read.statements(), fdl_read.setup(REMOTE, lambda _: "example"))
            for wrong in ("https://example.com/", "https://data.queria.io.evil/datasets/a/b/",
                          "https://data.queria.io/datasets/a/../"):
                self.assertIsNone(fdl_read._token(wrong))
            token.assert_called_once_with()

    def test_dataset_pipeline_imports_the_sibling_token_module(self):
        # Dataset pipelines import shared.scripts.fdl_read without putting
        # shared/scripts on sys.path like dbt does.
        from scripts import fdl_read as packaged

        with unittest.mock.patch.dict("os.environ", {**BUILD, "FDL_NATIVE_BUILD": "1"}, clear=True), \
             unittest.mock.patch.dict(sys.modules, {"queria_token": None}), \
             unittest.mock.patch("scripts.queria_token.token", return_value="example") as token:
            self.assertEqual(packaged.statements(), packaged.setup(REMOTE, lambda _: "example"))
            token.assert_called_once_with()

    def test_statements_read_the_build(self):
        with unittest.mock.patch.object(fdl_read, "_token", lambda remote: "token"):
            with unittest.mock.patch.dict("os.environ", {}, clear=True):
                self.assertEqual(fdl_read.statements(), [])
            with unittest.mock.patch.dict("os.environ", {"FDL_REMOTE": REMOTE}, clear=True):
                self.assertEqual(fdl_read.statements(), [])
            with unittest.mock.patch.dict("os.environ", BUILD, clear=True):
                self.assertEqual(len(fdl_read.statements()), 1)


class CursorTest(unittest.TestCase):
    def test_each_cursor_replaces_the_secret_with_a_fresh_token(self):
        executed = []

        class Recorder:
            def execute(self, statement):
                executed.append(statement)

        plugin = fdl_read.Plugin.__new__(fdl_read.Plugin)
        tokens = iter(["first", "second"])
        with unittest.mock.patch.object(fdl_read, "_token", lambda remote: next(tokens)), \
                unittest.mock.patch.dict("os.environ", BUILD):
            plugin.configure_connection(Recorder())
            plugin.configure_cursor(Recorder())
        self.assertEqual(len(executed), 2)
        self.assertIn("'first'", executed[0])
        self.assertIn("'second'", executed[1])


class RefreshTest(unittest.TestCase):
    def test_replaces_the_secret_only_after_the_interval(self):
        executed = []

        class Recorder:
            def execute(self, statement):
                executed.append(statement)

        conn = Recorder()
        tokens = iter(["first", "second"])
        start = 1000.0
        clock = iter([start, start + fdl_read.REFRESH_SECONDS - 1, start + fdl_read.REFRESH_SECONDS])
        with unittest.mock.patch.object(fdl_read, "_token", lambda remote: next(tokens)), \
                unittest.mock.patch.object(fdl_read.time, "monotonic", lambda: next(clock)), \
                unittest.mock.patch.dict("os.environ", BUILD):
            fdl_read.refresh(conn)
            fdl_read.refresh(conn)
            fdl_read.refresh(conn)
        self.assertEqual(len(executed), 2)
        self.assertIn("'first'", executed[0])
        self.assertIn("'second'", executed[1])

    def test_a_new_connection_gets_the_secret_at_once(self):
        # A connection opened right after another one was closed gets the secret,
        # even when CPython gives it the closed one's address.
        executed = []

        class Recorder:
            def execute(self, statement):
                executed.append(statement)

        with unittest.mock.patch.object(fdl_read, "_token", lambda remote: "token"), \
                unittest.mock.patch.object(fdl_read.time, "monotonic", lambda: 1000.0), \
                unittest.mock.patch.dict("os.environ", BUILD):
            for _ in range(3):
                fdl_read.refresh(Recorder())
        self.assertEqual(len(executed), 3)


if __name__ == "__main__":
    unittest.main()
