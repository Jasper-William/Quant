from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal
from hashlib import sha256
from io import BytesIO, TextIOWrapper
from pathlib import Path
from zipfile import ZipFile
import csv

from .portfolio import relationships

KINDS = ('spot', 'perp', 'mark', 'index', 'funding')
ASSETS = ('BTCUSDT', 'ETHUSDT')


def archive_rows(directory, entry, day):
    group, symbol = entry['type'], entry['symbol']
    if group not in KINDS or symbol not in ASSETS:
        raise ValueError('unknown archive identity')
    suffix = f'-fundingRate-{day:%Y-%m}' if group == 'funding' else f'-1m-{day:%Y-%m-%d}'
    path = directory / f'{group}-{symbol}{suffix}.zip'
    if path.is_symlink() or path.stat().st_size > 1024 * 1024:
        raise ValueError('invalid audit archive path or byte limit')
    content = path.read_bytes()
    if sha256(content).hexdigest() != entry['sha']:
        raise ValueError('audit archive checksum mismatch')
    with ZipFile(BytesIO(content)) as bundle:
        members = bundle.infolist()
        if len(members) != 1 or members[0].is_dir() or members[0].file_size > 4 * 1024 * 1024:
            raise ValueError('invalid archive member')
        with bundle.open(members[0]) as stream:
            rows = list(csv.reader(TextIOWrapper(stream, encoding='utf-8')))
    if rows and not rows[0][0].isdigit():
        rows.pop(0)
    if not rows:
        raise ValueError('empty audit archive')
    return rows


def period_report(directory: Path, manifest: list, day: date):
    """Read checksum-pinned archives already downloaded under applicable terms."""
    start = datetime.combine(day, time(), tzinfo=timezone.utc)
    coverage, closes = {}, {}
    manifest_by_id = {}
    for item in manifest:
        key = item['type'], item['symbol']
        if key in manifest_by_id:
            raise ValueError('duplicate audit archive')
        manifest_by_id[key] = item
    for kind in KINDS:
        for symbol in ASSETS:
            entry = manifest_by_id.get((kind, symbol))
            key = f'{kind}:{symbol}'
            if not entry or 'error' in entry:
                coverage[key] = {'status':'BLOCKED'}
                continue
            rows = archive_rows(directory, entry, day)
            if kind == 'funding':
                moments = [int(row[0]) for row in rows]
                if any(a >= b for a, b in zip(moments, moments[1:])) or any(
                    Decimal(row[1]) <= 0 or not Decimal(row[2]).is_finite() for row in rows
                ):
                    raise ValueError('invalid funding chronology or fee')
                coverage[key] = {'status':'AVAILABLE', 'events':len(rows), 'sha256':entry['sha']}
                continue
            scale = 1_000_000 if len(rows[0][0]) > 13 else 1_000
            actual = [int(row[0]) for row in rows]
            expected = [(int(start.timestamp())+60*i)*scale for i in range(1440)]
            status = 'AVAILABLE' if actual == expected else 'PARTIAL'
            coverage[key] = {'status':status, 'rows':len(rows), 'missing':len(set(expected)-set(actual)),
                             'sha256':entry['sha']}
            if status == 'AVAILABLE':
                prices = [Decimal(row[4]) for row in rows]
                if any(not price.is_finite() or price <= 0 for price in prices):
                    raise ValueError('nonpositive or nonfinite close in verified archive')
                closes[key] = prices
    windows = []
    for hour, minutes in ((0, 120), (8, 150), (16, 180)):
        for market in ('spot', 'perp'):
            identifiers = tuple(f'BINANCE:{market.upper()}:{asset}' for asset in ASSETS)
            series = [closes.get(f'{market}:{asset}') for asset in ASSETS]
            samples = []
            if all(series):
                for identifier, prices in zip(identifiers, series):
                    window = prices[hour*60:hour*60+minutes]
                    for i, (a,b) in enumerate(zip(window, window[1:]), 2):
                        stamp = start+timedelta(hours=hour, minutes=i)
                        samples.append({'instrument':identifier,'timestamp':stamp,'available_at':stamp,
                                        'value':float(b/a-1)})
            as_of = start+timedelta(hours=hour, minutes=minutes)
            result = relationships(samples, identifiers, as_of=as_of, interval=timedelta(minutes=1),
                                   window=minutes-1, min_samples=60)
            windows.append({'hour_utc':hour,'minutes':minutes,'market':market,**result})
    return {'day_utc':str(day), 'coverage':coverage, 'windows':windows,
            'evidence':'EXPLORATORY_POST_HOC_ARCHIVE', 'execution':'BLOCKED',
            'availability':'minute-closing boundary approximation, archiving occurs later'}
