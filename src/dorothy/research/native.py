"""Provider-specific normalization for captured public research data."""
import csv
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from io import BytesIO, TextIOWrapper
from zipfile import ZipFile

from .point_in_time import BAR_SECONDS, Record, utc

VISION_ROOT = 'https://data.binance.vision/data/'
VISION_LICENSE = 'https://github.com/binance/binance-public-data/blob/master/TERMS_AND_CONDITIONS.md'
VISION_PATHS = {'spot':'spot/daily/klines','perp':'futures/um/daily/klines',
                'mark':'futures/um/daily/markPriceKlines','index':'futures/um/daily/indexPriceKlines',
                'funding':'futures/um/monthly/fundingRate','oi':'futures/um/daily/metrics'}


def timestamp(value, *, micros=False):
    label = str(value)
    if not label.isascii() or not label.isdigit() or len(label) not in ((13,16) if micros else (13,)):
        raise ValueError('invalid vendor epoch units')
    multiplier = 1 if len(label)==16 else 1000
    return datetime(1970,1,1,tzinfo=timezone.utc)+timedelta(microseconds=int(label)*multiplier)


def prices(values):
    fields=dict(zip(('open','high','low','close'),map(Decimal,values),strict=True))
    if any(not v.is_finite() or v<=0 for v in fields.values()) or not (
            fields['low']<=min(fields['close'],fields['open'])<=max(fields['close'],fields['open'])<=fields['high']):
        raise ValueError('invalid OHLC prices')
    return fields


def native_bars(rows, *, instrument, source, field, frequency, received, revision):
    """Current archives establish observation time and an estimated bar boundary only."""
    width=timedelta(seconds=BAR_SECONDS[frequency])
    if field not in ('TRADE','MARK','INDEX'):
        raise ValueError('invalid candle field')
    for row in rows:
        minimum = 9 if source=='OKX' and field=='TRADE' else 6 if source=='OKX' or field=='TRADE' else 5
        if len(row)<minimum:
            raise ValueError('truncated provider candle')
        if source=='OKX':
            if row[-1] not in ('0','1'):
                raise ValueError('OKX candle lacks a closure flag')
            if row[-1]=='0':
                continue
        begin=timestamp(row[0],micros=source=='BINANCE')
        if int(begin.timestamp())%BAR_SECONDS[frequency] or begin.microsecond:
            raise ValueError('misaligned candle start')
        end=begin+width
        if end>utc(received):
            raise ValueError('claimed closed candle is still open')
        data=prices(row[1:5])
        if field=='TRADE':
            volume=Decimal(row[5])
            if not volume.is_finite() or volume<0:
                raise ValueError('invalid volume')
            volume_key='volume_contracts' if source=='OKX' and ':PERP:' in instrument else 'volume'
            data[volume_key]=volume
            if source=='OKX':
                data['volume_quote']=Decimal(row[7])
                if volume_key=='volume_contracts':
                    data['volume_base']=Decimal(row[6])
        yield Record(venue=source,instrument=instrument,field=field,frequency=frequency,
                     event_time=end,received_at=received,estimated_at=end,revision=revision,values=data)


def vision_url(kind,symbol,frequency,period):
    if kind not in VISION_PATHS or symbol not in {'BTCUSDT','ETHUSDT'}:
        raise ValueError('unsupported archive identity')
    if kind in ('funding','oi'):
        if frequency!='event':
            raise ValueError('funding and OI use event frequency')
        normalized=datetime.strptime(period,'%Y-%m' if kind=='funding' else '%Y-%m-%d')
        pattern='%Y-%m' if kind=='funding' else '%Y-%m-%d'
        if normalized.strftime(pattern)!=period:
            raise ValueError('noncanonical archive date')
        name='fundingRate' if kind=='funding' else 'metrics'
        suffix=f'{symbol}/{symbol}-{name}-{period}.zip'
    else:
        if frequency not in BAR_SECONDS or datetime.strptime(period,'%Y-%m-%d').strftime('%Y-%m-%d')!=period:
            raise ValueError('noncanonical candle archive')
        suffix=f'{symbol}/{frequency}/{symbol}-{frequency}-{period}.zip'
    return VISION_ROOT+VISION_PATHS[kind]+'/'+suffix


