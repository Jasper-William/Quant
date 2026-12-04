import json
import logging
import signal
import time
from datetime import datetime, timedelta
from .core import UTC, lock, now
from .pipeline import sync
from .storage import audit
from .monitor import status
from .backup import create


def tick(s):
    schedule=s.config['scheduler']
    today=datetime.now(UTC).date()
    tasks = ('health','market','integrity','macro','backup','audit','report')
    if s.config.get('binance_futures', {}).get('scheduled', False):
        tasks += ('futures',)
    for task in tasks:
        with s.db() as db: row=db.execute('SELECT value FROM state WHERE key=?',('schedule:'+task,)).fetchone()
        interval = schedule['market'] if task == 'futures' else schedule[task]
        if row and time.time()-float(row[0])<interval: continue
        try:
            if task=='market':
                # Bound each restart's catch-up. Earliest unfinished day is resumed next tick.
                for source in ('binance','dukascopy'):
                    if source=='dukascopy' and not s.config['dukascopy'].get('automation_authorized',False): continue
                    for interval in ('1h','1d'):
                        with s.db() as db: first=db.execute('SELECT value FROM state WHERE key=?',('history_start:'+source+':'+interval,)).fetchone()
                        start=datetime.fromisoformat(first[0]).date() if first else today-timedelta(days=schedule['initial_history_days'])
                        candidates=0
                        day=start
                        while day<=today and candidates<schedule['max_days_per_run']:
                            key=f'completed:{source}:{interval}:{day}'
                            with s.db() as db:
                                done=db.execute('SELECT value FROM state WHERE key=?',(key,)).fetchone()
                                deferred=db.execute('SELECT value FROM state WHERE key=?',('defer:'+key,)).fetchone()
                            if not done and not (deferred and time.time()<float(deferred[0])):
                                result=sync(s,source,day,day,interval)
                                candidates+=1
                                if result and result[0]['status']=='NO_DATA_REVIEW':
                                    with s.db() as db: db.execute('INSERT OR REPLACE INTO state VALUES (?,?)',('defer:'+key,str(time.time()+604800)))
                            day+=timedelta(days=1)
                        with s.db() as db: db.execute('INSERT OR IGNORE INTO state VALUES (?,?)',('history_start:'+source+':'+interval,str(start)))
            elif task=='futures':
                from .funding import collect
                collect(s,today-timedelta(days=1),today,'sync')
            elif task=='macro': sync(s,'fred',today-timedelta(days=5*366),today)
            elif task in ('integrity','audit'):
                result=audit(s)
                with s.db() as db: db.execute('INSERT OR REPLACE INTO state VALUES (?,?)',('last_audit',json.dumps(result)))
            elif task=='backup': create(s)
            elif task in ('health','report'):
                from .core import atomic_bytes
                atomic_bytes(s.home/'logs'/f'{task}.json',json.dumps(status(s),default=str).encode())
            with s.db() as db: db.execute('INSERT OR REPLACE INTO state VALUES (?,?)',('schedule:'+task,str(time.time())))
        except Exception as exc:
            if task=='macro' and not s.secret('FRED_API_KEY'):
                with s.db() as db: db.execute('INSERT OR REPLACE INTO state VALUES (?,?)',('schedule:'+task,str(time.time())))
            logging.getLogger('dorothy').warning('schedule=%s failure=%s retry_next_tick=true',task,type(exc).__name__)
    with s.db() as db: db.execute('INSERT OR REPLACE INTO state VALUES (?,?)',('scheduler_heartbeat',now()))

def run(s):
    active=True
    def stop(*_):
        nonlocal active
        active=False
    signal.signal(signal.SIGTERM,stop); signal.signal(signal.SIGINT,stop)
    with lock(s,'scheduler'):
        # With this exclusive process lock, RUNNING jobs belong to an interrupted prior process.
        with lock(s):
            with s.db() as db: db.execute("UPDATE jobs SET status='INTERRUPTED',finished=? WHERE status='RUNNING'",(now(),))
        while active:
            tick(s)
            for _ in range(60):
                if not active: break
                time.sleep(1)
