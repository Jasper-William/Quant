"""Prepare bounded research snapshots and run preregistered, cost-aware replay."""
import json

from ...quant.cost import amount
from ...quant.micro.okx import PRODUCTS, historical_funding
from .analytics import CANDIDATES, MARKETS, book_path, features, l1, label, rolling_beta
from .bars import INTERVALS, TRADE_CHANNELS, TRADE_RECOVERY_CONTROLS, aggregate, chronological
from .feed import MarketREST
from .paper import Order, taker
from .statistics import boundaries, evaluate, source_hash
from .store import canonical, checksum, put, read

EVENT_BUDGET = 250_000
MAX_GRID_MS = 2 * 86_400_000
FEATURE_DELAY = 500
MAX_CAPTURE_WARMUP = 1_830_000
RESEARCH_KINDS = {'session','subscription','trade','book','connection'}


def load_events(store, *, start, end, keep=None, kinds=None):
    result = []
    for event in store.events(start_ms=start, end_ms=end, kinds=kinds):
        if keep is None or keep(event):
            result.append(event)
            if len(result) > EVENT_BUDGET:
                raise ValueError('event budget exhausted; use a smaller UTC window')
    return result


def uses_market_stream(row):
    kind = row['kind']
    channel = row.get('channel')
    return (kind == 'session' or (kind == 'book' and channel == 'books')
            or (kind == 'connection' and row['status'] in TRADE_RECOVERY_CONTROLS
                and row['payload'].get('channel') in TRADE_CHANNELS)
            or (kind in {'trade','subscription'} and channel in TRADE_CHANNELS))


def replay_events(store, symbol, when, *, end):
    # Read actual stream anchors, not carry-forwards. Every old quote still faces the existing freshness gate.
    return load_events(store,start=when-MAX_CAPTURE_WARMUP,end=end,kinds=RESEARCH_KINDS,
                       keep=lambda row: uses_market_stream(row) and
                       (row['kind']=='session' or row.get('symbol',row['payload'].get('symbol'))==symbol))


def analytical_events(store, *, start, end):
    return load_events(store,start=start-MAX_CAPTURE_WARMUP,end=end,kinds=RESEARCH_KINDS,
                       keep=uses_market_stream)


def timed_book(events, symbol, when, *, cut_ms):
    path = book_path(events, symbol, when, cut_ms=cut_ms)
    if not path or when - path[-1]['event_ms'] > 1000:
        return None
    item = path[-1]
    bid, _, ask, _ = l1(item)
    return {'price': float((bid + ask) / 2), 'available_ms': item['available_ms'],
            'status': 'VERIFIED', 'origin': item['origin'], 'receipt': item.get('receipt')}


def gold(store, spec, *, start, end, as_of, interval):
    if not 0 < end - start <= MAX_GRID_MS or as_of < start or interval not in INTERVALS:
        raise ValueError('invalid research range')
    width = interval * 1000
    if start % width or end % width:
        raise ValueError('bar boundaries must align in UTC')
    events = chronological(analytical_events(store,start=start,end=as_of))
    bars = {symbol: aggregate(events, symbol, start, end, interval, as_of_ms=as_of)
            for symbol in sorted(PRODUCTS)}
    latest = min(end, as_of - FEATURE_DELAY)
    latest -= latest % width
    if latest <= start:
        signals = []
    else:
        signals = [features(events, symbol, latest - width, latest, decision_ms=latest + FEATURE_DELAY,
                            max_book_age_ms=spec['max_book_age_ms']) for symbol in sorted(PRODUCTS)]
    beta = ([rolling_beta(bars, symbol, window, decision_ms=as_of, seconds=interval)
             for symbol in MARKETS for window in spec['beta_windows']] if interval in {5, 60} else [])
    books = {}
    for symbol in sorted(PRODUCTS):
        path = book_path(events, symbol, as_of, cut_ms=as_of)
        if path and as_of - path[-1]['event_ms'] <= spec['max_book_age_ms']:
            top = path[-1]
            bid, _, ask, _ = l1(top)
            books[symbol] = {'spread': str(ask-bid), 'mid': str((bid+ask)/2),
                             'bid_levels': len(top['payload']['bids']), 'ask_levels': len(top['payload']['asks']),
                             'event_ms': top['event_ms'], 'received_ms': top['received_ms'],
                             'available_ms': top['available_ms'], 'sequence': top['payload']['seq'],
                             'rule_sha': top['rule_sha']}
    basis = {}
    for symbol, (spot, *_) in MARKETS.items():
        if symbol in books and spot in books:
            basis[symbol] = str(amount(books[symbol]['mid'])/amount(books[spot]['mid'])-1)
    value = {'status': 'AVAILABLE' if any(row['status'] == 'VERIFIED' for group in bars.values() for row in group)
             else 'DATA_BLOCKED', 'interval': interval, 'start_ms': start, 'end_ms': end, 'as_of_ms': as_of,
             'basis': basis, 'bars': bars, 'features': signals, 'beta': beta, 'books': books,
             'source_hash': source_hash(), 'config_hash': checksum(canonical(spec)),
             'input_receipts': sorted({row['receipt'] for row in events if row['available_ms'] <= as_of})}
    return put(store.folder('gold'), '.json', canonical(value)), value


