"""Generate an offline export from a sealed capture and its validated audit."""
import argparse
from hashlib import file_digest
from os.path import relpath
from pathlib import Path
import re

from ...core import atomic_bytes
from .bars import INTERVALS
from .capture_session import inspect_session, safe_id, seal, verified
from .export_inventory import seal_inventory, verify_inventory
from .feed import FORMAL_CHANNELS
from .formal_audit import file_inventory
from .store import Store

EXPORT_INVENTORY = 'ALETHEIA_DATASET_INVENTORY.json'
PRIOR_LEDGER = 'ALETHEIA_V513_SHA256SUMS'
ORIGINAL_MANIFEST = 'ORIGINAL_CAPTURE_MANIFEST.json'
ORIGINAL_LEDGER = 'ORIGINAL_SHA256SUMS'


def sha256_file(path):
    if path.is_symlink() or not path.is_file():
        raise ValueError('expected a regular evidence file')
    with path.open('rb') as stream:
        return file_digest(stream, 'sha256').hexdigest()


def parse_ledger(raw):
    entries = {}
    for line in raw.decode().splitlines():
        match = re.fullmatch(r'([0-9a-f]{64})  (.+)', line)
        if not match or match[2] in entries:
            raise ValueError('invalid or duplicate SHA-256 ledger entry')
        entries[match[2]] = match[1]
    return entries


