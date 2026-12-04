from datetime import date, datetime, timedelta
import io
import json

import polars as pl

from ..core import UTC, atomic_bytes, digest, lock
from ..factors.store import canonical, load_silver, require_sha

ROOT = 'gold/research'
MARKET_COLUMNS = ('open_time_utc','available_at_utc','open','high','low','close','volume','raw_reference','data_version')


def publish_record(path, value):
    encoded = canonical(value)
    if path.exists():
        if path.read_bytes() != encoded:
            raise ValueError('已有研究快照内容不一致')
    else:
        atomic_bytes(path,encoded)


def market_snapshot(settings, start, end):
    if type(start) is not date or type(end) is not date or not start <= end < datetime.now(UTC).date():
        raise ValueError('研究行情需要已结束的 UTC 日期范围')
    with lock(settings):
        bars, parts = load_silver(settings,'1d',start,end,datetime.now(UTC))
        frame = bars.select(MARKET_COLUMNS)
        buffer = io.BytesIO()
        frame.write_parquet(buffer,compression='zstd')
        data = buffer.getvalue()
        meta = dict(source='binance',instrument='BINANCE:SPOT:BTCUSDT',interval='1d',
                    start=str(start),end=str(end),parts=parts,rows=frame.height,
                    time_policy='theoretical_closed_bar_availability',sha256=digest(data))
        ident = digest(canonical(meta))
        folder = settings.storage/ROOT/'market'/ident
        parquet = folder/'bars.parquet'
        if not parquet.exists():
            atomic_bytes(parquet,data)
        elif digest(parquet.read_bytes()) != meta['sha256']:
            raise ValueError('行情快照 SHA256 不符')
        publish_record(folder/'manifest.json',meta | {'id':ident})
    return ident


def read_market(settings, ident):
    folder = settings.storage/ROOT/'market'/require_sha(ident)
    meta = json.loads((folder/'manifest.json').read_bytes())
    data = (folder/'bars.parquet').read_bytes()
    if meta.pop('id') != ident or ident != digest(canonical(meta)) or digest(data) != meta['sha256']:
        raise ValueError('行情快照损坏')
    frame = pl.read_parquet(io.BytesIO(data))
    if frame.height != meta['rows'] or frame.columns != list(MARKET_COLUMNS):
        raise ValueError('行情快照记录不一致')
    if (not frame['open_time_utc'].is_sorted() or frame['open_time_utc'].n_unique()!=frame.height or
        frame.filter(pl.col('available_at_utc') != pl.col('open_time_utc')+timedelta(days=1)).height):
        raise ValueError('行情快照时间不符合已收盘日线语义')
    return meta | {'id':ident},frame