def cost_path(events, store, spec, symbol, start, end, side, costs):
    # A deterministic round trip with a minimal exchange-native position, no deployment.
    path = book_path(events, symbol, start, cut_ms=start)
    if not path:
        return None
    rule = store.rule(path[-1]['rule_sha'])
    open_order = Order(symbol, side, rule.minimum, start, 100)
    opened = taker(events, open_order, rule, fee_bps=costs['taker'])
    if opened['status'] != 'FILLED' or opened.get('partial_fill_cost') is None or opened.get('adverse_selection') is None:
        return None
    opposite = 'sell' if side == 'buy' else 'buy'
    closed = taker(events, Order(symbol, opposite, rule.minimum, end, 100), rule, fee_bps=costs['taker'])
    if closed['status'] != 'FILLED' or closed.get('partial_fill_cost') is None or closed.get('adverse_selection') is None:
        return None
    # Crossings require an actual settled fee, which cannot be imputed from public predictions.
    if start // 60_000 != (end + 3000) // 60_000:
        return None
    cost = sum(amount(fill[key]) for fill in (opened, closed) for key in ('fee', 'slippage', 'latency_cost'))
    return float(cost / amount(opened['quote']))


def stored_minute_bars(store, spec, *, start, end):
    code_hash = source_hash()
    config_hash = checksum(canonical(spec))
    merged = {symbol: {} for symbol in PRODUCTS}
    for path in store.folder('gold').glob('*.json'):
        value = json.loads(read(store.folder('gold'), '.json', path.stem))
        if (value.get('interval') != 60 or value['source_hash'] != code_hash
                or value['config_hash'] != config_hash or value['end_ms'] < start or value['start_ms'] >= end):
            continue
        for symbol, rows in value['bars'].items():
            for item in rows:
                when = item['end_ms']
                if not start < when <= end or item['status'] != 'VERIFIED' or item['scope'] != 'PUBLIC':
                    continue
                old = merged[symbol].get(when)
                if old is not None and old != item:
                    raise ValueError('conflicting minute receipt')
                merged[symbol][when] = item
    return {symbol: list(rows.values()) for symbol, rows in merged.items()}


def study_window(store, spec, *, start, end, as_of):
    if not 0 < end - start <= 300_000 or end + 33_000 > as_of:
        raise ValueError('study assembly uses at most a five-minute decision window with mature labels')
    history = start - spec['lookback_ms'] - 60_000
    history -= history % 60_000
    events = chronological(analytical_events(store,start=start,end=end+33_000))
    bars = stored_minute_bars(store, spec, start=history, end=end)
    if any(len(rows) <= spec['primary_beta_window'] for rows in bars.values()):
        return []
    result = []
    interval = spec['sample_interval_ms']
    decision_delay = spec['decision_delay_ms']
    first = (start + interval - 1) // interval * interval
    for boundary in range(first, end, interval):
        decision = boundary + decision_delay
        horizon = decision + spec['primary_horizon_seconds'] * 1000
        marks = {(symbol, time): timed_book(events, symbol, time, cut_ms=cutoff)
                 for symbol in sorted(PRODUCTS) for time, cutoff in ((decision, decision), (horizon, as_of))}
        for symbol in MARKETS:
            continuous = [book_path(events, market, horizon, cut_ms=as_of)
                          for market in (symbol, *MARKETS[symbol])]
            if any(not path or path[0]['event_ms'] > decision for path in continuous):
                continue
            model = rolling_beta(bars, symbol, spec['primary_beta_window'], decision_ms=decision)
            feature = features(events, symbol, boundary - 5000, boundary, decision_ms=decision)
            if feature['trade_source'] != 'TRADES_ALL' or feature['scope'] != 'PUBLIC':
                continue
            cost_by_side = {}
            for side in ('buy', 'sell'):
                cost_by_side[side] = {name: cost_path(events, store, spec, symbol, decision, horizon, rates)
                                      for name, rates in spec['fee_scenarios_bps'].items()}
            for factor in CANDIDATES:
                signal = feature['values'][factor]
                if signal is None or float(signal) == 0:
                    continue
                side = 'buy' if float(signal) > 0 else 'sell'
                costs = cost_by_side[side]
                outcome = label(model, start_ms=decision, end_ms=horizon, marks=marks,
                                costs=costs['stress'], cut_ms=as_of)
                if outcome['status'] != 'VERIFIED':
                    continue
                direction = 1 if side == 'buy' else -1
                result.append({'factor': factor, 'symbol': symbol, 'decision_ms': decision, 'end_ms': horizon,
                               'feature_available_ms': decision, 'label_available_ms': max(horizon + 3000, outcome['available_ms']),
                               'x': float(signal), 'gross': outcome['residual'],
                               'net': outcome['residual'] - direction * costs['stress'],
                               'directed_net': direction * outcome['residual'] - costs['stress'],
                               'fee_scenarios': {name: direction * outcome['residual'] - value if value is not None else None
                                                 for name, value in costs.items()},
                               'status': 'VERIFIED', 'trade_source': 'trades-all', 'evidence': outcome['evidence'],
                               'beta_snapshot': model['input_snapshot_hash'],
                               'input_receipts': feature['input_receipts']})
    return result


