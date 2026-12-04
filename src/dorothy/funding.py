"""Read-only Binance USDⓈ-M perpetual funding and open-interest ingestion."""
from datetime import date, datetime, timedelta
import csv
import io
import json
from math import isfinite
import re
import shutil
import zipfile

import polars as pl

from .collectors import Blocked, Fetcher, NoData
from .core import UTC, atomic_bytes, digest, job, lock, now
from .storage import bronze

SOURCE = 'binance_futures'
SYMBOL = 'BTCUSDT'
INSTRUMENT = 'BINANCE:USDM:BTCUSDT:PERPETUAL'
KINDS = ('funding', 'oi_archive', 'oi_history', 'oi_snapshot')
EPOCH = datetime(1970, 1, 1, tzinfo=UTC)
SCHEMA = {
    'instrument_id': pl.String, 'source': pl.String, 'source_channel': pl.String,
    'kind': pl.String, 'source_partition': pl.Date, 'event_time_utc': pl.Datetime('us', 'UTC'),
    'time_semantics': pl.String, 'source_timestamp': pl.Datetime('us', 'UTC'),
    'observed_available_at_utc': pl.Datetime('us', 'UTC'), 'estimated_available_at_utc': pl.Datetime('us', 'UTC'),
    'available_at_utc': pl.Datetime('us', 'UTC'), 'availability_precision': pl.String,
    'availability_policy_version': pl.String, 'availability_evidence': pl.String, 'quality_status': pl.String, 'funding_rate_fraction': pl.Float64,
    'funding_interval_hours': pl.Int64, 'mark_price_usdt': pl.Float64,
    'open_interest_btc': pl.Float64, 'open_interest_value_usdt': pl.Float64,
    'raw_reference': pl.String, 'ingested_at': pl.String, 'data_version': pl.String,
}
WINDOWS = {'funding': 'funding_event', 'oi_archive': 'provider_label_unverified',
           'oi_history': 'provider_sample_5m', 'oi_snapshot': 'provider_snapshot'}


def midnight(day):
    return datetime.combine(day, datetime.min.time(), UTC)


def millis(value):
    if type(value) is not int and (not isinstance(value, str) or not value.isascii() or not value.isdecimal()):
        raise ValueError('无效的合约毫秒时间戳')
    return EPOCH + timedelta(milliseconds=int(value))


def number(value, *, nonnegative=False):
    if isinstance(value, bool):
        raise ValueError('无效的合约数值')
    result = float(value)
    if not isfinite(result) or (nonnegative and result < 0):
        raise ValueError('合约数值无效')
    return result


def row(kind, channel, stamp, raw, partition=None, **values):
    received = datetime.now(UTC)
    known_event = kind != 'oi_archive'
    observed = received if known_event and stamp <= received else None
    return dict(instrument_id=INSTRUMENT, source=SOURCE, kind=kind, source_channel=channel,
                source_partition=partition or stamp.date(), event_time_utc=stamp,
                time_semantics=WINDOWS[kind], raw_reference=raw, ingested_at=received.isoformat(),
                source_timestamp=stamp, observed_available_at_utc=observed,
                available_at_utc=observed, estimated_available_at_utc=None,
                availability_precision='local_receipt_upper_bound' if observed else 'unknown',
                availability_policy_version='1.0.0', availability_evidence='checksummed_local_receipt' if observed else None,
                quality_status='validated' if known_event else 'time_semantics_unverified',
                data_version='1.1.0', **values)


def typed(rows, day, kind):
    frame = pl.DataFrame(rows, schema=SCHEMA, strict=True).sort('event_time_utc')
    if not frame.height:
        return frame
    if (frame['event_time_utc'].n_unique() != frame.height
            or frame['source_partition'].null_count()
            or frame.filter((pl.col('source_partition') != day)
                            | (pl.col('kind') != kind)
                            | (pl.col('instrument_id') != INSTRUMENT)
                            | (pl.col('source') != SOURCE)
                            | (pl.col('event_time_utc') < midnight(day))
                            | (pl.col('event_time_utc') > midnight(day + timedelta(days=1)))
                            | (~pl.col('raw_reference').str.contains(r'^[0-9a-f]{64}$'))).height
            or frame['event_time_utc'].null_count()):
        raise ValueError('合约数据分区主键、时间范围或原始引用无效')
    if kind != 'oi_archive' and frame['event_time_utc'][-1] == midnight(day + timedelta(days=1)):
        raise ValueError('合约时间不属于目标 UTC 日期')
    return frame


