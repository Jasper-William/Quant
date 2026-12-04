"""Versioned in-process simulations and counterfactual attribution."""
from dataclasses import replace
from datetime import date, datetime, timedelta
from decimal import Decimal
import json
import tomllib

import polars as pl

from .. import __version__
from ..core import UTC, digest, lock
from ..factors.store import AVAILABLE, TIME, calculate, canonical, require_sha, snapshot
from ..research.datasets import add_usage
from ..research.market import publish_record, read_market
from ..research.regime import RegimeSettings
from .cost import ZERO, Costs, amount
from .performance import summary
from .risk import Risk
from .simulation import Replay, replay
from .strategy import STRATEGIES, FixedStrategy, StrategySettings

ROOT = 'gold/quant'
VERSION = '1.0.1'


def portable(value):
    if isinstance(value,dict):
        return {key:portable(item) for key,item in value.items()}
    if isinstance(value,(list,tuple)):
        return [portable(item) for item in value]
    if isinstance(value,Decimal):
        return str(value)
    if isinstance(value,(date,datetime)):
        return value.isoformat()
    return value


def configuration(settings,path=None):
    with settings.path(path or 'config/quant_research.toml').open('rb') as f:
        return portable(tomllib.load(f))


def build_factor_snapshot(settings,market,params):
    market_meta,_=read_market(settings,market)
    strategy_settings=StrategySettings(**params['strategy'])
    m=calculate(settings,'1d',strategy_settings.factors(),date.fromisoformat(market_meta['start']),
                date.fromisoformat(market_meta['end']))
    return m['id']


def inputs(settings,market,factor,strategy_settings):
    market_meta,frame=read_market(settings,market)
    manifest,path=snapshot(settings,'1d',factor)
    spec=manifest['identity']['spec']
    if (spec['instrument']!=market_meta['instrument'] or spec['source']!=market_meta['source']
            or spec['start']!=market_meta['start'] or spec['end']!=market_meta['end']
            or manifest['identity']['inputs']!=market_meta['parts']):
        raise ValueError('因子和行情快照来源、UTC 范围或 Silver 版本不同')
    features=strategy_settings.factors()
    expected=[portable(item.metadata('1d')) for item in features]
    if spec['factors']!=expected:
        raise ValueError('已冻结的因子参数与策略协议不同')
    columns={item.column('value'):item.name.removeprefix('quant_') for item in features}
    frame1=pl.read_parquet(path)
    lineage=[TIME,AVAILABLE,'raw_reference','close','data_version']
    if not frame.select(lineage).equals(frame1.select(lineage)):
        raise ValueError('行情和因子快照逐行时序或来源不符')
    market_rows=[]
    for bar,values in zip(frame.to_dicts(),frame1.select(columns.keys()).rename(columns).to_dicts(),strict=True):
        market_rows.append(bar | {'features':values})
    return market_meta,market_rows


def reconcile(result):
    cash=result['initial_cash']
    quantity=ZERO
    orders={item['id']:item for item in result.get('orders',())}
    filled=set()
    for entry in result['trades']:
        if orders:
            order_id=entry['order_id']
            order=orders[order_id]
            if (order_id in filled or order['side']!=entry['side'] or order['quantity']!=entry['quantity']
                    or order['status'] not in ('FILLED','PARTIAL')):
                raise ValueError('模拟订单与成交对应关系不一致')
            filled.add(order_id)
        signed=entry['quantity'] if entry['side']=='BUY' else -entry['quantity']
        cash-=signed*entry['price']+entry['fee']
        quantity+=signed
        if cash!=entry['cash_after'] or quantity!=entry['quantity_after'] or cash<0 or quantity<0:
            raise ValueError('模拟成交逐笔对账失败')
        if entry['signal_available_at']>=entry['timestamp']:
            raise ValueError('模拟成交时间未晚于信号可见时点')
    if any(item['status'] in ('FILLED','PARTIAL') and item['id'] not in filled for item in orders.values()):
        raise ValueError('模拟订单缺少成交履历')
    for line in result['nav']:
        if line['cash']+line['quantity']*line['mark']!=line['nav'] or line['cash']<0:
            raise ValueError('模拟净值与现金持仓不平')
    if result['nav'] and (cash!=result['nav'][-1]['cash'] or quantity!=result['nav'][-1]['quantity']):
        raise ValueError('模拟期末余额与账簿不符')
    return dict(orders=len(orders),trades=len(result['trades']),equity_rows=len(result['nav']),status='MATCHED')


def run_replay(bars,name,params,options):
    cost,risk,trade_start,frequency=options
    args=dict(cost=cost,risk=risk,trade_start=trade_start,frequency=frequency,
              regime=RegimeSettings(**params.get('regime',{})))
    conditions=StrategySettings(**params['strategy'])
    direct=replay(bars,FixedStrategy(name,conditions),params['initial_cash'],**args)
    replayed=Replay(FixedStrategy(name,conditions),params['initial_cash'],**args)
    # Exercise the same event contract in multiple replay batches.
    for first in range(0,len(bars),37):
        for bar in bars[first:first+37]:
            replayed.on_bar(bar)
    if direct!=replayed.result():
        raise ValueError('逐步回放与批量回测的履历不同')
    return direct,reconcile(direct)


