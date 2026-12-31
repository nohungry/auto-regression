"""
pytest 全域設定
- 讀取 --site 參數
- 提供 site_config / page / logged_in_page / class_logged_in_page fixture
- 前台登入狀態重用（D-027，LOGIN_REUSE 開關 + utils/login_reuse.py 白名單；不在白名單（或 LOGIN_REUSE=off）的站點＝走舊路徑）

執行環境自動偵測：
- Windows：Playwright 直接啟動 Chrome（無需手動開瀏覽器）
- WSL/Linux：透過 CDP 連線到已開啟的 Windows Chrome（需設定 CDP_URL）
- 任一環境設 `BROWSER_MODE=local`：改用本機 Playwright 內建 chromium（不碰 CDP），
  作為 CDP 管道不可用時的備援；預設有頭，`HEADLESS=true` 轉無頭

Fixture 選用指引：
  page                  — 每個測試獨立 context。適合 Smoke test。
  logged_in_page        — 同上，但已預先登入。適合 Smoke test 的登入後驗證。
  class_logged_in_page  — 一個 class 只登入一次，共用 session。適合功能型測試。
  go_home               — 搭配 class_logged_in_page，每個測試前回到首頁清理彈窗。
"""

import os
import re
import sys
import itertools
import json
import socket
import subprocess
import time
import pytest
import requests
from urllib.parse import urlparse
from playwright.sync_api import Page, Playwright
from config.settings import get_site_config
from utils import login_reuse
from utils.api_helpers import api_base_url_for, api_headers_for
from pages.factory import get_login_page_class, get_home_page_class
from utils.dialog_helper import dismiss_server_error_if_present
from utils.screenshot_helper import (
    ScreenshotHelper, attach_screenshotter, detach_screenshotter
)


def _is_wsl() -> bool:
    """偵測是否在 WSL 環境下執行"""
    if sys.platform != 'linux':
        return False
    try:
        with open('/proc/version', 'r') as f:
            return 'microsoft' in f.read().lower()
    except Exception:
        return False


def _is_ci() -> bool:
    """偵測是否在 CI 環境（GitHub Actions / 通用 CI runner 皆 export `CI=true`）"""
    return os.getenv("CI", "").lower() == "true"


def _use_local_browser() -> bool:
    """是否改用本機 Playwright 內建 chromium（`BROWSER_MODE=local`）。

    用於 CDP 管道不可用時（例如 OS 更新後 WSL→Windows 的 inbound 被新的 Hyper-V
    防火牆擋掉）仍能跑測試：直接在 WSL 內 launch chromium，零跨界依賴。
    預設**有頭**（WSLg 提供顯示），`HEADLESS=true` 可轉無頭。
    """
    return os.getenv("BROWSER_MODE", "").lower() == "local"


def _is_launched_browser() -> bool:
    """瀏覽器是否由 Playwright 自己 launch（相對於 connect_over_cdp 接既有 Chrome）。

    viewport 策略、CDP 視窗操作、service worker patch 的真正判準是這個，
    而不是「是否在 CI」——CI 只是 launch 模式的其中一種情境。
    """
    return _is_ci() or _use_local_browser()


def _is_cdp_ready(cdp_url: str) -> bool:
    """檢查 CDP port 是否已在監聽"""
    parsed = urlparse(cdp_url)
    host = parsed.hostname or '127.0.0.1'
    port = parsed.port or 9222
    try:
        with socket.create_connection((host, port), timeout=1):
            return True
    except OSError:
        return False


# Playwright driver 中 `_onAttachedToTarget` 的 assert 呼叫；不同版本的檔案版面不同：
# - 舊版：拆分模組 `lib/server/chromium/crBrowser.js`，寫法 `(0, import_assert.assert)(...)`
# - 新版：全部打包進 `lib/coreBundle.js`，寫法 `assert(...)`
# 兩者都找，找到哪個就 patch 哪個（未來若再改版面，加一列即可）。
_SW_PATCH_CANDIDATES = (
    os.path.join('driver', 'package', 'lib', 'server', 'chromium', 'crBrowser.js'),
    os.path.join('driver', 'package', 'lib', 'coreBundle.js'),
)

# 抓 assert 呼叫本身（含前置縮排），兩種寫法都涵蓋
_SW_ASSERT_RE = re.compile(
    r'(?P<indent>[ \t]*)'
    r'(?P<call>(?:\(0, import_assert\.assert\)|assert)\(\s*targetInfo\.browserContextId,\s*'
    r'"targetInfo: " \+ JSON\.stringify\(targetInfo, null, 2\)\);)'
)
# assert 之前建立的 child session 變數（新版被 minify 成 session2）——detach 要用它
_SW_SESSION_RE = re.compile(r'const (\w+) = this\._session\.createChildSession\(sessionId\);')

_SW_PATCH_MARKER = '__PW_SW_NO_CTX_PATCH__'


