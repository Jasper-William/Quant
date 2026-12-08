"""UTC trade aggregation with explicit continuity evidence."""
from bisect import bisect_left
from collections import defaultdict
from decimal import Decimal

from ...quant.micro.okx import identity

INTERVALS = (5, 60, 300, 900)
MAX_WINDOW_MS = 2 * 24 * 60 * 60 * 1000
VERIFIED = {'VERIFIED', 'SYNTHETIC'}
TRADE_CHANNELS = {'trades', 'trades-all'}
TRADE_RECOVERY_CONTROLS = {'CONTINUITY_BREAK', 'TRADE_RECOVERY_PENDING', 'FEED_RECOVERED'}


def chronological(events):
    return sorted(events, key=lambda v: (v['received_ms'], v.get('ordinal', 0), v['available_ms'],
                                          v.get('receipt', ''), v.get('batch_order', 0)))


def coverage(events, symbol, *, ordered=False):
    streams = {}
    pending = {}
    intervals = []

    def advance(stream, until, observed):
        endpoints, receipts = stream[1:]
        if until > endpoints[-1]:
            endpoints.append(until)
            receipts.append(max(receipts[-1], observed))
    for row in events if ordered else chronological(events):
        session = row['session']
        when = row.get('event_ms')
        if when is None:
            continue
        payload = row['payload']
        if row['kind'] == 'connection' and row['status'] in TRADE_RECOVERY_CONTROLS:
            channel = payload.get('channel')
            if row['origin'] != 'PUBLIC' or payload.get('symbol') != symbol or channel not in TRADE_CHANNELS:
                continue
            key = session, channel
            if row['status'] == 'TRADE_RECOVERY_PENDING':
                pending[key] = {'event_id': payload.get('event_id')}
            elif row['status'] == 'CONTINUITY_BREAK':
                if key in streams:
                    intervals.append((*streams.pop(key), channel))
                pending[key] = {'broken': True}
            elif key in pending:
                candidate = pending[key]
                first = payload.get('first_valid_ms')
                if (not candidate.get('broken') and candidate.get('receipt')
                        and candidate['receipt'] == payload.get('evidence_receipt')
                        and candidate['ack_ms'] == payload.get('ack_ms')
                        and candidate['event_id'] == payload.get('event_id')
                        and payload.get('new_generation') == session
                        and payload.get('validation') == 'VERIFIED_DURABLE_MARKET_DATA'
                        and type(first) is int and candidate['available_ms'] <= first <= row['received_ms']):
                    streams[key] = [first, [first], [row['available_ms']]]
                    pending.pop(key)
            continue
        if row['kind'] == 'session':
            if row['status'] != 'WATERMARK':
                for key in [key for key in pending if key[0] == session]:
                    pending.pop(key)
            for key in [key for key in streams if key[0] == session]:
                if row['status'] == 'WATERMARK':
                    advance(streams[key], when - 3000, row['available_ms'])
                else:
                    intervals.append((*streams.pop(key), key[1]))
            continue
        if row.get('symbol') != symbol or row.get('channel') not in TRADE_CHANNELS:
            continue
        key = session, row['channel']
        if key in pending:
            candidate = pending[key]
            if row['kind'] == 'subscription' and row['status'] == 'SUBSCRIBED':
                candidate['ack_ms'] = row['received_ms']
            elif row['kind'] == 'trade' and row['status'] == 'VERIFIED' and 'ack_ms' in candidate:
                candidate.setdefault('receipt', row.get('receipt'))
                candidate.setdefault('available_ms', row['available_ms'])
            elif row['kind'] == 'trade' and row['status'] not in {'VERIFIED', 'DUPLICATE'}:
                candidate['broken'] = True
            continue
        if row['kind'] == 'subscription' and key not in streams:
            if row['origin'] in ('PUBLIC', 'SYNTHETIC'):
                streams[key] = [when, [when], [row['available_ms']]]
        if row['kind'] != 'trade' or key not in streams:
            continue
        if row['status'] in VERIFIED:
            advance(streams[key], when, row['available_ms'])
        elif row['status'] != 'DUPLICATE':
            intervals.append((*streams.pop(key), row['channel']))
    return intervals + [(*value, key[1]) for key, value in streams.items()]


