"""Offline execution and virtual accounts. No exchange trading client is used."""
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal, ROUND_CEILING

from ...quant.cost import BP, amount, floor_step
from ...quant.micro.okx import PRODUCTS
from ...quant.micro import capital_policy
from ..forward.ledger import Ledger, checkpoint
from .analytics import book_path, l1
from .bars import VERIFIED, chronological
from .store import canonical, checksum

COST_VERSION = 'OBSERVED_DEPTH_FINAL_FUNDING_V1'
CAPITAL_GATE = 'capital-v4.2-pending-muse'
ACCOUNTS = ('SPOT', 'SWAP', 'BENCHMARK')
ZERO = Decimal(0)


@dataclass(frozen=True)
class Order:
    symbol: str
    side: str
    native: Decimal
    decision_ms: int
    latency_ms: int
    ttl_ms: int = 3000

    def __post_init__(self):
        object.__setattr__(self, 'native', amount(self.native))
        if (self.symbol not in PRODUCTS or self.side not in ('buy', 'sell') or self.native <= 0
                or not 0 < self.latency_ms < self.ttl_ms <= 30_000):
            raise ValueError('invalid PAPER order')


def refused(reason):
    return {'mode': 'PAPER', 'status': reason, 'fills': []}


def candidate_book(events, order, rule):
    path = book_path(events, order.symbol, order.decision_ms, cut_ms=order.decision_ms)
    if not path or order.decision_ms - path[-1]['event_ms'] > 1000:
        return None, None
    reference = path[-1]
    for item in chronological(events):
        if not order.decision_ms < item['available_ms'] <= order.decision_ms + order.ttl_ms:
            continue
        if item['kind'] == 'session' and item['session'] == reference['session'] and item['status'] != 'WATERMARK':
            return reference, None
        if (item.get('symbol'), item.get('channel'), item['kind']) != (order.symbol, 'books', 'book'):
            continue
        if item['status'] == 'HEARTBEAT':
            continue
        if (item['status'] not in VERIFIED or item['session'] != reference['session']
                or item['payload']['action'] == 'snapshot' or item['rule_sha'] != rule.digest):
            return reference, None
        if (item['event_ms'] > order.decision_ms and item['available_ms'] >= order.decision_ms + order.latency_ms
                and item['event_ms'] >= order.decision_ms + order.latency_ms
                and item['available_ms'] - item['event_ms'] <= 1000):
            return reference, item
    return reference, None


def result(order, reference, book, fills, native, rule, fee_bps, *, maker=None):
    fee = amount(fee_bps)
    if not 0 <= fee <= 1000:
        raise ValueError('fee scenario outside supported bounds')
    bid, _, ask, _ = l1(book)
    reference_mid = (l1(reference)[0] + l1(reference)[2]) / 2
    mid = (bid + ask) / 2
    sign = Decimal(1) if order.side == 'buy' else Decimal(-1)
    best = ask if sign > 0 else bid
    if maker is not None:
        best = bid if sign > 0 else ask
    size = sum((item[1] for item in fills), ZERO)
    base = size * rule.multiplier
    notional = sum((price * units * rule.multiplier for price, units in fills), ZERO)
    spread = sign * (best - mid) * base
    impact = sign * (notional - best * base)
    data = {'mode': 'PAPER', 'status': 'FILLED' if size == native else 'PARTIAL_FILL' if size else 'UNFILLED',
            'symbol': order.symbol, 'side': order.side, 'requested_native': str(order.native),
            'first_price': str(best), 'multiplier': str(rule.multiplier),
            'ordered_native': str(native), 'filled_native': str(size), 'unfilled_native': str(native - size),
            'base': str(base), 'quote': str(notional), 'fee': str(notional * fee / BP),
            'spread': str(spread), 'impact': str(impact), 'slippage': str(spread + impact),
            'latency_cost': str(sign * (mid - reference_mid) * base),
            'partial_fill_cost': None, 'adverse_selection': None, 'funding': None,
            'conversion_cost': None, 'fee_bps': str(fee), 'fee_status': 'FEE_RATE_UNVERIFIED',
            'fills': [{'price': str(price), 'native': str(units)} for price, units in fills],
            'quote_available_ms': book['available_ms'], 'rule_sha': rule.digest,
            'raw_sha': book['raw_sha'], 'order_decision_ms': order.decision_ms,
            'book_receipt': book.get('receipt'), 'cost_version': COST_VERSION}
    return data | ({'model': 'FILL_MODEL_ESTIMATE', **maker} if maker is not None else {'model': 'TAKER_DEPTH'})


