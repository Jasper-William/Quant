from dataclasses import replace
from datetime import datetime, timezone
from decimal import Decimal

import pytest

from dorothy.quant.micro.book import Account, Rejected
from dorothy.quant.micro.capital_policy import LEGACY, VERSION, limits, policy, ratio, target_allowed
from dorothy.quant.micro.models import AccountConfig
from dorothy.quant.micro.policy import capital_admission
from dorothy.research.microstructure.paper import capital, Paper, Order, taker
from test_v51_microstructure import T, SYM, storage, persist, msg, quote

FX = {'source':'SYNTHETIC_FIXTURE','observed_ms':T,'usdt_per_cny':str(Decimal(1)/Decimal('7.20'))}


@pytest.mark.parametrize('tier,expected',[(100,'.36'),(200,'.30'),(300,'.30')])
def test_registered_ratio_and_fixed_target(tier,expected):
    d=policy()
    assert d['approved_date']=='2026-12-05' and len(d['config_sha256'])==64
    assert ratio(tier)==Decimal(expected)
    assert limits(tier,Decimal(tier)/Decimal('7.2'))['ratio']==Decimal(expected)
    assert not target_allowed(tier,13,7)
    assert target_allowed(tier,13,Decimal('5.10'))


def test_legacy_gate_and_explicit_new_paper_version():
    now=datetime.fromtimestamp(T/1000,timezone.utc)
    values={'initial_cny':100,'fx':{'observed_at':now,'source':'SYNTHETIC','cny_per_usdt':'7.20'}}
    prior=AccountConfig.model_validate(values)
    assert 'capital_policy' not in prior.model_dump()
    with pytest.raises(Rejected,match='CAPITAL_100_ORIGINAL_POLICY_MISSING'):
        capital_admission(Account.open(prior))
    new=AccountConfig.model_validate(values|{'capital_policy':VERSION})
    assert capital_admission(Account.open(new))['policy_version']==VERSION


def test_round_down_can_land_below_target_but_not_below_venue_minimum(storage):
    _, rule = storage
    spot=replace(rule,symbol='BTC-USDT',multiplier=Decimal(1),lot=Decimal('.000001'),minimum=Decimal('.000001'))
    feasible=capital(spot,price=45000,cny=100,fx=FX,now_ms=T,venue_min_notional=5)
    assert feasible['status']=='CAPITAL_SCENARIO_FEASIBLE'
    assert feasible['target_usdt']=='5.10' and Decimal('5')<=Decimal(feasible['rounded_order_notional_usdt'])<Decimal('5.10')
    assert feasible['gate']==VERSION and feasible['legacy_gate']==LEGACY
    too_coarse=replace(spot,lot=Decimal('.00001'),minimum=Decimal('.00001'))
    assert capital(too_coarse,price=45000,cny=100,fx=FX,now_ms=T,venue_min_notional=5)['status']=='INFEASIBLE'
    swap=replace(rule,lot=Decimal('.01'),minimum=Decimal('.01'),multiplier=Decimal('.01'))
    cap=capital(swap,price=45000,cny=100,fx=FX,now_ms=T)
    assert cap['maximum_native']=='0.01' and cap['rounded_order_notional_usdt']=='4.5000'
    assert capital(swap,price=45000,cny=100,fx=FX,now_ms=T,available_usdt='4')['status']=='INFEASIBLE'


def test_new_paper_gate_blocks_opening_above_cap_and_resume_keeps_fx(storage):
    store, rule=storage
    rows=persist(storage,msg('books',0),quote(1,1,az='20'),quote(100,2,1,az='20'))
    paper=Paper(store,create=True)
    paper.start(capital_usdt=None,tier_cny=100,fx=FX,code_sha='a'*40,now_ms=T)
    order=Order(SYM,'buy',6,T+10,50)
    fill=taker(rows,order,rule,fee_bps=3)
    result=paper.append('above',order,fill,account='SWAP',now_ms=T+100,evidence='fixture')
    assert result['payload']['status']=='CAPITAL_POLICY_BLOCKED'
    size=Order(SYM,'buy',Decimal('5.1')/Decimal('1.01'),T+11,50)
    # Fixture uses a representable ceiling strictly inside the exact cap.
    size=replace(size,native=Decimal('5.049504950495049504950495050'))
    fill=taker(rows,size,rule,fee_bps=3)
    result=paper.append('within',size,fill,account='SWAP',now_ms=T+101,evidence='fixture')
    assert result['payload']['status']=='FILLED'
    paper.stop(now_ms=T+200)
    assert paper.start(capital_usdt=None,tier_cny=100,fx=FX,code_sha='a'*40,now_ms=T+86_400_001)['status']=='START'
