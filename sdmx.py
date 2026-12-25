"""SDMX 2.1 の REST API を出す配布元（OECD・Eurostat・ILO・ECB・BIS・ABS など）から、
データフローの一覧・構造・値を取る共通部品。

各データセットリポからは `shared/` に置いた dataset-shared 経由で読む:

    from shared import sdmx

    source = sdmx.Source("https://sdmx.oecd.org/public/rest")
    for flow in sdmx.dataflows(source):
        structure = sdmx.structure(source, flow)
        sdmx.download(source, flow, Path("data/x/data.csv"))
        sdmx.convert(Path("data/x/data.csv"), structure, Path("data/x"), flow)

- 構造は SDMX-ML 2.1（XML）で取る。どの配布元も出せる形式なので、配布元ごとの JSON の違いに合わせなくてよい
- 値は SDMX-CSV 1.0 で取る。1 行が 1 系列の 1 期で、列は次元・時期・値・属性
- convert は配布元ごとに違う次元の列を、系列キー（次元のコードを `.` でつないだもの）と
  次元の MAP にした縦長の Parquet にする。どのデータフローも同じ列の表になる:
  - series.parquet: dataflow, series_key, dimensions, attributes
  - observations.parquet: dataflow, series_key, time_period, value, attributes
  - dimensions.parquet: dataflow, position, dimension, name
  - codes.parquet: dataflow, dimension, code, name（値に出てきたコードだけ）

取得は標準ライブラリだけで書く（shared/fetch.py）。convert は DuckDB を使う。
"""

import csv
import http.client
import logging
import shutil
import time
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import quote
from urllib.request import Request

from shared.fetch import fetch, replacing, request

logger = logging.getLogger("pipelines")

STRUCTURE = "{http://www.sdmx.org/resources/sdmxml/schemas/v2_1/structure}"
COMMON = "{http://www.sdmx.org/resources/sdmxml/schemas/v2_1/common}"
XML_LANG = "{http://www.w3.org/XML/1998/namespace}lang"

STRUCTURE_XML = "application/vnd.sdmx.structure+xml;version=2.1"
DATA_CSV = "application/vnd.sdmx.data+csv;version=1.0.0"


@dataclass
class Source:
    """SDMX の REST API の入口。interval はリクエストの間を空ける秒数。"""

    base_url: str
    user_agent: str = "sdmx-client/1.0"
    interval: float = 3.0
    language: str = "en"
    data_accept: str = DATA_CSV  # ECB は版の指定を受け付けないので text/csv にする
    _last: float = field(default=0.0, repr=False)

    def get(self, path: str, accept: str, timeout: float = 600) -> bytes:
        self._wait()
        return fetch(
            f"{self.base_url.rstrip('/')}/{path}",
            headers={"Accept": accept, "User-Agent": self.user_agent},
            timeout=timeout,
        )

    def _wait(self) -> None:
        wait = self._last + self.interval - time.monotonic()
        if wait > 0:
            time.sleep(wait)
        self._last = time.monotonic()


@dataclass(frozen=True)
class Dataflow:
    agency: str
    id: str
    version: str
    name: str
    description: str

    @property
    def key(self) -> str:
        """データフローを指す名前。版は含めない（版が上がっても同じ表として続ける）。"""
        return f"{self.agency}:{self.id}"


@dataclass(frozen=True)
class Structure:
    dimensions: list[tuple[str, str]]  # (次元の ID, 名前)。並びは系列キーの並び
    series_attributes: list[str]  # 系列・グループ・データセットに付く属性
    observation_attributes: list[str]  # 値ごとに付く属性
    codes: dict[str, dict[str, str]]  # 次元の ID → コード → 名前


def _name(element: ET.Element, language: str) -> str:
    names = {n.get(XML_LANG): (n.text or "").strip() for n in element.findall(f"{COMMON}Name")}
    return names.get(language) or next(iter(names.values()), "")


def _description(element: ET.Element, language: str) -> str:
    texts = {n.get(XML_LANG): (n.text or "").strip() for n in element.findall(f"{COMMON}Description")}
    return texts.get(language) or next(iter(texts.values()), "")


def dataflows(source: Source) -> list[Dataflow]:
    """配布元の全データフロー。各データフローの最新の版だけ。

    ほかの API に移したもの（isExternalReference）は、この API から構造も値も取れないので除く。
    """
    root = ET.fromstring(source.get("dataflow/all/all/latest", STRUCTURE_XML))
    return [
        Dataflow(
            agency=e.get("agencyID", ""),
            id=e.get("id", ""),
            version=e.get("version", ""),
            name=_name(e, source.language),
            description=_description(e, source.language),
        )
        for e in root.iter(f"{STRUCTURE}Dataflow")
        if e.get("isExternalReference") != "true"
    ]


