from collections import Counter
from datetime import datetime, timedelta
from math import isfinite
from typing import NamedTuple
import json
import tomllib

import numpy as np

from ..core import UTC, digest, lock, now
from ..factors.evaluation import correlation, inference, ranks, return_summary
from ..factors.store import canonical, require_sha
from .datasets import add_usage
from .funding_capture import next_month, read_funding
from .market import ROOT, publish_record, read_market

PROTOCOL_PATH = 'config/funding_research.toml'


def protocol(settings, path=None):
    with settings.path(path or PROTOCOL_PATH).open('rb') as stream:
        return json.loads(json.dumps(tomllib.load(stream),default=str))


def registration_path(settings, ident):
    return settings.storage/ROOT/'funding_protocols'/f'{require_sha(ident)}.json'


def register(settings,spec,market_id,funding_id):
    meta,_ = read_market(settings,market_id)
    data = read_funding(settings,funding_id)
    target = (spec['start'],spec['end'])
    if (meta['start'],meta['end'])!=target or (data['start'],data['end'])!=target:
        raise ValueError('研究快照覆盖与协议日期不同')
    if (spec['asset']!=meta['instrument'] or spec['interval']!=meta['interval']
            or spec['horizons']!=sorted(set(spec['horizons'])) or min(spec['horizons'])<1
            or spec['primary_horizon'] not in spec['horizons'] or spec['archive_safety_hours']<24
            or not spec['start']<spec['train_end_exclusive']<spec['validation_end_exclusive']<spec['end']):
        raise ValueError('研究协议参数无效')
    identity = dict(spec=spec,market_snapshot=market_id,funding_snapshot=funding_id)
    ident = digest(canonical(identity))
    path = registration_path(settings,ident)
    with lock(settings):
        if path.is_file():
            return json.loads(path.read_bytes())
        item = identity | dict(id=ident,registered_at=now(),evaluations=('local_observed','archive_estimate'))
        publish_record(path,item)
    return item


class Settlement(NamedTuple):
    timestamp: datetime
    interval_hours: int
    rate: float


def settlement(record):
    # Frozen capture schema is timestamp, reported hours, then fractional rate.
    timestamp,hours,rate = record
    stamp=datetime.fromisoformat(timestamp)
    if (stamp.utcoffset()!=UTC.utcoffset(None) or type(hours) is not int or hours<=0
            or isinstance(rate,bool) or not isfinite(rate) or abs(rate)>=1):
        raise ValueError('Funding 快照的结算记录格式无效')
    return Settlement(stamp,hours,rate)


def release_signals(data,spec,mode):
    if mode not in ('local_observed','archive_estimate'):
        raise ValueError('Funding 时点模式无效')
    signals,rejected = [],Counter()
    for month in data['months']:
        period = datetime.fromisoformat(month['month']).replace(tzinfo=UTC)
        finish = next_month(period.date())
        release_floor = datetime.combine(finish,datetime.min.time(),UTC)
        events = [settlement(item) for item in month['events']]
        stamps = [event.timestamp for event in events]
        margin = timedelta(milliseconds=spec.get('settlement_timestamp_tolerance_ms',1000))
        if len(events)<spec['min_events_per_month'] or len(set(stamps))!=len(events):
            rejected['insufficient_or_duplicate_events'] += 1
            continue
        if (any(left>=right for left,right in zip(stamps,stamps[1:])) or
                any(not period<=stamp<release_floor for stamp in stamps)):
            rejected['timestamps_outside_month'] += 1
            continue
        if (stamps[0]-period>=timedelta(hours=events[0].interval_hours)-margin
                or release_floor-stamps[-1]>timedelta(hours=events[-1].interval_hours)+margin or
                any(current-previous>timedelta(hours=max(prev_event.interval_hours,curr_event.interval_hours))+margin
                    for previous,current,prev_event,curr_event in zip(stamps,stamps[1:],events,events[1:]))):
            rejected['missing_reported_settlement'] += 1
            continue
        if mode=='local_observed':
            available = datetime.fromisoformat(month['captured_at'])
        else:
            first_evidence = max(datetime.fromisoformat(month[key]) for key in ('object_last_modified','checksum_last_modified'))
            available = max(release_floor,first_evidence)+timedelta(hours=spec['archive_safety_hours'])
        signals.append(dict(month=month['month'], available=available,
                            signal=float(np.mean([event.rate for event in events])),event_count=len(events)))
    return signals,dict(rejected)


def label_signals(signals,bars,start,end,horizon):
    from bisect import bisect_right
    times = [bar['open_time_utc'] for bar in bars]
    chosen = {}
    for item in sorted(signals,key=lambda x:(x['available'],x['month'])):
        index = bisect_right(times,item['available'])
        if index>=len(bars):
            continue
        previous = chosen.get(index)
        if previous is None or item['month']>previous['month']:
            chosen[index] = item
    cohort = []
    latest_month = None
    for index, item in sorted(chosen.items()):
        if latest_month is not None and item['month']<=latest_month:
            continue
        latest_month = item['month']
        terminal = index+horizon-1
        if terminal>=len(bars):
            continue
        opening,close = times[index],bars[terminal]['available_at_utc']
        if (not start<=item['available']<end or not start<=opening or close>=end
                or times[terminal]-opening!=timedelta(days=horizon-1)):
            continue
        cohort.append(item | dict(entry=opening, target_end=close,
                                  value=bars[terminal]['close']/bars[index]['open']-1))
    return cohort


