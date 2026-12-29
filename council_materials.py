"""府省のサイトの会議のページから、資料の PDF の一覧・原本・文字起こしを取り込む共通部品。

各データセットリポからは `shared/` に置いた dataset-shared 経由で読む:

    from shared.council_materials import Site, ingest_files, ingest_links

    SITE = Site(
        catalog="cas",
        index_url="https://www.cas.go.jp/jp/seisakukaigi/index.html",
        is_council=lambda url: url.startswith("https://www.cas.go.jp/jp/seisaku"),
        user_agent=USER_AGENT,
    )
    links = ingest_links(SITE)
    ingest_files(SITE, links, max_minutes=120)

1. ingest_links: 会議の一覧から会議のページを開き、同じフォルダの下のページを 2 段までたどって、PDF への
   リンクを集める。単位は会議のページで、毎回取り直す。<catalog>._source.council_links に、リンクの文字・会議・
   回・開催日を書く
2. ingest_files: まだ取得していない PDF を取得し、ページごとに文字起こしする。単位は PDF の URL で、1 度だけ取得する。
   <catalog>._source.council_files に 1 行 1 PDF で書く。原本は data/assets/<sha256>.pdf に置く

府省の利用規約が対象にするのは府省が作ったものだけなので、資料を provider で分ける:

- government: 府省が作った資料。原本をアセットにし、文字起こしを持つ
- other: 企業・団体・有識者が出した資料。題名とリンクだけを持つ
- unknown: 作成者が分からず、同じ掲載ページに府省以外の提出資料がある資料。題名とリンクだけを持つ

PDF に文字が入っていないページ（スキャンや、文字を図形にしたスライド）は、国立国会図書館の NDLOCR-Lite
（CC BY 4.0）で文字にする。transcription に pdf（PDF の文字）か ocr（文字認識）を入れる。

使うデータセットは pyproject.toml に pymupdf・pyarrow・ndlocr-lite を追加する。
"""

import contextlib
import hashlib
import io
import json
import logging
import math
import multiprocessing
import os
import re
import sys
import tempfile
import threading
import time
import unicodedata
from collections import deque
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from concurrent.futures import ProcessPoolExecutor, wait
from concurrent.futures.process import BrokenProcessPool
from dataclasses import dataclass, field, replace
from datetime import date
from functools import cache
from html.parser import HTMLParser
from itertools import batched, chain
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import quote, urldefrag, urljoin, urlsplit

from shared.fetch import fetch, fetch_file
from shared.ingest import Result, compact, ingest, stored_versions, working_catalog, write_rows

logger = logging.getLogger("pipelines")

ASSETS = Path("data/assets")
INTERVAL = 1.0
CONNECTIONS = 2  # 1 つのサイトから同時に取得する PDF の数
GRACE_MINUTES = 10  # max_minutes を過ぎてから、始めた PDF の文字起こしを待つ長さ
BATCH = 100  # 1 つのファイルにまとめて書く PDF の数
MAX_DEPTH = 2
MAX_PAGES = 500  # 1 つの会議でたどるページの上限
SAMPLE_COUNCILS = 10  # FDL_WORKING が無い実行（ビルドの確認）で見る会議の数
OCR_MAX_CHARS = 20  # 文字がこれより少ないページは文字認識にかける
OCR_DPI = 200
OCR_MAX_PIXELS = 32_000_000  # A1 を OCR_DPI で描いた大きさ。これより大きいページは解像度を下げる
OCR_PAGES = 4  # 1 つのプロセスがまとめて文字認識するページの数。表の多いページは 1 ページに約 20 秒かかる
LEADERS = re.compile(r"([\W_])\1{2,}")

BLOCKS = {"tr", "li", "p", "dd", "dt", "div", "h1", "h2", "h3", "h4", "h5", "table", "ul", "ol", "dl"}
HEADINGS = {"h1", "h2", "h3", "h4", "h5"}
ERAS = {"昭和": 1925, "平成": 1988, "令和": 2018}
DATE = re.compile(r"(昭和|平成|令和|20|19)\s*(元|\d{1,2})\s*年\s*(?:\(\d{4}年?\)\s*)?(\d{1,2})\s*月\s*(\d{1,2})\s*日")
MEETING = re.compile(r"第\s*\d+\s*回")
SIZE = re.compile(r"\s*[((\[]\s*(?:PDF|pdf)[^))\]]*[))\]]\s*|\s*\[\s*PDF[^\]]*\]\s*|\s*[((\[]\s*[\d.,]+\s*[KMkm]B\s*[))\]]\s*")

