def add_parser(root):
    sub=root.add_parser('quant',help='BTC/USDT 现货历史回放与本机模拟').add_subparsers(dest='action',required=True)
    for action in ('factor-freeze','backtest'):
        item=sub.add_parser(action)
        item.add_argument('--market',required=True)
        item.add_argument('--protocol')
        if action=='backtest':
            item.add_argument('--factor',required=True)
    item=sub.add_parser('inspect')
    item.add_argument('id')
    item.add_argument('--ledger',action='store_true')
    paper=sub.add_parser('paper-arm')
    for name in ('backtest','market','factor','strategy'):
        paper.add_argument('--'+name,required=True)
    refreshed=sub.add_parser('paper-refresh')
    refreshed.add_argument('id')
    refreshed.add_argument('--market',required=True)
    refreshed.add_argument('--factor',required=True)
    for action in ('paper-step','paper-status'):
        command=sub.add_parser(action)
        command.add_argument('id')


def overview(result):
    return {key:result[key] for key in ('id','engine_version','market','factor','event_policy','attribution')} | dict(
        windows={name:{strategy:{k:entry[k] for k in ('metrics','reconciliation')}
                       for strategy,entry in results.items()} for name,results in result['windows'].items()},
        cost_sensitivity=result['cost_sensitivity'])


def dispatch(settings,args):
    from .experiment import build_factor_snapshot,configuration,read_result,run_matrix
    if args.action=='factor-freeze':
        return dict(id=build_factor_snapshot(settings,args.market,configuration(settings,args.protocol)))
    if args.action=='backtest':
        return overview(run_matrix(settings,configuration(settings,args.protocol),args.market,args.factor))
    if args.action=='inspect':
        result=read_result(settings,args.id)
        return result if args.ledger else overview(result)
    from .paper import arm,refresh,status,step
    if args.action=='paper-arm':
        return arm(settings,args.backtest,args.market,args.factor,args.strategy)
    if args.action=='paper-refresh':
        return refresh(settings,args.id,args.market,args.factor)
    return step(settings,args.id) if args.action=='paper-step' else status(settings,args.id)
