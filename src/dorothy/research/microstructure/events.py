"""Translate venue events while preserving the reason for every exclusion."""
from collections import OrderedDict
from dataclasses import dataclass
from decimal import Decimal
from hashlib import sha256
import json
import zlib

from ...quant.micro.okx import decimal, identity
from .feed import BUSINESS, PUBLIC, subscriptions

TRADE_CHANNELS = {'trades-all', 'trades'}
BOOK_CHANNELS = {'books', 'books5', 'bbo-tbt'}


def epoch(value):
    if len(str(value)) != 13 or not str(value).isascii() or not str(value).isdigit():
        raise ValueError('expected epoch milliseconds')
    return int(value)


@dataclass(frozen=True)
class Rule:
    symbol: str
    multiplier: Decimal
    tick: Decimal
    lot: Decimal
    minimum: Decimal
    receipt_ms: int
    digest: str

    @classmethod
    def from_row(cls, symbol, row, *, receipt_ms, digest):
        swap = identity(symbol).split(':')[1] == 'PERP'
        if row['instId'] != symbol or row['instType'] != ('SWAP' if swap else 'SPOT'):
            raise ValueError('instrument identity mismatch')
        if row['state'] != 'live':
            raise ValueError('instrument is not live')
        if swap:
            if (row['ctType'], row['ctValCcy'], row['settleCcy']) != ('linear', symbol.split('-')[0], 'USDT'):
                raise ValueError('unsupported swap convention')
            multiplier = decimal(row['ctVal']) * decimal(row['ctMult'])
        else:
            if row['quoteCcy'] != 'USDT':
                raise ValueError('unsupported quote currency')
            multiplier = Decimal(1)
        return cls(symbol, multiplier, decimal(row['tickSz']), decimal(row['lotSz']),
                   decimal(row['minSz']), epoch(receipt_ms), digest)


def signed_crc(bids, asks):
    from itertools import zip_longest
    data = [text for pair in zip_longest(bids[:25], asks[:25])
            for level in pair if level for text in level]
    value = zlib.crc32(':'.join(data).encode())
    return value if value < 2**31 else value - 2**32


class Book:
    def __init__(self):
        self.bids = {}
        self.asks = {}
        self.seq = None
        self.event_ms = None

    def apply(self, row, action, when):
        sequence = int(row['seqId'])
        previous = int(row.get('prevSeqId', -1))
        if sequence < 0 or action not in {'snapshot', 'update'}:
            raise ValueError('invalid order book sequence')
        if action == 'update':
            if (sequence == self.seq == previous and row['bids'] == row['asks'] == []
                    and self.event_ms <= when):
                return 'HEARTBEAT', None
            if self.seq is None or previous != self.seq or sequence <= previous or when < self.event_ms:
                self.seq = None
                return 'BOOK_GAP', None
        elif previous != -1:
            raise ValueError('invalid order book snapshot')
        elif self.seq is not None and (sequence <= self.seq or when < self.event_ms):
            self.seq = None
            return 'BOOK_GAP', None
        for key, levels in (('bids', self.bids), ('asks', self.asks)):
            if action == 'snapshot':
                levels.clear()
            for level in row[key]:
                price, size = level[:2]
                value = decimal(price)
                if decimal(size, zero=True) == 0:
                    levels.pop(value, None)
                else:
                    levels[value] = (price, size)
        bids = [self.bids[p] for p in sorted(self.bids, reverse=True)]
        asks = [self.asks[p] for p in sorted(self.asks)]
        checksum = row.get('checksum')
        if (not bids or not asks or len(bids) > 400 or len(asks) > 400
                or decimal(bids[0][0]) >= decimal(asks[0][0])
                or (checksum not in (None, 0) and signed_crc(bids, asks) != int(checksum))):
            self.seq = None
            return 'BOOK_GAP', None
        self.seq = sequence
        self.event_ms = when
        return 'VERIFIED', {'bids': bids[:20], 'asks': asks[:20], 'action': action,
                            'seq': sequence, 'prev_seq': previous, 'checksum': checksum}