BODIES = (
    "内閣官房|内閣府|内閣法制局|人事院|警察庁|個人情報保護委員会|公正取引委員会|金融庁|消費者庁|こども家庭庁|デジタル庁|復興庁|"
    "総務省|消防庁|法務省|出入国在留管理庁|公安調査庁|外務省|財務省|国税庁|文部科学省|スポーツ庁|文化庁|厚生労働省|"
    "農林水産省|林野庁|水産庁|経済産業省|資源エネルギー庁|特許庁|中小企業庁|国土交通省|観光庁|気象庁|海上保安庁|環境省|"
    "原子力規制庁|原子力規制委員会|防衛省|防衛装備庁|会計検査院"
)
# 府省の職の名前と、会議の事務局が作る文書の種類
OFFICIAL = re.compile(
    rf"{BODIES}|大臣|副大臣|政務官|官房長官|総理|事務局|各府省|各省庁|関係府省|関係省庁|"
    r"議事次第|議事要旨|議事概要|議事録|議事要録|出席者|座席|構成員(?!提出)|名簿|開催要[領綱]|設置要[領綱]|設置について|開催について|"
    r"根拠|運営要[領綱]|運営規程|運営について|決定|申合せ|申し合わせ|閣議|報道発表|答申|諮問|正誤表|用語集|白書|"
    r"基本計画|行動計画|基本方針|ガイドライン|指針|審議会.*報告|委員会.*報告|会議資料"
)
# 1 ページ目に出てくる府省の名前。スライドの隅に英語だけで書く府省がある
SIGNED = re.compile(rf"{BODIES}|閣議決定|本部決定|会議決定|関係省庁|MinistryofLand|MinistryofHealth|DigitalAgency|答申|諮問|審議会")
OUTSIDE = re.compile(
    r"株式会社|\(株\)|㈱|有限会社|合同会社|\(同\)|\(福\)|\(一社\)|\(公社\)|\(一財\)|\(公財\)|社団法人|財団法人|"
    r"特定非営利|NPO|大学|学院|高専|協会|協議会提出|連合会|連盟|連合提出|会議所|同友会|経団連|知事|市長|町長|村長|区長|"
    r"(?:委員|構成員|参考人|有識者|座長|議員|会長|社長|理事長|教授|代表|弁護士|氏|様)\s*(?:御|ご)?(?:提出|説明|発表|配布|資料|プレゼン)|"
    r"民間議員|ヒアリング資料|プレゼン資料"
)
BUNDLE = re.compile(r"次第.*資料|資料一式|一括|全体版|資料.*まとめ")

PART = re.compile(r"[\W\d_]*(?:本文|概要|全文|全体版|要旨|別紙|別添|参考|目次|表紙|その|こちら)?[\W\d_]*")

LINK_COLUMNS = ["url", "page_url", "council_url", "council", "meeting", "meeting_date", "heading", "label", "title"]


@dataclass(frozen=True)
class Link:
    url: str
    text: str  # リンクの文字
    context: str  # 同じ行（tr・li・p など）にある、リンクより前の文字
    heading: str | None  # 直前の見出し
    row: str  # 同じ行の文字の全体


@dataclass(frozen=True)
class Page:
    title: str  # h1、無ければ title
    text: str
    links: list[Link]


@dataclass(frozen=True)
class Site:
    catalog: str
    index_url: str
    is_council: Callable[[str], bool]
    user_agent: str
    # 会議のページからたどるリンクか。既定は会議のページと同じフォルダの下
    follows: Callable[[str, Link], bool] = lambda council, link: link.url.startswith(council.rsplit("/", 1)[0] + "/")
    # 会議の一覧が複数のページに分かれているとき、index_url からたどる一覧のページか
    is_index: Callable[[str], bool] = lambda _: False
    # 会議のページの題名 → 会議の名前。一覧のリンクの文字が「計画部会」のように親の会議の名前を含まないときに使う
    name: Callable[[str], str] | None = None
    extra_councils: Mapping[str, str] = field(default_factory=dict)  # 一覧に無い会議の URL → 名前
    interval: float = INTERVAL


def squeeze(text: str) -> str:
    return re.sub(r"\s+", " ", unicodedata.normalize("NFKC", text)).strip()


