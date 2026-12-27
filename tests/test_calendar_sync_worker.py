"""行事曆同步的背景執行緒（直接呼叫 run_now，不真的開執行緒）、Discord 通知、狀態 API。"""
from datetime import timedelta

import pytest

from app import models
from app.calendar_sync import worker as worker_module
from app.calendar_sync.client import CalendarApiError, CalendarAuthError, FakeCalendarClient
from app.calendar_sync.config import CalendarConfigError, SyncConfig
from app.calendar_sync.payload import deterministic_event_id
from app.calendar_sync.worker import SyncWorker
from app.database import SessionLocal
from app.timeutil import today_taipei
from tests.conftest import create_student, create_venue

CAL = "fake-calendar@group.calendar.google.com"


def make_config(mode="live"):
    from pathlib import Path

    return SyncConfig(mode=mode, calendar_id=CAL, key_file=Path("does-not-exist.json"), is_test_calendar=True)


@pytest.fixture()
def lesson(client):
    student = create_student(client, name="王小明")
    venue = create_venue(client, name="竹北體育館")
    res = client.post("/api/lessons", json={
        "student_id": student["id"], "venue_id": venue["id"],
        "date": (today_taipei() + timedelta(days=2)).isoformat(), "start_time": "18:00:00", "duration": 60})
    assert res.status_code == 201
    return res.json()


def make_worker(fake, mode="live"):
    alerts: list[str] = []
    worker = SyncWorker(make_config(mode), client_factory=lambda config: fake, alert=alerts.append)
    return worker, alerts


def test_run_now_syncs_and_records(lesson):
    fake = FakeCalendarClient(CAL)
    worker, alerts = make_worker(fake)
    assert worker.run_now("trigger") is True
    assert deterministic_event_id(lesson["id"]) in fake.events
    assert alerts == []
    with SessionLocal() as db:
        run = db.query(models.CalendarSyncRun).one()
        assert run.kind == "trigger" and run.ok and run.created == 1


def test_dry_run_mode_never_writes(lesson):
    fake = FakeCalendarClient(CAL)
    worker, _ = make_worker(fake, mode="dry_run")
    worker.run_now("nightly", deep=True)
    assert fake.write_calls() == []


def test_auth_error_pauses_and_alerts(lesson):
    fake = FakeCalendarClient(CAL)
    fake.fail_next["insert"] = [CalendarAuthError(403, "Forbidden")]
    worker, alerts = make_worker(fake)
    assert worker.run_now("trigger") is False
    assert worker.paused_until is not None and "權限" in worker.pause_reason
    assert len(alerts) == 1
    # 下一次成功就解除暫停
    assert worker.run_now("manual", force=True) is True
    assert worker.paused_until is None


def test_config_error_is_recorded_and_alerts(lesson):
    def broken_factory(config):
        raise CalendarConfigError("找不到服務帳戶金鑰檔（google_service_account.json）")

    alerts: list[str] = []
    worker = SyncWorker(make_config(), client_factory=broken_factory, alert=alerts.append)
    assert worker.run_now("periodic") is False
    assert alerts and "金鑰" in alerts[0]
    with SessionLocal() as db:
        run = db.query(models.CalendarSyncRun).one()
        assert not run.ok and "設定錯誤" in run.message


def test_repeated_failures_alert_after_threshold(lesson):
    fake = FakeCalendarClient(CAL)
    worker, alerts = make_worker(fake)
    for i in range(3):
        fake.fail_next["insert"] = [CalendarApiError(500, "Backend Error")]
        worker.run_now("manual", force=True)
        assert (len(alerts) > 0) == (i == 2)  # 第三次失敗才通知
    assert "連續" in alerts[0]


def test_unexpected_exception_does_not_escape(lesson):
    class Exploding(FakeCalendarClient):
        def insert_event(self, body):
            raise RuntimeError("boom")

    worker, alerts = make_worker(Exploding(CAL))
    assert worker.run_now("trigger") is False
    assert alerts


def test_lesson_save_succeeds_even_when_google_fails(client):
    """Google 壞掉時，後台存課程完全不受影響（同步在 commit 之後、另一條執行緒）。"""
    student = create_student(client)
    venue = create_venue(client)
    fake = FakeCalendarClient(CAL)
    fake.fail_next["insert"] = [CalendarApiError(503, "down")] * 5
    res = client.post("/api/lessons", json={
        "student_id": student["id"], "venue_id": venue["id"],
        "date": (today_taipei() + timedelta(days=2)).isoformat(), "start_time": "18:00:00", "duration": 60})
    assert res.status_code == 201
    worker, _ = make_worker(fake)
    worker.run_now("trigger")
    assert client.get(f"/api/lessons/{res.json()['id']}").status_code == 200


def test_discord_alert_at_most_once_per_day(monkeypatch):
    sent: list[str] = []
    import app.notifications as notifications

    monkeypatch.setattr(notifications, "send_discord_notification", lambda m: sent.append(m) or True)
    from app import scheduler

    state = scheduler._load_state()
    state.pop(worker_module.ALERT_STATE_KEY, None)
    scheduler._STATE_FILE.write_text(__import__("json").dumps(state), encoding="utf-8")

    worker_module._send_alert("第一次")
    worker_module._send_alert("第二次")
    assert len(sent) == 1 and "第一次" in sent[0]


# ---------------------------------------------------------------- 狀態 API


def test_status_endpoint_when_off(client):
    res = client.get("/api/calendar-sync/status")
    assert res.status_code == 200
    data = res.json()
    assert data["mode"] == "off" and data["worker_running"] is False
    assert client.post("/api/calendar-sync/run").status_code == 409


def test_status_endpoint_requires_login(anon_client):
    assert anon_client.get("/api/calendar-sync/status").status_code == 401


def test_status_endpoint_lists_errors_and_runs(client, lesson, monkeypatch):
    monkeypatch.setenv("CALENDAR_SYNC_MODE", "live")
    monkeypatch.setenv("GOOGLE_CALENDAR_TEST_ID", CAL)
    monkeypatch.setenv("GOOGLE_CALENDAR_ID", CAL)
    fake = FakeCalendarClient(CAL)
    fake.fail_next["insert"] = [CalendarApiError(500, "Backend Error")]
    worker, _ = make_worker(fake)
    worker.run_now("trigger")
    data = client.get("/api/calendar-sync/status").json()
    assert data["mode"] == "live" and data["calendar_label"] == "測試行事曆"
    assert data["links_error"] == 1 and data["errors"][0]["student_name"] == "王小明"
    assert data["runs"][0]["ok"] is False


def test_mcp_calendar_sync_status_tool(client):
    from tests.conftest import mcp_tool

    data, err = mcp_tool(client, "calendar_sync_status")
    assert not err, data
    assert data["mode"] == "off"


def test_run_endpoint_queues_manual_run(client, monkeypatch):
    class StubWorker:
        running = True
        paused_until = None
        pause_reason = None

        def __init__(self):
            self.requested = None

        def request_run(self, deep, force):
            self.requested = (deep, force)

    stub = StubWorker()
    monkeypatch.setattr(worker_module, "_worker", stub)
    assert client.post("/api/calendar-sync/run").status_code == 202
    assert stub.requested == (True, True)
