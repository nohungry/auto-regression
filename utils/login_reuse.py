"""前台登入狀態重用（D-027）的純 Python 核心邏輯。

刻意不 import playwright，可離線單測；實際接線（fixture / HTTP 呼叫）在 root conftest.py。
state（storage_state dict，含 cookie/token）只存記憶體（config.stash），
sidecar / to_json() 絕不輸出 state 內容（D-027 ②）。
"""
from __future__ import annotations

import json
import os
import time
from dataclasses import dataclass, field

import pytest

# 目標白名單：rc / lt / re / rd / qw / lu（逐站加入，每站一 commit）。
# 逐站切換：不在此白名單、或 LOGIN_REUSE=off 的站點一律走舊路徑，行為不變；
# 站點加入後即走重用路徑（見 D-027 / docs/decisions.md）。
# lg / rf 依 D-027 決策⑦ 暫維持舊路徑，各自修好 P0 後再切換。
LOGIN_REUSE_SITES: frozenset = frozenset({"lt", "rc"})

# 上限（spec §3.4）
MAX_UNEXPECTED_HEALS_PER_SITE = 2   # 第 3 次非預期失效即 fail + 熔斷
MAX_TOTAL_HEALS_PER_SITE = 10       # expected + unexpected 合計
MAX_CAPTURE_FAILURES_PER_SITE = 2   # 擷取失敗累計達此數即熔斷

# 主動檢查（getBalance）timeout 秒數（spec §11）
BALANCE_CHECK_TIMEOUT_S = 10
BALANCE_CHECK_TIMEOUT_OVERRIDES = {"qw": 20}

COUNT_KEYS = (
    "capture_initial",
    "heal_expected",
    "heal_unexpected",
    "inconclusive",
    "capture_failures",
    "legacy_fixture_logins",
    "kicked_after_check",
)

HEAL_EXPECTED = "expected"
HEAL_UNEXPECTED = "unexpected"


def balance_check_timeout(site_id: str) -> int:
    return BALANCE_CHECK_TIMEOUT_OVERRIDES.get(site_id, BALANCE_CHECK_TIMEOUT_S)


def resolve_mode(env_value) -> str:
    """LOGIN_REUSE 環境變數 -> "on" / "off"；其他值 raise pytest.UsageError。"""
    value = (env_value or "").strip().lower()
    if value in ("", "on"):
        return "on"
    if value == "off":
        return "off"
    raise pytest.UsageError(f"LOGIN_REUSE 只接受 on / off（或留空＝on），收到: {env_value!r}")


def reuse_enabled(mode: str, site_id: str, sites=None) -> bool:
    if sites is None:
        sites = LOGIN_REUSE_SITES
    return mode == "on" and site_id in sites


def classify_balance_response(status_code, body) -> str:
    """getBalance 回應 -> "valid" | "invalid" | "inconclusive"（spec §11）。

    優先序：invalid 訊號（401 / PermissionDenied）恆優先於 valid。

    status_code=None 代表逾時／連線失敗；body 非 dict（非 JSON）視為無內容。
    """
    data = body if isinstance(body, dict) else {}
    if status_code == 401 or data.get("errorCode") == "PermissionDenied":
        return "invalid"
    if status_code == 200 and data.get("status") == "Success":
        return "valid"
    return "inconclusive"


class RedactedState:
    """storage_state 的不透明 holder（D-027 ②）：repr/str 一律遮蔽，避免 --showlocals / assert 內省印出 token。

    只在三個葉節點解開（呼叫引數位置，不綁區域變數）：storage_state()（new_context）、
    cookies()（add_cookies）、token()（組 getBalance headers）。其餘一律用 has_token()（只回 bool）。
    __slots__ 無 __dict__，vars() 也看不到內容。對畸形資料（cookies 為 None 等）一律防禦，不拋例外。
    """
    __slots__ = ("_d",)

    def __init__(self, data: dict):
        self._d = data

    def __repr__(self) -> str:
        return "<redacted login state>"

    __str__ = __repr__

    def _cookies(self) -> list:
        cs = self._d.get("cookies") if isinstance(self._d, dict) else None
        return [c for c in cs if isinstance(c, dict)] if isinstance(cs, list) else []

    def has_token(self, name: str) -> bool:
        return any(c.get("name") == name and bool(c.get("value")) for c in self._cookies())

    def token(self, name: str):
        """第一個非空同名 cookie 的值（與 has_token 一致）；沒有回 None。"""
        return next((c.get("value") for c in self._cookies() if c.get("name") == name and c.get("value")), None)

    def cookies(self) -> list:
        return self._cookies()

    def storage_state(self) -> dict:
        return self._d


