"""MCP 端點：協定（JSON-RPC over Streamable HTTP）、驗證，以及唯讀工具。"""
from datetime import timedelta

from app import mcp_admin, mcp_auth
from app.routers import settings
from app.timeutil import today_taipei
from tests.conftest import (
    create_package,
    create_student,
    create_venue,
    mcp_headers,
    mcp_rpc,
    mcp_tool,
)
from tests.test_mcp_auth import oauth_login


def _days(n: int) -> str:
    return (today_taipei() + timedelta(days=n)).isoformat()


# ---------- 驗證 ----------


def test_requires_token(anon_client):
    res = anon_client.post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "ping"})
    assert res.status_code == 401
    assert 'resource_metadata="http://testserver/.well-known/oauth-protected-resource/mcp"' in res.headers[
        "www-authenticate"
    ]
    res = anon_client.post(
        "/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "ping"}, headers={"Authorization": "Bearer wrong"}
    )
    assert res.status_code == 401


def test_web_cookie_is_not_enough(client):
    """網頁登入的 cookie 不能拿來打 /mcp。"""
    res = client.post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "ping"})
    assert res.status_code == 401


def test_mcp_token_cannot_use_web_api(anon_client):
    """MCP 的 token 不能拿來打網頁的 API。"""
    assert anon_client.get("/api/lessons", headers=mcp_headers()).status_code == 401


def test_oauth_token_works_and_admin_revoke(anon_client):
    tokens = oauth_login(anon_client)
    headers = {"Authorization": f"Bearer {tokens['access_token']}"}
    assert mcp_rpc(anon_client, "ping", headers=headers)["result"] == {}

    assert mcp_admin.main(["revoke", tokens["client_id"]]) == 0
    res = anon_client.post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "ping"}, headers=headers)
    assert res.status_code == 401


def test_token_file_change_revokes_immediately(anon_client, tmp_path, monkeypatch):
    old = mcp_headers()
    new_file = tmp_path / "mcp_api_token.txt"
    new_file.write_text("a-brand-new-token-value", encoding="utf-8")
    monkeypatch.setattr(mcp_auth, "API_TOKEN_FILE", new_file)
    res = anon_client.post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "ping"}, headers=old)
    assert res.status_code == 401
    assert mcp_rpc(anon_client, "ping", headers={"Authorization": "Bearer a-brand-new-token-value"})["result"] == {}


# ---------- 協定 ----------


def test_initialize_and_version_negotiation(anon_client):
    reply = mcp_rpc(anon_client, "initialize", {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "t"}})
    result = reply["result"]
    assert result["protocolVersion"] == "2025-06-18"
    assert result["capabilities"]["tools"] == {"listChanged": False}
    assert result["serverInfo"]["name"] == "coaching-record-tool"
    assert "台灣當地時間" in result["instructions"]

    unknown = mcp_rpc(anon_client, "initialize", {"protocolVersion": "1999-01-01"})["result"]
    assert unknown["protocolVersion"] == "2025-11-25"


def test_notification_returns_202(anon_client):
    res = anon_client.post(
        "/mcp", json={"jsonrpc": "2.0", "method": "notifications/initialized"}, headers=mcp_headers()
    )
    assert res.status_code == 202
    assert res.content == b""


def test_errors(anon_client):
    assert mcp_rpc(anon_client, "nope")["error"]["code"] == -32601
    assert mcp_rpc(anon_client, "tools/call", {"name": "nope"})["error"]["code"] == -32602
    res = anon_client.post("/mcp", content=b"{not json", headers={**mcp_headers(), "content-type": "application/json"})
    assert res.status_code == 400
    assert res.json()["error"]["code"] == -32700
    assert anon_client.get("/mcp", headers=mcp_headers()).status_code == 405


