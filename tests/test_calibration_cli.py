"""ALETHEIA-CAL-CLI-001: calibrate-clock CLI + REST time fallback.

All network behaviour is fault-injected with MockTransport; nothing here
touches the real OKX service, a proxy, or a device clock verdict beyond
the formal calibration result doubles fed to the CLI layer.
"""
import json
import ssl

import httpx
import pytest

from dorothy.quant.micro.network import Network, NetworkFailure
from dorothy.research.microstructure import calibration
from dorothy.research.microstructure.calibration import (
    calibrate_clock, default_output, write_evidence)
from dorothy.research.microstructure.feed import MarketREST

P = 'http://username:fixture_secret@localhost:9998'
TIME_BODY = {'code': '0', 'data': [{'ts': '1767225600000'}]}


def result(status='TRUSTED', offset=0.0, uncertainty=20.0):
    return {'status': status, 'offset_ms': offset,
            'uncertainty_ms': uncertainty, 'calibration_id': 'cal-1'}


def run_cli(monkeypatch, tmp_path, outcomes, **kwargs):
    calls = []

    def fake(rest, source, policy):
        calls.append(1)
        item = outcomes[min(len(calls) - 1, len(outcomes) - 1)]
        if isinstance(item, Exception):
            raise item
        return item

    monkeypatch.setattr(calibration, 'public_clock_calibration', fake)
    lines = []
    kwargs.setdefault('output', tmp_path / 'evidence.json')
    kwargs.setdefault('retry_interval', 0)
    kwargs.setdefault('sleep', lambda _: None)
    kwargs.setdefault('emit', lines.append)
    outcome = calibrate_clock(network=None, rest=object(),
                              source_factory=object, **kwargs)
    return outcome, calls, lines


@pytest.mark.parametrize('offset', [0, 500, -500])
def test_trusted_within_guard_writes_evidence(monkeypatch, tmp_path, offset):
    outcome, calls, lines = run_cli(monkeypatch, tmp_path, [result(offset=offset)])
    assert outcome['ok'] is True and len(calls) == 1
    evidence = json.loads((tmp_path / 'evidence.json').read_text())
    assert evidence['status'] == 'TRUSTED' and evidence['offset_ms'] == offset
    assert evidence['uncertainty_ms'] == 20.0
    assert evidence['source'] == calibration.SOURCE
    assert evidence['calibration_id'] == 'cal-1'
    assert evidence['measured_at_utc'].endswith('Z')
    assert evidence['attempts'][0]['attempt'] == 1
    assert 'attempt=1/15 status=TRUSTED' in lines[0]
    assert 'fixture_secret' not in lines[0]


@pytest.mark.parametrize('offset', [500.1, -501, None, float('nan'), 'x'])
def test_trusted_outside_guard_or_bad_offset_fails(monkeypatch, tmp_path, offset):
    outcome, calls, _ = run_cli(monkeypatch, tmp_path, [result(offset=offset)])
    assert outcome['ok'] is False and len(calls) == 1
    assert not (tmp_path / 'evidence.json').exists()


def test_non_trusted_definitive_verdict_not_retried(monkeypatch, tmp_path):
    outcome, calls, _ = run_cli(
        monkeypatch, tmp_path, [result(status='LOCAL_CLOCK_OFFSET', offset=900)])
    assert outcome['ok'] is False and len(calls) == 1


def test_unavailable_retries_then_success(monkeypatch, tmp_path):
    outcomes = [result(status='CLOCK_CALIBRATION_UNAVAILABLE', offset=None,
                       uncertainty=None), result(offset=10)]
    outcome, calls, lines = run_cli(monkeypatch, tmp_path, outcomes, max_attempts=3)
    assert outcome['ok'] is True and len(calls) == 2 and len(lines) == 2
    assert 'offset_ms=null' in lines[0]


def test_all_attempts_fail_bounded(monkeypatch, tmp_path):
    outcomes = [result(status='CLOCK_CALIBRATION_UNAVAILABLE', offset=None,
                       uncertainty=None)]
    outcome, calls, _ = run_cli(monkeypatch, tmp_path, outcomes, max_attempts=3)
    assert outcome['ok'] is False and len(calls) == 3
    assert not (tmp_path / 'evidence.json').exists()


