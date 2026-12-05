"""Bounded public Binance spot observations. No authenticated endpoints."""
from dataclasses import dataclass, asdict
from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal
from hashlib import sha256
import json
import os

import httpx

from ...quant.cost import amount
from ..point_in_time import utc
from .ledger import dt, now, private_root

UTC = timezone.utc
DAY = timedelta(days=1)
ORIGIN = 'https://data-api.binance.vision'
LICENSE = 'https://github.com/binance/binance-public-data/blob/master/TERMS_AND_CONDITIONS.md'
SYMBOLS = {'BTC':'BTCUSDT','ETH':'ETHUSDT'}


def opening(day):
    return datetime.combine(day,time.min,tzinfo=UTC)


@dataclass(frozen=True)
class Bar:
    market: str
    day: date
    open: Decimal
    high: Decimal
    low: Decimal
    close: Decimal
    volume: Decimal
    received_at: datetime
    raw_hash: str
    provenance: str

    def __post_init__(self):
        if (self.market not in SYMBOLS or utc(self.received_at) < self.closed_at
                or not self.open.is_finite() or not self.high.is_finite() or not self.low.is_finite()
                or not self.close.is_finite() or not self.volume.is_finite()
                or not 0 < self.low <= min(self.open,self.close) <= max(self.open,self.close) <= self.high
                or self.volume <= 0 or len(self.raw_hash) != 64
                or self.provenance not in ('PUBLIC_CAPTURE','REPLAY')):
            raise ValueError('invalid, unavailable, or incomplete daily candle')

    @property
    def closed_at(self):
        return opening(self.day)+DAY

    @property
    def is_tradable(self):
        return True

    @property
    def economics(self):
        return tuple(getattr(self,key) for key in ('open','high','low','close','volume'))

    def evidence(self):
        return asdict(self) | {'instrument':'BINANCE:SPOT:'+SYMBOLS[self.market],'source':ORIGIN,
                'open_at':opening(self.day),'closed_at':self.closed_at,'source_available_at':None,
                'ingested_at':self.received_at,'quality':'COMPLETE','license':LICENSE}

    @classmethod
    def restore(cls, row):
        return cls(row['market'],date.fromisoformat(row['day']),
                   *(amount(row[key]) for key in ('open','high','low','close','volume')),
                   dt(row['received_at']),row['raw_hash'],row['provenance'])


@dataclass(frozen=True)
class Quote:
    market: str
    bid: Decimal
    ask: Decimal
    bid_size: Decimal
    ask_size: Decimal
    requested_at: datetime
    received_at: datetime
    raw_hash: str
    provenance: str

    def __post_init__(self):
        if (self.market not in SYMBOLS or not 0 < self.bid <= self.ask
                or self.bid_size <= 0 or self.ask_size <= 0 or utc(self.requested_at) > utc(self.received_at)
                or len(self.raw_hash) != 64 or self.provenance not in ('PUBLIC_CAPTURE','REPLAY')):
            raise ValueError('invalid bid/ask observation')


class PublicSpot:
    def __init__(self, raw_root):
        self.raw_root = private_root(raw_root,create=True)
        self.client = httpx.Client(base_url=ORIGIN, timeout=5, follow_redirects=False, trust_env=False)

    def __enter__(self):
        return self

    def __exit__(self,*_):
        self.client.close()

    def get(self, endpoint, params):
        if endpoint not in ('time','klines','ticker/bookTicker'):
            raise ValueError('endpoint outside public data allowlist')
        sent = now()
        with self.client.stream('GET','/api/v3/'+endpoint,params=params) as response:
            response.raise_for_status()
            raw = bytearray()
            for chunk in response.iter_bytes():
                raw.extend(chunk)
                if len(raw)>180_000:
                    raise ValueError('bounded public observation exceeds size limit')
        received = now()
        payload = json.loads(raw)
        fingerprint = sha256(raw).hexdigest()
        safe_path = self.raw_root/fingerprint
        try:
            fd = os.open(safe_path,os.O_WRONLY|os.O_CREAT|os.O_EXCL,0o600)
        except FileExistsError:
            if safe_path.is_symlink() or sha256(safe_path.read_bytes()).hexdigest()!=fingerprint:
                raise ValueError('public evidence file must reconcile to its digest') from None
        else:
            with os.fdopen(fd,'wb') as output:
                output.write(raw)
                output.flush()
                os.fsync(output.fileno())
        return payload,fingerprint,sent,received

    def clock(self, allowance=5):
        data, raw_hash, sent, received = self.get('time',{})
        clock = datetime.fromtimestamp(data['serverTime']/1000,UTC)
        skew = max((sent-clock).total_seconds(),(clock-received).total_seconds(),0)
        if skew > allowance or (received-sent).total_seconds()>10:
            raise ValueError('public source clock exceeds frozen tolerance')
        return {'requested_at':sent,'received_at':received,'source_at':clock,'skew_seconds':skew,'raw_hash':raw_hash}

    def bars(self, market, last, count):
        if not 1 <= count <= 200:
            raise ValueError('unbounded daily request')
        start = last-DAY*(count-1)
        data, raw_hash, _, received = self.get('klines',{
            'symbol':SYMBOLS[market],'interval':'1d','limit':count,
            'startTime':int(opening(start).timestamp()*1000),
            'endTime':int(opening(last+DAY).timestamp()*1000)-1})
        bars = []
        if not isinstance(data,list) or len(data)!=count:
            raise ValueError('incomplete daily coverage')
        for index,row in enumerate(data):
            day = start+DAY*index
            start_ms = int(opening(day).timestamp()*1000)
            if len(row)!=12 or row[0]!=start_ms or row[6]!=start_ms+86_400_000-1:
                raise ValueError('wrong daily interval or missing candle')
            bars.append(Bar(market,day,*(amount(v) for v in row[1:6]),received,raw_hash,'PUBLIC_CAPTURE'))
        return bars

    def quote(self, market):
        row, raw_hash, sent, received = self.get('ticker/bookTicker',{'symbol':SYMBOLS[market]})
        if row.get('symbol') != SYMBOLS[market]:
            raise ValueError('quote instrument mismatch')
        return Quote(market,*(amount(row[key]) for key in ('bidPrice','askPrice','bidQty','askQty')),
                     sent,received,raw_hash,'PUBLIC_CAPTURE')
