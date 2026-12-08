import asyncio
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from time import monotonic

import pytest

from dorothy.quant.micro.network import Network
from dorothy.quant.micro.okx import Observation
from dorothy.research.microstructure.capture_policy import (GIB, MANIFEST_MAX_BYTES, MAX_READER_BATCHES,
                                                             ORDINARY_SESSION, STAGE2_PRODUCTS,
                                                             STAGE2_SESSION, StorageSafetyStop)
from dorothy.research.microstructure.capture_session import inspect_session, run_capture, seal, verified
from dorothy.research.microstructure.cli import dispatch
from dorothy.research.microstructure.feed import BUSINESS, FORMAL_CHANNELS, PUBLIC, CaptureSettings, capture
from dorothy.research.microstructure.formal import public_preflight
from dorothy.research.microstructure.export_inventory import INVENTORY_NAME, seal_inventory, verify_inventory
from dorothy.research.microstructure.formal_audit import audit_capture, interval_coverage
from dorothy.research.microstructure.sealed_export import (EXPORT_INVENTORY, ORIGINAL_LEDGER, ORIGINAL_MANIFEST,
                                                           export_sealed_capture, parse_ledger, sha256_file)
from dorothy.research.microstructure.store import (CAPTURE_BATCH_FILES, CaptureBudget,
                                                    Stage2CaptureBudget, canonical, checksum)

from test_v51_microstructure import SYM, T, instrument, storage, trade
from test_v511_book import Socket, ack


@pytest.fixture
def swaps(storage):
    store, btc = storage
    eth_symbol = 'ETH-USDT-SWAP'
    product = instrument(eth_symbol) | {'ctValCcy':'ETH'}
    raw = canonical({'data':[product]})
    eth = store.save_rule(eth_symbol, Observation('https://www.okx.com/api/v5/public/instruments',
        datetime.fromtimestamp((T-1000)/1000,timezone.utc),checksum(raw),(product,),raw))
    return store, {SYM:btc,eth_symbol:eth}


def test_stage2_accepts_one_fixed_7200_second_session_and_preserves_ordinary_caps(swaps, monkeypatch):
    store, rules = swaps
    calls = []

    async def collect(_write, **options):
        calls.append(options)
        assert options['storage_guard']() is None and not options['should_stop']()
        return {'frames':0}

    for seconds, limits in ((1801, ORDINARY_SESSION), (7200, ORDINARY_SESSION), (7201, STAGE2_SESSION)):
        with pytest.raises(ValueError):
            run_capture(store,rules=rules,errors={},network=Network(),seconds=seconds,
                        products=STAGE2_PRODUCTS,channels=('trades-all','books'),limits=limits)
    monkeypatch.setattr('dorothy.research.microstructure.store.shutil.disk_usage',
                        lambda _: SimpleNamespace(free=35*GIB))
    clock = iter((T,T+7_200_000))
    with store.writer():
        result = run_capture(store,rules=rules,errors={},network=Network(),seconds=7200,
                    products=STAGE2_PRODUCTS,channels=('trades-all','books'),limits=STAGE2_SESSION,
                    capture_run=collect,clock=lambda:next(clock))
    plan = inspect_session(store,result['session_id'])['plan']
    assert plan['deadline_ms']-plan['start_ms']==7_200_000
    assert plan['segments']==60 and len(calls)==1 and calls[0]['continuous']
    assert calls[0]['utc_deadline_ms']==T+7_200_000
    assert plan['data_classification']==['PIPELINE_TEST','WARMUP_DATA']
    assert len(list(store.folder('sessions').glob('*.start.json')))==1
    assert plan['resource']['storage_max_bytes']==10_000_000_000
    assert plan['resource']['free_space_min_bytes']==15*GIB
    assert plan['resource']['max_files']==330_000
    assert plan['resource']['max_reader_batches']==120_000
    assert plan['resource']['seal_reserve_files']==63
    assert result['status']=='BLOCKED' and result['reason']=='NO_PUBLIC_FRAMES'


