"""MCP 寫入工具：一律檢查撞課、請假順延、只能標記已收、沒有刪除、全部留紀錄。"""
import json

from app import models
from app.database import SessionLocal
from tests.conftest import create_package, create_student, create_venue, mcp_rpc, mcp_tool
from tests.test_mcp_auth import oauth_login, pkce_pair, register, get_code, REDIRECT


def _audit_rows() -> list[models.McpAuditLog]:
    with SessionLocal() as db:
        rows = db.query(models.McpAuditLog).order_by(models.McpAuditLog.id).all()
        db.expunge_all()
        return rows


def _single(client, student_id, venue_id, day, start="10:00:00", duration=60):
    res = client.post(
        "/api/lessons",
        json={"student_id": student_id, "venue_id": venue_id, "date": day, "start_time": start,
              "duration": duration, "revenue_amount": 1000},
    )
    assert res.status_code == 201, res.text
    return res.json()


def test_tools_list_marks_write_tools(anon_client):
    tools = {t["name"]: t for t in mcp_rpc(anon_client, "tools/list")["result"]["tools"]}
    for name in (
        "create_student", "create_package", "add_package_lesson", "create_single_lessons",
        "update_lesson", "update_booking_status", "create_adjustment", "mark_paid",
    ):
        assert tools[name]["annotations"]["readOnlyHint"] is False, name
        assert tools[name]["annotations"]["destructiveHint"] is False, name


def test_create_student_and_audit(client):
    data, err = mcp_tool(client, "create_student", {"name": "陳同學", "tier": "friend"})
    assert not err
    assert data["student"]["name"] == "陳同學" and data["student"]["tier"] == "friend"
    assert data["same_name_students"] == []
    data, err = mcp_tool(client, "create_student", {"name": "陳同學"})
    assert len(data["same_name_students"]) == 1

    rows = _audit_rows()
    assert [r.tool for r in rows] == ["create_student", "create_student"]
    assert rows[0].ok and rows[0].client_id == "api-token-file"
    assert json.loads(rows[0].arguments)["name"] == "陳同學"
    assert "id=" in rows[0].detail


def test_read_tools_are_not_audited(client):
    mcp_tool(client, "list_venues")
    assert _audit_rows() == []


def test_create_package_checks_conflicts(client):
    s = create_student(client)
    v = create_venue(client)
    other = create_student(client, name="別人")
    _single(client, other["id"], v["id"], "2027-03-09", start="18:30:00")
    args = {
        "student_id": s["id"], "name": "8 堂", "session_duration": 60, "coach_fee_per_hour": 1200,
        "venue_fee_per_hour": 200, "purchased_date": "2027-02-20", "recur_start_time": "18:00",
        "default_venue_id": v["id"], "session_dates": ["2027-03-02", "2027-03-09", "2027-03-16"],
    }
    text, err = mcp_tool(client, "create_package", args)
    assert err and "3/9" in text
    assert client.get("/api/packages").json() == []  # 整個套組都沒建立
    assert _audit_rows()[-1].ok is False

    args["session_dates"] = ["2027-03-02", "2027-03-16"]
    data, err = mcp_tool(client, "create_package", args)
    assert not err, data
    assert data["package"]["total_sessions"] == 2
    assert data["package"]["total_price"] == 2800
    assert [l["date"] for l in data["lessons"]] == ["2027-03-02", "2027-03-16"]


def test_add_package_lesson(client):
    s = create_student(client)
    v = create_venue(client)
    data, err = mcp_tool(
        client, "create_package",
        {"student_id": s["id"], "name": "臨時約", "session_duration": 60, "coach_fee_per_hour": 1000,
         "purchased_date": "2027-01-01", "recur_start_time": "19:00", "default_venue_id": v["id"],
         "total_sessions": 1},
    )
    assert not err, data
    pkg_id = data["package"]["id"]
    other = create_student(client, name="別人")
    _single(client, other["id"], v["id"], "2027-01-10", start="19:30:00")

    text, err = mcp_tool(client, "add_package_lesson", {"package_id": pkg_id, "date": "2027-01-10", "start_time": "19:00"})
    assert err and "重疊" in text

    data, err = mcp_tool(client, "add_package_lesson", {"package_id": pkg_id, "date": "2027-01-11", "start_time": "19:00"})
    assert not err, data
    assert data["lesson"]["package_id"] == pkg_id
    assert data["package"]["available_sessions"] == 0

    text, err = mcp_tool(client, "add_package_lesson", {"package_id": pkg_id, "date": "2027-01-12", "start_time": "19:00"})
    assert err and "剩餘額度" in text


def test_create_single_lessons_all_or_nothing(client):
    s = create_student(client)
    v = create_venue(client)
    _single(client, s["id"], v["id"], "2027-04-08", start="09:30:00")
    args = {"student_id": s["id"], "venue_id": v["id"], "dates": ["2027-04-01", "2027-04-08"],
            "start_time": "09:00", "duration": 60, "revenue_amount": 1100}
    text, err = mcp_tool(client, "create_single_lessons", args)
    assert err and "2027-04-08" in text
    assert len(client.get("/api/lessons").json()) == 1

    args["dates"] = ["2027-04-01", "2027-04-15"]
    data, err = mcp_tool(client, "create_single_lessons", args)
    assert not err
    assert data["created"] == 2
    assert all(l["payment_status"] == "unpaid" and l["package_id"] is None for l in data["lessons"])


