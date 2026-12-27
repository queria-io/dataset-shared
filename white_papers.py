"""白書の掲載ページから、年版ごとの PDF の一覧・原本・文字起こしを取り込む共通部品。

各データセットリポからは `shared/` に置いた dataset-shared 経由で読む:

    from shared.white_papers import WhitePaper, ingest_white_papers

    PAPERS = [WhitePaper("防災白書", "https://www.bousai.go.jp/kaigirep/hakusho/index.html")]
    ingest_white_papers("cao", PAPERS, user_agent=USER_AGENT, max_minutes=60)

掲載ページから FIRST_EDITION 年以後の年版のページをたどって PDF を集め、取得と文字起こしは
council_materials.py の fetch_material で行う。白書は府省が作るので、すべて原本をアセットにする。

- <catalog>._source.white_paper_links: 1 行が掲載ページの PDF へのリンク 1 つ。白書ごとに毎回取り直す
- <catalog>._source.white_paper_files: 1 行が取得した PDF 1 つ。ページごとの文字起こしを pages に持つ

列は council_materials.py と同じで、council が白書の名前、meeting が年版（西暦の 4 桁）になる。
"""

import re
import unicodedata
from collections import deque
from collections.abc import Iterator, Sequence
from dataclasses import dataclass
from datetime import date
from urllib.parse import urlsplit

from shared.council_materials import (
    ERAS,
    LINK_COLUMNS,
    Link,
    Site,
    ingest_materials,
    get_page,
    is_html,
    is_pdf,
    label_and_title,
    links_schema,
    readable,
    reading_versions,
    stored_links,
)
from shared.ingest import Result, ingest, write_rows

FIRST_EDITION = 2021  # 令和3年版
MAX_DEPTH = 3
MAX_PAGES = 120
EDITION = re.compile(
    r"(昭和|平成|令和)\s*(元|\d{1,2})\s*(?:\([^)]*\))?\s*年|((?:19|20)\d\d)\s*(?:事務)?年|(?:年報|レポート|白書|リポート)\s*(20\d\d)"
)
OWN_EDITION = re.compile(r"(?:昭和|平成|令和)\s*(?:元|\d{1,2})\s*年(?:版|度)|(?:19|20)\d\d\s*年(?:版|度)")
BACK_ISSUES = re.compile(r"年版?\s*[~〜]|バックナンバー|過去の")
URL_YEAR = re.compile(r"/(20\d\d)/")
FILE_DATE = re.compile(r"/(20\d\d)[01]\d[0-3]\d_[^/]*$")
WHOLE = re.compile(r"PDF|本文|全体|一括|全文|概要|要旨|ダウンロード|目次|本編|第\s*[\d一二三四五六七八九十IVX]+\s*[部章編]|白書|報告", re.IGNORECASE)
SKIP = re.compile(r"English|Summary|英訳\b|英[語文]\s*(?:版|概要|要旨)|\b英[語文](?=$|[\s()/\[\]】])|\(英[語文]|正誤|修正(?:版|箇所|\))", re.IGNORECASE)
NOTICE = re.compile(r"訂正|修正|チラシ|ポスター|購入|アンケート|二次利用|出版許可|説明動画")
NUMBERED_TITLE = re.compile(r"第\s*[\d一二三四五六七八九十IVX]+\s*[部章編節項]|(?:図表|附属資料)\s*\d|\d+(?:-\d+)+\s")
ENGLISH = re.compile(r"/(?:english|en|eng)/", re.IGNORECASE)


@dataclass(frozen=True)
class WhitePaper:
    name: str
    url: str
    section: str | None = None  # 1 つのページに複数の白書があるときの、見出しかリンクの文字に含まれる語
    first_edition: int = FIRST_EDITION
    # 掲載ページから過去の年版をたどれないときの、年版のページの URL。{reiwa} に令和の年（2 桁）、{previous} にその前の年が入る
    edition_url: str | None = None
    # PDF がすべて載っているページ。渡すと、このページだけを読み、リンク先のページをたどらない
    pages: tuple[str, ...] = ()
    # 年がファイル名の日付（20250613_plan.pdf）にしか無いときに True にする
    dated_files: bool = False


def find_edition(text: str) -> int | None:
    """「令和7年版」「2025年度」などの年を西暦で返す。"""
    found = EDITION.search(unicodedata.normalize("NFKC", text))
    if not found:
        return None
    era, number, year, issue = found.groups()
    return int(year or issue) if year or issue else ERAS[era] + (1 if number == "元" else int(number))


def skip_label(text: str) -> bool:
    """英語版や正誤表は常に除く。案内と同じ語が章題や図表名にあるときは残す。"""
    return bool(SKIP.search(text) or (NOTICE.search(text) and not NUMBERED_TITLE.match(text)))