class _Reader(HTMLParser):
    """リンクと、その行・見出しの文字を集める。script と style は読まない。"""

    def __init__(self, base: str) -> None:
        super().__init__(convert_charrefs=True)
        self.base = base
        self.row: list[str] = []
        self.in_row = 0  # tr・li の中では、その中の p や div で行を区切らない
        self.outer: list[str | None] = []  # li に入る前の見出し
        self.pending: list[tuple[str, list[str], str, str | None]] = []
        self.links: list[Link] = []
        self.text: list[str] = []
        self.heading: str | None = None
        self.collect: dict[str, list[str]] = {}
        self.names: dict[str, str] = {}
        self.anchor: tuple[str, list[str], str] | None = None
        self.skip = 0

    def end_row(self) -> None:
        row = squeeze("".join(self.row))
        self.links += [Link(url, squeeze("".join(text)), before, heading, row) for url, text, before, heading in self.pending]
        self.pending, self.row = [], []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag in ("script", "style"):
            self.skip += 1
        elif tag in ("tr", "li"):
            # 「第9回(2021年2月1日)」の下に「議事録」「配布資料」が並ぶ入れ子の一覧では、親の項目の文字を見出しとみなす
            parent = squeeze("".join(self.row)) if tag == "li" and self.in_row else ""
            self.end_row()
            self.in_row += 1
            if tag == "li":
                self.heading = parent or self.heading
                self.outer.append(self.heading)
        elif tag in BLOCKS and not self.in_row:
            self.end_row()
        if tag in BLOCKS or tag in ("td", "th", "br"):
            self.row.append(" ")
            self.text.append("\n")
        if tag in HEADINGS or tag == "title":
            self.collect[tag] = []
        href = dict(attrs).get("href")
        if tag == "a" and href:
            self.close_anchor()
            self.anchor = (href, [], squeeze("".join(self.row)))

    def close_anchor(self) -> None:
        if self.anchor:
            href, text, before = self.anchor
            try:
                url = urldefrag(urljoin(self.base, href.strip()))[0]
            except ValueError:
                url = ""
            if url.startswith("http"):
                self.pending.append((url, text, before, self.heading))
        self.anchor = None

    def handle_endtag(self, tag: str) -> None:
        if tag in ("script", "style"):
            self.skip = max(0, self.skip - 1)
        if tag == "a":
            self.close_anchor()
        if tag in self.collect:
            name = squeeze("".join(self.collect.pop(tag)))
            if name:
                self.names.setdefault(tag, name)
                if tag != "title":
                    self.heading = name
        if tag in ("tr", "li"):
            self.end_row()
            self.in_row = max(0, self.in_row - 1)
            if tag == "li" and self.outer:
                self.heading = self.outer.pop()
        elif tag in BLOCKS and not self.in_row:
            self.end_row()

    def handle_data(self, data: str) -> None:
        if self.skip:
            return
        self.row.append(data)
        if "title" not in self.collect:
            self.text.append(data)
        for parts in self.collect.values():
            parts.append(data)
        if self.anchor:
            self.anchor[1].append(data)


def read_page(html: str, url: str) -> Page:
    reader = _Reader(url)
    reader.feed(html)
    reader.close()
    reader.close_anchor()
    reader.end_row()
    name = reader.names.get("h1") or re.split(r"[|｜]", reader.names.get("title", ""))[0].strip()
    return Page(name, unicodedata.normalize("NFKC", "".join(reader.text)), reader.links)


def decode(body: bytes) -> str:
    """HTML の本文。meta の charset で読み、書いていなければ UTF-8、読めなければ CP932 とみなす。"""
    named = re.search(rb"charset=[\"']?\s*([\w-]+)", body[:4000], re.IGNORECASE)
    names = [named.group(1).decode().lower()] if named else []
    for name in [*names, "utf-8", "cp932", "euc_jp"]:
        try:
            return body.decode({"shift_jis": "cp932", "shift-jis": "cp932", "x-sjis": "cp932"}.get(name, name))
        except (UnicodeDecodeError, LookupError):
            continue
    return body.decode(names[0] if names else "utf-8", "replace")


def find_date(text: str) -> date | None:
    """文の中で最初に出てくる年月日。和暦と西暦を読む。"""
    for era, year, month, day in DATE.findall(unicodedata.normalize("NFKC", text)):
        number = 1 if year == "元" else int(year)
        try:
            return date(ERAS[era] + number if era in ERAS else int(era) * 100 + number, int(month), int(day))
        except ValueError:
            continue
    return None


def find_meeting(text: str) -> str | None:
    found = MEETING.search(text)
    return re.sub(r"\s", "", found.group()) if found else None


