import json
import os
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone
from decimal import Decimal

from .book import Rejected
from .models import Identifier, utc
from .policy import EVENT_VERSION
from .session import Engine, State


def json_default(value):
    if isinstance(value, Decimal):
        return str(value)
    if isinstance(value, datetime):
        return utc(value).isoformat()
    if hasattr(value, 'model_dump'):
        return value.model_dump(mode='json')
    raise TypeError('unsupported ledger value')


def canonical(value):
    return json.dumps(value, default=json_default, sort_keys=True, separators=(',', ':'), allow_nan=False)


def ledger_path(settings):
    path = settings.home / '.runtime' / 'micro-quant' / 'ledger.sqlite3'
    if path != path.resolve():
        raise ValueError('paper ledger path must not contain symlinks')
    if any(path.is_relative_to(root.resolve()) for root in (settings.storage, settings.backups)):
        raise ValueError('paper database must be separate from market storage and backups')
    return path


def restore_event(state, row):
    action = row['action']
    return Engine(state, datetime.fromisoformat(row['utc']), hardened=action.startswith(EVENT_VERSION)).apply(
        row['id'], action.removeprefix(EVENT_VERSION), json.loads(row['payload']))


class Ledger:
    VERSION = 2

    def __init__(self, path):
        self.path = path

    @contextmanager
    def connect(self, *, write=False, migration=False):
        if not write and not self.path.exists():
            yield None
            return
        if write:
            self.path.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
            descriptor = os.open(self.path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
            os.close(descriptor)
            target = self.path
        else:
            target = self.path.as_uri() + '?mode=ro'
        db = sqlite3.connect(target, timeout=10, isolation_level=None, uri=not write)
        try:
            db.row_factory = sqlite3.Row
            db.execute('BEGIN IMMEDIATE' if write else 'BEGIN')
            version = db.execute('PRAGMA user_version').fetchone()[0]
            if write and version == 0:
                db.execute('''CREATE TABLE events (
                    seq INTEGER PRIMARY KEY, id TEXT NOT NULL UNIQUE, utc TEXT NOT NULL, action TEXT NOT NULL,
                    payload TEXT NOT NULL, flows TEXT NOT NULL, session TEXT, projection TEXT NOT NULL
                )''')
                db.execute('CREATE INDEX events_session ON events(session, seq)')
                db.execute(f'PRAGMA user_version={self.VERSION}')
            elif version != self.VERSION and not (migration and version == 1):
                raise ValueError('unsupported paper ledger schema')
            yield db
            db.commit()
        except BaseException:
            db.rollback()
            raise
        finally:
            db.close()

    @staticmethod
    def projection(db, session=None):
        if db is None:
            return State()
        if session:
            row = db.execute('SELECT projection FROM events WHERE session=? ORDER BY seq DESC LIMIT 1',
                             (session,)).fetchone()
        else:
            row = db.execute('SELECT projection FROM events ORDER BY seq DESC LIMIT 1').fetchone()
        return State.model_validate_json(row['projection']) if row else State()

    def read(self, session=None):
        with self.connect() as db:
            return self.projection(db, session)

    def command(self, ident: str, action: str, payload: dict, *, at=None):
        from pydantic import TypeAdapter
        TypeAdapter(Identifier).validate_python(ident)
        body = canonical(payload)
        if len(body.encode()) > 65536:
            raise ValueError('paper event exceeds maximum size')
        with self.connect(write=True) as db:
            old = db.execute('SELECT action, payload, utc, projection, flows FROM events WHERE id=?', (ident,)).fetchone()
            if old:
                if (old['action'].removeprefix(EVENT_VERSION) != action or old['payload'] != body
                        or (at is not None and utc(at).isoformat() != old['utc'])):
                    raise Rejected('IDEMPOTENCY_CONFLICT')
                return State.model_validate_json(old['projection']), json.loads(old['flows']), True
            # Compute wall time under the writer lock so concurrent calls are sequenced.
            stamp = utc(at) if at is not None else datetime.now(timezone.utc)
            engine = Engine(self.projection(db), stamp)
            state, flows = engine.apply(ident, action, json.loads(body))
            db.execute('INSERT INTO events(id,utc,action,payload,flows,session,projection) VALUES(?,?,?,?,?,?,?)',
                       (ident, stamp.isoformat(), EVENT_VERSION + action, body, canonical(flows),
                        state.session.id if state.session else None, canonical(state)))
            return state, flows, False

    def event(self, ident):
        with self.connect() as db:
            if db is None:
                return None
            row = db.execute('SELECT action, payload, flows FROM events WHERE id=?', (ident,)).fetchone()
            if row:
                return {'action': row['action'].removeprefix(EVENT_VERSION), 'payload': json.loads(row['payload']), 'flows': json.loads(row['flows'])}
            return None

    def events(self, session=None, *, limit=50, before=None):
        if type(limit) is not int or not 1 <= limit <= 500:
            raise ValueError('invalid event limit')
        with self.connect() as db:
            if db is None:
                return []
            rows = db.execute('''SELECT seq,id,utc,action,session,flows FROM events
                WHERE (? IS NULL OR session=?) AND (? IS NULL OR seq<?)
                ORDER BY seq DESC LIMIT ?''', (session, session, before, before, limit))
            return [dict(row) | {'action': row['action'].removeprefix(EVENT_VERSION), 'flows': json.loads(row['flows'])} for row in rows]

    def sessions(self, limit=50):
        if type(limit) is not int or not 1 <= limit <= 500:
            raise ValueError('invalid session limit')
        with self.connect() as db:
            if db is None:
                return []
            return [State.model_validate_json(row['projection']) for row in db.execute('''
                SELECT projection FROM events WHERE seq IN (
                    SELECT max(seq) FROM events WHERE session IS NOT NULL GROUP BY session
                    ORDER BY max(seq) DESC LIMIT ?
                ) ORDER BY seq DESC
            ''', (limit,))]

    def timeline(self, session, *, limit=200):
        if type(limit) is not int or not 2 <= limit <= 500:
            raise ValueError('invalid timeline limit')
        with self.connect() as db:
            if db is None:
                return []
            count = db.execute('SELECT count(*) FROM events WHERE session=?', (session,)).fetchone()[0]
            stride = max(1, (count + limit - 3) // (limit - 1))
            rows = db.execute("""
                SELECT utc, projection FROM (
                    SELECT utc, projection, row_number() OVER (ORDER BY seq) AS row
                    FROM events WHERE session=?
                ) WHERE row = 1 OR row = ? OR (row - 1) % ? = 0
                ORDER BY row
            """, (session, count, stride))
            points = []
            for row in rows:
                state = State.model_validate_json(row['projection'])
                metrics = state.account.metrics(state.quotes)
                equity = metrics['equity']
                drawdown = max(Decimal(0), (state.session.peak-equity)/state.session.peak)
                points.append({'at': row['utc'], 'equity': equity, 'drawdown': drawdown, 'gross': metrics['gross']})
            return points

    def migrate(self, *, apply=False):
        if not self.path.is_file():
            return {'status': 'NO_DATA', 'events': 0}
        with self.connect(write=apply, migration=True) as db:
            version = db.execute('PRAGMA user_version').fetchone()[0]
            if version == self.VERSION:
                return {'status': 'CURRENT', 'ledger_schema': version}
            state, count = State(), 0
            for row in db.execute('SELECT * FROM events ORDER BY seq'):
                state, flows = restore_event(state, row)
                if canonical(flows) != row['flows']:
                    raise ValueError(f'migration would change historical flows at sequence {row["seq"]}')
                upgraded = json.loads(canonical(state))
                baseline = json.loads(row['projection'])
                if upgraded['session'] is not None:
                    for key in ('opening_realized', 'opening_slippage', 'opening_liquidation_loss',
                                'reductions', 'reduce_after'):
                        upgraded['session'].pop(key)
                if upgraded != baseline:
                    raise ValueError(f'migration would change historical balances at sequence {row["seq"]}')
                if apply:
                    db.execute('UPDATE events SET projection=? WHERE seq=?', (canonical(state), row['seq']))
                count += 1
            if apply:
                db.execute(f'PRAGMA user_version={self.VERSION}')
            return {'status': 'MIGRATED' if apply else 'DRY_RUN_PASS', 'events': count,
                    'from_schema': version, 'to_schema': self.VERSION}

    def validate(self):
        with self.connect() as db:
            if db is None:
                return {'status': 'NO_DATA', 'events': 0}
            if db.execute('PRAGMA quick_check').fetchone()[0] != 'ok':
                raise ValueError('paper SQLite integrity check failed')
            state, count, cash = State(), 0, Decimal(0)
            for row in db.execute('SELECT * FROM events ORDER BY seq'):
                state, flows = restore_event(state, row)
                if canonical(state) != row['projection'] or canonical(flows) != row['flows']:
                    raise ValueError(f'paper event projection mismatch at sequence {row["seq"]}')
                for flow in flows:
                    if flow['type'] == 'ACCOUNT_OPEN':
                        cash = flow['cash']
                    cash += flow.get('cash_delta', Decimal(0))
                if state.account is not None and state.account.cash != cash:
                    raise ValueError(f'paper cash reconciliation failed at sequence {row["seq"]}')
                count += 1
            return {'status': 'PASS', 'events': count, 'ledger_schema': self.VERSION, 'ending_cash': cash}
