"""Causal market-state classifications based on closed BTC spot daily bars."""
from collections import deque
from dataclasses import asdict, dataclass
from datetime import timedelta
from math import isfinite, log, sqrt

import numpy as np


@dataclass(frozen=True)
class RegimeSettings:
    fast: int = 20
    slow: int = 60
    spread: float = .01
    volatility_window: int = 20
    low_volatility: float = .35
    high_volatility: float = .65

    def __post_init__(self):
        if (not 1 <= self.fast < self.slow <= 2000 or not 2 <= self.volatility_window <= 2000
                or not isfinite(self.high_volatility) or not 0 <= self.low_volatility < self.high_volatility
                or not isfinite(self.spread) or self.spread < 0):
            raise ValueError('市场状态参数无效')


class RegimeEngine:
    def __init__(self,settings=RegimeSettings(), *, period=timedelta(days=1)):
        self.settings = settings
        self.period = period
        self.last_open = None
        self.last_available = None
        self.closes = deque(maxlen=max(settings.slow,settings.volatility_window+1))

    def update(self,bar):
        current, available = bar['open_time_utc'], bar['available_at_utc']
        close = float(bar['close'])
        if (not isfinite(close) or close <= 0 or available < current+self.period
                or self.last_open and current <= self.last_open):
            raise ValueError('市场状态只接收按 UTC 顺序输入的已结束日线')
        if self.last_open and current-self.last_open != self.period:
            self.closes.clear()
        self.last_open, self.last_available = current,available
        self.closes.append(close)
        p = self.settings
        history = list(self.closes)
        spread = (float(np.mean(history[-p.fast:])/np.mean(history[-p.slow:])-1)
                  if len(history)>=p.slow else None)
        if len(history)>p.volatility_window:
            returns = np.diff(np.log(history[-p.volatility_window-1:]))
            volatility = float(np.std(returns,ddof=1)*sqrt(timedelta(days=365)/self.period))
        else:
            volatility = None
        trend = ('UNKNOWN' if spread is None else 'UP' if spread > p.spread else
                 'DOWN' if spread < -p.spread else 'RANGE')
        vol_state = ('UNKNOWN' if volatility is None else 'HIGH' if volatility >= p.high_volatility else
                     'LOW' if volatility <= p.low_volatility else 'NORMAL')
        return dict(open_time_utc=current, available_at_utc=available, trend=trend, volatility=vol_state,
                    moving_average_spread=spread, annualized_volatility=volatility)


def states(frame,settings=RegimeSettings(),as_of=None):
    engine = RegimeEngine(settings)
    output = [engine.update(row) for row in frame.iter_rows(named=True)
              if as_of is None or row['available_at_utc']<=as_of]
    return dict(parameters=asdict(settings),observations=output)


def research_state(records, decision, *, mode='strict', snapshot=None, settings=RegimeSettings()):
    from .point_in_time import BAR_SECONDS, as_of, utc

    decision=utc(decision)
    eligible=as_of(records,decision,mode=mode)
    base={'as_of':decision,'mode':mode,'snapshot':snapshot,'policy':'closed-causes-v1',
          'parameters':asdict(settings),'liquidity':'UNKNOWN'}
    if not eligible:
        return base | {'trend':'UNKNOWN','volatility':'UNKNOWN','quality':'NO_VISIBLE_DATA'}
    if len({row.stream for row in eligible})!=1 or eligible[0].field!='TRADE':
        raise ValueError('regime requires one complete traded-price stream')
    width=timedelta(seconds=BAR_SECONDS[eligible[0].frequency])
    if decision-eligible[-1].event_time>width*2:
        return base | {'trend':'UNKNOWN','volatility':'UNKNOWN','quality':'STALE'}
    warmup=max(settings.slow,settings.volatility_window+1)
    tail=eligible[-warmup:]
    engine=RegimeEngine(settings,period=width)
    for row in tail:
        outcome=engine.update({'open_time_utc':row.event_time-width,
                               'available_at_utc':row.visibility(mode),'close':row.values['close']})
    return base | outcome | {'window_start':tail[0].event_time-width,'window_end':tail[-1].event_time,
                             'annualization_periods':timedelta(days=365)/width,
                             'quality':'WARMUP_OR_GAP' if 'UNKNOWN' in (outcome['trend'],outcome['volatility'])
                             else 'ESTIMATE' if mode=='estimate' else 'AVAILABLE'}
