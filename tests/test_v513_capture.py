import asyncio
from contextlib import asynccontextmanager
from dataclasses import replace
from io import BytesIO
import json
from threading import Event
from time import monotonic, sleep

import polars as pl
import pytest
from websockets.asyncio.client import ClientConnection
from websockets.client import ClientProtocol
from websockets.protocol import CLOSED
from websockets.uri import parse_uri

from dorothy.quant.micro.network import Network
from dorothy.research.microstructure.bars import aggregate, evidence_at
from dorothy.research.microstructure.capture_session import inspect_session, run_capture
from dorothy.research.microstructure.events import Normalizer
from dorothy.research.microstructure.feed import BUSINESS, CaptureSettings, capture
from dorothy.research.microstructure.research import analytical_events
from dorothy.research.microstructure.store import canonical, silver_rows, SILVER
from dorothy.research.microstructure.ws_compat import ResetSafeClientConnection

from test_v51_microstructure import SYM, T, msg, quote, storage, trade
from test_v511_book import Socket, ack
from v513_burst_harness import exercise


def test_reset_before_connection_made_completes_teardown():
    async def test():
        def protocol():
            return ClientProtocol(parse_uri('wss://localhost/'))

        error = ConnectionResetError('fixture reset')
        upstream = ClientConnection(protocol())
        with pytest.raises(AttributeError, match='recv_messages'):
            upstream.connection_lost(error)
        assert not upstream.connection_lost_waiter.done()
        contexts = []
        loop = asyncio.get_running_loop()
        previous = loop.get_exception_handler()
        loop.set_exception_handler(lambda _, item: contexts.append(item))
        try:
            fixed = ResetSafeClientConnection(protocol())
            loop.call_soon(fixed.connection_lost, error)
            await asyncio.wait_for(fixed.wait_closed(), .25)
            assert fixed.protocol.state is CLOSED and fixed.connection_exc is error
            assert not fixed.pending_pings and fixed.keepalive_task is None
            assert not contexts
        finally:
            loop.set_exception_handler(previous)

    asyncio.run(test())


@pytest.mark.parametrize('case', ['silent_death', 'controlled_reset', 'legal_silence'])
def test_trade_generation_restores_durable_data_without_resetting_grid(storage, case):
    store, rule = storage
    start = monotonic()
    exits = []
    connections = 0

    def clock():
        return T + int((monotonic() - start) * 1000)

    class RoleSocket(Socket):
        def __init__(self, generation):
            self.generation = generation
            super().__init__(self.scripted)

        def scripted(self, args):
            first = ack(args)
            if case == 'legal_silence' or case == 'silent_death' and self.generation == 0:
                return first
            if case == 'controlled_reset' and self.generation == 0:
                return [*first, ConnectionResetError('fixture role reset')]
            if case == 'controlled_reset' and self.generation == 1:
                return first
            channel = args[0]['channel']
            valid = trade(clock()-T, 700 + self.generation, channel=channel).raw
            return [*first, valid]

        async def send(self, value):
            if value == 'ping':
                if case == 'legal_silence' or self.generation >= (2 if case == 'controlled_reset' else 1):
                    self.queue.put_nowait(b'pong')
            else:
                await super().send(value)

    @asynccontextmanager
    async def connect(_url):
        nonlocal connections
        generation = connections
        connections += 1
        try:
            yield RoleSocket(generation)
        finally:
            exits.append(generation)

    cfg = CaptureSettings(ack_seconds=.1, idle_seconds=.025, pong_seconds=.025, poll_seconds=.005,
                          flush_seconds=.01, max_attempts=1, recovery_seconds=.65)
    with store.writer():
        result = run_capture(store, rules={SYM:rule}, errors={}, network=Network(), products=(SYM,),
                             channels=('trades-all',), seconds=.85, segment_seconds=.25, clock=clock,
                             connector=connect, cfg=cfg)
    capture = result['capture']
    assert inspect_session(store, result['session_id'])['manifest_sha256']==result['manifest_sha256']
    assert len(result['segments']) == 4 and capture['open_gaps'] == 0
    assert list(range(connections)) == exits
    print('ALETHEIA_FIXTURE '+json.dumps({
        'case':case, 'manifest':result, 'connections':connections, 'teardowns':exits}))
    if case == 'legal_silence':
        assert not capture['recovery_gaps'] and connections == 1
        assert any(row['status'] == 'WATERMARK' for row in store.events())
        return
    assert connections >= (3 if case == 'controlled_reset' else 2)
    gap, = capture['recovery_gaps']
    assert 0 <= gap['recovery_duration_ms'] <= 650
    assert gap['validation']=='VERIFIED_DURABLE_MARKET_DATA'
    assert gap['old_generation'] != gap['new_generation']
    rows = list(store.events())
    assert any(row['status']=='FEED_RETRIES_EXHAUSTED' for row in rows)
    assert any(row['status']=='FEED_RECOVERED' for row in rows)
    assert any(row['kind']=='trade' and row['status']=='VERIFIED' and row['receipt']==gap['evidence_receipt']
               for row in rows)
    baseline = aggregate(rows, SYM, T, T+5000, 5, as_of_ms=T+5000)
    assert len(baseline)==1 and baseline[0]['status']=='DATA_GAP'


