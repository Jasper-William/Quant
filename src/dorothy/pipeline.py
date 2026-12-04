from datetime import date, datetime, timedelta
import json
import shutil
from .core import lock, job, atomic_bytes, now, UTC, digest
from .collectors import Fetcher, Blocked, NoData, binance_day, duka_day, fred_series
from .storage import write_candles, bronze


def sync(s, source, start, end, interval='1h', force=False):
    if source=='dukascopy' and not s.config['dukascopy'].get('automation_authorized',False):
        raise Blocked('Dukascopy 自动采集暂停：需供应商书面许可；保留已验证样本和适配器，等待许可')
    if start>end or end>datetime.now(UTC).date(): raise ValueError('日期区间无效或超出当前日期')
    if interval not in ('1m','1h','1d'): raise ValueError('不支持的周期')
    out=[]
    with lock(s), job(s, f'sync:{source}:{interval}'):
        f=Fetcher(s,source)
        try:
            if source=='fred':
                import io
                import polars as pl
                from .macro import merge_vintages, with_availability
                for series in s.config['fred']['series']:
                    rows=fred_series(s,f,series,start,end)
                    if rows:
                        path=s.storage/'silver'/'fred'/f'{series}.parquet'
                        prior = pl.read_parquet(path).to_dicts() if path.exists() else []
                        vintages = merge_vintages(prior + rows)
                        frame = pl.DataFrame([with_availability(vintages[key]) for key in sorted(vintages)])
                        buffer = io.BytesIO()
                        frame.write_parquet(buffer, compression='zstd')
                        if not frame.equals(pl.read_parquet(io.BytesIO(buffer.getvalue()))):
                            raise ValueError('FRED Parquet 回读不一致')
                        atomic_bytes(path,buffer.getvalue())
                    out.append(dict(series=series,rows=len(rows)))
                return out
            day=start
            while day<=end:
                usage=shutil.disk_usage(s.storage)
                if usage.free/usage.total*100<s.config['storage']['pause_free_percent']: raise Blocked('磁盘低于安全预留空间，暂停采集')
                key=f'completed:{source}:{interval}:{day}'
                with s.db() as db: done=db.execute('SELECT value FROM state WHERE key=?',(key,)).fetchone()
                if done:
                    with s.db() as db: parts=db.execute('SELECT path,sha256 FROM partitions WHERE source=? AND interval=? AND day=?',(source,interval,str(day))).fetchall()
                    done=bool(parts) and all((s.storage/p['path']).exists() and digest((s.storage/p['path']).read_bytes())==p['sha256'] for p in parts)
                if done and not force:
                    out.append(dict(day=str(day),status='SKIPPED')); day+=timedelta(days=1); continue
                try:
                    if source=='binance': rows=binance_day(s,f,day,interval,live=day>=datetime.now(UTC).date()-timedelta(days=1))
                    elif source=='dukascopy': rows=duka_day(s,f,day,interval)
                    else: raise ValueError('未知数据源')
                    count=write_candles(s,rows)
                    complete=day<datetime.now(UTC).date() and bool(rows)
                    # Binance is 24/7: don't checkpoint incomplete partitions.
                    if source=='binance': complete=complete and len(rows)==86400//{'1m':60,'1h':3600,'1d':86400}[interval]
                    if complete:
                        with s.db() as db: db.execute('INSERT OR REPLACE INTO state VALUES (?,?)',(key,now()))
                    out.append(dict(day=str(day),rows=count,status='SUCCESS' if complete else 'PARTIAL'))
                except NoData:
                    out.append(dict(day=str(day),status='NO_DATA_REVIEW'))
                day+=timedelta(days=1)
        finally: f.close()
    return out


def backfill_monthly(s, start, end, interval):
    """Bounded monthly downloads, daily atomic publication, restart-safe checkpoints."""
    import calendar
    from .core import digest
    today=datetime.now(UTC).date()
    if start>end or end>=today: raise ValueError('回填结束日必须早于今天')
    output=[]
    month=start.replace(day=1)
    f=Fetcher(s,'binance')
    try:
        while month<=end:
            month_end=month.replace(day=calendar.monthrange(month.year,month.month)[1])
            stop=min(month_end,end)
            begin=max(month,start)
            if month.year==today.year and month.month==today.month:
                output.extend(sync(s,'binance',begin,stop,interval))
            else:
                key=f'monthly:binance:{interval}:{begin}:{stop}'
                with lock(s), job(s,'backfill:binance:'+interval):
                    with s.db() as db: done=db.execute('SELECT value FROM state WHERE key=?',(key,)).fetchone()
                    if done:
                        output.append(dict(month=str(month),status='SKIPPED'))
                    else:
                        usage=shutil.disk_usage(s.storage)
                        if usage.free/usage.total*100<s.config['storage']['pause_free_percent']: raise Blocked('磁盘不足，暂停下载')
                        try:
                            rows=binance_day(s,f,month,interval,monthly=True)
                        except NoData:
                            rows=[]
                            day=begin
                            while day<=stop:
                                rows.extend(binance_day(s,f,day,interval))
                                day+=timedelta(days=1)
                        selected=[r for r in rows if begin<=r['open_time_utc'].date()<=stop]
                        expected=((stop-begin).days+1)*86400//{'1m':60,'1h':3600,'1d':86400}[interval]
                        count=write_candles(s,selected)
                        complete=len(selected)==expected
                        import logging
                        if not complete: logging.getLogger('dorothy').warning('month=%s interval=%s expected=%s actual=%s source_gap=true',month,interval,expected,len(selected))
                        with s.db() as db:
                            db.execute('INSERT OR REPLACE INTO state VALUES (?,?)',(key,now()))
                            day=begin
                            while day<=stop:
                                daily_count=sum(r['open_time_utc'].date()==day for r in selected)
                                if daily_count==86400//{'1m':60,'1h':3600,'1d':86400}[interval]:
                                    db.execute('INSERT OR REPLACE INTO state VALUES (?,?)',(f'completed:binance:{interval}:{day}',now()))
                                day+=timedelta(days=1)
                        output.append(dict(month=str(month),rows=count,expected=expected,status='SUCCESS' if complete else 'PARTIAL_SOURCE_GAP'))
            month=(month_end+timedelta(days=1))
    finally: f.close()
    return output


def reprocess_duka(s, day, interval):
    """Rebuild existing personal samples; no network access or new acquisition."""
    from .collectors import decode_duka, aggregate_duka
    rows=[]
    with lock(s), job(s,'reprocess:dukascopy:'+interval):
        for side in ('bid','ask'):
            suffix=f"XAUUSD/{day.year}/{day.month-1:02}/{day.day:02}/{side.upper()}_candles_min_1.bi5"
            with s.db() as db: raw=db.execute('SELECT * FROM raw WHERE source=? AND reference LIKE ?',('dukascopy','%'+suffix)).fetchone()
            if raw is None: raise Blocked('本地没有该日原始样本，未发起网络采集')
            content=(s.storage/raw['path']).read_bytes()
            if digest(content)!=raw['sha256']: raise ValueError('原始文件校验失败')
            rows.extend(decode_duka(content,day,s.config['dukascopy']['point_value'],raw['sha256'],side))
        return dict(day=str(day),interval=interval,rows=write_candles(s,aggregate_duka(rows,interval)),network_access=False)
