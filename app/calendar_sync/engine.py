"""行事曆同步引擎：依資料庫算出「應有的事件」，跟對應表／Google 比對，只補差異。

不記錄「哪個操作改了什麼」，每次都整個重算（狀態比對）：觸發只是說「有東西
變了」，任何路徑漏接都會在下一次對帳補回來。

範圍與規則：
- 今天（含）以後、狀態為排定或已完成的課，全部放上行事曆，沒有週數上限。
- 請假、取消、已刪除的課，事件要刪掉。
- 過去的事件不動：只處理「事件目前在今天以後」或「課程在今天以後」的。課從
  未來被改到過去日期時，照樣把那個（原本在未來的）事件更新過去。
- 淺層（每次觸發、每 10 分鐘）：只跟對應表裡記的內容雜湊比，不讀 Google。
- 深層（每晚、手動）：實際列出 Google 上帶有我們標記的事件，手動被改過、被刪掉
  的修回來，對應表沒有的孤兒或重複事件刪掉。沒有我們標記的事件一律不碰。

dry_run 時只讀不寫：不呼叫任何寫入 API，也不改對應表，只把打算做的事列出來。
每筆寫入完成就 commit，不在打 Google 的時候一直握著 SQLite 的寫入鎖。
"""
import logging
from dataclasses import dataclass, field
from datetime import datetime, time, timedelta

from sqlalchemy.orm import Session

from app import models
from app.calendar_sync.client import CalendarApiError, CalendarAuthError
from app.calendar_sync.payload import (
    DISPLAY_STATUSES,
    PRIVATE_FILTER,
    build_event,
    deterministic_event_id,
    event_hash,
    lesson_start,
    remote_lesson_id,
    remote_matches,
    remote_start,
)
from app.timeutil import TAIWAN_TZ, now_taipei

logger = logging.getLogger("app.calendar_sync")

# 失敗後的重試間隔（第 1、2、3、4 次以後）
BACKOFF = (timedelta(seconds=30), timedelta(minutes=2), timedelta(minutes=10), timedelta(hours=1))
KEEP_RUNS = 300
MAX_PLANNED_LINES = 200


def backoff_for(attempts: int) -> timedelta:
    return BACKOFF[min(max(attempts, 1), len(BACKOFF)) - 1]


@dataclass
class SyncResult:
    created: int = 0
    updated: int = 0
    deleted: int = 0
    failed: int = 0
    waiting_retry: int = 0
    planned: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)

    def plan(self, line: str) -> None:
        if len(self.planned) < MAX_PLANNED_LINES:
            self.planned.append(line)

    def summary(self) -> str:
        parts = [f"新增 {self.created}", f"更新 {self.updated}", f"刪除 {self.deleted}", f"失敗 {self.failed}"]
        if self.waiting_retry:
            parts.append(f"等待重試 {self.waiting_retry}")
        return "，".join(parts)


@dataclass
class _Link:
    """對應表一筆的記憶體副本；dry_run 時只改這裡、不寫回資料庫。"""

    lesson_id: int
    row_id: int | None = None
    google_event_id: str | None = None
    synced_hash: str | None = None
    event_start: datetime | None = None
    status: str = "ok"
    attempts: int = 0
    last_error: str | None = None
    next_retry_at: datetime | None = None


def _describe(lesson: models.Lesson) -> str:
    return f"課程 {lesson.id} {lesson.date.isoformat()} {lesson.start_time:%H:%M} {lesson.student.name}"