def is_pdf(url: str) -> bool:
    return urlsplit(url).path.lower().endswith(".pdf")


def is_html(url: str) -> bool:
    name = urlsplit(url).path.rsplit("/", 1)[-1].lower()
    return "." not in name or name.endswith((".html", ".htm"))


def get_page(url: str, site: Site) -> Page | None:
    """url のページ。リンク切れ（429 以外の 4xx）は None を返す。"""
    time.sleep(site.interval)
    try:
        body = fetch(quote(url, safe="%/:=&?~#+!$,;'@()*[]"), user_agent=site.user_agent)
    except HTTPError as error:
        if error.code >= 500 or error.code == 429:
            raise
        return None
    return read_page(decode(body), url)


def councils(site: Site) -> dict[str, str]:
    """会議のページの URL → 名前。同じページに複数の会議の名前があるときは最初の名前。"""
    index = get_page(site.index_url, site)
    links = index.links if index else []
    for url in dict.fromkeys(link.url for link in links if link.url != site.index_url and site.is_index(link.url)):
        page = get_page(url, site)
        links = links + (page.links if page else [])
    found: dict[str, str] = {}
    for link in links:
        if site.is_council(link.url) and is_html(link.url) and link.url != site.index_url and link.text:
            found.setdefault(link.url, link.text)
    return found | dict(site.extra_councils)


def readable(title: str, link: Link) -> str:
    """「本文」「概要」「1~50」のように、それだけでは何の資料か分からない題名に、直前の文字か見出しを付ける。"""
    if title.upper() != "PDF" and not PART.fullmatch(title):
        return title
    before = squeeze(DATE.sub(" ", SIZE.sub(" ", link.context)))[:80] or link.heading or ""
    if title.upper() == "PDF":
        return SIZE.sub(" ", before).strip() or title
    return f"{before} {title}".strip()


def label_and_title(link: Link) -> tuple[str | None, str]:
    """資料番号と題名。リンクの文字からファイルの種類と大きさを除く。

    リンクの文字が「資料1」や「PDF」だけなら、同じ行の前にある文字を題名にする。
    """
    title = SIZE.sub(" ", link.text).strip()
    before = SIZE.sub(" ", link.context).strip()
    number = re.compile(r"^((?:参考|配[布付]|机上配[布付])?資料\s*[\d\-ー-]*(?:[((][^))]*[))])?)[\s::_]*(.*)$")
    own, near = number.match(title), number.match(before)
    if own and own.group(2):
        return own.group(1).strip(), own.group(2)
    if near and near.group(1) and not own and title:
        return near.group(1).strip(), title
    if (own or not title or title.upper() == "PDF") and before:
        rest = near.group(2) if near and near.group(2) else before
        return (own or near or [None, None])[1], rest
    return None, title


def council_links(council_url: str, council: str, site: Site) -> Iterator[dict]:
    """会議のページと、その下のページにある PDF へのリンク。同じ PDF は最初に出てきたものだけ。"""
    waiting = deque([(council_url, 0, None, None)])
    seen_pages, seen_files = {council_url}, set()
    while waiting:
        url, depth, day, meeting = waiting.popleft()
        page = get_page(url, site)
        if page is None:
            if depth == 0:
                raise RuntimeError(f"会議のページが無い: {url}")
            continue
        if depth == 0 and site.name:
            council = site.name(page.title) or council
        if depth:
            day = day or find_date(page.text)
            meeting = meeting or find_meeting(page.title) or find_meeting((page.text.partition(page.title)[2] if page.title else page.text)[:300])
        for link in page.links:
            # 行に回も日付も無いときだけ、直前の見出しを見る（見出しは次の見出しまで続くので、別の回のことがある）
            near = link.row if find_date(link.row) or find_meeting(link.row) else link.heading or ""
            link_day = find_date(near) or day
            link_meeting = find_meeting(near) or (meeting if link_day == day else None)
            if is_pdf(link.url) and link.url not in seen_files:
                seen_files.add(link.url)
                label, title = label_and_title(link)
                yield {
                    "url": link.url,
                    "page_url": url,
                    "council_url": council_url,
                    "council": council,
                    "meeting": link_meeting,
                    "meeting_date": link_day,
                    "heading": link.heading,
                    "label": label,
                    "title": readable(title, link) or link.url.rsplit("/", 1)[-1],
                }
            elif (
                depth < MAX_DEPTH
                and is_html(link.url)
                and link.url not in seen_pages
                and site.follows(council_url, link)
            ):
                if len(seen_pages) >= MAX_PAGES:
                    logger.warning("  %s: %d ページを超えた分はたどらない", council, MAX_PAGES)
                    site = replace(site, follows=lambda *_: False)
                    continue
                seen_pages.add(link.url)
                waiting.append((link.url, depth + 1, link_day, link_meeting))


