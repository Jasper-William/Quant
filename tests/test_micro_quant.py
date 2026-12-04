"""Synthetic, point-in-time test evidence. No exchange access or production data."""
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from hashlib import sha256
import json

from fastapi.testclient import TestClient
import pytest

from dorothy.api import create_app
from dorothy.quant.micro.book import Rejected, estimate
from dorothy.quant.micro.models import Instrument, Leg, Limits, Quote
from dorothy.quant.micro.portfolio import relationships, stress
from dorothy.quant.micro.research import Bar, Protocol, candidate_signal, overview, replay, select_starts
from dorothy.quant.micro.store import Ledger, ledger_path

START = datetime(2025, 1, 1, tzinfo=timezone.utc)
D = Decimal
BTC = 'BINANCE:SPOT:BTCUSDT'
ETH = 'BINANCE:SPOT:ETHUSDT'
PERP = 'BINANCE:PERP:BTCUSDT'
ETH_PERP = 'BINANCE:PERP:ETHUSDT'


def config():
    return {'initial_cny': '200', 'fx': {
        'cny_per_usdt': '4', 'source': 'synthetic fixture assumption',
        'observed_at': START.isoformat(),
    }}


def instrument(key=BTC, minimum='5'):
    data = {'id': key, 'version': 'fixture-v1', 'source': 'synthetic rules',
            'effective_at': START.isoformat(), 'expires_at': (START+timedelta(days=4)).isoformat(),
            'price_tick': '0.01', 'quantity_step': '0.01', 'min_notional': minimum, 'slippage': '0'}
    if ':PERP:' in key:
        data.update(tiers=[{'max_notional': '100', 'leverage': 100, 'maintenance': '0.004'},
                           {'max_notional': '200', 'leverage': 25, 'maintenance': '0.006', 'deduction': '0.2'}],
                    funding_hours_utc=[0, 8, 16], funding_buffer='0.01', liquidation_fee='0.001')
    return data


def quote(key=BTC, second=2, *, bid='100', ask='100', size='20', mark=None):
    stamp = (START+timedelta(seconds=second)).isoformat()
    data = {'instrument': key, 'observed_at': stamp, 'available_at': stamp,
            'bid': bid, 'ask': ask, 'bid_size': size, 'ask_size': size, 'source': 'synthetic book'}
    if ':PERP:' in key:
        data.update(mark=mark or '100', index='100')
    return data


def leg(key=BTC, *, direction='LONG', notional='20', leverage=1, **options):
    return {'instrument': key, 'notional': notional, 'direction': direction, 'leverage': leverage, **options}


def command(ledger, ident, action, second, body=None):
    return ledger.command(ident, action, body or {}, at=START+timedelta(seconds=second))


def reason(result):
    return next(flow['reason'] for flow in result[1] if flow['type'] == 'REJECT')


def setup(ledger, mode='MANUAL', purpose='REPLAY', rule_keys=(BTC,), limits=None):
    command(ledger, 'test-account', 'configure', 0, config())
    for key in rule_keys:
        command(ledger, 'rule:'+key, 'rule', 0, instrument(key))
    command(ledger, 'session-1', 'start', 0, {
        'mode': mode, 'purpose': purpose, 'minutes': 120,
        'limits': {'warmup_quotes': 1, 'max_asset_weight': '1', **(limits or {})},
    })
    for key in rule_keys:
        command(ledger, 'q1:'+key, 'quote', 1, quote(key, 1))


@pytest.fixture
def ledger(tmp_path):
    return Ledger(tmp_path/'test-paper.sqlite3')


def test_margin_cash_fee_and_fill_replay(ledger):
    setup(ledger)
    state, flows, _ = command(ledger, 'buy', 'reserve', 2, {'legs': [leg()]})
    assert state.account.cash == D(50)
    assert flows[-1]['margin'] == D(20)
    assert state.account.metrics(state.quotes)['pending'] == D('20.041')
    state, _, _ = command(ledger, 'same-time', 'quote', 2, quote(second=2))
    assert not state.account.positions
    state, _, _ = command(ledger, 'buy-filled', 'quote', 3, quote(second=3))
    assert state.account.positions[BTC].quantity == D('0.20')
    assert state.account.cash == D('49.98')
    assert state.account.metrics(state.quotes)['equity'] == D('49.98')
    command(ledger, 'close', 'close', 4)
    state, _, _ = command(ledger, 'fill-close', 'quote', 5, quote(second=5, bid='98', ask='98'))
    assert state.account.cash == D('49.5604')
    assert state.session.round_trips == 1
    assert state.session.best_trade == D('-0.4396')
    assert ledger.validate()['ending_cash'] == D('49.5604')


