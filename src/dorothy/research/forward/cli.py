"""Independent CLI operations. Opening this interface never loads trade credentials."""
from datetime import timedelta
from hashlib import sha256
import json
from pathlib import Path
import shutil
import sqlite3
import subprocess

from ...quant.cost import amount
from .capture import Bar, PublicSpot, Quote, DAY, opening
from .engine import Engine, projection
from .ledger import Ledger, checkpoint, dt, exclusive_json, now, private_root
from .protocol import activate, definition, register
from .report import report

FORWARD_ROOT = Path('.runtime/v5-forward')


def add_parsers(parent):
    for action in ('register','activate','status','step','verify','report','backup','replay','checkpoint'):
        cmd = parent.add_parser('forward-'+action)
        cmd.add_argument('--root',type=Path,required=True)
        if action in ('register','step','activate','replay'):
            cmd.add_argument('--repo',type=Path,default=Path.cwd())
        if action in ('activate','replay'):
            cmd.add_argument('--isolated',action='store_true',required=True)
        if action=='step':
            mode = cmd.add_mutually_exclusive_group(required=True)
            mode.add_argument('--dry-run',action='store_true')
            mode.add_argument('--isolated',action='store_true')
        if action=='verify':
            cmd.add_argument('--anchor',type=Path)
        if action in ('backup','checkpoint'):
            cmd.add_argument('--target',type=Path,required=True)
        if action=='report':
            cmd.add_argument('--save',action='store_true')


def verify_code(repo, engine):
    _, receipt = definition(repo)
    sha = subprocess.check_output(['git','-C',str(repo),'rev-parse','HEAD'],text=True).strip()
    dirty = subprocess.check_output(['git','-C',str(repo),'status','--porcelain'])
    if dirty or sha!=engine.registration['code_sha'] or receipt['definition_sha256']!=engine.registration['config_hash']:
        raise ValueError('active code or protocol differs from the registered clean commit')


def receipt_reports(ledger, *, complete=False):
    rows = ledger.verified()
    state = report(rows,inference=complete)
    directory = private_root(ledger.root/'reports',create=True)
    receipt = checkpoint(rows)
    path = directory/f'evidence-{receipt["last_event"]}-{receipt["head_hash"]}.json'
    if not path.exists():
        try:
            exclusive_json(path,receipt)
        except FileExistsError:
            pass
    valuations = sorted({event['payload']['session'] for event in rows if event['kind']=='market_close'})
    if not valuations:
        return state
    terminal = valuations[-1]
    day = dt(terminal+'T00:00:00+00:00').date()
    periods = {'day':terminal,'week':str(day-timedelta(days=day.weekday())),'month':terminal[:7]}
    activated = state['activation']
    if activated:
        from ..v4_5.validation import add_months
        first = dt(activated['first_eligible_session']+'T00:00:00+00:00').date()
        for months in (1,3,6,12,24):
            if day+DAY >= add_months(first,months):
                periods[f'stage_{months}m'] = str(add_months(first,months))
    bounds = {'day':terminal,'week':periods['week'],'month':periods['month']+'-01'}
    starts = {k:v for k,v in bounds.items()}
    if activated:
        starts.update({k:activated['first_eligible_session'] for k in periods if k.startswith('stage_')})
    rows_by_period = {}
    accounts = projection(rows)
    for name, first_session in starts.items():
        end_session = periods[name] if name.startswith('stage_') else str(day+DAY)
        records = []
        for account, projection_ in accounts.items():
            points = [p for p in projection_.points if first_session<=p['date']<end_session]
            if not points:
                continue
            factor = amount(1)
            for point in points:
                factor *= 1+amount(point['daily_return'])
            records.append({'account':account,'sessions':len(points),'twr':str(factor-1),
                            'ending_mark':points[-1]['nav'],
                            'net_contributions':str(sum((amount(p['flow']) for p in points),amount(0)))})
        rows_by_period[name] = {'start':first_session,'end_exclusive':end_session,'accounts':records}
    statement = state|{'periods':rows_by_period,'through_session':terminal}
    output = directory/f'statement-{terminal}-{receipt["last_event"]}.json'
    if not output.exists():
        try:
            exclusive_json(output,statement)
        except FileExistsError:
            pass
    return statement