class SyncEngine:
    def __init__(self, db: Session, client, calendar_id: str, dry_run: bool = False, now: datetime | None = None):
        self.db = db
        self.client = client
        self.calendar_id = calendar_id
        self.dry_run = dry_run
        self.now = now or now_taipei()
        self.today_start = datetime.combine(self.now.date(), time.min)
        self.result = SyncResult()
        self._lesson_cache: dict[int, models.Lesson | None] = {}

    # ------------------------------------------------------------ 資料讀取

    def _load_links(self) -> dict[int, _Link]:
        rows = (
            self.db.query(models.CalendarEventLink)
            .filter(models.CalendarEventLink.calendar_id == self.calendar_id)
            .all()
        )
        return {
            r.lesson_id: _Link(
                lesson_id=r.lesson_id,
                row_id=r.id,
                google_event_id=r.google_event_id,
                synced_hash=r.synced_hash,
                event_start=r.event_start,
                status=r.status,
                attempts=r.attempts,
                last_error=r.last_error,
                next_retry_at=r.next_retry_at,
            )
            for r in rows
        }

    def _target(self, lesson_id: int) -> models.Lesson | None:
        """這堂課現在應不應該在行事曆上；應該的話回傳課程。"""
        if lesson_id not in self._lesson_cache:
            lesson = self.db.get(models.Lesson, lesson_id)
            self._lesson_cache[lesson_id] = lesson if lesson is not None and lesson.status in DISPLAY_STATUSES else None
        return self._lesson_cache[lesson_id]

    def _future_lesson_ids(self) -> set[int]:
        rows = (
            self.db.query(models.Lesson.id)
            .filter(models.Lesson.date >= self.today_start.date(), models.Lesson.status.in_(DISPLAY_STATUSES))
            .all()
        )
        return {lid for (lid,) in rows}

    # ------------------------------------------------------------ 對應表寫回

    def _persist(self, link: _Link) -> None:
        if self.dry_run:
            return
        row = self.db.get(models.CalendarEventLink, link.row_id) if link.row_id else None
        if row is None:
            row = models.CalendarEventLink(calendar_id=self.calendar_id, lesson_id=link.lesson_id)
            self.db.add(row)
        row.google_event_id = link.google_event_id
        row.synced_hash = link.synced_hash
        row.event_start = link.event_start
        row.status = link.status
        row.attempts = link.attempts
        row.last_error = link.last_error
        row.last_attempt_at = self.now
        row.next_retry_at = link.next_retry_at
        row.updated_at = now_taipei()
        self.db.commit()
        link.row_id = row.id

    def _remove(self, link: _Link) -> None:
        if self.dry_run or link.row_id is None:
            return
        row = self.db.get(models.CalendarEventLink, link.row_id)
        if row is not None:
            self.db.delete(row)
            self.db.commit()

    def _mark_error(self, link: _Link, exc: CalendarApiError, what: str) -> None:
        link.status = "error"
        link.attempts += 1
        link.last_error = f"{what}失敗：{exc}"[:1000]
        link.next_retry_at = self.now + backoff_for(link.attempts)
        self.result.failed += 1
        self.result.errors.append(f"課程 {link.lesson_id} {link.last_error}")
        logger.warning("行事曆同步 課程 %s %s", link.lesson_id, link.last_error)
        self._persist(link)

    # ------------------------------------------------------------ Google 寫入

    def _insert_or_revive(self, body: dict, lesson_id: int) -> tuple[str, bool]:
        """用固定 ID 建立；ID 已存在（重複建立、或之前刪掉留下的墓碑）就改成 patch。
        回傳 (事件 ID, 是否為新建)。"""
        event_id = deterministic_event_id(lesson_id)
        try:
            self.client.insert_event({**body, "id": event_id})
            return event_id, True
        except CalendarAuthError:
            raise
        except CalendarApiError as exc:
            if exc.status != 409:
                raise
        self.client.patch_event(event_id, body)
        return event_id, False

    def _upsert(self, link: _Link | None, lesson: models.Lesson, body: dict, digest: str) -> _Link:
        link = link or _Link(lesson_id=lesson.id)
        verb = "更新" if link.google_event_id else "新增"
        self.result.plan(f"{verb} {_describe(lesson)}")
        if self.dry_run:
            self.result.updated += verb == "更新"
            self.result.created += verb == "新增"
            return link
        try:
            created = False
            if link.google_event_id:
                try:
                    self.client.patch_event(link.google_event_id, body)
                    event_id = link.google_event_id
                except CalendarAuthError:
                    raise
                except CalendarApiError as exc:
                    if exc.status not in (404, 410):
                        raise
                    event_id, created = self._insert_or_revive(body, lesson.id)
            else:
                event_id, created = self._insert_or_revive(body, lesson.id)
        except CalendarAuthError:
            raise
        except CalendarApiError as exc:
            self._mark_error(link, exc, verb)
            return link
        link.google_event_id = event_id
        link.synced_hash = digest
        link.event_start = lesson_start(lesson)
        link.status, link.attempts, link.last_error, link.next_retry_at = "ok", 0, None, None
        if created:
            self.result.created += 1
        else:
            self.result.updated += 1
        self._persist(link)
        return link

    def _delete_link(self, link: _Link) -> None:
        if not link.google_event_id:
            self._remove(link)
            return
        self.result.plan(f"刪除 課程 {link.lesson_id} 的事件")
        if self.dry_run:
            self.result.deleted += 1
            return
        try:
            self._delete_event(link.google_event_id)
        except CalendarAuthError:
            raise
        except CalendarApiError as exc:
            self._mark_error(link, exc, "刪除")
            return
        self.result.deleted += 1
        self._remove(link)

    def _delete_event(self, event_id: str) -> None:
        """已經不存在（404）或已經刪過（410）都當作成功。"""
        try:
            self.client.delete_event(event_id)
        except CalendarAuthError:
            raise
        except CalendarApiError as exc:
            if exc.status not in (404, 410):
                raise

    def _delete_stray(self, event: dict, reason: str) -> None:
        self.result.plan(f"刪除 {reason}（事件 {event.get('id')} {event.get('summary', '')}）")
        if self.dry_run:
            self.result.deleted += 1
            return
        try:
            self._delete_event(event["id"])
            self.result.deleted += 1
        except CalendarAuthError:
            raise
        except CalendarApiError as exc:
            self.result.failed += 1
            self.result.errors.append(f"刪除事件 {event.get('id')} 失敗：{exc}")

    # ------------------------------------------------------------ 主流程

    def _deep_scan(self, links: dict[int, _Link], considered: set[int], forced: set[int]) -> None:
        time_min = self.today_start.replace(tzinfo=TAIWAN_TZ)
        seen: set[int] = set()
        for event in list(self.client.list_events(time_min, private_property=PRIVATE_FILTER)):
            lesson_id = remote_lesson_id(event)
            start = remote_start(event)
            if lesson_id is None or start is None or start < self.today_start:
                continue  # 不是我們的、或是過去的事件：不動
            link = links.get(lesson_id)
            target = self._target(lesson_id)
            if link is not None and link.google_event_id == event["id"]:
                seen.add(lesson_id)
                considered.add(lesson_id)
                if target is not None and not remote_matches(event, build_event(target)):
                    forced.add(lesson_id)  # 有人在 Google 上手動改過，改回來
                continue
            if target is None:
                self._delete_stray(event, f"孤兒事件（課程 {lesson_id} 不該在行事曆上）")
            elif link is not None and link.google_event_id:
                self._delete_stray(event, f"重複事件（課程 {lesson_id}）")
            else:
                # 對應表沒記到（例如資料庫從備份還原），把這筆接回來
                link = link or _Link(lesson_id=lesson_id)
                link.google_event_id = event["id"]
                link.synced_hash = None
                link.event_start = start
                links[lesson_id] = link
                seen.add(lesson_id)
                considered.add(lesson_id)
                forced.add(lesson_id)
        for lesson_id in considered:
            link = links.get(lesson_id)
            if link and link.google_event_id and lesson_id not in seen and self._target(lesson_id) is not None:
                forced.add(lesson_id)  # 事件在 Google 上不見了（被手動刪掉），補回來

    def run(self, deep: bool = False, force: bool = False) -> SyncResult:
        links = self._load_links()
        considered = self._future_lesson_ids()
        for lesson_id, link in links.items():
            if link.event_start is None or link.event_start >= self.today_start:
                considered.add(lesson_id)
        forced: set[int] = set()
        if deep:
            self._deep_scan(links, considered, forced)

        for lesson_id in sorted(considered):
            link = links.get(lesson_id)
            lesson = self._target(lesson_id)
            if lesson is None:
                if link is not None:
                    if link.status == "error" and link.next_retry_at and link.next_retry_at > self.now and not force:
                        self.result.waiting_retry += 1
                        continue
                    self._delete_link(link)
                continue
            body = build_event(lesson)
            digest = event_hash(body)
            if link is not None and lesson_id not in forced:
                if link.status == "ok" and link.synced_hash == digest and link.google_event_id:
                    continue
                if link.status == "error" and link.next_retry_at and link.next_retry_at > self.now and not force:
                    self.result.waiting_retry += 1
                    continue
            self._upsert(link, lesson, body, digest)
        return self.result


