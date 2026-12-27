"""変わった単位だけを取得して、作業中のカタログの表を単位ごとに入れ替える。

単位は、取得と入れ替えをまとめて行う範囲（統計表 1 つ、1 か月分、1 日分など）。データセットは
単位の一覧と、1 単位の取り方だけを書く:

    from shared.ingest import ingest, write_batches

    ingest(
        "e_stat._source.small_area",
        {table["@id"]: table["UPDATED_DATE"] for table in tables},  # 単位 → 版
        lambda unit, out: write_batches(fetch_table(unit), out),
    )

- 前回と版が同じ単位は取得しない。版が None の単位は毎回取得する
- fetch(unit, out) はフォルダ out に Parquet を書く。何も書かなければ 0 件として扱う。単位ごとに書いて入れるので、
  表の全体が大きくても、メモリは 1 単位分しか使わない
- 消して入れるのと版の記録は、単位ごとに 1 つのトランザクションで行う。途中で止まっても、
  単位の一部だけが入った表にはならない
- workers を指定すると、その数の単位を同時に取得する。書き込みは 1 つずつ行う
- 小さい単位が何千もあるときは batch を指定する。その数の単位をまとめて 1 つのファイルに書くので、
  公開先に上げるファイルと、次の回に読むファイルが減る
- 取得し終えた単位のファイルは data/ingest/ に残る。やり直すと、版が同じなら取得せずに読む
- 取得に失敗した単位と、行数が前回の半分未満に減った単位は、前の行を残して次に進む。版を記録しない
  ので、次の回に取り直す。その数が単位の 1 割を超えたら止まる
- remove_missing を指定すると、一覧から無くなった単位の行を消し、_units に消した時刻 (removed_at) を残す
- 前回も今回も 0 件の単位は、版と checked_at だけを更新する
- 取得に時間がかかるときは、save_minutes 分ごとに、入れ替え終えた単位を apply ブランチのバージョンとして
  公開先に保存する。main には入れない。後の処理が失敗しても、次の回は保存した続きから始まる
- 増えた列は表に足す。列の型が変わったら止まる
- 公開中の表から載せ替えるときは、先に seed で表と版を埋めると、取り直さずに続きから始められる

表には単位を入れた _unit 列が付く。同じスキーマの _units に、単位ごとの版・行数・取り込んだ時刻
(loaded_at)・版を最後に確かめた時刻 (checked_at)・一覧から無くなって消した時刻 (removed_at) を記録する。
fetch が取得したファイルの記録（fetch.fetch_file が返す行に page_url を足したもの）のリストを返すと、
同じスキーマの _source_files に単位ごとに記録する。
DuckDB の接続は scripts/build-fdl.sh が渡す FDL_WORKING と FDL_DATA_PATH から開く。FDL_WORKING が無い
実行（PR のビルド確認）では target/<カタログ>.duckdb に書き、units の後ろから、行のある単位が sample 個そろうまで取得する。
"""

import contextlib
import json
import logging
import os
import shutil
import subprocess
import time
from collections import deque
from collections.abc import Callable, Iterable, Iterator, Mapping
from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait
from dataclasses import dataclass, field
from datetime import date, timedelta
from itertools import batched
from pathlib import Path
from urllib.parse import quote

logger = logging.getLogger("pipelines")

FILES = Path("data/ingest")
LOCAL = Path("target")
UNIT = "_unit"
VERSIONS = "_units"
SAVE_TRIES = 2
MAX_FILES = 200  # compact は、ファイルがこれより多い表だけをまとめる
SOURCE_FILES = "_source_files"
SOURCE_COLUMNS = {
    "url": "VARCHAR",
    "page_url": "VARCHAR",
    "sha256": "VARCHAR",
    "bytes": "BIGINT",
    "media_type": "VARCHAR",
    "retrieved_at": "TIMESTAMPTZ",
    "etag": "VARCHAR",
    "last_modified": "VARCHAR",
}
Fetch = Callable[[str, Path], Iterable[Mapping] | None]


