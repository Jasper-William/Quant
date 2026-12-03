from __future__ import annotations
import json
import os
import secrets
from pathlib import Path
import duckdb
import polars as pl
from .core import atomic_bytes, digest, now
from .models import Candle, SECONDS

KEY = ['instrument_id', 'source', 'interval', 'quote_type', 'open_time_utc']

def bronze(s, source, content, reference):
    sha = digest(content)
    path = s.storage / 'bronze' / source / f'{sha}.raw'
    if path.exists():
        if digest(path.read_bytes()) != sha: raise ValueError('Bronze 校验失败')
    else: atomic_bytes(path, content)
    sidecar = path.with_suffix('.json')
    if not sidecar.exists():
        atomic_bytes(sidecar, json.dumps(dict(sha256=sha, source=source, reference=reference, fetched_at=now(), data_version='1.0.0')).encode())
    with s.db() as db:
        db.execute('INSERT OR IGNORE INTO raw VALUES (?,?,?,?,?)', (sha, str(path.relative_to(s.storage)), source, now(), reference))
    return sha

def write_candles(s, rows):
    if not rows: return 0
    validated = [Candle.model_validate(r).model_dump() for r in rows]
    frame = pl.DataFrame(validated).with_columns(pl.col('volume').cast(pl.Float64))
    # Prevent conflicting duplicates in one response from silently winning.
    if frame.unique(subset=KEY).height != frame.height:
        raise ValueError('源响应包含重复行情主键')
    total = 0
    for part in frame.with_columns(pl.col('open_time_utc').dt.date().alias('day')).partition_by(['source', 'instrument_id', 'interval', 'day'], as_dict=True).values():
        first = part.row(0, named=True)
        source, instrument, interval, day = (first[k] for k in ('source','instrument_id','interval','day'))
        path = s.storage / 'silver' / source / instrument.replace(':', '_') / interval / f'{day}.parquet'
        path.parent.mkdir(parents=True, exist_ok=True)
        part = part.drop('day')
        if path.exists():
            with s.db() as db: prior=db.execute('SELECT sha256 FROM partitions WHERE path=?',(str(path.relative_to(s.storage)),)).fetchone()
            intact=prior is not None and digest(path.read_bytes())==prior['sha256']
            if intact: part = pl.concat([pl.read_parquet(path), part], how='vertical_relaxed').unique(subset=KEY, keep='last')
        part = part.sort(KEY)
        temp = path.with_suffix('.' + secrets.token_hex(6) + '.tmp')
        part.write_parquet(temp, compression='zstd')
        if pl.read_parquet(temp).height != part.height: raise ValueError('Parquet 回读不一致')
        with temp.open('rb') as f: os.fsync(f.fileno())
        sha = digest(temp.read_bytes())
        os.replace(temp, path)
        with s.db() as db:
            db.execute('INSERT OR REPLACE INTO partitions VALUES (?,?,?,?,?,?,?,?)', (str(path.relative_to(s.storage)), source, instrument, interval, str(day), part.height, sha, now()))
            asset=db.execute('SELECT metadata FROM assets WHERE instrument_id=?',(instrument,)).fetchone()
            if asset:
                metadata=json.loads(asset['metadata']); metadata['updated_at']=now()
                db.execute('UPDATE assets SET metadata=? WHERE instrument_id=?',(json.dumps(metadata),instrument))
        total += part.height
    return total

def coverage(s):
    with s.db() as db:
        return [dict(r) for r in db.execute('SELECT source,instrument,interval,min(day) AS first_day,max(day) AS last_day,sum(rows) AS rows,count(*) AS partitions,max(updated) AS updated FROM partitions GROUP BY source,instrument,interval')]