def test_reservation_is_atomic_across_concurrent_writers(ledger):
    setup(ledger, rule_keys=(BTC, ETH), limits={'max_margin_fraction': '1', 'max_order_risk': '0.5',
                                                 'max_portfolio_risk': '1'})
    expected = lambda key: command(ledger, 'o:'+key, 'reserve', 2, {'legs': [leg(key, notional='30')]})
    with ThreadPoolExecutor(2) as pool:
        outcomes = list(pool.map(expected, (BTC, ETH)))
    assert sum(any(flow['type'] == 'RESERVE' for flow in result[1]) for result in outcomes) == 1
    assert len(ledger.read().account.orders) == 1
    assert ledger.validate()['status'] == 'PASS'


def test_duplicate_retry_and_conflict(ledger):
    setup(ledger)
    payload = {'legs': [leg()]}
    assert not command(ledger, 'buy', 'reserve', 2, payload)[2]
    assert command(ledger, 'buy', 'reserve', 2, payload)[2]
    with pytest.raises(Rejected, match='IDEMPOTENCY_CONFLICT'):
        command(ledger, 'buy', 'reserve', 2, {'legs': [leg(notional='21')]})
    with pytest.raises(Rejected, match='EVENT_TIME_REVERSED'):
        command(ledger, 'retro', 'tick', 0)


def test_reject_two_legs_without_financing_or_shorting_spot(ledger):
    setup(ledger, rule_keys=(BTC, ETH))
    assert reason(command(ledger, 'two', 'reserve', 2, {'legs': [leg(), leg(ETH, notional='2')]})) == 'BELOW_MINIMUM_ORDER'
    assert not ledger.read().account.orders
    result = command(ledger, 'short', 'reserve', 3, {'legs': [leg(direction='SHORT')]})
    assert reason(result) == 'SPOT_SHORT_OR_LEVERAGE'


def test_automatic_cash_and_single_leg_fallback(ledger):
    setup(ledger, mode='AUTO', rule_keys=(BTC, ETH))
    signal = {'strategy': 'baseline', 'observed_at': START.isoformat(), 'available_at': START.isoformat(),
              'direction': 'LONG', 'hold_minutes': 5, 'evidence': 'synthetic', 'quality': 'VERIFIED'}
    signals = [signal | {'instrument': key} for key in (BTC, ETH)]
    state, flows, _ = command(ledger, 'alloc', 'allocate', 2, {'gross_fraction': '0.16', 'signals': signals})
    assert [entry['type'] for entry in flows] == ['ALLOCATION', 'RESERVE']
    assert flows[0]['rejections'][0]['reason'] == 'BELOW_MINIMUM_ORDER'
    assert len(state.account.orders) == 1
    assert reason(command(ledger, 'bypass', 'reserve', 3, {'legs': [leg(ETH)]})) == 'AUTO_REQUIRES_SIGNAL_ALLOCATION'


def test_public_paper_signal_without_edge_stays_cash(ledger):
    setup(ledger, mode='AUTO', purpose='PAPER')
    signal = {'instrument': BTC, 'strategy': 'candidate', 'observed_at': START.isoformat(),
              'available_at': START.isoformat(), 'direction': 'LONG', 'hold_minutes': 5,
              'evidence': 'synthetic', 'quality': 'VERIFIED'}
    state, flows, _ = command(ledger, 'activate', 'allocate', 2, {'signals': [signal]})
    assert flows[0]['decision'] == 'NO_TRADE'
    assert flows[0]['rejections'][0]['reason'] == 'AFTER_COST_EDGE_UNVERIFIED'
    assert not state.account.orders