def load_registration(store, key):
    registration = json.loads(read(store.folder('registrations'), '.json', key))
    if registration['source_hash'] != source_hash():
        raise ValueError('registered code differs from current research code')
    return registration


def seal_sample_window(store, key, *, start, end, as_of):
    registration = load_registration(store, key)
    spec = registration['spec']
    first, _, _, last = boundaries(spec)
    if not (first <= start < end <= last and start % 300_000 == 0 and end - start == 300_000):
        raise ValueError('samples require an aligned five-minute preregistered window')
    rows = study_window(store, spec, start=start, end=end, as_of=as_of)
    result = {'registration': key, 'start_ms': start, 'end_ms': end, 'as_of_ms': as_of,
              'status': 'AVAILABLE' if rows else 'DATA_BLOCKED', 'rows': rows}
    return put(store.folder('samples'), '.json', canonical(result)), result


def evaluate_registration(store, key, *, as_of):
    registration = load_registration(store, key)
    spec = registration['spec']
    bounds = boundaries(spec)
    slices = {}
    for path in store.folder('samples').glob('*.json'):
        item = json.loads(read(store.folder('samples'), '.json', path.stem))
        if item['registration'] != key or item['as_of_ms'] > as_of:
            continue
        when = item['start_ms']
        if when in slices and slices[when][1]['rows'] != item['rows']:
            raise ValueError('ambiguous study window receipts')
        slices[when] = (path.stem, item)
    rows = [row for _, item in sorted(slices.values(), key=lambda pair: pair[1]['start_ms']) for row in item['rows']]
    report = evaluate(rows, spec)
    complete = (as_of >= bounds[-1] and set(slices) == set(range(bounds[0], bounds[-1], 300_000)))
    if not complete:
        report['status'] = 'INCONCLUSIVE' if rows else 'DATA_BLOCKED'
        for records in report['splits'].values():
            for record in records:
                if record['n']:
                    record['status'] = 'INCONCLUSIVE'
    report |= {'registration': key, 'rows': len(rows), 'sample_windows': len(slices),
               'complete_window': complete, 'as_of_ms': as_of,
               'sample_receipts': sorted(digest for digest, _ in slices.values()),
               'evidence_hash': checksum(canonical(rows)), 'scope': 'FEE_SCENARIOS_UNVERIFIED_CAPITAL_BLOCKED'}
    return put(store.folder('gold'), '.json', canonical(report)), report


def settled_funding(symbol, *, client=None, store):
    data = (client or MarketREST()).get('funding', symbol)
    payload = {'source': data.source, 'symbol': symbol, 'raw_sha': data.digest, 'received': data.received.isoformat(),
               'raw': data.payload.decode()}
    receipt = put(store.folder('rules'), '.funding.json', canonical(payload))
    results = []
    for row in data.rows:
        event = historical_funding(symbol, row, data.received)
        if event['actual_rate'] is not None:
            results.append({'symbol': symbol, 'final_rate': str(event['actual_rate']),
                            'settled_ms': int(event['settled_at'].timestamp() * 1000),
                            'received_ms': int(data.received.timestamp() * 1000), 'receipt': receipt})
    return results
