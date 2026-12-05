from collections import defaultdict
from datetime import date
from math import sqrt

import numpy as np

from ...quant.cost import ZERO


def datespan(a,b):
    return (date.fromisoformat(b)-date.fromisoformat(a)).days


def metrics(sim, reference=None):
    curve=sim['marks']
    ret=np.array([float(x['daily_return']) for x in curve])
    duration=max(1,datespan(curve[0]['date'],curve[-1]['date'])+1)
    years=duration/365
    net=float(curve[-1]['index'])-1
    cagr=(1+net)**(1/years)-1
    sd=float(np.std(ret,ddof=1)) if len(ret)>1 else 0
    downside=float(np.sqrt(np.mean(np.minimum(ret,0)**2)))
    dd=float(max(x['drawdown'] for x in curve))
    pool=np.array([float(t['return']) for t in sim['trips']])
    wins,losses=pool[pool>0],pool[pool<0]
    positive_pnl=sum((x['pnl'] for x in sim['trips'] if x['pnl']>0),ZERO)
    negative_pnl=-sum((x['pnl'] for x in sim['trips'] if x['pnl']<0),ZERO)
    if len(ret)>=20:
        tail=float(np.quantile(ret,.05))
        shortfall=-float(np.mean(ret[ret<=tail]))
    else:
        tail=shortfall=None
    recovery=streak=0
    for item in curve:
        streak=streak+1 if item['drawdown']>0 else 0
        recovery=max(recovery,streak)
    loss_streak=longest=0
    for item in pool:
        loss_streak=loss_streak+1 if item<0 else 0
        longest=max(longest,loss_streak)
    avg=float(np.mean([float(x['nav']) for x in curve]))
    pnl=float(sim['terminal_mark']-sim['total_flow'])
    attribution=None
    if sum((x['pnl'] for x in sim['trips']),ZERO)>0:
        total=sum((x['pnl'] for x in sim['trips']),ZERO)
        best=sorted((t['pnl'] for t in sim['trips']),reverse=True)
        attribution={'best_trade_share':float(best[0]/total),
                     'best_five_trade_share':float(sum(best[:5],ZERO)/total)}
    basis=float(sim['total_flow'])
    out={'net_return':net,'gross_return':float((sim['terminal_mark']-sim['total_flow']+sim['fee_drag'])/
                                            sim['total_flow']) if basis else None,
         'cagr':cagr,'annualized_return':cagr,'max_drawdown':dd,'drawdown_duration_sessions':recovery,
         'annualized_volatility':sd*sqrt(365) if len(ret)>1 else None,
         'sharpe':float(np.mean(ret)/sd*sqrt(365)) if sd else None,
         'sortino':float(np.mean(ret)/downside*sqrt(365)) if downside else None,
         'calmar':cagr/dd if dd else None,'historical_var95':-tail if tail is not None else None,
         'historical_es95':shortfall,'fills':len(sim['trades']),'round_trips':len(pool),
         'trades_per_year':len(sim['trades'])/years,'max_consecutive_losses':longest,
         'average_trade_return':float(pool.mean()) if len(pool) else None,
         'median_trade_return':float(np.median(pool)) if len(pool) else None,
         'net_expectancy_quote':float(sum((t['pnl'] for t in sim['trips']),ZERO)/len(pool)) if len(pool) else None,
         'profit_factor':float(positive_pnl/negative_pnl) if negative_pnl else None,
         'win_rate':len(wins)/len(pool) if len(pool) else None,
         'payoff_ratio':float(-wins.mean()/losses.mean()) if len(wins) and len(losses) else None,
         'average_holding_days':float(np.mean([t['days'] for t in sim['trips']])) if len(pool) else None,
         'annualized_turnover':float(sim['turnover'])/avg/years if avg else None,
         'market_exposure':float(np.mean([float(r['exposure']) for r in curve])),
         'cost_quote':float(sim['fee_drag']),'annualized_cost_drag':float(sim['fee_drag'])/avg/years if avg else None,
         'terminal_mark':float(sim['terminal_mark']),
         'terminal_exit':float(sim['terminal_exit']) if sim['terminal_exit'] is not None else None,
         'contributions':basis,'net_profit':pnl,'total_gain_on_contributions':pnl/basis if basis else None,
         'timing':'close-before-next-open','constraints_ok':all(r['cash']>=0 and ZERO<=r['exposure']<=1 for r in curve),
         'exit_accounting_ok':not(sim['unresolved_exit'] and curve[-1]['quantity']==0),
         'last_signal_exit_unresolved':sim['unresolved_exit'],'extremes':attribution,
         'worst_complete_trade':min(sim['trips'],key=lambda x:x['return']) if len(pool) else None}
    if reference is not None:
        from .validation import pair
        excess=pair(curve,reference['marks'])
        other=np.array([float(x['daily_return']) for x in reference['marks']])
        tracking=float(np.std(excess,ddof=1)) if len(excess)>1 else 0
        out.update(relative_daily_mean=float(np.mean(excess)),tracking_error=tracking*sqrt(365),
                   information_ratio=float(np.mean(excess)/tracking*sqrt(365)) if tracking else None,
                   benchmark_relative_cagr=cagr-((float(reference['marks'][-1]['index']))**(1/years)-1))
        if len(other)>2 and np.var(other)>1e-18:
            beta=float(np.cov(ret,other)[0,1]/np.var(other,ddof=1))
            out.update(beta=beta,alpha_daily=float(ret.mean()-beta*other.mean()))
        else:
            out.update(beta=None,alpha_daily=None)
    return out


def annual(marks):
    years=defaultdict(list)
    for row in marks:
        years[row['date'][:4]].append(float(row['daily_return']))
    return {year:float(np.prod(np.array(seq)+1)-1) for year,seq in years.items()}


def xirr(curve, initial=0):
    first=date.fromisoformat(curve[0]['date'])
    flows=[]
    if initial:
        flows.append((0,-float(initial)))
    for row in curve:
        if row['flow']:
            flows.append(((date.fromisoformat(row['date'])-first).days,-float(row['flow'])))
    flows.append(((date.fromisoformat(curve[-1]['date'])-first).days+1,float(curve[-1]['nav'])))
    if not any(a<0 for _,a in flows) or flows[-1][1]<=0:
        return None
    def value(r):
        return sum(amount/(1+r)**(d/365) for d,amount in flows)
    lo,hi=-.99,16.
    if value(lo)*value(hi)>0:
        return None
    for _ in range(95):
        mid=(lo+hi)/2
        if value(mid)>0:
            lo=mid
        else:
            hi=mid
    return (lo+hi)/2
