from datetime import datetime, date
import io
import json
import lzma
import sqlite3
import struct
import zipfile
import pytest
from fastapi.testclient import TestClient
from dorothy.core import lock, job, digest, UTC
from dorothy.models import Candle
from dorothy.storage import write_candles, query, audit, bronze
from dorothy.collectors import binance_rows, decode_duka, Blocked, fred_series, Fetcher
from dorothy.backup import create, verify, restore_copy
from dorothy.api import create_app

@pytest.mark.parametrize('field,value',[('high',99),('low',106),('volume',-1),('open',float('nan')),('close',float('inf')),('open_time_utc',datetime(2024,1,1))])
def test_reject_invalid(candle,field,value):
    candle[field]=value
    with pytest.raises(ValueError): Candle.model_validate(candle)

def test_storage_idempotency_and_query(settings,candle):
    write_candles(settings,[candle]); write_candles(settings,[candle])
    rows=query(settings)
    assert len(rows)==1 and rows[0]['close']==105
    assert rows[0]['open_time_utc'].utcoffset().total_seconds()==0
    assert audit(settings)['issues'][0]['error']=='missing_bars'

def test_conflicting_duplicates(settings,candle):
    with pytest.raises(ValueError): write_candles(settings,[candle,candle])

def test_writer_lock(settings):
    with lock(settings):
        with pytest.raises(RuntimeError):
            with lock(settings): pass

def test_failed_job(settings):
    with pytest.raises(ValueError):
        with job(settings,'test'): raise ValueError('secret_url')
    with settings.db() as db: row=db.execute('SELECT * FROM jobs').fetchone()
    assert row['status']=='FAILED' and row['detail']=='ValueError'

def test_bronze_immutable(settings):
    sha=bronze(settings,'binance',b'fixture','test')
    assert sha==bronze(settings,'binance',b'fixture','test')
    path=settings.storage/'bronze/binance'/f'{sha}.raw'
    path.write_bytes(b'corrupt')
    with pytest.raises(ValueError): bronze(settings,'binance',b'fixture','test')

@pytest.mark.parametrize('stamp',[1704067200000,1704067200000000])
def test_binance_timestamp_units(stamp):
    rows=binance_rows([[stamp,100,110,90,105,2,stamp+3599999]],'1h','fixture')
    assert rows[0]['open_time_utc']==datetime(2024,1,1,tzinfo=UTC)

def test_duka_decoder():
    data=lzma.compress(struct.pack('>5if',3600,2000000,2001000,1999000,2002000,3))
    row=decode_duka(data,date(2024,1,1),1000,'fixture','bid')[0]
    assert row['open']==2000 and row['volume'] is None and row['quote_type']=='bid'
    with pytest.raises(ValueError): decode_duka(lzma.compress(b'x'),date(2024,1,1),1000,'fixture','bid')

def test_backup_restore_and_tamper(settings,candle,tmp_path):
    write_candles(settings,[candle]); bronze(settings,'binance',b'fixture','test')
    result=create(settings); assert verify(result['path'])['status']=='VERIFIED'
    target=tmp_path/'restored'; restore_copy(result['path'],target)
    with pytest.raises(ValueError): restore_copy(result['path'],target)
    (target/'config/system.toml').write_text('tampered')
    with pytest.raises(ValueError): verify(target)

@pytest.fixture
def client(settings): return TestClient(create_app(settings))

def auth(s): return {'Authorization':'Bearer '+s.secret('DOROTHY_API_TOKEN')}

def test_api_auth(settings,client):
    assert client.get('/health').status_code==200
    for path in ('/system/status','/system/resources','/data/sources','/data/assets','/data/coverage','/data/quality','/market/ohlcv','/market/latest','/jobs/status','/jobs/history','/openapi.json'):
        assert client.get(path).status_code==401
        assert client.get(path,headers=auth(settings)).status_code==200

def test_api_query(settings,client,candle):
    write_candles(settings,[candle])
    headers=auth(settings)
    assert len(client.get('/market/ohlcv',headers=headers).json()['data'])==1
    assert client.get('/market/ohlcv?limit=1001',headers=headers).status_code==422
    assert client.get('/market/ohlcv?start=2024-01-01&end=2026-01-01',headers=headers).status_code==422
    assert client.get('/market/ohlcv?interval=bad',headers=headers).status_code==422
    assert client.get('/market/ohlcv?start=wrong',headers=headers).json()['ok'] is False

def test_rate_limit(settings,client):
    settings.system['api_requests_per_minute']=1
    assert client.get('/data/assets',headers=auth(settings)).status_code==200
    assert client.get('/data/assets',headers=auth(settings)).status_code==429

def test_fred_missing_key(settings):
    with pytest.raises(Blocked): fred_series(settings,None,'CPIAUCSL',date(2024,1,1),date(2024,2,1))

def test_query_limits(settings):
    with pytest.raises(ValueError): query(settings,limit=1001)

def test_download_retry(settings,monkeypatch):
    import httpx
    monkeypatch.setattr('dorothy.collectors.time.sleep',lambda _:None)
    f=Fetcher(settings,'binance'); f.client.close()
    count=[]
    def handle(request):
        count.append(request)
        return httpx.Response(500 if len(count)<3 else 200,content=b'fixture')
    f.client=httpx.Client(transport=httpx.MockTransport(handle))
    assert f.get('https://example.invalid')==b'fixture' and len(count)==3
    f.close()

