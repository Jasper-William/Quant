from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import timedelta
from decimal import Decimal
from pathlib import Path
import socket
import sqlite3
from types import SimpleNamespace

import pytest

from dorothy.quant.cost import ZERO, ONE
from dorothy.research.forward.accounts import ONLINE, REFERENCE
from dorothy.research.forward.capture import Bar, Quote, DAY, opening
from dorothy.research.forward.cli import default_status, isolated_replay
from dorothy.research.forward.engine import Engine, projection
from dorothy.research.forward.ledger import EvidenceError, Ledger, checkpoint, dt
from dorothy.research.forward.protocol import activate, definition, register
from dorothy.research.forward.report import report
from dorothy.scheduler import run_task

REPO = Path(__file__).resolve().parents[2]
HASH = 'b'*64


@pytest.fixture
def study(tmp_path):
    register(REPO,tmp_path/'forward',replay=True)
    ledger = Ledger(tmp_path/'forward')
    first = dt(activate(ledger)['first_eligible_session']+'T00:00:00+00:00').date()
    clock = [opening(first)+timedelta(seconds=30)]
    engine = Engine(ledger,replay_clock=lambda:clock[0])
    return ledger,engine,first,clock


def bars(first, when, price=110, market='BTC'):
    return [Bar(market,first-DAY*k,Decimal(price if k==1 else 100),Decimal(price if k==1 else 100),
                Decimal(price if k==1 else 100),Decimal(price if k==1 else 100),Decimal(50),
                when,HASH,'REPLAY') for k in range(200,0,-1)]


def quote(when, depth=1000):
    return Quote('BTC',Decimal(100),Decimal('100.05'),Decimal(depth),Decimal(depth),
                 when-timedelta(seconds=1),when,HASH,'REPLAY')


def test_parent_hashes_and_precise_b3():
    plan, receipt = definition(REPO)
    assert receipt['activation']=='NOT_STARTED'
    assert len(plan['parent_files'])==6
    assert plan['b3']['BTC']=='0.3940137389596718764168482934'
    assert not plan['safety']['live'] and not plan['safety']['orders']
    assert plan['safety']['capital_100_gate']=='capital-v4.2-pending-muse'


def test_fresh_registration_is_immutable_and_inactive(tmp_path):
    root = tmp_path/'run'
    ident = register(REPO,root,replay=True)
    ledger = Ledger(root)
    r = report(ledger.verified())
    assert r['registration_id']==ident and r['status']=='NOT_STARTED' and r['activation'] is None
    with pytest.raises(FileExistsError):
        register(REPO,root,replay=True)
    with pytest.raises(ValueError,match='before registration'):
        activate(ledger,fixture_clock=dt(ledger.verified()[0]['event_time'])-DAY)


def test_exact_signal_and_no_network_or_real_gateway(study,monkeypatch):
    ledger,engine,day,clock = study

    def forbidden(*args,**kwargs):
        pytest.fail('offline fixture attempted a network call')

    monkeypatch.setattr(socket,'socket',forbidden)
    assert engine.close('BTC',bars(day,clock[0],price=100))=='READY'
    r = report(ledger.verified())
    assert r['market']['BTC']['decision']['target']==0 and r['strict_forward_days']==0
    assert r['verdict']=='REPLAY_ONLY' and r['live_trading']=='DISABLED'


@pytest.mark.parametrize('variant',['future','gap','wrong_provenance','naive_time'])
def test_invalid_availability_fails_closed(study,variant):
    ledger,engine,day,clock = study
    sample = bars(day,clock[0])
    with pytest.raises(ValueError):
        if variant=='future':
            sample[-1] = replace(sample[-1],received_at=clock[0]+DAY)
        if variant=='gap':
            sample[-1] = sample[-2]
        if variant=='wrong_provenance':
            sample[-1] = replace(sample[-1],provenance='PUBLIC_CAPTURE')
        if variant=='naive_time':
            sample[-1] = replace(sample[-1],received_at=clock[0].replace(tzinfo=None))
        engine.close('BTC',sample)
    assert len(ledger.verified())==2


