"""Versioned, opt-in network options for the existing credential-free OKX clients."""
from dataclasses import dataclass, field
import os
from pathlib import Path
import socket
import ssl
import tomllib
from urllib.parse import urlsplit
from urllib.request import getproxies

SCHEMA = 1
DEFAULT_FILE = Path(__file__).resolve().parents[4] / 'config' / 'local' / 'okx.toml'
PRE = 'ALETHEIA_OKX_'


class NetworkFailure(ValueError):
    """Contains a stable code and no upstream messages or credential-bearing URLs."""


def proxy_url(value):
    if value is None:
        return None
    try:
        parsed = urlsplit(value)
        if (parsed.scheme not in {'http', 'https'} or not parsed.hostname
                or parsed.port is None or not 0 < parsed.port <= 65535
                or parsed.path not in ('', '/') or parsed.query or parsed.fragment
                or any(char.isspace() or ord(char) < 32 for char in value)):
            raise ValueError
        return value
    except (ValueError, TypeError, AttributeError):
        raise NetworkFailure('PROXY_CONFIG_INVALID') from None


@dataclass(frozen=True)
class Network:
    proxy_mode: str = 'disabled'
    http_proxy: str | None = field(default=None, repr=False)
    https_proxy: str | None = field(default=None, repr=False)
    websocket_proxy: str | None = field(default=None, repr=False)
    connect_timeout: float = 7
    read_timeout: float = 7
    write_timeout: float = 7
    pool_timeout: float = 7
    verify_tls: bool = True
    allow_direct_fallback: bool = False

    def __post_init__(self):
        if (self.proxy_mode not in {'disabled', 'explicit', 'system'} or self.verify_tls is not True
                or type(self.allow_direct_fallback) is not bool
                or any(type(value) not in {float, int} or not .1 <= value <= 30
                       for value in (self.connect_timeout, self.read_timeout, self.write_timeout, self.pool_timeout))):
            raise NetworkFailure('PROXY_CONFIG_INVALID')
        for value in (self.http_proxy, self.https_proxy, self.websocket_proxy):
            proxy_url(value)

    def route(self, service):
        if service not in {'rest', 'websocket'}:
            raise ValueError('unsupported network service')
        if self.proxy_mode == 'disabled':
            return None
        proxy = self.websocket_proxy if service == 'websocket' else None
        proxy = proxy or self.https_proxy or self.http_proxy
        if self.proxy_mode == 'system' and proxy is None:
            entries = getproxies()
            proxy = (entries.get('wss') if service == 'websocket' else None) or entries.get('https') or entries.get('http')
        if proxy is None and (self.proxy_mode == 'explicit' or not self.allow_direct_fallback):
            raise NetworkFailure('PROXY_NOT_CONFIGURED')
        return proxy_url(proxy)

    def diagnostic(self):
        values = {'schema': SCHEMA, 'mode': self.proxy_mode, 'verify_tls': True,
                  'allow_direct_fallback': self.allow_direct_fallback}
        for service in ('rest', 'websocket'):
            try:
                proxy = self.route(service)
                parsed = urlsplit(proxy) if proxy else None
                values[service] = ({'scheme': parsed.scheme, 'port': parsed.port,
                                    'host': 'loopback' if parsed.hostname in {'127.0.0.1', 'localhost', '::1'}
                                    else 'redacted'} if parsed else 'PROXY_NOT_CONFIGURED')
            except NetworkFailure as exc:
                values[service] = str(exc)
        return values


def load_network(*, path=None, environ=None, overrides=None):
    environ = os.environ if environ is None else environ
    default = path is None and not environ.get(PRE + 'CONFIG')
    path = Path(path or environ.get(PRE + 'CONFIG') or DEFAULT_FILE)
    fields = Network.__dataclass_fields__
    file_values = {}
    if path.exists():
        try:
            if path.is_symlink() or not path.is_file() or path.stat().st_size > 16384:
                raise ValueError
            content = tomllib.loads(path.read_text())
            if content.pop('schema', None) != SCHEMA or set(content) != {'network'}:
                raise ValueError
            file_values = content['network']
            if not isinstance(file_values, dict) or set(file_values) - fields.keys():
                raise ValueError
        except (ValueError, OSError, TypeError):
            raise NetworkFailure('PROXY_CONFIG_INVALID') from None
    elif not default:
        raise NetworkFailure('PROXY_CONFIG_INVALID')
    values = dict(file_values)
    try:
        for name in fields:
            if PRE + name.upper() not in environ:
                continue
            value = environ[PRE + name.upper()]
            if name.endswith('_timeout'):
                value = float(value)
            elif name in {'verify_tls', 'allow_direct_fallback'}:
                value = {'true': True, 'false': False}[value.lower()]
            values[name] = value
        values.update({k: v for k, v in (overrides or {}).items() if v is not None})
        return Network(**values)
    except (ValueError, KeyError, TypeError):
        raise NetworkFailure('PROXY_CONFIG_INVALID') from None


def network_code(error, *, proxied=False):
    if isinstance(error, NetworkFailure):
        return str(error)
    errors = []
    current = error
    while current and not any(current is item for item in errors):
        errors.append(current)
        current = current.__cause__ or current.__context__
    names = {type(item).__name__ for item in errors}
    if any(isinstance(item, ssl.SSLCertVerificationError) for item in errors):
        return 'TLS_VERIFY_FAILED'
    if any(isinstance(item, ssl.SSLError) for item in errors):
        return 'TLS_HANDSHAKE_FAILED'
    if any(isinstance(item, socket.gaierror) for item in errors):
        return 'DNS_FAILED'
    if any('Proxy' in name for name in names):
        return 'PROXY_CONNECT_FAILED'
    if names & {'InvalidStatus', 'InvalidHandshake', 'InvalidUpgrade', 'InvalidMessage', 'NegotiationError'}:
        return 'WS_HANDSHAKE_FAILED'
    if proxied and names & {'ConnectError', 'ConnectTimeout', 'ConnectionRefusedError', 'TimeoutError'}:
        return 'PROXY_CONNECT_FAILED'
    return 'OKX_ENDPOINT_UNREACHABLE'
