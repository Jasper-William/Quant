"""Content-addressed Bronze/Silver batches with a manifest as commit marker."""
from base64 import b64decode, b64encode
from collections import Counter
import gzip
from hashlib import sha256
from io import BytesIO
import json
import os
from pathlib import Path
from secrets import token_hex
import shutil
from time import perf_counter
from types import SimpleNamespace

import polars as pl

from ...core import atomic_bytes, lock
from ..forward.ledger import private_root
from .capture_policy import (MANIFEST_MAX_BYTES, MAX_READER_BATCHES, ORDINARY_SESSION,
                             STAGE2_SESSION, StorageSafetyStop)
from .events import Rule
from .feed import AUXILIARY_DEPTH, AUX_DEPTH, Frame, utc_ms

SCHEMA = 'ALETHEIA_MICROSTRUCTURE_1'
CAPTURE_BATCH_FILES = 3  # Bronze, Silver, and the receipt that commits both.
RECEIPT_MAX_BYTES = 4096
MAX_STORE_BYTES = ORDINARY_SESSION.bytes
MIN_FREE = ORDINARY_SESSION.free_bytes
FOLDERS = ('bronze', 'silver', 'receipts', 'rules', 'gold', 'registrations', 'samples', 'metadata')
SILVER = {'kind': pl.String, 'symbol': pl.String, 'channel': pl.String, 'status': pl.String,
          'event_ms': pl.Int64, 'received_ms': pl.Int64, 'ordinal': pl.Int64,
          'session': pl.String, 'source': pl.String, 'origin': pl.String, 'raw_sha': pl.String,
          'rule_sha': pl.String, 'payload': pl.String, 'timing': pl.String}


def silver_rows(raw):
    for row in pl.read_parquet(BytesIO(raw)).iter_rows(named=True):
        payload = json.loads(row['payload'])
        if row.get('timing') is not None:
            row['timing'] = json.loads(row['timing'])
        if row['kind'] == 'book' and row['channel'] in AUX_DEPTH and row['status'] == 'DEGRADED_DEPTH':
            row['status'] = AUXILIARY_DEPTH
            payload.update(current_book_state=AUXILIARY_DEPTH, executable=False)
        yield {key: value for key, value in row.items() if value is not None} | {'payload': payload}


def canonical(value):
    return json.dumps(value, sort_keys=True, separators=(',', ':'), allow_nan=False).encode()


def checksum(raw):
    return sha256(raw).hexdigest()


