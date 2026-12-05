from datetime import datetime, timezone

from ..paper import public_quote
from .book import Rejected
from .research import overview


def step(ledger, key, instrument, historical, *, fetch=public_quote):
    """Use only the existing credential-free, read-only spot market endpoint."""
    previous = ledger.event(key)
    if previous:
        if previous['action'] != 'quote' or previous['payload'].get('instrument') != instrument:
            raise Rejected('IDEMPOTENCY_CONFLICT')
        return overview(ledger.read()) | {'flows': previous['flows'], 'duplicate': True}
    state = ledger.read()
    info = overview(state, at=datetime.now(timezone.utc))
    session = state.session
    if (session is None or state.account.config.evidence != 'PUBLIC'
            or session.config.purpose != 'PAPER' or session.status in {'ENDED', 'LIQUIDATED'}):
        raise Rejected('PUBLIC_PAPER_SESSION_REQUIRED')
    if (historical.get('model_version') == '4.1' or historical.get('status') != 'COMPLETE' or historical.get('evidence') != 'EXPLORATORY'
            or historical.get('account_evidence') != 'PUBLIC' or historical.get('reconciliation') != 'PASS'
            or historical.get('snapshot') != session.config.data_version
            or instrument not in historical.get('quotes', ())
            or not any(flow['type'] in ('FILL_OPEN', 'FILL_CLOSE')
                       and flow.get('instrument') == instrument for flow in historical.get('flows', ()))):
        raise Rejected('RECONCILED_PUBLIC_REPLAY_REQUIRED')
    rule = state.rules.get(instrument)
    if rule is None or rule.perpetual:
        raise Rejected('PUBLIC_SPOT_RULE_REQUIRED')
    if info['status'] == 'EXPIRED_AWAITING_RECOVERY' and not state.account.positions:
        raise Rejected('SESSION_EXPIRED_RUN_TICK')
    observed = fetch(instrument.split(':')[-1])
    quote = {'instrument': instrument, 'observed_at': observed['received_at'], 'available_at': observed['received_at'],
             'bid': observed['bid'], 'ask': observed['ask'], 'bid_size': observed['bid_qty'],
             'ask_size': observed['ask_qty'], 'source': observed['source'], 'source_digest': observed['raw_sha256'],
             'evidence': 'PUBLIC'}
    state, flows, duplicate = ledger.command(key, 'quote', quote)
    return overview(state) | {'flows': flows, 'duplicate': duplicate}


def run(ledger, instruments, historical, *, read_allocation, interval=5, max_cycles=None,
        fetch=public_quote, sleep=None):
    """Operator-owned loop. Its exit leaves the ledger and open exposure intact."""
    from time import sleep as wait
    from uuid import uuid4

    if not 3 <= interval <= 60 or not instruments or len(set(instruments)) != len(instruments):
        raise ValueError('invalid public paper polling configuration')
    if max_cycles is not None and not 1 <= max_cycles <= 3600:
        raise ValueError('invalid paper cycle limit')
    delay = sleep or wait
    cycles = 0
    session = ledger.read().session
    if session is None:
        raise Rejected('PUBLIC_PAPER_SESSION_REQUIRED')
    while max_cycles is None or cycles < max_cycles:
        state = ledger.read()
        if state.session.id != session.id or state.session.status in {'ENDED', 'LIQUIDATED'}:
            break
        now = datetime.now(timezone.utc)
        if now >= session.deadline:
            ledger.command(str(uuid4()), 'tick', {})
            break
        tick = str(uuid4())
        for offset, instrument in enumerate(instruments):
            try:
                step(ledger, f'{tick}:{offset}', instrument, historical, fetch=fetch)
            except Rejected:
                raise
            except (ValueError, RuntimeError):
                ledger.command(f'{tick}:interrupt', 'tick', {})
                raise
        ready = ledger.read()
        current = ready.session
        if (current.config.mode == 'AUTO' and current.status in {'READY','NO_TRADE','RUNNING'}
                and not ready.account.positions and not ready.account.orders):
            request = read_allocation()
            if request and all(signal['strategy'] == current.config.strategy for signal in request.get('signals', ())):
                ledger.command(f'{tick}:allocate', 'allocate', request)
        cycles += 1
        if max_cycles is None or cycles < max_cycles:
            delay(interval)
    state = ledger.read()
    return overview(state,at=datetime.now(timezone.utc)) | {'cycles': cycles, 'driver': 'STOPPED'}
