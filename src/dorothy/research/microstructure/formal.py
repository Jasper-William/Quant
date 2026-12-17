"""Foreground collection of the two registered swaps on public OKX feeds."""
import argparse
import asyncio
from contextlib import asynccontextmanager, contextmanager
from datetime import datetime
from functools import partial
import json
import os
from pathlib import Path
from queue import Empty, SimpleQueue
import platform
import re
import shutil
import subprocess
from time import monotonic, sleep
from types import SimpleNamespace
from uuid import uuid4

import httpx
import psutil
from websockets.exceptions import InvalidStatus

from ...core import Settings, lock
from ...quant.micro.network import Network, network_code
from ..forward.ledger import private_root
from .capture_policy import (CLOCK_REVIEW_BYTES, CLOCK_REVIEW_FILES, MAX_READER_BATCHES, STAGE2_PRODUCTS, STAGE2_SEGMENT_SECONDS,
                             STAGE2_SESSION, StorageSafetyStop)
from .capture_session import capture_profile, run_capture, seal, verified
from .cli import CONFIG, SAFETY, refresh_rules
from .clock_health import CaptureClock, ClockPolicy, ClockSource, calibrate
from .feed import (AGGREGATED_TRADE, BUSINESS, FORMAL_CHANNELS, PUBLIC, PUBLIC_CHANNELS,
                   TRADE, CaptureSettings, MarketREST, capture, connect, subscriptions, utc_ms)
from .formal_binding import CAPTURE, NETWORK_ROUTE, REHEARSAL, RETRY, RETRY_LINK, load_binding
from .recovery_drill import RecoveryDrill
from .store import SCHEMA, SILVER, Stage2CaptureBudget, Store, canonical, checksum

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
            'status':'OBSERVED'}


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


def ensure_new_capture(collection, capture_name=CAPTURE):
    for path in collection.glob('*/evidence/sessions/*.start.json'):
        if verified(path)['body'].get('provenance',{}).get('capture_name') == capture_name:
            raise ValueError('MM03_FORMAL_CAPTURE_ALREADY_STARTED')


def clock_diagnostic(rest):
    try:
        return clock_snapshot(rest)
    except (ValueError, OSError, httpx.HTTPError, KeyError, IndexError, TypeError) as exc:
        return {'status':'UNAVAILABLE', 'reason':network_code(exc)}


async def retry_instrument_rules(rest, missing, pending):
    while missing:
        await asyncio.sleep(15)
        for symbol in sorted(missing):
            try:
                observation = await asyncio.to_thread(rest.get, 'instrument', symbol)
            except (ValueError, OSError, httpx.HTTPError):
                continue
            pending.put((symbol, observation))
            missing.remove(symbol)


def retry_history(collection, session_id, digest):
    if not re.fullmatch(r'[0-9a-f]{32}',session_id or '') or not re.fullmatch(r'[0-9a-f]{64}',digest or ''):
        raise ValueError('MM03_SUPERSEDED_IDENTITY_REQUIRED')
    matches = list(collection.glob(f'*/evidence/sessions/{session_id}.end.json'))
    if len(matches) != 1:
        raise ValueError('MM03_SUPERSEDED_SESSION_MISSING')
    end = verified(matches[0])
    if (end['sha256'] != digest
            or end['body']['session_id'] != session_id or end['body']['status'] != 'PARTIAL'):
        raise ValueError('MM03_SUPERSEDED_SESSION_MISMATCH')
    audit = matches[0].parents[2]/'audit'
    run = verified(audit/'EXECUTION_MANIFEST.json')['body']
    if run['session_id'] != session_id or run['quality_status'] != 'BLOCKED':
        raise ValueError('MM03_SUPERSEDED_QUALITY_MISMATCH')
    return RETRY_LINK | {'supersedes_session_id':session_id,'superseded_manifest_sha256':end['sha256']}


def check_paper_processes():
    actions = {'paper-run','paper-step','paper-start'}
    for process in psutil.process_iter(['cmdline']):
        arguments = process.info['cmdline'] or ()
        if arguments and Path(arguments[0]).name.startswith(('python','dorothy')) and actions.intersection(arguments):
            raise RuntimeError('MM03_PAPER_PROCESS_ACTIVE')


