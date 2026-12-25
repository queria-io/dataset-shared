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
- fetch(unit, out) はフォルダ out に Parquet を 1 つ以上書く。単位ごとに書いて入れるので、
  表の全体が大きくても、メモリは 1 単位分しか使わない
- 消して入れるのと版の記録は、単位ごとに 1 つのトランザクションで行う。途中で止まっても、
  単位の一部だけが入った表にはならない
- workers を指定すると、その数の単位を同時に取得する。書き込みは 1 つずつ行う
- 取得し終えた単位のファイルは data/ingest/ に残る。やり直すと、版が同じなら取得せずに読む
- 取得に失敗した単位と、行数が前回の半分未満に減った単位は、前の行を残して次に進む。版を記録しない
  ので、次の回に取り直す。その数が単位の 1 割を超えたら止まる
- remove_missing を指定すると、一覧から無くなった単位の行を消し、_units に消した時刻 (removed_at) を残す
- 増えた列は表に足す。列の型が変わったら止まる

表には単位を入れた _unit 列が付く。同じスキーマの _units に、単位ごとの版・行数・取り込んだ時刻
(loaded_at)・版を最後に確かめた時刻 (checked_at)・一覧から無くなって消した時刻 (removed_at) を記録する。
DuckDB の接続は scripts/build-fdl.sh が渡す FDL_WORKING と FDL_DATA_PATH から開く。
"""

import contextlib
import logging
import os
import shutil
import time
from collections import deque
from collections.abc import Callable, Iterable, Iterator, Mapping
from concurrent.futures import Future, ThreadPoolExecutor, wait
from dataclasses import dataclass, field
from datetime import date, timedelta
from pathlib import Path
from urllib.parse import quote

logger = logging.getLogger("pipelines")

FILES = Path("data/ingest")
UNIT = "_unit"
VERSIONS = "_units"


@dataclass(frozen=True)
class Result:
    loaded: list[str] = field(default_factory=list)  # 入れ替えた単位
    unchanged: list[str] = field(default_factory=list)  # 版が同じで取得しなかった単位
    remaining: list[str] = field(default_factory=list)  # 時間切れで次の回に残した単位
    removed: list[str] = field(default_factory=list)  # 一覧から無くなり、行を消した単位
    failed: list[str] = field(default_factory=list)  # 取得できず、前の行を残した単位


def periods(first: date, by: str = "month", *, refetch_days: int, today: date | None = None) -> dict[str, str | None]:
    """first から今日までの期間を ingest の units の形で返す。by は "day"・"month"・"year"。

    終わってから refetch_days 日を過ぎた期間は "settled" を版にして、1 度だけ取得する。それより新しい
    期間は版を None にして、毎回取得する。
    """
    today = today or date.today()
    length = {"day": 10, "month": 7, "year": 4}[by]
    days = ((first + timedelta(i)) for i in range((today - first).days + 1))
    # 同じ期間の日は後の日が残るので、期間の最後の日になる
    last_days = {day.isoformat()[:length]: day for day in days}
    current = today.isoformat()[:length]
    return {
        unit: "settled" if unit != current and (today - last).days > refetch_days else None
        for unit, last in last_days.items()
    }


def _text(value: str) -> str:
    return "'" + value.replace("'", "''") + "'"


def _name(value: str) -> str:
    return '"' + value.replace('"', '""') + '"'


@contextlib.contextmanager
def working_catalog(alias: str) -> Iterator:
    """fdl clone が作った作業中のカタログを alias の名前で開く。"""
    import duckdb

    from shared.scripts import fdl_read

    con = duckdb.connect(config={"custom_user_agent": os.environ.get("QUERIA_USER_AGENT", "")})
    try:
        con.execute("INSTALL ducklake; LOAD ducklake; INSTALL sqlite; LOAD sqlite; INSTALL httpfs; LOAD httpfs")
        fdl_read.refresh(con)
        con.execute(
            f"ATTACH {_text('ducklake:' + os.environ['FDL_WORKING'])} AS {_name(alias)} "
            f"(DATA_PATH {_text(os.environ['FDL_DATA_PATH'])}, OVERRIDE_DATA_PATH true, "
            f"META_TYPE 'sqlite', DATA_INLINING_ROW_LIMIT 0)"
        )
        yield con
    finally:
        con.close()


def write_batches(batches: Iterable, out: Path) -> None:
    """Arrow の表を 1 つずつ Parquet に書く。全部をメモリに載せない。"""
    import pyarrow.parquet as pq

    for i, batch in enumerate(batches):
        pq.write_table(batch, out / f"{i:05d}.parquet", compression="zstd")


def _fetched(fetch: Callable[[str, Path], None], unit: str, version: str | None, folder: Path) -> Path:
    """unit のファイルを置いたフォルダ。同じ版を取得し終えていれば取得しない。"""
    out = folder / quote(unit, safe="")
    done = out / "version"
    if version is not None and done.exists() and done.read_text() == version:
        return out
    shutil.rmtree(out, ignore_errors=True)
    out.mkdir(parents=True)
    fetch(unit, out)
    if not any(out.glob("*.parquet")):
        raise RuntimeError(f"{unit}: 取得したファイルが無い")
    done.write_text(version or "")
    return out


def _fetch_ahead(fetch_unit: Callable[[str], Path], units: list[str], workers: int, deadline: float) -> Iterator[tuple[str, Future]]:
    """単位と取得の結果を units の順に返す。取得は同時に workers 個まで進め、deadline を過ぎたら新しく始めない。"""
    waiting = deque(units)
    running: deque = deque()
    pool = ThreadPoolExecutor(workers)
    try:
        while waiting or running:
            while waiting and len(running) < workers and time.monotonic() <= deadline:
                unit = waiting.popleft()
                running.append((unit, pool.submit(fetch_unit, unit)))
            if not running:
                return
            unit, future = running.popleft()
            wait([future])
            yield unit, future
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


def _replace(con, table: str, versions: str, unit: str, version: str | None, files: Path, rows: int) -> None:
    source = _source(files)
    key = _text(unit)
    incoming = _columns(con, source)
    if UNIT in incoming:
        raise RuntimeError(f"{unit}: 列の名前 {UNIT} は使えない")
    con.execute("BEGIN")
    try:
        con.execute(f"CREATE TABLE IF NOT EXISTS {table} AS SELECT {key} AS {UNIT}, * FROM {source} LIMIT 0")
        existing = _columns(con, table)
        for name, kind in incoming.items():
            added = _additions((name,), existing[name], kind) if name in existing else [((name,), kind)]
            for path, column in added:
                con.execute(f"ALTER TABLE {table} ADD COLUMN {'.'.join(map(_name, path))} {column}")
        con.execute(f"DELETE FROM {table} WHERE {UNIT} = {key}")
        con.execute(f"INSERT INTO {table} BY NAME SELECT {key} AS {UNIT}, * FROM {source}")
        _record(con, versions, table, unit, version, rows)
        con.execute("COMMIT")
    except BaseException:
        con.execute("ROLLBACK")
        raise


def _record(con, versions: str, table: str, unit: str, version: str | None, rows: int) -> None:
    con.execute(f"DELETE FROM {versions} WHERE table_name = ? AND unit = ?", [table, unit])
    con.execute(
        f"INSERT INTO {versions} (table_name, unit, version, rows, loaded_at, checked_at) "
        "VALUES (?, ?, ?, ?, now(), now())",
        [table, unit, version, rows],
    )


def _remove(con, table: str, versions: str, units: list[str]) -> None:
    con.execute("BEGIN")
    try:
        for unit in units:
            con.execute(f"DELETE FROM {table} WHERE {UNIT} = ?", [unit])
            con.execute(f"UPDATE {versions} SET removed_at = now() WHERE table_name = ? AND unit = ?", [table, unit])
        con.execute("COMMIT")
    except BaseException:
        con.execute("ROLLBACK")
        raise


def ingest(
    table: str,
    units: Mapping[str, str | None],
    fetch: Callable[[str, Path], None],
    *,
    refresh: bool = False,
    remove_missing: bool = False,
    max_minutes: float | None = None,
    workers: int = 1,
    max_failed: float = 0.1,
    min_rows: float = 0.5,
    max_removed: float = 0.2,
    con=None,
) -> Result:
    """units のうち版が変わった単位を取得し、table（<カタログ>.<スキーマ>.<表>）の行を入れ替える。

    refresh: 版が同じ単位も取り直す。配布元が版を変えずに直したときのずれを、定期的に直すため
    remove_missing: units に無い単位の行を消し、_units の removed_at に時刻を残す。units が配布元の全部のときだけ指定する
    max_minutes: この時間を過ぎたら次の単位に進まず、残りを次の回に回す
    workers: 同時に取得する単位の数。2 以上なら fetch は複数のスレッドから呼ばれる
    max_failed: 取得できない単位が units のこの割合を超えたら止まる
    min_rows: 行数が前回のこの割合を下回った単位は、取得できなかったものとして扱う
    max_removed: remove_missing で消える単位が、取り込み済みのこの割合を超えたら止まる
    con: 開いてある接続。渡さなければ working_catalog で開く
    """
    if not units:
        raise RuntimeError(f"{table}: 単位の一覧が空")
    catalog, schema, name = table.split(".")
    if con is None:
        with working_catalog(catalog) as opened:
            return ingest(
                table,
                units,
                fetch,
                refresh=refresh,
                remove_missing=remove_missing,
                max_minutes=max_minutes,
                workers=workers,
                max_failed=max_failed,
                min_rows=min_rows,
                max_removed=max_removed,
                con=opened,
            )

    from shared.scripts import fdl_read

    target = ".".join(map(_name, (catalog, schema, name)))
    versions = ".".join(map(_name, (catalog, schema, VERSIONS)))
    con.execute(f"CREATE SCHEMA IF NOT EXISTS {_name(catalog)}.{_name(schema)}")
    con.execute(
        f"CREATE TABLE IF NOT EXISTS {versions} "
        "(table_name VARCHAR, unit VARCHAR, version VARCHAR, rows BIGINT, loaded_at TIMESTAMPTZ, checked_at TIMESTAMPTZ, "
        "removed_at TIMESTAMPTZ)"
    )
    if "removed_at" not in _columns(con, versions):  # この列が無かったころに作った表
        con.execute(f"ALTER TABLE {versions} ADD COLUMN removed_at TIMESTAMPTZ")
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
    failed: list[str] = []

    def fetch_unit(unit: str) -> Path:
        return _fetched(fetch, unit, None if refresh else units[unit], FILES / name)

    def fetched_rows(unit: str, files: Path) -> int:
        rows = con.execute(f"SELECT count(*) FROM {_source(files)}").fetchone()[0]
        previous = known[unit][1] if unit in known else 0
        if rows < min_rows * previous:
            shutil.rmtree(files)  # 次の回に取り直す
            raise RuntimeError(f"行数が {previous} から {rows} に減った")
        return rows

    with contextlib.closing(_fetch_ahead(fetch_unit, wanted, workers, deadline)) as results:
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
            fdl_read.refresh(con)
            _replace(con, target, versions, unit, units[unit], files, rows)
            loaded.append(unit)
    if removed:
        _remove(con, target, versions, removed)
    if unchanged:
        con.execute(
            f"UPDATE {versions} SET checked_at = now() WHERE table_name = ? AND list_contains(?::VARCHAR[], unit)",
            [target, unchanged],
        )
    result = Result(loaded, unchanged, wanted[len(loaded) + len(failed) :], removed, failed)
    logger.info(
        "  %s: %d 単位のうち %d を入れ替え、%d は変更なし、%d は取得できず、%d は次の回、%d を削除",
        name, len(units), len(loaded), len(unchanged), len(failed), len(result.remaining), len(removed),
    )
    return result
