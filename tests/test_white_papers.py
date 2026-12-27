"""white_papers.py のテスト。ネットワークを使わない部分だけを確かめる。

実行: uv run --no-project --python 3.13 --with duckdb --with pyarrow --with pymupdf python -m unittest tests.test_white_papers
"""

import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

# データセットリポと同じく shared パッケージとして読む
ROOT = Path(__file__).resolve().parents[1]
PACKAGE_DIR = Path(tempfile.mkdtemp())
(PACKAGE_DIR / "shared").symlink_to(ROOT)
sys.path.insert(0, str(PACKAGE_DIR))

from shared import council_materials
from shared.council_materials import Site
from shared.white_papers import WhitePaper, edition_links, edition_pages, find_edition

BASE = "https://www.example.go.jp/hakusho/"
INDEX = """<h2>防災白書</h2><ul><li><a href="r07/index.html">令和7年版</a></li><li><a href="r01/index.html">令和元年版</a></li>
<li><a href="past.html">昭和38年版〜令和6年版</a></li>
<li><a href="r07/en.pdf">令和7年版 英語版</a></li></ul><h2>食育白書</h2><ul><li><a href="s07.pdf">令和7年版</a></li></ul>"""
EDITION = """<h1>防災白書</h1><p><a href="pdf/1.pdf">第1章 2050年の姿(PDF/2MB)</a></p><p><a href="../index.html">一覧</a></p>
<p><a href="pdf/old.pdf">令和元年版 防災白書</a></p>"""
PAST = """<h2>防災白書</h2><ul><li>令和6年版 本文(<a href="r06/all.pdf">PDF</a>)</li><li><a href="h30/all.pdf">平成30年版</a></li></ul>"""


class FindEditionTest(unittest.TestCase):
    def test_forms(self):
        for text, expected in {
            "令和7年版": 2025,
            "令和元年版": 2019,
            "平成30年版": 2018,
            "令和8(2026)年版": 2026,
            "2024事務年度版": 2024,
            "運輸安全委員会年報2026": 2026,
            "第2章": None,
        }.items():
            self.assertEqual(find_edition(text), expected, text)


class EditionLinksTest(unittest.TestCase):
    def test_only_the_nearest_heading_applies_to_each_pdf(self):
        page = """
        <h2>出版許可について</h2>
        <p><a href="notice.pdf">こちら</a>・<a href="form.pdf">申請書</a></p>
        <h2>概要</h2><p><a href="outline.pdf">PDF全体版</a></p>
        <h2>概要英訳</h2><p><a href="translation.pdf">PDF全体版</a></p>
        <h2>英語版</h2><p><a href="english.pdf">2025年</a></p>
        <h2>訂正</h2><p><a href="correction.pdf">変更箇所</a></p>
        <h2>読者アンケート</h2><p><a href="survey.pdf">こちら</a></p>
        <h2>第1章 アンケート調査の結果</h2><p><a href="chapter.pdf">PDF</a></p>
        <h2>第2章 英語による情報提供</h2><p><a href="info.pdf">PDF</a></p>
        <h2>白書情報</h2>
        <p><a href="correction2.pdf">白書の訂正について</a></p>
        <p>本文（<a href="body.pdf">PDF</a>）、正誤表（<a href="errata.pdf">PDF</a>）</p>
        <p>関連情報：<a href="law.pdf">新旧対照条文</a></p>
        <p>（参照：<a href="reference.pdf">外部資料</a>）</p>
        <h2>白書説明動画</h2><p><a href="slides.pdf">説明資料</a></p>
        """
        pages = {BASE: '<a href="2025/">令和7年版</a>', BASE + "2025/": page}
        with mock.patch.object(council_materials, "fetch", lambda url, **_: pages[url].encode()):
            links = list(edition_links(WhitePaper("白書", BASE), Site("test", "", lambda _: False, "test", interval=0)))
        self.assertEqual([link["url"].split("/")[-1] for link in links], ["outline.pdf", "chapter.pdf", "info.pdf", "body.pdf"])

    def test_distinguishes_titles_from_language_and_revision_labels(self):
        titles = [
            "第14節 英語による行政対応・発信力強化に向けた取組",
            "第2章 英文開示の促進",
            "第3章 英語・日本語による情報提供",
            "2-1 防災基本計画の修正",
            "附属資料29 防災基本計画の主な修正経緯",
            "図表1-1-44 SNSユーザーを対象としたアンケート調査",
            "図表8-1-6 研修動画チラシ",
            "第4章 出版物の購入状況",
        ]
        labels = ["英語版", "英文版", "（英語）", "（英文）", "英語", "英文", "English", "Summary", "修正版", "修正箇所"]
        texts = titles + [f"白書 {label} (PDF/2MB)" for label in labels]
        texts += [
            "概要（2023年12月22日修正）［2.6MB］",
            "第1章（英語）",
            "第2章 正誤表",
            "第2章 修正箇所",
            "第1章（2023年12月22日修正）",
            "白書英文要旨",
            "白書 英語概要",
            "概要（英語・PDF）",
            "白書の購入方法",
            "読者アンケート",
            "出版許可についての文書",
            "広報チラシ",
        ]
        page = "<h2>令和7年版</h2>" + "".join(f'<p><a href="{i}.pdf">{text}</a></p>' for i, text in enumerate(texts))
        paper = WhitePaper("白書", BASE)
        with mock.patch.object(council_materials, "fetch", return_value=page.encode()):
            links = list(edition_links(paper, Site("test", "", lambda _: False, "test", interval=0)))
        self.assertEqual([link["url"] for link in links], [f"{BASE}{i}.pdf" for i in range(len(titles))])

    def test_follows_editions(self):
        pages = {BASE + "index.html": INDEX, BASE + "r07/index.html": EDITION, BASE + "past.html": PAST}
        paper = WhitePaper("防災白書", BASE + "index.html", "防災白書")
        with mock.patch.object(council_materials, "fetch", lambda url, **_: pages[url].encode()):
            links = sorted(edition_links(paper, Site("test", "", lambda _: False, "test", interval=0)), key=lambda link: link["url"])
        self.assertEqual(sorted((link["url"], link["meeting"]) for link in links), [(BASE + "r06/all.pdf", "2024"), (BASE + "r07/pdf/1.pdf", "2025")])
        self.assertEqual(links[1]["title"], "第1章 2050年の姿")

    def test_edition_url(self):
        paper = WhitePaper("防災白書", BASE + "index.html", edition_url=BASE + "r{previous}/r{reiwa}/index.html")
        pages = edition_pages(paper)
        self.assertEqual(pages[-1], (BASE + "r02/r03/index.html", 1, 2021))

    def test_pages_are_not_followed(self):
        page = """<h2>令和7年(2025年)</h2><h3>概要</h3><ul><li><a href="/a/20250613_plan_01.pdf">PDF(513KB)</a></li></ul>
<p><a href="/budget">令和8年度予算</a></p>"""
        paper = WhitePaper("計画", BASE + "plan", pages=(BASE + "plan",), dated_files=True)
        with mock.patch.object(council_materials, "fetch", lambda url, **_: {BASE + "plan": page}[url].encode()):
            links = list(edition_links(paper, Site("test", "", lambda _: False, "test", interval=0)))
        self.assertEqual([(link["meeting"], link["title"]) for link in links], [("2025", "概要")])


if __name__ == "__main__":
    unittest.main()