def record_run(
    db: Session,
    *,
    kind: str,
    mode: str,
    calendar_id: str,
    deep: bool,
    started_at: datetime,
    result: SyncResult | None,
    ok: bool,
    message: str,
) -> models.CalendarSyncRun:
    """寫一筆執行紀錄，並把太舊的紀錄清掉。"""
    run = models.CalendarSyncRun(
        started_at=started_at,
        finished_at=now_taipei(),
        kind=kind,
        mode=mode,
        deep=deep,
        calendar_id=calendar_id,
        ok=ok,
        created=result.created if result else 0,
        updated=result.updated if result else 0,
        deleted=result.deleted if result else 0,
        failed=result.failed if result else 0,
        message=message[:20000],
    )
    db.add(run)
    db.commit()
    old_ids = [
        rid
        for (rid,) in db.query(models.CalendarSyncRun.id)
        .order_by(models.CalendarSyncRun.id.desc())
        .offset(KEEP_RUNS)
        .all()
    ]
    if old_ids:
        db.query(models.CalendarSyncRun).filter(models.CalendarSyncRun.id.in_(old_ids)).delete(
            synchronize_session=False
        )
        db.commit()
    return run


def run_once(
    db: Session, client, *, calendar_id: str, mode: str, kind: str, deep: bool = False, force: bool = False
) -> tuple[bool, SyncResult | None, str]:
    """跑一次同步並留紀錄。驗證錯誤會往外丟（讓背景執行緒暫停並通知），其他錯誤吞掉記錄。"""
    started = now_taipei()
    engine = SyncEngine(db, client, calendar_id, dry_run=(mode == "dry_run"), now=started)
    try:
        result = engine.run(deep=deep, force=force)
    except CalendarAuthError as exc:
        db.rollback()
        message = f"驗證／權限錯誤：{exc}"
        record_run(db, kind=kind, mode=mode, calendar_id=calendar_id, deep=deep, started_at=started,
                   result=engine.result, ok=False, message=message)
        raise
    except CalendarApiError as exc:
        db.rollback()
        message = f"同步中斷：{exc}"
        logger.warning("行事曆同步 %s", message)
        record_run(db, kind=kind, mode=mode, calendar_id=calendar_id, deep=deep, started_at=started,
                   result=engine.result, ok=False, message=message)
        return False, engine.result, message
    lines = [result.summary()]
    if mode == "dry_run" and result.planned:
        lines.append("（試跑，沒有實際寫入）打算：")
        lines.extend(result.planned)
    if result.errors:
        lines.append("錯誤：")
        lines.extend(result.errors[:50])
    message = "\n".join(lines)
    ok = result.failed == 0
    if result.created or result.updated or result.deleted or result.failed:
        logger.info("行事曆同步（%s%s）%s", kind, "，試跑" if mode == "dry_run" else "", result.summary())
    record_run(db, kind=kind, mode=mode, calendar_id=calendar_id, deep=deep, started_at=started,
               result=result, ok=ok, message=message)
    return ok, result, message