def export_sealed_capture(evidence, original_audit, prior_audit, output, *, session_id):
    evidence, original_audit, prior_audit, output = (
        Path(path).resolve() for path in (evidence, original_audit, prior_audit, output))
    if any(output.is_relative_to(source) for source in (evidence, original_audit, prior_audit)):
        raise ValueError('export directory overlaps frozen inputs')
    if output.exists():
        raise FileExistsError(output)
    session_id = safe_id(session_id)
    original_path = original_audit/'SESSION_MANIFEST.json'
    original = verified(original_path)
    verified(evidence/'sessions'/f'{session_id}.end.json')
    store = Store(evidence)
    session = inspect_session(store, session_id)
    if original['body'] != session or session['session_id'] != session_id:
        raise ValueError('original capture manifest does not match the sealed session')
    if sha256_file(original_path) != sha256_file(prior_audit/'SESSION_MANIFEST.json'):
        raise ValueError('the previous audit references a different session manifest')
    execution = verified(original_audit/'EXECUTION_MANIFEST.json')['body']
    if execution != verified(prior_audit/'EXECUTION_MANIFEST.json')['body']:
        raise ValueError('original and previous execution reports disagree')
    recorded = verify_inventory(prior_audit, legacy=True)['body']
    if (recorded['session_id'] != session_id or
            any(execution.get(key) != recorded.get(key) for key in (
                'planned_seconds', 'observed_seconds', 'segment_count', 'session_status',
                'raw_capture_status', 'integrity_status', 'quality_status'))):
        raise ValueError('previous inventory and original execution disagree')
    checks = recorded['integrity']
    products = session['plan']['products']
    expected_channels = {f'{symbol}/{channel}' for symbol in products for channel in FORMAL_CHANNELS}
    expected_coverage = {(symbol, seconds) for symbol in products for seconds in INTERVALS}
    actual_coverage = [(row['symbol'], row['seconds']) for row in recorded['coverage']]
    if (set(recorded['channel_metrics']) != expected_channels or
            set(actual_coverage) != expected_coverage or len(actual_coverage) != len(expected_coverage)
            or len(session['segment_details']) != recorded['segment_count']
            or any(checks['orphan_files'].values()) or checks['missing_segment_receipts']
            or checks['repeated_segment_receipts'] or recorded['integrity_status'] != 'PASS'):
        raise ValueError('the prior audit does not reconcile with the export contract')

    files = file_inventory(store)
    if (files != recorded['files'] or len(files) != checks['file_count']
            or sum(entry['bytes'] for entry in files) != checks['bytes']):
        raise ValueError('evidence inventory changed after the previous audit')
    ledger_path = prior_audit/PRIOR_LEDGER
    ledger = ledger_path.read_bytes()
    frozen_entries = parse_ledger(ledger)
    prefix = relpath(evidence, prior_audit)
    computed = {f"{prefix}/{entry['path']}":entry['sha256'] for entry in files}
    for path in prior_audit.rglob('*'):
        if path.is_symlink():
            raise ValueError('the previous audit contains a symlink')
        if path.is_file() and path != ledger_path:
            computed[path.relative_to(prior_audit).as_posix()] = sha256_file(path)
    if computed != frozen_entries:
        raise ValueError('original SHA-256 ledger does not reconcile')

    output.mkdir(mode=0o700)
    atomic_bytes(output/ORIGINAL_MANIFEST, original_path.read_bytes())
    atomic_bytes(output/ORIGINAL_LEDGER, ledger)
    reference = {'session_id':session_id, 'original_capture_manifest_sha256':original['sha256'],
                 'original_capture_manifest_file_sha256':sha256_file(original_path),
                 'capture_seal_sha256':session['manifest_sha256']}
    inventory_sha = seal_inventory(output, recorded | reference, name=EXPORT_INVENTORY)
    derived = reference | {'kind':'DERIVED_EXPORT_MANIFEST', 'original_manifest':ORIGINAL_MANIFEST,
        'original_ledger':{'path':ORIGINAL_LEDGER, 'sha256':sha256_file(ledger_path),
                           'records':len(frozen_entries)},
        'inventory':{'path':EXPORT_INVENTORY, 'sha256':inventory_sha},
        'segments':session['segments'], 'channel_combinations':len(expected_channels),
        'coverage_groups':len(expected_coverage), 'file_count':len(files)}
    seal(output/'SESSION_MANIFEST.json', derived)
    heading = f"原始会话 `{session_id}`。原始 Manifest 主体 SHA-256 `{original['sha256']}`。\n"
    execute = ['# ALETHEIA 执行报告', '', heading,
               f"采集 `{execution['raw_capture_status']}`。完整性 `{execution['integrity_status']}`。",
               f"UTC 窗口 {execution['utc_start']} 至 {execution['utc_end_exclusive']}（右端排除）。",
               f"观测 {execution['observed_seconds']} 秒，共 {len(session['segments'])} 个分段。",
               f"底层分段汇总状态 `{execution['session_status']}`，原因 `{execution['reason']}`。"]
    cover = ['# ALETHEIA 覆盖报告', '', heading, '|合约|秒|有效格|计划格|严格逐笔|覆盖率|',
             '|---|---:|---:|---:|---:|---:|']
    for row in recorded['coverage']:
        cover.append(f"|{row['symbol']}|{row['seconds']}|{row['covered']}|{row['planned']}|"
                     f"{row['strict_trades_all']}|{row['percent'] if row['percent'] is not None else 'UNDEFINED'}|")
    quality = ['# ALETHEIA 质量报告', '', heading, f"质量 `{recorded['quality_status']}`。",
               f"原始 SHA-256 账本 {len(frozen_entries):,} 项全部匹配，覆盖 {len(files):,} 个原始文件。",
               f"分段 {len(session['segments'])} 个、通道组合 {len(expected_channels)} 个、"
               f"覆盖组 {len(expected_coverage)} 个。孤立 Bronze 与 Silver 均为 0。"]
    for name, lines in (('EXECUTION_REPORT.md',execute), ('COVERAGE_REPORT.md',cover), ('QUALITY_REPORT.md',quality)):
        atomic_bytes(output/name, ('\n'.join(lines)+'\n').encode())
    lines = [f"{sha256_file(path)}  {path.relative_to(output).as_posix()}"
             for path in sorted(output.rglob('*')) if path.is_file()]
    atomic_bytes(output/'SHA256SUMS', ('\n'.join(lines)+'\n').encode())
    return derived


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--evidence', type=Path, required=True)
    parser.add_argument('--original-audit', type=Path, required=True)
    parser.add_argument('--previous-audit', type=Path, required=True)
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--session-id', required=True)
    args = parser.parse_args(argv)
    result = export_sealed_capture(args.evidence, args.original_audit, args.previous_audit, args.output,
                                   session_id=args.session_id)
    print(f"Exported {result['file_count']:,} file records into {args.output}")


if __name__ == '__main__':
    main()
