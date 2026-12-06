"""Portable, read-only diagnostics and opt-in public OKX smoke checks."""
import asyncio
from datetime import datetime, timezone
from hashlib import sha256
import importlib.metadata
import json
import os
from pathlib import Path
import platform
import shutil
import ssl
import subprocess
import sys
from time import time_ns

from . import __version__
from .quant.micro.network import NetworkFailure, load_network
from .research.microstructure.cli import default_root, rest_probe
from .research.microstructure.feed import MarketREST, probe_websocket
from .research.microstructure.paper import funding_payment

ROOT = Path(__file__).resolve().parents[2]
NATIVE_LOCKED = {'duckdb','numpy','polars-runtime-32','polars-runtime-compat','psutil','pydantic-core','websockets'}
FIXTURES = ('test_v51_microstructure.py','test_v511_network.py','test_v511_book.py','test_v511_session.py',
            'test_v511_capital.py','test_v511_device.py')


def add_parser(sub):
    system = sub.add_parser('system', help='设备和锁定环境诊断').add_subparsers(dest='action',required=True)
    for name in ('doctor','device-report'):
        command = system.add_parser(name)
        command.add_argument('--network',action='store_true',help='执行限时只读公共 OKX 探测')
        command.add_argument('--proxy-mode',choices=('disabled','explicit','system'))
        command.add_argument('--network-config',type=Path)
        command.add_argument('--root',type=Path,default=default_root(ROOT))
        if name=='device-report':
            command.add_argument('--format',choices=('json','markdown'),default='json')
    system.add_parser('compatibility-test',help='隔离离线行情和 PAPER 固定夹具')


def run(command, *, seconds=8, environment=None):
    try:
        return subprocess.run(command,cwd=ROOT,env=environment,check=False,timeout=seconds,
                              text=True,capture_output=True)
    except (OSError, subprocess.TimeoutExpired):
        return None


def compatibility():
    keep = {name: val for name,val in os.environ.items()
            if not name.startswith(('DOROTHY_','ALETHEIA_OKX_','PYTHONPATH','PYTHONHOME'))
            and name != 'FRED_API_KEY'}
    result = run([sys.executable,'-I','-m','pytest','-q',*(str(ROOT/'tests'/name) for name in FIXTURES)],
                 seconds=70,environment=keep)
    return {'status':'NOT_TESTED' if result is None else 'PASS' if result.returncode==0 else 'FAIL',
            'architecture':platform.machine(), 'fixtures':list(FIXTURES),
            'summary':result.stdout.splitlines()[-1] if result and result.stdout.splitlines() else None}


def clock_probe(network):
    sent = time_ns() // 1_000_000
    try:
        row = MarketREST(network=network).get('time','BTC-USDT').rows[0]
        now = time_ns() // 1_000_000
        offset = int(row['ts']) - (sent + now)//2
        return {'status':'PASS' if abs(offset) < 3000 and now-sent < 6000 else 'FAIL',
                'estimated_server_minus_local_ms':offset,'rtt_ms':now-sent}
    except (OSError, ValueError, IndexError, KeyError):
        return {'status':'BLOCKED'}


def installed_wheels():
    """Report lock targets for native CPython 3.12 distributions, not hardware results."""
    import tomllib
    items = tomllib.loads((ROOT/'uv.lock').read_text())['package']
    result = {}
    for package in items:
        if package['name'] not in NATIVE_LOCKED:
            continue
        names = [entry['url'].rsplit('/',1)[-1] for entry in package.get('wheels',[])
                 if 'macosx' in entry['url'] and ('-cp312-' in entry['url'] or '-abi3-' in entry['url'])]
        result[package['name']] = {arch:any(('universal2' in name or name.endswith(arch+'.whl')) for name in names)
                                   for arch in ('arm64','x86_64')}
    return result


