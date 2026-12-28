"""D-027 S4：root conftest 登入重用接線的離線守門測試（無瀏覽器、無網路）。

驗證：LOGIN_REUSE 驗證時機、容器 fixture 依賴規則、getBalance 判定與 heal 流程（以 monkeypatch 取代
HTTP 與真實登入）、memberLogin 計數的精確比對、auto_logout_after_test 已刪除。
"""
import ast
import importlib
import pathlib
from types import SimpleNamespace

import pytest

from utils import login_reuse as lr
from tests._guard import _fake_thirdparty as fake3

conftest = importlib.import_module("conftest")
ROOT = pathlib.Path(conftest.__file__).parent


ENV_HOOK = {}


@pytest.fixture(autouse=True)
def _reset_env_hook():
    ENV_HOOK.clear()
    yield
    ENV_HOOK.clear()


def _ss(state=True):
    ss = lr.SiteState()
    if state:
        ss.set_state({"cookies": [{"name": "TKN", "value": "x"}]})
    return ss


CFG = SimpleNamespace(site_id="zz")


def test_pytest_configure_rejects_bogus_login_reuse(monkeypatch):
    monkeypatch.setenv("LOGIN_REUSE", "bogus")
    # UsageError 必須在 launch 模式 early return 之前拋出（BROWSER_MODE=local / CI 也要驗證）
    monkeypatch.setattr(conftest, "_is_launched_browser", lambda: True)
    with pytest.raises(pytest.UsageError):
        conftest.pytest_configure(SimpleNamespace(stash={}))


@pytest.mark.parametrize("val,exp", [("", "on"), ("on", "on"), ("off", "off")])
def test_pytest_configure_stores_mode(monkeypatch, val, exp):
    monkeypatch.setenv("LOGIN_REUSE", val)
    monkeypatch.setattr(conftest, "_is_launched_browser", lambda: True)
    cfg = SimpleNamespace(stash={})
    conftest.pytest_configure(cfg)
    assert conftest._login_reuse_mode(cfg) == exp


def test_reuse_on_follows_whitelist_and_mode(monkeypatch):
    on = SimpleNamespace(stash={conftest._LOGIN_REUSE_MODE_KEY: "on"})
    off = SimpleNamespace(stash={conftest._LOGIN_REUSE_MODE_KEY: "off"})
    assert conftest._reuse_on(on, "zz") is False          # zz 不在預設白名單
    monkeypatch.setattr(lr, "LOGIN_REUSE_SITES", frozenset({"zz"}))
    assert conftest._reuse_on(on, "zz") is True
    assert conftest._reuse_on(on, "other") is False
    assert conftest._reuse_on(off, "zz") is False          # off 一律舊路徑


def test_login_state_store_depends_only_on_request():
    tree = ast.parse((ROOT / "conftest.py").read_text(encoding="utf-8"))
    fn = next(n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == "login_state_store")
    assert [a.arg for a in fn.args.args] == ["request"]


def test_auto_logout_fixture_removed():
    assert not hasattr(conftest, "auto_logout_after_test")


def test_member_login_counter_exact_path():
    ss = lr.SiteState()
    mk = lambda m, u: SimpleNamespace(method=m, url=u)  # noqa: E731
    conftest._count_member_login(mk("POST", "https://h/api/Member/memberLogin"), ss)
    conftest._count_member_login(mk("POST", "https://h/api/Member/memberLogin?x=1"), ss)
    conftest._count_member_login(mk("OPTIONS", "https://h/api/Member/memberLogin"), ss)
    conftest._count_member_login(mk("POST", "https://h/api/Member/memberLoginOther"), ss)
    conftest._count_member_login(mk("POST", "https://h/x/api/Member/memberLogin"), ss)
    assert ss.real_logins_observed == 2


class _Resp:
    def __init__(self, status, body, bad_json=False):
        self.status_code, self._body, self._bad = status, body, bad_json

    def json(self):
        if self._bad:
            raise ValueError("no json")
        return self._body


@pytest.fixture
def fake_http(monkeypatch):
    monkeypatch.setattr(conftest, "api_base_url_for", lambda c: "http://api.invalid")
    monkeypatch.setattr(conftest, "api_headers_for", lambda c: {"companycode": "dzz"})
    calls = []

    def install(*responses):
        seq = list(responses)

        def fake_get(url, headers=None, timeout=None):
            calls.append((url, dict(headers), timeout))
            r = seq.pop(0)
            if isinstance(r, Exception):
                raise r
            return r
        monkeypatch.setattr(conftest.requests, "get", fake_get)
        return calls
    return install


