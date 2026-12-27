"""課程套組「課程訊息」產生（可直接貼給學生）。

原本只在前端 static/js/packages.js 的 buildLineMessage 產生；為了讓 MCP 工具
回傳跟網頁一鍵複製「完全相同」的文字，搬到後端成為唯一來源，網頁改呼叫
GET /api/packages/{id}/message。以下幾個地方刻意模仿 JavaScript 的行為：

- 金額用 Math.round：.5 一律往上進位（Python 的 round 是銀行家捨入，不能用）。
- 總時數照 JS 數字轉字串：整數不帶 .0（12 而不是 12.0），小數用最短表示。
- 沒有匯款資訊時，結尾仍保留空行造成的一個換行。
"""
import math
from datetime import datetime, timedelta

from app import models
from app.models import LessonStatus

_WEEKDAY_ZH = "一二三四五六日"  # Python weekday()：週一=0
_DIGITS = "〇一二三四五六七八九"


def js_round(x: float) -> int:
    """等同 JavaScript Math.round：.5 一律往正無限大方向進位。"""
    return math.floor(x + 0.5)


def js_number(x: float) -> str:
    """等同 JavaScript 把數字放進樣板字串：整數不帶小數點。"""
    x = float(x)
    if x.is_integer():
        return str(int(x))
    return repr(x)


def chinese_number(n: int) -> str:
    """跟 static/js/common.js 的 chineseNumber 一樣（1–99）。"""
    if n < 10:
        return _DIGITS[n]
    if n < 20:
        return "十" + (_DIGITS[n - 10] if n > 10 else "")
    tens, ones = divmod(n, 10)
    return _DIGITS[tens] + "十" + (_DIGITS[ones] if ones else "")


def _format_date_with_weekday(d) -> str:
    return f"{d.month}/{d.day}（{_WEEKDAY_ZH[d.weekday()]}）"


def build_package_message(
    package: models.Package, lessons: list[models.Lesson], bank_info: str
) -> str:
    total_hours = package.total_sessions * package.session_duration / 60
    p = package.purchased_date
    lines = [
        f"付費日期：{p.year}/{p.month}/{p.day}（{js_round(package.total_price)}）",
        f"羽球課程{js_number(total_hours)}小時（場地費以{js_round(package.venue_fee_per_hour)}元記）",
        "",
    ]
    # 請假、取消不佔堂次；依日期＋開始時間排序後重新編號
    active = sorted(
        (l for l in lessons if l.status not in (LessonStatus.LEAVE, LessonStatus.CANCELLED)),
        key=lambda l: (l.date, l.start_time),
    )
    for idx, lesson in enumerate(active, start=1):
        start = datetime.combine(lesson.date, lesson.start_time)
        end = start + timedelta(minutes=lesson.duration)
        lines.append(
            f"第{chinese_number(idx)}堂課：{_format_date_with_weekday(lesson.date)}"
            f"{start:%H:%M}～{end:%H:%M}"
        )
    lines.append("")
    if bank_info:
        lines.append(bank_info)
    return "\n".join(lines)
