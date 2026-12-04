"""Data-source-specific coverage behind one public inventory."""
from datetime import datetime

import polars as pl
from .core import UTC
from .funding import SOURCE, validate
from .macro import POLICIES, as_of_rows, with_availability
from .storage import coverage as market_coverage, audit


def sources(s):
    futures = s.config.get(SOURCE, {})
    return [
        dict(source='binance', enabled=True, license='personal_research', automatic=True, status='IMPLEMENTED'),
        dict(source=SOURCE, enabled=bool(futures), license='vision_noncommercial',
             automatic=bool(futures.get('scheduled') or futures.get('archive_scheduled')),
             status='PARTIAL', archive_status='IMPLEMENTED', rest_status='UNVERIFIED',
             blocked_reason='REST 连接能力尚未经当前部署确认'),
        dict(source='fred', enabled=bool(s.secret('FRED_API_KEY')), license='varies_by_series',
             automatic=bool(s.secret('FRED_API_KEY')), status='IMPLEMENTED'),
        dict(source='gold_manual', enabled=True, license='operator_attested', automatic=False, status='IMPLEMENTED'),
        dict(source='dukascopy', enabled=bool(s.config['dukascopy'].get('automation_authorized')),
             license='local_sample_only', automatic=bool(s.config['dukascopy'].get('automation_authorized')),
             status='PARTIAL' if s.config['dukascopy'].get('automation_authorized') else 'BLOCKED',
             blocked_reason='黄金自动采集需要供应商许可'),
    ]


def macro_audit(s, as_of=None):
    as_of = as_of or datetime.now(UTC)
    out = []
    for series, (frequency, _, policy) in POLICIES.items():
        path = s.storage / 'silver' / 'fred' / f'{series}.parquet'
        try:
            rows = [with_availability(row) for row in pl.read_parquet(path).to_dicts()] if path.is_file() else []
            days = {r['observation_date'] for r in rows}
            anomalous = sum(r['vintage_precedes_observation'] for r in rows)
            out.append(dict(source='fred', instrument=series, data_type='macro', frequency=frequency,
                            rows=len(rows), observations=len(days), revisions=len(rows)-len(days),
                            first_day=min(days, default=None), last_day=max(days, default=None),
                            missing=sum(r['value'] is None for r in rows), anomalous=anomalous,
                            exact_release=sum(bool(r['release_time_utc']) for r in rows),
                            strict_rows=len(as_of_rows(rows, as_of)),
                            estimated_rows=len(as_of_rows(rows, as_of, allow_daily_estimates=True)),
                            updated=max((r.get('ingested_at') or '' for r in rows), default=None),
                            availability_precision=policy,
                            status='WARNING' if anomalous else 'PASS' if rows else 'NO_DATA'))
        except (ValueError, OSError, KeyError, pl.exceptions.PolarsError) as exc:
            out.append(dict(source='fred', instrument=series, data_type='macro', status='FAIL',
                            reason=type(exc).__name__))
    return out


def inventory(s, *, thorough=False):
    status_by_source = {item['source']: item for item in sources(s)}
    market = market_coverage(s)
    if thorough:
        quality = audit(s)
    else:
        import json
        with s.read_db() as db:
            saved = db.execute("SELECT value FROM state WHERE key='last_audit'").fetchone()
        quality = json.loads(saved[0]) if saved else {'issues': []}
    result = []
    for row in market:
        issues = [item for item in quality.get('issues', []) if item.get('source') == row['source']
                  or str(item.get('path','')).startswith('silver/' + row['source'] + '/')]
        result.append(row | dict(data_type='ohlcv', frequency=row['interval'],
                                 status='WARNING' if issues else 'PASS' if thorough else 'UNVERIFIED',
                                 missing=sum(max(0, item.get('expected', 0)-item.get('actual', 0)) for item in issues)
                                 if thorough or quality.get('checked_at') else None,
                                 availability_precision='theoretical_bar_close'))
    for name, row in validate(s, inspect_content=thorough)['coverage'].items():
        result.append(row | dict(data_type=name, first_day=row['first'], last_day=row['last'],
                                 updated=row['latest_ingest'], missing=len(row['missing_dates']),
                                 availability_precision=row['time_semantics']))
    result.extend(macro_audit(s))
    return [row | {key: status_by_source.get(row['source'], {}).get(key)
                   for key in ('license','automatic','blocked_reason')} for row in result]


def quality_status(s):
    market = audit(s)
    contracts = validate(s)
    macro = macro_audit(s)
    statuses = [contracts['status'], *(item['status'] for item in macro)]
    severe = any(item.get('error') == 'checksum_or_missing' for item in market['issues'])
    return market | dict(market=market, futures=contracts, macro=macro,
                         status='FAIL' if severe or 'FAIL' in statuses else
                         'PARTIAL' if any(v in ('PARTIAL','NO_DATA') for v in statuses) else
                         'WARNING' if market['issues'] or 'WARNING' in statuses else 'PASS')
