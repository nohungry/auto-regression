"""守門測試用的假第三方物件（Playwright browser / context 等）。

刻意放在非 test 模組：不變式測試走訪例外 frame 時只排除「測試模組自己」的 frame，
本檔的 frame 會被掃描 —— 若有 raw state 經由例外傳播進 traceback，會被抓到。
"""


class BadCtx:
    """add_cookies 一律失敗，且例外訊息帶出所有 cookie（最壞情況）。"""

    def add_cookies(self, cookies):
        raise ValueError(f"bad {cookies}")


class BadBrowser:
    """new_context 一律失敗，例外訊息帶出 kwargs（含 storage_state）。"""

    def new_context(self, **kw):
        raise ValueError(f"bad {kw}")


class FakePage:
    def __init__(self, fail):
        self.fail = fail

    def add_init_script(self, *a, **k):
        if self.fail == "add_init_script":
            raise ValueError("boom add_init_script")


class FakeNewCtx:
    def __init__(self, fail):
        self.fail, self.closed = fail, False

    def on(self, *a):
        if self.fail == "on":
            raise ValueError("boom on")

    def new_page(self):
        if self.fail == "new_page":
            raise ValueError("boom new_page")
        return FakePage(self.fail)

    def close(self):
        self.closed = True


class FakeBrowser:
    def __init__(self, fail):
        self.fail = fail

    def new_context(self, **kw):
        if self.fail == "new_context":
            raise ValueError(f"boom {kw['storage_state']}")   # 第三方 frame 的 locals 含 raw state
        return FakeNewCtx(self.fail)
