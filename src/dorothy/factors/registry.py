from dataclasses import dataclass
import re
from typing import Callable

import numpy as np
import polars as pl


@dataclass(frozen=True)
class Factor:
    id: str
    name: str
    category: str
    formula: str
    defaults: dict
    requires: tuple[str, ...]
    outputs: tuple[str, ...]
    lookback: Callable
    compute: Callable
    description: str
    recursive: bool = False
    version: str = '1.0.0'
    availability_time: str = 'UTC bar end (exclusive)'


class Registry:
    def __init__(self):
        self.factors = {}

    def register(self, factor):
        if not valid_name(factor.id) or factor.id in self.factors:
            raise ValueError('无效或重复的因子 ID')
        self.factors[factor.id] = factor


def valid_name(name):
    return isinstance(name, str) and re.fullmatch(r'[a-z][a-z0-9_]{0,63}', name)


@dataclass(frozen=True)
class Instance:
    name: str
    factor: Factor
    params: dict

    def column(self, output):
        return f'f__{self.name}__{output}'

    def metadata(self, interval):
        f = self.factor
        return dict(id=f.id, name=f.name, instance=self.name, category=f.category,
                    formula=f.formula, parameters=self.params, defaults=f.defaults, data_requirements=f.requires,
                    lookback_period=f.lookback(self.params), interval=interval, recursive=f.recursive,
                    version=f.version, availability_time=f.availability_time,
                    columns=[self.column(o) for o in f.outputs], description=f.description)


def instance(registry, name, ident, overrides):
    if not valid_name(name) or '__' in name or not valid_name(ident) or ident not in registry.factors:
        raise ValueError('未知因子或无效实例名')
    factor = registry.factors[ident]
    if overrides.keys() - factor.defaults.keys():
        raise ValueError(f'{name} 含未知因子参数')
    params = factor.defaults | overrides
    for key, value in params.items():
        expected = type(factor.defaults[key])
        if type(value) not in ((int, float) if expected is float else (expected,)):
            raise ValueError(f'{name}.{key} 参数类型无效')
        if not 0 < value <= 100000:
            raise ValueError(f'{name}.{key} 超出范围')
    if ident == 'macd' and params['fast'] >= params['slow']:
        raise ValueError('MACD fast 必须小于 slow')
    if ident in ('historical_volatility', 'rolling_std', 'volume_zscore', 'zscore', 'bollinger') and params['window'] < 2:
        raise ValueError(f'{name}.window 至少为 2')
    return Instance(name, factor, {key: type(factor.defaults[key])(value) for key, value in params.items()})


def series(bar, field='close'):
    return bar[field]


