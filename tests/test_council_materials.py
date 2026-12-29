"""council_materials.py のテスト。ネットワークと文字認識を使わない部分だけを確かめる。

実行: uv run --no-project --python 3.13 --with duckdb --with pyarrow --with pymupdf python -m unittest tests.test_council_materials
"""

import contextlib
import sys
import tempfile
import time
import unittest
from datetime import date
from pathlib import Path
from unittest import mock

import duckdb

# データセットリポと同じく shared パッケージとして読む
ROOT = Path(__file__).resolve().parents[1]
PACKAGE_DIR = Path(tempfile.mkdtemp())
(PACKAGE_DIR / "shared").symlink_to(ROOT)
sys.path.insert(0, str(PACKAGE_DIR))

from shared import council_materials as cm

BASE = "https://www.example.go.jp/council/"
COUNCIL = """<title>総合会議|例</title><h1>総合会議</h1><h2>開催根拠</h2>
<ul><li><a href="pdf/konkyo.pdf">開催根拠(PDF/67KB)</a></li></ul><h2>開催状況</h2>
<table><tr><td>第1回</td><td>令和5年 4月 6日</td><td><a href="dai1/index.html">議事次第・配付資料</a></td>
<td><a href="dai1/yousi.pdf">議事要旨(PDF/438KB)</a></td></tr></table>
<a href="https://other.example.jp/x.html">外部</a>"""
MEETING = """<h1>総合会議 議事次第</h1><p>令和5年4月6日(木)</p><h2>資料</h2>
<table><tr><td>資料1</td><td><a href="siryou1.pdf">国土交通大臣提出資料(PDF/245KB)</a></td></tr>
<tr><td>資料2</td><td><a href="siryou2.pdf">(株)○○製作所提出資料(PDF/910KB)</a></td></tr></table>
<a href="../index.html">戻る</a>"""


def site(**options) -> cm.Site:
    return cm.Site("test", BASE + "list.html", lambda url: url.startswith(BASE), "test", interval=0, **options)


class CouncilLinksTest(unittest.TestCase):
    def links(self) -> list[dict]:
        pages = {BASE + "index.html": COUNCIL, BASE + "dai1/index.html": MEETING}
        with mock.patch.object(cm, "fetch", lambda url, **_: pages[url].encode()):
            return list(cm.council_links(BASE + "index.html", "総合会議", site()))

    def test_follows_meetings(self):
        found = {link["url"].removeprefix(BASE): link for link in self.links()}
        self.assertEqual(set(found), {"pdf/konkyo.pdf", "dai1/yousi.pdf", "dai1/siryou1.pdf", "dai1/siryou2.pdf"})
        first = found["dai1/siryou1.pdf"]
        self.assertEqual((first["label"], first["title"]), ("資料1", "国土交通大臣提出資料"))
        self.assertEqual((first["meeting"], first["meeting_date"]), ("第1回", date(2023, 4, 6)))
        self.assertEqual(first["page_url"], BASE + "dai1/index.html")

    def test_basis_has_no_date(self):
        found = {link["title"]: link for link in self.links()}
        self.assertIsNone(found["開催根拠"]["meeting_date"])
        self.assertEqual(found["議事要旨"]["meeting"], "第1回")


class ReadPageTest(unittest.TestCase):
    def test_nested_list(self):
        html = """<h2>開催状況</h2><ul><li><p>第9回(2021年2月1日)</p><ul><li><a href="a.pdf">議事録</a></li>
<li><a href="b.pdf">配布資料</a></li></ul></li></ul><p><a href="c.html">過去</a></p>"""
        links = cm.read_page(html, BASE).links
        self.assertEqual([link.heading for link in links], ["第9回(2021年2月1日)", "第9回(2021年2月1日)", "開催状況"])


class CouncilListTest(unittest.TestCase):
    def test_lists_and_names(self):
        pages = {
            BASE + "list.html": '<a href="list2.html">ほか</a><a href="s1.html">部会</a>',
            BASE + "list2.html": '<a href="s2.html">委員会</a>',
            BASE + "s1.html": '<title>審議会:部会</title><a href="x.pdf">議事録</a>',
        }
        options = {"is_index": lambda url: url.endswith("list2.html"), "name": lambda title: title}
        listed = cm.Site("test", BASE + "list.html", lambda url: "/s" in url, "test", interval=0, **options)
        with mock.patch.object(cm, "fetch", lambda url, **_: pages[url].encode()):
            self.assertEqual(cm.councils(listed), {BASE + "s1.html": "部会", BASE + "s2.html": "委員会"})
            self.assertEqual(next(cm.council_links(BASE + "s1.html", "部会", listed))["council"], "審議会:部会")