def put(directory, extension, payload):
    key = checksum(payload)
    name = directory / (key + extension)
    if name.exists():
        read(directory, extension, key)
        return key
    temporary = directory / (token_hex(12) + '.pending')
    atomic_bytes(temporary, payload)
    try:
        try:
            os.link(temporary, name)
        except FileExistsError:
            read(directory, extension, key)
        fd = os.open(directory, os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
    finally:
        temporary.unlink()
    return key


def read(directory, extension, key):
    if not isinstance(key, str) or len(key) != 64 or set(key) - set('0123456789abcdef'):
        raise ValueError('invalid evidence digest')
    path = directory / (key + extension)
    if path.is_symlink() or not path.is_file() or path.stat().st_size > 256 * 1024**2:
        raise ValueError('missing or unsafe evidence file')
    raw = path.read_bytes()
    if checksum(raw) != key:
        raise ValueError('evidence hash mismatch')
    return raw


def storage_usage(root):
    count = total = 0
    for name in (*FOLDERS, 'paper', 'sessions'):
        folder = root / name
        if not folder.exists():
            continue
        if folder.is_symlink():
            raise ValueError('unsafe storage folder')
        for path in folder.iterdir():
            if path.is_symlink() or not path.is_file():
                raise ValueError('unsafe storage entry')
            total += path.stat().st_size
            count += 1
            if count >= ORDINARY_SESSION.max_files or total >= MAX_STORE_BYTES:
                raise ValueError('capture storage budget exhausted')
    if shutil.disk_usage(root).free < MIN_FREE:
        raise ValueError('insufficient disk space')
    return total, count


def byte_budget(root):
    return storage_usage(root)[0]


class CaptureBudget:
    def __init__(self, root, *, capacity=MAX_STORE_BYTES):
        if type(capacity) is not int or not 64 * 1024**2 <= capacity <= MAX_STORE_BYTES:
            raise ValueError('invalid capture storage budget')
        self.root = root
        self.limit = capacity
        self.bytes, self.files = storage_usage(root)

    def reserve(self, bytes_needed):
        # Preflight this immutable batch; counting an already present object is conservative.
        if (self.bytes + bytes_needed > self.limit or self.files + CAPTURE_BATCH_FILES >= ORDINARY_SESSION.max_files
                or shutil.disk_usage(self.root).free - bytes_needed < MIN_FREE):
            raise ValueError('capture storage budget exhausted')
        self.bytes += bytes_needed
        self.files += CAPTURE_BATCH_FILES


class Stage2CaptureBudget:
    """Count market writes and reserve independent space for draining and sealing."""
    DRAIN_BYTES = 128 * 1024**2

    def __init__(self, root, segments, *, audit_files=0, audit_bytes=0):
        self.root = root
        self.seal_files = segments + 3 + audit_files  # Start, end, stop signal and reserved review artifacts.
        self.seal_bytes = (segments+3)*MANIFEST_MAX_BYTES + audit_bytes
        self.bytes = 0
        self.files = 0
        self.batches = 0
        self.inventory_error = None
        try:
            self._count_initial_files()
        except OSError:
            self.inventory_error = 'STAGE2_FILE_STATUS_UNAVAILABLE'

    def _count_initial_files(self):
        root = self.root
        for folder in root.iterdir():
            if folder.is_symlink() or (folder.name not in (*FOLDERS, 'sessions', 'schema')):
                raise ValueError('stage2 requires a dedicated evidence root')
            entries = (folder,) if folder.name == 'schema' else folder.iterdir()
            for entry in entries:
                is_rule = (folder.name == 'rules' and entry.suffix == '.json'
                           and len(entry.stem) == 64 and not set(entry.stem) - set('0123456789abcdef'))
                is_lock = folder.name == 'metadata' and entry.name == 'writer.lock'
                if folder.name != 'schema' and not (is_rule or is_lock):
                    raise ValueError('stage2 requires a fresh evidence root')
                if entry.is_symlink() or not entry.is_file():
                    raise ValueError('unsafe stage2 storage entry')
                self.files += 1
                self.bytes += entry.stat().st_size

    def free_bytes(self):
        try:
            return shutil.disk_usage(self.root).free
        except OSError:
            return None

    def check(self, pending_bytes=0):
        if self.inventory_error:
            return self.inventory_error
        if self.bytes + self.seal_bytes + pending_bytes >= STAGE2_SESSION.bytes:
            return 'STAGE2_DIRECTORY_LIMIT'
        free = self.free_bytes()
        if free is None:
            return 'STAGE2_DISK_STATUS_UNAVAILABLE'
        if free - self.seal_bytes - pending_bytes < STAGE2_SESSION.free_bytes:
            return 'STAGE2_DISK_FREE_FLOOR'
        if self.files + self.seal_files + CAPTURE_BATCH_FILES >= STAGE2_SESSION.max_files:
            return 'STAGE2_FILE_LIMIT'
        if self.batches >= MAX_READER_BATCHES:
            return 'STAGE2_READER_BATCH_LIMIT'
        return None

    def stop_reason(self):
        return self.check(self.DRAIN_BYTES)

    def reserve(self, bytes_needed):
        reason = self.check(bytes_needed)
        if reason:
            raise StorageSafetyStop(reason)
        self.bytes += bytes_needed
        self.files += CAPTURE_BATCH_FILES
        self.batches += 1

    def reserve_rule(self, bytes_needed):
        reason = self.check(bytes_needed)
        if reason:
            raise StorageSafetyStop(reason)
        self.bytes += bytes_needed
        self.files += 1

    def diagnostic(self):
        free = self.free_bytes()
        warnings = []
        if self.files + self.seal_files >= STAGE2_SESSION.max_files * 4 // 5:
            warnings.append('STAGE2_FILE_LIMIT_APPROACHING')
        if self.bytes + self.seal_bytes + self.DRAIN_BYTES >= STAGE2_SESSION.bytes * 4 // 5:
            warnings.append('STAGE2_DIRECTORY_LIMIT_APPROACHING')
        if free is not None and free - self.seal_bytes - self.DRAIN_BYTES <= STAGE2_SESSION.free_bytes * 6 // 5:
            warnings.append('STAGE2_DISK_FREE_FLOOR_APPROACHING')
        if self.batches >= MAX_READER_BATCHES * 4 // 5:
            warnings.append('STAGE2_READER_BATCH_LIMIT_APPROACHING')
        return {'reserved_file_count': self.files + self.seal_files, 'reserved_market_bytes': self.bytes,
                'reserved_seal_bytes': self.seal_bytes, 'writer_batches': self.batches, 'disk_free_bytes': free,
                'inventory_error': self.inventory_error, 'warnings': warnings}


class Store:
    def __init__(self, root, *, create=False, clock=utc_ms):
        path = Path(root).absolute()
        marker = path / 'schema'
        if create:
            if path.exists() and not marker.is_file():
                raise ValueError('choose a new dedicated V5.1 evidence directory')
            private_root(path, create=True)
            if not marker.exists():
                atomic_bytes(marker, SCHEMA.encode())
        self.root = private_root(path)
        if marker.is_symlink() or not marker.is_file() or marker.read_text() != SCHEMA:
            raise ValueError('not a V5.1 evidence directory')
        for name in FOLDERS:
            if create:
                self.folder(name).mkdir(mode=0o700, exist_ok=True)
            private_root(self.folder(name))
        self.clock = clock

    def folder(self, name):
        return self.root / name

    def writer(self):
        return lock(SimpleNamespace(storage=self.root))

    def save_rule(self, symbol, observation, *, budget=None):
        if len(observation.rows) != 1 or checksum(observation.payload) != observation.digest:
            raise ValueError('rule response is ambiguous or corrupt')
        item = {'symbol': symbol, 'source': observation.source, 'raw_sha': observation.digest,
                'received_ms': int(observation.received.timestamp() * 1000),
                'body': b64encode(observation.payload).decode()}
        raw = canonical(item)
        rule = Rule.from_row(symbol, observation.rows[0], receipt_ms=item['received_ms'],
                             digest=checksum(raw))
        if budget is not None:
            budget.reserve_rule(len(raw))
        put(self.folder('rules'), '.json', raw)
        return rule

    def rule(self, key):
        item = json.loads(read(self.folder('rules'), '.json', key))
        body = b64decode(item['body'], validate=True)
        if checksum(body) != item['raw_sha']:
            raise ValueError('rule raw hash mismatch')
        return Rule.from_row(item['symbol'], json.loads(body)['data'][0],
                             receipt_ms=item['received_ms'], digest=key)

    def batch(self, frames, normalizer, *, budget=None, timings=None):
        if not 1 <= len(frames) <= 64:
            raise ValueError('invalid capture batch size')
        budget = budget or CaptureBudget(self.root)
        bronze = []
        silver = []
        for frame in frames:
            digest = checksum(frame.raw)
            bronze.append(canonical({'source': frame.source, 'session': frame.session,
                                     'origin': frame.origin, 'received_ms': frame.received_ms, 'ordinal': frame.ordinal,
                                     'raw_sha': digest, 'body': b64encode(frame.raw).decode()}
                                    | ({'timing':frame.timing} if frame.timing is not None else {})))
            try:
                silver.extend(normalizer.parse(frame))
            except (ValueError, KeyError, TypeError, IndexError, AttributeError, ArithmeticError):
                silver.append({'origin': frame.origin, 'source': frame.source, 'session': frame.session,
                               'received_ms': frame.received_ms, 'event_ms': frame.received_ms,
                               'kind': 'session', 'status': 'INVALID_FRAME', 'raw_sha': digest, 'ordinal': frame.ordinal,
                               'payload': {}, 'timing':frame.timing})
                normalizer.invalidate(frame.session)
        serialization_started = perf_counter()
        raw = gzip.compress(b'\n'.join(bronze) + b'\n', compresslevel=3, mtime=0)
        values = [event | {'payload':canonical(event['payload']).decode(),
                           'timing':canonical(event['timing']).decode() if event.get('timing') is not None else None}
                  for event in silver]
        buffer = BytesIO()
        pl.DataFrame(values, schema=SILVER).write_parquet(buffer)
        normalized = buffer.getvalue()
        market_rows = Counter()
        if normalizer.independent_trade_channels:
            market_rows.update(f"{event['symbol']}/{event['channel']}" for event in silver
                               if event['kind'] in {'trade', 'book', 'public_metric'})
        budget.reserve(len(raw) + len(normalized) + RECEIPT_MAX_BYTES)
        write_started = perf_counter()
        bronze_id = put(self.folder('bronze'), '.jsonl.gz', raw)
        silver_id = put(self.folder('silver'), '.parquet', normalized)
        receipt = {'schema': SCHEMA, 'bronze': bronze_id, 'silver': silver_id,
                   'available_ms': max(self.clock(), max(frame.received_ms for frame in frames),
                                       max((row['event_ms'] for row in silver if row['status']=='VERIFIED'),default=0)),
                   'first_received_ms': min(frame.received_ms for frame in frames),
                   'last_received_ms': max(frame.received_ms for frame in frames),
                   'frames': len(frames), 'bytes': len(raw) + len(normalized),
                   'connection_ids': sorted({frame.session for frame in frames}),
                   'rows': len(values), 'statuses': dict(Counter(event['status'] for event in silver))}
        if market_rows:
            receipt['market_rows'] = dict(market_rows)
        payload = canonical(receipt)
        if len(payload) > RECEIPT_MAX_BYTES:
            raise ValueError('capture receipt exceeds its reserved bytes')
        key = put(self.folder('receipts'), '.json', payload)
        if timings is not None:
            timings.append((write_started - serialization_started, perf_counter() - write_started))
        if normalizer.recovery is not None:
            normalizer.recovery.observe(silver, max(self.clock(), receipt['available_ms']), key)
        return key

    def receipts(self):
        rows = []
        for path in self.folder('receipts').glob('*.json'):
            if len(rows) >= MAX_READER_BATCHES:
                raise ValueError('too many evidence batches')
            rows.append((path.stem, json.loads(read(self.folder('receipts'), '.json', path.stem))))
        return sorted(rows, key=lambda item: (item[1]['first_received_ms'], item[1]['available_ms'], item[0]))

    def events(self, *, start_ms=None, end_ms=None, kinds=None):
        for receipt_id, item in self.receipts():
            if start_ms is not None and item['available_ms'] < start_ms:
                continue
            if end_ms is not None and item['first_received_ms'] > end_ms:
                continue
            raw = read(self.folder('silver'), '.parquet', item['silver'])
            for order, value in enumerate(silver_rows(raw)):
                if kinds is not None and value['kind'] not in kinds:
                    continue
                yield value | {'available_ms': item['available_ms'],
                                           'receipt': receipt_id, 'batch_order': order}

    def verify(self, *, frame_counts=False):
        verified = 0
        committed = {'bronze': set(), 'silver': set()}
        rules = {}
        frames = Counter()
        for _, item in self.receipts():
            bronze = read(self.folder('bronze'), '.jsonl.gz', item['bronze'])
            hashes = set()
            raw_timing = {}
            timestamps = {}
            for line in gzip.decompress(bronze).splitlines():
                record = json.loads(line)
                frame = Frame(record['source'], record['session'], record['received_ms'],
                              b64decode(record['body'], validate=True), record['origin'])
                if checksum(frame.raw) != record['raw_sha']:
                    raise ValueError('raw frame hash mismatch')
                hashes.add(record['raw_sha'])
                if 'timing' in record:
                    frame_id = (frame.session,record['ordinal'],record['raw_sha'])
                    timing = record['timing']
                    if timing['anchored_utc_ms'] != frame.received_ms:
                        raise ValueError('inconsistent anchored Bronze timestamp')
                    raw_timing[frame_id] = timing
                    try:
                        message = json.loads(frame.raw)
                        timestamps[frame_id] = [row.get('ts') for row in message.get('data',()) if isinstance(row,dict)]
                    except (ValueError, AttributeError, TypeError):
                        timestamps[frame_id] = []
                if frame_counts:
                    try:
                        raw = json.loads(frame.raw)
                        metric = 'controls' if 'capture_status' in raw else 'public_frames'
                    except (ValueError, TypeError):
                        metric = 'public_frames'
                    frames[metric] += 1
            silver = read(self.folder('silver'), '.parquet', item['silver'])
            values = list(silver_rows(silver))
            if len(values) != item['rows']:
                raise ValueError('Silver batch count mismatch')
            for event in values:
                if event['raw_sha'] not in hashes or event['received_ms'] > item['available_ms']:
                    raise ValueError('event references unavailable raw evidence')
                if raw_timing:
                    key = (event['session'],event['ordinal'],event['raw_sha'])
                    received = raw_timing.get(key)
                    timing = event.get('timing') or {}
                    if (received is None or timing.get('anchored_utc_ms') != event['received_ms']
                            or any(timing.get(k) != v for k,v in received.items())
                            or ('exchange_event_time_raw' in timing and
                                timing['exchange_event_time_raw'] not in timestamps[key])):
                        raise ValueError('event references inconsistent clock evidence')
                if event.get('rule_sha') and event['rule_sha'] not in rules:
                    rules[event['rule_sha']] = self.rule(event['rule_sha'])
                rule = rules.get(event.get('rule_sha'))
                if rule and (rule.symbol != event.get('symbol') or rule.receipt_ms > event['received_ms']):
                    raise ValueError('invalid event rule reference')
            for stage in committed:
                committed[stage].add(item[stage])
            verified += 1
        orphans = {stage: sum(p.name.split('.', 1)[0] not in known for p in self.folder(stage).iterdir())
                   for stage, known in committed.items()}
        result = {'batches': verified, 'orphan_files': orphans}
        return result | {'frame_counts':dict(frames)} if frame_counts else result