@dataclass(frozen=True)
class Result:
    loaded: list[str] = field(default_factory=list)  # 入れ替えた単位
    unchanged: list[str] = field(default_factory=list)  # 版が同じで取得しなかった単位と、0 件のままの単位
    remaining: list[str] = field(default_factory=list)  # 時間切れで次の回に残した単位
    removed: list[str] = field(default_factory=list)  # 一覧から無くなり、行を消した単位
    failed: list[str] = field(default_factory=list)  # 取得できず、前の行を残した単位


@dataclass
class _Unsaved:
    seconds: float = 0.0  # 最後の保存から、取得と入れ替えにかけた時間


_unsaved = _Unsaved()


def periods(
    first: date, by: str = "month", *, refetch_days: int, ahead_days: int = 0, today: date | None = None
) -> dict[str, str | None]:
    """first から今日（ahead_days を渡すと、その日数だけ先の日）までの期間を ingest の units の形で返す。by は "day"・"month"・"year"。

    終わってから refetch_days 日を過ぎた期間は "settled" を版にして、1 度だけ取得する。それより新しい
    期間は版を None にして、毎回取得する。
    """
    today = today or date.today()
    length = {"day": 10, "month": 7, "year": 4}[by]
    days = ((first + timedelta(i)) for i in range((today - first).days + ahead_days + 1))
    # 同じ期間の日は後の日が残るので、期間の最後の日になる
    last_days = {day.isoformat()[:length]: day for day in days}
    return {unit: "settled" if (today - last).days > refetch_days else None for unit, last in last_days.items()}


def _text(value: str) -> str:
    return "'" + value.replace("'", "''") + "'"


def _name(value: str) -> str:
    return '"' + value.replace('"', '""') + '"'


@contextlib.contextmanager
def working_catalog(alias: str) -> Iterator:
    """fdl clone が作った作業中のカタログを alias の名前で開く。

    FDL_WORKING が無ければ target/<alias>.duckdb を開く。ci/profiles.yml の path と同じファイルにして、
    dbt がこの表を source として読めるようにする。
    """
    import duckdb

    if not os.environ.get("FDL_WORKING"):
        LOCAL.mkdir(parents=True, exist_ok=True)
        with duckdb.connect() as con:
            con.execute("SET python_enable_replacements = false")
            con.execute(f"ATTACH {_text(str(LOCAL / f'{alias}.duckdb'))} AS {_name(alias)}")
            yield con
        return

    from shared.scripts import fdl_read

    con = duckdb.connect(config={"custom_user_agent": os.environ.get("QUERIA_USER_AGENT", "")})
    try:
        con.execute("SET python_enable_replacements = false")  # 表と同じ名前の Python の変数を読まない
        con.execute("INSTALL ducklake; LOAD ducklake; INSTALL sqlite; LOAD sqlite; INSTALL httpfs; LOAD httpfs")
        fdl_read.refresh(con)
        _attach(con, alias)
        yield con
    finally:
        con.close()


def _attach(con, alias: str) -> None:
    con.execute(
        f"ATTACH {_text('ducklake:' + os.environ['FDL_WORKING'])} AS {_name(alias)} "
        f"(DATA_PATH {_text(os.environ['FDL_DATA_PATH'])}, OVERRIDE_DATA_PATH true, "
        f"META_TYPE 'sqlite', DATA_INLINING_ROW_LIMIT 0)"
    )


def _fdl(*args: str) -> bool:
    return subprocess.run(["fdl", *args]).returncode == 0


def _save(con, alias: str) -> None:
    """作業中のカタログをバージョンにして、作業中のブランチ (apply) に push する。

    fdl push はカタログのファイルを作り直すので、そのあいだは切り離す。メッセージに Built-From を書かないので、
    このバージョンが apply の先頭にあるあいだ、次の回はビルドを省かない (scripts/built_from.py)。
    保存できなくても取得は続ける。push できなかった分は、次の保存かビルドの最後の commit に入る。
    """
    working = os.environ["FDL_WORKING"]
    author = ["--author", os.environ["FDL_AUTHOR"]] if os.environ.get("FDL_AUTHOR") else []
    con.execute(f"DETACH {_name(alias)}")
    try:
        saved = _fdl("commit", working, "-m", "Save the fetched units", *author) and any(
            _fdl("push", working, "--no-profile") for _ in range(SAVE_TRIES)
        )
    finally:
        _attach(con, alias)
    if saved:
        logger.info("  %s: ここまでに取得した分を保存した", alias)
    else:
        logger.warning("  %s: 途中の保存に失敗した。取得は続ける", alias)


