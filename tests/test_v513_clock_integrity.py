import asyncio
from contextlib import contextmanager
from dataclasses import replace
from hashlib import sha256
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from dorothy.quant.micro.network import Network
from dorothy.research.microstructure.capture_policy import GIB, STAGE2_PRODUCTS, STAGE2_SESSION
from dorothy.research.microstructure import formal
from dorothy.research.microstructure.capture_session import capture_profile, inspect_session, run_capture, seal, verified
from dorothy.research.microstructure.clock_health import CaptureClock, ClockPolicy, ClockSource, NS_MS, calibrate
from dorothy.research.microstructure.events import Normalizer
from dorothy.research.microstructure.feed import FORMAL_CHANNELS, CaptureSettings, Recovery
from dorothy.research.microstructure.formal_binding import CAPTURE, NETWORK_ROUTE, RETRY, RETRY_LINK
from dorothy.research.microstructure.recovery_drill import RecoveryDrill
from dorothy.research.microstructure.store import checksum, read, silver_rows
from dorothy.research.microstructure.verify_review import verify

from test_mm03_formal_binding import REVISION, bind, protocol
from test_v51_microstructure import SYM, T, msg, storage, trade
from test_v513_stage2_preflight import swaps

PAST = RETRY_LINK | {'supersedes_session_id':'a'*32,'superseded_manifest_sha256':'b'*64}


class SimulatedTime:
    def __init__(self):
        self.wall = T*NS_MS
        self.tick = 0
        self.continuous = 0
        self.source = ClockSource(lambda:self.wall,lambda:self.tick,lambda:self.continuous)

    def step(self, ms, *, wall=0, sleep=0):
        self.tick += ms*NS_MS
        self.wall += (ms+wall+sleep)*NS_MS
        self.continuous += (ms+sleep)*NS_MS

    def responses(self, readings):
        samples = iter(readings)

        def request(*_):
            rtt, offset = next(samples)
            midpoint = self.wall//NS_MS + rtt//2
            self.step(rtt)
            if offset is None:
                raise TimeoutError
            return SimpleNamespace(rows=[{'ts':str(midpoint+offset)}])

        return SimpleNamespace(get=request)

    def calibrate(self, samples=None):
        return calibrate(self.responses(samples or [(20,100)]*5),self.source,ClockPolicy())


@pytest.mark.parametrize(('samples','status'),[
    ([(20,100)]*5,'TRUSTED'),
    ([(20,501)]*5,'LOCAL_CLOCK_OFFSET'),
    ([(20,x) for x in (0,0,600,0,0)],'LOCAL_CLOCK_OFFSET'),
    ([(20,None)]*5,'CLOCK_CALIBRATION_UNAVAILABLE'),
])
def test_startup_calibration_is_bounded_and_reports_unknown(samples,status):
    time = SimulatedTime()
    result = time.calibrate(samples)
    assert len(result['samples'])==5 and result['status']==status
    if status!='TRUSTED':
        with pytest.raises(ValueError,match='untrusted'):
            CaptureClock(time.source,ClockPolicy(),result)
    if status=='CLOCK_CALIBRATION_UNAVAILABLE':
        assert result['offset_ms'] is result['uncertainty_ms'] is None


def test_calibration_prefers_three_fastest_and_binds_raw_observations():
    time = SimulatedTime()
    samples = [(90,200),(80,250),(10,115),(20,110),(30,100)]
    first = time.calibrate(samples)
    repeat = SimulatedTime().calibrate(samples)
    assert first==repeat
    assert first['offset_ms']==110 and first['uncertainty_ms']==26
    assert len(first['calibration_id'])==64
    assert first['samples'][2]['finish']['monotonic_ns']==180*NS_MS


@pytest.mark.parametrize('step',[-4167,4167])
def test_wall_step_does_not_change_anchored_utc_or_elapsed_duration(step):
    time = SimulatedTime()
    clock = CaptureClock(time.source,ClockPolicy(),time.calibrate())
    started = clock.start()
    time.step(250,wall=step)
    reading = clock.sample(poll=True)
    stamp = clock.stamp(reading)
    assert clock.utc_ms(reading)==started+250
    assert stamp['wall_ns']==time.wall and stamp['monotonic_ns']==time.tick
    assert stamp['status']=='LOCAL_WALL_CLOCK_STEP' and not clock.safety_stop
    assert clock.report(reading)['monotonic_seconds']==.25