def _patch_playwright_crbrowser_sw_assert() -> bool:
    """
    Patch Playwright driver：讓 pre-existing service_worker target（沒有 browserContextId）
    不要觸發 assertion，改為靜默 detach。

    背景：若 Chrome 曾造訪過註冊 Service Worker 的站（例：RC 站前台），SW target
    在日後 CDP 重連時會被列出但 `browserContextId` 為空（default context，Chrome 不填該欄位）。
    Playwright `_onAttachedToTarget` 的 `assert(targetInfo.browserContextId, ...)` 因此 throw，
    整個 connect_over_cdp 掛掉（錯誤訊息是 "Connection closed while reading from the driver"，
    看起來像 Chrome 掛了，實際不是），使用者被迫重啟 Chrome。

    **本函式只影響本機 venv 的 driver，不進 git**；venv 重建 / Playwright 升版後會失效，
    下次 pytest 啟動時本函式會自動重新套用。

    版面相容：新舊兩種 driver 檔案版面都試（見 `_SW_PATCH_CANDIDATES`）。2026-08-10 起
    Playwright 把 driver 打包進 `coreBundle.js`，原本只找 `crBrowser.js` 的版本會靜默失效，
    導致「有 stuck SW 就整批 CDP 測試全滅」且無任何提示。

    本函式 idempotent：已 patch 的 driver 直接回 True。
    找不到目標（Playwright 再改版面）時安全跳過並印出提示，不阻擋測試。
    """
    import importlib.util

    try:
        spec = importlib.util.find_spec('playwright')
        if not spec or not spec.submodule_search_locations:
            return False
        pw_root = spec.submodule_search_locations[0]
    except Exception:
        return False

    tried = []
    for rel_path in _SW_PATCH_CANDIDATES:
        path = os.path.join(pw_root, rel_path)
        if not os.path.isfile(path):
            continue
        tried.append(rel_path)

        try:
            with open(path, 'r', encoding='utf-8') as f:
                content = f.read()
        except Exception:
            continue

        if _SW_PATCH_MARKER in content:
            return True  # 已 patch 過

        m = _SW_ASSERT_RE.search(content)
        if not m:
            continue

        # detach 用的 child session 變數名由檔案現況推導（新版 minify 成 session2），不寫死
        sess = _SW_SESSION_RE.search(content, 0, m.start())
        if not sess:
            continue
        session_var = sess.group(1)

        indent = m.group('indent')
        replacement = (
            f'{indent}// {_SW_PATCH_MARKER} — 容忍 pre-existing service_worker target 缺 browserContextId\n'
            f'{indent}if (!targetInfo.browserContextId) {{\n'
            f'{indent}  if (targetInfo.type === "service_worker") '
            f'{{ {session_var}.detach().catch(() => {{}}); return; }}\n'
            f'{indent}  {m.group("call")}\n'
            f'{indent}}}'
        )
        new_content = content[:m.start()] + replacement + content[m.end():]

        try:
            with open(path, 'w', encoding='utf-8') as f:
                f.write(new_content)
            print(f'[CDP] Playwright driver patched：容忍 stuck service worker（{path}）')
            return True
        except Exception as e:
            print(f'[CDP] Playwright driver patch 失敗，略過：{type(e).__name__}: {e}')
            return False

    print(
        '[CDP] 找不到可 patch 的 Playwright driver assert（已試：'
        f'{tried or list(_SW_PATCH_CANDIDATES)}）。'
        '若之後 connect_over_cdp 出現 "Connection closed while reading from the driver"，'
        '多半是 stuck service worker，需更新 _SW_PATCH_CANDIDATES / _SW_ASSERT_RE。'
    )
    return False


def _detach_stuck_service_workers(cdp_url: str) -> int:
    """
    Pre-flight：偵測 CDP 上 attached 的 service_worker target，逐一關閉。

    原因：若 Chrome 曾造訪過會註冊 Service Worker 的站（例：RC 站前台的 /sw.js），
    該 SW target 會以 attached=true 存在於既有 CDP。Playwright 的
    CRBrowser._onAttachedToTarget 對 service_worker 有「不應已 attached」的 assertion，
    直接 connect_over_cdp 會打到 assert → "Connection closed while reading from the driver"。

    實作：用 Chrome DevTools HTTP endpoint `/json` 列舉 targets，對 type=service_worker
    的項目呼叫 `/json/close/<targetId>`（HTTP，不需 WebSocket、不受 Chrome 的
    --remote-allow-origins 限制）。

    ⚠️ `/json/close/<id>` 對 service_worker target **常常回 200 但實際關不掉**
    （2026-08-10 實測：回報關閉 4 個，重新列舉仍是 4 個）。因此本函式**以重新列舉為準**
    回報真正消失的數量，不用 HTTP 200 當成功——否則訊息會誤導人以為 SW 已清乾淨，
    往錯的方向查連線問題。真正的防線是 `_patch_playwright_crbrowser_sw_assert()`。

    失敗一律 silent（例：CDP 未開、網路錯）。

    Returns: **實際消失**的 SW 數量（0 代表沒 SW、關不掉、或整段被跳過）。
    """
    try:
        import json
        import urllib.request
    except Exception:
        return 0

    def _list_sw_ids():
        list_url = cdp_url.rstrip('/') + '/json'
        with urllib.request.urlopen(list_url, timeout=2) as resp:
            targets = json.loads(resp.read())
        return {t.get('id') for t in targets if t.get('type') == 'service_worker' and t.get('id')}

    try:
        before = _list_sw_ids()
    except Exception as e:
        print(f'[CDP] service worker 列舉失敗，略過：{type(e).__name__}: {e}')
        return 0

    if not before:
        return 0

    for target_id in before:
        try:
            close_url = cdp_url.rstrip('/') + f'/json/close/{target_id}'
            with urllib.request.urlopen(close_url, timeout=2):
                pass
        except Exception:
            pass  # 單一 SW 關不掉不影響整體流程

    try:
        after = _list_sw_ids()
    except Exception:
        return 0  # 複查失敗就不宣稱關掉了任何東西

    closed = len(before - after)
    remaining = len(after)
    if closed:
        print(f'[CDP] 已關閉 {closed} 個 stuck service worker target')
    if remaining:
        print(
            f'[CDP] 仍有 {remaining} 個 service worker target 關不掉（Chrome 不接受對 SW 的 '
            '/json/close）；改由 driver patch 容忍，不影響連線'
        )
    return closed