def test_stage2_feed_accepts_7200_without_relaxing_default_feed():
    async def unused_connector(_):
        raise AssertionError('must stop before the connector starts')

    async def check():
        sample = {'continuous':True,'seconds':7200,'receipt_id':'timing-fixture'}
        with pytest.raises(ValueError):
            await capture(None,**sample)
        with pytest.raises(ValueError,match='storage guard'):
            await capture(None,**sample,limits=STAGE2_SESSION)
        result = await capture(None,**sample,limits=STAGE2_SESSION,utc_deadline_ms=T+7_200_000,
            clock=lambda:T,storage_guard=lambda:None,should_stop=lambda:True,connector=unused_connector)
        assert result['user_stopped']
    asyncio.run(check())


def test_formal_capture_separately_subscribes_and_records_both_trade_channels(swaps, monkeypatch, tmp_path):
    store, rules = swaps
    monkeypatch.setattr('dorothy.research.microstructure.store.shutil.disk_usage',
                        lambda _: SimpleNamespace(free=50*GIB))
    attempts = set()
    expected = {(symbol, channel) for symbol in STAGE2_PRODUCTS for channel in FORMAL_CHANNELS}
    started = monotonic()

    def clock():
        return T + int((monotonic() - started) * 1000)

    @asynccontextmanager
    async def connect(url):
        def messages(args):
            for arg in args:
                channel = arg['channel']
                assert url == (BUSINESS if channel == 'trades-all' else PUBLIC)
                attempts.add((arg['instId'], channel))
            return [*ack(args), *(trade(0, 31, channel=item['channel']).raw for item in args
                                  if item['instId'] == SYM and item['channel'] in ('trades','trades-all'))]
        yield Socket(messages)

    async def stop_after_admitting(consume, **options):
        options['should_stop'] = lambda: monotonic() - started > .5
        return await asyncio.wait_for(capture(consume, **options), 3)

    provenance = {'commit': 'fixture', 'route_identity': 'fixture'}
    with store.writer():
        result = run_capture(store, rules=rules, errors={}, network=Network(), seconds=7200,
            products=STAGE2_PRODUCTS, channels=FORMAL_CHANNELS, limits=STAGE2_SESSION, connector=connect,
            clock=clock, capture_run=stop_after_admitting, provenance=provenance)
    assert attempts == expected
    inspection = inspect_session(store, result['session_id'])
    assert inspection['plan']['provenance'] == provenance
    assert inspection['plan']['data_classification'] == ['FORMAL_RAW_CAPTURE']
    observed = [row for row in store.events() if row['kind'] == 'trade']
    assert {(row['channel'], row['status']) for row in observed} == {
        ('trades','VERIFIED'), ('trades-all','VERIFIED')}
    assert inspection['segment_details'][0]['market_rows'] == {
        f'{SYM}/trades': 1, f'{SYM}/trades-all': 1}
    assert inspection['segment_details'][0]['ingest']['received_frames'] == 16
    audit = tmp_path/'audit'
    audit.mkdir()
    summary = audit_capture(store, result['session_id'], audit, clock_after={'status':'fixture'})
    assert summary['raw_capture_status'] == 'PARTIAL' and summary['integrity_status'] == 'PASS'
    assert summary['quality_status'] == 'BLOCKED'
    inventory = verify_inventory(audit)['body']
    assert len(inventory['coverage']) == 8 and len(inventory['channel_metrics']) == 14
    assert inventory['channel_metrics'][f'{SYM}/trades']['messages'] == 1
    assert (audit/'ALETHEIA_V513_SHA256SUMS').is_file()
    output = tmp_path/'export'
    derived = export_sealed_capture(store.root, audit, audit, output, session_id=result['session_id'])
    assert derived['kind'] == 'DERIVED_EXPORT_MANIFEST' and derived['channel_combinations'] == 14
    assert sha256_file(output/ORIGINAL_MANIFEST) == sha256_file(audit/'SESSION_MANIFEST.json')
    frozen_ledger = audit/'ALETHEIA_V513_SHA256SUMS'
    assert (output/ORIGINAL_LEDGER).read_bytes() == frozen_ledger.read_bytes()
    restored = verify_inventory(output, name=EXPORT_INVENTORY)['body']
    for field in ('coverage', 'channel_metrics', 'integrity', 'files'):
        assert restored[field] == inventory[field]
    for path, digest in parse_ledger((output/'SHA256SUMS').read_bytes()).items():
        assert sha256_file(output/path) == digest
    with pytest.raises(FileExistsError):
        export_sealed_capture(store.root, audit, audit, output, session_id=result['session_id'])
    frozen_ledger.write_bytes(frozen_ledger.read_bytes()+b'0'*64+b'  absent\n')
    with pytest.raises(ValueError, match='ledger does not reconcile'):
        export_sealed_capture(store.root, audit, audit, tmp_path/'invalid', session_id=result['session_id'])
    assert not (tmp_path/'invalid').exists()


