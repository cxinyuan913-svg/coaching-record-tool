"""行事曆同步的變動偵測：每一條會新增／修改／刪除課程的路徑，commit 後都要喚醒同步；
不影響行事曆的操作、被 rollback 的請求不喚醒。"""
from datetime import timedelta

import pytest

from app.auth import PUBLIC_BOOKING_API_TOKEN
from app.calendar_sync import hooks
from app.timeutil import today_taipei
from tests.conftest import create_package, create_student, create_venue, mcp_tool

PUBLIC_AUTH = {"Authorization": f"Bearer {PUBLIC_BOOKING_API_TOKEN}"}


def day(offset: int) -> str:
    return (today_taipei() + timedelta(days=offset)).isoformat()


@pytest.fixture()
def env(client):
    student = create_student(client, name="王小明")
    venue = create_venue(client, name="竹北體育館")
    res = client.post("/api/lessons", json={
        "student_id": student["id"], "venue_id": venue["id"], "date": day(2), "start_time": "08:00:00", "duration": 60})
    assert res.status_code == 201
    package = create_package(client, student["id"], venue["id"], [day(9), day(16)])
    hooks.wake_event.clear()
    return {"client": client, "student": student, "venue": venue, "lesson": res.json(), "package": package}


def assert_woke(woke: bool = True):
    assert hooks.wake_event.is_set() is woke
    hooks.wake_event.clear()


def lesson_put(env, **overrides):
    body = {"student_id": env["student"]["id"], "venue_id": env["venue"]["id"], "date": day(2),
            "start_time": "08:00:00", "duration": 60, "revenue_amount": 0, "status": "scheduled"}
    body.update(overrides)
    return env["client"].put(f"/api/lessons/{env['lesson']['id']}", json=body)


def package_lesson_ids(env):
    res = env["client"].get(f"/api/packages/{env['package']['id']}/lessons")
    return [l["id"] for l in res.json()]


# ---------------------------------------------------------------- 網頁 API


def test_create_single_lesson(env):
    res = env["client"].post("/api/lessons", json={
        "student_id": env["student"]["id"], "venue_id": env["venue"]["id"], "date": day(3), "start_time": "08:00:00",
        "duration": 60})
    assert res.status_code == 201
    assert_woke()


def test_create_batch(env):
    res = env["client"].post("/api/lessons/batch", json={
        "student_id": env["student"]["id"], "venue_id": env["venue"]["id"], "dates": [day(4), day(5)],
        "start_time": "08:00:00", "duration": 60})
    assert res.status_code == 201, res.text
    assert_woke()


def test_batch_conflict_rolled_back_does_not_wake(env):
    res = env["client"].post("/api/lessons/batch", json={
        "student_id": env["student"]["id"], "venue_id": env["venue"]["id"], "dates": [day(2)],
        "start_time": "08:00:00", "duration": 60})
    assert res.status_code == 409
    assert_woke(False)


@pytest.mark.parametrize("change", [
    {"start_time": "09:00:00"}, {"date": day(3)}, {"duration": 90}, {"status": "cancelled"}, {"status": "completed"},
])
def test_update_lesson_fields(env, change):
    assert lesson_put(env, **change).status_code == 200
    assert_woke()


def test_update_lesson_venue_and_student(env):
    other_venue = create_venue(env["client"], name="新竹體育館")
    other_student = create_student(env["client"], name="李小華")
    hooks.wake_event.clear()
    assert lesson_put(env, venue_id=other_venue["id"]).status_code == 200
    assert_woke()
    assert lesson_put(env, venue_id=other_venue["id"], student_id=other_student["id"]).status_code == 200
    assert_woke()


def test_update_lesson_amount_only_does_not_wake(env):
    assert lesson_put(env, revenue_amount=999).status_code == 200
    assert_woke(False)


def test_leave_and_undo_leave(env):
    first = package_lesson_ids(env)[0]
    res = env["client"].post(f"/api/lessons/{first}/leave", json={})
    assert res.status_code == 200
    assert_woke()
    # 復原請假（會刪掉順延鏈）
    lesson = res.json()["leave_lesson"]
    res = env["client"].put(f"/api/lessons/{first}", json={
        "student_id": lesson["student_id"], "venue_id": lesson["venue_id"], "date": lesson["date"],
        "start_time": lesson["start_time"], "duration": lesson["duration"], "revenue_amount": 0, "status": "scheduled"})
    assert res.status_code == 200, res.text
    assert_woke()


def test_delete_lesson(env):
    assert env["client"].delete(f"/api/lessons/{env['lesson']['id']}").status_code == 204
    assert_woke()


def test_create_package(env):
    create_package(env["client"], env["student"]["id"], env["venue"]["id"], [day(30)])
    assert_woke()


