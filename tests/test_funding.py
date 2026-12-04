import csv
from datetime import date, datetime, timedelta
import io
import json
import zipfile

import httpx
import pytest

from dorothy.collectors import Blocked, Fetcher, NoData
from dorothy.core import UTC, digest
from dorothy.funding import (archive_oi, api_rows, collect, folder, INSTRUMENT, midnight, publish,
                             read_partition, validate)

DAY = date(2024, 1, 2)


def archive_payload(name, header, rows):
    target, source = io.BytesIO(), io.StringIO()
    writer = csv.writer(source)
    writer.writerow(header)
    writer.writerows(rows)
    with zipfile.ZipFile(target, 'w') as archive:
        archive.writestr(name + '.csv', source.getvalue())
    return target.getvalue()


def oi_payload(day, count=288):
    rows = [((midnight(day) + timedelta(minutes=5 * i)).strftime('%F %T'), 'BTCUSDT', '42', '2100')
            for i in range(count)]
    return archive_payload(f'BTCUSDT-metrics-{day}', ('create_time', 'symbol', 'sum_open_interest',
                           'sum_open_interest_value'), reversed(rows))


class FakeArchive:
    def __init__(self, files):
        self.files = files
        self.calls = []

    def get(self, url, params=None):
        self.calls.append(url)
        filename = url.rsplit('/', 1)[-1]
        try:
            data = self.files[filename.removesuffix('.CHECKSUM')]
        except KeyError:
            raise NoData('missing') from None
        return (digest(data) + '  ' + filename).encode() if filename.endswith('.CHECKSUM') else data

    def close(self):
        pass


def test_history_archives_validate_skip_and_keep_types(settings, monkeypatch):
    funding = archive_payload('BTCUSDT-fundingRate-2024-01',
                              ('calc_time', 'funding_interval_hours', 'last_funding_rate'),
                              [(int(midnight(DAY).timestamp() * 1000), 8, -0.0001)])
    source = FakeArchive({f'BTCUSDT-metrics-{DAY}.zip': oi_payload(DAY),
                          'BTCUSDT-fundingRate-2024-01.zip': funding})
    monkeypatch.setattr('dorothy.funding.Fetcher', lambda *_: source)
    result = collect(settings, DAY, DAY, 'backfill')
    assert [r['rows'] for r in result] == [288, 1]
    assert [r['status'] for r in collect(settings, DAY, DAY, 'backfill')] == ['SKIPPED', 'SKIPPED']
    assert len(source.calls) == 4
    _, frame = read_partition(folder(settings, 'oi_archive', DAY))
    assert frame['instrument_id'].unique().to_list() == [INSTRUMENT]
    assert frame['event_time_utc'].is_sorted()
    assert frame['open_interest_btc'].to_list() == [42.] * 288
    assert frame['open_interest_value_usdt'][0] == 2100
    assert frame['time_semantics'][0] == 'provider_label_unverified'
    _, frame = read_partition(folder(settings, 'funding', DAY))
    assert frame['funding_rate_fraction'][0] == pytest.approx(-0.0001)
    assert validate(settings, DAY, DAY, 'funding')['status'] == 'PASS'
    assert validate(settings, DAY, DAY, 'oi_archive')['status'] == 'WARNING'


def test_archive_partial_missing_and_recovery(settings, monkeypatch):
    name = f'BTCUSDT-metrics-{DAY}.zip'
    source = FakeArchive({name: oi_payload(DAY, 2)})
    monkeypatch.setattr('dorothy.funding.Fetcher', lambda *_: source)
    first, funding = collect(settings, DAY, DAY, 'backfill')
    assert not first['archive_complete']
    assert funding['status'] == 'NO_DATA_REVIEW'
    source.files[name] = oi_payload(DAY)
    assert collect(settings, DAY, DAY, 'backfill')[0]['archive_complete']
    assert len(list(folder(settings, 'oi_archive', DAY).glob('*.parquet'))) == 2


def test_vision_checksum_rejects_archive_before_raw_or_silver(settings):
    source = FakeArchive({f'BTCUSDT-metrics-{DAY}.zip': oi_payload(DAY)})
    original = source.get
    source.get = lambda url: b'0' * 64 if url.endswith('CHECKSUM') else original(url)
    with pytest.raises(ValueError, match='SHA256'):
        archive_oi(settings, source, DAY)
    assert not list(settings.storage.glob('**/*.raw'))


