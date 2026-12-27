"""Google 行事曆同步的狀態與手動觸發（網頁「收入統計」頁下方的同步狀態區塊用）。

需要登入（走全站的 web_auth middleware）。回應不含任何密鑰，只有模式、行事曆、
對應表錯誤與最近的執行紀錄。
"""
from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.orm import Session

from app import models
from app.calendar_sync.config import CalendarConfigError, load_config
from app.calendar_sync.worker import get_worker
from app.database import get_db

router = APIRouter(prefix="/api/calendar-sync", tags=["calendar-sync"])


def _first_line(text: str | None) -> str:
    return (text or "").splitlines()[0] if text else ""


@router.get("/status")
def sync_status(db: Session = Depends(get_db)) -> dict:
    try:
        config = load_config()
    except CalendarConfigError as exc:
        return {"mode": "error", "config_error": str(exc), "worker_running": False, "runs": [], "errors": []}

    worker = get_worker()
    links = db.query(models.CalendarEventLink).filter(models.CalendarEventLink.calendar_id == config.calendar_id)
    error_rows = links.filter(models.CalendarEventLink.status == "error").order_by(models.CalendarEventLink.lesson_id).limit(50).all()
    errors = []
    for row in error_rows:
        lesson = db.get(models.Lesson, row.lesson_id)
        errors.append({
            "lesson_id": row.lesson_id,
            "student_name": lesson.student.name if lesson else None,
            "date": lesson.date if lesson else None,
            "start_time": lesson.start_time if lesson else None,
            "attempts": row.attempts,
            "last_error": row.last_error,
            "next_retry_at": row.next_retry_at,
        })
    runs = (
        db.query(models.CalendarSyncRun)
        .filter(models.CalendarSyncRun.calendar_id == config.calendar_id)
        .order_by(models.CalendarSyncRun.id.desc())
        .limit(10)
        .all()
    )
    last_success = (
        db.query(models.CalendarSyncRun.finished_at)
        .filter(models.CalendarSyncRun.calendar_id == config.calendar_id, models.CalendarSyncRun.ok.is_(True))
        .order_by(models.CalendarSyncRun.id.desc())
        .first()
    )
    return {
        "mode": config.mode,
        "calendar_label": "測試行事曆" if config.is_test_calendar else "羽球課表",
        "worker_running": bool(worker and worker.running),
        "paused_until": worker.paused_until if worker else None,
        "pause_reason": worker.pause_reason if worker else None,
        "links_total": links.count(),
        "links_error": len(errors),
        "errors": errors,
        "last_success_at": last_success[0] if last_success else None,
        "runs": [
            {
                "started_at": r.started_at,
                "kind": r.kind,
                "mode": r.mode,
                "deep": r.deep,
                "ok": r.ok,
                "created": r.created,
                "updated": r.updated,
                "deleted": r.deleted,
                "failed": r.failed,
                "summary": _first_line(r.message),
            }
            for r in runs
        ],
    }


@router.post("/run", status_code=202)
def run_now() -> dict:
    """排一次深層同步（忽略重試等待時間），由背景執行緒馬上執行。"""
    worker = get_worker()
    if worker is None or not worker.running:
        raise HTTPException(status_code=409, detail="行事曆同步沒有啟動（模式是 off 或設定有誤）")
    worker.request_run(deep=True, force=True)
    return {"queued": True}
