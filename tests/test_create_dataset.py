"""scripts/create_dataset.py のテスト。手元の HTTP サーバーを Queria の代わりにする。"""

import json
import os
import sys
import threading
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

import create_dataset  # noqa: E402


class CreateDatasetTest(unittest.TestCase):
    def run_main(self, *, head=404, post=(201, {}), visibility="public", token="t"):
        """終了コードと、作成の要求の本文と Authorization の一覧"""
        posts = []

        class Handler(BaseHTTPRequestHandler):
            def answer(self, status, body):
                self.send_response(status)
                self.end_headers()
                self.wfile.write(json.dumps(body).encode())

            def do_GET(self):
                self.answer(head if self.path == "/datasets/queria/himi/HEAD" else 500, {})

            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                posts.append((self.path, body, self.headers["Authorization"]))
                self.answer(*post)

            def log_message(self, *_):
                pass

        server = HTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        base = f"http://127.0.0.1:{server.server_port}"
        env = {"QUERIA_API_URL": base, "no_proxy": "127.0.0.1"}
        with mock.patch.dict(os.environ, env), \
                mock.patch.object(create_dataset.queria_token, "token", return_value=token):
            code = create_dataset.main([f"{base}/datasets/queria/himi/", visibility])
        return code, posts

    def test_makes_a_dataset_that_is_not_there(self):
        for visibility in ("public", "private"):
            body = {"owner": "queria", "name": "himi", "visibility": visibility}
            self.assertEqual(self.run_main(visibility=visibility), (0, [("/api/datasets", body, "Bearer t")]))

    def test_leaves_a_dataset_that_is_there(self):
        self.assertEqual(self.run_main(head=200), (0, []))

    def test_a_private_dataset_looks_missing_and_is_left(self):
        code, posts = self.run_main(post=(409, {"error": "dataset_exists"}))
        self.assertEqual((code, len(posts)), (0, 1))

    def test_a_failed_read_makes_nothing(self):
        self.assertEqual(self.run_main(head=503), (0, []))

    def test_stops_when_it_cannot_make_one(self):
        self.assertEqual(self.run_main(post=(403, {"error": "forbidden"}))[0], 1)
        self.assertEqual(self.run_main(post=(409, {"error": "no_account"}))[0], 1)
        self.assertEqual(self.run_main(token=None), (1, []))

    def test_wrong_arguments(self):
        self.assertEqual(self.run_main(visibility="open"), (2, []))
        with self.assertRaises(ValueError):
            create_dataset.owner_and_name("https://data.queria.io/himi/")


if __name__ == "__main__":
    unittest.main()
