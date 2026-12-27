"""行事曆同步：事件內容、設定防護、比對引擎（一律用記憶體假行事曆，不連線 Google）。"""
from datetime import datetime, time, timedelta

import pytest

from app import models
from app.calendar_sync import config as sync_config
from app.calendar_sync.client import CalendarApiError, CalendarAuthError, FakeCalendarClient
from app.calendar_sync.config import PRODUCTION_CALENDAR_ID, CalendarConfigError
from app.calendar_sync.engine import SyncEngine, run_once
from app.calendar_sync.payload import DESCRIPTION, build_event, deterministic_event_id
from app.database import SessionLocal
from app.timeutil import now_taipei, today_taipei
from tests.conftest import create_package, create_student, create_venue

CAL = "fake-calendar@group.calendar.google.com"


def day(offset: int) -> str:
    return (today_taipei() + timedelta(days=offset)).isoformat()


def add_lesson(client, student_id, venue_id, date, start="18:00:00", duration=60, package_id=None) -> dict:
    payload = {"student_id": student_id, "venue_id": venue_id, "date": date, "start_time": start, "duration": duration}
    if package_id is not None:
        payload["package_id"] = package_id
    res = client.post("/api/lessons", json=payload)
    assert res.status_code == 201, res.text
    return res.json()


def sync(fake, deep=False, force=False, dry_run=False, now=None):
    with SessionLocal() as db:
        return SyncEngine(db, fake, CAL, dry_run=dry_run, now=now).run(deep=deep, force=force)


def links():
    with SessionLocal() as db:
        return {r.lesson_id: r for r in db.query(models.CalendarEventLink).all()}


@pytest.fixture()
def setup(client):
    student = create_student(client, name="王小明")
    venue = create_venue(client, name="竹北體育館")
    return client, student, venue


# ---------------------------------------------------------------- 事件內容


def test_event_payload_titles_and_hidden_ids(setup):
    client, student, venue = setup
    single = add_lesson(client, student["id"], venue["id"], day(3), "23:30:00", 60)
    package = create_package(client, student["id"], venue["id"], [day(5), day(12)])
    with SessionLocal() as db:
        lesson = db.get(models.Lesson, single["id"])
        body = build_event(lesson)
        assert body["summary"] == "王小明（單堂）"
        assert body["location"] == "竹北體育館"
        assert body["description"] == DESCRIPTION  # 看得到的說明只有一句，沒有任何 ID
        assert "sync-key" not in body["description"] and str(lesson.id) not in body["description"]
        assert body["start"]["dateTime"] == f"{day(3)}T23:30:00+08:00"
        assert body["end"]["dateTime"] == f"{day(4)}T00:30:00+08:00"  # 跨午夜
        assert body["extendedProperties"]["private"] == {"source": "coaching-record-tool", "lesson_id": str(lesson.id)}
        assert "attendees" not in body
        pkg_lessons = db.query(models.Lesson).filter(models.Lesson.package_id == package["id"]).order_by(models.Lesson.date).all()
        assert build_event(pkg_lessons[1])["summary"] == "王小明（第2/2堂）"

    # 請假順延後的補課是「順延堂」
    first = pkg_lessons[0].id
    res = client.post(f"/api/lessons/{first}/leave", json={})
    assert res.status_code == 200, res.text
    with SessionLocal() as db:
        makeup = db.get(models.Lesson, res.json()["makeup_lesson"]["id"])
        assert build_event(makeup)["summary"] == "王小明（順延堂）"


def test_deterministic_event_id_is_valid_base32hex():
    event_id = deterministic_event_id(7)
    assert len(event_id) >= 5
    assert all(c in "abcdefghijklmnopqrstuv0123456789" for c in event_id)


# ---------------------------------------------------------------- 設定防護


@pytest.mark.parametrize("bad", ["primary", "PRIMARY", "", "coach@gmail.com", "other@group.calendar.google.com"])
def test_validate_calendar_id_rejects_everything_else(bad):
    with pytest.raises(CalendarConfigError):
        sync_config.validate_calendar_id(bad)


def test_validate_calendar_id_allows_production_and_configured_test(monkeypatch):
    assert sync_config.validate_calendar_id(PRODUCTION_CALENDAR_ID) == PRODUCTION_CALENDAR_ID
    test_id = "testcal@group.calendar.google.com"
    with pytest.raises(CalendarConfigError):
        sync_config.validate_calendar_id(test_id)
    monkeypatch.setenv("GOOGLE_CALENDAR_TEST_ID", test_id)
    assert sync_config.validate_calendar_id(test_id) == test_id