@contextmanager
def mac_clock_environment():
    if platform.system() != 'Darwin':
        raise RuntimeError('MM03_MAC_CLOCK_REQUIRED')

    def output(*arguments):
        return subprocess.check_output(arguments,text=True,timeout=8)

    if "AC Power" not in output('/usr/bin/pmset','-g','batt'):
        raise RuntimeError('MM03_AC_POWER_UNVERIFIED')
    if not re.search(r'^\s*state = running$',output('/bin/launchctl','print','system/com.apple.timed'),re.M):
        raise RuntimeError('MM03_TIME_SERVICE_UNVERIFIED')
    recent_sync = output('/usr/bin/log','show','--style','compact','--last','45m',
                         '--predicate','process == "timed" AND eventMessage CONTAINS "cmd,T,src,NTP"')
    if not any('cmd,T,src,NTP' in row and 'timed[' in row for row in recent_sync.splitlines()):
        raise RuntimeError('MM03_RECENT_NTP_UNVERIFIED')
    with subprocess.Popen(['/usr/bin/caffeinate','-is','-w',str(os.getpid())],
                          stdin=subprocess.DEVNULL,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL) as power:
        try:
            for _ in range(5):
                owned = [row for row in output('/usr/bin/pmset','-g','assertions').splitlines()
                         if f'pid {power.pid}(caffeinate)' in row]
                if all(any(kind in row for row in owned)
                       for kind in ('PreventUserIdleSystemSleep','PreventSystemSleep')):
                    break
                sleep(.2)
            else:
                raise RuntimeError('MM03_PROCESS_SLEEP_ASSERTIONS_UNVERIFIED')
            yield {'power':'AC','timed_service':'RUNNING','sleep_protection':'PROCESS_ASSERTIONS_VERIFIED',
                   'sleep_assertion_pid':power.pid,'recent_ntp_observed':True,'paper':'NO_ACTIVE_PROCESS'}
        finally:
            if power.poll() is None:
                power.terminate()


def public_clock_calibration(rest, source, policy, anchor=None):
    def wait_for_public_rate_limit():
        rest.wait(max(0,rest.next_call-rest.clock()))

    # Keep the public TLS session open across samples. Exclude local throttling from RTT.
    with rest:
        return calibrate(rest,source,policy,anchor,before_sample=wait_for_public_rate_limit)


