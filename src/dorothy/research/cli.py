from datetime import date, datetime
from pathlib import Path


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
    sub.add_parser('data-readiness')
    for vendor in ('vision','okx'):
        command=sub.add_parser('pit-import-'+vendor)
        command.add_argument('archive', type=Path)
        for name in ('kind','symbol','frequency','received','sha256','code'):
            command.add_argument('--'+name,required=True)
        if vendor=='vision':
            command.add_argument('--period',required=True)
    command=sub.add_parser('pit-regime')
    command.add_argument('snapshot')
    command.add_argument('--as-of',type=datetime.fromisoformat,required=True)
    command.add_argument('--mode',choices=('strict','estimate'),default='strict')
    command=sub.add_parser('validation-register')
    command.add_argument('study',type=Path)
    command.add_argument('--code',required=True)
    sub.add_parser('validation-evaluate').add_argument('id')
    from .forward.cli import add_parsers
    add_parsers(sub)
    from .microstructure.cli import add_parser as add_microstructure
    add_microstructure(sub)


def dispatch(settings,args):
    if args.action == 'microstructure':
        from .microstructure.cli import dispatch as microstructure
        return microstructure(args)
    if args.action.startswith('forward-'):
        from .forward.cli import dispatch as forward
        return forward(args)
    if args.action in {'validation-register','validation-evaluate'}:
        from .validation import Study, evaluate, register
        if args.action=='validation-evaluate':
            return evaluate(settings,args.id)
        if args.study.stat().st_size>65536:
            raise ValueError('study file exceeds size limit')
        return register(settings,Study.model_validate_json(args.study.read_bytes()),args.code)
    if args.action=='data-readiness':
        from .point_in_time import readiness
        return readiness(settings)
    if args.action=='pit-regime':
        from .point_in_time import read_snapshot
        from .regime import research_state
        _,points=read_snapshot(settings,args.snapshot)
        return research_state(points,args.as_of,mode=args.mode,snapshot=args.snapshot)
    if args.action in ('pit-import-vision','pit-import-okx'):
        from .native import VISION_LICENSE, okx_records, vision_records, vision_url
        from .point_in_time import snapshot
        if args.archive.stat().st_size>2*1024*1024:
            raise ValueError('archive exceeds import budget')
        raw=args.archive.read_bytes()
        options=dict(kind=args.kind,symbol=args.symbol,frequency=args.frequency)
        receipt=dict(received=datetime.fromisoformat(args.received),revision=args.sha256)
        if args.action=='pit-import-vision':
            options['period']=args.period
            records=vision_records(raw,**options,**receipt)
            url,license_ref=vision_url(**options),VISION_LICENSE
        else:
            from ..quant.micro.okx import ENDPOINTS,HOST
            records=okx_records(raw,**options,**receipt)
            url=HOST+ENDPOINTS[args.kind]
            license_ref='https://www.okx.com/help/terms-of-service'
        return snapshot(settings,records,raw=raw,sha=args.sha256,source=url,
                        license_ref=license_ref,code_sha=args.code)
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