def test_retryable_network_failure_retries_nonretryable_stops(monkeypatch, tmp_path):
    outcome, calls, _ = run_cli(
        monkeypatch, tmp_path,
        [NetworkFailure('PROXY_CONNECT_FAILED'), result()], max_attempts=3)
    assert outcome['ok'] is True and len(calls) == 2
    outcome, calls, _ = run_cli(
        monkeypatch, tmp_path / 'b',
        [NetworkFailure('PROXY_CONFIG_INVALID')], max_attempts=3)
    assert outcome['ok'] is False and len(calls) == 1


def test_existing_evidence_refused_before_calibration(monkeypatch, tmp_path):
    target = tmp_path / 'evidence.json'
    target.write_text('{"old": true}')
    outcome, calls, _ = run_cli(monkeypatch, tmp_path, [result()])
    assert outcome['ok'] is False and outcome['error'] == 'EVIDENCE_EXISTS'
    assert calls == [] and target.read_text() == '{"old": true}'


def test_output_directory_created_and_default_path_outside_repo(tmp_path):
    target = tmp_path / 'nested' / 'dir' / 'evidence.json'
    write_evidence(target, {'status': 'TRUSTED'})
    assert json.loads(target.read_text()) == {'status': 'TRUSTED'}
    default = default_output(home=tmp_path)
    assert default.parent == tmp_path
    assert default.name.startswith('aletheia-calibration-')
    assert default.suffix == '.json'


def test_write_failure_and_serialisation_failure_leave_no_evidence(monkeypatch, tmp_path):
    blocker = tmp_path / 'blocker'
    blocker.write_text('x')
    outcome, _, _ = run_cli(monkeypatch, tmp_path, [result()],
                            output=blocker / 'evidence.json')
    assert outcome['ok'] is False and outcome['error'] == 'EVIDENCE_WRITE_FAILED'
    bad = result()
    bad['calibration_id'] = object()
    outcome, _, _ = run_cli(monkeypatch, tmp_path, [bad],
                            output=tmp_path / 'other.json')
    assert outcome['ok'] is False and outcome['error'] == 'EVIDENCE_WRITE_FAILED'
    assert not (tmp_path / 'other.json').exists()
    assert not list(tmp_path.glob('*.tmp'))


def test_invalid_parameters_rejected(tmp_path):
    for kwargs in ({'max_attempts': 0}, {'max_attempts': 61},
                   {'retry_interval': -1}, {'retry_interval': 61}):
        with pytest.raises(ValueError):
            calibrate_clock(network=None, output=tmp_path / 'e.json', **kwargs)


def test_parser_defaults_and_help(capsys):
    from dorothy.cli import parser
    args = parser().parse_args(
        ['research', 'microstructure', '--proxy-mode', 'system', 'calibrate-clock'])
    assert args.micro_action == 'calibrate-clock'
    assert args.max_attempts == 15 and args.retry_interval == 2.0
    assert args.timeout is None and args.output is None
    with pytest.raises(SystemExit) as exc:
        parser().parse_args(
            ['research', 'microstructure', 'calibrate-clock', '--help'])
    assert exc.value.code == 0
    assert '--max-attempts' in capsys.readouterr().out


def capture_clients(monkeypatch, handler_for_proxy):
    """Replace httpx.Client, recording options; handler chosen by proxy."""
    seen = []
    real = httpx.Client

    def capture(**options):
        seen.append(options)
        return real(transport=httpx.MockTransport(handler_for_proxy(options)),
                    trust_env=False)

    monkeypatch.setattr(httpx, 'Client', capture)
    return seen


def ok_handler(_request):
    return httpx.Response(200, json=TIME_BODY)


