from dataclasses import asdict, dataclass
from datetime import timedelta

from ..core import UTC
from ..research.regime import RegimeEngine, RegimeSettings
from .cost import ONE, ZERO, Costs, amount, floor_step
from .risk import Risk

DAY = timedelta(days=1)


@dataclass(frozen=True)
class Decision:
    available_at: object
    target: int
    reason: str


class Book:
    """Cash and position arithmetic shared by historical and paper execution."""

    def __init__(self,initial_cash,cost=Costs(),risk=Risk(),*,allow_empty=False):
        self.initial_cash=self.cash=amount(initial_cash)
        if self.cash<0 or (self.cash==0 and not allow_empty):
            raise ValueError('初始资金必须为正')
        self.cost,self.risk=cost,risk
        self.quantity=self.basis=self.turnover=self.total_cost=ZERO
        self.peak=self.day_start=self.initial_cash
        self.session_day=None
        self.halted_at=self.daily_pause_at=self.exit_at=None
        self.trip_profit=ZERO
        self.trips=[]
        self.trades=[]
        self.orders=[]
        self.risk_events=[]

    def nav(self,reference):
        return self.cash+self.quantity*reference

    def event(self,when,reason):
        self.risk_events.append(dict(timestamp=when,reason=reason))

    def observe(self,when,reference,session_day):
        equity=self.nav(reference)
        if self.session_day!=session_day:
            self.day_start=equity
            self.session_day=session_day
            self.daily_pause_at=None
        self.peak=max(self.peak,equity)
        drawdown=ONE-equity/self.peak
        loss=ONE-equity/self.day_start if self.day_start>0 else ZERO
        if self.halted_at is None and drawdown>0 and drawdown>=self.risk.max_drawdown:
            self.halted_at=when
            self.event(when,'max_drawdown')
        if self.daily_pause_at is None and loss>0 and loss>=self.risk.daily_loss:
            self.daily_pause_at=when
            if self.quantity>0 and self.exit_at is None:
                self.exit_at=when
            self.event(when,'daily_loss')

    def apply(self,when,reference,decision,*,bid=None,ask=None,bid_qty=None,ask_qty=None):
        if (decision.target not in (0,1) or when.utcoffset()!=UTC.utcoffset(None)
                or decision.available_at.utcoffset()!=UTC.utcoffset(None)):
            raise ValueError('现货模拟目标或时点无效')
        reference=amount(reference)
        if reference<=0:
            self.event(when,'invalid_reference_price')
            return None
        if when<=decision.available_at+timedelta(seconds=self.cost.delay_seconds):
            self.event(when,'execution_delay')
            return None
        equity=self.nav(reference)
        halt=self.halted_at or self.exit_at or self.daily_pause_at
        target_fraction=ZERO if halt else amount(decision.target)*self.risk.max_position
        if halt and when<=halt+timedelta(seconds=self.cost.delay_seconds):
            return None
        target=target_fraction*equity
        delta=target-self.quantity*reference
        cap_exceeded=self.quantity*reference > equity*self.risk.max_position
        if cap_exceeded:
            self.event(when,'position_limit')
        if not delta or (target>0 and not cap_exceeded and abs(delta)<equity*self.risk.rebalance_threshold):
            return None
        side='BUY' if delta>0 else 'SELL'
        quote=(ask if side=='BUY' else bid) if bid is not None and ask is not None else reference
        price=self.cost.side_price(side,quote)
        if price<=0:
            self.event(when,'price_tick')
            return None
        fee=self.cost.fee(side)
        unit_cost=abs(price-reference)+price*fee
        desired=abs(delta)/reference
        if side=='SELL' and target_fraction>0 and reference>target_fraction*unit_cost:
            # Apply a whole tradable step to a partial sale so fees do not leave the book above the cap.
            from decimal import ROUND_CEILING
            required=abs(delta)/(reference-target_fraction*unit_cost)
            step=self.cost.quantity_step
            desired=(required/step).to_integral_value(rounding=ROUND_CEILING)*step
        order_budget=equity*self.risk.max_order_fraction
        if order_budget<desired*price:
            self.event(when,'order_budget')
        quantity=min(desired,order_budget/price)
        if side=='BUY':
            quote_limit=self.cash/(price*(ONE+fee))
            # Enforce the post-fill target with the impact of both price execution and commission.
            equity_limit=delta/(reference+target_fraction*unit_cost)
            quantity=min(quantity,quote_limit,equity_limit)
        else:
            quantity=min(quantity,self.quantity)
        if self.risk.turnover_budget is not None:
            remaining=max(ZERO,self.initial_cash*self.risk.turnover_budget-self.turnover)
            if remaining<quantity*price:
                self.event(when,'turnover_budget')
            quantity=min(quantity,remaining/price)
        if self.risk.cost_budget is not None and unit_cost>0:
            remaining=max(ZERO,self.initial_cash*self.risk.cost_budget-self.total_cost)
            if remaining<quantity*unit_cost:
                self.event(when,'cost_budget')
            quantity=min(quantity,remaining/unit_cost)
        order=dict(id=len(self.orders)+1,timestamp=when,signal_available_at=decision.available_at,
                   reason=decision.reason,side=side,reference=reference,
                   target_fraction=target_fraction,requested_quantity=desired,quantity=ZERO)
        self.orders.append(order)
        liquidity=ask_qty if side=='BUY' else bid_qty
        if liquidity is not None and liquidity<quantity:
            self.event(when,'observed_quote_liquidity')
            quantity=liquidity
        fill=self.cost.simulate(side,reference,quantity,quote)
        if fill is None:
            order.update(status='REJECTED',status_detail='quantity_or_min_notional')
            self.event(when,'quantity_or_min_notional')
            return None
        if self.cash+fill.cash_delta<0 or (side=='SELL' and fill.quantity>self.quantity):
            order.update(status='REJECTED',status_detail='negative_balance_protection')
            self.event(when,'negative_balance_protection')
            return None
        order.update(status='PARTIAL' if fill.quantity<floor_step(desired,self.cost.quantity_step) else 'FILLED',
                     quantity=fill.quantity)
        self.execute_fill(fill)
        record=asdict(fill) | dict(order_id=order['id'],timestamp=when,signal_available_at=decision.available_at,
                                   signal=decision.reason,cash_after=self.cash,
                                   quantity_after=self.quantity,nav_open_after=self.nav(reference))
        self.trades.append(record)
        return record


    def execute_fill(self, fill):
        """Book one validated simulated long-only fill without placing an order."""
        if (fill.side not in ('BUY','SELL') or fill.quantity<=ZERO or fill.price<=ZERO
                or fill.fee<ZERO or self.cash+fill.cash_delta<ZERO
                or (fill.side=='SELL' and fill.quantity>self.quantity)):
            raise ValueError('invalid long-only cash fill')
        self.cash+=fill.cash_delta
        self.turnover+=fill.notional
        self.total_cost+=fill.fee+fill.slippage
        if fill.side=='BUY':
            self.quantity+=fill.quantity
            self.basis-=fill.cash_delta
        else:
            paid_basis=self.basis*fill.quantity/self.quantity
            self.trip_profit+=fill.cash_delta-paid_basis
            self.basis-=paid_basis
            self.quantity-=fill.quantity
            if self.quantity==0:
                self.trips.append(self.trip_profit)
                self.trip_profit=self.basis=ZERO
                self.exit_at=None