@pytest.mark.parametrize('recovery_data', [True, False])
@pytest.mark.parametrize('trade_status', ['STALE', 'CLOCK_SKEW', 'OUT_OF_ORDER'])
def test_live_transport_resubscribes_after_durable_trade_break(storage, recovery_data, trade_status):
    store, rule = storage
    start = monotonic()
    generations = []
    teardowns = []
    evidence_written = Event()

    def clock():
        return T+10_000 if evidence_written.is_set() else T+int((monotonic()-start)*1000)

    class LiveSocket(Socket):
        async def send(self, value):
            if value == 'ping':
                self.queue.put_nowait(b'pong')
            else:
                await super().send(value)

    @asynccontextmanager
    async def connect(url):
        generation = len(generations)
        generations.append(url)

        def frames(args):
            assert args == [{'channel': 'trades-all', 'instId': SYM}]
            if generation == 0:
                if trade_status == 'STALE':
                    samples = [trade(-4000, 1), trade(clock()-T, 2)]
                elif trade_status == 'CLOCK_SKEW':
                    samples = [trade(clock()-T, 1), trade(clock()-T+4000, 2)]
                else:
                    samples = [trade(clock()-T, 1), trade(-100, 2)]
                return [*ack(args), *(sample.raw for sample in samples)]
            return [*ack(args), *([trade(clock() - T, 3).raw] if recovery_data else [])]

        try:
            yield LiveSocket(frames)
        finally:
            teardowns.append(generation)

    async def capture_until_durable_proof(consume, **options):
        target = 'FEED_RECOVERED' if recovery_data else 'TRANSPORT_PONG'

        def write(frames):
            result = consume(frames)
            if any(frame.session.endswith(':trade:1') and
                   json.loads(frame.raw).get('capture_status')==target for frame in frames):
                evidence_written.set()
            return result

        return await asyncio.wait_for(capture(write, **options), 8)

    with store.writer():
        result = run_capture(store, rules={SYM:rule}, errors={}, network=Network(), products=(SYM,),
            channels=('trades-all',), seconds=10, segment_seconds=.25, clock=clock, connector=connect,
            capture_run=capture_until_durable_proof,
            cfg=CaptureSettings(idle_seconds=.03, pong_seconds=.08, poll_seconds=.005, flush_seconds=.01))
    assert evidence_written.is_set()
    gap, = result['capture']['recovery_gaps']
    assert generations == [BUSINESS, BUSINESS] and teardowns == [0, 1]
    assert not result['capture'].get('preferred_failed')
    assert gap['trigger_reason'] == 'TRADE_CONTINUITY_BREAK'
    assert gap['continuity_evidence']['trade_status'] == trade_status
    rows = list(store.events())
    rejected, = [row for row in rows if row['status'] == trade_status]
    assert gap['continuity_evidence']['receipt'] == rejected['receipt']
    assert gap['gap_start_ms'] <= rejected['received_ms']
    assert any(row['status'] == 'VERIFIED' and row['session'] == gap['old_generation'] for row in rows)
    assert any(row['status'] == 'FEED_SUPERVISOR' for row in rows)
    selected = analytical_events(store, start=T, end=clock())
    controls = {row['status'] for row in selected if row['kind'] == 'connection'}
    assert {'CONTINUITY_BREAK', 'TRADE_RECOVERY_PENDING'} <= controls
    if recovery_data:
        assert 'FEED_RECOVERED' in controls
        assert gap['gap_classification'] == 'CLOSED'
        assert gap['ack_ms'] <= gap['first_valid_ms'] == gap['gap_end_ms']
        assert any(row['status'] == 'VERIFIED' and row['receipt'] == gap['evidence_receipt']
                   and row['session'] == gap['new_generation'] for row in rows)
    else:
        assert 'FEED_RECOVERED' not in controls
        assert gap['gap_classification'] == 'OPEN' and gap['gap_end_ms'] is None
        assert result['status'] == 'PARTIAL' and result['reason'] == 'OPEN_FEED_GAPS'
        assert any(row['status'] == 'TRANSPORT_PONG' and row['session'] != gap['old_generation']
                   for row in rows)


