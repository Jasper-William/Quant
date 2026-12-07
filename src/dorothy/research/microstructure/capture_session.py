"""Bounded foreground capture, immutable UTC segments, and cooperative stop."""
import asyncio
from collections import Counter
from functools import partial
import json
from pathlib import Path
import re
from uuid import uuid4

from ...core import atomic_bytes
from ...quant.micro.okx import PRODUCTS
from ..forward.ledger import private_root
from .events import Normalizer
from .feed import PUBLIC_CHANNELS, TRADE, CaptureSettings, Recovery, StreamFault, capture, connect, utc_ms
from .store import CaptureBudget, canonical, checksum, read

GAPS = {'DISCONNECTED','INGEST_OVERFLOW','BOOK_GAP','STALE','CLOCK_SKEW','INVALID_FRAME','OUT_OF_ORDER',
        'SUBSCRIPTION_ERROR'}
DATA = {'VERIFIED','PARTIAL','DEGRADED_DEPTH','BOOK_GAP','STALE','CLOCK_SKEW','PIT_UNPROVEN','OUT_OF_ORDER'}


def locations(store, *, create=False):
    root = store.folder('sessions')
    if create:
        root.mkdir(mode=0o700, exist_ok=True)
    return private_root(root)


def safe_id(value):
    if not re.fullmatch('[0-9a-f]{32}', value):
        raise ValueError('invalid capture session id')
    return value


def seal(path, body):
    serialized = canonical(body)
    record = {'sha256':checksum(serialized), 'body':body}
    if path.exists() or path.is_symlink():
        raise ValueError('capture manifest is immutable')
    atomic_bytes(path,canonical(record))
    return record['sha256']


def verified(path):
    if path.is_symlink() or not path.is_file() or path.stat().st_size > 8*1024**2:
        raise ValueError('invalid capture manifest')
    value = json.loads(path.read_bytes())
    if value['sha256'] != checksum(canonical(value['body'])):
        raise ValueError('capture manifest hash mismatch')
    return value