def test_update_lesson_time_checks_conflict(client):
    s = create_student(client)
    v = create_venue(client)
    a = _single(client, s["id"], v["id"], "2027-05-01", start="10:00:00")
    _single(client, s["id"], v["id"], "2027-05-01", start="12:00:00")
    text, err = mcp_tool(client, "update_lesson", {"lesson_id": a["id"], "start_time": "11:30"})
    assert err and "重疊" in text
    assert client.get(f"/api/lessons/{a['id']}").json()["start_time"] == "10:00:00"

    # 自己原本的時段不算撞課；改時長也照樣檢查
    data, err = mcp_tool(client, "update_lesson", {"lesson_id": a["id"], "start_time": "10:30", "duration": 90})
    assert not err, data
    assert data["lesson"]["end_time"] == "12:00:00"
    text, err = mcp_tool(client, "update_lesson", {"lesson_id": a["id"], "duration": 120})
    assert err


def test_update_lesson_cancel_then_restore_checks_conflict(client):
    s = create_student(client)
    v = create_venue(client)
    a = _single(client, s["id"], v["id"], "2027-05-02", start="10:00:00")
    data, err = mcp_tool(client, "update_lesson", {"lesson_id": a["id"], "status": "cancelled"})
    assert not err and data["lesson"]["status"] == "cancelled"
    _single(client, s["id"], v["id"], "2027-05-02", start="10:00:00")  # 空出來的時段被別堂佔走
    text, err = mcp_tool(client, "update_lesson", {"lesson_id": a["id"], "status": "scheduled"})
    assert err and "重疊" in text


def test_leave_creates_makeup_and_cannot_be_reverted(client):
    s = create_student(client)
    v = create_venue(client)
    pkg = create_package(client, s["id"], v["id"], ["2027-06-01", "2027-06-08"])
    lessons = client.get(f"/api/packages/{pkg['id']}/lessons").json()

    data, err = mcp_tool(client, "update_lesson", {"lesson_id": lessons[0]["id"], "status": "leave"})
    assert not err, data
    assert data["action"] == "leave_with_makeup"
    assert data["leave_lesson"]["status"] == "leave"
    makeup = data["makeup_lesson"]
    assert makeup["date"] == "2027-06-15" and makeup["is_makeup"] is True
    assert makeup["makeup_for_lesson_id"] == lessons[0]["id"]

    text, err = mcp_tool(client, "update_lesson", {"lesson_id": lessons[0]["id"], "status": "scheduled"})
    assert err and "網頁" in text
    # 順延堂還在（沒有被刪掉）
    assert len(client.get(f"/api/packages/{pkg['id']}/lessons").json()) == 3


def test_leave_makeup_conflict_then_retry(client):
    s = create_student(client)
    v = create_venue(client)
    pkg = create_package(client, s["id"], v["id"], ["2027-07-06", "2027-07-13"])
    lessons = client.get(f"/api/packages/{pkg['id']}/lessons").json()
    other = create_student(client, name="別人")
    _single(client, other["id"], v["id"], "2027-07-20", start="18:00:00")  # 預設順延日撞課

    text, err = mcp_tool(client, "update_lesson", {"lesson_id": lessons[0]["id"], "status": "leave"})
    assert err and "重疊" in text
    assert client.get(f"/api/lessons/{lessons[0]['id']}").json()["status"] == "scheduled"  # 沒有半套寫入

    data, err = mcp_tool(
        client, "update_lesson",
        {"lesson_id": lessons[0]["id"], "status": "leave", "makeup_date": "2027-07-21", "makeup_start_time": "20:00"},
    )
    assert not err, data
    assert data["makeup_lesson"]["date"] == "2027-07-21"
    assert data["makeup_lesson"]["start_time"] == "20:00:00"


def test_update_lesson_argument_rules(client):
    s = create_student(client)
    v = create_venue(client)
    pkg = create_package(client, s["id"], v["id"], ["2027-08-03"])
    lesson = client.get(f"/api/packages/{pkg['id']}/lessons").json()[0]
    text, err = mcp_tool(client, "update_lesson", {"lesson_id": lesson["id"]})
    assert err and "沒有要修改" in text
    text, err = mcp_tool(client, "update_lesson", {"lesson_id": lesson["id"], "status": "leave", "date": "2027-08-04"})
    assert err and "分兩次" in text
    text, err = mcp_tool(client, "update_lesson", {"lesson_id": lesson["id"], "start_time": "19:00", "makeup_date": "2027-08-10"})
    assert err
    # 沒有接受收款欄位：收款一律走 mark_paid
    text, err = mcp_tool(client, "update_lesson", {"lesson_id": lesson["id"], "payment_status": "paid"})
    assert err