def test_hedge_partial_fill_timeout_pauses_exposure(ledger):
    setup(ledger, mode='HEDGED_PORTFOLIO', rule_keys=(PERP, ETH_PERP))
    result = command(ledger, 'two', 'reserve', 2, {
        'legs': [leg(PERP, notional='10'), leg(ETH_PERP, notional='10', direction='SHORT')],
    })
    assert len(result[0].account.orders) == 2
    state, _, _ = command(ledger, 'leg1', 'quote', 3, quote(PERP, 3))
    assert set(state.account.positions) == {PERP}
    state, flows, _ = command(ledger, 'expired-hedge', 'tick', 13)
    assert state.session.status == 'RISK_STOPPED'
    assert state.session.reason == 'UNHEDGED_EXECUTION_TIMEOUT'
    assert not state.account.orders
    assert any(flow['type'] == 'CANCEL' for flow in flows)
    assert PERP in state.account.positions


def test_isolated_liquidation_uses_mark_and_keeps_other_collateral(ledger):
    limits = {'max_order_risk': '1', 'max_portfolio_risk': '1', 'session_loss': '1', 'max_cost': '1',
              'max_gross_leverage': '10', 'max_net_leverage': '10'}
    setup(ledger, purpose='STRESS', rule_keys=(PERP,), limits=limits)
    command(ledger, 'high', 'reserve', 2, {'legs': [leg(PERP, leverage=100)]})
    state, _, _ = command(ledger, 'fill', 'quote', 3, quote(PERP, 3))
    assert state.account.positions[PERP].margin == D('0.2')
    state, flows, _ = command(ledger, 'jump', 'quote', 4, quote(PERP, 4, bid='97', ask='97', mark='98'))
    entry = next(flow for flow in flows if flow['type'] == 'LIQUIDATION')
    assert (entry['mark'], entry['price'], entry['realized']) == (D(98), D(97), D('-0.2'))
    assert state.account.cash == D('49.78')
    assert state.session.status == 'RISK_STOPPED'


def test_funding_only_once_at_versioned_time(ledger):
    setup(ledger, rule_keys=(PERP,))
    command(ledger, 'entry', 'reserve', 2, {'legs': [leg(PERP, notional='10')]})
    command(ledger, 'f1', 'quote', 3, quote(PERP, 3))
    when = START+timedelta(hours=8)
    payload = {'instrument': PERP, 'rate': '0.01', 'mark': '101', 'source': 'synthetic funding',
               'settled_at': when.isoformat(), 'available_at': when.isoformat()}
    state, _, _ = ledger.command('fund1', 'funding', payload, at=when)
    assert state.account.funding == D('-0.101')
    assert ledger.command('fund1', 'funding', payload, at=when)[2]
    assert reason(ledger.command('fund2', 'funding', payload, at=when)) == 'FUNDING_ALREADY_SETTLED'
    assert ledger.validate()['status'] == 'PASS'


def test_partial_fill_preserves_reservation_and_round_trip(ledger):
    setup(ledger)
    command(ledger, 'buy', 'reserve', 2, {'legs': [leg()]})
    state, _, _ = command(ledger, 'partial', 'quote', 3, quote(second=3, size='0.10'))
    assert state.account.orders['buy:1'].remaining == D('0.10')
    assert state.account.positions[BTC].quantity == D('0.10')
    command(ledger, 'fill-rest', 'quote', 4, quote(second=4, size='0.10'))
    command(ledger, 'stop', 'close', 5)
    state, _, _ = command(ledger, 'partial-exit', 'quote', 6, quote(second=6, size='0.10'))
    assert state.session.round_trips == 0
    state, _, _ = command(ledger, 'full-exit', 'quote', 7, quote(second=7, size='0.10'))
    assert state.session.round_trips == 1
    assert state.session.worst_trade == D('-0.04')


def test_pause_and_expiry_preserve_positions_and_next_session_balance(ledger):
    setup(ledger)
    command(ledger, 'buy', 'reserve', 2, {'legs': [leg()]})
    command(ledger, 'fill', 'quote', 3, quote(second=3))
    command(ledger, 'pause', 'pause', 4)
    reopened = Ledger(ledger.path)
    assert reopened.read().account.positions[BTC].margin == D(20)
    state, _, _ = command(reopened, 'wake', 'tick', 7200)
    assert state.session.status == 'CLOSING'
    assert state.account.positions
    assert reason(command(reopened, 'resume-expired', 'resume', 7201)) == 'RESUME_PREFLIGHT_FAILED'
    command(reopened, 'new-observation', 'quote', 7202, quote(second=7202, bid='97', ask='97'))
    ended, _, _ = command(reopened, 'end', 'end', 7203)
    assert not ended.account.positions
    new, _, _ = command(reopened, 'session-2', 'start', 7204, {'minutes': 150})
    assert new.session.opening_equity == ended.account.cash < D(50)
    assert overview(reopened.read('session-1'))['status'] == 'ENDED'


