import asyncio
import json
from contextlib import asynccontextmanager, contextmanager
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest

from dorothy.quant.micro.network import Network
from dorothy.quant.micro.okx import Observation
from dorothy.research.microstructure import formal, formal_binding
from dorothy.research.microstructure.capture_policy import GIB, STAGE2_PRODUCTS, STAGE2_SESSION
from dorothy.research.microstructure.capture_session import capture_profile, inspect_session, run_capture, seal, verified
from dorothy.research.microstructure.feed import FORMAL_CHANNELS, CaptureSettings, capture
from dorothy.research.microstructure.store import canonical, checksum, read, silver_rows

from test_v51_microstructure import SYM, T, instrument, msg, storage, trade
from test_v513_stage2_preflight import swaps

REVISION = 'a'*40


@pytest.fixture
def protocol(tmp_path, monkeypatch):
    parent = tmp_path/'parent.json'
    parent.write_bytes(canonical({'version':'PARENT','min_samples':240,'min_utc_day_blocks':14}))
    runner = tmp_path/'runner.py'
    runner.write_text('# fixture\n')
    path = tmp_path/formal_binding.PROTOCOL_FILE
    doc = {'version':formal_binding.PROTOCOL, 'decision_id':formal_binding.DECISION,
           'decision_date_utc':'2026-12-17', 'protocol_status':'FROZEN',
           'supersedes':{'version':formal_binding.SUPERSEDED_PROTOCOL,
                         'decision_id':formal_binding.SUPERSEDED_DECISION,
                         'protocol_file':formal_binding.SUPERSEDED_PROTOCOL_FILE,
                         'protocol_sha256':formal_binding.SUPERSEDED_PROTOCOL_SHA256,
                         'status':'SUPERSEDED','reason':'fixture'},
           'parent_protocol':{'version':'PARENT','file':'configs/v5.1/protocol.json',
                              'file_sha256':checksum(parent.read_bytes())},
           'min_samples':240,'min_utc_day_blocks':14,
           'window_rule':json.loads(json.dumps(formal_binding.WINDOW_RULE)),
           'preregistration_valid':False,
           'registration_status':formal_binding.REGISTRATION_STATUS,
           'confirmatory_research_admission':'BLOCKED'}
    rulings = tmp_path/'registry'/'rulings'
    devices = tmp_path/'registry'/'devices'
    rulings.mkdir(parents=True); devices.mkdir(parents=True)
    trigger = rulings/'mm03a-v1.1.0-validation-trigger.json'
    record = {'decision_id':formal_binding.DECISION,
              'protocol_version':formal_binding.PROTOCOL,
              'trigger_event':formal_binding.TRIGGER_EVENT,
              'qualified_device':'macbook-air',
              'qualification_accepted_at_utc':'2026-12-18T03:00:00+00:00',
              'device_registered_qualified_at_utc':'2026-12-18T04:00:00+00:00',
              'validation_start_utc':'2026-12-18T00:00:00+00:00',
              'ruling_reference':'registry/rulings/2026-12-17-protocol-refreeze.md',
              'registered_by':'fixture'}
    trigger.write_text(json.dumps(record))
    device = devices/'macbook-air.json'
    device.write_text(json.dumps({'device_id':'macbook-air','qualification':'qualified',
                                  'qualified_at':'2026-12-18T04:00:00+00:00'}))

    def rewrite(pin=True):
        path.write_bytes(canonical(doc))
        digest = checksum(path.read_bytes())
        if pin:
            monkeypatch.setattr(formal_binding,'PROTOCOL_SHA256',digest)
        return digest

    digest = rewrite()
    return SimpleNamespace(path=path, parent=parent, runner=runner, doc=doc, rewrite=rewrite, digest=digest,
                           trigger=trigger, record=record, device=device,
                           runner_digest=checksum(runner.read_bytes()))


def bind(protocol, digest=None, **overrides):
    arguments = {'revision':REVISION,'runner':protocol.runner,'runner_digest':protocol.runner_digest,
                 'raw_allowed':True,'trigger_record':protocol.trigger} | overrides
    return formal_binding.load_binding(protocol.path,digest or protocol.digest,protocol.parent,**arguments)


def test_frozen_protocol_raw_only_and_runner_identity(protocol):
    result = bind(protocol)
    assert result['preregistration_valid'] is False and result['confirmatory_research_admission']=='BLOCKED'
    assert result['capture_purpose']=='RAW_MARKET_DATA_CAPTURE'
    with pytest.raises(ValueError,match='MM03_RAW_CAPTURE_FORBIDDEN'):
        bind(protocol,raw_allowed=False)
    with pytest.raises(ValueError,match='MM03_RUNNER_IDENTITY_MISMATCH'):
        bind(protocol,runner_digest='0'*64)


