from datetime import timedelta
from math import sqrt

import numpy as np

from .cost import ZERO


def summary(result,baseline=None):
    curve=result['nav']
    if not curve:
        raise ValueError('没有可用净值序列')
    initial=result['initial_cash']
    final=curve[-1]['nav']
    fills=result['trades']
    net=final/initial-1
    days=max(1,(curve[-1]['timestamp']-curve[0]['open_time']).days)
    annual=float(final/initial)**(365/days)-1
    periodic=[float(curve[0]['nav']/initial-1)]
    periodic.extend(float(right['nav']/left['nav']-1) for left,right in zip(curve,curve[1:])
                    if right['timestamp']-left['timestamp']==timedelta(days=1))
    observations=np.array(periodic)
    sd=float(np.std(observations,ddof=1)) if len(observations)>1 else 0.
    down=float(np.sqrt(np.mean(np.minimum(observations,0)**2)))
    mean=float(np.mean(observations))
    dd=max(row['drawdown'] for row in curve)
    fees=sum((fill['fee'] for fill in fills),ZERO)
    slippage=sum((fill['slippage'] for fill in fills),ZERO)
    gross=final-initial+fees+slippage
    volume=sum((fill['notional'] for fill in fills),ZERO)
    trips=result['trips']
    wins=[float(x) for x in trips if x>0]
    losses=[float(-x) for x in trips if x<0]
    return dict(total_return=float(net),annual_return=annual,annual_volatility=sd*sqrt(365),
                sharpe=mean/sd*sqrt(365) if sd else None,sortino=mean/down*sqrt(365) if down else None,
                max_drawdown=float(dd),calmar=annual/float(dd) if dd else None,
                win_rate=len(wins)/len(trips) if trips else None,
                payoff_ratio=float(np.mean(wins)/np.mean(losses)) if wins and losses else None,
                expectancy_usdt=float(np.mean([float(x) for x in trips])) if trips else None,
                trades=len(fills),buys=sum(r['side']=='BUY' for r in fills),sells=sum(r['side']=='SELL' for r in fills),
                round_trips=len(trips),fees=float(fees),slippage=float(slippage),traded_notional=float(volume),
                turnover=float(volume/(sum((row['nav'] for row in curve),ZERO)/len(curve))),
                exposure=float(np.mean([float(row['exposure']) for row in curve])),
                active_return=float(net)-baseline if baseline is not None else None,
                break_even=float(result['break_even_return']) if result['break_even_return'] is not None else None,
                cost_share_of_positive_gross=float((fees+slippage)/gross) if gross>0 else None,
                gross_accounting_return=float(gross/initial),observed_daily_returns=len(observations))