def doctor(args):
    now = datetime.now(timezone.utc)
    host = {'platform':platform.system(),'macos':platform.mac_ver()[0] or None,
            'architecture':platform.machine(),'python':platform.python_version(),'python_executable':sys.executable}
    commit = run(['git','rev-parse','HEAD'])
    expected = (ROOT/'.python-version').read_text().strip()
    lock_sha = sha256((ROOT/'uv.lock').read_bytes()).hexdigest()
    uv = shutil.which('uv')
    uv_info = run([uv,'--version']) if uv else None
    uv_check = run([uv,'lock','--check','--offline']) if uv else None
    route_config = getattr(args,'network_config',None)
    proxy_mode = getattr(args,'proxy_mode',None)
    try:
        network = load_network(path=route_config,overrides={'proxy_mode':proxy_mode})
        config = network.diagnostic()
        route = {'status':'NOT_CONFIGURED' if network.proxy_mode=='disabled' else
                 'BLOCKED' if any(isinstance(config[key],str) for key in ('rest','websocket')) else 'PASS',
                 'details':config}
    except NetworkFailure as exc:
        network = None
        route = {'status':'FAIL','reason':str(exc)}
    check_cli = run([sys.executable,'-I','-m','dorothy.cli','--version'])
    path = args.root.absolute()
    parent = next((item for item in (path,*path.parents) if item.exists()), ROOT)
    free = shutil.disk_usage(parent).free
    tls = ssl.create_default_context().verify_mode == ssl.CERT_REQUIRED
    paper = funding_payment('BTC-USDT-SWAP',position=1,open_ms=1,close_ms=3,settled_ms=2,
                            final_rate='.01',mark=100,receipt_ms=3)
    net = {'rest':{'status':'NOT_TESTED'},'websocket':{'status':'NOT_TESTED'},'clock':{'status':'NOT_TESTED'}}
    if args.network and network is None:
        net = {key:{'status':'BLOCKED'} for key in net}
    elif args.network:
        rest, ws = rest_probe(network), asyncio.run(probe_websocket(network))
        net = {'rest':{'status':'PASS' if rest['ok'] else 'BLOCKED','detail':rest},
               'websocket':{'status':'PASS' if ws['ok'] else 'BLOCKED','detail':ws},'clock':clock_probe(network)}
    check = {'python': 'PASS' if host['python']==expected else 'FAIL',
             'architecture':'PASS' if host['architecture'] in {'x86_64','arm64'} else 'FAIL',
             'uv': 'PASS' if uv_info and uv_info.returncode==0 else 'NOT_CONFIGURED',
             'lock': 'PASS' if uv_check and uv_check.returncode==0 else 'FAIL' if uv_check else 'NOT_TESTED',
             'tls': 'PASS' if tls else 'FAIL',
             'cli': 'PASS' if check_cli and check_cli.returncode==0 and check_cli.stdout.strip()==__version__ else 'FAIL',
             'paper': 'PASS' if paper==-1 else 'FAIL',
             'storage': 'PASS' if not path.is_symlink() and free>=1024**3 else 'FAIL'}
    fingerprint = {'platform':host['platform'],'architecture':host['architecture'],'macos':host['macos'],
                   'python':host['python']}
    return {'status':'FAIL' if 'FAIL' in check.values() or route['status']=='FAIL' else
            'BLOCKED' if route['status']=='BLOCKED' or check['uv']=='NOT_CONFIGURED'
            or any(value['status'] in {'BLOCKED','FAIL'} for value in net.values())
            else 'PASS','timestamp_utc':now.isoformat(),'device_fingerprint':sha256(json.dumps(fingerprint,
            sort_keys=True).encode()).hexdigest(),'device':host,'project':str(ROOT),'version':__version__,
            'commit':commit.stdout.strip() if commit and commit.returncode==0 else None,
            'uv':{'path':uv,'version':uv_info.stdout.strip() if uv_info and uv_info.returncode==0 else None},
            'lock_sha256':lock_sha,'native_wheel_targets':installed_wheels(),
            'config_sha256':sha256(json.dumps(route,sort_keys=True).encode()).hexdigest(),
            'free_bytes':free,'python_tls':ssl.OPENSSL_VERSION,'httpx':importlib.metadata.version('httpx'),
            'websockets':importlib.metadata.version('websockets'),'checks':check,'proxy':route,**net}


def dispatch(args):
    if args.action=='compatibility-test':
        return compatibility()
    value = doctor(args)
    if getattr(args,'format',None)=='markdown':
        return '# ALETHEIA device report\n\n```json\n'+json.dumps(value,ensure_ascii=False,indent=2)+'\n```\n'
    return value
