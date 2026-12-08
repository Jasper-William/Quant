import json
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest

from dorothy.quant.micro.network import Network
from dorothy.research.microstructure import formal, formal_binding, formal_route
from dorothy.research.microstructure.capture_policy import GIB, STAGE2_PRODUCTS, STAGE2_SESSION
from dorothy.research.microstructure.capture_session import capture_profile, inspect_session, run_capture, seal, verified
from dorothy.research.microstructure.feed import FORMAL_CHANNELS, CaptureSettings
from dorothy.research.microstructure.store import canonical, checksum

from test_v51_microstructure import T, storage
from test_v513_stage2_preflight import swaps

REVISION = 'a'*40


@pytest.fixture
def protocol(tmp_path, monkeypatch):
    parent = tmp_path/'parent.json'
    parent.write_bytes(canonical({'version':'PARENT','min_samples':240,'min_utc_day_blocks':14}))
    runner = tmp_path/'runner.py'
    runner.write_text('# fixture\n')
    path = tmp_path/formal_binding.PROTOCOL_FILE
    starts = [day+'T00:00:00+00:00' for day in formal_binding.BOUNDS]
    doc = {'version':formal_binding.PROTOCOL, 'decision_id':formal_binding.DECISION,
           'parent_protocol':{'version':'PARENT','file_sha256':checksum(parent.read_bytes())},
           'min_samples':240,'min_utc_day_blocks':14,
           'preregistration_valid':False, 'registration_status':formal_binding.RETROSPECTIVE,
           'confirmatory_research_admission':'BLOCKED',
           'windows':{name:{'start_utc':starts[i],'end_utc_exclusive':starts[i+1],
                            'calendar_days':(14,14,28)[i]} for i,name in enumerate(formal_binding.SPLITS)},
           **dict(zip(formal_binding.KEYS,starts))}

    def rewrite(pin=True):
        path.write_bytes(canonical(doc))
        digest = checksum(path.read_bytes())
        if pin:
            monkeypatch.setattr(formal_binding,'PROTOCOL_SHA256',digest)
        return digest

    digest = rewrite()
    return SimpleNamespace(path=path, parent=parent, runner=runner, doc=doc, rewrite=rewrite, digest=digest,
                           runner_digest=checksum(runner.read_bytes()))


def bind(protocol, digest=None, **overrides):
    arguments = {'revision':REVISION,'runner':protocol.runner,'runner_digest':protocol.runner_digest,
                 'raw_allowed':True} | overrides
    return formal_binding.load_binding(protocol.path,digest or protocol.digest,protocol.parent,**arguments)


def test_frozen_protocol_raw_only_and_runner_identity(protocol):
    result = bind(protocol)
    assert result['preregistration_valid'] is False and result['confirmatory_research_admission']=='BLOCKED'
    assert result['capture_purpose']=='RAW_MARKET_DATA_CAPTURE'
    with pytest.raises(ValueError,match='MM03_RAW_CAPTURE_FORBIDDEN'):
        bind(protocol,raw_allowed=False)
    with pytest.raises(ValueError,match='MM03_RUNNER_IDENTITY_MISMATCH'):
        bind(protocol,runner_digest='0'*64)


def test_modified_protocol_and_untrusted_digest_are_rejected(protocol):
    with pytest.raises(ValueError,match='MM03_PROTOCOL_SHA_MISMATCH'):
        bind(protocol,'0'*64)
    protocol.path.write_bytes(protocol.path.read_bytes()+b' ')
    with pytest.raises(ValueError,match='MM03_PROTOCOL_SHA_MISMATCH'):
        bind(protocol)
    with pytest.raises(ValueError,match='MM03_PROTOCOL_SHA_MISMATCH'):
        bind(protocol,checksum(protocol.path.read_bytes()))