def edition_links(paper: WhitePaper, site: Site) -> Iterator[dict]:
    """白書の掲載ページと年版のページにある PDF へのリンク。同じ PDF は最初に出てきたものだけ。"""
    waiting = deque(first_pages(paper))
    pages, files = {url.partition("#")[0] for url, _, _ in waiting}, set()
    while waiting:
        url, depth, edition = waiting.popleft()
        page = get_page(url, site)
        if page is None:
            if depth == 0 or paper.pages:
                raise RuntimeError(f"掲載ページが無い: {url}")
            continue
        for link in page.links:
            if edition is None and not paper.pages and link.url not in pages and is_back_issues(link, url):
                pages.add(link.url)
                waiting.append((link.url, 0, None))
                continue
            # 年版のページの中では年を読まない。前の年版との比較や、統計の年を年版と間違えるため
            year = edition or edition_of(link) or (file_year(link.url) if paper.dated_files else None)
            if edition and is_older(link.text, paper.first_edition):
                continue
            if year is None or not paper.first_edition <= year <= date.today().year:
                continue
            if skip_label(link.text) or ENGLISH.search(link.url):
                continue
            if edition is None and paper.section and paper.section not in f"{link.heading} {link.row}":
                continue
            if is_pdf(link.url):
                # 「こちら」「申請書」などは、直近の見出しで用途が分かる。
                if skip_label(link.heading or ""):
                    continue
                # 「本文(PDF)、正誤表(PDF)」のように同じ行に並ぶ場合は直前だけを見る。
                if link.context.rstrip(" (").endswith("正誤表") or link.context.lstrip("(").startswith(("関連情報:", "参照:")):
                    continue
                # 別のサイトの PDF は、白書が引用した資料なので除く
                if link.url not in files and urlsplit(link.url).hostname == urlsplit(paper.url).hostname:
                    files.add(link.url)
                    yield link_row(paper, link, url, year)
            elif (
                depth < MAX_DEPTH
                and is_html(link.url)
                and ("HTML" not in link.text or "PDF" in link.text)
                and link.url not in pages
                and len(pages) < MAX_PAGES
                and urlsplit(link.url).hostname == urlsplit(paper.url).hostname
                and (edition is None or (below(url, link.url) and WHOLE.search(link.text)))
            ):
                pages.add(link.url)
                waiting.append((link.url, depth + 1, year))


def first_pages(paper: WhitePaper) -> list[tuple[str, int, int | None]]:
    """最初に読むページ。（URL、たどった深さ、年版）の組で返す。"""
    if paper.pages:
        return [(url, MAX_DEPTH, None) for url in paper.pages]
    return edition_pages(paper) if paper.edition_url else [(paper.url, 0, None)]


def edition_pages(paper: WhitePaper) -> list[tuple[str, int, int]]:
    years = range(date.today().year, paper.first_edition - 1, -1)
    numbers = [(year, year - ERAS["令和"]) for year in years]
    return [(paper.edition_url.format(reiwa=f"{n:02}", previous=f"{n - 1:02}"), 1, year) for year, n in numbers]


def edition_of(link: Link) -> int | None:
    """リンクの文字・行・見出し・URL の順に年版を探す。"""
    found = (find_edition(text) for text in (link.text, link.row, link.heading or ""))
    year = URL_YEAR.search(link.url)
    return next(filter(None, found), int(year.group(1)) if year else None)


def file_year(url: str) -> int | None:
    found = FILE_DATE.search(url)
    return int(found.group(1)) if found else None


def is_older(text: str, first_edition: int) -> bool:
    """「令和2年版…」のように、対象より前の年版を名乗るリンクか。年版の前の年度を書く白書があるので 1 年は許す。"""
    own = OWN_EDITION.search(unicodedata.normalize("NFKC", text))
    year = own and find_edition(own.group())
    return year is not None and year < first_edition - 1


def is_back_issues(link: Link, page_url: str) -> bool:
    """「昭和44年版~令和7年版」のような、過去の年版の一覧へのリンクか。"""
    text = unicodedata.normalize("NFKC", link.text)
    return bool(BACK_ISSUES.search(text)) and is_html(link.url) and below(page_url, link.url)


def below(page: str, url: str) -> bool:
    folder = page.partition("//")[2].rsplit("/", 1)[0] + "/"
    return url.partition("//")[2].startswith(folder)


def link_row(paper: WhitePaper, link: Link, page_url: str, edition: int) -> dict:
    label, title = label_and_title(link)
    return dict.fromkeys(LINK_COLUMNS) | {
        "url": link.url,
        "page_url": page_url,
        "council_url": paper.url,
        "council": paper.name,
        "meeting": str(edition),
        "heading": link.heading,
        "label": label,
        "title": readable(title, link) or link.url.rsplit("/", 1)[-1],
    }


def ingest_white_papers(
    catalog: str, papers: Sequence[WhitePaper], *, user_agent: str, max_minutes: float | None = None
) -> Result:
    """白書の PDF を新しい年版から取り込む。原本は最後の commit で上げるので、途中の保存はしない。"""
    named = {paper.name: paper for paper in papers}
    site = Site(catalog, "", lambda _: False, user_agent)
    table = f"{catalog}._source.white_paper_links"
    ingest(
        table,
        dict.fromkeys(named),
        lambda unit, out: write_rows(edition_links(named[unit], site), out, links_schema()),
        save_minutes=None,
    )
    links = stored_links(table, order="meeting")

    return ingest_materials(
        f"{catalog}._source.white_paper_files",
        links,
        reading_versions(f"{catalog}._source.white_paper_files", links, before="2", now="3"),
        site,
        lambda _: {"made_by": "government"},
        max_minutes=max_minutes,
    )
