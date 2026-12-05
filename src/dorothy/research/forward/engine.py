"""Incremental forward decisions and separately recorded reference and paper fills."""
from dataclasses import asdict
from datetime import date, timedelta

import httpx

from ...quant.cost import ZERO, ONE, amount
from ..v4_5.benchmarks import B3
from ..v4_5.strategy import closed_signals
from ..v4_5.validation import add_months
from .accounts import ONLINE, REFERENCE, AccountState, definitions, proposed_fill, target
from .capture import DAY, Bar, opening
from .ledger import EvidenceError, digest, dt, now, stamp

MARKETS = ('BTC','ETH')
PHASES = ('decision','paper')


def projection(rows):
    if not rows or rows[0]['kind']!='registration' or digest(rows[0]['payload'])!=rows[0]['registration_id']:
        raise EvidenceError('registered definition does not match identity')
    plan = rows[0]['payload']['definition']
    states = {s.id:AccountState(s) for s in definitions(plan)}
    for event in rows:
        key, payload = event['account_id'],event['payload']
        if not key:
            continue
        state = states[key]
        if event['kind']=='cashflow':
            state.fund(amount(payload['amount']))
        elif event['kind']=='fill':
            state.fill(payload,dt(event["event_time"]))
        elif event['kind']=='rebalance':
            state.month = payload['month']
        elif event['kind']=='valuation':
            point = state.mark(amount(payload['point']['price']),payload['point']['date'],
                               amount(payload['open']),amount(payload['opening_quantity']))
            if point != payload['point']:
                raise EvidenceError('valuation does not reconcile with fills and cash flows')
    return states


