from datetime import timedelta
from decimal import Decimal

from .models import utc

EVENT = 'ma-cross-event-v1'
STATE = 'ma-trend-state-v1'


def entry(bars, *, decision, interval, fast, slow, strategy, last_entry=None, cooldown=timedelta(0)):
    """Evaluate one instrument from complete candles that were visible at decision."""
    decision = utc(decision)
    if strategy not in (EVENT, STATE) or not 1 <= fast < slow <= 1440 or interval <= timedelta(0):
        raise ValueError('invalid registered entry protocol')
    if last_entry is not None and decision <= utc(last_entry) + cooldown:
        return {'status':'NO_TRADE','reason':'COOLDOWN_OR_DUPLICATE'}
    known = sorted((bar for bar in bars if bar.closed_at <= bar.available_at <= decision),
                   key=lambda bar: bar.closed_at)[-(slow+1):]
    if (len(known) < slow + 1 or decision-known[-1].closed_at > interval
        or len({item.instrument for item in known}) != 1
        or any(item.closed_at-item.open_at != interval for item in known)
        or any(a.closed_at != b.open_at for a,b in zip(known,known[1:]))):
        return {'status':'UNKNOWN','reason':'WARMUP_GAP_OR_STALE'}
    prices = [bar.close for bar in known]

    def bullish(window):
        return sum(window[-fast:], Decimal(0))*slow > sum(window[-slow:], Decimal(0))*fast

    active = bullish(prices) and (strategy == STATE or not bullish(prices[:-1]))
    return {'status':'CANDIDATE' if active else 'NO_TRADE', 'strategy':strategy,
            'bar_end':known[-1].closed_at, 'eligible_execution_after':decision,
            'permission':'RESEARCH_ONLY'}
