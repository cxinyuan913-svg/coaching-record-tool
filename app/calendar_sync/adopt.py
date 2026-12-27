"""接手 Grok Bot 先前同步到「羽球課表」的事件。

Grok 建的事件說明欄裡有一行 `sync-key: badmintonlemon|YYYY-MM-DD|HH:MM|學生名`。
用（日期、開始時間、學生名）對應到今天以後應該顯示的課程：

- 對到一堂：保留原事件（不刪掉重建，手機上不會閃、提醒不會重設），把內容改成
  後台的格式——說明換成「由 admin.badmintonlemon.com 後台同步」一句，識別資訊
  寫進隱藏的 extendedProperties——並記進對應表。
- 同一堂對到第二筆以上：多的刪掉。
- 有 sync-key 但對不到課程（請假／取消／舊資料／改名）：刪掉。
- 同一組條件對到兩堂以上課程（理論上不會，教練同時段只能一堂）：不動，列在報告。
- 沒有 sync-key、也沒有後台標記的（教練自己加的）：永遠不碰。
- 過去的事件：不動。

接手後再跑一次一般同步，把還沒有事件的課補上。
"""
import re
from dataclasses import dataclass, field
from datetime import datetime, time

from sqlalchemy.orm import Session

from app import models
from app.calendar_sync.client import CalendarApiError, CalendarAuthError
from app.calendar_sync.payload import (
    DISPLAY_STATUSES,
    build_event,
    event_hash,
    lesson_start,
    remote_lesson_id,
    remote_start,
)
from app.timeutil import TAIWAN_TZ, now_taipei

SYNC_KEY_RE = re.compile(r"sync-key:\s*badmintonlemon\|(\d{4}-\d{2}-\d{2})\|(\d{1,2}):(\d{2})\|([^\r\n]+)")


def parse_sync_key(description: str | None) -> tuple[str, str, str] | None:
    """回傳 (YYYY-MM-DD, HH:MM, 學生名)；沒有 sync-key 回 None。"""
    match = SYNC_KEY_RE.search(description or "")
    if not match:
        return None
    day, hour, minute, name = match.groups()
    return day, f"{int(hour):02d}:{minute}", name.strip()


@dataclass
class AdoptReport:
    adopted: int = 0
    duplicates_deleted: int = 0
    unmatched_deleted: int = 0
    ambiguous: int = 0
    manual_untouched: int = 0
    already_managed: int = 0
    past_untouched: int = 0
    failed: int = 0
    lines: list[str] = field(default_factory=list)

    def summary(self) -> str:
        return (
            f"接手 {self.adopted}、刪除重複 {self.duplicates_deleted}、刪除對不到課程 {self.unmatched_deleted}、"
            f"無法判斷（未動）{self.ambiguous}、手動事件（未動）{self.manual_untouched}、"
            f"已由後台管理 {self.already_managed}、過去事件（未動）{self.past_untouched}、失敗 {self.failed}"
        )


def adopt_existing(db: Session, client, calendar_id: str, dry_run: bool = True, now: datetime | None = None) -> AdoptReport:
    now = now or now_taipei()
    today_start = datetime.combine(now.date(), time.min)
    report = AdoptReport()
    prefix = "（試跑）" if dry_run else ""

    index: dict[tuple[str, str, str], list[models.Lesson]] = {}
    lessons = (
        db.query(models.Lesson)
        .filter(models.Lesson.date >= today_start.date(), models.Lesson.status.in_(DISPLAY_STATUSES))
        .all()
    )
    for lesson in lessons:
        key = (lesson.date.isoformat(), f"{lesson.start_time:%H:%M}", lesson.student.name.strip())
        index.setdefault(key, []).append(lesson)

    links = {
        row.lesson_id: row
        for row in db.query(models.CalendarEventLink).filter(models.CalendarEventLink.calendar_id == calendar_id)
    }
    claimed: set[int] = set()

    events = list(client.list_events(today_start.replace(tzinfo=TAIWAN_TZ)))
    events.sort(key=lambda e: (remote_start(e) or datetime.max, e.get("id", "")))

    def delete(event: dict, why: str, counter: str) -> None:
        report.lines.append(f"{prefix}刪除 {why}：{event.get('summary', '')}（{event.get('id')}）")
        if not dry_run:
            try:
                client.delete_event(event["id"])
            except CalendarAuthError:
                raise
            except CalendarApiError as exc:
                if exc.status not in (404, 410):
                    report.failed += 1
                    report.lines.append(f"  失敗：{exc}")
                    return
        setattr(report, counter, getattr(report, counter) + 1)

    for event in events:
        if remote_lesson_id(event) is not None:
            report.already_managed += 1
            continue
        key = parse_sync_key(event.get("description"))
        if key is None:
            report.manual_untouched += 1
            continue
        start = remote_start(event)
        if start is None or start < today_start:
            report.past_untouched += 1
            continue
        matches = index.get(key, [])
        if len(matches) > 1:
            report.ambiguous += 1
            report.lines.append(f"無法判斷（對到 {len(matches)} 堂，未動）：{event.get('summary', '')}（{event.get('id')}）")
            continue
        if not matches:
            delete(event, "對不到課程的舊事件", "unmatched_deleted")
            continue
        lesson = matches[0]
        link = links.get(lesson.id)
        if lesson.id in claimed or (link is not None and link.google_event_id and link.google_event_id != event["id"]):
            delete(event, f"重複事件（課程 {lesson.id}）", "duplicates_deleted")
            continue
        body = build_event(lesson)
        report.lines.append(f"{prefix}接手 課程 {lesson.id}：{body['summary']} {lesson.date} {lesson.start_time:%H:%M}（{event['id']}）")
        claimed.add(lesson.id)
        if dry_run:
            report.adopted += 1
            continue
        try:
            client.patch_event(event["id"], body)
        except CalendarAuthError:
            raise
        except CalendarApiError as exc:
            report.failed += 1
            report.lines.append(f"  失敗：{exc}")
            claimed.discard(lesson.id)
            continue
        if link is None:
            link = models.CalendarEventLink(calendar_id=calendar_id, lesson_id=lesson.id)
            db.add(link)
            links[lesson.id] = link
        link.google_event_id = event["id"]
        link.synced_hash = event_hash(body)
        link.event_start = lesson_start(lesson)
        link.status, link.attempts, link.last_error, link.next_retry_at = "ok", 0, None, None
        link.last_attempt_at = now
        link.updated_at = now_taipei()
        db.commit()
        report.adopted += 1
    return report
