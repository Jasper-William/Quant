import json
import logging
import signal
import os
import subprocess
import sys
import time
from datetime import datetime, timedelta
from .core import UTC, lock, now
from .pipeline import sync
from .monitor import status
from .backup import create



def run_task(s, task):
    schedule = s.config['scheduler']
    today = datetime.now(UTC).date()
    if task=='forward':
        if schedule.get('forward_enabled') is not True:
            return {'status':'DISABLED'}
        from .research.forward.cli import FORWARD_ROOT, Ledger, step
        root = s.home/FORWARD_ROOT
        if not root.is_dir():
            return {'status':'NOT_STARTED'}
        return step(Ledger(root),schedule.get('forward_repo',s.home))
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
    elif task=='futures_archive':
        from .funding import collect
        collect(s, today-timedelta(days=7), today-timedelta(days=1), 'archive-update',
                max_days=schedule['max_days_per_run'], budget_seconds=120)
    elif task=='macro': sync(s,'fred',today-timedelta(days=5*366),today)
    elif task in ('integrity','audit'):
        from .coverage import quality_status
        with lock(s):
            result=quality_status(s)
        with s.db() as db: db.execute('INSERT OR REPLACE INTO state VALUES (?,?)',('last_audit',json.dumps(result)))
    elif task=='backup': create(s)
    elif task in ('health','report'):
        from .core import atomic_bytes
        atomic_bytes(s.home/'logs'/f'{task}.json',json.dumps(status(s),default=str).encode())
    else:
        raise ValueError('未知调度任务')


TASKS = ('health','market','integrity','macro','backup','audit','report')
BUDGETS = dict(health=15, market=240, integrity=300, macro=300, backup=900, audit=600, report=30,
               futures=180, futures_archive=180, forward=65)


class Supervisor:
    def __init__(self, settings):
        self.settings = settings
        self.active = None
        self.forward_active = None
        self.position = 0

    def save(self, key, value):
        with self.settings.db() as db:
            db.execute('INSERT OR REPLACE INTO state VALUES (?,?)', (key, value))

    def step(self):
        self.save('scheduler_heartbeat', now())
        clock = time.monotonic()
        self.step_forward(clock)
        if self.active:
            task, process, until, started = self.active
            code = process.poll()
            if code is None and clock < until:
                self.save('scheduler_task', json.dumps(dict(task=task, status='RUNNING', started_at=started,
                                                          heartbeat=now())))
                return
            status = 'TIMEOUT' if code is None else 'SUCCESS' if code == 0 else 'FAILED'
            if code is None:
                process.kill()
                process.wait(timeout=5)
            self.save('scheduler_task', json.dumps(dict(task=task, status=status, exit_code=code,
                                                      started_at=started, finished_at=now())))
            self.save('schedule:'+task, str(time.time()))
            self.active = None
        self.start_due(clock)

    def start_due(self, clock):
        s = self.settings
        schedule = s.config['scheduler']
        config = s.config.get('binance_futures', {})
        tasks = TASKS + (('futures_archive',) if config.get('archive_scheduled') else ())
        tasks += ('futures',) if config.get('scheduled') else ()
        with s.read_db() as db:
            last = {row[0]: float(row[1]) for row in db.execute("SELECT key,value FROM state WHERE key LIKE 'schedule:%'")}
        for shift in range(len(tasks)):
            index = (self.position + shift) % len(tasks)
            task = tasks[index]
            if task == 'futures':
                interval = schedule['market']
            elif task == 'futures_archive':
                interval = schedule['macro']
            else:
                interval = schedule[task]
            if time.time() - last.get('schedule:'+task, 0) < interval:
                continue
            env = dict(os.environ, DOROTHY_HOME=str(s.home), DOROTHY_STORAGE=str(s.storage),
                       DOROTHY_BACKUPS=str(s.backups))
            process = subprocess.Popen((sys.executable, '-m', 'dorothy.cli', 'scheduler-task', task),
                                       env=env, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL)
            self.active = task, process, clock + BUDGETS[task], now()
            self.position = (index + 1) % len(tasks)
            return

    def step_forward(self, clock):
        # The open-window worker shares the Supervisor but cannot queue behind long backups.
        s = self.settings
        enabled = s.config['scheduler'].get('forward_enabled') is True
        if self.forward_active:
            process, deadline, started = self.forward_active
            code = process.poll()
            if code is None and clock < deadline and enabled:
                return
            if code is None:
                process.kill()
                process.wait(timeout=5)
            state = 'DISABLED' if not enabled else 'TIMEOUT' if code is None else 'SUCCESS' if code==0 else 'FAILED'
            self.save('forward_scheduler_task',json.dumps({'status':state,'exit_code':code,
                      'started_at':started,'finished_at':now()}))
            self.save('schedule:forward',str(time.time()))
            self.forward_active = None
        if not enabled:
            return
        with s.read_db() as db:
            last = db.execute("SELECT value FROM state WHERE key='schedule:forward'").fetchone()
        if last and time.time()-float(last[0])<60:
            return
        env = {key:os.environ[key] for key in ('PATH','LANG','LC_ALL') if key in os.environ}
        env.update(DOROTHY_HOME=str(s.home),DOROTHY_STORAGE=str(s.storage),DOROTHY_BACKUPS=str(s.backups))
        process = subprocess.Popen((sys.executable,'-m','dorothy.cli','scheduler-task','forward'),
                                   env=env,stdin=subprocess.DEVNULL,stdout=subprocess.DEVNULL)
        started = now()
        self.forward_active = process,clock+BUDGETS['forward'],started
        self.save('forward_scheduler_task',json.dumps({'status':'RUNNING','started_at':started}))

    def close(self):
        children = ([self.active[1]] if self.active else [])+([self.forward_active[0]] if self.forward_active else [])
        for process in children:
            if process.poll() is not None:
                continue
            process.terminate()
            try:
                process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=5)


def run(s):
    active = True

    def stop(*_):
        nonlocal active
        active = False

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    with lock(s, 'scheduler'):
        supervisor = Supervisor(s)
        try:
            while active:
                supervisor.step()
                time.sleep(2)
        finally:
            supervisor.close()