def test_closed_calendar_warmup_and_revision_remain_frozen(study):
    ledger,engine,day,clock = study
    assert engine.close('BTC',bars(day,clock[0]))=='READY'
    before = ledger.verified()
    assert engine.close('BTC',bars(day,clock[0]))=='DUPLICATE'
    assert ledger.verified()==before
    changed = bars(day,clock[0],price=111)
    assert engine.close('BTC',changed)=='DATA_BLOCKED'
    rows = ledger.verified()
    assert rows[-1]['reason_code']=='SOURCE_REVISION'
    assert [r for r in rows if r['kind']=='decision']==[r for r in before if r['kind']=='decision']


def test_reference_open_and_bbo_distinct_partial_and_duplicates(study):
    ledger,engine,day,clock = study
    engine.close('BTC',bars(day,clock[0]))
    assert engine.paper('BTC',None)=='PENDING_FILL'
    clock[0] += timedelta(seconds=3)
    assert engine.paper('BTC',quote(clock[0],depth=1))=='OBSERVED_QUOTE'
    assert engine.paper('BTC',quote(clock[0],depth=1))=='DUPLICATE'
    clock[0] += DAY
    next_bar = bars(day+DAY,clock[0])
    next_bar[-2] = replace(next_bar[-2],open=Decimal(110),high=Decimal(110),low=Decimal(110),close=Decimal(110))
    engine.close('BTC',next_bar)
    fills = [x for x in ledger.verified() if x['kind']=='fill' and x['account_id'].endswith('/DTS-001/15')]
    assert len(fills)==2
    by = {x['payload']['track']:x for x in fills}
    assert by[REFERENCE]['payload']['after_execution_open']
    assert dt(by[REFERENCE]['event_time'])<dt(by[REFERENCE]['recorded_at'])
    assert not by[ONLINE]['payload']['after_execution_open']
    assert by[ONLINE]['reason_code']=='SIMULATED_PARTIAL_FILL'
    assert Decimal(by[ONLINE]['payload']['quantity'])==ONE
    assert Decimal(by[ONLINE]['payload']['fee'])==Decimal('0.150075')
    assert all(state.book.cash>=0 and state.book.quantity>=0 for state in projection(ledger.verified()).values())


def test_no_late_or_predecision_fills(study):
    ledger,engine,day,clock = study
    engine.close('BTC',bars(day,clock[0]))
    with pytest.raises(ValueError):
        engine.paper('BTC',quote(clock[0]))
    clock[0] += timedelta(minutes=16)
    with pytest.raises(ValueError):
        engine.paper('BTC',quote(clock[0]))
    assert engine.paper('BTC',None)=='EXECUTION_UNAVAILABLE'
    assert engine.paper('BTC',None)=='DUPLICATE'
    assert not [r for r in ledger.verified() if r['kind']=='fill']


def test_cross_day_restart_does_not_reconstruct_missed_sessions(study):
    ledger,engine,day,clock = study
    engine.close('BTC',bars(day,clock[0]))
    clock[0] += DAY*3
    recovered = Engine(ledger,replay_clock=lambda:clock[0])
    future = bars(day+DAY*3,clock[0])
    i = -4
    future[i] = replace(future[i],open=Decimal(110),high=Decimal(110),low=Decimal(110),close=Decimal(110))
    recovered.close('BTC',future)
    r = report(ledger.verified())
    assert r['major_gaps']>=2 and r['market']['BTC']['days']==0
    assert not [x for x in ledger.verified() if x['kind']=='fill']