def test_modified_protocol_and_untrusted_digest_are_rejected(protocol):
    with pytest.raises(ValueError,match='MM03_PROTOCOL_SHA_MISMATCH'):
        bind(protocol,'0'*64)
    protocol.path.write_bytes(protocol.path.read_bytes()+b' ')
    with pytest.raises(ValueError,match='MM03_PROTOCOL_SHA_MISMATCH'):
        bind(protocol)
    with pytest.raises(ValueError,match='MM03_PROTOCOL_SHA_MISMATCH'):
        bind(protocol,checksum(protocol.path.read_bytes()))


@pytest.mark.parametrize(('edit','code'), [
    (lambda doc:doc.pop('decision_id'),'MM03_PROTOCOL_FIELDS_INVALID'),
    (lambda doc:doc['window_rule']['splits'][1].update(calendar_days=13),'MM03_WINDOW_RULE_MISMATCH'),
    (lambda doc:doc['window_rule']['splits'][2].update(calendar_days=27),'MM03_WINDOW_RULE_MISMATCH'),
    (lambda doc:doc['window_rule'].update(trigger_event='MANUAL_DATE'),'MM03_WINDOW_RULE_MISMATCH'),
    (lambda doc:doc['supersedes'].update(protocol_sha256='0'*64),'MM03_IDENTITY_MISMATCH'),
    (lambda doc:doc.update(registration_status='PREREGISTERED'),'MM03_PREREGISTRATION_STATUS_MISMATCH'),
    (lambda doc:doc.update(preregistration_valid=True),'MM03_PREREGISTRATION_STATUS_MISMATCH'),
    (lambda doc:doc.update(confirmatory_research_admission='PASS'),'MM03_PREREGISTRATION_STATUS_MISMATCH'),
    (lambda doc:doc.update(min_samples=1),'MM03_PARENT_PROTOCOL_MISMATCH'),
    (lambda doc:doc.update(unexpected_key=1),'MM03_PARENT_PROTOCOL_MISMATCH'),
])
def test_protocol_structure_rejected_even_with_matching_fixture_hash(protocol,edit,code):
    edit(protocol.doc)
    with pytest.raises(ValueError,match=code):
        bind(protocol,protocol.rewrite())


