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
    if (historical.get('status') != 'COMPLETE' or historical.get('evidence') != 'EXPLORATORY'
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
