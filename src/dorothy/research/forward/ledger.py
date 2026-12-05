"""Append-only, isolated SQLite evidence and independently checkable checkpoints."""
from contextlib import contextmanager
from datetime import datetime, timezone
from hashlib import sha256
import json
import os
from pathlib import Path
import sqlite3
import re
import stat

from ..point_in_time import utc
from ..v4_5.data import serialized

GENESIS = '0' * 64
VERSION = 1


def digest(value):
    return sha256(serialized(value)).hexdigest()


def stamp(when):
    return utc(when).isoformat(timespec='microseconds')


def dt(value):
    return utc(datetime.fromisoformat(value))


def now():
    return datetime.now(timezone.utc)


def private_root(root, *, create=False):
    path = Path(root).absolute()
    if path.resolve() != path:
        raise ValueError('symlinks are not allowed in the evidence root')
    if create:
        path.mkdir(mode=0o700, parents=False, exist_ok=True)
    info = path.stat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise ValueError('evidence root must be owned by the current user with mode 0700')
    return path


class EvidenceError(ValueError):
    pass


class Ledger:
    def __init__(self, root, *, create=False):
        self.root = private_root(root, create=create)
        self.path = self.root / 'evidence.sqlite3'
        if create:
            fd = os.open(self.path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            os.close(fd)
            with self.connection(write=True) as db:
                db.execute('CREATE TABLE events (seq INTEGER PRIMARY KEY, event_key TEXT UNIQUE NOT NULL, '
                           'body TEXT NOT NULL, hash TEXT NOT NULL)')
        props = self.path.lstat()
        if (not stat.S_ISREG(props.st_mode) or props.st_uid != os.getuid()
                or props.st_mode & 0o077 or props.st_nlink != 1):
            raise ValueError('invalid evidence database file ownership or permissions')

    @contextmanager
    def connection(self, *, write=False):
        db = sqlite3.connect(self.path.as_uri() + ('?mode=rw' if write else '?mode=ro'), uri=True,
                             isolation_level=None, timeout=2)
        try:
            db.execute('PRAGMA trusted_schema=OFF')
            if write:
                db.execute('PRAGMA synchronous=FULL')
            yield db
        finally:
            db.close()

    @staticmethod
    def read(db):
        head = GENESIS
        rows = []
        for seq, key, body, actual in db.execute('SELECT seq,event_key,body,hash FROM events ORDER BY seq'):
            row = json.loads(body)
            previous = rows[-1] if rows else None
            if (seq != len(rows)+1 or row.get('seq') != seq or row.get('key') != key
                    or row.get('prev_hash') != head or digest(row) != actual
                    or serialized(row).decode() != body or row.get('schema_version') != VERSION):
                raise EvidenceError('hash chain or sequence mismatch')
            if dt(row['event_time']) > dt(row['recorded_at']):
                raise EvidenceError('event observed before it occurred')
            if previous and (row['recorded_at'] < previous['recorded_at']
                             or any(row[k] != previous[k] for k in ('registration_id','code_sha','config_hash'))):
                raise EvidenceError('registration context or recording clock changed')
            rows.append(row | {'event_hash': actual})
            head = actual
        return rows

    def verified(self, anchor=None):
        with self.connection() as db:
            db.execute('BEGIN')
            if db.execute('PRAGMA quick_check').fetchone() != ('ok',):
                raise EvidenceError('SQLite integrity check failed')
            rows = self.read(db)
            self.raw_paths(rows)
            if anchor:
                verify_anchor(rows, anchor)
            return rows

    @contextmanager
    def transaction(self, *, recorded_at, context=None):
        with self.connection(write=True) as db:
            db.execute('BEGIN IMMEDIATE')
            try:
                rows = self.read(db)
                tx = Transaction(db, rows, stamp(recorded_at), context)
                yield tx
                db.execute('COMMIT')
            except BaseException:
                db.execute('ROLLBACK')
                raise

    def raw_paths(self, rows):
        if not rows or rows[0]['payload']['mode']!='FORWARD':
            return []
        hashes = {r['data_hash'] for r in rows if r['data_hash'] is not None}
        if not hashes:
            return []
        directory = private_root(self.root/'raw')
        paths = []
        for expected in sorted(hashes):
            if re.fullmatch(r'[0-9a-f]{64}',expected) is None:
                raise EvidenceError('invalid raw evidence identity')
            path = directory/expected
            info = path.lstat()
            if (not stat.S_ISREG(info.st_mode) or info.st_uid!=os.getuid() or info.st_mode&0o077
                    or info.st_size>180_000 or sha256(path.read_bytes()).hexdigest()!=expected):
                raise EvidenceError('raw evidence digest or protection mismatch')
            paths.append(path)
        return paths

    def backup(self, target):
        other = private_root(target, create=True)
        path = other / self.path.name
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        os.close(fd)
        with self.connection() as source:
            source.execute('BEGIN')
            rows = self.read(source)
            dest = sqlite3.connect(path)
            try:
                source.backup(dest)
            finally:
                dest.close()
        raw_paths = self.raw_paths(rows)
        if raw_paths:
            raw = private_root(other/'raw',create=True)
            for source in raw_paths:
                exclusive_bytes(raw/source.name,source.read_bytes())
        receipt = checkpoint(rows)
        Ledger(other).verified(receipt)
        exclusive_json(other/'checkpoint.json', receipt)
        return receipt


class Transaction:
    def __init__(self, db, rows, recorded_at, context):
        self.db, self.rows, self.recorded_at = db, rows, recorded_at
        self.context = ({key: rows[0][key] for key in ('registration_id','code_sha','config_hash')}
                        if rows else context)
        if self.context is None or context is not None and context != self.context:
            raise EvidenceError('wrong registration context')
        if rows and recorded_at < rows[-1]['recorded_at']:
            raise EvidenceError('recording clock moved backwards')
        self.keys = {row['key']:row for row in rows}

    def add(self, key, kind, when, payload, *, account=None, strategy=None, data_hash=None, reason=None):
        fields = {'kind':kind,'event_time':stamp(when),'account_id':account,'strategy_id':strategy,
                  'data_hash':data_hash,'reason_code':reason,'payload':json.loads(serialized(payload))}
        if fields['event_time'] > self.recorded_at:
            raise EvidenceError('future event')
        old = self.keys.get(key)
        if old:
            if any(old[k] != value for k,value in fields.items()):
                raise EvidenceError('idempotency key reused with different evidence')
            return old
        seq = len(self.rows)+1
        row = fields | self.context | {'schema_version':VERSION,'seq':seq,'key':key,
               'event_id':digest([self.context['registration_id'],key]),'recorded_at':self.recorded_at,
               'actor':'forward-engine','prev_hash':self.rows[-1]['event_hash'] if self.rows else GENESIS}
        actual = digest(row)
        self.db.execute('INSERT INTO events VALUES (?,?,?,?)',(seq,key,serialized(row).decode(),actual))
        result = row | {'event_hash':actual}
        self.rows.append(result)
        self.keys[key] = result
        return result


def checkpoint(rows):
    if not rows:
        raise EvidenceError('empty evidence log')
    return {'schema_version':VERSION,'registration_id':rows[0]['registration_id'],'first_event':1,
            'last_event':len(rows),'head_hash':rows[-1]['event_hash'],
            'through_recorded_at':rows[-1]['recorded_at'],'generated_at':stamp(now()),
            'anchor_status':'LOCAL_HASH_CHAIN_ONLY'}


def verify_anchor(rows, anchor):
    index = anchor['last_event']
    if (not rows or type(index) is not int or not 1 <= index <= len(rows)
            or anchor['registration_id'] != rows[0]['registration_id']
            or rows[index-1]['event_hash'] != anchor['head_hash']):
        raise EvidenceError('checkpoint mismatch or evidence truncated')


def exclusive_json(path, value):
    exclusive_bytes(path,serialized(value))


def exclusive_bytes(path, payload):
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, 'wb') as handle:
        handle.write(payload)
        handle.flush()
        os.fsync(handle.fileno())
