from collections import deque
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal

WINDOWS = (100,150,200,250)


@dataclass(frozen=True)
class Trend:
    target: int | None
    available: datetime
    price: Decimal
    sma: Decimal | None


def closed_signals(bars, window=200):
    """Only bars consumed to date may enter the average."""
    if window not in WINDOWS:
        raise ValueError('window outside frozen protocol')
    tail=deque()
    total=Decimal(0)
    for row in bars:
        if not row.is_tradable:
            yield Trend(None,row.closed_at,row.close,None)
            continue
        tail.append(row.close)
        total+=row.close
        if len(tail)>window:
            total-=tail.popleft()
        mean=total/window if len(tail)==window else None
        yield Trend(int(row.close>mean) if mean is not None else None,row.closed_at,row.close,mean)
