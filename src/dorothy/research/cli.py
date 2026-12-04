from datetime import date, datetime


def add_parser(root):
    sub = root.add_parser('research',help='Funding、市场状态和研究数据登记').add_subparsers(dest='action',required=True)
    for name in ('market-freeze','funding-capture'):
        command=sub.add_parser(name)
        command.add_argument('--start',type=date.fromisoformat,required=True)
        command.add_argument('--end',type=date.fromisoformat,required=True)
    command=sub.add_parser('funding-register')
    command.add_argument('--market',required=True)
    command.add_argument('--funding',required=True)
    command.add_argument('--protocol')
    command=sub.add_parser('funding-evaluate')
    command.add_argument('id')
    command=sub.add_parser('regime')
    command.add_argument('market')
    command.add_argument('--as-of',type=datetime.fromisoformat)
    command=sub.add_parser('datasets')
    command.add_argument('--funding-only',action='store_true')
    command=sub.add_parser('dataset-record',help='记录外部试验、查看或参数选择的已知区间')
    for name in ('instrument','source','frequency','start','end','snapshot','purpose','evidence'):
        command.add_argument('--'+name,required=True)


def dispatch(settings,args):
    if args.action=='market-freeze':
        from .market import market_snapshot
        return dict(id=market_snapshot(settings,args.start,args.end))
    if args.action=='funding-capture':
        from .funding_capture import collect_months
        ident,count=collect_months(settings,args.start,args.end)
        return dict(id=ident,months=count)
    if args.action=='funding-register':
        from .funding_study import protocol,register
        return register(settings,protocol(settings,args.protocol),args.market,args.funding)
    if args.action=='funding-evaluate':
        from .funding_study import run
        return run(settings,args.id)
    if args.action=='regime':
        from ..core import UTC
        from .market import read_market
        from .regime import states
        if args.as_of and args.as_of.utcoffset()!=UTC.utcoffset(None):
            raise ValueError('市场状态截止时间必须是 UTC')
        _,frame=read_market(settings,args.market)
        return states(frame,as_of=args.as_of)
    if args.action=='dataset-record':
        from .datasets import add_usage
        return add_usage(settings,args.instrument,args.source,args.frequency,args.start,args.end,
                         args.snapshot,args.purpose,args.evidence)
    from ..factors.datasets import registered
    values=registered(settings)
    return [row for row in values if not args.funding_only or row['instrument']=='BINANCE:USDM:BTCUSDT:PERPETUAL']