def taker(events, order, rule, *, fee_bps):
    if rule.symbol != order.symbol or rule.receipt_ms > order.decision_ms:
        raise ValueError('execution rule is foreign or unavailable')
    native = floor_step(order.native, rule.lot)
    if native < rule.minimum:
        return refused('INFEASIBLE_MINIMUM')
    reference, book = candidate_book(events, order, rule)
    if not book:
        return refused('NO_EXECUTABLE_BOOK')
    remaining = native
    fills = []
    side = 'asks' if order.side == 'buy' else 'bids'
    for price, size in book['payload'][side]:
        price = amount(price)
        if price % rule.tick:
            return refused('RULE_PRICE_MISMATCH')
        use = min(remaining, floor_step(amount(size), rule.lot))
        if use:
            fills.append((price, use))
            remaining -= use
        if not remaining:
            break
    output = result(order, reference, book, fills, native, rule, fee_bps)
    return with_post_trade_costs(output, events, order, book, rule)


def with_post_trade_costs(fill, events, order, book, rule):
    path = book_path(events, order.symbol, order.decision_ms + order.ttl_ms,
                     cut_ms=order.decision_ms + order.ttl_ms)
    if not path or not any(item['raw_sha'] == book['raw_sha'] for item in path):
        return fill
    last = path[-1]
    if last['available_ms'] <= book['available_ms']:
        return fill
    p = l1(last)
    sign = Decimal(1) if order.side == 'buy' else Decimal(-1)
    mid = (p[0] + p[2]) / 2
    old = l1(book)
    initial_mid = (old[0] + old[2]) / 2
    return fill | {'partial_fill_cost': str(sign * (mid - initial_mid) * amount(fill['unfilled_native']) * rule.multiplier),
                   'adverse_selection': str(-sign * (mid - initial_mid) * amount(fill['base'])),
                   'post_trade_receipt': last.get('receipt')}


def maker(events, order, rule, *, fee_bps, queue_scenario='conservative'):
    multipliers = {'optimistic': Decimal('.5'), 'neutral': Decimal(1), 'conservative': Decimal(2)}
    if queue_scenario not in multipliers:
        raise ValueError('unregistered queue scenario')
    if rule.symbol != order.symbol or rule.receipt_ms > order.decision_ms:
        raise ValueError('execution rule is foreign or unavailable')
    native = floor_step(order.native, rule.lot)
    if native < rule.minimum:
        return refused('INFEASIBLE_MINIMUM')
    reference, book = candidate_book(events, order, rule)
    if not book:
        return refused('NO_EXECUTABLE_BOOK')
    side = 'bids' if order.side == 'buy' else 'asks'
    price, depth = map(Decimal, book['payload'][side][0])
    if price % rule.tick:
        return refused('RULE_PRICE_MISMATCH')
    ahead = depth * multipliers[queue_scenario]
    executed = crossed = traded = ZERO
    fill_ms = None
    for item in chronological(events):
        if not book['available_ms'] < item['available_ms'] <= order.decision_ms + order.ttl_ms:
            continue
        if item['kind'] == 'session' and item['status'] != 'WATERMARK' and (
                item['session'] == book['session'] or item.get('source', '').endswith('/business')):
            break
        if item.get('symbol') != order.symbol:
            continue
        if (item['kind'] == 'book' and item.get('channel') == 'books' and
                (item['status'] not in VERIFIED | {'HEARTBEAT'}
                 or item['rule_sha'] != rule.digest or item['session'] != book['session'])):
            break
        if item['kind'] != 'trade' or item['channel'] != 'trades-all':
            continue
        if item['status'] not in VERIFIED:
            if item['status'] != 'DUPLICATE':
                break
            continue
        if item['event_ms'] <= book['event_ms'] or item['rule_sha'] != rule.digest:
            continue
        trade = item['payload']
        observed = amount(trade['price'])
        if trade['side'] == order.side:
            continue
        size = amount(trade['native'])
        strictly_through = observed < price if order.side == 'buy' else observed > price
        if strictly_through:
            crossed += size
        elif observed == price:
            traded += size
        total = max(ZERO, traded + crossed - ahead)
        new = min(native, floor_step(total, rule.lot))
        if new > executed:
            fill_ms = item['available_ms']
        executed = new
        if executed == native:
            break
    fills = [(price, executed)] if executed else []
    output = result(order, reference, book, fills, native, rule, fee_bps,
                    maker={'queue_scenario': queue_scenario, 'estimated_ahead_native': str(ahead),
                           'same_price_native': str(traded), 'trade_through_native': str(crossed),
                           'fill_available_ms': fill_ms})
    return with_post_trade_costs(output, events, order, book, rule)


