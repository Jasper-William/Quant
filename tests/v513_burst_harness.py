"""Same deterministic ingress and writer pressure against either Git baseline."""
import asyncio
from contextlib import asynccontextmanager
import json
from math import ceil
import os
import resource
import sys
from time import monotonic, sleep

from dorothy.research.microstructure.feed import BUSINESS, CaptureSettings, capture

COUNT = 4311
EPOCH = 1_800_000_000_000
SYMBOL = 'BTC-USDT-SWAP'


def packet(channel, key, numer):
    arg = {'channel': channel, 'instId': SYMBOL}
    now = str(EPOCH + numer * 1000 // COUNT)
    if channel == 'trades-all':
        data = {'ts': now, 'tradeId': str(numer), 'px': '99123.4', 'sz': '1', 'side': 'buy'}
        document = {'arg':arg,'data':[data]}
    else:
        bids = [[f'{99123-i}.4','3','0','1'] for i in range(20)]
        asks = [[f'{99124+i}.4','3','0','1'] for i in range(20)]
        data = {'ts':now,'seqId':numer,'prevSeqId':-1,'bids':bids,'asks':asks}
        document = {'arg':arg,'action':'snapshot','data':[data]}
    return json.dumps(document | {'fixture_id':key},separators=(',',':')).encode()


async def exercise():
    start = monotonic()
    launch = start + .08
    active = set()
    protected = set()
    aux = set()
    lines = []
    closed = []
    duration = 4
    delivered = {'trade':0,'depth':0}
    callbacks = []
    queue_high_seconds = 0
    queue_high_since = None
    original_queue = asyncio.Queue

    class ObservedLegacyQueue(original_queue):
        def observe(self):
            nonlocal queue_high_seconds, queue_high_since
            now = monotonic()
            if self.qsize() >= self.maxsize * 3 // 4 and queue_high_since is None:
                queue_high_since = now
            elif self.qsize() < self.maxsize * 3 // 4 and queue_high_since is not None:
                queue_high_seconds += now - queue_high_since
                queue_high_since = None

        def put_nowait(self, item):
            super().put_nowait(item)
            self.observe()

        def get_nowait(self):
            item = super().get_nowait()
            self.observe()
            return item

    class Wire:
        def __init__(self, role, initial):
            self.role = role
            self.buf = []
            self.index = 0
            self.items = []
            if initial:
                for n in range(0 if role=='trade' else 1, COUNT, 2):
                    channel = 'trades-all' if role=='trade' else ('books','books5','bbo-tbt')[(n//2)%3]
                    key = f'{role}-{n}'
                    (aux if channel in ('books5','bbo-tbt') else protected).add(key)
                    # A proxy buffer flushes 80ms of frames together. Scheduling is independent of receive.
                    scheduled = ((n * 1000 // COUNT) // 80 + 1) * .08
                    self.items.append((launch + scheduled,packet(channel,key,n)))

        async def send(self, payload):
            if payload=='ping':
                self.buf.append(b'pong')
                return
            self.buf.extend(json.dumps({'event':'subscribe','arg':item}).encode()
                            for item in json.loads(payload)['args'])

        async def recv(self, **_):
            if self.buf:
                return self.buf.pop(0)
            if self.index == len(self.items):
                await asyncio.sleep(10)
            due, raw = self.items[self.index]
            await asyncio.sleep(max(0,due-monotonic()))
            self.index += 1
            delivered[self.role] += 1
            return raw

    @asynccontextmanager
    async def connect(uri):
        role = 'trade' if uri == BUSINESS else 'depth'
        initial = role not in active
        active.add(role)
        try:
            yield Wire(role,initial)
        finally:
            closed.append(role)

    def writer(batch):
        began = monotonic()
        # The first commit deliberately stalls while both connections receive the burst.
        if not callbacks:
            sleep(.873)
        serialized = monotonic() - began
        began = monotonic()
        if not callbacks:
            sleep(.091)
        written = monotonic() - began
        callbacks.append((serialized,written))
        lines.extend(batch)
        return [(serialized,written)]

    asyncio.Queue = ObservedLegacyQueue
    try:
        stats = await capture(writer, seconds=duration, receipt_id='v513-burst-fixture',
                              connector=connect, clock=lambda:EPOCH+int((monotonic()-start)*1000),
                              products=(SYMBOL,), channels=('trades-all','books','books5','bbo-tbt'),
                              settings=CaptureSettings(queue_size=512,batch_size=64,flush_seconds=.02,
                                                       poll_seconds=.02,idle_seconds=2,max_attempts=2))
    finally:
        asyncio.Queue = original_queue
    elapsed = monotonic()-start
    decoded=[json.loads(frame.raw) for frame in lines]
    seen={row['fixture_id'] for row in decoded if 'fixture_id' in row}
    overflow_disconnects=sum(row.get('capture_status')=='DISCONNECTED' and row['reason']=='INGEST_OVERFLOW'
                             for row in decoded)
    assert not seen - protected - aux
    peak_rss = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss

    def timing(values):
        items=sorted(values)
        return {key:round(items[ceil(fraction*len(items))-1]*1000,3)
                for key,fraction in (('p50_ms',.50),('p95_ms',.95),('max_ms',1))}

    return {'expected_protected':len(protected),'expected_auxiliary':len(aux),
            'missing_protected':len(protected-seen),'missing_auxiliary':len(aux-seen),
            'actual_overflow_disconnects':overflow_disconnects,'protected_duplicates':
            sum(row.get('fixture_id') in protected for row in decoded)-len(seen & protected),
            'max_writer_fixture_ms':round(max(sum(t) for t in callbacks)*1000,3),
            'max_serialization_fixture_ms':round(max(t[0] for t in callbacks)*1000,3),
            'queue_high_water_ms':stats.get('queue_high_water_ms',round(queue_high_seconds*1000,3)),
            'simulated_serialization_latency':timing(t[0] for t in callbacks),
            'simulated_disk_latency':timing(t[1] for t in callbacks),
            'fixture_batch_latency':timing(sum(t) for t in callbacks),
            'fixture_writer_frames_per_second':round(len(lines)/elapsed,2),
            'stored_frames':len(lines),'emitted_data_frames':delivered,
            'closed_roles':closed,'rss_peak_bytes':peak_rss * (1 if sys.platform=='darwin' else 1024),
            'observed_seconds':round(elapsed,3),
            'writer_drain_tail_ms':round(max(0,elapsed-duration)*1000,3),
            'source_frame_count_per_second':COUNT,'proxy_release_bucket_ms':80,'counters':stats}


if __name__ == '__main__':
    value=asyncio.run(exercise())
    output=os.environ.get('ALETHEIA_V513_BURST_REPORT')
    if output:
        with open(output,'w',encoding='utf-8') as f:
            json.dump(value,f,indent=2)
    print(json.dumps(value))
