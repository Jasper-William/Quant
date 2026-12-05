import time
import socket
from datetime import datetime
import psutil
from .core import now

def resources(s):
    disk=psutil.disk_usage(str(s.storage))
    memory=psutil.virtual_memory()
    free=disk.free/disk.total*100
    level='CRITICAL' if free<s.config['storage']['pause_free_percent'] else 'WARNING' if free<s.config['storage']['warning_free_percent'] else 'INFO'
    if memory.percent>=s.system.get('memory_critical_percent',95): level='CRITICAL'
    elif memory.percent>=s.system.get('memory_warning_percent',85) and level=='INFO': level='WARNING'
    return dict(timestamp=now(),cpu_percent=psutil.cpu_percent(interval=0.1),memory_percent=memory.percent,memory_available_bytes=memory.available,disk_total_bytes=disk.total,disk_free_bytes=disk.free,disk_free_percent=round(free,2),level=level,temperature=None,power_watts=None)

def status(s):
    from .storage import coverage
    with s.read_db() as db:
        jobs=[dict(r) for r in db.execute('SELECT * FROM jobs ORDER BY id DESC LIMIT 100')]
        heartbeat=db.execute("SELECT value FROM state WHERE key='scheduler_heartbeat'").fetchone()
    completed=[j for j in jobs if j['status'] in ('SUCCESS','FAILED')]
    for j in jobs:
        j['duration_seconds']=(datetime.fromisoformat(j['finished'])-datetime.fromisoformat(j['started'])).total_seconds() if j['finished'] else None
    with s.read_db() as db:
        quality=db.execute("SELECT value FROM state WHERE key='last_audit'").fetchone()
        forward_task=db.execute("SELECT value FROM state WHERE key='forward_scheduler_task'").fetchone()
    import json
    with s.read_db() as db: network={r['key'].split(':',1)[1]:json.loads(r['value']) for r in db.execute("SELECT key,value FROM state WHERE key LIKE 'network:%'")}
    quality=json.loads(quality[0]) if quality else None
    service='STOPPED'; latency=None
    started=time.monotonic()
    try:
        import httpx
        response=httpx.get(f"http://127.0.0.1:{s.system['port']}/health",timeout=1,trust_env=False)
        service='RUNNING' if response.status_code==200 else 'UNHEALTHY'
        latency=round((time.monotonic()-started)*1000,2)
    except Exception: pass
    backups=[p for p in s.backups.iterdir() if p.is_dir() and (p/'manifest.json').exists()]
    temporary=[p for p in (s.storage/'temporary').rglob('*') if p.is_file() and time.time()-p.stat().st_mtime>s.config['storage']['temporary_retention_hours']*3600]
    from .research.forward.cli import default_status
    forward = default_status(s.home,limit=1)
    forward_health = {key:forward[key] for key in ('status','strict_forward_days','major_gaps')}
    forward_health['scheduler_task'] = json.loads(forward_task[0]) if forward_task else None
    forward_health['scheduled'] = s.config['scheduler'].get('forward_enabled') is True
    return dict(forward=forward_health,backup_count=len(backups),backup_retention_warning=len(backups)>s.config['storage']['backup_keep'],stale_temporary_files=len(temporary),api_service=service,data_quality=quality,resources=resources(s),coverage=coverage(s),recent_jobs=jobs[:10],failure_rate=(sum(j['status']=='FAILED' for j in completed)/len(completed) if completed else None),scheduler_heartbeat=heartbeat[0] if heartbeat else None,network_status=network or {'status':'not_probed'},api_response_ms=latency)
