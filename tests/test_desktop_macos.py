"""Injected product-framework protocol tests only; no macOS APIs are invoked."""
from types import SimpleNamespace
import pytest
from comsol_mcp._desktop_macos import MacOSFrameworkGateway, MacOSAccessibilityObserver, MacOSDesktopAdapter
from comsol_mcp._desktop_platforms import create_native_metadata_adapter
from comsol_mcp._desktop_service import DesktopOperationError, WindowIdentity, WindowObservation, UNSUPPORTED_CONTROL, MODEL_BINDING_UNKNOWN

ID = WindowIdentity('macos', 'CGWindow:7', 123, 'birth:123', 'uid:test', 'session:test', '6.4.0.293')

class AX:
    kAXValueCGPointType = 'point'
    kAXValueCGSizeType = 'size'
    def __init__(self):
        self.trust = True
        self.calls = []
        self.window = {'AXPosition': SimpleNamespace(x=10,y=20), 'AXSize': SimpleNamespace(width=100,height=90),
                       'AXTitle':'COMSOL fixture', 'AXRole':'AXWindow', 'AXChildren':[]}
        self.windows = [self.window]
    def AXIsProcessTrusted(self):
        self.calls.append('nonprompt-trust')
        return self.trust
    def AXUIElementCreateApplication(self, pid):
        self.calls.append(('application',pid))
        return {'AXWindows':self.windows}
    def AXUIElementSetMessagingTimeout(self, _element, timeout):
        assert 0 < timeout <= 5.0
        return 0
    def AXUIElementCopyAttributeValue(self, element, name, _):
        self.calls.append(('attribute',name))
        return (0,element[name]) if name in element else (-25212,None)
    def AXValueGetValue(self, value, kind, _):
        return True,value

class Q:
    kCGWindowListOptionIncludingWindow=8
    kCGWindowNumber='number';kCGWindowOwnerPID='pid';kCGWindowBounds='bounds';kCGWindowName='title'
    def __init__(self):
        self.screen=True;self.calls=[]
        self.info={'number':7,'pid':123,'bounds':{'X':10,'Y':20,'Width':100,'Height':90},'title':'COMSOL fixture'}
    def CGPreflightScreenCaptureAccess(self):
        self.calls.append('nonprompt-screen')
        return self.screen
    def CGWindowListCopyWindowInfo(self, option, number):
        self.calls.append(('single-window',option,number))
        return [self.info]

@pytest.fixture
def gateway():
    ax,q=AX(),Q()
    return MacOSFrameworkGateway(lambda:(ax,q)),ax,q

def test_gateway_lazy_until_explicit_probe():
    calls=[]
    ax,q=AX(),Q()
    g=MacOSFrameworkGateway(lambda: calls.append('load') or (ax,q))
    assert calls==[] and ax.calls==[] and q.calls==[]
    assert g.permissions()['permission_scope']=='ACTUAL_PRODUCT_CALLER_ONLY_NOT_CUA_CERTIFICATION'
    g.permissions()
    assert calls==['load']


@pytest.mark.parametrize("code,name,transient", [
    (-25204, "cannot_complete", True),
    (-25212, "no_value", True),
    (-25205, "attribute_unsupported", False),
    (-25211, "api_disabled", False),
])
def test_axwindows_error_retains_numeric_code_attribute_scope_and_retry_class(code, name, transient):
    ax, q = AX(), Q()
    ax.AXUIElementCopyAttributeValue = lambda *_args: (code, None)
    gateway = MacOSFrameworkGateway(lambda: (ax, q))
    with pytest.raises(DesktopOperationError) as caught:
        gateway.attribute({}, "AXWindows", scope="application_window_map")
    error = caught.value
    assert error.diagnostics == {
        "kind": "AX_ERROR", "ax_error_code": code, "ax_error_name": name,
        "attribute": "AXWindows", "scope": "application_window_map",
        "readiness_transient": transient,
    }
    assert error.safe_retry is False
    assert str(code) in str(error) and "AXWindows" in str(error) and "application_window_map" in str(error)