@dataclass
class SiteState:
    # storage_state 的 RedactedState holder；僅記憶體，永不序列化；repr=False 避免 assert 失敗/showlocals 洩漏 token。
    # 對外屬性 `state`（property）：任何賦值（含直接賦 dict）一律被包成 RedactedState。
    _state: "RedactedState | None" = field(default=None, repr=False, init=False)
    gen: int = 0                # 世代：每個潛在登入的 page setup +1
    validated_gen: int = 0      # 最後一次驗證有效時的 gen
    counts: dict = field(default_factory=lambda: {k: 0 for k in COUNT_KEYS})
    real_logins_observed: int = 0   # context 層監聽到的 memberLogin 請求數（含失敗）
    events: list = field(default_factory=list)
    circuit_open: bool = False
    circuit_reason: str | None = None

    @property
    def state(self):
        return self._state

    @state.setter
    def state(self, value) -> None:
        if value is not None and not isinstance(value, RedactedState):
            value = RedactedState(value)
        self._state = value

    def set_state(self, state) -> None:
        """設定共用 state（正式擷取路徑用此方法；直接賦值 .state 也會被 setter 包成 holder，但不更新 validated_gen）。

        state 非 None 時視為剛擷取、已驗證（validated_gen = gen）；None 不動 validated_gen。
        既有 state 經 getBalance 判定 valid 後，呼叫端必須 mark_validated()。
        呼叫端應直接傳 RedactedState（或剛取得的 dict），勿長留在區域變數。
        """
        self.state = state
        if state is not None:
            self.validated_gen = self.gen

    def _open_circuit(self, reason: str, nodeid=None) -> None:
        """開熔斷並記一筆 circuit_open 事件（只記一次；已熔斷則不重複）。"""
        if self.circuit_open:
            return
        self.circuit_open = True
        self.circuit_reason = reason
        event = {"kind": "circuit_open", "gen": self.gen, "t": round(time.time(), 3), "reason": reason}
        if nodeid:
            event["nodeid"] = nodeid
        self.events.append(event)

    def _deny(self, nodeid) -> bool:
        """check_heal_allowed 拒絕路徑：記一筆 heal_denied（不動 heal_* 計數）。"""
        event = {"kind": "heal_denied", "gen": self.gen, "t": round(time.time(), 3), "reason": self.circuit_reason}
        if nodeid:
            event["nodeid"] = nodeid
        self.events.append(event)
        return False

    def bump(self) -> int:
        self.gen += 1
        return self.gen

    def mark_validated(self) -> None:
        self.validated_gen = self.gen

    def classify_invalid(self) -> str:
        """state 失效分類：自上次驗證有效後有新潛在登入（gen > validated_gen）＝預期。"""
        return HEAL_EXPECTED if self.gen > self.validated_gen else HEAL_UNEXPECTED

    def record(self, kind: str, nodeid: str | None = None, note: str | None = None) -> None:
        """計數 +1 並留事件。kind 須為 COUNT_KEYS 之一。

        note 會原樣進 sidecar：不得含 response body / cookie / header / token。
        """
        if kind not in self.counts:
            raise KeyError(f"unknown login-reuse count kind: {kind}")
        self.counts[kind] += 1
        event = {"kind": kind, "gen": self.gen, "t": round(time.time(), 3)}
        if nodeid:
            event["nodeid"] = nodeid
        if note:
            event["note"] = note
        self.events.append(event)
        if kind == "capture_failures" and self.counts[kind] >= MAX_CAPTURE_FAILURES_PER_SITE:
            self._open_circuit("capture_failures", nodeid)

    def check_heal_allowed(self, kind: str, nodeid: str | None = None) -> bool:
        """kind 為 expected / unexpected；回傳本次重登是否允許，超限時開熔斷。

        不增加 heal_* 計數（呼叫端允許後再 record）。每次拒絕記一筆 heal_denied；若該次觸發熔斷，另記一筆 circuit_open（共兩筆）。熔斷後恆回 False。
        """
        if kind not in (HEAL_EXPECTED, HEAL_UNEXPECTED):
            raise ValueError(f"heal kind must be expected/unexpected: {kind}")
        if self.circuit_open:
            return self._deny(nodeid)
        total = self.counts["heal_expected"] + self.counts["heal_unexpected"]
        if total >= MAX_TOTAL_HEALS_PER_SITE:
            self._open_circuit("total_heals_cap", nodeid)
            return self._deny(nodeid)
        if kind == HEAL_UNEXPECTED and self.counts["heal_unexpected"] >= MAX_UNEXPECTED_HEALS_PER_SITE:
            self._open_circuit("unexpected_heals_cap", nodeid)
            return self._deny(nodeid)
        return True

    def to_json(self) -> dict:
        return {
            "gen": self.gen,
            "validated_gen": self.validated_gen,
            "counts": dict(self.counts),
            "real_logins_observed": self.real_logins_observed,
            "circuit_open": self.circuit_open,
            "circuit_reason": self.circuit_reason,
            "has_state": self.state is not None,
            "events": [dict(e) for e in self.events],
        }


