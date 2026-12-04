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
    def __init__(self,settings=RegimeSettings()):
        self.settings = settings
        self.last_open = None
        self.last_available = None
        self.closes = deque(maxlen=max(settings.slow,settings.volatility_window+1))

    def update(self,bar):
        current, available = bar['open_time_utc'], bar['available_at_utc']
        close = float(bar['close'])
        if (not isfinite(close) or close <= 0 or available != current+timedelta(days=1)
                or self.last_open and current <= self.last_open):
            raise ValueError('市场状态只接收按 UTC 顺序输入的已结束日线')
        if self.last_open and current-self.last_open != timedelta(days=1):
            self.closes.clear()
        self.last_open, self.last_available = current,available
        self.closes.append(close)
        p = self.settings
        history = list(self.closes)
        spread = (float(np.mean(history[-p.fast:])/np.mean(history[-p.slow:])-1)
                  if len(history)>=p.slow else None)
        if len(history)>p.volatility_window:
            returns = np.diff(np.log(history[-p.volatility_window-1:]))
            volatility = float(np.std(returns,ddof=1)*sqrt(365))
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
