from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import datetime, timezone
from decimal import Decimal
from hashlib import sha256
import asyncio
import json
from pathlib import Path

import httpx
import numpy as np
import pytest

from dorothy.quant.micro.okx import Observation
from dorothy.research.microstructure.analytics import CANDIDATES, features, label, rolling_beta
from dorothy.research.microstructure.bars import aggregate, compare_native
from dorothy.research.microstructure.events import Normalizer, Rule, signed_crc
from dorothy.research.microstructure.feed import BUSINESS, PUBLIC, Frame, MarketREST, capture, receive, subscriptions
from dorothy.research.microstructure.paper import Order, Paper, capital, funding_payment, maker, taker
from dorothy.research.microstructure.statistics import DAY, boundaries, evaluate, partition, register
from dorothy.research.microstructure.store import Store, put

T = 1_800_000_000_000
SYM = 'BTC-USDT-SWAP'
SPOT = 'BTC-USDT'
SPEC = json.loads(Path('configs/v5.1/protocol.json').read_bytes())


def body(value):
    return json.dumps(value).encode()


def instrument(symbol=SYM):
    row = {'instId': symbol, 'instType': 'SWAP' if symbol.endswith('SWAP') else 'SPOT',
           'state': 'live', 'ctType': 'linear', 'ctValCcy': 'BTC', 'ctVal': '0.01', 'ctMult': '1',
           'quoteCcy': 'USDT', 'settleCcy': 'USDT', 'tickSz': '0.1', 'lotSz': '1', 'minSz': '1'}
    return row


def msg(channel, offset, *, row=None, action=None, origin='SYNTHETIC', symbol=SYM, delay=0):
    payload = {'arg': {'channel': channel, 'instId': symbol}}
    if row is None:
        payload['event'] = 'subscribe'
    else:
        payload['data'] = [row | {'ts': str(T+offset)}]
    if action is not None:
        payload['action'] = action
    return Frame(BUSINESS if channel == 'trades-all' else PUBLIC, 'trade' if channel == 'trades-all' else 'book',
                 T+offset+delay, body(payload), origin)


def quote(offset, seq, prev=-1, *, b='99', a='101', bs='2', az='3', checksum=None):
    row = {'bids': [[b, bs]], 'asks': [[a, az]], 'seqId': seq, 'prevSeqId': prev, 'checksum': checksum}
    return msg('books', offset, row=row, action='snapshot' if prev == -1 else 'update')


def trade(offset, id, *, side='buy', price='100', size='2', channel='trades-all', delay=0):
    return msg(channel, offset, row={'tradeId': str(id), 'side': side, 'px': price, 'sz': size},
               delay=delay)


@pytest.fixture
def storage(tmp_path):
    store = Store(tmp_path/'v51', create=True, clock=lambda: T)
    payload = body({'data': [instrument()]})
    rule = store.save_rule(SYM, Observation('https://www.okx.com/api/v5/public/instruments',
                                            datetime.fromtimestamp((T-10000)/1000, timezone.utc),
                                            sha256(payload).hexdigest(), (instrument(),), payload))
    return store, rule


def persist(storage, *frames):
    store, rule = storage
    normalizer = Normalizer({SYM: rule})
    for frame in frames:
        store.batch([frame], normalizer)
    return list(store.events())


def test_public_rest_allowlist_rate_limit_and_history():
    calls, waits = [], []
    def respond(request):
        calls.append(request)
        if len(calls) == 1:
            return httpx.Response(429, headers={'Retry-After': '2'})
        return httpx.Response(200, json={'code':'0','data':[]})
    client = MarketREST(transport=httpx.MockTransport(respond), wait=waits.append)
    client.get('history-trades', SYM, cursor='1234')
    client.get('trade', SPOT, bar='1s')
    assert calls[0].url.params['type'] == '1' and calls[-1].url.params['bar'] == '1s'
    assert all(request.method == 'GET' and request.url.host == 'www.okx.com' for request in calls)
    assert 2 in waits
    for kind, symbol in [('https://example.org', SYM), ('book', 'SOL-USDT'), ('funding', SPOT)]:
        with pytest.raises(ValueError):
            client.get(kind, symbol)


@pytest.mark.parametrize('failure', [httpx.Response(302, headers={'location':'https://example.org'}),
                                      httpx.Response(200, text='bogus'),
                                      httpx.Response(200, json={'code':'50100','data':[]}),
                                      httpx.ReadTimeout('timeout')])
