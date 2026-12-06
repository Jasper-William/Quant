from datetime import datetime, timezone
from decimal import Decimal
from enum import StrEnum
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from ..cost import ONE, ZERO

Positive = Annotated[Decimal, Field(gt=0, le=10**12, max_digits=24, decimal_places=12, allow_inf_nan=False)]
Fraction = Annotated[Decimal, Field(ge=0, le=1, decimal_places=12, allow_inf_nan=False)]
Identifier = Annotated[str, Field(pattern=r'^[a-zA-Z0-9][a-zA-Z0-9_.:-]{0,95}$')]
Evidence = Annotated[str, Field(min_length=1, max_length=240)]
InstrumentId = Literal[
    'BINANCE:SPOT:BTCUSDT', 'BINANCE:SPOT:ETHUSDT',
    'BINANCE:PERP:BTCUSDT', 'BINANCE:PERP:ETHUSDT',
    'OKX:SPOT:BTC-USDT', 'OKX:SPOT:ETH-USDT', 'OKX:PERP:BTC-USDT-SWAP', 'OKX:PERP:ETH-USDT-SWAP',
]
LEVERAGES = (1, 2, 3, 5, 10, 20, 25, 50, 75, 100)


def utc(value: datetime) -> datetime:
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError('timezone offset is required')
    return value.astimezone(timezone.utc)


class Model(BaseModel):
    model_config = ConfigDict(extra='forbid', frozen=True, allow_inf_nan=False)


class Side(StrEnum):
    LONG = 'LONG'
    SHORT = 'SHORT'

    @property
    def sign(self) -> Decimal:
        return ONE if self is Side.LONG else -ONE

    def execution(self, *, closing=False) -> str:
        return 'BUY' if (self is Side.LONG) != closing else 'SELL'


class FX(Model):
    cny_per_usdt: Positive
    observed_at: datetime
    source: Evidence

    _utc = field_validator('observed_at')(utc)


class AccountConfig(Model):
    initial_cny: Annotated[Decimal, Field(ge=100, le=300)]
    fx: FX
    evidence: Literal['SYNTHETIC', 'PUBLIC'] = 'SYNTHETIC'
    cash_reserve: Fraction = Decimal('0.10')
    max_drawdown: Fraction = Decimal('0.20')
    capital_policy: Literal['capital-v5.1.1-paper'] | None = Field(default=None, exclude_if=lambda value: value is None)

    @property
    def principal(self) -> Decimal:
        return self.initial_cny / self.fx.cny_per_usdt


class Tier(Model):
    max_notional: Annotated[Decimal, Field(ge=0, le=10**12)]
    leverage: Annotated[int, Field(ge=1, le=125)]
    max_contracts: Positive | None = Field(default=None, exclude_if=lambda value: value is None)
    initial: Fraction | None = Field(default=None, exclude_if=lambda value: value is None)
    maintenance: Fraction
    deduction: Annotated[Decimal, Field(ge=0, le=10**12)] = ZERO


class Instrument(Model):
    id: InstrumentId
    version: Identifier
    source: Evidence
    effective_at: datetime
    expires_at: datetime
    quantity_step: Positive
    price_tick: Positive
    min_notional: Annotated[Decimal, Field(ge=0, le=10**12, decimal_places=12)]
    multiplier: Positive = ONE
    min_quantity: Positive | None = Field(default=None, exclude_if=lambda value: value is None)
    venue_snapshot: Identifier | None = Field(default=None, exclude_if=lambda value: value is None)
    maker: Fraction = Decimal('0.0005')
    taker: Fraction = Decimal('0.001')
    slippage: Fraction = Decimal('0.0005')
    liquidation_fee: Fraction = ZERO
    funding_buffer: Fraction = ZERO
    funding_hours_utc: tuple[Annotated[int, Field(ge=0, le=23)], ...] = ()
    tiers: tuple[Tier, ...] = Field(default=(), max_length=24)
    evidence: Literal['SYNTHETIC', 'PUBLIC'] = 'SYNTHETIC'

    _utc = field_validator('effective_at', 'expires_at')(utc)

    @property
    def perpetual(self) -> bool:
        return ':PERP:' in self.id

    @property
    def asset(self) -> str:
        return self.id.split(':')[2].removesuffix('-SWAP').removesuffix('USDT').removesuffix('-')

    @model_validator(mode='after')
    def rule(self):
        if self.expires_at <= self.effective_at or self.slippage >= ONE or self.taker >= ONE:
            raise ValueError('invalid rule interval or fee')
        if self.maker > self.taker:
            raise ValueError('maker fee exceeds the configured reservation fee')
        if self.perpetual != bool(self.tiers) or (not self.perpetual and self.multiplier != ONE):
            raise ValueError('perpetual tiers and spot units must be declared separately')
        if not self.perpetual and (self.funding_hours_utc or self.funding_buffer or self.liquidation_fee):
            raise ValueError('spot cannot have perpetual settlement rules')
        if len(set(self.funding_hours_utc)) != len(self.funding_hours_utc):
            raise ValueError('duplicate settlement hour')
        if self.id.startswith('OKX:') and (self.min_quantity is None
            or self.venue_snapshot is None
            or any(tier.max_contracts is None or tier.initial is None for tier in self.tiers)):
            raise ValueError('OKX rules require a timestamped native contract specification')
        previous = ZERO
        previous_maintenance = ZERO
        previous_leverage = 125
        for tier in self.tiers:
            if tier.max_contracts is not None:
                if (not self.id.startswith('OKX:') or tier.max_contracts <= previous
                    or tier.leverage > previous_leverage or tier.initial is None
                    or not ZERO <= tier.maintenance < tier.initial):
                    raise ValueError('invalid contract-count tier progression')
                previous = tier.max_contracts
            else:
                requirement = previous * tier.maintenance - tier.deduction
                if (tier.max_notional <= previous or tier.leverage > previous_leverage
                        or tier.maintenance >= ONE / tier.leverage or requirement != previous_maintenance):
                    raise ValueError('invalid isolated maintenance tier progression')
                previous = tier.max_notional
                previous_maintenance = previous * tier.maintenance - tier.deduction
            previous_leverage = tier.leverage
        return self

    def tier(self, notional: Decimal, quantity=None) -> Tier | None:
        return next((tier for tier in self.tiers if (
            quantity is not None and quantity <= tier.max_contracts
            if tier.max_contracts is not None else notional <= tier.max_notional
        )), None)