def capital(rule, *, price=None, cny=None, fx=None, now_ms=None, reserve='.2',
            fee_bps=10, spread_slippage_bps=10, risk_fraction='1', venue_min_notional='0', available_usdt=None):
    base = {'symbol':rule.symbol,'gate':capital_policy.VERSION,'legacy_gate':CAPITAL_GATE,
            'policy_sha256':capital_policy.policy()['config_sha256'],'mode':'PAPER',
            'fee_status':'FEE_RATE_UNVERIFIED'}
    if price is None or cny is None or fx is None or now_ms is None:
        return base | {'status':'CAPITAL_INPUTS_BLOCKED'}
    price, cny, reserve, fee, friction, risk, venue_min = map(amount, (
        price, cny, reserve, fee_bps, spread_slippage_bps, risk_fraction, venue_min_notional))
    if capital_policy.ratio(cny) is None:
        return base | {'status':'CAPITAL_TIER_NOT_APPROVED'}
    if (price <= 0 or not 0 <= reserve < 1 or not 0 < risk <= 1
            or min(fee, friction, venue_min) < 0 or not fx.get('source')
            or not 0 <= now_ms - fx['observed_ms'] <= 86_400_000):
        return base | {'status':'CAPITAL_INPUTS_BLOCKED'}
    rate = amount(fx['usdt_per_cny'])
    if rate <= 0:
        raise ValueError('invalid FX value')
    available = cny * rate if available_usdt is None else amount(available_usdt)
    policy = capital_policy.limits(cny,available)
    unit = rule.multiplier * price
    # Exchange minimum is descriptive. The proposed quantity is always rounded downward.
    minimum = (max(rule.minimum,venue_min/unit) / rule.lot).to_integral_value(rounding=ROUND_CEILING) * rule.lot
    value = minimum * unit
    budget = max(ZERO,available * (1 - reserve) * risk)
    one_way = (fee + friction) / BP
    target = min(policy['maximum_target'],budget / (1 + one_way))
    native = floor_step(target / unit,rule.lot)
    actual_notional = native * unit
    feasible = target >= policy['minimum_pre_round'] and native >= minimum and actual_notional >= venue_min
    return base | {'status':'CAPITAL_SCENARIO_FEASIBLE' if feasible else 'INFEASIBLE', 'ratio':str(policy['ratio']),
            'minimum_pre_round_usdt':str(policy['minimum_pre_round']), 'maximum_target_usdt':str(policy['maximum_target']),
            'target_usdt':str(target),'rounded_order_notional_usdt':str(actual_notional),
            'available_usdt':str(available),'minimum_native':str(minimum),'maximum_native':str(native),
            'minimum_notional':str(value),'minimum_cash':str(value*(1+one_way)),
            'round_trip_cost':str(actual_notional*2*one_way),
            'break_even_gross_return':str(2*one_way/(1-one_way)) if one_way<1 else None,
            'fx_source':fx['source'],'fx_observed_ms':fx['observed_ms']}


def funding_payment(symbol, *, position, open_ms, close_ms, settled_ms, final_rate, mark, receipt_ms):
    if symbol not in PRODUCTS or not symbol.endswith('-SWAP'):
        raise ValueError('funding applies to perpetual paper accounts only')
    if final_rate is None or not open_ms < settled_ms <= min(close_ms, receipt_ms):
        return None
    quantity, rate, mark = map(amount, (position, final_rate, mark))
    if abs(rate) > 1 or mark <= 0:
        raise ValueError('invalid settled funding inputs')
    return -quantity * rate * mark


def as_dt(ms):
    return datetime.fromtimestamp(ms / 1000, timezone.utc)


