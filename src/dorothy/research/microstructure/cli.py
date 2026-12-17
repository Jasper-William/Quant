"""Bounded, foreground-only controls and shared read-only Terminal status."""
import asyncio
from functools import partial
from collections import Counter
from datetime import datetime, timedelta
import json
from pathlib import Path
import shutil
import subprocess
from uuid import uuid4

import httpx

from ... import __version__
from ...quant.micro.okx import PRODUCTS
from ...quant.micro.capital_policy import summary as policy_summary
from ...quant.micro.network import NetworkFailure, load_network
from .analytics import CANDIDATES
from .bars import INTERVALS, compare_native
from .capture_policy import MAX_READER_BATCHES, ORDINARY_SESSION, STAGE2_SESSION
from .events import Normalizer
from .feed import PUBLIC_CHANNELS, TRADE, CaptureSettings, MarketREST, Recovery, capture, connect, probe_websocket, utc_ms
from .paper import ACCOUNTS, Order, Paper, capital, maker, taker
from .research import evaluate_registration, gold, replay_events, seal_sample_window, settled_funding
from .statistics import EXPLORATORY, register, registry
from .store import CaptureBudget, Store, byte_budget, canonical, put, read

CONFIG = Path(__file__).resolve().parents[4] / 'configs' / 'v5.1' / 'protocol.json'
SAFETY = {name: False for name in ('LIVE_TRADING_ENABLED', 'REAL_ORDER_ENDPOINTS_ENABLED',
                                   'PRIVATE_ACCOUNT_API_ENABLED', 'WITHDRAWAL_ENABLED', 'MARGIN_ENABLED',
                                   'AUTOMATIC_LEVERAGE_ENABLED', 'PRODUCTION_DEPLOYMENT_ENABLED')}


def default_root(home=None):
    return (Path(home) if home is not None else CONFIG.parents[2]) / '.runtime' / 'v51-microstructure'


def epoch(text):
    value = datetime.fromisoformat(text)
    if value.utcoffset() != timedelta(0):
        raise ValueError('use an explicit UTC offset')
    return int(value.timestamp() * 1000)


def interval_seconds(value):
    named = {'5s':5,'1m':60,'5m':300,'15m':900}
    return named[value] if value in named else int(value)