class FindDateTest(unittest.TestCase):
    def test_eras(self):
        self.assertEqual(cm.find_date("令和元年 5月 1日"), date(2019, 5, 1))
        self.assertEqual(cm.find_date("平成30年１２月８日(土)"), date(2018, 12, 8))
        self.assertEqual(cm.find_date("2026年10月28日"), date(2026, 10, 28))
        self.assertEqual(cm.find_date("(令和3年(2021年)11月4日開催)"), date(2021, 11, 4))
        self.assertIsNone(cm.find_date("令和5年度"))


class ProviderTest(unittest.TestCase):
    def test_titles(self):
        for title, expected in {
            "斉藤国土交通大臣提出資料": "government",
            "議事要旨": "government",
            "(株)○○製作所提出資料": "other",
            "○○委員提出資料": "other",
            "○○大学 ○○教授 説明資料": "other",
            "全国知事会提出資料": "other",
            "参考データ集": "unknown",
        }.items():
            self.assertEqual(cm.provider(title), expected, title)

    def test_reads_pages_when_title_is_unclear(self):
        self.assertEqual(cm.provider("資料1", ["我が国の現状\n令和6年5月\n内閣官房"]), "government")
        self.assertEqual(cm.provider("資料1", ["我が国の現状\n○○株式会社"]), "other")

    def test_bundle_with_outside_material(self):
        pages = ["議事次第\n内閣官房", "取組の紹介\n○○株式会社"]
        self.assertEqual(cm.provider("議事次第・資料", pages), "other")
        self.assertEqual(cm.provider("議事次第・資料", pages[:1]), "government")


class UnreadableTest(unittest.TestCase):
    def test_pages_for_ocr(self):
        self.assertTrue(cm.unreadable("資料 4"))
        self.assertTrue(cm.unreadable("!\"#$%&'()*+ ,-./01 !\"#$%&'()*+"))
        self.assertFalse(cm.unreadable("我が国の人口は、2008年をピークに減少しています。"))

    def test_leaders_are_not_garbled(self):
        self.assertFalse(cm.unreadable(f"第1章 我が国の人口の動向{'.' * 60} 3\n第2章 地域の取組{'. ' * 60} 12\n第3章 今後の課題{'・' * 60}25"))
        self.assertTrue(cm.unreadable("." * 60))


class ReadersTest(unittest.TestCase):
    def test_runs_jobs_in_order_and_stops_at_the_deadline(self):
        with contextlib.closing(cm.Readers()) as run:
            self.assertEqual(run(max, [(1, 2), (4, 3)]), [2, 4])
            run.deadline = time.monotonic()
            with self.assertRaises(TimeoutError):
                run(time.sleep, [(1,)])

    @unittest.skipUnless(sys.platform == "linux", "RLIMIT_DATA は Linux だけで効く")
    def test_a_job_over_the_memory_limit_fails_alone(self):
        with contextlib.closing(cm.Readers()) as run:
            with self.assertRaises(MemoryError):
                run(bytearray, [(2 * cm.memory_share(),)])
            self.assertEqual(run(abs, [(-1,)]), [1])


class OcrDpiTest(unittest.TestCase):
    def test_large_pages_are_drawn_smaller(self):
        self.assertEqual(cm.ocr_dpi(595, 842), cm.OCR_DPI)
        self.assertEqual(cm.ocr_dpi(1684, 2384), cm.OCR_DPI)
        side = 14400 / 72 * cm.ocr_dpi(14400, 14400)
        self.assertLessEqual(side * side, cm.OCR_MAX_PIXELS)