class Paper:
    """One evidence log for fixed, independent virtual accounts and benchmarks."""
    def __init__(self, store, *, create=False):
        self.ledger = Ledger(store.folder('paper'), create=create)

    def start(self, *, capital_usdt, code_sha, now_ms, tier_cny=None, fx=None):
        policy_context = None
        if tier_cny is not None:
            if (capital_usdt is not None or capital_policy.ratio(tier_cny) is None or not fx
                    or not fx.get('source') or fx['observed_ms'] > now_ms
                    or (now_ms-fx['observed_ms'] > 86_400_000 and not self.ledger.verified())
                    or amount(fx['usdt_per_cny']) <= ZERO):
                raise ValueError('CAPITAL_INPUTS_BLOCKED')
            capital_usdt = amount(tier_cny) * amount(fx['usdt_per_cny'])
            policy_context = {'tier_cny':str(amount(tier_cny)),
                              'fx':fx,'policy_version':capital_policy.VERSION,
                              'config_sha256':capital_policy.policy()['config_sha256']}
        initial = amount(capital_usdt)
        if initial <= 0:
            raise ValueError('paper capital must be positive')
        plan = {'mode': 'PAPER', 'initial_usdt': str(initial), 'accounts': list(ACCOUNTS),
                'live_trading': False, 'leverage': '1', 'cost_model': COST_VERSION,
                'scope': 'VIRTUAL_SCENARIO_ONLY'}
        if policy_context:
            plan['capital_policy'] = policy_context
        digest = checksum(canonical(plan))
        context = {'registration_id': digest, 'code_sha': code_sha, 'config_hash': digest}
        when = as_dt(now_ms)
        with self.ledger.transaction(recorded_at=when, context=context) as tx:
            if not tx.rows:
                tx.add('paper-config', 'CONFIG', when, plan)
            state = next((row['kind'] for row in reversed(tx.rows) if row['kind'] in {'START', 'STOP'}), None)
            if state != 'START':
                tx.add(f'start-{len(tx.rows)}', 'START', when, {'mode': 'PAPER'})
        return self.report()

    def stop(self, *, now_ms):
        when = as_dt(now_ms)
        with self.ledger.transaction(recorded_at=when) as tx:
            if tx.rows[-1]['kind'] != 'STOP':
                tx.add(f'stop-{len(tx.rows)}', 'STOP', when, {'mode': 'PAPER'})
        return self.report()

    def append(self, key, order, fill, *, account, now_ms, evidence):
        if account not in ACCOUNTS or not evidence or fill['mode'] != 'PAPER':
            raise ValueError('invalid PAPER evidence')
        if account != 'BENCHMARK' and (account == 'SWAP') != order.symbol.endswith('-SWAP'):
            raise ValueError('paper account instrument mismatch')
        if account == 'BENCHMARK' and (order.symbol.endswith('-SWAP') or order.side != 'buy'):
            raise ValueError('benchmark accepts virtual spot buy-and-hold only')
        request_hash = checksum(canonical([account, order.symbol, order.side, str(order.native),
                                           order.decision_ms, order.latency_ms, fill, evidence]))
        with self.ledger.transaction(recorded_at=as_dt(now_ms)) as tx:
            if key in tx.keys:
                if tx.keys[key]['payload'].get('request_hash') != request_hash:
                    raise ValueError('paper order evidence changed')
                return tx.keys[key]
            if next(row['kind'] for row in reversed(tx.rows) if row['kind'] in {'START', 'STOP'}) != 'START':
                raise ValueError('paper ledger is stopped')
            if any(row['kind'] in {'ORDER','FUNDING'} and row['account_id'] == account
                   and row['event_time'] > as_dt(order.decision_ms).isoformat(timespec='microseconds')
                   for row in tx.rows):
                raise ValueError('paper events must be appended in decision order')
            if fill.get('quote_available_ms', 0) > now_ms or (fill.get('fill_available_ms') or 0) > now_ms:
                raise ValueError('paper fill references a future observation')
            state = portfolio(tx.rows, account)
            payload = fill | {'mode': 'PAPER', 'symbol': order.symbol, 'side': order.side,
                              'native': str(order.native)}
            if fill.get('filled_native') and amount(fill['filled_native']) > 0:
                previous = state['positions']
                if previous and order.symbol not in previous:
                    raise ValueError('each paper account holds a single instrument at a time')
                quote, base, fee = map(amount, (fill['quote'], fill['base'], fill['fee']))
                sign = Decimal(1) if order.side == 'buy' else Decimal(-1)
                position = previous.get(order.symbol, ZERO) + sign * base
                price = quote / base
                cash = state['cash'] - sign * quote - fee
                equity = cash + position * price
                profile = tx.rows[0]['payload'].get('capital_policy')
                old_position = previous.get(order.symbol,ZERO)
                increasing = abs(position) > abs(old_position) or position * old_position < ZERO
                policy_reject = False
                if profile and increasing:
                    planned = order.native * amount(fill['first_price']) * amount(fill['multiplier'])
                    policy_reject = (profile['config_sha256'] != capital_policy.policy()['config_sha256']
                                     or not capital_policy.target_allowed(profile['tier_cny'],state['cash'],planned)
                                     or quote > capital_policy.limits(profile['tier_cny'],state['cash'])['maximum_target'])
                    payload['capital_policy'] = profile
                if policy_reject:
                    payload = refused('CAPITAL_POLICY_BLOCKED') | {
                        'symbol':order.symbol,'side':order.side,'native':str(order.native),
                        'unfilled_native':str(order.native),'capital_policy':profile}
                elif (account != 'SWAP' and (position < 0 or cash < 0)
                        or equity <= 0 or abs(position * price) > equity):
                    payload = refused('PAPER_RISK_BLOCKED') | {'symbol': order.symbol, 'side': order.side,
                                                               'native': str(order.native)}
                else:
                    payload |= {'cash_after': str(cash), 'equity_after': str(equity),
                                'base_after': str(position), 'gross_exposure': str(abs(position * price)),
                                'net_exposure': str(position * price)}
            return tx.add(key, 'ORDER', as_dt(order.decision_ms), payload | {'request_hash': request_hash},
                          account=account, data_hash=evidence)

    def settle(self, event, *, now_ms, mark):
        symbol = event['symbol']
        receipt = event['receipt']
        settled = event['settled_ms']
        key = f'funding-{symbol}-{settled}'
        with self.ledger.transaction(recorded_at=as_dt(now_ms)) as tx:
            if key in tx.keys:
                if tx.keys[key]['data_hash'] != receipt:
                    raise ValueError('different final settlement receipt')
                return tx.keys[key]
            if any(row['kind'] == 'ORDER' and row['account_id'] == 'SWAP'
                   and row['event_time'] >= as_dt(settled).isoformat(timespec='microseconds')
                   for row in tx.rows):
                raise ValueError('settle funding in event order before later paper orders')
            changes = [row['payload'] for row in tx.rows if row['kind'] == 'ORDER' and row['account_id'] == 'SWAP'
                       and row['payload'].get('symbol') == symbol and 'base_after' in row['payload']]
            open_ms = max((item.get('fill_available_ms') or item['quote_available_ms'] for item in changes), default=settled)
            state = portfolio(tx.rows, 'SWAP')
            position = state['positions'].get(symbol, ZERO)
            payment = funding_payment(symbol, position=position, open_ms=open_ms, close_ms=now_ms,
                                      settled_ms=settled, final_rate=event['final_rate'], mark=mark,
                                      receipt_ms=event['received_ms'])
            if payment is None or not position:
                return None
            cash = state['cash'] + payment
            equity = cash + position * amount(mark)
            payload = {'mode': 'PAPER', 'symbol': symbol, 'funding': str(payment), 'cash_after': str(cash),
                       'base_after': str(position), 'equity_after': str(equity), 'fee': '0',
                       'gross_exposure': str(abs(position * amount(mark))), 'net_exposure': str(position * amount(mark))}
            return tx.add(key, 'FUNDING', as_dt(settled), payload, account='SWAP', data_hash=receipt)

    def report(self):
        rows = self.ledger.verified()
        if not rows:
            return {'mode': 'PAPER', 'status': 'NOT_STARTED'}
        return {'mode': 'PAPER', 'status': next(row['kind'] for row in reversed(rows)
                                               if row['kind'] in {'START', 'STOP'}),
                'checkpoint': checkpoint(rows), 'accounts': {key: summary(rows, key) for key in ACCOUNTS},
                'orders': [row for row in rows if row['kind'] == 'ORDER'][-30:]}


