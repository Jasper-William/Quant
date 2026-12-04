from datetime import date, datetime, timedelta
import json
from xml.etree import ElementTree

from ..archive_catalog import BUCKET
from ..collectors import Fetcher, NoData
from ..core import UTC, digest, lock, now
from ..factors.store import canonical, require_sha
from ..funding import archive_funding
from .market import ROOT, publish_record

PREFIX = 'data/futures/um/monthly/fundingRate/BTCUSDT/'


def next_month(day):
    return (day.replace(day=28)+timedelta(days=4)).replace(day=1)


def catalog(fetcher):
    params = {'list-type':'2','prefix':PREFIX,'max-keys':1000}
    records = {}
    for _ in range(20):
        response = ElementTree.fromstring(fetcher.get(BUCKET,params))
        for item in response.findall('.//{*}Contents'):
            key = item.findtext('{*}Key')
            timestamp = item.findtext('{*}LastModified')
            if key and key.startswith(PREFIX) and timestamp:
                records[key] = datetime.fromisoformat(timestamp).astimezone(UTC).isoformat()
        token = response.findtext('.//{*}NextContinuationToken')
        if not token:
            return records
        if token == params.get('continuation-token'):
            raise ValueError('Funding 归档索引未前进')
        params['continuation-token'] = token
    raise ValueError('Funding 归档索引超过页数预算')


def artifact_key(month):
    return PREFIX+f'BTCUSDT-fundingRate-{month:%Y-%m}.zip'


def load_month(folder, month):
    path = folder/f'{month:%Y-%m}.json'
    if not path.is_file():
        return None
    payload = json.loads(path.read_bytes())
    expected = payload.pop('id')
    if digest(canonical(payload)) != expected:
        raise ValueError('月度 Funding 记录校验失败')
    return payload | {'id':expected}


def collect_months(settings,start,end):
    import shutil
    if not start<=end<datetime.now(UTC).date() or (end-start).days>3653:
        raise ValueError('Funding 研究捕获日期不合法或超出十年预算')
    folder = settings.storage/ROOT/'funding_months'
    outcome = []
    month = start.replace(day=1)
    with lock(settings):
        fetcher = Fetcher(settings,'binance_futures')
        try:
            objects = catalog(fetcher)
            while month <= end.replace(day=1):
                old = load_month(folder,month)
                if old:
                    outcome.append(old)
                    month = next_month(month)
                    continue
                storage_usage = shutil.disk_usage(settings.storage)
                if 100*storage_usage.free/storage_usage.total < settings.config['storage']['pause_free_percent']:
                    raise ValueError('剩余磁盘空间低于安全阈值')
                key = artifact_key(month)
                observed = [objects.get(key),objects.get(key+'.CHECKSUM')]
                if not all(observed):
                    month = next_month(month)
                    continue
                try:
                    rows = archive_funding(settings,fetcher,month)
                except NoData:
                    month = next_month(month)
                    continue
                if not rows:
                    month = next_month(month)
                    continue
                events = sorted(rows,key=lambda x:x['event_time_utc'])
                sha = {row['raw_reference'] for row in events}
                if len(sha) != 1:
                    raise ValueError('月度归档存在多个原始版本')
                raw = sha.pop()
                raw_path = settings.storage/'bronze/binance_futures'/f'{require_sha(raw)}.raw'
                if digest(raw_path.read_bytes()) != raw:
                    raise ValueError('研究 Funding 原始 ZIP 校验失败')
                payload = dict(month=str(month),raw_reference=raw,object_key=key,
                               object_last_modified=observed[0],checksum_last_modified=observed[1],
                               captured_at=now(),events=[
                                   [row['event_time_utc'].isoformat(),row['funding_interval_hours'],
                                    row['funding_rate_fraction']] for row in events])
                publish_record(folder/f'{month:%Y-%m}.json',payload | {'id':digest(canonical(payload))})
                outcome.append(payload | {'id':digest(canonical(payload))})
                month = next_month(month)
        finally:
            fetcher.close()
        snapshot = dict(source='binance_vision',start=str(start),end=str(end),months=outcome)
        ident = digest(canonical(snapshot))
        publish_record(settings.storage/ROOT/'funding'/f'{ident}.json',snapshot)
    return ident,len(outcome)


def read_funding(settings,ident):
    data = (settings.storage/ROOT/'funding'/f'{require_sha(ident)}.json').read_bytes()
    snapshot = json.loads(data)
    if digest(canonical(snapshot)) != ident:
        raise ValueError('Funding 研究快照校验失败')
    return snapshot
