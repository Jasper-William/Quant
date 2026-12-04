from datetime import datetime, timedelta
from math import erfc, sqrt
from typing import Protocol

import numpy as np
import polars as pl

from ..core import UTC
from ..models import SECONDS
from .store import TIME, segment_starts

EVALUATION_VERSION = '1.0.0'


class CrossSectionalEvaluator(Protocol):
    def evaluate_by_timestamp(self, observations: pl.DataFrame, *,
                              time_column: str, instrument_column: str,
                              factor_column: str, forward_return_column: str) -> pl.DataFrame:
        # One result per timestamp, across assets available at that same timestamp.
        ...


def evaluation_parameters(config):
    params = config['evaluation']
    required = {'horizons', 'train_fraction', 'validation_fraction', 'quantiles',
                'min_pairs', 'alpha', 'hac_min_lag', 'rolling_1d', 'rolling_1h'}
    if set(params) != required:
        raise ValueError('评价配置字段不完整或含未知字段')
    horizons = params['horizons']
    if not isinstance(horizons, list) or not horizons or any(type(h) is not int or not 1 <= h <= 10000 for h in horizons) or len(set(horizons)) != len(horizons):
        raise ValueError('预测期必须为互异正整数')
    for key in ('train_fraction', 'validation_fraction', 'alpha'):
        if type(params[key]) not in (float, int) or not 0 < params[key] < 1:
            raise ValueError('评价比例必须介于 0 和 1')
    for key in ('quantiles', 'min_pairs', 'hac_min_lag', 'rolling_1d', 'rolling_1h'):
        if type(params[key]) is not int or not 2 <= params[key] <= 10000:
            raise ValueError('评价窗口及样本数必须为有效整数')
    if params['train_fraction'] + params['validation_fraction'] >= 1 or params['quantiles'] > 20:
        raise ValueError('时间切分比例或分组数量无效')
    return params | {'horizons': sorted(horizons)}


def ranks(values):
    _, inverse, counts = np.unique(values, return_inverse=True, return_counts=True)
    return (np.cumsum(counts) - (counts - 1) / 2)[inverse]


def standardized(values):
    scale = values.std()
    return (values - values.mean()) / scale if scale > 0 else None


def correlation(x, y):
    if len(x) < 2:
        return None
    zx, zy = standardized(x), standardized(y)
    return float(np.clip(np.mean(zx * zy), -1, 1)) if zx is not None and zy is not None else None


def inference(x, y, ticks, lag, min_pairs):
    if len(x) < min_pairs:
        return dict(ic=None, p=None, se=None, lag=lag)
    zx, zy = standardized(x), standardized(y)
    if zx is None or zy is None:
        return dict(ic=None, p=None, se=None, lag=lag)
    ic = float(np.clip(np.mean(zx * zy), -1, 1))
    # Sandwich slope variance for standardized regression. Missing times contribute
    # zero score, so lags retain their UTC spacing without imputing price or labels.
    scores = np.zeros(int(ticks[-1] - ticks[0]) + 1)
    scores[ticks - ticks[0]] = zx * (zy - ic * zx)
    if len(x) <= lag + 2:
        return dict(ic=ic, p=None, se=None, lag=lag)
    products = np.correlate(scores, scores, mode='full') if len(scores) <= 256 else None
    if products is None:
        size = 1 << (2 * len(scores) - 1).bit_length()
        transformed = np.fft.rfft(scores, size)
        covariances = np.fft.irfft(np.abs(transformed) ** 2, size)[:lag + 1]
    else:
        covariances = products[len(scores) - 1:len(scores) + lag]
    weights = 1 - np.arange(1, len(covariances)) / (lag + 1)
    variance = covariances[0] + 2 * np.dot(weights, covariances[1:])
    se = float(np.sqrt(max(variance, 0)) / len(x))
    p = erfc(abs(ic / se) / sqrt(2)) if se > np.finfo(float).eps else None
    return dict(ic=ic, p=p, se=se, lag=lag)


def forward_returns(frame, interval, horizon):
    c = frame['close'].to_numpy()
    starts = segment_starts(frame, interval)
    out = np.full(len(c), np.nan)
    for start, end in zip(starts, np.r_[starts[1:], len(c)]):
        if end - start > horizon:
            out[start:end - horizon] = c[start + horizon:end] / c[start:end - horizon] - 1
    return out


def return_summary(values):
    if not len(values):
        return dict(n=0, mean=None, median=None, std=None, positive_fraction=None)
    return dict(n=len(values), mean=float(values.mean()), median=float(np.median(values)),
                std=float(values.std(ddof=1)) if len(values) > 1 else None,
                positive_fraction=float(np.mean(values > 0)))


def factor_autocorrelation(x, ticks, start, end, lags, min_pairs):
    present = np.isfinite(x) & (ticks >= start) & (ticks < end)
    x, ticks = x[present], ticks[present]
    results = {}
    for lag in lags:
        earlier = np.searchsorted(ticks, ticks - lag)
        matched = ticks[earlier] == ticks - lag
        a, b = x[earlier[matched]], x[matched]
        results[str(lag)] = dict(n=len(a), correlation=correlation(a, b) if len(a) >= min_pairs else None)
    return results


