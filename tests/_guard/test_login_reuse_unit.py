"""utils/login_reuse.py 離線單測（無瀏覽器、無網路）。"""
import json

import pytest

from utils import login_reuse as lr


@pytest.mark.parametrize("val,exp", [("", "on"), (None, "on"), (" ON ", "on"), ("on", "on"), ("Off", "off"), (" off", "off")])
def test_resolve_mode_ok(val, exp):
    assert lr.resolve_mode(val) == exp


@pytest.mark.parametrize("val", ["bogus", "1", "true", "onn"])
def test_resolve_mode_usage_error(val):
    with pytest.raises(pytest.UsageError):
        lr.resolve_mode(val)


def test_default_whitelist_invariant():
    assert lr.LOGIN_REUSE_SITES <= {"rc", "lt", "re", "rd", "qw", "lu"}
    assert not (lr.LOGIN_REUSE_SITES & {"lg", "rf"})


def test_reuse_enabled():
    sites = frozenset({"rc", "lu"})
    assert lr.reuse_enabled("on", "rc", sites) is True
    assert lr.reuse_enabled("off", "rc", sites) is False
    assert lr.reuse_enabled("on", "lg", sites) is False


@pytest.mark.parametrize("code,body,exp", [
    (200, {"status": "Success"}, "valid"),
    (200, {"status": "Error"}, "inconclusive"),
    (200, None, "inconclusive"),
    (200, {"status": "Error", "errorCode": "PermissionDenied"}, "invalid"),
    (401, {"status": "Error"}, "invalid"),
    (401, None, "invalid"),
    (403, {"errorCode": "PermissionDenied"}, "invalid"),
    (500, None, "inconclusive"),
    (502, {"status": "Success"}, "inconclusive"),
    (None, None, "inconclusive"),
    (200, "not-json", "inconclusive"),
    (200, {"status": "Success", "errorCode": "PermissionDenied"}, "invalid"),
    (401, {"status": "Success"}, "invalid"),
])
def test_classify_balance_response(code, body, exp):
    assert lr.classify_balance_response(code, body) == exp


def test_timeouts():
    assert lr.balance_check_timeout("rc") == 10
    assert lr.balance_check_timeout("qw") == 20


def test_classify_invalid_with_validated_gen():
    s = lr.SiteState()
    assert s.classify_invalid() == "unexpected"  # gen=0, validated=0
    s.bump()
    assert s.classify_invalid() == "expected"
    s.mark_validated()
    assert s.classify_invalid() == "unexpected"
    s.bump()
    s.bump()
    assert s.classify_invalid() == "expected"


def test_unexpected_cap_and_circuit():
    s = lr.SiteState()
    for _ in range(lr.MAX_UNEXPECTED_HEALS_PER_SITE):
        assert s.check_heal_allowed("unexpected") is True
        s.record("heal_unexpected")
    assert s.circuit_open is False
    assert s.check_heal_allowed("unexpected", "tests/x.py::t") is False
    assert s.circuit_open is True
    assert s.circuit_reason == "unexpected_heals_cap"
    opened = [e for e in s.events if e["kind"] == "circuit_open"]
    assert len(opened) == 1 and opened[0]["nodeid"] == "tests/x.py::t" and opened[0]["reason"] == "unexpected_heals_cap"
    denied = [e for e in s.events if e["kind"] == "heal_denied"]
    assert len(denied) == 1 and denied[0]["nodeid"] == "tests/x.py::t" and denied[0]["reason"] == "unexpected_heals_cap"
    assert s.counts["heal_unexpected"] == lr.MAX_UNEXPECTED_HEALS_PER_SITE
    assert s.check_heal_allowed("expected") is False  # 熔斷後一律拒絕


def test_expected_not_limited_by_unexpected_cap():
    s = lr.SiteState()
    for _ in range(lr.MAX_UNEXPECTED_HEALS_PER_SITE):
        s.record("heal_unexpected")
    assert s.check_heal_allowed("expected") is True
    assert s.circuit_open is False


def test_unexpected_allowed_with_expected_heals():
    s = lr.SiteState()
    for _ in range(lr.MAX_TOTAL_HEALS_PER_SITE - lr.MAX_UNEXPECTED_HEALS_PER_SITE - 1):
        s.record("heal_expected")
    s.record("heal_unexpected")
    assert s.check_heal_allowed("unexpected") is True
    assert s.circuit_open is False


def test_total_cap_expected_only():
    s = lr.SiteState()
    for _ in range(lr.MAX_TOTAL_HEALS_PER_SITE):
        s.record("heal_expected")
    assert s.check_heal_allowed("expected", "n::t") is False
    assert s.circuit_open is True and s.circuit_reason == "total_heals_cap"


def test_total_cap_mixed():
    s = lr.SiteState()
    for _ in range(lr.MAX_UNEXPECTED_HEALS_PER_SITE):
        s.record("heal_unexpected")
    for _ in range(lr.MAX_TOTAL_HEALS_PER_SITE - lr.MAX_UNEXPECTED_HEALS_PER_SITE):
        s.record("heal_expected")
    assert s.check_heal_allowed("expected") is False
    assert s.circuit_open is True


