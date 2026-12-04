from dataclasses import replace
from datetime import date,datetime,timedelta
from decimal import Decimal as D

import pytest

from dorothy.core import UTC
from dorothy.quant.cost import Costs
from dorothy.quant.experiment import build_factor_snapshot,configuration,read_result,reconcile,run_matrix
from dorothy.quant.paper import simulate
from dorothy.quant.performance import summary
from dorothy.quant.risk import Risk
from dorothy.quant.simulation import Book,Decision,Replay,replay
from dorothy.quant.strategy import FixedStrategy
from dorothy.research.market import market_snapshot
from dorothy.storage import write_candles

T = datetime(2024,1,1,tzinfo=UTC)
COST = Costs(0,0,0,0,D('1'),D('1'),D('1'))


def bar(i,price=100,features=None):
    return dict(open_time_utc=T+timedelta(days=i),available_at_utc=T+timedelta(days=i+1),
                open=price,close=price,low=price,high=price,features=features or {})


def test_single_and_round_trip_costs_hand_calculation():
    model=Costs(100,200,100,200,D('1'),D('.01'),D('10'))
    buy=model.simulate('BUY',D(100),D(2))
    sell=model.simulate('SELL',D(110),D(2))
    assert buy.price==D(101) and buy.notional==D(202) and buy.fee==D('2.02') and buy.slippage==D(2)
    assert sell.price==D('107.8') and sell.fee==D('4.312') and sell.slippage==D('4.4')
    assert buy.cash_delta+sell.cash_delta==D('7.268')
    assert model.break_even()==(D('1.01')*D('1.01')/(D('.98')*D('.98'))-1)
    exact=D(100)*(1+model.break_even(D(100)))+D('0.000001')
    assert model.simulate('SELL',exact,D(2)).cash_delta+buy.cash_delta>=0


def test_cash_position_pnl_and_trading_count():
    book=Book(1000,COST)
    opening=book.apply(T+timedelta(seconds=1),D(100),Decision(T,1,'buy'))
    ending=book.apply(T+timedelta(days=1),D(120),Decision(T,0,'sell'))
    assert opening['quantity']==10 and opening['cash_after']==0
    assert ending['cash_after']==1200 and ending['quantity_after']==0
    assert book.trips==[D(200)]
    result=dict(nav=[dict(nav=D(1200),cash=D(1200),quantity=D(0),mark=D(120), timestamp=T+timedelta(days=2),
                          open_time=T,exposure=D(0),drawdown=D(0))],trades=book.trades,initial_cash=D(1000),
                trips=book.trips,break_even_return=D(0))
    assert reconcile(result)['trades']==2
    stats=summary(result)
    assert stats['trades']==2 and stats['round_trips']==1 and stats['win_rate']==1
    assert stats['total_return']==.2 and stats['expectancy_usdt']==200


def test_no_same_boundary_fill_no_future_signal_and_gap_safety():
    raw=[bar(0,100),bar(1,110),bar(2,115),bar(3,125),bar(4,100)]
    a=replay(raw,FixedStrategy('buy_hold'),1000,cost=COST)
    assert a['trades'][0]['timestamp']==T+timedelta(days=2)
    assert a['trades'][0]['signal_available_at']==T+timedelta(days=1)
    b=replay(raw[:3]+[bar(3,999),bar(4,1)],FixedStrategy('buy_hold'),1000,cost=COST)
    assert a['trades'][0]==b['trades'][0]
    gapped=replay([raw[0],raw[1],bar(3),bar(4),bar(5)],FixedStrategy('buy_hold'),1000,cost=COST)
    assert gapped['trades'][0]['timestamp']==T+timedelta(days=5)
    assert {'data_gap'}<={x['reason'] for x in gapped['risk_events']}


def test_risk_budgets_minimum_size_and_delayed_drawdown_exit():
    book=Book(1000,COST,Risk(max_position='.5',turnover_budget='.1'))
    trade=book.apply(T+timedelta(seconds=1),100,Decision(T,1,'buy'))
    assert trade['quantity']==1
    assert not book.apply(T+timedelta(days=1),90,Decision(T,0,'sell'))
    assert 'turnover_budget' in [item['reason'] for item in book.risk_events]
    costs=replace(COST,buy_fee_bps=100,min_notional=D(10))
    tiny=Book(5,costs)
    assert not tiny.apply(T+timedelta(seconds=1),4,Decision(T,1,'buy'))
    assert tiny.cash==5 and tiny.quantity==0
    large=Book(1000,costs,Risk(cost_budget='.001'))
    assert large.apply(T+timedelta(seconds=1),100,Decision(T,1,'buy'))['fee']==1
    r=Replay(FixedStrategy('buy_hold'),1000,COST,Risk(max_drawdown='.1',daily_loss='.1'))
    for candle in [bar(0),bar(1),bar(2)|dict(close=60,low=60),bar(3,60),bar(4,60)]:
        r.on_bar(candle)
    assert r.result()['trades'][1]['signal']=='risk_exit'
    assert r.result()['trades'][1]['timestamp']>r.result()['trades'][1]['signal_available_at']
    assert {'max_drawdown','daily_loss'}<={x['reason'] for x in r.result()['risk_events']}


