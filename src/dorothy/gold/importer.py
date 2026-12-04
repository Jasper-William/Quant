from datetime import datetime, timedelta
import csv
import io
import json
from math import isfinite
from pathlib import Path
import re
import tomllib

import polars as pl

from ..core import UTC, atomic_bytes, digest, job, lock
from ..models import Candle, SECONDS
from ..storage import bronze, write_candles
from .calendar import Calendar, utc_timestamp

SOURCE = 'gold_manual'
LEGACY = 'DUKASCOPY:XAUUSD'
PRICE_UNIT = 'USD/troy_ounce'
MAX_ROWS = 250_000


def available_sources(settings):
    auto = bool(settings.config['dukascopy'].get('automation_authorized'))
    return [
        dict(source='dukascopy',instrument=LEGACY,status='DATA_PARTIAL',automatic=auto,
             collection='IMPLEMENTED' if auto else 'COLLECTION_BLOCKED',license='existing_local_sample'),
        dict(source=SOURCE,status='ENGINE_READY',automatic=False,license='operator_attested_import'),
        dict(source='iba',instrument='LBMA:USD:GOLD:BENCHMARK',status='BLOCKED',license='requires_iba_rights',automatic=False),
        dict(source='metals_dev',status='BLOCKED',license='storage_and_display_unverified',automatic=False),
    ]


def profile_record(profile):
    vendor = profile.get('provider','')
    rights = profile.get('license', {})
    if not isinstance(vendor,str) or not re.fullmatch(r'[a-z][a-z0-9_]{0,40}', vendor):
        raise ValueError('黄金提供商标识无效')
    if (rights.get('lawful_source') is not True or rights.get('local_storage') is not True
            or rights.get('private_research') is not True or not str(rights.get('evidence','')).strip()
            or not str(rights.get('acquisition','')).strip()):
        raise ValueError('需要记录合法取得方式及本机保存、研究许可')
    if profile.get('instrument') != 'XAU/USD' or profile.get('price_unit') != PRICE_UNIT:
        raise ValueError('仅支持以美元每金衡盎司计价的现货 XAU/USD')
    if profile.get('market_type') not in ('spot_quote','spot_trade'):
        raise ValueError('黄金市场类型必须来自明确现货市场')
    interval = profile.get('interval')
    quote = profile.get('quote_type')
    if interval not in ('1h','1d') or quote not in ('bid','ask','mid','trade'):
        raise ValueError('黄金周期或报价类型无效')
    if (quote == 'trade') != (profile['market_type'] == 'spot_trade'):
        raise ValueError('黄金现货成交与报价必须独立标注')
    if quote=='mid' and profile.get('mid_is_derived') is not True:
        raise ValueError('中间价必须明确标记为派生报价')
    scale = profile.get('price_scale')
    if type(scale) not in (int,float) or not 0 < scale <= 1000000 or not isfinite(scale):
        raise ValueError('黄金价格缩放无效')
    tick = profile.get('tick_size')
    if tick is not None and (type(tick) not in (int,float) or not isfinite(tick) or tick <= 0):
        raise ValueError('黄金最小报价单位无效')
    volume_type = profile.get('volume_type','unavailable')
    if volume_type not in ('unavailable','tick','bid_volume','ask_volume','provider_trade'):
        raise ValueError('黄金成交量类型未区分')
    direction = {'bid_volume':'bid','ask_volume':'ask','provider_trade':'trade'}.get(volume_type)
    if direction and direction != quote:
        raise ValueError('黄金成交量类型与报价方向不匹配')
    vendor_id = f'MANUAL:{vendor.upper()}:SPOT:XAUUSD'
    return vendor_id, Calendar(profile['timezone'],profile.get('calendar'))


def records(raw, suffix, profile):
    if suffix == '.csv':
        reader = csv.DictReader(io.StringIO(raw.decode('utf-8-sig')))
        if len(reader.fieldnames or []) != len(set(reader.fieldnames or [])):
            raise ValueError('CSV 表头重复')
        import itertools
        rows = list(itertools.islice(reader,MAX_ROWS+1))
    elif suffix == '.json':
        rows = json.loads(raw)
        if profile.get('record_key') and isinstance(rows,dict):
            rows = rows[profile['record_key']]
        if not isinstance(rows,list):
            raise ValueError('JSON 必须提供行情记录数组')
    elif suffix == '.parquet':
        rows = pl.read_parquet(io.BytesIO(raw), n_rows=MAX_ROWS+1).to_dicts()
    else:
        raise ValueError('仅支持 CSV、JSON 或 Parquet 文件')
    if not rows or len(rows) > MAX_ROWS or any(not isinstance(row,dict) for row in rows):
        raise ValueError('黄金导入记录数或数据结构无效')
    return rows