def _start_chrome_from_wsl(cdp_url: str) -> None:
    """WSL 環境下自動啟動 Windows Chrome（帶 remote debugging）"""
    chrome_path = '/mnt/c/Program Files/Google/Chrome/Application/chrome.exe'
    if not os.path.exists(chrome_path):
        raise RuntimeError(
            f'找不到 Chrome：{chrome_path}\n'
            '請確認 Chrome 已安裝於 C:\\Program Files\\Google\\Chrome\\Application\\'
        )

    parsed = urlparse(cdp_url)
    port = parsed.port or 9222

    subprocess.Popen([
        chrome_path,
        f'--remote-debugging-port={port}',
        '--remote-debugging-address=0.0.0.0',
        '--user-data-dir=C:\\temp\\chrome-cdp-debug',
        '--no-first-run',
        '--no-default-browser-check',
    ])

    # 等待 Chrome 就緒（最多 10 秒）
    for _ in range(20):
        time.sleep(0.5)
        if _is_cdp_ready(cdp_url):
            return

    raise RuntimeError(f'Chrome 啟動超時，無法連線到 {cdp_url}')


_MEMBER_LOGIN_PATH = "/api/Member/memberLogin"


def _count_member_login(request, site_state) -> None:
    """context 層請求監聽：POST 且 path 精確等於 memberLogin 才計（排除 OPTIONS preflight）。"""
    if request.method == "POST" and urlparse(request.url).path == _MEMBER_LOGIN_PATH:
        site_state.real_logins_observed += 1


def _open_context(browser, launch_kwargs, login_state):
    """開 context；login_state（RedactedState，含 token）為 None 時與舊行為完全一致。

    帶 state 時，任何例外一律轉成只含型別名的 RuntimeError（不附第三方原訊息）：except 區塊內只記型別名，
    raise 在 except 外，使新例外沒有 __context__ / __cause__ 指回含 token 的第三方 frame。
    state 只在 new_context 引數位置解開（不綁區域變數）。
    """
    if login_state is None:
        return browser.new_context(**launch_kwargs)
    __tracebackhide__ = True
    failure = None
    try:
        return browser.new_context(storage_state=login_state.storage_state(), **launch_kwargs)
    except Exception as e:  # noqa: BLE001 — 只記型別名，於 except 外 re-raise，非靜默吞錯
        failure = f"{type(e).__module__}.{type(e).__qualname__}"
    raise RuntimeError(f"new_context(storage_state) failed: {failure}")


def _inject_state_cookies(context, login_state) -> None:
    """把共用 state 的 cookies 注入 context；例外處理同 _open_context（只留型別全名（module.qualname）、切斷例外鏈）。"""
    __tracebackhide__ = True
    failure = None
    try:
        context.add_cookies(login_state.cookies())
    except Exception as e:  # noqa: BLE001 — 只記型別名，於 except 外 re-raise，非靜默吞錯
        failure = f"{type(e).__module__}.{type(e).__qualname__}"
    if failure:
        raise RuntimeError(f"add_cookies failed: {failure}")


