from datetime import date, datetime

from .config import INTERVALS, load_config, selections, study_dates


def add_parser(root):
    parser = root.add_parser('factor', help='BTC/USDT 因子计算与时间序列研究')
    parser.add_argument('--config', help='因子 TOML，默认 config/factors.toml')
    actions = parser.add_subparsers(dest='action', required=True)
    for name in ('list', 'calculate', 'inspect', 'validate', 'preregister', 'evaluate', 'report'):
        command = actions.add_parser(name)
        if name != 'report':
            command.add_argument('--interval', choices=INTERVALS, default='1d')
        if name in ('inspect', 'validate', 'preregister', 'evaluate'):
            command.add_argument('--snapshot', help='Gold 快照 SHA256，省略取最新')
        if name in ('list', 'calculate'):
            command.add_argument('--factor', action='append', help='按实例名选择，可重复')
        if name in ('calculate', 'preregister', 'evaluate'):
            command.add_argument('--momentum-study', action='store_true', help='使用固定参数的首轮动量实验')
        if name == 'calculate':
            command.add_argument('--start', type=date.fromisoformat)
            command.add_argument('--end', type=date.fromisoformat)
            command.add_argument('--as-of', type=datetime.fromisoformat, help='UTC 已收盘截止时刻')
            command.add_argument('--rebuild', action='store_true', help='完整重算并核对已有快照')
        if name == 'preregister':
            command.add_argument('--hypothesis', required=True)
        if name in ('preregister', 'evaluate'):
            for freq in INTERVALS:
                command.add_argument(f'--snapshot-{freq}', help=f'动量实验固定 {freq} 快照')
        if name == 'inspect':
            command.add_argument('--limit', type=int, default=0, help='最近观测行数，0 为仅查看清单')
        if name == 'report':
            command.add_argument('--experiment', help='实验 SHA256，省略取最新')
            command.add_argument('--format', choices=('markdown', 'json'), default='markdown')


def run(s, args):
    import polars as pl

    from .research import evaluate, experiment, preregister, report
    from .store import calculate, inspect, snapshot, validate_frame

    if args.action == 'inspect':
        return inspect(s, args.interval, args.snapshot, args.limit)
    if args.action == 'validate':
        manifest, data = snapshot(s, args.interval, args.snapshot)
        return validate_frame(pl.read_parquet(data), manifest)
    if args.action == 'report':
        payload = experiment(s, args.experiment)
        return report(payload) if args.format == 'markdown' else payload
    config = load_config(s, args.config)
    if args.action == 'list':
        return [item.metadata(args.interval) for item in selections(config, args.interval, args.factor)]
    if args.action == 'calculate':
        start, end = args.start, args.end
        if args.momentum_study:
            if start or end or args.as_of:
                raise ValueError('动量实验日期由配置统一固定')
            start, end = study_dates(config)
        chosen = selections(config, args.interval, args.factor, args.momentum_study)
        result = calculate(s, args.interval, chosen, start, end, args.as_of, args.rebuild)
        return {key: result[key] for key in ('status', 'id', 'rows', 'computed_at', 'reused_rows', 'sha256')}
    study_ids = {freq: getattr(args, f'snapshot_{freq}') for freq in INTERVALS
                 if getattr(args, f'snapshot_{freq}')}
    if (args.momentum_study and args.snapshot) or (study_ids and not args.momentum_study):
        raise ValueError('按实验模式选择快照参数')
    if args.action == 'preregister':
        return preregister(s, config, args.interval, args.hypothesis, args.snapshot, args.momentum_study, study_ids)
    result = evaluate(s, config, args.interval, args.snapshot, args.momentum_study, study_ids)
    return dict(id=result['id'], evaluated_at=result['evaluated_at'],
                combinations=sum(len(run['series']) for run in result['runs']),
                snapshots=result['spec']['snapshots'])
