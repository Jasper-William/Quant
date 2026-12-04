from datetime import datetime, timedelta
import json
from zoneinfo import ZoneInfo

from fastapi.testclient import TestClient
import polars as pl
import pytest

from dorothy.api import create_app
from dorothy.core import UTC
from dorothy.gold.calendar import Calendar, utc_timestamp
from dorothy.gold.cli import audit_gold
from dorothy.gold.importer import import_history
from dorothy.storage import query

PROFILE = """
provider = "synthetic"
instrument = "XAU/USD"
market_type = "spot_quote"
price_unit = "USD/troy_ounce"
price_scale = 0.01
timezone = "America/New_York"
interval = "1h"
quote_type = "bid"
volume_type = "tick"
[columns]
time = "time"
open = "o"
high = "h"
low = "l"
close = "c"
volume = "v"
[license]
lawful_source = true
local_storage = true
private_research = true
local_display = true
acquisition = "isolated test"
evidence = "synthetic fixture"
"""
DATA = dict(time='2024-01-03T12:00:00',o=200000,h=200500,l=199500,c=200100,v=None)


def file_spec(settings, suffix='csv', data=None, profile=PROFILE):
    target = settings.home / ('synthetic.'+suffix)
    rows = data or [DATA]
    if suffix == 'csv':
        pl.DataFrame(rows).write_csv(target)
    elif suffix == 'json':
        target.write_text(json.dumps(rows))
    else:
        pl.DataFrame(rows).write_parquet(target)
    spec = settings.home/'profile.toml'
    spec.write_text(profile)
    return target, spec


@pytest.mark.parametrize('suffix',['csv','json','parquet'])
def test_import_formats_units_utc_raw_and_idempotence(settings,suffix):
    path,spec = file_spec(settings,suffix)
    result = import_history(settings,path,spec)
    assert result['rows'] == 1 and result['calendar'] == 'UNKNOWN'
    assert import_history(settings,path,spec)['status'] == 'UNCHANGED'
    value, = query(settings,result['instrument'],'1h',quote_type='bid')
    assert value['open_time_utc'] == datetime(2024,1,3,17,tzinfo=UTC)
    assert value['close'] == 2001 and value['volume'] is None
    assert value['available_at_utc'] > value['close_time_utc']
    assert value['raw_reference'] == result['raw_reference']
    assert audit_gold(settings)['status'] == 'WARNING'


@pytest.mark.parametrize(('profile','pattern'),[
    (PROFILE.replace('local_storage = true','local_storage = false'),'许可'),
    (PROFILE.replace('price_scale = 0.01','price_scale = 0'),'缩放'),
    (PROFILE.replace('instrument = "XAU/USD"','instrument = "GC"'),'现货'),
    (PROFILE.replace('quote_type = "bid"','quote_type = "mid"'),'派生'),
])
def test_import_invalid_metadata_leaves_no_raw_files(settings,profile,pattern):
    path,spec = file_spec(settings,profile=profile)
    with pytest.raises(ValueError,match=pattern):
        import_history(settings,path,spec)
    assert not list(settings.storage.glob('bronze/**/*.raw'))


def test_calendar_weekend_holidays_and_dst(settings):
    calendar = Calendar('America/New_York', {'week':{'mon':['08:00-16:00'],'tue':['08:00-16:00']},
                                            'overrides':{'2024-01-01':[]},'evidence':'fixture'})
    monday = datetime(2024,1,1,16,tzinfo=UTC)
    assert calendar.classify(monday,monday+timedelta(hours=1)) == 'CLOSED'
    tuesday = monday+timedelta(days=1)
    assert calendar.classify(tuesday,tuesday+timedelta(hours=1)) == 'OPEN'
    for stamp in ('2024-03-10T02:30:00','2024-11-03T01:30:00'):
        with pytest.raises(ValueError,match='偏移'):
            utc_timestamp(stamp,ZoneInfo('America/New_York'))
    assert utc_timestamp('2024-11-03T01:30:00-04:00',calendar.zone).hour == 5


def test_bid_ask_revisions_and_display_gate(settings):
    path,spec = file_spec(settings)
    bid = import_history(settings,path,spec)
    path,spec = file_spec(settings,data=[DATA | {'c':200200}],profile=PROFILE.replace('quote_type = "bid"','quote_type = "ask"'))
    ask = import_history(settings,path,spec)
    assert bid['instrument'] == ask['instrument']
    assert query(settings,bid['instrument'],quote_type='bid')[0]['close'] == 2001
    assert query(settings,bid['instrument'],quote_type='ask')[0]['close'] == 2002
    assert len(list((settings.storage/'silver'/'gold_manual_versions').glob('*.parquet'))) == 1

    path,spec = file_spec(settings,profile=PROFILE.replace('local_display = true','local_display = false').replace(
        'provider = "synthetic"','provider = "research_only"'))
    hidden = import_history(settings,path,spec)
    headers={'Authorization':'Bearer '+settings.secret('DOROTHY_API_TOKEN')}
    client=TestClient(create_app(settings))
    assert client.get('/data/gold',headers=headers,params={'instrument':bid['instrument']}).json()['data']
    assert client.get('/data/gold',headers=headers,params={'instrument':hidden['instrument']}).status_code == 403


def test_conflicting_duplicate_and_failed_publish_can_resume(settings,monkeypatch):
    path,spec = file_spec(settings,data=[DATA, DATA | {'c':200200}])
    with pytest.raises(ValueError,match='重复'):
        import_history(settings,path,spec)
    assert not list(settings.storage.glob('bronze/**/*.raw'))
    path,spec = file_spec(settings)
    from dorothy.gold import importer
    with monkeypatch.context() as patch:
        patch.setattr(importer,'write_candles',lambda *_: (_ for _ in ()).throw(OSError('fixture failure')))
        with pytest.raises(OSError):
            import_history(settings,path,spec)
    assert import_history(settings,path,spec)['status'] == 'STORED'
