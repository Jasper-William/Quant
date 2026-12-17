"""Verify the immutable research binding used by the formal 001 runner.

MM03-A-V1.1.0 (owner refreeze ruling 2026-12-17,
ALETHEIA-MM03A-REFREEZE-2026-12-17) supersedes MM03-A-V1.0.0, whose
protocol file was never committed to either repository and could not be
uniquely reconstructed. The V1.1.0 protocol file is committed at
configs/MM03_A_PROTOCOL_V1_1.json and pinned by SHA-256 below.

Window dates are event-triggered, not fixed in the protocol file: the
Validation window starts at 00:00 UTC on the later of the qualification
acceptance date and the qualified-registration date recorded in the
ledger trigger record (registry/rulings/mm03a-v1.1.0-validation-trigger.json).
Formal capture is BLOCKED until that record exists and validates; an
explicit qualification rehearsal may run before the trigger with the
binding honestly reporting window_status=NOT_TRIGGERED.
"""
from datetime import datetime, timedelta, timezone
from hashlib import sha256
import hmac
import json
from pathlib import Path
import re

PROTOCOL = 'MM03-A-V1.1.0'
DECISION = 'ALETHEIA-MM03A-REFREEZE-2026-12-17'
CAPTURE = 'ALETHEIA-FORMAL-CAPTURE-001'
RETRY = CAPTURE+'-RETRY-01'
REHEARSAL = 'ALETHEIA-QUALIFICATION-REHEARSAL'
RETRY_LINK = {'supersedes_status':'PARTIAL_DATA_QUALITY_BLOCKED',
              'validation_eligibility':'PENDING_FINAL_AUDIT'}
PROTOCOL_FILE = 'MM03_A_PROTOCOL_V1_1.json'
PROTOCOL_SHA256 = '254de246f71d92e92d087457a83bc223642a25cc224596af4015506d81354a1c'
# Superseded V1.0.0 identity, retained as historical record only.
SUPERSEDED_PROTOCOL = 'MM03-A-V1.0.0'
SUPERSEDED_DECISION = 'ALETHEIA-MM03A-FORMAL-001'
SUPERSEDED_PROTOCOL_FILE = 'MM03_A_PROTOCOL_V1.json'
SUPERSEDED_PROTOCOL_SHA256 = '4556a078d0e0783ebb8ed838ad85cc4bc7c923fb77194ea590db61c3ce63b3ee'
REGISTRATION_STATUS = 'RETROSPECTIVE_TRAINING_PROSPECTIVE_VALIDATION_HOLDOUT'
SPLITS = ('Training', 'Validation', 'Holdout')
SPLIT_LENGTHS = (14, 14, 28)
TRIGGER_EVENT = 'QUALIFICATION_TRIAL_ACCEPTED_AND_DEVICE_REGISTERED_QUALIFIED'
TRIGGER_RECORD_PATH = 'registry/rulings/mm03a-v1.1.0-validation-trigger.json'
WINDOW_RULE = {
    'type': 'EVENT_TRIGGERED',
    'trigger_event': TRIGGER_EVENT,
    'trigger_record_path': TRIGGER_RECORD_PATH,
    'anchor': 'VALIDATION_START_UTC_MIDNIGHT',
    'anchor_rule': ('validation_start_utc is 00:00:00 UTC on the later of the '
                    'qualification acceptance date and the qualified registration '
                    'date recorded in the trigger record; no calendar window '
                    'dates are fixed in this protocol file'),
    'splits': [
        {'name': 'Training', 'offset_days': -14, 'calendar_days': 14,
         'temporal_status': 'RETROSPECTIVE'},
        {'name': 'Validation', 'offset_days': 0, 'calendar_days': 14,
         'temporal_status': 'PROSPECTIVE'},
        {'name': 'Holdout', 'offset_days': 14, 'calendar_days': 28,
         'temporal_status': 'PROSPECTIVE'},
    ],
}
# Parent-protocol keys the MM03-A protocol overrides instead of inheriting
# verbatim: its own version, and the four fixed calendar-date keys, which
# the event-triggered window rule replaces. Every other parent key (all
# research parameters) must match the parent file verbatim.
PARENT_EXCEPTIONS = {'version', 'train_start_utc', 'validation_start_utc',
                     'holdout_start_utc', 'holdout_end_utc'}
MM03_KEYS = {'version', 'decision_id', 'decision_date_utc', 'protocol_status',
             'supersedes', 'parent_protocol', 'window_rule',
             'preregistration_valid', 'registration_status',
             'confirmatory_research_admission'}
NETWORK_ROUTE = {'NETWORK_ROUTE_POLICY':'UNRESTRICTED', 'NETWORK_ROUTE_IDENTITY':'NOT_REQUIRED',
                 'NETWORK_ROUTE_AUDIT':'WAIVED_BY_USER'}