def test_default_mode_is_off_and_bad_mode_is_off(monkeypatch):
    monkeypatch.delenv("CALENDAR_SYNC_MODE", raising=False)
    assert sync_config.load_config().mode == "off"
    monkeypatch.setenv("CALENDAR_SYNC_MODE", "yes-please")
    assert sync_config.load_config().mode == "off"


def test_load_config_rejects_primary_when_enabled(monkeypatch):
    monkeypatch.setenv("CALENDAR_SYNC_MODE", "live")
    monkeypatch.setenv("GOOGLE_CALENDAR_ID", "primary")
    with pytest.raises(CalendarConfigError):
        sync_config.load_config()


def test_real_client_refused_in_test_environment(monkeypatch, tmp_path):
    """就算設成 live、金鑰檔也存在，測試環境（有 DATABASE_URL）一律拒絕建立真的連線。"""
    from app.calendar_sync.client import build_client

    key = tmp_path / "key.json"
    key.write_text("{}", encoding="utf-8")
    monkeypatch.setenv("CALENDAR_SYNC_MODE", "live")
    monkeypatch.setenv("GOOGLE_SERVICE_ACCOUNT_FILE", str(key))
    config = sync_config.load_config()
    with pytest.raises(CalendarConfigError, match="測試環境"):
        build_client(config)


def test_start_if_enabled_does_nothing_in_tests(monkeypatch):
    from app import calendar_sync

    monkeypatch.setenv("CALENDAR_SYNC_MODE", "live")
    assert calendar_sync.start_if_enabled() is None


# ---------------------------------------------------------------- 比對引擎


def test_creates_updates_and_is_idempotent(setup):
    client, student, venue = setup
    lesson = add_lesson(client, student["id"], venue["id"], day(2))
    fake = FakeCalendarClient(CAL)

    result = sync(fake)
    assert result.created == 1
    event = fake.events[deterministic_event_id(lesson["id"])]
    assert event["summary"] == "王小明（單堂）"

    # 內容沒變：一次寫入都不會有
    fake.calls.clear()
    assert sync(fake).created == 0
    assert fake.write_calls() == []

    # 改時間：更新同一筆事件
    res = client.put(f"/api/lessons/{lesson['id']}", json={
        "student_id": student["id"], "venue_id": venue["id"], "date": day(2), "start_time": "20:00:00",
        "duration": 90, "revenue_amount": 0, "status": "scheduled"})
    assert res.status_code == 200, res.text
    result = sync(fake)
    assert result.updated == 1 and result.created == 0
    assert fake.events[deterministic_event_id(lesson["id"])]["start"]["dateTime"] == f"{day(2)}T20:00:00+08:00"
    assert len(fake.live_events()) == 1


def test_all_future_lessons_without_week_limit(setup):
    client, student, venue = setup
    far = add_lesson(client, student["id"], venue["id"], day(800))  # 兩年多以後
    sync_fake = FakeCalendarClient(CAL)
    sync(sync_fake)
    assert deterministic_event_id(far["id"]) in sync_fake.events


def test_cancel_leave_delete_remove_events(setup):
    client, student, venue = setup
    a = add_lesson(client, student["id"], venue["id"], day(2), "08:00:00")
    b = add_lesson(client, student["id"], venue["id"], day(2), "10:00:00")
    package = create_package(client, student["id"], venue["id"], [day(4), day(11)])
    fake = FakeCalendarClient(CAL)
    sync(fake)
    assert len(fake.live_events()) == 4

    res = client.put(f"/api/lessons/{a['id']}", json={
        "student_id": student["id"], "venue_id": venue["id"], "date": day(2), "start_time": "08:00:00",
        "duration": 60, "revenue_amount": 0, "status": "cancelled"})
    assert res.status_code == 200
    assert client.delete(f"/api/lessons/{b['id']}").status_code == 204
    with SessionLocal() as db:
        first = db.query(models.Lesson).filter(models.Lesson.package_id == package["id"]).order_by(models.Lesson.date).first().id
    res = client.post(f"/api/lessons/{first}/leave", json={})
    assert res.status_code == 200
    makeup_id = res.json()["makeup_lesson"]["id"]

    result = sync(fake)
    assert result.deleted == 3 and result.created == 1  # 取消、刪除、請假各刪一筆，順延堂新增一筆
    titles = sorted(e["summary"] for e in fake.live_events())
    assert titles == ["王小明（第2/2堂）", "王小明（順延堂）"]
    assert set(links()) == {makeup_id, first + 1}