def convert(raw_rows, profile, instrument, calendar, raw_hash, received):
    mapping = profile['columns']
    if not {'time','open','high','low','close'} <= mapping.keys() or len(set(mapping.values())) != len(mapping):
        raise ValueError('黄金字段映射缺失或重复')
    quote = profile['quote_type']
    interval = profile['interval']
    version = '1.1.0'
    output = {}
    for data in raw_rows:
        start = utc_timestamp(data[mapping['time']],calendar.zone)
        if 'end' in mapping:
            boundary = utc_timestamp(data[mapping['end']],calendar.zone)
        elif interval == '1d':
            local = start.astimezone(calendar.zone).replace(tzinfo=None)
            boundary = utc_timestamp(local+timedelta(days=1),calendar.zone)
        else:
            boundary = start+timedelta(seconds=SECONDS[interval])
        if boundary <= start or boundary > received:
            raise ValueError('黄金导入要求已经完成且边界有效的行情')
        status = calendar.classify(start,boundary)
        if status == 'CLOSED':
            raise ValueError('供应商交易日历标记该区间为休市')
        prices = {field:float(data[mapping[field]])*profile['price_scale'] for field in ('open','high','low','close')}
        vol = data.get(mapping.get('volume')) if 'volume' in mapping else None
        volume_type = profile.get('volume_type','unavailable')
        volume = None if vol in (None,'') or volume_type == 'unavailable' else float(vol)
        row = dict(instrument_id=instrument,symbol='XAU/USD',asset_class='precious_metal',
                   market=profile['market_type'],source=SOURCE,interval=interval,quote_type=quote,
                   quote_currency='USD',volume_type=volume_type,volume=volume,open_time_utc=start,
                   close_time_utc=boundary-timedelta(microseconds=1),available_at_utc=received,
                   price_unit=PRICE_UNIT,price_scale=float(profile['price_scale']),provider=profile['provider'],
                   source_timezone=profile['timezone'], calendar_status=status,
                   ingested_at=received,data_version=version,raw_reference=raw_hash,
                   quality_status='validated' if status=='OPEN' else 'calendar_review_required',**prices)
        candle = Candle.model_validate(row).model_dump(exclude_unset=True)
        if start in output and output[start] != candle:
            raise ValueError('黄金重复时间包含不同报价')
        output[start] = candle
    return list(output.values())


def import_history(settings, file, spec):
    file = Path(file)
    with Path(spec).open('rb') as stream:
        profile = tomllib.load(stream)
    instrument, calendar = profile_record(profile)
    byte_limit = settings.config['storage']['max_download_bytes']
    with file.open('rb') as stream:
        raw = stream.read(byte_limit+1)
    if len(raw) > byte_limit:
        raise ValueError('黄金输入超过资源限制')
    sha = digest(raw)
    ident = digest(json.dumps([sha,profile],sort_keys=True,default=str).encode())
    checkpoint = 'gold_import:'+ident
    preliminary = datetime.now(UTC)
    values = records(raw,file.suffix.lower(),profile)
    # Validate completely before making any Bronze or Silver changes.
    convert(values,profile,instrument,calendar,sha,preliminary)
    with lock(settings), job(settings,'gold:manual_import'):
        with settings.read_db() as db:
            existing = db.execute('SELECT value FROM state WHERE key=?',(checkpoint,)).fetchone()
        if existing:
            return json.loads(existing[0]) | dict(status='UNCHANGED')
        raw_hash = bronze(settings,SOURCE,raw,'manual:'+profile['provider'])
        sidecar = settings.storage/'bronze'/SOURCE/(raw_hash+'.json')
        received = datetime.fromisoformat(json.loads(sidecar.read_bytes())['fetched_at'])
        rows = convert(values,profile,instrument,calendar,raw_hash,received)
        asset = dict(instrument_id=instrument,symbol='XAU/USD',asset_class='precious_metal',market=profile['market_type'],
                     provider=profile['provider'],quote_currency='USD',price_unit=PRICE_UNIT,tick_size=profile.get('tick_size'),
                     timezone=profile['timezone'],calendar_evidence=calendar.evidence,
                     price_scale=profile['price_scale'],local_display=profile['license'].get('local_display') is True,
                     license_status='operator_attested',automatic=False)
        with settings.db() as db:
            previous_asset = db.execute('SELECT metadata FROM assets WHERE instrument_id=?',(instrument,)).fetchone()
            if previous_asset:
                asset['local_display'] = asset['local_display'] and bool(json.loads(previous_asset[0]).get('local_display'))
            db.execute('INSERT OR REPLACE INTO assets VALUES (?,?)',(instrument,json.dumps(asset)))
        dates = sorted({r['open_time_utc'].date() for r in rows})
        written = 0
        for day in dates:
            prior_path = settings.storage/'silver'/SOURCE/instrument.replace(':','_')/profile['interval']/f'{day}.parquet'
            if prior_path.is_file():
                previous = prior_path.read_bytes()
                prior_sha = digest(previous)
                with settings.read_db() as db:
                    indexed = db.execute('SELECT sha256 FROM partitions WHERE path=?',
                                         (str(prior_path.relative_to(settings.storage)),)).fetchone()
                if indexed is None or indexed[0] != prior_sha:
                    raise ValueError('黄金现有历史分区需要先核查索引')
                archive = settings.storage/'silver'/'gold_manual_versions'/f'{prior_sha}.parquet'
                if not archive.exists():
                    atomic_bytes(archive,previous)
                elif digest(archive.read_bytes()) != prior_sha:
                    raise ValueError('黄金历史版本校验失败')
            written += write_candles(settings,[r for r in rows if r['open_time_utc'].date()==day])
        result = dict(status='STORED',id=ident,instrument=instrument,rows=len(rows),written_partition_rows=written,
                      raw_reference=sha,first=str(dates[0]),last=str(dates[-1]),
                      calendar='VERIFIED' if calendar.week else 'UNKNOWN')
        with settings.db() as db:
            db.execute('INSERT INTO state VALUES (?,?)',(checkpoint,json.dumps(result | dict(profile=profile),default=str)))
        return result


def can_display(settings,instrument):
    if instrument == LEGACY:
        return True
    with settings.read_db() as db:
        asset = db.execute('SELECT metadata FROM assets WHERE instrument_id=?',(instrument,)).fetchone()
    return bool(asset and instrument.startswith('MANUAL:') and json.loads(asset[0]).get('local_display'))
