"""行事曆同步的背景執行緒。

觸發時機：
- 有課程變動 commit（hooks.notify）：等 3 秒把連續的變動合併成一次，淺層同步
- 每 10 分鐘：淺層同步（順便處理重試、補上剛進入範圍的課）
- 每天 03:30 之後第一次：深層對帳（實際讀 Google，修手動改過或刪掉的事件）
- 網頁「立即同步」：深層、忽略重試等待時間

驗證／權限錯誤（金鑰失效、行事曆取消分享、金鑰檔不見）時暫停 1 小時再試，
期間只有手動同步會執行。失敗會發 Discord 通知，每天最多一則。

跟提醒排程（app/scheduler.py）分開一條執行緒，Google 卡住時不會拖慢提醒。
"""
import logging
import threading
import time as time_module
from datetime import datetime, time, timedelta

from app import models
from app.calendar_sync import hooks
from app.calendar_sync.client import CalendarAuthError, build_client
from app.calendar_sync.config import CalendarConfigError, SyncConfig
from app.calendar_sync.engine import record_run, run_once
from app.database import SessionLocal
from app.timeutil import now_taipei

logger = logging.getLogger("app.calendar_sync")

DEBOUNCE_SECONDS = 3
PERIODIC_SECONDS = 600
FIRST_RUN_DELAY_SECONDS = 15
NIGHTLY_TIME = time(3, 30)
PAUSE_ON_AUTH_ERROR = timedelta(hours=1)
ALERT_ATTEMPTS = 3  # 同一筆連續失敗幾次才通知（偶發的網路錯誤不吵人）
ALERT_STATE_KEY = "last_calendar_sync_alert_date"


def _send_alert(message: str) -> None:
    """Discord 通知，每天最多一則（狀態檔跟提醒排程共用，見 app/scheduler.py）。"""
    from app import scheduler
    from app.notifications import send_discord_notification

    today = now_taipei().date()
    if scheduler._load_state_date(ALERT_STATE_KEY) == today:
        return
    if send_discord_notification(f"⚠️ Google 行事曆同步異常\n{message}\n（詳情見後台「收入統計」頁下方的同步狀態）"):
        scheduler._save_state_date(ALERT_STATE_KEY, today)


class SyncWorker:
    def __init__(self, config: SyncConfig, session_factory=SessionLocal, client_factory=build_client, alert=_send_alert):
        self.config = config
        self.session_factory = session_factory
        self.client_factory = client_factory
        self.alert = alert
        self._client = None
        self._lock = threading.Lock()  # 同一時間只跑一次同步
        self._manual: dict | None = None
        self._thread: threading.Thread | None = None
        self.paused_until: datetime | None = None
        self.pause_reason: str | None = None

    # ------------------------------------------------------------ 對外

    @property
    def running(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    def start(self) -> None:
        self._thread = threading.Thread(target=self._loop, daemon=True, name="calendar-sync")
        self._thread.start()

    def request_run(self, deep: bool = True, force: bool = True) -> None:
        self._manual = {"deep": deep, "force": force}
        hooks.notify()

    # ------------------------------------------------------------ 執行一次

    def _get_client(self):
        if self._client is None:
            self._client = self.client_factory(self.config)
        return self._client

    def _pause(self, reason: str) -> None:
        self.paused_until = now_taipei() + PAUSE_ON_AUTH_ERROR
        self.pause_reason = reason
        self._client = None  # 下次重新讀金鑰
        logger.error("行事曆同步暫停到 %s：%s", self.paused_until.strftime("%H:%M"), reason)
        self.alert(reason)

    def run_now(self, kind: str, deep: bool = False, force: bool = False) -> bool:
        with self._lock:
            try:
                client = self._get_client()
            except (CalendarConfigError, OSError, ValueError) as exc:
                reason = f"設定錯誤：{exc}"
                with self.session_factory() as db:
                    record_run(db, kind=kind, mode=self.config.mode, calendar_id=self.config.calendar_id,
                               deep=deep, started_at=now_taipei(), result=None, ok=False, message=reason)
                self._pause(reason)
                return False
            try:
                with self.session_factory() as db:
                    ok, _result, _message = run_once(
                        db, client, calendar_id=self.config.calendar_id, mode=self.config.mode,
                        kind=kind, deep=deep, force=force,
                    )
                    stuck = (
                        db.query(models.CalendarEventLink)
                        .filter(
                            models.CalendarEventLink.calendar_id == self.config.calendar_id,
                            models.CalendarEventLink.status == "error",
                            models.CalendarEventLink.attempts >= ALERT_ATTEMPTS,
                        )
                        .count()
                    )
            except CalendarAuthError as exc:
                self._pause(f"驗證／權限錯誤：{exc}")
                return False
            except Exception as exc:  # 背景執行緒不能掛掉
                logger.exception("行事曆同步發生未預期的錯誤")
                self.alert(f"未預期的錯誤：{type(exc).__name__}")
                return False
            self.paused_until = None
            self.pause_reason = None
            if stuck:
                self.alert(f"有 {stuck} 堂課連續 {ALERT_ATTEMPTS} 次以上寫入失敗，會自動重試")
            return ok

    def _nightly_due(self) -> bool:
        now = now_taipei()
        if now.time() < NIGHTLY_TIME:
            return False
        since = datetime.combine(now.date(), NIGHTLY_TIME)
        with self.session_factory() as db:
            done = (
                db.query(models.CalendarSyncRun.id)
                .filter(
                    models.CalendarSyncRun.kind == "nightly",
                    models.CalendarSyncRun.calendar_id == self.config.calendar_id,
                    models.CalendarSyncRun.started_at >= since,
                    models.CalendarSyncRun.ok.is_(True),  # 失敗的話下一輪再試
                )
                .first()
            )
        return done is None

    # ------------------------------------------------------------ 迴圈

    def _loop(self) -> None:
        next_periodic = time_module.monotonic() + FIRST_RUN_DELAY_SECONDS
        while True:
            try:
                woke = hooks.wake_event.wait(max(0.0, next_periodic - time_module.monotonic()))
                if woke:
                    time_module.sleep(DEBOUNCE_SECONDS)
                    hooks.wake_event.clear()
                manual, self._manual = self._manual, None
                periodic_due = time_module.monotonic() >= next_periodic
                if not manual and not periodic_due and not woke:
                    continue
                if periodic_due:
                    next_periodic = time_module.monotonic() + PERIODIC_SECONDS
                if manual is None and self.paused_until and now_taipei() < self.paused_until:
                    continue
                if manual is not None:
                    self.run_now("manual", deep=manual["deep"], force=manual["force"])
                elif self._nightly_due():
                    self.run_now("nightly", deep=True)
                else:
                    self.run_now("trigger" if woke else "periodic")
            except Exception:
                logger.exception("行事曆同步迴圈發生錯誤")
                time_module.sleep(30)


_worker: SyncWorker | None = None


def start_worker(config: SyncConfig) -> SyncWorker:
    global _worker
    _worker = SyncWorker(config)
    _worker.start()
    return _worker


def get_worker() -> SyncWorker | None:
    return _worker
