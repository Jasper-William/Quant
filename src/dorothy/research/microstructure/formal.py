"""Foreground collection of the two registered swaps on public OKX feeds."""
import argparse
import asyncio
from contextlib import asynccontextmanager
from functools import partial
import json
from pathlib import Path
import platform
import re
import shutil
import subprocess
from time import monotonic
from types import SimpleNamespace
from uuid import uuid4

import psutil
from websockets.exceptions import InvalidStatus, WebSocketException

from ...core import Settings, lock
from ...quant.micro.network import network_code
from ..forward.ledger import private_root
from .capture_policy import MAX_READER_BATCHES, STAGE2_PRODUCTS, STAGE2_SEGMENT_SECONDS, STAGE2_SESSION
from .capture_session import capture_profile, run_capture, seal, verified
from .cli import CONFIG, SAFETY, refresh_rules
from .feed import (AGGREGATED_TRADE, BUSINESS, FORMAL_CHANNELS, PUBLIC, PUBLIC_CHANNELS,
                   TRADE, CaptureSettings, MarketREST, capture, connect, subscriptions, utc_ms)
from .formal_binding import CAPTURE, load_binding
from .formal_route import RouteBlocked, RouteVerifier, VERIFIED_ROUTE
from .store import SCHEMA, SILVER, Stage2CaptureBudget, Store, canonical, checksum

class RoutedREST(MarketREST):
    """Retain the socket address of each response long enough to verify the route."""
    connection = None

    def _client(self):
        client = super()._client()
        client.event_hooks['response'].append(self.record_socket)
        return client

    def record_socket(self, response):
        stream = response.extensions.get('network_stream')
        self.connection = (str(response.request.url), stream.get_extra_info('client_addr') if stream else None)

    def verify_latest(self, route):
        if self.connection is None:
            raise RouteBlocked('MM03_OKX_CONNECTION_ROUTE_UNPROVEN')
        route.verify_socket(*self.connection)


def verify_revision(repo, expected):
    if not re.fullmatch(r'[0-9a-f]{40}', expected):
        raise ValueError('formal capture requires the released commit SHA')

    def git(*args):
        return subprocess.check_output(['git', '-C', str(repo), *args], text=True, timeout=10).strip()

    if (git('branch', '--show-current') != 'main'
            or git('rev-parse', 'HEAD') != expected or git('rev-parse', 'refs/remotes/origin/main') != expected
            or git('status', '--porcelain', '--untracked-files=all')):
        raise ValueError('formal capture requires a clean, synchronized main worktree')


def historical_reference(directory, session_id, digest):
    if directory is None:
        return {'status': 'ORIGINAL_NOT_FOUND', 'new_standalone_baseline': True}
    if not re.fullmatch(r'[0-9a-f]{32}', session_id or '') or not re.fullmatch(r'[0-9a-f]{64}', digest or ''):
        raise ValueError('historical manifest verification requires the expected identity and hash')
    start = verified(directory/(session_id+'.start.json'))
    end = verified(directory/(session_id+'.end.json'))
    plan = start['body']
    if (end['sha256'] != digest or end['body']['start_sha256'] != start['sha256']
            or plan['session_id'] != session_id or end['body']['session_id'] != session_id
            or set(plan['products']) != STAGE2_PRODUCTS or plan['schema'] != 1
            or plan['start_ms'] >= plan['deadline_ms']):
        raise ValueError('historical session manifest identity or hash mismatch')
    return {'status': 'ORIGINAL_MANIFEST_VERIFIED', 'session_id': session_id, 'sha256': digest,
            'start_sha256': start['sha256'], 'plan_channels': plan['channels'],
            'utc_start_ms':plan['start_ms'], 'utc_end_exclusive_ms':plan['deadline_ms'],
            'schema': plan['schema'], 'new_standalone_baseline': True}


def segment_update(body, digest):
    print(json.dumps({'event':'SEGMENT_SEALED', 'segment':body['index'], 'status':body['status'],
        'segment_sha256':digest, 'received_utc_start_ms':body['start_ms'],
        'durable_frames':body['frames'], 'bytes':body['bytes'], 'writer_batches':body['writer_batches'],
        'market_rows':body['market_rows'], 'ingest':body['ingest'], 'storage':body['storage']},
        ensure_ascii=False), flush=True)


def clock_snapshot(rest):
    sent = utc_ms()
    tick = monotonic()
    observation = rest.get('time', 'BTC-USDT')
    received = utc_ms()
    server = int(observation.rows[0]['ts'])
    if received < sent or not 10**12 <= server < 10**13:
        raise ValueError('invalid exchange clock probe')
    rtt = round((monotonic()-tick)*1000, 3)
    offset = server - (sent+received)//2
    return {'exchange_server_ms': server, 'local_sent_ms': sent, 'local_received_ms': received,
            'rtt_ms': rtt, 'estimated_server_minus_local_ms':offset,
            'status':'PASS' if abs(offset) < 3000 and rtt < 6000 else 'BLOCKED'}


