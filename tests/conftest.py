from pathlib import Path
import shutil
import pytest
from dorothy.core import Settings

@pytest.fixture
def settings(tmp_path):
    shutil.copytree(Path(__file__).parents[1]/'config',tmp_path/'config')
    s=Settings(tmp_path); s.init(); return s

@pytest.fixture
def candle():
    from datetime import datetime
    from dorothy.core import UTC
    from dorothy.collectors import base
    r=base('binance','1h',datetime(2024,1,1,tzinfo=UTC),'fixture_only_not_real_data')
    r.update(open=100.,high=110.,low=90.,close=105.,volume=2.)
    return r
