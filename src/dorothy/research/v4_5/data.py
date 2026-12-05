"""Content-verified, single-source daily data for DTS-001."""
from dataclasses import asdict, dataclass
from datetime import date, datetime, timedelta
from decimal import Decimal
from hashlib import sha256
from io import BytesIO, TextIOWrapper
from pathlib import Path
from zipfile import ZipFile
import csv
import json

from ...core import UTC
from ..native import native_bars

HOSTS = ('https://data.binance.vision/data/spot/', 'https://data-api.binance.vision/api/v3/klines?')
LICENSE = 'https://github.com/binance/binance-public-data/blob/master/TERMS_AND_CONDITIONS.md'
DAY = timedelta(days=1)


@dataclass(frozen=True)
class Daily:
    symbol: str
    asset_class: str
    exchange: str
    source: str
    timestamp: datetime
    session_date: date
    open: Decimal
    high: Decimal
    low: Decimal
    close: Decimal
    volume: Decimal | None
    currency: str
    instrument_type: str
    is_tradable: bool
    quality_flag: str
    ingestion_timestamp: datetime
    close_timestamp: datetime | None = None

    @property
    def closed_at(self):
        return self.close_timestamp or self.timestamp + DAY


def encode(value):
    if isinstance(value, (Decimal, date, datetime)):
        return str(value)
    raise TypeError(type(value).__name__)


def serialized(value):
    return json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(',',':'),
                      default=encode, allow_nan=False).encode('utf8')


def verify_daily(bars, cutoff, *, calendar=None):
    if not bars:
        raise ValueError('no daily bars')
    if bars[0].exchange!='BINANCE' and calendar is None:
        raise ValueError('a non-crypto venue requires its verified trading calendar')
    calendar = calendar or calendar_days
    first, last = bars[0].session_date, bars[-1].session_date
    symbol = bars[0].symbol
    identity = (bars[0].exchange, bars[0].source, bars[0].instrument_type, bars[0].currency)
    dates = set()
    previous = None
    jumps, zero_volume = [], []
    for row in bars:
        if row.symbol != symbol or identity != (row.exchange,row.source,row.instrument_type,row.currency):
            raise ValueError('cross-venue or product splice')
        if (row.timestamp.utcoffset() is None or row.ingestion_timestamp.utcoffset() is None
                or row.session_date in dates or (previous and row.timestamp <= previous.timestamp)):
            raise ValueError('duplicate, unordered, or timezone-free daily bar')
        if row.exchange == 'BINANCE' and (row.timestamp.utcoffset()!=timedelta(0) or
                row.timestamp.date()!=row.session_date or row.timestamp.hour or row.timestamp.minute
                or row.timestamp.second or row.timestamp.microsecond):
            raise ValueError('invalid UTC crypto day')
        values=(row.open,row.high,row.low,row.close)
        if any(not p.is_finite() or p<=0 for p in values) or not row.low<=min(row.open,row.close)<=max(row.open,row.close)<=row.high:
            raise ValueError('invalid OHLC')
        if (row.exchange!='BINANCE' and (row.close_timestamp is None or row.close_timestamp.utcoffset() is None)
                or not row.timestamp<row.closed_at<=cutoff or row.closed_at>row.ingestion_timestamp):
            raise ValueError('unclosed candle')
        if row.volume is not None and (not row.volume.is_finite() or row.volume<0):
            raise ValueError('invalid volume')
        if row.volume == 0:
            zero_volume.append(str(row.session_date))
        if previous and (row.close>previous.close*Decimal('1.5') or row.close<previous.close/Decimal('1.5')):
            jumps.append(str(row.session_date))
        dates.add(row.session_date)
        previous = row
    expected=set(calendar(first,last))
    if dates != expected:
        missing=sorted(expected-dates)
        extra=sorted(dates-expected)
        raise ValueError(f'missing={len(missing)}, unexpected={len(extra)}, first_missing={missing[:3]}')
    return {'rows':len(bars),'first':str(first),'last':str(last),'major_jumps':jumps,'zero_volume':zero_volume,
            'missing':0,'currency':identity[-1],'execution':'NEXT_OPEN_ARCHIVE_APPROXIMATION'}


def calendar_days(first,last):
    for offset in range((last-first).days+1):
        yield first+timedelta(days=offset)


