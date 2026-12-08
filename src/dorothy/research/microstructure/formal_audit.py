"""Read sealed formal evidence, verify its hashes, and report raw and research status."""
from collections import Counter
from datetime import datetime, timezone
from hashlib import file_digest
from pathlib import Path
import shutil
from heapq import heappop, heappush
from os.path import relpath

from ...core import atomic_bytes
from .bars import INTERVALS, VERIFIED, coverage
from .capture_policy import CLOCK_REVIEW_BYTES, CLOCK_REVIEW_FILES, MAX_READER_BATCHES, STAGE2_SESSION
from .capture_session import inspect_session, seal
from .export_inventory import seal_inventory
from .formal_binding import NETWORK_ROUTE, RETRY
from .feed import FORMAL_CHANNELS
from .store import canonical, read, silver_rows

ENGINEERING_MIN_COVERAGE_PERCENT = 95


def utc(value):
    return datetime.fromtimestamp(value/1000, timezone.utc).isoformat(timespec='milliseconds')


def ordered_events(store, receipts):
    pending = []
    for key, receipt in receipts:
        while pending and pending[0][0] < receipt['first_received_ms']:
            yield heappop(pending)[-1]
        parquet = read(store.folder('silver'), '.parquet', receipt['silver'])
        for order, event in enumerate(silver_rows(parquet)):
            row = event | {'available_ms': receipt['available_ms'], 'receipt': key}
            heappush(pending, (row['received_ms'], row['ordinal'], key, order, row))
    while pending:
        yield heappop(pending)[-1]