def _new_configured_page(browser, install_toast_observer=True, login_state=None, site_state=None):
    """
    建立新的 browser context + page，並套用標準設定：
    - 視窗最大化（CDP `Browser.setWindowBounds windowState=maximized`）；
      CI 環境無 window manager 不支援，改用 explicit viewport 1920×1080
    - 注入 MutationObserver 自動關閉伺服器錯誤彈窗（`install_toast_observer=True` 時）
    - `login_state`：login_reuse.RedactedState（帶入既有登入狀態，D-027 reuse 路徑；預設 None＝全新 context）
    - `site_state`：該站的 login_reuse.SiteState；有值時 context 層掛 memberLogin 請求計數
      （精確 path 比對、不 hook POM；舊路徑也計，供新舊對照）
    回傳 (context, page)

    若 setup 過程任何步驟失敗，會關閉已建立的 context 再 raise，避免 Chrome 視窗洩漏。

    歷史記錄（2026-05-04 嘗試移除 / 改寫 observer 失敗）：
    - 完全移除 → 6 fail + 5 error（伺服器錯誤 popup 擋住操作）
    - 白名單（只關「伺服器錯誤」）→ 漏其他 popup
    - 黑名單（密碼錯誤/帳號不存在不關）→ JS 掃 DOM 慢 50-100ms 仍被 popup 擋
    結論：保留原始 aggressive observer 為**預設**，不弱化任何 test 的 popup 防護。

    需斷言 toast 可見的 test（如 RC test_login_wrong_password /
    test_login_wrong_username）改用 `@pytest.mark.no_toast_observer` marker：
    `page` fixture 偵測到該 marker 時傳 `install_toast_observer=False`，**完全不安裝**
    observer（而非弱化其邏輯）→ toast 不再被秒關，斷言確定性成立，不需 rerun 吸收。
    """
    if _is_launched_browser():
        # launch 模式（CI headless / BROWSER_MODE=local）用 explicit viewport：
        # headless 無 window manager 不支援 setWindowBounds maximize，
        # 有頭的 WSLg 視窗尺寸也不穩定 → 固定 1920×1080 讓截圖尺寸可預期
        launch_kwargs = {"viewport": {"width": 1920, "height": 1080}}
    else:
        # CDP 模式（Windows / WSL / Linux 接既有 Chrome）：no_viewport + CDP maximize
        launch_kwargs = {"no_viewport": True}
    context = _open_context(browser, launch_kwargs, login_state)

    try:
        if site_state is not None:
            context.on("request", lambda req: _count_member_login(req, site_state))
        page = context.new_page()

        if not _is_launched_browser():
            cdp = context.new_cdp_session(page)
            window_id = cdp.send("Browser.getWindowForTarget")["windowId"]
            cdp.send("Browser.setWindowBounds", {
                "windowId": window_id,
                "bounds": {"windowState": "maximized"},
            })
            cdp.detach()

        if install_toast_observer:
            page.add_init_script("""
                new MutationObserver(() => {
                    // 自動關閉伺服器錯誤彈窗（RC 站特有）
                    const toastBtn = document.querySelector('button.toast-confirm-btn');
                    if (toastBtn && toastBtn.offsetParent !== null) toastBtn.click();
                }).observe(document.body, { childList: true, subtree: true });
            """)
    except BaseException:
        context.close()
        raise

    return context, page


@pytest.fixture(scope="session")
def browser(playwright: Playwright):
    if _is_ci():
        # CI（GitHub Actions / 等）：直接 launch Playwright 內建 chromium，無需 CDP / Windows Chrome
        # 預設 headless（CI 無顯示），可用 HEADLESS=false 環境變數覆寫做 debug
        headless = os.getenv("HEADLESS", "true").lower() == "true"
        browser = playwright.chromium.launch(headless=headless)
        yield browser
        browser.close()
    elif _use_local_browser():
        # BROWSER_MODE=local：本機 launch Playwright 內建 chromium，完全不碰 CDP。
        # CDP 管道被外部因素切斷（Hyper-V 防火牆 / portproxy / Windows Chrome 沒開）時的備援路徑。
        # 預設有頭（WSLg 顯示視窗，畫面可目視），HEADLESS=true 轉無頭。
        headless = os.getenv("HEADLESS", "false").lower() == "true"
        browser = playwright.chromium.launch(headless=headless)
        yield browser
        browser.close()
    elif sys.platform == 'win32':
        # Windows：Playwright 直接啟動 Chrome
        headless = os.getenv("HEADLESS", "false").lower() == "true"
        browser = playwright.chromium.launch(channel="chrome", headless=headless)
        yield browser
        browser.close()
    elif _is_wsl():
        # WSL：自動啟動 Windows Chrome（若尚未開啟），再透過 CDP 連線
        cdp_url = os.getenv("CDP_URL", "http://127.0.0.1:9222")
        if not _is_cdp_ready(cdp_url):
            print(f'\n[WSL] Chrome 尚未啟動，自動開啟中... ({cdp_url})')
            _start_chrome_from_wsl(cdp_url)
        # Pre-flight：關閉 stuck SW target（patch 已於 pytest_configure 套好）
        _detach_stuck_service_workers(cdp_url)
        browser = playwright.chromium.connect_over_cdp(cdp_url)
        yield browser
        # 不關閉 browser，避免把 Windows Chrome 一起關掉
    else:
        # 純 Linux（非 CI）：透過 CDP 連線（需自行確保 Chrome 已啟動）
        cdp_url = os.getenv("CDP_URL", "http://localhost:9222")
        _detach_stuck_service_workers(cdp_url)
        browser = playwright.chromium.connect_over_cdp(cdp_url)
        yield browser


# -----------------------------------------------
# pytest hooks
# -----------------------------------------------
_LOGIN_REUSE_MODE_KEY = pytest.StashKey[str]()


def pytest_configure(config):
    """
    pytest 進入點：在任何 fixture／Playwright 初始化之前，
    套用 Playwright driver patch（crBrowser.js 容忍 pre-existing SW target）。
    必須在此時 patch，因為 Node driver 一啟動就會 require crBrowser.js 並快取，
    改在 browser fixture 裡 patch 已經太晚。

    launch 模式（CI / BROWSER_MODE=local）用的是全新臨時 profile 的 chromium，
    不會有 pre-existing service worker target，patch 無用武之地 → 直接略過，
    以免 patch 失敗時印出與當次執行無關的警示訊息。

    LOGIN_REUSE（D-027）在此讀一次並驗證（非 on/off 即 UsageError）；
    必須放在 launch 模式 early return 之前，否則 BROWSER_MODE=local / CI 不會驗證。
    """
    config.stash[_LOGIN_REUSE_MODE_KEY] = login_reuse.resolve_mode(os.getenv("LOGIN_REUSE"))
    if _is_launched_browser():
        return
    _patch_playwright_crbrowser_sw_assert()