def test_balance_verdict_valid_invalid_and_bare_token(fake_http):
    calls = fake_http(_Resp(200, {"status": "Success"}))
    assert conftest._balance_verdict(CFG, _ss().state, "TKN") == "valid"
    assert calls[0][1]["authorization"] == "x"  # 裸 token，無 Bearer
    assert calls[0][2] == lr.balance_check_timeout("zz")
    fake_http(_Resp(401, {"status": "Error", "errorCode": "PermissionDenied"}))
    assert conftest._balance_verdict(CFG, _ss().state, "TKN") == "invalid"


def test_balance_verdict_retries_once_then_inconclusive(fake_http):
    import requests
    calls = fake_http(requests.Timeout(), _Resp(500, None, bad_json=True))
    assert conftest._balance_verdict(CFG, _ss().state, "TKN") == "inconclusive"
    assert len(calls) == 2
    n = len(calls)
    fake_http(requests.ConnectionError(), _Resp(200, {"status": "Success"}))
    assert conftest._balance_verdict(CFG, _ss().state, "TKN") == "valid"
    assert len(calls) - n == 2


def test_balance_verdict_no_token_cookie_is_invalid(fake_http):
    calls = fake_http()
    assert conftest._balance_verdict(CFG, lr.RedactedState({"cookies": []}), "TKN") == "invalid"
    assert calls == []


@pytest.fixture
def flow(monkeypatch):
    """_ensure_valid_state 流程：以 stub 取代真實擷取與 HTTP。"""
    captured = []
    verdicts = []

    def fake_capture(browser, cfg, ss, nodeid, kind, token_cookie):
        ss.record(kind, nodeid)
        captured.append(kind)
        ss.set_state({"cookies": [{"name": "TKN", "value": "new"}]})

    monkeypatch.setenv("SITE_ZZ_API_URL", "http://api.invalid")
    monkeypatch.setenv("SITE_ZZ_API_DOMAIN", "d")
    monkeypatch.setattr(conftest, "_capture_state", fake_capture)
    monkeypatch.setattr(conftest, "_balance_verdict", lambda c, s, t: verdicts.pop(0))
    return captured, verdicts


def run(ss):
    conftest._ensure_valid_state(None, CFG, ss, "n::t", "TKN")


def test_flow_initial_capture_no_http(flow):
    captured, verdicts = flow
    ss = _ss(state=False)
    run(ss)
    assert captured == ["capture_initial"] and verdicts == []


def test_flow_valid_marks_validated(flow):
    _, verdicts = flow
    ss = _ss()
    ss.bump()
    verdicts.append("valid")
    run(ss)
    assert ss.validated_gen == ss.gen


def test_flow_inconclusive_fails_without_heal(flow):
    captured, verdicts = flow
    ss = _ss()
    verdicts.append("inconclusive")
    with pytest.raises(pytest.fail.Exception):
        run(ss)
    assert captured == [] and ss.counts["inconclusive"] == 1


def test_flow_invalid_expected_vs_unexpected(flow):
    captured, verdicts = flow
    ss = _ss()
    ss.bump()                      # 有新的潛在登入 -> expected
    verdicts.append("invalid")
    run(ss)
    verdicts.append("invalid")     # 無新世代 -> unexpected
    run(ss)
    assert captured == ["heal_expected", "heal_unexpected"]


def test_flow_unexpected_cap_circuit(flow):
    captured, verdicts = flow
    ss = _ss()
    for _ in range(lr.MAX_UNEXPECTED_HEALS_PER_SITE):
        verdicts.append("invalid")
        run(ss)
    verdicts.append("invalid")
    with pytest.raises(pytest.fail.Exception):
        run(ss)
    assert ss.circuit_open and len(captured) == lr.MAX_UNEXPECTED_HEALS_PER_SITE
    with pytest.raises(pytest.fail.Exception):   # 熔斷後恆 fail，不再打 server
        run(ss)


# ---------------- S4 審查後新增 ----------------
SENTINEL = "SENTINEL_TOKEN_9f3a"