def _ref(parent: ET.Element | None) -> ET.Element | None:
    return None if parent is None else parent.find("Ref")


def structure(source: Source, flow: Dataflow) -> Structure:
    """データフローの次元・属性と、次元のコードの名前。"""
    path = f"dataflow/{quote(flow.agency)}/{quote(flow.id)}/{quote(flow.version)}?references=descendants"
    root = ET.fromstring(source.get(path, STRUCTURE_XML))

    dataflow = next(e for e in root.iter(f"{STRUCTURE}Dataflow") if e.get("id", "").lower() == flow.id.lower())
    dsd_ref = _ref(dataflow.find(f"{STRUCTURE}Structure"))
    dsd = next(
        e
        for e in root.iter(f"{STRUCTURE}DataStructure")
        if dsd_ref is None
        or (e.get("agencyID"), e.get("id")) == (dsd_ref.get("agencyID"), dsd_ref.get("id"))
    )

    concepts = {
        (scheme.get("id"), c.get("id")): _name(c, source.language)
        for scheme in root.iter(f"{STRUCTURE}ConceptScheme")
        for c in scheme.iter(f"{STRUCTURE}Concept")
    }
    codelists = {
        (cl.get("agencyID"), cl.get("id"), cl.get("version")): {
            c.get("id", ""): _name(c, source.language) for c in cl.iter(f"{STRUCTURE}Code")
        }
        for cl in root.iter(f"{STRUCTURE}Codelist")
    }

    def concept_name(component: ET.Element) -> str:
        ref = _ref(component.find(f"{STRUCTURE}ConceptIdentity"))
        if ref is None:
            return ""
        return concepts.get((ref.get("maintainableParentID"), ref.get("id")), "")

    def codes_of(component: ET.Element) -> dict[str, str]:
        ref = _ref(component.find(f"{STRUCTURE}LocalRepresentation/{STRUCTURE}Enumeration"))
        if ref is None:
            return {}
        key = (ref.get("agencyID"), ref.get("id"), ref.get("version"))
        found = codelists.get(key)
        if found is not None:
            return found
        # 版を省いた参照は同じ ID の表を使う
        return next((v for (a, i, _), v in codelists.items() if (a, i) == key[:2]), {})

    dims = sorted(
        dsd.iterfind(f".//{STRUCTURE}DimensionList/{STRUCTURE}Dimension"),
        key=lambda d: int(d.get("position") or 0),
    )
    time_dimensions = {d.get("id") for d in dsd.iter(f"{STRUCTURE}TimeDimension")}
    series_attributes, observation_attributes = [], []
    for a in dsd.iterfind(f".//{STRUCTURE}AttributeList/{STRUCTURE}Attribute"):
        relationship = a.find(f"{STRUCTURE}AttributeRelationship")
        # 時期にも紐づく属性は、同じ系列の中で期ごとに変わるので値の側に置く
        on_observation = relationship is not None and (
            relationship.find(f"{STRUCTURE}PrimaryMeasure") is not None
            or any(d.get("id") in time_dimensions for d in relationship.iterfind(f"{STRUCTURE}Dimension/Ref"))
        )
        (observation_attributes if on_observation else series_attributes).append(a.get("id", ""))

    return Structure(
        dimensions=[(d.get("id", ""), concept_name(d)) for d in dims],
        series_attributes=series_attributes,
        observation_attributes=observation_attributes,
        codes={d.get("id", ""): codes_of(d) for d in dims},
    )


def _check_last_row(path: Path) -> None:
    """最後の行が途中で切れていたら IncompleteRead を投げる（request が取り直す）。

    本文の途中で切れても、正常に終わった応答として届くことがある。
    """
    with open(path, "rb") as f:
        header = f.readline()
        size = f.seek(0, 2)
        f.seek(max(0, size - (1 << 16)))
        last = f.read().rpartition(b"\n")[2]
    if last and last.count(b",") < header.count(b","):
        raise http.client.IncompleteRead(last)


def download(source: Source, flow: Dataflow, path: Path, key: str = "all", timeout: float = 1800) -> None:
    """データフローの値を SDMX-CSV で path に書く。本文は少しずつ書く（大きいデータフローは数百 MB）。"""
    url = f"{source.base_url.rstrip('/')}/data/{quote(flow.agency)},{quote(flow.id)},{quote(flow.version)}/{key}"
    path.parent.mkdir(parents=True, exist_ok=True)
    source._wait()
    req = Request(url, headers={"Accept": source.data_accept, "User-Agent": source.user_agent})

    with replacing(path) as tmp:

        def write(response) -> None:
            with open(tmp, "wb") as f:
                shutil.copyfileobj(response, f, 1 << 20)
            _check_last_row(tmp)

        request(req, write, timeout=timeout)