class Quote(Model):
    instrument: InstrumentId
    observed_at: datetime
    available_at: datetime
    bid: Positive
    ask: Positive
    bid_size: Positive
    ask_size: Positive
    mark: Positive | None = None
    index: Positive | None = None
    source: Evidence
    source_digest: Annotated[str, Field(pattern=r'^[0-9a-f]{64}$')] | None = None
    evidence: Literal['SYNTHETIC', 'PUBLIC'] = 'SYNTHETIC'

    _utc = field_validator('observed_at', 'available_at')(utc)

    @model_validator(mode='after')
    def ordered(self):
        if self.bid > self.ask or self.observed_at > self.available_at:
            raise ValueError('crossed quote or invalid observation time')
        return self

    @property
    def mid(self):
        return (self.bid + self.ask) / 2


class CircuitPolicy(Model):
    version: Identifier
    evidence: Evidence
    start_loss: Positive
    profit_limit: Positive | None = None

    @model_validator(mode='after')
    def rates(self):
        if self.start_loss >= ONE or self.profit_limit is not None and self.profit_limit >= ONE:
            raise ValueError('circuit rates must be below one')
        return self


class Limits(Model):
    circuit: CircuitPolicy | None = Field(default=None, exclude_if=lambda value: value is None)
    session_loss: Fraction = Decimal('0.05')
    max_cost: Fraction = Decimal('0.02')
    max_trades: Annotated[int, Field(ge=1, le=100)] = 10
    max_gross_leverage: Annotated[Decimal, Field(gt=0, le=100)] = ONE
    max_net_leverage: Annotated[Decimal, Field(gt=0, le=100)] = ONE
    max_margin_fraction: Fraction = Decimal('0.80')
    max_order_risk: Fraction = Decimal('0.025')
    max_asset_weight: Fraction = Decimal('0.80')
    stress_move: Fraction = Decimal('0.05')
    max_portfolio_risk: Fraction = Decimal('0.06')
    quote_age_seconds: Annotated[int, Field(ge=1, le=300)] = 30
    stop_entry_minutes: Annotated[int, Field(ge=1, le=30)] = 5
    warmup_quotes: Annotated[int, Field(ge=1, le=120)] = 2
    delay_seconds: Annotated[int, Field(ge=1, le=300)] = 1
    hedge_wait_seconds: Annotated[int, Field(ge=1, le=120)] = 10
    max_holding_minutes: Annotated[int, Field(ge=1, le=180)] = 150
    max_turnover_multiple: Positive = Decimal(10)
    max_rebalances: Annotated[int, Field(ge=0, le=100)] = 3
    rebalance_weight_delta: Fraction = Decimal('0.10')
    rebalance_min_notional: Positive = Decimal(10)
    rebalance_cooldown_seconds: Annotated[int, Field(ge=1, le=3600)] = 300


Mode = Literal['AUTO', 'MANUAL', 'CASH_ONLY', 'SINGLE_ASSET', 'MULTI_ASSET', 'HEDGED_PORTFOLIO']


class SessionConfig(Model):
    minutes: Annotated[int, Field(ge=120, le=180)] = 150
    mode: Mode = 'CASH_ONLY'
    purpose: Literal['PAPER', 'REPLAY', 'STRESS'] = 'PAPER'
    limits: Limits = Field(default_factory=Limits)
    strategy: Identifier = 'cash-v1'
    data_version: Identifier = 'unavailable'

    @model_validator(mode='after')
    def stress_leverage(self):
        if self.purpose != 'STRESS' and self.limits.max_gross_leverage > ONE:
            raise ValueError('elevated gross leverage is reserved for stress research')
        return self


class Leg(Model):
    instrument: InstrumentId
    direction: Side
    notional: Positive
    leverage: Literal[1, 2, 3, 5, 10, 20, 25, 50, 75, 100] = 1
    order_type: Literal['MARKET', 'LIMIT', 'STOP'] = 'MARKET'
    trigger: Positive | None = None
    stop_loss: Positive | None = None

    @model_validator(mode='after')
    def order_parameters(self):
        if (self.order_type == 'MARKET') != (self.trigger is None):
            raise ValueError('conditional orders require an execution trigger')
        return self


class Funding(Model):
    instrument: InstrumentId
    settled_at: datetime
    available_at: datetime
    mark: Positive
    rate: Annotated[Decimal, Field(ge=-1, le=1)]
    source: Evidence

    kind: Literal['FINAL', 'INDICATIVE'] | None = Field(default=None, exclude_if=lambda value: value is None)
    snapshot: Identifier | None = Field(default=None, exclude_if=lambda value: value is None)

    _utc = field_validator('settled_at', 'available_at')(utc)


class Rebalance(Model):
    targets: dict[InstrumentId, Annotated[Decimal, Field(ge=0, le=10**12, decimal_places=12)]]
    improvement: Positive
    evidence: Evidence
    validated: bool = False