def test_public_rest_errors(failure):
    def respond(_):
        if isinstance(failure, Exception):
            raise failure
        return failure
    client = MarketREST(transport=httpx.MockTransport(respond), wait=lambda _: None)
    with pytest.raises((ValueError, httpx.HTTPError)):
        client.get('book', SYM)


def test_heartbeat_and_channel_limits():
    class Socket:
        sent = []
        async def recv(self, *, decode):
            if not self.sent:
                await asyncio.sleep(1)
            return b'unexpected'
        async def send(self, value):
            self.sent.append(value)
    with pytest.raises(ValueError, match='heartbeat'):
        asyncio.run(receive(Socket(), idle=.001))
    assert len(subscriptions(BUSINESS)) == 4
    assert len(subscriptions(PUBLIC, aggregated=True)) == 20
    with pytest.raises(ValueError):
        subscriptions('wss://example.org')


def test_subscription_failure_falls_back_and_records_reconnect():
    seen = []
    class Socket:
        def __init__(self, url):
            self.url = url
            self.raw = []
        async def send(self, value):
            if value == 'ping':
                self.raw.append(b'pong')
                return
            args = json.loads(value)['args']
            seen.append((self.url, args))
            self.raw = ([body({'event': 'error'})] if self.url == BUSINESS else
                        [body({'event': 'subscribe', 'arg': arg}) for arg in args])
        async def recv(self, *, decode):
            if self.raw:
                return self.raw.pop(0)
            await asyncio.sleep(10)
    @asynccontextmanager
    async def connector(url):
        yield Socket(url)
    frames = []
    state = asyncio.run(capture(frames.extend, seconds=.8, connector=connector, clock=lambda: T,
                                receipt_id='fixture'))
    assert state['preferred_failed'] and state['reconnects'] >= 1
    assert any(any(entry['channel'] == 'trades' for entry in args) for _, args in seen)
    assert any('DISCONNECTED' in frame.raw.decode() for frame in frames)


def test_book_sequence_gap_recovery_and_checksum(storage):
    expected = signed_crc([('99','2')], [('101','3')])
    rows = persist(storage, msg('books',0), quote(1,5,checksum=expected), quote(2,6,5),
                   quote(3,8,7), quote(4,9,8), quote(5,10), quote(6,11,10,checksum=123), quote(7,12,b='102'))
    assert [row['status'] for row in rows] == ['SUBSCRIBED','SYNTHETIC','SYNTHETIC','BOOK_GAP',
                                                'BOOK_GAP','SYNTHETIC','BOOK_GAP','BOOK_GAP']
    assert storage[0].verify()['batches'] == len(rows)


def test_trade_units_duplicate_out_of_order_and_clock(storage):
    rows = persist(storage, msg('trades-all',0), trade(11,1), trade(12,1), trade(10,2,delay=3),
                   trade(15,3,delay=-1))
    assert [event['status'] for event in rows] == ['SUBSCRIBED','SYNTHETIC','DUPLICATE','OUT_OF_ORDER','CLOCK_SKEW']
    assert rows[1]['payload']['native'] == '2' and Decimal(rows[1]['payload']['base']) == Decimal('.02')
    assert Decimal(rows[1]['payload']['quote']) == Decimal(2)
    new = instrument() | {'ctMult': '2'}
    assert Rule.from_row(SYM, new, receipt_ms=T, digest='new').multiplier == Decimal('.02')
    assert Rule.from_row(SPOT, instrument(SPOT), receipt_ms=T, digest='x').multiplier == 1


def test_immutable_store_recovers_orphans_and_detects_tampering(storage):
    store, _ = storage
    persist(storage, msg('books',0))
    put(store.folder('bronze'), '.jsonl.gz', b'orphan from interrupted write')
    assert store.verify()['orphan_files']['bronze'] == 1
    next(store.folder('silver').glob('*.parquet')).write_bytes(b'corrupt')
    with pytest.raises(ValueError, match='hash mismatch'):
        store.verify()
    with pytest.raises(ValueError, match='dedicated'):
        Store(store.root.parent, create=True)


