"""Availability policy for FRED observations and ALFRED vintages."""
from datetime import date, datetime, time, timedelta
from zoneinfo import ZoneInfo

import polars as pl

from .core import UTC

EASTERN = ZoneInfo('America/New_York')
# Research safety floors in calendar days from observation day or the following
# month boundary. These are policy estimates, never publisher timestamps.
POLICIES = {
    'FEDFUNDS': ('monthly', 7, 'monthly_fedfunds_floor'),
    'DGS10': ('daily', 2, 'daily_h15_nominal_floor'),
    'DFII10': ('daily', 2, 'daily_h15_real_floor'),
    'CPIAUCSL': ('monthly', 21, 'monthly_cpi_floor'),
    'DTWEXBGS': ('daily', 8, 'daily_h10_weekly_floor'),
    'VIXCLS': ('daily', 2, 'daily_vix_close_floor'),
}
POLICY_VERSION = '1.0.0'


def et_midnight(day):
    return datetime.combine(day, time.min, EASTERN).astimezone(UTC)


def with_availability(row):
    series = row['series_id']
    if series not in POLICIES:
        raise ValueError('缺少该 FRED 序列的可见时间规则')
    frequency, days, policy = POLICIES[series]
    obs = date.fromisoformat(row['observation_date'])
    vintage = date.fromisoformat(row['realtime_start'])
    expiry = date.fromisoformat(row['realtime_end'])
    if expiry < vintage:
        raise ValueError('FRED 版本结束日早于开始日')
    release_date = date.fromisoformat(row['release_date']) if row.get('release_date') else None
    release_time = datetime.fromisoformat(row['release_time_utc']) if row.get('release_time_utc') else None
    evidence = row.get('release_evidence')
    if release_date and release_date < obs:
        raise ValueError('发布日期早于观测日期')
    if release_time and (not release_date or not evidence or release_time.utcoffset() != timedelta(0)
                         or release_time.astimezone(EASTERN).date() != release_date):
        raise ValueError('真实发布时间需要 UTC、对应发布日期及版本证据')
    anchor = ((obs.replace(day=28) + timedelta(days=4)).replace(day=1)
              if frequency == 'monthly' else obs)
    floor = max(anchor + timedelta(days=days), vintage + timedelta(days=1))
    if release_date:
        floor = max(floor, release_date + timedelta(days=1))
    # A day-only vintage still gates usability of a known publisher release.
    confirmed = max(release_time, et_midnight(vintage + timedelta(days=1))) if release_time else None
    return row | dict(
        release_date=release_date.isoformat() if release_date else None,
        release_time_utc=release_time.isoformat() if release_time else None,
        release_evidence=evidence, confirmed_available_at_utc=confirmed.isoformat() if confirmed else None,
        estimated_available_at_utc=et_midnight(floor).isoformat(),
        point_in_time_precision='verified_release_vintage_day_gate' if confirmed else policy,
        availability_policy_version=POLICY_VERSION, vintage_precedes_observation=vintage < obs,
    )


def merge_vintages(rows):
    # Refresh vintage validity from the latest response. Keep verified release
    # evidence only while it still describes the same value for that vintage.
    versions = {}
    for row in sorted(rows, key=lambda item: item.get('ingested_at') or ''):
        key = row['series_id'], row['observation_date'], row['realtime_start']
        prior = versions.get(key)
        if prior and prior.get('release_evidence') and not row.get('release_evidence') and prior['value'] == row['value']:
            row = row | {field: prior.get(field) for field in ('release_date', 'release_time_utc', 'release_evidence')}
        versions[key] = row
    return versions


def as_of_rows(rows, cutoff, *, allow_daily_estimates=False):
    if cutoff.utcoffset() != timedelta(0):
        raise ValueError('FRED as-of 必须为 UTC 时间')
    revisions = merge_vintages(rows)
    visible = {}
    for key, original in sorted(revisions.items()):
        row = with_availability(original)
        expiry = date.fromisoformat(row['realtime_end'])
        if expiry < date.max and cutoff >= et_midnight(expiry + timedelta(days=1)):
            continue
        eligible = row['confirmed_available_at_utc']
        if allow_daily_estimates and not eligible and not row['vintage_precedes_observation']:
            eligible = row['estimated_available_at_utc']
        if eligible and datetime.fromisoformat(eligible) <= cutoff:
            visible[key[:2]] = row
    return list(visible.values())


def query_macro(settings, series, cutoff, daily_estimates):
    if series not in POLICIES:
        raise ValueError('未知 FRED 序列')
    path = settings.storage / 'silver' / 'fred' / f'{series}.parquet'
    if not path.is_file():
        return []
    return as_of_rows(pl.read_parquet(path).to_dicts(), cutoff, allow_daily_estimates=daily_estimates)
