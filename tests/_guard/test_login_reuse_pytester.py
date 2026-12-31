"""D-027 S5：登入重用接線的 pytester 守門測試（離線：假 browser / context / page，無真實瀏覽器、無網路）。

載入方式與取捨見 `_reuse_harness.py` 檔頭：內層 session 以 `-p tests._guard._reuse_plugin` 曝光 root conftest 的
真實 fixture / hook；各站 `site_config` 由 pytester 子目錄（a/、b/）的 conftest.py 覆寫，模擬真實的各站 conftest。
"""
import ast
import json
import pathlib
import re

import pytest

from tests._guard import _reuse_harness as H
from utils import login_reuse as lr

pytest_plugins = ["pytester"]   # 測試模組層級啟用 pytester（CI 指令 `pytest tests/_guard -o addopts=""` 不需 -p）

ROOT = pathlib.Path(H.root.__file__).parent
SITE_CONFTEST = '''
import pytest
from types import SimpleNamespace


@pytest.fixture(scope="session")
def site_config():
    return SimpleNamespace(site_id="{sid}", url="http://{sid}.invalid", username="u", password="p")
'''
LOGGED_IN = '''
def test_fn(logged_in_page):
    pass


class TestCls:
    def test_one(self, class_logged_in_page):
        pass

    def test_two(self, class_logged_in_page):
        pass
'''


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    H.reset()
    monkeypatch.setenv("CI", "true")              # launch 模式：不碰 CDP / driver patch，viewport 用固定值
    monkeypatch.delenv("LOGIN_REUSE", raising=False)
    for sid in ("AA", "BB"):
        monkeypatch.setenv(f"SITE_{sid}_API_URL", "http://api.invalid")
        monkeypatch.setenv(f"SITE_{sid}_API_DOMAIN", "d")
    yield
    H.reset()


def _site(pytester, dirname, sid, body):
    d = pytester.mkdir(dirname)
    (d / "conftest.py").write_text(SITE_CONFTEST.format(sid=sid), encoding="utf-8")
    (d / f"test_{dirname}.py").write_text(body, encoding="utf-8")


def _run(pytester, *args):
    return pytester.runpytest_inprocess("-p", "tests._guard._reuse_plugin", "-p", "no:cacheprovider", "-p", "no:playwright", *args)


def _names(kind=None):
    return [e for e in H.EVENTS if kind is None or e[0] == kind]


def _sidecar(pytester, rel="reports/login-reuse.json"):
    return json.loads((pytester.path / rel).read_text(encoding="utf-8"))


# ---------------- 舊路徑 ----------------
@pytest.mark.parametrize("whitelist,mode", [((), None), (("aa",), "off")], ids=["whitelist-empty", "mode-off"])
@pytest.mark.parametrize("api_env", ["unset", "empty"])   # CI 的未設 secret 展開為空字串，不是未設變數
def test_legacy_path_does_not_touch_reuse_machinery(pytester, monkeypatch, whitelist, mode, api_env):
    for k in ("SITE_AA_API_URL", "SITE_AA_API_DOMAIN"):
        monkeypatch.delenv(k) if api_env == "unset" else monkeypatch.setenv(k, "")
    monkeypatch.setattr(lr, "LOGIN_REUSE_SITES", frozenset(whitelist))
    if mode:
        monkeypatch.setenv("LOGIN_REUSE", mode)
    H.install_fakes(monkeypatch)
    _site(pytester, "a", "aa", LOGGED_IN)
    res = _run(pytester)
    res.assert_outcomes(passed=3)
    assert not _names("ensure") and not _names("capture") and not _names("add_cookies")
    assert len(_names("real_login")) == 2                    # logged_in_page 1 次 + class 1 次（共用）
    assert all("storage_state" not in e[1] for e in _names("new_context"))
    assert not [e for e in H.EVENTS if e[0] == "ctx.on" and e[1] == "response"]   # 沒掛被動觀測
    assert _sidecar(pytester)["sites"]["aa"]["counts"]["legacy_fixture_logins"] == 2


