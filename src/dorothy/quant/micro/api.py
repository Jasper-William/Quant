import json
from datetime import datetime, timezone
from typing import Annotated, Literal

from fastapi import Depends, Header, HTTPException, Query, Request
from fastapi.responses import JSONResponse
from pydantic import Field

from .book import Rejected, projected_costs
from .models import AccountConfig, Identifier, Leg, Model, SessionConfig
from .portfolio import stress
from .policy import cost_preflight
from .research import overview
from .session import Engine
from .store import Ledger, canonical, ledger_path


class Preview(Model):
    legs: tuple[Leg, ...] = Field(min_length=1, max_length=2)


def mount_micro(app, settings, auth, terminal):
    ledger = Ledger(ledger_path(settings))

    def response(value):
        return JSONResponse(content=json.loads(canonical({'ok': True, 'data': value})),
                            headers={'Cache-Control': 'no-store'})

    def local(request):
        if not terminal.local(request):
            raise HTTPException(403, '模拟盘仅接受本机同源访问')
        if 'origin' in request.headers and not terminal.same_origin(request):
            raise HTTPException(403, '来源不匹配')

    async def read_access(request: Request, authorization: Annotated[str, Header()] = ''):
        local(request)
        await auth(request, authorization)

    async def write_access(request: Request, authorization: Annotated[str, Header()] = ''):
        local(request)
        if authorization:
            await auth(request, authorization)
        elif not terminal.same_origin(request) or not terminal.authorized(request):
            raise HTTPException(403, '需要认证的本机同源会话')
        else:
            # Use the existing shared API throttle for authenticated cookie access.
            await auth(request, authorization)

    def execute(ident, action, body=None):
        try:
            state, flows, duplicate = ledger.command(ident, action, body or {})
        except Rejected:
            raise HTTPException(409, '请求与已保存事件冲突') from None
        return response(overview(state) | {'flows': flows, 'duplicate': duplicate})

    @app.get('/micro/status', dependencies=[Depends(read_access)])
    def status():
        return response(overview(ledger.read(), at=datetime.now(timezone.utc)))

    @app.get('/micro/events', dependencies=[Depends(read_access)])
    def events(session: Identifier | None = None, limit: int = Query(50, ge=1, le=100),
               before: int | None = Query(None, ge=1)):
        return response(ledger.events(session, limit=limit, before=before))

    @app.get('/micro/history', dependencies=[Depends(read_access)])
    def history():
        return response([overview(state) for state in ledger.sessions(30)])

    @app.get('/micro/timeline', dependencies=[Depends(read_access)])
    def timeline(session: Identifier, limit: int = Query(150, ge=5, le=200)):
        return response(ledger.timeline(session, limit=limit))

    @app.post('/micro/configure', dependencies=[Depends(write_access)])
    def configure(body: AccountConfig, idempotency_key: Annotated[Identifier, Header(alias='X-Idempotency-Key')]):
        return execute(idempotency_key, 'configure', body.model_dump(mode='json'))

    @app.post('/micro/start', dependencies=[Depends(write_access)])
    def start(body: SessionConfig, idempotency_key: Annotated[Identifier, Header(alias='X-Idempotency-Key')]):
        if body.purpose != 'PAPER':
            raise HTTPException(422, '历史回放与压力测试使用隔离 CLI')
        return execute(idempotency_key, 'start', body.model_dump(mode='json'))

    @app.post('/micro/session/{action}', dependencies=[Depends(write_access)])
    def control(action: Literal['pause', 'resume', 'close', 'end', 'tick'],
                idempotency_key: Annotated[Identifier, Header(alias='X-Idempotency-Key')]):
        return execute(idempotency_key, action)

    @app.post('/micro/preview', dependencies=[Depends(write_access)])
    def preview(body: Preview):
        engine = Engine(ledger.read(), datetime.now(timezone.utc))
        try:
            plans = engine.gate(body.legs)
        except Rejected as error:
            return response({'decision': 'REJECT', 'reason': str(error)})
        metrics = engine.account.metrics(engine.state.quotes)
        notionals = {plan.rule.id: plan.notional * plan.leg.direction.sign for plan in plans}
        adverse = {key: -engine.limits.stress_move if value > 0 else engine.limits.stress_move
                   for key,value in notionals.items()}
        return response({'decision': 'ALLOW', 'plans': plans, 'metrics': metrics,
                         'preflight': [cost_preflight(plan,engine.state.quotes[plan.rule.id],engine.account,
                                                      engine.limits,quotes=engine.state.quotes) for plan in plans],
                         'projected_gross': metrics['gross'] + sum(abs(value) for value in notionals.values()),
                         'projected_net': metrics['net'] + sum(notionals.values()),
                         'cost_scenarios': [projected_costs(plan,engine.state.quotes[plan.rule.id],
                                                           engine.account.config.principal) for plan in plans],
                         'stress': stress(notionals, adverse, metrics['equity'])})
