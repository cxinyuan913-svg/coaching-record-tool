"""課程訊息改由後端產生：格式必須跟原本前端 buildLineMessage 完全一樣。"""
from app.messages import chinese_number, js_number, js_round
from app.routers import settings
from tests.conftest import create_package, create_student, create_venue


def test_js_compatible_helpers():
    # Math.round 是 .5 一律往上，Python round(2.5) 會是 2
    assert js_round(2.5) == 3
    assert js_round(3751.5) == 3752
    assert js_round(250.5) == 251
    assert js_round(-0.2) == 0
    assert js_number(12.0) == "12"
    assert js_number(4.5) == "4.5"
    assert [chinese_number(n) for n in (1, 9, 10, 11, 19, 20, 21, 30)] == [
        "一", "九", "十", "十一", "十九", "二十", "二十一", "三十",
    ]


def test_message_with_leave_and_bank_info(client, monkeypatch, tmp_path):
    bank = tmp_path / "bank_info.txt"
    bank.write_text("匯款資訊：\n測試銀行（000）\n帳號：0000\n", encoding="utf-8")
    monkeypatch.setattr(settings, "BANK_INFO_FILE", bank)

    s = create_student(client)
    v = create_venue(client)
    pkg = create_package(
        client, s["id"], v["id"], ["2026-03-02", "2026-03-09", "2026-03-16"],
        purchased_date="2026-02-05", venue_fee_per_hour=250.5,
    )
    lessons = client.get(f"/api/packages/{pkg['id']}/lessons").json()
    # 第二堂請假：自動順延到最後一堂的下一週，請假那堂不佔堂次
    res = client.post(f"/api/lessons/{lessons[1]['id']}/leave", json={})
    assert res.status_code == 200, res.text

    text = client.get(f"/api/packages/{pkg['id']}/message").json()["text"]
    assert text == (
        "付費日期：2026/2/5（3752）\n"
        "羽球課程3小時（場地費以251元記）\n"
        "\n"
        "第一堂課：3/2（一）18:00～19:00\n"
        "第二堂課：3/16（一）18:00～19:00\n"
        "第三堂課：3/23（一）18:00～19:00\n"
        "\n"
        "匯款資訊：\n測試銀行（000）\n帳號：0000"
    )


def test_message_fractional_hours_without_bank_info(client, monkeypatch, tmp_path):
    monkeypatch.setattr(settings, "BANK_INFO_FILE", tmp_path / "missing.txt")
    s = create_student(client)
    v = create_venue(client)
    pkg = create_package(
        client, s["id"], v["id"], ["2026-03-05", "2026-03-12", "2026-03-19"],
        session_duration=90, recur_start_time="20:30:00",
    )
    text = client.get(f"/api/packages/{pkg['id']}/message").json()["text"]
    # 沒有匯款資訊時，結尾保留空行造成的一個換行（跟前端原本行為一致）
    assert text == (
        "付費日期：2026/1/1（4500）\n"
        "羽球課程4.5小時（場地費以0元記）\n"
        "\n"
        "第一堂課：3/5（四）20:30～22:00\n"
        "第二堂課：3/12（四）20:30～22:00\n"
        "第三堂課：3/19（四）20:30～22:00\n"
    )


def test_message_unknown_package(client):
    assert client.get("/api/packages/999/message").status_code == 404


def test_message_requires_login(anon_client):
    assert anon_client.get("/api/packages/1/message").status_code == 401