# ---------------- reuse 路徑 ----------------
def test_logged_in_page_order_ensure_add_cookies_enter(pytester, monkeypatch):
    monkeypatch.setattr(lr, "LOGIN_REUSE_SITES", frozenset({"aa"}))
    H.install_fakes(monkeypatch)
    # 兩個 test：第二個時 state 已存在，順序顛倒不會以 None 崩潰而被誤當成「有擋到」
    _site(pytester, "a", "aa", "def test_a(logged_in_page):\n    pass\n\n\ndef test_b(logged_in_page):\n    pass\n")
    _run(pytester).assert_outcomes(passed=2)
    seq = [e[0] for e in H.EVENTS]
    assert [k for k in seq if k in ("ensure", "add_cookies")] == ["ensure", "add_cookies"] * 2, seq
    # 每個 test 內：ensure -> add_cookies -> enter（goto / dismiss / verify）
    for start in [i for i, k in enumerate(seq) if k == "ensure"]:
        tail = seq[start:]
        order = ["ensure", "add_cookies", "goto", "dismiss", "verify_logged_in"]
        idx = [tail.index(k) for k in order]
        assert idx == sorted(idx), f"順序錯誤：{tail}"
    assert "capture" in seq and seq.count("capture") == 1     # 只有第一次擷取
    assert "real_login" not in seq                            # 重用路徑不走 LoginPage


@pytest.mark.parametrize("fail", [False, True], ids=["ok", "verify-fails"])
def test_class_logged_in_page_opens_context_with_storage_state(pytester, monkeypatch, fail):
    monkeypatch.setattr(lr, "LOGIN_REUSE_SITES", frozenset({"aa"}))
    H.install_fakes(monkeypatch)
    H.FLAGS["verify_fail"] = fail
    _site(pytester, "a", "aa", "class TestCls:\n    def test_one(self, class_logged_in_page):\n        pass\n")
    _run(pytester).assert_outcomes(**({"errors": 1} if fail else {"passed": 1}))
    seq = H.EVENTS
    ctx_events = [i for i, e in enumerate(seq) if e == ("new_context", ("storage_state", "viewport"))]
    assert len(ctx_events) == 1
    assert seq.index(("ensure",)) < ctx_events[0]
    assert "add_cookies" not in [e[0] for e in seq[ctx_events[0]:]]
    # 每開一個 context 就必須關一個（成功：finally 關；進入失敗：except 關）
    assert len(_names("ctx.close")) == len(_names("new_context")) == 1


@pytest.mark.parametrize("val", ["unset", "empty"])
def test_reuse_path_missing_or_empty_api_env_fails_before_any_login(pytester, monkeypatch, val):
    monkeypatch.setattr(lr, "LOGIN_REUSE_SITES", frozenset({"aa"}))
    H.install_fakes(monkeypatch)
    for k in ("SITE_AA_API_URL", "SITE_AA_API_DOMAIN"):
        monkeypatch.delenv(k) if val == "unset" else monkeypatch.setenv(k, "")
    _site(pytester, "a", "aa", "def test_fn(logged_in_page):\n    pass\n\n\n"
          "class TestC:\n    def test_c(self, class_logged_in_page):\n        pass\n")
    res = _run(pytester)
    res.assert_outcomes(errors=2)
    res.stdout.fnmatch_lines(["*SITE_AA_API_URL*"])
    res.stdout.fnmatch_lines(["*SITE_AA_API_DOMAIN*"])
    assert not _names("capture") and not _names("real_login") and not _names("add_cookies")


@pytest.mark.parametrize("fail", [False, True], ids=["ok", "verify-fails"])
def test_enter_shared_session_always_removes_observer(pytester, monkeypatch, fail):
    monkeypatch.setattr(lr, "LOGIN_REUSE_SITES", frozenset({"aa"}))
    H.install_fakes(monkeypatch)
    H.FLAGS["verify_fail"] = fail
    _site(pytester, "a", "aa", "def test_fn(logged_in_page):\n    pass\n")
    res = _run(pytester)
    res.assert_outcomes(**({"errors": 1} if fail else {"passed": 1}))
    seq = [e for e in H.EVENTS if e in (("ctx.on", "response"), ("ctx.remove_listener", "response"))]
    assert seq == [("ctx.on", "response"), ("ctx.remove_listener", "response")]


