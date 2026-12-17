import argparse
from datetime import date, datetime, timedelta
import json
import sys
from .core import Settings, setup_logs, UTC

def parser():
    p=argparse.ArgumentParser(prog='dorothy',description='ALETHEIA CORE 本地数据基础设施')
    from . import __version__
    p.add_argument('--version', action='version', version=__version__)
    sub=p.add_subparsers(dest='command',required=True)
    from .device import add_parser as add_system
    add_system(sub)
    sub.add_parser('scheduler-task').add_argument('task')
    for name,help_ in [('init','初始化本地目录与随机密钥'),('status','查看资源、任务及数据状态'),('doctor','检测资源及配置'),('start','加载用户级 LaunchAgent（登录后运行）'),('stop','卸载本项目后台服务'),('restart','重启本项目后台服务'),('serve','前台启动本地 API'),('scheduler','前台运行调度器'),('logs','查看最近日志'),('report','生成系统报告'),('launchd','生成用户级服务配置，不安装')]:
        sub.add_parser(name,help=help_)
    data=sub.add_parser('data',help='数据源、采集和质量检查').add_subparsers(dest='action',required=True)
    for name in ('sources','validate','coverage','recover'): data.add_parser(name,help={'sources':'列出数据源和权限','validate':'检查校验值、重复及缺口','coverage':'查看已入库覆盖范围','recover':'恢复有写入日志的分区'}[name])
    macro=data.add_parser('macro',help='按 UTC as-of 查询本地 FRED 可用版本')
    macro.add_argument('--series',required=True)
    macro.add_argument('--as-of',type=datetime.fromisoformat,required=True)
    macro.add_argument('--daily-estimates',action='store_true',help='允许日频研究使用保守估算')
    r=data.add_parser('reprocess',help='从已有黄金原始样本重建分区，不访问网络')
    r.add_argument('--day',type=date.fromisoformat,required=True,help='已有原始样本的UTC日期')
    r.add_argument('--interval',choices=['1m','1h','1d'],default='1h',help='重建周期')
    for name in ('sync','backfill'):
        d=data.add_parser(name,help='逐日采集，日期包含两端；已完成日自动跳过')
        d.add_argument('--source',choices=['binance','dukascopy','fred'],default='binance',help='数据提供商')
        d.add_argument('--interval',choices=['1m','1h','1d'],default='1h',help='行情周期')
        d.add_argument('--start',type=date.fromisoformat,help='UTC 起始日期 YYYY-MM-DD，默认昨天')
        d.add_argument('--end',type=date.fromisoformat,help='UTC 结束日期，默认昨天')
        d.add_argument('--force',action='store_true',help='重新获取已完成日，用于修订或缺失修复')
    b=sub.add_parser('backup',help='备份、校验及恢复到新目录').add_subparsers(dest='action',required=True)
    b.add_parser('create',help='创建本地一致性恢复副本')
    prune=b.add_parser('prune',help='预览按保留数裁剪备份；删除必须显式确认')
    prune.add_argument('--confirm-delete',action='store_true',help='确认永久删除列出的旧备份，默认仅预览')
    v=b.add_parser('verify',help='校验备份文件与 SQLite'); v.add_argument('path')
    r=b.add_parser('restore',help='恢复到全新目录，拒绝覆盖'); r.add_argument('path'); r.add_argument('target')
    futures=sub.add_parser('futures',help='Binance BTC/USDT 永续合约只读采集').add_subparsers(dest='action',required=True)
    for mode in ('backfill', 'archive-update', 'sync'):
        task=futures.add_parser(mode)
        task.add_argument('--start',type=date.fromisoformat)
        task.add_argument('--end',type=date.fromisoformat)
        task.add_argument('--max-days',type=int)
        task.add_argument('--budget-seconds',type=float)
        if mode!='sync':
            task.add_argument('--force',action='store_true')
    validation = futures.add_parser('validate',help='校验已发布合约分区、原始引用及覆盖')
    validation.add_argument('--start',type=date.fromisoformat)
    validation.add_argument('--end',type=date.fromisoformat)
    validation.add_argument('--kind',choices=('funding','oi_archive','oi_history','oi_snapshot'))
    futures.add_parser('discover',help='发现 Binance Vision 官方归档覆盖')
    from .gold.cli import add_gold_parser
    add_gold_parser(sub)
    from .quant.cli import add_parser as add_quant
    add_quant(sub)
    from .quant.micro.cli import add_parser as add_micro
    add_micro(sub)
    from .research.cli import add_parser as add_research
    add_research(sub)
    from .factors.cli import add_parser
    add_parser(sub)
    return p