def write_batches(batches: Iterable, out: Path) -> None:
    """Arrow の表を 1 つずつ Parquet に書く。全部をメモリに載せない。"""
    import pyarrow.parquet as pq

    for i, batch in enumerate(batches):
        pq.write_table(batch, out / f"{i:05d}.parquet", compression="zstd")


def write_rows(rows: Iterable[Mapping], out: Path, schema, size: int = 50_000) -> None:
    """dict の行を size 件ずつ Parquet に書く。schema は pyarrow.Schema。

    型を行から推定すると、値が全部 None の列の型が単位ごとに変わるので、schema で決める。
    """
    import pyarrow as pa
    import pyarrow.parquet as pq

    names = set(schema.names)
    unknown: set[str] = set()
    with pq.ParquetWriter(out / "rows.parquet", schema, compression="zstd") as writer:
        for chunk in batched(rows, size):
            unknown.update(name for row in chunk for name in row.keys() - names)
            writer.write_table(pa.Table.from_pylist(list(chunk), schema))
    if unknown:
        logger.warning("  schema に無い項目は書かない: %s", ", ".join(sorted(unknown)))


def _fetched(fetch: Fetch, unit: str, version: str | None, folder: Path) -> Path:
    """unit のファイルを置いたフォルダ。同じ版を取得し終えていれば取得しない。"""
    out = folder / quote(unit, safe="")
    done = out / "version"
    if version is not None and done.exists() and done.read_text() == version:
        return out
    shutil.rmtree(out, ignore_errors=True)
    out.mkdir(parents=True)
    sources = [{name: row.get(name) for name in SOURCE_COLUMNS} for row in fetch(unit, out) or ()]
    (out / "sources.json").write_text(json.dumps(sources, ensure_ascii=False))
    done.write_text(version or "")
    return out


def _fetch_ahead(
    fetch_unit: Callable[[str], Path], units: list[str], workers: int, deadline: float, ahead: int = 1
) -> Iterator[tuple[str, Future]]:
    """単位と取得の結果を units の順に返す。取得は同時に workers 個まで進め、deadline を過ぎたら新しく始めない。

    時間のかかる単位を待つ間も、workers が 2 以上なら ahead 個先まで取得を進める。
    """
    size = max(workers, ahead) if workers > 1 else 1
    waiting = deque(units)
    running: deque = deque()
    pool = ThreadPoolExecutor(workers)
    try:
        while waiting or running:
            active = [future for _, future in running if not future.done()]
            while waiting and len(active) < workers and len(running) < size and time.monotonic() <= deadline:
                unit = waiting.popleft()
                running.append((unit, pool.submit(fetch_unit, unit)))
                active.append(running[-1][1])
            if not running:
                return
            if running[0][1].done():
                yield running.popleft()
            else:
                wait(active, return_when=FIRST_COMPLETED)
    finally:
        pool.shutdown(cancel_futures=True)


def _columns(con, relation: str) -> dict:
    """列の名前 → DuckDB の型。"""
    query = con.sql(f"SELECT * FROM {relation} LIMIT 0")
    return dict(zip(query.columns, query.types))


def _additions(path: tuple[str, ...], old, new) -> list[tuple[tuple[str, ...], object]]:
    """old を new も入る型にするために足す、STRUCT の項目。ほかの型の違いは止める。"""
    if old == new:
        return []
    if old.id != "struct" or new.id != "struct":
        raise RuntimeError(f"{'.'.join(path)}: 型が {old} から {new} に変わった")
    fields = dict(old.children)
    return [
        addition
        for name, kind in new.children
        for addition in (_additions((*path, name), fields[name], kind) if name in fields else [((*path, name), kind)])
    ]


