"""Credential-free OKX V5 endpoints and bounded public websocket capture."""
import asyncio
from dataclasses import dataclass
from datetime import datetime, timezone
import json
from random import Random
from threading import Lock
import ssl

from ...quant.micro.okx import ENDPOINTS, PRODUCTS, PublicOKX, identity
from ...quant.micro.network import Network, network_code

PUBLIC = 'wss://ws.okx.com/ws/v5/public'
BUSINESS = 'wss://ws.okx.com/ws/v5/business'
PUBLIC_CHANNELS = ('books', 'books5', 'bbo-tbt', 'open-interest', 'funding-rate')
MAX_FRAME = 500_000
TRADE = 'trades-all'
AUX_DEPTH = {'books5', 'bbo-tbt'}
MARKET_CONTROLS = frozenset({'DISCONNECTED', 'INGEST_OVERFLOW', 'STREAM_END', 'INVALID_FRAME',
                             'SUBSCRIPTION_ERROR', 'WATERMARK'})


class MarketREST(PublicOKX):
    endpoints = {**ENDPOINTS, 'history-trades': '/api/v5/market/history-trades', 'time': '/api/v5/public/time'}
    bars = (*PublicOKX.bars, '1s')


@dataclass(frozen=True)
class Frame:
    source: str
    session: str
    received_ms: int
    raw: bytes
    origin: str = 'PUBLIC'
    ordinal: int = 0

    def __post_init__(self):
        if not 0 < len(self.raw) <= MAX_FRAME:
            raise ValueError('invalid payload size')
        if not 10**12 <= self.received_ms < 10**13:
            raise ValueError('invalid UTC receipt time')
        if self.origin not in {'PUBLIC', 'HISTORICAL', 'SYNTHETIC'}:
            raise ValueError('invalid capture provenance')


def utc_ms():
    return int(datetime.now(timezone.utc).timestamp() * 1000)


def subscriptions(url, *, aggregated=False, products=PRODUCTS, channels=None):
    if url not in {PUBLIC, BUSINESS}:
        raise ValueError('websocket host is outside the public allowlist')
    allowed = ('trades-all',) if url == BUSINESS else (*PUBLIC_CHANNELS, 'trades')
    if not products or not set(products) <= PRODUCTS or (channels is not None and not set(channels) <= set(allowed)):
        raise ValueError('unsupported capture product or channel')
    if channels is None:
        channels = allowed if aggregated or url == BUSINESS else PUBLIC_CHANNELS
    return [{'channel': channel, 'instId': symbol} for symbol in sorted(products)
            for channel in channels if channel not in {'open-interest', 'funding-rate'}
            or symbol.endswith('-SWAP')]


def connect(url, *, network=None):
    from websockets.asyncio.client import connect as Client

    class NoRedirect(Client):
        def process_redirect(self, exc):
            return exc

    if url not in {PUBLIC, BUSINESS}:
        raise ValueError('websocket host is outside the public allowlist')
    options = network or Network()
    return NoRedirect(url, proxy=options.route('websocket'), ssl=ssl.create_default_context(),
                      ping_interval=None, max_size=MAX_FRAME, max_queue=16,
                      open_timeout=options.connect_timeout, close_timeout=1)


async def receive(socket, *, idle=12, heartbeat=4):
    try:
        return await asyncio.wait_for(socket.recv(decode=False), idle)
    except TimeoutError:
        await socket.send('ping')
        result = await asyncio.wait_for(socket.recv(decode=False), heartbeat)
        if result != b'pong':
            raise ValueError('missing OKX heartbeat response')
        return result


@dataclass(frozen=True)
class CaptureSettings:
    queue_size: int = 512
    batch_size: int = 64
    flush_seconds: float = .12
    idle_seconds: float = 12
    pong_seconds: float = 4
    ack_seconds: float = 12
    snapshot_seconds: float = 12
    watchdog_seconds: float = 75
    max_attempts: int = 8
    poll_seconds: float = .25

    def __post_init__(self):
        if not 1 <= self.batch_size <= min(64, self.queue_size) or not 4 <= self.queue_size <= 2048:
            raise ValueError('invalid capture queue or batch capacity')
        if not 1 <= self.max_attempts <= 16 or any(not 0 < value <= 90 for value in (
                self.flush_seconds, self.idle_seconds, self.pong_seconds, self.ack_seconds,
                self.snapshot_seconds, self.watchdog_seconds, self.poll_seconds)):
            raise ValueError('invalid capture timing')