class Engine:
    def __init__(self, ledger, *, replay_clock=None):
        self.ledger = ledger
        rows = ledger.verified()
        projection(rows)
        self.registration = rows[0]
        self.plan = self.registration['payload']['definition']
        self.mode = self.registration['payload']['mode']
        if replay_clock is not None and self.mode!='REPLAY':
            raise ValueError('formal sessions cannot override the recording clock')
        self.clock = replay_clock or now
        self.provenance = 'REPLAY' if self.mode=='REPLAY' else 'PUBLIC_CAPTURE'

    def verify_activation(self, tx, session):
        if 'activated' not in tx.keys:
            raise EvidenceError('forward experiment is not activated')
        active = tx.keys.get('kickoff',tx.keys['activated'])['payload']
        first = date.fromisoformat(active['first_eligible_session'])
        if session<first or session>dt(tx.recorded_at).date():
            raise EvidenceError('session is outside the eligible timeline')
        if active['target_date'] and session>date.fromisoformat(active['target_date']):
            raise EvidenceError('experiment ended at its frozen boundary')
        return first

    def close(self, market, bars):
        """Use a timestamped complete warmup window to settle one day and plan the next."""
        at = self.clock()
        end = at.date()-DAY
        session = at.date()
        if market not in MARKETS or len(bars)!=self.plan['strategy']['window']:
            raise ValueError('a complete frozen SMA200 input window is required')
        start = end-DAY*(len(bars)-1)
        for index,bar in enumerate(bars):
            if (bar.market!=market or bar.provenance!=self.provenance or bar.received_at>at
                    or bar.day!=start+DAY*index):
                raise ValueError('future, wrong-clock, mixed or incomplete daily snapshot')
        bar = bars[-1]
        cutoff = opening(session)+timedelta(seconds=self.plan['data_admission']['max_decision_seconds_after_close'])
        key = f'decision:{market}:{session}'
        with self.ledger.transaction(recorded_at=at) as tx:
            first = self.verify_activation(tx,session)
            if at>cutoff:
                raise ValueError('decision exceeds closing observation deadline')
            for item in bars:
                existing = tx.keys.get(f'bar:{market}:{item.day}')
                if existing and Bar.restore(existing['payload']).economics!=item.economics:
                    if f'gap:{market}:{session}:revision' in tx.keys:
                        return 'DATA_BLOCKED'
                    tx.add(f'gap:{market}:{session}:revision','gap',at,{'market':market,'session':str(session),
                           'revision_day':str(item.day),'prior_hash':existing['data_hash'],
                           'new_hash':item.raw_hash},data_hash=item.raw_hash,reason='SOURCE_REVISION')
                    return 'DATA_BLOCKED'
            existing = tx.keys.get(key)
            if existing:
                return 'DUPLICATE'
            if f'gap:{market}:{session}:decision' in tx.keys:
                return 'DATA_BLOCKED'
            if self.mode=='FORWARD' and 'kickoff' not in tx.keys:
                if market!='BTC':
                    return 'AWAITING_PRIMARY'
                first = session
                tx.add('kickoff','kickoff',at,{'activated_at':stamp(at),'first_eligible_session':str(first),
                       'target_date':str(add_months(first,24)),'mode':self.mode},
                       data_hash=bar.raw_hash,reason='FIRST_QUALIFIED_PRIMARY_OBSERVATION')
            self._missed(tx,market,first,end)
            states = projection(tx.rows)
            when = bars[-1].received_at
            window = []
            for item in bars:
                bar_key = f'bar:{market}:{item.day}'
                if bar_key not in tx.keys:
                    tx.add(bar_key,'data_snapshot',item.closed_at,item.evidence(),data_hash=item.raw_hash,
                           reason='WARMUP' if item.day<first else 'COMPLETE')
                window.append(tx.keys[bar_key]['payload'])
            if end>=first:
                self._finalize(tx,states,market,bar)
            if str(session)==tx.keys.get('kickoff',tx.keys['activated'])['payload']['target_date']:
                tx.add(key,'termination',at,{'session':str(session),'market':market},reason='FROZEN_MATURITY')
                return 'ENDED'
            visible = list(closed_signals(bars))[-1]
            tx.add(key,'decision',at,{'market':market,'session':str(session),
                   'signal_session':str(end),'observed_at':stamp(when),'target':visible.target,
                   'sma':visible.sma,'close':visible.price,'snapshot_hash':digest(window),
                   'input_window':[f'bar:{market}:{b.day}' for b in bars], 'mode':self.mode},
                   strategy='DTS-001',data_hash=bar.raw_hash,
                   reason='WARMUP_INSUFFICIENT' if visible.target is None else 'LONG' if visible.target else 'FLAT')
        return 'READY'

    def _missed(self, tx, market, first, end):
        # Mark gaps only. Later data are never credited with a decision or return for missed sessions.
        start = max(first,end-timedelta(days=767))
        day = start
        while day<end:
            if f'valued:{market}:{day}' not in tx.keys:
                key = f'gap:{market}:{day}:missed'
                if key not in tx.keys:
                    tx.add(key,'gap',opening(day)+DAY,{'market':market,'session':str(day)},reason='MISSED_SESSION')
            day += DAY

    def _finalize(self, tx, states, market, bar):
        day = bar.day
        decision = tx.keys.get(f'decision:{market}:{day}')
        if not decision:
            tx.add(f'gap:{market}:{day}:missing_decision','gap',bar.closed_at,{'market':market,'session':str(day)},
                   reason='MISSING_DECISION')
            return
        if f'valued:{market}:{day}' in tx.keys:
            return
        if f'paper:{market}:{day}' not in tx.keys:
            tx.add(f'gap:{market}:{day}:missing_quote','gap',bar.closed_at,{'market':market,'session':str(day),
                   'track':ONLINE},reason='EXECUTION_UNAVAILABLE')
        for state in states.values():
            spec = state.spec
            if spec.market!=market:
                continue
            position = state.book.quantity
            if spec.track==REFERENCE:
                self._trade(tx,state,day,decision,bar.open,None,bar.raw_hash)
            else:
                paper = tx.keys.get(f'settle:{spec.id}:{day}')
                if paper:
                    position = amount(paper['payload']['opening_quantity'])
            point = state.mark(bar.close,day,bar.open,position)
            tx.add(f'valuation:{spec.id}:{day}','valuation',bar.closed_at,
                   {'point':point,'open':bar.open,'opening_quantity':position,'quality':'COMPLETE',
                    'track':spec.track},account=spec.id,strategy=spec.strategy,data_hash=bar.raw_hash)
        tx.add(f'valued:{market}:{day}','market_close',bar.closed_at,{'market':market,'session':str(day),'mode':self.mode},
               data_hash=bar.raw_hash)

    def _trade(self, tx, state, day, decision, ref, quote, data_hash):
        spec = state.spec
        start = opening(day)
        effective = quote.received_at if quote else start
        prefix = f'{spec.id}:{day}'
        flow = spec.matched and day.weekday()==self.plan['dca']['weekday']
        at = dt(tx.recorded_at)
        if flow:
            contribution = amount(self.plan['dca']['contribution'])
            state.fund(contribution)
            tx.add('cashflow:'+prefix,'cashflow',start,{'amount':contribution,'currency':'USDT'},
                   account=spec.id,strategy=spec.strategy,reason='WEEKLY_VIRTUAL_CASHFLOW')
        if spec.track==ONLINE and quote is None:
            tx.add('settle:'+prefix,'no_trade',at,{'opening_quantity':state.book.quantity,'track':spec.track},
                   account=spec.id,strategy=spec.strategy,reason='EXECUTION_UNAVAILABLE')
            return
        size = target(state,decision['payload']['target'],day,self.plan,flow)
        initial = state.book.quantity
        fill,partial = proposed_fill(state,size,ref,quote) if size is not None else (None,False)
        transmit = ('PARTIAL' if partial else 'FILLED') if fill else (
            'UNCHANGED_TARGET' if size is None else 'ORDER_UNFILLED')
        if spec.strategy==B3 and size is not None:
            state.month = str(day)[:7]
            tx.add('rebalance:'+prefix,'rebalance',effective,{'month':state.month},account=spec.id,strategy=spec.strategy)
        if size is not None:
            tx.add('order:'+prefix,'paper_order',at,{'target_weight':size,'status':transmit,
                   'track':spec.track,'decision':decision['event_hash'],'reference_time':stamp(start)},
                   account=spec.id,strategy=spec.strategy,data_hash=data_hash)
        if fill:
            state.fill(asdict(fill),effective)
            tx.add('fill:'+prefix,'fill',effective,asdict(fill)|{'track':spec.track,'decision':decision['event_hash'],
                   'decision_at':decision['recorded_at'],'mode':self.mode,
                   'quote_delay_seconds':(effective-start).total_seconds() if quote else None,
                   'after_execution_open':quote is None,'price_reference':'BBO_MID' if quote else 'NEXT_OPEN'},
                   account=spec.id,strategy=spec.strategy,data_hash=data_hash,reason='SIMULATED_PARTIAL_FILL' if partial else 'SIMULATED_FILL')
        tx.add('settle:'+prefix,'execution_status',at,{'opening_quantity':initial,'track':spec.track,
                   'status':transmit},account=spec.id,strategy=spec.strategy,data_hash=data_hash,reason=transmit)

    def paper(self, market, quote):
        at = self.clock()
        day = at.date()
        key = f'paper:{market}:{day}'
        with self.ledger.transaction(recorded_at=at) as tx:
            self.verify_activation(tx,day)
            decision = tx.keys.get(f'decision:{market}:{day}')
            if decision is None or decision['kind']!='decision':
                return 'DATA_BLOCKED'
            if key in tx.keys:
                return 'DUPLICATE'
            if quote is not None:
                settings = self.plan['paper']
                if (quote.market!=market or quote.provenance!=self.provenance
                        or not dt(decision['recorded_at'])<quote.requested_at<=quote.received_at<=at
                        or (at-quote.requested_at).total_seconds()>settings['max_quote_age_seconds']
                        or (quote.received_at-opening(day)).total_seconds()>settings['max_seconds_after_open']):
                    raise ValueError('stale, early, future or wrong-instrument execution observation')
                tx.add(f'quote:{market}:{day}','quote',quote.received_at,asdict(quote),data_hash=quote.raw_hash)
            elif at < opening(day)+timedelta(seconds=self.plan['paper']['max_seconds_after_open']):
                return 'PENDING_FILL'
            states = projection(tx.rows)
            reference = (quote.ask+quote.bid)/2 if quote else None
            for state in states.values():
                if state.spec.market==market and state.spec.track==ONLINE:
                    self._trade(tx,state,day,decision,reference,quote,quote.raw_hash if quote else None)
            tx.add(key,'paper_done',at,{'session':str(day),'market':market,'filled_at_offer':quote is not None},
                   reason='OBSERVED_QUOTE' if quote else 'EXECUTION_UNAVAILABLE')
            if quote is None:
                tx.add(f'gap:{market}:{day}:paper','gap',at,{'session':str(day),'market':market,'track':ONLINE},
                       reason='EXECUTION_UNAVAILABLE')
        return 'OBSERVED_QUOTE' if quote else 'EXECUTION_UNAVAILABLE'

    def gap(self, market, phase, reason):
        at = self.clock()
        with self.ledger.transaction(recorded_at=at) as tx:
            self.verify_activation(tx,at.date())
            key = f'gap:{market}:{at.date()}:{phase}'
            if key not in tx.keys:
                tx.add(key,'gap',at,{'session':str(at.date()),'market':market,'phase':phase},reason=reason)
        return reason

    def _claim(self, market, phase):
        at = self.clock()
        with self.ledger.transaction(recorded_at=at) as tx:
            self.verify_activation(tx,at.date())
            prefix = f'attempt:{market}:{at.date()}:{phase}:'
            attempts = [r for key,r in tx.keys.items() if key.startswith(prefix)]
            if len(attempts)>=self.plan['data_admission']['max_task_attempts_per_phase']:
                return False
            if attempts and (at-dt(attempts[-1]['recorded_at'])).total_seconds()<30:
                return False
            tx.add(prefix+str(len(attempts)+1),'task_attempt',at,{'market':market,'phase':phase},
                   reason='BOUNDED_PUBLIC_CAPTURE')
        return True

    def tick(self, source):
        """Bounded decision and quote stages, reused by the existing supervisor."""
        if self.mode!='FORWARD':
            raise ValueError('public capture cannot promote an isolated replay')
        rows = self.ledger.verified()
        activation = next((r['payload'] for r in reversed(rows) if r['kind'] in ('activation','kickoff')),None)
        at = self.clock()
        if activation is None or str(at.date())<activation['first_eligible_session']:
            return {'status':'NOT_STARTED'}
        if activation['target_date'] and str(at.date())>activation['target_date']:
            return {'status':'ENDED'}
        index = {r['key']:r for r in rows}
        seconds = (at-opening(at.date())).total_seconds()
        outcome = {}
        for market in MARKETS:
            scope = f'{market}:{at.date()}'
            try:
                if 'decision:'+scope not in index:
                    if seconds>self.plan['data_admission']['max_decision_seconds_after_close']:
                        outcome[market] = self.gap(market,'decision','MISSED_DECISION_WINDOW')
                        continue
                    if not self._claim(market,'decision'):
                        outcome[market] = 'RETRY_LIMIT_OR_THROTTLED'
                        continue
                    evidence = source.clock(self.plan['paper']['max_clock_skew_seconds'])
                    stamp_at = self.clock()
                    with self.ledger.transaction(recorded_at=stamp_at) as tx:
                        tx.add(f'clock:{market}:{len(tx.rows)}','clock_check',evidence['received_at'],evidence,
                               data_hash=evidence['raw_hash'],reason='SOURCE_CLOCK_VERIFIED')
                    outcome[market] = self.close(market,source.bars(market,at.date()-DAY,200))
                if outcome.get(market)!='ENDED' and 'paper:'+scope not in index:
                    if seconds>self.plan['paper']['max_seconds_after_open']:
                        outcome[market] = self.paper(market,None)
                    elif self._claim(market,'paper'):
                        outcome[market] = self.paper(market,source.quote(market))
            except (httpx.HTTPError,KeyError,ValueError) as error:
                if isinstance(error,EvidenceError):
                    raise
                outcome[market] = 'DATA_BLOCKED'
                at_error = self.clock()
                with self.ledger.transaction(recorded_at=at_error) as tx:
                    count = len(tx.rows)
                    tx.add(f'error:{market}:{count}','task_error',at_error,{'market':market,
                           'type':type(error).__name__},reason='PUBLIC_INPUT_REJECTED')
        return outcome