class Segments:
    def __init__(self, store, directory, plan, normalizer, budget):
        self.store, self.directory, self.plan = store, directory, plan
        self.normalizer, self.budget = normalizer, budget
        self.number = 0
        self.rows = []
        self.sealed = []

    def index(self, received):
        elapsed = received - self.plan['start_ms']
        return min(self.plan['segments']-1, max(0, elapsed // self.plan['segment_ms']))

    def __call__(self, frames):
        current = []
        for frame in frames:
            if frame.received_ms >= self.plan['deadline_ms']:
                self.write(current)
                raise StreamFault('CAPTURE_TIMESTAMP_OUTSIDE_SESSION')
            index = self.index(frame.received_ms)
            if index > self.number:
                self.write(current)
                current = []
                while index > self.number:
                    self.rotate()
            if index < self.number:
                raise StreamFault('CAPTURE_CLOCK_REGRESSION_ACROSS_SEGMENT')
            current.append(frame)
        self.write(current)

    def write(self, frames):
        if not frames:
            return
        key = self.store.batch(frames, self.normalizer, budget=self.budget)
        self.rows.append((key, json.loads(read(self.store.folder('receipts'), '.json', key))))

    def rotate(self, *, final_ms=None, interrupted=False):
        begin = self.plan['start_ms'] + self.number * self.plan['segment_ms']
        end = min(begin + self.plan['segment_ms'], self.plan['deadline_ms'])
        observed = end if final_ms is None else min(end,max(begin, final_ms))
        quality = Counter()
        for _, receipt in self.rows:
            quality.update(receipt['statuses'])
        status = ('INTERRUPTED' if interrupted else 'EMPTY' if not any(quality[key] for key in DATA)
                  else 'PARTIAL' if observed < end or quality.keys() & GAPS else 'COMPLETE')
        body = {'session_id':self.plan['session_id'], 'index':self.number, 'start_ms':begin,
                'planned_end_ms':end, 'observed_end_ms':observed, 'status':status,
                'products':self.plan['products'], 'channels':self.plan['channels'],
                'frames':sum(row['frames'] for _,row in self.rows), 'rows':sum(row['rows'] for _,row in self.rows),
                'bytes':sum(row['bytes'] for _,row in self.rows), 'quality':dict(quality),
                'receipts':[key for key,_ in self.rows], 'gaps':sum(quality[key] for key in GAPS),
                'reconnects':quality['DISCONNECTED'],
                'connections':sorted({connection for _,row in self.rows for connection in row['connection_ids']})}
        path = self.directory / f"{self.plan['session_id']}.{self.number:04d}.json"
        digest = seal(path,body)
        self.sealed.append({'file':path.name, 'sha256':digest, 'status':status})
        self.number += 1
        self.rows = []


def run_capture(store, *, rules, errors, network, seconds, segment_seconds=120, products=PRODUCTS,
                channels=(*PUBLIC_CHANNELS, TRADE), max_frames=1_800_000, cfg=None, capacity=None,
                connector=None, clock=utc_ms, capture_run=capture):
    if (not 0 < seconds <= 1800 or not 0 < segment_seconds <= 120 or 1000*segment_seconds < 1
            or not products or not set(products) <= PRODUCTS or not channels
            or not set(channels) <= {*PUBLIC_CHANNELS, TRADE} or not 1 <= max_frames <= 1_800_000):
        raise ValueError('invalid bounded session')
    if not set(rules) <= set(products):
        raise ValueError('capture rules outside the product universe')
    directory = locations(store,create=True)
    tag = uuid4().hex
    started = clock()
    width, length = int(segment_seconds*1000), int(seconds*1000)
    if length < 1:
        raise ValueError('session is shorter than a millisecond')
    cfg = cfg or CaptureSettings()
    plan = {'schema':1, 'session_id':tag, 'start_ms':started, 'deadline_ms':started+length,
            'segment_ms':width,'segments':(length+width-1)//width, 'channels':sorted(set(channels)),
            'products':sorted(set(products)), 'rule_receipts':{key: value.digest for key,value in rules.items()},
            'rule_errors':errors,'network':network.diagnostic(),
            'resource':{'queue':cfg.queue_size,'batch':cfg.batch_size,'max_frames':max_frames}}
    ident = seal(directory / (tag+'.start.json'),plan)
    signal = directory / (tag+'.stop.json')
    recovery = Recovery()
    budget = CaptureBudget(store.root, **({'capacity':capacity} if capacity is not None else {}))
    segments = Segments(store,directory,plan,Normalizer(rules,recovery=recovery),budget)
    counters = {}
    outcome, reason = 'BLOCKED', 'MISSING_PRODUCT_RULES'
    try:
        if set(rules) == set(products):
            counters = asyncio.run(capture_run(segments,seconds=seconds,receipt_id=tag,max_frames=max_frames,
                                  recovery=recovery,proxy_mode=network.proxy_mode,products=products,channels=channels,
                                  settings=cfg,should_stop=signal.exists,continuous=True,
                                  clock=clock,utc_deadline_ms=plan['deadline_ms'],
                                  connector=connector or partial(connect,network=network)))
            if counters.get('user_stopped'):
                outcome, reason = 'STOPPED', 'STOP_REQUESTED'
            elif counters.get('limit_reached'):
                outcome, reason = 'PARTIAL', 'FRAME_LIMIT'
            elif counters.get('feed_failed'):
                outcome, reason = 'PARTIAL', 'STREAM_ATTEMPTS_EXHAUSTED'
            elif counters.get('frames',0) == 0:
                outcome, reason = 'BLOCKED', 'NO_PUBLIC_FRAMES'
            else:
                outcome, reason = 'COMPLETE', None
    except KeyboardInterrupt:
        outcome, reason = 'STOPPED', 'KEYBOARD_INTERRUPT'
    except (OSError, ValueError, ExceptionGroup) as exc:
        outcome, reason = 'FAILED', type(exc).__name__
    finished = clock()
    while segments.number < plan['segments']:
        segments.rotate(final_ms=finished, interrupted=outcome in {'BLOCKED','FAILED','STOPPED'}
                        and plan['start_ms'] + (segments.number+1)*width > finished)
    if outcome == 'COMPLETE' and any(row['status'] != 'COMPLETE' for row in segments.sealed):
        outcome, reason = 'PARTIAL', 'SEGMENT_GAP_OR_EMPTY'
    body = {'session_id':tag, 'status':outcome, 'reason':reason, 'start_sha256':ident,'started_ms':started,
            'finished_ms':finished,'capture':counters,'segments':segments.sealed}
    return verified_result(directory, plan, body)


def verified_result(directory, plan, body):
    path = directory / (plan['session_id']+'.end.json')
    return body | {'manifest_sha256':seal(path,body)}


def inspect_session(store, tag=None):
    directory = store.folder('sessions')
    if not directory.exists():
        return {'status':'NOT_STARTED'}
    directory = locations(store)
    starts = [verified(path) for path in directory.glob('*.start.json')]
    if not starts:
        return {'status':'NOT_STARTED'}
    start = (verified(directory / (safe_id(tag)+'.start.json')) if tag else
             max(starts,key=lambda item:item['body']['start_ms']))
    tag = start['body']['session_id']
    end = directory / (tag+'.end.json')
    if not end.exists():
        status = 'INTERRUPTED'
        try:
            with store.writer():
                pass
        except RuntimeError:
            status = 'RUNNING'
        return {'status':status,'plan':start['body'],'stop_requested':(directory/(tag+'.stop.json')).exists()}
    finish = verified(end)
    if finish['body']['start_sha256'] != start['sha256']:
        raise ValueError('session start receipt mismatch')
    records = []
    for number, item in enumerate(finish['body']['segments']):
        if item['file'] != f'{tag}.{number:04d}.json':
            raise ValueError('invalid segment location')
        row = verified(directory / item['file'])
        if row['sha256'] != item['sha256']:
            raise ValueError('segment receipt mismatch')
        for receipt in row['body']['receipts']:
            read(store.folder('receipts'),'.json',receipt)
        records.append(row['body'])
    return finish['body'] | {'manifest_sha256':finish['sha256'],'plan':start['body'],'segment_details':records}


def stop_session(store, tag):
    directory = locations(store)
    tag = safe_id(tag)
    if not (directory/(tag+'.start.json')).is_file() or (directory/(tag+'.end.json')).exists():
        raise ValueError('specified capture session is not running')
    signal = directory / (tag+'.stop.json')
    if not signal.exists():
        seal(signal,{'session_id':tag,'requested_ms':utc_ms()})
    return {'status':'STOP_REQUESTED','session_id':tag}
