"""check_descriptions.py のテスト。

実行: python -m unittest discover -s tests
"""

import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

import check_descriptions as cd  # noqa: E402

BOTH = {"ja": "人口", "en": "Population"}


class DatasetTest(unittest.TestCase):
    def test_short_description_in_both_languages(self):
        doc = {"title": BOTH, "description": {"ja": "日本の公的統計です。", "en": "Official statistics of Japan."}}
        self.assertEqual(cd.dataset_problems(doc, cd.LANGUAGES), [])

    def test_plain_string_has_no_english(self):
        doc = {"title": "統計", "description": "日本の公的統計です。"}
        self.assertEqual(cd.dataset_problems(doc, cd.LANGUAGES), ["title has no en", "description has no en"])

    def test_source_paragraph_is_not_counted(self):
        credit = "出典は○○です。" + "このサービスは API 機能を使用しています。" * 20
        doc = {"title": BOTH, "description": {"ja": "日本の公的統計です。\n\n" + credit, "en": "x"}}
        self.assertEqual(cd.dataset_problems(doc, cd.LANGUAGES), [])

    def test_long_description(self):
        doc = {"title": BOTH, "description": {"ja": "統計です。" * 50, "en": "x"}}
        self.assertIn("at most 200", cd.dataset_problems(doc, cd.LANGUAGES)[0])


class TableTest(unittest.TestCase):
    def table(self, ja):
        return {"title": BOTH, "description": {"ja": ja, "en": "x"}}

    def test_summary_and_three_bullets(self):
        ja = "市区町村別の人口です。1 行が 1 市区町村です。\n\n- 秘匿の値は NULL です\n- 2020 年の値です\n- 区の行があります"
        self.assertEqual(cd.table_problems(self.table(ja), cd.LANGUAGES), [])

    def test_four_bullets(self):
        ja = "人口です。\n\n- a です\n- b です\n- c です\n- d です"
        self.assertEqual(cd.table_problems(self.table(ja), cd.LANGUAGES), ["4 bullets (at most 3): move the rest to the guide"])

    def test_validation_result_and_sql(self):
        found = cd.table_problems(self.table("人口です。全国計と一致します。\n\n```sql\nselect 1\n```"), cd.LANGUAGES)
        self.assertEqual(len(found), 2)

    def test_plain_style(self):
        self.assertEqual(len(cd.table_problems(self.table("人口を持つ表。"), cd.LANGUAGES)), 1)

    def test_polite_sentence_with_trailing_parentheses(self):
        self.assertEqual(cd.table_problems(self.table("学校数です（国立・公立・私立の計）。"), cd.LANGUAGES), [])


class ColumnTest(unittest.TestCase):
    def test_definition(self):
        column = {"name": "area_code", "title": {"ja": "地域コード", "en": "Area code"}, "description": {"ja": "5 桁", "en": "5 digits"}}
        self.assertEqual(cd.column_problems(column, cd.LANGUAGES), [])

    def test_title_alone_is_enough(self):
        self.assertEqual(cd.column_problems({"name": "name", "title": BOTH}, cd.LANGUAGES), [])

    def test_no_title(self):
        self.assertEqual(cd.column_problems({"name": "x"}, cd.LANGUAGES), ["no title"])

    def test_parentheses_and_row_count(self):
        column = {"name": "level", "title": {"ja": "階層（major / minor）", "en": "Level"}, "description": {"ja": "未記載（775行）は NULL", "en": "x"}}
        self.assertEqual(len(cd.column_problems(column, cd.LANGUAGES)), 2)


class StyleProblemsTest(unittest.TestCase):
    def test_source_paragraph_is_not_checked(self):
        text = "統計です。\n\n出典：「国勢調査」（総務省統計局）。Queria が加工して作成。"
        self.assertEqual(cd.style_problems(text), [])

    def test_plain_ending_is_reported(self):
        self.assertEqual(len(cd.style_problems("統計である。")), 1)


class FindingsTest(unittest.TestCase):
    def test_reads_the_dataset_and_its_tables(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "tabledoc.yml").write_text("name: d\ntitle: 統計\ndescription: 統計です。\nschemas:\n  - name: s\n", encoding="utf-8")
            (root / "models").mkdir()
            (root / "models" / "t.tabledoc.yml").write_text("title: 表\ndescription: 表です。\ncolumns:\n  - name: a\n", encoding="utf-8")
            found = cd.findings(root, ("ja",))
        self.assertEqual(found, ["tabledoc.yml: schema s: no title", "models/t.tabledoc.yml: column a: no title"])


if __name__ == "__main__":
    unittest.main()
