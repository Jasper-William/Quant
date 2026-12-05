"""Frozen time partitions and paired time-series inference."""
from calendar import monthrange
from datetime import date, timedelta
from hashlib import sha256
from pathlib import Path
import json

import numpy as np

from .data import read_data, serialized


def add_months(day, months):
    year, month0=divmod(day.year*12+day.month-1+months,12)
    return date(year,month0+1,min(day.day,monthrange(year,month0+1)[1]))


def chronological(count):
    if count<5:
        raise ValueError('insufficient series for chronological split')
    dev=count*60//100
    val=count*80//100
    return {'development':(0,dev),'validation':(dev,val),'holdout':(val,count),'full':(0,count)}


def rolling(bars):
    origin=bars[0].session_date
    dates=[row.session_date for row in bars]
    from bisect import bisect_left
    for number in range(0,1000,12):
        start=add_months(origin,number+36)
        end=add_months(start,12)
        if end>dates[-1]+timedelta(days=1):
            return
        yield bisect_left(dates,add_months(origin,number)),bisect_left(dates,start),bisect_left(dates,end)


def freeze_windows(snapshot, output):
    folder=Path(snapshot)
    payload=(folder/'manifest.json').read_bytes()
    manifest=json.loads(payload)
    frozen={'manifest_sha256':sha256(payload).hexdigest(),'markets':{}}
    for name,details in manifest['markets'].items():
        if details['status']!='AVAILABLE':
            continue
        bars=read_data(folder,name,manifest)
        frozen['markets'][name]={k:{'indices':[a,b],'first':str(bars[a].session_date),
                                     'last':str(bars[b-1].session_date)}
                                for k,(a,b) in chronological(len(bars)).items()}
    path=Path(output)
    with path.open('xb') as stream:
        stream.write(serialized(frozen))
    return frozen


def pair(left,right):
    if [r['date'] for r in left]!=[r['date'] for r in right]:
        raise ValueError('unpaired strategy and benchmark returns')
    return np.array([float(a['daily_return']-b['daily_return']) for a,b in zip(left,right,strict=True)])


def bootstrap(excess, block, *, reps=10000, seed=42):
    values=np.asarray(excess,dtype=float)
    if values.ndim!=1 or not np.isfinite(values).all() or block<=0 or reps<=0:
        raise ValueError('invalid paired bootstrap inputs')
    n=values.size
    if n<block or n<2:
        return None,None
    blocks=(n+block-1)//block
    rng=np.random.default_rng(seed)
    offsets=np.arange(block)
    means=[]
    for lo in range(0,reps,400):
        base=rng.integers(0,n,size=(min(400,reps-lo),blocks))
        idx=((base[:,:,None]+offsets)%n).reshape(-1,blocks*block)[:,:n]
        means.extend(values[idx].mean(axis=1))
    sample=np.asarray(means)
    mean=float(values.mean())
    low,high=np.quantile(sample,[.025,.975])
    p=(np.count_nonzero(sample-mean>=mean)+1)/(reps+1)
    return {'mean':mean,'ci_low':float(low),'ci_high':float(high),'one_sided_p':float(p),
            'samples':n,'equivalent_blocks':n//block,'block':block,'reps':reps,
            'resolution_daily_95_halfwidth':float((high-low)/2)}, sample


def decision(main, high, externals, *, history_months, overlap, protocol, verified_independent=False):
    gates=protocol['gates']
    if not main or 'bootstrap' not in main or main['bootstrap'] is None:
        return {'verdict':'BLOCKED','failed':[],'availability':['BTC_RESULT_UNAVAILABLE']}
    m=main['metrics']
    b=main['bootstrap']
    below=[]
    if not history_months:
        below.append('minimum_24_calendar_months')
    if m['round_trips']<gates['minimum_round_trips']:
        below.append('minimum_10_complete_round_trips')
    if b['equivalent_blocks']<gates['minimum_blocks']:
        below.append('minimum_20_effective_blocks')
    checks={'positive_net':m['net_return']>0,'positive_cagr':m['cagr']>0,
            'positive_trade_expectancy':(m['average_trade_return'] or 0)>0,
            'profit_factor_gt_one':m['profit_factor'] is not None and m['profit_factor']>1,
            'positive_b3_excess':b['mean']>0,'positive_ci_lower':b['ci_low']>0,
            'positive_high_cost':bool(high and high['metrics']['net_return']>0 and high['bootstrap'] and
                                     high['bootstrap']['mean']>0),
            'any_external_positive':any(x['metrics']['net_return']>0 and x['bootstrap'] and
                                        x['bootstrap']['mean']>0 for x in externals),
            'drawdown_within_35_percent':m['max_drawdown']<=gates['max_drawdown'],
            'nonnegative_cash_and_no_leverage':m['constraints_ok'],
            'no_failed_exit_marked_closed':m['exit_accounting_ok']}
    failed=[k for k,v in checks.items() if not v]
    if below:
        verdict='INCONCLUSIVE'
    elif b['ci_high']<=0:
        verdict='NEGATIVE_EDGE_EVIDENCE'
    elif all(checks.values()):
        verdict='PASS' if verified_independent and not overlap else 'PROVISIONAL_PASS'
    elif failed==['positive_ci_lower'] or (all(checks[k] for k in checks if k!='any_external_positive')
                                            and len(externals)<2):
        verdict='INCONCLUSIVE'
    else:
        verdict='FAIL_GATE'
    return {'verdict':verdict,'failed':failed,'availability':below,'checks':checks,
            'holdout':('PSEUDO_OUT_OF_SAMPLE' if overlap else
                       'VERIFIED_INDEPENDENT' if verified_independent else 'UNVERIFIED_INDEPENDENCE'),
            'cost_constrained':m['gross_return']>0 and m['net_return']<=0}
