"""Prospective local paper simulation driven only by public spot quote observations."""
from datetime import datetime, timedelta
import json
from time import monotonic

import httpx

from ..collectors import Blocked
from ..core import UTC, digest, lock, now
from ..factors.store import canonical, require_sha
from ..research.market import publish_record
from ..research.regime import RegimeEngine, RegimeSettings
from .cost import Costs, amount
from .experiment import ROOT, inputs, portable, read_result
from .risk import Risk
from .simulation import Book, Decision
from .strategy import FixedStrategy, StrategySettings

PUBLIC_QUOTE = 'https://data-api.binance.vision/api/v3/ticker/bookTicker'


def folder(settings,ident):
    return settings.storage/ROOT/'paper'/require_sha(ident)


def arm(settings,reconciliation_id,market,factor,name):
    evidence=read_result(settings,reconciliation_id)
    if evidence['windows']['full'].get(name,{}).get('reconciliation',{}).get('status')!='MATCHED':
        raise ValueError('启动前需要同策略的历史逐笔对账')
    p=evidence['parameters']
    strategy_settings=StrategySettings(**p['strategy'])
    _,bars=inputs(settings,market,factor,strategy_settings)
    strategy=FixedStrategy(name,strategy_settings)
    regime=RegimeEngine(RegimeSettings(**p.get('regime',{})))
    target=None
    for bar in bars:
        target=strategy.target(bar['features'],regime.update(bar))
    fresh=datetime.now(UTC)
    last=bars[-1]['available_at_utc']
    if target is None or last>fresh or fresh-last>timedelta(days=2):
        raise ValueError('最新有效已结束日线不足或已经过期')
    decision=dict(target=target,available_at=fresh.isoformat(),reason='observed_local_paper_decision')
    description=dict(market=market,factor=factor,reconciled_run=reconciliation_id,strategy=name,
                     parameters=p['cost'], risk=p['risk'],initial_cash=p['initial_cash'],
                     decision=decision,expires_at=(fresh+timedelta(days=1)).isoformat())
    ident=digest(canonical(description))
    with lock(settings):
        publish_record(folder(settings,ident)/'manifest.json',description)
    return dict(id=ident,decision=decision,expires_at=description['expires_at'])


def read_manifest(settings,ident):
    data=json.loads((folder(settings,ident)/'manifest.json').read_bytes())
    if digest(canonical(data))!=ident:
        raise ValueError('模拟盘登记校验失败')
    return data


def public_quote():
    started=monotonic()
    try:
        response=httpx.get(PUBLIC_QUOTE,params={'symbol':'BTCUSDT'},timeout=5,trust_env=False,follow_redirects=False)
    except httpx.HTTPError:
        raise Blocked('官方现货公开报价直连失败') from None
    received=now()
    if response.status_code!=200 or monotonic()-started>3:
        raise Blocked(f'官方报价不可用或超出接收延迟限制 (HTTP {response.status_code})')
    if len(response.content)>4096:
        raise ValueError('现货报价响应超过大小限制')
    raw=response.json()
    if raw.get('symbol')!='BTCUSDT':
        raise ValueError('公开现货报价标的不符')
    return dict(received_at=received,source='binance_public_spot_book_ticker',raw_sha256=digest(response.content),
                bid=raw['bidPrice'],ask=raw['askPrice'],bid_qty=raw['bidQty'],ask_qty=raw['askQty'])


def load_observations(settings,ident):
    results=[]
    for path in sorted(folder(settings,ident).glob('quote-*.json')):
        entry=json.loads(path.read_bytes())
        if entry['sha256']!=digest(canonical(entry['observation'])):
            raise ValueError('模拟盘观察记录校验失败')
        results.append(entry['observation'])
    return sorted(results,key=lambda item:item['received_at'])


def simulate(manifest,observations):
    book=Book(manifest['initial_cash'],Costs(**manifest['parameters']),Risk(**manifest['risk']))
    spec=manifest['decision']
    decision=Decision(datetime.fromisoformat(spec['available_at']),spec['target'],spec['reason'])
    expiry=datetime.fromisoformat(manifest['expires_at'])
    last=decision.available_at
    for quote in observations:
        stamp=datetime.fromisoformat(quote['received_at'])
        bid,ask,bid_qty,ask_qty=(amount(quote[key]) for key in ('bid','ask','bid_qty','ask_qty'))
        if not last<stamp<=expiry or not 0<bid<=ask or min(bid_qty,ask_qty)<0:
            raise ValueError('模拟盘公开报价时序或盘口值无效')
        middle=(bid+ask)/2
        book.observe(stamp,middle,stamp.date())
        book.apply(stamp,middle,decision,bid=bid,ask=ask,bid_qty=bid_qty,ask_qty=ask_qty)
        last=stamp
    return portable(dict(simulated_only=True,observations=len(observations),trades=book.trades,
                         orders=book.orders,risk_events=book.risk_events,cash=book.cash,quantity=book.quantity))


def step(settings,ident,fetch=public_quote):
    """Run a single bounded polling step; process-local only, with no account route."""
    manifest=read_manifest(settings,ident)
    with lock(settings):
        old=load_observations(settings,ident)
        current=datetime.now(UTC)
        if current>=datetime.fromisoformat(manifest['expires_at']):
            raise ValueError('模拟盘决策已经过期')
        if len(old)>=500:
            raise ValueError('单会话报价记录达到资源上限')
        if old and current-datetime.fromisoformat(old[-1]['received_at'])<timedelta(seconds=2):
            raise ValueError('公开报价至少间隔两秒')
        quote=fetch()
        received=datetime.fromisoformat(quote['received_at'])
        if abs((datetime.now(UTC)-received).total_seconds())>5:
            raise ValueError('拒绝使用过期或未来报价')
        result=simulate(manifest,old+[quote])
        sha=digest(canonical(quote))
        publish_record(folder(settings,ident)/f'quote-{sha}.json',dict(observation=quote,sha256=sha))
    return result


def status(settings,ident):
    manifest=read_manifest(settings,ident)
    return simulate(manifest,load_observations(settings,ident))
