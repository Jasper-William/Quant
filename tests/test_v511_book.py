import asyncio
from contextlib import asynccontextmanager
from dataclasses import replace
import json
from time import sleep

from websockets.exceptions import ConnectionClosedError
from websockets.frames import Close

from dorothy.research.microstructure.events import Normalizer
from dorothy.research.microstructure.feed import BUSINESS, PUBLIC, CaptureSettings, Frame, capture


def raw(**msg):
    return json.dumps(msg).encode()


def state(frames, name):
    return [parsed for frame in frames if (parsed := json.loads(frame.raw)).get('capture_status') == name]


class Socket:
    def __init__(self, script):
        self.script = script
        self.queue = asyncio.Queue()

    async def send(self, msg):
        if msg == 'ping':
            return
        for item in self.script(json.loads(msg)['args']):
            self.queue.put_nowait(item)

    async def recv(self, **_):
        item = await self.queue.get()
        if isinstance(item, Exception):
            raise item
        return item


def ack(args):
    return [raw(event='subscribe',arg=arg) for arg in args]


def run(factory, *, duration=.4, channels=('books','trades-all'), profile=None, consume=None):
    frames=[]
    @asynccontextmanager
    async def connection(url):
        yield Socket(factory(url))
    cfg = profile or CaptureSettings(poll_seconds=.01,ack_seconds=.05,snapshot_seconds=.05,max_attempts=3)
    counts = asyncio.run(capture(consume or frames.extend,seconds=duration,receipt_id='fixture',connector=connection,
                                 products=('BTC-USDT',),channels=channels,proxy_mode='explicit',settings=cfg))
    return frames, counts


def test_notice_and_connection_telemetry_cannot_invalidate_books():
    normalizer = Normalizer({})
    now = 1796530604653
    session = 'fixture:depth:0'
    frame = Frame(PUBLIC,session,now,raw(event='subscribe',arg={'channel':'books','instId':'BTC-USDT'}))
    normalizer.parse(frame)
    notice = normalizer.parse(replace(frame,raw=raw(event='notice',code='64010',msg='example')))
    assert notice[0]['kind']=='connection'
    assert normalizer.subscribed
    normalizer.parse(replace(frame,raw=raw(capture_status='STREAM_END')))
    assert not normalizer.subscribed


def test_fallback_does_not_reconnect_independent_depth_role():
    requests=[]
    def factory(url):
        def script(args):
            requests.append((url,[arg['channel'] for arg in args]))
            if url==BUSINESS:
                return [raw(event='error',code='60012')]
            return ack(args)
        return script
    cfg = CaptureSettings(poll_seconds=.01,ack_seconds=.05,snapshot_seconds=1,max_attempts=3)
    frames, counts=run(factory,profile=cfg)
    assert requests.count((PUBLIC,['books']))==1
    assert (PUBLIC,['trades']) in requests
    assert counts['preferred_failed'] and len(state(frames,'FALLBACK_STARTED'))==1
    entry = state(frames,'DISCONNECTED')[0]
    assert entry['reason']=='SUBSCRIPTION_ERROR' and entry['ack_code']=='60012' and entry['proxy_mode']=='explicit'


def test_missing_ack_snapshot_and_abnormal_close_separately():
    for handler, expected in ((lambda args: [],'ACK_TIMEOUT'),(ack,'SNAPSHOT_TIMEOUT'),
        (lambda args: [*ack(args), ConnectionClosedError(Close(1011,'secret fixture remote message'), None)],
         'WS_CONNECTION_CLOSED')):
        frames, _ = run(lambda _:handler,channels=('books',),duration=.2)
        faults=state(frames,'DISCONNECTED')
        assert faults and faults[0]['reason']==expected
        if expected=='WS_CONNECTION_CLOSED':
            assert faults[0]['close_code']==1011 and 'secret fixture' not in str(faults)


def test_pong_timeout_with_traffic_independent_tail_and_queue_overflow():
    cfg=CaptureSettings(poll_seconds=.01,ack_seconds=.2,snapshot_seconds=.2,idle_seconds=.02,pong_seconds=.03)
    frames,_=run(lambda _:ack,channels=('books5',),duration=.15,profile=cfg)
    assert state(frames,'PING')
    assert state(frames,'DISCONNECTED')[0]['reason']=='PONG_TIMEOUT'
    stored=[]
    def slow(batch):
        sleep(.07)
        stored.extend(batch)
    cfg=CaptureSettings(queue_size=4,batch_size=4,flush_seconds=.02,poll_seconds=.01,ack_seconds=.2,
                        max_attempts=1)
    _,counts=run(lambda _:lambda args:[*ack(args), *[raw(event='notice',code='64010')]*25],
                 channels=('books5',),duration=.6,profile=cfg,consume=slow)
    assert counts['overflow']>=1 and counts['backpressure']>=counts['overflow']
    assert counts['max_queue']==cfg.queue_size
    assert counts['overflow_disconnects']==0 and not state(stored,'DISCONNECTED')
    assert counts['frames']==26
    assert sum(json.loads(frame.raw).get('event')=='notice' for frame in stored)==25


def test_utc_deadline_excludes_frames_after_clock_jump():
    start = 1796530604653
    deadline = start + 120_000
    now = start
    received = 0
    frames = []

    class AdvancingSocket(Socket):
        async def recv(self, **kwargs):
            nonlocal now, received
            result = await super().recv(**kwargs)
            received += 1
            if received == 2:
                now = deadline + 30_000
            return result

    @asynccontextmanager
    async def connection(_url):
        yield AdvancingSocket(lambda args: [*ack(args), raw(event='notice', code='64010')])

    async def collect():
        return await asyncio.wait_for(capture(
            frames.extend, seconds=120, connector=connection, clock=lambda: now,
            receipt_id='deadline-fixture', channels=('books5',), products=('BTC-USDT',),
            continuous=True, utc_deadline_ms=deadline), timeout=2)

    counts = asyncio.run(collect())
    assert counts['frames'] == 1 and not counts['reconnects']
    assert frames and all(frame.received_ms < deadline for frame in frames)
    assert not any(json.loads(frame.raw).get('event') == 'notice' for frame in frames)
