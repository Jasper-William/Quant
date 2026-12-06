"""Point-in-time alpha candidates and aligned rolling market attribution."""
from decimal import Decimal

import numpy as np

from .bars import VERIFIED, chronological, evidence_at
from .store import canonical, checksum

CANDIDATES = ('OFI_L1_V1', 'SIGNED_VOLUME_IMBALANCE_V1', 'MICROPRICE_DEVIATION_V1')
MARKETS = {'BTC-USDT-SWAP': ('BTC-USDT',), 'ETH-USDT-SWAP': ('ETH-USDT', 'BTC-USDT')}
BETA_WINDOWS = (60, 240)
EXPLORATORY_HORIZONS = (5, 15, 60, 300, 900)


def l1(event):
    bid, bid_size = map(Decimal, event['payload']['bids'][0])
    ask, ask_size = map(Decimal, event['payload']['asks'][0])
    return bid, bid_size, ask, ask_size


def deviation(level):
    bid, bsize, ask, asize = level
    mid = (bid + ask) / 2
    return ((ask * bsize + bid * asize) / (bsize + asize) - mid) / mid


def ofi(before, after):
    pb, qb, pa, qa = before
    b, bs, a, az = after
    return (bs * (b >= pb) - qb * (b <= pb) - az * (a <= pa) + qa * (a >= pa))


def book_path(events, symbol, until_ms, *, cut_ms):
    active = None
    path = []
    for item in chronological(events):
        if (item['available_ms'] > cut_ms or item['event_ms'] > until_ms):
            continue
        if item['kind'] == 'session' and active == item['session'] and item['status'] != 'WATERMARK':
            path.clear()
            active = None
        if (item['kind'], item.get('symbol'), item.get('channel')) != ('book', symbol, 'books'):
            continue
        if item['status'] == 'HEARTBEAT':
            continue
        if item['status'] not in VERIFIED:
            if active == item['session']:
                path.clear()
                active = None
        elif item['payload']['action'] == 'snapshot':
            path = [item]
            active = item['session']
        elif active == item['session'] and path[-1]['payload']['seq'] == item['payload']['prev_seq']:
            path.append(item)
        else:
            path.clear()
            active = None
    return path


def features(events, symbol, start_ms, end_ms, *, decision_ms, max_book_age_ms=1000):
    if end_ms > decision_ms or end_ms - start_ms not in (5000, 60000, 300000, 900000):
        raise ValueError('invalid feature window')
    events = list(events)
    usable = [row for row in events if row['available_ms'] <= decision_ms]
    path = book_path(usable, symbol, end_ms - 1, cut_ms=decision_ms)
    last = path[-1] if path else None
    fresh = bool(last and end_ms - last['event_ms'] <= max_book_age_ms)
    signed = total = Decimal(0)
    stream = evidence_at(usable, symbol, start_ms, end_ms, cut_ms=decision_ms)
    for item in usable:
        if ((item.get('symbol'), item.get('channel'), item['kind']) == (symbol, stream, 'trade')
                and start_ms <= item['event_ms'] < end_ms and item['status'] in VERIFIED):
            size = Decimal(item['payload']['quote'])
            signed += size if item['payload']['side'] == 'buy' else -size
            total += size
    flow = None
    if fresh and path[0]['event_ms'] <= start_ms:
        pairs = [(l1(p), l1(q)) for p, q in zip(path, path[1:]) if q['event_ms'] >= start_ms]
        flow = sum((ofi(p, q) for p, q in pairs), Decimal(0))
    values = (flow, signed / total if total else None, deviation(l1(last)) if fresh else None)
    sources = {row.get('receipt') for row in usable if row.get('symbol') == symbol
               and row['event_ms'] < end_ms and row.get('receipt')}
    return {'symbol': symbol, 'start_ms': start_ms, 'end_ms': end_ms, 'decision_ms': decision_ms,
            'values': {name: str(value) if value is not None else None for name, value in zip(CANDIDATES, values)},
            'trade_source': {'trades': 'AGGREGATED_TRADES', 'trades-all': 'TRADES_ALL'}.get(stream),
            'book_status': 'VERIFIED' if fresh else 'STALE' if last else 'BOOK_GAP',
            'trade_status': ('NO_TRADE' if stream and not total else 'VERIFIED' if total else 'DATA_GAP'),
            'scope': 'SYNTHETIC' if any(row['origin'] == 'SYNTHETIC' for row in usable) else 'PUBLIC',
            'input_receipts': sorted(sources)}