def test_formal_preflight_checks_ack_data_and_heartbeat_for_every_subscription():
    class PublicSocket(Socket):
        async def send(self, message):
            if message == 'ping':
                await self.queue.put(b'pong')
            else:
                await super().send(message)

    @asynccontextmanager
    async def connect(_):
        def messages(args):
            return [*ack(args), *(canonical({'arg':arg, 'data':[{'fixture':True}]}) for arg in args)]
        yield PublicSocket(messages)

    result = asyncio.run(public_preflight(connect))
    expected = {(symbol, channel) for symbol in STAGE2_PRODUCTS for channel in FORMAL_CHANNELS}
    assert {pair for endpoint in result for pair in endpoint['acknowledged']} == expected
    assert all(endpoint['data_seen'] == endpoint['acknowledged'] and endpoint['pong_rtt_ms'] >= 0
               for endpoint in result)


def test_formal_quality_prefers_complete_strict_stream_and_keeps_gaps_in_denominator():
    spans = [(0, [15_000], [], 'trades-all'), (0, [20_000], [], 'trades')]
    activity = {(5_000,'trades-all','rejected'), (5_000,'trades','verified')}
    assert interval_coverage(spans, 1, 20_000, 5, activity) == {
        'seconds':5, 'planned':3, 'covered':2, 'strict_trades_all':1, 'missing':1, 'percent':200/3}


def test_large_formal_inventory_seals_without_relaxing_session_manifest(tmp_path):
    files = {'files':[{'path':f'bronze/{index:064x}.jsonl.gz', 'sha256':f'{index:064x}', 'bytes':4096}
                      for index in range(60_000)]}
    assert len(canonical(files)) > MANIFEST_MAX_BYTES
    with pytest.raises(ValueError, match='exceeds the size limit'):
        seal(tmp_path/'session.json', files)
    manifest_hash = seal_inventory(tmp_path, files)
    root = verified(tmp_path/INVENTORY_NAME)
    assert root['sha256'] == manifest_hash and 'files' not in root['body']
    pages = root['body']['inventory_layout']['pages']
    assert len(pages) == 6 and all((tmp_path/page['path']).stat().st_size <= MANIFEST_MAX_BYTES for page in pages)
    assert verify_inventory(tmp_path)['body']['files'] == files['files']
    (tmp_path/pages[-1]['path']).unlink()
    with pytest.raises(ValueError, match='invalid capture manifest'):
        verify_inventory(tmp_path)


def test_exact_manifest_limit_and_inventory_duplicates(tmp_path):
    overhead = len(canonical({'sha256':'0'*64, 'body':{'padding':''}}))
    boundary = {'padding':'x'*(MANIFEST_MAX_BYTES-overhead)}
    seal(tmp_path/'limit.json', boundary)
    assert (tmp_path/'limit.json').stat().st_size == MANIFEST_MAX_BYTES
    assert verified(tmp_path/'limit.json')['body'] == boundary
    with pytest.raises(ValueError, match='exceeds the size limit'):
        seal(tmp_path/'above.json', {'padding':boundary['padding']+'x'})
    entry = {'path':'bronze/example', 'sha256':'0'*64, 'bytes':1}
    with pytest.raises(ValueError, match='duplicate inventory'):
        seal_inventory(tmp_path, {'files':[entry, entry]})


