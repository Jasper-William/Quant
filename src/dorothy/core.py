from __future__ import annotations
import contextlib
import fcntl
import hashlib
import json
import logging
from logging.handlers import RotatingFileHandler
import os
from pathlib import Path
import secrets
import sqlite3
import time
import tomllib
from datetime import datetime, timezone

UTC = timezone.utc

def now():
    return datetime.now(UTC).isoformat()

def digest(data: bytes):
    return hashlib.sha256(data).hexdigest()

class Settings:
    def __init__(self, home=None, *, load_secrets=True):
        self.home = Path(home or os.environ.get('DOROTHY_HOME', Path(__file__).resolve().parents[2])).resolve()
        self.config = {}
        self.config_by_file = {}
        origins = {}
        for name in ('system', 'storage', 'data_sources', 'scheduler'):
            with (self.home / 'config' / f'{name}.toml').open('rb') as f:
                sections = tomllib.load(f)
            self.config_by_file[name] = sections
            for key, section in sections.items():
                if key in origins:
                    raise ValueError(f'配置段 [{key}] 同时出现在 {origins[key]}.toml 和 {name}.toml')
                if not isinstance(section, dict):
                    raise ValueError(f'{name}.toml 的 [{key}] 必须是配置表')
                self.config[key] = section
                origins[key] = name
        for section in ('system', 'storage', 'scheduler'):
            if section not in self.config_by_file[section]:
                raise ValueError(f'{section}.toml 缺少 [{section}] 配置表')
        self.system = self.config['system']
        self.storage = self.path(os.environ.get('DOROTHY_STORAGE', self.config['storage']['root']))
        self.backups = self.path(os.environ.get('DOROTHY_BACKUPS', self.config['storage']['backup_root']))
        self.secrets = {}
        envfile = self.home / '.env'
        if load_secrets and envfile.exists():
            for line in envfile.read_text().splitlines():
                if '=' in line and not line.lstrip().startswith('#'):
                    k, v = line.split('=', 1)
                    self.secrets[k.strip()] = v.strip()
        os.environ.setdefault('POLARS_MAX_THREADS', str(self.system['threads']))
        os.environ.setdefault('OPENBLAS_NUM_THREADS', str(self.system['threads']))
    def path(self, value):
        p = Path(value).expanduser()
        return p if p.is_absolute() else self.home / p
    def secret(self, key):
        return os.environ.get(key, self.secrets.get(key, ''))
    def init(self):
        for name in ('bronze', 'silver', 'gold', 'metadata', 'temporary'):
            (self.storage / name).mkdir(parents=True, exist_ok=True, mode=0o700)
        for p in (self.home / 'logs', self.backups):
            p.mkdir(parents=True, exist_ok=True, mode=0o700)
        envfile = self.home / '.env'
        if not envfile.exists():
            fd = os.open(envfile, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
            with os.fdopen(fd, 'w') as f:
                token=secrets.token_urlsafe(32)
                f.write('DOROTHY_API_TOKEN=' + token + '\nFRED_API_KEY=\n')
                self.secrets['DOROTHY_API_TOKEN']=token
        with self.db() as db:
            db.executescript('''
            CREATE TABLE IF NOT EXISTS jobs(id INTEGER PRIMARY KEY, task TEXT, started TEXT, finished TEXT, status TEXT, detail TEXT);
            CREATE TABLE IF NOT EXISTS partitions(path TEXT PRIMARY KEY, source TEXT, instrument TEXT, interval TEXT, day TEXT, rows INTEGER, sha256 TEXT, updated TEXT);
            CREATE TABLE IF NOT EXISTS raw(sha256 TEXT PRIMARY KEY, path TEXT, source TEXT, fetched_at TEXT, reference TEXT);
            CREATE TABLE IF NOT EXISTS state(key TEXT PRIMARY KEY, value TEXT);
            CREATE TABLE IF NOT EXISTS assets(instrument_id TEXT PRIMARY KEY, metadata TEXT);
            ''')
        from .models import ASSETS
        with self.db() as db:
            db.executemany('INSERT OR IGNORE INTO assets VALUES (?, ?)', [(a['instrument_id'], json.dumps(a)) for a in ASSETS])
    @contextlib.contextmanager
    def read_db(self):
        path = self.storage / 'metadata' / 'core.sqlite'
        with contextlib.closing(sqlite3.connect(path.as_uri() + '?mode=ro', uri=True, timeout=5)) as db:
            db.row_factory = sqlite3.Row
            yield db

    @contextlib.contextmanager
    def db(self):
        db = sqlite3.connect(self.storage / 'metadata' / 'core.sqlite', timeout=30)
        db.row_factory = sqlite3.Row
        db.execute('PRAGMA journal_mode=WAL')
        db.execute('PRAGMA busy_timeout=30000')
        try:
            yield db
            db.commit()
        except BaseException:
            db.rollback()
            raise
        finally:
            db.close()

@contextlib.contextmanager
def lock(s, name='writer'):
    path = s.storage / 'metadata' / (name + '.lock')
    with path.open('a') as f:
        try: fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError: raise RuntimeError('任务已在运行，请稍后重试') from None
        try: yield
        finally: fcntl.flock(f, fcntl.LOCK_UN)

@contextlib.contextmanager
def job(s, task):
    with s.db() as db:
        ident = db.execute('INSERT INTO jobs(task,started,status) VALUES (?,?,?)', (task, now(), 'RUNNING')).lastrowid
    try:
        yield ident
    except BaseException as exc:
        # Do not store exception URLs or external response bodies: they can contain API keys.
        with s.db() as db:
            db.execute('UPDATE jobs SET finished=?,status=?,detail=? WHERE id=?', (now(), 'FAILED', type(exc).__name__, ident))
        logging.getLogger('dorothy').error('task=%s status=FAILED type=%s', task, type(exc).__name__)
        raise
    else:
        with s.db() as db: db.execute('UPDATE jobs SET finished=?,status=? WHERE id=?', (now(), 'SUCCESS', ident))
        logging.getLogger('dorothy').info('task=%s status=SUCCESS', task)

def setup_logs(s):
    logger = logging.getLogger('dorothy')
    if not logger.handlers:
        h = RotatingFileHandler(s.home / 'logs/core.log', maxBytes=s.system['log_bytes'], backupCount=s.system['log_backups'])
        h.setFormatter(logging.Formatter('%(asctime)s %(levelname)s %(message)s'))
        logger.addHandler(h)
        logger.setLevel(logging.INFO)

def atomic_bytes(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_name(path.name + '.' + secrets.token_hex(6) + '.tmp')
    with temp.open('xb') as f:
        f.write(data)
        f.flush()
        os.fsync(f.fileno())
    os.replace(temp, path)