def test_axwindows_no_value_is_not_transient_outside_application_window_map():
    ax, q = AX(), Q()
    ax.AXUIElementCopyAttributeValue = lambda *_args: (-25212, None)
    gateway = MacOSFrameworkGateway(lambda: (ax, q))
    with pytest.raises(DesktopOperationError) as caught:
        gateway.attribute({}, "AXChildren", scope="owned_window_tree")
    assert caught.value.diagnostics["ax_error_code"] == -25212
    assert caught.value.diagnostics["attribute"] == "AXChildren"
    assert caught.value.diagnostics["scope"] == "owned_window_tree"
    assert caught.value.diagnostics["readiness_transient"] is False


@pytest.mark.parametrize("attribute,scope,code,name,transient", [
    ("AXPosition", "window_association", -25204, "cannot_complete", True),
    ("AXSize", "window_association", -25212, "no_value", True),
    ("AXPosition", "window_association", -25205, "attribute_unsupported", False),
    ("AXSize", "owned_window_tree", -25212, "no_value", False),
    ("AXWindows", "window_association", -25204, "cannot_complete", False),
])
def test_exact_window_geometry_readiness_errors_are_structured_and_narrow(
        attribute, scope, code, name, transient):
    ax, q = AX(), Q()
    ax.AXUIElementCopyAttributeValue = lambda *_args: (code, None)
    gateway = MacOSFrameworkGateway(lambda: (ax, q))
    with pytest.raises(DesktopOperationError) as caught:
        gateway.attribute({}, attribute, scope=scope)
    assert caught.value.diagnostics == {
        "kind": "AX_ERROR", "ax_error_code": code, "ax_error_name": name,
        "attribute": attribute, "scope": scope, "readiness_transient": transient,
    }


@pytest.mark.parametrize("geometry", [
    (10, 20, 0, 90), (10, 20, -1, 90), (10, 20, 100, 0),
    (10, 20, float("nan"), 90), (10, 20, 100, float("inf")),
    (10, 20, True, 90),
])
def test_window_association_rejects_empty_or_nonfinite_geometry(gateway, geometry):
    g, ax, q = gateway
    ax.window["AXPosition"] = SimpleNamespace(x=geometry[0], y=geometry[1])
    ax.window["AXSize"] = SimpleNamespace(width=geometry[2], height=geometry[3])
    with pytest.raises(DesktopOperationError):
        g.window_tree(ID)

def test_missing_framework_does_not_prompt_or_enable_control():
    def missing():raise ImportError('fixture missing')
    a=MacOSAccessibilityObserver(gateway=MacOSFrameworkGateway(missing))
    value=a.status()
    assert value['permission_status']=='UNKNOWN' and value['control_status']==UNSUPPORTED_CONTROL
    assert value['product_observer_error']=='WINDOW_METADATA_UNAVAILABLE'

def test_permission_bits_separate_and_do_not_enable_controls(gateway):
    g,ax,q=gateway;q.screen=False
    a=MacOSAccessibilityObserver(gateway=g)
    value=a.status()
    assert value['accessibility_trusted'] is True and value['screen_capture_allowed'] is False
    assert value['control_status']==UNSUPPORTED_CONTROL and value['selector_profile']=='UNOBSERVED'
    assert value['model_binding']=='UNVERIFIED'

def test_tree_reads_exact_associated_window_not_other_app_or_model(gateway):
    g,ax,q=gateway
    value=g.window_tree(ID)
    assert value['scope']=='TARGET_WINDOW_AX_METADATA_ONLY' and value['model_binding']=='UNVERIFIED'
    assert len(value['nodes'])==1
    assert q.calls[-1]==('single-window',8,7)
    assert ('application',123) in ax.calls
    assert not any('Value' in str(call) for call in ax.calls)


def test_optional_node_attribute_unsupported_is_explicit_and_does_not_claim_control(gateway):
    g, ax, _q = gateway
    original = ax.AXUIElementCopyAttributeValue
    def copy(element, name, options):
        if name == 'AXSubrole':return -25205, None
        return original(element, name, options)
    ax.AXUIElementCopyAttributeValue = copy
    value = g.window_tree(ID)
    node = value['nodes'][0]
    assert value['truncated'] is False
    assert node['attribute_observations']['AXSubrole'] == {
        'status':'ATTRIBUTE_UNSUPPORTED','ax_error_code':-25205,
        'ax_error_name':'attribute_unsupported','scope':'owned_window_tree'}
    assert value['model_binding']=='UNVERIFIED'
    assert 'control_status' not in value