def pytest_addoption(parser):
    parser.addoption(
        "--site",
        action="store",
        default=None,
        help="指定測試站點，例如：--site=wlj",
    )


# -----------------------------------------------
# flaky-on-rerun 趨勢採集（觀測性）
# -----------------------------------------------
# CI 用 `--reruns 1` 吸收偶發 flaky，但 JUnit XML 只記最終結果，看不出「哪些 test
# 是重跑後才通過」。以下 hook 累積每個 nodeid 的重跑次數與最終結果，session 結束時
# 把「重跑過且最終通過」（＝本次 flaky）的清單寫成 sidecar JSON，檔名與 --junitxml
# 同 stem（junit/rc.xml → junit/rc-flaky.json），供 aggregate_test_results.py 聚合。
# 僅在有 --junitxml 時寫檔（本機一般跑不寫，零負擔）。
_flaky_rerun_counts: dict = {}   # nodeid -> 重跑次數
_flaky_final_outcome: dict = {}  # nodeid -> 最終 call 結果（passed / failed）


def pytest_runtest_logreport(report):
    """記錄每個 test call 階段的重跑與最終結果（pytest-rerunfailures：中間重試 outcome='rerun'）。"""
    if report.when != "call":
        return
    if report.outcome == "rerun":
        _flaky_rerun_counts[report.nodeid] = _flaky_rerun_counts.get(report.nodeid, 0) + 1
    else:
        # 最終一次嘗試（passed / failed）— 重跑後仍 failed 者屬真失敗，不算 flaky-pass
        _flaky_final_outcome[report.nodeid] = report.outcome