def rolling_beta(bars, symbol, window, *, decision_ms, seconds=60):
    if symbol not in MARKETS or window not in BETA_WINDOWS or seconds not in {5, 60}:
        raise ValueError('unregistered market model')
    width = seconds * 1000
    end = decision_ms - decision_ms % width
    ids = (symbol, *MARKETS[symbol])
    # Select the newest complete minute that could have been observed at decision time.
    if not all(any(row['end_ms'] == end and row['available_ms'] is not None
                   and row['available_ms'] <= decision_ms for row in bars.get(key, ())) for key in ids):
        end -= width
    grid = range(end - window * width, end + 1, width)
    rows = {key: {row['end_ms']: row for row in bars.get(key, ())
                  if row['status'] == 'VERIFIED' and row['seconds'] == seconds
                  and row['available_ms'] is not None and row['available_ms'] <= decision_ms}
            for key in ids}
    missing = sum(any(when not in series for series in rows.values()) for when in grid)
    base = {'symbol': symbol, 'window': window, 'model_version': 'ROLLING_BETA_V1',
            'estimation_timestamp': decision_ms, 'missing_count': missing,
            'observation_count': max(0, window - missing), 'scope': 'EXPLORATORY_ONLY' if seconds == 5 else 'PRIMARY_RISK'}
    if missing:
        return base | {'status': 'DATA_GAP'}
    inputs = [[rows[key][when] for when in grid] for key in ids]
    returns = np.diff(np.log(np.array([[float(row['close']) for row in series] for series in inputs])))
    predictors = np.column_stack([np.ones(window), *returns[1:]])
    y = returns[0]
    coef, _, rank, _ = np.linalg.lstsq(predictors, y, rcond=None)
    if rank < len(ids) or np.var(y) <= np.finfo(float).eps**2:
        return base | {'status': 'ZERO_VARIANCE_OR_RANK'}
    residual = y - predictors @ coef
    deviation_value = float(np.std(residual, ddof=1))
    return base | {'status': 'VERIFIED', 'alpha_intercept': float(coef[0]),
                   'beta_spot': float(coef[1]), 'beta_btc_market': float(coef[2]) if len(coef) == 3 else None,
                   'r_squared': 1 - float(np.sum(residual**2) / np.sum((y - y.mean())**2)),
                   'residual_return': float(residual[-1]), 'residual_volatility': deviation_value,
                   'tracking_error': deviation_value, 'input_snapshot_hash': checksum(canonical(inputs)),
                   'evidence': 'SYNTHETIC' if any(row.get('scope') == 'SYNTHETIC' for series in inputs for row in series)
                   else 'PUBLIC'}


def label(model, *, start_ms, end_ms, marks, costs, cut_ms):
    """Marks carry independent availability times. Inputs are start/end by market."""
    from math import log
    duration = (end_ms - start_ms) // 1000
    if duration not in (30, *EXPLORATORY_HORIZONS) or end_ms - start_ms != duration * 1000:
        raise ValueError('unknown label horizon')
    scope = 'PRIMARY' if duration == 30 else 'EXPLORATORY_ONLY'
    if model['status'] != 'VERIFIED' or model['estimation_timestamp'] > start_ms or model['scope'] != 'PRIMARY_RISK':
        return {'status': 'BETA_UNAVAILABLE', 'scope': scope}
    moves = []
    used = []
    for market in (model['symbol'], *MARKETS[model['symbol']]):
        first = marks.get((market, start_ms))
        last = marks.get((market, end_ms))
        if not first or not last or not (first['available_ms'] <= start_ms < end_ms <= cut_ms):
            return {'status': 'PIT_BLOCKED', 'scope': scope}
        if (last['available_ms'] > cut_ms or first['status'] != 'VERIFIED' or last['status'] != 'VERIFIED'
                or not 0 < first['price'] or not 0 < last['price']):
            return {'status': 'PIT_BLOCKED', 'scope': scope}
        moves.append(log(last['price'] / first['price']))
        used.extend((first, last))
    betas = [model['beta_spot'], model['beta_btc_market']]
    gross = moves[0] - sum(beta * move for beta, move in zip(betas, moves[1:]))
    synthetic = model.get('evidence') != 'PUBLIC' or any(mark.get('origin') != 'PUBLIC' for mark in used)
    return {'status': 'COST_UNVERIFIED' if costs is None else 'VERIFIED', 'scope': scope,
            'residual': gross, 'net_residual': None if costs is None else gross - costs,
            'end_ms': end_ms, 'available_ms': max(end_ms, *(mark['available_ms'] for mark in used)),
            'evidence': 'SYNTHETIC' if synthetic else 'PUBLIC'}