@pytest.mark.parametrize(('edit','code'), [
    (lambda doc:doc.pop('decision_id'),'MM03_PROTOCOL_FIELDS_INVALID'),
    (lambda doc:doc['windows'].pop('Validation'),'MM03_WINDOW_MISMATCH'),
    (lambda doc:doc['windows']['Holdout'].update(end_utc_exclusive='2027-01-20T00:00:00Z'),'MM03_WINDOW_MISMATCH'),
    (lambda doc:doc['windows']['Validation'].update(start_utc='2026-12-07T00:00:00Z'),'MM03_WINDOW_MISMATCH'),
    (lambda doc:doc.update(confirmatory_research_admission='PASS'),'MM03_PREREGISTRATION_STATUS_MISMATCH'),
    (lambda doc:doc.update(min_samples=1),'MM03_PARENT_PROTOCOL_MISMATCH'),
])
def test_protocol_structure_rejected_even_with_matching_fixture_hash(protocol,edit,code):
    edit(protocol.doc)
    with pytest.raises(ValueError,match=code):
        bind(protocol,protocol.rewrite())


def test_formal_cli_blocks_before_store_without_route(protocol, monkeypatch, tmp_path, capsys):
    monkeypatch.setattr(formal,'verify_revision',lambda *_: None)
    monkeypatch.setattr(formal,'CONFIG',protocol.parent)
    assert formal.main(['--release-sha',REVISION,'--runner-sha256',checksum(Path(formal.__file__).read_bytes()),
                        '--protocol-file',str(protocol.path),'--protocol-sha256',protocol.digest,
                        '--settings-home',str(tmp_path/'never-created')])==2
    assert json.loads(capsys.readouterr().out)['reason']=='MM03_ROUTE_EVIDENCE_REQUIRED'
    assert not (tmp_path/'never-created').exists()


@pytest.mark.parametrize('corrupt',[False,True])
def test_bound_start_plan_is_validated_and_frozen_before_feed(protocol,monkeypatch,swaps,corrupt):
    store,rules = swaps
    monkeypatch.setattr('dorothy.research.microstructure.store.shutil.disk_usage',
                        lambda _:SimpleNamespace(free=35*GIB))
    cfg = CaptureSettings()
    binding = bind(protocol)
    profile = capture_profile(cfg,STAGE2_SESSION,STAGE2_PRODUCTS,FORMAL_CHANNELS,120)
    provenance = {'capture_name':formal_binding.CAPTURE,'protocol_binding':binding,
                  'runner_sha256':binding['runner_sha256'],'release_commit':REVISION,
                  'route_identity':formal_route.VERIFIED_ROUTE,'capture_config':profile}
    if corrupt:
        profile['limits']['max_files'] -= 1
    plans = []

    async def collector(_write, **options):
        path, = store.folder('sessions').glob('*.start.json')
        observed = verified(path)
        plans.append(observed)
        assert observed['body']['provenance']['protocol_binding']==binding
        assert options['utc_deadline_ms']==observed['body']['deadline_ms']==T+7200000
        with pytest.raises(ValueError,match='immutable'):
            seal(path,{'replace':True})
        return {'frames':0}

    args = dict(rules=rules,errors={},network=Network(),seconds=7200,products=STAGE2_PRODUCTS,
                channels=FORMAL_CHANNELS,limits=STAGE2_SESSION,cfg=cfg,provenance=provenance,
                clock=lambda:T,capture_run=collector)
    with store.writer():
        if corrupt:
            with pytest.raises(ValueError,match='MM03_SESSION_PLAN_MISMATCH'):
                run_capture(store,**args)
            assert not plans and not list(store.folder('sessions').glob('*.start.json'))
            return
        result = run_capture(store,**args)
    recovered = inspect_session(store,result['session_id'])
    assert recovered['start_sha256']==plans[0]['sha256']
    assert recovered['plan']==plans[0]['body']
    assert 'secret' not in canonical(recovered['plan']).decode()


