from pathlib import Path
import shutil
import pytest
from dorothy.core import Settings

@pytest.fixture
def settings(tmp_path, monkeypatch):
    for key in ("DOROTHY_STORAGE", "DOROTHY_BACKUPS", "FRED_API_KEY", "DOROTHY_API_TOKEN", "HTTPS_PROXY"):
        monkeypatch.delenv(key, raising=False)
    shutil.copytree(Path(__file__).parents[1]/'config',tmp_path/'config')
    s=Settings(tmp_path, load_secrets=False); s.init(); return s

@pytest.fixture
def candle():
    from datetime import datetime
    from dorothy.core import UTC
    from dorothy.collectors import base
    r=base('binance','1h',datetime(2024,1,1,tzinfo=UTC),'fixture_only_not_real_data')
    r.update(open=100.,high=110.,low=90.,close=105.,volume=2.)
    return r
