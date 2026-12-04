from datetime import datetime, timedelta
from decimal import Decimal
from itertools import combinations
from math import isfinite
from typing import Literal

import numpy as np
from pydantic import Field, model_validator, field_validator

from ..cost import ONE, ZERO, amount
from .book import Rejected
from .models import Evidence, Fraction, Identifier, InstrumentId, Leg, Model, Positive, Side, utc


class Signal(Model):
    instrument: InstrumentId
    strategy: Identifier
    observed_at: datetime
    available_at: datetime
    direction: Literal['LONG', 'SHORT', 'FLAT']
    hold_minutes: int = Field(ge=1, le=180)
    evidence: Evidence
    quality: Literal['VERIFIED', 'PARTIAL', 'UNKNOWN']
    regime: Identifier = 'UNKNOWN'
    research: Literal['VALIDATED', 'EXPLORATORY'] = 'EXPLORATORY'
    expected_move: Fraction | None = None
    volatility: Positive | None = None
    weight: Fraction | None = None

    _utc = field_validator('observed_at', 'available_at')(utc)

    @model_validator(mode='after')
    def chronology(self):
        if self.available_at < self.observed_at:
            raise ValueError('signal becomes available before observation')
        return self


class ReturnObservation(Model):
    instrument: InstrumentId
    timestamp: datetime
    available_at: datetime
    value: float = Field(gt=-1, le=10)

    _utc = field_validator('timestamp', 'available_at')(utc)


class Calibration(Model):
    observations: tuple[ReturnObservation, ...] = Field(min_length=120, max_length=400)
    interval_minutes: Literal[5, 15, 60, 240, 1440]
    window: int = Field(ge=60, le=200)
    min_samples: int = Field(ge=60, le=200)
    protocol: Identifier


class Allocation(Model):
    method: Literal['CASH', 'EQUAL', 'FIXED', 'INVERSE_VOL', 'RISK_BUDGET', 'DOLLAR_NEUTRAL', 'BETA_NEUTRAL'] = 'EQUAL'
    gross_fraction: Fraction = Decimal('0.25')
    signals: tuple[Signal, ...] = Field(max_length=4)
    calibration: Calibration | None = None