@pytest.mark.parametrize('suspension',[False,True])
def test_suspension_or_long_scheduler_gap_is_a_safety_stop(suspension):
    time = SimulatedTime()
    clock = CaptureClock(time.source,ClockPolicy(),time.calibrate())
    clock.start()
    time.step(50,sleep=4000) if suspension else time.step(4000)
    clock.sample(poll=True)
    assert clock.safety_stop and clock.status=='MONOTONIC_CLOCK_DISCONTINUITY'


def test_periodic_unknown_and_discontinuity_cannot_silently_restore_trust():
    time = SimulatedTime()
    clock = CaptureClock(time.source,ClockPolicy(),time.calibrate())
    clock.start()
    clock.update(time.calibrate([(20,None)]*5))
    clock.update(time.calibrate())
    stamp = clock.stamp(clock.sample(poll=True))
    assert stamp['status']=='CLOCK_CALIBRATION_UNAVAILABLE'
    assert len(clock.calibrations)==3 and len(clock.anomalies)==1


def test_complete_duration_and_wall_offset_evidence_independent(swaps,protocol,monkeypatch):
    store,rules = swaps
    monkeypatch.setattr('dorothy.research.microstructure.store.shutil.disk_usage',
                        lambda _:SimpleNamespace(free=45*GIB))
    time = SimulatedTime()
    clock = CaptureClock(time.source,ClockPolicy(),time.calibrate())
    config = CaptureSettings()
    binding = bind(protocol)
    provenance = {'capture_name':RETRY,'protocol_binding':binding,'runner_sha256':binding['runner_sha256'],
                  'release_commit':REVISION,'capture_config':capture_profile(config,STAGE2_SESSION,
                  STAGE2_PRODUCTS,FORMAL_CHANNELS,120)} | NETWORK_ROUTE | PAST

    async def collect(writer, **options):
        assert options['capture_clock'] is clock
        before = clock.sample()
        start = clock.utc_ms(before)
        instrument = replace(msg('trades-all',0),origin='PUBLIC',ordinal=1,received_ms=start,timing=clock.stamp(before))
        actual = replace(trade(0,1),origin='PUBLIC',ordinal=2,received_ms=start,timing=clock.stamp(before))
        writer((instrument,actual))
        time.step(7_199_999,wall=4167)
        return {'frames':2,'written_frames':2}

    with store.writer():
        outcome = run_capture(store,rules=rules,errors={},network=Network(),seconds=7200,products=STAGE2_PRODUCTS,
            channels=FORMAL_CHANNELS,limits=STAGE2_SESSION,cfg=config,provenance=provenance,
            capture_run=collect,capture_clock=clock)
    evidence = inspect_session(store,outcome['session_id'])
    assert outcome['reason']=='MONOTONIC_CAPTURE_INTERRUPTED'
    assert outcome['capture']['elapsed_monotonic_seconds']==7199.999
    assert evidence['plan']['deadline_ms']-evidence['plan']['start_ms']==7_200_000
    assert evidence['segment_details'][-1]['status']=='INTERRUPTED'
    assert outcome['capture']['clock_integrity']['status']=='LOCAL_WALL_CLOCK_STEP'
    assert store.verify(frame_counts=True)['frame_counts']=={'public_frames':2}