def links_schema():
    import pyarrow as pa

    return pa.schema([(name, pa.date32() if name == "meeting_date" else pa.string()) for name in LINK_COLUMNS])


def page_version(url: str, site: Site) -> str | None:
    """会議のページのリンクから作るハッシュ。リンクが変わらなければ同じ値になる。"""
    page = get_page(url, site)
    links = sorted({(link.url, link.text) for link in page.links if is_pdf(link.url) or site.follows(url, link)}) if page else []
    return hashlib.sha256(json.dumps(links).encode()).hexdigest() if page else None


def ingest_links(
    site: Site, *, max_minutes: float | None = None, workers: int = 1, skip_unchanged: bool = False
) -> dict[str, dict]:
    """会議ごとに PDF へのリンクを取り込み、取り込んだ全部の会議のリンクを URL → 行で返す。

    skip_unchanged を付けると、会議のページのリンクが前回と同じ会議は、開催回のページをたどらない。
    会議が数百あって毎回全部をたどれないサイトで使う。
    """
    names = councils(site)
    if not os.environ.get("FDL_WORKING"):
        names = dict(list(names.items())[-SAMPLE_COUNCILS:])
    versions = {url: page_version(url, site) for url in names} if skip_unchanged else dict.fromkeys(names)
    table = f"{site.catalog}._source.council_links"
    ingest(
        table,
        versions,
        lambda unit, out: write_rows(council_links(unit, names[unit], site), out, links_schema()),
        max_minutes=max_minutes,
        save_minutes=None,
        workers=workers,
    )
    return stored_links(table, order="meeting_date")


def stored_links(table: str, *, order: str) -> dict[str, dict]:
    """取り込んだリンクを URL → 行で返す。order の新しい順に並べる。

    FDL_WORKING が無い実行では ingest が後ろから取るので、逆に並べる。
    """
    direction = "DESC NULLS LAST" if os.environ.get("FDL_WORKING") else "ASC NULLS FIRST"
    with working_catalog(table.split(".")[0]) as con:
        rows = con.execute(f"SELECT {', '.join(LINK_COLUMNS)} FROM {table} ORDER BY {order} {direction}, url").fetchall()
    # 同じ PDF が複数のページにあるときは、先に並ぶ行を使う
    found: dict[str, dict] = {}
    for row in rows:
        found.setdefault(row[0], dict(zip(LINK_COLUMNS, row)))
    return found


def provider(title: str, pages: Iterable[str] = ()) -> str:
    """資料を作ったのが府省か（government）、それ以外か（other）、分からないか（unknown）。

    題名で分からないときは、1 ページ目の先頭の文字を見る。議事次第と配布資料を 1 つにまとめた PDF は、
    どれか 1 ページの先頭に府省以外の作成者の名前があれば other にする。
    """
    title = unicodedata.normalize("NFKC", title)
    heads = [re.sub(r"\s+", "", page)[:300] for page in pages]
    if OUTSIDE.search(title):
        return "other"
    if BUNDLE.search(title):
        if any(OUTSIDE.search(head[:120]) for head in heads):
            return "other"
    elif OFFICIAL.search(title):
        return "government"
    if not heads:
        return "unknown"
    # 題名のすぐ近くにある名前を作成者とみなす。府省の名前が先にあれば府省の資料
    signed, outside = SIGNED.search(heads[0]), OUTSIDE.search(heads[0][:120])
    if outside and not (signed and signed.start() < outside.start()):
        return "other"
    return "government" if signed else "unknown"


@cache
def _cid_map(user_agent: str) -> dict[int, str]:
    from shared.pdf_text import load_cid_map

    return load_cid_map(user_agent)


@cache
def _ndlocr_main() -> Callable[[], object]:
    """ndlocr-lite のコマンドの本体。モデルの読み込みに 1 回 10 秒ほどかかるので、読み込んだモデルを使い回す。"""
    import cli
    import ocr as engine

    load_detector, load_recognizer = engine.get_detector, engine.get_recognizer
    detectors, recognizers = {}, {}

    def detector(args):
        if args.det_weights not in detectors:
            detectors[args.det_weights] = load_detector(args)
        return detectors[args.det_weights]

    def recognizer(args, weights_path=None):
        key = weights_path or args.rec_weights
        if key not in recognizers:
            recognizers[key] = load_recognizer(args, weights_path)
        return recognizers[key]

    engine.get_detector, engine.get_recognizer = detector, recognizer
    return cli.main