def test_proxy_transport_failure_falls_back_direct_isolated(monkeypatch):
    def handler_for(options):
        if options['proxy']:
            def fail(_request):
                raise httpx.ProxyError('details include ' + P)
            return fail
        return ok_handler

    seen = capture_clients(monkeypatch, handler_for)
    network = Network(proxy_mode='explicit', https_proxy=P, allow_direct_fallback=True)
    rest = MarketREST(network=network, wait=lambda _: None)
    with rest:
        observed = rest.get('time', 'BTC-USDT')
        assert observed.rows[0]['ts'] == TIME_BODY['data'][0]['ts']
        # Sticky: the next time request goes direct first.
        rest.get('time', 'BTC-USDT')
    assert [options['proxy'] for options in seen] == [P, None, None]
    assert all(options['trust_env'] is False for options in seen)
    assert all(options['verify'] is True for options in seen)


def test_proxy_and_direct_both_fail_reports_direct_code(monkeypatch):
    def handler_for(_options):
        def fail(_request):
            raise httpx.ConnectError('unreachable')
        return fail

    seen = capture_clients(monkeypatch, handler_for)
    network = Network(proxy_mode='explicit', https_proxy=P, allow_direct_fallback=True)
    with pytest.raises(NetworkFailure, match='^OKX_ENDPOINT_UNREACHABLE$'):
        MarketREST(network=network, wait=lambda _: None).get('time', 'BTC-USDT')
    assert [options['proxy'] for options in seen] == [P, None]


def test_gateway_status_falls_back_but_rate_limit_does_not(monkeypatch):
    counts = {'proxy': 0, 'direct': 0}

    def handler_for(options):
        key = 'proxy' if options['proxy'] else 'direct'

        def handler(_request):
            counts[key] += 1
            if key == 'proxy':
                return httpx.Response(502, headers={'Retry-After': '0'})
            return httpx.Response(200, json=TIME_BODY)
        return handler

    capture_clients(monkeypatch, handler_for)
    network = Network(proxy_mode='explicit', https_proxy=P, allow_direct_fallback=True)
    MarketREST(network=network, wait=lambda _: None).get('time', 'BTC-USDT')
    # Internal 502 retry once on proxy, then one direct fallback.
    assert counts == {'proxy': 2, 'direct': 1}


def test_no_fallback_for_other_kinds_tls_or_opt_out(monkeypatch):
    def handler_for(options):
        def fail(_request):
            raise httpx.ProxyError('nope')
        return fail

    seen = capture_clients(monkeypatch, handler_for)
    network = Network(proxy_mode='explicit', https_proxy=P, allow_direct_fallback=True)
    with pytest.raises(NetworkFailure, match='^PROXY_CONNECT_FAILED$'):
        MarketREST(network=network, wait=lambda _: None).get('instrument', 'BTC-USDT')
    assert len(seen) == 1

    seen.clear()
    opted_out = Network(proxy_mode='explicit', https_proxy=P,
                        allow_direct_fallback=False)
    with pytest.raises(NetworkFailure, match='^PROXY_CONNECT_FAILED$'):
        MarketREST(network=opted_out, wait=lambda _: None).get('time', 'BTC-USDT')
    assert len(seen) == 1


def test_tls_failure_never_falls_back(monkeypatch):
    def handler_for(_options):
        def fail(_request):
            error = httpx.ConnectError('tls')
            error.__cause__ = ssl.SSLCertVerificationError('bad cert')
            raise error
        return fail

    seen = capture_clients(monkeypatch, handler_for)
    network = Network(proxy_mode='explicit', https_proxy=P, allow_direct_fallback=True)
    with pytest.raises(NetworkFailure, match='^TLS_VERIFY_FAILED$'):
        MarketREST(network=network, wait=lambda _: None).get('time', 'BTC-USDT')
    assert len(seen) == 1


def test_bad_response_rejected_without_fallback(monkeypatch):
    def handler_for(_options):
        return lambda _request: httpx.Response(200, json={'code': '1', 'data': []})

    seen = capture_clients(monkeypatch, handler_for)
    network = Network(proxy_mode='explicit', https_proxy=P, allow_direct_fallback=True)
    with pytest.raises(ValueError, match='unavailable'):
        MarketREST(network=network, wait=lambda _: None).get('time', 'BTC-USDT')
    assert len(seen) == 1