@pytest.mark.parametrize(('channel','offset','expected'),[
    ('trades-all',50,'VERIFIED'),
    ('trades',150,'VERIFIED'),
    ('books',5000,'EXCHANGE_TIME_OFFSET'),
    ('books5',5000,'EXCHANGE_TIME_OFFSET'),
    ('bbo-tbt',5000,'EXCHANGE_TIME_OFFSET'),
    ('open-interest',5000,'EXCHANGE_TIME_OFFSET'),
    ('funding-rate',5000,'EXCHANGE_TIME_OFFSET'),
    ('open-interest',-4000,'RECEIVE_LATENCY_HIGH'),
])
def test_timing_is_classified_from_calibrated_reception(storage,channel,offset,expected):
    _,rule = storage
    time = SimulatedTime()
    clock = CaptureClock(time.source,ClockPolicy(),time.calibrate())
    utc = clock.start()
    reading = clock.sample()
    timing = clock.stamp(reading)
    def timed(frame):
        return replace(frame,received_ms=utc,timing=timing,origin='PUBLIC')
    n = Normalizer({SYM:rule},independent_trade_channels=True)
    n.parse(timed(msg(channel,0)))
    raw = msg(channel,offset,row={'tradeId':'1','side':'buy','px':'100','sz':'1'})
    row, = n.parse(timed(raw))
    assert row['status']==expected
    assert row['event_ms']==T+offset
    assert row['timing']['exchange_event_time_raw']==str(T+offset)
    assert row['timing']['wall_ns']==time.wall
    assert row['timing']['calibration_id']==clock.calibration['calibration_id']
    assert row['timing']['uncertainty_ms']==11
    if channel=='trades-all':
        older, = n.parse(timed(trade(20,2)))
        assert older['status']=='OUT_OF_ORDER' and older['timing']['quality']=='EVENT_TIME_OUT_OF_ORDER'


def test_unknown_funding_event_time_is_derived_and_not_substituted_for_invalid_trade(storage):
    _,rule = storage
    time = SimulatedTime()
    clock = CaptureClock(time.source,ClockPolicy(),time.calibrate())
    utc = clock.start()
    n = Normalizer({SYM:rule})
    def parse(channel, row):
        frame = msg(channel,0,row=row)
        payload = json.loads(frame.raw)
        payload['data'][0].pop('ts')
        return n.parse(replace(frame,raw=json.dumps(payload).encode(),origin='PUBLIC',
                                 received_ms=utc,timing=clock.stamp(clock.sample())))[0]
    funding = parse('funding-rate',{'fundingTime':str(T+90000)})
    assert funding['status']=='EVENT_TIME_DERIVED'
    assert funding['timing']['event_time_source']=='MONOTONIC_ANCHOR'
    invalid = parse('trades-all',{'tradeId':'2'})
    assert invalid['status']=='EXCHANGE_EVENT_TIME_INVALID' and invalid['event_ms'] is None


def test_clock_failure_does_not_request_transport_reconnect(storage):
    _, rule = storage
    time = SimulatedTime()
    clock = CaptureClock(time.source,ClockPolicy(),time.calibrate())
    utc = clock.start()
    recovery = Recovery()
    n = Normalizer({SYM:rule}, recovery=recovery)
    session = 'retry:trade:0'
    recovery.arm(session,[(SYM,'trades-all')])
    def timed(frame):
        stamp = clock.stamp(clock.sample())
        return replace(frame,session=session,received_ms=stamp['anchored_utc_ms'],timing=stamp,origin='PUBLIC')
    recovery.observe(n.parse(timed(msg('trades-all',0))),utc,'a'*64)
    time.step(10,wall=4167)
    row, = n.parse(timed(trade(10,55)))
    assert row['status']=='LOCAL_WALL_CLOCK_STEP'
    recovery.observe([row],utc+10,'b'*64)
    assert recovery.trade_break(session) is None and recovery.ready(session)=={}


def test_drills_are_serial_and_require_two_durable_proofs_per_role():
    drill = RecoveryDrill()
    drill.begin(100)
    ready = {(symbol,'books'):{'ack_ms':1} for symbol in STAGE2_PRODUCTS}
    assert not drill.targets('run:depth:0',3699,ready)
    assert drill.targets('run:depth:0',3700,ready)
    assert not drill.targets('run:trade:0',3760,ready)
    assert not drill.targets('run:depth:0',3710,ready)
    assert drill.report()['depth']['status']=='FAIL'
    for symbol in STAGE2_PRODUCTS:
        proof = {'role':'depth','symbol':symbol,'trigger_reason':'CONTROLLED_RECOVERY_DRILL',
                 'old_generation':'run:depth:0','new_generation':'run:depth:1','validation':'VERIFIED_DURABLE_MARKET_DATA',
                 'detected_ms':100,'reconnect_ms':110,'ack_ms':120,'snapshot_ms':125,'first_valid_ms':130,
                 'evidence_receipt':'a'*64,'recovery_duration_ms':30}
        drill.observe(proof)
    assert drill.report()['depth']['status']=='PASS'
    assert drill.targets('run:trade:0',3760,ready)
    assert drill.report()['trade']['status']=='FAIL'