def test_past_events_untouched_but_moved_to_past_is_updated(setup):
    client, student, venue = setup
    lesson = add_lesson(client, student["id"], venue["id"], day(3))
    fake = FakeCalendarClient(CAL)
    sync(fake)

    # 課從未來改到過去日期：那筆事件照樣更新過去
    res = client.put(f"/api/lessons/{lesson['id']}", json={
        "student_id": student["id"], "venue_id": venue["id"], "date": day(-2), "start_time": "18:00:00",
        "duration": 60, "revenue_amount": 0, "status": "scheduled"})
    assert res.status_code == 200
    assert sync(fake).updated == 1
    assert fake.events[deterministic_event_id(lesson["id"])]["start"]["dateTime"].startswith(day(-2))

    # 之後這筆已經是過去的事件：再怎麼改都不動
    client.put(f"/api/lessons/{lesson['id']}", json={
        "student_id": student["id"], "venue_id": venue["id"], "date": day(-2), "start_time": "19:00:00",
        "duration": 60, "revenue_amount": 0, "status": "cancelled"})
    fake.calls.clear()
    sync(fake, deep=True)
    assert fake.write_calls() == []

    # 本來就在過去、沒有對應的課，不會被補上去
    add_lesson(client, student["id"], venue["id"], day(-5))
    assert sync(fake).created == 0


def test_completed_lessons_are_shown(setup):
    client, student, venue = setup
    lesson = add_lesson(client, student["id"], venue["id"], day(1))
    client.put(f"/api/lessons/{lesson['id']}", json={
        "student_id": student["id"], "venue_id": venue["id"], "date": day(1), "start_time": "18:00:00",
        "duration": 60, "revenue_amount": 0, "status": "completed"})
    fake = FakeCalendarClient(CAL)
    assert sync(fake).created == 1


def test_duplicate_insert_and_tombstone_are_revived_not_duplicated(setup):
    client, student, venue = setup
    lesson = add_lesson(client, student["id"], venue["id"], day(2))
    fake = FakeCalendarClient(CAL)
    event_id = deterministic_event_id(lesson["id"])
    # Google 上已經有同 ID 的事件、而且是刪除後的墓碑（例如課程 ID 被 SQLite 重複使用）
    fake.add_existing({"id": event_id, "summary": "舊的", "status": "cancelled"})
    result = sync(fake)
    assert result.updated == 1 and result.created == 0
    assert fake.events[event_id]["status"] == "confirmed"
    assert fake.events[event_id]["summary"] == "王小明（單堂）"
    assert len(fake.events) == 1


def test_rename_student_venue_and_package_total_updates_titles(setup):
    client, student, venue = setup
    package = create_package(client, student["id"], venue["id"], [], total_sessions=4)
    add_lesson(client, student["id"], venue["id"], day(2), package_id=package["id"])
    fake = FakeCalendarClient(CAL)
    sync(fake)
    client.put(f"/api/students/{student['id']}", json={"name": "王大明", "tier": "new"})
    client.put(f"/api/venues/{venue['id']}", json={"name": "新竹體育館"})
    res = client.put(f"/api/packages/{package['id']}", json={
        "name": "套組", "session_duration": 60, "total_sessions": 6, "coach_fee_per_hour": 1000,
        "purchased_date": "2026-01-01", "start_date": "2026-01-01", "recur_weekday": 1,
        "recur_start_time": "18:00:00", "default_venue_id": venue["id"]})
    assert res.status_code == 200, res.text
    assert sync(fake).updated == 1
    event = fake.live_events()[0]
    assert event["summary"] == "王大明（第1/6堂）"
    assert event["location"] == "新竹體育館"


def test_dry_run_writes_nothing(setup):
    client, student, venue = setup
    add_lesson(client, student["id"], venue["id"], day(2))
    fake = FakeCalendarClient(CAL)
    result = sync(fake, dry_run=True, deep=True)
    assert result.created == 1 and result.planned
    assert fake.write_calls() == []
    assert links() == {}


# ---------------------------------------------------------------- 失敗、重試、對帳


def test_failure_is_recorded_and_retried_with_backoff(setup):
    client, student, venue = setup
    lesson = add_lesson(client, student["id"], venue["id"], day(2))
    fake = FakeCalendarClient(CAL)
    fake.fail_next["insert"] = [CalendarApiError(503, "Backend Error")]
    now = now_taipei()

    result = sync(fake, now=now)
    assert result.failed == 1
    link = links()[lesson["id"]]
    assert link.status == "error" and link.attempts == 1 and "503" in link.last_error
    assert link.google_event_id is None

    # 還沒到重試時間：跳過
    assert sync(fake, now=now + timedelta(seconds=5)).waiting_retry == 1
    # 時間到了：重試成功
    result = sync(fake, now=now + timedelta(minutes=1))
    assert result.created == 1
    link = links()[lesson["id"]]
    assert link.status == "ok" and link.attempts == 0 and link.last_error is None