@pytest.mark.parametrize('code,name', [(-25205,'ATTRIBUTE_UNSUPPORTED'),(-25212,'NO_VALUE')])
def test_unavailable_children_are_recorded_and_prevent_complete_tree_claim(gateway,code,name):
    g, ax, _q = gateway
    original = ax.AXUIElementCopyAttributeValue
    def copy(element, attribute, options):
        if attribute == 'AXChildren':return code, None
        return original(element, attribute, options)
    ax.AXUIElementCopyAttributeValue = copy
    value = g.window_tree(ID)
    assert value['truncated'] is True
    assert value['nodes'][0]['children_observation'] == {
        'status':name,'ax_error_code':code,'ax_error_name':'attribute_unsupported' if code==-25205 else 'no_value',
        'scope':'owned_window_tree'}


@pytest.mark.parametrize('code', [-25204, -25211, -25202])
def test_nonoptional_ax_errors_remain_terminal_during_tree_inventory(gateway,code):
    g, ax, _q = gateway
    original = ax.AXUIElementCopyAttributeValue
    def copy(element, name, options):
        if name == 'AXDescription':return code, None
        return original(element, name, options)
    ax.AXUIElementCopyAttributeValue = copy
    with pytest.raises(DesktopOperationError) as caught:
        g.window_tree(ID)
    assert caught.value.diagnostics['ax_error_code'] == code
    assert caught.value.diagnostics['attribute'] == 'AXDescription'
    assert caught.value.diagnostics['scope'] == 'owned_window_tree'

@pytest.mark.parametrize('case',['permission','wrong_pid','wrong_window','bounds','title','ambiguous','missing_windows','missing_geometry'])
def test_mapping_failure_is_no_focused_window_fallback(gateway,case):
    g,ax,q=gateway
    if case=='permission':ax.trust=False
    if case=='wrong_pid':q.info['pid']=124
    if case=='wrong_window':q.info['number']=8
    if case=='bounds':q.info['bounds']['X']=11
    if case=='title':q.info['title']='another'
    if case=='ambiguous':ax.windows.append(dict(ax.window))
    if case=='missing_windows':ax.windows=[]
    if case=='missing_geometry':ax.window.pop('AXSize')
    with pytest.raises(DesktopOperationError):g.window_tree(ID)
    assert not any('Focused' in str(c) for c in ax.calls)

@pytest.mark.parametrize('depth,nodes',[(-1,1),(9,1),(True,1),(1,0),(1,513),(1,True)])
def test_invalid_inventory_limits_before_native_calls(gateway,depth,nodes):
    g,ax,q=gateway
    with pytest.raises(DesktopOperationError):g.window_tree(ID,max_depth=depth,max_nodes=nodes)
    assert ax.calls==[] and q.calls==[]

def test_tree_node_bound_and_truncation(gateway):
    g,ax,q=gateway
    ax.window['AXChildren']=[{'AXRole':'AXButton','AXTitle':'child'} for _ in range(10)]
    value=g.window_tree(ID,max_nodes=3)
    assert len(value['nodes'])==3
    # At least one child was omitted; truncation must be truthful.
    assert value['truncated'] is True

def test_observer_revalidates_before_and_after(gateway):
    g,ax,q=gateway
    class Observer:
        calls=0
        def enumerate_windows(self,_):
            self.calls+=1
            return [WindowObservation(ID)] if self.calls==1 else []
    observer=Observer();a=MacOSAccessibilityObserver(gateway=g,identity_observer=observer)
    with pytest.raises(DesktopOperationError,match='during'):a.inspect_accessibility(ID)
    assert observer.calls==2

def test_stale_identity_never_enters_ax(gateway):
    g,ax,q=gateway
    observer=SimpleNamespace(enumerate_windows=lambda _ : [])
    a=MacOSAccessibilityObserver(gateway=g,identity_observer=observer)
    with pytest.raises(DesktopOperationError,match='before'):a.inspect_accessibility(ID)
    assert ax.calls==[] and q.calls==[]

