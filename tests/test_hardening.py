from datetime import datetime, timedelta
import json
import sys

import numpy as np
import pytest

from dorothy.cli import main
from dorothy.core import Settings, UTC
from dorothy.factors.config import selections, load_config
from dorothy.factors.research import evaluate, preregister
from dorothy.factors.store import calculate
from dorothy.macro import POLICIES, as_of_rows, merge_vintages, with_availability
from dorothy.storage import gold_example, query, write_candles
from test_factors import candles


def test_settings_namespace_and_duplicate_error(settings):
    assert settings.config_by_file['system']['system'] is settings.config['system']
    assert settings.config_by_file['data_sources']['fred'] is settings.config['fred']
    path = settings.home / 'config/scheduler.toml'
    with path.open('a') as f:
        f.write('\n[storage]\nroot="attempted-override"\n')
    with pytest.raises(ValueError, match=r'\[storage\].*storage.toml.*scheduler.toml'):
        Settings(settings.home, load_secrets=False)


def test_settings_protects_missing_required_namespace(settings):
    (settings.home / 'config/system.toml').write_text('[unrelated]\nhost="localhost"\n')
    with pytest.raises(ValueError, match=r'system.toml 缺少 \[system\]'):
        Settings(settings.home, load_secrets=False)


def test_latest_window_and_gold_do_not_join_gaps(settings, candle):
    settings.system['max_query_rows'] = 3
    rows = candles(candle, [0, 1, 24, 72, 73], [10., 11., 15., 30., 33.])
    write_candles(settings, rows)
    assert [x['close'] for x in query(settings, limit=3)] == [10, 11, 15]
    assert [x['close'] for x in query(settings, latest=True, limit=3)] == [33, 30, 15]
    assert [x['close'] for x in query(settings, latest=True, limit=2, offset=1)] == [30, 15]
    result = gold_example(settings)
    assert result['bars'] == 3 and result['observations'] == 1
    assert result['log_return_std'] == np.std([np.log(33 / 30)])
    assert json.loads((settings.storage / 'gold/volatility.json').read_text()) == result


def test_oldest_uses_start_when_partition_search_is_bounded(settings, candle):
    settings.system['max_query_days'] = 1
    write_candles(settings, candles(candle, [0, 24, 48, 72]))
    first, = query(settings, start='2024-01-01', limit=1)
    latest, = query(settings, latest=True, limit=1)
    assert first['open_time_utc'].day == 1 and latest['open_time_utc'].day == 4
    with pytest.raises(ValueError, match='日期'):
        query(settings, start='2024-01-01', end='2024-01-03', limit=1)


def vintage(series='CPIAUCSL', obs='2024-01-01', start='2024-02-13',
            end='9999-12-31', value=100., **facts):
    return dict(series_id=series, observation_date=obs, realtime_start=start,
                realtime_end=end, value=value, **facts)


@pytest.mark.parametrize('series', POLICIES)
def test_macro_series_specific_rule_excludes_estimates_by_default(series):
    record = vintage(series)
    model = with_availability(record)
    assert model['release_time_utc'] is None and model['release_date'] is None
    cutoff = datetime.fromisoformat(model['estimated_available_at_utc'])
    assert not as_of_rows([record], cutoff)
    assert not as_of_rows([record], cutoff - timedelta(microseconds=1), allow_daily_estimates=True)
    assert as_of_rows([record], cutoff, allow_daily_estimates=True)[0]['point_in_time_precision'] == POLICIES[series][2]


def test_macro_revision_has_no_lookahead_and_missing_is_not_filled():
    upcoming = vintage(start='2024-03-13', value=None)
    original = vintage(end='2024-03-12')
    before = datetime(2024, 3, 12, 21, tzinfo=UTC)
    assert as_of_rows([original, upcoming], before, allow_daily_estimates=True)[0]['value'] == 100
    gap = datetime(2024, 3, 13, 8, tzinfo=UTC)
    assert not as_of_rows([original, upcoming], gap, allow_daily_estimates=True)
    after = datetime(2024, 3, 14, 4, tzinfo=UTC)
    assert as_of_rows([upcoming, original], after, allow_daily_estimates=True)[0]['value'] is None


def test_macro_confirmed_release_is_still_gated_by_vintage_and_daylight_time():
    record = vintage(start='2024-03-13', release_date='2024-03-12',
                     release_time_utc='2024-03-12T12:30:00+00:00',
                     release_evidence='fixture actual release for this vintage')
    release = datetime(2024, 3, 12, 12, 30, tzinfo=UTC)
    usable = datetime(2024, 3, 14, 4, 0, tzinfo=UTC)
    assert not as_of_rows([record], release)
    result, = as_of_rows([record], usable)
    assert datetime.fromisoformat(result['release_time_utc']) == release
    assert datetime.fromisoformat(result['confirmed_available_at_utc']) == usable
    with pytest.raises(ValueError, match='证据'):
        with_availability(record | {'release_evidence': None})


def test_preregistration_is_required_immutable_and_version_compatible(settings, candle):
    write_candles(settings, candles(candle, range(250)))
    config = load_config(settings)
    ident = calculate(settings, '1h', selections(config, '1h', ['roc']))['id']
    with pytest.raises(ValueError, match='preregister'):
        evaluate(settings, config, '1h', ident)
    original = preregister(settings, config, '1h', 'Fixed hypothesis A', ident)
    assert preregister(settings, config, '1h', 'Fixed hypothesis A', ident) == original
    with pytest.raises(ValueError, match='锁定'):
        preregister(settings, config, '1h', 'Different hypothesis B', ident)
    payload = evaluate(settings, config, '1h', ident)
    assert payload['preregistration'] == original
    assert payload['evaluation_scope'] == 'single_asset_time_series'
    assert set(payload['extensions']) == {'portfolio_nav', 'turnover', 'cost_model', 'backtest_results'}
    with pytest.raises(ValueError, match='事后'):
        preregister(settings, config, '1h', 'Fixed hypothesis A', ident)


def test_macro_early_vintage_is_preserved_but_held_out():
    row = vintage('VIXCLS', obs='2024-03-04', start='2024-03-01')
    assert with_availability(row)['vintage_precedes_observation']
    assert not as_of_rows([row], datetime(2024, 4, 1, tzinfo=UTC), allow_daily_estimates=True)



def test_fred_refresh_updates_validity_and_retains_matching_release():
    prior = vintage(end='9999-12-31', release_date='2024-02-13',
                    release_time_utc='2024-02-13T13:30:00+00:00',
                    release_evidence='fixture publish evidence', ingested_at='2024-03-01')
    fresh = vintage(end='2024-04-01', ingested_at='2024-04-20')
    merged, = merge_vintages([fresh, prior]).values()
    assert merged['realtime_end'] == '2024-04-01' and merged['release_evidence']
    changed, = merge_vintages([prior, fresh | {'value': 101}]).values()
    assert not changed.get('release_evidence')



def test_cli_reports_duplicate_config_without_traceback(settings, monkeypatch, capsys):
    with (settings.home / 'config/scheduler.toml').open('a') as f:
        f.write('\n[storage]\nroot="bad"\n')
    monkeypatch.setenv('DOROTHY_HOME', str(settings.home))
    monkeypatch.setattr(sys, 'argv', ['dorothy', 'data', 'coverage'])
    with pytest.raises(SystemExit, match='1'):
        main()
    detail = json.loads(capsys.readouterr().err)
    assert not detail['ok'] and 'storage.toml' in detail['error'] and 'scheduler.toml' in detail['error']