def test_partial_write_keeps_old(settings,candle,monkeypatch):
    write_candles(settings,[candle])
    monkeypatch.setattr('dorothy.storage.os.replace',lambda *_:(_ for _ in ()).throw(OSError('power_loss')))
    candle['close']=106
    with pytest.raises(OSError): write_candles(settings,[candle])
    assert query(settings)[0]['close']==105

def test_sqlite_rollback(settings):
    with pytest.raises(ValueError):
        with settings.db() as db:
            db.execute("INSERT INTO state VALUES ('rollback-test','value')")
            raise ValueError('interrupt')
    with settings.db() as db: assert db.execute("SELECT * FROM state WHERE key='rollback-test'").fetchone() is None

def test_corrupt_partition_can_repair(settings,candle):
    write_candles(settings,[candle])
    path=next((settings.storage/'silver').rglob('*.parquet')); path.write_bytes(b'corrupt')
    assert audit(settings)['issues'][0]['error']=='checksum_or_missing'
    write_candles(settings,[candle])
    assert query(settings)[0]['close']==105

def test_backup_independent_of_source_edit(settings):
    result=create(settings)
    (settings.home/'config/system.toml').write_text('changed')
    assert verify(result['path'])['status']=='VERIFIED'

def test_duka_permission_gate(settings):
    from dorothy.pipeline import sync
    with pytest.raises(Blocked): sync(settings,'dukascopy',date(2024,1,1),date(2024,1,1))

def test_fred_vintages_preserved(settings,monkeypatch):
    settings.secrets['FRED_API_KEY']='fixture_not_a_real_key'
    class Fixture:
        def get(self,url,params):
            assert params['realtime_start']=='2024-01-01'
            assert params['realtime_end']=='9999-12-31'
            return json.dumps({'count':2,'observations':[{'date':'2024-01-01','realtime_start':'2024-02-01','realtime_end':'2024-03-01','value':'1.0'},{'date':'2024-01-01','realtime_start':'2024-03-02','realtime_end':'9999-12-31','value':'1.1'}]}).encode()
    rows=fred_series(settings,Fixture(),'CPIAUCSL',date(2024,1,1),date(2024,1,31))
    assert len(rows)==2 and rows[0]['value']!=rows[1]['value']
    assert rows[0]['release_time_utc'] is None
    assert 'fixture_not_a_real_key' not in next((settings.storage/'bronze').rglob('*.json')).read_text()

def test_archive_not_yet_published_falls_back(settings,monkeypatch):
    from dorothy.collectors import NoData,binance_day
    payload=json.dumps([[1704067200000,100,110,90,105,2,1704070799999]]).encode()
    class Source:
        def get(self,url,params=None):
            if url.endswith('.zip'): raise NoData('not_published')
            return payload
    rows=binance_day(settings,Source(),date(2024,1,1),'1h')
    assert len(rows)==1 and rows[0]['close']==105

def test_monthly_gap_keeps_valid_days(settings,monkeypatch,candle):
    from dorothy.pipeline import backfill_monthly
    candle['interval']='1d'
    from datetime import timedelta
    candle['close_time_utc']=candle['open_time_utc']+timedelta(days=1)-timedelta(microseconds=1)
    monkeypatch.setattr('dorothy.pipeline.binance_day',lambda *_args,**_kwargs:[candle])
    result=backfill_monthly(settings,date(2024,1,1),date(2024,1,2),'1d')
    assert result[0]['status']=='PARTIAL_SOURCE_GAP'
    with settings.db() as db:
        assert db.execute("SELECT value FROM state WHERE key='completed:binance:1d:2024-01-01'").fetchone()
        assert db.execute("SELECT value FROM state WHERE key='completed:binance:1d:2024-01-02'").fetchone() is None

def test_reprocess_no_sample_never_network(settings):
    from dorothy.pipeline import reprocess_duka
    with pytest.raises(Blocked): reprocess_duka(settings,date(2024,1,1),'1d')

def test_backup_retention_is_explicit(settings):
    from dorothy.backup import prune
    settings.config['storage']['backup_keep']=1
    create(settings); create(settings)
    preview=prune(settings)
    assert preview['dry_run'] and len(preview['paths'])==1
    assert len(list(settings.backups.iterdir()))==2
    assert prune(settings,confirm_delete=True)['dry_run'] is False
    assert len(list(settings.backups.iterdir()))==1

def test_fred_vintage_range_limit(settings):
    from datetime import timedelta
    from dorothy.core import UTC
    settings.secrets['FRED_API_KEY']='fixture_not_a_real_key'
    start=datetime.now(UTC).date()-timedelta(days=2000)
    with pytest.raises(ValueError,match='2000'):
        fred_series(settings,None,'DGS10',start,date.today())

def test_fred_pagination_keeps_revisions(settings):
    settings.secrets['FRED_API_KEY']='fixture_not_a_real_key'
    offsets=[]
    class Fixture:
        def get(self,url,params):
            offsets.append(params['offset'])
            return json.dumps({'count':2,'observations':[{'date':'2024-01-01','realtime_start':'2024-02-01' if params['offset']==0 else '2024-03-01','realtime_end':'2024-02-29' if params['offset']==0 else '9999-12-31','value':'1.0' if params['offset']==0 else '1.1'}]}).encode()
    rows=fred_series(settings,Fixture(),'CPIAUCSL',date(2024,1,1),date(2024,1,31))
    assert offsets==[0,1] and len(rows)==2
    assert rows[0]['value']==1.0 and rows[1]['value']==1.1
