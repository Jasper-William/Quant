from dataclasses import replace
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
import socket
from zoneinfo import ZoneInfo

import numpy as np
import pytest

from dorothy.research.v4_5.benchmarks import B0, B0_DCA, B2, B3, DTS_DCA, mean_exposure
from dorothy.research.v4_5.data import Daily, verify_daily
from dorothy.research.v4_5.execution import research_costs
from dorothy.research.v4_5.run import audit_execution, protocol
from dorothy.research.v4_5.simulator import simulate
from dorothy.research.v4_5.statistics import metrics, xirr
from dorothy.research.v4_5.strategy import closed_signals
from dorothy.research.v4_5.validation import bootstrap, chronological, decision, pair, rolling

UTC=timezone.utc
D=Decimal
START=datetime(2020,1,1,tzinfo=UTC)


def make(series):
    rows=[]
    for index,value in enumerate(series):
        t=START+timedelta(days=index)
        p=D(value)
        rows.append(Daily('BTCUSDT','CRYPTO','BINANCE','synthetic',t,t.date(),p,p,p,p,D(1),'USDT','SPOT',True,
                          'TEST_ONLY',t+timedelta(days=1)))
    return rows


def test_invalid_order_daily_gaps_candles_and_times():
    series=make([10,11,12])
    end=series[-1].closed_at
    assert verify_daily(series,end)['rows']==3
    for candidate,reason in [
      ([series[1],series[0],series[2]],'unordered'),
      ([series[0],series[0]],'duplicate'),
      ([series[0],series[2]],'missing'),
      ([replace(series[0],low=D(0)),*series[1:]],'OHLC'),
      ([replace(series[0],timestamp=series[0].timestamp.replace(tzinfo=None)),*series[1:]],'timezone'),
      ([replace(series[0],volume=D(-1)),*series[1:]],'volume'),
    ]:
        with pytest.raises(ValueError,match=reason):
            verify_daily(candidate,end)
    with pytest.raises(ValueError,match='unclosed'):
        verify_daily(series,end-timedelta(seconds=1))


def test_gold_calendars_keep_weekends_closed():
    ny=ZoneInfo('America/New_York')
    fri=datetime(2026,3,6,9,tzinfo=ny)
    mon=datetime(2026,3,9,9,tzinfo=ny)
    prototype=make([10])[0]
    series=[replace(prototype,symbol='XAUUSD',exchange='LICENSED',asset_class='METAL',
                    currency='USD',timestamp=t,session_date=t.date(),close_timestamp=t+timedelta(hours=8),
                    ingestion_timestamp=t+timedelta(days=1)) for t in (fri,mon)]
    with pytest.raises(ValueError,match='calendar'):
        verify_daily(series,mon+timedelta(days=1))
    assert verify_daily(series,mon+timedelta(days=1),calendar=lambda *_:[fri.date(),mon.date()])['rows']==2
    assert fri.utcoffset()!=mon.utcoffset()


def test_exact_200_warmup_and_next_candle_cash_ledger():
    rows=make([100]*199+[110,120,80,70,60])
    signals=list(closed_signals(rows))
    assert signals[198].target is None and signals[199].sma==D('100.05')
    assert signals[199].target==1
    sim=simulate(rows,0,len(rows),costs=research_costs(15))
    buys,sells=sim['trades']
    assert (buys['side'],buys['reference'],sells['side'],sells['reference'])==('BUY',D(120),'SELL',D(70))
    assert buys['signal_timestamp']==rows[199].closed_at and buys['execution_timestamp']==rows[200].timestamp
    assert buys['fee']==buys['notional']*D('.0015') and sells['fee']==sells['notional']*D('.0015')
    assert sim['initial']-buys['notional']-buys['fee']==buys['cash_after']
    assert buys['cash_after']+sells['notional']-sells['fee']==sim['cash']
    assert len(sim['trips'])==1 and sim['trips'][0]['pnl']==sim['cash']-sim['initial']
    assert sim['terminal_exit']==sim['terminal_mark']
    audit_execution(sim)


def test_open_trade_terminal_and_ineligible_next_session():
    rows=make([100]*199+[110,120,130,140,145])
    sim=simulate(rows,200,len(rows),costs=research_costs(15))
    sim_with_closed_market=simulate([*rows[:200],replace(rows[200],is_tradable=False),*rows[201:]],200,len(rows),
                                   costs=research_costs(15))
    assert len(sim['trades'])==1 and sim['terminal_exit']<sim['terminal_mark']
    assert sim_with_closed_market['trades'][0]['reference']==130
    assert len(sim_with_closed_market['trips'])==0
    np.testing.assert_array_equal(
      [item['daily_return'] for item in sim['marks'][:2]],
      [item['daily_return'] for item in simulate(rows[:202],200,202,costs=research_costs(15))['marks']])


def test_cash_and_minimum_ticket_explicit_no_fill():
    rows=make([100]*199+[110,120,125,100])
    cash=simulate(rows,200,len(rows),strategy=B0)
    assert metrics(cash)['profit_factor'] is None
    sim=simulate(rows,200,len(rows),capital=5,costs=research_costs(15,min_notional=10))
    assert not sim['trades'] and len(sim['attempts'])>0 and sim['cash']==D(5)
    assert (pair(sim['marks'],cash['marks'])==0).all()


