"""在 SQLAlchemy session 層偵測「會影響行事曆的變動」，commit 成功後喚醒背景同步。

掛在 SessionLocal 上，所以網頁 API、MCP 工具、integration 端點、任何之後新增的
路徑，只要用 SessionLocal 寫資料庫就自動涵蓋，不用每個路由各自記得呼叫。

會影響行事曆的變動：
- Lesson 新增、刪除，或日期／時間／時長／場館／學生／套組／堂次／狀態改變
- Student 改名（標題）、Venue 改名（地點）、Package 改總堂數（「第N/M堂」）或被刪除
- 對 Lesson 的批次 query.update()／query.delete()（例如套組改時長、刪除套組）：
  這種寫法不會經過 flush 事件，要另外用 do_orm_execute 攔。

交易被 rollback（例如撞課回 409）就不觸發。這裡只設一個旗標、commit 後呼叫
notify()（只設一個 threading.Event），不打網路、不可能讓原本的儲存失敗。
"""
import logging
import threading

from sqlalchemy import event, inspect

from app import models

logger = logging.getLogger("app.calendar_sync")

_FLAG = "calendar_sync_dirty"
_LESSON_FIELDS = ("student_id", "venue_id", "package_id", "date", "start_time", "duration", "sequence_no", "status")

# 背景執行緒等待的訊號；沒有啟動背景執行緒時設了也沒關係
wake_event = threading.Event()
_registered: set[int] = set()


def notify() -> None:
    try:
        wake_event.set()
    except Exception:  # 理論上不會發生；無論如何不能影響呼叫端
        logger.exception("行事曆同步通知失敗")


def _changed(obj, fields) -> bool:
    state = inspect(obj)
    return any(state.attrs[f].history.has_changes() for f in fields)


def _dirty_is_relevant(obj) -> bool:
    if isinstance(obj, models.Lesson):
        return _changed(obj, _LESSON_FIELDS)
    if isinstance(obj, models.Package):
        return _changed(obj, ("total_sessions",))
    if isinstance(obj, (models.Student, models.Venue)):
        return _changed(obj, ("name",))
    return False


def _before_flush(session, flush_context, instances) -> None:
    try:
        if session.info.get(_FLAG):
            return
        for obj in session.new:
            if isinstance(obj, models.Lesson):
                session.info[_FLAG] = True
                return
        for obj in session.deleted:
            if isinstance(obj, (models.Lesson, models.Package, models.Student, models.Venue)):
                session.info[_FLAG] = True
                return
        for obj in session.dirty:
            if _dirty_is_relevant(obj):
                session.info[_FLAG] = True
                return
    except Exception:  # 偵測本身出錯就保守地當作有變動（多同步一次無害）
        logger.exception("行事曆變動偵測失敗")
        session.info[_FLAG] = True


def _do_orm_execute(orm_execute_state) -> None:
    try:
        if not (orm_execute_state.is_update or orm_execute_state.is_delete):
            return
        mappers = orm_execute_state.all_mappers
        if any(m.class_ is models.Lesson for m in mappers):
            orm_execute_state.session.info[_FLAG] = True
    except Exception:
        logger.exception("行事曆批次變動偵測失敗")
        orm_execute_state.session.info[_FLAG] = True


def _after_commit(session) -> None:
    if session.info.pop(_FLAG, False):
        notify()


def _after_rollback(session) -> None:
    session.info.pop(_FLAG, None)


def register(session_factory) -> None:
    """重複呼叫只註冊一次。"""
    if id(session_factory) in _registered:
        return
    event.listen(session_factory, "before_flush", _before_flush)
    event.listen(session_factory, "do_orm_execute", _do_orm_execute)
    event.listen(session_factory, "after_commit", _after_commit)
    event.listen(session_factory, "after_rollback", _after_rollback)
    _registered.add(id(session_factory))