def interval_coverage(spans, start, end, seconds, activity):
    step = seconds*1000
    # Use the entire set of UTC-aligned full cells in the planned window.
    leftmost = ((start+step-1)//step)*step
    rightmost = (end//step)*step
    planned = max(0, (rightmost-leftmost)//step)
    by_channel = {'trades':set(), 'trades-all':set()}
    for first, endpoints, _, channel in spans:
        left = max(leftmost, ((first+step-1)//step)*step)
        right = min(rightmost, (endpoints[-1]//step)*step)
        by_channel[channel].update(range(left, right, step))
    covered = strict = 0
    for left in range(leftmost, rightmost, step):
        channel = next((key for key in ('trades-all','trades') if left in by_channel[key]), None)
        if channel is None or (left, channel, 'rejected') in activity:
            continue
        alternate = 'trades' if channel == 'trades-all' else 'trades-all'
        if (left, alternate, 'verified') in activity and (left, channel, 'verified') not in activity:
            continue
        covered += 1
        strict += channel == 'trades-all'
    return {'seconds':seconds, 'planned':planned, 'covered':covered, 'strict_trades_all':strict,
            'missing':planned-covered, 'percent':100*covered/planned if planned else None}


def channel_observations(events, symbol, start, end, reports, proof, integrity, trade_activity):
    last_event = {}
    last_frame = {}
    for row in events:
        if not start <= row['received_ms'] < end:
            if integrity is not None:
                integrity['out_of_bounds_rows'] += 1
            continue
        kind, payload = row['kind'], row['payload']
        if kind == 'connection' and row['status'] == 'FEED_RECOVERED' and payload.get('symbol') == symbol:
            proof['recovered'][payload['event_id']] = payload['evidence_receipt']
        if kind == 'session' and row['status'] == 'DISCONNECTED':
            for item in payload.get('channels', ()):
                if item['symbol'] == symbol and item['channel'] in reports:
                    reports[item['channel']]['disconnects'] += 1
        if row.get('symbol') == symbol and row.get('channel') in reports:
            channel = row['channel']
            stats = reports[channel]
            if row['status'] == 'SUBSCRIBED':
                stats['subscription_acks'] += 1
            if row['status']=='EXCHANGE_EVENT_TIME_INVALID':
                stats['statuses'][row['status']] += 1
                stats['rows'] += 1
                continue
            if kind in {'trade','book','public_metric'}:
                stats['statuses'][row['status']] += 1
                when = row['event_ms']
                lag = row['received_ms'] - when
                stats['rows'] += 1
                identity = row['session'], row['received_ms'], row['ordinal']
                if last_frame.get(channel) != identity:
                    stats['messages'] += 1
                    last_frame[channel] = identity
                if row.get('timing'):
                    stats['time_sources_'+row['timing']['event_time_source']] += 1
                stats['latency_sum_ms'] += lag
                stats['latency_max_ms'] = max(stats.get('latency_max_ms', lag), lag)
                stats['latency_min_ms'] = min(stats.get('latency_min_ms', lag), lag)
                key = row['session'], channel
                previous = last_event.get(key, when)
                stats['timestamp_regressions'] += when < previous
                stats['max_event_interval_ms'] = max(stats['max_event_interval_ms'], when-previous)
                last_event[key] = max(when, previous)
                if row['receipt'] in proof['expected_receipts'] and row['status'] == 'VERIFIED':
                    proof['verified'].add((row['receipt'], symbol, channel))
                if kind == 'trade' and row['status'] != 'DUPLICATE':
                    status = 'verified' if row['status'] in VERIFIED else 'rejected'
                    for seconds, cells in trade_activity.items():
                        width = seconds * 1000
                        cells.add((when-when % width, channel, status))
        yield row


def file_inventory(store):
    files = []
    for path in sorted(store.root.rglob('*')):
        if path.is_symlink():
            raise ValueError('evidence contains a symbolic link')
        if path.is_file():
            with path.open('rb') as stream:
                digest = file_digest(stream, 'sha256').hexdigest()
            files.append({'path':path.relative_to(store.root).as_posix(), 'bytes':path.stat().st_size, 'sha256':digest})
        elif not path.is_dir():
            raise ValueError('evidence contains an unsupported file')
    return files


def write_clock_review(store, audit, *, session, receipts, coverage, channel_metrics, checks, summary):
    capture = session['capture']
    clock = capture.get('clock_integrity', {})
    drills = capture.get('recovery_drill', {})
    def json_lines(name, rows):
        path = audit/name
        if path.exists() or path.is_symlink():
            raise ValueError('review artifact is immutable')
        atomic_bytes(path,b''.join(canonical(row)+b'\n' for row in rows))

    seal(audit/'SEGMENT_INVENTORY.json', {'session_id':session['session_id'],'segments':session['segments']})
    json_lines('WRITER_RECEIPTS.jsonl', ({'sha256':key,'path':'receipts/'+key+'.json',
                                        'frames':item['frames'],'receipt_available_ms':item['available_ms']}
                                       for key,item in receipts))
    json_lines('CLOCK_CALIBRATION_LOG.jsonl', clock.get('calibrations',[]))
    json_lines('CLOCK_HEALTH_TIMELINE.jsonl',
               sorted(clock.get('timeline',[])+clock.get('anomalies',[]), key=lambda row:row['utc_ms']))
    json_lines('FEED_GAP_LEDGER.jsonl', capture.get('recovery_gaps',[]))
    json_lines('RECONNECT_LEDGER.jsonl', (row['payload'] | {'utc_ms':row['received_ms'],
                'writer_receipt':row['receipt'],'generation':row['session']}
                for row in ordered_events(store,receipts) if row['status']=='DISCONNECTED'))
    for role in ('depth','trade'):
        seal(audit/f'RECOVERY_PROOF_{role.upper()}.json',drills.get(role,{'status':'NOT_RUN'}))
    seal(audit/'TIMESTAMP_QUALITY_REPORT.json', {'channels':channel_metrics,'clock_status':clock.get('status'),
        'clock_integrity_pass':summary['clock_integrity_pass'],'raw_and_derived_timestamps':'SEPARATE'})
    seal(audit/'KLINE_COVERAGE_REPORT.json', {'minimum_percent':ENGINEERING_MIN_COVERAGE_PERCENT,
        'combinations':coverage, 'clock_untrusted':clock.get('anomalies',[]), 'interpolated_windows':0})
    seal(audit/'DATA_QUALITY_REPORT.json',summary | {'integrity':checks})
    script = Path(__file__).with_name('verify_review.py').read_bytes()
    atomic_bytes(audit/'verify_review.py',script)
    atomic_bytes(audit/'DORO_REVIEW_PACKAGE_INDEX.md',(
        '# DORO 独立复核索引\n\n从完整的证据副本执行 python3 audit/verify_review.py .。'
        '原始证据保存在 evidence，审计清单保存在 audit。独立校验报告由复核者在外部生成。\n').encode())
    count = sum(path.is_file() for path in audit.rglob('*'))+1
    size = sum(path.stat().st_size for path in audit.rglob('*') if path.is_file())
    if count > CLOCK_REVIEW_FILES or size > CLOCK_REVIEW_BYTES:
        raise ValueError('clock review exceeded its reserved storage')


def audit_capture(store, session_id, audit, *, clock_after):
    session = inspect_session(store, session_id)
    plan = session['plan']
    start, end = plan['start_ms'], plan['deadline_ms']
    capture = session['capture']
    retry = plan['provenance'].get('capture_name') == RETRY
    if retry and shutil.disk_usage(audit).free < STAGE2_SESSION.free_bytes + CLOCK_REVIEW_BYTES:
        raise ValueError('STAGE2_DISK_FREE_FLOOR')
    segments = session['segment_details']
    receipts = store.receipts()
    checks = store.verify(frame_counts=True)
    original_sha = seal(audit/'SESSION_MANIFEST.json', session)
    proof = {'expected_receipts':{gap['evidence_receipt'] for gap in capture.get('recovery_gaps', [])
                                 if gap['gap_classification'] == 'CLOSED'},
             'verified':set(), 'recovered':{}}
    coverage_metrics, channel_metrics = [], {}
    integrity = Counter()
    for index, symbol in enumerate(plan['products']):
        reports = {channel:Counter(rows=0, latency_sum_ms=0, timestamp_regressions=0, max_event_interval_ms=0,
                                  statuses=Counter()) for channel in sorted(FORMAL_CHANNELS)}
        trade_activity = {seconds:set() for seconds in INTERVALS}
        observed = channel_observations(ordered_events(store, receipts), symbol, start, end, reports, proof,
                                        integrity if index == 0 else None, trade_activity)
        spans = coverage(observed, symbol, ordered=True)
        coverage_metrics.extend({'symbol':symbol, **interval_coverage(spans, start, end, seconds, trade_activity[seconds])}
                                for seconds in INTERVALS)
        for channel, stats in reports.items():
            rows, statuses = stats['rows'], stats['statuses']
            valid = statuses['VERIFIED'] + statuses['AUXILIARY_DEPTH']
            channel_metrics[f'{symbol}/{channel}'] = dict(stats) | {
                'valid_rows':valid, 'subscription_acks':stats['subscription_acks'], 'duplicate_rows':statuses['DUPLICATE'],
                'invalid_rows':rows-valid-statuses['DUPLICATE'], 'late_rows':statuses['STALE']+statuses['RECEIVE_LATENCY_HIGH'],
                'clock_skew_rows':statuses['CLOCK_SKEW'],
                'latency_mean_ms':stats['latency_sum_ms']/rows if rows else None,
                'reconnections':max(0, stats['subscription_acks']-1),
                'recovery': [gap for gap in capture.get('recovery_gaps', [])
                             if gap['symbol'] == symbol and gap['channel'] == channel],
            }
    files = file_inventory(store)
    byte_count = sum(file['bytes'] for file in files)
    segment_receipts = [key for segment in segments for key in segment['receipts']]
    stored_keys = {key for key, _ in receipts}
    bad_proofs = [gap['event_id'] for gap in capture.get('recovery_gaps', [])
                  if gap['gap_classification'] == 'CLOSED'
                  and (proof['recovered'].get(gap['event_id']) != gap['evidence_receipt']
                       or (gap['evidence_receipt'], gap['symbol'], gap['channel']) not in proof['verified'])]
    written_frames = sum(receipt['frames'] for _, receipt in receipts)
    received_frames = capture.get('received_frames')
    public_frames = checks['frame_counts'].get('public_frames', 0)
    accounted_public = public_frames + capture.get('auxiliary_shed_count', 0) + capture.get('unadmitted_frames', 0)
    unaccounted_public = None if received_frames is None else received_frames-accounted_public
    checks.update(file_count=len(files), bytes=byte_count, out_of_bounds_rows=integrity['out_of_bounds_rows'],
                  received_public_frames=received_frames, durable_public_frames=public_frames,
                  unaccounted_public_frames=unaccounted_public,
                  unproved_recoveries=bad_proofs, segment_frames=sum(segment['frames'] for segment in segments),
                  receipt_frames=written_frames, missing_segment_receipts=sorted(stored_keys-set(segment_receipts)),
                  repeated_segment_receipts=len(segment_receipts)-len(set(segment_receipts)))
    status = 'PASS' if (
        len(stored_keys) > 0 and len(stored_keys) <= MAX_READER_BATCHES and checks['batches'] == len(stored_keys)
        and not any(checks['orphan_files'].values()) and not checks['out_of_bounds_rows']
        and not checks['missing_segment_receipts'] and not checks['repeated_segment_receipts']
        and not bad_proofs and written_frames == checks['segment_frames']
        == sum(checks['frame_counts'].values()) == capture.get('written_frames')
        and byte_count <= STAGE2_SESSION.bytes and len(files) <= STAGE2_SESSION.max_files) else 'BLOCKED'
    early_stop = any(capture.get(key) for key in (
        'provider_denials', 'storage_stop_reason', 'user_stopped', 'limit_reached', 'feed_failed',
        'admission_drain_timeout', 'unwritten_storage_frames', 'unadmitted_frames'))
    raw_complete = (not early_stop and status == 'PASS' and len(segments) == 60
                    and unaccounted_public in (None, 0)
                    and session['finished_ms'] >= end and end-start == STAGE2_SESSION.seconds*1000
                    and capture.get('elapsed_monotonic_seconds', 0) >= STAGE2_SESSION.seconds
                    and all(row['subscription_acks'] and row['valid_rows'] for row in channel_metrics.values()))
    kline_pass = all((row['percent'] or 0) >= ENGINEERING_MIN_COVERAGE_PERCENT for row in coverage_metrics)
    clock_pass = capture.get('clock_integrity', {}).get('clock_integrity_pass') is True
    feed_pass = not capture.get('open_gaps') and not early_stop and not bad_proofs
    drill_pass = all(capture.get('recovery_drill',{}).get(role,{}).get('status')=='PASS'
                     for role in ('depth','trade')) and not bad_proofs
    quality = raw_complete and feed_pass and kline_pass and (not retry or (clock_pass and drill_pass))
    no_data = not any(row['valid_rows'] for row in channel_metrics.values())
    route = {key: plan['provenance'][key] for key in NETWORK_ROUTE if key in plan['provenance']}
    if not route:
        route = {'route_identity':plan['provenance'].get('route_identity')}
    summary = {
        'session_id':session_id, 'utc_start':utc(start), 'utc_end_exclusive':utc(end),
        'planned_seconds':(end-start)/1000, 'observed_seconds':max(0, (min(session['finished_ms'],end)-start)/1000),
        'runner_seconds':capture.get('elapsed_monotonic_seconds'), 'segment_count':len(segments),
        'session_status':session['status'], 'reason':session['reason'],
        'raw_capture_status':('FORMAL_RAW_CAPTURE_COMPLETE' if raw_complete else
                              'NO_DATA' if no_data and session['status'] != 'BLOCKED' else
                              'PARTIAL' if receipts else 'BLOCKED'),
        'integrity_status':status,
        'quality_status':'RESEARCH_DATA_QUALITY_PASS' if quality else 'BLOCKED',
        'trading':'DISABLED', **route,
    }
    if retry:
        validation = plan['provenance']['protocol_binding']['windows']['Validation']
        lb, ub = (datetime.fromisoformat(validation[key]).timestamp()*1000
                  for key in ('start_utc','end_utc_exclusive'))
        summary.update(formal_raw_capture_complete=raw_complete, data_integrity_pass=status=='PASS',
                       clock_integrity_pass=clock_pass, feed_continuity_pass=feed_pass,
                       kline_coverage_pass=kline_pass, recovery_drill_pass=drill_pass,
                       research_data_quality_pass=quality, preregistration_valid=False,
                       confirmatory_research_admission='BLOCKED',
                       validation_eligibility='ELIGIBLE' if quality and lb <= start < end <= ub else 'INELIGIBLE')
    seal(audit/'EXECUTION_MANIFEST.json', summary | {'provenance':plan['provenance'], 'capture':capture,
                                                    'clock_postflight':clock_after})
    seal_inventory(audit, summary | {'files':files, 'integrity':checks,
                   'original_capture_manifest_sha256':original_sha, 'capture_seal_sha256':session['manifest_sha256'],
                   'channel_metrics':channel_metrics, 'coverage':coverage_metrics})
    labels = {'formal': '正式原始采集', 'quality': '数据质量'}
    for mode, name in (('formal','ALETHEIA_V513_FORMAL_CAPTURE_REPORT.md'),
                       ('quality','ALETHEIA_V513_DATA_QUALITY_REPORT.md')):
        lines = [f'# ALETHEIA V5.1.3 {labels[mode]}', '', f"会话 `{session_id}`。",
                 f"原始采集 `{summary['raw_capture_status']}`，完整性 `{status}`，"
                 f"质量 `{summary['quality_status']}`。", '',
                 f"计划窗口 {summary['utc_start']} 至 {summary['utc_end_exclusive']}（右端排除）。",
                 f"记录的单调时钟时长 {summary['runner_seconds']} 秒，分段 {len(segments)} 个。", '']
        if mode == 'formal':
            lines += [f"收到 {received_frames} 个公共帧，落盘 {public_frames} 个公共帧，未对账 {unaccounted_public} 个。",
                      f"含控制记录落盘 {written_frames} 帧。",
                      f"文件 {len(files):,} 个，原始目录 {byte_count:,} 字节。",
                      "网络线路策略 " + " / ".join(f"`{value}`" for value in route.values() if value) + "。"]
        else:
            lines += ['|合约|秒|有效格|计划格|严格逐笔|覆盖率|','|---|---:|---:|---:|---:|---:|']
            lines += [f"|{row['symbol']}|{row['seconds']}|{row['covered']}|{row['planned']}|"
                      f"{row['strict_trades_all']}|{row['percent']}|" for row in coverage_metrics]
            lines += ['', '未定义的通道时延或缺口阈值为 UNDEFINED。通道状态、重连、持久化及延迟见清单。']
        atomic_bytes(audit/name, ('\n'.join(lines)+'\n').encode())
    if retry:
        write_clock_review(store,audit,session=session,receipts=receipts,coverage=coverage_metrics,
                           channel_metrics=channel_metrics,checks=checks,summary=summary)
    evidence_path = relpath(store.root, audit)
    digests = [f"{file['sha256']}  {evidence_path}/{file['path']}" for file in files]
    for path in sorted(item for item in audit.rglob('*') if item.is_file()):
        with path.open('rb') as stream:
            digests.append(f"{file_digest(stream, 'sha256').hexdigest()}  {path.relative_to(audit).as_posix()}")
    ledger = ('\n'.join(digests)+'\n').encode()
    if retry:
        usage = sum(path.stat().st_size for path in audit.rglob('*') if path.is_file())
        if (usage + len(ledger) > CLOCK_REVIEW_BYTES or
                usage + len(ledger) + byte_count > STAGE2_SESSION.bytes or
                len(digests)+1 > STAGE2_SESSION.max_files or
                shutil.disk_usage(audit).free-len(ledger) < STAGE2_SESSION.free_bytes):
            raise ValueError('clock review ledger exceeds storage safety limits')
    atomic_bytes(audit/'ALETHEIA_V513_SHA256SUMS',ledger)
    return summary
