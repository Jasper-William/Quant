from datetime import timedelta
from decimal import Decimal
from hashlib import sha256
import json

import pytest

from dorothy.research.validation import Study, alpha_beta, evaluate, holm, register

from test_research_pit import START, MINUTE, bar


def fixture_snapshot(settings):
    from dorothy.research.point_in_time import snapshot
    raw=b'synthetic fixture only'
    rows=[bar(i,5+i%9,verified=False) for i in range(38)]
    return snapshot(settings,rows,raw=raw,sha=sha256(raw).hexdigest(),
                    source='https://example.test/test',license_ref='https://example.test/license',code_sha='3'*40)


def fixture_plan(snapshot,**options):
    return Study(**({'snapshot':snapshot,'hypothesis':'fixture diagnostic of two entry definitions',
                    'starts':(START+6*MINUTE,), 'durations':(120,), 'fast':2,'slow':4,
                    'original_window':5,'mode':'estimate','seed':123,'holdout':'previously inspected',
                    'inference':'descriptive only'} | options))


def test_receipt_immutable_and_preregistered_evaluation(settings):
    from dorothy.research.validation import ROOT
    item=fixture_snapshot(settings)
    plan=fixture_plan(item['id'])
    receipt=register(settings,plan,'4'*40)
    assert register(settings,plan,'4'*40)==receipt
    assert register(settings,plan.model_copy(update={'seed':2}),'4'*40)['id']!=receipt['id']
    observed=evaluate(settings,receipt['id'])
    assert evaluate(settings,receipt['id'])==observed
    assert observed['paper_admission']=='BLOCKED'
    assert observed['market_qualification']=='EXPLORATORY_ONLY'
    assert observed['windows'][0]['asset_close_change'] is None
    path=settings.storage/ROOT/receipt['id']/'registration.json'
    tampered=json.loads(path.read_text())
    tampered['study']['slow']=18
    path.write_text(json.dumps(tampered))
    with pytest.raises(ValueError,match='registration changed'):
        evaluate(settings,receipt['id'])


def test_seen_history_cannot_become_independent_and_strict_result_is_blocked(settings):
    item=fixture_snapshot(settings)
    plan=fixture_plan(item['id'],mode='strict')
    receipt=register(settings,plan,'4'*40)
    report=evaluate(settings,receipt['id'])
    assert report['market_qualification']=='MODEL_BLOCKED'
    assert report['windows'][0]['decision_minutes']==0
    with pytest.raises(ValueError,match='used or overlapping'):
        register(settings,plan.model_copy(update={'intended_use':'independent_candidate'}),'4'*40)


def test_beta_hac_and_holm():
    x=[(i%13-6)/100 for i in range(100)]
    y=[0.002+1.4*v+((i*7)%9-4)*0.00004 for i,v in enumerate(x)]
    result=alpha_beta(y,x,minimum=60,bandwidth=4)
    assert result['alpha']==pytest.approx(0.002,abs=1e-5)
    assert result['beta']==pytest.approx(1.4,abs=0.001)
    assert result['alpha_95'][0]<result['alpha']<result['alpha_95'][1]
    assert alpha_beta(y[:20],x[:20],minimum=60,bandwidth=4)['status']=='N/A'
    assert alpha_beta(y,[0]*100,minimum=60,bandwidth=4)['status']=='N/A'
    assert holm([0.04,0.002,0.06])==pytest.approx([0.08,0.006,0.08])


def test_fixed_path_cost_and_survival_denominators():
    from dorothy.research.validation import cost_attribution, survival

    results=cost_attribution(path_gross='-12',fees='3',spread_slippage='0.25',
                             funding_paid='-0.5',liquidation_fee='0.75')
    assert results['net']==Decimal('-15.5') and results['cost_over_gross'] is None
    items=[
        dict(opened=False,equity=10,available=10,minimum=5,liquidated=False,completed=True),
        dict(opened=True,equity=4,available=3,minimum=5,liquidated=True,completed=False),
    ]
    summary=survival(items)
    assert summary['all']['sessions']==2
    assert summary['opened_only']=={'sessions':1,'positive_equity':1,'above_minimum':0,
                                    'no_liquidation':0,'complete':0}
