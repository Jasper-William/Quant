"""Auditable clock-calibration CLI logic (ALETHEIA-CAL-CLI-001).

Reuses the formal ``public_clock_calibration`` path verbatim; this module
only adds bounded whole-calibration retries, per-attempt diagnostics and
atomic evidence writing.  It never constructs a TRUSTED verdict itself:
the status/offset/uncertainty/calibration_id always come from the formal
calibration result, and the 500 ms guard is applied on top, never relaxed.
"""
import json
import math
import os
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path

from ...quant.micro.network import NetworkFailure
from .clock_health import ClockPolicy, ClockSource
from .feed import MarketREST
from .formal import public_clock_calibration

SOURCE = 'okx-public-time-median-lowest-rtt'
# NetworkFailure codes that describe a transient transport problem and may
# recover on a later whole-calibration attempt.  Configuration, TLS-verify
# and programming errors are deliberately absent: retrying them is noise.
RETRYABLE_CODES = frozenset({
    'PROXY_CONNECT_FAILED', 'OKX_ENDPOINT_UNREACHABLE', 'DNS_FAILED',
    'TLS_HANDSHAKE_FAILED', 'WS_HANDSHAKE_FAILED',
})
MAX_ATTEMPTS_LIMIT = 60
MAX_RETRY_INTERVAL = 60.0


def default_output(home=None, *, now=None):
    """Evidence path outside any repository, aligned with the runbook
    claim command: ``$HOME/aletheia-calibration-<UTC date>.json``."""
    moment = now or datetime.now(timezone.utc)
    return Path(home or Path.home()) / f"aletheia-calibration-{moment:%Y-%m-%d}.json"


def _valid_offset(value):
    return (isinstance(value, (int, float)) and not isinstance(value, bool)
            and math.isfinite(value))


def _fmt(value):
    return 'null' if value is None else f'{value:g}' if _valid_offset(value) else 'null'


def write_evidence(path, evidence):
    """Atomically write evidence JSON, refusing to overwrite.

    Serialises first (a serialisation failure leaves nothing behind),
    writes a temp file in the target directory, then hard-links it into
    place: link creation is atomic and fails if the target already
    exists, so an interrupted or racing run can never leave a partial
    file that looks like complete evidence, and existing evidence is
    never silently replaced.
    """
    payload = json.dumps(evidence, indent=2, ensure_ascii=False, allow_nan=False) + '\n'
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=path.name + '.', suffix='.tmp')
    try:
        with os.fdopen(fd, 'w', encoding='utf-8') as handle:
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        os.link(tmp, path)
    finally:
        try:
            os.unlink(tmp)
        except OSError:
            pass
    return path


