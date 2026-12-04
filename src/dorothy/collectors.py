from __future__ import annotations
import csv
import io
import json
import lzma
import struct
import time
import zipfile
from datetime import datetime, timedelta
from email.utils import parsedate_to_datetime
import httpx
import polars as pl
from .core import UTC, now, digest
from .models import ASSETS, SECONDS
from .storage import bronze

class Blocked(RuntimeError): pass
class NoData(RuntimeError): pass

class Fetcher:
    def __init__(self, s, source):
        self.s, self.source = s, source
        self.last = 0.0
        self.deadline = None
        direct=s.config[source].get('proxy_mode')=='direct'
        self.client = httpx.Client(timeout=30, follow_redirects=False, trust_env=not direct, proxy=None if direct else s.secret('HTTPS_PROXY') or None, headers={'User-Agent':'DOROTHY-CORE/1.0 personal-research'})
    def close(self): self.client.close()
    def pause(self, seconds):
        if self.deadline is not None and time.monotonic() + seconds >= self.deadline:
            raise Blocked('采集时间预算已用完，保留已完成分区')
        time.sleep(seconds)

    def get(self, url, params=None):
        key = 'network_retry_after:' + self.source
        with self.s.db() as db:
            deferred = db.execute('SELECT value FROM state WHERE key=?', (key,)).fetchone()
        if deferred and time.time() < float(deferred[0]):
            raise Blocked('数据源要求等待 Retry-After，采集已暂停')
        for attempt in range(4):
            self.pause(max(0, self.s.config[self.source]['request_seconds'] - (time.monotonic()-self.last)))
            self.last = time.monotonic()
            try:
                timeout = min(30, self.deadline-time.monotonic()) if self.deadline is not None else 30
                if timeout <= 0:
                    raise Blocked('采集时间预算已用完，保留已完成分区')
                with self.client.stream('GET', url, params=params, timeout=timeout) as response:
                    if response.status_code == 404: raise NoData('源文件不存在，保留为待复核区间')
                    if response.status_code in (401,403,451): raise Blocked('数据源拒绝访问，需要检查权限或地区可用性')
                    if response.status_code in (418, 429) or response.status_code >= 500:
                        retry = response.headers.get('Retry-After', '')
                        try:
                            delay = (int(retry) if retry.isdecimal() else
                                     parsedate_to_datetime(retry).timestamp() - time.time())
                        except (ValueError, OverflowError, TypeError):
                            delay = 2**attempt
                        if response.status_code == 418 or delay > 60:
                            with self.s.db() as db:
                                db.execute('INSERT OR REPLACE INTO state VALUES (?,?)',
                                           (key, str(time.time() + max(delay, 60))))
                            raise Blocked('数据源要求等待 Retry-After，采集已暂停')
                        self.pause(max(2**attempt, delay))
                        continue
                    response.raise_for_status()
                    content = bytearray()
                    for chunk in response.iter_bytes():
                        if self.deadline is not None and time.monotonic() >= self.deadline:
                            raise Blocked('采集时间预算已用完，保留已完成分区')
                        content.extend(chunk)
                        if len(content)>self.s.config['storage']['max_download_bytes']: raise ValueError('下载文件超过资源限制')
                    with self.s.db() as db: db.execute('INSERT OR REPLACE INTO state VALUES (?,?)',('network:'+self.source,json.dumps({'status':'last_request_succeeded','timestamp':now()})))
                    return bytes(content)
            except (httpx.TimeoutException, httpx.NetworkError):
                if attempt == 3: raise Blocked('网络连接失败，任务可重试') from None
                self.pause(2**attempt)
        raise Blocked('数据源持续限流或服务故障')

def base(source, interval, start, raw, quote='trade'):
    a = ASSETS[0 if source=='binance' else 1]
    return dict(instrument_id=a['instrument_id'], symbol=a['symbol'], asset_class=a['asset_class'], market=a['market'], source=source, interval=interval, open_time_utc=start, close_time_utc=start+timedelta(seconds=SECONDS[interval])-timedelta(microseconds=1), volume=None, volume_type='base_asset' if source=='binance' else 'unavailable', quote_currency=a['quote_currency'], quote_type=quote, ingested_at=datetime.now(UTC), data_version='1.0.0', quality_status='validated', raw_reference=raw)

def binance_rows(records, interval, raw):
    rows=[]
    for r in records:
        if len(r)<7: raise ValueError('Binance 字段不完整')
        stamp=int(r[0]); scale=1_000_000 if stamp>=10**14 else 1000
        start=datetime.fromtimestamp(stamp/scale, UTC)
        row=base('binance', interval, start, raw)
        row.update(open=float(r[1]), high=float(r[2]), low=float(r[3]), close=float(r[4]), volume=float(r[5]))
        # Only publish fully closed candles.
        if row['close_time_utc'] < datetime.now(UTC): rows.append(row)
    return rows