@pytest.mark.parametrize('offline',[False,True])
def test_formal_cli_starts_without_route_evidence(protocol, monkeypatch, tmp_path, capsys, offline):
    # Wave2 001: the non-retry formal entry now passes the same clock guard,
    # macOS environment gate and rule-evidence standard as --retry-01.
    monkeypatch.setattr(formal,'verify_revision',lambda *_: None)
    monkeypatch.setattr(formal,'check_other_collectors',lambda: None)
    monkeypatch.setattr(formal,'check_paper_processes',lambda: None)
    monkeypatch.setattr(formal,'CONFIG',protocol.parent)
    monkeypatch.setattr(formal,'Settings',lambda **_:SimpleNamespace(storage=tmp_path))
    (tmp_path/'metadata').mkdir()
    monkeypatch.setattr('dorothy.research.microstructure.store.shutil.disk_usage',
                        lambda _:SimpleNamespace(free=50*GIB))

    @contextmanager
    def mac_environment():
        yield {'power':'AC','timed_service':'RUNNING','recent_ntp_observed':True,
               'sleep_protection':'PROCESS_ASSERTIONS_VERIFIED','paper':'NO_ACTIVE_PROCESS'}
    monkeypatch.setattr(formal,'mac_clock_environment',mac_environment)

    def time_response(*_):
        if offline:
            raise httpx.ConnectTimeout('test credential should stay private')
        return {'status':'OBSERVED','rtt_ms':12000,'estimated_server_minus_local_ms':5000}

    rules = {symbol:SimpleNamespace(digest='a'*64) for symbol in STAGE2_PRODUCTS}
    monkeypatch.setattr(formal,'refresh_rules',lambda *_: (rules,{}))

    class GuardedClock:
        status = 'TRUSTED'
        safety_stop = False
        policy = SimpleNamespace(recalibrate_seconds=60)
        anchor = SimpleNamespace()
        def __init__(self,*_): pass
        def sample(self,poll=False): return SimpleNamespace()
        def utc_ms(self,_reading): return T
        def availability_ms(self): return T
        def metadata(self): return {'version':'fixture'}
        def start(self): return T
        def report(self,_reading):
            return {'clock_integrity_pass':True,'status':'TRUSTED','anomalies':[],
                    'timeline':[],'calibrations':[],'wall_seconds':7200,
                    'monotonic_seconds':7200}
    monkeypatch.setattr(formal,'ClockSource',lambda: object())
    monkeypatch.setattr(formal,'CaptureClock',GuardedClock)
    monkeypatch.setattr(formal,'public_clock_calibration',
                        lambda *a,**k:{'status':'TRUSTED','offset_ms':100,
                                       'uncertainty_ms':11,'samples':[],
                                       'calibration_id':'d'*64})

    monitored = []

    async def collect(_consume, **options):
        monitored.append(options)
        return {'frames':0, 'reconnects':1,'written_frames':0}

    monkeypatch.setattr(formal,'clock_snapshot',time_response)
    monkeypatch.setattr(formal,'capture',collect)
    cli = ['--release-sha',REVISION,'--runner-sha256',checksum(Path(formal.__file__).read_bytes()),
           '--protocol-file',str(protocol.path),'--protocol-sha256',protocol.digest,
           '--settings-home',str(tmp_path)]
    # Formal capture is BLOCKED before the validation trigger is registered.
    assert formal.main(cli)==2 and monitored==[]
    # Explicit qualification rehearsal may run before the trigger.
    assert formal.main(cli+['--qualification-rehearsal'])==2
    assert len(monitored)==1
    rehearsal_preflight, = tmp_path.glob('aletheia-v513-formal/*/audit/preflight.json')
    rehearsal = verified(rehearsal_preflight)['body']['provenance']
    assert rehearsal['capture_name']==formal_binding.REHEARSAL
    assert rehearsal['capture_mode']=='QUALIFICATION_REHEARSAL'
    assert rehearsal['protocol_binding']['window_status']=='NOT_TRIGGERED'
    assert rehearsal['protocol_binding']['windows'] is None
    # After the trigger record exists, formal capture proceeds.
    assert formal.main(cli+['--trigger-record',str(protocol.trigger)])==2
    assert len(monitored)==2 and monitored[1]['seconds']==7200
    assert monitored[1]['capture_clock'] is not None and monitored[1]['drill'] is not None
    preflight = next(path for path in tmp_path.glob('aletheia-v513-formal/*/audit/preflight.json')
                     if verified(path)['body']['provenance']['capture_name']==formal_binding.CAPTURE)
    result = verified(preflight)['body']
    assert result['state']=='PASS'
    assert all(result['provenance'][key]==value for key,value in formal_binding.NETWORK_ROUTE.items())
    assert result['provenance']['clock_preflight']['status']=='TRUSTED'
    assert result['provenance']['timestamp_rules']['receive'].startswith('monotonic anchored UTC')
    summary = json.loads(capsys.readouterr().out.splitlines()[-1])
    assert summary['raw_capture_status']==summary['session_status']=='NO_DATA'
    assert summary['NETWORK_ROUTE_AUDIT']=='WAIVED_BY_USER'
    assert summary['clock_integrity_pass'] and not summary['recovery_drill_pass']
    assert not summary['research_data_quality_pass']
    assert 'credential' not in preflight.read_text()

@pytest.mark.parametrize('corrupt',[None,'limit','route'])
def test_bound_start_plan_is_validated_and_frozen_before_feed(protocol,monkeypatch,swaps,corrupt):
    store,rules = swaps
    monkeypatch.setattr('dorothy.research.microstructure.store.shutil.disk_usage',
                        lambda _:SimpleNamespace(free=35*GIB))
    cfg = CaptureSettings()
    binding = bind(protocol)
    profile = capture_profile(cfg,STAGE2_SESSION,STAGE2_PRODUCTS,FORMAL_CHANNELS,120)
    provenance = {'capture_name':formal_binding.CAPTURE,'protocol_binding':binding,
                  'runner_sha256':binding['runner_sha256'],'release_commit':REVISION,
                  'capture_config':profile} | formal_binding.NETWORK_ROUTE
    if corrupt=='limit':
        profile['limits']['max_files'] -= 1
    if corrupt=='route':
        provenance['NETWORK_ROUTE_AUDIT'] = 'PASS'
    plans = []

    async def collector(_write, **options):
        path, = store.folder('sessions').glob('*.start.json')
        observed = verified(path)
        plans.append(observed)
        assert observed['body']['provenance']['protocol_binding']==binding
        assert options['utc_deadline_ms']==observed['body']['deadline_ms']==T+7200000
        with pytest.raises(ValueError,match='immutable'):
            seal(path,{'replace':True})
        return {'frames':0}

    args = dict(rules=rules,errors={},network=Network(),seconds=7200,products=STAGE2_PRODUCTS,
                channels=FORMAL_CHANNELS,limits=STAGE2_SESSION,cfg=cfg,provenance=provenance,
                clock=lambda:T,capture_run=collector)
    with store.writer():
        if corrupt:
            with pytest.raises(ValueError,match='MM03_SESSION_PLAN_MISMATCH'):
                run_capture(store,**args)
            assert not plans and not list(store.folder('sessions').glob('*.start.json'))
            return
        result = run_capture(store,**args)
    recovered = inspect_session(store,result['session_id'])
    assert recovered['start_sha256']==plans[0]['sha256']
    assert recovered['plan']==plans[0]['body']
    assert 'secret' not in canonical(recovered['plan']).decode()


