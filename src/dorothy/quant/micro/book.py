from datetime import datetime, timedelta
from decimal import Decimal, ROUND_CEILING

from pydantic import Field

from ..cost import ONE, ZERO, floor_step
from .models import AccountConfig, Instrument, Leg, Limits, Model, Quote


class Rejected(ValueError):
    """A stable reason that can be recorded in the paper ledger."""


class Plan(Model):
    leg: Leg
    rule: Instrument
    quantity: Decimal
    price: Decimal
    notional: Decimal
    margin: Decimal
    fees: Decimal
    risk: Decimal

    @property
    def buffer(self):
        return self.notional * self.rule.funding_buffer

    @property
    def reserved(self):
        return self.margin + self.fees + self.buffer


class Order(Model):
    plan: Plan
    remaining: Decimal
    executable_after: datetime
    group: str
    passive_limit: bool = False


class Position(Model):
    plan: Plan
    quantity: Decimal
    entry: Decimal
    opened_at: datetime
    group: str
    margin: Decimal
    buffer: Decimal
    funding: Decimal = ZERO
    entry_fees: Decimal = ZERO
    closed_net: Decimal = ZERO
    changed_at: datetime | None = Field(default=None, exclude_if=lambda value: value is None)

    def signed(self, price):
        return self.plan.leg.direction.sign * self.quantity * self.plan.rule.multiplier * price

    def pnl(self, price):
        return self.signed(price - self.entry)


class Account(Model):
    config: AccountConfig
    cash: Decimal
    peak: Decimal
    max_drawdown: Decimal = ZERO
    fees: Decimal = ZERO
    funding: Decimal = ZERO
    realized: Decimal = ZERO
    liquidation_loss: Decimal = ZERO
    slippage: Decimal = ZERO
    turnover: Decimal = ZERO
    orders: dict[str, Order] = Field(default_factory=dict)
    positions: dict[str, Position] = Field(default_factory=dict)

    @classmethod
    def open(cls, config):
        return cls(config=config, cash=config.principal, peak=config.principal)

    def metrics(self, quotes):
        unrealized = gross = net = margin = buffers = ZERO
        for key, position in self.positions.items():
            quote = quotes.get(key)
            price = mark(position.plan.rule, quote) if quote else None
            if price is None:
                price = position.entry
            unrealized += position.pnl(price)
            signed = position.signed(price)
            gross += abs(signed)
            net += signed
            margin += position.margin
            buffers += position.buffer
        equity = self.cash + unrealized
        pending = sum((order.plan.reserved * order.remaining / order.plan.quantity
                       for order in self.orders.values()), ZERO)
        risk_reserve = max(ZERO, equity) * self.config.cash_reserve
        return dict(cash=self.cash, equity=equity, equity_cny=equity * self.config.fx.cny_per_usdt,
                    unrealized=unrealized, realized=self.realized, used_margin=margin,
                    pending=pending, position_buffer=buffers, risk_reserve=risk_reserve,
                    available=min(self.cash, equity) - margin - pending - buffers - risk_reserve,
                    gross=gross, net=net, fees=self.fees, funding=self.funding,
                    liquidation_loss=self.liquidation_loss, slippage=self.slippage,
                    gross_leverage=gross / equity if equity > ZERO else None,
                    net_leverage=net / equity if equity > ZERO else None,
                    margin_utilization=margin / equity if equity > ZERO else None,
                    drawdown=(self.peak - equity) / self.peak if self.peak > ZERO else ZERO)

    def mark_to_market(self, quotes):
        equity = self.metrics(quotes)['equity']
        peak = max(equity, self.peak)
        return self.model_copy(update={'peak': peak, 'max_drawdown': max(self.max_drawdown, (peak - equity) / peak)})


def mark(rule, quote):
    return quote.mark if rule.perpetual else quote.mid


def tier_for(rule, notional, quantity=None):
    return rule.tier(notional, quantity)


def initial_margin(rule, notional, quantity, leverage):
    tier = tier_for(rule, notional, quantity)
    mandated = tier.initial if tier is not None and tier.initial is not None else ZERO
    return notional * max(ONE / leverage, mandated) if mandated else notional / leverage


def maintenance(position, price):
    rule = position.plan.rule
    notional = abs(position.signed(price))
    tier = tier_for(rule, notional, position.quantity)
    if tier is None:
        return None
    return max(ZERO, notional * tier.maintenance - tier.deduction)


def executable_price(rule, quote, side):
    if side == 'BUY':
        raw = quote.ask * (ONE + rule.slippage)
        return (raw / rule.price_tick).to_integral_value(rounding=ROUND_CEILING) * rule.price_tick
    return floor_step(quote.bid * (ONE - rule.slippage), rule.price_tick)


def qualified(rule, quote, now, limits, evidence):
    if quote is None or rule.id != quote.instrument:
        raise Rejected('DATA_MISSING')
    if rule.evidence != evidence or quote.evidence != evidence:
        raise Rejected('EVIDENCE_MISMATCH')
    if not rule.effective_at <= now < rule.expires_at:
        raise Rejected('RULE_VERSION_UNAVAILABLE')
    if not quote.observed_at <= quote.available_at <= now:
        raise Rejected('QUOTE_NOT_AVAILABLE')
    if now - quote.observed_at > timedelta(seconds=limits.quote_age_seconds):
        raise Rejected('STALE_QUOTE')
    if rule.perpetual and (quote.mark is None or quote.index is None):
        raise Rejected('PERPETUAL_PRICES_UNAVAILABLE')


