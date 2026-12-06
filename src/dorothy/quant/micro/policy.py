from decimal import Decimal

from ..cost import ONE, ZERO
from . import capital_policy
from .book import Rejected, executable_price, initial_margin, maintenance, Position

CAPITAL_POLICY_VERSION = 'capital-v4.2-pending-muse'
EVENT_VERSION = 'v4.2:'


def capital_admission(account):
    cfg = account.config
    if cfg.capital_policy == capital_policy.VERSION:
        if capital_policy.ratio(cfg.initial_cny) is None:
            raise Rejected('CAPITAL_TIER_NOT_APPROVED')
        return capital_policy.policy()
    if cfg.initial_cny == Decimal(100):
        raise Rejected('CAPITAL_100_ORIGINAL_POLICY_MISSING')
    return None


def risk_circuit(session, equity):
    policy = session.config.limits.circuit
    if policy is None:
        return None
    change = (equity - session.opening_equity) / session.opening_equity
    if change <= -policy.start_loss:
        return 'START_EQUITY_LOSS_CIRCUIT'
    if policy.profit_limit is not None and change >= policy.profit_limit:
        return 'START_EQUITY_PROFIT_CIRCUIT'
    return None


def cost_preflight(plan, quote, account, limits, *, quotes=None):
    metrics = account.metrics(quotes if quotes is not None else {plan.rule.id: quote})
    rule = plan.rule
    opening = plan.price * plan.quantity * rule.multiplier
    closing_price = executable_price(rule, quote, plan.leg.direction.execution(closing=True))
    closing = closing_price * plan.quantity * rule.multiplier
    fee = (opening + closing) * rule.taker
    friction = (abs(plan.price - quote.mid) + abs(closing_price - quote.mid)) * plan.quantity * rule.multiplier
    reserve = plan.buffer
    equity = metrics['equity']
    notional = plan.notional
    distance = None
    status = 'NOT_APPLICABLE'
    if rule.perpetual:
        # With contract-count tiers the size stays fixed as the mark changes.
        tier = rule.tier(notional, plan.quantity)
        if tier is None or tier.max_contracts is None:
            status = 'VARIABLE_TIER_OR_RULES_UNVERIFIED'
        else:
            position = Position(plan=plan, quantity=plan.quantity, entry=plan.price,
                                opened_at=quote.observed_at, group='preview', margin=plan.margin, buffer=reserve)
            unit = plan.quantity * rule.multiplier
            margin = initial_margin(rule, notional, plan.quantity, plan.leg.leverage)
            rates = maintenance(position, quote.mark)/(unit*quote.mark) + rule.taker + rule.liquidation_fee
            sign = plan.leg.direction.sign
            if rates < ONE:
                trigger = (sign*plan.price - margin/unit)/(sign-rates)
                if trigger > ZERO:
                    distance = max(ZERO, sign*(quote.mark-trigger)/quote.mark)
            status = 'APPROXIMATE_FIXED_SIZE_NO_FUTURE_FUNDING'
    total = fee + friction
    return {'entry_notional': opening, 'exit_notional': closing, 'fees': fee, 'spread_slippage': friction,
            'projected_round_trip': total, 'funding': 'UNKNOWN' if rule.perpetual else 'NOT_APPLICABLE',
            'funding_reserve': reserve, 'share_equity': total/equity if equity > ZERO else None,
            'breakeven_approximate': total/notional, 'liquidation_distance': distance,
            'liquidation_distance_status': status, 'available': metrics['available'],
            'minimum_contracts': rule.min_quantity, 'minimum_notional': rule.min_notional,
            'rounded_quantity': plan.quantity, 'reserved': plan.reserved,
            'risk_budgets': {'trade': limits.max_order_risk, 'portfolio': limits.max_portfolio_risk,
                             'session': limits.session_loss, 'account': account.config.max_drawdown}}


def leverage_state(leverage, purpose, *, rule_cap=100):
    from .models import LEVERAGES

    if type(leverage) is not int or leverage not in LEVERAGES or leverage > rule_cap:
        return 'REJECTED'
    if leverage > 1:
        return 'STRESS_ONLY' if purpose == 'STRESS' else 'BLOCKED'
    return 'SUPPORTED'
