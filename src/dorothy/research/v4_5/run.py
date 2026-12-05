"""Command-line entry point for the locked, offline V4.5 research workflow."""
import argparse
import csv
from datetime import date, datetime, timedelta, timezone
from hashlib import sha256
import json
from pathlib import Path
import subprocess
from uuid import uuid4

from .benchmarks import B0,B0_DCA,B1,B2,B3,DTS,DTS_DCA,mean_exposure
from .data import freeze_data, read_data, serialized
from .execution import research_costs
from .simulator import simulate
from .statistics import annual, metrics, xirr
from .validation import add_months,bootstrap,chronological,decision,freeze_windows,pair,rolling
from ..validation import holm


def git(repo, *args):
    return subprocess.check_output(['git','-C',str(repo),*args],text=True).strip()


def protocol(repo):
    directory=repo/'docs/v4.5'
    receipt=json.loads((directory/'preregistration_receipt.json').read_bytes())
    for path,digest in receipt['files'].items():
        if sha256((repo/path).read_bytes()).hexdigest()!=digest:
            raise ValueError('preregistration files changed')
    content={key:value for key,value in receipt.items() if key!='registration_id'}
    if sha256(json.dumps(content,sort_keys=True).encode()).hexdigest()!=receipt['registration_id']:
        raise ValueError('preregistration receipt changed')
    policy=json.loads((repo/'configs/v4.5/project_a_preregistration.yaml').read_bytes())
    safety=policy['safety']
    if safety!={'LIVE_TRADING_ENABLED':False,'ORDER_EXECUTION_ENABLED':False,'RESEARCH_MODE':True,
                'MAX_LEVERAGE':1.0,'SHORT_ENABLED':False,'MARGIN_ENABLED':False}:
        raise ValueError('unsafe research configuration')
    return policy,receipt


def write_json(path,value):
    with path.open('xb') as output:
        output.write(serialized(value))


def write_csv(path, rows, minimum=()):
    fields=list(dict.fromkeys([*minimum,*(key for row in rows for key in row)]))
    with path.open('x',newline='',encoding='utf8') as output:
        writer=csv.DictWriter(output,fieldnames=fields)
        writer.writeheader()
        writer.writerows(rows)


def month_valid(start,end,minimum):
    return add_months(date.fromisoformat(start),minimum)<=date.fromisoformat(end)+timedelta(days=1)


def absolute_break_even(gross, fills):
    if gross<=0:
        return 0.0
    buys=sum(x['side']=='BUY' for x in fills)
    sells=len(fills)-buys
    if not buys:
        return None
    lo,hi=0.,.99
    for _ in range(70):
        mid=(lo+hi)/2
        factor=(1+gross)*(1-mid)**sells/(1+mid)**buys
        if factor>1:
            lo=mid
        else:
            hi=mid
    return (lo+hi)*10000


def audit_execution(sim):
    """Reconcile fills and pledge no fake closure when an exit remains pending."""
    marks=sim['marks']
    if not marks:
        raise ValueError('no equity for reconciliation')
    fills={}
    for row in sim['trades']:
        fills.setdefault(row['execution_timestamp'].date().isoformat(),[]).append(row)
        if row['signal_timestamp'] is not None and row['signal_timestamp']>row['execution_timestamp']:
            raise ValueError('noncausal simulated fill')
    cash=sim['initial']
    quantity=cash*0
    for market in marks:
        cash+=market['flow']
        for f in fills.get(market['date'],[]):
            if cash!=f['cash_before']:
                raise ValueError('fill cash before does not reconcile')
            cash+=f['notional']-f['fee'] if f['side']=='SELL' else -f['notional']-f['fee']
            quantity+=f['quantity'] if f['side']=='BUY' else -f['quantity']
            if cash!=f['cash_after'] or quantity!=f['quantity_after']:
                raise ValueError('fill cash or quantity does not reconcile')
        if cash!=market['cash'] or quantity!=market['quantity'] or cash<0 or quantity<0:
            raise ValueError('ledger cash or position does not reconcile')
    if cash!=sim['cash']:
        raise ValueError('ending cash does not reconcile')