def test_require_api_env_names_missing_keys_only(monkeypatch):
    monkeypatch.delenv("SITE_ZZ_API_URL", raising=False)
    monkeypatch.setenv("SITE_ZZ_API_DOMAIN", "secret-domain-value")
    with pytest.raises(pytest.fail.Exception) as ei:
        conftest._require_api_env(CFG)
    msg = str(ei.value)
    assert "SITE_ZZ_API_URL" in msg and "SITE_ZZ_API_DOMAIN" not in msg
    assert "secret-domain-value" not in msg


class _Ctx:
    def __init__(self, state):
        self._state, self.closed = state, False

    def storage_state(self):
        if ENV_HOOK.get("storage_exc"):
            raise ENV_HOOK["storage_exc"]
        return self._state

    def close(self):
        self.closed = True


class _SH:
    def __init__(self, *a, **k):
        self.shots = []

    def full_page(self, label):
        self.shots.append(label)

    def generate_report(self):
        pass


@pytest.fixture
def cap(monkeypatch):
    """_capture_state 離線環境：假 context / 假 LoginPage / 假 ScreenshotHelper。"""
    env = SimpleNamespace(ctx=None, login_exc=None, state={"cookies": [{"name": "TKN", "value": SENTINEL}]},
                          new_page_exc=None)

    def fake_new_page(browser, **kw):
        if env.new_page_exc:
            raise env.new_page_exc
        env.ctx = _Ctx(env.state)
        return env.ctx, object()

    class FakeLogin:
        def __init__(self, pg, url): pass

        def goto_and_login(self, u, p):
            if env.login_exc:
                raise env.login_exc

    class FakeHome:
        def __init__(self, pg): pass

        def verify_logged_in(self):
            if ENV_HOOK.get("verify_exc"):
                raise ENV_HOOK["verify_exc"]

    cfg = SimpleNamespace(site_id="zz", url="http://x", username="u", password="p")
    monkeypatch.setattr(conftest, "_new_configured_page", fake_new_page)
    monkeypatch.setattr(conftest, "get_login_page_class", lambda s: FakeLogin)
    monkeypatch.setattr(conftest, "get_home_page_class", lambda s: FakeHome)
    monkeypatch.setattr(conftest, "ScreenshotHelper", _SH)
    monkeypatch.setattr(conftest, "attach_screenshotter", lambda *a: None)
    monkeypatch.setattr(conftest, "detach_screenshotter", lambda *a: None)
    monkeypatch.setenv("SITE_ZZ_API_URL", "http://api.invalid")
    monkeypatch.setenv("SITE_ZZ_API_DOMAIN", "d")
    env.cfg = cfg
    return env


def test_capture_success_records_kind_only(cap):
    ss = lr.SiteState()
    conftest._capture_state(None, cap.cfg, ss, "n", "heal_unexpected", "TKN")
    assert ss.counts["heal_unexpected"] == 1 and ss.counts["capture_failures"] == 0
    assert ss.state is not None and cap.ctx.closed


def test_capture_failure_no_heal_recorded_and_closes_context(cap):
    cap.login_exc = RuntimeError("boom")
    ss = lr.SiteState()
    with pytest.raises(RuntimeError):
        conftest._capture_state(None, cap.cfg, ss, "n", "heal_unexpected", "TKN")
    assert ss.counts["capture_failures"] == 1 and ss.counts["heal_unexpected"] == 0
    assert cap.ctx.closed and ss.state is None


def test_capture_new_context_failure_counts(cap):
    cap.new_page_exc = RuntimeError("no browser")
    ss = lr.SiteState()
    with pytest.raises(RuntimeError):
        conftest._capture_state(None, cap.cfg, ss, "n", "capture_initial", "TKN")
    assert ss.counts["capture_failures"] == 1 and ss.counts["capture_initial"] == 0


def test_capture_missing_token_cookie_is_capture_failure(cap):
    ss = lr.SiteState()
    with pytest.raises(pytest.fail.Exception) as ei:
        conftest._capture_state(None, cap.cfg, ss, "n", "capture_initial", "OTHER")
    assert "OTHER" in str(ei.value) and SENTINEL not in str(ei.value)
    assert ss.counts["capture_failures"] == 1 and ss.counts["capture_initial"] == 0
    assert ss.state is None and cap.ctx.closed