@pytest.mark.parametrize('interval',[5,60,300,900])
def test_utc_bars_boundary_no_trade_and_native(storage, interval):
    width = interval * 1000
    start = T - T % width + width
    offset = start - T
    rows = persist(storage, msg('trades-all',offset-10), trade(offset,1), trade(offset+2*width,2,price='101'))
    bars = aggregate(rows, SYM, start, start+3*width, interval, as_of_ms=start+3*width)
    assert [row['status'] for row in bars] == ['VERIFIED','NO_TRADE','DATA_GAP']
    assert bars == aggregate(rows, SYM, start, start+3*width, interval, as_of_ms=start+3*width)
    assert bars[0]['count'] == 1 and bars[1]['count'] == 0 and bars[2]['count'] is None
    assert compare_native(bars, [[start,'100','100','100','100','2','0.02','2','1']])[0]['ohlc_match']


def test_feature_formula_plausibility_and_pit(storage):
    rows = persist(storage, msg('trades-all',0), msg('books',0), quote(1,1),
                   trade(4000,1), trade(4990,2,side='sell',size='1'),
                   quote(5500,2,1,bs='4'), trade(10001,4), quote(10500,3,2,bs='9'))
    out = features(rows, SYM, T+5000, T+10000, decision_ms=T+10010, max_book_age_ms=5000)
    assert Decimal(out['values'][CANDIDATES[0]]) == 2
    assert out['values'][CANDIDATES[1]] is None
    assert Decimal(out['values'][CANDIDATES[2]]) == Decimal('0.001428571428571428571428571')
    assert features(rows, SYM, T+5000, T+10000, decision_ms=T+10010)['book_status'] == 'STALE'
    gap = rows + [rows[-1] | {'status':'BOOK_GAP','event_ms':T+9900,'received_ms':T+9900,'available_ms':T+9900}]
    assert features(gap, SYM, T+5000, T+10000, decision_ms=T+10010)['values'][CANDIDATES[0]] is None


def beta_fixture(length=241):
    i = np.arange(length)
    btc = .0003 * np.sin(i*.7)
    eth = .0002 * np.cos(i/4)
    times = [T+j*60000 for j in range(length)]
    values = {'BTC-USDT':btc,'ETH-USDT':eth,'BTC-USDT-SWAP':.0001+1.7*btc,
              'ETH-USDT-SWAP':.00003+.6*eth+.5*btc}
    return times, {symbol:[{'status':'VERIFIED','seconds':60,'end_ms':when,'available_ms':when,
                            'close':str(value),'scope':'SYNTHETIC'}
                           for when,value in zip(times,100*np.exp(np.cumsum(returns)))]
                   for symbol,returns in values.items()}


@pytest.mark.parametrize('window',[60,240])
def test_rolling_beta_known_coefficients_and_pit(window):
    times, bars = beta_fixture()
    model = rolling_beta(bars,'ETH-USDT-SWAP',window,decision_ms=times[-1])
    assert model['beta_spot'] == pytest.approx(.6)
    assert model['beta_btc_market'] == pytest.approx(.5)
    assert model['alpha_intercept'] == pytest.approx(.00003)
    assert model['residual_return'] == pytest.approx(0)
    assert model['r_squared'] == pytest.approx(1)
    bars['ETH-USDT'][-2]['available_ms'] = times[-1]+1
    assert rolling_beta(bars,'ETH-USDT-SWAP',window,decision_ms=times[-1])['status'] == 'DATA_GAP'


def test_rolling_beta_and_label_exclusions():
    times, bars = beta_fixture(61)
    model = rolling_beta(bars,SYM,60,decision_ms=times[-1])
    start, end = times[-1], times[-1]+30000
    marks = {(key,when): {'price':p,'available_ms':when,'status':'VERIFIED','origin':'SYNTHETIC'}
             for key,move in ((SYM,.012),(SPOT,.006)) for when,p in ((start,100.),(end,100*np.exp(move)))}
    out = label(model,start_ms=start,end_ms=end,marks=marks,costs=.0005,cut_ms=end)
    assert out['net_residual'] == pytest.approx(.012-1.7*.006-.0005)
    assert label(model,start_ms=start,end_ms=end,marks=marks,costs=None,cut_ms=end-1)['status']=='PIT_BLOCKED'
    for item in bars[SPOT]:
        item['close'] = '1'
    assert rolling_beta(bars,SYM,60,decision_ms=times[-1])['status'] == 'ZERO_VARIANCE_OR_RANK'


