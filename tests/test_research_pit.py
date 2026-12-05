from datetime import datetime, timedelta, timezone
from decimal import Decimal
from hashlib import sha256
from io import BytesIO
import json
from zipfile import ZipFile

import pytest

from dorothy.research.native import native_bars, okx_records, vision_records
from dorothy.research.point_in_time import Record, aggregate_minutes, as_of, read_snapshot, readiness, snapshot
from dorothy.research.regime import RegimeSettings, research_state

START=datetime(2025,1,1,tzinfo=timezone.utc)
MINUTE=timedelta(minutes=1)
KEY='BINANCE:SPOT:BTCUSDT'


def bar(i,close=3,*,revision='1',late=0,verified=True):
    end=START+(i+1)*MINUTE
    known=end+late*MINUTE
    return Record(venue='BINANCE',instrument=KEY,field='TRADE',frequency='1m',event_time=end,
                  received_at=known,known_at=known if verified else None,estimated_at=end,
                  availability_proof='fixture' if verified else None,revision=revision,
                  values={'open':Decimal(close),'high':Decimal(close),'low':Decimal(close),'close':Decimal(close),'volume':Decimal(1)})


def test_asof_future_revision_no_same_time_ambiguity():
    first=bar(0,3)
    revised=bar(0,4,revision='2',late=3)
    assert as_of([revised,first],START+2*MINUTE)==[first]
    assert as_of([first,revised],START+5*MINUTE)==[revised]
    assert as_of([bar(0,verified=False)],START+2*MINUTE)==[]
    with pytest.raises(ValueError,match='ambiguous'):
        as_of([first,bar(0,revision='other')],START+2*MINUTE)
    with pytest.raises(ValueError,match='duplicate'):
        as_of([first,first],START+2*MINUTE)


def test_aggregate_only_full_and_visible_windows():
    rows=[bar(i) for i in range(5)]
    complete=aggregate_minutes(rows,'5m',decision=START+5*MINUTE)
    assert complete[0]['status']=='COMPLETE' and complete[0]['volume']==Decimal(5)
    missing=aggregate_minutes(rows,'5m',decision=START+4*MINUTE)
    assert missing[0]['status']=='PARTIAL' and missing[0]['missing']==1
    assert 'close' not in missing[0]


def test_regime_walk_forward_ignores_future_and_respects_warmup():
    rows=[bar(i,i+3) for i in range(8)]
    p=RegimeSettings(fast=2,slow=4,volatility_window=3)
    stamp=START+6*MINUTE
    assert research_state(rows,stamp,settings=p)==research_state(rows[:6],stamp,settings=p)
    assert research_state(rows,stamp,settings=p)['trend']=='UP'
    assert research_state([bar(0,verified=False)],stamp,settings=p)['quality']=='NO_VISIBLE_DATA'
    assert research_state(rows,START+20*MINUTE,settings=p)['quality']=='STALE'
    assert research_state(rows[:4]+rows[5:],stamp,settings=p)['quality']=='WARMUP_OR_GAP'


def test_snapshot_idempotency_checks_provenance_and_point_of_use(settings):
    data=b'synthetic fixture, no real financial data'
    fields={'raw':data,'sha':sha256(data).hexdigest(),'source':'https://example.test/fixture',
            'license_ref':'https://example.test/terms','code_sha':'1'*40}
    report=snapshot(settings,[bar(0),bar(1)],**fields)
    assert report==snapshot(settings,[bar(1),bar(0)],**fields)
    assert read_snapshot(settings,report['id'])[1]==[bar(0),bar(1)]
    data_state=[r for r in readiness(settings) if r['instrument']==KEY and r['frequency']=='1m'][0]
    assert data_state['sample_rows']==2 and data_state['status']=='PARTIAL'
    with pytest.raises(ValueError,match='SHA256'):
        snapshot(settings,[bar(0)],**(fields|{'raw':b'tampered'}))


def test_venue_price_streams_and_okx_funding_not_interchangeable():
    received=START+2*MINUTE
    epoch=str(int(START.timestamp()*1000))
    okx=[[epoch,'3','4','2','3','0']]
    assert list(native_bars(okx,instrument='OKX:PERP:BTC-USDT-SWAP',source='OKX',field='MARK',
                           frequency='1m',received=received,revision='v1'))==[]
    rows=json.dumps({'code':'0','data':[[epoch,'3','4','2','3','1']]}).encode()
    mark,=okx_records(rows,kind='mark',symbol='BTC-USDT-SWAP',frequency='1m',received=received,revision='v1')
    index,=okx_records(rows,kind='index',symbol='BTC-USDT-SWAP',frequency='1m',received=received,revision='v1')
    assert mark.identity!=index.identity and 'volume' not in mark.values
    payload=json.dumps({'code':'0','data':[{'instType':'SWAP','instId':'BTC-USDT-SWAP',
                       'fundingTime':epoch,'realizedRate':'','fundingRate':'0.001'}]}).encode()
    item,=okx_records(payload,kind='funding',symbol='BTC-USDT-SWAP',frequency='event',received=received,revision='v1')
    assert item.values=={'settlement_rate':None,'predicted_rate':Decimal('0.001')} and item.known_at is None


def test_vision_micros_and_wrong_partition():
    material=BytesIO()
    begin=int(START.timestamp()*1000000)
    with ZipFile(material,'w') as package:
        package.writestr('fixture.csv',f'{begin},3,4,2,3,1,0\n')
    args=dict(kind='spot',symbol='BTCUSDT',frequency='1m',received=START+2*MINUTE,revision='v')
    point,=vision_records(material.getvalue(),**args,period='2025-01-01')
    assert point.event_time==START+MINUTE and point.known_at is None
    with pytest.raises(ValueError,match='outside'):
        list(vision_records(material.getvalue(),**args,period='2025-01-02'))
