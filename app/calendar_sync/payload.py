"""一堂課 → Google 行事曆事件內容。

看得到的欄位只有：標題「學生名（堂數標籤）」、地點（場館名稱）、時間、說明
（固定一句「由 admin.badmintonlemon.com 後台同步」）。識別資訊（來源、課程 id）
只放在隱藏的 extendedProperties.private，手機上看不到。
"""
import hashlib
import json
from datetime import datetime, timedelta

from app import models
from app.models import LessonStatus
from app.timeutil import TAIWAN_TZ

DESCRIPTION = "由 admin.badmintonlemon.com 後台同步"
SOURCE_KEY = "source"
SOURCE_VALUE = "coaching-record-tool"
LESSON_ID_KEY = "lesson_id"
PRIVATE_FILTER = f"{SOURCE_KEY}={SOURCE_VALUE}"
TIME_ZONE = "Asia/Taipei"

# 放上行事曆的狀態；請假、取消不放（已經放上去的要刪掉）
DISPLAY_STATUSES = (LessonStatus.SCHEDULED, LessonStatus.COMPLETED)


def billing_label(lesson: models.Lesson) -> str:
    """跟行事曆頁（static/js/calendar.js lessonToEvent）同一套規則。"""
    if not lesson.package_id:
        return "單堂"
    if lesson.sequence_no:
        return f"第{lesson.sequence_no}/{lesson.package.total_sessions}堂"
    return "順延堂"


def lesson_start(lesson: models.Lesson) -> datetime:
    return datetime.combine(lesson.date, lesson.start_time)


def _rfc3339(value: datetime) -> str:
    return value.strftime("%Y-%m-%dT%H:%M:%S") + "+08:00"


def deterministic_event_id(lesson_id: int) -> str:
    """新事件用固定 ID（Google 規定只能用 a–v、0–9，至少 5 碼）。同一堂重複建立會
    得到 409，而不是多一筆，從機制上避免重複事件。"""
    return f"crtl{lesson_id}"


def build_event(lesson: models.Lesson) -> dict:
    start = lesson_start(lesson)
    end = start + timedelta(minutes=lesson.duration)
    return {
        "summary": f"{lesson.student.name}（{billing_label(lesson)}）",
        "location": lesson.venue.name,
        "description": DESCRIPTION,
        "start": {"dateTime": _rfc3339(start), "timeZone": TIME_ZONE},
        "end": {"dateTime": _rfc3339(end), "timeZone": TIME_ZONE},
        "status": "confirmed",
        "transparency": "opaque",
        "reminders": {"useDefault": True},
        "extendedProperties": {
            "private": {SOURCE_KEY: SOURCE_VALUE, LESSON_ID_KEY: str(lesson.id)}
        },
    }


def event_hash(body: dict) -> str:
    return hashlib.sha256(json.dumps(body, sort_keys=True, ensure_ascii=False).encode("utf-8")).hexdigest()


def _same_time(a: str | None, b: str | None) -> bool:
    if not a or not b:
        return a == b
    try:
        return datetime.fromisoformat(a.replace("Z", "+00:00")) == datetime.fromisoformat(b.replace("Z", "+00:00"))
    except ValueError:
        return a == b


def remote_matches(remote: dict, desired: dict) -> bool:
    """Google 上的事件是否跟應有內容一致（深層對帳用；只比我們管的欄位）。"""
    for key in ("summary", "location", "description"):
        if (remote.get(key) or "") != (desired.get(key) or ""):
            return False
    if remote.get("status", "confirmed") != "confirmed":
        return False
    for key in ("start", "end"):
        if not _same_time((remote.get(key) or {}).get("dateTime"), desired[key]["dateTime"]):
            return False
    private = (remote.get("extendedProperties") or {}).get("private") or {}
    return all(private.get(k) == v for k, v in desired["extendedProperties"]["private"].items())


def remote_lesson_id(event: dict) -> int | None:
    private = (event.get("extendedProperties") or {}).get("private") or {}
    if private.get(SOURCE_KEY) != SOURCE_VALUE:
        return None
    try:
        return int(private.get(LESSON_ID_KEY, ""))
    except ValueError:
        return None


def remote_start(event: dict) -> datetime | None:
    """事件開始時間換成台灣時間、不帶時區（跟資料庫存法一致）。整天事件回當天 00:00。"""
    start = event.get("start") or {}
    if start.get("dateTime"):
        dt = datetime.fromisoformat(start["dateTime"].replace("Z", "+00:00"))
        if dt.tzinfo is not None:
            dt = dt.astimezone(TAIWAN_TZ).replace(tzinfo=None)
        return dt
    if start.get("date"):
        return datetime.fromisoformat(start["date"])
    return None
