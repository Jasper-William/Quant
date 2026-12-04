from datetime import datetime
from typing import Literal
from pydantic import BaseModel, ConfigDict, model_validator

ASSETS = [
    dict(instrument_id='BINANCE:SPOT:BTCUSDT', symbol='BTC/USDT', name='比特币/泰达币', asset_class='crypto', market='binance_spot', quote_currency='USDT', timezone='UTC', trading_hours='24/7', tick_size=None, provider='binance', updated_at=None),
    dict(instrument_id='DUKASCOPY:XAUUSD', symbol='XAU/USD', name='Dukascopy 黄金美元场外报价', asset_class='precious_metal', market='dukascopy_otc_quote', quote_currency='USD', timezone='UTC', trading_hours='供应商交易日历，非24/7', tick_size=0.001, provider='dukascopy', updated_at=None),
]
SECONDS = {'1m': 60, '1h': 3600, '1d': 86400}
class Candle(BaseModel):
    model_config = ConfigDict(extra='forbid', allow_inf_nan=False)
    instrument_id: str
    symbol: str
    asset_class: str
    market: str
    source: Literal['binance', 'dukascopy', 'gold_manual']
    interval: Literal['1m', '1h', '1d']
    open_time_utc: datetime
    close_time_utc: datetime
    open: float
    high: float
    low: float
    close: float
    volume: float | None
    volume_type: str
    quote_currency: str
    quote_type: Literal['trade', 'bid', 'ask', 'mid']
    ingested_at: datetime
    data_version: str = '1.0.0'
    quality_status: str = 'validated'
    raw_reference: str
    available_at_utc: datetime | None = None
    price_unit: str | None = None
    price_scale: float | None = None
    provider: str | None = None
    source_timezone: str | None = None
    calendar_status: str | None = None
    @model_validator(mode='after')
    def check(self):
        for dt in (self.open_time_utc, self.close_time_utc, self.ingested_at):
            if dt.tzinfo is None or dt.utcoffset().total_seconds() != 0:
                raise ValueError('时间必须为 UTC')
        if self.source != 'gold_manual' and self.open_time_utc.timestamp()%SECONDS[self.interval] != 0:
            raise ValueError('K线开盘时间未对齐周期')
        delta = abs((self.close_time_utc-self.open_time_utc).total_seconds()-SECONDS[self.interval])
        if self.source == 'gold_manual':
            if (not self.instrument_id.startswith('MANUAL:') or self.quote_currency != 'USD'
                    or self.price_unit != 'USD/troy_ounce' or not self.price_scale or self.price_scale <= 0
                    or self.available_at_utc is None or self.available_at_utc.utcoffset() != self.open_time_utc.utcoffset()
                    or self.available_at_utc <= self.close_time_utc):
                raise ValueError('黄金价格规格或可见时间异常')
            tolerance = 3600.001 if self.interval == '1d' else 0.001
        else:
            tolerance = 0.001
        if delta > tolerance:
            raise ValueError('K线时间跨度异常')
        if self.close_time_utc <= self.open_time_utc:
            raise ValueError('收盘时间必须晚于开盘时间')
        if min(self.open, self.high, self.low, self.close) <= 0 or self.low > min(self.open, self.close) or self.high < max(self.open, self.close) or self.high < self.low:
            raise ValueError('OHLC 不符合价格边界')
        if self.volume is not None and self.volume < 0:
            raise ValueError('成交量不能为负')
        return self
