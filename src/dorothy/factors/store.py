from contextlib import closing
from datetime import date, datetime, timedelta
from itertools import takewhile
import json
import os
from pathlib import Path
import re
import sqlite3
from tempfile import TemporaryDirectory

import duckdb
import numpy as np
import polars as pl
from pydantic import ValidationError

from ..core import UTC, atomic_bytes, digest, lock, now
from ..models import Candle, SECONDS
from .config import ENGINE_VERSION, INSTRUMENT, INTERVALS, SOURCE

TIME = 'open_time_utc'
AVAILABLE = 'available_at_utc'
LINEAGE = (TIME, 'close_time_utc', 'close', 'raw_reference', 'data_version', 'ingested_at')
SHA = re.compile('[0-9a-f]{64}')
ROOT = Path('gold/factors')


def canonical(value):
    return json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(',', ':'), allow_nan=False).encode()


def require_sha(value):
    if not isinstance(value, str) or not SHA.fullmatch(value):
        raise ValueError('无效的 SHA256 标识')
    return value


def load_silver(s, interval, start, end, as_of):
    """Read tracked partitions under the caller's writer lock using a read-only database."""
    start = start.isoformat() if isinstance(start,date) else start
    end = end.isoformat() if isinstance(end,date) else end
    with closing(sqlite3.connect((s.storage / 'metadata/core.sqlite').as_uri() + '?mode=ro', uri=True)) as db:
        db.row_factory = sqlite3.Row
        records = db.execute(
            'SELECT path, day, rows, sha256 FROM partitions WHERE source=? AND instrument=? AND interval=? '
            'AND (? IS NULL OR day>=?) AND (? IS NULL OR day<=?) AND day<=? ORDER BY day',
            (SOURCE, INSTRUMENT, interval, start, start, end, end, as_of.date().isoformat()),
        ).fetchall()

    inputs, frames = [], []
    duration = timedelta(seconds=SECONDS[interval])
    for row in records:
        expected = Path('silver') / SOURCE / INSTRUMENT.replace(':', '_') / interval / f"{row['day']}.parquet"
        if row['path'] != expected.as_posix():
            raise ValueError('Silver 分区路径和主键不一致')
        path = s.storage / expected
        if not path.is_file() or digest(path.read_bytes()) != row['sha256']:
            raise ValueError(f"Silver 分区缺失或校验失败 ({interval} {row['day']})")
        frame = pl.read_parquet(path)
        if frame.height != row['rows'] or frame[TIME].n_unique() != frame.height:
            raise ValueError('Silver 分区记录数不符或时间键重复')
        for bar in frame.iter_rows(named=True):
            try:
                Candle.model_validate(bar)
            except ValidationError:
                raise ValueError(f"Silver 行情模型校验失败 ({interval} {row['day']})") from None
            if (bar['source'], bar['instrument_id'], bar['interval'], bar['quote_type'],
                bar['quote_currency'], bar['volume_type'], bar[TIME].date().isoformat()) != (
                SOURCE, INSTRUMENT, interval, 'trade', 'USDT', 'base_asset', row['day']
            ):
                raise ValueError('Silver 分区含不匹配的行情主键、日期或量类型')
            require_sha(bar['raw_reference'])
        eligible = frame.with_columns((pl.col(TIME) + duration).alias(AVAILABLE)).filter(
            (pl.col(AVAILABLE) <= as_of) & (pl.col('quality_status') == 'validated')
        )
        if eligible.height:
            inputs.append(dict(row))
            frames.append(eligible)
    if not frames:
        raise ValueError(f'{interval} 缺少可用的已收盘 Silver 行情')
    return pl.concat(frames,how='diagonal_relaxed').sort(TIME), inputs


def segment_starts(bars, interval):
    micros = bars[TIME].cast(pl.Int64).to_numpy()
    return np.r_[0, np.flatnonzero(np.diff(micros) != SECONDS[interval] * 1_000_000) + 1]