def _package_put(env, **overrides):
    body = {"name": "套組", "session_duration": 60, "total_sessions": 2, "coach_fee_per_hour": 1000,
            "purchased_date": "2026-01-01", "start_date": day(9), "recur_weekday": 1, "recur_start_time": "18:00:00",
            "default_venue_id": env["venue"]["id"]}
    body.update(overrides)
    return env["client"].put(f"/api/packages/{env['package']['id']}", json=body)


def test_update_package_total_sessions(env):
    assert _package_put(env, total_sessions=5).status_code == 200
    assert_woke()


def test_update_package_duration_bulk_update(env):
    """套組改時長是批次 query.update()，不經過 flush 事件，要靠 do_orm_execute 攔到。"""
    assert _package_put(env, session_duration=90).status_code == 200
    assert_woke()


def test_update_package_name_only_does_not_wake(env):
    assert _package_put(env, name="改個名字").status_code == 200
    assert_woke(False)


def test_delete_package_bulk_delete(env):
    assert env["client"].delete(f"/api/packages/{env['package']['id']}").status_code == 204
    assert_woke()


def test_package_payment_does_not_need_calendar_but_is_harmless(env):
    """套組付款是對 Lesson 的批次 update；多喚醒一次只會多跑一次淺層比對，內容沒變不會寫入。"""
    res = env["client"].patch(f"/api/packages/{env['package']['id']}/payment", json={"payment_status": "paid"})
    assert res.status_code == 200
    hooks.wake_event.clear()


def test_rename_student_and_venue(env):
    client = env["client"]
    assert client.put(f"/api/students/{env['student']['id']}", json={"name": "王大明", "tier": "new"}).status_code == 200
    assert_woke()
    assert client.put(f"/api/venues/{env['venue']['id']}", json={"name": "新竹體育館"}).status_code == 200
    assert_woke()


def test_student_tier_change_does_not_wake(env):
    res = env["client"].put(f"/api/students/{env['student']['id']}", json={"name": "王小明", "tier": "regular"})
    assert res.status_code == 200
    assert_woke(False)


def test_payment_and_booking_status_do_not_wake(env):
    client = env["client"]
    assert client.patch(f"/api/lessons/{env['lesson']['id']}/payment", json={"payment_status": "paid"}).status_code == 200
    assert_woke(False)
    assert client.patch(f"/api/booking/{env['lesson']['id']}", json={"booking_status": "booked"}).status_code == 200
    assert_woke(False)


# ---------------------------------------------------------------- 公開預約網站 integration


def test_integration_create_and_cancel(env):
    client = env["client"]
    res = client.post("/api/integrations/lessons", headers=PUBLIC_AUTH, json={
        "venue_name": "竹北體育館", "student_name": "陌生人", "date": day(6), "start_time": "10:00:00",
        "duration": 60, "source_booking_id": 77})
    assert res.status_code == 201, res.text
    assert_woke()
    lesson_id = res.json()["lesson_id"]
    res = client.post(f"/api/integrations/lessons/{lesson_id}/cancel", headers=PUBLIC_AUTH)
    assert res.status_code == 200
    assert_woke()


# ---------------------------------------------------------------- MCP 寫入工具


def test_mcp_write_tools(env):
    client = env["client"]
    _, err = mcp_tool(client, "create_single_lessons", {
        "student_id": env["student"]["id"], "venue_id": env["venue"]["id"], "dates": [day(20)],
        "start_time": "10:00", "duration": 60})
    assert not err
    assert_woke()

    data, err = mcp_tool(client, "create_package", {
        "student_id": env["student"]["id"], "name": "臨時套組", "session_duration": 60, "coach_fee_per_hour": 1000,
        "purchased_date": "2026-01-01", "recur_start_time": "12:00", "default_venue_id": env["venue"]["id"],
        "total_sessions": 3})
    assert not err, data
    assert_woke(False)  # 臨時約時間套組還沒有任何一堂課，行事曆沒東西可變

    package_id = data["package"]["id"]
    data, err = mcp_tool(client, "add_package_lesson", {"package_id": package_id, "date": day(21), "start_time": "12:00"})
    assert not err, data
    assert_woke()

    _, err = mcp_tool(client, "update_lesson", {"lesson_id": env["lesson"]["id"], "start_time": "07:00"})
    assert not err
    assert_woke()

    first = package_lesson_ids(env)[0]
    _, err = mcp_tool(client, "update_lesson", {"lesson_id": first, "status": "leave"})
    assert not err
    assert_woke()


def test_mcp_create_package_with_sessions(env):
    _, err = mcp_tool(env["client"], "create_package", {
        "student_id": env["student"]["id"], "name": "套組", "session_duration": 60, "coach_fee_per_hour": 1000,
        "purchased_date": "2026-01-01", "recur_start_time": "12:00", "default_venue_id": env["venue"]["id"],
        "session_dates": [day(40), day(47)]})
    assert not err
    assert_woke()