def test_update_booking_status(client):
    s = create_student(client)
    v = create_venue(client)
    a = _single(client, s["id"], v["id"], "2027-09-01")
    data, err = mcp_tool(client, "update_booking_status", {"lesson_id": a["id"], "booking_status": "booked"})
    assert not err
    assert data["lesson"]["booking_status"] == "booked"
    assert data["lesson"]["booked_at"] is not None


def test_adjustment_and_mark_paid(client):
    s = create_student(client)
    v = create_venue(client)
    pkg = create_package(client, s["id"], v["id"], ["2027-10-05", "2027-10-12"])
    pkg_lessons = client.get(f"/api/packages/{pkg['id']}/lessons").json()
    single = _single(client, s["id"], v["id"], "2027-10-20")

    text, err = mcp_tool(client, "create_adjustment", {"lesson_id": single["id"], "type": "other", "amount": 0})
    assert err
    data, err = mcp_tool(
        client, "create_adjustment",
        {"lesson_id": pkg_lessons[0]["id"], "type": "venue_fee", "amount": 150, "note": "場地費差額"},
    )
    assert not err
    adj1 = data["adjustment"]
    assert adj1["package_id"] == pkg["id"] and adj1["settled"] is False
    data, _ = mcp_tool(client, "create_adjustment", {"lesson_id": pkg_lessons[1]["id"], "type": "other", "amount": 50})
    data, _ = mcp_tool(client, "create_adjustment", {"lesson_id": single["id"], "type": "venue_fee", "amount": 30})
    adj3 = data["adjustment"]

    unpaid, _ = mcp_tool(client, "list_unpaid")
    assert unpaid["unsettled_by_package"][0]["total"] == 200

    # 單筆差額結清；重複呼叫不會改掉結清時間
    data, err = mcp_tool(client, "mark_paid", {"target": "adjustment", "id": adj3["id"]})
    assert not err and data["already_paid"] is False and data["adjustment"]["settled"] is True
    first_settled_at = data["adjustment"]["settled_at"]
    data, _ = mcp_tool(client, "mark_paid", {"target": "adjustment", "id": adj3["id"]})
    assert data["already_paid"] is True and data["adjustment"]["settled_at"] == first_settled_at

    # 套組所有差額一次結清
    data, err = mcp_tool(client, "mark_paid", {"target": "package_settlement", "id": pkg["id"]})
    assert not err and data["settled_count"] == 2
    assert client.get(f"/api/packages/{pkg['id']}/settlement").json()["total"] == 0

    # 套組課不能單獨標已收，要標整個套組
    text, err = mcp_tool(client, "mark_paid", {"target": "lesson", "id": pkg_lessons[0]["id"]})
    assert err and "target=package" in text
    data, err = mcp_tool(client, "mark_paid", {"target": "package", "id": pkg["id"]})
    assert not err and data["package"]["payment_status"] == "paid"
    assert all(l["payment_status"] == "paid" for l in client.get(f"/api/packages/{pkg['id']}/lessons").json())
    data, _ = mcp_tool(client, "mark_paid", {"target": "package", "id": pkg["id"]})
    assert data["already_paid"] is True

    data, err = mcp_tool(client, "mark_paid", {"target": "lesson", "id": single["id"]})
    assert not err and data["lesson"]["payment_status"] == "paid"

    # 只能標記已收：沒有「改回未收」的選項
    text, err = mcp_tool(client, "mark_paid", {"target": "unpaid", "id": single["id"]})
    assert err


def test_failed_write_is_audited(client):
    text, err = mcp_tool(client, "mark_paid", {"target": "package", "id": 12345})
    assert err
    row = _audit_rows()[-1]
    assert row.tool == "mark_paid" and row.ok is False and "不存在" in row.detail


def test_read_only_scope_cannot_write(anon_client):
    reg = register(anon_client)
    verifier, challenge = pkce_pair()
    code = get_code(anon_client, reg["client_id"], challenge, scope="read")
    tokens = anon_client.post(
        "/oauth/token",
        data={"grant_type": "authorization_code", "code": code, "client_id": reg["client_id"],
              "code_verifier": verifier, "redirect_uri": REDIRECT},
    ).json()
    headers = {"Authorization": f"Bearer {tokens['access_token']}"}
    text, err = mcp_tool(anon_client, "create_student", {"name": "x"}, headers=headers)
    assert err and "scope=read" in text
    data, err = mcp_tool(anon_client, "list_venues", headers=headers)
    assert not err


def test_oauth_write_is_audited_with_client_id(anon_client):
    tokens = oauth_login(anon_client)
    headers = {"Authorization": f"Bearer {tokens['access_token']}"}
    data, err = mcp_tool(anon_client, "create_student", {"name": "授權測試"}, headers=headers)
    assert not err
    assert _audit_rows()[-1].client_id == tokens["client_id"]


def test_web_overlap_behavior_unchanged(client):
    """MCP 強制檢查撞課，但網頁的單堂新增維持原本不檢查的行為。"""
    s = create_student(client)
    v = create_venue(client)
    _single(client, s["id"], v["id"], "2027-11-01", start="10:00:00")
    _single(client, s["id"], v["id"], "2027-11-01", start="10:30:00")
