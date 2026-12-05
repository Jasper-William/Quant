"""Two bounded candidate definitions. Neither is imported by the forward engine."""
from dataclasses import dataclass
from datetime import date, timedelta
from decimal import Decimal
from math import log

import numpy as np

from ..factors.evaluation import correlation, inference, ranks
from .attribution import coefficients
from .forward.ledger import digest
from .point_in_time import Record, as_of, utc

OI = 'OI_CHANGE_V1'
RESIDUAL = 'RESIDUAL_MOMENTUM_V1'
FAMILY = 'V50_TWO_CANDIDATE_BONFERRONI'


def registry():
    common = {'version':1,'role':'PREDICTIVE_CANDIDATE','target_horizon':'1 UTC day','lag':1,
              'owner':'DOROTHY Research','multiple_test_family':FAMILY,'family_alpha':.05,'test_alpha':.025,
              'minimum_pairs':180,'primary_metric':'PARTIAL_RANK_IC','economic_validation':'NOT_EVALUATED',
              'cost_model':None,'validation_split':None,'trial_status':'NOT_STARTED',
              'missing_policy':'NO_IMPUTATION','null':'conditional rank association absent',
              'available_at_rule':'complete and visible by actual calculation time'}
    data = {
        OI:common|{'factor_id':OI,'definition':'log(OI_t / OI_t-1)','source':'BINANCE BTCUSDT perpetual',
            'units':'log ratio of consistent base or contract OI','universe':['BTC'],
            'lookback':2,'warmup':2,'hypothesis':'next-day BTC net price return with lagged price risk control',
            'alternative':'two-sided','dependencies':['point_in_time','native_derivatives'],
            'status':'STRICT_PIT_BLOCKED','known_limitations':['No verified daily PIT series','OI is non-directional']},
        RESIDUAL:common|{'factor_id':RESIDUAL,'definition':'sum of 20 ETH residuals from preceding 90-day OLS',
            'source':'Binance spot BTCUSDT and ETHUSDT','units':'arithmetic return','universe':['ETH','BTC proxy'],
            'lookback':20,'warmup':110,'hypothesis':'positive residual momentum and next-day ETH return',
            'alternative':'greater','dependencies':['attribution'],
            'status':'IMPLEMENTED_DIAGNOSTIC','known_limitations':['price-derived','awaits separate preregistration']}
    }
    return [row|{'registration_hash':digest(row),'hash_role':'DEFINITION_ONLY'} for row in data.values()]


@dataclass(frozen=True)
class OIInput:
    record: Record
    unit: str
    multiplier: Decimal


def oi_change(previous, current, decision):
    decision = utc(decision)
    a,b = previous.record,current.record
    if (a.stream!=b.stream or a.field!='OI' or a.frequency not in ('1d','5m')
            or b.event_time-a.event_time!=timedelta(days=1)
            or previous.unit!=current.unit or previous.unit not in ('BASE_ASSET','CONTRACTS')
            or previous.multiplier!=current.multiplier or previous.multiplier<=0):
        return {'status':'DATA_BLOCKED','value':None,'reason':'GAP_OR_INCOMPARABLE_UNIT'}
    if any(row.received_at>decision for row in (a,b)) or len(as_of([a,b],decision))!=2:
        return {'status':'STRICT_PIT_BLOCKED','value':None,'reason':'VISIBILITY_UNPROVEN'}
    values = [row.values.get('open_interest',row.values.get('reported_oi')) for row in (a,b)]
    if any(value is None or value<=0 for value in values):
        return {'status':'DATA_BLOCKED','value':None,'reason':'NONPOSITIVE_OI'}
    return {'status':'IMPLEMENTED_DIAGNOSTIC','value':log(float(values[1]/values[0])),
            'reason':None,'units':current.unit,'available_at':max(a.received_at,b.received_at).isoformat()}


def residual_momentum(rows, decision):
    """ETH paired returns observed by decision. Fit each residual on strictly preceding days."""
    decision = utc(decision)
    visible = sorted((row for row in rows if utc(row['available_at'])<=decision),
                     key=lambda row:row['date'])
    dates = [date.fromisoformat(row['date']) for row in visible]
    if len(dates)!=len(set(dates)):
        raise ValueError('duplicate residual input date')
    visible = visible[-110:]
    dates = dates[-110:]
    if len(dates)<110 or any(b-a!=timedelta(days=1) for a,b in zip(dates,dates[1:])):
        return None
    if any(day>=decision.date() for day in dates):
        raise ValueError('daily return precedes its daily close')
    x = np.asarray([row['btc_return'] for row in visible],dtype=float)
    y = np.asarray([row['eth_return'] for row in visible],dtype=float)
    if not (np.isfinite(x).all() and np.isfinite(y).all()):
        return None
    residuals = []
    for end in range(90,110):
        model = coefficients(x[end-90:end],y[end-90:end])
        if model is None:
            return None
        alpha,beta = model
        residuals.append(float(y[end]-alpha-beta*x[end]))
    return float(sum(residuals))


def exploratory_diagnostics(rows, *, candidate, split, explicitly_exploratory=False):
    """Fixed one-day outturns with a UTC split. Cannot produce confirmation or orders."""
    if not explicitly_exploratory or candidate not in (OI,RESIDUAL):
        raise ValueError('no registered confirmation run is authorized')
    first, day_validation, day_holdout, stop = (date.fromisoformat(value) for value in split)
    if not first<day_validation<day_holdout<stop:
        raise ValueError('ordered, nonoverlapping date splits required')
    dates = [date.fromisoformat(row['date']) for row in rows]
    if dates!=sorted(set(dates)) or any(not first<=day<stop for day in dates):
        raise ValueError('unregistered coverage or disorder')
    values = [row for row,day in zip(rows,dates,strict=True) if day_holdout<=day and
              day+timedelta(days=1)<stop and row.get('feature') is not None and row.get('known',False)
              and row.get('target_return') is not None and row.get('price_baseline') is not None]
    n = len(values)
    if n<180:
        return {'status':'INCONCLUSIVE','evidence':'EXPLORATORY_ONLY','samples':n,'economics':'NOT_EVALUATED'}
    x,y,z = (np.asarray([v[k] for v in values],dtype=float)
             for k in ('feature','target_return','price_baseline'))
    if not all(np.isfinite(s).all() for s in (x,y,z)):
        raise ValueError('nonfinite candidate diagnostics')
    zr, xr, yr = ranks(z),ranks(x),ranks(y)
    b_x,b_y = coefficients(zr,xr),coefficients(zr,yr)
    dates = np.asarray([date.fromisoformat(row['date']).toordinal() for row in values])
    risk_adjusted = None
    if b_x and b_y:
        risk_adjusted = inference(xr-b_x[0]-b_x[1]*zr,yr-b_y[0]-b_y[1]*zr,dates,30,180)
    return {'status':'EXPLORATORY_ONLY','samples':n,'rank_ic':correlation(xr,yr),
            'feature_baseline_rank_correlation':correlation(xr,zr),'adjusted_diagnostic':risk_adjusted,
            'family_alpha':.05,'confirmatory_p':None,'economics':'NOT_EVALUATED'}