POLICY = {'capture_purpose':'RAW_MARKET_DATA_CAPTURE', 'preregistration_valid':False,
          'preregistration_status':REGISTRATION_STATUS, 'confirmatory_research_admission':'BLOCKED'}


def _parse_utc(value):
    moment = datetime.fromisoformat(value)
    if moment.tzinfo is None or moment.utcoffset() != timedelta(0):
        raise ValueError('MM03_TRIGGER_RECORD_INVALID')
    return moment.astimezone(timezone.utc)


def compute_windows(validation_start):
    """Contiguous Training/Validation/Holdout windows anchored at the trigger."""
    anchor = validation_start.replace(hour=0, minute=0, second=0, microsecond=0)
    windows = {}
    for split in WINDOW_RULE['splits']:
        start = anchor + timedelta(days=split['offset_days'])
        end = start + timedelta(days=split['calendar_days'])
        windows[split['name']] = {'start_utc': start.isoformat(),
                                  'end_utc_exclusive': end.isoformat(),
                                  'calendar_days': split['calendar_days']}
    return windows


def verify_windows(windows, validation_start=None):
    if not isinstance(windows, dict) or set(windows) != set(SPLITS):
        raise ValueError('MM03_WINDOW_MISMATCH')
    if validation_start is None:
        validation_start = _parse_utc(windows['Validation']['start_utc'])
    if windows != compute_windows(validation_start):
        raise ValueError('MM03_WINDOW_MISMATCH')
    anchor = validation_start.replace(hour=0, minute=0, second=0, microsecond=0)
    return [anchor + timedelta(days=offset) for offset in (-14, 0, 14, 42)]


def _read_json_record(path, code):
    try:
        if not path.is_file() or path.is_symlink() or path.stat().st_size > 128*1024:
            raise ValueError(code)
        return json.loads(path.read_bytes())
    except (OSError, json.JSONDecodeError):
        raise ValueError(code) from None


def load_trigger_record(path):
    """Validate the ledger trigger record; return (anchor, record).

    The record is the ledger evidence that the qualification trial was
    accepted and the device registered qualified. The device record next
    to the rulings ledger must agree: same device, qualification
    'qualified', qualified_at on the registered date. Anything missing or
    inconsistent fails closed.
    """
    path = Path(path)
    if not path.exists():
        raise ValueError('MM03_VALIDATION_NOT_TRIGGERED')
    record = _read_json_record(path, 'MM03_TRIGGER_RECORD_INVALID')
    try:
        if set(record) != {'decision_id', 'protocol_version', 'trigger_event',
                           'qualified_device', 'qualification_accepted_at_utc',
                           'device_registered_qualified_at_utc',
                           'validation_start_utc', 'ruling_reference',
                           'registered_by'}:
            raise ValueError('MM03_TRIGGER_RECORD_INVALID')
        if (record['decision_id'] != DECISION or record['protocol_version'] != PROTOCOL
                or record['trigger_event'] != TRIGGER_EVENT
                or record['ruling_reference'] != 'registry/rulings/2026-12-17-protocol-refreeze.md'
                or not isinstance(record['registered_by'], str) or not record['registered_by']):
            raise ValueError('MM03_TRIGGER_RECORD_INVALID')
        device = record['qualified_device']
        if not isinstance(device, str) or not re.fullmatch(r'[a-z0-9][a-z0-9-]*', device):
            raise ValueError('MM03_TRIGGER_RECORD_INVALID')
        accepted = _parse_utc(record['qualification_accepted_at_utc'])
        registered = _parse_utc(record['device_registered_qualified_at_utc'])
        anchor = _parse_utc(record['validation_start_utc'])
        expected = max(accepted, registered).replace(hour=0, minute=0, second=0, microsecond=0)
        if anchor != expected:
            raise ValueError('MM03_TRIGGER_RECORD_INVALID')
        device_record = _read_json_record(
            path.parent.parent/'devices'/f'{device}.json', 'MM03_TRIGGER_RECORD_INVALID')
        if (device_record.get('device_id') != device
                or device_record.get('qualification') != 'qualified'
                or _parse_utc(device_record['qualified_at']).date() != registered.date()):
            raise ValueError('MM03_TRIGGER_RECORD_INVALID')
    except (KeyError, TypeError, AttributeError, OverflowError):
        raise ValueError('MM03_TRIGGER_RECORD_INVALID') from None
    return anchor, record