def allocate(engine, request: Allocation):
    session = engine.session
    if session is None:
        return {'decision': 'NO_TRADE', 'reason': 'NO_ACTIVE_SESSION', 'rejections': [], 'legs': []}
    skipped = []
    possible = []
    deadline = session.deadline - timedelta(minutes=engine.limits.stop_entry_minutes)
    for signal in request.signals:
        if signal.direction == 'FLAT':
            continue
        reason = None
        if signal.available_at > engine.now or engine.now - signal.observed_at > timedelta(minutes=signal.hold_minutes):
            reason = 'SIGNAL_NOT_CURRENT'
        elif engine.now + timedelta(minutes=signal.hold_minutes) > deadline:
            reason = 'INSUFFICIENT_HOLDING_TIME'
        elif signal.quality != 'VERIFIED':
            reason = 'SIGNAL_DATA_UNQUALIFIED'
        elif signal.research != 'VALIDATED' and session.config.purpose == 'PAPER':
            reason = 'AFTER_COST_EDGE_UNVERIFIED'
        elif session.config.purpose == 'PAPER' and signal.expected_move is None:
            reason = 'AFTER_COST_EDGE_UNAVAILABLE'
        elif request.method in {'INVERSE_VOL', 'RISK_BUDGET'} and signal.volatility is None:
            reason = 'VOLATILITY_UNAVAILABLE'
        elif request.method in {'FIXED', 'RISK_BUDGET'} and not signal.weight:
            reason = 'WEIGHT_UNAVAILABLE'
        if reason:
            skipped.append({'instruments': [signal.instrument], 'reason': reason})
        else:
            possible.append(signal)
    if request.method == 'CASH' or not request.gross_fraction or session.config.mode == 'CASH_ONLY':
        possible = []
    possible.sort(key=lambda signal: (-(signal.expected_move or ZERO), signal.instrument))
    if session.config.mode == 'SINGLE_ASSET':
        sizes = (1,)
    elif session.config.mode == 'HEDGED_PORTFOLIO' or request.method in {'DOLLAR_NEUTRAL', 'BETA_NEUTRAL'}:
        sizes = (2,)
    else:
        sizes = (2, 1)
    gross = engine.account.metrics(engine.state.quotes)['equity'] * request.gross_fraction
    if gross <= ZERO:
        return {'decision': 'NO_TRADE', 'reason': 'NONPOSITIVE_EQUITY', 'rejections': skipped, 'legs': []}
    for size in sizes:
        for group in combinations(possible, size):
            instruments = [signal.instrument for signal in group]
            hedge = request.method in {'DOLLAR_NEUTRAL', 'BETA_NEUTRAL'}
            if hedge and group[0].direction == group[1].direction:
                skipped.append({'instruments': instruments, 'reason': 'OPPOSING_HEDGE_LEGS_REQUIRED'})
                continue
            beta = None
            weights = []
            for signal in group:
                weight = signal.weight if request.method in {'FIXED', 'RISK_BUDGET'} else ONE
                if request.method in {'INVERSE_VOL', 'RISK_BUDGET'}:
                    weight /= signal.volatility
                weights.append(weight)
            if request.method == 'BETA_NEUTRAL':
                calibration = request.calibration
                if calibration is not None and calibration.min_samples <= calibration.window:
                    interval = timedelta(minutes=calibration.interval_minutes)
                    # Every point used at the decision must belong to the pre-session calibration.
                    points = [item for item in calibration.observations if item.available_at <= session.started_at]
                    stats = relationships(points, tuple(instruments), as_of=session.started_at, interval=interval,
                                          window=calibration.window, min_samples=calibration.min_samples)
                    beta = stats.get('beta_first_vs_second')
                if beta is None or not 0.1 <= beta <= 10:
                    skipped.append({'instruments': instruments, 'reason': 'BETA_CALIBRATION_UNAVAILABLE'})
                    continue
                weights = [ONE, amount(beta)]
            legs = [Leg(instrument=signal.instrument, direction=Side(signal.direction),
                        notional=(gross * weight / sum(weights)).quantize(Decimal("0.000000000001"))) for signal, weight in zip(group, weights)]
            try:
                plans = engine.gate(legs)
                if any(signal.expected_move is not None and signal.expected_move * plan.notional <= (
                    plan.fees + plan.buffer + max(ZERO, plan.risk-plan.notional*engine.limits.stress_move-plan.fees)
                ) for signal, plan in zip(group, plans)):
                    raise Rejected('EXPECTED_EDGE_BELOW_COST')
                if request.method == 'DOLLAR_NEUTRAL' and abs(plans[0].notional - plans[1].notional) > gross * Decimal('0.02'):
                    raise Rejected('NOTIONAL_IMBALANCE_AFTER_ROUNDING')
                beta_exposure = None
                if beta is not None:
                    beta_exposure = plans[0].notional * plans[0].leg.direction.sign * amount(beta) + (
                        plans[1].notional * plans[1].leg.direction.sign
                    )
                    if abs(beta_exposure) > gross * Decimal('0.02'):
                        raise Rejected('BETA_IMBALANCE_AFTER_ROUNDING')
            except Rejected as error:
                skipped.append({'instruments': instruments, 'reason': str(error)})
                continue
            return {'decision': 'ALLOW', 'reason': request.method, 'legs': legs, 'plans': plans,
                    'rejections': skipped, 'beta_adjusted_exposure': beta_exposure,
                    'cash_after_reservation': engine.account.metrics(engine.state.quotes)['available']
                    - sum((plan.reserved for plan in plans), ZERO)}
    return {'decision': 'NO_TRADE', 'reason': 'NO_FEASIBLE_PORTFOLIO', 'rejections': skipped, 'legs': []}