def test_independent_ledger_verifier_reports_tamper_missing_and_extra(tmp_path):
    evidence = tmp_path/'evidence'
    audit = tmp_path/'audit'
    evidence.mkdir()
    audit.mkdir()
    data = evidence/'raw.json'
    data.write_bytes(b'original')
    ledger = audit/'ALETHEIA_V513_SHA256SUMS'
    ledger.write_text(sha256(data.read_bytes()).hexdigest()+'  ../evidence/raw.json\n')
    assert verify(tmp_path)['passed']==1
    data.write_bytes(b'altered')
    assert verify(tmp_path)['failed']==1
    data.rename(evidence/'extra')
    result = verify(tmp_path)
    assert result['missing']==result['extra']==1
    ledger.write_text('a'*64+'  ../evidence/../outside\n')
    with pytest.raises(ValueError,match='unsafe'):
        verify(tmp_path)


@pytest.mark.parametrize('wall_step',[-4167,4167])
def test_feed_uses_monotonic_deadline_despite_wall_steps(wall_step):
    from contextlib import asynccontextmanager
    from dorothy.research.microstructure.feed import capture

    time = SimulatedTime()
    clock = CaptureClock(time.source,ClockPolicy(),time.calibrate())
    clock.start()
    clock.started = replace(clock.started,monotonic_ns=clock.started.monotonic_ns-7_199_750*NS_MS)
    time.step(0,wall=wall_step)
    received = []
    stepped = []

    @asynccontextmanager
    async def connector(_):
        raise ConnectionResetError()
        yield

    def tick():
        time.step(100)
        stepped.append(time.tick)
        return False

    async def collect():
        return await asyncio.wait_for(capture(received.extend,seconds=7200,continuous=True,
            connector=connector,receipt_id='wall-step',products=STAGE2_PRODUCTS,channels=FORMAL_CHANNELS,
            utc_deadline_ms=clock.utc_ms(clock.started)+7_200_000,settings=CaptureSettings(),
            limits=STAGE2_SESSION,storage_guard=lambda:None,should_stop=tick,capture_clock=clock),3)

    result=asyncio.run(collect())
    assert len(stepped)==3 and not result['user_stopped']
    assert result['admission_closed_clock']['monotonic_ns']-clock.started.monotonic_ns >= 7_200_000*NS_MS
    assert not clock.safety_stop and clock.status=='LOCAL_WALL_CLOCK_STEP'
    assert all(frame.received_ms < clock.utc_ms(clock.started)+7_200_000 for frame in received)


def test_retry_seals_and_independently_verifies_audit_artifacts(swaps,protocol,monkeypatch):
    from dorothy.research.microstructure.formal_audit import audit_capture
    from dorothy.research.microstructure.capture_session import seal, verified
    from dorothy.research.microstructure.store import Store

    fixture,rules = swaps
    root = fixture.root.parent/'review'
    root.mkdir(mode=0o700)
    audit = root/'audit'
    audit.mkdir(mode=0o700)
    store = Store(root/'evidence',create=True)
    for path in fixture.folder('rules').iterdir():
        (store.folder('rules')/path.name).write_bytes(path.read_bytes())
    monkeypatch.setattr('dorothy.research.microstructure.store.shutil.disk_usage',
                        lambda _:SimpleNamespace(free=45*GIB))
    time = SimulatedTime()
    clock = CaptureClock(time.source,ClockPolicy(),time.calibrate())
    cfg = CaptureSettings()
    binding = bind(protocol)
    provenance = {'capture_name':RETRY,'protocol_binding':binding,'runner_sha256':binding['runner_sha256'],
                  'release_commit':REVISION,'capture_config':capture_profile(cfg,STAGE2_SESSION,
                  STAGE2_PRODUCTS,FORMAL_CHANNELS,120)} | NETWORK_ROUTE | PAST

    async def collect(writer, **_):
        first = clock.sample()
        receive = clock.utc_ms(first)
        ack = replace(msg('trades-all',0),origin='PUBLIC',ordinal=1,received_ms=receive,timing=clock.stamp(first))
        row = replace(trade(0,12),origin='PUBLIC',ordinal=2,received_ms=receive,timing=clock.stamp(first))
        writer((ack,row))
        time.step(7_200_000)
        return {'frames':2,'received_frames':2,'written_frames':2}

    with store.writer():
        result = run_capture(store,rules=rules,errors={},network=Network(),seconds=7200,
            products=STAGE2_PRODUCTS,channels=FORMAL_CHANNELS,limits=STAGE2_SESSION,
            cfg=cfg,provenance=provenance,capture_run=collect,capture_clock=clock)
    summary = audit_capture(store,result['session_id'],audit,clock_after={'status':'TRUSTED'})
    package = verify(root)
    assert package['passed'] > 70 and sum(package[k] for k in ('extra','missing','failed','unsafe'))==0
    assert summary['clock_integrity_pass'] and not summary['recovery_drill_pass']
    assert not summary['research_data_quality_pass'] and summary['validation_eligibility']=='INELIGIBLE'
    assert summary['runner_seconds']==7200
    assert len(verified(audit/'SEGMENT_INVENTORY.json')['body']['segments'])==60
    assert verified(audit/'RECOVERY_PROOF_DEPTH.json')['body']['status']=='NOT_RUN'
    assert (audit/'CLOCK_CALIBRATION_LOG.jsonl').read_text().count('\n')==1
    assert (audit/'WRITER_RECEIPTS.jsonl').read_text().count('\n')==1
    with pytest.raises(ValueError, match='immutable'):
        seal(audit/'SESSION_MANIFEST.json',{})