def test_risk_daily_pause_preserves_exit_when_new_session_starts():
    sim=Replay(FixedStrategy('buy_hold'),1000,COST,Risk(daily_loss='.1'))
    seq=[bar(0),bar(1),bar(2)|dict(close=60,low=60),bar(3,61),bar(4,62)]
    for candle in seq:
        sim.on_bar(candle)
    assert any(t['signal']=='risk_exit' for t in sim.result()['trades'])


def test_cost_share_undefined_when_gross_nonpositive_and_delay():
    model=replace(COST,delay_seconds=86401)
    r=replay([bar(i,100 if i<4 else 60) for i in range(6)],FixedStrategy('buy_hold'),1000,cost=model)
    assert r['trades'][0]['timestamp']==T+timedelta(days=3)
    assert summary(r)['cost_share_of_positive_gross'] is None


def test_fixed_strategy_outputs_and_regime_filter():
    feature=dict(fast=4,slow=3,momentum=.2,reversion=-2.)
    state=dict(trend='UP',volatility='LOW')
    assert all(FixedStrategy(name).target(feature,state)==1 for name in ('ma_cross','momentum','mean_reversion','regime_filter'))
    assert FixedStrategy('regime_filter').target(feature,state | {'volatility':'HIGH'})==0
    mean=FixedStrategy('mean_reversion')
    assert [mean.target(feature | {'reversion':value},state) for value in (-2,-.5,0)]==[1,1,0]


def test_frozen_inputs_and_reproducible_matrix(settings,candle):
    source=[]
    for i in range(120):
        b=bar(i,100+(i%17)+(i//4))
        source.append(candle | dict(interval='1d',high=b['open']+1,low=b['open']-1,open=b['open'],close=b['close'],
            open_time_utc=b['open_time_utc'],close_time_utc=b['available_at_utc']-timedelta(microseconds=1),
            raw_reference='b'*64))
    write_candles(settings,source)
    market=market_snapshot(settings,T.date(),(T+timedelta(days=119)).date())
    params=configuration(settings) | dict(start='2024-01-01',end='2024-04-29',test_start='2024-03-20')
    factor=build_factor_snapshot(settings,market,params)
    a=run_matrix(settings,params,market,factor)
    assert run_matrix(settings,params,market,factor)==a==read_result(settings,a['id'])
    assert set(a['windows'])=={'full','viewed_test'}
    assert a['windows']['full']['buy_hold']['reconciliation']['status']=='MATCHED'
    assert a['attribution']['commissions']['delta']<0
    assert a['datasets'][0]['evaluation_eligibility']=='previously_seen_exploratory'


def test_paper_replays_actual_quote_order_without_real_execution():
    manifest=dict(initial_cash='1000',parameters=dict(buy_fee_bps=0,sell_fee_bps=0,buy_slippage_bps=0,
        sell_slippage_bps=0,quantity_step='1',price_tick='1',min_notional='1'),
        risk={},expires_at=(T+timedelta(days=1)).isoformat(),
        decision=dict(available_at=T.isoformat(),target=1,reason='fixture'))
    quote=dict(received_at=(T+timedelta(seconds=1)).isoformat(),bid='99',ask='101',bid_qty='9',ask_qty='2')
    result=simulate(manifest,[quote])
    assert result['simulated_only'] and result['quantity']=='2'
    assert result['trades'][0]['price']=='101' and result['trades'][0]['slippage']=='2'
    assert result==simulate(manifest,[quote])
    with pytest.raises(ValueError,match='时序'):
        simulate(manifest,[quote | {'received_at':T.isoformat()}])



def test_simulated_orders_distinguish_rejection_partial_and_fill():
    limit=Book(1000,COST,Risk(max_order_fraction='.25'))
    decision=Decision(T,1,'fixture')
    fill=limit.apply(T+timedelta(seconds=1),100,decision)
    assert fill['order_id']==1 and limit.orders[0]['status']=='PARTIAL'
    assert limit.orders[0]['requested_quantity']==10 and limit.orders[0]['quantity']==2
    restricted=Book(50,replace(COST,min_notional=D(500)))
    assert restricted.apply(T+timedelta(seconds=2),10,decision) is None
    assert restricted.orders[0]['status']=='REJECTED' and not restricted.trades



def test_paper_later_close_decision_reuses_existing_cash_and_position():
    first=dict(available_at=T.isoformat(),expires_at=(T+timedelta(days=1)).isoformat(),target=1,reason='entry')
    later=dict(available_at=(T+timedelta(days=1)).isoformat(),
               expires_at=(T+timedelta(days=2)).isoformat(),target=0,reason='exit')
    manifest=dict(initial_cash='1000',parameters=dict(buy_fee_bps=0,sell_fee_bps=0,
        buy_slippage_bps=0,sell_slippage_bps=0,quantity_step='1',price_tick='1',min_notional='1'),
        risk={},expires_at=first['expires_at'],decision=first)
    start=dict(received_at=(T+timedelta(seconds=2)).isoformat(),bid='100',ask='100',bid_qty='100',ask_qty='100')
    end=start | dict(received_at=(T+timedelta(days=1,seconds=2)).isoformat(),bid='120',ask='120')
    result=simulate(manifest,[start,end],[first,later])
    assert result['cash']=='1200' and result['quantity']=='0'
    assert [trade['side'] for trade in result['trades']]==['BUY','SELL']
    assert result['trades'][1]['signal_available_at']==later['available_at']
