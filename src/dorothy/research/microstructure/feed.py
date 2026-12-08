"""Credential-free OKX V5 endpoints and bounded public websocket capture."""
import asyncio
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
import json
from random import Random
from collections import Counter
from threading import Lock
import ssl

from ...quant.micro.okx import ENDPOINTS, PRODUCTS, PublicOKX, identity
from ...quant.micro.network import Network, network_code
from .capture_policy import (ORDINARY_SESSION, STAGE2_PRODUCTS, STAGE2_SEGMENT_SECONDS,
                             STAGE2_SESSION, StorageSafetyStop)
from .capture_queue import CaptureQueue, Latency
from .clock_health import NS_SECONDS

PUBLIC = 'wss://ws.okx.com/ws/v5/public'
BUSINESS = 'wss://ws.okx.com/ws/v5/business'
PUBLIC_CHANNELS = ('books', 'books5', 'bbo-tbt', 'open-interest', 'funding-rate')
MAX_FRAME = 500_000
TRADE = 'trades-all'
AGGREGATED_TRADE = 'trades'
FORMAL_CHANNELS = frozenset((*PUBLIC_CHANNELS, TRADE, AGGREGATED_TRADE))
AUX_DEPTH = {'books5', 'bbo-tbt'}
AUXILIARY_DEPTH = 'AUXILIARY_DEPTH'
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
    timing: dict | None = None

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
    from .ws_compat import ResetSafeClientConnection

    class NoRedirect(Client):
        def process_redirect(self, exc):
            return exc

    if url not in {PUBLIC, BUSINESS}:
        raise ValueError('websocket host is outside the public allowlist')
    options = network or Network()
    return NoRedirect(url, proxy=options.route('websocket'), ssl=ssl.create_default_context(),
                      ping_interval=None, max_size=MAX_FRAME, max_queue=16,
                      open_timeout=options.connect_timeout, close_timeout=1,
                      create_connection=ResetSafeClientConnection)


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
    watchdog_seconds: float = 60
    max_attempts: int = 8
    poll_seconds: float = .25
    queue_bytes: int = 32 * 1024**2
    recovery_seconds: float = 90
    drain_seconds: float = 5

    def __post_init__(self):
        if not 1 <= self.batch_size <= min(64, self.queue_size) or not 4 <= self.queue_size <= 2048:
            raise ValueError('invalid capture queue or batch capacity')
        if not 1 <= self.max_attempts <= 16 or any(not 0 < value <= 90 for value in (
                self.flush_seconds, self.idle_seconds, self.pong_seconds, self.ack_seconds,
                self.snapshot_seconds, self.watchdog_seconds, self.poll_seconds,
                self.recovery_seconds, self.drain_seconds)):
            raise ValueError('invalid capture timing')
        if not MAX_FRAME <= self.queue_bytes <= 64 * 1024**2:
            raise ValueError('invalid capture byte capacity')
        if self.watchdog_seconds > 60 or self.idle_seconds + self.pong_seconds > 60:
            raise ValueError('invalid market or transport watchdog threshold')