async def public_preflight(connector):
    async def endpoint(url, channels):
        args = subscriptions(url, products=STAGE2_PRODUCTS, channels=channels)
        expected = {(arg['instId'], arg['channel']) for arg in args}
        ack, data = set(), set()
        pong_ms = None
        async with connector(url) as socket:
            await socket.send(json.dumps({'op': 'subscribe', 'args': args}))
            sent = monotonic()
            await socket.send('ping')
            while ack != expected or data != expected or pong_ms is None:
                raw = await socket.recv(decode=False)
                if raw == b'pong':
                    pong_ms = round((monotonic()-sent)*1000, 3)
                    continue
                row = json.loads(raw)
                if row.get('event') == 'error':
                    raise ValueError('required public subscription rejected')
                arg = row.get('arg') or {}
                key = arg.get('instId'), arg.get('channel')
                if key in expected and row.get('event') == 'subscribe':
                    ack.add(key)
                if key in ack and row.get('data'):
                    data.add(key)
        return {'url': url, 'acknowledged': sorted(ack), 'data_seen': sorted(data), 'pong_rtt_ms': pong_ms}

    async with asyncio.timeout(35), asyncio.TaskGroup() as group:
        tasks = [group.create_task(endpoint(url, channels)) for url, channels in (
            (PUBLIC, PUBLIC_CHANNELS), (PUBLIC, (AGGREGATED_TRADE,)), (BUSINESS, (TRADE,)))]
    return [task.result() for task in tasks]


def check_other_collectors():
    own_pid = psutil.Process().pid
    for process in psutil.process_iter(['pid', 'cmdline']):
        try:
            args = process.info['cmdline'] or ()
            executable = Path(args[0]).name if args else ''
            if process.pid == own_pid or not executable.startswith(('python', 'dorothy')):
                continue
            if any(value.endswith(('microstructure.formal', 'stage2/runner.py')) for value in args):
                raise RuntimeError('another OKX capture runner is active')
            if 'v51' in args and any(value in args for value in ('capture', 'capture-worker')):
                raise RuntimeError('another microstructure capture is active')
            if len(args) > 1 and Path(args[1]).name == 'runner.py' and 'v513-stage2' in args[1]:
                raise RuntimeError('another Stage 2 capture is active')
        except psutil.NoSuchProcess:
            continue


def ensure_new_capture(collection):
    for path in collection.glob('*/evidence/sessions/*.start.json'):
        if verified(path)['body'].get('provenance',{}).get('capture_name') == CAPTURE:
            raise ValueError('MM03_FORMAL_CAPTURE_ALREADY_STARTED')