class ReadingVersionsTest(unittest.TestCase):
    def test_only_pdfs_with_ocr_are_read_again(self):
        with tempfile.TemporaryDirectory() as folder, duckdb.connect() as con:
            con.execute(f"ATTACH '{folder}/lake.db' AS lake")
            con.execute("CREATE SCHEMA lake._source")
            con.execute("""CREATE TABLE lake._source.files AS SELECT * FROM (VALUES
                ('text', [{'transcription': 'pdf'}]), ('scan', [{'transcription': 'pdf'}, {'transcription': 'ocr'}]),
                ('again', [{'transcription': 'pdf'}]), ('other', NULL)) t(url, pages)""")
            cm.stored_versions(con, "lake._source.files")
            con.execute("""INSERT INTO lake._source._units (table_name, unit, version)
                SELECT '"lake"."_source"."files"', url, if(url = 'again', '2', '1') FROM lake._source.files""")
            with mock.patch.object(cm, "working_catalog", lambda _: contextlib.nullcontext(con)):
                found = cm.reading_versions("lake._source.files", ["text", "scan", "again", "other", "new"], before="1", now="2")
        self.assertEqual(found, {"text": "1", "scan": "2", "again": "2", "other": "1", "new": "2"})


class TitleTest(unittest.TestCase):
    def title(self, text: str, context: str) -> str:
        return cm.readable(text, cm.Link("u", text, context, "開催状況", context))

    def test_parts_get_the_name_in_the_row(self):
        self.assertEqual(cm.readable("開催根拠", cm.Link("u", "開催根拠", "", None, "")), "開催根拠")
        self.assertEqual(self.title("(1~30)", "平成26年6月17日 行動計画"), "行動計画 (1~30)")
        self.assertEqual(self.title("本文", ""), "開催状況 本文")


class DecodeTest(unittest.TestCase):
    def test_charsets(self):
        self.assertEqual(cm.decode('<meta charset="Shift_JIS">観光'.encode("cp932")), '<meta charset="Shift_JIS">観光')
        self.assertEqual(cm.decode("観光".encode("cp932")), "観光")


class FetchMaterialTest(unittest.TestCase):
    def material(self, title: str, text: str, **options) -> tuple[dict, list[Path]]:
        import pyarrow.parquet as pq
        import pymupdf

        folder = Path(tempfile.mkdtemp())
        document = pymupdf.open()
        document.new_page().insert_text((72, 72), text, fontname="japan")
        data = document.tobytes()

        def fetch_file(url, path, **_):
            path.write_bytes(data)
            return {"url": url, "sha256": "abc", "bytes": len(data), "retrieved_at": "2026-12-25T00:00:00+00:00"}

        link = dict.fromkeys(cm.LINK_COLUMNS) | {"url": BASE + "a.pdf", "title": title, "page_url": BASE}
        with mock.patch.object(cm, "fetch_file", fetch_file), mock.patch.object(cm, "_cid_map", lambda _: {}):
            cm.fetch_material(link, folder, "test", folder / "assets", **options)
        return pq.read_table(folder / "rows.parquet").to_pylist()[0], list((folder / "assets").glob("*"))

    def test_government_file_is_an_asset_with_text(self):
        row, assets = self.material("議事要旨", "内閣官房が作成した議事要旨の本文です。文字は二十文字を超えます。")
        self.assertEqual((row["provider"], row["asset_sha256"]), ("government", "abc"))
        self.assertEqual([path.name for path in assets], ["abc.pdf"])
        self.assertIn("議事要旨", row["pages"][0]["text"])
        self.assertEqual(row["pages"][0]["transcription"], "pdf")

    def test_outside_file_keeps_only_the_link(self):
        row, assets = self.material("資料1", "○○株式会社の取組の説明資料です。文字は二十文字を超えます。")
        self.assertEqual((row["provider"], row["asset_sha256"], row["pages"]), ("other", None, []))
        self.assertEqual(assets, [])

    def test_unsigned_file_follows_the_page_it_is_on(self):
        text = "業務の改善の進め方をまとめた資料です。文字は二十文字を超えます。"
        self.assertEqual(self.material("改善の進め方", text)[0]["provider"], "unknown")
        self.assertEqual(self.material("改善の進め方", text, all_official=True)[0]["provider"], "government")

    def test_known_maker_is_not_guessed(self):
        text = "○○株式会社の取組などを紹介する白書の全体です。文字は二十文字を超えます。"
        self.assertEqual(self.material("令和7年版 白書 全体版", text)[0]["provider"], "other")
        row, assets = self.material("令和7年版 白書 全体版", text, made_by="government")
        self.assertEqual((row["provider"], row["asset_sha256"], len(row["pages"])), ("government", "abc", 1))
        self.assertEqual(len(assets), 1)


if __name__ == "__main__":
    unittest.main()
