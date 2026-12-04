import json

import polars as pl

from ..core import atomic_bytes, digest, lock, now
from .config import INTERVALS, selections, study_dates
from .evaluation import EVALUATION_VERSION, evaluate_frame, evaluation_parameters, holm_adjust
from .store import ROOT, SHA, canonical, manifests, require_sha, snapshot, validate_frame

EXPERIMENTS = ROOT / 'experiments'
REGISTRATIONS = ROOT / 'preregistrations'


def study_snapshots(s, config, explicit):
    if set(explicit) - set(INTERVALS):
        raise ValueError('动量研究仅支持日线与小时线')
    start, end = map(str, study_dates(config))
    for interval in INTERVALS:
        expected = json.loads(canonical([item.metadata(interval) for item in selections(config, interval, study=True)]))

        def matches(m):
            spec = m['identity']['spec']
            return (spec['start'], spec['end'], spec['factors']) == (start, end, expected)

        ident = explicit.get(interval)
        if ident is None:
            latest = max((m for m in manifests(s, interval) if matches(m)), key=lambda m: m['computed_at'], default=None)
            if latest is None:
                raise ValueError(f'缺少 {interval} 固定动量快照，请先执行 factor calculate --momentum-study')
            ident = latest['id']
        manifest, path = snapshot(s, interval, ident)
        if not matches(manifest):
            raise ValueError('快照与动量实验配置不一致')
        yield manifest, path


def experiment_inputs(s, config, interval, ident, study, study_ids):
    params = evaluation_parameters(config)
    sources = list(study_snapshots(s, config, study_ids or {})) if study else [snapshot(s, interval, ident)]
    spec = dict(evaluation_version=EVALUATION_VERSION, parameters=params,
                study='btc_relative_price_momentum' if study else None,
                snapshots=[m['id'] for m, _ in sources])
    return spec, sources


def registration(s, ident):
    path = s.storage / REGISTRATIONS / f'{require_sha(ident)}.json'
    if not path.is_file():
        raise ValueError('请先使用 factor preregister 登记假设并锁定实验规格')
    envelope = json.loads(path.read_bytes())
    payload = envelope['payload']
    if (payload['id'] != ident or digest(canonical(payload['spec'])) != ident
            or digest(canonical(payload)) != envelope['sha256']):
        raise ValueError('预注册记录校验失败')
    return payload


def preregister(s, config, interval, hypothesis, ident=None, study=False, study_ids=None):
    hypothesis = hypothesis.strip()
    if not 1 <= len(hypothesis) <= 2000:
        raise ValueError('预注册假设长度必须在 1 到 2000 字符之间')
    spec, _ = experiment_inputs(s, config, interval, ident, study, study_ids)
    ident = digest(canonical(spec))
    path = s.storage / REGISTRATIONS / f'{ident}.json'
    with lock(s):
        if (s.storage / EXPERIMENTS / f'{ident}.json').is_file():
            raise ValueError('该规格已有评价记录，无法事后预注册')
        if path.exists():
            prior = registration(s, ident)
            if prior['hypothesis'] != hypothesis:
                raise ValueError('该规格的原始研究假设已锁定')
            return prior
        payload = dict(id=ident, spec=spec, hypothesis=hypothesis, registered_at=now(),
                       scope='single_asset_time_series')
        atomic_bytes(path, canonical(dict(payload=payload, sha256=digest(canonical(payload)))))
    return payload


def evaluate(s, config, interval, ident=None, study=False, study_ids=None):
    spec, sources = experiment_inputs(s, config, interval, ident, study, study_ids)
    ident = digest(canonical(spec))
    path = s.storage / EXPERIMENTS / f'{ident}.json'
    with lock(s):
        if path.exists():
            return experiment(s, ident)
        preregistration = registration(s, ident)
        runs = []
        for manifest, data in sources:
            frame = pl.read_parquet(data)
            validate_frame(frame, manifest)
            runs.append(evaluate_frame(frame, manifest, spec['parameters']))
        holm_adjust(runs)
        from .datasets import register_runs
        datasets = register_runs(s, ident, runs, [manifest for manifest, _ in sources])
        payload = dict(
            id=ident, spec=spec, evaluated_at=now(), runs=runs,
            record_schema_version='1.1.0', evaluation_scope='single_asset_time_series',
            preregistration=preregistration, datasets=datasets,
            extensions=dict(portfolio_nav=None, turnover=None, cost_model=None, backtest_results=None),
        )
        atomic_bytes(path, canonical(dict(payload=payload, sha256=digest(canonical(payload)))))
    return payload


