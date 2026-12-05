from ...quant.cost import Costs, ZERO, amount


def research_costs(bps, *, min_notional=0, quantity_step='0.000000000001', price_tick='0.000000000001'):
    """Represent combined per-side friction once in the shared Costs model."""
    return Costs(buy_fee_bps=amount(bps),sell_fee_bps=amount(bps),buy_slippage_bps=ZERO,
                 sell_slippage_bps=ZERO,quantity_step=quantity_step,price_tick=price_tick,
                 min_notional=min_notional,source='V45 combined assumption; not a posted commission')