def binance_day(s, f, day, interval, live=False, monthly=False):
    if live:
        start=datetime.combine(day, datetime.min.time(), UTC)
        cursor=int(start.timestamp()*1000); end=int((start+timedelta(days=1)).timestamp()*1000)-1
        out=[]
        while cursor<=end:
            payload=f.get(s.config['binance']['api'], dict(symbol='BTCUSDT', interval=interval, startTime=cursor, endTime=end, limit=1000))
            raw=bronze(s,'binance',payload,'public_klines:'+day.isoformat()+':'+interval+':'+str(cursor))
            records=json.loads(payload)
            if not isinstance(records,list): raise ValueError('无效行情响应')
            if not records: break
            out.extend(binance_rows(records,interval,raw))
            cursor=int(records[-1][0])+SECONDS[interval]*1000
            if len(records)<1000: break
        return out
    root=s.config['binance']['archive'].replace('/daily/','/monthly/') if monthly else s.config['binance']['archive']
    label=day.strftime('%Y-%m') if monthly else str(day)
    url=f"{root}/BTCUSDT/{interval}/BTCUSDT-{interval}-{label}.zip"
    try:
        content=f.get(url)
    except NoData:
        if not monthly:
            return binance_day(s,f,day,interval,live=True)
        raise
    check=f.get(url+'.CHECKSUM').decode().split()[0]
    if digest(content)!=check: raise ValueError('Binance 官方 SHA256 校验失败')
    raw=bronze(s,'binance',content,url)
    bronze(s,'binance',(check+'\n').encode(),url+'.CHECKSUM')
    with zipfile.ZipFile(io.BytesIO(content)) as z:
        members=z.infolist()
        if len(members)!=1 or members[0].file_size>64*1024*1024: raise ValueError('压缩文件结构或大小异常')
        with z.open(members[0]) as stream:
            return binance_rows(csv.reader(io.TextIOWrapper(stream)),interval,raw)

def decode_duka(content, day, point_value, raw, side):
    decoder=lzma.LZMADecompressor(memlimit=128*1024*1024)
    data=decoder.decompress(content,max_length=64*1024*1024+1)
    if not decoder.eof or len(data)>64*1024*1024 or len(data)%24: raise ValueError('Dukascopy 压缩文件或记录异常')
    rows=[]
    start=datetime.combine(day,datetime.min.time(),UTC)
    for sec, op, cl, lo, hi, vol in struct.iter_unpack('>5if', data):
        if not 0<=sec<86400 or sec%60: raise ValueError('无效分钟时间戳')
        # Zero-volume flat bars are provider placeholders, not observed trading activity.
        if min(op,cl,lo,hi)<=0: continue
        r=base('dukascopy','1m',start+timedelta(seconds=sec),raw,side)
        r.update(open=op/point_value,close=cl/point_value,low=lo/point_value,high=hi/point_value)
        if vol==0 and op==cl==lo==hi: r['quality_status']='provider_placeholder'
        rows.append(r)
    return rows

def duka_day(s, f, day, interval):
    rows=[]
    for side in ('bid','ask'):
        url=f"{s.config['dukascopy']['archive']}/XAUUSD/{day.year}/{day.month-1:02}/{day.day:02}/{side.upper()}_candles_min_1.bi5"
        content=f.get(url)
        raw=bronze(s,'dukascopy',content,url)
        rows.extend(decode_duka(content,day,s.config['dukascopy']['point_value'],raw,side))
    return aggregate_duka(rows,interval)

def aggregate_duka(rows,interval):
    if interval=='1m': return rows
    out=[]
    for side in ('bid','ask'):
        frame=pl.DataFrame([r for r in rows if r['quote_type']==side]).sort('open_time_utc')
        if frame.is_empty(): continue
        grouped=frame.group_by_dynamic('open_time_utc',every=interval).agg(pl.col('open').first(),pl.col('high').max(),pl.col('low').min(),pl.col('close').last(),pl.col('raw_reference').first(),pl.len().alias('minutes'),(pl.col('quality_status')=='provider_placeholder').sum().alias('placeholders'))
        for g in grouped.iter_rows(named=True):
            r=base('dukascopy',interval,g['open_time_utc'],g['raw_reference'],side)
            r.update({k:g[k] for k in ('open','high','low','close')})
            r['quality_status']='calendar_review_required' if g['minutes']<SECONDS[interval]//60 or g['placeholders']>0 else 'validated'
            out.append(r)
    return out

def fred_series(s, f, series, start, end):
    from .macro import with_availability
    key=s.secret('FRED_API_KEY')
    if not key: raise Blocked('缺少 FRED_API_KEY：请自行注册免费密钥并写入 .env')
    if (datetime.now(UTC).date()-start).days>=2000:
        raise ValueError('FRED单次版本日期范围需小于2000天；当前支持最近五年，请缩小范围')
    offset=0; all_rows=[]
    while True:
        content=f.get(s.config['fred']['api'],dict(api_key=key,file_type='json',series_id=series,observation_start=str(start),observation_end=str(end),realtime_start=str(start),realtime_end='9999-12-31',output_type=1,limit=10000,offset=offset))
        raw=bronze(s,'fred',content,f'{series}:{start}:{end}:offset={offset}')
        response=json.loads(content)
        for row in response['observations']:
            all_rows.append(with_availability(dict(
                series_id=series, observation_date=row['date'], realtime_start=row['realtime_start'],
                realtime_end=row['realtime_end'], value=None if row['value']=='.' else float(row['value']),
                ingested_at=now(), raw_reference=raw,
            )))
        offset+=len(response['observations'])
        if offset>=int(response['count']): break
        if not response['observations']: raise ValueError('FRED 分页未前进')
    return all_rows
