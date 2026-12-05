from datetime import timedelta
from decimal import Decimal
import sqlite3

import httpx
import pytest

from dorothy.quant.micro.book import estimate, maintenance, Position
from dorothy.quant.micro.entries import EVENT, STATE, entry
from dorothy.quant.micro.models import Leg, Limits, Quote
from dorothy.quant.micro.okx import DemoJournal, PublicOKX, historical_funding, isolated_rule
from dorothy.quant.micro.policy import cost_preflight, leverage_state
from dorothy.quant.micro.research import Bar
from dorothy.quant.micro.session import Engine, State
from dorothy.quant.micro.store import Ledger, canonical

from test_micro_quant import BTC, ETH, PERP, START, command, config, instrument, leg, quote, reason, setup


def test_capital_policy_all_venues_rejects_only_identified_budget(tmp_path):
    for budget in (100, 200, 300):
        ledger = Ledger(tmp_path/f'{budget}.sqlite3')
        command(ledger,'account','configure',0,config() | {'initial_cny':str(budget)})
        command(ledger,'rule','rule',0,instrument())
        command(ledger,'session','start',0,{'mode':'AUTO','purpose':'REPLAY','limits':{'warmup_quotes':1}})
        command(ledger,'quote','quote',1,quote(second=1))
        result = command(ledger,'alloc','allocate',2,{'gross_fraction':'0.3','signals':[{
            'instrument':BTC,'strategy':'candidate','direction':'LONG','available_at':START.isoformat(),
            'observed_at':START.isoformat(),'hold_minutes':5,'evidence':'fixture','quality':'VERIFIED',
        }]})
        report = result[1][0]
        if budget == 100:
            assert report['rejections'][0]['reason'] == 'CAPITAL_100_ORIGINAL_POLICY_MISSING'
        else:
            assert report['decision'] == 'ALLOW'
        assert ledger.validate()['status'] == 'PASS'


def test_legacy_pending_100_order_replayed_but_never_fills_after_upgrade(tmp_path):
    ledger = Ledger(tmp_path/'cutover.sqlite3')
    original = State()
    with ledger.connect(write=True) as db:
        for n, (action, body) in enumerate([
            ('configure', config() | {'initial_cny':'100'}),
            ('rule', instrument()),
            ('start', {'mode':'MANUAL','purpose':'REPLAY','limits':{'warmup_quotes':1}}),
            ('quote', quote(second=3)),
            ('reserve', {'legs':[leg(notional='8')]}),
        ]):
            stamp = START+timedelta(seconds=n)
            ident = f'legacy-{n}'
            original, flows = Engine(original,stamp,hardened=False).apply(ident, action, body)
            db.execute('INSERT INTO events(id,utc,action,payload,flows,session,projection) VALUES(?,?,?,?,?,?,?)',
                       (ident,stamp.isoformat(),action,canonical(body),canonical(flows),
                        original.session.id if original.session else None,canonical(original)))
    assert original.account.orders
    assert ledger.validate()['status'] == 'PASS'
    state, flows, _ = command(ledger,'first-v42','quote',5,quote(second=5))
    assert not state.account.orders and not state.account.positions
    assert [x['reason'] for x in flows] == ['CAPITAL_100_ORIGINAL_POLICY_MISSING']
    assert flows[0]['flow_id'] == 'first-v42:1'
    assert Ledger(ledger.path).validate()['ending_cash'] == Decimal(25)


@pytest.mark.parametrize('price, expected',[('95','START_EQUITY_LOSS_CIRCUIT'),('105','START_EQUITY_PROFIT_CIRCUIT')])
def test_circuit_exact_uses_net_equity_and_stays_latched(tmp_path, price, expected):
    ledger = Ledger(tmp_path/'ledger.sqlite3')
    setup(ledger,limits={'session_loss':'0.5','circuit':{'version':'test-policy-v1','evidence':'fixture',
                               'start_loss':'0.02','profit_limit':'0.0196'}})
    command(ledger,'entry','reserve',2,{'legs':[leg()]})
    command(ledger,'fill','quote',3,quote(second=3))
    state, flows, _ = command(ledger,'move','quote',4,quote(second=4,bid=price,ask=price))
    assert state.session.reason == expected and state.account.positions
    assert next(x for x in flows if x['type']=='CIRCUIT')['version']=='test-policy-v1'
    assert reason(command(Ledger(ledger.path),'late-resume','resume',4)) == 'RESUME_PREFLIGHT_FAILED'
    assert ledger.validate()['status'] == 'PASS'