def main():
    args=parser().parse_args()
    try:
        isolated_research = args.command=='research' and (args.action.startswith('forward-') or args.action=='microstructure')
        forward_task = args.command=='scheduler-task' and args.task=='forward'
        s = None if isolated_research or args.command=='system' else Settings(load_secrets=not forward_task and
                                              args.command not in ("factor", "research", "quant", "micro"))
        if args.command=='system':
            from .device import dispatch
            output=dispatch(args)
            if isinstance(output,str):
                print(output,end='')
                return
        elif args.command=='quant':
            from .quant.cli import dispatch
            output=dispatch(s,args)
        elif args.command=='micro':
            from .quant.micro.cli import dispatch
            from .quant.micro.store import json_default
            print(json.dumps(dispatch(s,args),default=json_default,ensure_ascii=False,indent=2))
            return
        elif args.command=='research':
            from .research.cli import dispatch
            output=dispatch(s,args)
        elif args.command=='factor':
            from .factors.cli import run
            output=run(s,args)
            if isinstance(output,str):
                print(output,end='')
                return
        elif args.command=='init': s.init(); output={'status':'INITIALIZED','home':str(s.home)}
        else:
            if not (s.storage/'metadata/core.sqlite').exists(): raise RuntimeError('请先执行 dorothy init')
            setup_logs(s)
            if args.command in ('status','doctor','report'):
                from .monitor import status
                output=status(s)
                if args.command=='report':
                    from .core import atomic_bytes
                    atomic_bytes(s.home/'logs/system-report.json',json.dumps(output,default=str).encode())
            elif args.command=='data':
                from .coverage import inventory, quality_status, sources
                if args.action=='sources': output=sources(s)
                elif args.action=='coverage': output=inventory(s)
                elif args.action=='recover':
                    from .storage import recover
                    output=recover(s)
                elif args.action=='macro':
                    from .macro import query_macro
                    output=query_macro(s,args.series,args.as_of,args.daily_estimates)
                elif args.action=='reprocess':
                    from .pipeline import reprocess_duka
                    output=reprocess_duka(s,args.day,args.interval)
                elif args.action=='validate':
                    from .core import lock
                    with lock(s): output=quality_status(s)
                    with s.db() as db: db.execute('INSERT OR REPLACE INTO state VALUES (?,?)',('last_audit',json.dumps(output)))
                else:
                    from .pipeline import sync
                    yesterday=datetime.now(UTC).date()-timedelta(days=1)
                    if args.action=='backfill' and args.source=='binance' and not args.force:
                        from .pipeline import backfill_monthly
                        output=backfill_monthly(s,args.start or yesterday,args.end or yesterday,args.interval)
                    else: output=sync(s,args.source,args.start or yesterday,args.end or yesterday,args.interval,args.force)
            elif args.command=='futures':
                from .funding import collect, validate
                if args.action=='validate':
                    output=validate(s,args.start,args.end,args.kind)
                elif args.action=='discover':
                    from .archive_catalog import discover
                    output=discover(s)
                else:
                    today=datetime.now(UTC).date()
                    default=today if args.action=='sync' else today-timedelta(days=1)
                    output=collect(s,args.start or default,args.end or default,args.action,
                                   force=getattr(args,'force',False),max_days=args.max_days,
                                   budget_seconds=args.budget_seconds)
            elif args.command=='backup':
                from .backup import create,verify,restore_copy,prune
                if args.action=='prune': output=prune(s,args.confirm_delete)
                else: output=create(s) if args.action=='create' else verify(args.path) if args.action=='verify' else restore_copy(args.path,args.target)
            elif args.command in ('start','stop','restart','launchd'):
                from .launchd import generate,control
                if args.command=='launchd': output=generate(s)
                elif args.command=='restart': control(s,'stop'); output=control(s,'start')
                else: output=control(s,args.command)
            elif args.command=='serve':
                import uvicorn
                from .api import create_app
                if s.system['host']!='127.0.0.1': raise RuntimeError('V1 仅允许绑定 127.0.0.1')
                if not s.secret('DOROTHY_API_TOKEN'): raise RuntimeError('缺少 API 密钥')
                uvicorn.run(create_app(s),host='127.0.0.1',port=s.system['port'],workers=1,access_log=False)
                return
            elif args.command=='scheduler-task':
                from .scheduler import run_task
                run_task(s,args.task); return
            elif args.command=='scheduler':
                from .scheduler import run
                run(s); return
            elif args.command=='gold':
                from .gold.cli import run_gold
                output=run_gold(s,args)
            elif args.command=='logs':
                p=s.home/'logs/core.log'; output=p.read_text()[-12000:] if p.exists() else '尚无日志'
        print(json.dumps(output,ensure_ascii=False,indent=2,default=str))
        if (args.command=='system' and output.get('status') in {'FAIL','BLOCKED','NOT_TESTED'}
                or args.command=='research' and args.action=='microstructure'
                and getattr(args,'micro_action',None) in {'test-rest','test-websocket','calibrate-clock'} and output.get('ok') is False):
            raise SystemExit(1)
    except Exception as exc:
        # Exception text may contain a credential-bearing external URL.
        safe=isinstance(exc,(ValueError,RuntimeError))
        print(json.dumps({'ok':False,'error':str(exc) if safe else type(exc).__name__},ensure_ascii=False),file=sys.stderr)
        raise SystemExit(1)

if __name__=='__main__': main()