def test_atomic_pointer_leaves_previous_version_after_interruption(settings, monkeypatch):
    from dorothy.funding import atomic_bytes
    name = f'BTCUSDT-metrics-{DAY}.zip'
    source = FakeArchive({name: oi_payload(DAY, 2)})
    publish(settings, 'oi_archive', DAY, archive_oi(settings, source, DAY), archived=True)
    source.files[name] = oi_payload(DAY, 3)
    replacement = archive_oi(settings, source, DAY)

    def interrupted(path, payload):
        if path.name == 'current.json':
            raise OSError('publication interrupted')
        atomic_bytes(path, payload)

    with monkeypatch.context() as patch:
        patch.setattr('dorothy.funding.atomic_bytes', interrupted)
        with pytest.raises(OSError):
            publish(settings, 'oi_archive', DAY, replacement, archived=True)
    assert read_partition(folder(settings, 'oi_archive', DAY))[1].height == 2
    assert publish(settings, 'oi_archive', DAY, replacement, archived=True)['rows'] == 3


def test_rest_funding_idempotency_and_source_precedence(settings):
    timestamp = int(midnight(DAY).timestamp() * 1000)
    data = [{'symbol': 'BTCUSDT', 'fundingTime': timestamp, 'fundingRate': '0.001', 'markPrice': '100'}]

    class Source:
        def get(self, url, params):
            assert url.endswith('/fapi/v1/fundingRate') and params['limit'] == 1000
            return json.dumps(data).encode()

    rows = api_rows(settings, Source(), 'funding', DAY, datetime.now(UTC))
    assert publish(settings, 'funding', DAY, rows)['rows'] == 1
    monthly = [rows[0] | dict(source_channel='vision_monthly_funding', funding_interval_hours=8)]
    assert publish(settings, 'funding', DAY, monthly, archived=True)['archive_complete']
    assert publish(settings, 'funding', DAY, rows)['status'] == 'UNCHANGED'
    data[0]['symbol'] = 'ETHUSDT'
    with pytest.raises(ValueError, match='标的'):
        api_rows(settings, Source(), 'funding', DAY, datetime.now(UTC))


def test_rest_oi_distinguishes_current_snapshot_and_5min_history(settings):
    stamp = int(midnight(DAY).timestamp() * 1000)

    class Source:
        def get(self, url, params):
            if url.endswith('openInterestHist'):
                assert params['period'] == '5m'
                payload = [{'symbol': 'BTCUSDT', 'timestamp': stamp, 'sumOpenInterest': '20',
                            'sumOpenInterestValue': '1000'}]
            else:
                assert params == {'symbol': 'BTCUSDT'}
                payload = {'symbol': 'BTCUSDT', 'time': stamp, 'openInterest': '22'}
            return json.dumps(payload).encode()

    snap, = api_rows(settings, Source(), 'oi_snapshot', DAY, midnight(DAY + timedelta(days=1)))
    hist, = api_rows(settings, Source(), 'oi_history', DAY, midnight(DAY + timedelta(days=1)))
    assert snap['open_interest_btc'] == 22 and 'open_interest_value_usdt' not in snap
    assert hist['open_interest_btc'] == 20 and hist['open_interest_value_usdt'] == 1000


@pytest.mark.parametrize('code', [418, 429, 451])
def test_market_restrictions_stop_or_persist_retry_after(settings, code):
    fetcher = Fetcher(settings, 'binance_futures')
    fetcher.client.close()
    calls = []

    def receive(request):
        calls.append(request)
        return httpx.Response(code, headers={'Retry-After': '300'})

    fetcher.client = httpx.Client(transport=httpx.MockTransport(receive), trust_env=False)
    try:
        with pytest.raises(Blocked):
            fetcher.get('https://example.invalid')
        if code in (418, 429):
            with pytest.raises(Blocked, match='Retry-After'):
                fetcher.get('https://example.invalid')
        assert len(calls) == 1
    finally:
        fetcher.close()


@pytest.mark.parametrize('amount', ['42', '43'])
def test_vision_repeated_labels_require_equal_normalized_oi(settings, amount):
    basename = f'BTCUSDT-metrics-{DAY}'
    label = midnight(DAY).strftime('%F %T')
    header = ('create_time', 'symbol', 'sum_open_interest', 'sum_open_interest_value')
    archive = archive_payload(basename, header, [(label, 'BTCUSDT', '42', '2100'),
                                                 (label, 'BTCUSDT', amount, '2100')])
    source = FakeArchive({basename + '.zip': archive})
    if amount == '42':
        assert len(archive_oi(settings, source, DAY)) == 1
    else:
        with pytest.raises(ValueError, match='标签存在冲突'):
            archive_oi(settings, source, DAY)