def estimate(leg: Leg, rule: Instrument, quote: Quote, limits: Limits) -> Plan:
    if not rule.perpetual and (leg.direction.sign < ZERO or leg.leverage != 1):
        raise Rejected('SPOT_SHORT_OR_LEVERAGE')
    side = leg.direction.execution()
    price = executable_price(rule, quote, side)
    if leg.trigger is not None and leg.trigger % rule.price_tick:
        raise Rejected('TRIGGER_OFF_TICK')
    if leg.order_type == 'LIMIT':
        price = leg.trigger
    elif leg.order_type == 'STOP' and side == 'BUY':
        raw = leg.trigger * (ONE + rule.slippage)
        trigger_price = (raw / rule.price_tick).to_integral_value(rounding=ROUND_CEILING) * rule.price_tick
        price = max(price, trigger_price)
    if price <= ZERO:
        raise Rejected('PRICE_BELOW_TICK')
    quantity = floor_step(leg.notional / (price * rule.multiplier), rule.quantity_step)
    notional = quantity * price * rule.multiplier
    if quantity <= ZERO or quantity < (rule.min_quantity or ZERO) or notional < rule.min_notional:
        raise Rejected('BELOW_MINIMUM_ORDER')
    if rule.perpetual:
        tier = tier_for(rule, notional, quantity)
        if tier is None or leg.leverage > tier.leverage:
            raise Rejected('LEVERAGE_TIER_EXCEEDED')
    if leg.stop_loss is not None and (leg.stop_loss - price) * leg.direction.sign >= ZERO:
        raise Rejected('STOP_LOSS_WRONG_SIDE')
    margin = initial_margin(rule, notional, quantity, leg.leverage)
    exit_price = executable_price(rule, quote, leg.direction.execution(closing=True))
    exit_price = max(exit_price, price) * (ONE + limits.stress_move)
    fees = (price + exit_price) * quantity * rule.multiplier * rule.taker
    friction = max(ZERO, (price - quote.mid) * leg.direction.sign) * quantity * rule.multiplier
    return Plan(leg=leg, rule=rule, quantity=quantity, price=price, notional=notional,
                margin=margin, fees=fees, risk=notional * limits.stress_move + fees + friction)


def authorize(account, quotes, plans, limits, session_equity, session_cost):
    current = account.metrics(quotes)
    equity = current['equity']
    if equity <= ZERO or current['drawdown'] >= account.config.max_drawdown:
        raise Rejected('ACCOUNT_RISK_STOP')
    positions = {position.plan.rule.asset for position in account.positions.values()}
    pending = {order.plan.rule.asset for order in account.orders.values()}
    assets = [plan.rule.asset for plan in plans]
    if len(set(assets)) != len(assets) or set(assets) & (positions | pending):
        raise Rejected('DUPLICATE_ASSET')
    if len(positions | pending | set(assets)) > 2:
        raise Rejected('PORTFOLIO_POSITION_LIMIT')
    if any(plan.notional > equity * limits.max_asset_weight for plan in plans):
        raise Rejected('ASSET_CONCENTRATION')
    if any(plan.risk > equity * limits.max_order_risk for plan in plans):
        raise Rejected('ORDER_RISK_BUDGET')
    all_pending = [(order.plan, order.remaining / order.plan.quantity) for order in account.orders.values()]
    exposures = [(plan.notional * plan.leg.direction.sign, plan.margin, plan.risk, plan.fees)
                 for plan in plans]
    exposures.extend((p.notional * share * p.leg.direction.sign, p.margin * share,
                      p.risk * share, p.fees * share) for p, share in all_pending)
    gross = sum((abs(entry[0]) for entry in exposures), current['gross'])
    net = sum((entry[0] for entry in exposures), current['net'])
    margin = sum((entry[1] for entry in exposures), current['used_margin'])
    risk = sum((entry[2] for entry in exposures), current['gross'] * limits.stress_move)
    costs = sum((entry[3] for entry in exposures), session_cost + current['position_buffer'])
    if gross > equity * limits.max_gross_leverage or abs(net) > equity * limits.max_net_leverage:
        raise Rejected('PORTFOLIO_EXPOSURE_LIMIT')
    if margin > equity * limits.max_margin_fraction or risk > equity * limits.max_portfolio_risk:
        raise Rejected('PORTFOLIO_RISK_BUDGET')
    if costs >= session_equity * limits.max_cost:
        raise Rejected('SESSION_COST_BUDGET')
    if sum((plan.reserved for plan in plans), ZERO) > current['available']:
        raise Rejected('INSUFFICIENT_SHARED_FUNDS')


def projected_costs(plan, quote, principal):
    """Keep cost assumptions distinct from posted maker and taker fees."""
    rule = plan.rule
    quantity = plan.quantity * rule.multiplier
    entry = executable_price(rule, quote, plan.leg.direction.execution())
    exit_ = executable_price(rule, quote, plan.leg.direction.execution(closing=True))
    base_fee = quantity * (entry + exit_) * rule.taker
    execution = quantity * (abs(entry - quote.mid) + abs(exit_ - quote.mid))
    baseline = base_fee + execution
    return {label: {'fees': base_fee*scale, 'spread_and_slippage': execution*scale,
                    'round_trip': baseline*scale, 'share_initial_equity': baseline*scale/principal,
                    'breakeven_move': baseline*scale/plan.notional,
                    'evidence': 'SCENARIO_ASSUMPTION'} for label, scale in (
                        ('LOW', Decimal('0.5')), ('BASE', ONE), ('HIGH', Decimal('2')))}


def position_status(position, quote):
    price = mark(position.plan.rule, quote) if quote else None
    return {'price': price, 'mark_status': 'AVAILABLE' if price is not None else 'UNAVAILABLE',
            'notional': position.signed(price) if price is not None else None,
            'unrealized': position.pnl(price) if price is not None else None,
            'maintenance': maintenance(position, price) if position.plan.rule.perpetual and price is not None else None}
