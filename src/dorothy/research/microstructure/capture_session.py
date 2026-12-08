"""Bounded foreground capture, immutable UTC segments, and cooperative stop."""
import asyncio
from collections import Counter
from dataclasses import asdict
from functools import partial
import json
from pathlib import Path
import re
from uuid import uuid4

from ...core import atomic_bytes
from ...quant.micro.okx import PRODUCTS
from ..forward.ledger import private_root
from .capture_policy import (CLOCK_REVIEW_BYTES, CLOCK_REVIEW_FILES, MANIFEST_MAX_BYTES, MAX_READER_BATCHES,
                             ORDINARY_SESSION, STAGE2_PRODUCTS,
                             STAGE2_SEGMENT_SECONDS, STAGE2_SESSION, StorageSafetyStop)
from .clock_health import Reading, UNTRUSTED
from .events import Normalizer
from .feed import (FORMAL_CHANNELS, PUBLIC_CHANNELS, TRADE, CaptureSettings, CaptureWriteFailure, Recovery,
                   StreamFault, capture, connect, utc_ms)
from .formal_binding import verify_capture_plan
from .store import CaptureBudget, Stage2CaptureBudget, canonical, checksum, read

GAPS = {'DISCONNECTED','INGEST_OVERFLOW','CONTINUITY_BREAK','BOOK_GAP','STALE','CLOCK_SKEW','INVALID_FRAME','OUT_OF_ORDER',
        'SUBSCRIPTION_ERROR','EXCHANGE_EVENT_TIME_INVALID','RECEIVE_LATENCY_HIGH'} | UNTRUSTED
DATA = {'VERIFIED','PARTIAL','DEGRADED_DEPTH','AUXILIARY_DEPTH','BOOK_GAP','STALE','CLOCK_SKEW',
        'PIT_UNPROVEN','OUT_OF_ORDER','RECEIVE_LATENCY_HIGH'} | UNTRUSTED


def capture_profile(settings, limits, products, channels, segment_seconds):
    return {'capture':asdict(settings), 'limits':asdict(limits), 'products':sorted(set(products)),
            'channels':sorted(set(channels)), 'segment_seconds':segment_seconds,
            'reader_max_batches':MAX_READER_BATCHES}


def locations(store, *, create=False):
    root = store.folder('sessions')
    if create:
        root.mkdir(mode=0o700, exist_ok=True)
    return private_root(root)


def safe_id(value):
    if not re.fullmatch('[0-9a-f]{32}', value):
        raise ValueError('invalid capture session id')
    return value


def seal(path, body, *, max_bytes=MANIFEST_MAX_BYTES):
    serialized = canonical(body)
    record = {'sha256':checksum(serialized), 'body':body}
    payload = canonical(record)
    if len(payload) > max_bytes:
        raise ValueError('capture manifest exceeds the size limit')
    if path.exists() or path.is_symlink():
        raise ValueError('capture manifest is immutable')
    atomic_bytes(path,payload)
    return record['sha256']


def verified(path, *, max_bytes=MANIFEST_MAX_BYTES):
    if path.is_symlink() or not path.is_file() or path.stat().st_size > max_bytes:
        raise ValueError('invalid capture manifest')
    value = json.loads(path.read_bytes())
    if value['sha256'] != checksum(canonical(value['body'])):
        raise ValueError('capture manifest hash mismatch')
    return value