def test_unavailable_data_does_not_enable_new_trades(ledger):
    setup(ledger)
    q = quote(second=2)
    q['available_at'] = (START+timedelta(seconds=5)).isoformat()
    assert reason(command(ledger, 'early', 'quote', 2, q)) == 'QUOTE_NOT_AVAILABLE'
    assert reason(command(ledger, 'late', 'reserve', 480, {'legs': [leg()]})) == 'STALE_QUOTE'
    assert not ledger.read().account.positions
    assert ledger.validate()['status'] == 'PASS'


def test_hand_calculations_and_unknown_prices():
    snap = Quote.model_validate(quote(PERP, 1))
    plan = estimate(Leg.model_validate(leg(PERP, notional='100', leverage=100)),
                    Instrument.model_validate(instrument(PERP)), snap, Limits())
    assert plan.notional == D(100) and plan.margin == D(1)
    fixture = {'BTC': '100', 'ETH': '-100'}
    result = stress(fixture, {'BTC': '-0.02', 'ETH': '0.02'}, '200')
    assert result['net_pnl'] == D(-4)
    assert result['liquidation'] == 'UNAVAILABLE'
    assert D(100)*100/D(200) == D(50)
    assert D(10000)*D('0.003')/D(200) == D('0.15')
    assert (D(80)+D(60))/D(200) == D('0.7')


def test_point_in_time_signals_and_cross_asset_alignment():
    rng = [D('12'), D('11'), D('13'), D('10'), D('15'), D('16')]
    bars = [Bar(instrument=BTC, open_at=START+timedelta(minutes=i), closed_at=START+timedelta(minutes=i+1),
                available_at=START+timedelta(minutes=i+1, seconds=1), close=price) for i, price in enumerate(rng)]
    at = START+timedelta(minutes=5)
    original = candidate_signal(bars[:4], as_of=at, strategy='breakout', interval=1, lookback=4)
    assert original == candidate_signal(bars, as_of=at, strategy='breakout', interval=1, lookback=4)
    samples = [{'instrument': symbol, 'timestamp': START+timedelta(minutes=i),
                'available_at': START+timedelta(minutes=i), 'value': val*0.01}
               for symbol, values in ((BTC, (1, 3, -2, -4, 1, 2)), (ETH, (1, 2, 1, -3, -2, 2)))
               for i, val in enumerate(values)]
    options = dict(as_of=START+timedelta(minutes=5), interval=timedelta(minutes=1), window=6, min_samples=6)
    assert relationships(samples, (BTC,ETH), **options)['status'] == 'AVAILABLE'
    assert relationships(samples[:-1], (BTC,ETH), **options)['status'] == 'UNKNOWN'


def test_replay_is_bound_to_the_registered_snapshot():
    events = [{'id': 'create', 'at': START.isoformat(), 'action': 'configure', 'body': config()},
              {'id': 'session', 'at': START.isoformat(), 'action': 'start',
               'body': {'purpose':'REPLAY','mode':'CASH_ONLY','minutes':120}},
              {'id': 'end', 'at': (START+timedelta(minutes=120)).isoformat(), 'action': 'end'}]
    data = json.dumps(events).encode()
    protocol = Protocol(snapshot=sha256(data).hexdigest(), starts=(START,), minutes=120, label='fixture', sample='SYNTHETIC')
    result = replay(protocol, data)
    assert result['status'] == 'COMPLETE' and result['distribution']['no_trade'] == 1
    assert result == replay(protocol, data)
    with pytest.raises(ValueError, match='preregistered snapshot'):
        replay(protocol, data+b' ')
    assert select_starts([START, START+timedelta(minutes=1)], 1, 42) == [START]