def test_auth_error_aborts_and_is_recorded(setup):
    client, student, venue = setup
    add_lesson(client, student["id"], venue["id"], day(2))
    fake = FakeCalendarClient(CAL)
    fake.fail_next["insert"] = [CalendarAuthError(403, "Forbidden")]
    with SessionLocal() as db:
        with pytest.raises(CalendarAuthError):
            run_once(db, fake, calendar_id=CAL, mode="live", kind="trigger")
        run = db.query(models.CalendarSyncRun).one()
        assert run.ok is False and "權限" in run.message


def test_deep_reconcile_fixes_manual_edits_deletions_orphans_and_ignores_foreign(setup):
    client, student, venue = setup
    a = add_lesson(client, student["id"], venue["id"], day(2), "08:00:00")
    b = add_lesson(client, student["id"], venue["id"], day(3), "08:00:00")
    fake = FakeCalendarClient(CAL)
    sync(fake)
    ida, idb = deterministic_event_id(a["id"]), deterministic_event_id(b["id"])
    fake.events[ida]["summary"] = "手機上亂改"  # 手動改過
    fake.events[idb]["status"] = "cancelled"  # 手動刪掉
    orphan = fake.add_existing({  # 帶我們標記、但課程不存在
        "summary": "孤兒", "start": {"dateTime": f"{day(4)}T10:00:00+08:00"},
        "end": {"dateTime": f"{day(4)}T11:00:00+08:00"},
        "extendedProperties": {"private": {"source": "coaching-record-tool", "lesson_id": "99999"}}})
    foreign = fake.add_existing({  # 教練自己加的事件
        "summary": "看牙醫", "start": {"dateTime": f"{day(4)}T12:00:00+08:00"},
        "end": {"dateTime": f"{day(4)}T13:00:00+08:00"}})

    # 淺層不讀 Google，看不到這些差異
    fake.calls.clear()
    sync(fake)
    assert fake.write_calls() == []

    result = sync(fake, deep=True)
    assert fake.events[ida]["summary"] == "王小明（單堂）"
    assert fake.events[idb]["status"] == "confirmed"
    assert fake.events[orphan["id"]]["status"] == "cancelled"
    assert fake.events[foreign["id"]]["status"] == "confirmed"
    assert result.deleted == 1


def test_deep_reconcile_relinks_after_link_table_lost(setup):
    """資料庫從備份還原、對應表遺失時，靠事件的隱藏屬性接回來，不會重複建立。"""
    client, student, venue = setup
    lesson = add_lesson(client, student["id"], venue["id"], day(2))
    fake = FakeCalendarClient(CAL)
    sync(fake)
    with SessionLocal() as db:
        db.query(models.CalendarEventLink).delete()
        db.commit()
    sync(fake, deep=True)
    assert len(fake.live_events()) == 1
    assert links()[lesson["id"]].google_event_id == deterministic_event_id(lesson["id"])


def test_links_are_per_calendar(setup):
    """從測試行事曆切到正式行事曆時，正式那本會重新建立，不沿用測試行事曆的對應。"""
    client, student, venue = setup
    add_lesson(client, student["id"], venue["id"], day(2))
    test_cal = FakeCalendarClient("test@group.calendar.google.com")
    with SessionLocal() as db:
        SyncEngine(db, test_cal, "test@group.calendar.google.com").run()
    prod = FakeCalendarClient(CAL)
    assert sync(prod).created == 1


def test_run_once_records_runs(setup):
    client, student, venue = setup
    add_lesson(client, student["id"], venue["id"], day(2))
    fake = FakeCalendarClient(CAL)
    with SessionLocal() as db:
        ok, result, message = run_once(db, fake, calendar_id=CAL, mode="dry_run", kind="manual", deep=True)
        assert ok and "試跑" in message and "王小明" in message
        run = db.query(models.CalendarSyncRun).one()
        assert run.mode == "dry_run" and run.created == 1 and run.ok
    assert fake.write_calls() == []


def test_today_lesson_already_started_is_still_synced(setup):
    client, student, venue = setup
    add_lesson(client, student["id"], venue["id"], day(0), "00:30:00")
    fake = FakeCalendarClient(CAL)
    assert sync(fake, now=datetime.combine(today_taipei(), time(23, 0))).created == 1
