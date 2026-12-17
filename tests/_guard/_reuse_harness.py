"""D-027 S5：pytester 守門測試用的離線 harness（假 browser / context / page / POM + 事件紀錄）。

注意：與 `auto_screenshot`（autouse，會 attach ScreenshotHelper）的互動尚未涵蓋——plugin 刻意不曝光它。

載入方式（刻意選擇）：不在 pytester 目錄放頂層 conftest.py（它的模組名也是 `conftest`，pytest 載入時會
把 sys.modules["conftest"] 換掉，且無法 import 真正的 root conftest）。改由外層 import 一次 root conftest
（與 test_login_reuse_conftest_wiring.py 相同的 `import_module("conftest")`），再用 `-p tests._guard._reuse_plugin`
把 root conftest 的 fixture / hook 以「同一個函式物件」重新曝光給內層 pytester session。
因此：外層對 `conftest` 模組屬性與 `login_reuse.LOGIN_REUSE_SITES` 的 monkeypatch 會直接作用於內層執行，
內層跑的是真正的 `page` / `logged_in_page` / `class_logged_in_page` / `pytest_sessionfinish`。
`browser` 由 plugin 以假物件覆寫；`site_config` 由各 pytester 子目錄的 conftest.py 覆寫（模擬各站 conftest）。
"""
import importlib

root = importlib.import_module("conftest")   # 必須在外層（pytester 載入 conftest 前）先 import 並持有參照

EVENTS = []   # 內層執行期間的事件序列（tuple），外層測試讀取斷言
FLAGS = {}    # 外層測試對假物件的行為開關（例如 verify_fail）


def reset():
    EVENTS.clear()
    FLAGS.clear()


class FakePage:
    def __init__(self, ctx):
        self.context = ctx

    def add_init_script(self, *a, **k):
        EVENTS.append(("add_init_script",))

    def goto(self, url, **kw):
        EVENTS.append(("goto", url))


class FakeContext:
    def __init__(self, kwargs):
        self.kwargs = kwargs
        self.listeners = []

    def on(self, name, fn):
        self.listeners.append((name, fn))
        EVENTS.append(("ctx.on", name))

    def remove_listener(self, name, fn):
        self.listeners.remove((name, fn))
        EVENTS.append(("ctx.remove_listener", name))

    def add_cookies(self, cookies):
        EVENTS.append(("add_cookies", len(cookies)))

    def new_page(self):
        return FakePage(self)

    def close(self):
        EVENTS.append(("ctx.close",))


class FakeBrowser:
    def new_context(self, **kw):
        # 只記 kwargs 的 key（不記值，避免把 state 內容帶進事件）
        EVENTS.append(("new_context", tuple(sorted(kw))))
        return FakeContext(kw)


class FakeLoginPage:
    def __init__(self, pg, url):
        pass

    def goto_and_login(self, u, p):
        EVENTS.append(("real_login",))


class FakeHomePage:
    TOKEN_COOKIE = "TKN"

    def __init__(self, pg):
        pass

    def dismiss_any_popups(self):
        EVENTS.append(("dismiss",))

    def verify_logged_in(self):
        EVENTS.append(("verify_logged_in",))
        if FLAGS.get("verify_fail"):
            raise AssertionError("fake verify_logged_in failure")


def install_fakes(monkeypatch, *, verdict="valid"):
    """把 root conftest 的 POM factory、HTTP 判定、真實登入擷取換成離線假物件；ensure 以包裝版記錄呼叫。"""
    state = {"cookies": [{"name": "TKN", "value": "x", "domain": "d", "path": "/"}], "origins": []}

    def fake_capture(browser, cfg, ss, nodeid, kind, token_cookie):
        EVENTS.append(("capture", kind))
        ss.record(kind, nodeid)
        ss.set_state(dict(state))

    real_ensure = root._ensure_valid_state

    def spy_ensure(*a, **k):
        EVENTS.append(("ensure",))
        return real_ensure(*a, **k)

    monkeypatch.setattr(root, "get_login_page_class", lambda s: FakeLoginPage)
    monkeypatch.setattr(root, "get_home_page_class", lambda s: FakeHomePage)
    monkeypatch.setattr(root, "_capture_state", fake_capture)
    verdict_fn = verdict if callable(verdict) else (lambda c, s, t: verdict)
    monkeypatch.setattr(root, "_balance_verdict", verdict_fn)
    monkeypatch.setattr(root, "_ensure_valid_state", spy_ensure)
