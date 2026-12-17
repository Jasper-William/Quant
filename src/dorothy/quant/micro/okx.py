"""OKX public V5 data and offline-only Demo reconciliation primitives."""
from contextlib import nullcontext
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from hashlib import sha256
import json
from time import monotonic, sleep

import httpx

from .models import Instrument, utc
from .network import Network, NetworkFailure, network_code

HOST = 'https://www.okx.com'
DOCS = 'https://www.okx.com/docs-v5/en/'
PRODUCTS = frozenset({'BTC-USDT', 'ETH-USDT', 'BTC-USDT-SWAP', 'ETH-USDT-SWAP'})
ENDPOINTS = {
    'instrument': '/api/v5/public/instruments',
    'tiers': '/api/v5/public/position-tiers',
    'trade': '/api/v5/market/history-candles',
    'mark': '/api/v5/market/history-mark-price-candles',
    'index': '/api/v5/market/history-index-candles',
    'funding': '/api/v5/public/funding-rate-history',
    'oi': '/api/v5/public/open-interest',
    'book': '/api/v5/market/books',
}


def milliseconds(value):
    if isinstance(value, bool) or not str(value).isascii() or not str(value).isdigit() or len(str(value)) != 13:
        raise ValueError('OKX timestamp must be epoch milliseconds')
    epoch = datetime(1970, 1, 1, tzinfo=timezone.utc)
    return epoch + timedelta(milliseconds=int(value))


def identity(symbol):
    if symbol not in PRODUCTS:
        raise ValueError('unsupported OKX instrument')
    return f"OKX:{'PERP' if symbol.endswith('-SWAP') else 'SPOT'}:{symbol}"


def decimal(value, *, zero=False):
    item = Decimal(str(value))
    if not item.is_finite() or item < 0 or (item == 0 and not zero):
        raise ValueError('invalid OKX decimal')
    return item


@dataclass(frozen=True)
class Observation:
    source: str
    received: datetime
    digest: str
    rows: tuple
    payload: bytes