def raw_rows(payload, url):
    if url.startswith(HOSTS[0]):
        with ZipFile(BytesIO(payload)) as archive:
            info=archive.infolist()
            if len(info)!=1 or info[0].is_dir() or info[0].file_size>2_000_000:
                raise ValueError('invalid archive structure')
            with archive.open(info[0]) as stream:
                yield from csv.reader(TextIOWrapper(stream,encoding='utf8'))
    elif url.startswith(HOSTS[1]):
        rows=json.loads(payload)
        if not isinstance(rows,list):
            raise ValueError('non-candle response')
        yield from rows
    else:
        raise ValueError('unapproved daily source')


def capture_bars(raw_dir, entries, market, cutoff):
    symbol=market+'USDT'
    result=[]
    for item in entries:
        if item['symbol']!=symbol:
            continue
        url=item['url']
        if symbol not in url or not url.startswith(HOSTS):
            raise ValueError('provider or instrument mismatch')
        path=raw_dir/item['file']
        if path.parent!=raw_dir or path.is_symlink() or path.stat().st_size>3_000_000:
            raise ValueError('invalid capture path')
        payload=path.read_bytes()
        digest=sha256(payload).hexdigest()
        if digest!=item['sha256']:
            raise ValueError('raw capture SHA256 mismatch')
        if url.startswith(HOSTS[0]) and item.get('official_sha256')!=digest:
            raise ValueError('archive lacks matching official checksum')
        acquired=datetime.fromisoformat(item['received_at'])
        records=native_bars(raw_rows(payload,url),instrument=f'BINANCE:SPOT:{symbol}',source='BINANCE',
                            field='TRADE',frequency='1d',received=acquired,revision=digest)
        for point in records:
            stamp=point.event_time-DAY
            if point.event_time>cutoff:
                raise ValueError('capture extends beyond preregistered cutoff')
            values=point.values
            result.append(Daily(symbol,'CRYPTO','BINANCE','BINANCE_PUBLIC',stamp,stamp.date(),
                                values['open'],values['high'],values['low'],values['close'],values['volume'],
                                'USDT','SPOT',values['volume']>0,
                                'ARCHIVE_CLOSE_ASSUMPTION' if values['volume']>0 else 'ZERO_VOLUME',
                                acquired))
    result.sort(key=lambda row: row.timestamp)
    return result,verify_daily(result,cutoff)


def freeze_data(raw_dir, destination, cutoff):
    raw_dir=Path(raw_dir).resolve()
    destination=Path(destination)
    destination.mkdir(parents=True)
    captures=json.loads((raw_dir/'captures.json').read_text())
    checks_path=raw_dir/'archive-checks.json'
    checks=json.loads(checks_path.read_bytes()) if checks_path.exists() else []
    manifest={'cutoff':cutoff.isoformat(),'license':LICENSE,'raw_sources':captures,
              'archive_crosschecks':checks,'markets':{}}
    for market in ('BTC','ETH'):
        try:
            if any(market+'USDT' in item['url'] and item.get('mismatches') for item in checks):
                raise ValueError('REST and official archive disagree')
            bars,quality=capture_bars(raw_dir,captures,market,cutoff)
            payload=serialized([asdict(row) for row in bars])
            (destination/(market+'.json')).write_bytes(payload)
            manifest['markets'][market]=quality | {'status':'AVAILABLE','snapshot_sha256':sha256(payload).hexdigest()}
        except (OSError, ValueError) as error:
            manifest['markets'][market]={'status':'BLOCKED','reason':str(error)}
    manifest['markets']['GOLD']={'status':'BLOCKED','reason':'NO_LICENSED_CONTIGUOUS_TRADEABLE_XAUUSD_DAILY_SERIES_OR_CALENDAR'}
    (destination/'manifest.json').write_bytes(serialized(manifest))
    return manifest


def read_data(snapshot, market, manifest):
    payload=(Path(snapshot)/(market+'.json')).read_bytes()
    if sha256(payload).hexdigest()!=manifest['markets'][market]['snapshot_sha256']:
        raise ValueError('daily snapshot was changed')
    bars=[]
    for row in json.loads(payload):
        row.update(timestamp=datetime.fromisoformat(row['timestamp']),session_date=date.fromisoformat(row['session_date']),
                   ingestion_timestamp=datetime.fromisoformat(row['ingestion_timestamp']))
        if row.get('close_timestamp') is not None:
            row['close_timestamp']=datetime.fromisoformat(row['close_timestamp'])
        for name in ('open','high','low','close','volume'):
            if row[name] is not None:
                row[name]=Decimal(row[name])
        bars.append(Daily(**row))
    verify_daily(bars,datetime.fromisoformat(manifest['cutoff']))
    return bars