def pytest_sessionfinish(session, exitstatus):
    """把「重跑後才通過」的 test 寫成 sidecar JSON（僅當有 --junitxml）；
    另把本 session 圈選失敗步驟彙整成 _highlight_audit 報告（無論是否有 junitxml）。"""
    # 圈選稽核（觀測性附加物，寫不出不影響測試結果）
    try:
        from utils.screenshot_helper import write_highlight_audit
        write_highlight_audit()
    except Exception:
        pass

    xmlpath = getattr(session.config.option, "xmlpath", None)

    # D-027 登入重用 sidecar（觀測性；不含 state/token）。無 junitxml 時寫 reports/login-reuse.json。
    # 本 session 沒碰過任何站（例如離線守門測試）就不寫，避免製造空檔。
    # 必須在下面 `if not xmlpath: return` 之前。
    store = login_reuse.get_store(session.config)
    if store.sites:
        login_reuse.write_sidecar(
            store, _login_reuse_mode(session.config), login_reuse.sidecar_path_for(xmlpath)
        )

    if not xmlpath:
        return
    flaky = sorted(
        nid for nid, cnt in _flaky_rerun_counts.items()
        if _flaky_final_outcome.get(nid) == "passed"
    )
    data = {"flaky": [{"nodeid": nid, "reruns": _flaky_rerun_counts[nid]} for nid in flaky]}
    sidecar = (xmlpath[:-4] if xmlpath.endswith(".xml") else xmlpath) + "-flaky.json"
    try:
        with open(sidecar, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
    except OSError:
        pass  # sidecar 為觀測性附加物，寫不出不應影響測試結果


def pytest_terminal_summary(terminalreporter, config):
    """D-027：每站一列登入重用摘要（含舊路徑 legacy 計數與 memberLogin 請求數）。"""
    store = login_reuse.get_store(config)
    if not store.sites:
        return
    terminalreporter.section(f"login reuse (mode={_login_reuse_mode(config)})")
    for line in login_reuse.format_terminal_summary(store):
        terminalreporter.write_line(line)


# -----------------------------------------------
# 前台登入狀態重用（D-027）
# 站點不在白名單（login_reuse.LOGIN_REUSE_SITES），或 LOGIN_REUSE=off → 該站走舊路徑（body 與重用前一致）。
# 刻意一律呼叫 login_reuse.reuse_enabled()（不 from-import 白名單），讓測試可 monkeypatch。
# 安全保證範圍（精確）：state 在本專案 frame 中只以遮蔽後 repr 出現（login_reuse.RedactedState，
# 只在 new_context / add_cookies / getBalance headers 三個葉節點引數位置解開）；第三方 frame 以
# 「在 except 區塊外 raise 新例外」切斷例外鏈；sidecar / log 不記 cookie、token、response body。
# 例外訊息不含第三方原訊息，只留其型別名（事後字串比對擋不住被截斷/編碼的 token，故不嘗試去敏）。
# 除錯提示：診斷重用路徑失敗時，改用 LOGIN_REUSE=off 重跑，或在無真實憑證的環境本地檢視原始例外。
# 非目標：任何非 Exception 的 BaseException（KeyboardInterrupt、未來的 pytest-timeout 等，會跳過例外轉換）、
# 除錯器深入物件；POM frame（LoginPage 等）中的帳密 locals 為既有行為，不在本保證內。
# 注意：本檔會被 pytest assertion rewrite，不要對解開後的值寫 assert。
# -----------------------------------------------
_BALANCE_PATH = "/api/MemberWallet/getBalance"
_PASSIVE_401_PATHS = (_BALANCE_PATH, "/api/Member/onlineCount")


def _login_reuse_mode(config) -> str:
    return config.stash.get(_LOGIN_REUSE_MODE_KEY, "on")


def _reuse_on(config, site_id) -> bool:
    return login_reuse.reuse_enabled(_login_reuse_mode(config), site_id)


def _balance_verdict(site_config, state, token_cookie: str) -> str:
    """以 server getBalance 判定 state 的 token 是否有效 -> valid / invalid / inconclusive（spec §11）。

    無結論（逾時 / 連線錯誤 / 5xx / 其他）立即重試 1 次，不 sleep；仍無結論回 inconclusive。
    state 內找不到 token cookie＝不可能是登入態 -> invalid。
    """
    __tracebackhide__ = True  # 慣例性隱藏；token 保護的主體是 RedactedState + 在 except 外 raise
    failure = None
    try:
        url = api_base_url_for(site_config) + _BALANCE_PATH
        base_headers = api_headers_for(site_config)  # 缺 env 的 ValueError 在解開 token 之前拋出
        if not state.has_token(token_cookie):
            return "invalid"
        # token 只在此處、引數位置解開（不綁獨立區域變數）；之後僅經 headers 持有，於 finally 清除；裸 token（無 Bearer）
        headers = dict(base_headers, authorization=state.token(token_cookie))
        timeout = login_reuse.balance_check_timeout(site_config.site_id)
        verdict = "inconclusive"
        for _ in range(2):
            status, body = None, None
            try:
                resp = requests.get(url, headers=headers, timeout=timeout)
                status = resp.status_code
                try:
                    body = resp.json()
                except ValueError:
                    body = None
            except requests.RequestException:
                pass  # 連線錯誤/逾時＝status None → inconclusive，不放行也不重登
            except Exception as e:  # noqa: BLE001 — 只記型別名後在 except 外 raise，切斷含 token 的 frame 鏈
                failure = f"{type(e).__module__}.{type(e).__qualname__}"
                break
            verdict = login_reuse.classify_balance_response(status, body)
            if verdict != "inconclusive":
                break
    finally:
        # headers 持有 token，於此清除。resp/body 不含 token，清除僅為縱深防禦，刻意不設守門測試。
        headers = resp = body = None
    if failure:
        raise RuntimeError(f"getBalance failed: {failure}")
    return verdict


_capture_seq = itertools.count(1)  # 截圖資料夾流水號（不用 ss.counts，失敗不應污染計數）


def _require_api_env(site_config) -> None:
    """reuse 路徑的有效性檢查需要 API env；缺少時在第一次真實登入前明確 fail（只列 key 名，不印值）。"""
    prefix = f"SITE_{site_config.site_id.upper()}"
    missing = [k for k in (f"{prefix}_API_URL", f"{prefix}_API_DOMAIN") if not os.getenv(k)]
    if missing:
        pytest.fail(
            f"[login-reuse:{site_config.site_id}] 登入重用的有效性檢查需要 API 設定，.env 缺少: "
            + ", ".join(missing),
            pytrace=False,
        )


def _capture_state(browser, site_config, ss, nodeid, kind, token_cookie) -> None:
    """專用乾淨 context 真實登入 -> 立刻 storage_state() -> 關閉。

    擷取前不 dismiss 任何彈窗（避免把「已關公告」旗標帶進共用 state）。
    擷取成功且 state 內有 token cookie 才 record(kind)；任何失敗（含建 context 失敗、
    token cookie 缺漏）只記 capture_failures（達上限熔斷）並原例外往上拋，不消耗 heal 額度。
    kind 為 capture_initial / heal_expected / heal_unexpected（呼叫端已 check_heal_allowed）。
    """
    __tracebackhide__ = True  # 慣例性隱藏
    LoginPage = get_login_page_class(site_config.site_id)
    HomePage = get_home_page_class(site_config.site_id)
    context = pg = sh = None
    try:
        context, pg = _new_configured_page(browser, site_state=ss)
        sh = ScreenshotHelper(
            pg, f"login_state_{kind}_{next(_capture_seq)}", "D-027 共用登入 state 擷取（專用乾淨 context）",
            site_id=site_config.site_id, category="smoke",
        )
        attach_screenshotter(pg, sh)
        LoginPage(pg, site_config.url).goto_and_login(site_config.username, site_config.password)
        HomePage(pg).verify_logged_in()
        holder = login_reuse.RedactedState(context.storage_state())  # 當場包裝，不綁裸 dict
        if not holder.has_token(token_cookie):
            pytest.fail(
                f"[login-reuse:{site_config.site_id}] TOKEN_COOKIE '{token_cookie}' not found in captured state",
                pytrace=False,
            )
        ss.set_state(holder)
    except BaseException:
        ss.record("capture_failures", nodeid)
        if sh is not None:
            sh.full_page("capture_failed")
        raise
    else:
        ss.record(kind, nodeid)
    finally:
        try:
            if sh is not None:
                sh.generate_report()
                detach_screenshotter(pg)
        finally:
            if context is not None:
                context.close()


def _ensure_valid_state(browser, site_config, ss, nodeid, token_cookie) -> None:
    """確保 ss.state 為 server 認可的有效登入態；必要時擷取 / 自癒重登。失敗以 pytest.fail 結束。"""
    _require_api_env(site_config)
    if ss.circuit_open:
        pytest.fail(f"[login-reuse:{site_config.site_id}] 熔斷已開（{ss.circuit_reason}），不再重登", pytrace=False)
    if ss.state is None:
        _capture_state(browser, site_config, ss, nodeid, "capture_initial", token_cookie)
        return
    verdict = _balance_verdict(site_config, ss.state, token_cookie)
    if verdict == "valid":
        ss.mark_validated()
        return
    if verdict == "inconclusive":
        ss.record("inconclusive", nodeid)
        pytest.fail(
            f"[login-reuse:{site_config.site_id}] getBalance 無結論（逾時/5xx/非預期回應），"
            "不重登（D-009：不以重登掩蓋站方異常）",
            pytrace=False,
        )
    kind = ss.classify_invalid()
    if not ss.check_heal_allowed(kind, nodeid):
        pytest.fail(
            f"[login-reuse:{site_config.site_id}] 共用登入 state 失效（{kind}）且重登已達上限/熔斷"
            f"（{ss.circuit_reason}）",
            pytrace=False,
        )
    _capture_state(browser, site_config, ss, nodeid, f"heal_{kind}", token_cookie)


def _observe_kicked(context, ss, nodeid):
    """被動觀測（只記不判）：setup 期間 getBalance/onlineCount 回 401 -> kicked_after_check。
    回傳 remover，setup 結束須呼叫以免 class 級 context 之後的 401 被誤記。"""
    def _on_response(resp):
        if resp.status == 401 and urlparse(resp.url).path in _PASSIVE_401_PATHS:
            ss.record("kicked_after_check", nodeid)
    context.on("response", _on_response)
    return lambda: context.remove_listener("response", _on_response)


def _enter_shared_session(pg, site_config, ss, nodeid) -> None:
    """state 已判定有效後：goto + dismiss + 後置斷言（同舊路徑結尾的 verify_logged_in；非有效性檢查）。"""
    HomePage = get_home_page_class(site_config.site_id)
    stop_observe = _observe_kicked(pg.context, ss, nodeid)
    try:
        pg.goto(site_config.url, wait_until="domcontentloaded")
        home = HomePage(pg)
        home.dismiss_any_popups()
        home.verify_logged_in()
    finally:
        stop_observe()


# -----------------------------------------------
# Fixtures
# -----------------------------------------------
@pytest.fixture(scope="session")
def login_state_store(request):
    """D-027：session 級 per-site 登入 state 容器（config.stash 單例）。

    依賴規則（D-004 明示例外）：只能依賴 `request`，不得依賴 site_config 或任何會被各站
    conftest 覆寫的 fixture；站點值一律由 class/function 級 fixture 以當下 site_id 取 SiteState。
    """
    return login_reuse.get_store(request.config)


@pytest.fixture(scope="session")
def site_config(request):
    """讀取站點設定（整個 session 共用）"""
    site_id = request.config.getoption("--site")
    return get_site_config(site_id)


@pytest.fixture(scope="function")
def page(browser, request):
    """
    [Smoke 用] 每個測試建立獨立 context，視窗最大化；測試後關閉 context（不登出）。

    標了 `@pytest.mark.no_toast_observer` 的 test 不安裝全域 toast auto-close
    observer（供需斷言 toast/錯誤彈窗可見的 test 使用，避免 observer 秒關 race）。

    D-027：有 `site_config` 的 test 才會掛 memberLogin 計數（觀測用）；該站開啟登入重用時，
    不走共用 state 的 test（fixturenames 不含 logged_in_page）於 setup 把該站世代 +1
    （潛在的非共用登入）。站點不在白名單 / LOGIN_REUSE=off 時不 bump，其餘行為與重用前一致。
    """
    install_observer = request.node.get_closest_marker("no_toast_observer") is None
    ss = None
    if "site_config" in request.fixturenames:
        site_id = request.getfixturevalue("site_config").site_id
        ss = login_reuse.get_store(request.config).site(site_id)
        if "logged_in_page" not in request.fixturenames and _reuse_on(request.config, site_id):
            ss.bump()
    context, pg = _new_configured_page(browser, install_toast_observer=install_observer, site_state=ss)
    try:
        yield pg
    finally:
        context.close()


@pytest.fixture(scope="function")
def login_page(page: Page, site_config):
    """提供 LoginPage 實例"""
    LoginPage = get_login_page_class(site_config.site_id)
    return LoginPage(page, site_config.url)


@pytest.fixture(scope="function")
def logged_in_page(page: Page, site_config, login_state_store, request, browser):
    """
    [Smoke 用] 已登入狀態的 fixture，每個測試獨立 context。
    測試需要登入後才能執行的功能時使用這個。

    D-027：該站啟用登入重用時，不另開 context —— 以共用 state 的 cookies 注入 `page`
    （六站皆無 localStorage 登入態），server getBalance 判定有效後才 goto；否則走舊路徑真實登入。
    保留 `page` 參數：auto_screenshot 於 setup 判 fixturenames 並 attach 截圖。
    """
    ss = login_state_store.site(site_config.site_id)
    LoginPage = get_login_page_class(site_config.site_id)
    HomePage = get_home_page_class(site_config.site_id)

    if _reuse_on(request.config, site_config.site_id):
        _ensure_valid_state(browser, site_config, ss, request.node.nodeid, HomePage.TOKEN_COOKIE)
        _inject_state_cookies(page.context, ss.state)
        _enter_shared_session(page, site_config, ss, request.node.nodeid)
        return page

    ss.record("legacy_fixture_logins", request.node.nodeid)
    login = LoginPage(page, site_config.url)
    login.goto_and_login(site_config.username, site_config.password)

    home = HomePage(page)
    # 先清彈窗（RC 公告 popup 為 server async 渲染，可能在 verify 過程中跳出遮住 avatar）
    home.dismiss_any_popups()
    home.verify_logged_in()

    return page


@pytest.fixture(scope="class")
def class_logged_in_page(browser, site_config, login_state_store, request):
    """
    [功能測試用] Class-scoped 已登入 page。
    一個 class 只登入一次，class 內所有測試共用同一個 session。
    適用於需要登入但不測試登入/登出流程的功能型測試。

    搭配 go_home fixture 使用，可在每個測試前回到首頁。

    D-027：該站啟用登入重用時，以每站共用 storage_state 開 context（server getBalance 判定有效，
    失效則有上限自癒重登並留痕）；否則走舊路徑（每 class 真實登入）。
    """
    ss = login_state_store.site(site_config.site_id)
    LoginPage = get_login_page_class(site_config.site_id)
    HomePage = get_home_page_class(site_config.site_id)

    if _reuse_on(request.config, site_config.site_id):
        nodeid = request.node.nodeid
        _ensure_valid_state(browser, site_config, ss, nodeid, HomePage.TOKEN_COOKIE)
        context, pg = _new_configured_page(browser, login_state=ss.state, site_state=ss)
        try:
            _enter_shared_session(pg, site_config, ss, nodeid)
        except BaseException:
            context.close()
            raise
        try:
            yield pg
        finally:
            context.close()
        return

    ss.record("legacy_fixture_logins", request.node.nodeid)
    context, pg = _new_configured_page(browser, site_state=ss)
    try:
        login = LoginPage(pg, site_config.url)
        login.goto_and_login(site_config.username, site_config.password)

        home = HomePage(pg)
        # 先清彈窗（RC 公告 popup 為 server async 渲染，可能在 verify 過程中跳出遮住 avatar）
        home.dismiss_any_popups()
        home.verify_logged_in()
    except BaseException:
        context.close()
        raise

    try:
        yield pg
    finally:
        context.close()


@pytest.fixture(scope="function")
def go_home(class_logged_in_page, site_config):
    """
    [功能測試用] 每個測試前回到首頁並清理彈窗。
    必須搭配 class_logged_in_page 使用。

    用法：
        def test_something(self, class_logged_in_page, go_home):
            page = class_logged_in_page
            ...
    """
    from playwright.sync_api import TimeoutError as PlaywrightTimeoutError
    pg = class_logged_in_page
    pg.goto(site_config.url)
    pg.wait_for_load_state("networkidle")
    # 頁面導覽時也可能出現 loading 動畫，等它消失
    try:
        pg.locator('img[alt="Loading"]').wait_for(state="hidden", timeout=5000)
    except PlaywrightTimeoutError:
        pass
    dismiss_server_error_if_present(pg)
    yield


# -----------------------------------------------
# 自動截圖：對所有使用 page 或 class_logged_in_page 的測試生效
# POM 方法透過 get_screenshotter(page) 取得，無需在測試中手動傳遞
# -----------------------------------------------
@pytest.fixture(autouse=True)
def auto_screenshot(request):
    """
    自動為每個測試建立 ScreenshotHelper 並 attach 到對應 page。
    POM 方法會自動偵測並使用，截圖存於 screenshots/<site_id>/<timestamp>/<test_name>/。
    測試結束後自動產生 README.md 操作流程說明。
    """
    # 取得測試 docstring 作為說明文字
    description = ""
    fn = getattr(request.node, "function", None)
    if fn and fn.__doc__:
        description = fn.__doc__.strip()

    site_id = "unknown"
    if 'site_config' in request.fixturenames:
        site_id = request.getfixturevalue('site_config').site_id

    # 依測試檔案路徑判斷分類：feature/ 下為 feature，其餘為 smoke
    test_path = str(request.fspath)
    test_category = "feature" if "/feature/" in test_path else "smoke"

    attached_pages = []
    helpers = []

    # dashboard 系 fixture 皆納入：master_dashboard_page / agent_dashboard_page 放最後
    # → 同測試多 page 同時 attach 時（如信用版 autouse go_management 連帶 dashboard_page），
    #   後 generate 的 README 覆蓋先前者，保留實際操作頁的報告
    for fixture_name in (
        'page', 'class_logged_in_page', 'dashboard_page',
        'master_dashboard_page', 'agent_dashboard_page',
    ):
        if fixture_name in request.fixturenames:
            pg = request.getfixturevalue(fixture_name)
            sh = ScreenshotHelper(pg, request.node.name, description, site_id=site_id, category=test_category)
            attach_screenshotter(pg, sh)
            attached_pages.append(pg)
            helpers.append(sh)

    yield

    # 測試結束：產生 README.md，再 detach
    for sh in helpers:
        sh.generate_report()
    for pg in attached_pages:
        detach_screenshotter(pg)
