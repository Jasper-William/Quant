"""Download bounded official, credential-free spot samples for a frozen cutoff."""
from datetime import datetime, timedelta
from hashlib import sha256
from pathlib import Path
from urllib.parse import urlencode
import argparse
import json
import os
import subprocess
from time import sleep

from ...core import UTC
from ..native import timestamp
from .data import raw_rows

API = 'https://data-api.binance.vision/api/v3/klines'
ARCHIVE = 'https://data.binance.vision/data/spot/monthly/klines'
DAY_MS = 86400000


def get(url, maximum):
    return subprocess.check_output(['curl','--disable','--proto','=https','--fail','--silent',
                                    '--show-error','--max-time','20','--retry','1',
                                    '--max-filesize',str(maximum),url], timeout=45)


def capture(folder, cutoff):
    folder=Path(folder)
    folder.mkdir(mode=0o700,parents=True,exist_ok=False)
    receipts=[]
    crosschecks=[]
    for market,start in (('BTC',2010),('ETH',2015)):
        symbol=market+'USDT'
        cursor=int(datetime(start,1,1,tzinfo=UTC).timestamp()*1000)
        stop=int(cutoff.timestamp()*1000)-1
        observed={}
        for number in range(16):
            url=API+'?'+urlencode({'symbol':symbol,'interval':'1d','limit':1000,'startTime':cursor,'endTime':stop})
            data=get(url,350000)
            received=datetime.now(UTC)
            rows=json.loads(data)
            if not isinstance(rows,list) or not rows:
                break
            first,last=int(rows[0][0]),int(rows[-1][0])
            if cursor>first or first>last or last>stop or len(rows)>1000:
                raise ValueError('out-of-window market page')
            file=f'{symbol}-{number:02}.json'
            (folder/file).write_bytes(data)
            receipts.append({'symbol':symbol,'url':url,'file':file,'sha256':sha256(data).hexdigest(),
                             'received_at':received.isoformat(),'rows':len(rows)})
            for row in rows:
                stamp=timestamp(row[0])
                if stamp in observed:
                    raise ValueError('duplicate market page cursor')
                observed[stamp]=row
            cursor=last+DAY_MS
            if cursor>stop:
                break
            sleep(0.25)
        other_months={min(observed).strftime('%Y-%m'),(cutoff.replace(day=1)-timedelta(days=1)).strftime('%Y-%m')} if observed else set()
        for month in sorted(other_months):
            name=f'{symbol}-1d-{month}.zip'
            url=f'{ARCHIVE}/{symbol}/1d/{name}'
            try:
                official=get(url+'.CHECKSUM',1200).decode().split()[0]
                data=get(url,150000)
                if sha256(data).hexdigest()!=official:
                    raise ValueError('official checksum mismatch')
                (folder/name).write_bytes(data)
                comparable=0
                from decimal import Decimal
                mismatches=[]
                for row in raw_rows(data,url):
                    stamp=timestamp(row[0],micros=True)
                    if stamp in observed:
                        comparable+=1
                        if tuple(map(Decimal,row[1:6])) != tuple(map(Decimal,observed[stamp][1:6])):
                            mismatches.append(str(stamp.date()))
                crosschecks.append({'url':url,'sha256':official,'comparable_rows':comparable,'mismatches':mismatches})
            except (subprocess.SubprocessError,ValueError,OSError) as error:
                crosschecks.append({'url':url,'status':'BLOCKED','reason':type(error).__name__})
    (folder/'captures.json').write_text(json.dumps(receipts,indent=2))
    (folder/'archive-checks.json').write_text(json.dumps(crosschecks,indent=2))
    return receipts,crosschecks


if __name__=='__main__':
    parser=argparse.ArgumentParser()
    parser.add_argument('destination')
    parser.add_argument('--cutoff',required=True,type=datetime.fromisoformat)
    opts=parser.parse_args()
    os.umask(0o077)
    results,checks=capture(opts.destination,opts.cutoff)
    print(json.dumps({'rows':{p:sum(x['rows'] for x in results if x['symbol']==p) for p in ('BTCUSDT','ETHUSDT')},
                      'archive_checks':checks},indent=2))