def portfolio(rows, account):
    cash = amount(rows[0]['payload']['initial_usdt'])
    positions = {}
    for row in rows:
        payload = row['payload']
        if row['account_id'] == account and 'cash_after' in payload:
            cash = amount(payload['cash_after'])
            value = amount(payload['base_after'])
            if value:
                positions[payload['symbol']] = value
            else:
                positions.pop(payload['symbol'], None)
    return {'cash': cash, 'positions': positions}


def summary(rows, account):
    state = portfolio(rows, account)
    trades = [row['payload'] for row in rows if row['account_id'] == account and 'equity_after' in row['payload']]
    points = [rows[0]['payload']['initial_usdt'], *(trade['equity_after'] for trade in trades)]
    peak = ZERO
    drawdown = ZERO
    for point in map(amount, points):
        peak = max(peak, point)
        drawdown = min(drawdown, point / peak - 1)
    return {'initial_usdt': points[0], 'equity_curve': points[-90:], 'cash': str(state['cash']),
            'positions': {symbol: str(size) for symbol, size in state['positions'].items()},
            'gross_exposure': trades[-1]['gross_exposure'] if trades else '0',
            'net_exposure': trades[-1]['net_exposure'] if trades else '0',
            'fees_total': str(sum((amount(row['fee']) for row in trades), ZERO)),
            'funding_total': str(sum((amount(row['funding']) for row in trades if row.get('funding') is not None), ZERO)),
            'max_drawdown': str(drawdown)}
