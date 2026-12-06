"""Versioned single-leg PAPER capital policy. Venue minimums remain independent."""
from decimal import Decimal
from functools import lru_cache
from hashlib import sha256
import json
from pathlib import Path

from ..cost import amount

VERSION = 'capital-v5.1.1-paper'
LEGACY = 'capital-v4.2-pending-muse'
FILE = Path(__file__).resolve().parents[4] / 'configs' / 'v5.1.1' / 'capital_policy.json'


@lru_cache(maxsize=1)
def policy():
    data = json.loads(FILE.read_bytes())
    supplied = data.pop('config_sha256')
    canonical = json.dumps(data,ensure_ascii=False,sort_keys=True,separators=(',',':')).encode()
    if (sha256(canonical).hexdigest() != supplied or data['policy_version'] != VERSION
            or data['ratio_semantics'] != 'SINGLE_LEG_OPENING_NOTIONAL_OVER_AVAILABLE_FUNDS'
            or data['minimum_applied_at'] != 'PRE_ROUND_TARGET_EXCLUDES_FEES'):
        raise ValueError('CAPITAL_POLICY_INTEGRITY_FAILED')
    return data | {'config_sha256':supplied}


def ratio(cny):
    return next((Decimal(value) for key,value in policy()['capital_tier_cny'].items()
                 if Decimal(key)==amount(cny)),None)


def limits(cny, available):
    position = ratio(cny)
    if position is None:
        raise ValueError('CAPITAL_TIER_NOT_APPROVED')
    value = policy()
    floor = Decimal(value['minimum_order_notional_usdt'])
    cap = max(amount(available) * position, floor)
    return {'ratio':position, 'minimum_pre_round':floor,'maximum_target':cap,'policy_version':VERSION,
            'config_sha256':value['config_sha256']}


def target_allowed(cny, available, target):
    values = limits(cny,available)
    return values['minimum_pre_round'] <= amount(target) <= min(amount(available), values['maximum_target'])


def summary():
    return {**policy(),'status':'PAPER_POLICY_ACTIVE','legacy_gate':LEGACY,'live_trading':False}
