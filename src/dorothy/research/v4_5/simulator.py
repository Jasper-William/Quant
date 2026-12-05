"""Deterministic research-only next-session simulation and shared V4 ledger."""
from dataclasses import asdict
from decimal import Decimal

from ...quant.cost import ONE, ZERO, Costs, amount
from ...quant.simulation import Book
from .benchmarks import B0, B0_DCA, B1, B2, B3, DTS, DTS_DCA, weekly_cashflow
from .strategy import closed_signals


def simulate(bars, first, last, *, strategy=DTS, window=200, capital=10000, costs=Costs(), weight=None,
             run_id='fixture', live=False, leverage=1):
    if live is not False or type(leverage) is not int or leverage != 1:
        raise ValueError('Project A is offline and unlevered')
    if (not 0 <= first < last <= len(bars)
        or strategy not in {DTS,DTS_DCA,B0,B0_DCA,B1,B2,B3}
        or (strategy==B3 and (weight is None or not ZERO<=weight<=ONE))):
        raise ValueError('invalid research interval or strategy')
    external=strategy in (B2,DTS_DCA,B0_DCA)
    initial=ZERO if external else amount(capital)
    if not external and initial<=ZERO:
        raise ValueError('initial research capital must be positive')
    book=Book(initial,costs,allow_empty=external)
    marks=[]
    trades=[]
    attempts=[]
    trips=[]
    peak=ONE
    indexed=ONE
    previous_nav=initial
    previous_day=None
    basis_at_entry=None
    entry_total=ZERO
    realized=ZERO
    costs_paid=ZERO
    fees_paid=ZERO
    slippage_paid=ZERO
    pending=None
    acted_month=None
    contribution_bucket=ZERO
    open_ready=False
    for index,(bar,signal) in enumerate(zip(bars[:last],closed_signals(bars[:last],window),strict=True)):
        if index<first:
            if bar.is_tradable:
                pending=signal
            continue
        before=book.nav(bar.open)
        flow=weekly_cashflow(bar.session_date,previous_day) if external else ZERO
        if external and not open_ready and bar.session_date.weekday()==0:
            flow=ONE
            open_ready=True
        elif external and flow:
            open_ready=True
        book.cash+=flow
        contribution_bucket+=flow
        eligible=pending is not None and pending.available<=bar.timestamp and index>0
        desired=None
        if strategy in (DTS,DTS_DCA) and eligible and pending.target is not None:
            if pending.target==0 and book.quantity>ZERO:
                desired=ZERO
            elif pending.target==1 and (book.quantity==ZERO or (external and flow>ZERO)):
                desired=ONE
        elif strategy==B1 and book.quantity==ZERO:
            desired=ONE
        elif strategy==B2 and contribution_bucket:
            desired=ONE
        elif strategy==B3 and acted_month!=(bar.session_date.year,bar.session_date.month):
            desired=weight
        if desired is not None and bar.is_tradable and book.nav(bar.open)>ZERO:
            equity=book.nav(bar.open)
            delta=desired*equity-book.quantity*bar.open
            side='BUY' if delta>0 else 'SELL'
            fee=costs.fee(side)
            price=costs.side_price(side,bar.open)
            if side=='BUY':
                budget=min(book.cash,contribution_bucket) if strategy==B2 else book.cash
                quantity=min(budget/(price*(ONE+fee)),
                             delta/(bar.open+desired*(price-bar.open+price*fee)))
            else:
                quantity=min(book.quantity,(-delta)/(bar.open-desired*(bar.open-price+price*fee)))
            fill=costs.simulate(side,bar.open,quantity) if delta else None
            if delta:
                attempts.append({'date':str(bar.session_date),'side':side,'filled':fill is not None})
            if fill:
                cash_before=book.cash
                old=book.quantity
                paid_basis=book.basis*fill.quantity/old if side=='SELL' else ZERO
                equity_before=book.nav(bar.open)
                book.execute_fill(fill)
                if side=='BUY':
                    if old==0:
                        basis_at_entry=bar.session_date
                        entry_total=ZERO
                    entry_total-=fill.cash_delta
                    if strategy==B2:
                        contribution_bucket=max(ZERO,contribution_bucket+fill.cash_delta)
                else:
                    realized+=fill.cash_delta-paid_basis
                    if book.quantity==ZERO:
                        profit=book.trips[-1]
                        trips.append({'date':str(bar.session_date),'pnl':profit,
                                      'return':profit/entry_total,'days':(bar.session_date-basis_at_entry).days})
                costs_paid+=fill.fee+fill.slippage
                fees_paid+=fill.fee
                slippage_paid+=fill.slippage
                trades.append(asdict(fill)|{'trade_id':len(trades)+1,'run_id':run_id,'strategy_id':strategy,
                    'symbol':bar.symbol,'signal_timestamp':pending.available if eligible and strategy in (DTS,DTS_DCA) else None,
                    'signal_price':pending.price if eligible and strategy in (DTS,DTS_DCA) else None,
                    'execution_timestamp':bar.timestamp,'execution_price':fill.price,'cash_before':cash_before,
                    'cash_after':book.cash,'equity_before':equity_before,'equity_after':book.nav(bar.open),
                    'entry_reason':strategy if side=='BUY' else None,'exit_reason':strategy if side=='SELL' else None,
                    'quantity_after':book.quantity})
            if strategy==B3:
                acted_month=(bar.session_date.year,bar.session_date.month)
        nav=book.nav(bar.close)
        if external:
            opening_factor=before/previous_nav if previous_nav>0 else ONE
            intraday=nav/(before+flow) if before+flow>0 else ONE
            daily=opening_factor*intraday-ONE
        else:
            daily=nav/previous_nav-ONE if previous_nav>0 else ZERO
        indexed*=ONE+daily
        peak=max(peak,indexed)
        marks.append({'date':str(bar.session_date),'timestamp':bar.closed_at,'nav':nav,'index':indexed,
                      'daily_return':daily,'cash':book.cash,'reserved_cash':ZERO,'quantity':book.quantity,
                      'position_cost_basis':book.basis,'market_value':book.quantity*bar.close,
                      'unrealized_pnl':book.quantity*bar.close-book.basis,'realized_pnl':realized,
                      'exposure':book.quantity*bar.close/nav if nav>0 else ZERO,
                      'drawdown':ONE-indexed/peak,'flow':flow,'cost_paid':costs_paid,
                      'cumulative_fees':fees_paid,'cumulative_slippage':slippage_paid})
        if bar.is_tradable:
            pending=signal
        previous_nav=nav
        previous_day=bar.session_date
    mark=bars[last-1].close
    terminal=costs.simulate('SELL',mark,book.quantity) if book.quantity else None
    if terminal is not None and terminal.quantity!=book.quantity:
        terminal=None
    return {'initial':initial,'marks':marks,'trades':trades,'trips':trips,'attempts':attempts,
            'terminal_mark':book.nav(mark),'terminal_exit':book.cash+terminal.cash_delta if terminal else
              (book.cash if book.quantity==0 else None),'cash':book.cash,'turnover':book.turnover,
            'price_mark':mark,'fee_drag':costs_paid,'total_flow':sum((p['flow'] for p in marks),initial),
            'unresolved_exit':book.quantity>0 and pending is not None and pending.target==0}