def test_capture_failure_circuit():
    s = lr.SiteState()
    for _ in range(lr.MAX_CAPTURE_FAILURES_PER_SITE - 1):
        s.record("capture_failures")
    assert s.circuit_open is False
    s.record("capture_failures", "n::t")
    assert s.circuit_open is True
    assert s.circuit_reason == "capture_failures"
    s.record("capture_failures", "n::t2")
    opened = [e for e in s.events if e["kind"] == "circuit_open"]
    assert len(opened) == 1 and opened[0]["nodeid"] == "n::t" and opened[0]["reason"] == "capture_failures"
    assert s.circuit_reason == "capture_failures"
    assert s.check_heal_allowed("expected") is False


def test_record_unknown_kind_and_bad_heal_kind():
    s = lr.SiteState()
    with pytest.raises(KeyError):
        s.record("nope")
    with pytest.raises(ValueError):
        s.check_heal_allowed("weird")


def test_to_json_has_no_sensitive_data():
    store = lr.LoginStateStore()
    s = store.site("rc")
    s.state = {"cookies": [{"name": "DRC", "value": "SECRET-TOKEN-123"}], "origins": []}
    s.record("capture_initial", nodeid="tests/rc/x.py::t")
    dumped = json.dumps(store.to_json())
    assert "SECRET-TOKEN-123" not in dumped
    assert "cookies" not in dumped
    assert '"state"' not in dumped
    assert json.loads(dumped)["rc"]["has_state"] is True
    assert set(json.loads(dumped)["rc"]) == {
        "gen", "validated_gen", "counts", "real_logins_observed",
        "circuit_open", "circuit_reason", "has_state", "events",
    }


def test_repr_has_no_token():
    s = lr.SiteState()
    s.set_state({"cookies": [{"name": "DRC", "value": "SECRET-TOKEN-123"}]})
    assert "SECRET-TOKEN-123" not in repr(s)
    store = lr.LoginStateStore()
    store.site("rc").set_state({"cookies": [{"value": "SECRET-TOKEN-123"}]})
    assert "SECRET-TOKEN-123" not in repr(store)
    assert "SECRET-TOKEN-123" not in repr(store.sites)


def test_set_state_none_keeps_validated_gen():
    s = lr.SiteState()
    s.bump()
    s.set_state({"cookies": []})
    s.bump()
    s.set_state(None)
    assert s.state is None and s.validated_gen == 1


def test_summary_shows_circuit_reason():
    store = lr.LoginStateStore()
    st = store.site("rc")
    for _ in range(lr.MAX_CAPTURE_FAILURES_PER_SITE):
        st.record("capture_failures")
    assert "CIRCUIT_OPEN(capture_failures)" in lr.format_terminal_summary(store)[0]


def test_set_state_marks_validated():
    s = lr.SiteState()
    s.bump()
    s.bump()
    s.set_state({"cookies": []})
    assert s.validated_gen == s.gen == 2
    assert s.classify_invalid() == "unexpected"


def test_write_sidecar_oserror_returns_none(tmp_path):
    blocker = tmp_path / "f"
    blocker.write_text("x")
    assert lr.write_sidecar(lr.LoginStateStore(), "on", blocker / "sub" / "a.json") is None


def test_multi_site_isolation():
    store = lr.LoginStateStore()
    a, b = store.site("rc"), store.site("lu")
    a.bump()
    a.record("heal_unexpected")
    a.state = {"x": 1}
    assert b.gen == 0 and b.counts["heal_unexpected"] == 0 and b.state is None
    assert store.site("rc") is a


def test_sidecar_path_rules():
    assert lr.sidecar_path_for("junit/rc.xml") == "junit/rc-login-reuse.json"
    assert lr.sidecar_path_for("junit/rc") == "junit/rc-login-reuse.json"
    assert lr.sidecar_path_for(None) == "reports/login-reuse.json"
    assert lr.sidecar_path_for("") == "reports/login-reuse.json"
    assert not lr.sidecar_path_for("junit/rc.xml").endswith("-flaky.json")


def test_write_sidecar_and_summary(tmp_path):
    store = lr.LoginStateStore()
    st = store.site("lu")
    st.state = {"cookies": [{"value": "TOK"}]}
    st.real_logins_observed = 3
    path = tmp_path / "sub" / "lu-login-reuse.json"
    lr.write_sidecar(store, "on", path)
    data = json.loads(path.read_text(encoding="utf-8"))
    assert data["mode"] == "on" and data["sites"]["lu"]["real_logins_observed"] == 3
    assert "TOK" not in path.read_text(encoding="utf-8")
    lines = lr.format_terminal_summary(store)
    assert len(lines) == 1 and lines[0].startswith("lu:")


def test_get_store_singleton_on_config_stash():
    class Cfg:
        def __init__(self):
            self.stash = pytest.Stash()

    cfg = Cfg()
    assert lr.get_store(cfg) is lr.get_store(cfg)
    assert lr.get_store(Cfg()) is not lr.get_store(cfg)
