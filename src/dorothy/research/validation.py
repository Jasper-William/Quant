"""Reproducible strategy diagnostics with point-in-time and admission gates."""
from datetime import datetime, timedelta, timezone
from decimal import Decimal
import json
from math import sqrt
from typing import Literal

import numpy as np
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from ..core import digest, lock
from ..factors.store import canonical, require_sha
from ..quant.micro.entries import EVENT, STATE, entry
from ..quant.micro.research import Bar, candidate_signal
from .datasets import add_usage, classify
from .market import publish_record
from .point_in_time import as_of, read_snapshot, utc
from .regime import research_state

ROOT = 'gold/research/validation'
ENGINE_VERSION = 'v4.4-entry-diagnostics-v1'


class Study(BaseModel):
    model_config = ConfigDict(extra='forbid', frozen=True)
    snapshot: str = Field(pattern=r'^[0-9a-f]{64}$')
    hypothesis: str = Field(min_length=8,max_length=600)
    starts: tuple[datetime, ...] = Field(min_length=1,max_length=25)
    durations: tuple[Literal[120,150,180], ...] = Field(min_length=1,max_length=25)
    fast: int = Field(ge=1,le=120)
    slow: int = Field(ge=2,le=240)
    original_window: int = Field(ge=3,le=240)
    mode: Literal['strict','estimate']
    seed: int
    intended_use: Literal['exploratory','independent_candidate'] = 'exploratory'
    holdout: str = Field(min_length=3,max_length=180)
    inference: str = Field(min_length=3,max_length=180)
    risk_authority: str | None = None
    code_use: Literal['diagnostic'] = 'diagnostic'
    fee_model: Literal['EXECUTABLE_FEES_UNAVAILABLE'] = 'EXECUTABLE_FEES_UNAVAILABLE'
    benchmark: Literal['cash_and_observed_asset_close'] = 'cash_and_observed_asset_close'

    @field_validator('starts')
    @classmethod
    def times(cls, starts):
        return tuple(utc(value) for value in starts)

    @model_validator(mode='after')
    def design(self):
        if len(self.starts)!=len(self.durations) or tuple(sorted(set(self.starts)))!=self.starts:
            raise ValueError('starts must be ordered and match fixed durations')
        if self.fast>=self.slow:
            raise ValueError('fast lookback must be shorter')
        if self.mode=='estimate' and self.intended_use!='exploratory':
            raise ValueError('estimated availability can only be exploratory')
        return self


def register(settings, plan, code_sha):
    if len(code_sha)!=40 or any(c not in 'abcdef0123456789' for c in code_sha):
        raise ValueError('git commit required')
    metadata,_=read_snapshot(settings,plan.snapshot)
    if metadata['field']!='TRADE' or metadata['frequency']!='1m':
        raise ValueError('preregistered diagnostic requires a minute trade snapshot')
    identity={'study':plan.model_dump(mode='json'),'code':code_sha,'version':ENGINE_VERSION}
    ident=digest(canonical(identity))
    path=settings.storage/ROOT/ident/'registration.json'
    with lock(settings):
        if path.exists():
            receipt=json.loads(path.read_bytes())
            if (receipt['id']!=ident or receipt['study']!=identity['study'] or receipt['code']!=code_sha
                or receipt['receipt_sha256']!=digest(canonical({k:v for k,v in receipt.items() if k!='receipt_sha256'}))):
                raise ValueError('preregistration changed')
            return receipt
        end=max(start+timedelta(minutes=length) for start,length in zip(plan.starts,plan.durations,strict=True))
        earliest=plan.starts[0]-timedelta(minutes=max(plan.original_window,plan.slow+1))
        eligibility=classify(settings,metadata['instrument'],earliest,end)
        if plan.intended_use=='independent_candidate' and eligibility['eligibility']!='unverified_candidate':
            raise ValueError('used or overlapping data cannot be independent')
        receipt=identity | {'eligibility_at_registration':eligibility,
                            'id':ident,'registered_at':datetime.now(timezone.utc).isoformat()}
        receipt['receipt_sha256']=digest(canonical(receipt))
        publish_record(path,receipt)
    return receipt


def bars_for(records, decision, mode, count):
    visible=as_of(records,decision,mode=mode)[-count:]
    return [Bar(instrument=r.instrument,open_at=r.event_time-timedelta(minutes=1),closed_at=r.event_time,
                available_at=r.visibility(mode),close=r.values['close']) for r in visible]


def session_diagnostics(records, study, start, duration):
    minute=timedelta(minutes=1)
    count=max(study.original_window,study.slow+1)
    signals={'original_trend':0,EVENT:0,STATE:0,'cash':0}
    decision_times=0
    for offset in range(duration):
        when=start+offset*minute
        bars=bars_for(records,when,study.mode,count)
        if len(bars)<count or bars[-1].closed_at!=when:
            continue
        decision_times+=1
        original=candidate_signal(bars,as_of=when,strategy='trend',interval=1,lookback=study.original_window)
        signals['original_trend']+=int(original is not None and original.direction=='LONG')
        for strategy in (EVENT,STATE):
            result=entry(bars,decision=when,interval=minute,fast=study.fast,slow=study.slow,strategy=strategy)
            signals[strategy]+=int(result['status']=='CANDIDATE')
    beginning=bars_for(records,start,study.mode,1)
    ending=bars_for(records,start+duration*minute,study.mode,1)
    move=None
    if (beginning and ending and beginning[0].closed_at==start
        and ending[0].closed_at==start+duration*minute):
        move=str(ending[0].close/beginning[0].close-Decimal(1))
    state=research_state(records,start,mode=study.mode,snapshot=study.snapshot)
    return {'start':start.isoformat(),'minutes':duration,'status':'OBSERVED' if decision_times else 'BLOCKED',
            'decision_minutes':decision_times,'candidate_counts':signals,'asset_close_change':move,
            'regime':{'trend':state['trend'],'volatility':state['volatility'],'liquidity':state['liquidity']},
            'execution':'MODEL_BLOCKED'}


