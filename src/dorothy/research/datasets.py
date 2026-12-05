"""Research-use ledger shared with the factor engine's existing registry."""
from datetime import datetime
import re

from ..core import UTC, atomic_bytes, lock, now
from ..factors.datasets import registered
from ..factors.store import ROOT as FACTORS_ROOT, canonical
from ..core import digest

PURPOSES = ('training','validation','parameter_selection','viewed_holdout',
            'exploratory','independent_candidate','forward_test')
BTC_HISTORY_END = '2026-12-05T00:00:00+00:00'


def asset_family(instrument):
    namespace = {
        'BINANCE:SPOT:BTCUSDT':'BTCUSDT', 'BINANCE:USDM:BTCUSDT:PERPETUAL':'BTCUSDT',
        'BINANCE:PERP:BTCUSDT':'BTCUSDT', 'OKX:PERP:BTC-USDT-SWAP':'BTCUSDT',
        'OKX:SPOT:BTC-USDT':'BTCUSDT', 'BINANCE:SPOT:ETHUSDT':'ETHUSDT',
        'BINANCE:PERP:ETHUSDT':'ETHUSDT', 'OKX:PERP:ETH-USDT-SWAP':'ETHUSDT', 'OKX:SPOT:ETH-USDT':'ETHUSDT',
    }
    return namespace.get(instrument,instrument)


def time_utc(value):
    parsed = datetime.fromisoformat(value) if isinstance(value,str) else value
    if not isinstance(parsed,datetime) or parsed.utcoffset()!=UTC.utcoffset(None):
        raise ValueError('数据登记需要 UTC 时间')
    return parsed


def classify(settings,instrument,start,end,history=None):
    start,end = time_utc(start),time_utc(end)
    if start>=end:
        raise ValueError('数据登记半开区间无效')
    rows = registered(settings) if history is None else history
    previous = [row for row in rows if asset_family(row['instrument'])==asset_family(instrument)
                and row['purpose']!='independent_candidate'
                and start<time_utc(row['end']) and time_utc(row['start'])<end]
    retained_before = asset_family(instrument)=='BTCUSDT' and start<time_utc(BTC_HISTORY_END)
    return dict(eligibility='previously_seen_exploratory' if previous or retained_before else 'unverified_candidate',
                overlaps=sorted({row['dataset_id'] for row in previous}),
                historical_window_restricted=retained_before)


def add_usage(settings,instrument,source,frequency,start,end,snapshot,purpose,evidence,experiment=None):
    if (purpose not in PURPOSES or not evidence.strip() or not re.fullmatch('[0-9a-f]{64}',snapshot)):
        raise ValueError('研究用途、证据或快照 ID 无效')
    start,end = time_utc(start).isoformat(),time_utc(end).isoformat()
    identity = dict(instrument=instrument,source=source,frequency=frequency,start=start,end=end,
                    snapshot_id=snapshot,purpose=purpose)
    ident = digest(canonical(identity))
    with lock(settings):
        history = registered(settings)
        prior = next((row for row in history if row['dataset_id']==ident),None)
        if prior is not None:
            if prior.get('evidence')!=evidence:
                raise ValueError('该登记的原始证据已固定')
            if experiment and experiment not in prior['experiment_ids']:
                prior['experiment_ids'].append(experiment)
                atomic_bytes(settings.storage/FACTORS_ROOT/'datasets.json',canonical(history))
            return prior
        check = classify(settings,instrument,start,end,history)
        if purpose=='independent_candidate' and check['eligibility']!='unverified_candidate':
            raise ValueError('该区间重叠已使用历史，只可作探索性登记')
        row = identity | dict(dataset_id=ident,data_version=snapshot,first_used_at=now(),evidence=evidence,
                              research_status='candidate' if purpose=='independent_candidate' else 'used',
                              experiment_ids=[experiment] if experiment else [],
                              evaluation_eligibility=check['eligibility'],overlaps=check['overlaps'],
                              historical_window_restricted=check['historical_window_restricted'])
        history.append(row)
        atomic_bytes(settings.storage/FACTORS_ROOT/'datasets.json',canonical(history))
    return row
