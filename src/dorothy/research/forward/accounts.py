"""Forward account definitions and cash-conserving single-asset paper fills."""
from dataclasses import dataclass
from decimal import Decimal

from ...quant.cost import ONE, ZERO, amount
from ...quant.simulation import Book
from ..v4_5.benchmarks import B0, B0_DCA, B1, B2, B3, DTS, DTS_DCA
from ..v4_5.execution import research_costs

REFERENCE = 'REFERENCE_MODEL'
ONLINE = 'ONLINE_PAPER'
MATCHED = (B2,DTS_DCA,B0_DCA)


@dataclass(frozen=True)
class Account:
    market: str
    track: str
    strategy: str
    side_bps: Decimal
    fixed: Decimal

    @property
    def id(self):
        return '/'.join((self.market,self.track,self.strategy,str(self.side_bps)))

    @property
    def matched(self):
        return self.strategy in MATCHED


def definitions(plan, market=None):
    capital = amount(plan['fixed_capital_usdt'])
    rates = {name:amount(value) for name,value in plan['cost_side_bps'].items()}
    for key in ([market] if market else plan['instruments']):
        strategies = (DTS,B0,B1,B3)+ (MATCHED if key=='BTC' else ())
        for track in (REFERENCE,ONLINE):
            for strategy in strategies:
                yield Account(key,track,strategy,rates['main'],ZERO if strategy in MATCHED else capital)
        for name in ('diagnostic','low','high'):
            for strategy in (DTS,B3):
                yield Account(key,REFERENCE,strategy,rates[name],capital)


class AccountState:
    def __init__(self,spec):
        self.spec = spec
        self.book = Book(spec.fixed,research_costs(spec.side_bps),allow_empty=spec.matched)
        self.flows = spec.fixed
        self.flow_since_mark = ZERO
        self.pending_flow = ZERO
        self.month = None
        self.realized = ZERO
        self.fees = ZERO
        self.slippage = ZERO
        self.complete = []
        self.opened_at = None
        self.entry_cash = ZERO
        self.last_mark = None
        self.index = self.peak = ONE
        self.points = []

    def fund(self, qty):
        if not self.spec.matched or qty != ONE:
            raise ValueError('only locked weekly paper contributions are allowed')
        self.book.cash += qty
        self.flows += qty
        self.flow_since_mark += qty
        self.pending_flow += qty

    def fill(self, payload, when):
        side = payload['side']
        ref, price, qty, fees = (amount(payload[key]) for key in ('reference','price','quantity','fee'))
        b = self.book
        filled = b.cost.simulate(side,ref,qty,quote=price)
        if filled is None or filled.price != price or filled.quantity != qty or filled.fee != fees:
            raise ValueError('fill fee, price or quantity failed to reconcile')
        if side=='BUY':
            if b.quantity==0:
                self.entry_cash = ZERO
                self.opened_at = when
            self.entry_cash -= filled.cash_delta
            if self.spec.strategy==B2:
                self.pending_flow = max(ZERO,self.pending_flow+filled.cash_delta)
        elif qty>b.quantity:
            raise ValueError('negative quantity')
        else:
            self.realized += filled.cash_delta - b.basis*qty/b.quantity
        b.execute_fill(filled)
        self.fees += fees
        self.slippage += filled.slippage
        if side=='SELL' and b.quantity==0:
            value = b.trips[-1]
            self.complete.append({'date':str(when.date()),'pnl':value,'return':value/self.entry_cash,
                                  'days':(when.date()-self.opened_at.date()).days})
            self.opened_at = None
        if b.cash<0 or b.quantity<0:
            raise ValueError('negative cash or inventory')

    def mark(self, price, day, opening_price, opening_quantity):
        b = self.book
        nav = b.nav(price)
        previous = self.spec.fixed if self.last_mark is None else self.last_mark
        flow = self.flow_since_mark
        gap_equity = previous
        if flow and self.points:
            gap_equity += opening_quantity*(opening_price-amount(self.points[-1]['price']))
        open_factor = gap_equity/previous if previous>0 else ONE
        if gap_equity+flow>0:
            daily = open_factor*nav/(gap_equity+flow)-ONE
        else:
            daily = ZERO
        self.index *= ONE+daily
        self.peak = max(self.peak,self.index)
        self.last_mark = nav
        self.flow_since_mark = ZERO
        model_exit = b.cost.simulate('SELL',price,b.quantity) if b.quantity else None
        point = {'date':str(day),'price':str(price),'nav':str(nav),'cash':str(b.cash),
                 'quantity':str(b.quantity),'basis':str(b.basis),'fee_paid':str(self.fees),
                 'spread_paid':str(self.slippage),'realized_pnl':str(self.realized),
                 'unrealized_pnl':str(b.quantity*price-b.basis),'index':str(self.index),'flow':str(flow),
                 'daily_return':str(daily),'drawdown':str(ONE-self.index/self.peak),
                 'hypothetical_exit':str(b.cash+model_exit.cash_delta) if model_exit else
                 str(b.cash) if b.quantity==0 else None}
        self.points.append(point)
        return point


def target(state, signal, day, plan, flow):
    spec, book = state.spec,state.book
    if spec.strategy in (DTS,DTS_DCA):
        if signal==0 and book.quantity>0:
            return ZERO
        if signal==1 and (book.quantity==0 or spec.matched and flow):
            return ONE
    elif spec.strategy==B1 and book.quantity==0:
        return ONE
    elif spec.strategy==B2 and state.pending_flow>0:
        return ONE
    elif spec.strategy==B3 and state.month != str(day)[:7]:
        return amount(plan['b3'][spec.market])
    return None


def proposed_fill(state, weight, ref, quote=None):
    book = state.book
    equity = book.nav(ref)
    delta = weight*equity-book.quantity*ref
    if not delta or equity<=0:
        return None,False
    side = 'BUY' if delta>0 else 'SELL'
    observed = (quote.ask if side=='BUY' else quote.bid) if quote else ref
    fee = book.cost.fee(side)
    price = book.cost.side_price(side,observed)
    if side=='BUY':
        budget = min(book.cash,state.pending_flow) if state.spec.strategy==B2 else book.cash
        qty = min(budget/(price*(ONE+fee)),delta/(ref+weight*(price*(ONE+fee)-ref)))
    else:
        qty = min(book.quantity,-delta/(ref+weight*(price*(ONE-fee)-ref)))
    partial = False
    if quote:
        visible = quote.ask_size if side=='BUY' else quote.bid_size
        partial = visible<qty
        qty = min(qty,visible)
    return book.cost.simulate(side,ref,qty,quote=observed),partial
