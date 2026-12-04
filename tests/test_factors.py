from dataclasses import replace
from datetime import datetime, timedelta
import json
import sys

import numpy as np
import polars as pl
import pytest

from dorothy.cli import main
from dorothy.core import UTC, digest
from dorothy.factors.config import load_config, selections
from dorothy.factors.evaluation import (evaluate_frame, evaluation_parameters, forward_returns,
                                        holm_adjust, inference, ranks)
from dorothy.factors.registry import Factor, default_registry, instance
from dorothy.factors.research import evaluate, experiment, report
from dorothy.factors.store import AVAILABLE, calculate, calculate_frame, inspect, snapshot, validate_frame
from dorothy.storage import write_candles

ORIGIN = datetime(2024, 1, 1, tzinfo=UTC)


def candles(candle, hours, prices=None, volumes=None):
    prices = [100 + i / 10 + np.sin(i / 7) for i in hours] if prices is None else prices
    volumes = [2.0 + i % 5 for i in hours] if volumes is None else volumes
    rows = []
    for hour, price, volume in zip(hours, prices, volumes, strict=True):
        start = ORIGIN + timedelta(hours=hour)
        rows.append(candle | dict(open_time_utc=start, close_time_utc=start + timedelta(hours=1, microseconds=-1),
                                  open=price, high=price + 1, low=price - 1, close=price,
                                  volume=volume, raw_reference=digest(b'test input A')))
    return rows


def bars(rows):
    return pl.DataFrame(rows).with_columns(pl.col('volume').cast(pl.Float64),
                                          (pl.col('open_time_utc') + timedelta(hours=1)).alias(AVAILABLE))


@pytest.fixture
def registry():
    return default_registry()


def test_all_factor_formulas(candle, registry):
    frame = bars(candles(candle, range(5), [10., 11., 13., 12., 15.], [1., 2., 3., 4., 5.]))
    overrides = {'macd': {'fast': 1, 'slow': 2, 'signal': 2}}
    selected = [instance(registry, ident, ident, overrides.get(ident, {'window': 2} if 'window' in f.defaults else {}))
                for ident, f in registry.factors.items()]
    result = calculate_frame(frame, '1h', selected)
    expected = {
        'simple_return': .25, 'log_return': np.log(15 / 13), 'rolling_return': 15 / 13 - 1,
        'sma': 13.5, 'ema': 14 + 1 / 54, 'macd__line': 15 - (14 + 1 / 54), 'macd__signal': 58 / 81,
        'rsi': 100 * 1.875 / 2.125, 'roc': 15 / 13 - 1, 'momentum': 2.,
        'atr': 3.125, 'rolling_std': np.std(np.log([12 / 13, 15 / 12]), ddof=1),
        'historical_volatility': np.std(np.log([12 / 13, 15 / 12]), ddof=1) * np.sqrt(365 * 24),
        'obv': 6., 'volume_ratio': 5 / 3.5, 'volume_zscore': 1 / np.sqrt(2),
        'zscore': 1 / np.sqrt(2), 'bollinger__middle': 13.5,
        'bollinger__upper': 13.5 + 2 * np.std([12, 15], ddof=1),
        'bollinger__lower': 13.5 - 2 * np.std([12, 15], ddof=1),
        'price_deviation': 15 / 13.5 - 1,
    }
    for key, value in expected.items():
        column = f'f__{key}' if '__' in key else f'f__{key}__value'
        assert result[column][-1] == pytest.approx(value), column
    assert result['f__macd__signal'][1] is None
    assert result['f__macd__histogram'][-1] == pytest.approx(
        result['f__macd__line'][-1] - result['f__macd__signal'][-1])


def test_gaps_null_volume_flat_prices_and_zero_denominator(candle, registry):
    frame = bars(candles(candle, [0, 1, 2, 4, 5, 6, 7, 8], [10.] * 8, [0., 0., 1., 1., None, 2., 3., 3.]))
    chosen = [instance(registry, name, name, {'window': 2} if name != 'obv' else {})
              for name in ('roc', 'zscore', 'volume_ratio', 'obv', 'rsi')]
    result = calculate_frame(frame, '1h', chosen)
    assert result['f__roc__value'].to_list() == [None, None, 0, None, None, 0, 0, 0]
    assert result['f__zscore__value'].null_count() == len(frame)
    assert result['f__rsi__value'].to_list() == [None, None, 50, None, None, 50, 50, 50]
    assert result['f__obv__value'].to_list() == [0, 0, 0, 0, None, 0, 0, 0]
    assert result['f__volume_ratio__value'].to_list() == [None, None, None, None, None, None, None, 1.2]
    assert np.isnan(forward_returns(frame, '1h', 2)[1:3]).all()


def test_future_perturbation_keeps_prefix(candle, settings):
    selected = selections(load_config(settings), '1h')
    a = bars(candles(candle, range(100)))
    b = a.with_columns(pl.when(pl.int_range(pl.len()) >= 70).then(pl.col('close') * 2)
                       .otherwise(pl.col('close')).alias('close'))
    assert calculate_frame(a, '1h', selected).head(70).equals(calculate_frame(b, '1h', selected).head(70))