def checked_csv(settings, fetcher, url, columns):
    content = fetcher.get(url)
    checksum = fetcher.get(url + '.CHECKSUM')
    expected = checksum.decode('ascii').split(maxsplit=1)[0] if checksum.strip() else ''
    if not re.fullmatch('[a-f0-9]{64}', expected) or digest(content) != expected:
        raise ValueError('Binance Vision 压缩包 SHA256 不匹配')
    with zipfile.ZipFile(io.BytesIO(content)) as archive:
        files = archive.infolist()
        if (len(files) != 1 or files[0].is_dir()
                or files[0].file_size > settings.config['storage']['max_download_bytes']
                or files[0].filename != url.rsplit('/', 1)[-1].removesuffix('.zip') + '.csv'):
            raise ValueError('合约归档文件结构异常')
        with archive.open(files[0]) as stream:
            reader = csv.DictReader(io.TextIOWrapper(stream, encoding='utf-8-sig'))
            fields = reader.fieldnames or []
            if not columns <= set(fields) or len(fields) != len(set(fields)):
                raise ValueError('合约归档字段不完整或重复')
            records = list(reader)
            if any(None in record or None in record.values() for record in records):
                raise ValueError('合约归档记录字段数不一致')
    bronze(settings, SOURCE, checksum, url + '.CHECKSUM')
    return records, bronze(settings, SOURCE, content, url)


def archive_oi(settings, fetcher, day):
    root = settings.config[SOURCE]['archive']
    url = f'{root}/daily/metrics/{SYMBOL}/{SYMBOL}-metrics-{day}.zip'
    records, raw = checked_csv(settings, fetcher, url, {'create_time', 'symbol', 'sum_open_interest', 'sum_open_interest_value'})
    rows = {}
    for record in records:
        stamp = datetime.fromisoformat(record['create_time'])
        if record['symbol'] != SYMBOL or stamp.tzinfo is not None or stamp.second or stamp.microsecond or stamp.minute % 5:
            raise ValueError('Vision 合约标的或五分钟标签异常')
        stamp = stamp.replace(tzinfo=UTC)
        values = dict(open_interest_btc=number(record['sum_open_interest'], nonnegative=True),
                      open_interest_value_usdt=number(record['sum_open_interest_value'], nonnegative=True))
        if stamp in rows:
            if any(rows[stamp][field] != value for field, value in values.items()):
                raise ValueError('Vision 同一档案中的持仓量标签存在冲突')
            continue
        rows[stamp] = row('oi_archive', 'vision_daily_metrics', stamp, raw, day, **values)
    return list(rows.values())


def archive_funding(settings, fetcher, month):
    root = settings.config[SOURCE]['archive']
    label = month.strftime('%Y-%m')
    url = f'{root}/monthly/fundingRate/{SYMBOL}/{SYMBOL}-fundingRate-{label}.zip'
    records, raw = checked_csv(settings, fetcher, url, {'calc_time', 'funding_interval_hours', 'last_funding_rate'})
    rows = []
    for record in records:
        stamp = millis(record['calc_time'])
        settlement_hours = int(record['funding_interval_hours'])
        if stamp.strftime('%Y-%m') != label or settlement_hours <= 0:
            raise ValueError('Vision 资金费率月份或结算间隔异常')
        rows.append(row('funding', 'vision_monthly_funding', stamp, raw,
                        funding_rate_fraction=number(record['last_funding_rate']),
                        funding_interval_hours=settlement_hours))
    return rows