class Recovery:
    """Writer-to-socket gap notification."""
    def __init__(self):
        self.lock = Lock()
        self.pending = {}
        self.generations = {}
        self.trade_breaks = {}

    def request(self, connection, symbol):
        with self.lock:
            self.pending.setdefault(connection, symbol)

    def take(self, connection):
        with self.lock:
            return self.pending.pop(connection, None)

    def arm(self, session, keys):
        with self.lock:
            self.generations[session] = {key: {} for key in keys}

    def observe(self, rows, available_ms, receipt):
        with self.lock:
            if not self.generations:
                return
            for row in rows:
                session = row['session']
                fields = self.generations.get(session, {}).get((row.get('symbol'), row.get('channel')))
                if fields is None:
                    continue
                if row['kind'] == 'subscription' and row['status'] == 'SUBSCRIBED':
                    fields['ack_ms'] = row['received_ms']
                elif 'ack_ms' in fields and row['origin'] == 'PUBLIC' and session not in self.trade_breaks:
                    payload = row['payload']
                    if row['kind'] == 'trade' and row['status'] in {'STALE', 'CLOCK_SKEW', 'OUT_OF_ORDER', 'RECEIVE_LATENCY_HIGH'}:
                        self.trade_breaks[session] = {
                            'symbol': row['symbol'], 'channel': row['channel'],
                            'trade_status': row['status'], 'event_ms': row['event_ms'],
                            'received_ms': row['received_ms'], 'receipt': receipt}
                    if row['status'] != 'VERIFIED':
                        continue
                    if row['kind'] == 'book' and payload['action'] == 'snapshot':
                        fields['snapshot_ms'] = row['received_ms']
                    if row['kind'] == 'trade' or ('snapshot_ms' in fields and payload['action'] == 'update'):
                        fields.setdefault('first_valid_ms', available_ms)
                        fields.setdefault('evidence_receipt', receipt)
                        fields['last_valid_ms'] = available_ms
                        fields['last_valid_event_ms'] = row['event_ms']

    def trade_break(self, session):
        with self.lock:
            return self.trade_breaks.get(session)

    def ready(self, session):
        with self.lock:
            return {key: value.copy() for key, value in self.generations.get(session, {}).items()
                    if 'first_valid_ms' in value}

    def release(self, session):
        with self.lock:
            self.generations.pop(session, None)
            self.pending.pop(session, None)
            self.trade_breaks.pop(session, None)


class StreamFault(ValueError):
    def __init__(self, reason, *, symbol=None, code=None, evidence=None):
        super().__init__(reason)
        self.symbol = symbol
        self.code = code
        self.evidence = evidence


class CaptureWriteFailure(RuntimeError):
    """The durable writer stopped; callers must seal an incomplete session."""


def venue_code(message):
    value = str(message.get('code', '0'))
    return value if value == '0' or (value.isascii() and value.isdigit() and len(value) == 5) else 'UNKNOWN'


def disconnect_reason(exc, proxy_mode):
    from websockets.exceptions import ConnectionClosed

    if isinstance(exc, StreamFault):
        return str(exc)
    if isinstance(exc, ConnectionResetError):
        return 'CONNECTION_RESET'
    if isinstance(exc, ConnectionClosed):
        return 'WS_CONNECTION_CLOSED'
    return network_code(exc, proxied=proxy_mode != 'disabled')