def test_public_clock_reuses_connection_and_excludes_local_throttle():
    from dorothy.research.microstructure.formal import public_clock_calibration

    time = SimulatedTime()

    class PublicTime:
        connected = 0
        next_call = 0
        requests = 0

        def __enter__(self):
            self.connected += 1
            return self

        def __exit__(self,*_):
            pass

        def clock(self):
            return time.tick/(1000*NS_MS)

        def wait(self, seconds):
            time.step(round(seconds*1000))

        def get(self,*_):
            assert self.connected==1 and self.clock()>=self.next_call
            self.requests += 1
            self.next_call = self.clock()+.5
            server = time.wall//NS_MS+110
            time.step(20)
            return SimpleNamespace(rows=[{'ts':str(server)}])

    rest = PublicTime()
    record = public_clock_calibration(rest,time.source,ClockPolicy())
    assert rest.connected==1 and rest.requests==5 and time.tick==2_020*NS_MS
    assert record['status']=='TRUSTED' and record['offset_ms']==100
    assert all(sample['rtt_ms']==20 for sample in record['samples'])


def test_high_uncertainty_is_distinct_from_unstable_or_biased_wall_clock():
    time = SimulatedTime()
    result = time.calibrate([(1200,150)]*5)
    assert result['status']=='CLOCK_CALIBRATION_UNAVAILABLE'
    assert result['reason']=='UNCERTAINTY_EXCEEDS_POLICY'
    assert result['wall_offset_ms']==150 and result['spread_ms']==0
    assert result['uncertainty_ms']==601


def test_poll_gap_across_deadline_cannot_pass_as_continuous_capture():
    from contextlib import asynccontextmanager
    from dorothy.research.microstructure.feed import capture

    time = SimulatedTime()
    clock = CaptureClock(time.source,ClockPolicy(),time.calibrate())
    clock.start()
    clock.started = replace(clock.started,monotonic_ns=clock.started.monotonic_ns-7_198_000*NS_MS)

    @asynccontextmanager
    async def offline(_):
        raise ConnectionResetError
        yield

    def process_pause():
        time.step(4000)
        return False

    async def collect():
        return await asyncio.wait_for(capture(lambda _:None,seconds=7200,continuous=True,
            connector=offline,receipt_id='pause',products=STAGE2_PRODUCTS,channels=FORMAL_CHANNELS,
            utc_deadline_ms=clock.utc_ms(clock.started)+7_200_000,limits=STAGE2_SESSION,
            storage_guard=lambda:None,should_stop=process_pause,capture_clock=clock),3)

    result = asyncio.run(collect())
    assert result['admission_closed_clock']['monotonic_ns']-clock.started.monotonic_ns > 7_200_000*NS_MS
    assert clock.safety_stop and clock.status=='MONOTONIC_CLOCK_DISCONTINUITY'


# --- Wave2 001: boundary, entry-level, monitor and drill tests (P1-1/2/3) ---

