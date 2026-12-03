from datetime import date
from collections import deque
import hmac
import time
from fastapi import FastAPI, Depends, Header, HTTPException, Query, Request
from fastapi.responses import JSONResponse
from fastapi.exceptions import RequestValidationError
from .core import Settings
from .models import ASSETS
from .storage import coverage, query, audit
from .monitor import resources, status


def create_app(settings=None):
    s=settings or Settings()
    app=FastAPI(title='DOROTHY CORE',version='1.0.0',docs_url=None,redoc_url=None,openapi_url=None)
    calls=deque()
    async def auth(authorization: str=Header(default='')):
        token=s.secret('DOROTHY_API_TOKEN')
        if not token or not hmac.compare_digest(authorization,'Bearer '+token): raise HTTPException(401,'需要有效的 Bearer Token')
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
    @app.get('/health')
    def health(): return result({'status':'ok','version':'1.0.0'})
    @app.get('/openapi.json',dependencies=[Depends(auth)])
    def schema(): return app.openapi()
    @app.get('/docs',dependencies=[Depends(auth)])
    def docs(): return result({'schema':'/openapi.json','authentication':'Authorization: Bearer <token>'})
    @app.get('/system/status',dependencies=[Depends(auth)])
    def system_status(): return result(status(s))
    @app.get('/system/resources',dependencies=[Depends(auth)])
    def system_resources(): return result(resources(s))
    @app.get('/data/sources',dependencies=[Depends(auth)])
    def sources(): return result([{'source':n,'enabled':(bool(s.secret('FRED_API_KEY')) if n=='fred' else s.config['dukascopy'].get('automation_authorized',False) if n=='dukascopy' else True)} for n in ('binance','dukascopy','fred')])
    @app.get('/data/assets',dependencies=[Depends(auth)])
    def assets():
        import json
        with s.db() as db: return result([json.loads(r['metadata']) for r in db.execute('SELECT metadata FROM assets ORDER BY instrument_id')])
    @app.get('/data/coverage',dependencies=[Depends(auth)])
    def data_coverage(): return result(coverage(s))
    @app.get('/data/quality',dependencies=[Depends(auth)])
    def quality():
        with s.db() as db: row=db.execute("SELECT value FROM state WHERE key='last_audit'").fetchone()
        import json
        return result(json.loads(row[0]) if row else {'status':'NOT_YET_AUDITED'})
    def get_market(instrument_id, interval, start, end, limit, offset, quote_type, latest=False):
        if interval not in ('1m','1h','1d') or quote_type not in ('trade','bid','ask'): raise HTTPException(422,'周期或报价类型无效')
        if start and end and (start>end or (end-start).days>s.system['max_query_days']): raise HTTPException(422,'时间范围无效或过大')
        return result(query(s,instrument_id,interval,str(start) if start else None,str(end) if end else None,limit,offset,latest,quote_type))
    @app.get('/market/ohlcv',dependencies=[Depends(auth)])
    def market(instrument_id: str='BINANCE:SPOT:BTCUSDT',interval: str='1h',start: date|None=None,end: date|None=None,limit: int=Query(100,ge=1,le=s.system['max_query_rows']),offset: int=Query(0,ge=0,le=100000),quote_type: str='trade'):
        return get_market(instrument_id,interval,start,end,limit,offset,quote_type)
    @app.get('/market/latest',dependencies=[Depends(auth)])
    def latest(instrument_id: str='BINANCE:SPOT:BTCUSDT',interval: str='1h',quote_type: str='trade'):
        return get_market(instrument_id,interval,None,None,1,0,quote_type,True)
    @app.get('/jobs/history',dependencies=[Depends(auth)])
    @app.get('/jobs/status',dependencies=[Depends(auth)])
    def jobs(limit: int=Query(100,ge=1,le=1000),offset: int=Query(0,ge=0,le=100000)):
        with s.db() as db: return result([dict(r) for r in db.execute('SELECT * FROM jobs ORDER BY id DESC LIMIT ? OFFSET ?',(limit,offset))])
    return app