def run(repo,snapshot,windows,root):
    policy,receipt=protocol(repo)
    if git(repo,'status','--porcelain'):
        raise ValueError('freeze the actual source commit before running')
    snapshot=Path(snapshot)
    manifest_bytes=(snapshot/'manifest.json').read_bytes()
    manifest=json.loads(manifest_bytes)
    ranges=json.loads(Path(windows).read_bytes())
    if manifest['cutoff']!=policy['boundary_utc'] or ranges['manifest_sha256']!=sha256(manifest_bytes).hexdigest():
        raise ValueError('data cutoff or frozen window integrity failed')
    code=git(repo,'rev-parse','HEAD')
    ident=datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ')+'-'+uuid4().hex[:8]
    folder=Path(root)/ident
    folder.mkdir(parents=True)
    write_json(folder/'research_manifest.json',{'run_id':ident,'receipt':receipt,'code':code,
         'manifest_sha256':ranges['manifest_sha256'],'windows_sha256':sha256(Path(windows).read_bytes()).hexdigest(),
         'splits':ranges['markets'],'fills':'deterministic same-boundary next open approximation','study':policy['study']})
    results={}
    inputs={}
    curves,returns,trades,benchmark_returns,cost_rows,walk,parameters,distribution=[],[],[],[],[],[],[],[]
    for market,z in ranges['markets'].items():
        data=read_data(snapshot,market,manifest)
        expected={k:{'indices':[a,b],'first':str(data[a].session_date),'last':str(data[b-1].session_date)}
                  for k,(a,b) in chronological(len(data)).items()}
        if z!=expected:
            raise ValueError('frozen split differs from registered chronological rule')
        inputs[market]=data
        dev_i=z['development']['indices']
        dev=simulate(data,*dev_i,costs=research_costs(15),run_id=ident)
        fixed_weight=mean_exposure(dev['marks'])
        result={'fixed_b3_weight':fixed_weight,'periods':{},'costs':{}}
        results[market]=result
        for section in ('development', 'validation', 'holdout', 'full'):
            start,end=z[section]['indices']
            core={}
            for name in (DTS,B0,B1,B3):
                sim=simulate(data,start,end,strategy=name,costs=research_costs(15),weight=fixed_weight,run_id=ident)
                audit_execution(sim)
                core[name]=sim
            view={name:metrics(state,core[B3] if name==DTS else None) for name,state in core.items()}
            result['periods'][section]=view
            result['periods'][section]['DTS_annual']=annual(core[DTS]['marks'])
            if market=='BTC' and section in ('full','holdout'):
                for dca in (B2,DTS_DCA,B0_DCA):
                    sim=simulate(data,start,end,strategy=dca,costs=research_costs(15),run_id=ident)
                    audit_execution(sim)
                    view[dca]=metrics(sim)|{'xirr':xirr(sim['marks'],sim['initial']),
                                            'twr':float(sim['marks'][-1]['index'])-1}
                    core[dca]=sim
            for name,sim in core.items():
                meta={'asset':market,'period':section,'strategy':name,'side_bps':15}
                curves.extend(meta|line for line in sim['marks'])
                returns.extend(meta|{'date':line['date'],'return':line['daily_return']} for line in sim['marks'])
                if name!=DTS:
                    benchmark_returns.extend(meta|{'date':line['date'],'return':line['daily_return']} for line in sim['marks'])
                trades.extend(meta|line for line in sim['trades'])
        start,end=z['holdout']['indices']
        for scenario in ('main','high','low','diagnostic'):
            bps=policy['costs_side_bps'][scenario]
            cost=research_costs(bps)
            active=simulate(data,start,end,costs=cost,run_id=ident)
            passive=simulate(data,start,end,strategy=B3,costs=cost,weight=fixed_weight,run_id=ident)
            audit_execution(active)
            audit_execution(passive)
            excess=pair(active['marks'],passive['marks'])
            conf,dist=bootstrap(excess,30)
            measured=metrics(active,passive)
            result['costs'][scenario]={'metrics':measured,'bootstrap':conf,'benchmark':metrics(passive)}
            cost_rows.append({'asset':market,'scenario':scenario,'side_bps':bps,
                              'roundtrip_bps':bps*2,'net_return':measured['net_return'],
                              'cagr':measured['cagr'],'round_trips':measured['round_trips'],
                              'expectancy':measured['average_trade_return'],'cost_quote':measured['cost_quote'],
                              'excess_mean':conf['mean'] if conf else None,'ci_low':conf['ci_low'] if conf else None,
                              'ci_high':conf['ci_high'] if conf else None})
            if scenario=='diagnostic':
                result['cost_breakeven_max_roundtrip_bps']=absolute_break_even(measured['net_return'],active['trades'])
            if scenario=='main':
                result['bootstrap_sensitivity']={}
                for block in (14,60):
                    other,_=bootstrap(excess,block)
                    result['bootstrap_sensitivity'][block]=other
                if dist is not None:
                    distribution.extend({'asset':market,'resampled_daily_excess':float(value)} for value in dist)
        families=[value['bootstrap'] for key,value in result['costs'].items() if key!='main' and value['bootstrap']]
        for item,corrected in zip(families,holm([x['one_sided_p'] for x in families]),strict=True):
            item['holm_secondary_p_diagnostic']=corrected
        for ref,start,end in rolling(data):
            ref_sim=simulate(data,ref,start,costs=research_costs(15),run_id=ident)
            frozen=mean_exposure(ref_sim['marks'])
            a=simulate(data,start,end,costs=research_costs(15),run_id=ident)
            b=simulate(data,start,end,strategy=B3,costs=research_costs(15),weight=frozen,run_id=ident)
            audit_execution(a)
            m=metrics(a,b)
            walk.append({'asset':market,'start':str(data[start].session_date),'end':str(data[end-1].session_date),
                         'development_weight':frozen,'net_return':m['net_return'],
                         'net_daily_excess':m['relative_daily_mean'],'round_trips':m['round_trips'],
                         'max_drawdown':m['max_drawdown']})
    btc=results.get('BTC',{}).get('costs',{})
    btc_range=ranges['markets'].get('BTC',{}).get('holdout',{})
    overlap=bool(btc_range and btc_range['first']<=policy['knowledge_boundary'])
    findings=decision(btc.get('main'),btc.get('high'),[results['ETH']['costs']['main']] if 'ETH' in results else [],
            history_months=bool(btc_range and month_valid(btc_range['first'],btc_range['last'],24)),
            overlap=overlap,protocol=policy)
    findings.update({'live_trading':'DISABLED','capital_feasibility':'EXECUTION_FEASIBILITY_BLOCKED',
                     'robustness':'PARTIAL_NO_GOLD' if 'GOLD' not in results else 'OBSERVED',
                     'program_status':'PARTIALLY_COMPLETED' if len(results)<3 else 'COMPLETED',
                     'data_roles':{asset:('PSEUDO_OUT_OF_SAMPLE' if z['holdout']['first']<=policy['knowledge_boundary']
                                          else 'INDEPENDENCE_UNPROVEN') for asset,z in ranges['markets'].items()}})
    write_json(folder/'decision.json',findings)
    write_json(folder/'primary_frozen.json',{'BTC':btc,'findings':findings})
    # Diagnostics cannot change the frozen primary verdict.
    for market,data in inputs.items():
        start,end=ranges['markets'][market]['holdout']['indices']
        for window in policy['diagnostic_windows']:
            sim=simulate(data,start,end,window=window,costs=research_costs(15),run_id=ident)
            m=metrics(sim)
            parameters.append({'asset':market,'sma':window,'net_return':m['net_return'],
                               'max_drawdown':m['max_drawdown'],'round_trips':m['round_trips']})
    capital=[]
    for market,c in results.items():
        sample=c['costs']['main']['metrics']
        for budget in policy['capital_cny']:
            capital.append({'asset':market,'capital_cny':budget,
                            'theoretical_annual_cny_constant_fx':budget*sample['cagr'],
                            'theoretical_annual_cost_cny_constant_fx':budget*sample['annualized_cost_drag'],
                            'theoretical_peak_to_trough_cny_at_initial_base':budget*sample['max_drawdown'],
                            'ideal_average_exposure':sample['market_exposure'],
                            'ideal_average_idle_cash':1-sample['market_exposure'],
                            'constrained_annual_cny':None,'constrained_unfilled':None,
                            'status':'EXECUTION_FEASIBILITY_BLOCKED',
                            'reason':'Verified OKX fees, rules and CNY/USDT conversion unavailable'})
    write_json(folder/'metrics.json',{'assets':results,'data':manifest['markets'],'walk_forward':walk,
                                    'capital':capital,'data_license':manifest['license']})
    for filename,table in (('trades',trades),('equity_curve',curves),('daily_returns',returns),
                           ('benchmark_returns',benchmark_returns),('cost_sensitivity',cost_rows),
                           ('walk_forward_results',walk),('parameter_sensitivity',parameters),
                           ('capital_feasibility',capital),('bootstrap_distribution',distribution)):
        write_csv(folder/(filename+'.csv'),table,('asset',))
    return folder


def main():
    parser=argparse.ArgumentParser()
    parser.add_argument('--repo',type=Path,default=Path.cwd())
    sub=parser.add_subparsers(dest='action',required=True)
    data=sub.add_parser('freeze-data')
    data.add_argument('raw',type=Path)
    data.add_argument('target',type=Path)
    windows=sub.add_parser('freeze-windows')
    windows.add_argument('snapshot',type=Path)
    windows.add_argument('output',type=Path)
    test=sub.add_parser('run')
    test.add_argument('snapshot',type=Path)
    test.add_argument('windows',type=Path)
    test.add_argument('artifact_root',type=Path)
    args=parser.parse_args()
    rules,_=protocol(args.repo)
    if args.action=='freeze-data':
        print(serialized(freeze_data(args.raw,args.target,datetime.fromisoformat(rules['boundary_utc']))).decode())
    if args.action=='freeze-windows':
        print(serialized(freeze_windows(args.snapshot,args.output)).decode())
    if args.action=='run':
        print(run(args.repo,args.snapshot,args.windows,args.artifact_root))


if __name__=='__main__':
    main()