def read_result(settings,ident):
    path=settings.storage/ROOT/'runs'/f'{require_sha(ident)}.json'
    payload=json.loads(path.read_bytes())
    if digest(canonical(payload['result']))!=payload['sha256'] or payload['result']['id']!=ident:
        raise ValueError('回测实验记录校验失败')
    return payload['result']


def run_matrix(settings,params,market,factor):
    cfg=StrategySettings(**params['strategy'])
    meta,bars=inputs(settings,market,factor,cfg)
    if (meta['start']!=params['start'] or meta['end']!=params['end']
            or not params['start']<params['test_start']<=params['end']):
        raise ValueError('回测样本窗与冻结协议不一致')
    identity=dict(engine_version=VERSION,software_version=__version__,market=market,factor=factor,parameters=params)
    ident=digest(canonical(identity))
    path=settings.storage/ROOT/'runs'/f'{ident}.json'
    if path.is_file():
        return read_result(settings,ident)
    costs=Costs(**params['cost'])
    risk=Risk(**params['risk'])
    cutoff=datetime.fromisoformat(params['test_start']).replace(tzinfo=UTC)
    left=datetime.fromisoformat(meta['start']).replace(tzinfo=UTC)
    right=datetime.fromisoformat(meta['end']).replace(tzinfo=UTC)+timedelta(days=1)
    use=[add_usage(settings,meta['instrument'],meta['source'],'1d',a,b,market,'exploratory',label,ident)
         for a,b,label in ((left,right,'Fixed V4 historical replay'),(cutoff,right,'V4 viewed-history sensitivity window'))]
    outputs={}
    for window,start in (('full',None),('viewed_test',cutoff)):
        engines={}
        for name in STRATEGIES:
            detailed,match=run_replay(bars,name,params,(costs,risk,start,1))
            engines[name]={'ledger':detailed,'reconciliation':match}
        reference=summary(engines['buy_hold']['ledger'])['total_return']
        for result in engines.values():
            result['metrics']=summary(result['ledger'],reference)
        outputs[window]=engines
    views=outputs['full']
    sensitivity={}
    for scale in sorted({amount(x) for x in params['cost_scales']}):
        if scale<0:
            raise ValueError('费率敏感性倍率不能为负')
        scenario=replace(costs,**{key:getattr(costs,key)*scale for key in (
            'buy_fee_bps','sell_fee_bps','buy_slippage_bps','sell_slippage_bps')})
        sensitivity[str(scale)]={name:summary(replay(bars,FixedStrategy(name,cfg),params['initial_cash'],
                                                     cost=scenario,risk=risk,
                                                     regime=RegimeSettings(**params.get('regime',{})))) for name in STRATEGIES}
    base=views['ma_cross']['metrics']
    options=dict(cost=costs,risk=risk,regime=RegimeSettings(**params.get('regime',{})))
    slower=summary(replay(bars,FixedStrategy('ma_cross',cfg),params['initial_cash'],
                          **options,frequency=params['frequency_counterfactual']))
    half=summary(replay(bars,FixedStrategy('ma_cross',cfg),params['initial_cash'],
                        **(options | {'risk':replace(risk,max_position=risk.max_position/2)})))
    initial=amount(params['initial_cash'])
    attribution=dict(
        market_direction=dict(cash_return=0., buy_hold_return=views['buy_hold']['metrics']['total_return']),
        signal_selection=dict(compare='momentum_vs_ma_cross_same_costs_risk', delta=views['momentum']['metrics']['total_return']-base['total_return']),
        exposure=dict(compare='half_vs_full_cap_same_ma_cross', delta=half['total_return']-base['total_return'],
                      base=base['exposure'], variant=half['exposure']),
        commissions=dict(compare='same_fills_accounting',delta=-base['fees']/float(initial)),
        slippage=dict(compare='same_fills_accounting',delta=-base['slippage']/float(initial)),
        frequency=dict(compare='fixed_stride_vs_daily_same_ma_cross',delta=slower['total_return']-base['total_return'],
                       base_fills=base['trades'],variant_fills=slower['trades']),
        market_regime=dict(compare='ma_cross_with_regime_vs_same_raw_signal',
                           delta=views['regime_filter']['metrics']['total_return']-base['total_return']),
        note='Controlled variants can change realized exposure and execution paths; effects are not additive.',
    )
    result=portable(identity | dict(id=ident,datasets=use,windows=outputs,cost_sensitivity=sensitivity,
                                    attribution=attribution,event_policy='open_strictly_after_available_plus_delay',
                                    terminal_position='marked_at_last_close_no_forced_fill'))
    with lock(settings):
        publish_record(path,dict(result=result,sha256=digest(canonical(result))))
    return result