def test_capture_failures_trip_circuit_after_two(cap):
    cap.login_exc = RuntimeError("boom")
    ss = lr.SiteState()
    for _ in range(lr.MAX_CAPTURE_FAILURES_PER_SITE):
        with pytest.raises(RuntimeError):
            conftest._capture_state(None, cap.cfg, ss, "n", "capture_initial", "TKN")
    assert ss.circuit_open
    with pytest.raises(pytest.fail.Exception) as ei:
        conftest._ensure_valid_state(None, cap.cfg, ss, "n", "TKN")
    assert "熔斷" in str(ei.value) and "capture_failures" in str(ei.value)


def test_sentinel_not_in_fail_messages_or_sidecar_stubbed_flow(flow, monkeypatch, tmp_path):
    captured, verdicts = flow
    ss = lr.SiteState()
    ss.set_state({"cookies": [{"name": "TKN", "value": SENTINEL}]})
    msgs = []

    def attempt(verdict):
        verdicts.append(verdict)
        try:
            run(ss)
        except pytest.fail.Exception as e:
            msgs.append(str(e))

    attempt("inconclusive")
    ss.state = {"cookies": [{"name": "TKN", "value": SENTINEL}]}
    for v in ["invalid"] * (lr.MAX_UNEXPECTED_HEALS_PER_SITE + 1):
        attempt(v)
        ss.state = {"cookies": [{"name": "TKN", "value": SENTINEL}]}
    attempt("invalid")  # 熔斷後
    assert ss.circuit_open and msgs
    store = lr.LoginStateStore()
    store.sites["zz"] = ss
    path = lr.write_sidecar(store, "on", tmp_path / "x-login-reuse.json")
    blobs = msgs + [str(ss.to_json()), repr(ss), open(path, encoding="utf-8").read()]
    assert all(SENTINEL not in b for b in blobs)


def _wrapped(fx):
    return getattr(fx, "_get_wrapped_function", lambda: getattr(fx, "__wrapped__", fx))()


def _run_page(monkeypatch, sites, mode, fixturenames):
    ss = lr.LoginStateStore().site("zz")
    store = lr.LoginStateStore()
    store.sites["zz"] = ss
    cfgobj = SimpleNamespace(stash={conftest._LOGIN_REUSE_MODE_KEY: mode})
    monkeypatch.setattr(lr, "LOGIN_REUSE_SITES", frozenset(sites))
    monkeypatch.setattr(lr, "get_store", lambda c: store)
    monkeypatch.setattr(conftest, "_new_configured_page", lambda b, **kw: (_Ctx(None), object()))
    req = SimpleNamespace(
        node=SimpleNamespace(get_closest_marker=lambda n: None), fixturenames=fixturenames,
        getfixturevalue=lambda n: CFG, config=cfgobj,
    )
    gen = _wrapped(conftest.page)(None, req)
    next(gen)
    gen.close()
    return ss


def test_page_bump_conditions(monkeypatch):
    assert _run_page(monkeypatch, [], "on", ["page", "site_config"]).gen == 0           # 白名單空
    assert _run_page(monkeypatch, ["zz"], "off", ["page", "site_config"]).gen == 0       # off
    assert _run_page(monkeypatch, ["zz"], "on", ["page", "site_config"]).gen == 1        # 啟用 -> bump
    assert _run_page(monkeypatch, ["zz"], "on", ["page", "site_config", "logged_in_page"]).gen == 0
    # 無 site_config 的 page test 不 bump（S8 已記錄，S7 開站前確認）
    store_ss = _run_page(monkeypatch, ["zz"], "on", ["page"])
    assert store_ss.gen == 0


def test_ensure_valid_state_checks_api_env_before_any_capture(monkeypatch):
    for k in ("SITE_ZZ_API_URL", "SITE_ZZ_API_DOMAIN"):
        monkeypatch.delenv(k, raising=False)
    called = []
    monkeypatch.setattr(conftest, "_capture_state", lambda *a, **k: called.append(1))
    with pytest.raises(pytest.fail.Exception) as ei:
        run(lr.SiteState())          # state=None：原本會直接 capture_initial
    assert "SITE_ZZ_API_URL" in str(ei.value) and called == []


def _frames(exc):
    tb = exc.__traceback__.tb_next      # 略過測試本身的 frame（它持有 SENTINEL）
    while tb is not None:
        yield tb.tb_frame
        tb = tb.tb_next