def test_batch_request(anon_client):
    res = anon_client.post(
        "/mcp",
        json=[{"jsonrpc": "2.0", "id": 1, "method": "ping"}, {"jsonrpc": "2.0", "method": "notifications/initialized"}],
        headers=mcp_headers(),
    )
    assert res.status_code == 200
    assert res.json() == [{"jsonrpc": "2.0", "id": 1, "result": {}}]


def test_tools_list(anon_client):
    tools = {t["name"]: t for t in mcp_rpc(anon_client, "tools/list")["result"]["tools"]}
    for name in (
        "list_venues", "list_students", "list_lessons", "get_lesson", "list_packages", "get_package",
        "list_unpaid", "list_booking_todo", "get_package_message", "find_open_slots", "revenue_stats",
    ):
        assert name in tools, name
        assert tools[name]["annotations"]["readOnlyHint"] is True
        assert tools[name]["inputSchema"]["type"] == "object"
    # 沒有任何刪除工具
    assert not [n for n in tools if "delete" in n or "remove" in n]
    assert all(t["annotations"]["destructiveHint"] is False for t in tools.values())


def test_validation_error_is_tool_error(anon_client):
    text, is_error = mcp_tool(anon_client, "list_lessons", {"start": "2026-01-01"})
    assert is_error and "end" in text
    text, is_error = mcp_tool(anon_client, "list_lessons", {"start": "2026-01-01", "end": "2026-12-31"})
    assert is_error and "93" in text
    text, is_error = mcp_tool(anon_client, "list_venues", {"unexpected": 1})
    assert is_error


# ---------- 唯讀工具 ----------


def _seed(client):
    s = create_student(client, name="王小明")
    s2 = create_student(client, name="李大華")
    v = create_venue(client, name="竹北館")
    v2 = create_venue(client, name="新竹館")
    pkg = create_package(client, s["id"], v["id"], [_days(7), _days(14)], venue_fee_per_hour=200)
    res = client.post(
        "/api/lessons",
        json={"student_id": s2["id"], "venue_id": v2["id"], "date": _days(8), "start_time": "10:00:00",
              "duration": 90, "revenue_amount": 1500, "venue_fee_amount": 300},
    )
    assert res.status_code == 201, res.text
    single = res.json()
    return s, s2, v, v2, pkg, single


def test_list_venues_and_students(client):
    s, s2, v, v2, pkg, single = _seed(client)
    data, err = mcp_tool(client, "list_venues")
    assert not err
    assert [x["name"] for x in data["venues"]] == ["竹北館", "新竹館"]

    data, err = mcp_tool(client, "list_students", {"name_contains": "小明"})
    assert not err
    assert len(data["students"]) == 1
    student = data["students"][0]
    assert student["name"] == "王小明"
    assert student["packages"][0]["id"] == pkg["id"]
    assert student["packages"][0]["remaining_sessions"] == 2
    assert student["packages"][0]["payment_status"] == "unpaid"


def test_list_lessons_fields_and_filters(client):
    s, s2, v, v2, pkg, single = _seed(client)
    data, err = mcp_tool(client, "list_lessons", {"start": _days(0), "end": _days(30)})
    assert not err
    assert data["count"] == 3
    first = data["lessons"][0]
    assert first["student_name"] == "王小明"
    assert first["venue_name"] == "竹北館"
    assert first["start_time"] == "18:00:00" and first["end_time"] == "19:00:00"
    assert first["status"] == "scheduled"
    assert first["revenue_amount"] == 1000 and first["venue_fee_amount"] == 200
    assert first["payment_status"] == "unpaid"
    assert first["booking_status"] == "not_booked"
    assert first["package_id"] == pkg["id"] and first["package_name"] == "測試套組"

    data, _ = mcp_tool(client, "list_lessons", {"start": _days(0), "end": _days(30), "venue_id": v2["id"]})
    assert [l["id"] for l in data["lessons"]] == [single["id"]]
    assert data["lessons"][0]["package_id"] is None
    data, _ = mcp_tool(client, "list_lessons", {"start": _days(0), "end": _days(30), "student_id": s["id"]})
    assert data["count"] == 2


