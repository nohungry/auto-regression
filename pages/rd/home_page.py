"""
首頁 Page Object — rd 站點 (狗狗娛樂城)
登入成功後的首頁驗證與登出

⚠️ RD 與 rc/re 的差異：
- RD navbar **不顯示 username/avatar**（藏在「個人資訊」menu 內，要點開才出現）
- 因此 verify_login_success 不能用 `text={username}`，改用「登錄」按鈕消失當信號
- verify_logged_in 用「登錄按鈕消失」判定；is_logged_in 為弱判定（登錄鈕不可見 + Dlu cookie，D-027）
"""

import time

from playwright.sync_api import Page, expect, TimeoutError as PlaywrightTimeoutError
from utils.dialog_helper import dismiss_server_error_if_present, dismiss_announcement_popup_if_present, wait_loading_if_present, clear_stuck_leave_overlay_if_present
from utils.screenshot_helper import get_screenshotter

_DROPDOWN_OPEN_TOTAL_S = 15
_DROPDOWN_OPEN_ROUND_MS = (2000, 3000, 5000)  # 每輪（點擊+等待）上限，遞增


class HomePage:

    # 登入 token 所在 cookie 名稱（D-027 登入狀態重用：server 端有效性檢查以此 cookie 值呼叫 API）
    TOKEN_COOKIE = "Dlu"

    def __init__(self, page: Page):
        self.page = page

        # Selectors
        # navbar 「登錄」按鈕（未登入才出現），用 button.neon-btn 過濾掉 modal/下載 等其他主按鈕
        self.login_btn  = page.locator('button.neon-btn', has_text="登錄")
        # 「個人資訊」是 navbar 永遠存在的 menu item（不論登入態），用作登入後 navbar 已 hydrate 的信號；
        # 登入後點擊會打開個人資訊面板，內含「登出」按鈕
        # NOTE: 內層 <p>個人資訊</p> 有 `opacity-0 lg:hidden` 在 lg viewport 上 display:none，
        # 不能用 `text=個人資訊`（會命中 invisible 的 P）— 改用外層 `div.cursor-pointer` + has_text
        # 鎖定可點擊的 sidebar item DIV。
        self.personal_info_menu = page.locator('div.cursor-pointer', has_text="個人資訊").first
        # 登出按鈕在個人資訊面板內，使用 button.main-btn 與其他面板按鈕（如「修改密碼」）區分
        self.logout_btn = page.locator('button.main-btn', has_text="登出")
        # 為了 logout flow API 一致，留 avatar 介面但 RD 上實際是「個人資訊」icon
        self.avatar = self.personal_info_menu

    def is_logged_in(self) -> bool:
        """判斷目前是否已登入（弱判定：登錄鈕不可見 且 Dlu cookie 存在）。
        RD navbar 無穩定的正向元素，故不採 Tailwind badge class。
        流程：先等 navbar hydrate（「登錄」鈕或「個人資訊」menu 其一可見，5s；
        personal_info_menu 不論登入與否都存在，只是 hydrate 訊號，不代表已登入），
        之後對「登錄」鈕單點取樣 + Dlu cookie。逾時（無 navbar：遊戲分頁 / iframe / 載入卡住）→ 回 False。
        弱判定限制：頁面未穩定時（例如被踢 state 在 401 清 UI 前）可能誤判 True，
        cookie 條件只擋 cookie 已被清除的情形。頁面已穩定時使用；開頁後立即呼叫結果不穩定，
        不是登入完成的等待，有效性判定不可依賴它。
        """
        try:
            self.login_btn.or_(self.personal_info_menu).filter(visible=True).first.wait_for(state="visible", timeout=5000)
        except PlaywrightTimeoutError:
            return False
        if self.login_btn.first.is_visible():
            return False
        return any(c.get("name") == self.TOKEN_COOKIE and c.get("value")
                   for c in self.page.context.cookies())

    def verify_logged_in(self):
        """輕量驗證：已登入（「登錄」按鈕消失即代表）。無副作用。
        對齊 rc/re/lt 的 API；RD 因 navbar 不顯示 avatar，改以「登錄」消失判定。
        """
        sh = get_screenshotter(self.page)
        expect(self.login_btn).not_to_be_visible(timeout=10000)
        if sh: sh.capture(self.personal_info_menu, "verify_已登入_navbar")

    def verify_login_success(self, username: str):
        """驗證登入成功：navbar「登錄」按鈕消失。

        RD 與 rc/re 不同：navbar 不顯示帳號名（藏在「個人資訊」menu 內），
        也無 visible avatar，無法用 text={username} 或 avatar 驗證。
        最可靠的信號是「登錄」按鈕消失（登入後 navbar UI 重新 render）。
        username 參數保留以對齊 API，實際用作 screenshot label。
        """
        sh = get_screenshotter(self.page)
        expect(self.login_btn).not_to_be_visible(timeout=10000)
        if sh: sh.full_page(f"verify_登入成功_{username}")

    def dismiss_any_popups(self):
        """進首頁後清除可能出現的彈窗（伺服器錯誤 / 公告），並清卡死的離場遮罩"""
        dismiss_server_error_if_present(self.page)
        dismiss_announcement_popup_if_present(self.page)
        clear_stuck_leave_overlay_if_present(self.page)

    def open_user_dropdown(self):
        """點擊「個人資訊」icon 開啟個人資訊面板（內含登出按鈕）

        RD 與 rc/re 不同：navbar 沒有 avatar dropdown，登入後仍是側邊「個人資訊」menu，
        點擊後開啟一個面板顯示帳號資訊與「修改密碼 / 登出」按鈕。

        dialog-mask 蓋板會攔截 pointer events（同 login_page.open_login_form 的 pattern），
        必須用 dispatch_event 繞過 actionability check。

        冪等：選單已開（登出按鈕可見）直接 return，不再 toggle，避免 logout() 等呼叫端
        把已開的選單關掉。注意這是「瞬間快照」判斷，離場淡出中的選單可能被誤判為已開；
        呼叫端前通常有 go_home，風險低。
        有上限 retry-click（D-027）：前幾次點擊會被吞，機制未確認（見 D-027 實測 Q2）。
        每次點擊前再檢查一次是否已開（縮小競態縫隙）；每輪等待遞增
        （2000 / 3000 / 5000ms，之後維持最後一值），避免開得慢的選單被下一擊 toggle 關掉。
        點擊本身帶 timeout（取剩餘時間與該輪上限較小者），逾時計入重試。
        總上限 15s，超過先截圖 loading_開啟選單失敗 再 raise RuntimeError
        （訊息含點擊次數與總耗時、最後一次 dialog-mask 是否存在）。
        """
        sh = get_screenshotter(self.page)
        if self.logout_btn.is_visible():
            return
        self.avatar.scroll_into_view_if_needed()
        if sh: sh.capture(self.avatar, "click_個人資訊_開啟面板")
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
                self.avatar.dispatch_event("click", timeout=round_ms)
                left_ms = round_ms - (time.monotonic() - round_start) * 1000
                expect(self.logout_btn).to_be_visible(timeout=max(left_ms, 100))
                return
            except (AssertionError, PlaywrightTimeoutError):
                continue
        if sh: sh.full_page("loading_開啟選單失敗")
        mask_present = self.page.locator('[class*="dialog-mask"]').count() > 0
        raise RuntimeError(
            f"open_user_dropdown: {attempts} 次點擊、{time.monotonic() - start:.1f}s 內登出按鈕仍未出現"
            f"；dialog-mask 存在={mask_present}"
        )

    def click_nav_item(self, name: str):
        """點擊主導覽列項目（真人 / 電子 / 捕魚 / 體育 / 彩票 / 鬥雞）"""
        sh = get_screenshotter(self.page)
        # dev-rd 偶發 fade-leave 遮罩卡死攔截導覽點擊（2026-07-21 實錄）
        clear_stuck_leave_overlay_if_present(self.page)
        nav = self.page.locator(f"text={name}").first
        nav.scroll_into_view_if_needed()
        if sh: sh.capture(nav, f"click_導覽_{name}")
        nav.click()
        if wait_loading_if_present(self.page):
            if sh: sh.full_page(f"loading_完成_分類_{name}")

    def logout(self):
        """點擊個人資訊 → 選擇登出 → 驗證登出成功

        登出按鈕位於個人資訊面板內，與 login modal 共用 dialog-mask 蓋板系統，
        點擊用 dispatch_event 繞過 pointer-events 攔截（與 open_user_dropdown 同 pattern）。
        """
        sh = get_screenshotter(self.page)
        dismiss_server_error_if_present(self.page)
        self.open_user_dropdown()
        dismiss_server_error_if_present(self.page)
        self.logout_btn.scroll_into_view_if_needed()
        if sh: sh.capture(self.logout_btn, "click_登出")
        self.logout_btn.dispatch_event("click")
        # 驗證登出成功：右上角出現「登錄」按鈕（注意 RD 用「登錄」非「登入」）
        expect(self.login_btn).to_be_visible(timeout=5000)
        if sh: sh.capture(self.login_btn, "verify_登出成功")
