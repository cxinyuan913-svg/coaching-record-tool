"""測試共用設定。

最重要的規則：**絕對不能碰到教練真實在用的 coaching.db**。這裡在匯入任何
app 模組之前，先把 DATABASE_URL 指向一個獨立的暫存檔案，之後每個測試
執行前都會把這個暫存資料庫整個重建一次（清空＋重新建表＋重新灌預設價目
表），確保測試之間互不影響、也不依賴執行順序。
"""
import os
import tempfile

import pytest

_tmp_dir = tempfile.mkdtemp(prefix="coaching_test_")
os.environ["DATABASE_URL"] = f"sqlite:///{os.path.join(_tmp_dir, 'test_coaching.db')}"
os.environ["SCHEDULER_STATE_FILE"] = os.path.join(_tmp_dir, "scheduler_state.json")
# 登入密碼跟簽章金鑰也指到暫存目錄，不會讀到、蓋掉教練真實的設定
os.environ["ADMIN_PASSWORD_HASH_FILE"] = os.path.join(_tmp_dir, "admin_password_hash.txt")
os.environ["SESSION_SECRET_FILE"] = os.path.join(_tmp_dir, "session_secret.txt")
# 外部系統 token、MCP token、匯款資訊同樣指到暫存目錄，測試不碰任何真實的密鑰檔
os.environ["INTEGRATION_TOKEN_DIR"] = _tmp_dir
os.environ["MCP_API_TOKEN_FILE"] = os.path.join(_tmp_dir, "mcp_api_token.txt")
os.environ["BANK_INFO_FILE"] = os.path.join(_tmp_dir, "bank_info.txt")
# Google 行事曆同步：測試一律 off、金鑰路徑指到不存在的暫存檔，絕不連線真的行事曆
# （另外 app/calendar_sync/config.py 看到 DATABASE_URL 就拒絕建立真的連線）。
# 測試裡用 app.calendar_sync.client.FakeCalendarClient（記憶體假行事曆）。
os.environ["CALENDAR_SYNC_MODE"] = "off"
os.environ["GOOGLE_SERVICE_ACCOUNT_FILE"] = os.path.join(_tmp_dir, "google_service_account.json")
os.environ.pop("GOOGLE_CALENDAR_ID", None)
os.environ.pop("GOOGLE_CALENDAR_TEST_ID", None)

TEST_PASSWORD = "test-password-123"

from fastapi.testclient import TestClient  # noqa: E402

from app import web_auth  # noqa: E402
from app.database import Base, SessionLocal, engine  # noqa: E402
from app.main import app  # noqa: E402
from app.seed import seed_price_rules  # noqa: E402

web_auth.PASSWORD_HASH_FILE.write_text(web_auth.hash_password(TEST_PASSWORD), encoding="utf-8")


@pytest.fixture()
def anon_client():
    """乾淨的資料庫（只有預設價目表），但還沒登入。測登入機制本身用。"""
    Base.metadata.drop_all(bind=engine)
    Base.metadata.create_all(bind=engine)
    with SessionLocal() as db:
        seed_price_rules(db)
    web_auth.reset_failures()
    return TestClient(app)


@pytest.fixture()
def client(anon_client):
    """每個測試都拿到一份乾淨的資料庫、已經登入的 client，跟真實資料完全隔離。"""
    res = anon_client.post("/api/auth/login", json={"password": TEST_PASSWORD})
    assert res.status_code == 204, res.text
    return anon_client


def create_student(client: TestClient, tier: str = "new", name: str = "測試學生") -> dict:
    res = client.post("/api/students", json={"name": name, "tier": tier})
    assert res.status_code == 201, res.text
    return res.json()


def create_venue(client: TestClient, name: str = "測試場地") -> dict:
    res = client.post("/api/venues", json={"name": name})
    assert res.status_code == 201, res.text
    return res.json()


def mcp_headers() -> dict:
    """用備案 token 檔（暫存目錄裡、app 啟動時自動產生的那一份）打 /mcp。"""
    from app import mcp_auth

    return {"Authorization": f"Bearer {mcp_auth.API_TOKEN_FILE.read_text(encoding='utf-8').strip()}"}


def mcp_rpc(client: TestClient, method: str, params: dict | None = None, headers: dict | None = None) -> dict:
    body = {"jsonrpc": "2.0", "id": 1, "method": method}
    if params is not None:
        body["params"] = params
    res = client.post("/mcp", json=body, headers=headers or mcp_headers())
    assert res.status_code == 200, res.text
    return res.json()


def mcp_tool(client: TestClient, name: str, args: dict | None = None, headers: dict | None = None):
    """呼叫一個 MCP 工具，回傳 (結果, 是否為錯誤)。成功時結果是 structuredContent，錯誤時是訊息文字。"""
    reply = mcp_rpc(client, "tools/call", {"name": name, "arguments": args or {}}, headers=headers)
    assert "result" in reply, reply
    result = reply["result"]
    if result["isError"]:
        return result["content"][0]["text"], True
    return result["structuredContent"], False


def create_package(client: TestClient, student_id: int, venue_id: int, session_dates: list[str], **overrides) -> dict:
    payload = {
        "student_id": student_id,
        "name": "測試套組",
        "session_duration": 60,
        "coach_fee_per_hour": 1000,
        "venue_fee_per_hour": 0,
        "purchased_date": "2026-01-01",
        "recur_start_time": "18:00:00",
        "default_venue_id": venue_id,
        "payment_status": "unpaid",
        "session_dates": session_dates,
    }
    payload.update(overrides)
    res = client.post("/api/packages", json=payload)
    assert res.status_code == 201, res.text
    return res.json()
