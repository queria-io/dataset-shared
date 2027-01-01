import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts"))
from verify_dataset import verify_refs


class VerifyRefs(unittest.TestCase):
    def test_singular_test_with_old_name_fails(self):
        test = {"resource_type": "test", "original_file_path": "tests/key.sql", "refs": [{"name": "old"}]}
        manifest = {"nodes": {"model": {"name": "new", "resource_type": "model"}, "test": test}}
        with self.assertRaisesRegex(ValueError, "tests/key.sql: unknown ref old"):
            verify_refs(manifest)
        test["refs"] = [{"name": "new"}, {"package": "another_project", "name": "external"}]
        verify_refs(manifest)