def test_frozen_risk_exposure_and_cashflow_matched_dca():
    rows=make([100]*199+list(range(101,180)))
    dev=simulate(rows,190,230,costs=research_costs(15))
    weight=mean_exposure(dev['marks'])
    assert D(0)<weight<D(1)
    passive=simulate(rows,230,len(rows),strategy=B3,weight=weight,costs=research_costs(15))
    assert len(passive['trades'])<=3
    a=simulate(rows,200,len(rows),strategy=B2,costs=research_costs(15))
    b=simulate(rows,200,len(rows),strategy=DTS_DCA,costs=research_costs(15))
    cash=simulate(rows,200,len(rows),strategy=B0_DCA,costs=research_costs(15))
    assert [p['flow'] for p in a['marks']]==[p['flow'] for p in b['marks']]==[p['flow'] for p in cash['marks']]
    assert not cash['trades'] and cash['terminal_mark']==a['total_flow']
    assert xirr(cash['marks']) == pytest.approx(0)
    assert xirr(a['marks']) is not None
    audit_execution(a)
    audit_execution(b)


def test_temporal_split_and_paired_bootstrap():
    x=chronological(3397)
    assert x['development']==(0,2038) and x['holdout']==(2717,3397)
    rows=make([100]*1950)
    a,b,c=next(rolling(rows))
    assert a==0 and rows[b].session_date.year==2023 and c>b
    series=np.linspace(-.01,.012,100)
    p,d=bootstrap(series,30,reps=200,seed=42)
    q,e=bootstrap(series,30,reps=200,seed=42)
    assert p==q and np.array_equal(d,e)
    assert bootstrap([0,0],30)==(None,None)
    with pytest.raises(ValueError,match='unpaired'):
        pair([{'date':'2026-01-01','daily_return':D(0)}],[])


def test_scope_barrier_and_tampering(tmp_path,monkeypatch):
    rows=make([10]*230)
    for params in ({'live':True},{'leverage':5},{'leverage':True},{'strategy':'SHORT'}):
        with pytest.raises(ValueError):
            simulate(rows,0,len(rows),**params)
    root=Path(__file__).resolve().parents[2]
    policy,_=protocol(root)
    monkeypatch.setenv('DOROTHY_API_TOKEN','fixture-should-not-be-read')
    assert policy['safety']['LIVE_TRADING_ENABLED'] is False
    from shutil import copytree
    copytree(root/'docs'/'v4.5',tmp_path/'docs'/'v4.5')
    copytree(root/'configs'/'v4.5',tmp_path/'configs'/'v4.5')
    p=tmp_path/'configs/v4.5/project_a_preregistration.yaml'
    p.write_text(p.read_text().replace('"sma":200','"sma":150'))
    with pytest.raises(ValueError,match='changed'):
        protocol(tmp_path)


def test_research_fill_runs_without_socket_or_order_gateway(monkeypatch):
    from dorothy.quant.micro.okx import DemoJournal

    def forbidden(*args, **kwargs):
        pytest.fail('offline research reached a network or order gateway')

    monkeypatch.setattr(socket, 'create_connection', forbidden)
    monkeypatch.setattr(socket, 'getaddrinfo', forbidden)
    monkeypatch.setattr(socket, 'socket', forbidden)
    monkeypatch.setattr(DemoJournal, 'submit', forbidden)
    rows=make([100]*199+[110,120,80,70])
    sim=simulate(rows,0,len(rows),costs=research_costs(15))
    assert len(sim['trips'])==1
    audit_execution(sim)


def test_failed_admission_keeps_gate_failures_visible():
    root=Path(__file__).resolve().parents[2]
    rules,_=protocol(root)
    m={'round_trips':50,'net_return':-.2,'gross_return':.3,'cagr':-.1,
       'average_trade_return':0,'profit_factor':.9,'max_drawdown':.4,'constraints_ok':True,
       'exit_accounting_ok':True}
    evidence={'metrics':m,'bootstrap':{'mean':-.01,'ci_low':-.02,'ci_high':-.005,'equivalent_blocks':22}}
    verdict=decision(evidence,evidence,[],history_months=False,overlap=True,protocol=rules)
    assert verdict['verdict']=='INCONCLUSIVE' and verdict['cost_constrained']
    assert 'drawdown_within_35_percent' in verdict['failed']
    assert decision(evidence,evidence,[],history_months=True,overlap=True,protocol=rules)['verdict']=='NEGATIVE_EDGE_EVIDENCE'
    positive={'metrics':m|{'net_return':.2,'cagr':.1,'average_trade_return':.03,'profit_factor':1.2,
                           'max_drawdown':.2},
              'bootstrap':{'mean':.01,'ci_low':.005,'ci_high':.02,'equivalent_blocks':22}}
    assert decision(positive,positive,[positive],history_months=True,overlap=False,
                    protocol=rules)['verdict']=='PROVISIONAL_PASS'
