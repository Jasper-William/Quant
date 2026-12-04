from dataclasses import dataclass
from math import isfinite
from typing import Protocol

from ..factors.registry import default_registry, instance

STRATEGIES = ('buy_hold','ma_cross','momentum','mean_reversion','regime_filter')


@dataclass(frozen=True)
class StrategySettings:
    fast: int = 20
    slow: int = 60
    momentum_window: int = 20
    mean_window: int = 20
    entry_z: float = 1.
    exit_z: float = 0.

    def __post_init__(self):
        numbers=(self.fast,self.slow,self.momentum_window,self.mean_window)
        if (any(type(value) is not int for value in numbers)
                or not 1<=self.fast<self.slow<=2000 or not 1<=self.momentum_window<=2000
                or not 2<=self.mean_window<=2000 or not isfinite(self.entry_z) or not isfinite(self.exit_z)
                or self.entry_z<=0 or self.exit_z<=-self.entry_z):
            raise ValueError('无效策略研究参数')

    def factors(self):
        registry=default_registry()
        return [instance(registry,'quant_fast','sma',{'window':self.fast}),
                instance(registry,'quant_slow','sma',{'window':self.slow}),
                instance(registry,'quant_momentum','roc',{'window':self.momentum_window}),
                instance(registry,'quant_reversion','zscore',{'window':self.mean_window})]


class Strategy(Protocol):
    def reset(self) -> None: ...
    def target(self,features: dict,regime: dict) -> int | None: ...


class FixedStrategy:
    def __init__(self,name,settings=StrategySettings()):
        if name not in STRATEGIES:
            raise ValueError('未知现货模拟策略')
        self.name,self.settings=name,settings
        self.reset()

    def reset(self):
        self.position=0

    def target(self,features,regime):
        if self.name=='buy_hold':
            return 1
        if self.name in ('ma_cross','regime_filter'):
            fast,slow=features.get('fast'),features.get('slow')
            if fast is None or slow is None:
                return None
            long=fast>slow
            if self.name=='regime_filter':
                if regime['trend']=='UNKNOWN' or regime['volatility']=='UNKNOWN':
                    return None
                long=long and regime['trend']=='UP' and regime['volatility']!='HIGH'
            return int(long)
        if self.name=='momentum':
            roc=features.get('momentum')
            return int(roc>0) if roc is not None else None
        z=features.get('reversion')
        if z is None:
            return None
        if z<=-self.settings.entry_z:
            self.position=1
        elif z>=self.settings.exit_z:
            self.position=0
        return self.position
