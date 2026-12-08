import asyncio
from contextlib import asynccontextmanager
from datetime import datetime, timezone
import json
from types import SimpleNamespace
from time import monotonic

import pytest

from dorothy.quant.micro.network import Network
from dorothy.quant.micro.okx import Observation
from dorothy.research.microstructure.capture_policy import (GIB, ORDINARY_SESSION, STAGE2_PRODUCTS,
                                                             STAGE2_SESSION, StorageSafetyStop)
from dorothy.research.microstructure.capture_session import inspect_session, run_capture
from dorothy.research.microstructure.cli import dispatch
from dorothy.research.microstructure.feed import CaptureSettings, capture
from dorothy.research.microstructure.store import (CAPTURE_BATCH_FILES, MAX_BATCHES, CaptureBudget,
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
    assert plan['resource']['max_files']==290_000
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
    assert (STAGE2_SESSION.max_files - stage2.files - stage2.seal_files - 1) // CAPTURE_BATCH_FILES < MAX_BATCHES
    stage2.files = ORDINARY_SESSION.max_files
    stage2.reserve(1)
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
    assert observed['directory_max_files']==290_000 and observed['ordinary_max_files']==100_000
    assert observed['status'].startswith('BLOCKED')
    assert observed['paper_started'] is False and not any(observed['safety'].values())
    assert not root.exists()