def load_binding(protocol_path, expected_digest, parent_path, *, revision, runner,
                 runner_digest, raw_allowed, trigger_record=None, require_trigger=True):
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
        supersedes = spec['supersedes']
        if (supersedes['version'] != SUPERSEDED_PROTOCOL
                or supersedes['decision_id'] != SUPERSEDED_DECISION
                or supersedes['protocol_file'] != SUPERSEDED_PROTOCOL_FILE
                or supersedes['protocol_sha256'] != SUPERSEDED_PROTOCOL_SHA256
                or supersedes['status'] != 'SUPERSEDED'):
            raise ValueError('MM03_IDENTITY_MISMATCH')
        if spec['window_rule'] != WINDOW_RULE:
            raise ValueError('MM03_WINDOW_RULE_MISMATCH')
        if (spec['preregistration_valid'] is not False
                or spec['registration_status'] != REGISTRATION_STATUS
                or spec['confirmatory_research_admission'] != 'BLOCKED'):
            raise ValueError('MM03_PREREGISTRATION_STATUS_MISMATCH')
        parent_raw = Path(parent_path).read_bytes()
        parent = json.loads(parent_raw)
        parent_digest = sha256(parent_raw).hexdigest()
        inherited = {key: value for key, value in parent.items()
                     if key not in PARENT_EXCEPTIONS}
        if (spec['parent_protocol'] != {'version': parent['version'],
                                        'file': 'configs/v5.1/protocol.json',
                                        'file_sha256': parent_digest}
                or set(spec) != MM03_KEYS | set(inherited)
                or any(spec.get(key) != value for key, value in inherited.items())):
            raise ValueError('MM03_PARENT_PROTOCOL_MISMATCH')
    except (KeyError, TypeError, OSError, AttributeError, OverflowError, json.JSONDecodeError):
        raise ValueError('MM03_PROTOCOL_FIELDS_INVALID') from None
    if trigger_record is None:
        trigger_record = Path(__file__).resolve().parents[4]/TRIGGER_RECORD_PATH
    try:
        anchor, trigger = load_trigger_record(trigger_record)
    except ValueError as exc:
        if require_trigger or str(exc) != 'MM03_VALIDATION_NOT_TRIGGERED':
            raise
        anchor, trigger = None, None
    if not raw_allowed:
        raise ValueError('MM03_RAW_CAPTURE_FORBIDDEN')
    runner_sha = sha256(Path(runner).read_bytes()).hexdigest()
    if (not re.fullmatch(r'[0-9a-f]{40}', revision) or not re.fullmatch(r'[0-9a-f]{64}',runner_digest)
            or not hmac.compare_digest(runner_sha, runner_digest)):
        raise ValueError('MM03_RUNNER_IDENTITY_MISMATCH')
    return POLICY | {'decision_id':DECISION, 'protocol_version':PROTOCOL, 'protocol_file':PROTOCOL_FILE,
        'protocol_sha256':actual, 'parent_protocol_version':parent['version'],
        'parent_protocol_sha256':parent_digest,
        'windows':compute_windows(anchor) if anchor else None,
        'window_rule':WINDOW_RULE,
        'window_status':'TRIGGERED' if anchor else 'NOT_TRIGGERED',
        'validation_start_utc':anchor.isoformat() if anchor else None,
        'trigger_record':trigger,
        'data_partition_rule':'MM03-A-V1.1.0 / event-triggered UTC partition',
        'runner_git_sha':revision, 'runner_sha256':runner_sha}


def verify_capture_plan(plan, provenance, config):
    binding = provenance['protocol_binding']
    name = provenance.get('capture_name')
    if name == REHEARSAL:
        # Qualification rehearsal may precede the trigger; if a trigger
        # record already exists its windows must still be exact.
        if binding.get('windows') is not None:
            verify_windows(binding['windows'])
        elif binding.get('window_status') != 'NOT_TRIGGERED':
            raise ValueError('MM03_SESSION_PLAN_MISMATCH')
    else:
        # Formal capture (including retry) is blocked before the trigger.
        if binding.get('window_status') != 'TRIGGERED' or binding.get('windows') is None:
            raise ValueError('MM03_VALIDATION_NOT_TRIGGERED')
        verify_windows(binding['windows'])
    resource = plan['resource']
    limits = config['limits']
    if name == RETRY and (not plan.get('clock_guard') or
                          not re.fullmatch(r'[0-9a-f]{32}',provenance.get('supersedes_session_id','')) or
                          not re.fullmatch(r'[0-9a-f]{64}',provenance.get('superseded_manifest_sha256','')) or
                          plan['session_id']==provenance['supersedes_session_id'] or
                          any(provenance.get(key) != value for key,value in RETRY_LINK.items())):
        raise ValueError('MM03_RETRY_PLAN_MISMATCH')
    if (binding.get('protocol_sha256') != PROTOCOL_SHA256 or binding.get('decision_id') != DECISION or
            binding.get('protocol_version') != PROTOCOL or name not in {CAPTURE,RETRY,REHEARSAL} or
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