def test_get_lesson_and_package(client):
    s, s2, v, v2, pkg, single = _seed(client)
    client.post("/api/adjustments", json={"lesson_id": single["id"], "type": "venue_fee", "amount": 50, "note": "差額"})
    data, err = mcp_tool(client, "get_lesson", {"lesson_id": single["id"]})
    assert not err
    assert data["unsettled_adjustments_total"] == 50
    assert data["adjustments"][0]["note"] == "差額"
    text, err = mcp_tool(client, "get_lesson", {"lesson_id": 9999})
    assert err and "不存在" in text

    data, err = mcp_tool(client, "get_package", {"package_id": pkg["id"]})
    assert not err
    assert data["package"]["total_sessions"] == 2
    assert len(data["lessons"]) == 2
    assert data["unsettled"]["total"] == 0

    data, _ = mcp_tool(client, "list_packages", {"student_id": s["id"]})
    assert [p["id"] for p in data["packages"]] == [pkg["id"]]


def test_list_unpaid(client):
    s, s2, v, v2, pkg, single = _seed(client)
    client.post("/api/adjustments", json={"lesson_id": single["id"], "type": "other", "amount": 80})
    pkg_lesson = client.get(f"/api/packages/{pkg['id']}/lessons").json()[0]
    client.post("/api/adjustments", json={"lesson_id": pkg_lesson["id"], "type": "venue_fee", "amount": 120})
    data, err = mcp_tool(client, "list_unpaid")
    assert not err
    assert [l["id"] for l in data["unpaid_lessons"]] == [single["id"]]
    assert [p["id"] for p in data["unpaid_packages"]] == [pkg["id"]]
    assert len(data["unsettled_adjustments"]) == 2
    assert data["unsettled_by_package"] == [
        {"package_id": pkg["id"], "total": 120, "count": 1, "package_name": "測試套組", "student_name": "王小明"}
    ]
    assert data["totals"]["unpaid_lessons_coach_fee"] == 1500
    assert data["totals"]["unpaid_packages_total_price"] == 2400
    assert data["totals"]["unsettled_adjustments"] == 200


def test_booking_todo(client):
    _seed(client)
    data, err = mcp_tool(client, "list_booking_todo")
    assert not err
    # 新建的場館預設提前 0 天、00:00 開放，所以未來的課還沒開放訂場
    total = len(data["need_booking"]) + len(data["not_yet_open"]) + len(data["booked"])
    assert total == 3


def test_package_message_matches_web(client, monkeypatch, tmp_path):
    bank = tmp_path / "bank_info.txt"
    bank.write_text("匯款資訊：測試銀行", encoding="utf-8")
    monkeypatch.setattr(settings, "BANK_INFO_FILE", bank)
    s, s2, v, v2, pkg, single = _seed(client)
    data, err = mcp_tool(client, "get_package_message", {"package_id": pkg["id"]})
    assert not err
    web = client.get(f"/api/packages/{pkg['id']}/message").json()["text"]
    assert data["text"] == web
    assert data["text"].endswith("匯款資訊：測試銀行")


def test_find_open_slots_and_revenue(client):
    s, s2, v, v2, pkg, single = _seed(client)
    data, err = mcp_tool(
        client, "find_open_slots",
        {"date_from": _days(7), "date_to": _days(8), "venue_ids": [v["id"]], "duration_minutes": 60},
    )
    assert not err, data
    assert {"anchored_candidates", "open_blocks", "message"} <= data.keys()
    text, err = mcp_tool(client, "find_open_slots", {"date_from": _days(1), "date_to": _days(2), "venue_ids": [999]})
    assert err and "場地不存在" in text

    data, err = mcp_tool(client, "revenue_stats")
    assert not err
    assert {"week", "month", "year", "total"} <= data["summary"].keys()
    assert isinstance(data["by_month"], list)
