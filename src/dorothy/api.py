from datetime import date, datetime, timedelta
from collections import deque
import hmac
import time
from fastapi import FastAPI, Depends, Header, HTTPException, Query, Request
from fastapi.responses import JSONResponse
from fastapi.exceptions import RequestValidationError
from . import __version__
from .core import Settings, UTC
from .coverage import inventory, macro_audit, sources as listed_sources
from .storage import query
from .monitor import resources, status


def create_app(settings=None):
    s=settings or Settings()
    app=FastAPI(title='ALETHEIA CORE',version=__version__,docs_url=None,redoc_url=None,openapi_url=None)
    from .terminal import mount_terminal
    sessions = mount_terminal(app,s)
    calls=deque()
    async def auth(request: Request, authorization: str=Header(default='')):
        token=s.secret('DOROTHY_API_TOKEN')
        bearer = bool(token) and hmac.compare_digest(authorization.encode(), ('Bearer '+token).encode())
        if not bearer and not sessions.authorize_api(request):
            raise HTTPException(401,'需要有效的 Bearer Token 或 Terminal 会话')
        current=time.monotonic()
        while calls and calls[0]<current-60: calls.popleft()
        if len(calls)>=s.system['api_requests_per_minute']: raise HTTPException(429,'查询频率超限')
        calls.append(current)
    @app.exception_handler(HTTPException)
    async def http_error(request, exc): return JSONResponse(status_code=exc.status_code,content={'ok':False,'error':exc.detail})
    @app.exception_handler(RequestValidationError)
    async def validation_error(request, exc): return JSONResponse(status_code=422,content={'ok':False,'error':'参数格式或范围无效'})
    @app.exception_handler(Exception)
    async def unexpected_error(request, exc): return JSONResponse(status_code=500,content={'ok':False,'error':'内部错误，请检查本地日志'})
    def result(data): return {'ok':True,'data':data}
    from .quant.micro.api import mount_micro
    mount_micro(app, s, auth, sessions)
    @app.get('/health')
    def health(): return result({'status':'ok','version':__version__, 'api_contract':'1'})
    @app.get('/openapi.json',dependencies=[Depends(auth)])
    def schema(): return app.openapi()
    @app.get('/docs',dependencies=[Depends(auth)])
    def docs(): return result({'schema':'/openapi.json','authentication':'Authorization: Bearer <token>'})
    @app.get('/system/status',dependencies=[Depends(auth)])
    def system_status(): return result(status(s))
    @app.get('/research/forward/status',dependencies=[Depends(auth)])
    def forward_status(request: Request, limit: int=Query(90,ge=1,le=180)):
        if any(k!='limit' for k in request.query_params) or len(request.query_params.getlist('limit'))>1:
            raise HTTPException(422,'前向查询仅接受单个 limit 参数')
        from .research.forward.cli import default_status
        data = default_status(s.home,limit=limit,inference=True)
        data['scheduled'] = s.config['scheduler'].get('forward_enabled') is True
        return result(data)
    @app.get('/research/microstructure/status', dependencies=[Depends(auth)])
    def microstructure_status(request: Request, symbol: str = 'BTC-USDT-SWAP', interval: int = 5):
        from .quant.micro.okx import PRODUCTS
        from .research.microstructure.bars import INTERVALS
        from .research.microstructure.cli import default_root, status as micro_status
        if (symbol not in PRODUCTS or interval not in INTERVALS or
                any(key not in {'symbol', 'interval'} or len(request.query_params.getlist(key)) != 1
                    for key in request.query_params)):
            raise HTTPException(422, '仅允许白名单产品和 5s、1m、5m、15m 周期')
        return result(micro_status(default_root(s.home), symbol=symbol, interval=interval))

    @app.get('/system/resources',dependencies=[Depends(auth)])
    def system_resources(): return result(resources(s))
    @app.get('/data/sources',dependencies=[Depends(auth)])
    def sources(): return result(listed_sources(s))
    @app.get('/data/assets',dependencies=[Depends(auth)])
    def assets():
        import json
        with s.read_db() as db: return result([json.loads(r['metadata']) for r in db.execute('SELECT metadata FROM assets ORDER BY instrument_id')])
    @app.get('/data/coverage',dependencies=[Depends(auth)])
    def data_coverage(): return result(inventory(s))
    @app.get('/data/quality',dependencies=[Depends(auth)])
    def quality():
        with s.read_db() as db: row=db.execute("SELECT value FROM state WHERE key='last_audit'").fetchone()
        import json
        return result(json.loads(row[0]) if row else {'status':'NOT_YET_AUDITED'})
    def get_market(instrument_id, interval, start, end, limit, offset, quote_type, latest=False):
        if interval not in ('1m','1h','1d') or quote_type not in ('trade','bid','ask'): raise HTTPException(422,'周期或报价类型无效')
        if start and end and (start>end or (end-start).days>s.system['max_query_days']): raise HTTPException(422,'时间范围无效或过大')
        if instrument_id.startswith('MANUAL:'):
            from .gold.importer import can_display
            if not can_display(s,instrument_id):
                raise HTTPException(403,'该人工导入数据没有登记私有展示许可')
        kwargs = dict(instrument=instrument_id,interval=interval,start=start,end=end,latest=latest,quote_type=quote_type)
        rows = query(s,limit=limit,offset=offset,**kwargs)
        more = len(rows)==limit and offset+limit <= 100000 and bool(query(s,limit=1,offset=offset+limit,**kwargs))
        return result(rows) | dict(meta=dict(status='AVAILABLE' if rows else 'NO_DATA',count=len(rows),
                         limit=limit,offset=offset,has_more=more,
                         first=rows[0]['open_time_utc'] if rows else None,last=rows[-1]['open_time_utc'] if rows else None))
    @app.get('/market/ohlcv',dependencies=[Depends(auth)])
    def market(instrument_id: str='BINANCE:SPOT:BTCUSDT',interval: str='1h',start: date|None=None,end: date|None=None,limit: int=Query(100,ge=1,le=s.system['max_query_rows']),offset: int=Query(0,ge=0,le=100000),quote_type: str='trade'):
        return get_market(instrument_id,interval,start,end,limit,offset,quote_type)
    @app.get('/market/latest',dependencies=[Depends(auth)])
    def latest(instrument_id: str='BINANCE:SPOT:BTCUSDT',interval: str='1h',quote_type: str='trade'):
        return get_market(instrument_id,interval,None,None,1,0,quote_type,True)
    @app.get('/jobs/history',dependencies=[Depends(auth)])
    @app.get('/jobs/status',dependencies=[Depends(auth)])
    def jobs(limit: int=Query(100,ge=1,le=1000),offset: int=Query(0,ge=0,le=100000)):
        with s.read_db() as db: return result([dict(r) for r in db.execute('SELECT * FROM jobs ORDER BY id DESC LIMIT ? OFFSET ?',(limit,offset))])

    max_rows = s.system['max_query_rows']
    max_days = s.system['max_query_days']

    def ranged(start, end, fallback=30):
        end = end or datetime.now(UTC).date()
        start = start or end - timedelta(days=min(fallback, max_days))
        if not 0 <= (end-start).days <= max_days:
            raise HTTPException(422, '时间范围无效或过大')
        return start, end

    def page(rows, key, limit, offset, *, source=None):
        values = rows[offset:offset+limit]
        return result(values) | dict(meta=dict(
            status='AVAILABLE' if values else 'NO_DATA', count=len(values), limit=limit, offset=offset,
            has_more=len(rows) > offset+limit, first=values[0].get(key) if values else None,
            last=values[-1].get(key) if values else None, source=source,
        ))

    def contracts(kind, start, end, as_of, mode, limit, offset):
        from .funding import query_versions
        start, end = ranged(start,end)
        if mode not in ('strict','estimated','historical') or (as_of and as_of.utcoffset() != timedelta(0)):
            raise HTTPException(422, '合约查询模式或 UTC 截止时间无效')
        try:
            rows = query_versions(s,kind,start,end,as_of or datetime.now(UTC),mode)
        except RuntimeError as exc:
            raise HTTPException(422,str(exc)) from None
        return page(rows,'event_time_utc',limit,offset,source='binance_futures')

    @app.get('/data/futures/funding',dependencies=[Depends(auth)])
    def funding(start: date|None=None,end: date|None=None,as_of: datetime|None=None,mode: str='strict',
                limit: int=Query(100,ge=1,le=max_rows),offset: int=Query(0,ge=0,le=100000)):
        return contracts('funding',start,end,as_of,mode,limit,offset)

    @app.get('/data/futures/open-interest',dependencies=[Depends(auth)])
    def open_interest(channel: str='oi_archive',start: date|None=None,end: date|None=None,
                      as_of: datetime|None=None,mode: str='strict',
                      limit: int=Query(100,ge=1,le=max_rows),offset: int=Query(0,ge=0,le=100000)):
        if channel not in ('oi_archive','oi_history','oi_snapshot'):
            raise HTTPException(422, '持仓量渠道无效')
        return contracts(channel,start,end,as_of,mode,limit,offset)

    @app.get('/data/macro/series',dependencies=[Depends(auth)])
    def macro_series():
        return result(macro_audit(s))

    @app.get('/data/macro',dependencies=[Depends(auth)])
    def macro(series: str, start: date|None=None,end: date|None=None,as_of: datetime|None=None,
              daily_estimates: bool=False,mode: str='point_in_time',
              limit: int=Query(100,ge=1,le=max_rows),offset: int=Query(0,ge=0,le=100000)):
        from .macro import POLICIES, query_macro, with_availability
        if series not in POLICIES or mode not in ('point_in_time','archive') or (as_of and as_of.utcoffset()!=timedelta(0)):
            raise HTTPException(422, '宏观序列、模式或 UTC 截止时间无效')
        start, end = ranged(start,end,365)
        if mode == 'archive':
            import polars as pl
            path = s.storage/'silver'/'fred'/f'{series}.parquet'
            rows = [with_availability(r) for r in pl.read_parquet(path).to_dicts()] if path.is_file() else []
        else:
            rows = query_macro(s,series,as_of or datetime.now(UTC),daily_estimates)
        values = [r for r in rows if str(start) <= r['observation_date'] <= str(end)]
        values.sort(key=lambda r: (r['observation_date'],r['realtime_start']),reverse=True)
        return page(values,'observation_date',limit,offset,source='fred')

    @app.get('/data/gold',dependencies=[Depends(auth)])
    def gold(instrument: str='DUKASCOPY:XAUUSD',interval: str='1h',quote_type: str='bid',start: date|None=None,end: date|None=None,
             limit: int=Query(100,ge=1,le=max_rows),offset: int=Query(0,ge=0,le=100000)):
        from .gold.importer import LEGACY, can_display
        if quote_type not in ('bid','ask','mid','trade') or interval not in ('1m','1h','1d'):
            raise HTTPException(422, '黄金报价类型或周期无效')
        if start or end:
            start,end = ranged(start,end,365)
        if not can_display(s,instrument):
            raise HTTPException(403,'该黄金标的没有登记私有展示许可')
        rows = query(s,instrument,interval,start,end,limit,offset,True,quote_type)
        more = len(rows)==limit and offset+limit <= 100000 and bool(
            query(s,instrument,interval,start,end,1,offset+limit,True,quote_type))
        return result(rows) | dict(meta=dict(status='HISTORICAL_SAMPLE' if rows else 'NO_DATA',
                            collection=('COLLECTION_BLOCKED' if instrument==LEGACY and
                                        not s.config['dukascopy']['automation_authorized'] else 'MANUAL_ONLY'
                                        if instrument!=LEGACY else 'IMPLEMENTED'),
                            source='dukascopy' if instrument==LEGACY else 'gold_manual',
                            first=rows[0]['open_time_utc'] if rows else None,
                            last=rows[-1]['open_time_utc'] if rows else None,
                            count=len(rows), limit=limit, offset=offset, has_more=more))

    @app.get('/research/factors',dependencies=[Depends(auth)])
    def factors(interval: str='1d',limit: int=Query(100,ge=1,le=max_rows),offset: int=Query(0,ge=0,le=100000)):
        from .factors.config import INTERVALS,load_config,selections
        from .factors.store import manifests
        if interval not in INTERVALS:
            raise HTTPException(422, '因子周期无效')
        rows = [item.metadata(interval) for item in selections(load_config(s),interval)]
        return page(rows,'id',limit,offset) | dict(snapshots=[
            dict(id=entry['id'], rows=entry['rows'],computed_at=entry['computed_at'],
                 latest=entry['identity']['last_available_at'],
                 columns=[column for item in entry['identity']['spec']['factors'] for column in item['columns']])
            for entry in sorted(manifests(s,interval),key=lambda entry: entry['computed_at'],reverse=True)[:20]])

    @app.get('/research/experiments',dependencies=[Depends(auth)])
    def experiments(id: str|None=None,limit: int=Query(20,ge=1,le=min(20,max_rows)),offset: int=Query(0,ge=0,le=100000)):
        from .factors.research import EXPERIMENTS,experiment
        from .factors.store import SHA
        if id:
            if not SHA.fullmatch(id):
                raise HTTPException(422, '实验 ID 无效')
            if not (s.storage/EXPERIMENTS/f'{id}.json').is_file():
                return page([],'id',limit,offset)
            return result(experiment(s,id))
        paths = sorted((s.storage/EXPERIMENTS).glob('*.json'),key=lambda path: path.stat().st_mtime_ns,reverse=True)
        records = [dict(id=path.stem) for path in paths if SHA.fullmatch(path.stem)]
        return page(records,'id',limit,offset)

    @app.get('/research/datasets',dependencies=[Depends(auth)])
    def datasets(limit: int=Query(100,ge=1,le=max_rows),offset: int=Query(0,ge=0,le=100000)):
        from .factors.datasets import registered
        return page(registered(s),'start',limit,offset)


    @app.get('/data/research-readiness',dependencies=[Depends(auth)])
    def research_readiness(limit: int=Query(50,ge=1,le=100),offset: int=Query(0,ge=0,le=1000)):
        from .research.point_in_time import readiness
        rows=readiness(s)
        return result(rows[offset:offset+limit]) | {'meta': {'total':len(rows),'offset':offset,'limit':limit}}

    @app.get('/research/factor-series',dependencies=[Depends(auth)])
    def factor_series(snapshot_id: str, column: str, interval: str='1h',start: date|None=None,end: date|None=None,
                      limit: int=Query(200,ge=1,le=max_rows),offset: int=Query(0,ge=0,le=100000)):
        import polars as pl
        from .factors.store import snapshot, SHA, TIME, AVAILABLE
        if interval not in ('1h','1d') or not SHA.fullmatch(snapshot_id):
            raise HTTPException(422,'因子快照参数无效')
        start,end = ranged(start,end,365)
        try:
            manifest,path = snapshot(s,interval,snapshot_id)
        except ValueError:
            raise HTTPException(404,'因子快照缺失或无法校验') from None
        names = {name for f in manifest['identity']['spec']['factors'] for name in f['columns']}
        if column not in names:
            raise HTTPException(422,'指定因子列不存在')
        bounds = pl.col(TIME).dt.date().is_between(start,end)
        slice_rows = (pl.scan_parquet(path).filter(bounds).select(TIME,AVAILABLE,column)
                      .sort(TIME,descending=True).slice(offset,limit+1).collect().to_dicts())
        return page(slice_rows,TIME,limit,0,source=manifest['identity']['spec']['source']) | dict(
            snapshot=snapshot_id, factor_column=column, requested_offset=offset)

    @app.get('/data/warehouse',dependencies=[Depends(auth)])
    def warehouse():
        layers = []
        for name in ('bronze','silver','gold','metadata'):
            root = s.storage/name
            sizes = []
            for path in root.rglob('*'):
                if path.is_file() and not path.is_symlink():
                    try:
                        sizes.append(path.stat().st_size)
                    except FileNotFoundError:
                        continue
            layers.append(dict(layer=name,files=len(sizes),bytes=sum(sizes)))
        return result(dict(layers=layers,coverage=inventory(s),sqlite_readable=True))

    return app