def vision_records(content, *, kind, symbol, frequency, period, received, revision):
    vision_url(kind,symbol,frequency,period)
    with ZipFile(BytesIO(content)) as zip_:
        entries=zip_.infolist()
        if len(entries)!=1 or entries[0].is_dir() or entries[0].file_size>10*1024*1024:
            raise ValueError('invalid archive bounds')
        with zip_.open(entries[0]) as file:
            rows=list(csv.reader(TextIOWrapper(file,encoding='utf-8')))
    if not rows:
        raise ValueError('empty Vision archive')
    key=f"BINANCE:{'SPOT' if kind=='spot' else 'PERP'}:{symbol}"
    if kind=='oi':
        head=rows.pop(0)
        for line in rows:
            row=dict(zip(head,line,strict=True))
            if row['symbol']!=symbol:
                raise ValueError('unexpected OI symbol')
            event=datetime.fromisoformat(row['create_time']).replace(tzinfo=timezone.utc)
            if event.date().isoformat()!=period:
                raise ValueError('OI observation outside archive date')
            yield Record(venue='BINANCE',instrument=key,field='OI',frequency='event',
                         event_time=event,received_at=received,revision=revision,
                         values={'reported_oi':Decimal(row['sum_open_interest']),
                                 'reported_quote_notional':Decimal(row['sum_open_interest_value'])})
    else:
        if not rows[0][0].isdigit():
            rows.pop(0)
        if kind=='funding':
            for row in rows:
                event=timestamp(row[0])
                if event.strftime('%Y-%m')!=period:
                    raise ValueError('funding settlement outside archive month')
                yield Record(venue='BINANCE',instrument=key,field='FUNDING',frequency='event',event_time=event,
                             received_at=received,revision=revision,
                             values={'settlement_rate':Decimal(row[2]),'interval_hours':Decimal(row[1])})
        else:
            field={'spot':'TRADE','perp':'TRADE','mark':'MARK','index':'INDEX'}[kind]
            for row in native_bars(rows,instrument=key,source='BINANCE',field=field,frequency=frequency,
                                   received=received,revision=revision):
                if (row.event_time-timedelta(seconds=BAR_SECONDS[frequency])).date().isoformat()!=period:
                    raise ValueError('candle outside archive date')
                yield row


def okx_records(content, *, kind, symbol, frequency, received, revision):
    import json
    from ..quant.micro.okx import historical_funding, identity, milliseconds

    key=identity(symbol)
    payload=json.loads(content)
    rows=payload.get('data')
    if payload.get('code')!='0' or not isinstance(rows,list):
        raise ValueError('invalid public OKX market page')
    if kind in ('trade','mark','index'):
        if kind!='trade' and ':PERP:' not in key:
            raise ValueError('series requires perpetual identity')
        yield from native_bars(rows,instrument=key,source='OKX',field=kind.upper(),frequency=frequency,
                              received=received,revision=revision)
        return
    if frequency!='event':
        raise ValueError('provider event requires event frequency')
    for row in rows:
        if kind=='funding':
            item=historical_funding(symbol,row,received)
            yield Record(venue='OKX',instrument=key,field='FUNDING',frequency='event',event_time=item['settled_at'],
                         received_at=received,revision=revision,
                         values={'settlement_rate':item['actual_rate'],'predicted_rate':item['predicted_rate']})
        elif kind=='oi':
            if row.get('instType')!='SWAP' or row.get('instId')!=symbol or ':PERP:' not in key:
                raise ValueError('foreign OI record')
            values={'contracts':Decimal(row['oi']),'base_units':Decimal(row['oiCcy']),
                    'usd_notional':Decimal(row['oiUsd'])}
            if any(not value.is_finite() or value<0 for value in values.values()):
                raise ValueError('invalid OI values')
            yield Record(venue='OKX',instrument=key,field='OI',frequency='event',event_time=milliseconds(row['ts']),
                         received_at=received,revision=revision,values=values)
        else:
            raise ValueError('unknown OKX series')