def evaluate(settings, ident):
    ident=require_sha(ident)
    root=settings.storage/ROOT/ident
    receipt=json.loads((root/'registration.json').read_bytes())
    stored=receipt.pop('receipt_sha256')
    computed=digest(canonical({k:receipt[k] for k in ('study','code','version')}))
    if receipt['id']!=ident or computed!=ident or digest(canonical(receipt))!=stored:
        raise ValueError('preregistration changed')
    plan=Study.model_validate(receipt['study'])
    metadata,records=read_snapshot(settings,plan.snapshot)
    # Enforce single venue and interval at the research boundary.
    if metadata['frequency']!='1m' or metadata['field']!='TRADE':
        raise ValueError('study snapshot is incompatible')
    windows=[session_diagnostics(records,plan,start,length) for start,length in zip(plan.starts,plan.durations,strict=True)]
    result={'id':ident,'receipt_sha256':stored,'snapshot':plan.snapshot,'engine':ENGINE_VERSION,
            'market_qualification':'EXPLORATORY_ONLY' if any(x['decision_minutes'] for x in windows) else 'MODEL_BLOCKED',
            'paper_admission':'BLOCKED','intraday_decision':'INTRADAY_PAPER_ONLY','execution':'MODEL_BLOCKED',
            'reason':'EXECUTABLE_BOOK_FEES_AND_INDEPENDENT_EVIDENCE_REQUIRED',
            'funding_inference':'BLOCKED','windows':windows,'investigated_asset':metadata['instrument']}
    for window,start,length in zip(windows,plan.starts,plan.durations,strict=True):
        if window['decision_minutes']:
            warmup=timedelta(minutes=max(plan.slow+1,plan.original_window))
            add_usage(settings,metadata['instrument'],metadata['venue'],metadata['frequency'],start-warmup,
                      start+timedelta(minutes=length+1),plan.snapshot,'exploratory',
                      'V4.4 minute entry diagnostics',experiment=ident)
    with lock(settings):
        publish_record(root/'result.json',result)
    return result


def alpha_beta(strategy, market, *, minimum, bandwidth):
    """Aligned equally spaced excess returns. Confidence intervals use Bartlett HAC."""
    if type(bandwidth) is not int or bandwidth<0 or type(minimum) is not int or minimum<8:
        raise ValueError('invalid statistical protocol')
    y,x = np.asarray(strategy,dtype=float),np.asarray(market,dtype=float)
    if y.ndim!=1 or x.shape!=y.shape or not np.isfinite(x).all() or not np.isfinite(y).all():
        raise ValueError('returns must be fully aligned and finite')
    n=len(x)
    if n<minimum or bandwidth>=n-2 or np.var(x)<=1e-20:
        return {'status':'N/A','samples':n}
    design=np.column_stack((np.ones(n),x))
    estimates=np.linalg.lstsq(design,y,rcond=None)[0]
    errors=design*(y-design@estimates)[:,None]
    meat=errors.T@errors
    for lag in range(1,bandwidth+1):
        cross=errors[lag:].T@errors[:-lag]
        meat+=(1-lag/(bandwidth+1))*(cross+cross.T)
    cross_product=design.T@design
    if np.linalg.cond(cross_product)>1e12:
        return {'status':'N/A','samples':n}
    inverse=np.linalg.inv(cross_product)
    variances=np.diag(inverse@meat@inverse)
    if not np.isfinite(variances).all() or np.min(variances)<-1e-12:
        return {'status':'N/A','samples':n}
    alpha,beta=map(float,estimates)
    span=1.96*sqrt(max(float(variances[0]),0.0))
    return {'status':'AVAILABLE','samples':n,'alpha':alpha,'beta':beta,
            'alpha_95':[alpha-span,alpha+span],'bandwidth':bandwidth}


def holm(pvalues):
    if any(not np.isfinite(value) or not 0<=value<=1 for value in pvalues):
        raise ValueError('invalid p value')
    output=[0.0]*len(pvalues)
    previous=0.0
    for rank,index in enumerate(sorted(range(len(pvalues)),key=pvalues.__getitem__)):
        previous=min(1.0,max(previous,(len(pvalues)-rank)*pvalues[index]))
        output[index]=previous
    return output


def cost_attribution(*, path_gross, fees, spread_slippage, funding_paid, liquidation_fee):
    """Attribute one fixed execution path using a pre-friction PnL reference."""
    gross, fee, friction, funding, liquidation = map(
        lambda value: Decimal(str(value)), (path_gross,fees,spread_slippage,funding_paid,liquidation_fee))
    if (any(not item.is_finite() for item in (gross,fee,friction,funding,liquidation))
            or min(fee,friction,liquidation)<0):
        raise ValueError('invalid cost accounting values')
    total=fee+friction+funding+liquidation
    return {'gross':gross, 'net':gross-total,'fees':fee,'spread_slippage':friction,
            'funding_paid':funding,'liquidation_fee':liquidation,
            'cost_over_gross':total/gross if gross>Decimal('0.000001') else None}


def survival(sessions):
    """Never pool cash-only sessions into the opened-exposure denominator."""
    def tally(values):
        return {'sessions':len(values), 'positive_equity':sum(row['equity']>0 for row in values),
                'above_minimum':sum(row['available']>=row['minimum'] for row in values),
                'no_liquidation':sum(not row['liquidated'] for row in values),
                'complete':sum(row['completed'] for row in values)}
    items=list(sessions)
    return {'all':tally(items),'opened_only':tally([row for row in items if row['opened']])}
