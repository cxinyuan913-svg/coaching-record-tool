"""接手 Grok Bot 先前同步的事件，以及維運指令的安全限制（一律用假行事曆）。"""
from datetime import timedelta

import pytest

from app import models
from app.calendar_sync import __main__ as cli
from app.calendar_sync.adopt import adopt_existing, parse_sync_key
from app.calendar_sync.client import FakeCalendarClient
from app.calendar_sync.engine import SyncEngine
from app.calendar_sync.payload import DESCRIPTION
from app.database import SessionLocal
from app.timeutil import today_taipei
from tests.conftest import create_package, create_student, create_venue

CAL = "fake-calendar@group.calendar.google.com"


def day(offset: int) -> str:
    return (today_taipei() + timedelta(days=offset)).isoformat()


def grok_event(date: str, start: str, name: str, label: str = "單堂", end: str | None = None) -> dict:
    hh, mm = start.split(":")
    end = end or f"{int(hh) + 1:02d}:{mm}"
    return {
        "summary": f"{name}（{label}）",
        "location": "竹北體育館",
        "description": f"由 admin.badmintonlemon.com 後台同步\nsync-key: badmintonlemon|{date}|{start}|{name}",
        "start": {"dateTime": f"{date}T{start}:00+08:00"},
        "end": {"dateTime": f"{date}T{end}:00+08:00"},
    }


def test_parse_sync_key():
    assert parse_sync_key("x\nsync-key: badmintonlemon|2027-01-05|8:30|王小明 \n") == ("2027-01-05", "08:30", "王小明")
    assert parse_sync_key("沒有") is None
    assert parse_sync_key(None) is None


@pytest.fixture()
def scenario(client):
    student = create_student(client, name="王小明")
    venue = create_venue(client, name="竹北體育館")

    def add(date, start):
        res = client.post("/api/lessons", json={
            "student_id": student["id"], "venue_id": venue["id"], "date": date, "start_time": f"{start}:00", "duration": 60})
        assert res.status_code == 201, res.text
        return res.json()

    matched = add(day(2), "18:00")
    missing = add(day(3), "18:00")  # Grok 還沒同步到的課
    package = create_package(client, student["id"], venue["id"], [day(5)], recur_start_time="10:00:00")
    pkg_lesson = client.get(f"/api/packages/{package['id']}/lessons").json()[0]
    leave = client.post(f"/api/lessons/{pkg_lesson['id']}/leave", json={"makeup_date": day(12)})
    assert leave.status_code == 200, leave.text

    fake = FakeCalendarClient(CAL)
    ev_matched = fake.add_existing(grok_event(day(2), "18:00", "王小明"))
    ev_dup = fake.add_existing(grok_event(day(2), "18:00", "王小明"))
    ev_leave = fake.add_existing(grok_event(day(5), "10:00", "王小明", "第1/1堂"))  # 請假了，應移除
    ev_stale = fake.add_existing(grok_event(day(6), "09:00", "已經不存在的學生"))
    ev_manual = fake.add_existing({  # 教練自己加的
        "summary": "看牙醫", "description": "記得帶健保卡",
        "start": {"dateTime": f"{day(2)}T08:00:00+08:00"}, "end": {"dateTime": f"{day(2)}T09:00:00+08:00"}})
    ev_past = fake.add_existing(grok_event(day(-3), "18:00", "王小明"))
    return {
        "fake": fake, "matched": matched, "missing": missing, "makeup": leave.json()["makeup_lesson"],
        "ev": {"matched": ev_matched, "dup": ev_dup, "leave": ev_leave, "stale": ev_stale,
               "manual": ev_manual, "past": ev_past},
    }


def run_adopt(fake, dry_run):
    with SessionLocal() as db:
        return adopt_existing(db, fake, CAL, dry_run=dry_run)


def test_adopt_dry_run_writes_nothing(scenario):
    fake = scenario["fake"]
    report = run_adopt(fake, dry_run=True)
    assert report.adopted == 1 and report.duplicates_deleted == 1 and report.unmatched_deleted == 2
    assert report.manual_untouched == 1
    assert fake.write_calls() == []
    with SessionLocal() as db:
        assert db.query(models.CalendarEventLink).count() == 0


def test_adopt_apply_then_sync(scenario):
    fake, ev = scenario["fake"], scenario["ev"]
    report = run_adopt(fake, dry_run=False)
    assert report.adopted == 1 and report.duplicates_deleted == 1 and report.unmatched_deleted == 2
    assert report.failed == 0

    adopted = fake.events[ev["matched"]["id"]]  # 保留原本的事件 ID，不刪掉重建
    assert adopted["status"] == "confirmed"
    assert adopted["description"] == DESCRIPTION  # 看得到的說明只剩一句，sync-key 拿掉
    assert adopted["extendedProperties"]["private"] == {
        "source": "coaching-record-tool", "lesson_id": str(scenario["matched"]["id"])}
    for key in ("dup", "leave", "stale"):
        assert fake.events[ev[key]["id"]]["status"] == "cancelled"
    assert fake.events[ev["manual"]["id"]] == {**ev["manual"]}  # 手動事件完全沒動
    assert fake.events[ev["past"]["id"]] == {**ev["past"]}  # 過去事件完全沒動

    # 接手後一般同步：只補上還沒有事件的課（missing、順延堂），不會重複
    with SessionLocal() as db:
        result = SyncEngine(db, fake, CAL).run(deep=True)
    assert result.created == 2 and result.deleted == 0
    summaries = sorted(e["summary"] for e in fake.live_events() if "extendedProperties" in e)
    assert summaries == ["王小明（單堂）", "王小明（單堂）", "王小明（順延堂）"]

    # 再跑一次完全沒有寫入
    fake.calls.clear()
    with SessionLocal() as db:
        SyncEngine(db, fake, CAL).run(deep=True)
    run_adopt(fake, dry_run=False)
    assert fake.write_calls() == []


# ---------------------------------------------------------------- 維運指令


def test_cli_refuses_when_off(client, monkeypatch, capsys):
    monkeypatch.setenv("CALENDAR_SYNC_MODE", "off")
    assert cli.main(["sync"]) == 2
    assert cli.main(["status"]) == 0
    assert "模式：off" in capsys.readouterr().out


def test_cli_never_connects_in_test_environment(client, monkeypatch, capsys):
    monkeypatch.setenv("CALENDAR_SYNC_MODE", "dry_run")
    assert cli.main(["adopt"]) == 2
    assert "測試環境" in capsys.readouterr().err


def test_cli_adopt_apply_requires_dry_run_mode(client, monkeypatch, capsys):
    monkeypatch.setenv("CALENDAR_SYNC_MODE", "live")
    monkeypatch.setattr("app.calendar_sync.client.build_client", lambda config: FakeCalendarClient(CAL))
    assert cli.main(["adopt", "--apply"]) == 2
    assert "dry_run" in capsys.readouterr().err