def _quoted(value: str) -> str:
    return "'" + value.replace("'", "''") + "'"


def _identifier(value: str) -> str:
    return '"' + value.replace('"', '""') + '"'


def _map(columns: list[str]) -> str:
    """空でない値だけの MAP(VARCHAR, VARCHAR)。"""
    if not columns:
        return "MAP {}::MAP(VARCHAR, VARCHAR)"
    entries = ", ".join(f"{{'k': {_quoted(c)}, 'v': {_identifier(c)}}}" for c in columns)
    return f"map_from_entries(list_filter([{entries}], lambda e: e.v is not null and e.v <> ''))::MAP(VARCHAR, VARCHAR)"


def convert(csv_path: Path, structure: Structure, out_dir: Path, flow: Dataflow) -> int:
    """SDMX-CSV を縦長の Parquet 4 つにする。値の行数を返す。"""
    import duckdb

    out_dir.mkdir(parents=True, exist_ok=True)
    with open(csv_path, newline="") as f:
        header = next(csv.reader(f), [])
    present = set(header)
    dims = [d for d, _ in structure.dimensions]
    missing = [d for d in dims if d not in present]
    if missing or "TIME_PERIOD" not in present or "OBS_VALUE" not in present:
        raise ValueError(f"{flow.key}: SDMX-CSV の列が構造と合わない（無い列: {missing}）")
    series_attributes = [a for a in structure.series_attributes if a in present]
    observation_attributes = [a for a in structure.observation_attributes if a in present]

    key = " || '.' || ".join(f"coalesce({_identifier(d)}, '')" for d in dims)
    con = duckdb.connect()
    try:
        con.execute(
            # 引用符の要る値が後ろのほうだけにあると自動判定が外れるので、CSV の書き方を決めておく
            f"""create view rows as select * from read_csv(
                {_quoted(str(csv_path))}, header = true, all_varchar = true, delim = ',', quote = '"', escape = '"'
            )"""
        )
        dataflow = _quoted(flow.key)
        invalid = con.execute(
            "select count(*), min(OBS_VALUE) from rows where OBS_VALUE is not null and try_cast(OBS_VALUE as double) is null"
        ).fetchone()
        if invalid[0]:
            raise ValueError(f"{flow.key}: 数値でない値が {invalid[0]} 行ある（例: {invalid[1]!r}）")

        def copy(sql: str, name: str) -> None:
            con.execute(f"copy ({sql}) to {_quoted(str(out_dir / name))} (format parquet, compression zstd)")

        copy(
            f"""select {dataflow} as dataflow, {key} as series_key, TIME_PERIOD as time_period, value, attributes
            from (
                select *, try_cast(OBS_VALUE as double) as value,
                    {_map(observation_attributes)} as attributes
                from rows
            )
            where value is not null
            order by series_key, time_period""",
            "observations.parquet",
        )
        copy(
            f"""select {dataflow} as dataflow, {key} as series_key,
                any_value({_map(dims)}) as dimensions,
                any_value({_map(series_attributes)}) as attributes
            from rows
            group by all
            order by series_key""",
            "series.parquet",
        )
        con.execute("create table dims (position integer, dimension varchar, name varchar)")
        con.executemany(
            "insert into dims values (?, ?, ?)",
            [(i + 1, d, n) for i, (d, n) in enumerate(structure.dimensions)],
        )
        copy(f"select {dataflow} as dataflow, * from dims order by position", "dimensions.parquet")
        con.execute("create table names (dimension varchar, code varchar, name varchar)")
        con.executemany(
            "insert into names values (?, ?, ?)",
            [(d, c, n) for d, codes in structure.codes.items() for c, n in codes.items()],
        )
        used = " union ".join(f"select {_quoted(d)} as dimension, {_identifier(d)} as code from rows" for d in dims)
        copy(
            f"""select {dataflow} as dataflow, u.dimension, u.code, n.name
            from ({used}) u left join names n using (dimension, code)
            where u.code is not null
            order by u.dimension, u.code""",
            "codes.parquet",
        )
        return con.execute(f"select count(*) from {_quoted(str(out_dir / 'observations.parquet'))}").fetchone()[0]
    finally:
        con.close()