def test_preregistration_and_hac_holm_bootstrap(storage):
    store, _ = storage
    start, _, holdout, _ = boundaries(SPEC)
    first = register(store,SPEC,code_sha='a'*40,recorded_ms=start-1)
    assert first == register(store,SPEC,code_sha='a'*40,recorded_ms=start-1)
    assert first != register(store,SPEC,code_sha='b'*40,recorded_ms=start-1)
    with pytest.raises(ValueError):
        register(store,SPEC,code_sha='a'*40,recorded_ms=start)
    rows=[]
    early = holdout + (SPEC['lookback_ms']+SPEC['embargo_ms']) + 30000
    for i in range(300):
        now=early + (i//20)*DAY + (i%20)*30000 + 500
        value=(i%11-5)/1000
        rows.append({'factor':CANDIDATES[0], 'symbol':SYM, 'evidence':'SYNTHETIC','status':'VERIFIED',
                     'trade_source':'trades-all','decision_ms':now,'feature_available_ms':now,
                     'end_ms':now+30000,'label_available_ms':now+31000,'x':value,'gross':value*2,
                     'net':value*2+((i%3)-1)*.0005,'directed_net':abs(value)*2-.0001})
    assert not partition(rows,SPEC)['holdout']
    result=evaluate(rows,SPEC,provenance='SYNTHETIC')
    assert result==evaluate(rows,SPEC,provenance='SYNTHETIC')
    fit=result['splits']['holdout'][0]
    assert fit['n']==300 and fit['holm_p'] < .05 and fit['intervals']['blocks']==15
    with pytest.raises(ValueError,match='duplicate'):
        partition([*rows,rows[0]],SPEC,provenance='SYNTHETIC')


def test_taker_maker_latency_depth_fees_and_funding(storage):
    _, rule=storage
    rows=persist(storage,msg('books',0),msg('trades-all',0),quote(1,1),quote(100,2,1),
                 trade(300,1,side='sell',price='99',size='5'),quote(400,3,2,bs='3'),trade(450,2,side='sell',price='98',size='1'))
    buy=Order(SYM,'buy',5,T+10,50)
    fill=taker(rows,buy,rule,fee_bps=5)
    assert fill['status']=='PARTIAL_FILL' and fill['filled_native']=='3' and fill['quote_available_ms']==T+100
    assert Decimal(fill['fee'])==Decimal(fill['quote'])*Decimal('.0005')
    assert taker(rows,Order(SYM,'sell',4,T+10,50),rule,fee_bps=0)['filled_native']=='2'
    assert taker(rows,Order(SYM,'buy',.9,T+10,50),rule,fee_bps=0)['status']=='INFEASIBLE_MINIMUM'
    assert taker(rows,Order(SYM,'buy',1,T+10,600),rule,fee_bps=0)['status']=='NO_EXECUTABLE_BOOK'
    model=maker(rows,buy,rule,fee_bps=2)
    assert model['status']=='PARTIAL_FILL' and model['model']=='FILL_MODEL_ESTIMATE'
    assert model['filled_native']=='2' and model['trade_through_native']=='1'
    assert maker(rows,replace(buy,ttl_ms=200),rule,fee_bps=2)['status']=='UNFILLED'
    args=dict(position='-1',open_ms=T,close_ms=T+10,settled_ms=T+5,final_rate='.001',mark='100',receipt_ms=T+9)
    assert funding_payment(SYM,**args)==Decimal('.1')
    assert funding_payment(SYM,**(args | {'final_rate':None})) is None
    with pytest.raises(ValueError):
        funding_payment(SPOT,**args)


def test_capital_gate_paper_lifecycle_and_integrity(storage):
    store, rule=storage
    fx={'source':'fixture','observed_ms':T,'usdt_per_cny':'0.1'}
    assert capital(rule)['status']=='CAPITAL_INPUTS_BLOCKED'
    assert capital(rule,price=100,cny=1,fx=fx,now_ms=T)['status']=='CAPITAL_TIER_NOT_APPROVED'
    assert capital(rule,price=100,cny=100,fx=fx,now_ms=T)['status']=='CAPITAL_SCENARIO_FEASIBLE'
    rows=persist(storage,msg('books',0),quote(1,1),quote(100,2,1))
    paper=Paper(store,create=True)
    paper.start(capital_usdt=50,code_sha='a'*40,now_ms=T)
    order=Order(SYM,'sell',2,T+10,50)
    fill=taker(rows,order,rule,fee_bps=5)
    kw={'account':'SWAP','now_ms':T+4000,'evidence':'synthetic-batch'}
    row=paper.append('x',order,fill,**kw)
    assert row['payload']['base_after']=='-0.02' and paper.append('x',order,fill,**kw)==row
    assert paper.stop(now_ms=T+4100)['status']=='STOP'
    with pytest.raises(ValueError,match='stopped'):
        paper.append('y',order,fill,**(kw | {'now_ms':T+4200}))
    assert paper.start(capital_usdt=50,code_sha='a'*40,now_ms=T+4300)['status']=='START'
    assert paper.report()['accounts']['SPOT']['positions']=={}


def test_terminal_is_read_only_and_exposes_empty_and_blocked(settings):
    from fastapi.testclient import TestClient
    from dorothy.api import create_app
    from dorothy.research.microstructure.cli import default_root

    client = TestClient(create_app(settings))
    path = '/research/microstructure/status'
    assert client.get(path).status_code == 401
    headers = {'Authorization':'Bearer '+settings.secret('DOROTHY_API_TOKEN')}
    data = client.get(path,headers=headers).json()['data']
    assert data['status']=='NO_DATA' and data['paper']['status']=='NOT_STARTED'
    assert data['safety'] and not any(data['safety'].values())
    assert client.get(path+'?interval=17',headers=headers).status_code==422
    assert client.get(path+'?interval=5&interval=60',headers=headers).status_code==422
    assert client.post(path,headers=headers).status_code==405
    root = default_root(settings.home)
    root.parent.mkdir(mode=0o700)
    store = Store(root,create=True,clock=lambda:T)
    frame = Frame(PUBLIC,'bad',T,body({'capture_status':'DISCONNECTED'}))
    store.batch([frame],Normalizer({}))
    data = client.get(path,headers=headers).json()['data']
    assert data['status']=='CAPTURE_BLOCKED' and data['coverage']['DISCONNECTED']==1


def test_duplicate_event_trade_cannot_be_counted_as_fresh(storage):
    rows = persist(storage, msg('trades-all',0), trade(6000,1), trade(7000,1), trade(11000,2))
    signal = features(rows,SYM,T+5000,T+10000,decision_ms=T+11500)
    assert Decimal(signal['values'][CANDIDATES[1]])==1
    assert signal['scope']=='SYNTHETIC'


def test_clock_skew_disables_book_and_requires_snapshot(storage):
    first = quote(100,3,2)
    malformed = replace(first,received_ms=T+90)
    rows = persist(storage,msg('books',0),quote(5,2),malformed,quote(110,4,3),quote(120,5))
    assert [row['status'] for row in rows][-3:] == ['CLOCK_SKEW','BOOK_GAP','SYNTHETIC']


def test_final_funding_requires_existing_position_crossing_settlement(storage):
    store, rule = storage
    rows = persist(storage,msg('books',0),quote(1,1),quote(100,2,1))
    paper = Paper(store,create=True)
    paper.start(capital_usdt=50,code_sha='a'*40,now_ms=T)
    order=Order(SYM,'sell',2,T+10,50)
    paper.append('short',order,taker(rows,order,rule,fee_bps=5),account='SWAP',now_ms=T+150,evidence='fixture')
    outcome={'symbol':SYM,'receipt':'final-synthetic','settled_ms':T+200,'received_ms':T+230,'final_rate':'.001'}
    record=paper.settle(outcome,now_ms=T+250,mark=100)
    assert Decimal(record['payload']['funding'])==Decimal('.002')
    assert record==paper.settle(outcome,now_ms=T+260,mark=100)
    assert paper.report()['accounts']['SPOT']['funding_total']=='0'


def test_empty_gold_and_study_window_stay_data_blocked(storage):
    from dorothy.research.microstructure.research import evaluate_registration, gold, seal_sample_window
    store, _ = storage
    key, result = gold(store,SPEC,start=T,end=T+60000,as_of=T+61000,interval=60)
    assert result['status']=='DATA_BLOCKED'
    assert key==gold(store,SPEC,start=T,end=T+60000,as_of=T+61000,interval=60)[0]
    start, *_ = boundaries(SPEC)
    registration=register(store,SPEC,code_sha='a'*40,recorded_ms=start-1)
    sample, result=seal_sample_window(store,registration,start=start,end=start+300000,as_of=start+340000)
    assert len(sample)==64 and result['rows']==[]
    snapshot, report=evaluate_registration(store,registration,as_of=start+340000)
    assert report['status']=='DATA_BLOCKED' and report['sample_windows']==1
    assert snapshot==evaluate_registration(store,registration,as_of=start+340000)[0]