def test_replay_reconciles_with_backup_and_no_duplicate_weekly_flows(tmp_path):
    root = tmp_path/'replay'
    ident = register(REPO,root,replay=True)
    ledger = Ledger(root)
    result = isolated_replay(ledger,ident)
    assert result['virtual_account_count']==34
    rows = ledger.verified()
    values = report(rows)
    assert values['market']['BTC']['days']==3 and values['strict_forward_days']==0
    assert all(r['metrics']['net_return']==0 for r in values['accounts'] if r['strategy']=='Cash' and r['metrics'])
    flows = [x for x in rows if x['kind']=='cashflow']
    assert len({x['key'] for x in flows})==len(flows)
    for track in (ONLINE,REFERENCE):
        group = [r['contributions'] for r in values['accounts'] if
                 r['track']==track and r['group']=='MATCHED_WEEKLY']
        assert len(group)==3 and len(set(group))==1
    anchor = ledger.backup(tmp_path/'restore')
    assert Ledger(tmp_path/'restore').verified(anchor)==rows


def test_transaction_rollback_and_concurrent_idempotency(study):
    ledger,_,_,_ = study
    at = dt(ledger.verified()[-1]['recorded_at'])
    with pytest.raises(RuntimeError):
        with ledger.transaction(recorded_at=at) as tx:
            tx.add('rollback','noop',at,{})
            raise RuntimeError('abort')
    assert not any(x['key']=='rollback' for x in ledger.verified())

    def attempt(_):
        with ledger.transaction(recorded_at=at) as tx:
            tx.add('same','fixture_event',at,{'fixed':True})

    with ThreadPoolExecutor(max_workers=4) as pool:
        list(pool.map(attempt,range(8)))
    assert sum(x['key']=='same' for x in ledger.verified())==1
    with pytest.raises(EvidenceError,match='idempotency'):
        with ledger.transaction(recorded_at=at) as tx:
            tx.add('same','fixture_event',at,{'fixed':False})


@pytest.mark.parametrize('sql',["DELETE FROM events WHERE seq=2","UPDATE events SET body='{}' WHERE seq=2"])
def test_anchor_detects_truncation_or_historical_tampering(study,sql):
    ledger,_,_,_ = study
    anchor = checkpoint(ledger.verified())
    with sqlite3.connect(ledger.path) as db:
        db.execute(sql)
    with pytest.raises(EvidenceError):
        ledger.verified(anchor)


def test_schedule_disabled_without_touching_root(tmp_path):
    settings = SimpleNamespace(home=tmp_path,config={'scheduler':{}})
    assert run_task(settings,'forward')=={'status':'DISABLED'}
    assert not list(tmp_path.iterdir())
    assert default_status(tmp_path)['status']=='NOT_STARTED'


def test_forward_read_api_explicit_auth_bounds_and_no_write(settings):
    from fastapi.testclient import TestClient
    from dorothy.api import create_app

    settings.secrets['DOROTHY_API_TOKEN'] = 'fixture-v50-read-only'
    api = TestClient(create_app(settings),base_url='http://127.0.0.1')
    headers = {'Authorization':'Bearer fixture-v50-read-only'}
    url = '/research/forward/status'
    assert api.get(url).status_code==401
    assert api.get(url+'?limit=181',headers=headers).status_code==422
    assert api.get(url+'?live=true',headers=headers).status_code==422
    assert api.post(url,headers=headers).status_code==405
    data = api.get(url,headers=headers).json()['data']
    assert not data['scheduled'] and data['status']=='NOT_STARTED' and not data['accounts']
    settings.secrets['DOROTHY_TERMINAL_PASSWORD'] = 'fixture-v50-same-origin'
    assert api.post('/terminal/session',headers={'Origin':'http://127.0.0.1'},
                    json={'password':'fixture-v50-same-origin'}).status_code==200
    assert api.get(url).status_code==200
    assert api.get(url,headers={'Origin':'https://example.invalid'}).status_code==401