def test_trade_recovery_cannot_backfill_the_gap_or_use_unavailable_proof():
    def event(kind, status, when, *, session='new', receipt=None, payload=None):
        return {'kind':kind, 'status':status, 'event_ms':when, 'received_ms':when,
                'available_ms':when, 'session':session, 'origin':'PUBLIC',
                'receipt':receipt, 'symbol':SYM, 'channel':'trades-all', 'payload':payload or {}}

    control = {'symbol':SYM, 'channel':'trades-all', 'event_id':'fixture-gap'}
    pending = event('connection', 'TRADE_RECOVERY_PENDING', 6000, payload=control)
    subscribed = event('subscription', 'SUBSCRIBED', 6200)
    first = event('trade', 'VERIFIED', 12000, receipt='durable-trade')
    verified = event('connection', 'FEED_RECOVERED', 13000, payload=control | {
        'new_generation':'new', 'validation':'VERIFIED_DURABLE_MARKET_DATA',
        'ack_ms':6200, 'first_valid_ms':12000, 'evidence_receipt':'durable-trade'})
    delayed_proof = verified | {'available_ms':24000}
    events = [pending, subscribed, first, delayed_proof, event('trade', 'VERIFIED', 20000)]
    assert evidence_at(events, SYM, 10000, 15000, cut_ms=25000) is None
    assert evidence_at(events, SYM, 15000, 20000, cut_ms=23999) is None
    assert evidence_at(events, SYM, 15000, 20000, cut_ms=24000) == 'trades-all'
    mismatched = verified | {'payload':verified['payload'] | {'evidence_receipt':'wrong-receipt'}}
    assert evidence_at([pending, subscribed, first, mismatched, events[-1]], SYM, 15000, 20000,
                       cut_ms=25000) is None


def test_queue_pressure_and_overflow_are_sealed_in_session_ledger(storage, monkeypatch):
    store, rule = storage
    start = monotonic()
    original = store.batch

    def slow_batch(*args, **kwargs):
        sleep(.04)
        return original(*args, **kwargs)

    @asynccontextmanager
    async def connect(_):
        notices = [b'{"event":"notice","code":"64010"}'] * 16
        yield Socket(lambda args: [*ack(args), *notices])

    monkeypatch.setattr(store, 'batch', slow_batch)
    with store.writer():
        result = run_capture(store, rules={SYM:rule}, errors={}, network=Network(), products=(SYM,),
            channels=('trades-all',), seconds=.7, clock=lambda:T+int((monotonic()-start)*1000),
            cfg=CaptureSettings(queue_size=4, batch_size=4, flush_seconds=.01), connector=connect)
    sealed = inspect_session(store, result['session_id'])['capture']
    assert sealed['backpressure'] >= sealed['overflow'] > 0
    assert sealed['protected_channel_drops'] == sealed['unadmitted_frames'] == 0
    assert sum(row['status'] == 'VENUE_NOTICE' for row in store.events()) == 16