def _rank(values):
    _, reverse, frequency = np.unique(values, return_inverse=True, return_counts=True)
    return (np.cumsum(frequency) - (frequency - 1) / 2)[reverse]


def relationships(observations, instruments, *, as_of, interval, window, min_samples):
    left, right = instruments
    if left == right or interval <= timedelta(0) or not 6 <= min_samples <= window <= 10000:
        raise ValueError('invalid correlation protocol')
    series = {left: {}, right: {}}
    for value in observations:
        item = ReturnObservation.model_validate(value)
        if item.instrument not in series or item.available_at > as_of:
            continue
        if item.timestamp > item.available_at or item.timestamp in series[item.instrument]:
            return {'status': 'UNKNOWN', 'reason': 'INVALID_OR_DUPLICATE_RETURN'}
        series[item.instrument][item.timestamp] = item.value
    times = sorted(series[left].keys() & series[right].keys())[-window:]
    samples = len(times)
    if samples < min_samples or as_of-times[-1] > interval*2 or any(b-a != interval for a, b in zip(times, times[1:])):
        return {'status': 'UNKNOWN', 'reason': 'STALE_MISSING_OR_INSUFFICIENT_RETURNS', 'samples': samples}
    x, y = (np.array([series[key][stamp] for stamp in times]) for key in instruments)
    if min(np.std(x), np.std(y)) <= 1e-12:
        return {'status': 'UNKNOWN', 'reason': 'DEGENERATE_COVARIANCE', 'samples': samples}
    covariance = np.cov(x, y)
    pearson = float(np.corrcoef(x, y)[0, 1])
    if np.linalg.cond(covariance) > 1e8:
        return {'status': 'UNKNOWN', 'reason': 'UNSTABLE_COVARIANCE', 'samples': samples, 'pearson': pearson}
    beta = float(covariance[0, 1] / covariance[1, 1])
    betas = []
    for chunk in np.array_split(np.arange(samples), 2):
        sub = np.cov(x[chunk], y[chunk])
        if sub[1, 1] > 1e-24:
            betas.append(float(sub[0, 1] / sub[1, 1]))
    stable = len(betas) == 2 and abs(betas[0]-betas[1]) <= max(0.25, abs(beta)*0.5)
    spearman = float(np.corrcoef(_rank(x), _rank(y))[0, 1])
    stress = y <= np.quantile(y, 0.25)
    downside = None
    if stress.sum() >= min_samples and min(np.std(x[stress]), np.std(y[stress])) > 1e-12:
        result = float(np.corrcoef(x[stress], y[stress])[0, 1])
        downside = result if isfinite(result) else None
    return {'status': 'AVAILABLE', 'samples': samples, 'pearson': pearson, 'spearman': spearman,
            'covariance': covariance.tolist(), 'downside_pearson': downside,
            'beta_first_vs_second': beta if stable else None, 'beta_stable': stable}


def stress(exposures, moves, equity, cost_fraction=ZERO, *, model='linear'):
    equity = amount(equity)
    cost_fraction = amount(cost_fraction)
    if equity <= ZERO or not ZERO <= cost_fraction < ONE or model != 'linear':
        raise ValueError('invalid scenario')
    change = {key: amount(value) for key, value in moves.items()}
    if exposures.keys() != change.keys() or any(not -ONE <= value <= Decimal(10) for value in change.values()):
        raise ValueError('every exposure requires a bounded shock')
    pnl = {key: amount(value) * change[key] for key, value in exposures.items()}
    cost = sum((abs(amount(value)) for value in exposures.values()), ZERO) * cost_fraction
    return {'status': 'APPROXIMATE', 'pnl': pnl, 'cost': cost, 'net_pnl': sum(pnl.values(), ZERO)-cost,
            'ending_equity': equity+sum(pnl.values(), ZERO)-cost, 'liquidation': 'UNAVAILABLE'}