def test_terminal_controls_require_credential_and_same_origin(settings, monkeypatch):
    monkeypatch.setenv('DOROTHY_API_TOKEN','test-only-api')
    monkeypatch.setenv('DOROTHY_TERMINAL_PASSWORD','fixture-only-password')
    client = TestClient(create_app(settings), base_url='http://127.0.0.1')
    assert client.get('/micro/status').status_code == 401
    assert client.post('/micro/configure', json=config()).status_code == 403
    origin = {'Origin': 'http://127.0.0.1'}
    assert client.post('/terminal/session', headers=origin, json={'password':'fixture-only-password'}).status_code == 200
    assert client.get('/micro/status').json()['data']['status'] == 'NO_DATA'
    assert client.post('/micro/configure', headers={'Origin':'https://example.test'}, json=config()).status_code == 403
    key = origin | {'X-Idempotency-Key':'browser-config'}
    assert client.post('/micro/configure', headers=key, json=config()).status_code == 200
    assert client.post('/micro/configure', headers=key, json=config()).json()['data']['duplicate']
    result = client.post('/micro/start', headers=origin | {'X-Idempotency-Key':'browser-start'},
                         json={'minutes': 180})
    assert result.json()['data']['status'] == 'NO_TRADE'
    assert client.post('/micro/quote', headers=origin, json=quote()).status_code == 404
    assert ledger_path(settings).is_file()
    assert not ledger_path(settings).is_relative_to(settings.storage)


def test_schema_and_projection_corruption_detected(ledger):
    setup(ledger)
    with ledger.connect(write=True) as db:
        db.execute('UPDATE events SET flows=? WHERE seq=1', ('[]',))
    with pytest.raises(ValueError, match='projection mismatch'):
        ledger.validate()


def test_rebalance_reduces_after_delay_and_respects_budget(ledger):
    setup(ledger, limits={'rebalance_min_notional': '5', 'rebalance_weight_delta': '0.01'})
    command(ledger, 'buy', 'reserve', 2, {'legs': [leg()]})
    command(ledger, 'fill', 'quote', 3, quote(second=3))
    offer = {'targets': {BTC:'10'}, 'improvement':'0.001', 'evidence':'fixture stress comparison'}
    assert reason(command(ledger, 'thin', 'rebalance', 4, offer)) == 'REBALANCE_COST_EXCEEDS_BENEFIT_OR_BUDGET'
    state, flows, _ = command(ledger, 'rebalance', 'rebalance', 5, offer | {'improvement':'1'})
    assert flows[-1]['action'] == 'REDUCE_POSITION'
    assert state.account.positions[BTC].quantity == D('0.20')
    state, _, _ = command(ledger, 'same', 'quote', 5, quote(second=5))
    assert state.account.positions[BTC].quantity == D('0.20')
    state, _, _ = command(ledger, 'reduce', 'quote', 6, quote(second=6))
    assert state.account.positions[BTC].quantity == D('0.10')
    assert not state.session.reductions
    assert reason(command(ledger, 'too-soon', 'rebalance', 7, offer)) == 'REBALANCE_FREQUENCY_LIMIT'
    assert ledger.validate()['status'] == 'PASS'


def test_schema_v1_migration_does_not_change_cash_or_original_flows(ledger):
    from dorothy.quant.micro.store import canonical
    setup(ledger)
    command(ledger, 'entry', 'reserve', 2, {'legs': [leg()]})
    command(ledger, 'entry-quote', 'quote', 3, quote(second=3))
    original = ledger.read()
    with ledger.connect(write=True) as db:
        before = list(db.execute('SELECT seq,flows,projection FROM events ORDER BY seq'))
        for row in before:
            value = json.loads(row['projection'])
            if value['session']:
                for key in ('opening_realized', 'opening_slippage', 'opening_liquidation_loss',
                            'reductions', 'reduce_after'):
                    value['session'].pop(key)
            db.execute('UPDATE events SET projection=? WHERE seq=?', (canonical(value), row['seq']))
        db.execute('PRAGMA user_version=1')
    bytes_before = ledger.path.read_bytes()
    assert ledger.migrate()['status'] == 'DRY_RUN_PASS'
    assert ledger.path.read_bytes() == bytes_before
    assert ledger.migrate(apply=True)['status'] == 'MIGRATED'
    assert ledger.read() == original
    with ledger.connect() as db:
        assert [row[0] for row in db.execute('SELECT flows FROM events ORDER BY seq')] == [row['flows'] for row in before]
    assert ledger.validate()['ledger_schema'] == 2