class Replay:
    def __init__(self,strategy,initial_cash,cost=Costs(),risk=Risk(),regime=RegimeSettings(),
                 frequency=1,trade_start=None):
        if type(frequency) is not int or frequency<1:
            raise ValueError('决策频率无效')
        self.strategy=strategy
        self.regime=RegimeEngine(regime)
        self.book=Book(initial_cash,cost,risk)
        self.trade_start=trade_start
        self.frequency=frequency
        self.last_open=None
        self.pending=[]
        self.values=[]
        self.count=0

    def on_bar(self,bar):
        stamp,available=bar['open_time_utc'],bar['available_at_utc']
        if (stamp.utcoffset()!=UTC.utcoffset(None) or available!=stamp+DAY
                or (self.last_open is not None and self.last_open>=stamp)):
            raise ValueError('回放要求严格按 UTC 递增且已经结束的日线')
        gap=self.last_open is not None and stamp-self.last_open!=DAY
        self.last_open=stamp
        if gap:
            self.pending.clear()
            self.strategy.reset()
            self.book.event(stamp,'data_gap')
        try:
            opening,closing,high,low=(amount(bar[field]) for field in ('open','close','high','low'))
            valid=min(opening,closing,low)>0 and low<=min(opening,closing)<=max(opening,closing)<=high
        except (KeyError,ValueError):
            valid=False
        if not valid:
            self.pending.clear()
            self.regime=RegimeEngine(self.regime.settings)
            self.strategy.reset()
            self.book.event(stamp,'invalid_candle')
            return
        if self.trade_start is not None and stamp<self.trade_start:
            self.strategy.target(bar.get('features',{}),self.regime.update(bar))
            return
        book=self.book
        book.observe(stamp,opening,stamp.date())
        expired,waiting=[],[]
        for decision in self.pending:
            (expired if stamp>decision.available_at+timedelta(seconds=book.cost.delay_seconds) else waiting).append(decision)
        self.pending=waiting
        halt=book.halted_at or book.exit_at or book.daily_pause_at
        if not gap:
            if halt and book.quantity>0:
                book.apply(stamp,opening,Decision(halt,0,'risk_exit'))
            elif expired:
                book.apply(stamp,opening,expired[-1])
        equity=book.nav(closing)
        book.observe(available,closing,stamp.date())
        regime=self.regime.update(bar)
        target=self.strategy.target(bar.get('features',{}),regime)
        # A portfolio decision always uses the closed bar's availability, never the just-filled open.
        if target is not None and self.count%self.frequency==0:
            self.pending.append(Decision(available,target,'strategy'))
        self.count+=1
        self.values.append(dict(timestamp=available, open_time=stamp, nav=equity,cash=book.cash,
                                quantity=book.quantity,mark=closing,exposure=book.quantity*closing/equity,
                                drawdown=ONE-equity/book.peak,regime=regime['trend'],volatility=regime['volatility']))

    def result(self):
        return dict(initial_cash=self.book.initial_cash,pending=len(self.pending),trades=self.book.trades,
                    orders=self.book.orders,risk_events=self.book.risk_events,trips=self.book.trips,nav=self.values,
                    break_even_return=self.book.cost.break_even(self.values[-1]['mark'] if self.values else None))


def replay(bars,strategy,initial_cash,**options):
    engine=Replay(strategy,initial_cash,**options)
    for bar in bars:
        engine.on_bar(bar)
    return engine.result()