def _source(files: Path) -> str:
    return f"read_parquet({_text(str(files / '*.parquet'))}, union_by_name = true)"


@dataclass(frozen=True)
class Ready:
    unit: str
    version: str | None
    files: Path
    rows: int


def _replace(con, table: str, versions: str, ready: list[Ready]) -> None:
    """ready の単位の行と記録を、1 つのトランザクションで入れ替える。

    ファイルの無い（0 件の）単位は、前の行を消して記録だけを書く。表は、行のある単位が来るまで作らない。
    """
    filled = [item for item in ready if any(item.files.glob("*.parquet"))]
    for item in filled:
        if UNIT in _columns(con, _source(item.files)):
            raise RuntimeError(f"{item.unit}: 列の名前 {UNIT} は使えない")
    rows = " UNION ALL BY NAME ".join(f"SELECT {_text(item.unit)} AS {UNIT}, * FROM {_source(item.files)}" for item in filled)
    names = [item.unit for item in ready]
    con.execute("BEGIN")
    try:
        if filled:
            con.execute(f"CREATE TABLE IF NOT EXISTS {table} AS SELECT * FROM ({rows}) LIMIT 0")
            existing = _columns(con, table)
            for name, kind in _columns(con, f"({rows})").items():
                added = _additions((name,), existing[name], kind) if name in existing else [((name,), kind)]
                for path, column in added:
                    con.execute(f"ALTER TABLE {table} ADD COLUMN {'.'.join(map(_name, path))} {column}")
        if filled or _exists(con, table):
            con.execute(f"DELETE FROM {table} WHERE list_contains(?::VARCHAR[], {UNIT})", [names])
        if filled:
            con.execute(f"INSERT INTO {table} BY NAME {rows}")
        _record(con, versions, table, ready)
        _record_sources(con, versions, table, ready)
        con.execute("COMMIT")
    except BaseException:
        con.execute("ROLLBACK")
        raise


def compact(table: str) -> None:
    """ingest した表と記録の表の、小さいファイルをまとめる。行は変わらない。

    1 単位が小さいまま何千回も取り込むと、読み込みと公開に時間がかかる。大きい単位の表は書き直す量が多いので、
    ingest からは呼ばない。
    """
    if not os.environ.get("FDL_WORKING"):
        return
    catalog, schema, name = table.split(".")
    with working_catalog(catalog) as con:
        files = dict(con.execute("SELECT table_name, file_count FROM ducklake_table_info(?)", [catalog]).fetchall())
        for each in (name, VERSIONS, SOURCE_FILES):
            if files.get(each, 0) > MAX_FILES:
                con.execute("CALL ducklake_merge_adjacent_files(?, ?, schema => ?)", [catalog, each, schema])
                logger.info("  %s: %d 個のファイルをまとめた", each, files[each])


def stored_versions(con, table: str) -> dict[str, str]:
    """取り込み済みの単位と、そのときのバージョン。"""
    target, versions = _prepare(con, table)
    return dict(con.execute(f"SELECT unit, version FROM {versions} WHERE table_name = ? AND removed_at IS NULL", [target]).fetchall())


def _record(con, versions: str, table: str, ready: list[Ready]) -> None:
    names = [item.unit for item in ready]
    con.execute(f"DELETE FROM {versions} WHERE table_name = ? AND list_contains(?::VARCHAR[], unit)", [table, names])
    con.execute(
        f"INSERT INTO {versions} (table_name, unit, version, rows, loaded_at, checked_at) "
        "SELECT ?, unnest(?::VARCHAR[]), unnest(?::VARCHAR[]), unnest(?::BIGINT[]), now(), now()",
        [table, names, [item.version for item in ready], [item.rows for item in ready]],
    )


def _sources_table(versions: str) -> str:
    return f"{versions.rpartition('.')[0]}.{_name(SOURCE_FILES)}"


