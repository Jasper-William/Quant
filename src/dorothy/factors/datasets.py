"""Interval-level evidence of datasets already examined in research."""
from datetime import datetime
import json

from ..core import atomic_bytes, digest, now
from .store import ROOT, canonical, require_sha

BASE = '2021-12-03T00:00:00+00:00'
STOP = '2026-12-03T00:00:00+00:00'
STUDY = '6b5e5d34c2c43e0233c425c506422ce822902ea35e37aea2e1bcc09971fb9683'


def record(instrument, source, frequency, start, end, snapshot, purpose, experiment, used, eligible):
    for value in (start, end, used):
        if datetime.fromisoformat(value).utcoffset() != datetime.fromisoformat(BASE).utcoffset():
            raise ValueError('研究数据集时间必须为 UTC')
    if datetime.fromisoformat(start) >= datetime.fromisoformat(end):
        raise ValueError('研究数据集区间无效')
    require_sha(snapshot)
    identity = dict(instrument=instrument, source=source, frequency=frequency, start=start, end=end,
                    snapshot_id=snapshot, purpose=purpose)
    return identity | dict(dataset_id=digest(canonical(identity)), data_version=snapshot,
                           first_used_at=used, experiment_ids=[experiment], research_status='used',
                           evaluation_eligibility=eligible)


def seed():
    initial = (
        ('1d','cd54aae284a6e565bbc1764488cc92b9068ff93077d758b1043be88860b3f2d3',
         '2024-12-02T00:00:00+00:00','2025-12-02T00:00:00+00:00'),
        ('1h','73b111f18e9ee5ccb55c300823e5a03d681370d7cf72293544775ffe86bdc481',
         '2024-12-02T14:00:00+00:00','2025-12-02T19:00:00+00:00'),
    )
    return [record('BINANCE:SPOT:BTCUSDT','binance',frequency,start,end,purpose=purpose,
                   snapshot=snapshot,experiment=STUDY,used='2026-12-04T04:21:32.884676+00:00',
                   eligible='used_by_original_protocol' if purpose == 'out_of_sample' else 'already_used')
            for frequency,snapshot,train_end,val_end in initial
            for purpose,start,end in (('training',BASE,train_end),('validation',train_end,val_end),
                                      ('out_of_sample',val_end,STOP))]


def registered(settings):
    path = settings.storage / ROOT / 'datasets.json'
    return json.loads(path.read_bytes()) if path.is_file() else seed()


def overlaps(candidate, history):
    a, b = map(datetime.fromisoformat, (candidate['start'], candidate['end']))
    return [row['dataset_id'] for row in history if row['instrument'] == candidate['instrument']
            and row['source'] == candidate['source'] and
            a < datetime.fromisoformat(row['end']) and datetime.fromisoformat(row['start']) < b]


def register_runs(settings, experiment, runs, manifests):
    history = registered(settings)
    batch = []
    used = now()
    for run, manifest in zip(runs, manifests, strict=True):
        spec = manifest['identity']['spec']
        for split, bounds in run['bounds'].items():
            purpose = {'train':'training','validation':'validation','test':'out_of_sample'}[split]
            item = record(spec['instrument'],spec['source'],run['interval'],bounds['start'],bounds['end_exclusive'],
                          manifest['id'],purpose,experiment,used,'first_use')
            matches = overlaps(item, history)
            item['overlaps'] = matches
            if matches:
                item['evaluation_eligibility'] = 'previously_seen_exploratory'
            batch.append(item)
    for item in batch:
        old = next((entry for entry in history if entry['dataset_id'] == item['dataset_id']), None)
        if old is None:
            history.append(item)
        elif experiment not in old['experiment_ids']:
            old['experiment_ids'].append(experiment)
    atomic_bytes(settings.storage / ROOT / 'datasets.json', canonical(history))
    return batch