class LoginStateStore:
    """site_id -> SiteState（多站隔離）。"""

    def __init__(self):
        self.sites: dict = {}

    def site(self, site_id: str) -> SiteState:
        if site_id not in self.sites:
            self.sites[site_id] = SiteState()
        return self.sites[site_id]

    def to_json(self) -> dict:
        return {sid: st.to_json() for sid, st in sorted(self.sites.items())}


_STORE_KEY = pytest.StashKey[LoginStateStore]()


def get_store(config) -> LoginStateStore:
    """config.stash 單例。"""
    if _STORE_KEY not in config.stash:
        config.stash[_STORE_KEY] = LoginStateStore()
    return config.stash[_STORE_KEY]


def sidecar_path_for(xmlpath) -> str:
    """<junit stem>-login-reuse.json（刻意不以 -flaky.json 結尾）；無 xmlpath -> reports/login-reuse.json。"""
    if not xmlpath:
        return os.path.join("reports", "login-reuse.json")
    stem = str(xmlpath)
    if stem.endswith(".xml"):
        stem = stem[:-4]
    return stem + "-login-reuse.json"


def write_sidecar(store: LoginStateStore, mode: str, path):
    """寫 sidecar；I/O 失敗只印 warning 並回 None（觀測性，不得讓 session 失敗）。"""
    data = {"mode": mode, "sites": store.to_json()}
    try:
        directory = os.path.dirname(str(path))
        if directory:
            os.makedirs(directory, exist_ok=True)
        with open(path, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
    except OSError as e:
        print(f"[login-reuse] sidecar 寫入失敗（忽略）: {e}")
        return None
    return str(path)


def format_terminal_summary(store: LoginStateStore) -> list:
    """每站一列的終端摘要。"""
    lines = []
    for sid, st in sorted(store.sites.items()):
        c = st.counts
        lines.append(
            f"{sid}: real_logins={st.real_logins_observed} "
            f"capture={c['capture_initial']} heal_expected={c['heal_expected']} "
            f"heal_unexpected={c['heal_unexpected']} inconclusive={c['inconclusive']} "
            f"capture_failures={c['capture_failures']} legacy={c['legacy_fixture_logins']} "
            f"kicked_after_check={c['kicked_after_check']}"
            f"{f' CIRCUIT_OPEN({st.circuit_reason})' if st.circuit_open else ''}"
        )
    return lines