@pytest.mark.parametrize('channel', ['books5', 'bbo-tbt'])
def test_auxiliary_depth_compatibility_is_scoped_to_auxiliary_channels(storage, channel):
    store, rule = storage
    normalizer = Normalizer({SYM:rule})
    normalizer.parse(msg(channel,0))
    new = replace(quote(1,1),raw=quote(1,1).raw.replace(b'books',channel.encode()))
    current, = normalizer.parse(new)
    assert current['status']=='AUXILIARY_DEPTH' and current['payload']['executable'] is False
    legacy = current | {'status':'DEGRADED_DEPTH',
                        'payload':canonical(current['payload'] | {'current_book_state':'DEGRADED_DEPTH'}).decode()}
    other = legacy | {'channel':'books'}
    output = BytesIO()
    pl.DataFrame([legacy, other], schema=SILVER).write_parquet(output)
    before = output.getvalue()
    first, second = silver_rows(before)
    assert first['status']=='AUXILIARY_DEPTH' and not first['payload']['executable']
    assert second['status']=='DEGRADED_DEPTH'
    assert output.getvalue()==before
    assert store.verify()['orphan_files']=={'bronze':0,'silver':0}


def test_shared_queue_preserves_both_protected_streams_under_burst():
    result=asyncio.run(exercise())
    stats=result['counters']
    assert result['expected_protected'] > 2800 and result['missing_protected']==0
    assert result['protected_duplicates']==0 and result['actual_overflow_disconnects']==0
    assert stats['protected_channel_drops']==stats['unadmitted_frames']==0
    assert stats['auxiliary_shed_count']==result['missing_auxiliary'] and stats['auxiliary_shed_count']>0
    assert stats['written_frames']==result['stored_frames']
    assert stats['disk_write_latency']['max_ms'] >= 90
    assert stats['serialization_latency']['max_ms'] >= 870


def test_depth_recovery_waits_for_verified_increment(storage):
    store, rule = storage
    first = monotonic()
    generations = 0

    def clock():
        return T + int((monotonic() - first) * 1000)

    @asynccontextmanager
    async def connect(_url):
        nonlocal generations
        generation = generations
        generations += 1

        def pipeline(args):
            now = clock() - T
            snapshot = quote(now, 1 + generation * 10)
            if generation == 0:
                return [*ack(args), snapshot.raw, ConnectionResetError('fixture depth reset')]
            return [*ack(args), snapshot.raw, quote(now, 12, 11).raw]

        yield Socket(pipeline)

    with store.writer():
        result = run_capture(store, rules={SYM:rule}, errors={}, network=Network(), products=(SYM,),
            channels=('books',), seconds=.45, segment_seconds=.2, clock=clock, connector=connect,
            cfg=CaptureSettings(ack_seconds=.08, snapshot_seconds=.08, poll_seconds=.005, flush_seconds=.01))
    gap, = result['capture']['recovery_gaps']
    assert gap['gap_classification']=='CLOSED' and gap['snapshot_ms']<=gap['first_valid_ms']
    assert any(row['session']==gap['new_generation'] and row['kind']=='book'
               and row['status']=='VERIFIED' and row['payload']['action']=='update'
               and row['receipt']==gap['evidence_receipt'] for row in store.events())
    print('ALETHEIA_FIXTURE '+json.dumps({'case':'depth_reset','manifest':result,'connections':generations}))


def test_durable_writer_failure_seals_failed_session(storage, monkeypatch):
    store, rule = storage
    start = monotonic()

    def clock():
        return T + int((monotonic() - start) * 1000)

    @asynccontextmanager
    async def connect(_url):
        yield Socket(ack)

    def unavailable(*args, **kwargs):
        raise OSError('fixture write failure')

    monkeypatch.setattr(store,'batch',unavailable)
    with store.writer():
        result = run_capture(store, rules={SYM:rule}, errors={}, network=Network(), products=(SYM,),
            channels=('trades-all',), seconds=.25, segment_seconds=.2, clock=clock, connector=connect,
            cfg=CaptureSettings(poll_seconds=.005, flush_seconds=.01))
    assert result['status']=='BLOCKED' and result['reason']=='DURABLE_WRITER_FAILURE'
    assert not store.receipts()
    assert inspect_session(store, result['session_id'])['status']=='BLOCKED'
    print('ALETHEIA_FIXTURE '+json.dumps({'case':'writer_failure','manifest':result}))