def api_rows(settings, fetcher, kind, day, until):
    endpoint, field, limit = {
        'funding': ('/fapi/v1/fundingRate', 'fundingTime', 1000),
        'oi_history': ('/futures/data/openInterestHist', 'timestamp', 500),
        'oi_snapshot': ('/fapi/v1/openInterest', 'time', None),
    }[kind]
    begin = midnight(day)
    end = min(begin + timedelta(days=1), until)
    start_ms = (begin - EPOCH) // timedelta(milliseconds=1)
    stop_ms = (end - EPOCH) // timedelta(milliseconds=1) - 1
    root = settings.config[SOURCE]['api']
    output = []
    while kind == 'oi_snapshot' or start_ms <= stop_ms:
        params = {'symbol': SYMBOL}
        if limit:
            params.update(startTime=start_ms, endTime=stop_ms, limit=limit)
        if kind == 'oi_history':
            params['period'] = '5m'
        payload = fetcher.get(root + endpoint, params)
        data = json.loads(payload)
        if kind == 'oi_snapshot' and isinstance(data, dict):
            data = [data]
        if not isinstance(data, list) or (limit and len(data) > limit):
            raise ValueError('合约 API 数据结构异常')
        stamps = [millis(item[field]) for item in data]
        if (len(set(stamps)) != len(stamps)
                or any(item.get('symbol') != SYMBOL for item in data)
                or any(stamp < begin or stamp >= end for stamp in stamps)
                or (kind == 'oi_history' and any(stamp.minute % 5 or stamp.second or stamp.microsecond for stamp in stamps))):
            raise ValueError('合约 API 标的、时间范围或主键异常')
        if limit and any((stamp - EPOCH) // timedelta(milliseconds=1) < start_ms for stamp in stamps):
            raise ValueError('合约 API 分页未前进')
        raw = bronze(settings, SOURCE, payload, f'public:{endpoint}:{day}:{start_ms}')
        for stamp, item in zip(stamps, data, strict=True):
            if kind == 'funding':
                values = {'funding_rate_fraction': number(item['fundingRate']),
                          'mark_price_usdt': number(item['markPrice'], nonnegative=True) if item.get('markPrice') else None}
            elif kind == 'oi_history':
                values = {'open_interest_btc': number(item['sumOpenInterest'], nonnegative=True),
                          'open_interest_value_usdt': number(item['sumOpenInterestValue'], nonnegative=True)}
            else:
                values = {'open_interest_btc': number(item['openInterest'], nonnegative=True)}
            output.append(row(kind, 'public_rest', stamp, raw, **values))
        if not limit or len(data) < limit:
            break
        start_ms = (max(stamps) - EPOCH) // timedelta(milliseconds=1) + 1
    return output


def folder(settings, kind, day):
    return settings.storage / 'silver' / SOURCE / kind / str(day)


def version_frame(directory, sha):
    if not isinstance(sha, str) or not re.fullmatch('[0-9a-f]{64}', sha):
        raise ValueError('合约分区校验值无效')
    path = directory / (sha + '.parquet')
    if not path.is_file() or digest(path.read_bytes()) != sha:
        raise ValueError('合约分区 Parquet 校验失败')
    frame = pl.read_parquet(path)
    for name, dtype in SCHEMA.items():
        if name not in frame.columns:
            default = {'source_timestamp': pl.col('event_time_utc'),
                       'quality_status': pl.lit('legacy_unverified'),
                       'availability_precision': pl.lit('unknown')}.get(name, pl.lit(None))
            frame = frame.with_columns(default.cast(dtype).alias(name))
    if any(frame.schema[name] != dtype for name, dtype in SCHEMA.items()):
        raise ValueError('合约分区模式异常')
    return frame.select(*SCHEMA)


def read_partition(directory):
    pointer = directory / 'current.json'
    if not pointer.is_file():
        return None, None
    meta = json.loads(pointer.read_bytes())
    frame = version_frame(directory, meta['sha256'])
    if frame.height != meta['rows']:
        raise ValueError('合约分区记录数异常')
    return meta, frame


def query_versions(settings, kind, start, end, as_of=None, mode='strict'):
    if kind not in KINDS or mode not in ('strict', 'estimated', 'historical'):
        raise ValueError('合约种类或查询模式无效')
    if as_of and as_of.utcoffset() != timedelta(0):
        raise ValueError('合约 as-of 必须为 UTC')
    if mode != 'historical' and as_of is None:
        raise ValueError('时点查询需要 as-of')
    output = {}
    remaining_versions = 4000
    day = start
    while day <= end:
        directory = folder(settings, kind, day)
        meta, latest = read_partition(directory)
        if meta:
            versions = meta.get('versions', [meta['sha256']])
            remaining_versions -= 1 if mode == 'historical' else len(versions)
            if remaining_versions < 0:
                raise RuntimeError('合约查询超出版本扫描预算，请缩小日期窗口')
            frames = [latest] if mode == 'historical' else (version_frame(directory, sha) for sha in versions)
            for frame in frames:
                for row in frame.to_dicts():
                    stamp = row['event_time_utc']
                    known = row['observed_available_at_utc']
                    if mode == 'estimated' and known is None:
                        known = row['estimated_available_at_utc']
                    if mode != 'historical' and (known is None or known > as_of or stamp > as_of):
                        continue
                    key = (day, stamp) if kind == 'oi_archive' else stamp
                    prior = output.get(key)
                    if prior is None or prior['ingested_at'] <= row['ingested_at']:
                        output[key] = row
        day += timedelta(days=1)
    return sorted(output.values(), key=lambda row: row['event_time_utc'])


def publish(settings, kind, day, rows, *, archived=False):
    incoming = typed(rows, day, kind)
    directory = folder(settings, kind, day)
    meta, old = read_partition(directory)
    combined = {} if old is None else {item['event_time_utc']: item for item in old.to_dicts()}
    fields = ['source_channel', 'funding_rate_fraction', 'funding_interval_hours', 'mark_price_usdt',
              'open_interest_btc', 'open_interest_value_usdt', 'quality_status']
    for item in incoming.to_dicts():
        stamp = item['event_time_utc']
        previous = combined.get(stamp)
        if previous:
            if previous['source_channel'] == 'vision_monthly_funding' and item['source_channel'] == 'public_rest':
                continue
            if all(item[field] == previous[field] for field in fields) and (
                not archived or item['raw_reference'] == previous['raw_reference']
            ):
                continue
        combined[stamp] = item
    # A checksummed daily file is authoritative for its source partition.
    if kind == 'oi_archive':
        combined = {item['event_time_utc']: item for item in incoming.to_dicts()}
    frame = typed(list(combined.values()), day, kind) if combined else incoming
    complete = (archived and bool(rows)) or bool(meta and meta['archive_complete'])
    if kind == 'oi_archive':
        expected_span = timedelta(minutes=5 * 287)
        complete = (incoming.height == 288 and incoming['event_time_utc'][-1] - incoming['event_time_utc'][0] == expected_span)
    if old is not None and ((kind == 'oi_archive' and incoming['raw_reference'].equals(old['raw_reference']))
                            or frame.equals(old)) and complete == meta['archive_complete']:
        return dict(status='UNCHANGED', rows=len(old), archive_complete=complete)
    if frame.is_empty():
        return dict(status='NO_DATA_REVIEW', rows=0, archive_complete=False)
    buffer = io.BytesIO()
    frame.write_parquet(buffer, compression='zstd')
    raw = buffer.getvalue()
    if not pl.read_parquet(io.BytesIO(raw)).equals(frame):
        raise ValueError('合约 Parquet 回读失败')
    sha = digest(raw)
    version = directory / (sha + '.parquet')
    if not version.exists():
        atomic_bytes(version, raw)
    elif digest(version.read_bytes()) != sha:
        raise ValueError('已存在的合约历史版本校验失败')
    atomic_bytes(directory / 'current.json', json.dumps(dict(sha256=sha, rows=len(frame),
                 archive_complete=complete, written_at=now(),
                 versions=list(dict.fromkeys((meta.get('versions', [meta['sha256']]) if meta else []) + [sha]))),
                 sort_keys=True).encode())
    return dict(status='STORED', rows=len(frame), archive_complete=complete)


def collect(settings, start, end, mode, *, force=False, max_days=None, budget_seconds=None):
    current = datetime.now(UTC)
    today = current.date()
    if start > end or end > today or (mode != 'sync' and end == today):
        raise ValueError('合约采集日期范围无效')
    if mode not in ('backfill', 'archive-update', 'sync'):
        raise ValueError('未知合约采集模式')
    if SOURCE not in settings.config:
        raise Blocked('缺少 Binance USDⓈ-M 合约配置')
    if max_days is not None and max_days < 1 or budget_seconds is not None and budget_seconds <= 0:
        raise ValueError('采集预算必须为正数')
    import time
    deadline = time.monotonic() + budget_seconds if budget_seconds is not None else None
    output = []

    def report(kind, period, result):
        output.append(dict(kind=kind, period=str(period), **result))

    with job(settings, f'futures:{mode}'):
        fetcher = Fetcher(settings, SOURCE)
        if deadline is not None:
            fetcher.deadline = deadline
        try:
            day = start
            months = {}
            while day <= end:
                if ((max_days is not None and (day - start).days >= max_days)
                        or (deadline is not None and time.monotonic() >= deadline)):
                    output.append(dict(status='CONTINUE', next_day=str(day)))
                    break
                with lock(settings):
                    usage = shutil.disk_usage(settings.storage)
                    if usage.free / usage.total * 100 < settings.config['storage']['pause_free_percent']:
                        raise Blocked('磁盘低于安全预留空间，暂停合约采集')
                    if mode in ('backfill','archive-update'):
                        month = day.replace(day=1)
                        for kind in ('oi_archive', 'funding'):
                            meta, _ = read_partition(folder(settings, kind, day))
                            if not force and meta and meta['archive_complete']:
                                report(kind, day, dict(status='SKIPPED', rows=meta['rows']))
                                continue
                            try:
                                if kind == 'oi_archive':
                                    rows = archive_oi(settings, fetcher, day)
                                else:
                                    if month not in months:
                                        try:
                                            months[month] = archive_funding(settings, fetcher, month)
                                        except NoData:
                                            months[month] = []
                                    rows = [r for r in months[month] if r['source_partition'] == day]
                                if rows:
                                    report(kind, day, publish(settings, kind, day, rows, archived=True))
                                else:
                                    report(kind, day, dict(status='NO_DATA_REVIEW', rows=0))
                            except NoData:
                                report(kind, day, dict(status='NO_DATA_REVIEW', rows=0))
                    else:
                        for kind in ('funding', 'oi_history'):
                            if kind == 'oi_history' and day <= today - timedelta(days=30):
                                report(kind, day, dict(status='OUTSIDE_API_RETENTION', rows=0))
                                continue
                            rows = api_rows(settings, fetcher, kind, day, current)
                            report(kind, day, publish(settings, kind, day, rows) if rows else dict(status='NO_DATA_REVIEW', rows=0))
                day += timedelta(days=1)
            if mode == 'sync' and end == today and day > end:
                # Capture at its own request time, not the cutoff used for historical events.
                with lock(settings):
                    until = datetime.now(UTC) + timedelta(seconds=30)
                    rows = api_rows(settings, fetcher, 'oi_snapshot', today, until)
                    report('oi_snapshot', today, publish(settings, 'oi_snapshot', today, rows))
        finally:
            fetcher.close()
    return output


def validate(settings, start=None, end=None, kind=None, *, inspect_content=True):
    if (start is None) != (end is None) or (start and start > end) or (kind and kind not in KINDS):
        raise ValueError('合约校验区间或类型无效')
    root = settings.storage / 'silver' / SOURCE
    severity = {'NO_DATA': 0, 'PASS': 1, 'WARNING': 2, 'PARTIAL': 3, 'BLOCKED': 4, 'FAIL': 5}
    summary = {}
    raw_verified = set()
    for name in ((kind,) if kind else KINDS):
        stats = dict(instrument=INSTRUMENT, source=SOURCE, kind=name, partitions=0, rows=0, first=None,
                     last=None, latest_ingest=None, missing_dates=[], pending_release=[], duplicates=0,
                     cross_partition_same_label=0, issues=[], strict_rows=0,
                     frequency={'funding':'settlement_schedule','oi_archive':'5m','oi_history':'5m',
                                'oi_snapshot':'irregular'}[name], time_semantics=WINDOWS[name])
        prior = None
        prior_funding_window = None
        found = []
        paths = sorted((root / name).glob('*/current.json'))
        for pointer in paths:
            try:
                day = date.fromisoformat(pointer.parent.name)
                if start and not start <= day <= end:
                    continue
                found.append(day)
                meta, frame = read_partition(pointer.parent)
                typed(frame.to_dicts(), day, name)
                stamps = frame['event_time_utc']
                if not len(stamps):
                    continue
                metrics = ('funding_rate_fraction',) if name == 'funding' else ('open_interest_btc',)
                for metric in (*metrics, 'funding_rate_fraction', 'open_interest_value_usdt', 'mark_price_usdt'):
                    column = frame[metric]
                    if ((metric in metrics and column.null_count()) or (~column.is_finite()).sum()
                            or (metric != 'funding_rate_fraction' and (column < 0).sum())
                            or (metric == 'funding_rate_fraction' and (column.abs() >= 1).sum())):
                        raise ValueError('合约数值非有限、缺失、负数或比例单位异常')
                if frame.filter((pl.col('available_at_utc') < pl.col('event_time_utc'))
                                | ((pl.col('time_semantics') == 'provider_label_unverified')
                                   & pl.col('available_at_utc').is_not_null())).height:
                    raise ValueError('合约可见时间异常')
                if name == 'oi_archive':
                    if not meta['archive_complete'] or len(stamps) != 288 or stamps[-1] - stamps[0] != timedelta(minutes=1435):
                        stats['issues'].append(dict(day=str(day), status='PARTIAL', reason='missing_5m_labels'))
                    if prior == stamps[0]:
                        stats['cross_partition_same_label'] += 1
                        stats['duplicates'] += 1
                        stats['issues'].append(dict(day=str(day), status='WARNING', reason='ambiguous_cross_archive_label'))
                if name == 'funding':
                    if not meta.get('archive_complete'):
                        stats['issues'].append(dict(day=str(day), status='WARNING', reason='settlement_schedule_unverified'))
                    for stamp, hours in zip(stamps, frame['funding_interval_hours'], strict=True):
                        if hours is not None and hours == prior_funding_window and stamp - prior > timedelta(hours=hours):
                            stats['issues'].append(dict(day=str(day), status='PARTIAL', reason='gap_in_reported_settlement_schedule'))
                        prior, prior_funding_window = stamp, hours
                if inspect_content:
                    for sha in set(frame['raw_reference'].to_list()) - raw_verified:
                        raw = settings.storage / 'bronze' / SOURCE / (sha + '.raw')
                        if not raw.is_file() or digest(raw.read_bytes()) != sha:
                            raise ValueError('合约 Bronze 校验失败')
                        raw_verified.add(sha)
                prior = stamps[-1]
                stats.update(partitions=stats['partitions'] + 1, rows=stats['rows'] + len(stamps),
                             first=stats['first'] or stamps[0], last=max(stats['last'] or stamps[-1], stamps[-1]),
                             latest_ingest=max(stats['latest_ingest'] or '', max(frame['ingested_at'])),
                             strict_rows=stats['strict_rows'] + len(frame) - frame['available_at_utc'].null_count())
            except (ValueError, OSError, KeyError, TypeError, pl.exceptions.PolarsError) as exc:
                stats['issues'].append(dict(partition=pointer.parent.name, status='FAIL', reason=type(exc).__name__))
        first_day, last_day = (start, end) if start else ((min(found), max(found)) if found else (None, None))
        if first_day and name != 'oi_snapshot':
            span = (last_day - first_day).days + 1
            if span > 5000:
                raise ValueError('单次合约审计日期范围过大')
            present = set(found)
            today = datetime.now(UTC).date()
            for index in range(span):
                day = first_day + timedelta(days=index)
                if day in present:
                    continue
                if day >= today or (name == 'funding' and day.replace(day=1) == today.replace(day=1)):
                    stats['pending_release'].append(str(day))
                else:
                    stats['missing_dates'].append(str(day))
        statuses = [item['status'] for item in stats['issues']]
        if stats['rows']:
            statuses.append('PARTIAL' if stats['missing_dates'] or stats['pending_release'] else
                            'WARNING' if name == 'oi_archive' and start else 'PASS')
        stats['status'] = max(statuses or ['NO_DATA'], key=severity.get)
        stats['expected_start'], stats['expected_end'] = first_day, last_day
        summary[name] = stats
    status = max((stats['status'] for stats in summary.values()), key=severity.get)
    required = [summary[name] for name in ('funding','oi_archive') if name in summary]
    if status in ('PASS','WARNING') and any(stats['status'] == 'NO_DATA' for stats in required):
        status = 'PARTIAL'
    if start is None and status == 'PASS':
        status = 'WARNING'
    return dict(instrument=INSTRUMENT, status=status, coverage=summary)
