"""D-027 S5：以 `-p tests._guard._reuse_plugin` 載入內層 pytester session（說明見 _reuse_harness.py）。"""
import pytest

from tests._guard._reuse_harness import FakeBrowser, root

# 真正的 fixture / hook（同一個函式物件，非複製）
page = root.page
logged_in_page = root.logged_in_page
class_logged_in_page = root.class_logged_in_page
login_state_store = root.login_state_store
pytest_configure = root.pytest_configure
pytest_sessionfinish = root.pytest_sessionfinish


@pytest.fixture(scope="session")
def browser():
    return FakeBrowser()