class Normalizer:
    """Book state belongs to one session and one rule receipt."""
    def __init__(self, rules, *, max_lag_ms=3000):
        self.rules = rules
        self.max_lag_ms = max_lag_ms
        self.books = {}
        self.seen = OrderedDict()
        self.trade_time = {}
        self.subscribed = set()

    def parse(self, frame):
        digest = sha256(frame.raw).hexdigest()
        raw = json.loads(frame.raw)
        common = {'raw_sha': digest, 'source': frame.source, 'session': frame.session,
                  'received_ms': frame.received_ms, 'origin': frame.origin, 'ordinal': frame.ordinal}
        if 'capture_status' in raw:
            if raw['capture_status'] != 'WATERMARK':
                self.subscribed = {key for key in self.subscribed if key[0] != frame.session}
            return [{**common, 'kind': 'session', 'status': raw['capture_status'],
                     'event_ms': frame.received_ms, 'payload': raw}]
        if raw.get('event') == 'error':
            return [{**common, 'kind': 'session', 'status': 'SUBSCRIPTION_ERROR',
                     'event_ms': frame.received_ms, 'payload': {}}]
        arg = raw['arg']
        key = (arg['instId'], arg['channel'])
        allowed = {(a['instId'], a['channel']) for a in subscriptions(frame.source, aggregated=True)}
        if key not in allowed or frame.source not in {BUSINESS, PUBLIC}:
            raise ValueError('unsupported event source')
        symbol, channel = key
        rule = self.rules.get(symbol)
        item = {**common, 'symbol': symbol, 'channel': channel,
                'rule_sha': rule.digest if rule else None}
        if raw.get('event') == 'subscribe':
            self.subscribed.add((frame.session, key))
            return [{**item, 'kind': 'subscription', 'status': 'SUBSCRIBED',
                     'event_ms': frame.received_ms, 'payload': {}}]
        result = []
        for row in raw['data']:
            if row.get('instId', symbol) != symbol:
                raise ValueError('event instrument mismatch')
            when = epoch(row.get('ts', frame.received_ms) if channel == 'funding-rate' else row['ts'])
            status = 'VERIFIED'
            if when > frame.received_ms:
                status = 'CLOCK_SKEW'
            elif frame.received_ms - when > self.max_lag_ms:
                status = 'STALE'
            elif (frame.session, key) not in self.subscribed:
                status = 'PARTIAL'
            if not rule or rule.receipt_ms > frame.received_ms:
                status = 'PIT_UNPROVEN'
            event = {**item, 'event_ms': when, 'status': status}
            if channel in TRADE_CHANNELS:
                event.update(kind='trade', payload=self.trade(frame, symbol, row, rule, when))
                event['status'] = event['payload'].pop('error', status)
            elif channel in BOOK_CHANNELS:
                stream = (frame.session, key, item['rule_sha'])
                book = self.books.setdefault(stream, Book())
                if len(self.books) > 128:
                    self.books.pop(next(iter(self.books)))
                if channel != 'books':
                    book.seq = None  # These channels publish independent depth snapshots.
                if status == 'VERIFIED':
                    state, payload = book.apply(row, raw.get('action', 'snapshot'), when)
                else:
                    book.seq = None
                    state, payload = status, None
                event.update(kind='book', status=state, payload=payload or {})
            else:
                event.update(kind='public_metric', payload=row)
            if frame.origin != 'PUBLIC' and event['status'] == 'VERIFIED':
                event['status'] = 'PIT_UNPROVEN' if frame.origin == 'HISTORICAL' else 'SYNTHETIC'
            result.append(event)
        return result

    def trade(self, frame, symbol, row, rule, when):
        identifier = str(row['tradeId'])
        if not identifier.isascii() or not identifier.isdigit() or not 1 <= len(identifier) <= 24:
            raise ValueError('invalid trade id')
        key = (symbol, identifier)
        if key in self.seen:
            return {'trade_id': identifier, 'error': 'DUPLICATE'}
        self.seen[key] = None
        if len(self.seen) > 250_000:
            self.seen.popitem(last=False)
        clock_key = (frame.session, symbol)
        if when < self.trade_time.get(clock_key, 0):
            return {'trade_id': identifier, 'error': 'OUT_OF_ORDER'}
        self.trade_time[clock_key] = when
        side = row['side']
        if side not in {'buy', 'sell'}:
            raise ValueError('ambiguous aggressor side')
        size, price = decimal(row['sz']), decimal(row['px'])
        base = size * rule.multiplier if rule else None
        count = int(row.get('count', 1))
        if count < 1:
            raise ValueError('invalid aggregated count')
        return {'trade_id': identifier, 'side': side, 'native': str(size), 'price': str(price),
                'base': str(base) if base is not None else None,
                'quote': str(base * price) if base is not None else None,
                'count': count, 'block_source': row.get('source', '0')}