def test_cost_scenarios_and_equity_series(ledger):
    from dorothy.quant.micro.book import projected_costs
    setup(ledger)
    product = Instrument.model_validate(instrument())
    data = Quote.model_validate(quote(second=1, bid='99.9', ask='100'))
    plan = estimate(Leg.model_validate(leg()), product, data, Limits())
    scenario = projected_costs(plan, data, D(50))
    assert scenario['BASE']['round_trip'] == D('0.05998')
    assert scenario['LOW']['round_trip']*4 == scenario['HIGH']['round_trip']
    command(ledger, 'buy', 'reserve', 2, {'legs': [leg()]})
    command(ledger, 'fill', 'quote', 3, quote(second=3))
    points = ledger.timeline('session-1', limit=3)
    assert 2 <= len(points) <= 3
    assert points[0]['equity'] == D(50)
    assert points[-1]['equity'] == D('49.98')
    assert points[-1]['drawdown'] == D('0.0004')


def test_public_step_requires_reconciled_archive_before_fetch(ledger):
    from dorothy.quant.micro.live import step
    now = datetime.now(timezone.utc)
    stamp = now - timedelta(seconds=3)
    body = config() | {'evidence':'PUBLIC'}
    ledger.command('public', 'configure', body, at=stamp)
    asset = instrument() | {'expires_at':(now+timedelta(days=1)).isoformat(), 'evidence':'PUBLIC'}
    ledger.command('source', 'rule', asset, at=stamp)
    ledger.command('public-paper', 'start', {'data_version':'abcd'}, at=stamp)
    called = []
    def fetch(symbol):
        called.append(symbol)
        return {'received_at':now, 'bid':'100','ask':'101','bid_qty':'1','ask_qty':'1',
                'raw_sha256':'a'*64,'source':'test stub of public quote'}
    with pytest.raises(Rejected, match='RECONCILED_PUBLIC_REPLAY_REQUIRED'):
        step(ledger,'obs',BTC,{},fetch=fetch)
    assert not called
    evidence = {'status':'COMPLETE','evidence':'EXPLORATORY','account_evidence':'PUBLIC',
                'reconciliation':'PASS','snapshot':'abcd','quotes':[BTC],
                'flows':[{'type':'FILL_OPEN','instrument':BTC}]}
    assert not step(ledger,'obs',BTC,evidence,fetch=fetch)['duplicate']
    assert step(ledger,'obs',BTC,evidence,fetch=fetch)['duplicate']
    assert called == ['BTCUSDT']


@pytest.mark.parametrize('count, expected', [(10, '49.3005'), (30, '47.4020'), (100, '41.5065')])
def test_continuous_synthetic_sessions(count, expected):
    starts = tuple(START+timedelta(hours=3*i) for i in range(count))
    events = []
    def event(stamp, key, action, payload=None):
        events.append({'at':stamp.isoformat(), 'id':key, 'action':action, 'body':payload or {}})
    event(START,'first-account','configure',config())
    rules = instrument() | {'expires_at':(START+timedelta(days=30)).isoformat()}
    event(START,'btc-fixture-rule','rule',rules)
    end_prices = ('101','99','98')
    for i, start in enumerate(starts):
        stamp = int((start-START).total_seconds())
        event(start,f'session-{i}','start',{'purpose':'REPLAY','mode':'MANUAL','minutes':120,
                                          'limits':{'warmup_quotes':1}})
        event(start+timedelta(seconds=1),f'quote-{i}','quote',quote(second=stamp+1))
        event(start+timedelta(seconds=2),f'order-{i}','reserve',{'legs':[leg(notional='10')]})
        event(start+timedelta(seconds=3),f'entry-{i}','quote',quote(second=stamp+3))
        event(start+timedelta(seconds=4),f'close-{i}','close')
        price = end_prices[i%3]
        event(start+timedelta(seconds=5),f'exit-{i}','quote',quote(second=stamp+5,bid=price,ask=price))
        event(start+timedelta(minutes=120),f'end-{i}','end')
    data = json.dumps(events).encode()
    protocol = Protocol(snapshot=sha256(data).hexdigest(), starts=starts, minutes=120,
                        label='synthetic continuous loss fixture', sample='SYNTHETIC')
    output = replay(protocol,data)
    assert output['distribution']['count'] == count
    assert output['distribution']['no_trade'] == 0
    gains = (D('0.0799'), D('-0.1199'), D('-0.2198'))
    assert D(expected) == D(50) + sum(gains[i%3] for i in range(count))
    assert output['account']['account']['cash'] == D(expected)