def query(s, instrument='BINANCE:SPOT:BTCUSDT', interval='1h', start=None, end=None, limit=100, offset=0, latest=False, quote_type='trade'):
    if interval not in SECONDS or not 1 <= limit <= s.system['max_query_rows'] or not 0 <= offset <= 100000:
        raise ValueError('查询参数超出限制')
    with s.db() as db:
        paths = [str(s.storage / r[0]) for r in db.execute('SELECT path FROM partitions WHERE instrument=? AND interval=? AND (? IS NULL OR day>=?) AND (? IS NULL OR day<=?) ORDER BY day DESC LIMIT ?', (instrument, interval, start, start, end, end, s.system['max_query_days'] + 1))]
    if not paths: return []
    con = duckdb.connect(':memory:', config={'threads':s.system['threads'], 'memory_limit':s.system['duckdb_memory'], 'enable_external_access':True})
    try:
        con.execute("SET TimeZone='UTC'")
        con.from_parquet(paths).create_view('candles')
        result = con.execute('SELECT * FROM candles WHERE instrument_id=? AND interval=? AND quote_type=? AND (? IS NULL OR CAST(open_time_utc AS DATE)>=CAST(? AS DATE)) AND (? IS NULL OR CAST(open_time_utc AS DATE)<=CAST(? AS DATE)) ORDER BY open_time_utc ' + ('DESC' if latest else 'ASC') + ' LIMIT ? OFFSET ?', [instrument, interval, quote_type, start, start, end, end, limit, offset])
        columns = [x[0] for x in result.description]
        return [dict(zip(columns, row)) for row in result.fetchall()]
    finally: con.close()

def audit(s):
    issues = []
    completeness={}
    with s.db() as db: parts = [dict(r) for r in db.execute('SELECT * FROM partitions')]
    for p in parts:
        path = s.storage / p['path']
        if not path.exists() or digest(path.read_bytes()) != p['sha256']:
            issues.append(dict(path=p['path'], error='checksum_or_missing')); continue
        df = pl.read_parquet(path)
        if df.height != p['rows'] or df.unique(subset=KEY).height != df.height:
            issues.append(dict(path=p['path'], error='row_count_or_duplicate'))
        for row in df.iter_rows(named=True): Candle.model_validate(row)
        for key, group in df.partition_by('quote_type', as_dict=True).items():
            from datetime import datetime, timezone
            current=datetime.now(timezone.utc)
            elapsed=(current.hour*3600+current.minute*60+current.second) if p['day']==current.date().isoformat() else 86400
            expected = elapsed // SECONDS[p['interval']]
            metrics=completeness.setdefault(p['source'],{'expected_bars':0,'observed_bars':0})
            metrics['expected_bars']+=expected
            metrics['observed_bars']+=group.height
            if group.height < expected:
                issues.append(dict(path=p['path'], quote_type=key[0], error='missing_bars' if p['source']=='binance' else 'calendar_review_required', expected=expected, actual=group.height))
    from datetime import date, timedelta
    groups={}
    for p in parts:
        groups.setdefault((p['source'],p['instrument'],p['interval']),set()).add(p['day'])
    for (source,instrument,interval),days in groups.items():
        day=date.fromisoformat(min(days)); stop=date.fromisoformat(max(days))
        while day<=stop:
            if str(day) not in days:
                issues.append(dict(source=source,instrument=instrument,interval=interval,day=str(day),error='missing_partition' if source=='binance' else 'calendar_review_required'))
            day+=timedelta(days=1)
    tracked = {p['path'] for p in parts}
    for path in (s.storage / 'silver').rglob('*.parquet'):
        if 'fred' in path.relative_to(s.storage).parts: continue
        if str(path.relative_to(s.storage)) not in tracked: issues.append(dict(path=str(path), error='orphan_partition'))
    for metrics in completeness.values(): metrics['estimated_missing_rate']=max(0,1-metrics['observed_bars']/metrics['expected_bars']) if metrics['expected_bars'] else None
    return dict(completeness=completeness,checked=len(parts), issues=issues, status='WARNING' if issues else 'INFO', checked_at=now())

def gold_example(s):
    import numpy as np
    rows = query(s, limit=1000)
    if len(rows)<2: return {'status':'BLOCKED', 'reason':'至少需要两条同源收盘行情'}
    returns = np.diff(np.log([r['close'] for r in rows]))
    result = dict(instrument=rows[0]['instrument_id'], interval=rows[0]['interval'], observations=len(returns), log_return_std=float(np.std(returns)), computed_at=now(), input_versions=sorted({r['raw_reference'] for r in rows}))
    atomic_bytes(s.storage / 'gold' / 'volatility.json', json.dumps(result).encode())
    return result
