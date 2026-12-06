from fastapi.testclient import TestClient
import pytest

from dorothy.api import create_app
from dorothy.storage import write_candles
from test_factors import candles

ORIGIN = 'http://127.0.0.1'
PASSWORD = 'terminal_test_fixture_password'


@pytest.fixture
def session_client(settings):
    settings.secrets['DOROTHY_TERMINAL_PASSWORD'] = PASSWORD
    return TestClient(create_app(settings),base_url=ORIGIN)


def sign_in(client):
    return client.post('/terminal/session',json={'password':PASSWORD},headers={'Origin':ORIGIN})


def test_terminal_requires_session_and_public_health_survives(session_client):
    response = session_client.get('/terminal',follow_redirects=False)
    assert response.status_code == 303 and response.headers['location'] == '/terminal/login'
    assert session_client.get('/data/coverage').status_code == 401
    assert session_client.get('/health').status_code == 200
    signed = sign_in(session_client)
    assert signed.status_code == 200
    assert 'HttpOnly' in signed.headers['set-cookie'] and 'SameSite=strict' in signed.headers['set-cookie']
    assert PASSWORD not in signed.text and PASSWORD not in signed.headers['set-cookie']
    view = session_client.get('/terminal')
    assert view.status_code == 200 and 'ALETHEIA TERMINAL' in view.text
    assert all('#'+name in view.text for name in ('bitcoin','gold','derivatives','macro','research','warehouse','system'))
    assert "frame-ancestors 'none'" in view.headers['content-security-policy']
    assert session_client.get('/data/coverage').status_code == 200
    assert session_client.get('/openapi.json').status_code == 401


def test_terminal_rejects_foreign_origins_and_untrusted_host(session_client):
    for origin in (None,'http://example.invalid','http://localhost'):
        headers = {'Origin':origin} if origin else {}
        assert session_client.post('/terminal/session',json={'password':PASSWORD},headers=headers).status_code == 403
    assert session_client.get('/terminal',headers={'Host':'example.invalid'}).status_code == 403
    assert sign_in(session_client).status_code == 200
    assert session_client.get('/data/coverage',headers={'Origin':'http://example.invalid'}).status_code == 401
    assert session_client.get('/data/coverage',headers={'Sec-Fetch-Site':'cross-site'}).status_code == 401
    assert session_client.post('/terminal/logout',headers={'Origin':'http://example.invalid'}).status_code == 403
    assert session_client.post('/terminal/logout',headers={'Origin':ORIGIN}).status_code == 200
    assert session_client.get('/data/coverage').status_code == 401


def test_failed_terminal_attempts_have_bounded_rate(session_client):
    for _ in range(5):
        assert session_client.post('/terminal/session',json={'password':'wrong'},headers={'Origin':ORIGIN}).status_code == 401
    assert sign_in(session_client).status_code == 429


def test_terminal_static_allowlist_and_no_browser_credentials(session_client):
    for file in ('terminal.js','login.js','terminal.css'):
        response = session_client.get('/terminal/static/'+file)
        assert response.status_code == 200 and response.headers['x-content-type-options'] == 'nosniff'
        assert PASSWORD not in response.text and 'localStorage' not in response.text
        assert 'innerHTML' not in response.text
    assert session_client.get('/terminal/static/index.html').status_code == 404
    assert session_client.get('/terminal/static/.env').status_code == 404


def test_terminal_real_api_shapes_and_empty_states(settings,candle,session_client):
    write_candles(settings,candles(candle,[0,1,2]))
    assert sign_in(session_client).status_code == 200
    rows = session_client.get('/market/ohlcv',params={'limit':2}).json()
    assert rows['meta']['has_more'] and len(rows['data']) == 2
    paged = session_client.get('/market/ohlcv',params={'limit':2,'offset':2}).json()
    assert not paged['meta']['has_more'] and len(paged['data']) == 1
    assert session_client.get('/data/gold').json()['meta']['collection'] == 'COLLECTION_BLOCKED'
    assert session_client.get('/data/futures/open-interest',params={'mode':'historical'}).json()['meta']['status'] == 'NO_DATA'
    assert len(session_client.get('/data/macro/series').json()['data']) == 6
    assert len(session_client.get('/research/factors').json()['data']) == 18
    assert session_client.get('/research/experiments').json()['meta']['status'] == 'NO_DATA'
    assert session_client.get('/data/warehouse').json()['data']['sqlite_readable']


def test_terminal_unconfigured_is_closed(settings):
    client = TestClient(create_app(settings),base_url=ORIGIN)
    assert sign_in(client).status_code == 503
    assert client.get('/terminal',follow_redirects=False).status_code == 303



def test_terminal_reads_frozen_factor_series(settings,candle,session_client):
    from dorothy.factors.config import load_config,selections
    from dorothy.factors.store import calculate

    write_candles(settings,candles(candle,list(range(30))))
    choice=selections(load_config(settings),'1h',['roc'])
    saved=calculate(settings,'1h',choice)
    assert sign_in(session_client).status_code == 200
    catalog=session_client.get('/research/factors?interval=1h').json()
    entry=catalog['snapshots'][0]
    assert entry['id'] == saved['id'] and entry['columns'] == [choice[0].column('value')]
    reply=session_client.get('/research/factor-series',params={
        'snapshot_id':saved['id'],'interval':'1h','column':entry['columns'][0],
        'start':'2024-01-01','end':'2024-01-03','limit':3,
    }).json()
    assert len(reply['data']) == 3 and reply['meta']['has_more']