def _ndlocr(*options: str) -> None:
    main, argv = _ndlocr_main(), sys.argv
    sys.argv = ["ndlocr-lite", *options]
    try:
        with contextlib.redirect_stdout(io.StringIO()):
            main()
    finally:
        sys.argv = argv


def ocr_dpi(width: float, height: float) -> int:
    """ページの大きさ（ポイント）から決める、文字認識にかける画像の解像度。

    画像の大きさは紙の面積に比例し、数メートル四方のページをそのまま描くとメモリが足りなくなる。
    """
    return max(1, min(OCR_DPI, int(72 * math.sqrt(OCR_MAX_PIXELS / (width * height)))))


def ocr(path: Path, numbers: list[int]) -> dict[int, str]:
    """PDF のページ番号 → NDLOCR-Lite で読んだ文字。"""
    import pymupdf

    if not numbers:
        return {}
    with tempfile.TemporaryDirectory() as folder:
        images, texts = Path(folder, "images"), Path(folder, "texts")
        images.mkdir()
        texts.mkdir()
        with pymupdf.open(path) as document:
            for number in numbers:
                page = document[number - 1]
                page.get_pixmap(dpi=ocr_dpi(page.rect.width, page.rect.height)).save(images / f"{number}.png")
        _ndlocr("--sourcedir", str(images), "--output", str(texts), "--json-only")
        return {
            number: "\n".join(
                line["text"] for block in json.loads((texts / f"{number}.json").read_text())["contents"] for line in block
            )
            for number in numbers
            if (texts / f"{number}.json").exists()
        }


def unreadable(text: str) -> bool:
    """PDF の文字がほとんど無いか、対応表の無いフォントで記号に化けている。目次の点線や罫線のように続く記号は数えない。"""
    text = LEADERS.sub("", re.sub(r"\s", "", text))
    return len(text) < OCR_MAX_CHARS or sum(map(str.isalnum, text)) < len(text) / 2


def run_here(function: Callable, jobs: Sequence[tuple]) -> list:
    return [function(*job) for job in jobs]


def transcribe(path: Path, pages: list, run: Callable[[Callable, Sequence[tuple]], list] = run_here) -> list[dict]:
    """ページごとの文字起こし。pages（pdf_text.Page）のうち、文字を読めないページは文字認識で読む。"""
    sparse = [page.page for page in pages if unreadable(page.text)]
    read = dict(chain.from_iterable(part.items() for part in run(ocr, [(path, list(part)) for part in batched(sparse, OCR_PAGES)])))
    return [
        {
            "page": page.page,
            "page_label": page.label,
            "text": unicodedata.normalize("NFKC", read[page.page]) if read.get(page.page) else page.text,
            "transcription": "ocr" if read.get(page.page) else "pdf",
            "cid_repaired_chars": page.cid_repaired_chars,
        }
        for page in pages
    ]


def files_schema():
    import pyarrow as pa

    page = [
        ("page", pa.int32()),
        ("page_label", pa.string()),
        ("text", pa.string()),
        ("transcription", pa.string()),
        ("cid_repaired_chars", pa.int32()),
    ]
    text = [(name, pa.string()) for name in LINK_COLUMNS if name != "meeting_date"]
    return pa.schema(
        [
            *text,
            ("meeting_date", pa.date32()),
            ("provider", pa.string()),
            ("sha256", pa.string()),
            ("asset_sha256", pa.string()),
            ("bytes", pa.int64()),
            ("page_count", pa.int32()),
            ("retrieved_at", pa.string()),
            ("pages", pa.list_(pa.struct(page))),
        ]
    )


def embedded_pages(path: Path, user_agent: str) -> list | None:
    """PDF に入っている文字（pdf_text.Page）。開けない PDF と、パスワードの要る PDF は None。"""
    import pymupdf
    from shared.pdf_text import pdf_pages

    try:
        with pymupdf.open(path, filetype="pdf") as document:
            if document.needs_pass:
                return None
        return pdf_pages(path.read_bytes(), _cid_map(user_agent))
    except (pymupdf.FileDataError, pymupdf.EmptyFileError):
        return None