class PublicOKX:
    """One bounded client, using credential-free, allowlisted GET requests only."""

    endpoints = ENDPOINTS
    bars = ('1m','5m','15m','1H','4H','1Dutc')

    def __init__(self, *, transport=None, clock=monotonic, wait=sleep, network=None):
        self.transport = transport
        self.clock = clock
        self.wait = wait
        self.next_call = 0.0
        self.network = network or Network()
        self.client = None
        # Set only after a proxied time request fails at transport level
        # and the isolated direct retry succeeds; later time requests on
        # this instance then go direct first instead of re-hitting a dead
        # proxy for every calibration sample.  Other kinds never fall back.
        self._direct_time = False

    def _client(self, *, direct=False):
        settings = self.network
        route = None if direct else settings.route('rest')
        return httpx.Client(transport=self.transport, proxy=route, trust_env=False, verify=True,
                            follow_redirects=False, timeout=httpx.Timeout(
                                connect=settings.connect_timeout, read=settings.read_timeout,
                                write=settings.write_timeout, pool=settings.pool_timeout))

    def __enter__(self):
        self.client = self._client()
        return self

    def __exit__(self, *_):
        self.client.close()
        self.client = None

    def get(self, kind, symbol, *, cursor=None, limit=100, bar='1m'):
        proxied = bool(self.network.route('rest'))
        # Direct fallback is deliberately narrow: only the public time
        # endpoint (the clock-calibration path), only when the operator
        # opted in via allow_direct_fallback, and only on transport
        # failure or a gateway status from the proxy path.  TLS failures
        # never fall back, and no other kind changes route, so other
        # modules keep their existing network behaviour.
        eligible = kind == 'time' and proxied and self.network.allow_direct_fallback
        direct_first = eligible and self._direct_time
        try:
            return self._get(kind, symbol, cursor=cursor, limit=limit, bar=bar,
                             direct=direct_first)
        except (httpx.TransportError, httpx.HTTPStatusError) as exc:
            gateway = (isinstance(exc, httpx.HTTPStatusError)
                       and exc.response.status_code in {502, 503, 504})
            tls = (isinstance(exc, httpx.TransportError)
                   and network_code(exc, proxied=proxied).startswith('TLS_'))
            if not eligible or tls or not (gateway or isinstance(exc, httpx.TransportError)):
                if isinstance(exc, httpx.TransportError):
                    raise NetworkFailure(network_code(exc, proxied=proxied)) from None
                raise
            try:
                result = self._get(kind, symbol, cursor=cursor, limit=limit, bar=bar,
                                   direct=not direct_first)
            except httpx.TransportError as fallback_exc:
                raise NetworkFailure(
                    network_code(fallback_exc, proxied=direct_first)) from None
            self._direct_time = not direct_first
            return result

    def _get(self, kind, symbol, *, cursor=None, limit=100, bar='1m', direct=False):
        identity(symbol)
        if kind not in self.endpoints or not 1 <= limit <= 100 or bar not in self.bars:
            raise ValueError('unsupported public request')
        swap = symbol.endswith('-SWAP')
        if kind in {'tiers','mark','index','funding','oi'} and not swap:
            raise ValueError('requested series requires a native perpetual instrument')
        mode = 'SWAP' if swap else 'SPOT'
        params = {'instId': symbol}
        if kind == 'time':
            params = {}
        elif kind in ('instrument', 'oi'):
            params['instType'] = mode
        elif kind == 'tiers':
            params = {'instType': 'SWAP', 'tdMode': 'isolated', 'instFamily': symbol.removesuffix('-SWAP')}
        elif kind == 'book':
            params['sz'] = 5
        else:
            params['limit'] = limit
            if kind in ('trade','mark','index'):
                params['bar'] = bar
            if kind == 'index':
                params['instId'] = symbol.removesuffix('-SWAP')
            if cursor is not None:
                if kind == 'history-trades':
                    if not str(cursor).isascii() or not str(cursor).isdigit() or len(str(cursor)) > 24:
                        raise ValueError('invalid trade cursor')
                    params['type'] = '1'
                else:
                    milliseconds(cursor)
                params['after'] = str(cursor)
        url = HOST + self.endpoints[kind]
        # A direct request always uses a fresh, isolated client
        # (proxy=None, trust_env=False): it never inherits the proxied
        # client's session or connection pool, and it is closed after.
        opening = (self._client(direct=True) if direct
                   else nullcontext(self.client) if self.client is not None
                   else self._client())
        with opening as client:
            for attempt in range(2):
                self.wait(max(0, self.next_call-self.clock()))
                self.next_call = self.clock()+0.5
                with client.stream('GET', url, params=params) as resp:
                    if resp.status_code in {429, 502, 503, 504} and attempt == 0:
                        retry_after = resp.headers.get('Retry-After', '1')
                        self.wait(min(5, int(retry_after)) if retry_after.isdigit() else 2)
                        continue
                    resp.raise_for_status()
                    raw = bytearray()
                    for chunk in resp.iter_bytes():
                        raw.extend(chunk)
                        if len(raw) > 500_000:
                            raise ValueError('OKX response exceeds byte limit')
                break
        received = datetime.now(timezone.utc)
        payload = bytes(raw)
        result = json.loads(payload)
        if result.get('code') != '0' or not isinstance(result.get('data'), list):
            raise ValueError('OKX public data unavailable')
        return Observation(url, received, sha256(payload).hexdigest(), tuple(result['data']), payload)


def historical_funding(symbol, row, received):
    if identity(symbol).split(':')[1] != 'PERP' or row.get('instId') != symbol or row.get('instType') != 'SWAP':
        raise ValueError('funding instrument mismatch')
    settled = milliseconds(row['fundingTime'])
    received = utc(received)
    if settled > received:
        raise ValueError('future settlement in historical feed')
    def rate(key):
        value = row.get(key)
        if value in (None, ''):
            return None
        result = Decimal(value)
        if not result.is_finite() or not -1 <= result <= 1:
            raise ValueError('invalid funding rate')
        return result
    return {'instrument': identity(symbol), 'settled_at': settled, 'received_at': received,
            'known_at': None, 'predicted_rate': rate('fundingRate'), 'actual_rate': rate('realizedRate'),
            'method': row.get('method'), 'formula': row.get('formulaType'), 'currency': 'USDT'}