def calibrate_clock(*, network, max_attempts=15, retry_interval=2.0, output=None,
                    rest=None, source_factory=ClockSource, sleep=time.sleep,
                    emit=print, now=None):
    """Run bounded whole-calibration attempts; return a result dict.

    ``ok`` is True only when the formal path returned TRUSTED with a
    valid offset within 500 ms *and* the evidence file was written.
    One attempt is one full ``public_clock_calibration`` call (5 time
    samples by default policy); see the report for the HTTP request
    budget that follows from the underlying client behaviour.
    """
    if type(max_attempts) is not int or not 1 <= max_attempts <= MAX_ATTEMPTS_LIMIT:
        raise ValueError(f'max-attempts must be an integer in 1..{MAX_ATTEMPTS_LIMIT}')
    if (not _valid_offset(retry_interval) or not 0 <= retry_interval <= MAX_RETRY_INTERVAL):
        raise ValueError(f'retry-interval must be in 0..{MAX_RETRY_INTERVAL:g} seconds')
    target = Path(output) if output is not None else default_output(now=now)
    if target.exists():
        return {'ok': False, 'error': 'EVIDENCE_EXISTS', 'output': str(target),
                'attempts': []}
    rest = rest if rest is not None else MarketREST(network=network)
    attempts = []
    for number in range(1, max_attempts + 1):
        record = {'attempt': number, 'status': None, 'offset_ms': None,
                  'uncertainty_ms': None, 'source': SOURCE, 'error': None}
        try:
            result = public_clock_calibration(
                rest, source_factory(), ClockPolicy(max_error_ms=500))
        except NetworkFailure as exc:
            record['status'] = 'UNAVAILABLE'
            record['error'] = str(exc)
            attempts.append(record)
            emit(f"[CLOCK] attempt={number}/{max_attempts} status=UNAVAILABLE "
                 f"offset_ms=null uncertainty_ms=null source={SOURCE} error={exc}")
            if str(exc) not in RETRYABLE_CODES:
                break
        except Exception as exc:  # programming/config error: never blind-retry
            record['status'] = 'UNAVAILABLE'
            record['error'] = type(exc).__name__
            attempts.append(record)
            emit(f"[CLOCK] attempt={number}/{max_attempts} status=UNAVAILABLE "
                 f"offset_ms=null uncertainty_ms=null source={SOURCE} "
                 f"error={type(exc).__name__}")
            break
        else:
            record.update(status=result.get('status'),
                          offset_ms=result.get('offset_ms'),
                          uncertainty_ms=result.get('uncertainty_ms'))
            attempts.append(record)
            emit(f"[CLOCK] attempt={number}/{max_attempts} status={record['status']} "
                 f"offset_ms={_fmt(record['offset_ms'])} "
                 f"uncertainty_ms={_fmt(record['uncertainty_ms'])} source={SOURCE}")
            if record['status'] == 'TRUSTED':
                if not _valid_offset(record['offset_ms']) or abs(record['offset_ms']) > 500:
                    return {'ok': False, 'error': 'OFFSET_GUARD_FAILED',
                            'status': record['status'], 'offset_ms': record['offset_ms'],
                            'attempts': attempts}
                if not _valid_offset(record['uncertainty_ms']) or record['uncertainty_ms'] < 0:
                    return {'ok': False, 'error': 'UNCERTAINTY_INVALID',
                            'status': record['status'], 'attempts': attempts}
                evidence = {
                    'status': result['status'],
                    'offset_ms': result['offset_ms'],
                    'uncertainty_ms': result['uncertainty_ms'],
                    'measured_at_utc': (now or datetime.now(timezone.utc)).strftime(
                        '%Y-%m-%dT%H:%M:%SZ'),
                    'source': SOURCE,
                    'calibration_id': result.get('calibration_id'),
                    'attempts': attempts,
                    'max_attempts': max_attempts,
                }
                try:
                    write_evidence(target, evidence)
                except FileExistsError:
                    if not target.exists():
                        return {'ok': False, 'error': 'EVIDENCE_WRITE_FAILED',
                                'detail': 'FileExistsError', 'output': str(target),
                                'attempts': attempts}
                    return {'ok': False, 'error': 'EVIDENCE_EXISTS',
                            'output': str(target), 'attempts': attempts}
                except (OSError, ValueError, TypeError) as exc:
                    return {'ok': False, 'error': 'EVIDENCE_WRITE_FAILED',
                            'detail': type(exc).__name__, 'output': str(target),
                            'attempts': attempts}
                return {'ok': True, 'status': 'TRUSTED',
                        'offset_ms': result['offset_ms'],
                        'uncertainty_ms': result['uncertainty_ms'],
                        'calibration_id': result.get('calibration_id'),
                        'output': str(target), 'attempts': attempts}
            if record['status'] != 'CLOCK_CALIBRATION_UNAVAILABLE':
                # A definitive verdict from the formal path (e.g. local
                # clock offset/step): retrying cannot change the local
                # clock, so stop instead of hammering the endpoint.
                break
        if number < max_attempts and retry_interval:
            sleep(retry_interval)
    last = attempts[-1] if attempts else {}
    return {'ok': False, 'error': last.get('error') or 'CALIBRATION_NOT_TRUSTED',
            'status': last.get('status'), 'offset_ms': last.get('offset_ms'),
            'uncertainty_ms': last.get('uncertainty_ms'), 'attempts': attempts}