def read_material(
    path: Path,
    title: str,
    user_agent: str,
    all_official: bool,
    made_by: str | None,
    run: Callable[[Callable, Sequence[tuple]], list] = run_here,
) -> tuple[str, int, list[dict]] | None:
    """PDF の provider・ページ数・文字起こし。開けない PDF と、パスワードの要る PDF は None。

    文字起こしは府省の資料だけが持つ。
    """
    (plain,) = run(embedded_pages, [(path, user_agent)])
    if plain is None:
        return None
    kind = made_by or provider(title, [page.text for page in plain])
    pages = transcribe(path, plain, run) if kind != "other" else []
    # スキャンの PDF は、文字認識で読んだ文字でもう一度見分ける
    kind = provider(title, [page["text"] for page in pages]) if kind == "unknown" else kind
    kind = "government" if kind == "unknown" and all_official else kind
    return kind, len(plain), pages if kind == "government" else []


def memory_share() -> int:
    """PDF を読む 1 つのプロセスが使ってよいメモリ（バイト）。5 分の 1 を取得や書き込みに残し、CPU の数で分ける。"""
    return os.sysconf("SC_PAGE_SIZE") * os.sysconf("SC_PHYS_PAGES") * 4 // 5 // (os.cpu_count() or 1)


def _start_reader(turn, memory: int) -> None:
    """PDF を読むプロセスの CPU を 1 つに、メモリを memory バイトまでにする。

    文字認識は、決めないと全部の CPU を使って互いに待つ。メモリは、決めないと 1 つの PDF でマシンごと止まり、
    その回に取り込んだ分がすべて失われる。超えたときは、その PDF だけが MemoryError になる。
    """
    if sys.platform == "linux":
        import resource

        resource.setrlimit(resource.RLIMIT_DATA, (memory, memory))
    if hasattr(os, "sched_setaffinity"):
        with turn.get_lock():
            number, turn.value = turn.value, turn.value + 1
        cpus = sorted(os.sched_getaffinity(0))
        os.sched_setaffinity(0, {cpus[number % len(cpus)]})


class Readers:
    """PDF を読む処理を CPU の数のプロセスで動かす。PyMuPDF は複数のスレッドから使えない。

    プロセスが落ちたら（壊れた PDF やメモリ不足）、作り直して 1 度だけやり直す。deadline を過ぎても終わらない PDF は
    TimeoutError にして、次の回に回す。1 つの長い PDF のために、Sync の制限時間を超えて全部を失わないため。
    """

    def __init__(self, deadline: float = math.inf) -> None:
        self.deadline = deadline
        self.lock = threading.Lock()
        self.pool = self._start()

    @staticmethod
    def _start() -> ProcessPoolExecutor:
        context = multiprocessing.get_context("spawn")
        return ProcessPoolExecutor(os.cpu_count(), context, _start_reader, (context.Value("i", 0), memory_share()))

    def __call__(self, function: Callable, jobs: Sequence[tuple]) -> list:
        pool = self.pool
        try:
            return self._run(pool, function, jobs)
        except BrokenProcessPool:
            with self.lock:
                if self.pool is pool:
                    self.pool = self._start()
            return self._run(self.pool, function, jobs)

    def _run(self, pool: ProcessPoolExecutor, function: Callable, jobs: Sequence[tuple]) -> list:
        futures = [pool.submit(function, *job) for job in jobs]
        left = None if self.deadline == math.inf else max(0, self.deadline - time.monotonic())
        try:
            if wait(futures, timeout=left).not_done:
                raise TimeoutError("制限時間までに文字起こしが終わらない")
            return [future.result() for future in futures]
        finally:
            for future in futures:
                future.cancel()

    def close(self) -> None:
        self.pool.shutdown(cancel_futures=True)


class Pace:
    """サイトへのアクセスを、始める間隔を interval 秒以上、同時に CONNECTIONS 個までにする。"""

    def __init__(self, interval: float) -> None:
        self.interval = interval
        self.turn = threading.Lock()
        self.connections = threading.Semaphore(CONNECTIONS)

    @contextlib.contextmanager
    def access(self) -> Iterator[None]:
        with self.connections:
            with self.turn:
                time.sleep(self.interval)
            yield