def test_route_requires_controller_identity_and_exact_live_socket(monkeypatch):
    loopback = 'http://127.0.0.1:1234'
    monkeypatch.setattr('dorothy.quant.micro.network.getproxies',lambda:{'https':loopback})
    monkeypatch.setattr(formal_route,'listener_pid',lambda _port:11)
    route = formal_route.RouteVerifier('http://127.0.0.1:1235','8.8.8.8')
    responses = {'/configs':{'mode':'global'},'/proxies':{'proxies':{'GLOBAL':{'now':formal_route.NODE}}},
                 '/connections':{'connections':[{'metadata':{'host':'ws.okx.com','sourcePort':'4321'},
                                                 'chains':[formal_route.NODE,'GLOBAL']}]}}
    monkeypatch.setattr(route,'query',responses.__getitem__)
    route.verify_socket('wss://ws.okx.com/ws/v5/public',('127.0.0.1',4321))
    with pytest.raises(formal_route.RouteBlocked,match='MM03_OKX_CONNECTION_ROUTE_UNPROVEN'):
        route.verify_socket('wss://ws.okx.com/ws/v5/public',('127.0.0.1',9999))
    responses['/configs']['mode'] = 'rule'
    with pytest.raises(formal_route.RouteBlocked,match='MM03_PROXY_MODE_MISMATCH'):
        route.current_selection()


def test_route_controller_credentials_are_not_persisted(monkeypatch):
    with pytest.raises(formal_route.RouteBlocked,match='MM03_ROUTE_CONFIGURATION_INVALID'):
        formal_route.RouteVerifier('http://user:fixture-password@127.0.0.1:1235','8.8.8.8')
    rest = formal.RoutedREST(network=Network())
    response = httpx.Response(200,request=httpx.Request('GET','https://www.okx.com/api/v5/public/time'),
                              extensions={'network_stream':SimpleNamespace(get_extra_info=lambda _:('127.0.0.1',1234))})
    rest.record_socket(response)
    assert rest.connection==('https://www.okx.com/api/v5/public/time',('127.0.0.1',1234))


def test_route_requires_expected_exit_even_with_matching_controller(monkeypatch):
    monkeypatch.setattr('dorothy.quant.micro.network.getproxies',lambda:{'https':'http://127.0.0.1:1234'})
    monkeypatch.setattr(formal_route,'listener_pid',lambda _:11)
    route = formal_route.RouteVerifier('http://127.0.0.1:1235','8.8.8.8')
    monkeypatch.setattr(route,'current_selection',lambda:None)

    snapshot = 'ip=8.8.8.8\nloc=TW\n'

    class Client:
        def __init__(self, *, proxy, trust_env, timeout):
            assert proxy == 'http://127.0.0.1:1234' and trust_env is False

        def __enter__(self):
            return self

        def __exit__(self, *_):
            pass

        def get(self,url,*,follow_redirects):
            assert follow_redirects is False
            return httpx.Response(200,text=snapshot,request=httpx.Request('GET',url))

    monkeypatch.setattr(formal_route.httpx,'Client',Client)
    assert route.preflight()['egress_matches_pinned_provider_ip']
    snapshot = 'ip=1.1.1.1\nloc=TW\n'
    with pytest.raises(formal_route.RouteBlocked,match='MM03_PROXY_EXIT_MISMATCH'):
        route.preflight()


def test_prior_mm03_start_blocks_repeat_and_old_manifest_is_compatible(tmp_path):
    sessions = tmp_path/'fixture'/'evidence'/'sessions'
    sessions.mkdir(parents=True)
    seal(sessions/'old.start.json',{'provenance':{'release_commit':REVISION}})
    formal.ensure_new_capture(tmp_path)
    seal(sessions/'new.start.json',{'provenance':{'capture_name':formal_binding.CAPTURE}})
    with pytest.raises(ValueError,match='MM03_FORMAL_CAPTURE_ALREADY_STARTED'):
        formal.ensure_new_capture(tmp_path)
