"""Verify the immutable research binding used by the formal 001 runner."""
from datetime import datetime, timedelta, timezone
from hashlib import sha256
import hmac
import json
from pathlib import Path
import re

PROTOCOL = 'MM03-A-V1.0.0'
DECISION = 'ALETHEIA-MM03A-FORMAL-001'
CAPTURE = 'ALETHEIA-FORMAL-CAPTURE-001'
RETRY = CAPTURE+'-RETRY-01'
RETRY_LINK = {'supersedes_status':'PARTIAL_DATA_QUALITY_BLOCKED',
              'validation_eligibility':'PENDING_FINAL_AUDIT'}
PROTOCOL_FILE = 'MM03_A_PROTOCOL_V1.json'
PROTOCOL_SHA256 = '4556a078d0e0783ebb8ed838ad85cc4bc7c923fb77194ea590db61c3ce63b3ee'
RETROSPECTIVE = 'RETROSPECTIVE_AMENDMENT_NON_CONFIRMATORY'
BOUNDS = ('2026-11-24', '2026-12-08', '2026-12-22', '2027-01-19')
KEYS = ('train_start_utc', 'validation_start_utc', 'holdout_start_utc', 'holdout_end_utc')
SPLITS = ('Training', 'Validation', 'Holdout')
NETWORK_ROUTE = {'NETWORK_ROUTE_POLICY':'UNRESTRICTED', 'NETWORK_ROUTE_IDENTITY':'NOT_REQUIRED',
                 'NETWORK_ROUTE_AUDIT':'WAIVED_BY_USER'}
POLICY = {'capture_purpose':'RAW_MARKET_DATA_CAPTURE', 'preregistration_valid':False,
          'preregistration_status':RETROSPECTIVE, 'confirmatory_research_admission':'BLOCKED'}


def verify_windows(windows):
    dates = [datetime.fromisoformat(day).replace(tzinfo=timezone.utc) for day in BOUNDS]
    if set(windows) != set(SPLITS):
        raise ValueError('MM03_WINDOW_MISMATCH')
    for index, name in enumerate(SPLITS):
        item = windows[name]
        start, end = (datetime.fromisoformat(item[key]) for key in ('start_utc', 'end_utc_exclusive'))
        if ((start, end) != tuple(dates[index:index+2]) or start.utcoffset() != timedelta(0)
                or end.utcoffset() != timedelta(0) or item['calendar_days'] != (end-start).days):
            raise ValueError('MM03_WINDOW_MISMATCH')
    return dates


def load_binding(protocol_path, expected_digest, parent_path, *, revision, runner, runner_digest, raw_allowed):
    protocol_path = Path(protocol_path)
    try:
        if (protocol_path.name != PROTOCOL_FILE or not protocol_path.is_file()
                or protocol_path.is_symlink() or protocol_path.stat().st_size > 128*1024):
            raise ValueError('MM03_PROTOCOL_FILE_INVALID')
        raw = protocol_path.read_bytes()
    except OSError:
        raise ValueError('MM03_PROTOCOL_FILE_INVALID') from None
    actual = sha256(raw).hexdigest()
    if (not re.fullmatch(r'[0-9a-f]{64}',expected_digest) or not hmac.compare_digest(actual, expected_digest)
            or actual != PROTOCOL_SHA256):
        raise ValueError('MM03_PROTOCOL_SHA_MISMATCH')
    try:
        spec = json.loads(raw)
        if spec['version'] != PROTOCOL or spec['decision_id'] != DECISION:
            raise ValueError('MM03_IDENTITY_MISMATCH')
        dates = [datetime.fromisoformat(spec[key]) for key in KEYS]
        if dates != verify_windows(spec['windows']) or any(d.utcoffset() != timedelta(0) for d in dates):
            raise ValueError('MM03_WINDOW_MISMATCH')
        if (spec['preregistration_valid'] is not False or spec['registration_status'] != RETROSPECTIVE
                or spec['confirmatory_research_admission'] != 'BLOCKED'):
            raise ValueError('MM03_PREREGISTRATION_STATUS_MISMATCH')
        parent_raw = Path(parent_path).read_bytes()
        parent = json.loads(parent_raw)
        parent_digest = sha256(parent_raw).hexdigest()
        if (spec['parent_protocol']['file_sha256'] != parent_digest
                or spec['parent_protocol']['version'] != parent['version']
                or any(spec.get(k) != value for k, value in parent.items()
                       if k not in {'version', 'train_start_utc', 'validation_start_utc'})):
            raise ValueError('MM03_PARENT_PROTOCOL_MISMATCH')
    except (KeyError, TypeError, OSError, AttributeError, OverflowError, json.JSONDecodeError):
        raise ValueError('MM03_PROTOCOL_FIELDS_INVALID') from None
    if not raw_allowed:
        raise ValueError('MM03_RAW_CAPTURE_FORBIDDEN')
    runner_sha = sha256(Path(runner).read_bytes()).hexdigest()
    if (not re.fullmatch(r'[0-9a-f]{40}', revision) or not re.fullmatch(r'[0-9a-f]{64}',runner_digest)
            or not hmac.compare_digest(runner_sha, runner_digest)):
        raise ValueError('MM03_RUNNER_IDENTITY_MISMATCH')
    return POLICY | {'decision_id':DECISION, 'protocol_version':PROTOCOL, 'protocol_file':PROTOCOL_FILE,
        'protocol_sha256':actual, 'parent_protocol_version':parent['version'],
        'parent_protocol_sha256':parent_digest, 'windows':spec['windows'],
        'data_partition_rule':'MM03-A-V1.0.0 / parent UTC partition',
        'runner_git_sha':revision, 'runner_sha256':runner_sha}


def verify_capture_plan(plan, provenance, config):
    binding = provenance['protocol_binding']
    verify_windows(binding['windows'])
    resource = plan['resource']
    limits = config['limits']
    name = provenance.get('capture_name')
    if name == RETRY and (not plan.get('clock_guard') or
                          not re.fullmatch(r'[0-9a-f]{32}',provenance.get('supersedes_session_id','')) or
                          not re.fullmatch(r'[0-9a-f]{64}',provenance.get('superseded_manifest_sha256','')) or
                          plan['session_id']==provenance['supersedes_session_id'] or
                          any(provenance.get(key) != value for key,value in RETRY_LINK.items())):
        raise ValueError('MM03_RETRY_PLAN_MISMATCH')
    if (binding.get('protocol_sha256') != PROTOCOL_SHA256 or binding.get('decision_id') != DECISION or
            binding.get('protocol_version') != PROTOCOL or name not in {CAPTURE,RETRY} or
            any(binding.get(key) != value for key, value in POLICY.items()) or
            binding.get('runner_git_sha') != provenance['release_commit'] or
            binding.get('runner_sha256') != provenance['runner_sha256'] or
            provenance['capture_config'] != config or
            any(provenance.get(key) != value for key, value in NETWORK_ROUTE.items()) or
            plan['products'] != config['products'] or plan['channels'] != config['channels'] or
            plan['deadline_ms']-plan['start_ms'] != limits['seconds']*1000 or
            plan['segment_ms'] != config['segment_seconds']*1000 or
            plan['segments'] != limits['seconds']//config['segment_seconds'] or
            resource['max_frames'] != limits['frames'] or resource['max_files'] != limits['max_files'] or
            resource['storage_max_bytes'] != limits['bytes'] or resource['free_space_min_bytes'] != limits['free_bytes'] or
            resource['max_reader_batches'] != config['reader_max_batches']):
        raise ValueError('MM03_SESSION_PLAN_MISMATCH')