def test_page_passes_site_state_and_bumps_only_when_expected(pytester, monkeypatch):
    monkeypatch.setattr(lr, "LOGIN_REUSE_SITES", frozenset({"aa"}))
    H.install_fakes(monkeypatch)
    _site(pytester, "a", "aa", "def test_with_cfg(page, site_config):\n    pass\n\n\ndef test_without_cfg(page):\n    pass\n")
    _run(pytester).assert_outcomes(passed=2)
    # 只有帶 site_config 的 test 掛 request 計數監聽（site_state 有傳入 _new_configured_page）
    assert len(_names("ctx.on")) == 1 and _names("ctx.on")[0] == ("ctx.on", "request")
    assert _sidecar(pytester)["sites"]["aa"]["gen"] == 1      # 世代 bump 只發生 1 次


# ---------------- sidecar ----------------
def test_sidecar_written_without_junitxml_before_early_return(pytester, monkeypatch):
    monkeypatch.setattr(lr, "LOGIN_REUSE_SITES", frozenset())
    H.install_fakes(monkeypatch)
    _site(pytester, "a", "aa", "def test_fn(logged_in_page):\n    pass\n")
    _run(pytester).assert_outcomes(passed=1)                  # 無 --junitxml：xmlpath 為 None
    assert (pytester.path / "reports" / "login-reuse.json").is_file()


def test_sidecar_written_next_to_junitxml(pytester, monkeypatch):
    monkeypatch.setattr(lr, "LOGIN_REUSE_SITES", frozenset())
    H.install_fakes(monkeypatch)
    _site(pytester, "a", "aa", "def test_fn(logged_in_page):\n    pass\n")
    _run(pytester, "--junitxml=junit/aa.xml").assert_outcomes(passed=1)
    assert (pytester.path / "junit" / "aa-login-reuse.json").is_file()
    assert (pytester.path / "junit" / "aa-flaky.json").is_file()


# ---------------- 雙站 ----------------
def test_two_sites_heal_on_a_does_not_affect_b(pytester, monkeypatch):
    monkeypatch.setattr(lr, "LOGIN_REUSE_SITES", frozenset({"aa", "bb"}))
    H.install_fakes(monkeypatch, verdict=lambda c, s, t: "invalid" if c.site_id == "aa" else "valid")
    _site(pytester, "a", "aa", (
        "def test_1(logged_in_page):\n    pass\n\n\n"                    # capture_initial
        "def test_2(page, site_config):\n    pass\n\n\n"                  # 非共用登入 -> aa 世代 +1
        "def test_3(logged_in_page):\n    pass\n"))                      # invalid + 新世代 -> heal_expected
    _site(pytester, "b", "bb", (
        "def test_1(logged_in_page):\n    pass\n\n\n"
        "def test_2(logged_in_page):\n    pass\n"))                      # valid
    _run(pytester).assert_outcomes(passed=5)
    sites = _sidecar(pytester)["sites"]
    a, b = sites["aa"]["counts"], sites["bb"]["counts"]
    assert (a["capture_initial"], a["heal_expected"], a["heal_unexpected"]) == (1, 1, 0)
    assert (b["capture_initial"], b["heal_expected"], b["heal_unexpected"], b["inconclusive"]) == (1, 0, 0, 0)
    assert sites["bb"]["gen"] == 0 and sites["aa"]["gen"] == 1


# ---------------- AST：每個葉節點的 callee 與 keyword ----------------
def _fn(tree, name):
    return next(n for n in ast.walk(tree) if isinstance(n, ast.FunctionDef) and n.name == name)


def _calls(fn, attr):
    return [n for n in ast.walk(fn) if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute) and n.func.attr == attr]


def _recv(call):
    return call.func.value.id if isinstance(call.func.value, ast.Name) else None