class Segments:
    def __init__(self, store, directory, plan, normalizer, budget, observer=None):
        self.store, self.directory, self.plan = store, directory, plan
        self.normalizer, self.budget = normalizer, budget
        self.number = 0
        self.rows = []
        self.sealed = []
        self.committed_frames = 0
        self.verified_market_rows = 0
        self.telemetry = {}
        self.observer = observer

    def record_rule(self, symbol, observation):
        rule = self.store.save_rule(symbol, observation, budget=self.budget)
        self.normalizer.rules[symbol] = rule
        return rule.digest

    def index(self, received):
        elapsed = received - self.plan['start_ms']
        return min(self.plan['segments']-1, max(0, elapsed // self.plan['segment_ms']))

    def __call__(self, frames):
        before = self.committed_frames
        try:
            return self.write_frames(frames)
        except StorageSafetyStop as exc:
            exc.committed_frames = self.committed_frames - before
            raise

    def write_frames(self, frames):
        current = []
        timings = []
        for frame in frames:
            if frame.received_ms >= self.plan['deadline_ms']:
                self.write(current, timings)
                raise StreamFault('CAPTURE_TIMESTAMP_OUTSIDE_SESSION')
            index = self.index(frame.received_ms)
            if index > self.number:
                self.write(current, timings)
                current = []
                while index > self.number:
                    self.rotate()
            if index < self.number:
                raise StreamFault('CAPTURE_CLOCK_REGRESSION_ACROSS_SEGMENT')
            current.append(frame)
        self.write(current, timings)
        return timings

    def write(self, frames, timings):
        if not frames:
            return
        key = self.store.batch(frames, self.normalizer, budget=self.budget, timings=timings)
        receipt = json.loads(read(self.store.folder('receipts'), '.json', key))
        self.rows.append((key, receipt))
        self.verified_market_rows += sum(receipt['statuses'].get(state, 0)
                                         for state in ('VERIFIED', 'AUXILIARY_DEPTH'))
        self.committed_frames += len(frames)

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
        if isinstance(self.budget, Stage2CaptureBudget):
            body['storage'] = self.budget.diagnostic()
        if 'provenance' in self.plan:
            by_channel = Counter()
            for _, receipt in self.rows:
                by_channel.update(receipt.get('market_rows', {}))
            body['market_rows'] = dict(by_channel)
            body['writer_batches'] = len(self.rows)
            metrics = self.telemetry.get(self.number)
            body['ingest'] = dict(metrics) if metrics else {}
        path = self.directory / f"{self.plan['session_id']}.{self.number:04d}.json"
        digest = seal(path,body)
        self.sealed.append({'file':path.name, 'sha256':digest, 'status':status})
        self.number += 1
        self.rows = []
        if self.observer:
            self.observer(body, digest)


def run_capture(store, *, rules, errors, network, seconds, segment_seconds=120, products=PRODUCTS,
                channels=None, max_frames=None, cfg=None, capacity=None, connector=None,
                clock=utc_ms, capture_run=capture, limits=ORDINARY_SESSION, provenance=None, segment_observer=None,
                capture_clock=None, drill=None):
    stage2 = limits is STAGE2_SESSION
    if stage2:
        if (seconds != limits.seconds or segment_seconds != STAGE2_SEGMENT_SECONDS
                or set(products) != STAGE2_PRODUCTS or not channels
                or capacity not in (None, limits.bytes)):
            raise ValueError('stage2 requires its fixed duration, two swaps and explicit historical channels')
    elif limits is ORDINARY_SESSION:
        if channels is None:
            channels = (*PUBLIC_CHANNELS, TRADE)
    else:
        raise ValueError('unsupported capture limits')
    formal = stage2 and set(channels) == FORMAL_CHANNELS
    if formal != (provenance is not None):
        raise ValueError('formal capture requires all seven channels and execution provenance')
    max_frames = limits.frames if max_frames is None else max_frames
    if (not 0 < seconds <= limits.seconds or not 0 < segment_seconds <= 120 or 1000*segment_seconds < 1
            or not products or not set(products) <= PRODUCTS or not channels
            or (not formal and not set(channels) <= {*PUBLIC_CHANNELS, TRADE})
            or not 1 <= max_frames <= limits.frames):
        raise ValueError('invalid bounded session')
    if not set(rules) <= set(products):
        raise ValueError('capture rules outside the product universe')
    directory = locations(store,create=True)
    tag = uuid4().hex
    started = capture_clock.start() if capture_clock is not None else clock()
    width, length = int(segment_seconds*1000), int(seconds*1000)
    if length < 1:
        raise ValueError('session is shorter than a millisecond')
    cfg = cfg or CaptureSettings()
    plan = {'schema':1, 'session_id':tag, 'start_ms':started, 'deadline_ms':started+length,
            'segment_ms':width,'segments':(length+width-1)//width, 'channels':sorted(set(channels)),
            'products':sorted(set(products)), 'rule_receipts':{key: value.digest for key,value in rules.items()},
            'rule_errors':errors,'network':network.diagnostic(),
            'resource':{'queue':cfg.queue_size,'queue_bytes':cfg.queue_bytes,
                        'batch':cfg.batch_size,'max_frames':max_frames}}
    storage_guard = None
    if stage2:
        reserve = {} if capture_clock is None else {'audit_files':CLOCK_REVIEW_FILES,'audit_bytes':CLOCK_REVIEW_BYTES}
        budget = Stage2CaptureBudget(store.root, plan['segments'], **reserve)
        storage_guard = budget.stop_reason
        plan['profile'] = limits.name
        plan['data_classification'] = ['FORMAL_RAW_CAPTURE'] if formal else ['PIPELINE_TEST','WARMUP_DATA']
        if formal:
            plan['provenance'] = provenance
        plan['resource'].update(storage_max_bytes=limits.bytes, free_space_min_bytes=limits.free_bytes,
                                max_files=limits.max_files, max_reader_batches=MAX_READER_BATCHES,
                                seal_reserve_files=budget.seal_files,
                                seal_reserve_bytes=budget.seal_bytes, drain_reserve_bytes=budget.DRAIN_BYTES)
    start_path = directory / (tag+'.start.json')
    bound = formal and 'protocol_binding' in provenance
    if bound:
        if capture_clock is not None:
            plan['clock_guard'] = capture_clock.metadata()
        verify_capture_plan(plan,provenance,capture_profile(cfg,limits,products,channels,segment_seconds))
    ident = seal(start_path,plan)
    if bound and verified(start_path) != {'sha256':ident,'body':plan}:
        raise ValueError('MM03_SESSION_SEAL_MISMATCH')
    signal = directory / (tag+'.stop.json')
    recovery = Recovery()
    if not stage2:
        budget = CaptureBudget(store.root, **({'capacity':capacity} if capacity is not None else {}))
    normalizer = Normalizer(rules, recovery=recovery, independent_trade_channels=formal)
    segments = Segments(store,directory,plan,normalizer,budget,observer=segment_observer)
    timing = {} if capture_clock is None else {'capture_clock':capture_clock,'drill':drill}
    counters = {}
    outcome, reason = 'BLOCKED', 'MISSING_PRODUCT_RULES'
    try:
        if storage_guard is not None and (initial_stop := storage_guard()):
            reason = initial_stop
            counters['storage_stop_reason'] = reason
        elif bound or set(rules) == set(products):
            counters = asyncio.run(capture_run(segments,seconds=seconds,receipt_id=tag,max_frames=max_frames,
                                  recovery=recovery,proxy_mode=network.proxy_mode,products=products,channels=channels,
                                  settings=cfg,should_stop=signal.exists,continuous=True,
                                  clock=clock,utc_deadline_ms=plan['deadline_ms'],
                                  limits=limits,storage_guard=storage_guard,
                                  segment_metrics=segments.telemetry if formal else None,
                                  connector=connector or partial(connect,network=network), **timing))
            if counters.get('storage_stop_reason'):
                outcome = 'PARTIAL' if segments.committed_frames else 'BLOCKED'
                reason = counters['storage_stop_reason']
            elif bound and counters.get('provider_denials'):
                outcome, reason = 'PARTIAL', 'PUBLIC_PROVIDER_DENIAL'
            elif counters.get('user_stopped'):
                outcome, reason = 'STOPPED', 'STOP_REQUESTED'
            elif counters.get('limit_reached'):
                outcome, reason = 'PARTIAL', 'FRAME_LIMIT'
            elif counters.get('admission_drain_timeout'):
                outcome, reason = 'PARTIAL', 'WRITER_ADMISSION_DRAIN_TIMEOUT'
            elif counters.get('feed_failed'):
                outcome, reason = 'PARTIAL', 'STREAM_ATTEMPTS_EXHAUSTED'
            elif bound and not segments.verified_market_rows:
                outcome, reason = 'NO_DATA', 'NO_VALID_PUBLIC_MARKET_ROWS'
            elif counters.get('open_gaps'):
                outcome, reason = 'PARTIAL', 'OPEN_FEED_GAPS'
            elif counters.get('frames',0) == 0:
                outcome, reason = 'BLOCKED', 'NO_PUBLIC_FRAMES'
            else:
                outcome, reason = 'COMPLETE', None
    except KeyboardInterrupt:
        outcome, reason = 'STOPPED', 'KEYBOARD_INTERRUPT'
    except (OSError, ValueError, ExceptionGroup) as exc:
        outcome, reason = 'FAILED', type(exc).__name__
        if isinstance(exc, ExceptionGroup) and exc.subgroup(CaptureWriteFailure):
            has_evidence = segments.rows or any(item['status'] != 'EMPTY' for item in segments.sealed)
            outcome = 'PARTIAL' if has_evidence else 'BLOCKED'
            reason = 'DURABLE_WRITER_FAILURE'
    if capture_clock is not None:
        closed = counters.get('admission_closed_clock')
        reading = Reading(**closed) if closed is not None else capture_clock.sample()
        finished = capture_clock.utc_ms(reading)
        report = capture_clock.report(reading)
        counters['clock_integrity'] = report
        counters['elapsed_monotonic_seconds'] = report['monotonic_seconds']
        if capture_clock.safety_stop or (outcome == 'COMPLETE' and report['monotonic_seconds'] < seconds):
            outcome, reason = 'PARTIAL', 'MONOTONIC_CAPTURE_INTERRUPTED'
        elif outcome == 'COMPLETE' and not report['clock_integrity_pass']:
            outcome, reason = 'PARTIAL', 'CLOCK_UNTRUSTED'
    else:
        finished = clock()
    if bound and outcome == 'PARTIAL' and not segments.verified_market_rows:
        outcome = 'NO_DATA'
    while segments.number < plan['segments']:
        truncated = (outcome in {'BLOCKED','FAILED','STOPPED'}
                     or reason == 'MONOTONIC_CAPTURE_INTERRUPTED'
                     or bool(counters.get('storage_stop_reason') or counters.get('provider_denials')))
        segments.rotate(final_ms=finished, interrupted=truncated
                        and plan['start_ms'] + (segments.number+1)*width > finished)
    if outcome == 'COMPLETE' and any(row['status'] != 'COMPLETE' for row in segments.sealed):
        segments_by_status = {item['status'] for item in segments.sealed}
        specific = 'EMPTY_SEGMENT' if 'EMPTY' in segments_by_status else 'SEGMENT_RECORDED_GAP'
        outcome, reason = 'PARTIAL', specific if capture_clock is not None else 'SEGMENT_GAP_OR_EMPTY'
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
