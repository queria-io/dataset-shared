"""published_manifest.py のテスト。

実行: python -m unittest discover -s tests
"""

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))

from published_manifest import published


def model(database: str | None) -> dict:
    return {"resource_type": "model", "database": database}


class PublishedManifestTest(unittest.TestCase):
    def test_models_of_another_database_are_left_out(self) -> None:
        manifest = {
            "metadata": {"project_name": "p"},
            "nodes": {
                "model.p.mart": model("Population"),
                "model.p.unset": model(None),
                "model.p.int_work": model("scratch"),
                "test.p.check": {"resource_type": "test", "database": "scratch"},
            },
        }
        found = published(manifest, "population")
        self.assertEqual(list(found["nodes"]), ["model.p.mart", "model.p.unset", "test.p.check"])
        self.assertEqual(found["metadata"], manifest["metadata"])


if __name__ == "__main__":
    unittest.main()