def test_leaf_nodes_have_exact_callee_and_keyword():
    tree = ast.parse((ROOT / "conftest.py").read_text(encoding="utf-8"))

    # 1. _open_context：browser.new_context(storage_state=<login_state.storage_state()>, **launch_kwargs)
    [new_ctx] = [c for c in _calls(_fn(tree, "_open_context"), "new_context") if c.keywords and c.keywords[0].arg]
    assert _recv(new_ctx) == "browser"
    kw = next(k for k in new_ctx.keywords if k.arg == "storage_state")
    assert isinstance(kw.value, ast.Call) and kw.value.func.attr == "storage_state" and _recv(kw.value) == "login_state"

    # 2. _inject_state_cookies：context.add_cookies(<login_state.cookies()>)
    [add] = _calls(_fn(tree, "_inject_state_cookies"), "add_cookies")
    assert _recv(add) == "context" and len(add.args) == 1 and not add.keywords
    inner = add.args[0]
    assert isinstance(inner, ast.Call) and inner.func.attr == "cookies" and _recv(inner) == "login_state"

    # 3. _balance_verdict：dict(base_headers, authorization=<state.token(...)>)
    [tok] = _calls(_fn(tree, "_balance_verdict"), "token")
    assert _recv(tok) == "state"
    holders = [n for n in ast.walk(_fn(tree, "_balance_verdict"))
               if isinstance(n, ast.Call) and isinstance(n.func, ast.Name) and n.func.id == "dict"
               and any(k.arg == "authorization" and k.value is tok for k in n.keywords)]
    assert len(holders) == 1, "token 必須是 dict(..., authorization=...) 的 keyword 值"

    # 4. _capture_state：login_reuse.RedactedState(<context.storage_state()>)（Playwright API，立刻包裝）
    [ss] = _calls(_fn(tree, "_capture_state"), "storage_state")
    assert _recv(ss) == "context"
    wrappers = [n for n in ast.walk(_fn(tree, "_capture_state"))
                if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute) and n.func.attr == "RedactedState"
                and _recv(n) == "login_reuse" and n.args == [ss] and not n.keywords]
    assert len(wrappers) == 1, "context.storage_state() 必須直接作為 RedactedState(...) 的唯一引數"


# ---------------- 全 repo 窄範圍守門 ----------------
# 只掃固定的追蹤目錄（不掃 dev-notes/.venv，避免本機與 CI 結果不一致）。
# 刻意不禁 `.cookies()`：多個 test 合法使用 page.context.cookies()。
_SCAN = ("tests", "pages", "utils", "config", ".github/scripts")
_ALLOW = {"conftest.py", "utils/login_reuse.py",
          "tests/_guard/test_login_reuse_conftest_wiring.py", "tests/_guard/test_login_reuse_unit.py",
          "tests/_guard/test_login_reuse_pytester.py",
          "tests/_guard/_reuse_plugin.py", "tests/_guard/_reuse_harness.py"}
_FORBIDDEN = (re.compile(r"RedactedState"), re.compile(r"\.\s*storage_state\s*\("), re.compile(r"\.\s*token\s*\("),
              re.compile(r"login_state_store"), re.compile(r"get_store\s*\("))


def _scan_files():
    root = ROOT
    files = [p for p in root.glob("*.py")]
    for d in _SCAN:
        files += [p for p in (root / d).rglob("*.py") if "__pycache__" not in p.parts]
    return files


def test_redacted_state_and_unwrap_calls_stay_in_allowed_files():
    assert all((ROOT / d).is_dir() for d in _SCAN), "掃描目錄不存在（改名/搬移後需同步 _SCAN）"
    assert (ROOT / "utils" / "login_reuse.py").is_file()
    offenders = []
    for p in _scan_files():
        rel = p.relative_to(ROOT).as_posix()
        if rel in _ALLOW:
            continue
        text = p.read_text(encoding="utf-8")
        offenders += [f"{rel}: {pat.pattern}" for pat in _FORBIDDEN if pat.search(text)]
    assert not offenders, "登入 state 解開點只能在 root conftest 與 utils/login_reuse.py：" + "; ".join(offenders)