def test_registry_accepts_independent_factor(candle, registry):
    registry.register(Factor('custom', 'Double Close', 'custom', '2C', {}, ('close',), ('value',),
                             lambda p: 1, lambda b, p, i: 2 * b['close'], 'custom'))
    result = calculate_frame(bars(candles(candle, range(3))), '1h', [instance(registry, 'custom', 'custom', {})])
    assert result['f__custom__value'][0] == 200
    with pytest.raises(ValueError, match='重复'):
        registry.register(registry.factors['custom'])


def test_close_boundary_and_idempotence(settings, candle, registry):
    write_candles(settings, candles(candle, range(4)))
    selected = [instance(registry, 'sma', 'sma', {'window': 2})]
    cutoff = ORIGIN + timedelta(hours=3)
    first = calculate(settings, '1h', selected, as_of=cutoff - timedelta(microseconds=1))
    second = calculate(settings, '1h', selected, as_of=cutoff)
    repeat = calculate(settings, '1h', selected, as_of=cutoff)
    assert first['rows'] == 2 and second['rows'] == 3
    assert repeat['status'] == 'UNCHANGED' and repeat['computed_at'] == second['computed_at']
    assert second['reused_rows'] == 2
    assert calculate(settings, '1h', selected, as_of=cutoff, rebuild=True)['status'] == 'VERIFIED'
    latest = inspect(settings, '1h', second['id'], 1)['rows'][0]
    assert latest[AVAILABLE] == cutoff
    with pytest.raises(ValueError, match='非未来'):
        calculate(settings, '1h', selected, as_of=datetime(2099, 1, 1, tzinfo=UTC))


def test_increment_revision_and_rebuild(settings, candle):
    selected = selections(load_config(settings), '1h')
    write_candles(settings, candles(candle, list(range(72)) + list(range(73, 96))))
    original = calculate(settings, '1h', selected)
    write_candles(settings, candles(candle, range(96, 125)))
    extended = calculate(settings, '1h', selected)
    assert extended['reused_rows'] == original['rows']
    assert calculate(settings, '1h', selected, rebuild=True)['status'] == 'VERIFIED'

    row = candles(candle, [72], [123.5])[0] | {'raw_reference': digest(b'test input B'), 'data_version': '2.0.0'}
    write_candles(settings, [row])
    revised = calculate(settings, '1h', selected)
    assert revised['id'] != extended['id'] and revised['reused_rows'] == 72
    assert calculate(settings, '1h', selected, rebuild=True)['status'] == 'VERIFIED'
    _, previous = snapshot(settings, '1h', original['id'])
    assert pl.read_parquet(previous).height == 95
    _, data = snapshot(settings, '1h', revised['id'])
    assert pl.read_parquet(data)['data_version'][72] == '2.0.0'
    differently_configured = selections({'factors': {'sma': {'window': 7}}}, '1h')
    assert calculate(settings, '1h', differently_configured)['id'] != revised['id']


def test_factor_version_changes_snapshot_identity(settings, candle, registry):
    write_candles(settings, candles(candle, range(30)))
    first = calculate(settings, '1h', [instance(registry, 'roc', 'roc', {})])
    updated = replace(registry.factors['roc'], version='1.0.1')
    registry = type(registry)()
    registry.register(updated)
    second = calculate(settings, '1h', [instance(registry, 'roc', 'roc', {})])
    assert first['id'] != second['id']
    assert second['identity']['spec']['factors'][0]['version'] == '1.0.1'
    assert snapshot(settings, '1h', first['id'])[0]['id'] == first['id']


def test_parquet_integrity_and_interrupted_publication(settings, candle, registry, monkeypatch):
    from dorothy.factors import store
    write_candles(settings, candles(candle, range(5)))
    selected = [instance(registry, 'roc', 'roc', {})]
    replace = store.os.replace

    def fail_on_publish(src, dst):
        if src.is_dir():
            raise OSError('simulated interruption')
        return replace(src, dst)

    with monkeypatch.context() as patch:
        patch.setattr(store.os, 'replace', fail_on_publish)
        with pytest.raises(OSError, match='interruption'):
            calculate(settings, '1h', selected)
    assert list(store.manifests(settings, '1h')) == []
    result = calculate(settings, '1h', selected)
    _, gold = snapshot(settings, '1h', result['id'])
    gold.write_bytes(b'invalid')
    with pytest.raises(ValueError, match='Gold 快照校验失败'):
        snapshot(settings, '1h', result['id'])
    silver = settings.storage / result['identity']['inputs'][0]['path']
    silver.write_bytes(b'invalid')
    with pytest.raises(ValueError, match='Silver'):
        calculate(settings, '1h', selected)