def evidence_at(events, symbol, start_ms, end_ms, *, cut_ms):
    selected = [row for row in events if row['available_ms'] <= cut_ms]
    channels = {channel for begin, ends, _, channel in coverage(selected, symbol)
                if begin <= start_ms and ends[-1] >= end_ms}
    return next((channel for channel in ('trades-all', 'trades') if channel in channels), None)


def aggregate(events, symbol, start_ms, end_ms, seconds, *, as_of_ms):
    identity(symbol)
    width = seconds * 1000
    if (seconds not in INTERVALS or start_ms % width or end_ms % width
            or not 0 < end_ms - start_ms <= MAX_WINDOW_MS):
        raise ValueError('unsupported or unaligned bar range')
    eligible = [row for row in chronological(events) if row['available_ms'] <= as_of_ms]
    spans = coverage(eligible, symbol)
    by_bucket = defaultdict(list)
    rejected = set()
    for row in eligible:
        when = row.get('event_ms')
        if when is None:
            continue
        if row['kind'] != 'trade' or row['symbol'] != symbol or not start_ms <= when < end_ms:
            continue
        bucket = when - when % width
        if row['status'] in VERIFIED:
            by_bucket[bucket].append(row)
        elif row['status'] != 'DUPLICATE':
            rejected.add((bucket, row['channel']))
    result = []
    for left in range(start_ms, end_ms, width):
        right = left + width
        rows = by_bucket[left]
        covering = min((span for span in spans if span[0] <= left and span[1][-1] >= right),
                       key=lambda span: span[3] != 'trades-all', default=None)
        if right > as_of_ms:
            status = 'BAR_PARTIAL'
        elif not covering or (left, covering[3]) in rejected:
            status = 'DATA_GAP'
        else:
            status = 'VERIFIED' if rows else 'NO_TRADE'
        selected = [row for row in rows if covering and row['channel'] == covering[3]]
        trade_status = ('AGGREGATED_TRADES' if covering[3] == 'trades' else 'TRADES_ALL') if covering else None
        if rows and not selected and status == 'VERIFIED':
            status = 'DATA_GAP'
        values = [row['payload'] for row in selected] if status == 'VERIFIED' else []
        prices = [Decimal(item['price']) for item in values]
        buy = sum(Decimal(item['quote']) for item in values if item['side'] == 'buy')
        sell = sum(Decimal(item['quote']) for item in values if item['side'] == 'sell')
        proof = covering[2][bisect_left(covering[1], right)] if covering else None
        result.append({'symbol': symbol, 'seconds': seconds, 'start_ms': left, 'end_ms': right,
                       'status': status, 'trade_source': trade_status,
                       'available_ms': max(right, proof) if proof is not None else None,
                       'input_receipts': sorted({row['receipt'] for row in selected if row.get('receipt')}),
                       'open': str(prices[0]) if prices else None, 'high': str(max(prices)) if prices else None,
                       'low': str(min(prices)) if prices else None, 'close': str(prices[-1]) if prices else None,
                       'count': sum(item['count'] for item in values) if status in VERIFIED | {'NO_TRADE'} else None,
                       'base': str(sum(Decimal(item['base']) for item in values)) if status in VERIFIED | {'NO_TRADE'} else None,
                       'quote': str(buy + sell) if status in VERIFIED | {'NO_TRADE'} else None,
                       'buy_quote': str(buy) if status in VERIFIED | {'NO_TRADE'} else None,
                       'sell_quote': str(sell) if status in VERIFIED | {'NO_TRADE'} else None,
                       'scope': ('SYNTHETIC' if any(row['origin'] == 'SYNTHETIC' for row in eligible)
                                 else 'PUBLIC')})
    return result


def compare_native(bars, observations):
    official = {int(row[0]): row for row in observations if len(row) == 9 and row[-1] == '1'}
    comparisons = []
    for bar in bars:
        matched = official.get(bar['start_ms'])
        if matched is None or bar['status'] != 'VERIFIED':
            continue
        prices = [Decimal(bar[key]) for key in ('open', 'high', 'low', 'close')]
        comparisons.append({'start_ms': bar['start_ms'],
                            'ohlc_match': prices == [Decimal(x) for x in matched[1:5]],
                            'base_difference': str(Decimal(bar['base']) - Decimal(matched[6])),
                            'quote_difference': str(Decimal(bar['quote']) - Decimal(matched[7]))})
    return comparisons
