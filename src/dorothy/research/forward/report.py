"""Read-only paper statements and frozen readiness criteria."""
from datetime import date, timedelta

import numpy as np

from ...quant.cost import ZERO, amount
from ..attribution import fit
from ..candidate_factors import registry
from ..v4_5.benchmarks import B0, B1, B3, DTS
from ..v4_5.statistics import metrics, xirr
from ..v4_5.validation import bootstrap, decision, pair
from .accounts import ONLINE, REFERENCE
from .engine import projection
from .ledger import checkpoint

DAY = timedelta(days=1)


def summary(state, fills):
    if not state.points:
        return None
    marks = [{k:amount(v) if k not in ('date','hypothetical_exit') else v for k,v in row.items()}
             for row in state.points]
    model = {'marks':marks,'trips':state.complete,
             'trades':fills,'fee_drag':state.fees+state.slippage,'turnover':state.book.turnover,
             'terminal_mark':marks[-1]['nav'],'terminal_exit':state.points[-1]['hypothetical_exit'],
             'total_flow':state.flows,'unresolved_exit':False}
    for row in marks:
        row['exposure'] = row['price']*row['quantity']/row['nav'] if row['nav'] else ZERO
    out = metrics(model)
    out['twr'] = out['net_return']
    out['xirr'] = xirr(marks) if state.spec.matched else None
    out['currency'] = 'USDT'
    out['explicit_spread'] = str(state.slippage)
    out['research_fee'] = str(state.fees)
    return out


