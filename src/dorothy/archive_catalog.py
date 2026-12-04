"""Public Binance Vision inventory, independent of the futures REST service."""
from datetime import date
from xml.etree import ElementTree

from .collectors import Fetcher

BUCKET = 'https://s3.ap-northeast-1.amazonaws.com/data.binance.vision'


def discover(settings, *, fetcher=None):
    own = fetcher is None
    fetcher = fetcher or Fetcher(settings, 'binance_futures')
    result = {}
    try:
        for kind, folder, label in (('oi_archive','daily/metrics','metrics'),
                                     ('funding','monthly/fundingRate','fundingRate')):
            prefix = f'data/futures/um/{folder}/BTCUSDT/'
            params = {'list-type':'2','prefix':prefix,'max-keys':1000}
            keys = set()
            for _ in range(20):
                parsed = ElementTree.fromstring(fetcher.get(BUCKET, params))
                keys.update(node.text for node in parsed.findall('.//{*}Key') if node.text)
                token = parsed.findtext('.//{*}NextContinuationToken')
                if not token:
                    break
                if token == params.get('continuation-token'):
                    raise ValueError('归档索引分页未前进')
                params['continuation-token'] = token
            else:
                raise ValueError('归档索引超出查询预算')
            dates = sorted(key.rsplit(f'{label}-',1)[-1][:-4] for key in keys
                           if key.startswith(prefix) and key.endswith('.zip') and key+'.CHECKSUM' in keys)
            for value in dates:
                date.fromisoformat(value if kind == 'oi_archive' else value + '-01')
            result[kind] = dict(first=dates[0] if dates else None,last=dates[-1] if dates else None,
                                packages=len(dates), matched_periods=dates)
    finally:
        if own:
            fetcher.close()
    return result
