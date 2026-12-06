"""Immutable registration and fixed-family, UTC-blocked evaluation."""
from collections import defaultdict
from datetime import datetime, timedelta
from itertools import product
from math import isfinite
from pathlib import Path
import re

import numpy as np

from ...factors.evaluation import correlation, inference, ranks
from ..validation import holm
from .analytics import CANDIDATES, MARKETS
from .store import canonical, checksum, put

DAY = 86_400_000
FAMILY = tuple(product(CANDIDATES, MARKETS))
FORMULAS = {
    CANDIDATES[0]: ('books', 'sum of changes in displayed best bid demand minus best ask supply'),
    CANDIDATES[1]: ('trades-all', '(aggressor buy USDT - aggressor sell USDT) / total USDT'),
    CANDIDATES[2]: ('books', '(opposite-depth-weighted mid minus mid) / mid'),
}
EXPLORATORY = ('Multi-level Order Book Imbalance', 'Short-term Momentum', 'Short-term Mean Reversion',
               'Trade Intensity', 'Realized Volatility', 'Perp-Spot Basis', 'OI Change',
               'Funding Premium', 'Cross-Asset Lead-Lag', 'Residual Momentum')


def registry(spec):
    return [{'factor_id': name, 'version': 1, 'input_channels': [channel], 'formula': formula,
             'hypothesis': 'positive out-of-sample association with cost-adjusted market residual returns',
             'economic_rationale': 'short-lived aggressive-flow or displayed-liquidity pressure',
             'null_hypothesis': 'no positive out-of-sample association',
             'instrument_universe': list(MARKETS), 'frequency': spec['factor_frequency_seconds'],
             'lookback': spec['factor_frequency_seconds'], 'normalization': 'formula only',
             'available_at_rule': 'durable public capture before decision',
             'target_horizon': spec['primary_horizon_seconds'], 'expected_direction': 'POSITIVE',
             'multiple_testing_family': spec['family'], 'cost_model_version': spec['cost_model'],
             'sample_split': boundaries(spec),
             'exclusion_rules': ['gaps', 'stale input', 'aggregated trades', 'non-public provenance',
                                 'unverified cost', 'label overlap', 'purge and embargo']}
            for name, (channel, formula) in FORMULAS.items()]


def boundaries(spec):
    result = []
    for key in ('train_start_utc', 'validation_start_utc', 'holdout_start_utc', 'holdout_end_utc'):
        value = datetime.fromisoformat(spec[key])
        if value.utcoffset() != timedelta(0) or any((value.hour, value.minute, value.second, value.microsecond)):
            raise ValueError('sample boundaries must be UTC midnights')
        result.append(int(value.timestamp() * 1000))
    if sorted(set(result)) != result or not DAY <= result[3] - result[0] <= 120 * DAY:
        raise ValueError('sample boundaries are invalid')
    return result


def source_hash():
    path = Path(__file__).parent
    return checksum(canonical({file.name: checksum(file.read_bytes()) for file in sorted(path.glob('*.py'))}))


def register(store, spec, *, code_sha, recorded_ms):
    start, _, _, _ = boundaries(spec)
    if recorded_ms >= start or not re.fullmatch('[0-9a-f]{40}', code_sha):
        raise ValueError('registration requires a real code revision and a future sample')
    data = {'spec': spec, 'code_sha': code_sha, 'source_hash': source_hash(),
            'config_sha': checksum(canonical(spec)), 'registration_timestamp_ms': recorded_ms,
            'factors': registry(spec)}
    return put(store.folder('registrations'), '.json', canonical(data))