def _record_sources(con, versions: str, table: str, ready: list[Ready]) -> None:
    """取得元のファイルの記録を入れ替える。記録の表は、記録を返す単位が来るまで作らない。"""
    target = _sources_table(versions)
    records = [
        [item.unit, *(row[name] for name in SOURCE_COLUMNS)]
        for item in ready
        if (path := item.files / "sources.json").exists()
        for row in json.loads(path.read_text())
    ]
    if records:
        columns = ", ".join(f"{name} {kind}" for name, kind in SOURCE_COLUMNS.items())
        con.execute(f"CREATE TABLE IF NOT EXISTS {target} (table_name VARCHAR, unit VARCHAR, {columns})")
    if _exists(con, target):
        con.execute(
            f"DELETE FROM {target} WHERE table_name = ? AND list_contains(?::VARCHAR[], unit)",
            [table, [item.unit for item in ready]],
        )
    if records:
        kinds = ["VARCHAR", *SOURCE_COLUMNS.values()]
        con.execute(
            f"INSERT INTO {target} (table_name, unit, {', '.join(SOURCE_COLUMNS)}) "
            f"SELECT ?, {', '.join(f'unnest(?::{kind}[])' for kind in kinds)}",
            [table, *map(list, zip(*records))],
        )


def _remove(con, table: str, versions: str, units: list[str]) -> None:
    sources = _exists(con, _sources_table(versions))
    con.execute("BEGIN")
    try:
        for unit in units:
            con.execute(f"DELETE FROM {table} WHERE {UNIT} = ?", [unit])
            con.execute(f"UPDATE {versions} SET removed_at = now() WHERE table_name = ? AND unit = ?", [table, unit])
            if sources:
                con.execute(f"DELETE FROM {_sources_table(versions)} WHERE table_name = ? AND unit = ?", [table, unit])
        con.execute("COMMIT")
    except BaseException:
        con.execute("ROLLBACK")
        raise


def _exists(con, table: str) -> bool:
    import duckdb

    try:
        con.sql(f"SELECT 1 FROM {table} LIMIT 0")
    except duckdb.CatalogException:
        return False
    return True


def _prepare(con, table: str) -> tuple[str, str]:
    """スキーマと _units を用意し、引用符を付けた表と _units の名前を返す。"""
    catalog, schema, name = table.split(".")
    versions = ".".join(map(_name, (catalog, schema, VERSIONS)))
    con.execute(f"CREATE SCHEMA IF NOT EXISTS {_name(catalog)}.{_name(schema)}")
    con.execute(
        f"CREATE TABLE IF NOT EXISTS {versions} "
        "(table_name VARCHAR, unit VARCHAR, version VARCHAR, rows BIGINT, loaded_at TIMESTAMPTZ, checked_at TIMESTAMPTZ, "
        "removed_at TIMESTAMPTZ)"
    )
    if "removed_at" not in _columns(con, versions):  # この列が無かったころに作った表
        con.execute(f"ALTER TABLE {versions} ADD COLUMN removed_at TIMESTAMPTZ")
    return ".".join(map(_name, (catalog, schema, name))), versions