def test_late_rule_receipt_preserves_unknown_earlier_market_rows(protocol,monkeypatch,swaps):
    store, _ = swaps
    monkeypatch.setattr('dorothy.research.microstructure.store.shutil.disk_usage',
                        lambda _:SimpleNamespace(free=35*GIB))
    cfg = CaptureSettings()
    recorded = T+2000
    row = instrument()
    payload = canonical({'data':[row]})
    observation = Observation('https://www.okx.com/api/v5/public/instruments',
        datetime.fromtimestamp(recorded/1000,timezone.utc),checksum(payload),(row,),payload)
    binding = bind(protocol)
    provenance = {'capture_name':formal_binding.CAPTURE,'protocol_binding':binding,
                  'runner_sha256':binding['runner_sha256'],'release_commit':REVISION,
                  'capture_config':capture_profile(cfg,STAGE2_SESSION,STAGE2_PRODUCTS,FORMAL_CHANNELS,120)
                  } | formal_binding.NETWORK_ROUTE

    async def collector(writer, **_):
        writer((replace(msg('trades-all',0),origin='PUBLIC'),))
        initial_files = writer.budget.files
        digest = writer.record_rule(SYM, observation)
        assert store.rule(digest).receipt_ms==recorded and writer.budget.files==initial_files+1
        writer(tuple(replace(frame,origin='PUBLIC') for frame in (trade(1500,1),trade(2200,2))))
        return {'frames':3,'written_frames':3,'recovered_rule_receipts':{SYM:digest}}

    with store.writer():
        result = run_capture(store,rules={},errors={},network=Network(),seconds=7200,products=STAGE2_PRODUCTS,
            channels=FORMAL_CHANNELS,limits=STAGE2_SESSION,cfg=cfg,provenance=provenance,
            clock=iter((T,T+7_200_000)).__next__,capture_run=collector)
    assert result['status']=='PARTIAL'
    assert store.verify(frame_counts=True)['frame_counts']=={'public_frames':3}
    observations = {}
    for _, receipt in store.receipts():
        for event in silver_rows(read(store.folder('silver'),'.parquet',receipt['silver'])):
            if event['kind']=='trade':
                observations[event['event_ms']] = event['status'],event.get('rule_sha')
    available = result['capture']['recovered_rule_receipts'][SYM]
    assert observations=={T+1500:('PIT_UNPROVEN',None),T+2200:('VERIFIED',available)}


def test_public_feed_retries_after_recording_formal_recovery_timeout():
    from time import monotonic

    attempts = []
    control = []
    started = monotonic()

    @asynccontextmanager
    async def unavailable(url):
        attempts.append(url)
        raise ConnectionResetError()
        yield

    def collect(frames):
        control.extend(json.loads(frame.raw) for frame in frames)

    async def run():
        return await asyncio.wait_for(capture(collect, connector=unavailable,
            seconds=7200, clock=lambda:T+int((monotonic()-started)*1000),
            receipt_id='route-waiver', products=STAGE2_PRODUCTS, channels=FORMAL_CHANNELS,
            continuous=True, limits=STAGE2_SESSION, utc_deadline_ms=T+7_200_000,
            storage_guard=lambda:None, should_stop=lambda:monotonic()-started > .75,
            settings=CaptureSettings(recovery_seconds=.05,max_attempts=2)), 3)

    result = asyncio.run(run())
    assert len(attempts) >= 9 and result['user_stopped'] and not result['feed_failed']
    assert result['open_gaps']==6
    assert all(gap['gap_classification']=='OPEN' and gap['recovery_deadline_exceeded']
               and gap['gap_end_ms'] is None for gap in result['recovery_gaps'])
    assert sum(record.get('capture_status')=='FEED_RECOVERY_DEADLINE' for record in control)==6