def test_stage2_disk_and_directory_boundaries_are_independent(swaps, monkeypatch):
    store, _ = swaps
    space = SimpleNamespace(free=50*GIB)
    monkeypatch.setattr('dorothy.research.microstructure.store.shutil.disk_usage',lambda _:space)
    budget = Stage2CaptureBudget(store.root,60)
    space.free=15*GIB+budget.seal_bytes+8192
    budget.reserve(8192)
    space.free-=1
    with pytest.raises(StorageSafetyStop,match='STAGE2_DISK_FREE_FLOOR'):
        budget.reserve(8192)
    space.free=50*GIB
    budget.bytes=STAGE2_SESSION.bytes-budget.seal_bytes-8192
    budget.reserve(8191)
    with pytest.raises(StorageSafetyStop,match='STAGE2_DIRECTORY_LIMIT'):
        budget.reserve(1)
    assert CaptureBudget(store.root).limit==2*GIB
    space.free=GIB
    assert CaptureBudget(store.root).bytes>0

    def unavailable(_):
        raise OSError('fixture disk status unavailable')

    monkeypatch.setattr('dorothy.research.microstructure.store.shutil.disk_usage',unavailable)
    budget.bytes=0
    assert budget.stop_reason()=='STAGE2_DISK_STATUS_UNAVAILABLE'


def test_stage2_low_free_space_seals_blocked_before_connecting(swaps, monkeypatch):
    store,rules=swaps
    monkeypatch.setattr('dorothy.research.microstructure.store.shutil.disk_usage',
                        lambda _:SimpleNamespace(free=15*GIB-1))

    def no_capture(*_, **__):
        raise AssertionError('redline must stop before opening the feed')

    with store.writer():
        result=run_capture(store,rules=rules,errors={},network=Network(),seconds=7200,
            products=STAGE2_PRODUCTS,channels=('books',),limits=STAGE2_SESSION,
            clock=lambda:T,capture_run=no_capture)
    assert result['status']=='BLOCKED' and result['reason']=='STAGE2_DISK_FREE_FLOOR'
    assert inspect_session(store,result['session_id'])['manifest_sha256']==result['manifest_sha256']
    assert not store.receipts()


def test_stage2_file_cap_is_independent_and_supported_by_the_receipt_reader(swaps, monkeypatch):
    store, _ = swaps
    monkeypatch.setattr('dorothy.research.microstructure.store.shutil.disk_usage',
                        lambda _: SimpleNamespace(free=50*GIB))
    stage2 = Stage2CaptureBudget(store.root,60)
    assert stage2.files==3  # Schema and two instrument rules.
    assert stage2.seal_files==60+3
    assert (STAGE2_SESSION.max_files - stage2.files - stage2.seal_files - 1) // CAPTURE_BATCH_FILES < MAX_READER_BATCHES
    for files in (100_000, 290_000):
        stage2.files = files
        stage2.reserve(1)
    assert 'STAGE2_FILE_LIMIT_APPROACHING' in stage2.diagnostic()['warnings']
    stage2.files = STAGE2_SESSION.max_files - stage2.seal_files - CAPTURE_BATCH_FILES - 1
    stage2.reserve(1)
    with pytest.raises(StorageSafetyStop, match='STAGE2_FILE_LIMIT'):
        stage2.reserve(1)
    assert stage2.stop_reason() == 'STAGE2_FILE_LIMIT'

    ordinary = CaptureBudget(store.root)
    ordinary.files = ORDINARY_SESSION.max_files - CAPTURE_BATCH_FILES - 1
    ordinary.reserve(1)
    with pytest.raises(ValueError, match='capture storage budget exhausted'):
        ordinary.reserve(1)


def test_receipt_reader_accepts_exactly_120000_batches(swaps, monkeypatch):
    store, _ = swaps
    count = 120_000
    receipt = b'{"first_received_ms":1,"available_ms":2}'
    files = SimpleNamespace(glob=lambda _: (SimpleNamespace(stem=str(index)) for index in range(count)))
    monkeypatch.setattr(store, 'folder', lambda _: files)
    monkeypatch.setattr('dorothy.research.microstructure.store.read', lambda *_: receipt)
    assert len(store.receipts()) == count
    count += 1
    with pytest.raises(ValueError, match='too many evidence batches'):
        store.receipts()