class Recovery:
    """Writer-to-socket gap notification."""
    def __init__(self):
        self.lock = Lock()
        self.pending = {}

    def request(self, connection, symbol):
        with self.lock:
            self.pending.setdefault(connection, symbol)

    def take(self, connection):
        with self.lock:
            return self.pending.pop(connection, None)


class StreamFault(ValueError):
    def __init__(self, reason, *, symbol=None, code=None):
        super().__init__(reason)
        self.symbol = symbol
        self.code = code


def venue_code(message):
    value = str(message.get('code', '0'))
    return value if value == '0' or (value.isascii() and value.isdigit() and len(value) == 5) else 'UNKNOWN'


async def capture(consume, *, seconds, connector=connect, clock=utc_ms, seed=51,
                  receipt_id, max_frames=50_000, proxy_mode='disabled', recovery=None,
                  products=PRODUCTS, channels=(*PUBLIC_CHANNELS, TRADE),
                  settings=None, should_stop=None, continuous=False, utc_deadline_ms=None):
    """One capture lifecycle. File rotation never reconnects sockets."""
    maximum = 1800 if continuous else 120
    frame_cap = 1_800_000 if continuous else 50_000
    if not 0 < seconds <= maximum or not 1 <= max_frames <= frame_cap:
        raise ValueError('capture must be bounded')
    if not channels or not set(channels) <= {*PUBLIC_CHANNELS, TRADE}:
        raise ValueError('unsupported capture channel')
    cfg = settings or CaptureSettings()
    recovery = recovery or Recovery()
    queue = asyncio.Queue(maxsize=cfg.queue_size)
    counters = {'frames': 0, 'reconnects': 0, 'backpressure': 0, 'overflow': 0,
                'preferred_failed': False, 'limit_reached': False, 'feed_failed': False,
                'max_queue': 0, 'writer_batches': 0, 'user_stopped': False}
    rng = Random(seed)
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    deadline = loop.time() + seconds
    ordinal = 0

    def utc_expired(received=None):
        return utc_deadline_ms is not None and (clock() if received is None else received) >= utc_deadline_ms

    def expired():
        return loop.time() >= deadline or utc_expired()

    async def emit(url, session, raw, *, received=None, control=False):
        nonlocal ordinal
        received = clock() if received is None else received
        if utc_expired(received):
            return
        ordinal += 1
        count = queue.qsize()
        counters['max_queue'] = max(counters['max_queue'], min(count+1, cfg.queue_size))
        if count >= cfg.queue_size * 3 // 4:
            counters['backpressure'] += 1
        frame = Frame(url, session, received, raw, ordinal=ordinal)
        if queue.full() and not control:
            counters['overflow'] += 1
            await queue.put(frame)
            await log(url, session, 'INGEST_OVERFLOW')
            raise StreamFault('INGEST_OVERFLOW')
        await queue.put(frame)

    async def log(url, session, status, **fields):
        payload = {'capture_status': status, 'proxy_mode': proxy_mode, **fields}
        await emit(url, session, json.dumps(payload, separators=(',', ':')).encode(), control=True)

    async def run_socket(url, session, expected, attempt, prior_failure):
        from websockets.exceptions import ConnectionClosed
        expected_keys = {(entry['instId'], entry['channel']) for entry in expected}
        subscribed, snapshots, last_book = {}, {}, {}
        sensors = {key: {'first_snapshot_ms': None, 'last_event_ms': None, 'last_received_ms': None,
                         'snapshot_count': 0, 'update_count': 0} for key in expected_keys}
        opened_ms = clock()
        awaiting_pong = last_ping_ms = last_pong_ms = None
        try:
            await log(url, session, 'CONNECTING', reconnect_count=attempt)
            async with connector(url) as socket:
                await log(url, session, 'SUBSCRIBING', subscriptions=expected, requested_ms=clock(),
                          reconnect_count=attempt)
                await socket.send(json.dumps({'op': 'subscribe', 'args': expected}))
                started = last_read = loop.time()
                while not stop.is_set() and not expired():
                    now = loop.time()
                    gap = recovery.take(session)
                    if gap:
                        raise StreamFault('BOOK_SEQUENCE_GAP', symbol=gap)
                    if now - started >= cfg.ack_seconds and expected_keys - subscribed.keys():
                        raise StreamFault('ACK_TIMEOUT')
                    for key, accepted in subscribed.items():
                        if key[1] == 'books' and key not in snapshots and now - accepted >= cfg.snapshot_seconds:
                            raise StreamFault('SNAPSHOT_TIMEOUT', symbol=key[0])
                    for key, seen in last_book.items():
                        if now - seen >= cfg.watchdog_seconds:
                            await log(url, session, 'STALE_WATCHDOG', symbol=key[0], channel=key[1],
                                      current_book_state='STALE')
                            raise StreamFault('BOOK_WATCHDOG_TIMEOUT', symbol=key[0])
                    if awaiting_pong is not None and now >= awaiting_pong:
                        raise StreamFault('PONG_TIMEOUT')
                    if awaiting_pong is None and now - last_read >= cfg.idle_seconds:
                        await socket.send('ping')
                        last_ping_ms = clock()
                        await log(url, session, 'PING', ping_ms=last_ping_ms)
                        awaiting_pong = loop.time() + cfg.pong_seconds
                    try:
                        raw = await asyncio.wait_for(socket.recv(decode=False), timeout=cfg.poll_seconds)
                    except TimeoutError:
                        continue
                    received = clock()
                    if utc_expired(received):
                        break
                    last_read = loop.time()
                    if raw == b'pong':
                        if awaiting_pong is not None:
                            awaiting_pong = None
                            last_pong_ms = received
                            await log(url, session, 'WATERMARK', pong_ms=received, ping_ms=last_ping_ms)
                        continue
                    await emit(url, session, raw, received=received)
                    counters['frames'] += 1
                    if counters['frames'] >= max_frames:
                        counters['limit_reached'] = True
                        stop.set()
                    try:
                        message = json.loads(raw)
                        event = message.get('event')
                        arg = message.get('arg') or {}
                        key = (arg.get('instId'), arg.get('channel'))
                    except (ValueError, AttributeError, TypeError):
                        raise StreamFault('INVALID_MESSAGE') from None
                    if event == 'error':
                        raise StreamFault('SUBSCRIPTION_ERROR', symbol=key[0], code=venue_code(message))
                    if event == 'subscribe' and key in expected_keys:
                        if key in subscribed:
                            raise StreamFault('DUPLICATE_ACK', symbol=key[0])
                        subscribed[key] = last_read
                    elif key in subscribed and message.get('data'):
                        stats = sensors[key]
                        stats['last_received_ms'] = received
                        row = message['data'][0]
                        native_time = row.get('ts') if isinstance(row,dict) else None
                        if isinstance(native_time,str) and native_time.isdigit() and len(native_time)==13:
                            stats['last_event_ms'] = int(native_time)
                        if key[1] == 'books':
                            last_book[key] = last_read
                            if message.get('action') == 'snapshot':
                                if prior_failure is not None and key not in snapshots:
                                    await log(url, session, 'RECOVERY_SNAPSHOT_RECEIVED', symbol=key[0], channel=key[1],
                                              recovery_duration_ms=received-prior_failure,
                                              current_book_state='AWAITING_INCREMENT')
                                snapshots[key] = last_read
                                stats['snapshot_count'] += 1
                                stats['first_snapshot_ms'] = stats['first_snapshot_ms'] or received
                            elif message.get('action') == 'update':
                                stats['update_count'] += 1
        except asyncio.CancelledError:
            try:
                await asyncio.wait_for(log(url, session, 'STREAM_END', disconnect_ms=clock(),
                                           requested_close_code=1000, reconnect_count=attempt), timeout=1)
            except TimeoutError:
                pass
            raise
        except Exception as exc:
            details = {'exception_type': type(exc).__name__, 'close_code': None, 'close_reason': None,
                       'reason': str(exc) if isinstance(exc, StreamFault)
                       else network_code(exc, proxied=proxy_mode != 'disabled'),
                       'symbol': getattr(exc, 'symbol', None), 'ack_code': exc.code if isinstance(exc, StreamFault) else None}
            if isinstance(exc, ConnectionClosed):
                details['close_code'] = exc.rcvd.code if exc.rcvd is not None else 1006
                details['close_reason'] = 'VENUE_CLOSE_REASON_REDACTED' if exc.rcvd and exc.rcvd.reason else None
                details['reason'] = 'WS_CONNECTION_CLOSED'
            await log(url, session, 'DISCONNECTED', reconnect_count=attempt, opened_ms=opened_ms,
                      disconnect_ms=clock(), ping_ms=last_ping_ms, pong_ms=last_pong_ms,
                      sequence_gap_count=int(details['reason']=='BOOK_SEQUENCE_GAP'),
                      stale_transition_count=int(details['reason']=='BOOK_WATCHDOG_TIMEOUT'),
                      channels=[{'symbol': sym, 'channel': ch, **item} for (sym,ch),item in sorted(sensors.items())],
                      **details)
            raise

    async def worker(role):
        from websockets.exceptions import WebSocketException
        url = PUBLIC if role == 'depth' else BUSINESS
        assigned = tuple(item for item in channels if item != TRADE) if role == 'depth' else (TRADE,)
        prior_failure = None
        for attempt in range(cfg.max_attempts):
            if stop.is_set() or expired():
                return
            session = f'{receipt_id}:{role}:{attempt}'
            if role == 'trade' and prior_failure is not None and url == BUSINESS:
                counters['preferred_failed'] = True
                url, assigned = PUBLIC, ('trades',)
                await log(url, session, 'FALLBACK_STARTED', fallback_from=TRADE, fallback_to='trades')
            if role == 'depth' and prior_failure is not None:
                await log(url, session, 'RECOVERING', current_book_state='AWAITING_SNAPSHOT',
                          previous_disconnect_ms=prior_failure)
            expected = subscriptions(url, products=products, channels=assigned)
            if not expected:
                return
            try:
                await run_socket(url, session, expected, attempt, prior_failure)
            except (OSError, ValueError, WebSocketException):
                counters['reconnects'] += 1
                prior_failure = clock()
                if attempt + 1 < cfg.max_attempts:
                    await asyncio.sleep(min(3, .1 * 2**attempt + rng.random()/20))
            else:
                return
        counters['feed_failed'] = True

    async def writer():
        while not (stop.is_set() and queue.empty()):
            try:
                first = await asyncio.wait_for(queue.get(), cfg.flush_seconds)
            except TimeoutError:
                continue
            batch = [first]
            flush_at = loop.time() + cfg.flush_seconds
            while len(batch) < cfg.batch_size:
                if queue.empty() and (stop.is_set() or loop.time() >= flush_at):
                    break
                try:
                    batch.append(queue.get_nowait())
                except asyncio.QueueEmpty:
                    try:
                        batch.append(await asyncio.wait_for(queue.get(), max(0, flush_at-loop.time())))
                    except TimeoutError:
                        break
            await asyncio.to_thread(consume, tuple(batch))
            counters['writer_batches'] += 1

    async with asyncio.TaskGroup() as group:
        group.create_task(writer())
        roles = [role for role, selected in (('depth', set(channels)-{TRADE}), ('trade', TRADE in channels)) if selected]
        workers = [group.create_task(worker(role)) for role in roles]
        try:
            while not stop.is_set() and not expired() and not all(task.done() for task in workers):
                if should_stop and should_stop():
                    counters['user_stopped'] = True
                    break
                await asyncio.sleep(min(.25, max(0, deadline-loop.time())))
        finally:
            for task in workers:
                if not task.done():
                    task.cancel()
            await asyncio.gather(*workers, return_exceptions=True)
            stop.set()
    return counters