async def monitor_calibration(rest, session_clock):
    while True:
        await asyncio.sleep(session_clock.policy.recalibrate_seconds)
        try:
            recent = await asyncio.to_thread(public_clock_calibration,rest,session_clock.source,
                                             session_clock.policy,session_clock)
            session_clock.update(recent)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            # Never die silently with the clock still TRUSTED: latch
            # CLOCK_CALIBRATION_UNAVAILABLE (the quality gate then
            # necessarily blocks) and leave an anomaly record for the end
            # manifest. Latching is irreversible, so further recalibration
            # cannot restore trust; stop instead of spamming anomalies.
            session_clock.record_calibration_failure(exc)
            return


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--retry-01',action='store_true')
    parser.add_argument('--qualification-rehearsal',action='store_true',
                        help='qualification trial: explicit rehearsal mode, '
                             'allowed before the MM03-A validation trigger; '
                             'never formal capture evidence')
    parser.add_argument('--trigger-record',type=Path,
                        help='ledger validation trigger record '
                             '(default: registry/rulings/mm03a-v1.1.0-validation-trigger.json)')
    parser.add_argument('--supersedes-session-id')
    parser.add_argument('--supersedes-manifest-sha256')
    parser.add_argument('--clock-guard-ms',type=int,default=500)
    parser.add_argument('--release-sha', required=True)
    parser.add_argument('--runner-sha256', required=True)
    parser.add_argument('--protocol-file', type=Path, required=True)
    parser.add_argument('--protocol-sha256', required=True)
    parser.add_argument('--settings-home', type=Path, required=True)
    parser.add_argument('--historical-sessions', type=Path)
    parser.add_argument('--historical-session-id')
    parser.add_argument('--historical-manifest-sha256')
    args = parser.parse_args(argv)
    capture_name = REHEARSAL if args.qualification_rehearsal else RETRY if args.retry_01 else CAPTURE
    repo = CONFIG.parents[2]
    try:
        if args.retry_01 and args.qualification_rehearsal:
            raise ValueError('MM03_REHEARSAL_RETRY_CONFLICT')
        verify_revision(repo, args.release_sha)
        binding = load_binding(args.protocol_file,args.protocol_sha256,CONFIG,revision=args.release_sha,
                               runner=__file__,runner_digest=args.runner_sha256,raw_allowed=not any(SAFETY.values()),
                               trigger_record=args.trigger_record,
                               require_trigger=not args.qualification_rehearsal)
    except (ValueError, RuntimeError) as exc:
        print(json.dumps({'state':'BLOCKED','reason':str(exc)},ensure_ascii=False),flush=True)
        return 2
    history = historical_reference(args.historical_sessions, args.historical_session_id, args.historical_manifest_sha256)
    storage = Settings(home=args.settings_home, load_secrets=False).storage.resolve(strict=True)
    check_other_collectors()
    network = Network(proxy_mode='system', allow_direct_fallback=True)
    connector = partial(connect, network=network)
    rest = MarketREST(network=network)
    capture_config = CaptureSettings(queue_size=1024, batch_size=64)
    config = capture_profile(capture_config,STAGE2_SESSION,STAGE2_PRODUCTS,FORMAL_CHANNELS,STAGE2_SEGMENT_SECONDS)
    fingerprints = {'config_sha256': checksum(canonical(config)),
                    'schema_fingerprint': checksum(canonical({key:str(value) for key,value in SILVER.items()}))}
    collection = private_root(storage/'aletheia-v513-formal', create=True)
    folder = private_root(collection/uuid4().hex, create=True)
    audit = private_root(folder/'audit', create=True)
    store = Store(folder/'evidence', create=True)
    denied = []
    try:
        return _formal_capture(args, capture_name=capture_name, binding=binding, history=history,
                               storage=storage, collection=collection, network=network,
                               connector=connector, rest=rest, capture_config=capture_config,
                               config=config, fingerprints=fingerprints, folder=folder,
                               audit=audit, store=store, denied=denied)
    except Exception as exc:
        # Fail-closed gate failures (macOS environment, paper process,
        # duplicate capture, disk floor, rule refresh) seal BLOCKED
        # evidence and return 2 instead of crashing unsealed (P2-3).
        # Anything after a preflight (PASS or BLOCKED) is sealed re-raises.
        if (audit/'preflight.json').exists():
            raise
        seal(audit/'preflight.json', {'state':'BLOCKED','reason':str(exc),
                                      'error_type':type(exc).__name__,**NETWORK_ROUTE})
        print(f'BLOCKED {audit}', flush=True)
        return 2


