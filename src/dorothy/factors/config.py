from datetime import date
import tomllib

INTERVALS = ('1d', '1h')
ENGINE_VERSION = '1.0.0'
INSTRUMENT = 'BINANCE:SPOT:BTCUSDT'
SOURCE = 'binance'


def load_config(settings, path=None):
    with settings.path(path or 'config/factors.toml').open('rb') as f:
        return tomllib.load(f)


def selections(config, interval, names=None, study=False, registry=None):
    from .registry import default_registry, instance

    registry = registry or default_registry()
    if study:
        if names:
            raise ValueError('动量实验使用固定因子组合')
        windows = config['momentum_study'][f'windows_{interval}']
        if not isinstance(windows, list) or not windows or any(type(w) is not int for w in windows) or len(set(windows)) != len(windows):
            raise ValueError('动量实验窗口必须为互异整数')
        return [instance(registry, f'roc_{n}', 'roc', {'window': n}) for n in sorted(windows)]
    configured = {ident: {'id': ident} for ident in registry.factors} | config.get('factors', {})
    chosen = list(configured) if names is None else names
    if not chosen or len(set(chosen)) != len(chosen) or set(chosen) - configured.keys():
        raise ValueError('未知或重复的因子实例')
    return [instance(registry, name, configured[name].get('id', name),
                     {k: v for k, v in configured[name].items() if k != 'id'}) for name in sorted(chosen)]


def study_dates(config):
    study = config['momentum_study']
    start, end = study['start'], study['end']
    if type(start) is not date or type(end) is not date or start > end:
        raise ValueError('动量实验日期范围无效')
    return start, end
