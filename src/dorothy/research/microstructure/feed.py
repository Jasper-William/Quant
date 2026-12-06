"""Credential-free OKX V5 endpoints and bounded public websocket capture."""
import asyncio
from dataclasses import dataclass
from datetime import datetime, timezone
import json
from random import Random

from ...quant.micro.okx import ENDPOINTS, PRODUCTS, PublicOKX, identity

PUBLIC = 'wss://ws.okx.com:8443/ws/v5/public'
BUSINESS = 'wss://ws.okx.com:8443/ws/v5/business'
PUBLIC_CHANNELS = ('books', 'books5', 'bbo-tbt', 'open-interest', 'funding-rate')
MAX_FRAME = 500_000
RETRIES = 3


class MarketREST(PublicOKX):
    endpoints = {**ENDPOINTS, 'history-trades': '/api/v5/market/history-trades'}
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


def subscriptions(url, *, aggregated=False):
    if url not in {PUBLIC, BUSINESS}:
        raise ValueError('websocket host is outside the public allowlist')
    channels = ('trades-all',) if url == BUSINESS else PUBLIC_CHANNELS
    if url == PUBLIC and aggregated:
        channels = (*channels, 'trades')
    return [{'channel': channel, 'instId': symbol} for symbol in sorted(PRODUCTS)
            for channel in channels if channel not in {'open-interest', 'funding-rate'}
            or symbol.endswith('-SWAP')]


def connect(url):
    from websockets.asyncio.client import connect as Client

    class NoRedirect(Client):
        def process_redirect(self, exc):
            return exc

    if url not in {PUBLIC, BUSINESS}:
        raise ValueError('websocket host is outside the public allowlist')
    return NoRedirect(url, proxy=None, ping_interval=None, max_size=MAX_FRAME,
                      max_queue=16, open_timeout=6, close_timeout=1)


async def receive(socket, *, idle=12, heartbeat=4):
    try:
        return await asyncio.wait_for(socket.recv(decode=False), idle)
    except TimeoutError:
        await socket.send('ping')
        result = await asyncio.wait_for(socket.recv(decode=False), heartbeat)
        if result != b'pong':
            raise ValueError('missing OKX heartbeat response')
        return result


async def capture(consume, *, seconds, connector=connect, clock=utc_ms, seed=51,
                  receipt_id, max_frames=50_000):
    """Capture in bounded, separate live sessions. Consumer commits batches."""
    if not 0 < seconds <= 120 or not 1 <= max_frames <= 50_000:
        raise ValueError('capture must be bounded')
    queue = asyncio.Queue(maxsize=128)
    counters = {'frames': 0, 'reconnects': 0, 'backpressure': 0, 'overflow': 0,
                'preferred_failed': False, 'limit_reached': False, 'feed_failed': False}
    rng = Random(seed)
    stop = asyncio.Event()
    fallback = asyncio.Event()
    loop = asyncio.get_running_loop()
    deadline = loop.time() + seconds
    ordinal = 0

    async def emit(url, session, raw, *, control=False):
        nonlocal ordinal
        ordinal += 1
        received = clock()
        if queue.qsize() >= 96:
            counters['backpressure'] += 1
        if queue.full() and not control:
            counters['overflow'] += 1
            await queue.put(Frame(url, session, received, raw, ordinal=ordinal))
            await emit(url, session, b'{"capture_status":"INGEST_OVERFLOW"}', control=True)
            raise ValueError('writer queue reached its capacity')
        await queue.put(Frame(url, session, received, raw, ordinal=ordinal))

    async def market_message(socket, *, idle, watch_fallback):
        if not watch_fallback:
            return await receive(socket, idle=idle)
        pending = [asyncio.create_task(receive(socket, idle=idle)), asyncio.create_task(fallback.wait())]
        try:
            done, _ = await asyncio.wait(pending, return_when=asyncio.FIRST_COMPLETED)
            if pending[1] in done:
                raise ValueError('switch to aggregated trade subscription')
            return pending[0].result()
        finally:
            for task in pending:
                if not task.done():
                    task.cancel()
            await asyncio.gather(*pending, return_exceptions=True)

    async def worker(url):
        from websockets.exceptions import WebSocketException

        for attempt in range(RETRIES):
            session = f'{receipt_id}:{url.rsplit("/", 1)[-1]}:{attempt}'
            expected = subscriptions(url, aggregated=fallback.is_set())
            try:
                async with connector(url) as socket:
                    await socket.send(json.dumps({'op': 'subscribe', 'args': expected}))
                    accepted = set()
                    initially_aggregated = fallback.is_set()
                    started = loop.time()
                    while not stop.is_set() and loop.time() < deadline:
                        if not accepted.issuperset((p['instId'], p['channel']) for p in expected):
                            if loop.time() - started > 12:
                                raise ValueError('subscription acknowledgement deadline')
                        if url == PUBLIC and fallback.is_set() and not initially_aggregated:
                            raise ValueError('switch to aggregated trade subscription')
                        raw = await market_message(socket, idle=min(12, max(0.01, deadline-loop.time())),
                                                   watch_fallback=url == PUBLIC and not initially_aggregated)
                        if raw == b'pong':
                            await emit(url, session, b'{"capture_status":"WATERMARK"}')
                            continue
                        await emit(url, session, raw)
                        message = json.loads(raw)
                        if message.get('event') == 'error':
                            raise ValueError('OKX rejected subscription')
                        if message.get('event') == 'subscribe':
                            arg = message['arg']
                            accepted.add((arg['instId'], arg['channel']))
                        counters['frames'] += 1
                        if counters['frames'] >= max_frames:
                            counters['limit_reached'] = True
                            stop.set()
            except (OSError, ValueError, KeyError, AttributeError, WebSocketException) as exc:
                counters['reconnects'] += 1
                await emit(url, session, json.dumps({'capture_status': 'DISCONNECTED',
                                                      'reason': type(exc).__name__}).encode(), control=True)
                if url == BUSINESS:
                    counters['preferred_failed'] = True
                    fallback.set()
                    return
                await asyncio.sleep(min(3, .25 * 2**attempt + rng.random()/10))
            else:
                return
        counters['feed_failed'] = True

    async def writer():
        batch = []
        while not (stop.is_set() and queue.empty()):
            try:
                batch.append(await asyncio.wait_for(queue.get(), .2))
            except TimeoutError:
                pass
            if batch and (len(batch) >= 64 or queue.empty()):
                await asyncio.to_thread(consume, tuple(batch))
                batch.clear()

    async with asyncio.TaskGroup() as group:
        sink = group.create_task(writer())
        workers = [group.create_task(worker(url)) for url in (PUBLIC, BUSINESS)]
        done, _ = await asyncio.wait([*workers, sink], timeout=seconds, return_when=asyncio.ALL_COMPLETED)
        stop.set()
        for task in workers:
            if task not in done:
                task.cancel()
    return counters
