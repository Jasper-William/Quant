from datetime import date, datetime, timedelta

from fastapi.testclient import TestClient
import pytest

from dorothy import __version__
from dorothy.api import create_app
from dorothy.core import UTC, digest
from dorothy.factors.datasets import overlaps, seed
from dorothy.funding import folder, publish, query_versions, row, validate
from dorothy.scheduler import Supervisor
from dorothy.storage import bronze, recover, recovery_status, write_candles
from test_funding import FakeArchive, oi_payload

DAY = date(2024, 1, 2)


def funding_revision(settings, value, hour):
    raw = bronze(settings, 'binance_futures', str(value).encode(), 'synthetic')
    event = datetime(2024, 1, 2, 8, tzinfo=UTC)
    receipt = event + timedelta(hours=hour)
    item = row('funding','public_rest', event, raw, funding_rate_fraction=value)
    item.update(ingested_at=receipt.isoformat(), observed_available_at_utc=receipt, available_at_utc=receipt)
    return item


def test_futures_revision_requires_receipt_and_keeps_first_value(settings):
    first, revision = funding_revision(settings, .01, 1), funding_revision(settings, .02, 3)
    publish(settings, 'funding', DAY, [first])
    publish(settings, 'funding', DAY, [revision])
    before = first['available_at_utc'] - timedelta(microseconds=1)
    assert query_versions(settings,'funding',DAY,DAY,before) == []
    assert query_versions(settings,'funding',DAY,DAY,first['available_at_utc'])[0]['funding_rate_fraction'] == .01
    assert query_versions(settings,'funding',DAY,DAY,revision['available_at_utc'])[0]['funding_rate_fraction'] == .02


def test_partial_archive_never_masks_corruption_or_missing_days(settings):
    from dorothy.funding import archive_oi
    fake = FakeArchive({f'BTCUSDT-metrics-{DAY}.zip':oi_payload(DAY, 3)})
    publish(settings,'oi_archive',DAY,archive_oi(settings,fake,DAY),archived=True)
    valid = validate(settings,DAY,DAY+timedelta(days=1),'oi_archive')
    assert valid['status'] == 'PARTIAL'
    assert valid['coverage']['oi_archive']['missing_dates'] == ['2024-01-03']
    assert query_versions(settings,'oi_archive',DAY,DAY,datetime.now(UTC)) == []
    path, = folder(settings,'oi_archive',DAY).glob('*.parquet')
    path.write_bytes(b'corrupt fixture')
    assert validate(settings)['status'] == 'FAIL'


def test_journal_recovers_database_after_file_was_published(settings,candle,monkeypatch):
    from dorothy import storage
    original = storage.finalize_partition
    with monkeypatch.context() as patch:
        patch.setattr(storage,'finalize_partition',lambda *_: (_ for _ in ()).throw(RuntimeError('interruption')))
        with pytest.raises(RuntimeError,match='interruption'):
            write_candles(settings,[candle])
    assert recovery_status(settings)
    assert recover(settings)[0]['status'] == 'RECOVERED'
    assert not recovery_status(settings)
    assert recover(settings) == []
    assert original is storage.finalize_partition


def test_archive_catalog_ignores_missing_sidecars(settings):
    from dorothy.archive_catalog import discover

    class Fixture:
        def get(self, url, params):
            assert 'fapi' not in url
            label = 'metrics-2024-01-02' if '/metrics/' in params['prefix'] else 'fundingRate-2024-01'
            prefix = params['prefix']
            matched, absent = prefix + 'BTCUSDT-' + label + '.zip', prefix + 'unused.zip'
            return ('<ListBucketResult>' + ''.join(f'<Contents><Key>{key}</Key></Contents>'
                    for key in (matched, matched+'.CHECKSUM', absent)) + '</ListBucketResult>').encode()

    outcome = discover(settings,fetcher=Fixture())
    assert outcome['oi_archive']['matched_periods'] == ['2024-01-02']
    assert outcome['funding']['packages'] == 1


def test_supervisor_heartbeat_moves_during_worker_and_times_out(settings,monkeypatch):
    clocks = iter((10.,11.,50.))
    monkeypatch.setattr('dorothy.scheduler.time.monotonic',lambda:next(clocks))
    process = type('FakeProcess', (), {'poll':lambda _:None, 'kill':lambda self:setattr(self,'killed',True),
                                       'wait':lambda self,timeout:0})()
    supervisor = Supervisor(settings)
    supervisor.active = ('market',process,40.,'fixture')
    monkeypatch.setattr(supervisor,'start_due',lambda _:None)
    supervisor.step()
    supervisor.step()
    with settings.read_db() as db:
        assert db.execute("SELECT value FROM state WHERE key='scheduler_heartbeat'").fetchone()
        assert 'RUNNING' in db.execute("SELECT value FROM state WHERE key='scheduler_task'").fetchone()[0]
    supervisor.step()
    assert process.killed
    with settings.read_db() as db:
        assert 'TIMEOUT' in db.execute("SELECT value FROM state WHERE key='scheduler_task'").fetchone()[0]


def test_dataset_overlap_includes_other_frequency_and_uses_half_open():
    history = seed()
    item = history[2] | dict(frequency='1m')
    assert len(overlaps(item,history)) >= 2
    assert not overlaps(item | dict(start='2026-12-03T00:00:00+00:00',end='2026-12-04T00:00:00+00:00'),history)


def test_api_versions_paging_auth_and_futures_ranges(settings):
    client = TestClient(create_app(settings))
    headers = {'Authorization':'Bearer '+settings.secret('DOROTHY_API_TOKEN')}
    assert client.get('/health').json()['data']['version'] == __version__
    path = '/data/futures/funding'
    assert client.get(path).status_code == 401
    assert client.get(path,headers=headers,params={'limit':1001}).status_code == 422
    assert client.get(path,headers=headers,params={'start':'2020-01-01','end':'2025-01-01'}).status_code == 422
    assert client.get(path,headers=headers).json()['meta']['status'] == 'NO_DATA'
    assert client.get('/research/factors?limit=1',headers=headers).json()['meta']['has_more']
    assert len(client.get('/data/macro/series',headers=headers).json()['data']) == 6