def test_unrestricted_network_preserves_tls_and_existing_system_proxy(monkeypatch):
    from dorothy.quant.micro import network

    monkeypatch.setattr(network,'getproxies',lambda:{'https':'http://127.0.0.1:1234'})
    selected = Network(proxy_mode='system', allow_direct_fallback=True)
    assert selected.route('rest')==selected.route('websocket')=='http://127.0.0.1:1234'
    assert selected.verify_tls
    monkeypatch.setattr(network,'getproxies',lambda:{})
    assert selected.route('rest') is None and selected.route('websocket') is None


def test_prior_mm03_start_blocks_repeat_and_old_manifest_is_compatible(tmp_path):
    sessions = tmp_path/'fixture'/'evidence'/'sessions'
    sessions.mkdir(parents=True)
    seal(sessions/'old.start.json',{'provenance':{'release_commit':REVISION}})
    formal.ensure_new_capture(tmp_path)
    seal(sessions/'new.start.json',{'provenance':{'capture_name':formal_binding.CAPTURE}})
    with pytest.raises(ValueError,match='MM03_FORMAL_CAPTURE_ALREADY_STARTED'):
        formal.ensure_new_capture(tmp_path)


def test_missing_protocol_file_rejected(protocol, tmp_path):
    with pytest.raises(ValueError,match='MM03_PROTOCOL_FILE_INVALID'):
        formal_binding.load_binding(tmp_path/'absent'/formal_binding.PROTOCOL_FILE,protocol.digest,
            protocol.parent,revision=REVISION,runner=protocol.runner,
            runner_digest=protocol.runner_digest,raw_allowed=True,
            trigger_record=protocol.trigger)


def test_untriggered_formal_blocked_rehearsal_allowed(protocol, tmp_path):
    missing = tmp_path/'absent-registry'/'rulings'/'mm03a-v1.1.0-validation-trigger.json'
    with pytest.raises(ValueError,match='MM03_VALIDATION_NOT_TRIGGERED'):
        bind(protocol,trigger_record=missing)
    result = bind(protocol,trigger_record=missing,require_trigger=False)
    assert result['window_status']=='NOT_TRIGGERED' and result['windows'] is None
    assert result['validation_start_utc'] is None and result['trigger_record'] is None


def test_triggered_windows_computed_from_anchor(protocol):
    result = bind(protocol)
    assert result['window_status']=='TRIGGERED'
    assert result['validation_start_utc']=='2026-12-18T00:00:00+00:00'
    windows = result['windows']
    assert windows['Training']=={'start_utc':'2026-12-04T00:00:00+00:00',
        'end_utc_exclusive':'2026-12-18T00:00:00+00:00','calendar_days':14}
    assert windows['Validation']=={'start_utc':'2026-12-18T00:00:00+00:00',
        'end_utc_exclusive':'2027-01-01T00:00:00+00:00','calendar_days':14}
    assert windows['Holdout']=={'start_utc':'2027-01-01T00:00:00+00:00',
        'end_utc_exclusive':'2027-01-29T00:00:00+00:00','calendar_days':28}
    assert result['preregistration_valid'] is False
    assert result['preregistration_status']==formal_binding.REGISTRATION_STATUS


def test_trigger_record_invalid_variants_rejected(protocol):
    record = dict(protocol.record, validation_start_utc='2026-12-19T00:00:00+00:00')
    protocol.trigger.write_text(json.dumps(record))
    with pytest.raises(ValueError,match='MM03_TRIGGER_RECORD_INVALID'):
        bind(protocol)
    protocol.trigger.write_text(json.dumps(protocol.record))
    protocol.device.write_text(json.dumps({'device_id':'macbook-air',
        'qualification':'unqualified','qualified_at':None}))
    with pytest.raises(ValueError,match='MM03_TRIGGER_RECORD_INVALID'):
        bind(protocol)


def test_committed_protocol_file_matches_binding(protocol, monkeypatch):
    root = Path(__file__).resolve().parents[1]
    committed = root/'configs'/formal_binding.PROTOCOL_FILE
    digest = checksum(committed.read_bytes())
    assert digest=='254de246f71d92e92d087457a83bc223642a25cc224596af4015506d81354a1c'
    monkeypatch.setattr(formal_binding,'PROTOCOL_SHA256',digest)
    result = formal_binding.load_binding(committed,digest,
        root/'configs'/'v5.1'/'protocol.json',revision=REVISION,
        runner=protocol.runner,runner_digest=protocol.runner_digest,
        raw_allowed=True,trigger_record=protocol.trigger)
    assert result['protocol_version']=='MM03-A-V1.1.0'
    assert result['decision_id']=='ALETHEIA-MM03A-REFREEZE-2026-12-17'