def report(rows, *, limit=90, inference=False):
    base = {'live_trading':'DISABLED','orders':'SIMULATED_ONLY','capital_100':'capital-v4.2-pending-muse',
            'capital_feasibility':'EXECUTION_FEASIBILITY_BLOCKED','gold':'BLOCKED',
            'small_cny':[{'initial_cny':number,'converted_usdt':None,'status':'EXECUTION_FEASIBILITY_BLOCKED'}
                         for number in (200,300,500)],
            'candidate_factors':registry(),'status':'NOT_STARTED','registration_id':None,
            'accounts':[],'ledger':None,'activation':None,'market':{},
            'strict_forward_days':0,'major_gaps':0,'paper_gaps':0,'verdict':'NOT_STARTED'}
    if not rows:
        return base
    states = projection(rows)
    meta = rows[0]['payload']
    plan = meta['definition']
    armed = next((x['payload'] for x in rows if x['kind']=='activation'),None)
    activation = (next((x['payload'] for x in rows if x['kind']=='kickoff'),None)
                  if meta['mode']=='FORWARD' else armed)
    base.update(registration_id=rows[0]['registration_id'],protocol_hash=rows[0]['config_hash'],
                registered_at=meta['registered_at'],mode=meta['mode'],activation=activation,
                ledger=checkpoint(rows),armed_at=armed['armed_at'] if armed else None,
                status='COLLECTING' if activation else 'READY' if armed else 'NOT_STARTED')
    base['ledger'].pop('generated_at')
    fills = {}
    bars = {}
    gaps = []
    decisions = {}
    errors = {}
    for event in rows:
        payload = event['payload']
        if event['kind']=='fill':
            fills.setdefault(event['account_id'],[]).append(event)
        elif event['kind']=='data_snapshot':
            bars[payload['market'],payload['day']] = amount(payload['close'])
        elif event['kind']=='gap':
            gaps.append({'market':payload['market'],'session':payload['session'],'track':payload.get('track'),
                         'reason':event['reason_code']})
        elif event['kind']=='decision':
            decisions[payload['market']] = payload|{'recorded_at':event['recorded_at']}
        elif event['kind']=='task_error':
            errors[payload['market']] = {'at':event['recorded_at'],'reason':event['reason_code'],'type':payload['type']}
    account_metrics = {}
    for ident, state in states.items():
        s = state.spec
        value = summary(state,fills.get(ident,[]))
        account_metrics[ident] = value
        base['accounts'].append({'id':ident,'market':s.market,'track':s.track,'strategy':s.strategy,
            'group':'MATCHED_WEEKLY' if s.matched else 'FIXED_CAPITAL','currency':'USDT',
            'starting_cash':str(s.fixed),'contributions':str(state.flows),'cash':str(state.book.cash),
            'position':str(state.book.quantity),'side_bps':str(s.side_bps),'status':'AVAILABLE' if value else 'NO_OBSERVATIONS',
            'marks':state.points[-limit:],'metrics':value,'completed_round_trips':len(state.complete),
            'roundtrip_break_even':str(state.book.cost.break_even()) if s.track==REFERENCE else None})
    base['gaps'] = gaps[-limit:]
    base['major_gaps'] = len({x['session'] for x in gaps if x['market']=='BTC' and x['track']!=ONLINE
                             and (not activation or x['session']>=activation['first_eligible_session'])})
    base['paper_gaps'] = len({(x['market'],x['session']) for x in gaps if x['track']==ONLINE})
    models = {}
    for market in ('BTC','ETH'):
        prefix = f'{market}/{REFERENCE}/'
        m = plan['cost_side_bps']['main']
        high = plan['cost_side_bps']['high']
        active = states[prefix+DTS+'/'+m]
        market_returns = []
        last_day = None
        for point in active.points:
            day = date.fromisoformat(point['date'])
            previous = bars.get((market,str(day-DAY)))
            price = bars.get((market,str(day)))
            if previous and price and (last_day is None or day-last_day==DAY):
                market_returns.append({'date':str(day),'daily_return':float(price/previous-1)})
            last_day = day
        descriptive = fit(active.points,market_returns,proxy='SELF_ASSET_BENCHMARK',intervals=inference)
        out = {'decision':decisions.get(market),'last_error':errors.get(market),'data_status':
               ('PARTIAL' if any(x['market']==market for x in gaps) else 'COMPLETE') if active.points else 'BLOCKED',
               'days':len(active.points),'valid_intervals':len(market_returns),
               'alpha_beta':descriptive,'contrasts':{},'equivalent_blocks':len(active.points)//30}
        if market=='ETH':
            proxy = models.get('BTC',{}).get('market_returns',[])
            out['btc_proxy_alpha_beta'] = fit(active.points,proxy,proxy='BTC_MARKET_PROXY',intervals=inference)
        for comparator in (B0,B1,B3):
            other = states[prefix+comparator+'/'+m]
            if active.points and other.points:
                a = decimal_returns(active.points)
                b = decimal_returns(other.points)
                excess = pair(a,b)
                out['contrasts'][comparator] = {'daily_mean':float(np.mean(excess)),
                   'tracking_error_annual':float(np.std(excess,ddof=1)*np.sqrt(365)) if len(excess)>1 else None}
                if comparator==B3 and inference:
                    out['contrasts'][comparator]['bootstrap'] = {str(k):bootstrap(excess,k)[0] for k in (30,14,60)}
        models[market] = {'market_returns':market_returns}
        if inference:
            for rate in (m,high):
                a,b = states[prefix+DTS+'/'+rate],states[prefix+B3+'/'+rate]
                models[market][rate] = {'metrics':account_metrics[a.spec.id],
                    'bootstrap':bootstrap(pair(decimal_returns(a.points),decimal_returns(b.points)),30)[0]
                    if a.points else None}
        base['market'][market] = out
    base['strict_forward_days'] = base['market']['BTC']['days'] if meta['mode']=='FORWARD' else 0
    base['replay_days'] = base['market']['BTC']['days'] if meta['mode']=='REPLAY' else 0
    if activation:
        base['verdict'] = 'COLLECTING' if meta['mode']=='FORWARD' else 'REPLAY_ONLY'
        maturity = any(x['kind']=='termination' and x['payload']['market']=='BTC' for x in rows)
        expected = (date.fromisoformat(activation['target_date'])-date.fromisoformat(
                    activation['first_eligible_session'])).days
        if inference and maturity and meta['mode']=='FORWARD':
            main, stress = plan['cost_side_bps']['main'],plan['cost_side_bps']['high']
            if base['major_gaps'] or base['strict_forward_days']<expected or not models['BTC'][main]['bootstrap']:
                base['verdict'] = 'INCONCLUSIVE'
            else:
                ext = models['ETH'].get(main)
                ext = [ext] if ext and ext['metrics'] and ext['bootstrap'] else []
                gates = plan['statistics']|{'max_drawdown':float(plan['statistics']['max_drawdown'])}
                verdict = decision(models['BTC'][main],models['BTC'][stress],ext,history_months=True,
                                   overlap=False,protocol={'gates':gates},verified_independent=True)
                base.update(verdict=verdict['verdict'],frozen_gate_result=verdict)
    return base


def decimal_returns(points):
    return [{'date':p['date'],'daily_return':amount(p['daily_return'])} for p in points]
