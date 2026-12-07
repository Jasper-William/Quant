from dataclasses import replace
import json

import pytest

from dorothy.quant.micro.network import Network, NetworkFailure
from dorothy.research.microstructure.capture_session import inspect_session, run_capture, stop_session
from dorothy.research.microstructure.cli import refresh_rules
from dorothy.research.microstructure.store import CaptureBudget

from test_v51_microstructure import T, SYM, storage, msg, trade


def test_segment_rotation_continues_same_subscription_and_checks_manifest(storage):
    store, rule = storage
    clock = iter((T,T+6000))
    async def collect(write, *, receipt_id, **options):
        def frame(value):
            return replace(value,session=receipt_id+':trade:0',origin='PUBLIC')
        write(tuple(map(frame,(msg('trades-all',0), trade(400,1), trade(2500,2), trade(4500,3)))))
        assert options['continuous'] and not options['should_stop']()
        assert options['utc_deadline_ms'] == T + 6000
        return {'frames':4}
    with store.writer():
        result = run_capture(store,rules={SYM:rule},errors={},network=Network(),products=(SYM,),
                             channels=('trades-all',),seconds=6,segment_seconds=2,
                             clock=lambda: next(clock),capture_run=collect)
    assert result['status']=='COMPLETE'
    report = inspect_session(store,result['session_id'])
    assert len(report['segments'])==3
    assert len({tuple(segment['connections']) for segment in report['segment_details']})==1
    assert sum(s['frames'] for s in report['segment_details'])==4
    assert store.verify()['orphan_files']=={'bronze':0,'silver':0}
    manifest=store.folder('sessions')/result['segments'][1]['file']
    value=json.loads(manifest.read_text())
    value['body']['frames']=100
    manifest.write_text(json.dumps(value))
    with pytest.raises(ValueError,match='hash mismatch'):
        inspect_session(store)


def test_rule_timeout_retried_and_unrecoverable_rules_block_session(storage):
    store, rule = storage
    class REST:
        attempts=0
        def get(self, *args):
            self.attempts += 1
            raise NetworkFailure('PROXY_CONNECT_FAILED')
    client=REST()
    rules, errors=refresh_rules(store,client,(SYM,))
    assert not rules and client.attempts==2 and errors[SYM]=='PROXY_CONNECT_FAILED'
    with store.writer():
        result=run_capture(store,rules=rules,errors=errors,network=Network(),
                           products=(SYM,),seconds=4,segment_seconds=2,clock=lambda:T)
    assert result['status']=='BLOCKED'
    assert all(s['status']=='INTERRUPTED' for s in result['segments'])
    with pytest.raises(ValueError,match='not running'):
        stop_session(store,result['session_id'])


def test_cooperative_stop_keeps_partial_final_manifest_and_enforces_budget(storage):
    store, rule = storage
    budget=CaptureBudget(store.root,capacity=64*1024**2)
    with pytest.raises(ValueError,match='budget'):
        budget.reserve(70*1024**2)
    async def collect(write, *, receipt_id, should_stop, **_):
        active=inspect_session(store,receipt_id)
        assert active['status']=='RUNNING'
        assert stop_session(store,receipt_id)['status']=='STOP_REQUESTED'
        assert should_stop()
        return {'user_stopped':True}
    with store.writer():
        result=run_capture(store,rules={SYM:rule},errors={},network=Network(),products=(SYM,),
                           channels=('books',),seconds=4,segment_seconds=2,
                           clock=lambda:T,capture_run=collect)
    assert result['status']=='STOPPED' and len(result['segments'])==2


def test_replay_reads_older_snapshot_but_does_not_reuse_stale_book(storage):
    from dorothy.research.microstructure.paper import Order, taker
    from dorothy.research.microstructure.research import replay_events
    from test_v51_microstructure import persist, quote
    store, rule = storage
    persist(storage,msg('books',0),quote(1,1),quote(75000,2,1),quote(75200,3,2))
    order=Order(SYM,'buy',1,T+75010,100)
    events=replay_events(store,SYM,order.decision_ms,end=T+78000)
    assert taker(events,order,rule,fee_bps=5)['status']=='FILLED'
    assert taker([r for r in events if r['event_ms']>T+45000],order,rule,fee_bps=5)['status']=='NO_EXECUTABLE_BOOK'
    assert taker(events,replace(order,decision_ms=T+79000),rule,fee_bps=5)['status']=='NO_EXECUTABLE_BOOK'


def test_segment_rejects_a_frame_at_the_exclusive_deadline(storage):
    store, rule = storage
    clock = iter((T, T + 9000))

    async def collect(write, *, utc_deadline_ms, **_):
        first = msg('trades-all', 0)
        write((first, replace(first, received_ms=utc_deadline_ms)))

    with store.writer():
        result = run_capture(store, rules={SYM:rule}, errors={}, network=Network(), products=(SYM,),
                             channels=('trades-all',), seconds=6, segment_seconds=2,
                             clock=lambda: next(clock), capture_run=collect)
    assert result['status'] == 'FAILED' and result['reason'] == 'StreamFault'
    assert [row['last_received_ms'] for _, row in store.receipts()] == [T]