def step(ledger, repo):
    engine = Engine(ledger)
    verify_code(repo,engine)
    if shutil.disk_usage(ledger.root).free < 128*1024*1024:
        return {'status':'PAUSED','reason':'DISK_SPACE_LOW'}
    with PublicSpot(ledger.root/'raw') as feed:
        result = engine.tick(feed)
    if engine.ledger.verified()[-1]['kind'] in ('decision','paper_done','termination'):
        receipt_reports(ledger,complete=any(r['kind']=='termination' for r in ledger.verified()))
    return result


def default_status(home, *, limit=90, inference=False):
    try:
        ledger = Ledger(Path(home)/FORWARD_ROOT)
        return report(ledger.verified(),limit=limit,inference=inference)
    except FileNotFoundError:
        return report([],limit=limit)
    except (ValueError, KeyError, OSError, sqlite3.Error) as error:
        result = report([],limit=limit)
        result.update(status='RECOVERY_REQUIRED',ledger_error=type(error).__name__)
        return result


def dispatch(args):
    action = args.action.removeprefix('forward-')
    if action=='register':
        return {'registration_id':register(args.repo,args.root),'activation':'NOT_STARTED'}
    if action=='replay':
        ident = register(args.repo,args.root,replay=True)
        return isolated_replay(Ledger(args.root),ident)
    ledger = Ledger(args.root)
    if action=='activate':
        verify_code(args.repo,Engine(ledger))
        return activate(ledger)
    if action=='step':
        if args.dry_run:
            status = report(ledger.verified())
            return {'status':status['status'],'activation':status['activation'],'dry_run':True,
                    'network_called':False,'ledger_written':False}
        return step(ledger,args.repo)
    if action=='backup':
        return ledger.backup(args.target)
    if action=='checkpoint':
        receipt = checkpoint(ledger.verified())
        exclusive_json(args.target,receipt)
        return receipt
    if action=='verify':
        anchor = json.loads(args.anchor.read_bytes()) if args.anchor else None
        events = ledger.verified(anchor)
        projection(events)
        return checkpoint(events)|{'integrity':'VERIFIED','provided_anchor_compared':anchor is not None}
    if action=='report' and args.save:
        return receipt_reports(ledger,complete=True)
    return report(ledger.verified(),inference=action=='report')


def isolated_replay(ledger, ident):
    """Deterministic price fixtures in a separately registered REPLAY root."""
    applied = activate(ledger)
    first = dt(applied['first_eligible_session']+'T00:00:00+00:00').date()
    clock = [opening(first)]
    engine = Engine(ledger,replay_clock=lambda:clock[0])
    raw = sha256(b'SYNTHETIC_V5_SMOKE_ONLY').hexdigest()
    for offset in range(4):
        day = first+DAY*offset
        for n,market in enumerate(('BTC','ETH')):
            clock[0] = opening(day)+timedelta(seconds=60+n*10)
            bars = []
            for count in range(200,0,-1):
                session = day-DAY*count
                pos = (session-first).days
                price = amount(110 if pos in (-1,0) else 95 if pos>0 else 100)
                bars.append(Bar(market,session,price,price,price,price,amount(100),clock[0],raw,'REPLAY'))
            engine.close(market,bars)
            sent = clock[0]+timedelta(seconds=1)
            clock[0] = sent+timedelta(seconds=1)
            quote = Quote(market,amount(100),amount('100.1'),amount(1000),amount(1000),sent,clock[0],raw,'REPLAY')
            engine.paper(market,quote)
    rows = ledger.verified()
    receipt_reports(ledger)
    return {'registration_id':ident,'mode':'REPLAY','evidence_source':'SYNTHETIC_FIXTURE',
            'strict_forward_days':0,'events':len(rows),'virtual_account_count':len(projection(rows))}