def _real_verdict_env(monkeypatch, getter):
    monkeypatch.setattr(conftest, "api_base_url_for", lambda c: "http://api.invalid")
    monkeypatch.setattr(conftest, "api_headers_for", lambda c: {"companycode": "dzz"})
    monkeypatch.setattr(conftest.requests, "get", getter)


def test_real_balance_verdict_unexpected_error_leaves_no_token_in_frames(monkeypatch):
    def boom(url, headers=None, timeout=None):
        raise ValueError(f"leak {headers['authorization']}")   # 例外訊息本身含 token（最壞情況）
    _real_verdict_env(monkeypatch, boom)
    state = lr.RedactedState({"cookies": [{"name": "TKN", "value": SENTINEL}]})
    with pytest.raises(RuntimeError) as ei:
        conftest._balance_verdict(CFG, state, "TKN")
    e = ei.value
    assert SENTINEL not in str(e) and "ValueError" in str(e)
    assert e.__cause__ is None and e.__context__ is None      # `from None` 等效：鏈確實切斷
    for f in _frames(e):
        assert SENTINEL not in repr(f.f_locals), f.f_code.co_name


def test_real_balance_verdict_request_exception_returns_inconclusive(monkeypatch):
    import requests
    _real_verdict_env(monkeypatch, lambda *a, **k: (_ for _ in ()).throw(requests.Timeout()))
    state = lr.RedactedState({"cookies": [{"name": "TKN", "value": SENTINEL}]})
    assert conftest._balance_verdict(CFG, state, "TKN") == "inconclusive"


def test_inject_cookies_and_open_context_errors_keep_only_type_name():
    ss = lr.SiteState()
    ss.set_state({"cookies": [{"name": "TKN", "value": SENTINEL}]})
    with pytest.raises(RuntimeError) as ei:
        conftest._inject_state_cookies(fake3.BadCtx(), ss.state)
    assert str(ei.value) == "add_cookies failed: builtins.ValueError"        # 只有型別名，無第三方原訊息
    assert ei.value.__cause__ is None and ei.value.__context__ is None
    _assert_no_sentinel_in_frames(ei.value)
    with pytest.raises(RuntimeError) as ei:
        conftest._open_context(fake3.BadBrowser(), {}, ss.state)
    assert str(ei.value) == "new_context(storage_state) failed: builtins.ValueError"
    assert ei.value.__cause__ is None and ei.value.__context__ is None
    _assert_no_sentinel_in_frames(ei.value)


def test_open_context_without_state_is_plain_passthrough():
    class B:
        def new_context(self, **kw):
            return ("ctx", kw)
    assert conftest._open_context(B(), {"no_viewport": True}, None) == ("ctx", {"no_viewport": True})


def test_sensitive_functions_declare_tracebackhide():
    tree = ast.parse((ROOT / "conftest.py").read_text(encoding="utf-8"))
    fns = {n.name: n for n in tree.body if isinstance(n, ast.FunctionDef)}
    for name in ("_balance_verdict", "_capture_state", "_open_context", "_inject_state_cookies"):
        assigned = {t.id for n in ast.walk(fns[name]) if isinstance(n, ast.Assign)
                    for t in n.targets if isinstance(t, ast.Name)}
        assert "__tracebackhide__" in assigned, name
    # 舊路徑共用的 _new_configured_page 不得整個隱藏
    assigned = {t.id for n in ast.walk(fns["_new_configured_page"]) if isinstance(n, ast.Assign)
                for t in n.targets if isinstance(t, ast.Name)}
    assert "__tracebackhide__" not in assigned


def test_capture_empty_token_value_is_capture_failure(cap):
    cap.state = {"cookies": [{"name": "TKN", "value": ""}]}
    ss = lr.SiteState()
    with pytest.raises(pytest.fail.Exception):
        conftest._capture_state(None, cap.cfg, ss, "n", "capture_initial", "TKN")
    assert ss.counts["capture_failures"] == 1


def test_capture_closes_context_even_if_generate_report_raises(cap, monkeypatch):
    class BadSH(_SH):
        def generate_report(self):
            raise OSError("disk")
    monkeypatch.setattr(conftest, "ScreenshotHelper", BadSH)
    with pytest.raises(OSError):
        conftest._capture_state(None, cap.cfg, lr.SiteState(), "n", "capture_initial", "TKN")
    assert cap.ctx.closed