def experiment(s, ident=None):
    directory = s.storage / EXPERIMENTS
    if ident is None:
        latest = max((file for file in directory.glob('*.json') if SHA.fullmatch(file.stem)),
                     key=lambda file: file.stat().st_mtime_ns, default=None)
        if latest is None:
            raise ValueError('缺少本地实验记录，请先执行 factor evaluate')
        ident = latest.stem
    path = directory / f'{require_sha(ident)}.json'
    if not path.is_file():
        raise ValueError('找不到指定实验')
    envelope = json.loads(path.read_bytes())
    payload = envelope['payload']
    if (payload['id'] != ident or digest(canonical(payload['spec'])) != ident
            or digest(canonical(payload)) != envelope['sha256']):
        raise ValueError('实验记录校验失败')
    return payload


def number(value):
    return '—' if value is None else f'{value:.4g}'


def percentage(value):
    return '—' if value is None else f'{value:.3%}'


def report(payload):
    study = payload['spec']['study']
    params = payload['spec']['parameters']
    alpha = params['alpha']
    output = ['# BTC/USDT 相对价格动量研究' if study else '# BTC/USDT 时间序列因子研究',
              '', '数据来源为 Binance Vision 和同源 Binance 现货 K 线。本文派生统计采用 '
              '[CC BY-NC-SA 4.0](https://creativecommons.org/licenses/by-nc-sa/4.0/)。'
              '[Binance Vision 数据条款](https://github.com/binance/binance-public-data/blob/master/TERMS_AND_CONDITIONS.md)。',
              '', f'实验 ID `{payload["id"]}`。UTC 计算时间 {payload["evaluated_at"]}。评价版本 {payload["spec"]["evaluation_version"]}。', '']
    if study:
        output += ['研究问题为过去的相对价格动量能否预测 Binance BTC/USDT 未来收益。'
                   '固定信号为 `ROC(n)=C[t]/C[t−n]−1`，需要连续 n+1 根已收盘 K 线，'
                   '信号可用时点为当前 K 线结束边界。参数在读取研究结果之前固定。', '']
    horizons = '、'.join(map(str, params['horizons']))
    test_fraction = 1 - params['train_fraction'] - params['validation_fraction']
    output += [
        f'预测期为 {horizons} 个周期，目标为 `C[t+h]/C[t]−1`。按 UTC 日历顺序以 '
        f'{params["train_fraction"]:.0%} / {params["validation_fraction"]:.0%} / {test_fraction:.0%} 划分。'
        f'预测期触及下一段或缺少任一中间柱时剔除该样本。每次相关估计至少需要 {params["min_pairs"]} 对样本。'
        f'分组阈值由训练因子的 {params["quantiles"]} 分位组固定，验证和测试沿用原阈值。',
        '',
        f'Pearson IC 和 Spearman Rank IC 在各段内沿时间计算。双侧显著性使用 Bartlett/Newey–West HAC '
        f'斜率标准误，带宽 L 为 {params["hac_min_lag"]} 与 2×(预测期+预热窗口−1) 的较大值。'
        f'同段全部频率、参数、预测期及两种相关系数统一 Holm 校正，显著性阈值为 {alpha:g}。'
        '样本外另报告双倍带宽下的原始 p 值供敏感性核对。'
        '滚动窗口统计用于观察稳定性，ICIR 用互不重叠窗口的 IC 均值除以样本标准差。',
        '',
        '方法参考 [Newey–West HAC](https://www.nber.org/papers/t0055) 和 '
        '[Holm 多重检验](https://www.ime.usp.br/~abe/lista/pdf4R8xPVzCnX.pdf#page=2)。',
    ]
    detected = []
    for run in payload['runs']:
        output += ['', f'## {run["interval"]} 数据覆盖', '',
                   f'UTC 首柱开盘 {run["first_open"]}，末柱可用 {run["last_available"]}。'
                   f'{run["observed_bars"]:,}/{run["nominal_bars"]:,} 根，缺失 {run["missing_bars"]} 根，'
                   f'Silver 分区 {run["input_partitions"]:,} 个。Gold 快照 `{run["snapshot"]}`。', '']
        splits = ('train', 'validation', 'test')
        for split in splits:
            dates = run['bounds'][split]
            output.append(f'- {split}，{dates["start"]} 至 {dates["end_exclusive"]}（右端不含）。')
        output += ['', '### 因子定义', '']
        for f in run['factors']:
            parameter_text = ', '.join(f'{key}={value}' for key, value in sorted(f['parameters'].items()))
            output.append(f'- `{f["instance"]}`（{f["version"]}）· `{f["formula"]}` · '
                          f'{parameter_text or "固定公式"} · 最少 {f["lookback_period"]} 根 · {f["description"]}。')
        for split in splits:
            output += ['', f'### {split} 的 IC 与分组收益', '',
                       '| 因子输出 | 预测期 | 样本 | Pearson | Rank IC | Holm p（P/R） | 无条件均值 | 分组均值（低→高，括号为样本数） |',
                       '| --- | ---: | ---: | ---: | ---: | --- | ---: | --- |']
            for case in run['series']:
                metrics = case['splits'][split]
                p, r = metrics['pearson'], metrics['spearman']
                groups = ' / '.join(f'{percentage(g["mean"])} ({g["n"]})' for g in metrics['quantiles'])
                pair = f'{number(p["p_holm"])} / {number(r["p_holm"])}'
                output.append(f'| {case["column"]} | {case["horizon"]} | {metrics["forward"]["n"]} | '
                              f'{number(p["ic"])} | {number(r["ic"])} | {pair} | '
                              f'{percentage(metrics["forward"]["mean"])} | {groups or "—"} |')
                if split == 'test':
                    for label, metric in (('Pearson', p), ('Rank IC', r)):
                        if metric['p_holm'] is not None and metric['p_holm'] <= alpha:
                            detected.append(f'{run["interval"]} {case["column"]} h={case["horizon"]} {label} '
                                            f'(IC={number(metric["ic"])}，校正 p={number(metric["p_holm"])})')
        output += ['', '### 样本外稳定性', '',
                   '| 因子输出 | 预测期 | 因子同距自相关 | 滚动 Pearson 范围 | 滚动 Rank IC 范围 | Rank IC 为正比例 | ICIR（P/R） | 双带宽原始 p（P/R） |',
                   '| --- | ---: | ---: | --- | --- | ---: | --- | --- |']
        for case in run['series']:
            m = case['splits']['test']
            stability = m['stability']

            def bounds(method):
                stats = stability['summary'][method]
                return f'{number(stats["min"])} 至 {number(stats["max"])} ({stats["n"]})'

            icir = stability['icir']
            auto = m['autocorrelation'][str(case['horizon'])]['correlation']
            output.append(f'| {case["column"]} | {case["horizon"]} | {number(auto)} | {bounds("pearson")} | '
                          f'{bounds("spearman")} | {percentage(stability["summary"]["spearman"]["positive_fraction"])} | '
                          f'{number(icir["pearson"]["value"])} / {number(icir["spearman"]["value"])} | '
                          f'{number(m["sensitivity"]["pearson"])} / {number(m["sensitivity"]["spearman"])} |')
    output += ['', '## 局限性与结论', '',
               '研究只使用一个交易所的 BTC/USDT，日线与小时线共享底层市场，两个频率的证据相关。'
               '归档 K 线用 UTC 收盘边界表示理论信息可见性，实际首发延时和历史修订时点未知。'
               'HAC 正态近似和秩变换后的推断在日线样本较短、收益厚尾或市场状态变化时可能不稳定。'
               '分组收益以收盘价计算，未模拟下一可执行价格、手续费或滑点。', '']
    if detected:
        output.append('样本外通过联合多重检验的结果如下。结论限于本数据窗口及预设检验。')
        output.extend(f'- {entry}' for entry in detected)
    else:
        output.append('在预设组合和显著性阈值下，样本外没有通过联合多重检验的组合。'
                      '这份样本不足以支持这些设定下存在稳定的预测能力。')
    return '\n'.join(output) + '\n'