def test_funding_actual_never_inferred_and_gap_no_ambiguous_debit(tmp_path):
    ledger = Ledger(tmp_path/'funding.sqlite3')
    setup(ledger,rule_keys=(PERP,))
    command(ledger,'entry','reserve',2,{'legs':[leg(PERP,notional='10')]})
    command(ledger,'fill','quote',3,quote(PERP,3))
    when = START+timedelta(hours=8)
    item={'instrument':PERP,'settled_at':when.isoformat(),'available_at':when.isoformat(),
          'mark':'100','rate':'-0.01','source':'test funding'}
    assert reason(ledger.command('forecast','funding',item|{'kind':'INDICATIVE'},at=when)) == 'FINAL_FUNDING_REQUIRED'
    result=ledger.command('final','funding',item|{'kind':'FINAL'},at=when)
    assert result[0].account.funding == Decimal('0.1')
    assert result[1][-1]['unapplied'] == 0
    assert ledger.validate()['status']=='PASS'
    record = historical_funding('BTC-USDT-SWAP', {
        'instId':'BTC-USDT-SWAP','instType':'SWAP','fundingTime':str(int(START.timestamp()*1000)),
        'fundingRate':'0.0005','realizedRate':'',
    }, when)
    assert record['actual_rate'] is None and record['predicted_rate'] == Decimal('0.0005')
    assert record['known_at'] is None


def test_native_contract_tiers_units_and_quote_only_client(tmp_path):
    key='OKX:PERP:BTC-USDT-SWAP'
    rules=isolated_rule('BTC-USDT-SWAP',
        {'instId':'BTC-USDT-SWAP','instType':'SWAP','ctType':'linear','settleCcy':'USDT',
         'ctValCcy':'BTC','ctVal':'0.01','ctMult':'1','lotSz':'1','minSz':'1','tickSz':'0.01'},
        [{'instFamily':'BTC-USDT','tier':'1','minSz':'0','maxSz':'10','maxLever':'20','imr':'0.05','mmr':'0.02'},
         {'instFamily':'BTC-USDT','tier':'2','minSz':'10','maxSz':'50','maxLever':'10','imr':'0.1','mmr':'0.04'}],
        snapshot='fixture-v2',observed_at=START,expires_at=START+timedelta(days=1),
        fees={'maker':'0.0001','taker':'0.001','slippage':'0'})
    book=Quote.model_validate(quote(key,1,bid='100',ask='100'))
    plan=estimate(Leg.model_validate(leg(key,notional='11',leverage=10)),rules,book,Limits())
    assert plan.quantity == 11 and plan.margin == Decimal('1.1')
    position=Position(plan=plan,quantity=plan.quantity,entry=plan.price,opened_at=START,
                      group='test',margin=plan.margin,buffer=plan.buffer)
    assert maintenance(position,Decimal(101)) == Decimal('0.4444')
    assert leverage_state(50,'PAPER')=='BLOCKED'
    assert leverage_state(100,'STRESS')=='STRESS_ONLY'
    requested=[]
    def respond(request):
        requested.append(request)
        assert request.method=='GET' and request.url.host=='www.okx.com'
        assert 'OK-ACCESS-KEY' not in request.headers
        return httpx.Response(200,json={'code':'0','data':[]})
    PublicOKX(transport=httpx.MockTransport(respond),wait=lambda _:None).get('tiers','BTC-USDT-SWAP')
    assert requested[0].url.params['tdMode']=='isolated'
    with pytest.raises(ValueError,match='unsupported'):
        PublicOKX(transport=httpx.MockTransport(respond)).get('trade','BTC-USD')


def test_demo_unknown_retries_query_and_budget():
    demo=DemoJournal(25)
    calls=[]
    def send(key,headers):
        calls.append((key,headers))
        raise TimeoutError
    with pytest.raises(TimeoutError):
        demo.submit('attempt1',15,send)
    assert demo.submit('attempt1',15,send)=='UNKNOWN'
    assert calls==[('attempt1',{'x-simulated-trading':'1'})]
    with pytest.raises(ValueError,match='budget'):
        demo.submit('attempt2',11,send)
    assert demo.reconcile('attempt1','CANCELLED')=='CANCELLED'
    assert demo.submit('attempt2',11,lambda *_:'ACCEPTED')=='ACCEPTED'
    with pytest.raises(ValueError,match='authorization'):
        DemoJournal(25,environment='LIVE')


def test_event_and_state_entry_differ_on_preexisting_trend():
    minute=timedelta(minutes=1)
    bars=[Bar(instrument=BTC,open_at=START+minute*i,closed_at=START+minute*(i+1),
              available_at=START+minute*(i+1),close=i+10) for i in range(6)]
    params=dict(decision=START+minute*5,interval=minute,fast=2,slow=3)
    assert entry(bars,**params,strategy=STATE)['status']=='CANDIDATE'
    assert entry(bars,**params,strategy=EVENT)['status']=='NO_TRADE'
    assert entry(bars,**params,strategy=STATE)==entry(bars[:-1],**params,strategy=STATE)
