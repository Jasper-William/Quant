"""Date-aligned risk attribution. No trade or strategy dependencies."""
from datetime import date

import numpy as np

from ..factors.evaluation import correlation


def coefficients(x,y):
    xs = x-x.mean()
    ys = y-y.mean()
    variance = float(xs@xs)
    if variance <= np.finfo(float).eps*len(x):
        return None
    beta = float(xs@ys/variance)
    alpha = float(y.mean()-beta*x.mean())
    return alpha,beta


def block_intervals(x,y,block=30,reps=10_000,seed=42):
    n = len(x)
    if n<block or n<3:
        return None
    rng = np.random.default_rng(seed)
    estimates = []
    offsets = np.arange(block)
    batch = 200
    for offset in range(0,reps,batch):
        bases = rng.integers(0,n,size=(min(batch,reps-offset),(n+block-1)//block))
        idx = ((bases[:,:,None]+offsets)%n).reshape(len(bases),-1)[:,:n]
        xx,yy = x[idx],y[idx]
        xxn,yyn = xx-xx.mean(axis=1,keepdims=True),yy-yy.mean(axis=1,keepdims=True)
        variance = np.sum(xxn**2,axis=1)
        valid = variance>np.finfo(float).eps*n
        beta = np.sum(xxn[valid]*yyn[valid],axis=1)/variance[valid]
        alpha = yy[valid].mean(axis=1)-beta*xx[valid].mean(axis=1)
        estimates.extend(np.column_stack((alpha,beta)))
    if len(estimates)<int(reps*.95):
        return None
    ci = np.quantile(estimates,[.025,.975],axis=0)
    se = np.std(estimates,axis=0,ddof=1)
    return {'method':'PAIRED_CIRCULAR_BLOCK_BOOTSTRAP','block':block,'seed':seed,'reps':reps,
            'successful_draws':len(estimates),'alpha_ci':ci[:,0].tolist(),'beta_ci':ci[:,1].tolist(),
            'alpha_se':float(se[0]),'beta_se':float(se[1])}


def from_aligned(days, x, y, *, intervals=True):
    base = {'n':len(days),'first':str(days[0]) if days else None,'last':str(days[-1]) if days else None}
    if len(days)<3:
        return base|{'status':'INSUFFICIENT_PAIRS','alpha_daily':None,'beta':None}
    if float(np.sum((y-y.mean())**2))<=np.finfo(float).eps*len(y):
        return base|{'status':'STRATEGY_ZERO_VARIANCE','alpha_daily':None,'beta':None}
    model = coefficients(x,y)
    if model is None:
        return base|{'status':'MARKET_ZERO_VARIANCE','alpha_daily':None,'beta':None}
    alpha,beta = model
    exposure = beta*x
    residual = y-alpha-exposure
    dispersion = float(np.sum((y-y.mean())**2))
    return base|{'status':'DESCRIPTIVE','alpha_daily':alpha,'alpha_annual_linear':alpha*365,
                 'beta':beta,'r_squared':1-float(residual@residual)/dispersion if dispersion>1e-20 else None,
                 'residual_daily_volatility':float(residual.std(ddof=1)),
                 'tracking_error_annual':float((y-x).std(ddof=1)*np.sqrt(365)),
                 'correlation':correlation(x,y),
                 'inference':block_intervals(x,y) if intervals else None,
                 'arithmetic_contributions':{'alpha':alpha*len(days),'market':float(exposure.sum()),
                                             'residual':float(residual.sum())},
                 'residual_percentiles':np.quantile(residual,[.05,.5,.95]).tolist()}


def series(rows, key='daily_return'):
    result = {}
    for row in rows:
        day = date.fromisoformat(row['date'])
        if day in result:
            raise ValueError('duplicate daily attribution mark')
        value = row.get(key)
        if value is not None and np.isfinite(float(value)):
            result[day] = float(value)
    return result


def fit(strategy, market, *, proxy, currency='USDT', intervals=True, rolling=True):
    """Cash return is zero. Input strategies already exclude external flows."""
    if currency!='USDT' or proxy not in ('BTC_MARKET_PROXY','SELF_ASSET_BENCHMARK'):
        raise ValueError('unsupported proxy or quote currency')
    ys,xs = series(strategy),series(market)
    days = sorted(xs.keys() & ys.keys())
    x = np.asarray([xs[date_] for date_ in days])
    y = np.asarray([ys[date_] for date_ in days])
    result = from_aligned(days,x,y,intervals=intervals)
    result.update(proxy=proxy,currency=currency,alignment='UTC_INTERSECTION_NET_OR_TWR_CASH_ZERO',
                  unpaired=len((xs.keys()|ys.keys())-set(days)),rolling={})
    for size in (90,180) if rolling else ():
        windows = []
        for end in range(size,len(days)+1):
            start = end-size
            model = from_aligned(days[start:end],x[start:end],y[start:end],intervals=False)
            if model['status']=='DESCRIPTIVE':
                windows.append({k:model[k] for k in ('last','beta','alpha_daily','r_squared','residual_daily_volatility')})
        result['rolling'][str(size)] = {'effective_windows':len(windows),
                 'positive_alpha_fraction':sum(w['alpha_daily']>0 for w in windows)/len(windows) if windows else None,
                 'overlapping_retrospective':True,'points':windows}
    return result
