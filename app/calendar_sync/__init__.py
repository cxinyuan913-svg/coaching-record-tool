"""後台 → Google 行事曆「羽球課表」單向同步（見 GOOGLE_CALENDAR.md）。

- config：模式（off／dry_run／live）、只准寫入的行事曆白名單、測試環境防護
- client：Google API 用戶端（服務帳戶）與記憶體假行事曆
- payload：一堂課 → 事件內容
- hooks：在 SQLAlchemy session 層偵測變動、commit 後喚醒同步
- engine：狀態比對引擎（淺層／深層對帳）
- worker：背景執行緒
- adopt：接手 Grok Bot 先前同步的事件
"""
import logging

from app.calendar_sync.config import CalendarConfigError, is_test_environment, load_config
from app.calendar_sync.hooks import notify, register

logger = logging.getLogger("app.calendar_sync")

__all__ = ["notify", "register", "start_if_enabled"]


def start_if_enabled():
    """正式環境且模式不是 off 才啟動背景執行緒；設定有誤只記錄、不讓伺服器起不來。"""
    if is_test_environment():
        return None
    try:
        config = load_config()
    except CalendarConfigError as exc:
        logger.error("行事曆同步設定錯誤，未啟動：%s", exc)
        return None
    if not config.enabled:
        return None
    from app.calendar_sync.worker import start_worker

    logger.info("行事曆同步已啟動（模式 %s，%s行事曆）", config.mode, "測試" if config.is_test_calendar else "正式")
    return start_worker(config)