def calculate_frame(bars, interval, selected, previous=None, reusable=0):
    output = bars.select(*LINEAGE, AVAILABLE)
    starts = segment_starts(bars, interval)
    ends = np.r_[starts[1:], len(bars)]
    for inst in selected:
        factor = inst.factor
        columns = [inst.column(name) for name in factor.outputs]
        values = {name: [] for name in columns}
        if reusable:
            for name in columns:
                values[name].append(previous[name].head(reusable))
        for start, end in zip(starts, ends):
            begin = max(start, reusable)
            if begin >= end:
                continue
            warmup = start if factor.recursive else max(start, begin - factor.lookback(inst.params) + 1)
            block = bars.slice(warmup, end - warmup)
            results = factor.compute(block, inst.params, interval)
            results = (results,) if isinstance(results, pl.Series) else results
            for name, result in zip(columns, results, strict=True):
                if len(result) != len(block):
                    raise ValueError('因子输出数量与输入行情不一致')
                data = result.cast(pl.Float64).slice(begin - warmup)
                values[name].append(data.set(~data.is_finite().fill_null(False), None))
        output = output.with_columns(pl.concat(v).alias(name) for name, v in values.items())
    return output


def manifests(s, interval):
    directory = s.storage / ROOT / interval
    for file in sorted(directory.glob('*/manifest.json')):
        if SHA.fullmatch(file.parent.name):
            manifest = json.loads(file.read_bytes())
            if digest(canonical(manifest['identity'])) != file.parent.name:
                raise ValueError('Gold 快照标识校验失败')
            yield manifest


def snapshot(s, interval, ident=None):
    if interval not in INTERVALS:
        raise ValueError('无效行情周期')
    if ident is None:
        ident = max(manifests(s, interval), key=lambda m: (m['computed_at'], m['id']), default={}).get('id')
        if ident is None:
            raise ValueError('缺少 Gold 因子快照，请先执行 factor calculate')
    path = s.storage / ROOT / interval / require_sha(ident)
    if not (path / 'manifest.json').is_file():
        raise ValueError('找不到指定 Gold 快照')
    manifest = json.loads((path / 'manifest.json').read_bytes())
    data = path / 'bars.parquet'
    if (manifest['id'] != ident or digest(canonical(manifest['identity'])) != ident or
            manifest['identity']['spec']['interval'] != interval or
            not data.is_file() or digest(data.read_bytes()) != manifest['sha256']):
        raise ValueError('Gold 快照校验失败')
    return manifest, data


def validate_frame(frame, manifest):
    identity = manifest['identity']
    interval = identity['spec']['interval']
    columns = [name for item in identity['spec']['factors'] for name in item['columns']]
    duration = timedelta(seconds=SECONDS[interval])
    if (frame.columns != [*LINEAGE, AVAILABLE, *columns] or len(frame) != manifest['rows']
            or not len(frame)
            or frame[TIME].n_unique() != len(frame)
            or not frame[TIME].is_sorted()
            or frame.select(pl.any_horizontal(pl.col(*LINEAGE, AVAILABLE).is_null()).any()).item()
            or frame.filter((pl.col(TIME) + duration != pl.col(AVAILABLE))
                            | (pl.col('close_time_utc') >= pl.col(AVAILABLE))
                            | (pl.col('close_time_utc') <= pl.col(TIME))
                            | (pl.col('close') <= 0) | (~pl.col('close').is_finite())).height
            or frame[AVAILABLE][-1].isoformat() != identity['last_available_at']
            or any(frame[name].dtype != pl.Float64 or frame.filter(~pl.col(name).is_finite()).height
                   for name in columns)):
        raise ValueError('Gold 快照结构、时序或数值校验失败')
    return dict(status='PASS', id=manifest['id'], rows=len(frame),
                missing_bars=(frame[TIME][-1] - frame[TIME][0]) // duration + 1 - len(frame),
                nulls={name: frame[name].null_count() for name in columns})


def reuse_prefix(s, interval, spec, identity, bars):
    candidates = (m for m in manifests(s, interval) if m['identity']['spec'] == spec)
    prior = max(candidates, key=lambda m: (m['computed_at'], m['id']), default=None)
    if prior is None:
        return None, 0
    old = prior['identity']
    count = sum(1 for _ in takewhile(lambda pair: pair[0] == pair[1], zip(old['inputs'], identity['inputs'])))
    if count == 0:
        return None, 0
    _, path = snapshot(s, interval, prior['id'])
    previous = pl.read_parquet(path)
    day = identity['inputs'][count - 1]['day']
    day_end = datetime.fromisoformat(day).replace(tzinfo=UTC) + timedelta(days=1)
    cutoff = min(day_end, datetime.fromisoformat(old['last_available_at']))
    reusable = bars[TIME].search_sorted(cutoff)
    if not previous[TIME].head(reusable).equals(bars[TIME].head(reusable)):
        return None, 0
    return previous, reusable