def seed(table: str, units: Mapping[str, str | None], query: str, *, con=None) -> bool:
    """公開中の表から table と _units を埋め、取り込み済みの単位を取り直さずに ingest へ載せ替える。

    query は _unit 列と、fetch が書く Parquet と同じ名前・型の列を返す SELECT。units には、全部の行が
    公開中の表にそろっている単位と、その版を渡す。units に無い単位の行は入れない。
    table がもうあるときと、FDL_WORKING が無いときは、何もせずに False を返す。
    """
    if con is None:
        if not os.environ.get("FDL_WORKING"):
            return False
        with working_catalog(table.split(".")[0]) as opened:
            return seed(table, units, query, con=opened)
    target, versions = _prepare(con, table)
    if _exists(con, target):
        return False
    names = list(units)
    con.execute("BEGIN")
    try:
        con.execute(
            f"CREATE TABLE {target} AS SELECT CAST({UNIT} AS VARCHAR) AS {UNIT}, * EXCLUDE ({UNIT}) FROM ({query}) "
            f"WHERE list_contains([{', '.join(map(_text, names))}]::VARCHAR[], CAST({UNIT} AS VARCHAR))"
        )
        con.execute(
            f"INSERT INTO {versions} (table_name, unit, version, rows, loaded_at, checked_at) "
            "SELECT ?, u.unit, u.version, coalesce(c.rows, 0), now(), now() "
            "FROM (SELECT unnest(?::VARCHAR[]) AS unit, unnest(?::VARCHAR[]) AS version) u "
            f"LEFT JOIN (SELECT {UNIT} AS unit, count(*) AS rows FROM {target} GROUP BY ALL) c USING (unit)",
            [target, names, list(units.values())],
        )
        con.execute("COMMIT")
    except BaseException:
        con.execute("ROLLBACK")
        raise
    logger.info("  %s: 公開中の表から %d 単位を載せ替えた", table, len(units))
    return True


