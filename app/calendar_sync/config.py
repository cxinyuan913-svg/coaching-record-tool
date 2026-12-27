"""行事曆同步的設定與安全防護。

三個模式（環境變數 CALENDAR_SYNC_MODE）：
- off（預設）：完全不同步，不啟動背景執行緒、不讀金鑰。沒設定就是 off。
- dry_run：會讀 Google（深層對帳、接手報告），但不寫入，只把「打算做什麼」記下來。
- live：真的寫入。

只准寫入兩本行事曆：寫死在程式裡的正式「羽球課表」，以及用環境變數
GOOGLE_CALENDAR_TEST_ID 另外指定的測試行事曆。要同步到哪一本由
GOOGLE_CALENDAR_ID 決定（沒設就是正式那本），不在白名單裡、是 primary、
不是 @group.calendar.google.com 結尾的一律拒絕。服務帳戶本身也只被分享了
這一本（見 GOOGLE_CALENDAR.md），程式這道檢查是第二層保險。

測試環境（有設 DATABASE_URL）不管模式設什麼都不建立真的 Google 連線。
"""
import os
from dataclasses import dataclass
from pathlib import Path

# 正式的「羽球課表」（教練 Google 帳號底下的專用行事曆）
PRODUCTION_CALENDAR_ID = (
    "5bd657b96eb3aa32c4f9dff7549aeff35e22c3e776ed31f4554ea43bab43f5cf@group.calendar.google.com"
)

MODES = ("off", "dry_run", "live")

# 金鑰只放在 VPS 上（docker-compose.cloud.yml 把 ./google 唯讀掛進 /app/google），本機不放
_DEFAULT_KEY_FILE = Path(__file__).resolve().parent.parent.parent / "google" / "service_account.json"


class CalendarConfigError(Exception):
    """設定不允許同步（模式、行事曆 ID、金鑰檔、測試環境）。訊息不含任何密鑰內容。"""


@dataclass(frozen=True)
class SyncConfig:
    mode: str
    calendar_id: str
    key_file: Path
    is_test_calendar: bool

    @property
    def enabled(self) -> bool:
        return self.mode != "off"

    @property
    def dry_run(self) -> bool:
        return self.mode == "dry_run"


def is_test_environment() -> bool:
    """測試會把 DATABASE_URL 指到暫存資料庫（見 tests/conftest.py）；正式環境不設這個變數。"""
    return "DATABASE_URL" in os.environ


def allowed_calendar_ids() -> set[str]:
    allowed = {PRODUCTION_CALENDAR_ID}
    test_id = os.environ.get("GOOGLE_CALENDAR_TEST_ID", "").strip()
    if test_id:
        allowed.add(test_id)
    return allowed


def validate_calendar_id(calendar_id: str) -> str:
    """不合格就丟 CalendarConfigError；合格原樣回傳。寫入前一定要經過這裡。"""
    cid = (calendar_id or "").strip()
    if not cid or cid.lower() == "primary":
        raise CalendarConfigError("不允許寫入主要行事曆（primary）")
    # 個人帳號的 email（xxx@gmail.com）就是主要行事曆的 ID，一樣擋掉
    if not cid.endswith("@group.calendar.google.com"):
        raise CalendarConfigError("只允許寫入「@group.calendar.google.com」結尾的專用行事曆")
    if cid not in allowed_calendar_ids():
        raise CalendarConfigError("這本行事曆不在允許清單裡（只能是「羽球課表」或設定的測試行事曆）")
    return cid


def load_config() -> SyncConfig:
    """讀環境變數。模式不認得就當 off；行事曆 ID 不合格丟 CalendarConfigError。"""
    mode = os.environ.get("CALENDAR_SYNC_MODE", "off").strip().lower() or "off"
    if mode not in MODES:
        mode = "off"
    calendar_id = os.environ.get("GOOGLE_CALENDAR_ID", "").strip() or PRODUCTION_CALENDAR_ID
    key_file = Path(os.environ.get("GOOGLE_SERVICE_ACCOUNT_FILE", str(_DEFAULT_KEY_FILE)))
    if mode != "off":
        validate_calendar_id(calendar_id)
    return SyncConfig(
        mode=mode,
        calendar_id=calendar_id,
        key_file=key_file,
        is_test_calendar=calendar_id != PRODUCTION_CALENDAR_ID,
    )


def ensure_real_client_allowed(config: SyncConfig) -> None:
    """建立真的 Google 連線之前的最後檢查。"""
    if is_test_environment():
        raise CalendarConfigError("測試環境不允許連線 Google 行事曆")
    if not config.enabled:
        raise CalendarConfigError("行事曆同步模式是 off")
    validate_calendar_id(config.calendar_id)
    if not config.key_file.is_file():
        raise CalendarConfigError(f"找不到服務帳戶金鑰檔（{config.key_file.name}）")
