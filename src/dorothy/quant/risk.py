from dataclasses import dataclass

from .cost import ONE, ZERO, amount


@dataclass(frozen=True)
class Risk:
    max_position: object = ONE
    max_drawdown: object = ONE
    max_order_fraction: object = ONE
    turnover_budget: object = None
    daily_loss: object = ONE
    cost_budget: object = None
    rebalance_threshold: object = ZERO

    def __post_init__(self):
        for name in ('max_position','max_drawdown','max_order_fraction','daily_loss','rebalance_threshold'):
            value=amount(getattr(self,name))
            if not ZERO<=value<=ONE:
                raise ValueError('风险比例必须位于 0 至 1')
            object.__setattr__(self,name,value)
        for name in ('turnover_budget','cost_budget'):
            value=getattr(self,name)
            if value is not None:
                value=amount(value)
                if value<ZERO:
                    raise ValueError('预算不能为负数')
                object.__setattr__(self,name,value)
