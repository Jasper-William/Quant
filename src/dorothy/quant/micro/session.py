from datetime import datetime, timedelta
from decimal import Decimal

from pydantic import Field

from ..cost import ONE, ZERO, floor_step
from .book import (
    Account, Order, Position, Rejected, authorize, estimate, executable_price,
    initial_margin, maintenance, mark, qualified, tier_for,
)
from .models import AccountConfig, Funding, Instrument, Leg, Model, Quote, Rebalance, SessionConfig

from .policy import capital_admission, cost_preflight, risk_circuit
from . import capital_policy

TERMINAL = frozenset({'ENDED', 'LIQUIDATED'})
ENTRY = frozenset({'READY', 'RUNNING', 'NO_TRADE'})


class Session(Model):
    id: str
    config: SessionConfig
    started_at: datetime
    deadline: datetime
    opening_equity: Decimal
    peak: Decimal
    opening_fees: Decimal
    opening_funding: Decimal
    opening_turnover: Decimal
    opening_realized: Decimal
    opening_slippage: Decimal
    opening_liquidation_loss: Decimal
    status: str = 'PREFLIGHT'
    close_after: datetime | None = None
    reason: str = 'PREFLIGHT'
    warmup: dict[str, int] = Field(default_factory=dict)
    orders: int = 0
    fills: int = 0
    round_trips: int = 0
    rejections: int = 0
    rebalances: int = 0
    last_rebalance: datetime | None = None
    reductions: dict[str, Decimal] = Field(default_factory=dict)
    reduce_after: datetime | None = None
    max_drawdown: Decimal = ZERO
    best_trade: Decimal | None = None
    worst_trade: Decimal | None = None
    opened_seconds: Decimal = ZERO


class State(Model):
    account_id: str | None = None
    account: Account | None = None
    session: Session | None = None
    rules: dict[str, Instrument] = Field(default_factory=dict)
    quotes: dict[str, Quote] = Field(default_factory=dict)
    at: datetime | None = None
    last_funding: dict[str, datetime] = Field(default_factory=dict)


