from datetime import datetime, timedelta
from decimal import Decimal
import json
from hashlib import sha256
from random import Random
from statistics import median
from typing import Literal

from pydantic import Field, field_validator

from ..cost import ZERO
from .book import position_status
from .models import InstrumentId, Model, Positive, utc
from .portfolio import Signal
from .session import Engine, State, TERMINAL
from .store import canonical


class Bar(Model):
    instrument: InstrumentId
    open_at: datetime
    closed_at: datetime
    available_at: datetime
    close: Positive

    _utc = field_validator('open_at', 'closed_at', 'available_at')(utc)


class Protocol(Model):
    snapshot: str = Field(pattern=r'^[0-9a-f]{64}$')
    seed: int = 0
    starts: tuple[datetime, ...] = Field(min_length=1, max_length=100)
    minutes: int = Field(ge=120, le=180)
    label: str = Field(min_length=1, max_length=160)
    model_version: Literal['4.1', '4.2'] = '4.2'
    sample: str = Field(pattern=r'^(SYNTHETIC|EXPLORATORY)$')

    @field_validator('starts')
    @classmethod
    def ordered_starts(cls, values):
        values = tuple(utc(value) for value in values)
        if tuple(sorted(set(values))) != values:
            raise ValueError('preregistered starts must be unique and ordered')
        return values


def select_starts(eligible, count, seed):
    candidates = sorted(set(utc(value) for value in eligible))
    if not 1 <= count <= min(100, len(candidates)):
        raise ValueError('insufficient preregistered eligible starts')
    return sorted(Random(seed).sample(candidates, count))


def candidate_signal(bars, *, as_of, strategy, interval, lookback=20, hold=15):
    if not 3 <= lookback <= 1440 or interval not in (1, 5, 15, 60, 240, 1440):
        raise ValueError('invalid strategy lookback or candle interval')
    known = sorted((bar for bar in bars if bar.available_at <= as_of), key=lambda bar: bar.closed_at)
    known = known[-lookback:]
    width = timedelta(minutes=interval)
    if (len(known) < lookback or as_of - known[-1].closed_at > width * 2
            or len({bar.instrument for bar in known}) != 1
            or any(bar.closed_at - bar.open_at != width or bar.closed_at > bar.available_at for bar in known)
            or any(a.closed_at != b.open_at for a, b in zip(known, known[1:]))):
        return None
    prices = [bar.close for bar in known]
    last = prices[-1]
    mean = sum(prices, ZERO) / len(prices)
    if strategy == 'trend':
        long = last > mean
    elif strategy == 'momentum':
        long = last > prices[0]
    elif strategy == 'mean-reversion':
        long = last < mean
    elif strategy == 'breakout':
        long = last > max(prices[:-1])
    else:
        long = False
    return Signal(instrument=known[-1].instrument, strategy=f'{strategy}-v1',
                  observed_at=known[-1].closed_at, available_at=max(bar.available_at for bar in known),
                  direction='LONG' if long else 'FLAT', hold_minutes=hold,
                  evidence='preregistered_completed_bars', quality='VERIFIED',
                  regime='UP' if last > mean else 'DOWN' if last < mean else 'FLAT')


def overview(state, *, at=None):
    if state.account is None:
        return {'status': 'NO_DATA', 'data_readiness': 'BLOCKED'}
    account = state.account
    current = account.metrics(state.quotes)
    active = state.session
    now = at or state.at
    status = active.status if active else 'IDLE'
    if active and status not in TERMINAL and now >= active.deadline and not active.close_after:
        status = 'EXPIRED_AWAITING_RECOVERY'
    available = active is not None and any(
        state.rules.get(key) and state.rules[key].effective_at <= now < state.rules[key].expires_at
        and quote.available_at <= now
        and now - quote.observed_at <= timedelta(seconds=active.config.limits.quote_age_seconds)
        for key, quote in state.quotes.items()
    )
    figures = None
    if active:
        pnl = current['equity'] - active.opening_equity
        fees = account.fees - active.opening_fees
        slip = account.slippage - active.opening_slippage
        funding = account.funding - active.opening_funding
        figures = {'net_pnl': pnl, 'gross_pnl_approximate': pnl + fees + slip - funding,
                   'return': pnl / active.opening_equity,
                   'cost': fees, 'slippage': slip, 'funding': funding,
                   'liquidation_loss': account.liquidation_loss - active.opening_liquidation_loss,
                   'realized_pnl': account.realized - active.opening_realized, 'unrealized_pnl': current['unrealized'],
                   'best_trade': active.best_trade, 'worst_trade': active.worst_trade,
                   'closed_position_seconds': active.opened_seconds,
                   'turnover': (account.turnover - active.opening_turnover) / active.opening_equity,
                   'max_drawdown': active.max_drawdown, 'round_trips': active.round_trips,
                   'started_at': active.started_at, 'deadline': active.deadline,
                   'available_seconds': max(0, int((active.deadline - now).total_seconds())),
                   'orders': active.orders, 'fills': active.fills, 'rejections': active.rejections}
    return {'status': status, 'data_readiness': 'AVAILABLE' if available else 'BLOCKED',
            'evidence': account.config.evidence, 'account_id': state.account_id, 'settlement': 'USDT',
            'initial_cny': account.config.initial_cny, 'fx': account.config.fx,
            'equity_cny_at_initial_rate': current['equity'] * account.config.fx.cny_per_usdt,
            'account': current, 'positions': account.positions, 'pending_orders': account.orders,
            'position_metrics': {key: position_status(position,state.quotes.get(key))
                                 for key,position in account.positions.items()},
            'session': active, 'performance': figures}