def isolated_rule(symbol, product, tiers, *, snapshot, observed_at, expires_at, fees, evidence='SYNTHETIC'):
    """Map a dated, isolated rule snapshot. Fee assumptions are explicit."""
    code = identity(symbol)
    swap = symbol.endswith('-SWAP')
    if product['instId'] != symbol or product['instType'] != ('SWAP' if swap else 'SPOT'):
        raise ValueError('product specification identity mismatch')
    if swap and (product.get('ctType') != 'linear' or product.get('settleCcy') != 'USDT'
                 or product.get('ctValCcy') != symbol.split('-')[0]):
        raise ValueError('only base-valued linear USDT contracts are supported')
    if not swap and product.get('quoteCcy') != 'USDT':
        raise ValueError('spot must quote USDT')
    native = []
    boundary = Decimal(0)
    for number, row in enumerate(tiers, 1):
        if (not swap or row.get('instFamily') != symbol.removesuffix('-SWAP')
                or int(row['tier']) != number or decimal(row['minSz'],zero=True) != boundary):
            raise ValueError('missing or foreign contract tier')
        boundary = decimal(row['maxSz'])
        maximum = decimal(row['maxLever'])
        if maximum != int(maximum):
            raise ValueError('unsupported fractional leverage ceiling')
        native.append(dict(max_contracts=boundary, max_notional=0, leverage=int(maximum),
                           initial=decimal(row['imr']), maintenance=decimal(row['mmr'],zero=True)))
    return Instrument(id=code, version=snapshot, venue_snapshot=snapshot,
                      source='OKX V5 isolated public specification; supplied fee scenario',
                      evidence=evidence, effective_at=observed_at, expires_at=expires_at,
                      quantity_step=product['lotSz'], min_quantity=product['minSz'], min_notional=0,
                      price_tick=product['tickSz'], tiers=native,
                      multiplier=decimal(product['ctVal'])*decimal(product['ctMult']) if swap else 1, **fees)


class DemoJournal:
    """An in-memory mock. Exposure stays reserved when the result is uncertain."""

    def __init__(self, budget, *, environment='MOCK'):
        if environment != 'MOCK':
            raise ValueError('exchange account access requires separate Demo authorization')
        self.budget = decimal(budget)
        self.orders = {}

    def submit(self, client_id, required, simulate):
        if not client_id.isascii() or not client_id.isalnum() or not 1 <= len(client_id) <= 32:
            raise ValueError('invalid Demo client order ID')
        amount = decimal(required)
        if client_id in self.orders:
            previous, outcome = self.orders[client_id]
            if amount != previous:
                raise ValueError('Demo idempotency conflict')
            return outcome
        reserved = sum(value for value,status in self.orders.values() if status != 'CANCELLED')
        if amount + reserved > self.budget:
            raise ValueError('mock Demo would exceed the internal account budget')
        self.orders[client_id] = (amount, 'UNKNOWN')
        observed = simulate(client_id, {'x-simulated-trading':'1'})
        return self.reconcile(client_id, observed)

    def reconcile(self, client_id, observed):
        amount, status = self.orders[client_id]
        if observed not in ('UNKNOWN', 'ACCEPTED', 'FILLED', 'CANCELLED'):
            raise ValueError('unknown Demo status')
        allowed = {
            'UNKNOWN': {'UNKNOWN','ACCEPTED','FILLED','CANCELLED'},
            'ACCEPTED': {'ACCEPTED','FILLED','CANCELLED'},
            'FILLED': {'FILLED'}, 'CANCELLED': {'CANCELLED'},
        }
        if observed not in allowed[status]:
            raise ValueError('incompatible Demo state transition')
        self.orders[client_id] = (amount, observed)
        return observed