@pytest.mark.parametrize('leverage', [1, 2, 3, 5, 10, 20, 25, 50, 75, 100])
def test_fixed_notional_and_collateral_stress(leverage):
    data = Quote.model_validate(quote(PERP, 1))
    rule = Instrument.model_validate(instrument(PERP, minimum='1'))
    fixed_notional = estimate(Leg.model_validate(leg(PERP, notional='100', leverage=leverage)),rule,data,Limits())
    fixed_margin = estimate(Leg.model_validate(leg(PERP, notional=str(leverage), leverage=leverage)),rule,data,Limits())
    assert fixed_notional.notional == D(100)
    assert fixed_notional.margin == D(100)/leverage
    assert fixed_margin.notional == D(leverage)
    assert fixed_margin.margin == D(1)
    result = stress({'BTC':fixed_notional.notional}, {'BTC':'-0.05'}, '50')
    assert result['net_pnl'] == -D(5)


def test_beta_adjustment_requires_point_in_time_calibration(ledger):
    setup(ledger, mode='HEDGED_PORTFOLIO', rule_keys=(PERP, ETH_PERP))
    signal = {'strategy':'beta-exploration','observed_at':START.isoformat(),'available_at':START.isoformat(),
              'hold_minutes':5,'evidence':'fixture','quality':'VERIFIED'}
    signals = [signal | {'instrument':PERP,'direction':'LONG'},
               signal | {'instrument':ETH_PERP,'direction':'SHORT'}]
    request = {'method':'BETA_NEUTRAL','gross_fraction':'0.42','signals':signals}
    state, flows, _ = command(ledger,'no-beta','allocate',2,request)
    assert flows[0]['rejections'][0]['reason'] == 'BETA_CALIBRATION_UNAVAILABLE'
    y = [((i*17)%13-6)*0.001 for i in range(60)]
    x = [1.5*value+((i*7)%5-2)*0.00025 for i,value in enumerate(y)]
    observations = []
    for i,(left,right) in enumerate(zip(x,y)):
        stamp = (START-timedelta(minutes=(59-i)*5)).isoformat()
        observations.extend({'instrument':asset,'timestamp':stamp,'available_at':stamp,'value':change}
                            for asset,change in ((PERP,left),(ETH_PERP,right)))
    state, flows, _ = command(ledger,'has-beta','allocate',3,request | {
        'calibration': {'observations':observations,'interval_minutes':5,'window':60,'min_samples':60,
                        'protocol':'beta-fixture'},
    })
    assert flows[0]['decision'] == 'ALLOW'
    assert abs(flows[0]['beta_adjusted_exposure']) <= D('0.4')
    assert len(state.account.orders) == 2


def test_operator_public_loop_keeps_cash_when_strategy_evidence_missing(ledger):
    from dorothy.quant.micro.live import run
    now = datetime.now(timezone.utc)
    stamp = now - timedelta(seconds=3)
    ledger.command('public', 'configure', config() | {'evidence':'PUBLIC'}, at=stamp)
    ledger.command('spot-rule', 'rule', instrument() | {
        'expires_at':(now+timedelta(days=1)).isoformat(), 'evidence':'PUBLIC',
    }, at=stamp)
    ledger.command('paper', 'start', {'data_version':'abcd','mode':'AUTO','strategy':'verified-plan'}, at=stamp)
    evidence = {'status':'COMPLETE','evidence':'EXPLORATORY','account_evidence':'PUBLIC',
                'reconciliation':'PASS','snapshot':'abcd','quotes':[BTC],
                'flows':[{'type':'FILL_CLOSE','instrument':BTC}]}
    def fetch(symbol):
        assert symbol == 'BTCUSDT'
        return {'received_at':now,'bid':'100','ask':'101','bid_qty':'1','ask_qty':'1',
                'raw_sha256':'a'*64,'source':'synthetic fixture of public adapter'}
    result = run(ledger,[BTC],evidence,max_cycles=1,fetch=fetch,
                 read_allocation=lambda:{'signals':[{'strategy':'wrong-plan'}]})
    assert result['cycles'] == 1
    assert result['status'] == 'NO_TRADE'
    assert ledger.read().session.id == 'paper'
    assert not ledger.read().account.orders