def fetch_material(
    link: Mapping,
    out: Path,
    user_agent: str,
    assets: Path = ASSETS,
    *,
    all_official: bool = False,
    made_by: str | None = None,
    access: Callable[[], contextlib.AbstractContextManager] = contextlib.nullcontext,
    run: Callable[[Callable, Sequence[tuple]], list] = run_here,
) -> list[dict]:
    """PDF を 1 つ取得して out に 1 行の Parquet を書き、取得元のファイルの記録を返す。

    リンク切れ・PDF でない応答・開けない PDF は、何も書かずに空のリストを返す。
    all_official は、同じ掲載ページに府省以外の提出資料が無いこと。作成者の分からない資料も府省の資料とみなす。
    made_by は、作成者が配布元から分かっているときの provider の値。題名と本文からの見分けをしない。
    access はサイトに接続する間だけ入る。run は PDF を読む処理を別のプロセスで動かすときに渡す。
    """
    partial = out / "file.part"
    try:
        try:
            with access():
                source = fetch_file(quote(link["url"], safe="%/:=&?~#+!$,;'@()*[]"), partial, user_agent=user_agent)
        except HTTPError as error:
            if error.code >= 500 or error.code == 429:
                raise
            logger.info("  HTTP %d: %s", error.code, link["url"])
            return []
        with partial.open("rb") as file:
            if file.read(4) != b"%PDF":
                logger.info("  PDF ではない応答: %s", link["url"])
                return []
        found = read_material(partial, link["title"], user_agent, all_official, made_by, run)
        if found is None:
            logger.info("  開けないか、パスワードの要る PDF: %s", link["url"])
            return []
        kind, page_count, pages = found
        official = kind == "government"
        if official:
            assets.mkdir(parents=True, exist_ok=True)
            partial.replace(assets / f"{source['sha256']}.pdf")
    finally:
        partial.unlink(missing_ok=True)
    row = {
        **link,
        "provider": kind,
        "sha256": source["sha256"],
        "asset_sha256": source["sha256"] if official else None,
        "bytes": source["bytes"],
        "page_count": page_count,
        "retrieved_at": source["retrieved_at"],
        "pages": pages,
    }
    write_rows([row], out, files_schema())
    return [{**source, "page_url": link["page_url"]}]


def ingest_materials(
    table: str,
    links: Mapping[str, Mapping],
    units: Mapping[str, str],
    site: Site,
    options: Callable[[Mapping], dict],
    *,
    max_minutes: float | None = None,
) -> Result:
    """units の PDF を取り込む。文字起こしの間も、次の PDF の取得を続ける。

    options は、リンクの行から fetch_material に渡すオプションを作る。
    原本は fdl commit が最後に 1 度だけ上げるので、途中の保存はしない（原本の無い行を保存しないため）。
    """
    pace = Pace(site.interval)
    deadline = math.inf if max_minutes is None else time.monotonic() + (max_minutes + GRACE_MINUTES) * 60
    with contextlib.closing(Readers(deadline)) as run:
        result = ingest(
            table,
            units,
            lambda url, out: fetch_material(
                links[url], out, site.user_agent, access=pace.access, run=run, **options(links[url])
            ),
            max_minutes=max_minutes,
            save_minutes=None,
            # 文字起こしを待つスレッドの分だけ、CPU の数より多くする
            workers=CONNECTIONS + 2 * (os.cpu_count() or 1),
            batch=BATCH,
        )
    compact(table)
    return result


def reading_versions(table: str, urls: Iterable[str], *, before: str, now: str) -> dict[str, str]:
    """PDF ごとの読み方のバージョン。読み方を変えたときに now を上げる。

    前のバージョン (before) で取り込んだうち、文字認識をしたページの無い PDF は結果が変わらないので、取り直さない。
    """
    import duckdb

    with working_catalog(table.split(".")[0]) as con:
        stored = stored_versions(con, table)
        try:
            read = con.execute(f"SELECT url FROM {table} WHERE NOT coalesce(list_contains(list_transform(pages, lambda x: x.transcription), 'ocr'), false)")
            same = {url for (url,) in read.fetchall() if stored.get(url) == before}
        except duckdb.CatalogException:  # 初回は表が無い
            same = set()
    return {url: before if url in same else now for url in urls}


def ingest_files(site: Site, links: Mapping[str, Mapping], *, max_minutes: float | None = None) -> Result:
    """links のうち、題名で府省以外の資料と分かるものを除いた PDF を、新しい開催日のものから取り込む。"""
    mixed = {link["page_url"] for link in links.values() if provider(link["title"]) == "other"}
    wanted = [url for url, link in links.items() if provider(link["title"]) != "other"]
    return ingest_materials(
        f"{site.catalog}._source.council_files",
        links,
        reading_versions(f"{site.catalog}._source.council_files", wanted, before="1", now="2"),
        site,
        lambda link: {"all_official": link["page_url"] not in mixed},
        max_minutes=max_minutes,
    )