def utc_day(value):
    return datetime.fromisoformat(value).replace(tzinfo=UTC)


def statistics(spec,data,bars):
    bounds = dict(train=(utc_day(spec['start']),utc_day(spec['train_end_exclusive'])),
                  validation=(utc_day(spec['train_end_exclusive']),utc_day(spec['validation_end_exclusive'])),
                  test=(utc_day(spec['validation_end_exclusive']),utc_day(spec['end'])+timedelta(days=1)))
    modes = {}
    for mode in ('local_observed','archive_estimate'):
        signals,rejected = release_signals(data,spec,mode)
        groups={}
        for split,(left,right) in bounds.items():
            cases=[]
            for horizon in spec['horizons']:
                rows=label_signals(signals,bars,left,right,horizon)
                train=label_signals(signals,bars,*bounds['train'],horizon)
                x=np.array([row['signal'] for row in rows])
                y=np.array([row['value'] for row in rows])
                ticks=np.arange(len(rows))
                edge=np.quantile([row['signal'] for row in train],[1/3,2/3]) if len(train)>=spec['min_pairs'] else None
                q=np.searchsorted(edge,x,side='right') if edge is not None else np.array([])
                by_group=[return_summary(y[q==i]) for i in range(3)] if edge is not None else []
                rank_stats=inference(ranks(x),ranks(y),ticks,spec['hac_lag'],spec['min_pairs'])
                steadiness=[]
                for half in np.array_split(np.arange(len(rows)),2):
                    steadiness.append(correlation(ranks(x[half]),ranks(y[half])) if len(half)>=4 else None)
                costs={}
                for cost in spec['cost_per_side_bps']:
                    rate=cost/10000
                    breakeven=(1+rate)/(1-rate)-1
                    low=y[q==0] if edge is not None else np.array([])
                    costs[str(cost)]=dict(break_even=breakeven,
                                          low_funding_mean_net=float(np.mean((1+low)*(1-rate)/(1+rate)-1)) if len(low) else None)
                cases.append(dict(horizon=horizon,n=len(rows),pearson=correlation(x,y),
                                  rank=rank_stats,quantiles=by_group,
                                  subperiod_rank=steadiness,return_summary=return_summary(y),cost_scenarios=costs))
            order=sorted((case for case in cases if case['rank']['p'] is not None),key=lambda row:row['rank']['p'])
            adjusted=0.
            for i,case in enumerate(order):
                adjusted=max(adjusted,min(1.,(len(cases)-i)*case['rank']['p']))
                case['rank']['p_holm']=adjusted
            for case in cases:
                case['rank'].setdefault('p_holm',None)
            groups[split]=cases
        first=min((item['available'] for item in signals),default=None)
        modes[mode]=dict(usable_months=len(signals),first_available=first.isoformat() if first else None,
                         rejected_months=rejected,splits=groups,
                         hypothesis_result='inconclusive_no_independent_window' if mode=='archive_estimate'
                         else 'insufficient_contemporaneous_observations' if not any(r['n'] for r in groups['test'])
                         else 'requires_independent_validation')
    return modes


def run(settings,ident):
    reg=json.loads(registration_path(settings,ident).read_bytes())
    identity={name:reg[name] for name in ('spec','market_snapshot','funding_snapshot')}
    if reg['id']!=ident or digest(canonical(identity))!=ident:
        raise ValueError('Funding 预注册记录校验失败')
    out=settings.storage/ROOT/'funding_results'/f'{ident}.json'
    if out.is_file():
        envelope=json.loads(out.read_bytes())
        if digest(canonical(envelope['result']))!=envelope['sha256']:
            raise ValueError('Funding 实验结果校验失败')
        return envelope['result']
    meta,frame=read_market(settings,reg['market_snapshot'])
    data=read_funding(settings,reg['funding_snapshot'])
    spec=reg['spec']
    left=utc_day(spec['start'])
    split1=utc_day(spec['train_end_exclusive'])
    split2=utc_day(spec['validation_end_exclusive'])
    right=utc_day(spec['end'])+timedelta(days=1)
    usage=[add_usage(settings,spec['asset'],meta['source'],'1d',a,b,meta['id'],purpose,'Frozen Funding release protocol',ident)
           for purpose,a,b in (('training',left,split1),('validation',split1,split2),('viewed_holdout',split2,right))]
    usage.append(add_usage(settings,spec['funding_instrument'],data['source'],'monthly',left,right,
                           reg['funding_snapshot'],'exploratory','Historical Funding artifacts; earlier local use unproven',ident))
    result=dict(id=ident,registered_at=reg['registered_at'],market_snapshot=meta['id'],
                funding_snapshot=reg['funding_snapshot'],completed_at=now(),market_rows=meta['rows'],
                archive_months=len(data['months']),datasets=usage,
                modes=statistics(spec,data,frame.to_dicts()))
    with lock(settings):
        if out.is_file():
            saved=json.loads(out.read_bytes())
            if digest(canonical(saved['result']))!=saved['sha256']:
                raise ValueError('Funding 实验结果校验失败')
            return saved['result']
        publish_record(out,dict(result=result,sha256=digest(canonical(result))))
    return result