@pytest.mark.parametrize(('offset','status'),[
    (499,'TRUSTED'),(500,'TRUSTED'),(501,'LOCAL_CLOCK_OFFSET'),
    (-500,'TRUSTED'),(-501,'LOCAL_CLOCK_OFFSET'),
])
def test_clock_guard_offset_boundary_499_500_501(offset,status):
    # Strictly-greater semantics: exactly 500 ms passes, 501 ms is blocked.
    # Mutating calibrate()'s `> max_error_ms` to `>=` fails the 500 case.
    time = SimulatedTime()
    result = time.calibrate([(20,offset)]*5)
    assert result['status'] == status
    if status == 'TRUSTED':
        CaptureClock(time.source,ClockPolicy(),result)
    else:
        with pytest.raises(ValueError,match='untrusted'):
            CaptureClock(time.source,ClockPolicy(),result)


@pytest.mark.parametrize(('rtt','uncertainty','status'),[
    (998,500,'TRUSTED'),(1000,501,'CLOCK_CALIBRATION_UNAVAILABLE'),
])
def test_clock_guard_uncertainty_boundary(rtt,uncertainty,status):
    time = SimulatedTime()
    result = time.calibrate([(rtt,100)]*5)
    assert result['uncertainty_ms'] == uncertainty and result['status'] == status
    if status != 'TRUSTED':
        assert result['reason'] == 'UNCERTAINTY_EXCEEDS_POLICY'


@pytest.mark.parametrize(('wall','status'),[(500,'TRUSTED'),(501,'LOCAL_WALL_CLOCK_STEP'),
                                            (-500,'TRUSTED'),(-501,'LOCAL_WALL_CLOCK_STEP')])
def test_wall_divergence_boundary(wall,status):
    time = SimulatedTime()
    clock = CaptureClock(time.source,ClockPolicy(),time.calibrate())
    clock.start()
    time.step(250,wall=wall)
    clock.sample(poll=True)
    assert clock.status == status and not clock.safety_stop


@pytest.mark.parametrize(('gap','status'),[(3000,'TRUSTED'),(3001,'MONOTONIC_CLOCK_DISCONTINUITY')])
def test_poll_gap_boundary(gap,status):
    time = SimulatedTime()
    clock = CaptureClock(time.source,ClockPolicy(),time.calibrate())
    clock.start()
    time.step(gap)
    clock.sample(poll=True)
    assert clock.status == status
    assert clock.safety_stop == (status != 'TRUSTED')


@pytest.mark.parametrize(('sleep','status'),[(500,'TRUSTED'),(501,'MONOTONIC_CLOCK_DISCONTINUITY')])
def test_continuous_divergence_boundary(sleep,status):
    time = SimulatedTime()
    clock = CaptureClock(time.source,ClockPolicy(),time.calibrate())
    clock.start()
    time.step(0,sleep=sleep)
    clock.sample(poll=True)
    assert clock.status == status