def test_time_splits_exclude_cross_boundary_labels_and_fit_quantiles_in_train(settings, candle, registry):
    hours = [h for h in range(200) if h != 126]
    write_candles(settings, candles(candle, hours))
    selected = [instance(registry, 'roc', 'roc', {'window': 1})]
    result = calculate(settings, '1h', selected)
    _, data = snapshot(settings, '1h', result['id'])
    cfg = load_config(settings)
    cfg['evaluation'].update(horizons=[5], min_pairs=3, rolling_1h=15)
    evaluated = evaluate_frame(pl.read_parquet(data), result, evaluation_parameters(cfg))
    case = evaluated['series'][0]
    assert {name: m['forward']['n'] for name, m in case['splits'].items()} == dict(train=114, validation=28, test=35)
    assert evaluated['missing_bars'] == 1
    assert evaluated['bounds']['test']['start'] == (ORIGIN + timedelta(hours=160)).isoformat()
    frame = pl.read_parquet(data)
    changed = frame.with_columns(pl.when(pl.col('open_time_utc') >= ORIGIN + timedelta(hours=120))
                                 .then(1e8).otherwise(pl.col(case['column'])).alias(case['column']))
    other = evaluate_frame(changed, result, evaluation_parameters(cfg))['series'][0]
    assert other['quantile_edges'] == case['quantile_edges']
    assert other['splits']['train'] == case['splits']['train']


def test_hac_reference_rank_ties_and_holm():
    x = np.array([2., 4., 4., 1., 3., 9., 7., 6., 0., 5.])
    y = np.array([3., 7., 6., 0., 2., 8., 4., 5., 1., 4.])
    t = np.array([0, 1, 2, 4, 5, 6, 8, 10, 11, 12])
    pearson = np.corrcoef(x, y)[0, 1]
    zx, zy = (x - x.mean()) / x.std(), (y - y.mean()) / y.std()
    score = zx * (zy - pearson * zx)
    weights = np.maximum(1 - np.abs(t[:, None] - t[None, :]) / 3, 0)
    expected = np.sqrt(score @ weights @ score) / len(x)
    metric = inference(x, y, t, 2, 3)
    assert metric['ic'] == pytest.approx(pearson)
    assert metric['se'] == pytest.approx(expected)
    assert ranks(np.array([4, 1, 4, 3])).tolist() == [3.5, 1, 3.5, 2]
    assert inference(np.ones(len(x)), y, t, 2, 3)['p'] is None
    ranks_x = ranks(x)
    assert inference(ranks_x, ranks(y), t, 2, 3)['ic'] == pytest.approx(np.corrcoef(ranks_x, ranks(y))[0, 1])
    cases = [dict(splits={split: dict(pearson={'p': p}, spearman={'p': None})
                         for split in ('train', 'validation', 'test')}) for p in (.01, .04, .03)]
    holm_adjust([dict(series=cases)])
    assert [c['splits']['test']['pearson']['p_holm'] for c in cases] == pytest.approx([.06, .16, .15])


def test_hac_fft_matches_direct_reference():
    rng = np.random.default_rng(42)
    n = 340
    x = rng.normal(size=n)
    y = rng.normal(size=n)
    ticks = np.cumsum(rng.integers(1, 3, size=n))
    rho = np.corrcoef(x, y)[0, 1]
    zx, zy = (x - x.mean()) / x.std(), (y - y.mean()) / y.std()
    score = zx * (zy - rho * zx)
    weights = np.maximum(1 - np.abs(ticks[:, None] - ticks[None, :]) / 21, 0)
    assert inference(x, y, ticks, 20, 30)['se'] == pytest.approx(np.sqrt(score @ weights @ score) / n)


def test_cli_round_trip_and_experiment_log(settings, candle, monkeypatch, capsys):
    write_candles(settings, candles(candle, range(240)))
    monkeypatch.setenv('DOROTHY_HOME', str(settings.home))

    def invoke(*args):
        monkeypatch.setattr(sys, 'argv', ['dorothy', 'factor', *args])
        main()
        return capsys.readouterr().out

    assert len(json.loads(invoke('list'))) == 18
    result = json.loads(invoke('calculate', '--interval', '1h', '--factor', 'roc'))
    ident = result['id']
    assert json.loads(invoke('inspect', '--interval', '1h', '--limit', '1'))['manifest']['id'] == ident
    assert json.loads(invoke('validate', '--interval', '1h'))['status'] == 'PASS'
    preregistration = json.loads(invoke('preregister', '--interval', '1h', '--snapshot', ident,
                                         '--hypothesis', 'ROC has a relationship with future returns'))
    evaluation = json.loads(invoke('evaluate', '--interval', '1h', '--snapshot', ident))
    assert evaluation['id'] == preregistration['id']
    eid = evaluation['id']
    assert evaluation['combinations'] == 4
    assert eid in invoke('report', '--experiment', eid)
    assert json.loads(invoke('report', '--format', 'json')) == experiment(settings, eid)
    assert evaluate(settings, load_config(settings), '1h', ident)['id'] == eid
    manifest, path = snapshot(settings, '1h', ident)
    assert validate_frame(pl.read_parquet(path), manifest)['rows'] == 240
    assert '样本外' in report(experiment(settings, eid))