def partition(rows, spec, *, provenance='PUBLIC'):
    bounds = boundaries(spec)
    parts = {key: [] for key in ('train', 'validation', 'holdout')}
    prior = {}
    seen = set()
    for row in sorted(rows, key=lambda row: (row['decision_ms'], row['factor'], row['symbol'])):
        key = row['factor'], row['symbol']
        time = row['decision_ms']
        end = row['end_ms']
        if (key not in FAMILY or row.get('evidence') != provenance or row.get('label_available_ms', 0) < end
                or time % spec['sample_interval_ms'] != spec['decision_delay_ms']
                or row.get('feature_available_ms', time + 1) > time
                or row.get('status') != 'VERIFIED' or row.get('trade_source') != spec['primary_trade_channel']
                or end - time != spec['primary_horizon_seconds'] * 1000
                or any(row.get(field) is None or not isfinite(row[field]) for field in ('x', 'gross', 'net', 'directed_net'))):
            continue
        if (*key, time) in seen:
            raise ValueError('duplicate confirmation observation')
        seen.add((*key, time))
        for i, name in enumerate(parts):
            if (time - spec['lookback_ms'] >= bounds[i] + spec['embargo_ms']
                    and end < bounds[i + 1] - spec['embargo_ms']
                    and time >= prior.get((name, key), 0)):
                parts[name].append(row)
                prior[name, key] = end
                break
    return parts


def bootstrap(x, y, net, ticks, *, reps, seed):
    grouped = defaultdict(list)
    for i, tick in enumerate(ticks):
        grouped[int(tick) // DAY].append(i)
    blocks = list(grouped.values())
    if len(blocks) < 2:
        return {'blocks': len(blocks), 'ic_ci': None, 'directed_net_ci': None}
    rng = np.random.default_rng(seed)
    scores, profits = [], []
    for _ in range(reps):
        idx = np.concatenate([blocks[i] for i in rng.integers(0, len(blocks), len(blocks))])
        score = correlation(x[idx], y[idx])
        if score is not None:
            scores.append(score)
        profits.append(float(np.mean(net[idx])))
    return {'blocks': len(blocks), 'ic_ci': np.quantile(scores, [.025, .975]).tolist() if scores else None,
            'directed_net_ci': np.quantile(profits, [.025, .975]).tolist()}


def evaluate(rows, spec, *, provenance='PUBLIC'):
    splits = partition(rows, spec, provenance=provenance)
    report = {}
    for name, items in splits.items():
        result = []
        for key in FAMILY:
            group = [row for row in items if (row['factor'], row['symbol']) == key]
            x, gross, net, directed_net = (np.asarray([row[field] for row in group], dtype=float)
                             for field in ('x', 'gross', 'net', 'directed_net'))
            ticks = np.asarray([row['decision_ms'] for row in group], dtype=np.int64)
            step = ticks // spec['sample_interval_ms']
            lag, minimum = spec['hac_lag'], spec['min_samples']
            fit = inference(x, net, step, lag, minimum)
            # The shared HAC routine is two-sided. The preregistered alternative is positive.
            p = fit['p']
            if p is not None:
                p = p / 2 if fit['ic'] > 0 else 1 - p / 2
            intervals = bootstrap(x, gross, directed_net, ticks, reps=spec['bootstrap_reps'], seed=spec['seed'])
            summary = {'factor': key[0], 'symbol': key[1], 'n': len(group),
                       'pearson_residual': correlation(x, gross),
                       'spearman_residual': correlation(ranks(x), ranks(gross)),
                       'spearman_net': correlation(ranks(x), ranks(net)),
                       'net_hac': fit, 'directional_p': p,
                       'lag1_factor': correlation(x[1:][np.diff(step) == 1], x[:-1][np.diff(step) == 1]),
                       'cost_before_mean': float(np.mean(gross)) if len(gross) else None,
                       'cost_after_mean': float(np.mean(net)) if len(net) else None,
                       'intervals': intervals}
            result.append(summary)
        adjusted = holm([record['directional_p'] if record['directional_p'] is not None else 1.0
                         for record in result])
        for record, p in zip(result, adjusted):
            intervals = record['intervals']
            if not record['n']:
                state = 'DATA_BLOCKED'
            elif record['n'] < spec['min_samples'] or intervals['blocks'] < spec['min_utc_day_blocks']:
                state = 'INCONCLUSIVE'
            elif p > spec['family_alpha']:
                state = 'NO_EDGE'
            elif not intervals['directed_net_ci'] or intervals['directed_net_ci'][0] <= 0:
                state = 'COST_ERODED'
            else:
                state = 'REVIEW_REQUIRED'
            record.update(holm_p=p, status=state)
        report[name] = result
    return {'status': 'METHOD_TEST_ONLY' if provenance != 'PUBLIC' else 'NO_AUTOMATIC_PROMOTION',
            'splits': report, 'exploratory_horizons': spec['exploratory_horizons_seconds']}
