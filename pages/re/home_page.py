"""
首頁 Page Object — re 站點 (BeWin)
登入成功後的首頁驗證與登出
"""

import time

from playwright.sync_api import Page, expect, TimeoutError as PlaywrightTimeoutError
from utils.dialog_helper import dismiss_server_error_if_present, dismiss_announcement_popup_if_present, wait_loading_if_present
from utils.screenshot_helper import get_screenshotter

_DROPDOWN_OPEN_TOTAL_S = 15
_DROPDOWN_OPEN_ROUND_MS = (2000, 3000, 5000)  # 每輪（點擊+等待）上限，遞增


class HomePage:

    # 登入 token 所在 cookie 名稱（D-027 登入狀態重用：server 端有效性檢查以此 cookie 值呼叫 API）
    TOKEN_COOKIE = "DRE"

    def __init__(self, page: Page):
        self.page = page

        # Selectors
        self.avatar     = page.locator('img[alt="avatar"]')
        self.logout_btn = page.locator('button', has_text="登出")
        self.login_btn  = page.locator('button', has_text="登入")

    def is_logged_in(self) -> bool:
        """判斷目前是否已登入（avatar 可見 = True；登入鈕可見 = False）。

        頁面已穩定時的 UI 登入狀態判定；開頁後立即呼叫結果不穩定，不是登入完成的等待。
        有界判定：在 5s 內等「avatar」或「登入鈕」其一出現，再依出現的一邊回傳。
        兩邊皆未出現（遊戲分頁 / iframe / 載入卡住等無 navbar 的頁面）→ 回 False：
        此時無法從該頁登出（logout 需 navbar），誤判 True 只會白跑一次必敗的登出。
        """
        avatar, login = self.avatar.first, self.login_btn.first
        try:
            avatar.or_(login).filter(visible=True).first.wait_for(state="visible", timeout=5000)
        except PlaywrightTimeoutError:
            return False
        return avatar.is_visible()

    def verify_logged_in(self):
        """輕量驗證：已登入（avatar 可見即代表）。無副作用。~1s
        對齊 LT 版 API；適合 fixture 與單純確認登入狀態時使用。
        """
        sh = get_screenshotter(self.page)
        expect(self.avatar).to_be_visible(timeout=10000)
        if sh: sh.capture(self.avatar, "verify_已登入_頭像")

    def verify_login_success(self, username: str):
        """驗證登入成功：右上角應顯示帳號名稱。
        E2E 登入 TC 使用；若只需確認已登入狀態，改用 verify_logged_in() 更輕量。
        """
        sh = get_screenshotter(self.page)
        username_el = self.page.locator(f"text={username}")
        expect(username_el).to_be_visible(timeout=10000)
        if sh: sh.capture(username_el, f"verify_帳號顯示_{username}")

    def dismiss_any_popups(self):
        """進首頁後清除可能出現的彈窗（伺服器錯誤 / BeWin 公告）"""
        dismiss_server_error_if_present(self.page)
        dismiss_announcement_popup_if_present(self.page)

    def open_user_dropdown(self):
        """點擊頭像，展開下拉選單

        冪等：選單已開（登出按鈕可見）直接 return，不再 toggle，避免 logout() 等呼叫端
        把已開的選單關掉。注意這是「瞬間快照」判斷，離場淡出中的選單可能被誤判為已開；
        呼叫端前通常有 go_home，風險低。
        有上限 retry-click（D-027）：導航後太早點擊（hydration dead zone，不限還原態）時 click handler 尚未掛上，
        點擊會靜默失效，故需重試。
        每次點擊前再檢查一次是否已開（縮小競態縫隙）；每輪等待遞增
        （2000 / 3000 / 5000ms，之後維持最後一值），避免開得慢的選單被下一擊 toggle 關掉。
        點擊本身帶 timeout（取剩餘時間與該輪上限較小者），逾時計入重試。
        總上限 15s，超過先截圖 loading_開啟選單失敗 再 raise RuntimeError
        （訊息含點擊次數與總耗時）。
        """
        sh = get_screenshotter(self.page)
        if self.logout_btn.is_visible():
            return
        self.avatar.scroll_into_view_if_needed()
        if sh: sh.capture(self.avatar, "click_頭像開啟選單")
        start = time.monotonic()
        deadline = start + _DROPDOWN_OPEN_TOTAL_S
        attempts = 0
        while True:
            if self.logout_btn.is_visible():
                return
            remaining_ms = (deadline - time.monotonic()) * 1000
            if remaining_ms <= 0:
                break
            round_ms = min(
                _DROPDOWN_OPEN_ROUND_MS[min(attempts, len(_DROPDOWN_OPEN_ROUND_MS) - 1)],
                remaining_ms,
            )
            attempts += 1
            round_start = time.monotonic()
            try:
                self.avatar.click(timeout=round_ms)
                left_ms = round_ms - (time.monotonic() - round_start) * 1000
                expect(self.logout_btn).to_be_visible(timeout=max(left_ms, 100))
                return
            except (AssertionError, PlaywrightTimeoutError):
                continue
        if sh: sh.full_page("loading_開啟選單失敗")
        raise RuntimeError(
            f"open_user_dropdown: {attempts} 次點擊、{time.monotonic() - start:.1f}s 內登出按鈕仍未出現"
        )

    def click_nav_item(self, name: str):
        """點擊主導覽列項目（真人 / 電子 / 捕魚 / 體育 / 鬥雞 等）"""
        sh = get_screenshotter(self.page)
        nav = self.page.locator(f"text={name}").first
        nav.scroll_into_view_if_needed()
        if sh: sh.capture(nav, f"click_導覽_{name}")
        nav.click()
        # 切換分類頁會觸發 loading 動畫，等待消失後再繼續
        if wait_loading_if_present(self.page):
            if sh: sh.full_page(f"loading_完成_分類_{name}")

    def logout(self):
        """點擊頭像 → 選擇登出 → 驗證登出成功"""
        sh = get_screenshotter(self.page)
        dismiss_server_error_if_present(self.page)
        self.open_user_dropdown()
        # 下拉選單開啟後可能再次出現伺服器錯誤彈窗
        dismiss_server_error_if_present(self.page)
        self.logout_btn.scroll_into_view_if_needed()
        if sh: sh.capture(self.logout_btn, "click_登出")
        self.logout_btn.click()
        # 驗證登出成功：右上角出現「登入」按鈕
        expect(self.login_btn).to_be_visible(timeout=5000)
        if sh: sh.capture(self.login_btn, "verify_登出成功")