@pytest.mark.parametrize('method,args',[('observe_model',(ID,)),('show_model',(ID,None)),('select_node',(ID,{})),('capture',(ID,'graphics')),('perform_action',(ID,None)),('save_copy',(ID,None)),('verify_source_preserved',(ID,None))])
def test_no_unobserved_selector_route_becomes_available(gateway,method,args):
    g,ax,q=gateway;a=MacOSAccessibilityObserver(gateway=g)
    with pytest.raises(DesktopOperationError):getattr(a,method)(*args)
    assert ax.calls==[] and q.calls==[]

def test_factory_observer_choice_is_explicit_and_lazy(monkeypatch):
    import comsol_mcp._desktop_platforms as platforms
    monkeypatch.setattr(platforms.sys,'platform','darwin')
    a=create_native_metadata_adapter(macos_accessibility_observer=True)
    assert isinstance(a,MacOSAccessibilityObserver) and a.gateway._frameworks is None


def test_missing_nonprompt_framework_api_reports_unknown_not_available():
    gateway=MacOSFrameworkGateway(lambda:(SimpleNamespace(),SimpleNamespace()))
    result=MacOSAccessibilityObserver(gateway=gateway).status()
    assert result['permission_status']=='UNKNOWN' and result['metadata_status']=='UNAVAILABLE'
    assert result['control_status']==UNSUPPORTED_CONTROL


_SAVE_COMPLETE_STATES={'idle':'Ready','busy':'Saving','complete':'Saved'}


def _save_copy_completion_adapter(states,observed):
    """Injected gateway/profile only; no macOS framework is ever loaded."""
    class Gateway:
        def read_selector(self,_identity,selector):
            assert selector['selector_id']=='save_complete'
            return observed
    adapter=MacOSDesktopAdapter(gateway=Gateway())
    adapter._profile=lambda _identity:{
        'selectors':{'save_complete':{'selector_id':'save_complete','pattern':'read',
                                      'readback':'value','states':states}},
        'profile_sha256':'c'*64,
    }
    return adapter


def test_save_copy_completion_state_returns_the_exact_observed_state():
    adapter=_save_copy_completion_adapter(_SAVE_COMPLETE_STATES,'Saving')
    assert adapter.save_copy_completion_state(ID,side_effect_started=True)=='busy'


@pytest.mark.parametrize('side_effect_started,expected_category,expected_safe_retry',[
    (True,MODEL_BINDING_UNKNOWN,False),
    (False,UNSUPPORTED_CONTROL,True),
])
def test_save_copy_completion_unknown_state_is_typed_without_name_error(
        side_effect_started,expected_category,expected_safe_retry):
    # The side_effect_started=True case evaluates MODEL_BINDING_UNKNOWN at the
    # raise site; an unresolved name there would surface as NameError instead
    # of a typed DesktopOperationError.
    adapter=_save_copy_completion_adapter(_SAVE_COMPLETE_STATES,'Unrecognized')
    with pytest.raises(DesktopOperationError) as caught:
        adapter.save_copy_completion_state(ID,side_effect_started=side_effect_started)
    error=caught.value
    assert type(error) is DesktopOperationError
    assert error.code=='SAVE_COPY_COMPLETION_UNKNOWN'
    assert error.category==expected_category
    assert error.side_effect_started is side_effect_started
    assert error.safe_retry is expected_safe_retry


@pytest.mark.parametrize('states',[
    None,
    'Ready',
    {'idle':'Ready','busy':'Saving'},
    {'idle':'Ready','busy':'Saving','complete':'Saved','extra':'Other'},
])
def test_save_copy_completion_unavailable_profile_is_typed_without_name_error(states):
    # The unavailable branch re-categorizes the caught error to
    # MODEL_BINDING_UNKNOWN in the except handler when a side effect started.
    adapter=_save_copy_completion_adapter(states,'Saved')
    with pytest.raises(DesktopOperationError) as caught:
        adapter.save_copy_completion_state(ID,side_effect_started=True)
    error=caught.value
    assert type(error) is DesktopOperationError
    assert error.code=='SAVE_COPY_COMPLETION_UNAVAILABLE'
    assert error.category==MODEL_BINDING_UNKNOWN
    assert error.side_effect_started is True
    assert error.safe_retry is False