def add_parser(parent):
    parser = parent.add_parser('microstructure', help='V5.1 独立短周期研究')
    parser.add_argument('--root', type=Path, default=default_root())
    parser.add_argument('--network-config', type=Path)
    parser.add_argument('--proxy-mode', choices=('disabled','explicit','system'))
    sub = parser.add_subparsers(dest='micro_action', required=True)
    for name in ('status', 'health', 'factors', 'paper-report', 'report', 'paper-stop',
                 'network', 'test-rest', 'test-websocket', 'capital-policy'):
        sub.add_parser(name)
    sub.add_parser('stage2-preflight', help='只读显示阶段二限制与本机磁盘状态')
    p = sub.add_parser('calibrate-clock', help='正式时钟校准，写证据 JSON（TRUSTED 且 |offset|<=500ms 才退出 0）')
    p.add_argument('--max-attempts', type=int, default=15,
                   help='最大总尝试次数（整轮校准次数，非额外重试），默认 15')
    p.add_argument('--retry-interval', type=float, default=2.0,
                   help='尝试间隔秒数，默认 2')
    p.add_argument('--timeout', type=float,
                   help='网络超时秒数（connect/read/write/pool 同值，0.1-30）；默认沿用网络配置')
    p.add_argument('--output', type=Path,
                   help='证据 JSON 路径；默认 $HOME/aletheia-calibration-<UTC日期>.json')
    p = sub.add_parser('instruments')
    p.add_argument('--refresh', action='store_true')
    p = sub.add_parser('capture', help='限时前台公共数据采集，Ctrl-C 停止')
    p.add_argument('--seconds', type=float, default=30)
    p.add_argument('--max-frames', type=int, default=50000)
    p = sub.add_parser('capture-session', help='有界公共行情会话，前台运行')
    p.add_argument('--minutes', type=int, choices=range(1, ORDINARY_SESSION.seconds//60 + 1), required=True)
    p.add_argument('--segment-seconds', type=int, choices=range(1,121), default=120)
    p.add_argument('--queue-size',type=int,default=512)
    p.add_argument('--batch-size',type=int,default=64)
    p.add_argument('--storage-mib',type=int,default=2048)
    p.add_argument('--max-frames', type=int, default=1800000)
    p.add_argument('--product', choices=sorted(PRODUCTS), action='append')
    p.add_argument('--channel', choices=(*PUBLIC_CHANNELS,TRADE), action='append')
    sub.add_parser('session-status').add_argument('--id')
    sub.add_parser('session-stop').add_argument('id')
    p = sub.add_parser('archive', help='有界下载，历史资料均为 PIT_UNPROVEN')
    p.add_argument('--symbol', choices=sorted(PRODUCTS), required=True)
    p.add_argument('--kind', choices=('history-trades', 'trade', 'book', 'oi', 'funding'), required=True)
    p.add_argument('--bar', choices=('1s','1m','5m','15m'), default='1m')
    p.add_argument('--cursor')
    p = sub.add_parser('build-bars')
    p.add_argument('--interval', type=interval_seconds, choices=INTERVALS, required=True)
    for field in ('start', 'end', 'as-of'):
        p.add_argument('--'+field, required=True, type=epoch)
    p.add_argument('--compare-native', action='store_true')
    p = sub.add_parser('preregister')
    p.add_argument('--code', required=True)
    p = sub.add_parser('evaluate')
    p.add_argument('registration')
    p.add_argument('--as-of', type=epoch, required=True)
    p = sub.add_parser('study-window')
    p.add_argument('registration')
    for field in ('start', 'end', 'as-of'):
        p.add_argument('--'+field, required=True, type=epoch)
    p = sub.add_parser('paper-start')
    p.add_argument('--code', required=True)
    funding = p.add_mutually_exclusive_group(required=True)
    funding.add_argument('--virtual-usdt')
    funding.add_argument('--capital-cny')
    p.add_argument('--usdt-per-cny')
    p.add_argument('--fx-source')
    p.add_argument('--fx-at', type=epoch)
    p = sub.add_parser('capital')
    p.add_argument('--symbol', choices=sorted(PRODUCTS), required=True)
    p.add_argument('--rule', required=True)
    p.add_argument('--price')
    p.add_argument('--virtual-cny')
    p.add_argument('--venue-min-notional',default='0')
    p.add_argument('--available-usdt')
    p.add_argument('--usdt-per-cny')
    p.add_argument('--fx-source')
    p.add_argument('--fx-at', type=epoch)
    p = sub.add_parser('replay')
    p.add_argument('--symbol', choices=sorted(PRODUCTS), required=True)
    p.add_argument('--side', choices=('buy','sell'), required=True)
    p.add_argument('--method', choices=('taker','maker'), default='taker')
    p.add_argument('--native', required=True)
    p.add_argument('--decision', type=epoch, required=True)
    p.add_argument('--latency-ms', type=int, default=100)
    p.add_argument('--rule', required=True)
    p.add_argument('--paper-account', choices=ACCOUNTS)
    p = sub.add_parser('paper-funding')
    p.add_argument('--symbol', choices=('BTC-USDT-SWAP','ETH-USDT-SWAP'), required=True)
    p.add_argument('--settled-at', type=epoch, required=True)


def read_results(store):
    snapshots = {}
    study = None
    for path in store.folder('gold').glob('*.json'):
        value = json.loads(read(store.folder('gold'), '.json', path.stem))
        if 'interval' not in value:
            if study is None or value['as_of_ms'] > study['as_of_ms']:
                study = value | {'snapshot': path.stem}
            continue
        period = value['interval']
        if period not in snapshots or value['as_of_ms'] > snapshots[period]['as_of_ms']:
            snapshots[period] = value | {'snapshot': path.stem}
    return snapshots, study


def status(root, *, symbol='BTC-USDT-SWAP', interval=5):
    base = {'status': 'NO_DATA', 'version': __version__, 'safety': SAFETY, 'scheduled': False, 'markets': sorted(PRODUCTS),
            'factors': list(CANDIDATES), 'bars': [], 'features': [], 'beta': [], 'books': {},
            'coverage': {}, 'feed': {}, 'basis': {}, 'research_status': 'DATA_BLOCKED',
            'capital_status': 'CAPITAL_INPUTS_BLOCKED', 'fee_status': 'FEE_RATE_UNVERIFIED',
            'paper': {'status': 'NOT_STARTED'}, 'study': None}
    if not root.exists():
        return base
    try:
        store = Store(root)
        receipts = store.receipts()
        snapshots, study = read_results(store)
        selected = snapshots.get(interval, {})
        betas = snapshots.get(60, selected)
        counts = Counter()
        for _, item in receipts:
            counts.update(item['statuses'])
        feed = {}
        for event in store.events(start_ms=max((row['available_ms'] for _, row in receipts[-1:]), default=0)-15000):
            if not event.get('symbol'):
                continue
            fields = feed.setdefault(event['symbol'], {})
            fields[event['channel']] = {key: event[key] for key in ('status','event_ms','received_ms','available_ms')}
            fields[event['channel']]['lag_ms'] = event['received_ms'] - event['event_ms']
        feed_state = ('AVAILABLE' if counts['VERIFIED'] else
                      'CAPTURE_BLOCKED' if counts['DISCONNECTED'] or counts['SUBSCRIPTION_ERROR']
                      else 'NO_DATA')
        return base | {'status': feed_state, 'coverage': dict(counts),
                       'batches': len(receipts), 'snapshot': selected.get('snapshot'), 'feed': feed,
                       'bars': selected.get('bars', {}).get(symbol, [])[-150:], 'books': selected.get('books', {}),
                       'features': selected.get('features', []), 'beta': betas.get('beta', []),
                       'basis': selected.get('basis', {}), 'study': study,
                       'research_status': study['status'] if study else 'DATA_BLOCKED',
                       'paper': Paper(store).report() if (store.folder('paper')/'evidence.sqlite3').exists()
                       else base['paper']}
    except (OSError, ValueError, KeyError, RuntimeError):
        return base | {'status': 'EVIDENCE_BLOCKED'}


def refresh_rules(store, rest, products=PRODUCTS):
    values, errors = {}, {}
    for symbol in sorted(products):
        for attempt in range(2):
            try:
                observed = rest.get('instrument', symbol)
                values[symbol] = store.save_rule(symbol, observed)
                errors.pop(symbol, None)
                break
            except (ValueError, OSError, httpx.HTTPError, KeyError) as exc:
                errors[symbol] = str(exc) if isinstance(exc, NetworkFailure) else type(exc).__name__
                if not isinstance(exc, NetworkFailure) or errors[symbol] in {
                    'PROXY_NOT_CONFIGURED','PROXY_CONFIG_INVALID','TLS_VERIFY_FAILED'
                }:
                    break
    return values, errors


def rule_summary(rule):
    return {key: str(getattr(rule,key)) for key in ('symbol','multiplier','tick','lot','minimum','digest','receipt_ms')}


def rest_probe(network):
    from .events import Rule
    results = {}
    client = MarketREST(network=network)
    for symbol in sorted(PRODUCTS):
        try:
            observed = client.get('instrument', symbol)
            if len(observed.rows) != 1:
                raise ValueError('instrument response is ambiguous')
            Rule.from_row(symbol, observed.rows[0], receipt_ms=int(observed.received.timestamp() * 1000),
                          digest=observed.digest)
            results[symbol] = 'REST_PROXY_OK' if network.route('rest') else 'DIRECT_OK'
        except (ValueError, OSError, httpx.HTTPError, KeyError) as exc:
            results[symbol] = str(exc) if isinstance(exc, NetworkFailure) else type(exc).__name__
    return {'ok': all(result in {'REST_PROXY_OK','DIRECT_OK'} for result in results.values()),
            'network': network.diagnostic(), 'products': results}


def check_revision(expected):
    repo = CONFIG.parents[2]
    head = subprocess.check_output(['git', 'rev-parse', 'HEAD'], cwd=repo, text=True).strip()
    diff = subprocess.check_output(['git','status','--porcelain','--untracked-files=all','--',
                                    'src/dorothy/research/microstructure','configs/v5.1'],
                                   cwd=repo, text=True)
    if head != expected or diff:
        raise ValueError('registration requires the current checked-in code and protocol')


def dispatch(args):
    mode = args.micro_action
    spec = json.loads(CONFIG.read_bytes())
    root = args.root.absolute()
    if mode == 'stage2-preflight':
        parent = next(path for path in (root, *root.parents) if path.exists())
        free = shutil.disk_usage(parent).free
        return {'profile':STAGE2_SESSION.name, 'status':'BLOCKED_PENDING_ROUTE_HISTORICAL_MANIFEST_AND_START',
                'phase2_seconds':STAGE2_SESSION.seconds, 'ordinary_max_seconds':ORDINARY_SESSION.seconds,
                'directory_max_bytes':STAGE2_SESSION.bytes, 'disk_min_free_bytes':STAGE2_SESSION.free_bytes,
                'directory_max_files':STAGE2_SESSION.max_files, 'ordinary_max_files':ORDINARY_SESSION.max_files,
                'reader_max_batches':MAX_READER_BATCHES,
                'disk_free_bytes':free, 'disk_free_satisfies_floor':free>=STAGE2_SESSION.free_bytes,
                'paper_started':False, 'safety':SAFETY}
    if mode in {'status', 'report'}:
        return status(root)
    if mode == 'capital-policy':
        return policy_summary()
    if mode == 'factors':
        return {'formal': registry(spec), 'exploratory': list(EXPLORATORY), 'research_status': 'DATA_BLOCKED'}
    network = (load_network(path=args.network_config, overrides={
                   'proxy_mode': args.proxy_mode,
                   'allow_direct_fallback': True if mode == 'calibrate-clock' else None,
                   **({field: getattr(args, 'timeout', None) for field in
                       ('connect_timeout', 'read_timeout', 'write_timeout', 'pool_timeout')}
                      if mode == 'calibrate-clock' else {})})
               if mode in {'network', 'test-rest', 'test-websocket', 'capture', 'capture-session', 'archive', 'paper-funding', 'calibrate-clock'}
               or (mode == 'instruments' and args.refresh) or (mode == 'build-bars' and args.compare_native)
               else None)
    if mode == 'network':
        return network.diagnostic()
    if mode == 'test-websocket':
        return asyncio.run(probe_websocket(network))
    if mode == 'test-rest':
        return rest_probe(network)
    if mode == 'calibrate-clock':
        from .calibration import calibrate_clock
        return calibrate_clock(network=network, max_attempts=args.max_attempts,
                               retry_interval=args.retry_interval, output=args.output)
    create = mode in {'capture', 'capture-session', 'instruments', 'preregister', 'archive', 'paper-start'}
    if create and root == default_root():
        root.parent.mkdir(mode=0o700, exist_ok=True)
    store = Store(root, create=create)
    if mode == 'health':
        return store.verify() | {'bytes': byte_budget(root), 'safety': SAFETY, 'scheduled': False}
    if mode == 'paper-report':
        return status(root)['paper']
    if mode == 'instruments':
        if args.refresh:
            with store.writer():
                rules, errors = refresh_rules(store, MarketREST(network=network))
            return {'instruments': [rule_summary(rule) for rule in rules.values()], 'errors': errors}
        return [rule_summary(store.rule(path.stem)) for path in store.folder('rules').glob('*.json')
                if len(path.stem) == 64]
    if mode in {'session-status', 'session-stop'}:
        from .capture_session import inspect_session, stop_session
        return inspect_session(store,args.id) if mode=='session-status' else stop_session(store,args.id)
    if mode == 'capture-session':
        from .capture_session import run_capture
        products = set(args.product or PRODUCTS)
        with store.writer():
            rules, errors = refresh_rules(store,MarketREST(network=network),products)
            return run_capture(store,rules=rules,errors=errors,network=network,products=products,
                               channels=args.channel or (*PUBLIC_CHANNELS,TRADE),seconds=args.minutes*60,
                               segment_seconds=args.segment_seconds,max_frames=args.max_frames,
                               cfg=CaptureSettings(queue_size=args.queue_size,batch_size=args.batch_size),
                               capacity=args.storage_mib*1024**2)
    if mode == 'capture':
        with store.writer():
            rules, errors = refresh_rules(store, MarketREST(network=network))
            recovery = Recovery()
            normalize = Normalizer(rules,recovery=recovery)
            budget = CaptureBudget(store.root)
            captures = asyncio.run(capture(lambda frames: store.batch(frames, normalize,budget=budget), seconds=args.seconds,
                                           receipt_id=uuid4().hex, max_frames=args.max_frames,
                                           connector=partial(connect, network=network),
                                           proxy_mode=network.proxy_mode, recovery=recovery))
        return {'rules': [rule_summary(rule) for rule in rules.values()], 'errors': errors,
                'capture': captures, 'integrity': store.verify(), 'safety': SAFETY}
    if mode == 'archive':
        data = MarketREST(network=network).get(args.kind, args.symbol, cursor=args.cursor, bar=args.bar)
        value = {'symbol': args.symbol, 'kind': args.kind, 'source': data.source, 'raw_sha': data.digest,
                 'received': data.received.isoformat(), 'status': 'PIT_UNPROVEN', 'raw': data.payload.decode()}
        with store.writer():
            byte_budget(root)
            key = put(store.folder('rules'), '.historical.json', canonical(value))
        return {'archive': key, 'status': value['status'], 'count': len(data.rows)}
    if mode == 'capital':
        rule = store.rule(args.rule)
        if rule.symbol != args.symbol:
            raise ValueError('rule instrument mismatch')
        def fx():
            return {'usdt_per_cny': args.usdt_per_cny, 'source': args.fx_source, 'observed_ms': args.fx_at}
        return capital(rule, price=args.price, cny=args.virtual_cny, now_ms=utc_ms(),
                       fx=fx() if all((args.usdt_per_cny, args.fx_source, args.fx_at)) else None,
                       venue_min_notional=args.venue_min_notional,available_usdt=args.available_usdt)
    if mode == 'build-bars':
        with store.writer():
            byte_budget(root)
            key, data = gold(store,spec,start=args.start,end=args.end,as_of=args.as_of,interval=args.interval)
        summary = {symbol: dict(Counter(row['status'] for row in values)) for symbol, values in data['bars'].items()}
        cross_check = {}
        if args.compare_native and args.interval in (60, 300, 900):
            client = MarketREST(network=network)
            for symbol in sorted(PRODUCTS):
                response = client.get('trade', symbol, cursor=args.end, bar=f'{args.interval//60}m')
                cross_check[symbol] = compare_native(data['bars'][symbol], response.rows)
        return {'snapshot':key,'coverage':summary,'status':data['status'],'cross_check':cross_check}
    if mode == 'preregister':
        check_revision(args.code)
        with store.writer():
            key = register(store,spec,code_sha=args.code,recorded_ms=utc_ms())
        return {'registration':key,'status':'REGISTERED_NOT_STARTED'}
    if mode == 'evaluate':
        with store.writer():
            byte_budget(root)
            key, report = evaluate_registration(store,args.registration,as_of=args.as_of)
        return report | {'snapshot':key}
    if mode == 'study-window':
        with store.writer():
            byte_budget(root)
            key, item = seal_sample_window(store,args.registration,start=args.start,end=args.end,as_of=args.as_of)
        return {'sample':key,'rows':len(item['rows']),'status':item['status']}
    if mode == 'paper-start':
        check_revision(args.code)
        with store.writer():
            path = store.folder('paper')/'evidence.sqlite3'
            fx = {'usdt_per_cny':args.usdt_per_cny,'source':args.fx_source,'observed_ms':args.fx_at}
            return Paper(store,create=not path.exists()).start(capital_usdt=args.virtual_usdt,code_sha=args.code,
                    now_ms=utc_ms(),tier_cny=args.capital_cny,fx=fx if all(fx.values()) else None)
    if mode == 'paper-stop':
        return Paper(store).stop(now_ms=utc_ms())
    if mode == 'paper-funding':
        with store.writer():
            outcomes = settled_funding(args.symbol,store=store,client=MarketREST(network=network))
            for event in outcomes:
                if event['settled_ms'] == args.settled_at:
                    from .research import timed_book
                    events = replay_events(store,args.symbol,args.settled_at,end=args.settled_at)
                    mark = timed_book(events,args.symbol,args.settled_at,cut_ms=args.settled_at)
                    if mark:
                        row = Paper(store).settle(event,now_ms=utc_ms(),mark=mark['price'])
                        return {'status':'RECORDED' if row else 'NO_POSITION','event':row}
        return {'status':'FUNDING_DATA_BLOCKED'}
    events = replay_events(store,args.symbol,args.decision,end=args.decision+30000)
    order = Order(args.symbol,args.side,args.native,args.decision,args.latency_ms)
    rule = store.rule(args.rule)
    outputs = {name: {'fill': (taker(events,order,rule,fee_bps=fees['taker']) if args.method == 'taker'
                              else maker(events,order,rule,fee_bps=fees['maker']))}
               for name, fees in spec['fee_scenarios_bps'].items()}
    if args.paper_account:
        evidence = {'events': sorted({event['receipt'] for event in events}), 'rule': args.rule,
                    'order': {'symbol': args.symbol, 'side': args.side, 'native': args.native,
                              'method': args.method, 'account': args.paper_account,
                              'decision_ms': args.decision, 'latency_ms': args.latency_ms}}
        with store.writer():
            byte_budget(root)
            key = put(store.folder('gold'), '.replay', canonical(evidence))
            row = Paper(store).append('replay-'+key,order,outputs['stress']['fill'],
                                      account=args.paper_account,now_ms=utc_ms(),evidence=key)
        outputs['paper'] = row
    return {'mode':'PAPER','scenarios':outputs,'safety':SAFETY}
