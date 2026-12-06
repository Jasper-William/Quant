from types import SimpleNamespace
import ssl

import httpx
import pytest
from websockets.asyncio.client import connect as ws_client

from dorothy.quant.micro.network import Network, NetworkFailure, load_network, network_code
from dorothy.quant.micro.okx import PublicOKX
from dorothy.research.microstructure.feed import PUBLIC, connect

P = 'http://username:fixture_secret@localhost:9998'
WS = 'http://localhost:9999'


def test_priority_modes_route_and_redaction(tmp_path, monkeypatch):
    path = tmp_path/'okx.local.toml'
    path.write_text('schema = 1\n[network]\nproxy_mode="explicit"\nhttps_proxy="http://localhost:9997"')
    config = load_network(path=path, environ={'ALETHEIA_OKX_HTTPS_PROXY': P},
                          overrides={'websocket_proxy': WS})
    assert config.route('rest') == P and config.route('websocket') == WS
    assert config.diagnostic()['rest'] == {'host':'loopback','port':9998,'scheme':'http'}
    assert 'fixture_secret' not in repr(config) + str(config.diagnostic())
    assert load_network(path=path,environ={},overrides={'proxy_mode':'disabled'}).route('rest') is None
    monkeypatch.setattr('dorothy.quant.micro.network.getproxies',lambda:{'https':P})
    assert Network(proxy_mode='system').route('websocket') == P
    monkeypatch.setattr('dorothy.quant.micro.network.getproxies',lambda:{})
    with pytest.raises(NetworkFailure,match='PROXY_NOT_CONFIGURED'):
        Network(proxy_mode='system').route('rest')


@pytest.mark.parametrize('value', ['http://', 'file:///secret', 'http://test:10/path',
                                  'http://test:90999','http://test:70#frag'])
def test_invalid_url_is_safe(value):
    with pytest.raises(NetworkFailure,match='^PROXY_CONFIG_INVALID$'):
        Network(proxy_mode='explicit',https_proxy=value)
    with pytest.raises(NetworkFailure):
        Network(verify_tls=False)


def test_httpx_contract_and_failure_never_tries_direct(monkeypatch):
    seen = []
    real = httpx.Client
    def capture(**options):
        seen.append(options)
        def fail(_):
            raise httpx.ProxyError('details include '+P)
        return real(transport=httpx.MockTransport(fail))
    monkeypatch.setattr(httpx,'Client',capture)
    explicit = Network(proxy_mode='explicit',https_proxy=P,allow_direct_fallback=True)
    with pytest.raises(NetworkFailure, match='^PROXY_CONNECT_FAILED$'):
        PublicOKX(network=explicit).get('instrument','BTC-USDT')
    assert len(seen) == 1 and seen[0]['proxy'] == P and seen[0]['verify'] is True
    with pytest.raises(NetworkFailure):
        PublicOKX().get('instrument','BTC-USDT')
    assert seen[1]['proxy'] is None


@pytest.mark.parametrize('enabled',[True,False])
def test_websocket_public_library_proxy_ssl_and_reconnect(monkeypatch, enabled):
    seen=[]
    def init(self, url, **options):
        seen.append((url,options))
    monkeypatch.setattr(ws_client,'__init__',init)
    cfg = Network(proxy_mode='explicit',https_proxy=P,websocket_proxy=WS) if enabled else Network()
    connect(PUBLIC,network=cfg)
    connect(PUBLIC,network=cfg)
    assert all(url==PUBLIC and settings['proxy']==(WS if enabled else None)
               and settings['ssl'].verify_mode==ssl.CERT_REQUIRED for url,settings in seen)
    assert network_code(ssl.SSLCertVerificationError('private endpoint'))=='TLS_VERIFY_FAILED'
