from datetime import date, datetime, timedelta, timezone
from decimal import Decimal

import numpy as np
import pytest

from dorothy.research.attribution import fit
from dorothy.research.candidate_factors import (
    OI, RESIDUAL, OIInput, exploratory_diagnostics, oi_change, registry, residual_momentum,
)
from dorothy.research.point_in_time import Record

UTC = timezone.utc
START = date(2021,1,1)


def values():
    idx = np.arange(215)
    returns = np.sin(idx/8)/100
    days = [str(START+timedelta(days=int(n))) for n in idx]
    market = [{'date':d,'daily_return':r} for d,r in zip(days,returns,strict=True)]
    strategy = [{'date':d,'daily_return':.0003+1.35*r} for d,r in zip(days,returns,strict=True)]
    return days,market,strategy


def test_exact_alpha_beta_paired_blocks_and_rolling():
    _,market,strategy = values()
    r = fit(strategy,market,proxy='SELF_ASSET_BENCHMARK')
    assert r['beta']==pytest.approx(1.35)
    assert r['alpha_daily']==pytest.approx(.0003)
    assert r['r_squared']==pytest.approx(1)
    assert r['inference']['beta_ci']==pytest.approx([1.35,1.35])
    assert r['rolling']['90']['effective_windows']==126
    assert r['rolling']['180']['effective_windows']==36
    assert r['residual_daily_volatility']==pytest.approx(0,abs=1e-14)


def test_alignment_no_variance_and_no_duplicate_records():
    _,market,strategy = values()
    assert fit(strategy[3:],market[:2],proxy='BTC_MARKET_PROXY')['alpha_daily'] is None
    constant = [row|{'daily_return':0} for row in market]
    assert fit(strategy,constant,proxy='BTC_MARKET_PROXY')['status']=='MARKET_ZERO_VARIANCE'
    with pytest.raises(ValueError,match='duplicate'):
        fit([strategy[0],*strategy],market,proxy='BTC_MARKET_PROXY')
    with pytest.raises(ValueError,match='currency'):
        fit(strategy,market,proxy='BTC_MARKET_PROXY',currency='CNY')


def make_oi(day,value,known=True):
    when = datetime.combine(day,datetime.min.time(),tzinfo=UTC)
    receipt = when+timedelta(minutes=10)
    record = Record(venue='BINANCE',instrument='BINANCE:PERP:BTCUSDT',frequency='1d',field='OI',
                    event_time=when,received_at=receipt,known_at=receipt if known else None,
                    availability_proof='FIXTURE' if known else None,revision='fixture',
                    values={'open_interest':Decimal(value)})
    return OIInput(record,'BASE_ASSET',Decimal(1))


def test_oi_units_visibility_zero_and_no_claim_of_direction():
    start = make_oi(START,100)
    latest = make_oi(START+timedelta(days=1),125)
    assert oi_change(start,latest,latest.record.received_at)['value']==pytest.approx(np.log(1.25))
    assert oi_change(start,latest,latest.record.event_time)['status']=='STRICT_PIT_BLOCKED'
    origin_unknown = make_oi(START,100,known=False)
    assert oi_change(origin_unknown,latest,latest.record.received_at)['value'] is None
    zero = make_oi(START+timedelta(days=1),0)
    assert oi_change(start,zero,zero.record.received_at)['reason']=='NONPOSITIVE_OI'


def test_residual_uses_only_preceding_windows_and_future_perturbation():
    days,market,strategy = values()
    rows = [{'date':d,'btc_return':x['daily_return'],'eth_return':y['daily_return'],
             'available_at':datetime.fromisoformat(d+'T00:00:00+00:00')+timedelta(days=1)}
            for d,x,y in zip(days,market,strategy,strict=True)]
    asof = rows[125]['available_at']
    expected = residual_momentum(rows,asof)
    assert expected==pytest.approx(0,abs=1e-12)
    rows[170]['eth_return'] = 100
    assert residual_momentum(rows,asof)==expected
    assert residual_momentum(rows,rows[10]['available_at']) is None


def test_candidate_count_and_no_unregistered_confirmation():
    study = registry()
    assert {r['factor_id'] for r in study}=={OI,RESIDUAL}
    assert all(r['trial_status']=='NOT_STARTED' and r['test_alpha']==.025 for r in study)
    split = ('2021-01-01','2021-02-01','2021-03-01','2022-03-01')
    with pytest.raises(ValueError,match='confirmation'):
        exploratory_diagnostics([],candidate=OI,split=split)
    result = exploratory_diagnostics([],candidate=OI,split=split,explicitly_exploratory=True)
    assert result['status']=='INCONCLUSIVE' and result['economics']=='NOT_EVALUATED'


def test_constant_cash_returns_do_not_estimate_alpha_or_beta():
    _,market,strategy = values()
    cash = [row|{'daily_return':0} for row in strategy]
    r = fit(cash,market,proxy='BTC_MARKET_PROXY')
    assert r['status']=='STRATEGY_ZERO_VARIANCE' and r['alpha_daily'] is None and r['beta'] is None