class Engine:
    def __init__(self, state, now, *, hardened=True):
        if state.at is not None and now < state.at:
            raise Rejected('EVENT_TIME_REVERSED')
        self.state = state
        self.now = now
        self.flows = []
        self.hardened = hardened
        self.event_id = None

    @property
    def account(self):
        return self.state.account

    @property
    def session(self):
        return self.state.session

    @property
    def limits(self):
        return self.session.config.limits

    def set_state(self, **change):
        self.state = self.state.model_copy(update=change)

    def set_account(self, **change):
        self.set_state(account=self.account.model_copy(update=change))

    def set_session(self, **change):
        self.set_state(session=self.session.model_copy(update=change))

    def log(self, kind, **details):
        if self.hardened and self.event_id is not None:
            details = {'flow_id': f'{self.event_id}:{len(self.flows)+1}', 'observed_at': self.now, **details}
        self.flows.append({'type': kind, **details})

    def cancel(self, reason):
        for key, order in self.account.orders.items():
            released = order.plan.reserved * order.remaining / order.plan.quantity
            self.log('CANCEL', order_id=key, group=order.group, released=released, reason=reason)
        self.set_account(orders={})

    def closing(self, reason, state='CLOSING'):
        self.cancel(reason)
        if self.session.close_after is None:
            delay = timedelta(seconds=self.limits.delay_seconds)
            self.set_session(close_after=self.now + delay)
        self.set_session(status=state, reason=reason, reductions={}, reduce_after=None)
        self.log('RISK' if state == 'RISK_STOPPED' else 'STATE', state=state, reason=reason)

    def expiry(self):
        if self.session is None or self.session.status in TERMINAL:
            return
        if self.session.close_after is None and self.now >= self.session.deadline:
            self.closing('SESSION_EXPIRED')
        elif self.session.close_after is None and self.now >= self.session.deadline - timedelta(minutes=self.limits.stop_entry_minutes):
            if self.session.reason != 'ENTRY_CUTOFF':
                self.cancel('ENTRY_CUTOFF')
                self.set_session(reason='ENTRY_CUTOFF')
                self.log('RISK', action='STOP_NEW_ENTRY', reason='ENTRY_CUTOFF')

    def configure(self, ident, body):
        if self.account is not None:
            raise Rejected('ACCOUNT_ALREADY_CONFIGURED')
        config = AccountConfig.model_validate(body)
        if config.fx.observed_at > self.now:
            raise Rejected('FX_NOT_AVAILABLE')
        self.set_state(account=Account.open(config), account_id=ident)
        self.log('ACCOUNT_OPEN', cash=self.account.cash, currency='USDT')

    def start(self, ident, body):
        if self.account is None:
            raise Rejected('ACCOUNT_REQUIRED')
        if (self.session is not None and self.session.status not in TERMINAL
                or self.account.positions or self.account.orders):
            raise Rejected('EXISTING_SESSION_OR_OPEN_EXPOSURE')
        if self.account.cash <= ZERO or self.account.max_drawdown >= self.account.config.max_drawdown:
            raise Rejected('ACCOUNT_RISK_STOP')
        config = SessionConfig.model_validate(body)
        states = {'CASH_ONLY': 'NO_TRADE', 'AUTO': 'NO_TRADE'}
        equity = self.account.cash
        self.set_state(session=Session(
            id=ident, config=config, started_at=self.now, deadline=self.now + timedelta(minutes=config.minutes),
            opening_equity=equity, peak=equity, opening_fees=self.account.fees,
            opening_funding=self.account.funding, opening_turnover=self.account.turnover,
            opening_realized=self.account.realized, opening_slippage=self.account.slippage,
            opening_liquidation_loss=self.account.liquidation_loss,
            status=states.get(config.mode, 'WARMING_UP'),
            reason='CASH_ONLY' if config.mode == 'CASH_ONLY' else 'DATA_PREFLIGHT_REQUIRED',
        ), quotes={})
        self.log('STATE', state=self.session.status, reason=self.session.reason)

    def rule(self, body):
        rule = Instrument.model_validate(body)
        if self.account is None or rule.evidence != self.account.config.evidence:
            raise Rejected('EVIDENCE_MISMATCH')
        if any(order.plan.rule.id == rule.id for order in self.account.orders.values()) or rule.id in self.account.positions:
            raise Rejected('RULE_CHANGE_WITH_EXPOSURE')
        if rule.effective_at > self.now:
            raise Rejected('RULE_NOT_YET_AVAILABLE')
        self.set_state(rules=self.state.rules | {rule.id: rule})
        self.log('RULE_VERSION', instrument=rule.id, version=rule.version)

    def control(self, action):
        if self.session is None or self.session.status in TERMINAL:
            raise Rejected('NO_ACTIVE_SESSION')
        if action == 'pause':
            if self.session.close_after is not None:
                raise Rejected('CLOSING_ALREADY')
            had_partial_hedge = (self.session.config.mode == 'HEDGED_PORTFOLIO'
                                 and self.account.positions and self.account.orders)
            if had_partial_hedge:
                self.closing('HEDGE_INTERRUPTED', 'RISK_STOPPED')
            else:
                self.cancel('PAUSED')
                self.set_session(status='PAUSED', reason='OPERATOR_PAUSE')
        elif action == 'resume':
            if (self.session.status != 'PAUSED' or self.session.close_after
                    or self.now >= self.session.deadline - timedelta(minutes=self.limits.stop_entry_minutes)):
                raise Rejected('RESUME_PREFLIGHT_FAILED')
            self.review_risk()
            if self.session.close_after is not None:
                return
            for key, position in self.account.positions.items():
                qualified(position.plan.rule, self.state.quotes.get(key), self.now,
                          self.limits, self.account.config.evidence)
            cash = self.session.config.mode == 'CASH_ONLY'
            self.set_session(status='NO_TRADE' if cash else 'WARMING_UP', warmup={},
                             reason='CASH_ONLY' if cash else 'FRESH_SIGNAL_REQUIRED')
        elif action == 'close':
            self.closing('OPERATOR_CLOSE')
        elif action == 'end':
            if self.account.positions:
                self.closing('UNRESOLVED_POSITIONS')
                return
            self.cancel('SESSION_ENDED')
            self.set_session(status='ENDED', reason=self.session.reason if self.session.close_after else 'OPERATOR_END')
        self.log('STATE', state=self.session.status, reason=self.session.reason)

    def gate(self, legs):
        self.expiry()
        if (self.session is None or self.session.status not in ENTRY or self.session.close_after
                or self.session.reductions):
            raise Rejected('SESSION_NOT_ACCEPTING_ORDERS')
        mode = self.session.config.mode
        if mode == 'CASH_ONLY' or not 1 <= len(legs) <= (1 if mode == 'SINGLE_ASSET' else 2):
            raise Rejected('PORTFOLIO_MODE_DISALLOWS_ORDERS')
        if mode == 'HEDGED_PORTFOLIO' and (len(legs) != 2 or legs[0].direction == legs[1].direction):
            raise Rejected('OPPOSING_HEDGE_LEGS_REQUIRED')
        if self.now >= self.session.deadline - timedelta(minutes=self.limits.stop_entry_minutes):
            raise Rejected('ENTRY_CUTOFF')
        self.review_risk()
        if self.session.close_after:
            raise Rejected(self.session.reason)
        profile = None
        if self.hardened:
            profile = capital_admission(self.account)
            if self.session.config.purpose == 'PAPER' and self.account.config.evidence == 'PUBLIC':
                if self.limits.circuit is None:
                    raise Rejected('VERSIONED_RISK_POLICY_REQUIRED')
                raise Rejected('INTRADAY_PAPER_ADMISSION_EVIDENCE_MISSING')
        if self.session.orders + len(legs) > self.limits.max_trades:
            raise Rejected('ORDER_COUNT_BUDGET')
        if self.hardened:
            current_rules = {position.plan.rule.id: position.plan.rule for position in self.account.positions.values()}
            current_rules.update({order.plan.rule.id: order.plan.rule for order in self.account.orders.values()})
            for key, rule in current_rules.items():
                qualified(rule, self.state.quotes.get(key), self.now, self.limits, self.account.config.evidence)
        plans = []
        for leg in legs:
            if leg.leverage != 1 and self.session.config.purpose != 'STRESS':
                raise Rejected('LEVERAGE_FOR_STRESS_ONLY')
            rule = self.state.rules.get(leg.instrument)
            if rule is None:
                raise Rejected('RULE_VERSION_UNAVAILABLE')
            quote = self.state.quotes.get(leg.instrument)
            qualified(rule, quote, self.now, self.limits, self.account.config.evidence)
            if self.session.warmup.get(leg.instrument, 0) < self.limits.warmup_quotes:
                raise Rejected('WARMUP_INCOMPLETE')
            if profile:
                available = self.account.metrics(self.state.quotes)['available']
                if not capital_policy.target_allowed(self.account.config.initial_cny,available,leg.notional):
                    raise Rejected('CAPITAL_POLICY_INFEASIBLE')
            plan = estimate(leg, rule, quote, self.limits)
            if self.hardened and rule.id.startswith('OKX:') and self.account.config.evidence == 'PUBLIC':
                if rule.perpetual:
                    raise Rejected('OKX_HISTORICAL_FUNDING_AND_FEE_MODEL_UNVERIFIED')
                raise Rejected('OKX_ACCOUNT_FEE_AND_HISTORICAL_RULES_UNVERIFIED')
            plans.append(plan)
        if self.hardened and self.limits.circuit:
            estimated = sum((cost_preflight(plan, self.state.quotes[plan.rule.id], self.account, self.limits,
                                            quotes=self.state.quotes)['projected_round_trip'] + plan.buffer for plan in plans), ZERO)
            equity = self.account.metrics(self.state.quotes)['equity']
            remaining_loss = equity - self.session.opening_equity * (ONE - self.limits.circuit.start_loss)
            available_cost = self.session.opening_equity*self.limits.max_cost - self.session_cost()
            if estimated >= min(remaining_loss, available_cost):
                raise Rejected('ROUND_TRIP_EXHAUSTS_RISK_BUDGET')
        if self.account.turnover - self.session.opening_turnover + 2 * sum(p.notional for p in plans) > (
            self.session.opening_equity * self.limits.max_turnover_multiple
        ):
            raise Rejected('TURNOVER_BUDGET')
        authorize(self.account, self.state.quotes, plans, self.limits, self.session.opening_equity, self.session_cost())
        if profile:
            self.log('CAPITAL_POLICY', version=profile['policy_version'],config_sha256=profile['config_sha256'],
                     fx=self.account.config.fx.model_dump(mode='json'), status='PAPER_GATE_PASSED')
        return plans

    def reserve(self, ident, legs):
        plans = self.gate(legs)
        orders = self.account.orders.copy()
        for index, plan in enumerate(plans, 1):
            key = f'{ident}:{index}'
            quote = self.state.quotes[plan.rule.id]
            immediate_price = quote.ask if plan.leg.direction.sign > ZERO else quote.bid
            passive = (plan.leg.order_type == 'LIMIT'
                       and (plan.price - immediate_price) * plan.leg.direction.sign < ZERO)
            orders[key] = Order(plan=plan, remaining=plan.quantity, group=ident, passive_limit=passive,
                                executable_after=self.now + timedelta(seconds=self.limits.delay_seconds))
            self.log('RESERVE', group=ident, order_id=key, instrument=plan.rule.id,
                     margin=plan.margin, fees=plan.fees, buffer=plan.buffer, reserved=plan.reserved)
        self.set_account(orders=orders)
        self.set_session(status='RUNNING', reason='ORDERS_RESERVED', orders=self.session.orders + len(plans))

    def rebalance(self, body):
        request = Rebalance.model_validate(body)
        if (not self.session or self.session.status not in ENTRY or self.session.close_after
                or self.session.reductions or self.account.orders or not self.account.positions):
            raise Rejected('REBALANCE_PREFLIGHT_FAILED')
        if self.session.config.purpose == 'PAPER' and not request.validated:
            raise Rejected('RISK_IMPROVEMENT_UNVERIFIED')
        if self.session.rebalances >= self.limits.max_rebalances or (
            self.session.last_rebalance is not None and
            self.now - self.session.last_rebalance < timedelta(seconds=self.limits.rebalance_cooldown_seconds)
        ):
            raise Rejected('REBALANCE_FREQUENCY_LIMIT')
        if self.now >= self.session.deadline - timedelta(minutes=self.limits.stop_entry_minutes):
            raise Rejected('ENTRY_CUTOFF')
        if set(request.targets) != set(self.account.positions):
            raise Rejected('REBALANCE_MUST_COVER_EXISTING_LEGS')
        equity = self.account.metrics(self.state.quotes)['equity']
        if equity <= ZERO:
            raise Rejected('ACCOUNT_RISK_STOP')
        quantities, shares = {}, []
        costs = turnover = ZERO
        for key, position in self.account.positions.items():
            rule, quote = position.plan.rule, self.state.quotes.get(key)
            qualified(rule, quote, self.now, self.limits, self.account.config.evidence)
            unit = mark(rule, quote) * rule.multiplier
            existing = unit * position.quantity
            target = request.targets[key]
            if target > existing:
                raise Rejected('AUTOMATIC_REBALANCE_CANNOT_INCREASE_EXPOSURE')
            quantity = floor_step((existing - target) / unit, rule.quantity_step)
            shares.append(quantity / position.quantity)
            value = quantity * unit
            if value < max(rule.min_notional, self.limits.rebalance_min_notional,
                           equity * self.limits.rebalance_weight_delta):
                continue
            exit_price = executable_price(rule, quote, position.plan.leg.direction.execution(closing=True))
            costs += quantity * rule.multiplier * (exit_price * rule.taker + abs(quote.mid - exit_price))
            turnover += value
            quantities[key] = quantity
        if not quantities:
            raise Rejected('REBALANCE_BELOW_THRESHOLD')
        if self.session.config.mode == 'HEDGED_PORTFOLIO' and (
            len(quantities) != 2 or max(shares) - min(shares) > Decimal('0.02')
        ):
            raise Rejected('REBALANCE_WOULD_BREAK_HEDGE')
        if costs >= request.improvement or costs+self.session_cost() >= self.session.opening_equity*self.limits.max_cost:
            raise Rejected('REBALANCE_COST_EXCEEDS_BENEFIT_OR_BUDGET')
        if turnover+self.account.turnover-self.session.opening_turnover > (
            self.session.opening_equity*self.limits.max_turnover_multiple
        ):
            raise Rejected('TURNOVER_BUDGET')
        delay = timedelta(seconds=self.limits.delay_seconds)
        self.set_session(reductions=quantities, reduce_after=self.now + delay, last_rebalance=self.now,
                         rebalances=self.session.rebalances + 1)
        self.log('REBALANCE', quantities=quantities, estimated_cost=costs, evidence=request.evidence,
                 action='REDUCE_POSITION')

    def session_cost(self):
        return self.account.fees - self.session.opening_fees + max(ZERO, self.session.opening_funding - self.account.funding)

    def review_risk(self):
        metrics = self.account.metrics(self.state.quotes)
        equity = metrics['equity']
        peak = max(self.session.peak, equity)
        drawdown = (peak - equity) / peak
        self.set_session(peak=peak, max_drawdown=max(drawdown, self.session.max_drawdown))
        if self.session.close_after:
            return
        circuit = risk_circuit(self.session, equity) if self.hardened else None
        if equity <= ZERO or self.account.max_drawdown >= self.account.config.max_drawdown:
            self.closing('ACCOUNT_RISK_STOP', 'RISK_STOPPED')
        elif drawdown >= self.limits.session_loss or self.session_cost() >= self.session.opening_equity * self.limits.max_cost:
            self.closing('SESSION_RISK_STOP', 'RISK_STOPPED')
        elif circuit:
            self.closing(circuit, 'RISK_STOPPED')
            self.log('CIRCUIT', version=self.limits.circuit.version, equity=equity,
                     initial=self.session.opening_equity, peak=peak, reason=circuit)
        elif metrics['gross_leverage'] is not None and (
            metrics['gross_leverage'] > self.limits.max_gross_leverage
            or abs(metrics['net_leverage']) > self.limits.max_net_leverage
            or metrics['margin_utilization'] > self.limits.max_margin_fraction
        ):
            self.closing('PORTFOLIO_RISK_STOP', 'RISK_STOPPED')

    def tick(self):
        if not self.session or self.session.status in TERMINAL or self.session.close_after:
            return
        if self.account.positions or self.account.orders:
            rules = {position.plan.rule.id: position.plan.rule for position in self.account.positions.values()}
            rules.update({order.plan.rule.id: order.plan.rule for order in self.account.orders.values()})
            for key, rule in rules.items():
                try:
                    qualified(rule, self.state.quotes.get(key), self.now, self.limits, self.account.config.evidence)
                except Rejected as error:
                    self.closing(str(error), 'RISK_STOPPED')
                    return
        self.hedge_timeout()

    def hedge_timeout(self):
        if self.session.config.mode != 'HEDGED_PORTFOLIO' or self.session.close_after:
            return
        pending_groups = {order.group for order in self.account.orders.values()}
        if any(position.group in pending_groups and self.now - position.opened_at >= timedelta(
                seconds=self.limits.hedge_wait_seconds) for position in self.account.positions.values()):
            self.closing('UNHEDGED_EXECUTION_TIMEOUT', 'RISK_STOPPED')

    def quote(self, body):
        if self.session is None or self.session.status in TERMINAL:
            raise Rejected('NO_ACTIVE_SESSION')
        quote = Quote.model_validate(body)
        old = self.state.quotes.get(quote.instrument)
        rule = self.state.rules.get(quote.instrument)
        if rule is None:
            raise Rejected('RULE_VERSION_UNAVAILABLE')
        if old and quote.observed_at <= old.observed_at:
            raise Rejected('QUOTE_OUT_OF_ORDER')
        try:
            qualified(rule, quote, self.now, self.limits, self.account.config.evidence)
        except Rejected as error:
            if str(error) in {'STALE_QUOTE', 'RULE_VERSION_UNAVAILABLE', 'PERPETUAL_PRICES_UNAVAILABLE'}:
                self.closing(str(error), 'RISK_STOPPED')
                return
            raise
        warmup = self.session.warmup.copy()
        if old and quote.observed_at - old.observed_at > timedelta(seconds=self.limits.quote_age_seconds):
            warmup[rule.id] = 0
            if self.account.orders or self.account.positions:
                self.closing('QUOTE_GAP', 'RISK_STOPPED')
        warmup[rule.id] = warmup.get(rule.id, 0) + 1
        quotes = self.state.quotes | {rule.id: quote}
        self.set_state(quotes=quotes, account=self.account.mark_to_market(quotes))
        self.set_session(warmup=warmup)
        if self.session.status == 'WARMING_UP' and warmup[rule.id] >= self.limits.warmup_quotes:
            self.set_session(status='READY', reason='WARMUP_COMPLETE')
        self.hedge_timeout()
        self.check_position(rule.id, quote)
        self.review_risk()
        self.fill_orders(quote)

    def check_position(self, key, quote):
        position = self.account.positions.get(key)
        if not position:
            return
        rule = position.plan.rule
        price = mark(rule, quote)
        minimum = maintenance(position, price) if rule.perpetual else None
        illiquid = minimum is None and rule.perpetual
        if illiquid and self.session.close_after is None:
            self.closing('MAINTENANCE_TIER_UNAVAILABLE', 'RISK_STOPPED')
        close_fee = abs(position.signed(price)) * (rule.liquidation_fee + rule.taker)
        liquidated = minimum is not None and (
            position.margin + position.funding + position.pnl(price) <= minimum + close_fee
        )
        stop = position.plan.leg.stop_loss
        risk_exit = (stop is not None and (price - stop) * position.plan.leg.direction.sign <= ZERO
                     or self.now - position.opened_at >= timedelta(minutes=self.limits.max_holding_minutes))
        if risk_exit and self.session.close_after is None and not liquidated:
            self.closing('STOP_OR_HOLDING_LIMIT', 'RISK_STOPPED')
        if liquidated or (self.session.close_after is not None and quote.observed_at >= self.session.close_after):
            self.exit_position(key, quote, position, liquidated=liquidated)
        elif key in self.session.reductions and quote.observed_at >= self.session.reduce_after:
            target = self.session.reductions[key]
            filled = self.exit_position(key, quote, position, liquidated=False, requested=target)
            if filled:
                remaining = self.session.reductions.copy()
                if filled < target:
                    remaining[key] -= filled
                else:
                    remaining.pop(key)
                self.set_session(reductions=remaining, reduce_after=self.session.reduce_after if remaining else None)

    def exit_position(self, key, quote, position, *, liquidated, requested=None):
        rule = position.plan.rule
        side = position.plan.leg.direction.execution(closing=True)
        price = executable_price(rule, quote, side)
        cap = quote.bid_size if side == 'SELL' else quote.ask_size
        quantity = position.quantity if liquidated else min(position.quantity, floor_step(cap, rule.quantity_step))
        if requested is not None:
            quantity = min(requested, quantity)
        notional = price * quantity * rule.multiplier
        if price <= ZERO or quantity <= ZERO or (not liquidated and (
            notional < rule.min_notional or quantity < (rule.min_quantity or ZERO)
        )):
            self.log('CLOSE_PENDING', instrument=key, reason='PRICE_SIZE_OR_MINIMUM')
            return ZERO
        share = quantity / position.quantity
        fee = notional * (rule.taker + (rule.liquidation_fee if liquidated else ZERO))
        pnl = position.pnl(price) * share
        if liquidated:
            collateral = max(ZERO, position.margin + position.funding)
            fee = min(fee, max(ZERO, collateral + pnl))
            pnl = max(pnl, -collateral)
        positions = self.account.positions.copy()
        finished = quantity == position.quantity
        realized_trade = pnl - fee + (position.funding - position.entry_fees) * share
        if finished:
            del positions[key]
        else:
            positions[key] = position.model_copy(update={
                'quantity': position.quantity - quantity, 'margin': position.margin * (ONE - share),
                'buffer': position.buffer * (ONE - share), 'funding': position.funding * (ONE - share),
                'entry_fees': position.entry_fees * (ONE - share), 'closed_net': position.closed_net + realized_trade,
                **({'changed_at': quote.observed_at} if self.hardened else {}),
            })
        loss = max(ZERO, -pnl + fee) if liquidated else ZERO
        cash_delta = pnl - fee
        trades = (self.session.best_trade, self.session.worst_trade)
        net_trade = position.closed_net + realized_trade
        best = max(net_trade, trades[0]) if trades[0] is not None else net_trade
        worst = min(net_trade, trades[1]) if trades[1] is not None else net_trade
        self.set_account(positions=positions, cash=self.account.cash + cash_delta, realized=self.account.realized + pnl,
                         fees=self.account.fees + fee, turnover=self.account.turnover + notional,
                         liquidation_loss=self.account.liquidation_loss + loss,
                         slippage=self.account.slippage + abs(quote.mid - price) * quantity * rule.multiplier)
        self.set_session(fills=self.session.fills + 1, round_trips=self.session.round_trips + int(finished),
                         best_trade=best if finished else trades[0], worst_trade=worst if finished else trades[1],
                         opened_seconds=self.session.opened_seconds + (
                             Decimal(str((self.now - position.opened_at).total_seconds())) if finished else ZERO))
        self.log('LIQUIDATION' if liquidated else 'FILL_CLOSE', instrument=key, group=position.group,
                 quantity=quantity, price=price, mark=mark(rule, quote), notional=notional, fee=fee,
                 realized=pnl, cash_delta=cash_delta, margin_released=position.margin * share)
        if liquidated:
            self.closing('LEG_LIQUIDATED', 'RISK_STOPPED')
            if not positions and self.account.cash <= ZERO:
                self.set_session(status='LIQUIDATED')
        return quantity

    def fill_orders(self, quote):
        if self.hardened and self.account.orders:
            try:
                capital_admission(self.account)
            except Rejected as exc:
                self.cancel(str(exc))
            if self.account.config.evidence == 'PUBLIC' and self.session.config.purpose == 'PAPER':
                self.cancel('INTRADAY_PAPER_ADMISSION_EVIDENCE_MISSING')
        for key, order in list(self.account.orders.items()):
            if key not in self.account.orders or order.plan.rule.id != quote.instrument:
                continue
            if quote.observed_at < order.executable_after or self.session.status != 'RUNNING':
                continue
            plan = order.plan
            current = self.account.positions.get(quote.instrument)
            rule, leg = plan.rule, plan.leg
            side = leg.direction.execution()
            price = executable_price(rule, quote, side)
            raw = quote.ask if side == 'BUY' else quote.bid
            if leg.order_type == 'LIMIT' and (price - leg.trigger) * leg.direction.sign > ZERO:
                continue
            if leg.order_type == 'STOP' and (raw - leg.trigger) * leg.direction.sign < ZERO:
                continue
            size = quote.ask_size if side == 'BUY' else quote.bid_size
            quantity = min(order.remaining, floor_step(size, rule.quantity_step))
            notional = price * quantity * rule.multiplier
            if notional < rule.min_notional or quantity <= ZERO or quantity < (rule.min_quantity or ZERO):
                continue
            total_quantity = quantity + (current.quantity if current else ZERO)
            tier = tier_for(rule, notional + (abs(current.signed(price)) if current else ZERO), total_quantity)
            if price > plan.price or (rule.perpetual and (tier is None or leg.leverage > tier.leverage)):
                self.log('REJECT', order_id=key, group=order.group, reason='FILL_EXCEEDS_RESERVED_RISK')
                self.set_session(rejections=self.session.rejections + 1)
                self.closing('HEDGE_OR_ORDER_FILL_REJECTED', 'RISK_STOPPED')
                return
            self.enter_position(key, order, current, quote, price, quantity, notional)
            self.review_risk()

    def enter_position(self, key, order, current, quote, price, quantity, notional):
        plan = order.plan
        rule = plan.rule
        margin = initial_margin(rule, notional, quantity, plan.leg.leverage)
        fee = notional * (rule.maker if order.passive_limit else rule.taker)
        buffer = notional * (rule.taker * (ONE + self.limits.stress_move) + rule.funding_buffer)
        orders = self.account.orders.copy()
        remaining = order.remaining - quantity
        if remaining == ZERO:
            del orders[key]
        else:
            orders[key] = order.model_copy(update={'remaining': remaining})
        if current:
            combined = current.quantity + quantity
            position = current.model_copy(update={
                'entry': (current.entry * current.quantity + price * quantity) / combined,
                'quantity': combined, 'margin': current.margin + margin, 'buffer': current.buffer + buffer,
                'entry_fees': current.entry_fees + fee,
                **({'changed_at': quote.observed_at} if self.hardened else {}),
            })
        else:
            position = Position(plan=plan, quantity=quantity, entry=price, opened_at=self.now,
                                group=order.group, margin=margin, buffer=buffer, entry_fees=fee,
                                changed_at=quote.observed_at if self.hardened else None)
        self.set_account(orders=orders, positions=self.account.positions | {rule.id: position},
                         cash=self.account.cash - fee, fees=self.account.fees + fee,
                         turnover=self.account.turnover + notional,
                         slippage=self.account.slippage + abs(quote.mid - price) * quantity * rule.multiplier)
        self.set_session(fills=self.session.fills + 1)
        self.log('FILL_OPEN', order_id=key, group=order.group, instrument=rule.id, price=price,
                 reference=quote.mid, quantity=quantity, notional=notional, fee=fee, cash_delta=-fee,
                 margin=margin, remaining=remaining)

    def funding(self, body):
        item = Funding.model_validate(body)
        if self.account is None or self.session is None:
            raise Rejected('NO_ACTIVE_SESSION')
        position = self.account.positions.get(item.instrument)
        prior = self.state.last_funding.get(item.instrument)
        if prior is not None and prior >= item.settled_at:
            raise Rejected('FUNDING_ALREADY_SETTLED')
        if not position or not position.opened_at < item.settled_at <= item.available_at <= self.now:
            raise Rejected('FUNDING_WITHOUT_ELIGIBLE_POSITION')
        rule = position.plan.rule
        if self.hardened:
            if item.kind == 'INDICATIVE' or (rule.evidence == 'PUBLIC' and item.kind != 'FINAL'):
                raise Rejected('FINAL_FUNDING_REQUIRED')
            if rule.id.startswith('OKX:') and item.snapshot != rule.venue_snapshot:
                raise Rejected('FUNDING_RULE_SNAPSHOT_MISMATCH')
            if position.changed_at is not None and position.changed_at >= item.settled_at:
                self.closing('FUNDING_POSITION_BOUNDARY_UNCERTAIN', 'RISK_STOPPED')
                raise Rejected('FUNDING_POSITION_BOUNDARY_UNCERTAIN')
        if (not rule.effective_at <= item.settled_at < rule.expires_at
                or item.settled_at.hour not in rule.funding_hours_utc
                or item.settled_at.minute or item.settled_at.second or item.settled_at.microsecond):
            raise Rejected('FUNDING_OUTSIDE_RULE_SCHEDULE')
        theoretical = -position.signed(item.mark) * item.rate
        delta = max(theoretical, -(position.margin + position.funding))
        position = position.model_copy(update={'funding': position.funding + delta})
        self.set_account(cash=self.account.cash + delta, funding=self.account.funding + delta,
                         positions=self.account.positions | {item.instrument: position})
        self.set_state(last_funding=self.state.last_funding | {item.instrument: item.settled_at})
        self.log('FUNDING', instrument=item.instrument, cash_delta=delta, settlement=item.settled_at,
                 **({'assessed': theoretical, 'unapplied': theoretical-delta} if self.hardened else {}))
        self.review_risk()

    def apply(self, ident, action, body):
        self.event_id = ident
        self.expiry()
        try:
            if action == 'configure':
                self.configure(ident, body)
            elif action == 'start':
                self.start(ident, body)
            elif action in {'pause', 'resume', 'close', 'end'}:
                self.control(action)
            elif action == 'rule':
                self.rule(body)
            elif action == 'quote':
                self.quote(body)
            elif action == 'reserve':
                if self.session and self.session.config.mode == 'AUTO':
                    raise Rejected('AUTO_REQUIRES_SIGNAL_ALLOCATION')
                self.reserve(ident, [Leg.model_validate(item) for item in body['legs']])
            elif action == 'allocate':
                from .portfolio import Allocation, allocate
                result = allocate(self, Allocation.model_validate(body))
                self.log('ALLOCATION', **result)
                if result['decision'] == 'ALLOW':
                    self.reserve(ident, result['legs'])
                elif self.session and self.session.status in ENTRY and not self.account.positions:
                    self.set_session(status='NO_TRADE', reason=result['reason'])
            elif action == 'rebalance':
                self.rebalance(body)
            elif action == 'funding':
                self.funding(body)
            elif action == 'tick':
                self.tick()
            else:
                raise Rejected('UNKNOWN_COMMAND')
        except Rejected as error:
            self.log('REJECT', action=action, reason=str(error))
            if self.session and self.session.status not in TERMINAL:
                self.set_session(rejections=self.session.rejections + 1)
        if self.account:
            self.set_state(account=self.account.mark_to_market(self.state.quotes))
        self.set_state(at=self.now)
        return self.state, self.flows