# ---------------- 結構性修法：RedactedState 與列舉式不變式 ----------------
import pprint  # noqa: E402

from _pytest._io.saferepr import saferepr  # noqa: E402


def test_redacted_state_repr_str_format_hide_content():
    h = lr.RedactedState({"cookies": [{"name": "TKN", "value": SENTINEL}]})
    for r in (repr(h), str(h), f"{h}", f"{h!r}", saferepr(h), pprint.pformat(h), repr([h]), repr({"k": h})):
        assert SENTINEL not in r
    assert not hasattr(h, "__dict__")
    assert h.has_token("TKN") and not h.has_token("X")
    assert not lr.RedactedState({"cookies": [{"name": "TKN", "value": ""}]}).has_token("TKN")


def test_set_state_wraps_raw_dict_and_to_json_clean():
    ss = lr.SiteState()
    ss.set_state({"cookies": [{"name": "TKN", "value": SENTINEL}]})
    assert isinstance(ss.state, lr.RedactedState)
    assert SENTINEL not in repr(ss) and SENTINEL not in str(ss.to_json())


def _holder(*cookies, origins=None):
    d = {"cookies": [{"name": n, "value": v} for n, v in cookies]}
    if origins is not None:
        d["origins"] = origins
    return lr.RedactedState(d)


def test_malformed_state_is_handled_defensively():
    for bad in (None, {"cookies": None}, {"cookies": "x"}, {"cookies": [None, 1]}, {"origins": 5}, []):
        r = lr.RedactedState(bad)
        assert not r.has_token("TKN") and r.cookies() == [] and r.token("TKN") is None


def test_token_returns_first_non_empty_same_name():
    h = _holder(("TKN", ""), ("TKN", "real-token-value"))
    assert h.has_token("TKN") and h.token("TKN") == "real-token-value"
    assert _holder(("TKN", "")).token("TKN") is None


def test_site_state_setter_always_wraps():
    ss = lr.SiteState()
    ss.state = {"cookies": [{"name": "TKN", "value": SENTINEL}]}
    assert isinstance(ss.state, lr.RedactedState) and SENTINEL not in repr(ss)
    ss.state = None
    assert ss.state is None


def test_unwrap_methods_only_at_leaf_call_argument_positions():
    """AST 守門：holder 的解開方法只能出現在白名單葉節點，且必須是 Call 的引數（args/keywords）。

    另禁：`._d` 屬性存取、三個名字作為非呼叫的 Attribute（別名）、getattr 帶這四個字串常數。
    本守門抓的是「無意的疏漏」；刻意繞過（變數名 getattr、operator.attrgetter 等）不在範圍內。
    """
    hint = "（若這是 Playwright API，例如 context.cookies()，請加進白名單）"
    names = {"storage_state", "cookies", "token"}
    allowed = {
        "storage_state": {"_open_context", "_capture_state"},   # _capture_state：Playwright context.storage_state()
        "cookies": {"_inject_state_cookies"},
        "token": {"_balance_verdict"},
    }
    tree = ast.parse((ROOT / "conftest.py").read_text(encoding="utf-8"))
    parent = {}
    for n in ast.walk(tree):
        for c in ast.iter_child_nodes(n):
            parent[c] = n

    def enclosing(n):
        while n in parent:
            n = parent[n]
            if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)):
                return n.name
        return None

    seen = 0
    for n in ast.walk(tree):
        if isinstance(n, ast.Attribute) and n.attr == "_d":
            raise AssertionError(f"禁止存取 ._d（line {n.lineno}）")
        if isinstance(n, ast.Call) and isinstance(n.func, ast.Name) and n.func.id == "getattr":
            if any(isinstance(a, ast.Constant) and a.value in (names | {"_d"}) for a in n.args[1:2]):
                raise AssertionError(
                    f"禁止 getattr 取 holder 解開方法或 _d（line {n.lineno}）；此規則沒有白名單，"
                    "請改寫，或在本測試明確加入豁免")
        if isinstance(n, ast.Attribute) and n.attr in names:
            p = parent[n]
            assert isinstance(p, ast.Call) and p.func is n, (
                f"{n.attr} 不得作為非呼叫屬性/別名（line {n.lineno}）；此規則沒有白名單，"
                "請改寫，或在本測試明確加入豁免")
        if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute) and n.func.attr in allowed:
            seen += 1
            assert enclosing(n) in allowed[n.func.attr], (
                f"{n.func.attr}() 出現在 {enclosing(n)}（line {n.lineno}）{hint}")
            p = parent[n]
            ok = (isinstance(p, ast.Call) and n in p.args) or (
                isinstance(p, ast.keyword) and isinstance(parent[p], ast.Call))
            assert ok, f"{n.func.attr}() 必須直接位於呼叫引數位置（line {n.lineno}）{hint}"
    assert seen == 4