def rolling(x, window, reducer):
    a = x.to_numpy()
    result = np.full(len(a), np.nan)
    if len(a) >= window:
        windows = np.lib.stride_tricks.sliding_window_view(a, window)
        batch = max(1, 1_000_000 // window)
        for i in range(0, len(windows), batch):
            block = windows[i:i + batch]
            result[i + window - 1:i + window - 1 + len(block)] = reducer(block, axis=1)
    return pl.Series(result, nan_to_null=True)


def mean(x, window):
    return rolling(x, window, np.mean)


def std(x, window):
    return rolling(x, window, lambda block, axis: np.std(block, axis=axis, ddof=1))


def ewm(x, window, alpha):
    """An arithmetic seed followed by the causal recurrence."""
    a = x.to_numpy()
    out = np.full(len(a), np.nan)
    indices = np.flatnonzero(np.isfinite(a))
    for run in np.split(indices, np.flatnonzero(np.diff(indices) != 1) + 1):
        if len(run) < window:
            continue
        seed = run[window - 1]
        out[seed] = a[run[:window]].mean()
        for i in run[window:]:
            out[i] = out[i - 1] + alpha * (a[i] - out[i - 1])
    return pl.Series(out, nan_to_null=True)


def ema(x, window):
    return ewm(x, window, 2 / (window + 1))


def macd(bar, p, interval):
    c = series(bar)
    line = ema(c, p['fast']) - ema(c, p['slow'])
    signal = ema(line, p['signal'])
    return line, signal, line - signal


def rsi(bar, p, interval):
    change = series(bar).diff()
    n = p['window']
    gain, loss = (ewm(x.clip(lower_bound=0), n, 1 / n) for x in (change, -change))
    total = gain + loss
    return pl.DataFrame({'gain': gain, 'total': total}).select(
        pl.when(pl.col('total') == 0).then(50.0).otherwise(100 * pl.col('gain') / pl.col('total'))
    ).to_series()


def atr(bar, p, interval):
    previous = series(bar).shift()
    high, low = bar['high'], bar['low']
    tr = pl.DataFrame(dict(spread=high - low, high=(high - previous).abs(),
                          low=(low - previous).abs())).select(pl.max_horizontal(pl.all())).to_series()
    return ewm(tr, p['window'], 1 / p['window'])


def obv(bar, p, interval):
    v = bar['volume'].to_numpy()
    direction = np.sign(np.diff(series(bar).to_numpy(), prepend=np.nan))
    out = np.full(len(v), np.nan)
    indices = np.flatnonzero(np.isfinite(v))
    for run in np.split(indices, np.flatnonzero(np.diff(indices) != 1) + 1):
        if len(run):
            out[run[0]] = 0
            out[run[1:]] = np.cumsum(direction[run[1:]] * v[run[1:]])
    return pl.Series(out, nan_to_null=True)


def bollinger(bar, p, interval):
    c, n = series(bar), p['window']
    middle, spread = mean(c, n), p['width'] * std(c, n)
    return middle, middle + spread, middle - spread


def relative(bar, n):
    c = series(bar)
    return c / c.shift(n) - 1


def log_return(bar, n):
    return series(bar).log().diff(n)


def zscore(x, n):
    return (x - mean(x, n)) / std(x, n)


def default_registry():
    registry = Registry()

    def add(ident, name, category, formula, defaults, required, output, lookback, fn, description, recursive=False):
        registry.register(Factor(ident, name, category, formula, defaults, tuple(required.split()),
                                 tuple(output.split()), lookback, fn, description, recursive))

    window = lambda p: p['window']
    lagged = lambda p: p['window'] + 1
    add('simple_return', 'Simple Return', 'return', 'C[t]/C[t-1]-1', {}, 'close', 'value', lambda p: 2,
        lambda b, p, i: relative(b, 1), '单周期收益，小数')
    add('log_return', 'Log Return', 'return', 'ln(C[t])-ln(C[t-window])', {'window': 1}, 'close', 'value', lagged,
        lambda b, p, i: log_return(b, p['window']), '对数收益')
    add('rolling_return', 'Rolling Return', 'return', 'C[t]/C[t-window]-1', {'window': 20}, 'close', 'value', lagged,
        lambda b, p, i: relative(b, p['window']), '窗口累计收益，小数')
    add('sma', 'SMA', 'trend', 'mean(C,window)', {'window': 20}, 'close', 'value', window,
        lambda b, p, i: mean(series(b), p['window']), '收盘均价，USDT')
    add('ema', 'EMA', 'trend', 'EMA(C,window), alpha=2/(window+1)', {'window': 20}, 'close', 'value', window,
        lambda b, p, i: ema(series(b), p['window']), '指数移动均价，USDT', True)
    add('macd', 'MACD', 'trend', 'L=EMA(C,fast)-EMA(C,slow); S=EMA(L,signal); H=L-S',
        {'fast': 12, 'slow': 26, 'signal': 9}, 'close', 'line signal histogram',
        lambda p: p['slow'] + p['signal'] - 1, macd, '趋势线、信号线、柱值，USDT', True)
    add('rsi', 'RSI', 'momentum', '100*Wilder(gain)/(Wilder(gain)+Wilder(loss))', {'window': 14},
        'close', 'value', lagged, rsi, '0–100，涨跌均为零时取 50', True)
    add('roc', 'ROC', 'momentum', 'C[t]/C[t-window]-1', {'window': 10}, 'close', 'value', lagged,
        lambda b, p, i: relative(b, p['window']), '相对价格动量，小数')
    add('momentum', 'Momentum', 'momentum', 'C[t]-C[t-window]', {'window': 10}, 'close', 'value', lagged,
        lambda b, p, i: series(b).diff(p['window']), '绝对价格动量，USDT')
    add('atr', 'ATR', 'volatility', 'Wilder(max(H-L,|H-Cprev|,|L-Cprev|),window)', {'window': 14},
        'high low close', 'value', window, atr, '真实波幅平滑值，USDT', True)
    add('historical_volatility', 'Historical Volatility', 'volatility', 'sd(ln(C/Cprev),window)*sqrt(periods_per_year)',
        {'window': 20, 'annual_days': 365.0}, 'close', 'value', lagged,
        lambda b, p, i: std(log_return(b, 1), p['window']) * np.sqrt(p['annual_days'] * (24 if i == '1h' else 1)),
        '年化对数收益样本标准差')
    add('rolling_std', 'Rolling Standard Deviation', 'volatility', 'sd(ln(C/Cprev),window)', {'window': 20},
        'close', 'value', lagged, lambda b, p, i: std(log_return(b, 1), p['window']), '未年化对数收益样本标准差')
    add('obv', 'OBV', 'volume', 'OBV[t-1]+sign(C[t]-C[t-1])*V[t]', {}, 'close volume', 'value',
        lambda p: 1, obv, '从连续有量片段的零点累计，BTC', True)
    add('volume_ratio', 'Volume Ratio', 'volume', 'V[t]/mean(V[t-1],...,V[t-window])', {'window': 20},
        'volume', 'value', lagged, lambda b, p, i: b['volume'] / mean(b['volume'].shift(), p['window']), '相对历史均量倍数')
    add('volume_zscore', 'Volume Z-Score', 'volume', '(V[t]-mean(V,window))/sd(V,window)', {'window': 20},
        'volume', 'value', window, lambda b, p, i: zscore(b['volume'], p['window']), '成交量标准分数')
    add('zscore', 'Z-Score', 'mean_reversion', '(C[t]-mean(C,window))/sd(C,window)', {'window': 20},
        'close', 'value', window, lambda b, p, i: zscore(series(b), p['window']), '收盘价标准分数')
    add('bollinger', 'Bollinger Bands', 'mean_reversion', 'M=SMA(C,window); U/L=M+/-width*sd(C,window)',
        {'window': 20, 'width': 2.0}, 'close', 'middle upper lower', window, bollinger, '中轨、上轨、下轨，USDT')
    add('price_deviation', 'Price Deviation', 'mean_reversion', 'C[t]/SMA(C,window)-1', {'window': 20},
        'close', 'value', window, lambda b, p, i: series(b) / mean(series(b), p['window']) - 1, '相对均价偏离，小数')
    return registry