def replay(protocol, source_bytes):
    if sha256(source_bytes).hexdigest() != protocol.snapshot:
        raise ValueError('input differs from the preregistered snapshot')
    state = State()
    flows = []
    results = []
    starts = []
    ids = set()
    cash = ZERO
    for item in json.loads(source_bytes):
        stamp = utc(datetime.fromisoformat(item['at']))
        key, action, body = item['id'], item['action'], item.get('body', {})
        if key in ids:
            raise ValueError('duplicate replay event ID')
        ids.add(key)
        if action == 'start':
            if (len(starts) == len(protocol.starts) or stamp != protocol.starts[len(starts)]
                    or body.get('minutes') != protocol.minutes or body.get('purpose') not in {'REPLAY', 'STRESS'}):
                raise ValueError('session differs from preregistration')
            starts.append(stamp)
        previous = state.session.status if state.session else None
        state, entry = Engine(state, stamp, hardened=protocol.model_version != '4.1').apply(key, action, body)
        if state.session and state.session.status in TERMINAL and previous not in TERMINAL:
            results.append(overview(state)['performance'])
        for flow in entry:
            if flow['type'] == 'ACCOUNT_OPEN':
                cash = flow['cash']
            cash += flow.get('cash_delta', ZERO)
        if state.account is not None and state.account.cash != cash:
            raise ValueError('replay cash reconciliation failed')
        flows.extend({'event': key, 'at': stamp, **flow} for flow in entry)
    if starts != list(protocol.starts):
        raise ValueError('snapshot does not exercise every preregistered start')
    returns = [result['return'] for result in results]
    losses = [value for value in returns if value < ZERO]
    streak, longest = 0, 0
    for value in returns:
        streak = streak+1 if value < ZERO else 0
        longest = max(longest, streak)
    no_trade = sum(not row['fills'] for row in results)
    count = len(returns)
    risk_stop = sum(flow['type'] == 'RISK' and flow.get('state') == 'RISK_STOPPED' for flow in flows)
    return {'status': 'COMPLETE' if len(results) == len(starts) else 'UNRESOLVED',
            'evidence': protocol.sample, 'snapshot': protocol.snapshot,
            'model_version': protocol.model_version, 'reconciliation': 'PASS', 'account_evidence': state.account.config.evidence if state.account else None,
            'quotes': sorted(state.rules),
            'overlapping_windows': any(b-a < timedelta(minutes=protocol.minutes) for a,b in zip(starts, starts[1:])),
            'sessions': results, 'account': overview(state),
            'distribution': {'count': len(returns), 'median': median(returns) if returns else None,
                             'mean': sum(returns, ZERO) / len(returns) if returns else None,
                             'worst': min(losses) if losses else None,
                             'no_trade': no_trade, 'no_trade_rate': Decimal(no_trade)/count if count else None,
                             'wins': sum(value > ZERO for value in returns), 'losses': len(losses),
                             'longest_loss_streak': longest, 'risk_stops': risk_stop,
                             'principal_survives': state.account is not None and state.account.cash > ZERO,
                             'liquidations': sum(flow['type'] == 'LIQUIDATION' for flow in flows),
                             'total_cost': sum((row['cost'] for row in results), ZERO)},
            'event_digest': sha256(canonical(flows).encode()).hexdigest(), 'flows': flows}