def _chain(exc):
    seen = set()
    stack = [exc]
    while stack:
        e = stack.pop()
        if e is None or id(e) in seen:
            continue
        seen.add(id(e))
        yield e
        stack += [e.__cause__, e.__context__]


def _assert_no_sentinel_in_frames(exc):
    for e in _chain(exc):
        tb = e.__traceback__
        while tb is not None:
            f = tb.tb_frame
            if f.f_globals.get("__name__") != __name__:   # 測試模組自己的 frame 持有原始 state，排除
                for render in (saferepr, pprint.pformat):
                    for k, v in f.f_locals.items():
                        assert SENTINEL not in render(v), f"{f.f_code.co_name}.{k}"
            tb = tb.tb_next


@pytest.mark.parametrize("fail", ["new_context", "on", "new_page", "add_init_script"])
def test_invariant_new_configured_page_never_exposes_state(monkeypatch, fail):
    monkeypatch.setattr(conftest, "_is_launched_browser", lambda: True)
    holder = lr.RedactedState({"cookies": [{"name": "TKN", "value": SENTINEL}]})

    with pytest.raises((ValueError, RuntimeError)) as ei:
        conftest._new_configured_page(fake3.FakeBrowser(fail), login_state=holder, site_state=lr.SiteState())
    assert SENTINEL not in str(ei.value)
    assert ei.value.__cause__ is None and ei.value.__context__ is None
    _assert_no_sentinel_in_frames(ei.value)


@pytest.mark.parametrize("step", ["new_page", "login", "verify", "storage", "no_token"])
def test_invariant_capture_state_never_exposes_state(cap, step):
    if step == "new_page":
        cap.new_page_exc = RuntimeError("boom")
    elif step == "login":
        cap.login_exc = RuntimeError("boom")
    elif step == "verify":
        ENV_HOOK["verify_exc"] = RuntimeError("boom")
    elif step == "storage":
        ENV_HOOK["storage_exc"] = RuntimeError("boom")
    token_cookie = "OTHER" if step == "no_token" else "TKN"
    ss = lr.SiteState()
    with pytest.raises((RuntimeError, pytest.fail.Exception)) as ei:
        conftest._capture_state(None, cap.cfg, ss, "n", "capture_initial", token_cookie)
    assert SENTINEL not in str(ei.value)
    assert ei.value.__cause__ is None and ei.value.__context__ is None
    _assert_no_sentinel_in_frames(ei.value)
    assert SENTINEL not in repr(ss) and SENTINEL not in str(ss.to_json())


@pytest.mark.parametrize("step", ["goto", "dismiss", "verify"])
def test_invariant_enter_shared_session_never_exposes_state(monkeypatch, step):
    ss = lr.SiteState()
    ss.set_state({"cookies": [{"name": "TKN", "value": SENTINEL}]})
    removed = []

    class Ctx:
        def on(self, *a): pass

        def remove_listener(self, *a):
            removed.append(1)

    class Pg:
        context = Ctx()

        def goto(self, *a, **k):
            if step == "goto":
                raise RuntimeError("boom")

    class Home:
        def __init__(self, pg): pass

        def dismiss_any_popups(self):
            if step == "dismiss":
                raise RuntimeError("boom")

        def verify_logged_in(self):
            if step == "verify":
                raise RuntimeError("boom")

    monkeypatch.setattr(conftest, "get_home_page_class", lambda s: Home)
    with pytest.raises(RuntimeError) as ei:
        conftest._enter_shared_session(Pg(), SimpleNamespace(site_id="zz", url="http://x"), ss, "n")
    assert removed == [1]          # stop_observe 一定被呼叫
    assert ei.value.__cause__ is None and ei.value.__context__ is None
    _assert_no_sentinel_in_frames(ei.value)