def error_code(error, *, proxied=True):
    if isinstance(error, ExceptionGroup):
        return next((str(item) for item in error.exceptions if isinstance(item,RouteBlocked)),
                    network_code(error,proxied=proxied))
    return str(error) if isinstance(error,RouteBlocked) else network_code(error,proxied=proxied)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--release-sha', required=True)
    parser.add_argument('--runner-sha256', required=True)
    parser.add_argument('--protocol-file', type=Path, required=True)
    parser.add_argument('--protocol-sha256', required=True)
    parser.add_argument('--proxy-controller')
    parser.add_argument('--expected-exit-ip')
    parser.add_argument('--settings-home', type=Path, required=True)
    parser.add_argument('--historical-sessions', type=Path)
    parser.add_argument('--historical-session-id')
    parser.add_argument('--historical-manifest-sha256')
    args = parser.parse_args(argv)
    repo = CONFIG.parents[2]
    try:
        verify_revision(repo, args.release_sha)
        binding = load_binding(args.protocol_file,args.protocol_sha256,CONFIG,revision=args.release_sha,
                               runner=__file__,runner_digest=args.runner_sha256,raw_allowed=not any(SAFETY.values()))
        route = RouteVerifier(args.proxy_controller,args.expected_exit_ip)
        route_proof = route.preflight()
    except (ValueError, RuntimeError) as exc:
        print(json.dumps({'state':'BLOCKED','reason':str(exc)},ensure_ascii=False),flush=True)
        return 2
    history = historical_reference(args.historical_sessions, args.historical_session_id, args.historical_manifest_sha256)
    storage = Settings(home=args.settings_home, load_secrets=False).storage.resolve(strict=True)
    check_other_collectors()
    network = route.network
    connector = partial(connect, network=network)
    rest = RoutedREST(network=network)
    capture_config = CaptureSettings(queue_size=1024, batch_size=64)
    config = capture_profile(capture_config,STAGE2_SESSION,STAGE2_PRODUCTS,FORMAL_CHANNELS,STAGE2_SEGMENT_SECONDS)
    fingerprints = {'config_sha256': checksum(canonical(config)),
                    'schema_fingerprint': checksum(canonical({key:str(value) for key,value in SILVER.items()}))}
    with lock(SimpleNamespace(storage=storage), name='aletheia-v513-formal-okx'):
        check_other_collectors()
        collection = private_root(storage/'aletheia-v513-formal', create=True)
        ensure_new_capture(collection)
        if shutil.disk_usage(collection).free < STAGE2_SESSION.free_bytes:
            raise RuntimeError('STAGE2_DISK_FREE_FLOOR')
        folder = private_root(collection/uuid4().hex, create=True)
        audit = private_root(folder/'audit', create=True)
        store = Store(folder/'evidence', create=True)
        denied = []

        async def runtime(consume, **options):
            start = monotonic()
            signalled = options['should_stop']
            options['should_stop'] = lambda: bool(denied) or signalled()
            result = await capture(consume, **options)
            return result | {'elapsed_monotonic_seconds': monotonic()-start,
                             'provider_denials': denied.copy()}

        @asynccontextmanager
        async def routed(url):
            try:
                async with route.connect(connector,url) as socket:
                    yield socket
            except RouteBlocked as exc:
                denied.append(str(exc))
                raise
            except InvalidStatus as exc:
                if exc.response.status_code in (403, 451):
                    denied.append(exc.response.status_code)
                raise

        with store.writer():
            budget = Stage2CaptureBudget(store.root, 60)
            try:
                if reason := budget.stop_reason():
                    raise ValueError(reason)
                with rest:
                    rules, errors = refresh_rules(store, rest, STAGE2_PRODUCTS)
                    if set(rules) != STAGE2_PRODUCTS or errors:
                        raise ValueError('required public instrument rules unavailable')
                    rest.verify_latest(route)
                    clock = clock_snapshot(rest)
                    rest.verify_latest(route)
                if clock['status'] != 'PASS':
                    raise ValueError('exchange clock quality gate blocked')
                public = asyncio.run(public_preflight(routed))
            except (ValueError, OSError, WebSocketException, ExceptionGroup) as exc:
                seal(audit/'preflight.json', {'state':'BLOCKED', 'error_type':type(exc).__name__,
                     'reason':error_code(exc), 'route_identity':'NOT_VERIFIED'})
                print(f'BLOCKED {audit}', flush=True)
                return 2
            provenance = fingerprints | {
                'exchange':'OKX', 'release_commit':args.release_sha,
                'runner_sha256':binding['runner_sha256'], 'schema':SCHEMA,
                'reader_max_batches':MAX_READER_BATCHES, 'frozen_protocol_sha256':checksum(CONFIG.read_bytes()),
                'device':{'system':platform.system(), 'architecture':platform.machine(),
                          'macos':platform.mac_ver()[0], 'python':platform.python_version()},
                'historical_reference':history, 'public_preflight':public, 'clock_preflight':clock,
                'capture_name':CAPTURE, 'protocol_binding':binding,
                'route_identity':VERIFIED_ROUTE, 'route_verification':route_proof,
                'trading':SAFETY, 'capture_config':config,
                'timestamp_rules':{'event':'provider UTC epoch milliseconds',
                    'receive':'local UTC epoch milliseconds', 'available':'verified batch receipt time',
                    'window':'start inclusive, end exclusive'},
                'file_layout':{'pending_inventory':'sealed receipts and segment references',
                    'paths':['bronze', 'silver', 'receipts', 'rules', 'sessions']},
            }
            seal(audit/'preflight.json', {'state':'PASS', 'provenance':provenance})
            print(f'COLLECTING {folder}', flush=True)
            result = run_capture(store, rules=rules, errors=errors, network=network,
                seconds=STAGE2_SESSION.seconds, products=STAGE2_PRODUCTS, channels=FORMAL_CHANNELS,
                cfg=capture_config, limits=STAGE2_SESSION, provenance=provenance,
                connector=routed, capture_run=runtime, segment_observer=segment_update)
        from .formal_audit import audit_capture

        try:
            clock_after = clock_snapshot(rest)
        except (ValueError, OSError):
            clock_after = {'status':'UNAVAILABLE'}
        try:
            summary = audit_capture(store, result['session_id'], audit, clock_after=clock_after)
        except (ValueError, OSError, KeyError) as exc:
            seal(audit/'audit-blocked.json', {'session_id':result['session_id'], 'state':'BLOCKED',
                 'error_type':type(exc).__name__})
            print(f'AUDIT_BLOCKED {audit}', flush=True)
            return 2
        print(json.dumps(summary, ensure_ascii=False), flush=True)
        return 0 if summary['raw_capture_status'] == 'FORMAL_RAW_CAPTURE_COMPLETE' else 2


if __name__ == '__main__':
    raise SystemExit(main())