def ingest(
    table: str,
    units: Mapping[str, str | None],
    fetch: Fetch,
    *,
    refresh: bool = False,
    remove_missing: bool = False,
    max_minutes: float | None = None,
    save_minutes: float | None = 30,
    workers: int = 1,
    batch: int = 1,
    max_failed: float = 0.1,
    min_rows: float = 0.5,
    max_removed: float = 0.2,
    sample: int = 1,
    con=None,
) -> Result:
    """units のうち版が変わった単位を取得し、table（<カタログ>.<スキーマ>.<表>）の行を入れ替える。

    refresh: 版が同じ単位も取り直す。配布元が版を変えずに直したときのずれを、定期的に直すため
    remove_missing: units に無い単位の行を消し、_units の removed_at に時刻を残す。units が配布元の全部のときだけ指定する
    max_minutes: この時間を過ぎたら次の単位に進まず、残りを次の回に回す
    save_minutes: 取得と入れ替えにこの時間をかけるごとに、終えた単位を apply に保存する。None なら保存しない。
        時間は、同じ実行で前に呼んだ ingest の分から続けて数える。scripts/build-fdl.sh の外では保存しない
    workers: 同時に取得する単位の数。2 以上なら fetch は複数のスレッドから呼ばれる
    batch: まとめて入れ替える単位の数。1 つのトランザクションで書くので、途中で止まるとその分は前の行のまま残る
    max_failed: 取得できない単位が units のこの割合を超えたら止まる
    min_rows: 行数が前回のこの割合を下回った単位は、取得できなかったものとして扱う
    max_removed: remove_missing で消える単位が、取り込み済みのこの割合を超えたら止まる
    sample: FDL_WORKING が無い実行で取得する、行のある単位の数。units の後ろから順に取得する
    con: 開いてある接続。渡さなければ working_catalog で開く
    """
    if not units:
        raise RuntimeError(f"{table}: 単位の一覧が空")
    catalog, _, name = table.split(".")
    if con is None:
        if not os.environ.get("FDL_WORKING"):
            units, remove_missing = dict(reversed(units.items())), False
        with working_catalog(catalog) as opened:
            return ingest(
                table,
                units,
                fetch,
                refresh=refresh,
                remove_missing=remove_missing,
                max_minutes=max_minutes,
                save_minutes=save_minutes,
                workers=workers,
                batch=batch,
                max_failed=max_failed,
                min_rows=min_rows,
                max_removed=max_removed,
                sample=sample,
                con=opened,
            )

    from shared.scripts import fdl_read

    target, versions = _prepare(con, table)
    known = {
        unit: (version, rows)
        for unit, version, rows in con.execute(
            f"SELECT unit, version, rows FROM {versions} WHERE table_name = ? AND removed_at IS NULL", [target]
        ).fetchall()
    }
    removed = sorted(known.keys() - units.keys()) if remove_missing else []
    if len(removed) > max_removed * len(known):
        raise RuntimeError(f"{table}: 取り込み済みの {len(known)} 単位のうち {len(removed)} が一覧に無い")
    unchanged = [u for u, v in units.items() if not refresh and v is not None and u in known and known[u][0] == v]
    wanted = [u for u in units if u not in set(unchanged)]
    deadline = time.monotonic() + max_minutes * 60 if max_minutes is not None else float("inf")
    loaded: list[str] = []
    empty: list[str] = []  # 前回も今回も 0 件の単位
    failed: list[str] = []
    filled = 0  # 入れ替えた単位のうち、行のあるもの
    saves = save_minutes is not None and os.environ.get("FDL_WORKING") and os.environ.get("FDL_REMOTE")
    if saves and os.environ.get("FDL_SOURCE"):
        logger.info("  %s: v2 だけのビルドでは途中の保存をしない", name)
        saves = False
    since = time.monotonic() - _unsaved.seconds
    limit = float("inf") if os.environ.get("FDL_WORKING") else sample

    def fetch_unit(unit: str) -> Path:
        return _fetched(fetch, unit, None if refresh else units[unit], FILES / name)

    def fetched_rows(unit: str, files: Path) -> int:
        rows = con.execute(f"SELECT count(*) FROM {_source(files)}").fetchone()[0] if any(files.glob("*.parquet")) else 0
        previous = known[unit][1] if unit in known else 0
        if rows < min_rows * previous:
            shutil.rmtree(files)  # 次の回に取り直す
            raise RuntimeError(f"行数が {previous} から {rows} に減った")
        return rows

    ready: list[Ready] = []  # 取得し終えて、まだ入れ替えていない単位

    def replace_ready() -> None:
        if ready:
            fdl_read.refresh(con)
            _replace(con, target, versions, ready)
            loaded.extend(item.unit for item in ready)
            ready.clear()

    with contextlib.closing(_fetch_ahead(fetch_unit, wanted, workers, deadline, 10 * batch)) as results:
        for unit, future in results:
            try:
                files = future.result()
                rows = fetched_rows(unit, files)
            except Exception as error:
                failed.append(unit)
                logger.warning("  %s: %s を取得できない: %s", name, unit, error)
                if len(failed) > max_failed * len(units):
                    raise RuntimeError(f"{table}: {len(units)} 単位のうち {len(failed)} を取得できない: {error}") from error
                continue
            if rows == 0 and unit in known and known[unit][1] == 0:
                empty.append(unit)
                continue
            ready.append(Ready(unit, units[unit], files, rows))
            if len(ready) >= batch:
                replace_ready()
            filled += rows > 0
            if filled >= limit:
                break
            if saves and time.monotonic() - since >= save_minutes * 60:
                replace_ready()
                fdl_read.refresh(con)
                _save(con, catalog)
                since = time.monotonic()
    replace_ready()
    _unsaved.seconds = time.monotonic() - since
    if removed:
        _remove(con, target, versions, removed)
    if unchanged:
        con.execute(
            f"UPDATE {versions} SET checked_at = now() WHERE table_name = ? AND list_contains(?::VARCHAR[], unit)",
            [target, unchanged],
        )
    if empty:
        con.execute(
            f"UPDATE {versions} SET version = e.version, checked_at = now() "
            "FROM (SELECT unnest(?::VARCHAR[]) AS unit, unnest(?::VARCHAR[]) AS version) e "
            f"WHERE {versions}.table_name = ? AND {versions}.unit = e.unit",
            [empty, [units[unit] for unit in empty], target],
        )
    if loaded and not _exists(con, target):
        raise RuntimeError(f"{table}: 取得した {len(loaded)} 単位がどれも 0 件で、表を作れない")
    done = len(loaded) + len(empty) + len(failed)
    result = Result(loaded, unchanged + empty, wanted[done:], removed, failed)
    logger.info(
        "  %s: %d 単位のうち %d を入れ替え、%d は変更なし、%d は取得できず、%d は次の回、%d を削除",
        name, len(units), len(loaded), len(result.unchanged), len(failed), len(result.remaining), len(removed),
    )
    return result
