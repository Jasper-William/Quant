from datetime import datetime, timedelta

import numpy as np
import polars as pl
import pytest

from dorothy.core import UTC
from dorothy.research.datasets import add_usage, classify
from dorothy.research.funding_study import label_signals, release_signals
from dorothy.research.regime import RegimeEngine, RegimeSettings, states

ZERO = datetime(2024,1,1,tzinfo=UTC)
SPOT = 'BINANCE:SPOT:BTCUSDT'
PERP = 'BINANCE:USDM:BTCUSDT:PERPETUAL'


def price_rows(prices):
    return [dict(open_time_utc=ZERO+timedelta(days=i), available_at_utc=ZERO+timedelta(days=i+1),
                 close=price,open=price) for i,price in enumerate(prices)]


@pytest.mark.parametrize(('prices','expected'),[
    ([100,105,110,115,120,125],'UP'),([125,120,115,110,105,100],'DOWN'),([100]*6,'RANGE')
])
def test_regime_trend_and_available_prefix(prices,expected):
    settings=RegimeSettings(fast=2,slow=4,volatility_window=2)
    source=pl.DataFrame(price_rows(prices))
    prefix=states(source,settings,as_of=ZERO+timedelta(days=5))['observations']
    extended=states(pl.DataFrame(price_rows(prices+[3000,2])),settings)['observations']
    assert extended[:len(prefix)]==prefix
    assert extended[4]['trend']==expected


def test_regime_resets_at_gap_and_detects_both_volatility_states():
    engine=RegimeEngine(RegimeSettings(fast=2,slow=3,volatility_window=2))
    flat=price_rows([100]*3)
    assert [engine.update(x) for x in flat][-1]['volatility']=='LOW'
    varied=price_rows([100,100,100,30,150])
    assert [engine.update(row) for row in varied[3:]][-1]['volatility']=='HIGH'
    after=varied[-1] | dict(open_time_utc=ZERO+timedelta(days=8),available_at_utc=ZERO+timedelta(days=9))
    assert engine.update(after)['trend']=='UNKNOWN'


def month(close='2024-02-01T00:00:00+00:00'):
    return dict(month='2024-01-01',object_last_modified=close,checksum_last_modified='2024-02-02T06:00:00+00:00',
                captured_at='2026-12-04T08:00:00+00:00',
                events=[[(ZERO+timedelta(hours=8*i)).isoformat(),8,.0001] for i in range(31*3)])


def test_funding_availability_cannot_treat_settlement_time_as_knowledge():
    data={'months':[month()]}
    spec={'min_events_per_month':20,'archive_safety_hours':48}
    old,rejected=release_signals(data,spec,'archive_estimate')
    strict,_=release_signals(data,spec,'local_observed')
    assert not rejected
    assert old[0]['signal']==pytest.approx(.0001)
    assert old[0]['available']==datetime(2024,2,4,6,tzinfo=UTC)
    assert strict[0]['available']==datetime(2026,12,4,8,tzinfo=UTC)
    assert label_signals(strict,price_rows(list(range(100,220))),ZERO,ZERO+timedelta(days=110),1)==[]


def test_funding_gaps_and_exact_boundary_no_label_crossing():
    incomplete=month()
    incomplete['events'].pop(14)
    _,reasons=release_signals({'months':[incomplete]},{'min_events_per_month':20,'archive_safety_hours':48},'archive_estimate')
    assert reasons['missing_reported_settlement']==1
    signals=[dict(month='2024-01-01',available=ZERO+timedelta(days=1),signal=.001)]
    bars=price_rows([100,102,105,108,110])
    result=label_signals(signals,bars,ZERO,ZERO+timedelta(days=5),2)
    assert result[0]['entry']==ZERO+timedelta(days=2)
    assert result[0]['value']==pytest.approx(108/105-1)
    assert not label_signals(signals,bars,ZERO,ZERO+timedelta(days=4),2)
    assert not label_signals(signals,[row for i,row in enumerate(bars) if i!=3],ZERO,ZERO+timedelta(days=5),2)


def test_reused_derivative_and_spot_windows_cannot_claim_fresh_oos(settings):
    left,right='2027-01-01T00:00:00+00:00','2027-02-01T00:00:00+00:00'
    add_usage(settings,SPOT,'binance','1d',left,right,'a'*64,'parameter_selection','external usage manifest')
    assert classify(settings,PERP,left,right)['overlaps']
    with pytest.raises(ValueError,match='探索'):
        add_usage(settings,PERP,'vision','1h',left,right,'b'*64,'independent_candidate','different SHA')
    with pytest.raises(ValueError,match='探索'):
        add_usage(settings,SPOT,'binance','1d','2021-01-01T00:00:00+00:00',
                  '2021-11-01T00:00:00+00:00','c'*64,'independent_candidate','unknown external views')



def test_provider_fraction_and_interval_cannot_be_swapped():
    from dorothy.research.funding_study import settlement
    with pytest.raises(ValueError,match='格式'):
        settlement([ZERO.isoformat(),0.0001,8])
    assert settlement([ZERO.isoformat(),8,-0.0001]).rate==-0.0001
