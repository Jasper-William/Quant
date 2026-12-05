"""Validate the frozen study definition before opening an isolated evidence root."""
from datetime import timedelta
from hashlib import sha256
import json
from pathlib import Path
import subprocess

from ..v4_5.run import protocol as verify_parent
from ..v4_5.validation import add_months
from .ledger import Ledger, digest, dt, now, stamp

CONFIG = Path('configs/v5.0/forward_preregistration.yaml')
RECEIPT = Path('docs/v5.0/forward_definition_receipt.json')
SAFETY = {'live':False,'orders':False,'research':True,'max_leverage':'1','short':False,
          'margin':False,'capital_100_gate':'capital-v4.2-pending-muse'}


def definition(repo):
    repo = Path(repo)
    raw = (repo/CONFIG).read_bytes()
    plan = json.loads(raw)
    receipt = json.loads((repo/RECEIPT).read_bytes())
    _, parent = verify_parent(repo)
    if (sha256(raw).hexdigest() != receipt['definition_sha256']
            or parent['registration_id'] != plan['parent_id'] or plan['study'] != 'PROJECT_A_FORWARD_V1'
            or receipt['parent_id'] != plan['parent_id'] or plan['safety'] != SAFETY):
        raise ValueError('forward definition or parent receipt changed')
    for path, expected in plan['parent_files'].items():
        if sha256((repo/path).read_bytes()).hexdigest() != expected:
            raise ValueError('frozen parent evidence changed')
    return plan, receipt


def register(repo, root, *, replay=False):
    plan, receipt = definition(repo)
    code = subprocess.check_output(['git','-C',str(repo),'rev-parse','HEAD'], text=True).strip()
    if not replay and subprocess.check_output(['git','-C',str(repo),'status','--porcelain']):
        raise ValueError('formal registration requires a clean source commit')
    registered_at = now()
    material = {'study':plan['study'],'definition':plan,'code_sha':code,'registered_at':stamp(registered_at),
                'mode':'REPLAY' if replay else 'FORWARD','config_hash':receipt['definition_sha256']}
    ident = digest(material)
    context = {key:material[key] for key in ('code_sha','config_hash')} | {'registration_id':ident}
    ledger = Ledger(root,create=True)
    with ledger.transaction(recorded_at=registered_at,context=context) as tx:
        tx.add('registered','registration',registered_at,material,reason='PROTOCOL_FROZEN')
    return ident


def activate(ledger, *, fixture_clock=None):
    rows = ledger.verified()
    registration = rows[0]
    plan = registration['payload']
    if fixture_clock is not None and plan['mode'] != 'REPLAY':
        raise ValueError('formal activation takes time from the system clock')
    at = fixture_clock or now()
    if at < dt(plan['registered_at']):
        raise ValueError('activation before registration')
    day = at.date()+timedelta(days=1)
    # Only a new, complete session is eligible after activation.
    with ledger.transaction(recorded_at=at) as tx:
        if 'activated' in tx.keys:
            return tx.keys['activated']['payload']
        replay = plan['mode']=='REPLAY'
        result = {'armed_at':stamp(at),'activated_at':stamp(at) if replay else None,
                  'first_eligible_session':str(day),'target_date':str(add_months(day,24)) if replay else None,
                  'mode':plan['mode']}
        tx.add('activated','activation',at,result,reason='EXPLICIT_ISOLATED_REPLAY' if replay else 'ARMED_PENDING_FIRST_CAPTURE')
        return result
