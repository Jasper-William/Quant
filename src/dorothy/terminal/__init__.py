"""Same-origin, loopback-only views for the local DOROTHY API."""
import hmac
import json
from pathlib import Path
import secrets
import time

from fastapi import HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse

ASSETS = Path(__file__).with_name('static')
COOKIE = 'dorothy_terminal'
SESSION_LIFETIME = 8 * 3600
PUBLIC = {'terminal.css','terminal.js','login.js'}
VIEWS = ('/system/status','/system/resources','/jobs/history','/market/ohlcv','/market/latest',
         '/data/sources','/data/assets','/data/coverage','/data/quality','/data/futures/funding',
         '/data/futures/open-interest','/data/macro','/data/macro/series','/data/gold','/data/warehouse',
         '/data/research-readiness','/research/factors','/research/factor-series','/research/experiments','/research/datasets',
         '/research/forward/status','/research/microstructure/status','/micro/status','/micro/events','/micro/history','/micro/timeline')
MICRO_WRITES = frozenset(('/micro/configure', '/micro/start', '/micro/preview',
                          *('/micro/session/' + action for action in ('pause','resume','close','end','tick'))))


class Sessions:
    def __init__(self, settings):
        self.settings = settings
        self.active = {}
        self.failed = []

    def local(self, request):
        return (request.url.hostname in ('127.0.0.1','localhost')
                and request.headers.get('sec-fetch-site','same-origin') != 'cross-site')

    def same_origin(self, request):
        return self.local(request) and request.headers.get('origin') == f'{request.url.scheme}://{request.url.netloc}'

    def authorized(self, request):
        if not self.local(request):
            return False
        origin = request.headers.get('origin')
        if origin and not self.same_origin(request):
            return False
        if request.headers.get('sec-fetch-site') in ('same-site','cross-site'):
            return False
        return self.active.get(request.cookies.get(COOKIE,''),0) > time.monotonic()

    def authorize_api(self, request):
        if request.method == 'POST' and request.url.path in MICRO_WRITES:
            return self.same_origin(request) and self.authorized(request)
        return request.method == 'GET' and request.url.path in VIEWS and self.authorized(request)

    def admit(self, password):
        expected = self.settings.secret('DOROTHY_TERMINAL_PASSWORD')
        if len(expected) < 16:
            raise HTTPException(503,'Terminal 本机访问密码尚未配置')
        current = time.monotonic()
        self.failed = [stamp for stamp in self.failed if current-stamp < 60]
        if len(self.failed) >= 5:
            raise HTTPException(429,'访问尝试过多，请稍后重试')
        if not isinstance(password,str) or not hmac.compare_digest(password.encode(),expected.encode()):
            self.failed.append(current)
            raise HTTPException(401,'本机访问密码无效')
        self.active = {key: until for key, until in self.active.items() if until > current}
        if len(self.active) >= 32:
            raise HTTPException(429,'本机会话数量超出限制')
        session = secrets.token_urlsafe(32)
        self.active[session] = current+SESSION_LIFETIME
        return session


def mount_terminal(app, settings):
    sessions = Sessions(settings)

    @app.middleware('http')
    async def protect_browser(request, call_next):
        terminal = request.url.path == '/terminal' or request.url.path.startswith('/terminal/')
        if terminal and not sessions.local(request):
            return JSONResponse({'ok':False,'error':'Terminal 仅接受本机同源访问'},403)
        response = await call_next(request)
        if terminal:
            response.headers['Content-Security-Policy'] = (
                "default-src 'none'; script-src 'self'; style-src 'self'; img-src 'self' data:; "
                "connect-src 'self'; base-uri 'none'; form-action 'self'; frame-ancestors 'none'"
            )
            response.headers['X-Content-Type-Options'] = 'nosniff'
            response.headers['Referrer-Policy'] = 'no-referrer'
            response.headers['Cache-Control'] = 'no-store'
            response.headers['X-Frame-Options'] = 'DENY'
        elif request.url.path in VIEWS:
            response.headers['Cache-Control'] = 'no-store'
            response.headers['X-Content-Type-Options'] = 'nosniff'
        return response

    @app.get('/terminal')
    @app.get('/terminal/')
    def home(request: Request):
        if not sessions.authorized(request):
            return RedirectResponse('/terminal/login', status_code=303)
        return FileResponse(ASSETS/'index.html',media_type='text/html')

    @app.get('/terminal/login')
    def login_page():
        return FileResponse(ASSETS/'login.html',media_type='text/html')

    @app.get('/terminal/static/{filename}')
    def static(filename: str):
        if filename not in PUBLIC:
            raise HTTPException(404,'静态资源不存在')
        return FileResponse(ASSETS/filename)

    @app.post('/terminal/session')
    async def login(request: Request):
        if not sessions.same_origin(request) or request.headers.get('content-type','').split(';')[0] != 'application/json':
            raise HTTPException(403,'会话仅接受本机同源 JSON 请求')
        body = bytearray()
        async for chunk in request.stream():
            body.extend(chunk)
            if len(body) > 2048:
                raise HTTPException(413,'登录请求过大')
        try:
            credentials = json.loads(body)
            password = credentials.get('password') if isinstance(credentials,dict) else None
        except (ValueError,UnicodeError):
            raise HTTPException(422,'登录请求无效') from None
        token = sessions.admit(password)
        response = JSONResponse({'ok':True})
        response.set_cookie(COOKIE,token,max_age=SESSION_LIFETIME,httponly=True,samesite='strict',
                            secure=request.url.scheme=='https',path='/')
        return response

    @app.delete('/terminal/session')
    async def logout(request: Request):
        if not sessions.same_origin(request):
            raise HTTPException(403,'会话仅接受本机同源请求')
        sessions.active.pop(request.cookies.get(COOKIE,''),None)
        response = JSONResponse({'ok':True})
        response.delete_cookie(COOKIE,path='/',samesite='strict',httponly=True,
                               secure=request.url.scheme=='https')
        return response

    @app.post('/terminal/logout')
    async def logout(request: Request):
        if not sessions.same_origin(request):
            raise HTTPException(403,'会话仅接受本机同源请求')
        sessions.active.pop(request.cookies.get(COOKIE,''),None)
        response = JSONResponse({'ok':True})
        response.delete_cookie(COOKIE,httponly=True,samesite='strict')
        return response

    return sessions