async def capture(consume, *, seconds, connector=connect, clock=utc_ms, seed=51,
                  receipt_id, max_frames=50_000, proxy_mode='disabled', recovery=None,
                  products=PRODUCTS, channels=(*PUBLIC_CHANNELS, TRADE),
                  settings=None, should_stop=None, continuous=False, utc_deadline_ms=None,
                  limits=ORDINARY_SESSION, storage_guard=None, segment_metrics=None, capture_clock=None, drill=None):
    """One capture lifecycle. File rotation never reconnects sockets."""
    if limits is STAGE2_SESSION:
        if not continuous or seconds != limits.seconds or storage_guard is None or utc_deadline_ms is None:
            raise ValueError('stage2 requires a single 7200-second UTC session and a storage guard')
    elif limits is not ORDINARY_SESSION:
        raise ValueError('unsupported capture limits')
    maximum = limits.seconds if continuous else 120
    frame_cap = limits.frames if continuous else 50_000
    if not 0 < seconds <= maximum or not 1 <= max_frames <= frame_cap:
        raise ValueError('capture must be bounded')
    formal = limits is STAGE2_SESSION and set(channels or ()) == FORMAL_CHANNELS
    if (capture_clock is not None and not formal) or (drill is not None and capture_clock is None):
        raise ValueError('clock guard and recovery drills require the formal profile')
    if formal and set(products) != STAGE2_PRODUCTS:
        raise ValueError('formal capture requires the two registered swaps')
    if not channels or (not formal and not set(channels) <= {*PUBLIC_CHANNELS, TRADE}):
        raise ValueError('unsupported capture channel')
    cfg = settings or CaptureSettings()
    track_durable_progress = recovery is not None
    recovery = recovery or Recovery()
    queue = CaptureQueue(cfg.queue_size, cfg.queue_bytes)
    counters = {'frames': 0, 'reconnects': 0, 'backpressure': 0, 'overflow': 0,
                'preferred_failed': False, 'limit_reached': False, 'feed_failed': False,
                'writer_batches': 0, 'user_stopped': False, 'overflow_disconnects': 0,
                'protected_channel_drops': 0, 'unadmitted_frames': 0, 'auxiliary_shed_count': 0, 'written_frames': 0}
    rng = Random(seed)
    stop = asyncio.Event()
    producers_done = asyncio.Event()
    loop = asyncio.get_running_loop()
    started_at = loop.time()
    deadline = loop.time() + seconds
    ordinal = 0
    reconnect_causes = Counter()
    if capture_clock is not None:
        clock = lambda: capture_clock.utc_ms(capture_clock.source.read())
    pending_admissions = 0
    gap_counter = 0
    gaps = {}
    shed = {}
    write_times, serialization_times, disk_times = Latency(), Latency(), Latency()

    def utc_expired(received=None):
        return utc_deadline_ms is not None and (clock() if received is None else received) >= utc_deadline_ms

    def expired():
        if capture_clock is not None:
            return capture_clock.safety_stop or capture_clock.duration_ns(capture_clock.source.read()) >= seconds*NS_SECONDS
        return loop.time() >= deadline or utc_expired()

    def segment_at(received):
        if segment_metrics is None:
            return None
        elapsed = received - (utc_deadline_ms - limits.seconds * 1000)
        if not 0 <= elapsed < limits.seconds * 1000:
            return None
        slot = elapsed // (STAGE2_SEGMENT_SECONDS * 1000)
        metrics = segment_metrics.get(slot)
        if metrics is None:
            metrics = {'open_gaps':sum(gap['gap_classification'] == 'OPEN' for gap in gaps.values())}
            segment_metrics[slot] = metrics
        return metrics

    async def emit(url, session, raw, *, received=None, control=False, auxiliary=None, reading=None):
        nonlocal ordinal, pending_admissions
        if capture_clock is not None and reading is None:
            reading = capture_clock.sample()
        if received is None:
            received = capture_clock.utc_ms(reading) if reading is not None else clock()
        if utc_expired(received):
            return
        ordinal += 1
        pressured, full = queue.pressured(), queue.full(len(raw))
        metrics = segment_at(received)
        if metrics is not None:
            metrics['received_frames'] = metrics.get('received_frames', 0) + (not control)
            metrics['backpressure'] = metrics.get('backpressure', 0) + pressured
            metrics['overflow'] = metrics.get('overflow', 0) + (full and not control)
        if pressured:
            counters['backpressure'] += 1
        if full and not control:
            counters['overflow'] += 1
        if auxiliary and (pressured or full):
            if metrics is not None:
                metrics['auxiliary_shed'] = metrics.get('auxiliary_shed', 0) + 1
            counters['auxiliary_shed_count'] += 1
            symbol, channel = auxiliary
            item = shed.setdefault((session, symbol, channel), {
                'symbol':symbol, 'channel':channel, 'generation':session, 'start_ms':received,
                'quality_event':'AUXILIARY_SHED', 'source':url,
                'entry_threshold_slots':cfg.queue_size * 3 // 4,
                'entry_threshold_bytes':cfg.queue_bytes * 3 // 4, 'count':0})
            item['end_ms'] = received
            item['count'] += 1
            return
        frame = Frame(url, session, received, raw, ordinal=ordinal,
                      timing=capture_clock.stamp(reading) if reading is not None else None)
        pending_admissions += 1
        try:
            await queue.put(frame)
            if metrics is not None:
                metrics['queue_peak'] = max(metrics.get('queue_peak', 0), len(queue.items))
                metrics['queue_peak_bytes'] = max(metrics.get('queue_peak_bytes', 0), queue.bytes)
        except asyncio.CancelledError:
            if not control:
                counters['unadmitted_frames'] += 1
            raise
        finally:
            pending_admissions -= 1

    async def log(url, session, status, **fields):
        payload = {'capture_status': status, 'proxy_mode': proxy_mode, **fields}
        reading = capture_clock.sample() if capture_clock is not None else None
        received = capture_clock.utc_ms(reading) if reading is not None else clock()
        metrics = segment_at(received)
        if metrics is not None and status in ('DISCONNECTED', 'FEED_SUPERVISOR', 'FEED_RECOVERED'):
            metrics[status] = metrics.get(status, 0) + 1
            open_now = sum(gap['gap_classification'] == 'OPEN' for gap in gaps.values())
            metrics['open_gaps'] = open_now - (status == 'FEED_RECOVERED')
        await emit(url, session, json.dumps(payload, separators=(',', ':')).encode(), received=received, control=True, reading=reading)

    async def run_socket(url, session, expected, attempt, prior_failure, open_gaps):
        from websockets.exceptions import ConnectionClosed
        expected_keys = {(entry['instId'], entry['channel']) for entry in expected}
        subscribed, snapshots, last_book = {}, {}, {}
        durable_timestamps = {}
        durable_observed = {}
        sensors = {key: {'first_snapshot_ms': None, 'last_event_ms': None, 'last_received_ms': None,
                         'snapshot_count': 0, 'update_count': 0} for key in expected_keys}
        opened_ms = clock()
        awaiting_pong = last_ping_ms = last_pong_ms = None
        try:
            await log(url, session, 'CONNECTING', reconnect_count=attempt)
            async with connector(url) as socket:
                link_ms = clock()
                for key in sorted(expected_keys):
                    gap = open_gaps.get(key[0])
                    if gap and (gap['trigger_reason'] == 'TRADE_CONTINUITY_BREAK'
                                or (formal and key[1] in (TRADE, AGGREGATED_TRADE))):
                        await log(url, session, 'TRADE_RECOVERY_PENDING', symbol=key[0],
                                  channel=key[1], event_id=gap['event_id'])
                await log(url, session, 'SUBSCRIBING', subscriptions=expected, requested_ms=clock(),
                          reconnect_count=attempt)
                await socket.send(json.dumps({'op': 'subscribe', 'args': expected}))
                started = last_read = loop.time()
                last_probe = started
                while not stop.is_set() and not expired():
                    now = loop.time()
                    progress = recovery.ready(session)
                    if (drill is not None and not open_gaps and capture_clock.status == 'TRUSTED'
                            and drill.targets(session, now, progress)):
                        raise StreamFault('CONTROLLED_RECOVERY_DRILL')
                    notice = recovery.trade_break(session)
                    if notice:
                        await log(url, session, 'CONTINUITY_BREAK', **notice)
                        raise StreamFault('TRADE_CONTINUITY_BREAK', symbol=notice['symbol'], evidence=notice)
                    for key, observed in progress.items():
                        if durable_timestamps.get(key)!=observed['last_valid_ms']:
                            durable_timestamps[key] = observed['last_valid_ms']
                            durable_observed[key] = now
                        record = open_gaps.get(key[0])
                        if record is None:
                            continue
                        duration = observed['first_valid_ms'] - record['detected_ms']
                        late = duration > cfg.recovery_seconds * 1000
                        if late and not formal:
                            raise StreamFault('RECOVERY_DEADLINE', symbol=key[0])
                        if late:
                            await warn_recovery(url, session, record)
                        evidence = {k:v for k,v in record.items() if k != 'monotonic_deadline'}
                        closed = evidence | observed | {'new_generation':session, 'channel':key[1],
                            'reconnect_ms':link_ms, 'gap_end_ms':observed['first_valid_ms'],
                            'recovery_duration_ms':duration, 'gap_classification':'CLOSED',
                            'validation':'VERIFIED_DURABLE_MARKET_DATA'}
                        await log(url, session, 'FEED_RECOVERED', **closed)
                        if drill is not None:
                            drill.observe(closed)
                        gaps[record['event_id']] = closed
                        open_gaps.pop(key[0])
                    for record in open_gaps.values():
                        if now >= record['monotonic_deadline']:
                            if not formal:
                                raise StreamFault('RECOVERY_DEADLINE')
                            await warn_recovery(url, session, record)
                    gap = recovery.take(session)
                    if gap:
                        raise StreamFault('BOOK_SEQUENCE_GAP', symbol=gap)
                    if now - started >= cfg.ack_seconds and expected_keys - subscribed.keys():
                        raise StreamFault('ACK_TIMEOUT')
                    for key, accepted in subscribed.items():
                        if key[1] == 'books' and key not in snapshots and now - accepted >= cfg.snapshot_seconds:
                            raise StreamFault('SNAPSHOT_TIMEOUT', symbol=key[0])
                        if (track_durable_progress and key[1] == 'books'
                                and (capture_clock is None or capture_clock.status == 'TRUSTED')
                                and now - durable_observed.get(key, accepted) >= cfg.watchdog_seconds):
                            raise StreamFault('BOOK_DURABLE_PROGRESS_TIMEOUT', symbol=key[0])
                    for key, seen in last_book.items():
                        if now - seen >= cfg.watchdog_seconds:
                            await log(url, session, 'STALE_WATCHDOG', symbol=key[0], channel=key[1],
                                      current_book_state='STALE')
                            raise StreamFault('BOOK_WATCHDOG_TIMEOUT', symbol=key[0])
                    if awaiting_pong is not None and now >= awaiting_pong:
                        raise StreamFault('PONG_TIMEOUT')
                    if awaiting_pong is None and now - last_probe >= cfg.idle_seconds:
                        await socket.send('ping')
                        last_probe = now
                        last_ping_ms = clock()
                        await log(url, session, 'PING', ping_ms=last_ping_ms)
                        awaiting_pong = loop.time() + cfg.pong_seconds
                    try:
                        raw = await asyncio.wait_for(socket.recv(decode=False), timeout=cfg.poll_seconds)
                    except TimeoutError:
                        continue
                    reading = capture_clock.sample() if capture_clock is not None else None
                    received = capture_clock.utc_ms(reading) if reading is not None else clock()
                    if utc_expired(received) or (capture_clock is not None and expired()):
                        break
                    last_read = loop.time()
                    if raw == b'pong':
                        if awaiting_pong is not None:
                            awaiting_pong = None
                            last_pong_ms = received
                            heartbeat = 'TRANSPORT_PONG' if open_gaps else 'WATERMARK'
                            await log(url, session, heartbeat, pong_ms=received, ping_ms=last_ping_ms)
                        continue
                    try:
                        message = json.loads(raw)
                        event = message.get('event')
                        arg = message.get('arg') or {}
                        key = (arg.get('instId'), arg.get('channel'))
                    except (ValueError, AttributeError, TypeError):
                        await emit(url, session, raw, received=received, reading=reading)
                        raise StreamFault('INVALID_MESSAGE') from None
                    auxiliary = (key if event is None and key in expected_keys and key[1] in AUX_DEPTH
                                 and message.get('data') else None)
                    await emit(url, session, raw, received=received, auxiliary=auxiliary, reading=reading)
                    counters['frames'] += 1
                    if counters['frames'] >= max_frames:
                        counters['limit_reached'] = True
                        stop.set()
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
                       'reason': disconnect_reason(exc, proxy_mode),
                       'symbol': getattr(exc, 'symbol', None), 'ack_code': exc.code if isinstance(exc, StreamFault) else None}
            if isinstance(exc, ConnectionClosed):
                details['close_code'] = exc.rcvd.code if exc.rcvd is not None else 1006
                details['close_reason'] = 'VENUE_CLOSE_REASON_REDACTED' if exc.rcvd and exc.rcvd.reason else None
            await log(url, session, 'DISCONNECTED', reconnect_count=attempt, opened_ms=opened_ms,
                      disconnect_ms=clock(), ping_ms=last_ping_ms, pong_ms=last_pong_ms,
                      sequence_gap_count=int(details['reason']=='BOOK_SEQUENCE_GAP'),
                      stale_transition_count=int(details['reason'] in {
                          'BOOK_WATCHDOG_TIMEOUT', 'TRADE_CONTINUITY_BREAK'}),
                      channels=[{'symbol': sym, 'channel': ch, **item} for (sym,ch),item in sorted(sensors.items())],
                      **details)
            raise

    async def warn_recovery(url, session, record):
        if record.get('recovery_deadline_exceeded'):
            return
        record.update(recovery_deadline_exceeded=True, monotonic_deadline=float('inf'))
        event_id = record['event_id']
        gaps[event_id] |= {'recovery_deadline_exceeded':True, 'validation':'TIMED_OUT',
                           'new_generation':session}
        await log(url, session, 'FEED_RECOVERY_DEADLINE', **gaps[event_id])

    def retry_delay(attempt, rng):
        ceiling = 3 if capture_clock is None else 8
        return min(ceiling, .1*2**min(attempt-1, 7 if capture_clock is not None else 5) + rng.random()/20)

    async def worker(role):
        nonlocal gap_counter
        from websockets.exceptions import WebSocketException
        url = BUSINESS if role == 'trade' else PUBLIC
        if role == 'depth':
            assigned = tuple(channel for channel in channels if channel in PUBLIC_CHANNELS)
        else:
            assigned = (TRADE if role == 'trade' else AGGREGATED_TRADE,)
        prior_failure = prior_reason = None
        open_gaps = {}
        attempt = 0
        consecutive = 0
        while not stop.is_set() and not expired():
            session = f'{receipt_id}:{role}:{attempt}'
            if (role == 'trade' and not formal and url == BUSINESS
                    and prior_reason not in (None, 'TRADE_CONTINUITY_BREAK')):
                counters['preferred_failed'] = True
                url, assigned = PUBLIC, ('trades',)
                await log(url, session, 'FALLBACK_STARTED', fallback_from=TRADE, fallback_to='trades')
            if role == 'depth' and prior_failure is not None:
                await log(url, session, 'RECOVERING', current_book_state='AWAITING_SNAPSHOT',
                          previous_disconnect_ms=prior_failure)
            expected = subscriptions(url, products=products, channels=assigned)
            if not expected:
                return
            if track_durable_progress:
                recovery.arm(session, [(item['instId'], item['channel']) for item in expected
                                       if item['channel'] in ('books', 'trades', TRADE)])
            opened_at = loop.time()
            try:
                await run_socket(url, session, expected, attempt, prior_failure, open_gaps)
            except (OSError, ValueError, WebSocketException) as exc:
                counters['reconnects'] += 1
                prior_failure = clock()
                reason = disconnect_reason(exc, proxy_mode)
                prior_reason = reason
                reconnect_causes[reason] += 1
                if reason == 'RECOVERY_DEADLINE':
                    for record in open_gaps.values():
                        event_id = record['event_id']
                        gaps[event_id] |= {'validation':'TIMED_OUT', 'new_generation':session}
                        await log(url, session, 'FEED_RECOVERY_DEADLINE', **gaps[event_id])
                    counters['feed_failed'] = True
                    return
                if formal:
                    for record in open_gaps.values():
                        if loop.time() >= record['monotonic_deadline']:
                            await warn_recovery(url, session, record)
                durable = recovery.ready(session)
                for item in expected:
                    symbol, channel = item['instId'], item['channel']
                    if channel not in ('books', 'trades', TRADE) or symbol in open_gaps:
                        continue
                    gap_counter += 1
                    previous = durable.get((symbol, channel), {})
                    trigger = exc.evidence if isinstance(exc, StreamFault) else None
                    gap_start = previous.get('last_valid_ms', prior_failure)
                    if trigger:
                        gap_start = previous.get('last_valid_event_ms', prior_failure)
                        if trigger['symbol'] == symbol:
                            gap_start = min(gap_start, trigger['event_ms'], trigger['received_ms'])
                    record = {'event_id':f'{receipt_id}:gap:{gap_counter}', 'instrument':symbol,
                              'symbol':symbol, 'channel':channel, 'role':role, 'old_generation':session,
                              'trigger_reason':reason, 'detected_ms':prior_failure, 'teardown_ms':clock(),
                              'gap_start_ms':min(prior_failure, gap_start),
                              'gap_end_ms':None,
                              'gap_classification':'OPEN', 'validation':'PENDING'}
                    if trigger:
                        record['continuity_evidence'] = trigger
                    gaps[record['event_id']] = record
                    open_gaps[symbol] = record | {'monotonic_deadline':loop.time() + cfg.recovery_seconds}
                    await log(url, session, 'FEED_SUPERVISOR', **record)
                attempt += 1
                if attempt % cfg.max_attempts == 0:
                    state = 'FEED_RETRY_CYCLE' if formal else 'FEED_RETRIES_EXHAUSTED'
                    await log(url, session, state, role=role, generation=attempt)
                    if not formal and not open_gaps:
                        counters['feed_failed'] = True
                        return
                consecutive = 1 if loop.time()-opened_at >= cfg.recovery_seconds else consecutive+1
                backoff = consecutive if capture_clock is not None else (attempt-1) % cfg.max_attempts+1
                if reason != 'CONTROLLED_RECOVERY_DRILL':
                    try:
                        await asyncio.wait_for(stop.wait(), retry_delay(backoff, rng))
                    except TimeoutError:
                        pass
            else:
                return
            finally:
                recovery.release(session)

    async def writer():
        while not (producers_done.is_set() and queue.empty()):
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
            if counters.get('storage_hard_stop'):
                counters['unwritten_storage_frames'] += len(batch)
                continue
            began = loop.time()
            try:
                timing = await asyncio.to_thread(consume, tuple(batch))
            except StorageSafetyStop as exc:
                counters['storage_stop_reason'] = str(exc)
                counters['storage_hard_stop'] = True
                counters['written_frames'] += exc.committed_frames
                counters['unwritten_storage_frames'] = len(batch) - exc.committed_frames
                stop.set()
                continue
            except (OSError, ValueError, RuntimeError) as exc:
                raise CaptureWriteFailure(type(exc).__name__) from exc
            write_times.add(loop.time() - began)
            if isinstance(timing, list):
                for serialized, written in timing:
                    serialization_times.add(serialized)
                    disk_times.add(written)
            counters['writer_batches'] += 1
            counters['written_frames'] += len(batch)

    async with asyncio.TaskGroup() as group:
        writer_task = group.create_task(writer())
        if drill is not None:
            drill.begin(loop.time())
        roles = [role for role, selected in (
            ('depth', set(channels).intersection(PUBLIC_CHANNELS)), ('trade', TRADE in channels),
            ('aggregate_trade', formal)) if selected]
        workers = [group.create_task(worker(role)) for role in roles]
        try:
            while not stop.is_set() and not expired() and not all(task.done() for task in workers):
                if capture_clock is not None:
                    capture_clock.sample(poll=True)
                    if capture_clock.safety_stop:
                        break
                if storage_guard is not None and (reason := storage_guard()):
                    counters['storage_stop_reason'] = reason
                    break
                if should_stop and should_stop():
                    counters['user_stopped'] = True
                    break
                remaining = deadline-loop.time() if capture_clock is None else (
                    seconds-capture_clock.duration_ns(capture_clock.source.read())/NS_SECONDS)
                await asyncio.sleep(min(.25,max(0,remaining)))
        finally:
            if capture_clock is not None:
                counters['admission_closed_clock'] = asdict(capture_clock.sample(poll=True))
            stop.set()
            try:
                await asyncio.wait_for(asyncio.gather(*workers, return_exceptions=True), cfg.drain_seconds)
            except TimeoutError:
                if pending_admissions or counters['unadmitted_frames'] or not queue.empty():
                    counters['feed_failed'] = True
                    counters['admission_drain_timeout'] = True
            finally:
                try:
                    if shed and not writer_task.done() and not utc_expired():
                        async with asyncio.timeout(cfg.drain_seconds):
                            for (session, _, _), item in shed.items():
                                await log(item['source'], session, 'AUXILIARY_SHED', **item)
                except TimeoutError:
                    counters['feed_failed'] = True
                finally:
                    producers_done.set()
    counters.update(reconnect_causes=dict(reconnect_causes), max_queue=queue.peak, queue_peak_bytes=queue.peak_bytes,
                    queue_high_water_ms=round(queue.high_seconds * 1000, 3),
                    auxiliary_shed_details=list(shed.values()),
                    recovery_gaps=list(gaps.values()),
                    open_gaps=sum(item['gap_classification']=='OPEN' for item in gaps.values()),
                    batch_latency=write_times.summary(), serialization_latency=serialization_times.summary(),
                    disk_write_latency=disk_times.summary(),
                    writer_frames_per_second=round(counters['written_frames']/max(loop.time()-started_at, .001), 2))
    if drill is not None:
        counters['recovery_drill'] = drill.report()
    if segment_metrics is not None:
        counters['received_frames'] = sum(segment.get('received_frames', 0) for segment in segment_metrics.values())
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
