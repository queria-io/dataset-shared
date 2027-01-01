from contextlib import chdir
from pathlib import Path
import json
import os
import sys
import unittest
from tempfile import TemporaryDirectory
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

import declared_inputs as inputs

URL = "https://example.org/data"
DATE = "Wed, 03 Mar 2021 23:21:05 GMT"


class ConditionalTest(unittest.TestCase):
    def setUp(self):
        self.enterContext(chdir(self.enterContext(TemporaryDirectory())))
        self.enterContext(patch.dict(os.environ, FDL_INPUT_STATE="state"))
        self.enterContext(patch.object(inputs.socket, "getaddrinfo", return_value=[(0, 0, 0, 0, ("8.8.8.8", 443))]))
        self.curl = self.enterContext(patch.object(inputs.subprocess, "check_output"))
        self.curl.side_effect = self.respond
        self.status = b"200"
        self.body = b"first"
        self.headers = 'ETag: "abc"'

    def respond(self, args, **kwargs):
        self.args = args
        Path(args[args.index("--dump-header")+1]).write_bytes(
            ('HTTP/2 200\r\nDate: Fri, 05 Mar 2021 23:21:05 GMT\r\n' + self.headers + '\r\n\r\n').encode())
        if self.status == b"200":
            Path(args[args.index("--output")+1]).write_bytes(self.body)
        return self.status

    def get(self, url=URL):
        return inputs.download(url, 100, 10)

    def test_etag_then_changed_response(self):
        digest, size = self.get()
        self.assertEqual(size, 5)
        self.assertNotIn("--header", self.args)
        self.status = b"304"
        self.assertEqual(self.get(), (digest, 0))
        self.assertIn('If-None-Match: "abc"', self.args)
        self.status, self.body, self.headers = b"200", b"new", 'ETag: "new"'
        self.assertNotEqual(self.get()[0], digest)
        self.status = b"304"
        self.get()
        self.assertIn('If-None-Match: "new"', self.args)

    def test_mirrors_only_share_tags_for_identical_bytes(self):
        digest, _ = self.get()
        self.headers = 'ETag: "mirror"'
        self.get()
        self.status = b"304"
        self.assertEqual(self.get(), (digest, 0))
        self.assertIn('If-None-Match: "mirror", "abc"', self.args)
        self.status, self.headers, self.body = b"200", 'ETag: "next"', b"changed"
        self.get()
        self.get()
        self.assertIn('If-None-Match: "next"', self.args)

    def test_last_modified(self):
        self.headers = "Last-Modified: " + DATE
        digest, _ = self.get()
        self.status = b"304"
        self.assertEqual(self.get(), (digest, 0))
        self.assertIn("If-Modified-Since: " + DATE, self.args)

    def test_unusable_or_missing_tag(self):
        for header in ('ETag: W/"abc"', '', 'Last-Modified: bad', 'Last-Modified: Fri, 05 Mar 2021 23:21:04 GMT'):
            self.headers = header
            self.get()
            self.assertFalse(inputs.validator_path(URL).exists())

    def test_no_cross_url_reuse_or_corrupt_state(self):
        self.get()
        self.status = b"304"
        with self.assertRaises(ValueError):
            self.get(URL + "/other")
        for value in ('{', json.dumps(dict(header='If-None-Match: "abc"\nX: y', digest='a'*64))):
            inputs.validator_path(URL).write_text(value)
            with self.assertRaises(ValueError):
                self.get()
            self.assertNotIn("--header", self.args)

    def test_head_match_even_if_get_ignores_conditions(self):
        digest, _ = self.get()
        self.curl.reset_mock()
        self.assertEqual(self.get(), (digest, 0))
        self.assertEqual(self.curl.call_count, 1)
        self.assertIn("--head", self.args)

    def test_unseen_tag_needs_body_or_get_confirmation(self):
        digest, _ = self.get()
        self.headers = 'ETag: "unseen"'
        def answer(args, **kwargs):
            self.status = b"200" if "--head" in args else b"304"
            return self.respond(args, **kwargs)
        self.curl.side_effect = answer
        self.assertEqual(self.get(), (digest, 0))
        self.assertNotIn("--head", self.args)
        self.assertNotIn("unseen", inputs.validator_path(URL).read_text())

    def test_head_not_supported(self):
        self.get()
        def answer(args, **kwargs):
            if "--head" in args:
                raise inputs.subprocess.CalledProcessError(22, "curl")
            return self.respond(args, **kwargs)
        self.curl.side_effect = answer
        self.status = b"304"
        self.assertEqual(self.get()[1], 0)
        self.assertNotIn("--head", self.args)