def _formal_entry(monkeypatch,tmp_path,protocol,*,retry,calibration=None,guard_ms=500,
                  mac_error=None,trusted=False):
    """Drive formal.main with every external dependency faked; no network."""
    monkeypatch.setattr(formal,'verify_revision',lambda *_: None)
    monkeypatch.setattr(formal,'check_other_collectors',lambda: None)
    monkeypatch.setattr(formal,'check_paper_processes',lambda: None)
    monkeypatch.setattr(formal,'CONFIG',protocol.parent)
    monkeypatch.setattr(formal,'Settings',lambda **_:SimpleNamespace(storage=tmp_path))
    (tmp_path/'metadata').mkdir(exist_ok=True)
    monkeypatch.setattr('dorothy.research.microstructure.store.shutil.disk_usage',
                        lambda _:SimpleNamespace(free=50*GIB))

    @contextmanager
    def mac_environment():
        if mac_error:
            raise RuntimeError(mac_error)
        yield {'power':'AC','timed_service':'RUNNING','recent_ntp_observed':True,
               'sleep_protection':'PROCESS_ASSERTIONS_VERIFIED','paper':'NO_ACTIVE_PROCESS'}
    monkeypatch.setattr(formal,'mac_clock_environment',mac_environment)
    monkeypatch.setattr(formal,'retry_history',lambda *_: PAST)
    rules = {symbol:SimpleNamespace(digest='a'*64) for symbol in STAGE2_PRODUCTS}
    monkeypatch.setattr(formal,'refresh_rules',lambda *_: (rules,{}))
    time = SimulatedTime()
    monkeypatch.setattr(formal,'ClockSource',lambda: time.source)
    calibrated = []
    def calibrate_fake(rest,source,policy,anchor=None):
        calibrated.append(policy.max_error_ms)
        return time.calibrate() if trusted else calibration
    monkeypatch.setattr(formal,'public_clock_calibration',calibrate_fake)
    monkeypatch.setattr(formal,'clock_diagnostic',lambda rest:{'status':'OBSERVED'})
    captures = []
    def run_capture_fake(store,**options):
        captures.append(options)
        return {'session_id':'c'*32}
    monkeypatch.setattr(formal,'run_capture',run_capture_fake)
    monkeypatch.setattr('dorothy.research.microstructure.formal_audit.audit_capture',
                        lambda *a,**k:{'raw_capture_status':'FORMAL_RAW_CAPTURE_COMPLETE'})
    argv = ['--release-sha',REVISION,
            '--runner-sha256',checksum(Path(formal.__file__).read_bytes()),
            '--protocol-file',str(protocol.path),'--protocol-sha256',protocol.digest,
            '--trigger-record',str(protocol.trigger),
            '--settings-home',str(tmp_path),'--clock-guard-ms',str(guard_ms)]
    if retry:
        argv += ['--retry-01','--supersedes-session-id','a'*32,
                 '--supersedes-manifest-sha256','b'*64]
    code = formal.main(argv)
    preflight, = tmp_path.glob('aletheia-v513-formal/*/audit/preflight.json')
    sessions = list(tmp_path.glob('aletheia-v513-formal/*/evidence/sessions/*.start.json'))
    return code,verified(preflight)['body'],captures,sessions,calibrated


UNTRUSTED = {'status':'LOCAL_CLOCK_OFFSET','offset_ms':501,'uncertainty_ms':11,
             'wall_offset_ms':501,'samples':[],'calibration_id':'d'*64}


@pytest.mark.parametrize('retry',[False,True])
def test_formal_entry_calibration_failure_blocked_both_modes(protocol,monkeypatch,tmp_path,retry):
    code,preflight,captures,sessions,calibrated = _formal_entry(
        monkeypatch,tmp_path,protocol,retry=retry,calibration=UNTRUSTED)
    assert code == 2 and calibrated == [500]
    assert preflight['state'] == 'BLOCKED' and preflight['clock']['status'] == 'LOCAL_CLOCK_OFFSET'
    assert captures == [] and sessions == []


@pytest.mark.parametrize('retry',[False,True])
@pytest.mark.parametrize('guard_ms',[0,501])
def test_formal_entry_policy_out_of_range_seals_blocked(protocol,monkeypatch,tmp_path,retry,guard_ms):
    code,preflight,captures,sessions,calibrated = _formal_entry(
        monkeypatch,tmp_path,protocol,retry=retry,calibration=UNTRUSTED,guard_ms=guard_ms)
    assert code == 2 and calibrated == []
    assert preflight['state'] == 'BLOCKED' and 'invalid clock guard policy' in preflight['reason']
    assert captures == [] and sessions == []


@pytest.mark.parametrize('retry',[False,True])
def test_formal_entry_mac_gate_failure_seals_blocked(protocol,monkeypatch,tmp_path,retry):
    code,preflight,captures,sessions,calibrated = _formal_entry(
        monkeypatch,tmp_path,protocol,retry=retry,calibration=UNTRUSTED,
        mac_error='MM03_MAC_CLOCK_REQUIRED')
    assert code == 2 and calibrated == []
    assert preflight['state'] == 'BLOCKED' and preflight['reason'] == 'MM03_MAC_CLOCK_REQUIRED'
    assert captures == [] and sessions == []


