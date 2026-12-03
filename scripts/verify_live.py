"""Verify the running loopback API without displaying credentials."""
import httpx
import time
from dorothy.core import Settings
s = Settings()
with httpx.Client(base_url=f"http://127.0.0.1:{s.system['port']}", trust_env=False, timeout=10) as client:
    for attempt in range(20):
        try:
            if client.get('/health').status_code == 200: break
        except httpx.HTTPError: pass
        time.sleep(1)
    else: raise RuntimeError('API startup timeout')
    assert client.get('/market/latest').status_code == 401
    headers = {'Authorization': 'Bearer ' + s.secret('DOROTHY_API_TOKEN')}
    for endpoint in ('/system/status', '/data/coverage', '/data/quality', '/market/latest', '/jobs/history'):
        response = client.get(endpoint, headers=headers)
        response.raise_for_status()
        print(endpoint, response.status_code)
    data = client.get('/system/status', headers=headers).json()['data']
    assert data['api_service'] == 'RUNNING'
    assert data['scheduler_heartbeat']
    print('api_service=RUNNING; scheduler_heartbeat=PRESENT')