def stability(x, y, ticks, horizon, start, end, window, min_pairs):
    def blocks(step):
        for left in range(start, end - window + 1, step):
            right = left + window
            use = (ticks >= left) & (ticks + horizon < right)
            if np.count_nonzero(use) >= min_pairs:
                yield dict(start_tick=left, end_tick_exclusive=right,
                           pearson=correlation(x[use], y[use]),
                           spearman=correlation(ranks(x[use]), ranks(y[use])))

    def summarize(items, key):
        values = np.array([row[key] for row in items if row[key] is not None])
        return dict(n=len(values), mean=float(values.mean()) if len(values) else None,
                    min=float(values.min()) if len(values) else None,
                    max=float(values.max()) if len(values) else None,
                    positive_fraction=float(np.mean(values > 0)) if len(values) else None)

    rolling = list(blocks(max(1, window // 4)))
    fixed = list(blocks(window))
    icir = {}
    for key in ('pearson', 'spearman'):
        values = np.array([row[key] for row in fixed if row[key] is not None])
        sd = values.std(ddof=1) if len(values) >= 2 else 0
        icir[key] = dict(blocks=len(values), value=float(values.mean() / sd) if sd > 0 else None)
    return dict(window=window, rolling=rolling, summary={key: summarize(rolling, key)
                for key in ('pearson', 'spearman')}, nonoverlapping=fixed, icir=icir)


def evaluate_frame(frame, manifest, params):
    spec = manifest['identity']['spec']
    interval = spec['interval']
    origin = datetime.fromisoformat(spec['start']).replace(tzinfo=UTC) if spec['start'] else frame[TIME][0]
    duration = timedelta(seconds=SECONDS[interval])
    ticks = (frame[TIME].cast(pl.Int64).to_numpy() - int(origin.timestamp()) * 1_000_000) // (SECONDS[interval] * 1_000_000)
    # Derive boundaries from the closed, nominal coverage, independent of missing observations.
    coverage_end = datetime.fromisoformat(manifest['identity']['coverage_end_exclusive'])
    end = (coverage_end - origin) // duration
    train = int(end * params['train_fraction'])
    validation = int(end * (params['train_fraction'] + params['validation_fraction']))
    splits = dict(train=(0, train), validation=(train, validation), test=(validation, end))
    if not 0 < train < validation < end:
        raise ValueError('行情覆盖不足以做三段时间切分')

    series = []
    minimum = params['min_pairs']
    all_returns = {h: forward_returns(frame, interval, h) for h in params['horizons']}
    for metadata in spec['factors']:
        for column in metadata['columns']:
            x = frame[column].to_numpy()
            train_values = x[(ticks < train) & np.isfinite(x)]
            edges = np.quantile(train_values, np.arange(1, params['quantiles']) / params['quantiles']) if len(train_values) >= minimum else np.array([])
            autocorrelation = {name: factor_autocorrelation(x, ticks, left, right, params['horizons'], minimum)
                               for name, (left, right) in splits.items()}
            for h, y in all_returns.items():
                lag = max(params['hac_min_lag'], 2 * (h + metadata['lookback_period'] - 1))
                result = dict(factor=metadata['instance'], column=column, parameters=metadata['parameters'], horizon=h,
                              quantile_edges=edges.tolist(), splits={})
                for name, (left, right) in splits.items():
                    mask = np.isfinite(x) & np.isfinite(y) & (ticks >= left) & (ticks + h < right)
                    a, b, t = x[mask], y[mask], ticks[mask]
                    groups = np.searchsorted(edges, a, side='right')
                    pa, pb = ranks(a), ranks(b)
                    result['splits'][name] = dict(
                        forward=return_summary(b),
                        pearson=inference(a, b, t, lag, minimum),
                        spearman=inference(pa, pb, t, lag, minimum),
                        sensitivity=dict(pearson=inference(a, b, t, 2 * lag, minimum)['p'],
                                         spearman=inference(pa, pb, t, 2 * lag, minimum)['p']),
                        quantiles=[return_summary(b[groups == i]) for i in range(len(edges) + 1)] if len(edges) else [],
                        autocorrelation=autocorrelation[name],
                        stability=stability(a, b, t, h, left, right, params[f'rolling_{interval}'], minimum),
                    )
                series.append(result)
    bounds = {name: dict(start=(origin + duration * left).isoformat(),
                         end_exclusive=(origin + duration * right).isoformat())
              for name, (left, right) in splits.items()}
    return dict(interval=interval, snapshot=manifest['id'], input_partitions=len(manifest['identity']['inputs']),
                first_open=frame[TIME][0].isoformat(), last_available=frame['available_at_utc'][-1].isoformat(),
                observed_bars=len(frame), nominal_bars=end, missing_bars=end - len(frame),
                factors=spec['factors'], bounds=bounds, series=series)


def holm_adjust(runs):
    """Correct each split across both IC measures and all declared combinations."""
    for split in ('train', 'validation', 'test'):
        metrics = [case['splits'][split][method] for run in runs for case in run['series']
                   for method in ('pearson', 'spearman')]
        ordered = sorted((metric for metric in metrics if metric['p'] is not None), key=lambda m: m['p'])
        adjusted = 0
        for i, metric in enumerate(ordered):
            adjusted = min(1.0, max(adjusted, (len(metrics) - i) * metric['p']))
            metric['p_holm'] = adjusted
        for metric in metrics:
            metric.setdefault('p_holm', None)