def test_formal_entry_non_retry_trusted_guard_reaches_capture_with_drill(protocol,monkeypatch,tmp_path):
    code,preflight,captures,sessions,calibrated = _formal_entry(
        monkeypatch,tmp_path,protocol,retry=False,trusted=True)
    assert code == 0 and calibrated == [500] and len(captures) == 1
    assert captures[0]['capture_clock'] is not None and captures[0]['drill'] is not None
    provenance = preflight['provenance']
    assert preflight['state'] == 'PASS' and provenance['capture_name'] == CAPTURE
    assert provenance['clock_preflight']['status'] == 'TRUSTED'
    assert provenance['timestamp_rules']['receive'].startswith('monotonic anchored UTC')


def test_monitor_calibration_failure_latches_unavailable(monkeypatch):
    time = SimulatedTime()
    clock = CaptureClock(time.source,ClockPolicy(),time.calibrate())
    clock.start()

    async def no_sleep(_seconds):
        return None
    monkeypatch.setattr(formal.asyncio,'sleep',no_sleep)
    def explode(*_args,**_kwargs):
        raise ConnectionError('route down')
    monkeypatch.setattr(formal,'public_clock_calibration',explode)
    asyncio.run(asyncio.wait_for(formal.monitor_calibration(object(),clock),2))
    assert clock.status == 'CLOCK_CALIBRATION_UNAVAILABLE' and not clock.safety_stop
    anomaly = clock.anomalies[-1]
    assert anomaly['status'] == 'CLOCK_CALIBRATION_UNAVAILABLE'
    assert anomaly['error_type'] == 'ConnectionError' and anomaly['utc_ms'] > 0
    # A later healthy recalibration cannot silently restore trust, and the
    # quality-gate input (clock_integrity_pass) is necessarily False.
    clock.update(time.calibrate())
    assert clock.status == 'CLOCK_CALIBRATION_UNAVAILABLE'
    assert clock.report(clock.sample())['clock_integrity_pass'] is False


def _drill_proof(role,symbol):
    proof = {'role':role,'symbol':symbol,'trigger_reason':'CONTROLLED_RECOVERY_DRILL',
             'old_generation':f'run:{role}:0','new_generation':f'run:{role}:1',
             'validation':'VERIFIED_DURABLE_MARKET_DATA','detected_ms':100,'reconnect_ms':110,
             'ack_ms':120,'first_valid_ms':130,'evidence_receipt':'a'*64,
             'recovery_duration_ms':30}
    if role == 'depth':
        proof['snapshot_ms'] = 125
    return proof


def test_trade_drill_requires_two_contracts_and_sealed_proof_reads_back(tmp_path):
    drill = RecoveryDrill()
    drill.begin(100)
    ready = {(symbol,'books'):{'ack_ms':1} for symbol in STAGE2_PRODUCTS}
    assert drill.targets('run:depth:0',3700,ready)
    for symbol in STAGE2_PRODUCTS:
        drill.observe(_drill_proof('depth',symbol))
    assert drill.report()['depth']['status'] == 'PASS'
    assert drill.targets('run:trade:0',3760,ready)
    symbols = sorted(STAGE2_PRODUCTS)
    drill.observe(_drill_proof('trade',symbols[0]))
    assert drill.report()['trade']['status'] != 'PASS'
    assert set(drill.report()['trade']['proofs']) == {symbols[0]}
    drill.observe(_drill_proof('trade',symbols[1]))
    report = drill.report()
    assert report['trade']['status'] == 'PASS'
    assert set(report['trade']['proofs']) == STAGE2_PRODUCTS
    # Seal the trade proof exactly as formal_audit does, then read it back
    # through verified() and the independent ledger verifier.
    audit = tmp_path/'audit'; audit.mkdir()
    evidence = tmp_path/'evidence'; evidence.mkdir()
    (evidence/'raw.json').write_bytes(b'original')
    seal(audit/'RECOVERY_PROOF_TRADE.json',report['trade'])
    assert verified(audit/'RECOVERY_PROOF_TRADE.json')['body'] == report['trade']
    digests = [sha256((evidence/'raw.json').read_bytes()).hexdigest()+'  ../evidence/raw.json',
               sha256((audit/'RECOVERY_PROOF_TRADE.json').read_bytes()).hexdigest()
               +'  RECOVERY_PROOF_TRADE.json']
    (audit/'ALETHEIA_V513_SHA256SUMS').write_text('\n'.join(digests)+'\n')
    result = verify(tmp_path)
    assert result['passed'] == 2
    assert sum(result[key] for key in ('extra','missing','failed','unsafe')) == 0
