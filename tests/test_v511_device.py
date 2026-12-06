from argparse import Namespace

from dorothy.device import doctor, installed_wheels
from dorothy.research.microstructure.feed import CaptureSettings


def test_portable_device_diagnostic(tmp_path, monkeypatch):
    monkeypatch.setenv('ALETHEIA_OKX_PROXY_MODE','disabled')
    result=doctor(Namespace(root=tmp_path,network=False,network_config=None,proxy_mode=None))
    assert result['checks']['python']=='PASS'
    assert result['checks']['tls']=='PASS'
    assert result['checks']['paper']=='PASS'
    assert result['clock']['status']=='NOT_TESTED'
    assert result['websocket']['status']=='NOT_TESTED'
    assert result['device']['architecture'] in {'arm64','x86_64'}
    assert result['proxy']['details']['verify_tls'] is True
    wheels = installed_wheels()
    assert wheels.pop('polars-runtime-compat')['x86_64']
    assert all(all(archs.values()) for archs in wheels.values())


def test_machine_resource_controls_are_explicit():
    default=CaptureSettings()
    local=CaptureSettings(queue_size=256,batch_size=32)
    assert default.queue_size!=local.queue_size and default.batch_size!=local.batch_size
    assert default.watchdog_seconds==local.watchdog_seconds