def test_formal_arm_has_no_t0_until_qualified_primary(tmp_path,monkeypatch):
    from hashlib import sha256
    from dorothy.research.forward import engine as implementation
    from dorothy.research.forward.ledger import digest, now, private_root, stamp

    root = tmp_path/'test-formal-boundary'
    ledger = Ledger(root,create=True)
    registered = now()
    plan,receipt = definition(REPO)
    material = {'study':plan['study'],'definition':plan,'mode':'FORWARD','registered_at':stamp(registered),
                'code_sha':'c'*40,'config_hash':receipt['definition_sha256']}
    context = {'registration_id':digest(material),'code_sha':material['code_sha'],
               'config_hash':material['config_hash']}
    with ledger.transaction(recorded_at=registered,context=context) as tx:
        tx.add('registered','registration',registered,material)
    armed = activate(ledger)
    assert armed['activated_at'] is None and report(ledger.verified())['activation'] is None
    with pytest.raises(ValueError,match='override'):
        Engine(ledger,replay_clock=lambda:registered)
    first = dt(armed['first_eligible_session']+'T00:00:00+00:00').date()+DAY
    at = opening(first)+timedelta(seconds=50)
    monkeypatch.setattr(implementation,'now',lambda:at)
    engine = Engine(ledger)
    content = b'synthetic formal-boundary fixture only'
    raw_hash = sha256(content).hexdigest()
    raw_folder = private_root(root/'raw',create=True)
    from dorothy.research.forward.ledger import exclusive_bytes
    exclusive_bytes(raw_folder/raw_hash,content)
    fixture = lambda market: [replace(b,provenance='PUBLIC_CAPTURE',raw_hash=raw_hash)
                               for b in bars(first,at,market=market)]
    assert engine.close('ETH',fixture('ETH'))=='AWAITING_PRIMARY'
    assert engine.close('BTC',fixture('BTC'))=='READY'
    state = report(ledger.verified())
    assert state['activation']['first_eligible_session']==str(first)
    assert state['activation']['activated_at']==stamp(at) and state['strict_forward_days']==0
    assert state['verdict']=='COLLECTING'
    receipt = ledger.backup(tmp_path/'restored-formal-fixture')
    Ledger(tmp_path/'restored-formal-fixture').verified(receipt)
    (raw_folder/raw_hash).write_bytes(b'changed')
    with pytest.raises(EvidenceError,match='raw evidence'):
        ledger.verified()


def test_bounded_retries_and_reverse_clock(study):
    ledger,engine,_,clock = study
    for _ in range(10):
        assert engine._claim('BTC','decision')
        assert not engine._claim('BTC','decision')
        clock[0] += timedelta(seconds=31)
    assert not engine._claim('BTC','decision')
    clock[0] -= DAY
    with pytest.raises(EvidenceError,match='backwards'):
        engine._claim('ETH','decision')


def test_supervisor_forward_budget_runs_independent_of_busy_default_tasks(settings,monkeypatch):
    from dorothy import scheduler

    events = []

    class Worker:
        terminated = False

        def poll(self):
            return None

        def kill(self):
            self.terminated = True

        def wait(self,timeout):
            assert self.terminated and timeout==5

    def spawn(*args, **kwargs):
        events.append((args,kwargs))
        return Worker()

    monkeypatch.setenv('FRED_API_KEY','fixture-must-not-enter-worker-environment')
    monkeypatch.setattr(scheduler.subprocess,'Popen',spawn)
    settings.config['scheduler']['forward_enabled'] = True
    supervisor = scheduler.Supervisor(settings)
    supervisor.step_forward(1)
    assert events and events[0][0][0][-1]=='forward'
    assert 'FRED_API_KEY' not in events[0][1]['env']
    process = supervisor.forward_active[0]
    supervisor.step_forward(2)
    assert len(events)==1 and not process.terminated
    supervisor.step_forward(100)
    assert len(events)==1 and process.terminated and supervisor.forward_active is None
    with settings.read_db() as db:
        assert 'TIMEOUT' in db.execute(
            "select value from state where key='forward_scheduler_task'").fetchone()[0]