def _formal_capture(args, *, capture_name, binding, history, storage, collection, network,
                    connector, rest, capture_config, config, fingerprints, folder, audit,
                    store, denied):
    session_clock = None
    with lock(SimpleNamespace(storage=storage), name='aletheia-v513-formal-okx'), \
            mac_clock_environment() as system:
        check_paper_processes()
        check_other_collectors()
        ensure_new_capture(collection,capture_name)
        retry = retry_history(collection,args.supersedes_session_id,args.supersedes_manifest_sha256) if args.retry_01 else {}
        if shutil.disk_usage(collection).free < STAGE2_SESSION.free_bytes:
            raise RuntimeError('STAGE2_DISK_FREE_FLOOR')

        async def runtime(consume, **options):
            start = monotonic()
            signalled = options['should_stop']
            options['should_stop'] = lambda: bool(denied) or signalled()
            missing = STAGE2_PRODUCTS - rules.keys()
            pending = SimpleQueue()
            recovered_rules, rejected_rules = {}, []

            def write(frames):
                while True:
                    try:
                        symbol, observation = pending.get_nowait()
                    except Empty:
                        break
                    try:
                        recovered_rules[symbol] = consume.record_rule(symbol, observation)
                    except StorageSafetyStop:
                        raise
                    except (ValueError, KeyError):
                        rejected_rules.append(symbol)
                return consume(frames)

            tasks = []
            if missing:
                tasks.append(asyncio.create_task(retry_instrument_rules(rest,missing,pending)))
            tasks.append(asyncio.create_task(monitor_calibration(MarketREST(network=network),session_clock)))
            try:
                result = await capture(write if missing else consume, **options)
            finally:
                for task in tasks:
                    task.cancel()
                await asyncio.gather(*tasks,return_exceptions=True)
            return result | {'elapsed_monotonic_seconds': monotonic()-start,
                             'provider_denials': denied.copy(), 'recovered_rule_receipts':recovered_rules,
                             'rejected_rule_refreshes':rejected_rules}

        @asynccontextmanager
        async def routed(url):
            try:
                async with connector(url) as socket:
                    yield socket
            except InvalidStatus as exc:
                if exc.response.status_code in (403, 451):
                    denied.append(exc.response.status_code)
                raise

        with store.writer():
            reserve = {'audit_files':CLOCK_REVIEW_FILES,'audit_bytes':CLOCK_REVIEW_BYTES}
            budget = Stage2CaptureBudget(store.root,60,**reserve)
            if reason := budget.stop_reason():
                seal(audit/'preflight.json', {'state':'BLOCKED', 'reason':reason} | NETWORK_ROUTE)
                print(f'BLOCKED {audit}', flush=True)
                return 2
            rules, errors = refresh_rules(store, rest, STAGE2_PRODUCTS)
            # P0-1 unified guard: every formal entry, retry or not, must
            # pass multi-sample calibration and construct a TRUSTED
            # CaptureClock before any formal session can start. Any failure
            # -- policy out of range (P2-3), calibration transport error,
            # untrusted/stale clock, missing rule evidence, or (retry only)
            # outside the MM03-A validation window -- seals BLOCKED
            # preflight evidence and returns 2 without entering run_capture
            # or producing a session. --retry-01 keeps only its window and
            # binding semantics; the guard itself has no exception entry.
            clock = None
            try:
                source = ClockSource()
                policy = ClockPolicy(max_error_ms=args.clock_guard_ms)
                clock = public_clock_calibration(rest,source,policy)
                session_clock = CaptureClock(source,policy,clock)
                if errors or set(rules) != STAGE2_PRODUCTS:
                    raise ValueError('MM03_PUBLIC_RULE_EVIDENCE_UNAVAILABLE')
                if args.retry_01:
                    dates = binding['windows']['Validation']
                    start = session_clock.utc_ms(session_clock.anchor)
                    epoch = lambda key: int(datetime.fromisoformat(dates[key]).timestamp()*1000)
                    if not epoch('start_utc') <= start <= epoch('end_utc_exclusive')-STAGE2_SESSION.seconds*1000:
                        raise ValueError('MM03_RETRY_OUTSIDE_VALIDATION')
                session_clock.sample(poll=True)
                if session_clock.status != 'TRUSTED':
                    raise ValueError('formal clock changed before capture start')
            except Exception as exc:
                seal(audit/'preflight.json',{'state':'BLOCKED','reason':str(exc),
                                            'error_type':type(exc).__name__,'clock':clock,
                                            'system':system,**NETWORK_ROUTE})
                print(f'BLOCKED {audit}',flush=True)
                return 2
            store.clock = session_clock.availability_ms
            provenance = fingerprints | {
                'exchange':'OKX', 'release_commit':args.release_sha,
                'runner_sha256':binding['runner_sha256'], 'schema':SCHEMA,
                'reader_max_batches':MAX_READER_BATCHES, 'frozen_protocol_sha256':checksum(CONFIG.read_bytes()),
                'device':{'system':platform.system(), 'architecture':platform.machine(),
                          'macos':platform.mac_ver()[0], 'python':platform.python_version()},
                'historical_reference':history, 'clock_preflight':clock,
                'capture_name':capture_name, 'protocol_binding':binding, **retry,
                'capture_mode':'QUALIFICATION_REHEARSAL' if capture_name==REHEARSAL else 'FORMAL',
                **NETWORK_ROUTE,
                'trading':SAFETY, 'capture_config':config, 'system_preflight':system,
                'timestamp_rules':{'event':'provider UTC epoch milliseconds',
                    'receive':'monotonic anchored UTC with raw wall and calibration evidence',
                    'available':'verified batch receipt time',
                    'window':'start inclusive, end exclusive'},
                'file_layout':{'pending_inventory':'sealed receipts and segment references',
                    'paths':['bronze', 'silver', 'receipts', 'rules', 'sessions']},
            }
            seal(audit/'preflight.json', {'state':'PASS', 'provenance':provenance})
            print(f'COLLECTING {folder}', flush=True)
            result = run_capture(store, rules=rules, errors=errors, network=network,
                seconds=STAGE2_SESSION.seconds, products=STAGE2_PRODUCTS, channels=FORMAL_CHANNELS,
                cfg=capture_config, limits=STAGE2_SESSION, provenance=provenance,
                connector=routed, capture_run=runtime, segment_observer=segment_update,
                capture_clock=session_clock,drill=RecoveryDrill())
        from .formal_audit import audit_capture

        clock_after = clock_diagnostic(rest)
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