async def probe_websocket(network):
    from websockets.exceptions import WebSocketException

    async def endpoint(url, channel):
        try:
            async with asyncio.timeout(min(30, network.connect_timeout + network.read_timeout)):
                async with connect(url, network=network) as socket:
                    arg = {'channel': channel, 'instId': 'BTC-USDT'}
                    await socket.send(json.dumps({'op': 'subscribe', 'args': [arg]}))
                    ack = sample = False
                    while not (ack and sample):
                        raw = await socket.recv(decode=False)
                        message = json.loads(raw)
                        if message.get('event') == 'error':
                            return 'SUBSCRIPTION_ERROR'
                        if message.get('arg') == arg:
                            ack |= message.get('event') == 'subscribe'
                            sample |= bool(message.get('data'))
                    return 'WS_PROXY_OK' if network.route('websocket') else 'DIRECT_OK'
        except (ValueError, OSError, WebSocketException) as exc:
            return network_code(exc, proxied=network.proxy_mode != 'disabled')

    public, business = await asyncio.gather(endpoint(PUBLIC, 'books'), endpoint(BUSINESS, 'trades-all'))
    return {'ok': all(value in {'WS_PROXY_OK', 'DIRECT_OK'} for value in (public, business)),
            'network': network.diagnostic(), 'books': public, 'trades-all': business}
