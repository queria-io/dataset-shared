import os
import subprocess
import tempfile
import threading
import unittest
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

BUILD = Path(__file__).parent.parent / "scripts" / "build-fdl.sh"
STARTED = 7


class Handler(SimpleHTTPRequestHandler):
    def log_message(self, *_):
        pass


class BuildNeedsV2Test(unittest.TestCase):
    """手元のビルドは、v2 を公開済みのデータセットでは FDL_V2 が無いと始まらない"""

    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        (self.root / "tabledoc.yml").write_text("name: shop\n")
        (self.root / "models").mkdir()
        self.site = self.root / "site"
        self.site.mkdir()
        # The first command of the build itself.
        (self.root / "bin").mkdir()
        uv = self.root / "bin/uv"
        uv.write_text(f"#!/bin/sh\nexit {STARTED}\n")
        uv.chmod(0o755)
        server = ThreadingHTTPServer(("127.0.0.1", 0), lambda *a: Handler(*a, directory=str(self.site)))
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.remote = f"http://127.0.0.1:{server.server_port}/"

    def build(self, **env):
        kept = {"HOME": os.environ["HOME"], "PATH": f"{self.root / 'bin'}:{os.environ['PATH']}"}
        return subprocess.run(
            ["bash", str(BUILD)],
            cwd=self.root,
            env=kept | {"FDL_REMOTE": self.remote} | env,
            capture_output=True,
            text=True,
        )

    def test_stops_without_the_binary(self):
        (self.site / "datapackage.json").write_text("{}")
        done = self.build()
        self.assertEqual(done.returncode, 2, done.stderr)
        self.assertIn("set FDL_V2", done.stderr)
        self.assertEqual(self.build(FDL_V2="/opt/fdl").returncode, STARTED)
        self.assertEqual(self.build(GITHUB_ACTIONS="true").returncode, STARTED)

    def test_starts_when_only_v1_is_published(self):
        self.assertEqual(self.build().returncode, STARTED)


if __name__ == "__main__":
    unittest.main()
