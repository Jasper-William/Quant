import json
from datetime import date, datetime, timezone
from pathlib import Path

from .portfolio import stress
from .research import Protocol, overview, replay
from .store import Ledger, ledger_path


def add_parser(root):
    sub = root.add_parser('micro', help='隔离 Micro Quant 模拟和研究').add_subparsers(dest='action', required=True)
    for action in ('configure', 'start', 'rule', 'quote', 'reserve', 'allocate', 'rebalance', 'funding'):
        command = sub.add_parser(action)
        command.add_argument('id', help='幂等请求 ID')
        command.add_argument('json_file', type=Path)
    for action in ('pause', 'resume', 'close', 'end', 'tick'):
        sub.add_parser(action).add_argument('id')
    for action in ('report', 'status', 'events'):
        sub.add_parser(action).add_argument('--session')
    sub.add_parser('validate')
    sub.add_parser('migrate').add_argument('--apply', action='store_true')
    play = sub.add_parser('replay')
    play.add_argument('protocol', type=Path)
    play.add_argument('snapshot', type=Path)
    sub.add_parser('stress-test').add_argument('json_file', type=Path)
    archives = sub.add_parser('audit-archives')
    archives.add_argument('directory', type=Path)
    archives.add_argument('manifest', type=Path)
    archives.add_argument('day', type=date.fromisoformat)
    live = sub.add_parser('paper-step')
    live.add_argument('id')
    live.add_argument('instrument', choices=('BINANCE:SPOT:BTCUSDT','BINANCE:SPOT:ETHUSDT'))
    live.add_argument('--protocol', required=True, type=Path)
    live.add_argument('--snapshot', required=True, type=Path)
    loop = sub.add_parser('paper-run')
    loop.add_argument('instruments', nargs='+', choices=('BINANCE:SPOT:BTCUSDT','BINANCE:SPOT:ETHUSDT'))
    loop.add_argument('--protocol', required=True, type=Path)
    loop.add_argument('--snapshot', required=True, type=Path)
    loop.add_argument('--allocation', type=Path)
    loop.add_argument('--interval', type=int, default=5)
    loop.add_argument('--max-cycles', type=int)


def read(path, maximum=65536):
    with path.open('rb') as source:
        data = source.read(maximum+1)
    if len(data) > maximum:
        raise ValueError('输入文件超出大小限制')
    return data


def dispatch(settings, args):
    ledger = Ledger(ledger_path(settings))
    if args.action == 'migrate':
        return ledger.migrate(apply=args.apply)
    if args.action == 'validate':
        return ledger.validate()
    if args.action in {'replay', 'paper-step', 'paper-run'}:
        source = read(args.snapshot, 16*1024*1024)
        result = replay(Protocol.model_validate_json(read(args.protocol)), source)
        if args.action == 'replay':
            return result
        from .live import run, step
        if args.action == 'paper-step':
            return step(ledger, args.id, args.instrument, result)
        return run(ledger, args.instruments, result, interval=args.interval, max_cycles=args.max_cycles,
                   read_allocation=lambda: json.loads(read(args.allocation)) if args.allocation else None)
    if args.action == 'audit-archives':
        from .archives import period_report
        return period_report(args.directory, json.loads(read(args.manifest)), args.day)
    if args.action == 'stress-test':
        return stress(**json.loads(read(args.json_file)))
    if args.action in {'status', 'report'}:
        result = overview(ledger.read(args.session), at=None if args.session else datetime.now(timezone.utc))
        if args.action == 'report':
            result['history'] = [overview(state)['performance'] for state in ledger.sessions()]
        return result
    if args.action == 'events':
        return ledger.events(args.session)
    if args.action == 'quote':
        state = ledger.read()
        if state.account and state.account.config.evidence == 'PUBLIC' and state.session and state.session.config.purpose == 'PAPER':
            raise ValueError('公开行情实时会话使用已对账的 paper-step')
    body = json.loads(read(args.json_file)) if hasattr(args, 'json_file') else {}
    state, flows, duplicate = ledger.command(args.id, args.action, body)
    return overview(state) | {'flows': flows, 'duplicate': duplicate}