def test_stage2_unavailable_initial_file_count_seals_blocked(swaps, monkeypatch):
    store, rules = swaps
    iterdir = Path.iterdir

    def inaccessible(path):
        if path == store.root:
            raise PermissionError('fixture inventory unavailable')
        return iterdir(path)

    def forbidden(*_, **__):
        raise AssertionError('an unreadable file budget must prevent connecting')

    monkeypatch.setattr(Path, 'iterdir', inaccessible)
    with store.writer():
        result = run_capture(store, rules=rules, errors={}, network=Network(), seconds=7200,
            products=STAGE2_PRODUCTS, channels=('trades-all',), limits=STAGE2_SESSION,
            clock=lambda:T, capture_run=forbidden)
    assert result['status'] == 'BLOCKED' and result['reason'] == 'STAGE2_FILE_STATUS_UNAVAILABLE'
    final = inspect_session(store, result['session_id'])
    assert final['manifest_sha256'] == result['manifest_sha256']
    assert final['segment_details'][0]['storage']['inventory_error'] == result['reason']


@pytest.mark.parametrize('trigger', ['soft_disk','hard_disk','directory','files'])
def test_stage2_redline_closes_producers_and_seals_durable_receipts(swaps, monkeypatch, trigger):
    store,rules=swaps
    space=SimpleNamespace(free=50*GIB)
    monkeypatch.setattr('dorothy.research.microstructure.store.shutil.disk_usage',lambda _:space)
    started=monotonic()
    closes=[]

    def clock():
        return T+int((monotonic()-started)*1000)

    @asynccontextmanager
    async def connect(_):
        def payloads(args):
            return [*ack(args),*(trade(0,k).raw for k in range(12))]
        try:
            yield Socket(payloads)
        finally:
            closes.append(True)

    original=store.batch
    batches=0

    def write(frames, normalizer, *, budget, timings):
        nonlocal batches
        receipt=original(frames,normalizer,budget=budget,timings=timings)
        batches+=1
        if batches==1:
            if trigger=='soft_disk':
                space.free=15*GIB+budget.seal_bytes+budget.DRAIN_BYTES-1
            elif trigger=='hard_disk':
                space.free=15*GIB-1
            elif trigger=='directory':
                budget.bytes=STAGE2_SESSION.bytes-budget.seal_bytes-budget.DRAIN_BYTES
            else:
                budget.files=STAGE2_SESSION.max_files-budget.seal_files-CAPTURE_BATCH_FILES
        return receipt

    async def bounded_fixture(consume, **options):
        return await asyncio.wait_for(capture(consume,**options),3)

    monkeypatch.setattr(store,'batch',write)
    with store.writer():
        result=run_capture(store,rules=rules,errors={},network=Network(),seconds=7200,
            products=STAGE2_PRODUCTS,channels=('trades-all',),limits=STAGE2_SESSION,
            clock=clock,connector=connect,capture_run=bounded_fixture,
            cfg=CaptureSettings(batch_size=2,flush_seconds=.01,poll_seconds=.005))
    analysis=inspect_session(store,result['session_id'])
    assert result['status']=='PARTIAL' and closes
    reasons = {'soft_disk':'STAGE2_DISK_FREE_FLOOR', 'hard_disk':'STAGE2_DISK_FREE_FLOOR',
               'directory':'STAGE2_DIRECTORY_LIMIT', 'files':'STAGE2_FILE_LIMIT'}
    assert result['reason']==reasons[trigger]
    assert len(analysis['segment_details'])==60
    assert sum(v['frames'] for v in analysis['segment_details'])==result['capture']['written_frames']>0
    assert store.verify()['orphan_files']=={'bronze':0,'silver':0}
    if trigger=='hard_disk':
        assert result['capture']['storage_hard_stop'] and result['capture']['unwritten_storage_frames']>0
    elif trigger!='files':
        assert not result['capture'].get('storage_hard_stop')


def test_read_only_preflight_creates_no_session_or_trading_state(tmp_path):
    root=tmp_path/'not-created'
    observed=dispatch(SimpleNamespace(micro_action='stage2-preflight',root=root))
    assert observed['phase2_seconds']==7200 and observed['ordinary_max_seconds']==1800
    assert observed['directory_max_files']==330_000 and observed['ordinary_max_files']==100_000
    assert observed['reader_max_batches']==120_000
    assert observed['status'].startswith('BLOCKED')
    assert observed['paper_started'] is False and not any(observed['safety'].values())
    assert not root.exists()