def calculate(s, interval, selected, start=None, end=None, as_of=None, rebuild=False):
    if interval not in INTERVALS or not selected or (start and end and start > end):
        raise ValueError('无效计算周期、实例或日期范围')
    if not (s.storage / 'metadata/core.sqlite').is_file():
        raise ValueError('缺少既有 Silver 元数据库')
    current = datetime.now(UTC)
    as_of = current if as_of is None else as_of
    if as_of.utcoffset() != timedelta(0) or as_of > current:
        raise ValueError('as-of 必须为非未来的 UTC 时间')
    # Round-trip configuration to the same primitives used by on-disk manifests.
    spec = json.loads(canonical(dict(engine_version=ENGINE_VERSION, interval=interval, source=SOURCE,
                                    instrument=INSTRUMENT, start=str(start) if start else None,
                                    end=str(end) if end else None, quote_currency='USDT',
                                    quote_type='trade', volume_type='base_asset',
                                    factors=[item.metadata(interval) for item in selected])))
    with lock(s):
        bars, inputs = load_silver(s, interval, start, end, as_of)
        last = bars[AVAILABLE][-1]
        end_boundary = datetime.fromisoformat(str(end)).replace(tzinfo=UTC) + timedelta(days=1) if end else last
        coverage_end = end_boundary if end_boundary <= as_of else last
        identity = dict(spec=spec, inputs=inputs, last_available_at=last.isoformat(),
                        coverage_end_exclusive=coverage_end.isoformat())
        ident = digest(canonical(identity))
        parent = s.storage / ROOT / interval
        target = parent / ident
        if target.exists():
            manifest, data = snapshot(s, interval, ident)
            if rebuild:
                frame = calculate_frame(bars, interval, selected)
                old = pl.read_parquet(data)
                validate_frame(old, manifest)
                if not old.equals(frame):
                    raise ValueError('完全重算与现有快照不同，请检查实现版本或增量误差')
            return dict(status='VERIFIED' if rebuild else 'UNCHANGED', **manifest)
        previous, reusable = (None, 0) if rebuild else reuse_prefix(s, interval, spec, identity, bars)
        frame = calculate_frame(bars, interval, selected, previous, reusable)
        pending = parent / 'temporary'
        pending.mkdir(parents=True, exist_ok=True, mode=0o700)
        with TemporaryDirectory(prefix='.staging-', dir=pending) as work:
            staging = Path(work) / 'snapshot'
            staging.mkdir(mode=0o700)
            data = staging / 'bars.parquet'
            frame.write_parquet(data, compression='zstd')
            manifest = dict(id=ident, identity=identity, rows=len(frame), computed_at=now(),
                            reused_rows=reusable, sha256=digest(data.read_bytes()))
            persisted = pl.read_parquet(data)
            validate_frame(persisted, manifest)
            if not frame.equals(persisted):
                raise ValueError('Gold Parquet 回读不一致')
            with data.open('rb') as f:
                os.fsync(f.fileno())
            atomic_bytes(staging / 'manifest.json', canonical(manifest))
            sync_directory(staging)
            os.replace(staging, target)
            sync_directory(parent)
        return dict(status='WRITTEN', **manifest)


def sync_directory(path):
    fd = os.open(path, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def inspect(s, interval, ident, limit):
    manifest, path = snapshot(s, interval, ident)
    if not 0 <= limit <= s.system['max_query_rows']:
        raise ValueError('查询行数超出限制')
    if not limit:
        return manifest
    with duckdb.connect(':memory:', config={'threads': s.system['threads'],
                                            'memory_limit': s.system['duckdb_memory']}) as con:
        con.execute("SET TimeZone='UTC'")
        con.execute('SET allowed_paths = ?', [[str(path)]])
        con.execute('SET enable_external_access = false')
        con.execute('SET lock_configuration = true')
        result = con.from_parquet(str(path)).order(f'{TIME} DESC').limit(limit)
        return dict(manifest=manifest, rows=[dict(zip(result.columns, row)) for row in result.fetchall()])
